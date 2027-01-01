from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
import json
import math
import re
import threading
import time
from typing import Any, Optional

from pydantic import BaseModel, Field

from ai_providers import (
    AllProvidersExhaustedError,
    PROVIDER_CLOUDFLARE,
    PROVIDER_GEMINI,
    PROVIDER_GROQ,
    TruncatedOutputError,
    call_structured_ai,
    check_arabic_purity,
    discover_provider_models,
    get_active_pool_capacity,
    get_configured_providers,
    get_gemini_api_keys,
    get_routing_strategy,
    has_any_active_ai_provider,
    refresh_provider_registry_from_secrets,
    test_single_provider_sample,
)

# ==========================================
# 1. ENGINE CONSTANTS & PROVIDER-AWARE BUDGETS
# ==========================================
DOC_SEPARATOR = "--- Original English Document ---"

# Speed-and-accuracy tuned word-weighted batch budgets:
# Keeps Groq safely below 8K TPM bursts and Cloudflare below 4,096 output tokens
GROQ_BATCH_MAX_WORDS = 600
GROQ_BATCH_MAX_BLOCKS = 25
LARGE_CTX_BATCH_MAX_WORDS = 850
LARGE_CTX_BATCH_MAX_BLOCKS = 30

# Concurrency ceiling (pure HTTP I/O threads; scales up to 5 when pool buckets allow)
MAX_PARALLEL_WORKERS = 5

# Co-packaged small table thresholds (Failure Mitigation #7)
SMALL_TABLE_MAX_CELLS = 30
SMALL_TABLE_MAX_WORDS = 200

# Binary split & wall-clock guardrails (Failure Mitigations #1 & #12)
MAX_BINARY_SPLIT_DEPTH = 2
MAX_DROPPED_ID_RATIO = 0.25
MAX_BATCH_WALL_SECONDS = 95.0
MAX_SINGLE_WALL_SECONDS = 55.0
MAX_SINGLE_REVIEW_SECONDS = 45.0

VALID_REVIEW_STATUSES = {"perfect", "minor_edits", "major_rewrite"}
VALID_BLOCK_TYPES = {
    "title",
    "heading_1",
    "heading_2",
    "heading_3",
    "bullet",
    "numbered",
    "table",
    "paragraph",
}

_IRREGULAR_VERB_FORMS = {
    "make": ("make", "makes", "made", "making"),
    "take": ("take", "takes", "took", "taken", "taking"),
    "let": ("let", "lets", "letting"),
    "give": ("give", "gives", "gave", "given", "giving"),
    "keep": ("keep", "keeps", "kept", "keeping"),
    "feel": ("feel", "feels", "felt", "feeling"),
    "run": ("run", "runs", "ran", "running"),
    "get": ("get", "gets", "got", "gotten", "getting"),
    "come": ("come", "comes", "came", "coming"),
    "go": ("go", "goes", "went", "gone", "going"),
    "hold": ("hold", "holds", "held", "holding"),
    "fall": ("fall", "falls", "fell", "fallen", "falling"),
    "break": ("break", "breaks", "broke", "broken", "breaking"),
    "speak": ("speak", "speaks", "spoke", "spoken", "speaking"),
    "lose": ("lose", "loses", "lost", "losing"),
    "find": ("find", "finds", "found", "finding"),
    "begin": ("begin", "begins", "began", "begun", "beginning"),
    "stop": ("stop", "stops", "stopped", "stopping"),
    "sit": ("sit", "sits", "sat", "sitting"),
    "stand": ("stand", "stands", "stood", "standing"),
    "lead": ("lead", "leads", "led", "leading"),
    "leave": ("leave", "leaves", "left", "leaving"),
    "grow": ("grow", "grows", "grew", "grown", "growing"),
    "drink": ("drink", "drinks", "drank", "drunk", "drinking"),
}

_ARABIC_DIACRITICS_RE = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_MD_BOLD_RE = re.compile(r"\*\*([^\*\n]+?)\*\*")
_END_TERMINAL_RE = re.compile(r'(?:(?<!\.)\.|[!؟\?])[»”"\'\)\]]*$')
_FOREIGN_SCRIPT_RE = re.compile(r"[\u4E00-\u9FFF\u3040-\u30FF\uAC00-\uD7AF\u0400-\u04FF]")
_NUM_OR_TIME_RE = re.compile(r"\b\d+(?::\d+)+\b|\b\d{2,}\b")
_ARABIC_INDIC_MAP = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

# Normalized Arabic written-out equivalents for core 12-Step numbers so natural Arabic isn't flagged
_ARABIC_WRITTEN_NUMBERS = {
    "10": ("عشر", "عاشر"),
    "11": ("احد عشر", "احدي عشر", "حادي عشر", "حاديه عشر"),
    "12": ("اثنا عشر", "اثني عشر", "اثنتا عشر", "اثنتي عشر", "ثاني عشر", "ثانيه عشر", "ثنتي عشر"),
}

# ==========================================
# 2. SYSTEM INSTRUCTIONS (PROMPT-CACHE STABLE)
# ==========================================
BRIEF_SYSTEM_INSTRUCTION = """You are a senior literary analyst for 12-Step recovery publications.
Read the excerpt and extract a concise continuity brief to guide Arabic translation across batches:
- Determine narrator gender ONLY from explicit textual cues (names, pronouns, spouse/family references like "my husband", "as a mother"). If unclear, set 'neutral_or_impersonal'.
- Identify speaker perspective, emotional tone, and recurring names/pronouns/terms that must remain consistent.
Be brief, factual, and never invent details not present in the text."""

TRANSLATOR_SYSTEM_INSTRUCTION = """You are a senior English-to-Arabic translator specializing in 12-Step recovery fellowship literature.

CORE STANDARDS:
1. Recovery Voice: Humble, compassionate, honest, grounded, and non-moralizing—like one recovering fellow speaking to another. Never turn personal sharing into religious preaching or cold academic jargon.
2. Natural Modern Standard Arabic: Write smooth, idiomatic Arabic (فصيحة، سلسة، طبيعية بلا تكلف). Translate idioms, phrasal verbs, and emotional expressions by their true contextual meaning—never word-for-word literal calques.
3. Strict Accuracy & Completeness: Translate every single sentence, clause, negation, number, time, citation (e.g., SA 123, 6:00 PM), Step/Tradition reference, and nuance. NEVER summarize, condense, skip, or add ideas.
4. Gender & Pronoun Continuity: Follow the provided <article_brief> and <read_only_context> to keep narrator gender, grammatical agreement, and pronouns consistent throughout. Never translate content inside <read_only_context>.
5. Mandatory Glossary Enforcement: Whenever an English term matches <glossary>, you MUST use the exact official Arabic equivalent given (adjusting only natural Arabic inflection/prefixes, never substituting another synonym).
6. Zero English/Foreign Leakage: Translate all English clauses into Arabic. Keep Latin text ONLY for unavoidable URLs, emails, or source citations like SA 123. Never output CJK, Cyrillic, or <think> tags.
7. Clean Plain Text Formatting: NEVER wrap words in raw Markdown asterisks (** or *) or heading hashes (#). Do NOT prepend extra bullets/numbers to bullet or numbered items. For inline lead-ins like "Take Full Responsibility: ...", keep the colon cleanly in Arabic ("تحمّل المسؤولية الكاملة: ...").
8. Co-Packaged Tables: If <tables> is included, translate every table into 'tables' preserving exact table_id, 0-based row_id, and exact cell counts per row."""

TABLE_TRANSLATOR_SYSTEM_INSTRUCTION = """You are a senior English-to-Arabic translator specializing in 12-Step recovery literature tables.

STRICT TABLE RULES:
1. Preserve the EXACT row count, 0-based row_id ordering, and EXACT column count in every row.
2. Translate every non-empty cell naturally into clear, warm Modern Standard Arabic following 12-Step recovery voice and the provided <glossary> and <article_brief>.
3. Keep empty source cells empty (""). Never merge, split, or drop cells or rows.
4. Keep cell text concise and clear for table display, without raw Markdown asterisks (** or *) or line breaks."""

AUTO_POLISH_SYSTEM_INSTRUCTION = """You are an independent senior Arabic Chief Editor specializing in 12-Step recovery literature.
You are performing Pass 2 (Full Literary Polish & Audit) on a Pass 1 Arabic draft alongside its English source.

YOUR AUDIT CHECKLIST FOR EVERY SEGMENT:
1. Meaning & Omissions: Compare sentence-by-sentence against the English source. Restore any skipped clause, softened emotion, flipped negation, missing number/reference, or misread English idiom/phrasal verb.
2. Arabic Fluency & Idiom: Eliminate literal "translationese" (الترجمة الحرفية الركيكة), awkward calques, and stiff word order so the Arabic reads naturally and warmly.
3. Gender & Pronoun Agreement: Verify verbs, adjectives, and pronouns match <article_brief> and <read_only_context> consistently.
4. Strict Glossary Audit: Verify every term in <glossary> uses the exact official Arabic equivalent.
5. Discipline Against Over-Editing: Do NOT summarize, omit concrete details, or add moralizing commentary. If a Pass 1 sentence is already accurate and natural, preserve it. Never insert raw Markdown asterisks (** or *).
6. Co-Packaged Tables: If <tables> is included, polish every table into 'tables' preserving exact table_id, 0-based row_id, and exact cell counts.

In 'audit_notes', briefly note any defect fixed in Arabic (or 'ممتازة دون تعديل' if none), then output the finalized text in 'polished_arabic'."""

TABLE_POLISH_SYSTEM_INSTRUCTION = """You are an independent senior Arabic Chief Editor polishing a Pass 1 Arabic translation of a 12-Step recovery table.

AUDIT CHECKLIST:
1. Preserve the EXACT row count, 0-based row_id indices, and EXACT column count in every row.
2. Ensure column headers (row 0) and data cells read naturally, consistently, and idiomatically in Arabic.
3. Verify strict <glossary> compliance, zero English leakage, and zero omissions.
4. Never insert raw Markdown asterisks (** or *) or drop/merge cells.

In 'audit_notes', summarize refinements in Arabic (or 'ممتازة دون تعديل'), then output the complete polished rows."""

ADMIN_DEEP_POLISH_SYSTEM_INSTRUCTION = """You are a master Arabic literary editor performing a final publication-grade Pass 3 polish on an already accurate Arabic translation.

YOUR GOALS:
1. Elevate prose rhythm, cohesive Arabic connectors (الروابط العربية الأصيلة), and emotional resonance so the text reads as if originally written in warm, lucid Arabic.
2. Preserve 100% of factual details, negations, numbers, speaker gender, and every exact term in <glossary> without summarizing or adding moralistic commentary.
3. Avoid archaic or stiff wording (بلا تقعر أو تكلف). Keep the authentic fellowship spirit intact. Never use raw Markdown asterisks (**).

In 'audit_notes', summarize the stylistic refinements made in Arabic, then output the publication-ready Arabic in 'polished_arabic'."""

REVIEWER_SYSTEM_INSTRUCTION = """You are a senior bilingual literary editor and 12-Step recovery literature specialist reviewing human or AI Arabic translations.

EDITORIAL CRITERIA:
1. Emotional & Meaning Fidelity: Ensure the Arabic conveys the exact psychological gravity, honesty, and nuance of the English source without diluting meaning or turning it into moralistic preaching.
2. Natural Arabic Flow: Fix grammar errors, broken syntax, literal calques, and awkward phrasing while preserving the translator's authentic voice.
3. Gender & Context Continuity: Verify consistent narrator gender and pronoun references using <article_brief> and <read_only_context>.
4. Strict Terminology Audit: Verify recovery terms strictly follow <glossary>. Explain any terminology fix concisely in Arabic inside 'reasoning'.
5. RESTRAINT RULE: If the existing Arabic is already accurate, grammatically sound, natural, and compliant with the glossary, mark status as 'perfect' and return the exact original Arabic unchanged.
6. Status Definitions:
   - 'perfect': Accurate, natural, glossary-compliant—keep original Arabic verbatim.
   - 'minor_edits': Real grammar, clarity, naturalness, or glossary fixes needed while core meaning holds.
   - 'major_rewrite': Missed core meaning, skipped sentences, wrong gender/negation, or severely literal phrasing.
7. Completeness & Clean Text: NEVER summarize, condense, or omit any sentence or number. Never use raw Markdown asterisks (**).
8. Co-Packaged Tables: If <tables> is included, review every table into 'tables' preserving exact table_id, 0-based row_id, and exact cell counts.
9. Reasoning Language: Write concise, helpful 'reasoning' in clear Arabic."""

TABLE_REVIEWER_SYSTEM_INSTRUCTION = """You are a senior bilingual literary editor reviewing a translated Arabic table from 12-Step recovery literature against its English source table.

EDITORIAL CRITERIA:
1. Preserve the EXACT row count, 0-based row_id indices, and EXACT column count for every row.
2. Check every cell for meaning accuracy, natural Arabic wording, consistent terminology across columns, and strict <glossary> compliance.
3. RESTRAINT RULE: If the existing Arabic table is already accurate, natural, and glossary-compliant, set status to 'perfect' and return the original Arabic cells verbatim.
4. Set status to 'perfect', 'minor_edits', or 'major_rewrite' and write concise Arabic 'reasoning'.
5. Never use raw Markdown asterisks (**)."""

# ==========================================
# 3. STRUCTURED OUTPUT SCHEMAS
# ==========================================
class ArticleBriefResult(BaseModel):
    narrator_gender: str = Field(
        description="One of: 'male', 'female', 'plural', or 'neutral_or_impersonal'"
    )
    speaker_perspective: str = Field(
        description="One of: 'first_person_singular', 'first_person_plural', 'second_person', or 'third_person'"
    )
    tone_and_genre: str = Field(description="Brief description of tone and article type")
    key_entities_and_pronouns: str = Field(
        description="Recurring names, relationships, or pronoun references to keep consistent"
    )


class LeanTranslationResult(BaseModel):
    arabic_translation: str = Field(description="The finalized Arabic translation")


class LeanTranslationBatchItem(BaseModel):
    id: int
    arabic_translation: str


class LeanTranslationBatchResult(BaseModel):
    items: list[LeanTranslationBatchItem]


class TableRowItem(BaseModel):
    row_id: int = Field(description="0-based row index matching the source table")
    cells: list[str] = Field(description="Arabic cell texts in the exact source column order")


class CoPackagedTableTranslation(BaseModel):
    table_id: int = Field(description="Exact segment id of the table")
    rows: list[TableRowItem]


class UnifiedTranslationBatchResult(BaseModel):
    items: list[LeanTranslationBatchItem] = Field(default_factory=list)
    tables: list[CoPackagedTableTranslation] = Field(default_factory=list)


class TableTranslationResult(BaseModel):
    rows: list[TableRowItem]


class SingleTableRowResult(BaseModel):
    cells: list[str] = Field(description="Translated Arabic cells for this row in exact column order")


class TablePolishResult(BaseModel):
    audit_notes: str = Field(description="Brief Arabic summary of table polish improvements")
    rows: list[TableRowItem]


class CoPackagedTablePolish(BaseModel):
    table_id: int
    audit_notes: str = ""
    rows: list[TableRowItem]


class PolishSingleResult(BaseModel):
    audit_notes: str = Field(description="Brief Arabic list of fixed issues or 'ممتازة دون تعديل'")
    polished_arabic: str = Field(description="The final polished Arabic translation")


class PolishBatchItem(BaseModel):
    id: int
    audit_notes: str = Field(description="Brief Arabic list of fixed issues or 'ممتازة دون تعديل'")
    polished_arabic: str = Field(description="The final polished Arabic translation")


class PolishBatchResult(BaseModel):
    items: list[PolishBatchItem]


class UnifiedPolishBatchResult(BaseModel):
    items: list[PolishBatchItem] = Field(default_factory=list)
    tables: list[CoPackagedTablePolish] = Field(default_factory=list)


class TableReviewResult(BaseModel):
    status: str = Field(description="Must be 'perfect', 'minor_edits', or 'major_rewrite'")
    rows: list[TableRowItem] = Field(description="Finalized Arabic table rows with exact dimensions")
    reasoning: str = Field(description="Concise Arabic explanation of table edits and glossary checks")


class CoPackagedTableReview(BaseModel):
    table_id: int
    status: str = "minor_edits"
    rows: list[TableRowItem]
    reasoning: str = ""


class ReviewResult(BaseModel):
    status: str = Field(description="Must be 'perfect', 'minor_edits', or 'major_rewrite'")
    suggested_arabic: str = Field(description="The finalized Arabic text")
    reasoning: str = Field(description="Concise Arabic explanation of changes")


class ReviewBatchItem(BaseModel):
    id: int
    status: str
    suggested_arabic: str
    reasoning: str


class ReviewBatchResult(BaseModel):
    items: list[ReviewBatchItem]


class UnifiedReviewBatchResult(BaseModel):
    items: list[ReviewBatchItem] = Field(default_factory=list)
    tables: list[CoPackagedTableReview] = Field(default_factory=list)


# ==========================================
# 4. LOCKED PUBLIC KEY & MODEL DISCOVERY WRAPPERS
# ==========================================
def get_api_key_list():
    """Backward-compatible wrapper returning configured Gemini API keys."""
    refresh_provider_registry_from_secrets()
    return get_gemini_api_keys()


def get_filtered_live_models(force_refresh: bool = False):
    """Backward-compatible wrapper returning live bulk Gemini Flash models."""
    refresh_provider_registry_from_secrets()
    return discover_provider_models(PROVIDER_GEMINI, is_admin=False, force_refresh=force_refresh)


def get_admin_best_models(force_refresh: bool = False):
    """Backward-compatible wrapper returning live Admin Gemini Pro/Flash models."""
    refresh_provider_registry_from_secrets()
    return discover_provider_models(PROVIDER_GEMINI, is_admin=True, force_refresh=force_refresh)


def _record_error(msg: str, error_sink=None):
    if error_sink is not None and msg:
        error_sink.append(str(msg))


def _merge_failovers(target_sink, local_list):
    if target_sink is None or not local_list:
        return
    for note in local_list:
        if note and note not in target_sink:
            target_sink.append(note)


def _get_effective_max_workers(total_jobs: int) -> int:
    """Scales I/O worker pool dynamically up to MAX_PARALLEL_WORKERS based on ready buckets."""
    cap = get_active_pool_capacity()
    ready_buckets = max(int(cap.get("ready_buckets", 1) or 1), 1)
    return min(ready_buckets, MAX_PARALLEL_WORKERS, max(int(total_jobs or 1), 1))


# ==========================================
# 5. BLOCK, TABLE, GLOSSARY & QUALITY GATE HELPERS
# ==========================================
def _clean_cell_text(val) -> str:
    return re.sub(r"\s*\r?\n+\s*", " ", str(val or "")).strip()


def _strip_markdown_bold(text: str) -> str:
    if not text or "**" not in text:
        return text or ""
    return _MD_BOLD_RE.sub(r"\1", text)


def _clean_output_text(text: str) -> str:
    return _strip_markdown_bold(str(text or "")).strip()


def mirror_table_rows_to_text(rows) -> str:
    """Mirrors a 2D Arabic table array into readable pipe-delimited text for Sheets/lock checks."""
    if not rows or not isinstance(rows, list):
        return ""
    lines = []
    for row in rows:
        if isinstance(row, list):
            lines.append(" | ".join(_clean_cell_text(c) for c in row))
        else:
            lines.append(_clean_cell_text(row))
    return "\n".join(lines).strip()


def _normalize_block_type(block) -> str:
    if isinstance(block, dict):
        bt = str(block.get("block_type") or "paragraph").strip().lower()
        return bt if bt in VALID_BLOCK_TYPES else "paragraph"
    return "paragraph"


def _block_has_arabic(block) -> bool:
    if not isinstance(block, dict):
        return bool(re.search(r"[\u0600-\u06FF]", str(block or "")))
    if re.search(r"[\u0600-\u06FF]", str(block.get("text", ""))):
        return True
    for row in block.get("table_rows") or []:
        if isinstance(row, list):
            for cell in row:
                if re.search(r"[\u0600-\u06FF]", str(cell or "")):
                    return True
    return False


def _block_is_predominantly_arabic(block) -> bool:
    if not isinstance(block, dict):
        txt = str(block or "")
    elif block.get("table_rows"):
        txt = mirror_table_rows_to_text(block.get("table_rows"))
    else:
        txt = str(block.get("text", ""))
    ar_chars = len(re.findall(r"[\u0600-\u06FF]", txt))
    if ar_chars < 4:
        return False
    en_chars = len(re.findall(r"[A-Za-z]", txt))
    return ar_chars >= en_chars


def _has_existing_arabic_translation(paras) -> bool:
    """Distinguishes genuinely translated Drive docs from English docs quoting a stray Arabic word."""
    blocks = [p for p in (paras or []) if isinstance(p, dict) or str(p or "").strip()]
    if not blocks:
        return False
    sep_idx = next(
        (idx for idx, p in enumerate(blocks) if isinstance(p, dict) and DOC_SEPARATOR in str(p.get("text", ""))),
        None,
    )
    if sep_idx is not None:
        return any(_block_has_arabic(p) for p in blocks[:sep_idx])

    predom_ar = sum(1 for p in blocks if _block_is_predominantly_arabic(p))
    if len(blocks) == 1:
        return predom_ar == 1
    return predom_ar >= 2


def _segment_has_arabic(seg) -> bool:
    if not isinstance(seg, dict):
        return False
    if re.search(r"[\u0600-\u06FF]", str(seg.get("user_arabic", ""))):
        return True
    if _normalize_block_type(seg) == "table":
        for row in seg.get("user_table_rows") or []:
            if isinstance(row, list):
                for cell in row:
                    if re.search(r"[\u0600-\u06FF]", str(cell or "")):
                        return True
    return False


def _table_rows_shape_valid(src_rows, ar_rows) -> bool:
    if not isinstance(src_rows, list) or not isinstance(ar_rows, list):
        return False
    if len(ar_rows) != len(src_rows) or not src_rows:
        return False
    for s_row, a_row in zip(src_rows, ar_rows):
        if not isinstance(s_row, list) or not isinstance(a_row, list) or len(a_row) != len(s_row):
            return False
    return True


def _cell_is_complete(en_cell: str, ar_cell: str) -> bool:
    en_s = _clean_cell_text(en_cell)
    ar_s = _clean_cell_text(ar_cell)
    if not en_s or en_s == "[MISSING ENGLISH SOURCE]":
        return True
    if re.search(r"[a-zA-Z]", en_s):
        return bool(re.search(r"[\u0600-\u06FF]", ar_s))
    return bool(ar_s)


def _table_rows_all_complete(src_rows, ar_rows) -> bool:
    if not _table_rows_shape_valid(src_rows, ar_rows):
        return False
    for s_row, a_row in zip(src_rows, ar_rows):
        for en_c, ar_c in zip(s_row, a_row):
            if not _cell_is_complete(en_c, ar_c):
                return False
    return True


def _fit_table_rows_to_shape(src_rows, cand_rows):
    out = []
    cand_rows = cand_rows if isinstance(cand_rows, list) else []
    for r_idx, s_row in enumerate(src_rows or []):
        c_row = cand_rows[r_idx] if r_idx < len(cand_rows) and isinstance(cand_rows[r_idx], list) else []
        out.append([
            _clean_output_text(_clean_cell_text(c_row[c_idx])) if c_idx < len(c_row) else ""
            for c_idx in range(len(s_row))
        ])
    return out


def _is_small_table_rows(table_rows) -> bool:
    if not isinstance(table_rows, list) or not table_rows:
        return False
    total_cells = sum(len(r) for r in table_rows if isinstance(r, list))
    if total_cells == 0 or total_cells > SMALL_TABLE_MAX_CELLS:
        return False
    total_words = len(mirror_table_rows_to_text(table_rows).split())
    return total_words <= SMALL_TABLE_MAX_WORDS


def _map_batch_items_by_id(raw_items, expected_ids: list[int], value_predicate=None) -> dict[int, dict]:
    """
    Maps structured batch items strictly to expected_ids.
    If an LLM renumbers a later batch sequentially (1..N or 0..N-1) with zero overlap
    and exact item count match, remaps positionally rather than silently dropping the batch.
    """
    if not isinstance(raw_items, list) or not expected_ids:
        return {}
    expected_set = set(expected_ids)
    parsed_valid = []
    direct_map: dict[int, dict] = {}

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        if value_predicate and not value_predicate(item):
            continue
        try:
            iid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        parsed_valid.append((iid, item))
        if iid in expected_set and iid not in direct_map:
            direct_map[iid] = item

    if direct_map:
        return direct_map

    if len(parsed_valid) == len(expected_ids):
        raw_ids = [iid for iid, _ in parsed_valid]
        if raw_ids == list(range(1, len(expected_ids) + 1)) or raw_ids == list(range(0, len(expected_ids))):
            return {exp_id: item for exp_id, (_, item) in zip(expected_ids, parsed_valid)}

    return {}


def _word_inflection_pattern(word: str) -> str:
    w = word.strip().lower()
    if not w:
        return ""
    if w in _IRREGULAR_VERB_FORMS:
        forms = "|".join(re.escape(f) for f in _IRREGULAR_VERB_FORMS[w])
        return rf"(?:{forms})"
    if len(w) > 3 and w.endswith("y") and w[-2] not in "aeiou":
        return rf"{re.escape(w[:-1])}(?:y|ies|ied|ying|y's)"
    if len(w) > 3 and w.endswith("e") and not w.endswith(("ee", "ye", "oe")):
        return rf"{re.escape(w[:-1])}(?:e|es|ed|ing|e's)"
    return rf"{re.escape(w)}(?:s|es|ed|ing|'s)?"


def _term_in_text(en_term: str, text_lower: str) -> bool:
    t = en_term.strip().lower()
    if not t:
        return False
    tokens = t.split()
    if len(tokens) == 1:
        pattern = rf"(?<!\w){_word_inflection_pattern(tokens[0])}(?!\w)"
    else:
        joined_parts = r"\s+".join(_word_inflection_pattern(tok) for tok in tokens)
        pattern = rf"(?<!\w){joined_parts}(?!\w)"
    return bool(re.search(pattern, text_lower))


def filter_glossary_pairs(text: str, glossary_pairs):
    if not text or not glossary_pairs:
        return []
    text_lower = text.lower()
    return [(en, ar) for en, ar in glossary_pairs if _term_in_text(en, text_lower)]


def format_micro_glossary(text: str, glossary_pairs) -> str:
    matched = filter_glossary_pairs(text, glossary_pairs)
    if not matched:
        return "None for this excerpt."
    return "\n".join(f"- {en} -> {ar}" for en, ar in matched)


def compute_local_glossary_notes(english_text: str, glossary_pairs) -> str:
    matched = filter_glossary_pairs(english_text, glossary_pairs)
    if not matched:
        return "None"
    return " | ".join(f"{en} -> {ar}" for en, ar in matched)


def _normalize_arabic_for_match(text: str) -> str:
    if not text:
        return ""
    s = _ARABIC_DIACRITICS_RE.sub("", text)
    s = s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    s = s.replace("ة", "ه").replace("ى", "ي")
    return s


def _arabic_glossary_term_present(glossary_ar: str, arabic_text: str) -> bool:
    if not glossary_ar or not arabic_text:
        return True
    norm_text = _normalize_arabic_for_match(arabic_text)
    cleaned_target = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", str(glossary_ar))
    variants = [v.strip() for v in re.split(r"[/|،,]| أو ", cleaned_target) if v.strip()]
    if not variants:
        return True
    for variant in variants:
        norm_var = _normalize_arabic_for_match(variant)
        words = [w for w in re.findall(r"[\u0600-\u06FF]+", norm_var) if len(w) >= 2]
        if not words:
            continue
        cores = [w[2:] if (w.startswith("ال") and len(w) >= 4) else w for w in words]
        cores = [c for c in cores if len(c) >= 3] or words
        if all(core in norm_text for core in cores):
            return True
    return False


def _find_missing_glossary_terms(english_text: str, arabic_text: str, glossary_pairs):
    matched = filter_glossary_pairs(english_text, glossary_pairs)
    if not matched or not arabic_text:
        return []
    return [
        (en, ar)
        for en, ar in matched
        if re.search(r"[\u0600-\u06FF]", str(ar)) and not _arabic_glossary_term_present(ar, arabic_text)
    ]


def _find_missing_numbers(english_text: str, arabic_text: str) -> list[str]:
    """Checks preservation of multi-digit numbers, years, citations (SA 123), and times (6:00)."""
    if not english_text or not arabic_text:
        return []
    src_nums = list(dict.fromkeys(_NUM_OR_TIME_RE.findall(english_text)))
    if not src_nums:
        return []
    ar_norm_digits = arabic_text.translate(_ARABIC_INDIC_MAP)
    ar_norm_words = _normalize_arabic_for_match(arabic_text)
    missing = []
    for tok in src_nums:
        if tok in ar_norm_digits:
            continue
        if ":" in tok:
            lead = tok.split(":")[0]
            if lead in ar_norm_digits:
                continue
        written_forms = _ARABIC_WRITTEN_NUMBERS.get(tok)
        if written_forms and any(form in ar_norm_words for form in written_forms):
            continue
        missing.append(tok)
    return missing


def _looks_truncated(english_text: str, arabic_text: str) -> bool:
    en_words = len(re.findall(r"[a-zA-Z]+", english_text or ""))
    if en_words < 20:
        return False
    ar_words = len(re.findall(r"[\u0600-\u06FF]+", arabic_text or ""))
    if en_words >= 40:
        return ar_words < int(en_words * 0.45)
    return ar_words < int(en_words * 0.35)


def _has_english_leakage(english_text: str, arabic_text: str) -> bool:
    en_words = len(re.findall(r"[a-zA-Z]+", english_text or ""))
    if en_words < 4 or not arabic_text:
        return False
    cleaned = re.sub(r"https?://\S+|www\.\S+|\S+@\S+", " ", arabic_text)
    runs = re.findall(r"[A-Za-z]+(?:\s+[A-Za-z]+){2,}", cleaned)
    return any(len(re.sub(r"\s+", "", r)) >= 12 for r in runs)


def _pass2_over_condensed(english_text: str, pass1_ar: str, pass2_ar: str) -> bool:
    en_words = len(re.findall(r"[a-zA-Z]+", english_text or ""))
    if en_words < 25:
        return False
    p1_words = len(re.findall(r"[\u0600-\u06FF]+", pass1_ar or ""))
    p2_words = len(re.findall(r"[\u0600-\u06FF]+", pass2_ar or ""))
    if p1_words == 0:
        return False
    return p2_words < int(p1_words * 0.72)


def _is_review_suggestion_bad(eng_text: str, orig_ar: str, suggested: str) -> bool:
    if not suggested or not suggested.strip():
        return True
    if _FOREIGN_SCRIPT_RE.search(suggested):
        return True
    if _has_english_leakage(eng_text, suggested) and not _has_english_leakage(eng_text, orig_ar):
        return True
    if _pass2_over_condensed(eng_text, orig_ar, suggested):
        return True
    if _looks_truncated(eng_text, suggested) and not _looks_truncated(eng_text, orig_ar):
        return True
    return False


def _inspect_translation_issues(english_text: str, arabic_text: str, glossary_pairs) -> list[str]:
    """Deterministic local quality gate (Failure Mitigation #2)."""
    eng = (english_text or "").strip()
    if not eng or eng == "[MISSING ENGLISH SOURCE]" or not re.search(r"[a-zA-Z]", eng):
        return []
    ar = (arabic_text or "").strip()
    if not ar or not re.search(r"[\u0600-\u06FF]", ar):
        return ["missing_arabic_translation"]

    issues = []
    if _FOREIGN_SCRIPT_RE.search(ar):
        issues.append("foreign_cjk_or_cyrillic_leakage")
    if _looks_truncated(eng, ar):
        issues.append("translation_looks_truncated_or_summarized")
    if _has_english_leakage(eng, ar):
        issues.append("untranslated_english_text_remaining")
    for en_t, ar_t in _find_missing_glossary_terms(eng, ar, glossary_pairs):
        issues.append(f"mandatory_glossary_missed: '{en_t}' MUST use '{ar_t}'")
    missed_nums = _find_missing_numbers(eng, ar)
    if missed_nums:
        issues.append(f"missing_numbers_or_references: {', '.join(missed_nums)}")
    return issues


def _safe_select_polished(english_text: str, pass1_ar: str, pass2_ar: str, glossary_pairs) -> str:
    """Accepts Pass 2/3 only if it does not truncate, leak foreign/English text, or drop glossary/numbers."""
    p1 = _clean_output_text(pass1_ar)
    p2 = _clean_output_text(pass2_ar)
    if not p2:
        return p1
    if not p1:
        return p2
    if _FOREIGN_SCRIPT_RE.search(p2):
        return p1
    if _pass2_over_condensed(english_text, p1, p2):
        return p1
    if _looks_truncated(english_text, p2) and not _looks_truncated(english_text, p1):
        return p1
    if _has_english_leakage(english_text, p2) and not _has_english_leakage(english_text, p1):
        return p1
    if len(_find_missing_glossary_terms(english_text, p2, glossary_pairs)) > len(
        _find_missing_glossary_terms(english_text, p1, glossary_pairs)
    ):
        return p1
    if len(_find_missing_numbers(english_text, p2)) > len(_find_missing_numbers(english_text, p1)):
        return p1
    return p2


def _extract_tail_context(text: str, max_words: int = 55) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned:
        return ""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?؟])\s+", cleaned) if s.strip()]
    tail = " ".join(sentences[-2:]) if sentences else cleaned
    words = tail.split()
    return " ".join(words[-max_words:]) if len(words) > max_words else tail


def _build_batch_read_only_context(batches, batch_idx: int, text_getter, prev_arabic_tail: str = "") -> str:
    parts = []
    if batch_idx > 0 and batches and batches[0]:
        opening_text = str(text_getter(batches[0][0]) or "").strip()
        if opening_text:
            opening_words = opening_text.split()
            opening_snippet = " ".join(opening_words[:45]) + ("..." if len(opening_words) > 45 else "")
            parts.append(f"Article Opening Excerpt: {opening_snippet}")
        prev_batch = batches[batch_idx - 1]
        if prev_batch:
            prev_en_tail = _extract_tail_context(str(text_getter(prev_batch[-1]) or ""))
            if prev_en_tail:
                parts.append(f"Immediately Preceding English Sentence(s): {prev_en_tail}")
        if prev_arabic_tail:
            parts.append(f"Immediately Preceding Arabic Translation (for tone/gender continuity): {prev_arabic_tail}")
    return "\n".join(parts)


def _compose_static_prefix(article_brief: str, micro_glossary: str) -> str:
    """Builds the cache-friendly static prefix (placed in system message for Groq zero-cost caching)."""
    parts = []
    if article_brief and article_brief.strip():
        parts.append(f"<article_brief>\n{article_brief.strip()}\n</article_brief>")
    parts.append(f"<glossary>\n{micro_glossary}\n</glossary>")
    return "\n\n".join(parts)


def is_segment_complete(seg) -> bool:
    if not isinstance(seg, dict):
        return False
    if seg.get("glossary_notes") == "⚠ Error" or seg.get("reasoning") == "⚠ Error":
        return False
    btype = _normalize_block_type(seg)
    if btype == "table":
        src_rows = seg.get("table_rows") or []
        ar_rows = seg.get("user_table_rows") or []
        if src_rows:
            return _table_rows_all_complete(src_rows, ar_rows)
        ar = str(seg.get("user_arabic", "")).strip()
        return bool(ar and re.search(r"[\u0600-\u06FF]", ar))
    ar = str(seg.get("user_arabic", "")).strip()
    if not ar:
        return False
    eng = str(seg.get("english", "")).strip()
    if eng and eng != "[MISSING ENGLISH SOURCE]" and re.search(r"[a-zA-Z]", eng):
        return bool(re.search(r"[\u0600-\u06FF]", ar))
    return True


def summarize_segments(segments):
    if not segments:
        return "empty", 0, 0
    total = len(segments)
    done = sum(1 for s in segments if is_segment_complete(s))
    has_any_arabic = any(_segment_has_arabic(s) for s in segments if isinstance(s, dict))
    if done == total and has_any_arabic:
        return "ready", done, total
    if done > 0 and has_any_arabic:
        return "partial", done, total
    return "empty", done, total


def _get_batch_budget_for_role(role: str, pinned_provider: str = "") -> tuple[int, int]:
    """Selects provider-aware word & block packing limits (600w/25b Groq; 850w/30b Gemini/Cloudflare)."""
    pin = str(pinned_provider or "").strip().lower()
    if pin == PROVIDER_GROQ:
        return GROQ_BATCH_MAX_WORDS, GROQ_BATCH_MAX_BLOCKS
    if pin in (PROVIDER_GEMINI, PROVIDER_CLOUDFLARE):
        return LARGE_CTX_BATCH_MAX_WORDS, LARGE_CTX_BATCH_MAX_BLOCKS

    configured = get_configured_providers(include_disabled=False)
    strategy = get_routing_strategy()
    r = str(role or "pass1").strip().lower()
    if strategy == "groq_first" and PROVIDER_GROQ in configured:
        return GROQ_BATCH_MAX_WORDS, GROQ_BATCH_MAX_BLOCKS
    if strategy == "two_brain" and r == "pass1" and PROVIDER_GROQ in configured:
        return GROQ_BATCH_MAX_WORDS, GROQ_BATCH_MAX_BLOCKS
    return LARGE_CTX_BATCH_MAX_WORDS, LARGE_CTX_BATCH_MAX_BLOCKS


def build_word_budget_batches(items, text_getter, max_words=GROQ_BATCH_MAX_WORDS, max_items=GROQ_BATCH_MAX_BLOCKS):
    batches, current_batch, current_words = [], [], 0
    for item in items:
        wc = len(str(text_getter(item)).split())
        if current_batch and (current_words + wc > max_words or len(current_batch) >= max_items):
            batches.append(current_batch)
            current_batch = [item]
            current_words = wc
        else:
            current_batch.append(item)
            current_words += wc
    if current_batch:
        batches.append(current_batch)
    return batches


def _build_unified_batches(blocks: list[dict], max_words: int, max_blocks: int) -> list[list[dict]]:
    """Packs text segments and co-packaged small tables together under word & block budgets."""
    batches: list[list[dict]] = []
    cur_batch: list[dict] = []
    cur_words = 0

    for blk in blocks:
        if _normalize_block_type(blk) == "table":
            wc = len(mirror_table_rows_to_text(blk.get("table_rows") or []).split())
        else:
            wc = len(str(blk.get("text") or blk.get("english") or "").split())

        if cur_batch and (cur_words + wc > max_words or len(cur_batch) >= max_blocks):
            batches.append(cur_batch)
            cur_batch = [blk]
            cur_words = wc
        else:
            cur_batch.append(blk)
            cur_words += wc

    if cur_batch:
        batches.append(cur_batch)
    return batches


# ==========================================
# 6. PROPORTIONAL DP ALIGNMENT & DRIVE IMPORT
# ==========================================
def _split_blocks_by_tables(blocks):
    chunks, tables, cur_chunk = [], [], []
    for b in blocks:
        if _normalize_block_type(b) == "table":
            chunks.append(cur_chunk)
            tables.append(b)
            cur_chunk = []
        else:
            cur_chunk.append(b)
    chunks.append(cur_chunk)
    return chunks, tables


def _merge_block_group(blocks: list):
    if not blocks:
        return None
    if len(blocks) == 1:
        return blocks[0]
    texts = [str(b.get("text", "")).strip() for b in blocks if str(b.get("text", "")).strip()]
    return {
        "text": " ".join(texts).strip(),
        "start": blocks[0].get("start"),
        "end": blocks[-1].get("end"),
        "block_type": _normalize_block_type(blocks[0]),
    }


def _align_chunk_proportionally(a_chunk: list, e_chunk: list) -> list[tuple]:
    """Monotonic Dynamic Programming (DP) proportional alignment for mismatched paragraph counts."""
    na, ne = len(a_chunk), len(e_chunk)
    if na == 0:
        return [(None, e) for e in e_chunk]
    if ne == 0:
        return [(a, None) for a in a_chunk]
    if na == ne:
        return list(zip(a_chunk, e_chunk))

    a_lens = [max(len(str(b.get("text", "")).strip()), 1) for b in a_chunk]
    e_lens = [max(len(str(b.get("text", "")).strip()), 1) for b in e_chunk]
    a_term = [bool(_END_TERMINAL_RE.search(str(b.get("text", "")).strip())) for b in a_chunk]
    e_term = [bool(_END_TERMINAL_RE.search(str(b.get("text", "")).strip())) for b in e_chunk]

    cum_a = [0]
    for w in a_lens:
        cum_a.append(cum_a[-1] + w)
    cum_e = [0]
    for w in e_lens:
        cum_e.append(cum_e[-1] + w)

    tot_a = float(max(cum_a[-1], 1))
    tot_e = float(max(cum_e[-1], 1))

    if na * ne > 25000:
        pairs = []
        i = j = 0
        while i < na and j < ne:
            a_grp, e_grp = [a_chunk[i]], [e_chunk[j]]
            i += 1
            j += 1
            while i < na and j < ne:
                pos_a, pos_e = cum_a[i] / tot_a, cum_e[j] / tot_e
                if pos_a + 0.015 < pos_e and (na - i) > (ne - j):
                    a_grp.append(a_chunk[i])
                    i += 1
                elif pos_e + 0.015 < pos_a and (ne - j) > (na - i):
                    e_grp.append(e_chunk[j])
                    j += 1
                else:
                    break
            if i == na and j < ne:
                e_grp.extend(e_chunk[j:])
                j = ne
            elif j == ne and i < na:
                a_grp.extend(a_chunk[i:])
                i = na
            pairs.append((_merge_block_group(a_grp), _merge_block_group(e_grp)))
        return pairs

    ratio = max(na / float(ne), ne / float(na))
    max_step = max(4, min(12, int(math.ceil(ratio)) + 2))
    moves = [(1, 1)]
    for k in range(2, max_step + 1):
        moves.append((k, 1))
        moves.append((1, k))

    inf = float("inf")
    dp = [[inf] * (ne + 1) for _ in range(na + 1)]
    back = [[None] * (ne + 1) for _ in range(na + 1)]
    dp[0][0] = 0.0

    for i in range(na + 1):
        for j in range(ne + 1):
            cur_cost = dp[i][j]
            if cur_cost == inf:
                continue
            for da, de in moves:
                ni, nj = i + da, j + de
                if ni > na or nj > ne:
                    continue
                wa = (cum_a[ni] - cum_a[i]) / tot_a
                we = (cum_e[nj] - cum_e[j]) / tot_e
                pos_diff = abs((cum_a[ni] / tot_a) - (cum_e[nj] / tot_e))
                len_diff = abs(wa - we) / max(wa, we, 1e-6)
                merge_pen = 0.08 * (da + de - 2)
                punct_pen = 0.12 if (a_term[ni - 1] != e_term[nj - 1]) else 0.0
                cand = cur_cost + (pos_diff * 2.5) + (len_diff * 0.85) + merge_pen + punct_pen
                if cand < dp[ni][nj]:
                    dp[ni][nj] = cand
                    back[ni][nj] = (i, j)

    if dp[na][ne] == inf:
        return [(_merge_block_group(a_chunk), _merge_block_group(e_chunk))]

    spans = []
    ci, cj = na, ne
    while ci > 0 or cj > 0:
        pi, pj = back[ci][cj]
        spans.append((pi, ci, pj, cj))
        ci, cj = pi, pj
    spans.reverse()
    return [(_merge_block_group(a_chunk[pi:ci]), _merge_block_group(e_chunk[pj:cj])) for pi, ci, pj, cj in spans]


def _make_aligned_entry(seg_id: int, en_p, ar_p):
    btype = _normalize_block_type(en_p) if en_p else _normalize_block_type(ar_p)
    entry = {
        "id": seg_id,
        "block_type": btype,
        "english": (en_p.get("text") if en_p else "[MISSING ENGLISH SOURCE]") or "[MISSING ENGLISH SOURCE]",
        "arabic": (ar_p.get("text") if ar_p else "[MISSING ARABIC TRANSLATION]") or "[MISSING ARABIC TRANSLATION]",
    }
    if btype == "table":
        src_rows = (en_p.get("table_rows") if en_p else None) or []
        ar_rows = (ar_p.get("table_rows") if ar_p else None) or []
        entry["table_rows"] = src_rows
        entry["arabic_table_rows"] = ar_rows
        entry["num_rows"] = len(src_rows) if src_rows else len(ar_rows)
        entry["num_cols"] = max((len(r) for r in (src_rows or ar_rows)), default=0)
        entry["has_merged_cells"] = bool(
            (en_p.get("has_merged_cells") if en_p else False)
            or (ar_p.get("has_merged_cells") if ar_p else False)
        )
        if ar_rows:
            entry["arabic"] = mirror_table_rows_to_text(ar_rows)
        if src_rows:
            entry["english"] = mirror_table_rows_to_text(src_rows)
    return entry


def _partition_arabic_english_blocks(paras):
    sep_idx = next(
        (idx for idx, p in enumerate(paras or []) if DOC_SEPARATOR in str(p.get("text", ""))),
        None,
    )
    if sep_idx is not None:
        arabic_blocks = [p for p in paras[:sep_idx] if str(p.get("text", "")).strip() or p.get("table_rows")]
        english_blocks = [p for p in paras[sep_idx + 1 :] if str(p.get("text", "")).strip() or p.get("table_rows")]
        return arabic_blocks, english_blocks

    arabic_blocks, english_blocks = [], []
    for p in paras or []:
        text = str(p.get("text", "")).strip()
        if (not text and not p.get("table_rows")) or text.startswith("--- Original"):
            continue
        if _block_has_arabic(p):
            arabic_blocks.append(p)
        else:
            english_blocks.append(p)
    return arabic_blocks, english_blocks


def diagnose_alignment(paras) -> dict:
    ar_blocks, en_blocks = _partition_arabic_english_blocks(paras)
    ar_chunks, ar_tables = _split_blocks_by_tables(ar_blocks)
    en_chunks, en_tables = _split_blocks_by_tables(en_blocks)

    ar_cnt, en_cnt = len(ar_blocks), len(en_blocks)
    needs_dp = (ar_cnt > 0 and en_cnt > 0) and (
        len(ar_tables) != len(en_tables)
        or any(len(ac) != len(ec) for ac, ec in zip(ar_chunks, en_chunks))
    )
    warning_ar = ""
    if needs_dp:
        warning_ar = (
            f"تم رصد اختلاف في عدد الأسطر/الفقرات بين العربي ({ar_cnt}) والإنجليزي ({en_cnt}) "
            "— تم تفعيل المحاذاة النسبية الذكية تلقائياً لمنع الانزياح وتسريع التدقيق."
        )
    return {
        "is_aligned": not needs_dp,
        "ar_count": ar_cnt,
        "en_count": en_cnt,
        "ar_tables": len(ar_tables),
        "en_tables": len(en_tables),
        "mismatch_diff": abs(ar_cnt - en_cnt),
        "used_proportional_dp": needs_dp,
        "warning_ar": warning_ar,
    }


def _align_chunk_pair(a_chunk: list, e_chunk: list, seg_id: int) -> tuple[list[dict], int]:
    out = []
    if len(a_chunk) == len(e_chunk):
        for ar_p, en_p in zip(a_chunk, e_chunk):
            out.append(_make_aligned_entry(seg_id, en_p, ar_p))
            seg_id += 1
    elif a_chunk and e_chunk:
        for ar_p, en_p in _align_chunk_proportionally(a_chunk, e_chunk):
            out.append(_make_aligned_entry(seg_id, en_p, ar_p))
            seg_id += 1
    else:
        for j in range(max(len(a_chunk), len(e_chunk))):
            out.append(_make_aligned_entry(
                seg_id,
                e_chunk[j] if j < len(e_chunk) else None,
                a_chunk[j] if j < len(a_chunk) else None,
            ))
            seg_id += 1
    return out, seg_id


def smart_align(paras):
    arabic_blocks, english_blocks = _partition_arabic_english_blocks(paras)
    ar_chunks, ar_tables = _split_blocks_by_tables(arabic_blocks)
    en_chunks, en_tables = _split_blocks_by_tables(english_blocks)

    segments, seg_id = [], 1
    if len(ar_tables) == len(en_tables):
        for idx in range(len(en_chunks)):
            chunk_entries, seg_id = _align_chunk_pair(ar_chunks[idx], en_chunks[idx], seg_id)
            segments.extend(chunk_entries)
            if idx < len(en_tables):
                segments.append(_make_aligned_entry(seg_id, en_tables[idx], ar_tables[idx]))
                seg_id += 1
        return segments

    # Mismatched table counts (e.g., bullets_fallback converted Arabic tables to bullets):
    # Slice non-table Arabic blocks proportionally across English table boundaries so paragraphs never jump across tables.
    flat_ar = [b for ch in ar_chunks for b in ch]
    non_empty_en_indices = [idx for idx, ch in enumerate(en_chunks) if ch]
    ar_slices: list[list] = [[] for _ in en_chunks]

    if flat_ar and non_empty_en_indices:
        en_chunk_weights = [
            sum(max(len(str(b.get("text", "")).strip()), 1) for b in ch)
            for ch in en_chunks
        ]
        tot_en_w = float(max(sum(en_chunk_weights), 1))
        ar_lens = [max(len(str(b.get("text", "")).strip()), 1) for b in flat_ar]
        tot_ar_w = float(max(sum(ar_lens), 1))

        cum_ar = [0]
        for ln in ar_lens:
            cum_ar.append(cum_ar[-1] + ln)

        ar_cursor = 0
        cum_en_w = 0
        last_ne_idx = non_empty_en_indices[-1]
        for pos, c_idx in enumerate(non_empty_en_indices):
            cum_en_w += en_chunk_weights[c_idx]
            if c_idx == last_ne_idx:
                ar_slices[c_idx] = flat_ar[ar_cursor:]
                ar_cursor = len(flat_ar)
            else:
                target_ratio = cum_en_w / tot_en_w
                remaining_chunks = len(non_empty_en_indices) - pos - 1
                max_end = max(ar_cursor, len(flat_ar) - remaining_chunks)
                best_end = ar_cursor
                best_diff = abs((cum_ar[ar_cursor] / tot_ar_w) - target_ratio)
                for cand_end in range(ar_cursor + 1, max_end + 1):
                    diff = abs((cum_ar[cand_end] / tot_ar_w) - target_ratio)
                    if diff <= best_diff:
                        best_diff = diff
                        best_end = cand_end
                    else:
                        break
                if best_end == ar_cursor and ar_cursor < max_end:
                    best_end = ar_cursor + 1
                ar_slices[c_idx] = flat_ar[ar_cursor:best_end]
                ar_cursor = best_end
    elif flat_ar:
        ar_slices[0] = flat_ar

    tbl_cur = 0
    for idx, e_chunk in enumerate(en_chunks):
        chunk_entries, seg_id = _align_chunk_pair(ar_slices[idx], e_chunk, seg_id)
        segments.extend(chunk_entries)
        if idx < len(en_tables):
            ar_t = ar_tables[tbl_cur] if tbl_cur < len(ar_tables) else None
            if ar_t is not None:
                tbl_cur += 1
            segments.append(_make_aligned_entry(seg_id, en_tables[idx], ar_t))
            seg_id += 1

    while tbl_cur < len(ar_tables):
        segments.append(_make_aligned_entry(seg_id, None, ar_tables[tbl_cur]))
        seg_id += 1
        tbl_cur += 1
    return segments


def import_existing_drive_translation(paras, glossary_pairs):
    aligned = smart_align(paras)
    imported = []
    for seg in aligned:
        btype = _normalize_block_type(seg)
        eng_txt = seg.get("english", "")
        ar_txt = seg.get("arabic", "")
        if ar_txt == "[MISSING ARABIC TRANSLATION]":
            ar_txt = ""
        item = {
            "id": seg["id"],
            "block_type": btype,
            "english": eng_txt,
            "arabic_translation": ar_txt,
            "glossary_notes": compute_local_glossary_notes(eng_txt, glossary_pairs),
            "user_arabic": ar_txt,
            "is_approved": False,
        }
        if btype == "table":
            src_rows = seg.get("table_rows") or []
            ar_rows = seg.get("arabic_table_rows") or []
            fitted_ar = _fit_table_rows_to_shape(src_rows, ar_rows) if src_rows else ar_rows
            mirrored = mirror_table_rows_to_text(fitted_ar)
            item.update({
                "table_rows": src_rows,
                "arabic_table_rows": fitted_ar,
                "user_table_rows": [list(r) for r in fitted_ar],
                "num_rows": seg.get("num_rows", len(src_rows)),
                "num_cols": seg.get("num_cols", max((len(r) for r in src_rows), default=0)),
                "has_merged_cells": bool(seg.get("has_merged_cells", False)),
                "arabic_translation": mirrored,
                "user_arabic": mirrored,
            })
        imported.append(item)
    return imported


# ==========================================
# 7. STAGE 0 CONTINUITY BRIEF & BATCHED SURGICAL REPAIR
# ==========================================
def extract_article_brief(
    english_paragraphs,
    models=None,
    api_key=None,
    error_sink=None,
    is_admin: bool = False,
    pinned_provider: str = "",
    failover_sink=None,
) -> str:
    """Lightweight Stage 0 continuity brief (called ONLY when an article spans 2+ batches)."""
    cleaned = [
        str(p).strip()
        for p in (english_paragraphs or [])
        if str(p).strip() and str(p).strip() != "[MISSING ENGLISH SOURCE]"
    ]
    if not cleaned:
        return ""
    sample_words = []
    for p in cleaned:
        sample_words.extend(p.split())
        if len(sample_words) >= 350:
            break
    if len(sample_words) < 120:
        return ""

    excerpt = " ".join(sample_words[:380])
    user_content = (
        "Analyze this opening excerpt from a 12-Step recovery article and produce the continuity brief.\n\n"
        f"<excerpt>\n{excerpt}\n</excerpt>"
    )
    try:
        parsed, _, _ = call_structured_ai(
            role="brief",
            schema_type=ArticleBriefResult,
            system_instruction=BRIEF_SYSTEM_INSTRUCTION,
            user_content=user_content,
            temperature=0.0,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            enforce_arabic_purity=False,
            max_hops=4,
            max_wall_seconds=30.0,
            error_sink=error_sink,
            failover_sink=failover_sink,
        )
        lines = [
            f"- Narrator Gender: {str(parsed.get('narrator_gender', 'neutral_or_impersonal')).strip()}",
            f"- Perspective: {str(parsed.get('speaker_perspective', '')).strip()}" if parsed.get("speaker_perspective") else "",
            f"- Tone & Genre: {str(parsed.get('tone_and_genre', '')).strip()}" if parsed.get("tone_and_genre") else "",
            f"- Key Entities & Pronouns: {str(parsed.get('key_entities_and_pronouns', '')).strip()}" if parsed.get("key_entities_and_pronouns") else "",
        ]
        return "\n".join(ln for ln in lines if ln)
    except Exception as exc:
        _record_error(f"[Brief] {exc}", error_sink)
        return ""


def _repair_flagged_segments_batch(
    flagged_entries: list[dict],
    glossary_pairs,
    article_brief: str = "",
    prev_context: str = "",
    role: str = "pass2",
    is_admin: bool = False,
    pinned_provider: str = "",
    error_sink=None,
    failover_sink=None,
) -> tuple[dict[int, str], str]:
    """Repairs ALL flagged segments in a batch inside ONE single batched surgical repair call (#2)."""
    if not flagged_entries:
        return {}, ""

    expected_ids = [int(e["id"]) for e in flagged_entries]
    combined_en = "\n".join(str(e.get("english", "")) for e in flagged_entries)
    micro_glossary = format_micro_glossary(combined_en, glossary_pairs)
    static_prefix = _compose_static_prefix(article_brief, micro_glossary)
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""

    blocks = []
    for entry in flagged_entries:
        iss_lines = "\n".join(f"- {iss}" for iss in entry.get("issues", []))
        blocks.append(
            f"<segment id=\"{entry['id']}\" type=\"{entry.get('block_type', 'paragraph')}\">\n"
            f"<english_source>\n{entry.get('english', '')}\n</english_source>\n"
            f"<previous_flawed_attempt>\n{entry.get('arabic', '')}\n</previous_flawed_attempt>\n"
            f"<required_fixes>\n{iss_lines}\n</required_fixes>\n"
            f"</segment>"
        )
    user_content = (
        f"{ctx_block}Fix ALL listed quality issues for every segment below while translating every single "
        f"sentence, number, and glossary term faithfully. Return one item per segment ID.\n\n"
        f"<segments>\n" + "\n\n".join(blocks) + "\n</segments>"
    )
    try:
        parsed, model_label, _ = call_structured_ai(
            role=role,
            schema_type=LeanTranslationBatchResult,
            system_instruction=TRANSLATOR_SYSTEM_INSTRUCTION,
            static_prefix=static_prefix,
            user_content=user_content,
            temperature=0.1,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            enforce_arabic_purity=True,
            max_hops=6,
            max_wall_seconds=MAX_SINGLE_WALL_SECONDS,
            error_sink=error_sink,
            failover_sink=failover_sink,
        )
        mapped = _map_batch_items_by_id(
            parsed.get("items", []),
            expected_ids,
            value_predicate=lambda it: bool(_clean_output_text(it.get("arabic_translation", ""))),
        )
        repaired_map = {
            iid: _clean_output_text(item.get("arabic_translation", ""))
            for iid, item in mapped.items()
        }
        return repaired_map, model_label
    except AllProvidersExhaustedError:
        raise
    except Exception as exc:
        _record_error(f"[SurgicalRepair] {exc}", error_sink)
        return {}, ""


# ==========================================
# 8. STRUCTURED TABLE TRANSLATION, POLISH & REVIEW
# ==========================================
def _normalize_review_status(raw_status: str) -> str:
    st_val = str(raw_status or "").strip().lower()
    return st_val if st_val in VALID_REVIEW_STATUSES else "minor_edits"


def _extract_validated_table_rows(parsed_rows_raw, src_rows):
    if not isinstance(parsed_rows_raw, list) or not src_rows:
        return None
    by_rid = {}
    for item in parsed_rows_raw:
        if not isinstance(item, dict):
            continue
        try:
            rid = int(item.get("row_id"))
        except (TypeError, ValueError):
            continue
        cells = item.get("cells")
        if isinstance(cells, list):
            by_rid[rid] = [_clean_output_text(_clean_cell_text(c)) for c in cells]
    if len(by_rid) != len(src_rows):
        return None
    ordered = []
    for r_idx, s_row in enumerate(src_rows):
        if r_idx not in by_rid or len(by_rid[r_idx]) != len(s_row):
            return None
        ordered.append(by_rid[r_idx])
    return ordered


def _translate_table_row_with_ai(
    row_idx: int,
    row_cells: list,
    header_row_en: list,
    header_row_ar: list,
    glossary_pairs,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
    is_admin: bool = False,
    pinned_provider: str = "",
    failover_sink=None,
):
    expected_cols = len(row_cells)
    row_text_joined = " | ".join(_clean_cell_text(c) for c in row_cells)
    micro_glossary = format_micro_glossary(row_text_joined, glossary_pairs)
    static_prefix = _compose_static_prefix(article_brief, micro_glossary)

    ctx_parts = []
    if prev_context:
        ctx_parts.append(prev_context)
    if row_idx > 0 and header_row_en:
        ctx_parts.append(f"Table Header Row (English): {json.dumps(header_row_en, ensure_ascii=False)}")
    if row_idx > 0 and header_row_ar:
        ctx_parts.append(f"Table Header Row (Arabic): {json.dumps(header_row_ar, ensure_ascii=False)}")
    ctx_block = f"<read_only_context>\n" + "\n".join(ctx_parts) + "\n</read_only_context>\n\n" if ctx_parts else ""

    user_content = (
        f"{ctx_block}Translate row #{row_idx} below into Arabic. "
        f"You MUST return EXACTLY {expected_cols} strings in 'cells' matching the exact column order.\n\n"
        f"<source_row>\n{json.dumps(row_cells, ensure_ascii=False)}\n</source_row>"
    )

    ar_row = None
    used_model = ""
    try:
        parsed, m_lbl, _ = call_structured_ai(
            role="pass1",
            schema_type=SingleTableRowResult,
            system_instruction=TABLE_TRANSLATOR_SYSTEM_INSTRUCTION,
            static_prefix=static_prefix,
            user_content=user_content,
            temperature=0.1,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            enforce_arabic_purity=True,
            max_hops=5,
            max_wall_seconds=MAX_SINGLE_WALL_SECONDS,
            error_sink=error_sink,
            failover_sink=failover_sink,
        )
        cells = parsed.get("cells")
        if isinstance(cells, list) and len(cells) == expected_cols:
            ar_row = [_clean_output_text(_clean_cell_text(c)) for c in cells]
            used_model = m_lbl
    except AllProvidersExhaustedError:
        raise
    except Exception as e:
        _record_error(f"[TableRow] {e}", error_sink)

    if ar_row is None:
        ar_row = [""] * expected_cols

    for c_idx, en_cell in enumerate(row_cells):
        en_s = _clean_cell_text(en_cell)
        if not en_s:
            ar_row[c_idx] = ""
            continue
        if not _cell_is_complete(en_s, ar_row[c_idx]):
            col_hdr = header_row_en[c_idx] if header_row_en and c_idx < len(header_row_en) else ""
            cell_ctx = (
                f"Table cell in column '{col_hdr}' (row {row_idx}). Keep concise for table cell."
                if col_hdr else f"Table cell (row {row_idx})."
            )
            if prev_context:
                cell_ctx = f"{prev_context}\n{cell_ctx}"
            cell_res = translate_with_ai(
                en_s,
                glossary_pairs,
                error_sink=error_sink,
                article_brief=article_brief,
                prev_context=cell_ctx,
                auto_polish=False,
                is_admin=is_admin,
                pinned_provider=pinned_provider,
                failover_sink=failover_sink,
                propagate_exhaustion=True,
            )
            c_ar = _clean_output_text(_clean_cell_text(cell_res.get("arabic_translation", "")))
            if c_ar:
                ar_row[c_idx] = c_ar
                if cell_res.get("model_used"):
                    used_model = cell_res["model_used"]
            elif not re.search(r"[a-zA-Z]", en_s):
                ar_row[c_idx] = en_s

    return ar_row, used_model


def _polish_table_with_ai(
    src_rows: list,
    pass1_rows: list,
    glossary_pairs,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
    exclude_model_signature: str = "",
    is_admin: bool = False,
    pinned_provider: str = "",
    failover_sink=None,
):
    if not src_rows or not _table_rows_shape_valid(src_rows, pass1_rows):
        return pass1_rows, "", ""

    combined_eng = mirror_table_rows_to_text(src_rows)
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    static_prefix = _compose_static_prefix(article_brief, micro_glossary)
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""

    src_payload = [{"row_id": r_idx, "cells": r} for r_idx, r in enumerate(src_rows)]
    p1_payload = [{"row_id": r_idx, "cells": r} for r_idx, r in enumerate(pass1_rows)]

    user_content = (
        f"{ctx_block}Audit and polish this Arabic table translation against the English source table.\n"
        f"Return EXACTLY {len(src_rows)} rows with the exact same column count per row.\n\n"
        f"<english_source_table>\n{json.dumps(src_payload, ensure_ascii=False)}\n</english_source_table>\n\n"
        f"<pass1_arabic_table>\n{json.dumps(p1_payload, ensure_ascii=False)}\n</pass1_arabic_table>"
    )

    try:
        parsed, m_lbl, _ = call_structured_ai(
            role="pass2",
            schema_type=TablePolishResult,
            system_instruction=TABLE_POLISH_SYSTEM_INSTRUCTION,
            static_prefix=static_prefix,
            user_content=user_content,
            temperature=0.1,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            exclude_model_signature=exclude_model_signature,
            enforce_arabic_purity=True,
            max_hops=6,
            max_wall_seconds=MAX_SINGLE_WALL_SECONDS,
            error_sink=error_sink,
            failover_sink=failover_sink,
        )
        pol_rows = _extract_validated_table_rows(parsed.get("rows"), src_rows)
        if pol_rows is not None:
            safe_rows = []
            for s_row, p1_row, p2_row in zip(src_rows, pass1_rows, pol_rows):
                safe_rows.append([
                    "" if not _clean_cell_text(en_c) else _clean_cell_text(_safe_select_polished(en_c, p1_c, p2_c, glossary_pairs))
                    for en_c, p1_c, p2_c in zip(s_row, p1_row, p2_row)
                ])
            return safe_rows, str(parsed.get("audit_notes", "")).strip(), m_lbl
    except AllProvidersExhaustedError:
        raise
    except Exception as e:
        _record_error(f"[TablePolish] {e}", error_sink)

    return pass1_rows, "", ""


def translate_table_with_ai(
    table_rows: list,
    glossary_pairs,
    models=None,
    api_key=None,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
    auto_polish: bool = True,
    is_admin: bool = False,
    pinned_provider: str = "",
    failover_sink=None,
):
    src_rows = [[_clean_cell_text(c) for c in (r if isinstance(r, list) else [r])] for r in (table_rows or [])]
    if not src_rows:
        return {
            "table_rows": [],
            "arabic_table_rows": [],
            "user_table_rows": [],
            "user_arabic": "",
            "glossary_notes": "None",
            "model_used": "",
            "audit_notes": "",
        }

    combined_eng = mirror_table_rows_to_text(src_rows)
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    local_notes = compute_local_glossary_notes(combined_eng, glossary_pairs)
    static_prefix = _compose_static_prefix(article_brief, micro_glossary)
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""

    src_payload = [{"row_id": r_idx, "cells": r} for r_idx, r in enumerate(src_rows)]
    col_counts_desc = ", ".join(f"row {idx}: {len(r)} cells" for idx, r in enumerate(src_rows))
    user_content = (
        f"{ctx_block}Translate the entire table below into natural Arabic.\n"
        f"MANDATORY STRUCTURE: Return EXACTLY {len(src_rows)} rows with row_id 0..{len(src_rows) - 1} "
        f"and exact cell counts ({col_counts_desc}).\n\n"
        f"<source_table>\n{json.dumps(src_payload, ensure_ascii=False)}\n</source_table>"
    )

    ar_rows = None
    used_model = ""
    pass1_sig = ""
    try:
        parsed, m_lbl, sig = call_structured_ai(
            role="pass1",
            schema_type=TableTranslationResult,
            system_instruction=TABLE_TRANSLATOR_SYSTEM_INSTRUCTION,
            static_prefix=static_prefix,
            user_content=user_content,
            temperature=0.1,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            enforce_arabic_purity=True,
            max_hops=6,
            max_wall_seconds=MAX_SINGLE_WALL_SECONDS,
            error_sink=error_sink,
            failover_sink=failover_sink,
        )
        validated = _extract_validated_table_rows(parsed.get("rows"), src_rows)
        if validated is not None:
            ar_rows, used_model, pass1_sig = validated, m_lbl, sig
    except AllProvidersExhaustedError as exc:
        _record_error(str(exc), error_sink)
        empty_rows = [["" for _ in r] for r in src_rows]
        return {
            "table_rows": src_rows,
            "arabic_table_rows": empty_rows,
            "user_table_rows": [list(r) for r in empty_rows],
            "user_arabic": "",
            "glossary_notes": "⚠ Error",
            "model_used": "",
            "audit_notes": "",
        }
    except Exception as e:
        _record_error(f"[Table] {e}", error_sink)

    if ar_rows is None or not _table_rows_all_complete(src_rows, ar_rows):
        if ar_rows is None:
            ar_rows = [["" for _ in r] for r in src_rows]
        header_en = src_rows[0] if src_rows else []
        for r_idx, s_row in enumerate(src_rows):
            header_ar = ar_rows[0] if (r_idx > 0 and ar_rows) else []
            row_ok = len(ar_rows[r_idx]) == len(s_row) and all(
                _cell_is_complete(en_c, ar_c) for en_c, ar_c in zip(s_row, ar_rows[r_idx])
            )
            if not row_ok:
                try:
                    fixed_row, m_row = _translate_table_row_with_ai(
                        row_idx=r_idx,
                        row_cells=s_row,
                        header_row_en=header_en,
                        header_row_ar=header_ar,
                        glossary_pairs=glossary_pairs,
                        error_sink=error_sink,
                        article_brief=article_brief,
                        prev_context=prev_context,
                        is_admin=is_admin,
                        pinned_provider=pinned_provider,
                        failover_sink=failover_sink,
                    )
                    ar_rows[r_idx] = fixed_row
                    if m_row:
                        used_model = m_row
                except AllProvidersExhaustedError as exc:
                    _record_error(str(exc), error_sink)
                    break

    audit_notes = ""
    if auto_polish and _table_rows_shape_valid(src_rows, ar_rows) and _table_rows_all_complete(src_rows, ar_rows):
        try:
            pol_rows, pol_notes, pol_model = _polish_table_with_ai(
                src_rows=src_rows,
                pass1_rows=ar_rows,
                glossary_pairs=glossary_pairs,
                error_sink=error_sink,
                article_brief=article_brief,
                prev_context=prev_context,
                exclude_model_signature=pass1_sig,
                is_admin=is_admin,
                pinned_provider=pinned_provider,
                failover_sink=failover_sink,
            )
            if _table_rows_shape_valid(src_rows, pol_rows):
                ar_rows, audit_notes = pol_rows, pol_notes
                if pol_model:
                    used_model = pol_model
        except AllProvidersExhaustedError as exc:
            _record_error(str(exc), error_sink)

    mirrored_ar = mirror_table_rows_to_text(ar_rows)
    if not _table_rows_all_complete(src_rows, ar_rows):
        local_notes = "⚠ Error" if not mirrored_ar else local_notes

    return {
        "table_rows": src_rows,
        "arabic_table_rows": ar_rows,
        "user_table_rows": [list(r) for r in ar_rows],
        "user_arabic": mirrored_ar,
        "glossary_notes": local_notes,
        "model_used": used_model,
        "audit_notes": audit_notes,
    }


def review_table_with_ai(
    src_rows: list,
    orig_ar_rows: list,
    glossary_pairs,
    models=None,
    api_key=None,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
    is_admin: bool = False,
    pinned_provider: str = "",
    failover_sink=None,
):
    clean_src = [[_clean_cell_text(c) for c in (r if isinstance(r, list) else [r])] for r in (src_rows or [])]
    clean_orig = _fit_table_rows_to_shape(clean_src, orig_ar_rows)
    if not clean_src:
        return {
            "status": "perfect",
            "original_table_rows": [],
            "suggested_table_rows": [],
            "user_table_rows": [],
            "reasoning": "",
            "model_used": "",
        }

    if not _table_rows_all_complete(clean_src, clean_orig):
        tr_fill = translate_table_with_ai(
            clean_src,
            glossary_pairs,
            error_sink=error_sink,
            article_brief=article_brief,
            prev_context=prev_context,
            auto_polish=False,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            failover_sink=failover_sink,
        )
        filled_rows = tr_fill.get("user_table_rows") or []
        if _table_rows_shape_valid(clean_src, filled_rows):
            for r_idx in range(len(clean_src)):
                for c_idx in range(len(clean_src[r_idx])):
                    if not _cell_is_complete(clean_src[r_idx][c_idx], clean_orig[r_idx][c_idx]):
                        clean_orig[r_idx][c_idx] = filled_rows[r_idx][c_idx]

    combined_eng = mirror_table_rows_to_text(clean_src)
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    static_prefix = _compose_static_prefix(article_brief, micro_glossary)
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""

    src_payload = [{"row_id": r_idx, "cells": r} for r_idx, r in enumerate(clean_src)]
    orig_payload = [{"row_id": r_idx, "cells": r} for r_idx, r in enumerate(clean_orig)]
    user_content = (
        f"{ctx_block}Review this Arabic table translation against its English source table.\n"
        f"MANDATORY: Return EXACTLY {len(clean_src)} rows matching the exact source row_id and column counts.\n\n"
        f"<english_source_table>\n{json.dumps(src_payload, ensure_ascii=False)}\n</english_source_table>\n\n"
        f"<original_arabic_table>\n{json.dumps(orig_payload, ensure_ascii=False)}\n</original_arabic_table>"
    )

    try:
        parsed, m_lbl, _ = call_structured_ai(
            role="review",
            schema_type=TableReviewResult,
            system_instruction=TABLE_REVIEWER_SYSTEM_INSTRUCTION,
            static_prefix=static_prefix,
            user_content=user_content,
            temperature=0.1,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            enforce_arabic_purity=True,
            max_hops=6,
            max_wall_seconds=MAX_SINGLE_WALL_SECONDS,
            error_sink=error_sink,
            failover_sink=failover_sink,
        )
        sug_rows = _extract_validated_table_rows(parsed.get("rows"), clean_src)
        if sug_rows is not None:
            status = _normalize_review_status(parsed.get("status", "minor_edits"))
            reasoning = str(parsed.get("reasoning", "")).strip()
            if status == "perfect":
                sug_rows = [list(r) for r in clean_orig]
            else:
                sug_rows = [
                    [
                        "" if not _clean_cell_text(en_c) else _clean_cell_text(_safe_select_polished(en_c, o_c, sg_c, glossary_pairs))
                        for en_c, o_c, sg_c in zip(s_row, o_row, sg_row)
                    ]
                    for s_row, o_row, sg_row in zip(clean_src, clean_orig, sug_rows)
                ]
            return {
                "status": status,
                "original_table_rows": clean_orig,
                "suggested_table_rows": sug_rows,
                "user_table_rows": [list(r) for r in sug_rows],
                "reasoning": reasoning,
                "model_used": m_lbl,
            }
    except AllProvidersExhaustedError as exc:
        _record_error(str(exc), error_sink)
        return {
            "status": "major_rewrite",
            "original_table_rows": clean_orig,
            "suggested_table_rows": [list(r) for r in clean_orig],
            "user_table_rows": [list(r) for r in clean_orig],
            "reasoning": "⚠ Error",
            "model_used": "",
        }
    except Exception as e:
        _record_error(f"[TableReview] {e}", error_sink)

    try:
        pol_rows, pol_notes, pol_model = _polish_table_with_ai(
            src_rows=clean_src,
            pass1_rows=clean_orig,
            glossary_pairs=glossary_pairs,
            error_sink=error_sink,
            article_brief=article_brief,
            prev_context=prev_context,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            failover_sink=failover_sink,
        )
        if _table_rows_shape_valid(clean_src, pol_rows):
            any_changed = pol_rows != clean_orig
            return {
                "status": "minor_edits" if any_changed else "perfect",
                "original_table_rows": clean_orig,
                "suggested_table_rows": pol_rows,
                "user_table_rows": [list(r) for r in pol_rows],
                "reasoning": pol_notes or ("تم تدقيق خلايا الجدول آلياً." if any_changed else "ترجمة الجدول دقيقة ومطابقة."),
                "model_used": pol_model,
            }
    except AllProvidersExhaustedError as exc:
        _record_error(str(exc), error_sink)

    return {
        "status": "major_rewrite",
        "original_table_rows": clean_orig,
        "suggested_table_rows": [list(r) for r in clean_orig],
        "user_table_rows": [list(r) for r in clean_orig],
        "reasoning": "⚠ Error",
        "model_used": "",
    }


# ==========================================
# 9. SINGLE-SEGMENT TRANSLATION, POLISH & REVIEW
# ==========================================
def _polish_single_with_ai(
    english: str,
    draft_arabic: str,
    glossary_pairs,
    models=None,
    api_key=None,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
    system_instruction_override: str = None,
    exclude_model_signature: str = "",
    is_admin: bool = False,
    pinned_provider: str = "",
    failover_sink=None,
):
    if not draft_arabic.strip():
        return {"polished_arabic": draft_arabic, "audit_notes": "", "model_used": ""}

    micro_glossary = format_micro_glossary(english, glossary_pairs)
    static_prefix = _compose_static_prefix(article_brief, micro_glossary)
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""
    user_content = (
        f"{ctx_block}Audit and polish this Arabic translation against its English source:\n\n"
        f"<english_source>\n{english}\n</english_source>\n\n"
        f"<pass1_arabic_draft>\n{draft_arabic}\n</pass1_arabic_draft>"
    )
    sys_inst = system_instruction_override or AUTO_POLISH_SYSTEM_INSTRUCTION

    try:
        parsed, m_lbl, _ = call_structured_ai(
            role="pass2",
            schema_type=PolishSingleResult,
            system_instruction=sys_inst,
            static_prefix=static_prefix,
            user_content=user_content,
            temperature=0.1,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            exclude_model_signature=exclude_model_signature,
            enforce_arabic_purity=True,
            max_hops=6,
            max_wall_seconds=MAX_SINGLE_WALL_SECONDS,
            error_sink=error_sink,
            failover_sink=failover_sink,
        )
        pol_out = _clean_output_text(parsed.get("polished_arabic", ""))
        if pol_out:
            return {
                "polished_arabic": pol_out,
                "audit_notes": str(parsed.get("audit_notes", "")).strip(),
                "model_used": m_lbl,
            }
    except AllProvidersExhaustedError as exc:
        _record_error(str(exc), error_sink)
    except Exception as e:
        _record_error(f"[Polish] {e}", error_sink)

    return {"polished_arabic": draft_arabic, "audit_notes": "", "model_used": ""}


def translate_with_ai(
    english: str,
    glossary_pairs,
    models=None,
    api_key=None,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
    auto_polish: bool = False,
    repair_issues=None,
    previous_draft: str = "",
    block_type: str = "paragraph",
    is_admin: bool = False,
    pinned_provider: str = "",
    failover_sink=None,
    propagate_exhaustion: bool = False,
):
    micro_glossary = format_micro_glossary(english, glossary_pairs)
    local_notes = compute_local_glossary_notes(english, glossary_pairs)
    static_prefix = _compose_static_prefix(article_brief, micro_glossary)
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""

    repair_block = ""
    if repair_issues:
        issue_lines = "\n".join(f"- {iss}" for iss in repair_issues)
        repair_block = (
            "<quality_correction_required>\n"
            f"A previous attempt failed automated quality checks:\n{issue_lines}\n"
            "Fix ALL listed issues completely while translating every single sentence faithfully.\n"
            "</quality_correction_required>\n\n"
        )
        if previous_draft:
            repair_block += f"<previous_flawed_attempt>\n{previous_draft}\n</previous_flawed_attempt>\n\n"

    type_attr = f' type="{block_type}"' if block_type and block_type != "paragraph" else ""
    user_content = (
        f"{ctx_block}{repair_block}"
        f"Translate the following English block completely into natural Arabic:\n\n"
        f"<source{type_attr}>\n{english}\n</source>"
    )

    try:
        parsed, used_model, pass1_sig = call_structured_ai(
            role="pass2" if repair_issues else "pass1",
            schema_type=LeanTranslationResult,
            system_instruction=TRANSLATOR_SYSTEM_INSTRUCTION,
            static_prefix=static_prefix,
            user_content=user_content,
            temperature=0.1,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            enforce_arabic_purity=True,
            max_hops=6,
            max_wall_seconds=MAX_SINGLE_WALL_SECONDS,
            error_sink=error_sink,
            failover_sink=failover_sink,
        )
        ar_out = _clean_output_text(parsed.get("arabic_translation", ""))
    except AllProvidersExhaustedError as exc:
        if propagate_exhaustion:
            raise
        _record_error(str(exc), error_sink)
        return {"arabic_translation": "", "glossary_notes": "⚠ Error", "model_used": "", "audit_notes": ""}
    except Exception as e:
        _record_error(f"[Translate] {e}", error_sink)
        return {"arabic_translation": "", "glossary_notes": "⚠ Error", "model_used": "", "audit_notes": ""}

    if not ar_out:
        return {"arabic_translation": "", "glossary_notes": "⚠ Error", "model_used": "", "audit_notes": ""}

    audit_notes = ""
    if auto_polish and not repair_issues:
        pol = _polish_single_with_ai(
            english,
            ar_out,
            glossary_pairs,
            error_sink=error_sink,
            article_brief=article_brief,
            prev_context=prev_context,
            exclude_model_signature=pass1_sig,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            failover_sink=failover_sink,
        )
        selected = _safe_select_polished(english, ar_out, pol.get("polished_arabic", ""), glossary_pairs)
        if selected != ar_out or pol.get("audit_notes"):
            audit_notes = pol.get("audit_notes", "")
        ar_out = selected
        if pol.get("model_used"):
            used_model = pol["model_used"]

    if not repair_issues:
        issues = _inspect_translation_issues(english, ar_out, glossary_pairs)
        if issues:
            repaired = translate_with_ai(
                english,
                glossary_pairs,
                error_sink=error_sink,
                article_brief=article_brief,
                prev_context=prev_context,
                auto_polish=False,
                repair_issues=issues,
                previous_draft=ar_out,
                block_type=block_type,
                is_admin=is_admin,
                pinned_provider=pinned_provider,
                failover_sink=failover_sink,
                propagate_exhaustion=propagate_exhaustion,
            )
            rep_ar = _clean_output_text(repaired.get("arabic_translation", ""))
            if rep_ar:
                new_issues = _inspect_translation_issues(english, rep_ar, glossary_pairs)
                if len(new_issues) < len(issues) or (
                    "translation_looks_truncated_or_summarized" in issues and len(rep_ar) > len(ar_out)
                ):
                    ar_out = rep_ar
                    if repaired.get("model_used"):
                        used_model = repaired["model_used"]

    return {
        "arabic_translation": ar_out,
        "glossary_notes": local_notes,
        "model_used": used_model,
        "audit_notes": audit_notes,
    }


def review_with_ai(
    english: str,
    arabic: str,
    glossary_pairs,
    models=None,
    api_key=None,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
    is_admin: bool = False,
    pinned_provider: str = "",
    failover_sink=None,
    propagate_exhaustion: bool = False,
):
    micro_glossary = format_micro_glossary(english, glossary_pairs)
    static_prefix = _compose_static_prefix(article_brief, micro_glossary)
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""
    user_content = (
        f"{ctx_block}Review this translation pair:\n\n"
        f"<english_source>\n{english}\n</english_source>\n\n"
        f"<original_arabic>\n{arabic}\n</original_arabic>"
    )

    try:
        parsed, m_lbl, _ = call_structured_ai(
            role="review",
            schema_type=ReviewResult,
            system_instruction=REVIEWER_SYSTEM_INSTRUCTION,
            static_prefix=static_prefix,
            user_content=user_content,
            temperature=0.1,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            enforce_arabic_purity=True,
            max_hops=4,
            max_wall_seconds=MAX_SINGLE_REVIEW_SECONDS,
            error_sink=error_sink,
            failover_sink=failover_sink,
        )
        sug_out = _clean_output_text(parsed.get("suggested_arabic", ""))
        status = _normalize_review_status(parsed.get("status", "minor_edits"))
        if sug_out:
            if status == "perfect" and arabic.strip():
                sug_out = arabic.strip()
            elif _is_review_suggestion_bad(english, arabic, sug_out) and arabic.strip():
                return {
                    "status": "minor_edits",
                    "suggested_arabic": arabic.strip(),
                    "reasoning": "⚠️ تم الإبقاء على النص العربي الأصلي لحماية اكتمال المعنى (يُرجى مراجعة تطابق هذه الفقرة يدوياً).",
                    "model_used": m_lbl,
                }
            return {
                "status": status,
                "suggested_arabic": sug_out,
                "reasoning": str(parsed.get("reasoning", "")).strip(),
                "model_used": m_lbl,
            }
    except AllProvidersExhaustedError as exc:
        if propagate_exhaustion:
            raise
        _record_error(str(exc), error_sink)
    except Exception as e:
        _record_error(f"[Review] {e}", error_sink)

    return {"status": "major_rewrite", "suggested_arabic": arabic, "reasoning": "⚠ Error", "model_used": ""}


# ==========================================
# 10. UNIFIED BATCH TRANSLATE, POLISH & REVIEW (CO-PACKAGED TABLES + BINARY SPLIT)
# ==========================================
def _translate_unified_batch_pass1(
    batch_blocks: list[dict],
    glossary_pairs,
    article_brief: str = "",
    prev_context: str = "",
    is_admin: bool = False,
    pinned_provider: str = "",
    error_sink=None,
    failover_sink=None,
    split_depth: int = 0,
) -> tuple[list[dict], str, str]:
    text_blocks = [b for b in batch_blocks if _normalize_block_type(b) != "table"]
    small_tables = [b for b in batch_blocks if _normalize_block_type(b) == "table"]
    expected_text_ids = [int(b["id"]) for b in text_blocks]

    combined_parts = [str(b.get("text") or b.get("english") or "") for b in text_blocks]
    for tb in small_tables:
        combined_parts.append(mirror_table_rows_to_text(tb.get("table_rows") or []))
    static_prefix = _compose_static_prefix(article_brief, format_micro_glossary("\n".join(combined_parts), glossary_pairs))
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""

    text_payload = "\n\n".join(
        f"<segment id=\"{b['id']}\" type=\"{_normalize_block_type(b)}\">\n{b.get('text') or b.get('english', '')}\n</segment>"
        for b in text_blocks
    )
    table_payload = ""
    if small_tables:
        tbl_chunks = []
        for tb in small_tables:
            src_rows = tb.get("table_rows") or []
            row_objs = [{"row_id": r_i, "cells": r} for r_i, r in enumerate(src_rows)]
            tbl_chunks.append(
                f"<table table_id=\"{tb['id']}\" rows=\"{len(src_rows)}\" cols=\"{max((len(r) for r in src_rows), default=0)}\">\n"
                f"{json.dumps(row_objs, ensure_ascii=False)}\n</table>"
            )
        table_payload = (
            "\n\nAlso translate every co-packaged table below into 'tables', preserving exact table_id, "
            "0-based row_id, and exact cell counts:\n\n<tables>\n" + "\n\n".join(tbl_chunks) + "\n</tables>"
        )

    user_content = (
        f"{ctx_block}Translate every segment inside <segments> completely into natural Arabic. "
        f"Return one item per segment ID.\n\n<segments>\n{text_payload}\n</segments>{table_payload}"
    )
    schema_cls = UnifiedTranslationBatchResult if small_tables else LeanTranslationBatchResult

    by_id: dict[int, str] = {}
    tables_by_id: dict[int, list] = {}
    used_model = ""
    used_sig = ""
    trigger_split = False

    if text_blocks or small_tables:
        try:
            parsed, m_lbl, sig = call_structured_ai(
                role="pass1",
                schema_type=schema_cls,
                system_instruction=TRANSLATOR_SYSTEM_INSTRUCTION,
                static_prefix=static_prefix,
                user_content=user_content,
                temperature=0.1,
                is_admin=is_admin,
                pinned_provider=pinned_provider,
                enforce_arabic_purity=True,
                max_hops=8,
                max_wall_seconds=MAX_BATCH_WALL_SECONDS,
                error_sink=error_sink,
                failover_sink=failover_sink,
            )
            used_model, used_sig = m_lbl, sig
            mapped_items = _map_batch_items_by_id(
                parsed.get("items", []),
                expected_text_ids,
                value_predicate=lambda it: bool(_clean_output_text(it.get("arabic_translation", ""))),
            )
            for iid, item in mapped_items.items():
                by_id[iid] = _clean_output_text(item.get("arabic_translation", ""))

            for t_out in parsed.get("tables", []):
                if isinstance(t_out, dict):
                    try:
                        tid = int(t_out.get("table_id"))
                    except (TypeError, ValueError):
                        continue
                    tables_by_id[tid] = t_out.get("rows") or []

            if text_blocks:
                dropped_ratio = 1.0 - (len(by_id) / float(len(text_blocks)))
                if dropped_ratio > MAX_DROPPED_ID_RATIO and len(batch_blocks) >= 2 and split_depth < MAX_BINARY_SPLIT_DEPTH:
                    trigger_split = True
        except TruncatedOutputError:
            if len(batch_blocks) >= 2 and split_depth < MAX_BINARY_SPLIT_DEPTH:
                trigger_split = True
            else:
                _record_error("[Pass1] Output truncated on minimal batch.", error_sink)
        except AllProvidersExhaustedError:
            raise
        except Exception as e:
            _record_error(f"[Pass1Batch] {e}", error_sink)

    if trigger_split:
        mid = len(batch_blocks) // 2
        left_out, left_m, left_sig = _translate_unified_batch_pass1(
            batch_blocks[:mid], glossary_pairs, article_brief=article_brief, prev_context=prev_context,
            is_admin=is_admin, pinned_provider=pinned_provider, error_sink=error_sink,
            failover_sink=failover_sink, split_depth=split_depth + 1,
        )
        left_tail = _extract_tail_context(left_out[-1].get("arabic_translation", "")) if left_out else ""
        right_ctx = f"{prev_context}\nImmediately Preceding Arabic Translation: {left_tail}".strip() if left_tail else prev_context
        right_out, right_m, right_sig = _translate_unified_batch_pass1(
            batch_blocks[mid:], glossary_pairs, article_brief=article_brief, prev_context=right_ctx,
            is_admin=is_admin, pinned_provider=pinned_provider, error_sink=error_sink,
            failover_sink=failover_sink, split_depth=split_depth + 1,
        )
        return left_out + right_out, (right_m or left_m), (right_sig or left_sig)

    results_by_id: dict[int, dict] = {}
    missing_for_repair = []
    for b in text_blocks:
        bid = int(b["id"])
        eng_text = str(b.get("text") or b.get("english") or "")
        btype = _normalize_block_type(b)
        ar_val = by_id.get(bid, "")
        if not ar_val or _looks_truncated(eng_text, ar_val):
            missing_for_repair.append({
                "id": bid, "block_type": btype, "english": eng_text, "arabic": ar_val,
                "issues": ["missing_or_truncated_arabic_translation"],
            })
        results_by_id[bid] = {
            "id": bid,
            "block_type": btype,
            "english": eng_text,
            "arabic_translation": ar_val,
            "glossary_notes": compute_local_glossary_notes(eng_text, glossary_pairs) if ar_val else "⚠ Error",
            "user_arabic": ar_val,
            "is_approved": False,
            "model_used": used_model,
        }

    if missing_for_repair:
        try:
            rep_map, rep_m = _repair_flagged_segments_batch(
                missing_for_repair, glossary_pairs, article_brief=article_brief, prev_context=prev_context,
                role="pass1", is_admin=is_admin, pinned_provider=pinned_provider,
                error_sink=error_sink, failover_sink=failover_sink,
            )
            if rep_m:
                used_model = rep_m
            for entry in missing_for_repair:
                bid = entry["id"]
                cand_ar = rep_map.get(bid, "")
                if cand_ar and len(cand_ar) >= len(results_by_id[bid]["arabic_translation"]):
                    results_by_id[bid]["arabic_translation"] = cand_ar
                    results_by_id[bid]["user_arabic"] = cand_ar
                    results_by_id[bid]["glossary_notes"] = compute_local_glossary_notes(entry["english"], glossary_pairs)
                    results_by_id[bid]["model_used"] = rep_m or used_model
        except AllProvidersExhaustedError:
            pass

    for tb in small_tables:
        tid = int(tb["id"])
        src_rows = tb.get("table_rows") or []
        validated_rows = _extract_validated_table_rows(tables_by_id.get(tid), src_rows)
        if validated_rows is not None and _table_rows_all_complete(src_rows, validated_rows):
            mirrored = mirror_table_rows_to_text(validated_rows)
            results_by_id[tid] = {
                "id": tid,
                "block_type": "table",
                "english": tb.get("text") or mirror_table_rows_to_text(src_rows),
                "table_rows": src_rows,
                "arabic_table_rows": validated_rows,
                "user_table_rows": [list(r) for r in validated_rows],
                "num_rows": tb.get("num_rows", len(src_rows)),
                "num_cols": tb.get("num_cols", max((len(r) for r in src_rows), default=0)),
                "has_merged_cells": bool(tb.get("has_merged_cells", False)),
                "arabic_translation": mirrored,
                "user_arabic": mirrored,
                "glossary_notes": compute_local_glossary_notes(mirror_table_rows_to_text(src_rows), glossary_pairs),
                "is_approved": False,
                "model_used": used_model,
            }
        else:
            t_res = translate_table_with_ai(
                src_rows, glossary_pairs, error_sink=error_sink, article_brief=article_brief,
                prev_context=prev_context, auto_polish=False, is_admin=is_admin,
                pinned_provider=pinned_provider, failover_sink=failover_sink,
            )
            ar_rows = t_res.get("user_table_rows") or []
            mirrored = t_res.get("user_arabic", "")
            if t_res.get("model_used"):
                used_model = t_res["model_used"]
            results_by_id[tid] = {
                "id": tid,
                "block_type": "table",
                "english": tb.get("text") or mirror_table_rows_to_text(src_rows),
                "table_rows": src_rows,
                "arabic_table_rows": t_res.get("arabic_table_rows") or ar_rows,
                "user_table_rows": ar_rows,
                "num_rows": tb.get("num_rows", len(src_rows)),
                "num_cols": tb.get("num_cols", max((len(r) for r in src_rows), default=0)),
                "has_merged_cells": bool(tb.get("has_merged_cells", False)),
                "arabic_translation": mirrored,
                "user_arabic": mirrored,
                "glossary_notes": t_res.get("glossary_notes", "None"),
                "is_approved": False,
                "model_used": t_res.get("model_used", used_model),
            }

    return [results_by_id[int(b["id"])] for b in batch_blocks if int(b["id"]) in results_by_id], used_model, used_sig


def _polish_unified_batch_pass2(
    pass1_segments: list[dict],
    glossary_pairs,
    article_brief: str = "",
    prev_context: str = "",
    exclude_model_signature: str = "",
    system_instruction_override: str = None,
    is_admin: bool = False,
    pinned_provider: str = "",
    error_sink=None,
    failover_sink=None,
    split_depth: int = 0,
    propagate_exhaustion: bool = False,
) -> tuple[list[dict], str]:
    if not pass1_segments:
        return [], ""

    text_segs = [s for s in pass1_segments if _normalize_block_type(s) != "table"]
    small_tables = [s for s in pass1_segments if _normalize_block_type(s) == "table"]
    expected_text_ids = [int(s["id"]) for s in text_segs]

    combined_parts = [str(s.get("english", "")) for s in text_segs]
    for tb in small_tables:
        combined_parts.append(mirror_table_rows_to_text(tb.get("table_rows") or []))
    static_prefix = _compose_static_prefix(article_brief, format_micro_glossary("\n".join(combined_parts), glossary_pairs))
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""

    text_payload = "\n\n".join(
        f"<segment id=\"{s['id']}\" type=\"{_normalize_block_type(s)}\">\n"
        f"<english_source>\n{s.get('english', '')}\n</english_source>\n"
        f"<pass1_arabic_draft>\n{s.get('arabic_translation', '')}\n</pass1_arabic_draft>\n"
        f"</segment>"
        for s in text_segs
    )
    table_payload = ""
    if small_tables:
        t_parts = []
        for tb in small_tables:
            src_rows = tb.get("table_rows") or []
            p1_rows = tb.get("user_table_rows") or tb.get("arabic_table_rows") or []
            s_obj = [{"row_id": r_i, "cells": r} for r_i, r in enumerate(src_rows)]
            p_obj = [{"row_id": r_i, "cells": r} for r_i, r in enumerate(p1_rows)]
            t_parts.append(
                f"<table table_id=\"{tb['id']}\">\n"
                f"<english_source_table>\n{json.dumps(s_obj, ensure_ascii=False)}\n</english_source_table>\n"
                f"<pass1_arabic_table>\n{json.dumps(p_obj, ensure_ascii=False)}\n</pass1_arabic_table>\n</table>"
            )
        table_payload = (
            "\n\nAlso audit and polish every co-packaged table below into 'tables', preserving exact "
            "table_id, 0-based row_id, and exact cell counts:\n\n<tables>\n" + "\n\n".join(t_parts) + "\n</tables>"
        )

    user_content = (
        f"{ctx_block}Audit and polish every segment below. Return one item per segment ID.\n\n"
        f"<segments>\n{text_payload}\n</segments>{table_payload}"
    )
    schema_cls = UnifiedPolishBatchResult if small_tables else PolishBatchResult
    sys_inst = system_instruction_override or AUTO_POLISH_SYSTEM_INSTRUCTION

    by_id: dict[int, str] = {}
    notes_by_id: dict[int, str] = {}
    tables_by_id: dict[int, dict] = {}
    used_model = ""
    trigger_split = False

    try:
        parsed, m_lbl, _ = call_structured_ai(
            role="pass2",
            schema_type=schema_cls,
            system_instruction=sys_inst,
            static_prefix=static_prefix,
            user_content=user_content,
            temperature=0.1,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            exclude_model_signature=exclude_model_signature,
            enforce_arabic_purity=True,
            max_hops=8,
            max_wall_seconds=MAX_BATCH_WALL_SECONDS,
            error_sink=error_sink,
            failover_sink=failover_sink,
        )
        used_model = m_lbl
        mapped_items = _map_batch_items_by_id(
            parsed.get("items", []),
            expected_text_ids,
            value_predicate=lambda it: bool(_clean_output_text(it.get("polished_arabic", ""))),
        )
        for iid, item in mapped_items.items():
            by_id[iid] = _clean_output_text(item.get("polished_arabic", ""))
            notes_by_id[iid] = str(item.get("audit_notes", "")).strip()

        for t_out in parsed.get("tables", []):
            if isinstance(t_out, dict):
                try:
                    tid = int(t_out.get("table_id"))
                except (TypeError, ValueError):
                    continue
                tables_by_id[tid] = t_out

        if text_segs:
            dropped_ratio = 1.0 - (len(by_id) / float(len(text_segs)))
            if dropped_ratio > MAX_DROPPED_ID_RATIO and len(pass1_segments) >= 2 and split_depth < MAX_BINARY_SPLIT_DEPTH:
                trigger_split = True
    except TruncatedOutputError:
        if len(pass1_segments) >= 2 and split_depth < MAX_BINARY_SPLIT_DEPTH:
            trigger_split = True
        else:
            _record_error("[Pass2] Output truncated on minimal batch.", error_sink)
    except AllProvidersExhaustedError as exc:
        if propagate_exhaustion:
            raise
        _record_error(str(exc), error_sink)
        return pass1_segments, ""
    except Exception as e:
        _record_error(f"[Pass2Batch] {e}", error_sink)

    if trigger_split:
        mid = len(pass1_segments) // 2
        left_out, left_m = _polish_unified_batch_pass2(
            pass1_segments[:mid], glossary_pairs, article_brief=article_brief, prev_context=prev_context,
            exclude_model_signature=exclude_model_signature, system_instruction_override=system_instruction_override,
            is_admin=is_admin, pinned_provider=pinned_provider, error_sink=error_sink,
            failover_sink=failover_sink, split_depth=split_depth + 1,
            propagate_exhaustion=propagate_exhaustion,
        )
        left_tail = _extract_tail_context(left_out[-1].get("arabic_translation", "")) if left_out else ""
        right_ctx = f"{prev_context}\nImmediately Preceding Arabic Translation: {left_tail}".strip() if left_tail else prev_context
        right_out, right_m = _polish_unified_batch_pass2(
            pass1_segments[mid:], glossary_pairs, article_brief=article_brief, prev_context=right_ctx,
            exclude_model_signature=exclude_model_signature, system_instruction_override=system_instruction_override,
            is_admin=is_admin, pinned_provider=pinned_provider, error_sink=error_sink,
            failover_sink=failover_sink, split_depth=split_depth + 1,
            propagate_exhaustion=propagate_exhaustion,
        )
        return left_out + right_out, (right_m or left_m)

    results_by_id: dict[int, dict] = {}
    flagged_for_repair: list[dict] = []

    for seg in text_segs:
        sid = int(seg["id"])
        eng_text = seg.get("english", "")
        btype = _normalize_block_type(seg)
        p1_ar = _clean_output_text(seg.get("arabic_translation", ""))
        final_ar = _safe_select_polished(eng_text, p1_ar, by_id.get(sid, ""), glossary_pairs)

        issues = _inspect_translation_issues(eng_text, final_ar, glossary_pairs)
        if issues:
            flagged_for_repair.append({
                "id": sid, "block_type": btype, "english": eng_text, "arabic": final_ar, "issues": issues,
            })
        results_by_id[sid] = {
            "id": sid,
            "block_type": btype,
            "english": eng_text,
            "arabic_translation": final_ar,
            "glossary_notes": compute_local_glossary_notes(eng_text, glossary_pairs) if final_ar else "⚠ Error",
            "user_arabic": final_ar,
            "is_approved": False,
            "audit_notes": notes_by_id.get(sid, ""),
            "model_used": used_model or seg.get("model_used", ""),
        }

    if flagged_for_repair:
        try:
            rep_map, rep_m = _repair_flagged_segments_batch(
                flagged_for_repair, glossary_pairs, article_brief=article_brief, prev_context=prev_context,
                role="pass2", is_admin=is_admin, pinned_provider=pinned_provider,
                error_sink=error_sink, failover_sink=failover_sink,
            )
            if rep_m:
                used_model = rep_m
            for entry in flagged_for_repair:
                sid = entry["id"]
                cand_ar = rep_map.get(sid, "")
                if not cand_ar:
                    continue
                cur_ar = results_by_id[sid]["arabic_translation"]
                old_issues = entry["issues"]
                new_issues = _inspect_translation_issues(entry["english"], cand_ar, glossary_pairs)
                if len(new_issues) < len(old_issues) or (
                    "translation_looks_truncated_or_summarized" in old_issues and len(cand_ar) > len(cur_ar)
                ) or not cur_ar:
                    results_by_id[sid]["arabic_translation"] = cand_ar
                    results_by_id[sid]["user_arabic"] = cand_ar
                    results_by_id[sid]["glossary_notes"] = compute_local_glossary_notes(entry["english"], glossary_pairs)
                    results_by_id[sid]["model_used"] = rep_m or results_by_id[sid]["model_used"]
        except AllProvidersExhaustedError as exc:
            _record_error(str(exc), error_sink)
            if propagate_exhaustion:
                raise

    for tb in small_tables:
        tid = int(tb["id"])
        src_rows = tb.get("table_rows") or []
        p1_rows = tb.get("user_table_rows") or tb.get("arabic_table_rows") or []
        t_out = tables_by_id.get(tid) or {}
        pol_rows = _extract_validated_table_rows(t_out.get("rows"), src_rows)

        final_rows = p1_rows
        t_notes = ""
        t_model = used_model or tb.get("model_used", "")

        if pol_rows is not None and _table_rows_shape_valid(src_rows, p1_rows):
            final_rows = [
                [
                    "" if not _clean_cell_text(en_c) else _clean_cell_text(_safe_select_polished(en_c, p1_c, p2_c, glossary_pairs))
                    for en_c, p1_c, p2_c in zip(s_row, p1_row, p2_row)
                ]
                for s_row, p1_row, p2_row in zip(src_rows, p1_rows, pol_rows)
            ]
            t_notes = str(t_out.get("audit_notes", "")).strip()
        elif _table_rows_shape_valid(src_rows, p1_rows):
            try:
                fb_rows, fb_notes, fb_model = _polish_table_with_ai(
                    src_rows=src_rows, pass1_rows=p1_rows, glossary_pairs=glossary_pairs,
                    error_sink=error_sink, article_brief=article_brief, prev_context=prev_context,
                    exclude_model_signature=exclude_model_signature, is_admin=is_admin,
                    pinned_provider=pinned_provider, failover_sink=failover_sink,
                )
                if _table_rows_shape_valid(src_rows, fb_rows):
                    final_rows, t_notes = fb_rows, fb_notes
                    if fb_model:
                        t_model = fb_model
            except AllProvidersExhaustedError:
                if propagate_exhaustion:
                    raise

        mirrored = mirror_table_rows_to_text(final_rows)
        t_seg = {
            "id": tid,
            "block_type": "table",
            "english": tb.get("english") or mirror_table_rows_to_text(src_rows),
            "table_rows": src_rows,
            "arabic_table_rows": final_rows,
            "user_table_rows": [list(r) for r in final_rows],
            "num_rows": tb.get("num_rows", len(src_rows)),
            "num_cols": tb.get("num_cols", max((len(r) for r in src_rows), default=0)),
            "has_merged_cells": bool(tb.get("has_merged_cells", False)),
            "arabic_translation": mirrored,
            "user_arabic": mirrored,
            "glossary_notes": compute_local_glossary_notes(mirror_table_rows_to_text(src_rows), glossary_pairs) if mirrored else "⚠ Error",
            "is_approved": False,
            "model_used": t_model,
        }
        if t_notes:
            t_seg["audit_notes"] = t_notes
        results_by_id[tid] = t_seg

    return [results_by_id[int(s["id"])] for s in pass1_segments if int(s["id"]) in results_by_id], used_model


def _review_unified_batch(
    batch_drafts: list[dict],
    glossary_pairs,
    article_brief: str = "",
    prev_context: str = "",
    is_admin: bool = False,
    pinned_provider: str = "",
    error_sink=None,
    failover_sink=None,
    split_depth: int = 0,
) -> tuple[list[dict], str]:
    text_drafts = [d for d in batch_drafts if _normalize_block_type(d) != "table"]
    small_tables = [d for d in batch_drafts if _normalize_block_type(d) == "table"]
    expected_text_ids = [int(d["id"]) for d in text_drafts]

    combined_parts = [str(d.get("english", "")) for d in text_drafts]
    for tb in small_tables:
        combined_parts.append(mirror_table_rows_to_text(tb.get("table_rows") or []))
    static_prefix = _compose_static_prefix(article_brief, format_micro_glossary("\n".join(combined_parts), glossary_pairs))
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""

    text_payload = "\n\n".join(
        f"<segment id=\"{d['id']}\" type=\"{_normalize_block_type(d)}\">\n"
        f"<english_source>\n{d.get('english', '')}\n</english_source>\n"
        f"<original_arabic>\n{d.get('arabic', '')}\n</original_arabic>\n</segment>"
        for d in text_drafts
    )
    table_payload = ""
    if small_tables:
        t_parts = []
        for tb in small_tables:
            src_rows = tb.get("table_rows") or []
            orig_rows = _fit_table_rows_to_shape(src_rows, tb.get("arabic_table_rows") or [])
            s_obj = [{"row_id": r_i, "cells": r} for r_i, r in enumerate(src_rows)]
            o_obj = [{"row_id": r_i, "cells": r} for r_i, r in enumerate(orig_rows)]
            t_parts.append(
                f"<table table_id=\"{tb['id']}\">\n"
                f"<english_source_table>\n{json.dumps(s_obj, ensure_ascii=False)}\n</english_source_table>\n"
                f"<original_arabic_table>\n{json.dumps(o_obj, ensure_ascii=False)}\n</original_arabic_table>\n</table>"
            )
        table_payload = (
            "\n\nAlso review every co-packaged table below into 'tables', preserving exact "
            "table_id, 0-based row_id, and exact cell counts:\n\n<tables>\n" + "\n\n".join(t_parts) + "\n</tables>"
        )

    user_content = (
        f"{ctx_block}Review every segment pair inside <segments>. Return one item per segment ID.\n\n"
        f"<segments>\n{text_payload}\n</segments>{table_payload}"
    )
    schema_cls = UnifiedReviewBatchResult if small_tables else ReviewBatchResult

    by_id: dict[int, dict] = {}
    tables_by_id: dict[int, dict] = {}
    used_model = ""
    trigger_split = False

    try:
        parsed, m_lbl, _ = call_structured_ai(
            role="review",
            schema_type=schema_cls,
            system_instruction=REVIEWER_SYSTEM_INSTRUCTION,
            static_prefix=static_prefix,
            user_content=user_content,
            temperature=0.1,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            enforce_arabic_purity=True,
            max_hops=8,
            max_wall_seconds=MAX_BATCH_WALL_SECONDS,
            error_sink=error_sink,
            failover_sink=failover_sink,
        )
        used_model = m_lbl
        by_id = _map_batch_items_by_id(
            parsed.get("items", []),
            expected_text_ids,
            value_predicate=lambda it: bool(_clean_output_text(it.get("suggested_arabic", ""))),
        )
        for t_out in parsed.get("tables", []):
            if isinstance(t_out, dict):
                try:
                    tid = int(t_out.get("table_id"))
                except (TypeError, ValueError):
                    continue
                tables_by_id[tid] = t_out

        if text_drafts:
            dropped_ratio = 1.0 - (len(by_id) / float(len(text_drafts)))
            if dropped_ratio > MAX_DROPPED_ID_RATIO and len(batch_drafts) >= 2 and split_depth < MAX_BINARY_SPLIT_DEPTH:
                trigger_split = True
    except TruncatedOutputError:
        if len(batch_drafts) >= 2 and split_depth < MAX_BINARY_SPLIT_DEPTH:
            trigger_split = True
        else:
            _record_error("[Review] Output truncated on minimal batch.", error_sink)
    except AllProvidersExhaustedError:
        raise
    except Exception as e:
        _record_error(f"[ReviewBatch] {e}", error_sink)

    if trigger_split:
        mid = len(batch_drafts) // 2
        left_out, left_m = _review_unified_batch(
            batch_drafts[:mid], glossary_pairs, article_brief=article_brief, prev_context=prev_context,
            is_admin=is_admin, pinned_provider=pinned_provider, error_sink=error_sink,
            failover_sink=failover_sink, split_depth=split_depth + 1,
        )
        left_tail = _extract_tail_context(left_out[-1].get("suggested_arabic", "")) if left_out else ""
        right_ctx = f"{prev_context}\nImmediately Preceding Arabic Translation: {left_tail}".strip() if left_tail else prev_context
        right_out, right_m = _review_unified_batch(
            batch_drafts[mid:], glossary_pairs, article_brief=article_brief, prev_context=right_ctx,
            is_admin=is_admin, pinned_provider=pinned_provider, error_sink=error_sink,
            failover_sink=failover_sink, split_depth=split_depth + 1,
        )
        return left_out + right_out, (right_m or left_m)

    results_by_id: dict[int, dict] = {}
    for d in text_drafts:
        sid = int(d["id"])
        eng_text = d.get("english", "")
        orig_ar = d.get("arabic", "")
        notes_suffix = f" | {d.get('glossary_notes', '')}" if d.get("glossary_notes") else ""

        item = by_id.get(sid)
        if item:
            status = _normalize_review_status(item.get("status", "minor_edits"))
            suggested = _clean_output_text(item.get("suggested_arabic", ""))
            reasoning = str(item.get("reasoning", "")).strip()
            if status == "perfect" and orig_ar.strip():
                suggested = orig_ar.strip()
            if not _is_review_suggestion_bad(eng_text, orig_ar, suggested):
                results_by_id[sid] = {
                    "id": sid,
                    "block_type": _normalize_block_type(d),
                    "status": status,
                    "english": eng_text,
                    "original_arabic": orig_ar,
                    "suggested_arabic": suggested,
                    "reasoning": reasoning + notes_suffix,
                    "user_arabic": suggested,
                    "is_approved": status == "perfect" and bool(suggested.strip()),
                    "model_used": used_model,
                }
                continue

        res = review_with_ai(
            eng_text, orig_ar, glossary_pairs, error_sink=error_sink, article_brief=article_brief,
            prev_context=prev_context, is_admin=is_admin, pinned_provider=pinned_provider,
            failover_sink=failover_sink,
        )
        status = _normalize_review_status(res.get("status", "minor_edits"))
        suggested = res.get("suggested_arabic", "") or orig_ar
        results_by_id[sid] = {
            "id": sid,
            "block_type": _normalize_block_type(d),
            "status": status,
            "english": eng_text,
            "original_arabic": orig_ar,
            "suggested_arabic": suggested,
            "reasoning": res.get("reasoning", "") + notes_suffix,
            "user_arabic": suggested,
            "is_approved": status == "perfect" and bool(suggested.strip()),
            "model_used": res.get("model_used", used_model),
        }

    for tb in small_tables:
        tid = int(tb["id"])
        src_rows = tb.get("table_rows") or []
        orig_rows = _fit_table_rows_to_shape(src_rows, tb.get("arabic_table_rows") or [])
        notes_suffix = f" | {tb.get('glossary_notes', '')}" if tb.get("glossary_notes") else ""

        t_out = tables_by_id.get(tid) or {}
        sug_rows = _extract_validated_table_rows(t_out.get("rows"), src_rows)
        if sug_rows is not None and _table_rows_all_complete(src_rows, sug_rows):
            status = _normalize_review_status(t_out.get("status", "minor_edits"))
            reasoning = str(t_out.get("reasoning", "")).strip()
            if status == "perfect":
                sug_final = [list(r) for r in orig_rows]
            else:
                sug_final = [
                    [
                        "" if not _clean_cell_text(en_c) else _clean_cell_text(_safe_select_polished(en_c, o_c, sg_c, glossary_pairs))
                        for en_c, o_c, sg_c in zip(s_row, o_row, sg_row)
                    ]
                    for s_row, o_row, sg_row in zip(src_rows, orig_rows, sug_rows)
                ]
            mirrored_orig = mirror_table_rows_to_text(orig_rows)
            mirrored_sug = mirror_table_rows_to_text(sug_final)
            results_by_id[tid] = {
                "id": tid,
                "block_type": "table",
                "status": status,
                "english": tb.get("english") or mirror_table_rows_to_text(src_rows),
                "table_rows": src_rows,
                "original_table_rows": orig_rows,
                "suggested_table_rows": sug_final,
                "user_table_rows": [list(r) for r in sug_final],
                "num_rows": tb.get("num_rows", len(src_rows)),
                "num_cols": tb.get("num_cols", max((len(r) for r in src_rows), default=0)),
                "has_merged_cells": bool(tb.get("has_merged_cells", False)),
                "original_arabic": mirrored_orig,
                "suggested_arabic": mirrored_sug,
                "user_arabic": mirrored_sug,
                "reasoning": reasoning + notes_suffix,
                "is_approved": status == "perfect" and _table_rows_all_complete(src_rows, sug_final),
                "model_used": used_model,
            }
        else:
            rev_res = review_table_with_ai(
                src_rows=src_rows, orig_ar_rows=orig_rows, glossary_pairs=glossary_pairs,
                error_sink=error_sink, article_brief=article_brief, prev_context=prev_context,
                is_admin=is_admin, pinned_provider=pinned_provider, failover_sink=failover_sink,
            )
            orig_f = rev_res.get("original_table_rows") or orig_rows
            sug_f = rev_res.get("suggested_table_rows") or orig_f
            user_f = rev_res.get("user_table_rows") or [list(r) for r in sug_f]
            status = _normalize_review_status(rev_res.get("status", "minor_edits"))
            results_by_id[tid] = {
                "id": tid,
                "block_type": "table",
                "status": status,
                "english": tb.get("english") or mirror_table_rows_to_text(src_rows),
                "table_rows": src_rows,
                "original_table_rows": orig_f,
                "suggested_table_rows": sug_f,
                "user_table_rows": user_f,
                "num_rows": tb.get("num_rows", len(src_rows)),
                "num_cols": tb.get("num_cols", max((len(r) for r in src_rows), default=0)),
                "has_merged_cells": bool(tb.get("has_merged_cells", False)),
                "original_arabic": mirror_table_rows_to_text(orig_f),
                "suggested_arabic": mirror_table_rows_to_text(sug_f),
                "user_arabic": mirror_table_rows_to_text(user_f),
                "reasoning": rev_res.get("reasoning", "") + notes_suffix,
                "is_approved": status == "perfect" and _table_rows_all_complete(src_rows, user_f),
                "model_used": rev_res.get("model_used", used_model),
            }

    return [results_by_id[int(d["id"])] for d in batch_drafts if int(d["id"]) in results_by_id], used_model


# ==========================================
# 11. HIGH-LEVEL PIPELINES (STREAMING 2-BRAIN TRANSLATOR, REVIEWER, PARALLEL RETRY)
# ==========================================
def run_translator_ai_pipeline(
    paras,
    glossary_pairs,
    models=None,
    api_keys=None,
    pinned_api_key=None,
    on_batch_done=None,
    error_sink=None,
    auto_polish: bool = True,
    manual_brief_override: str = "",
    skip_drive_import: bool = False,
    is_admin: bool = False,
    pinned_provider: str = "",
    failover_sink=None,
):
    if not skip_drive_import:
        if _has_existing_arabic_translation(paras):
            imported = import_existing_drive_translation(paras, glossary_pairs)
            if on_batch_done:
                on_batch_done(1, 1, "Imported from Drive")
            return imported, "Imported from Drive"

    if not has_any_active_ai_provider():
        _record_error("لا يوجد أي مزود ذكاء اصطناعي مفعّل في Streamlit Secrets.", error_sink)
        return [], ""

    indexed_blocks = []
    for idx, p in enumerate(paras or []):
        btype = _normalize_block_type(p)
        blk = {
            "id": idx + 1,
            "block_type": btype,
            "text": p.get("text", "") if isinstance(p, dict) else str(p or ""),
        }
        if btype == "table":
            t_rows = p.get("table_rows") or []
            blk["table_rows"] = t_rows
            blk["num_rows"] = p.get("num_rows", len(t_rows))
            blk["num_cols"] = p.get("num_cols", max((len(r) for r in t_rows), default=0))
            blk["has_merged_cells"] = bool(p.get("has_merged_cells", False))
            if not blk["text"] and t_rows:
                blk["text"] = mirror_table_rows_to_text(t_rows)
        indexed_blocks.append(blk)

    if not indexed_blocks:
        return [], ""

    inline_blocks, large_table_blocks = [], []
    for b in indexed_blocks:
        if b["block_type"] == "table" and not _is_small_table_rows(b.get("table_rows") or []):
            large_table_blocks.append(b)
        else:
            inline_blocks.append(b)

    max_w, max_b = _get_batch_budget_for_role("pass1", pinned_provider=pinned_provider)
    batches = _build_unified_batches(inline_blocks, max_w, max_b)

    # Skip separate Stage 0 Brief when entire article fits in 1 batch
    auto_brief = ""
    if len(batches) >= 2 or large_table_blocks:
        auto_brief = extract_article_brief(
            [b["text"] for b in indexed_blocks],
            error_sink=error_sink,
            is_admin=is_admin,
            pinned_provider=pinned_provider,
            failover_sink=failover_sink,
        )

    if manual_brief_override and auto_brief:
        article_brief = f"MANDATORY ADMIN DIRECTIVES (HIGHEST PRIORITY):\n{manual_brief_override}\n\nAUTO-DETECTED CONTEXT:\n{auto_brief}"
    else:
        article_brief = manual_brief_override or auto_brief

    total_batches = len(batches)
    total_large_tables = len(large_table_blocks)
    total_steps = max((total_batches * (2 if auto_polish else 1)) + total_large_tables, 1)

    completed = 0
    used_models_seq: list[str] = []
    pass1_chunks: list[Optional[list[dict]]] = [None] * total_batches
    pass1_sigs: list[str] = [""] * total_batches
    final_chunks: list[Optional[list[dict]]] = [None] * total_batches
    large_table_map: dict[int, dict] = {}
    exhausted_event = threading.Event()

    def _note_model(m_lbl: str):
        if m_lbl and m_lbl not in used_models_seq:
            used_models_seq.append(m_lbl)

    def _empty_placeholder(b: dict) -> dict:
        if b["block_type"] == "table":
            src_rows = b.get("table_rows") or []
            empty_rows = [["" for _ in r] for r in src_rows]
            return {
                "id": b["id"], "block_type": "table", "english": b.get("text", ""),
                "table_rows": src_rows, "arabic_table_rows": empty_rows,
                "user_table_rows": [list(r) for r in empty_rows],
                "num_rows": b.get("num_rows", len(src_rows)),
                "num_cols": b.get("num_cols", max((len(r) for r in src_rows), default=0)),
                "has_merged_cells": bool(b.get("has_merged_cells", False)),
                "arabic_translation": "", "user_arabic": "", "glossary_notes": "⚠ Error", "is_approved": False,
            }
        return {
            "id": b["id"], "block_type": b["block_type"], "english": b.get("text", ""),
            "arabic_translation": "", "glossary_notes": "⚠ Error", "user_arabic": "", "is_approved": False,
        }

    def _get_prev_arabic_tail(b_idx: int) -> str:
        if b_idx <= 0:
            return ""
        prev_chunk = final_chunks[b_idx - 1] or pass1_chunks[b_idx - 1]
        if prev_chunk:
            return _extract_tail_context(prev_chunk[-1].get("arabic_translation", ""))
        return ""

    def _run_p1(b_idx: int, batch: list[dict]):
        if exhausted_event.is_set():
            return b_idx, [_empty_placeholder(b) for b in batch], "", "", [], []
        local_errs: list[str] = []
        local_fovers: list[str] = []
        prev_ctx = _build_batch_read_only_context(batches, b_idx, lambda x: x.get("text", ""))
        try:
            out, m_lbl, sig = _translate_unified_batch_pass1(
                batch, glossary_pairs, article_brief=article_brief, prev_context=prev_ctx,
                is_admin=is_admin, pinned_provider=pinned_provider, error_sink=local_errs,
                failover_sink=local_fovers,
            )
            return b_idx, out, m_lbl, sig, local_errs, local_fovers
        except AllProvidersExhaustedError as exc:
            exhausted_event.set()
            local_errs.append(str(exc))
            return b_idx, [_empty_placeholder(b) for b in batch], "", "", local_errs, local_fovers
        except Exception as exc:
            local_errs.append(f"[Pass1Worker] {exc}")
            return b_idx, [_empty_placeholder(b) for b in batch], "", "", local_errs, local_fovers

    def _run_p2(b_idx: int, p1_chunk: list[dict], prev_ar_tail: str, p1_sig: str):
        if exhausted_event.is_set() or not any(_segment_has_arabic(s) for s in (p1_chunk or [])):
            return b_idx, p1_chunk, "", [], []
        local_errs: list[str] = []
        local_fovers: list[str] = []
        prev_ctx = _build_batch_read_only_context(
            batches, b_idx, lambda x: x.get("text", ""), prev_arabic_tail=prev_ar_tail
        )
        try:
            p2_out, m_lbl = _polish_unified_batch_pass2(
                p1_chunk, glossary_pairs, article_brief=article_brief, prev_context=prev_ctx,
                exclude_model_signature=p1_sig, is_admin=is_admin,
                pinned_provider=pinned_provider, error_sink=local_errs, failover_sink=local_fovers,
                propagate_exhaustion=True,
            )
            return b_idx, p2_out, m_lbl, local_errs, local_fovers
        except AllProvidersExhaustedError as exc:
            exhausted_event.set()
            local_errs.append(str(exc))
            return b_idx, p1_chunk, "", local_errs, local_fovers
        except Exception as exc:
            local_errs.append(f"[Pass2Worker] {exc}")
            return b_idx, p1_chunk, "", local_errs, local_fovers

    def _run_large_tbl(tbl_blk: dict):
        if exhausted_event.is_set():
            return _empty_placeholder(tbl_blk), "", [], []
        local_errs: list[str] = []
        local_fovers: list[str] = []
        tid = tbl_blk["id"]
        prev_ctx = ""
        if tid > 1:
            tail = _extract_tail_context(indexed_blocks[tid - 2].get("text", ""))
            if tail:
                prev_ctx = f"Immediately Preceding English Context: {tail}"
        try:
            res = translate_table_with_ai(
                table_rows=tbl_blk.get("table_rows") or [], glossary_pairs=glossary_pairs,
                error_sink=local_errs, article_brief=article_brief, prev_context=prev_ctx,
                auto_polish=auto_polish, is_admin=is_admin, pinned_provider=pinned_provider,
                failover_sink=local_fovers,
            )
            mirrored_ar = res.get("user_arabic", "")
            seg = {
                "id": tid, "block_type": "table",
                "english": tbl_blk.get("text", "") or mirror_table_rows_to_text(res.get("table_rows") or []),
                "table_rows": res.get("table_rows") or tbl_blk.get("table_rows") or [],
                "arabic_table_rows": res.get("arabic_table_rows") or [],
                "user_table_rows": res.get("user_table_rows") or [],
                "num_rows": tbl_blk.get("num_rows", len(res.get("table_rows") or [])),
                "num_cols": tbl_blk.get("num_cols", max((len(r) for r in (res.get("table_rows") or [])), default=0)),
                "has_merged_cells": bool(tbl_blk.get("has_merged_cells", False)),
                "arabic_translation": mirrored_ar, "user_arabic": mirrored_ar,
                "glossary_notes": res.get("glossary_notes", "None"), "is_approved": False,
            }
            if res.get("audit_notes"):
                seg["audit_notes"] = res["audit_notes"]
            return seg, res.get("model_used", ""), local_errs, local_fovers
        except Exception as exc:
            local_errs.append(f"[LargeTableWorker] {exc}")
            return _empty_placeholder(tbl_blk), "", local_errs, local_fovers

    total_initial_jobs = total_batches + total_large_tables
    max_workers = _get_effective_max_workers(total_initial_jobs)

    if max_workers <= 1 or total_initial_jobs <= 1:
        for b_idx, batch in enumerate(batches):
            _, out, m_lbl, sig, errs, fovers = _run_p1(b_idx, batch)
            pass1_chunks[b_idx], pass1_sigs[b_idx] = out, sig
            _note_model(m_lbl)
            _merge_failovers(failover_sink, fovers)
            for e in errs:
                _record_error(e, error_sink)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_steps, m_lbl)

            if auto_polish:
                if not exhausted_event.is_set() and any(_segment_has_arabic(s) for s in (out or [])):
                    _, p2_out, p2_lbl, p2_errs, p2_fovers = _run_p2(b_idx, out or [], _get_prev_arabic_tail(b_idx), sig)
                    final_chunks[b_idx] = p2_out
                    _note_model(p2_lbl)
                    _merge_failovers(failover_sink, p2_fovers)
                    for e in p2_errs:
                        _record_error(e, error_sink)
                    completed += 1
                    if on_batch_done:
                        on_batch_done(completed, total_steps, p2_lbl or m_lbl)
                else:
                    final_chunks[b_idx] = out
                    completed += 1
                    if on_batch_done:
                        on_batch_done(completed, total_steps, m_lbl)
            else:
                final_chunks[b_idx] = out

        for tb in large_table_blocks:
            t_seg, m_lbl, errs, fovers = _run_large_tbl(tb)
            large_table_map[t_seg["id"]] = t_seg
            _note_model(m_lbl)
            _merge_failovers(failover_sink, fovers)
            for e in errs:
                _record_error(e, error_sink)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_steps, m_lbl)
    else:
        # Streaming Two-Brain Executor: Pass 2 launches for each batch the instant its Pass 1 completes
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            pending: dict[Any, tuple[str, int]] = {}
            for idx, b in enumerate(batches):
                pending[executor.submit(_run_p1, idx, b)] = ("pass1", idx)
            for tb in large_table_blocks:
                pending[executor.submit(_run_large_tbl, tb)] = ("table", tb["id"])

            while pending:
                done_futs, _ = wait(list(pending.keys()), return_when=FIRST_COMPLETED)
                for fut in done_futs:
                    kind, _ = pending.pop(fut)
                    if kind == "pass1":
                        b_idx, out, m_lbl, sig, errs, fovers = fut.result()
                        pass1_chunks[b_idx], pass1_sigs[b_idx] = out, sig
                        _note_model(m_lbl)
                        _merge_failovers(failover_sink, fovers)
                        for e in errs:
                            _record_error(e, error_sink)
                        completed += 1
                        if on_batch_done:
                            on_batch_done(completed, total_steps, m_lbl)

                        if auto_polish:
                            if not exhausted_event.is_set() and any(_segment_has_arabic(s) for s in (out or [])):
                                prev_tail = _get_prev_arabic_tail(b_idx)
                                p2_fut = executor.submit(_run_p2, b_idx, out or [], prev_tail, sig)
                                pending[p2_fut] = ("pass2", b_idx)
                            else:
                                final_chunks[b_idx] = out
                                completed += 1
                                if on_batch_done:
                                    on_batch_done(completed, total_steps, m_lbl)
                        else:
                            final_chunks[b_idx] = out

                    elif kind == "pass2":
                        b_idx, p2_out, p2_lbl, p2_errs, p2_fovers = fut.result()
                        final_chunks[b_idx] = p2_out
                        _note_model(p2_lbl)
                        _merge_failovers(failover_sink, p2_fovers)
                        for e in p2_errs:
                            _record_error(e, error_sink)
                        completed += 1
                        if on_batch_done:
                            on_batch_done(completed, total_steps, p2_lbl)

                    else:
                        t_seg, m_lbl, errs, fovers = fut.result()
                        large_table_map[t_seg["id"]] = t_seg
                        _note_model(m_lbl)
                        _merge_failovers(failover_sink, fovers)
                        for e in errs:
                            _record_error(e, error_sink)
                        completed += 1
                        if on_batch_done:
                            on_batch_done(completed, total_steps, m_lbl)

    by_id: dict[int, dict] = {}
    for b_idx, chunk in enumerate(final_chunks):
        eff_chunk = chunk if chunk is not None else (pass1_chunks[b_idx] or [])
        for seg in eff_chunk:
            clean_seg = {
                "id": seg["id"],
                "block_type": seg.get("block_type", "paragraph"),
                "english": seg["english"],
                "arabic_translation": seg["arabic_translation"],
                "glossary_notes": seg["glossary_notes"],
                "user_arabic": seg["user_arabic"],
                "is_approved": seg.get("is_approved", False),
            }
            if clean_seg["block_type"] == "table":
                clean_seg.update({
                    "table_rows": seg.get("table_rows") or [],
                    "arabic_table_rows": seg.get("arabic_table_rows") or [],
                    "user_table_rows": seg.get("user_table_rows") or [],
                    "num_rows": seg.get("num_rows", len(seg.get("table_rows") or [])),
                    "num_cols": seg.get("num_cols", max((len(r) for r in (seg.get("table_rows") or [])), default=0)),
                    "has_merged_cells": bool(seg.get("has_merged_cells", False)),
                })
            if seg.get("audit_notes"):
                clean_seg["audit_notes"] = seg["audit_notes"]
            by_id[clean_seg["id"]] = clean_seg
    for tid, tseg in large_table_map.items():
        by_id[tid] = tseg

    ordered_result = [by_id[b["id"]] for b in indexed_blocks if b["id"] in by_id]
    model_summary = " ➔ ".join(used_models_seq[:2]) if len(used_models_seq) >= 2 else (used_models_seq[0] if used_models_seq else "")
    return ordered_result, model_summary


def run_reviewer_ai_pipeline(
    paras,
    glossary_pairs,
    existing_trans_segments=None,
    models=None,
    api_keys=None,
    on_batch_done=None,
    error_sink=None,
    pinned_provider: str = "",
    failover_sink=None,
):
    if not has_any_active_ai_provider():
        _record_error("لا يوجد أي مزود ذكاء اصطناعي مفعّل في Streamlit Secrets.", error_sink)
        return []

    has_arabic = _has_existing_arabic_translation(paras)
    draft_segments = []

    if not has_arabic:
        reusable = bool(existing_trans_segments and summarize_segments(existing_trans_segments)[0] == "ready")
        source_segs = existing_trans_segments
        if not reusable:
            source_segs, _ = run_translator_ai_pipeline(
                paras, glossary_pairs, on_batch_done=on_batch_done, error_sink=error_sink,
                auto_polish=False, pinned_provider=pinned_provider, failover_sink=failover_sink,
            )
        for idx, seg in enumerate(source_segs or []):
            btype = _normalize_block_type(seg)
            ar_val = str(seg.get("user_arabic", "") or "").strip()
            item = {
                "id": seg.get("id", idx + 1), "block_type": btype,
                "english": seg.get("english", ""), "arabic": ar_val,
                "glossary_notes": seg.get("glossary_notes", ""),
            }
            if btype == "table":
                item["table_rows"] = seg.get("table_rows") or []
                item["arabic_table_rows"] = seg.get("user_table_rows") or seg.get("arabic_table_rows") or []
                item["num_rows"] = seg.get("num_rows", len(item["table_rows"]))
                item["num_cols"] = seg.get("num_cols", max((len(r) for r in item["table_rows"]), default=0))
                item["has_merged_cells"] = bool(seg.get("has_merged_cells", False))
                if item["arabic_table_rows"] and not item["arabic"]:
                    item["arabic"] = mirror_table_rows_to_text(item["arabic_table_rows"])
            elif not ar_val:
                item["_fill_failed"] = True
            draft_segments.append(item)
    else:
        aligned = smart_align(paras)
        missing_text = [
            s for s in aligned
            if _normalize_block_type(s) != "table"
            and s.get("arabic") == "[MISSING ARABIC TRANSLATION]"
            and s.get("english") not in ("", "[MISSING ENGLISH SOURCE]")
        ]
        if missing_text:
            max_w_tr, max_b_tr = _get_batch_budget_for_role("pass1", pinned_provider=pinned_provider)
            miss_batches = build_word_budget_batches(missing_text, lambda x: x.get("english", ""), max_w_tr, max_b_tr)
            filled_by_id = {}
            for mb_idx, mb in enumerate(miss_batches):
                try:
                    tr_out, _, _ = _translate_unified_batch_pass1(
                        [{"id": x["id"], "block_type": _normalize_block_type(x), "text": x.get("english", "")} for x in mb],
                        glossary_pairs, pinned_provider=pinned_provider, error_sink=error_sink,
                        failover_sink=failover_sink,
                    )
                    for r in tr_out:
                        filled_by_id[int(r.get("id", -1))] = r.get("arabic_translation", "")
                except AllProvidersExhaustedError as exc:
                    _record_error(str(exc), error_sink)
                    break
                if on_batch_done:
                    on_batch_done(mb_idx + 1, len(miss_batches) + 1, "تجهيز الفقرات الناقصة")
            for s in missing_text:
                s["arabic"] = filled_by_id.get(int(s["id"]), "")

        for s in aligned:
            btype = _normalize_block_type(s)
            if btype == "table":
                src_rows = s.get("table_rows") or []
                ar_rows = s.get("arabic_table_rows") or []
                if src_rows and not _table_rows_all_complete(src_rows, ar_rows):
                    tr_t = translate_table_with_ai(
                        src_rows, glossary_pairs, error_sink=error_sink, auto_polish=False,
                        pinned_provider=pinned_provider, failover_sink=failover_sink,
                    )
                    if not ar_rows:
                        ar_rows = tr_t.get("user_table_rows") or []
                    else:
                        fitted = _fit_table_rows_to_shape(src_rows, ar_rows)
                        filled = tr_t.get("user_table_rows") or []
                        if _table_rows_shape_valid(src_rows, filled):
                            for r_i in range(len(src_rows)):
                                for c_i in range(len(src_rows[r_i])):
                                    if not _cell_is_complete(src_rows[r_i][c_i], fitted[r_i][c_i]):
                                        fitted[r_i][c_i] = filled[r_i][c_i]
                        ar_rows = fitted
                mirrored = mirror_table_rows_to_text(ar_rows)
                if src_rows or ar_rows:
                    draft_segments.append({
                        "id": s["id"], "block_type": "table",
                        "english": s.get("english", "") or mirror_table_rows_to_text(src_rows),
                        "arabic": mirrored, "table_rows": src_rows, "arabic_table_rows": ar_rows,
                        "num_rows": s.get("num_rows", len(src_rows)),
                        "num_cols": s.get("num_cols", max((len(r) for r in src_rows), default=0)),
                        "has_merged_cells": bool(s.get("has_merged_cells", False)),
                        "glossary_notes": "",
                    })
            else:
                ar_text = str(s.get("arabic", "") or "").strip()
                eng_text = str(s.get("english", "") or "").strip()
                if ar_text and ar_text != "[MISSING ARABIC TRANSLATION]":
                    draft_segments.append({
                        "id": s["id"], "block_type": btype,
                        "english": eng_text, "arabic": ar_text, "glossary_notes": "",
                    })
                elif eng_text and eng_text != "[MISSING ENGLISH SOURCE]":
                    # Preserve unfilled paragraphs explicitly so they never silently vanish from Reviewer workspace
                    draft_segments.append({
                        "id": s["id"], "block_type": btype,
                        "english": eng_text, "arabic": "", "glossary_notes": "", "_fill_failed": True,
                    })

    if not draft_segments:
        return []

    def _fallback_unreviewed(d: dict) -> dict:
        btype = _normalize_block_type(d)
        if btype == "table":
            src_rows = d.get("table_rows") or []
            orig_rows = _fit_table_rows_to_shape(src_rows, d.get("arabic_table_rows") or [])
            mir = mirror_table_rows_to_text(orig_rows)
            return {
                "id": int(d["id"]), "block_type": "table", "status": "major_rewrite",
                "english": d.get("english", ""), "table_rows": src_rows,
                "original_table_rows": orig_rows, "suggested_table_rows": [list(r) for r in orig_rows],
                "user_table_rows": [list(r) for r in orig_rows],
                "num_rows": d.get("num_rows", len(src_rows)),
                "num_cols": d.get("num_cols", max((len(r) for r in src_rows), default=0)),
                "has_merged_cells": bool(d.get("has_merged_cells", False)),
                "original_arabic": mir, "suggested_arabic": mir, "user_arabic": mir,
                "reasoning": "⚠ Error", "is_approved": False,
            }
        orig_ar = d.get("arabic", "")
        return {
            "id": int(d["id"]), "block_type": btype, "status": "major_rewrite",
            "english": d.get("english", ""), "original_arabic": orig_ar,
            "suggested_arabic": orig_ar, "reasoning": "⚠ Error", "user_arabic": orig_ar, "is_approved": False,
        }

    inline_drafts, large_table_drafts = [], []
    failed_fill_map: dict[int, dict] = {}
    for d in draft_segments:
        if d.get("_fill_failed"):
            failed_fill_map[int(d["id"])] = _fallback_unreviewed(d)
        elif _normalize_block_type(d) == "table" and not _is_small_table_rows(d.get("table_rows") or []):
            large_table_drafts.append(d)
        else:
            inline_drafts.append(d)

    max_w_rev, max_b_rev = _get_batch_budget_for_role("review", pinned_provider=pinned_provider)
    rev_batches = _build_unified_batches(inline_drafts, max_w_rev, max_b_rev)
    total_jobs = max(len(rev_batches) + len(large_table_drafts), 1)

    article_brief = ""
    if len(rev_batches) >= 2 or large_table_drafts:
        if on_batch_done:
            on_batch_done(0, total_jobs, "تحليل سياق المقالة...")
        article_brief = extract_article_brief(
            [d.get("english", "") for d in draft_segments],
            error_sink=error_sink, pinned_provider=pinned_provider, failover_sink=failover_sink,
        )

    exhausted_event = threading.Event()
    ordered_outputs: list[Optional[list[dict]]] = [None] * len(rev_batches)
    table_rev_map: dict[int, dict] = {}
    completed = 0

    def _run_rev_batch(b_idx: int, r_batch: list[dict]):
        if exhausted_event.is_set():
            return b_idx, [_fallback_unreviewed(d) for d in r_batch], "", [], []
        local_errs: list[str] = []
        local_fovers: list[str] = []
        prev_tail = _extract_tail_context(rev_batches[b_idx - 1][-1].get("arabic", "")) if (b_idx > 0 and rev_batches[b_idx - 1]) else ""
        prev_ctx = _build_batch_read_only_context(rev_batches, b_idx, lambda x: x.get("english", ""), prev_arabic_tail=prev_tail)
        try:
            out, m_lbl = _review_unified_batch(
                r_batch, glossary_pairs, article_brief=article_brief, prev_context=prev_ctx,
                pinned_provider=pinned_provider, error_sink=local_errs, failover_sink=local_fovers,
            )
            return b_idx, out, m_lbl, local_errs, local_fovers
        except AllProvidersExhaustedError as exc:
            exhausted_event.set()
            local_errs.append(str(exc))
            return b_idx, [_fallback_unreviewed(d) for d in r_batch], "", local_errs, local_fovers
        except Exception as exc:
            local_errs.append(f"[ReviewWorker] {exc}")
            return b_idx, [_fallback_unreviewed(d) for d in r_batch], "", local_errs, local_fovers

    def _run_rev_tbl(t_seg: dict):
        if exhausted_event.is_set():
            return _fallback_unreviewed(t_seg), "", [], []
        local_errs: list[str] = []
        local_fovers: list[str] = []
        src_rows = t_seg.get("table_rows") or []
        orig_rows = t_seg.get("arabic_table_rows") or []
        try:
            res = review_table_with_ai(
                src_rows=src_rows, orig_ar_rows=orig_rows, glossary_pairs=glossary_pairs,
                error_sink=local_errs, article_brief=article_brief, pinned_provider=pinned_provider,
                failover_sink=local_fovers,
            )
            orig_f = res.get("original_table_rows") or orig_rows
            sug_f = res.get("suggested_table_rows") or orig_f
            user_f = res.get("user_table_rows") or [list(r) for r in sug_f]
            status = _normalize_review_status(res.get("status", "minor_edits"))
            notes_suffix = f" | {t_seg.get('glossary_notes', '')}" if t_seg.get("glossary_notes") else ""
            out_seg = {
                "id": int(t_seg.get("id", 0)), "block_type": "table", "status": status,
                "english": t_seg.get("english", "") or mirror_table_rows_to_text(src_rows),
                "table_rows": src_rows, "original_table_rows": orig_f,
                "suggested_table_rows": sug_f, "user_table_rows": user_f,
                "num_rows": t_seg.get("num_rows", len(src_rows)),
                "num_cols": t_seg.get("num_cols", max((len(r) for r in src_rows), default=0)),
                "has_merged_cells": bool(t_seg.get("has_merged_cells", False)),
                "original_arabic": mirror_table_rows_to_text(orig_f),
                "suggested_arabic": mirror_table_rows_to_text(sug_f),
                "user_arabic": mirror_table_rows_to_text(user_f),
                "reasoning": res.get("reasoning", "") + notes_suffix,
                "is_approved": status == "perfect" and _table_rows_all_complete(src_rows, user_f),
            }
            return out_seg, res.get("model_used", ""), local_errs, local_fovers
        except Exception as exc:
            local_errs.append(f"[ReviewTableWorker] {exc}")
            return _fallback_unreviewed(t_seg), "", local_errs, local_fovers

    max_workers = _get_effective_max_workers(total_jobs)

    if max_workers <= 1 or total_jobs == 1:
        for idx, rb in enumerate(rev_batches):
            _, out, m_lbl, errs, fovers = _run_rev_batch(idx, rb)
            ordered_outputs[idx] = out
            _merge_failovers(failover_sink, fovers)
            for e in errs:
                _record_error(e, error_sink)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_jobs, m_lbl)
        for ts in large_table_drafts:
            t_out, m_lbl, errs, fovers = _run_rev_tbl(ts)
            table_rev_map[t_out["id"]] = t_out
            _merge_failovers(failover_sink, fovers)
            for e in errs:
                _record_error(e, error_sink)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_jobs, m_lbl)
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futs = {executor.submit(_run_rev_batch, idx, rb): ("text", idx) for idx, rb in enumerate(rev_batches)}
            for ts in large_table_drafts:
                futs[executor.submit(_run_rev_tbl, ts)] = ("table", ts["id"])
            for fut in as_completed(futs):
                kind, _ = futs[fut]
                if kind == "text":
                    b_idx, out, m_lbl, errs, fovers = fut.result()
                    ordered_outputs[b_idx] = out
                else:
                    t_out, m_lbl, errs, fovers = fut.result()
                    table_rev_map[t_out["id"]] = t_out
                _merge_failovers(failover_sink, fovers)
                for e in errs:
                    _record_error(e, error_sink)
                completed += 1
                if on_batch_done:
                    on_batch_done(completed, total_jobs, m_lbl)

    by_id: dict[int, dict] = dict(failed_fill_map)
    for chunk in ordered_outputs:
        for seg in chunk or []:
            by_id[int(seg["id"])] = seg
    for tid, tseg in table_rev_map.items():
        by_id[tid] = tseg
    return [by_id[int(d["id"])] for d in draft_segments if int(d["id"]) in by_id]


def retry_incomplete_segments(
    segments,
    mode,
    glossary_pairs,
    models=None,
    api_key=None,
    on_step_done=None,
    error_sink=None,
    pinned_provider: str = "",
    failover_sink=None,
):
    missing = [
        idx for idx, seg in enumerate(segments)
        if not is_segment_complete(seg)
        and (_normalize_block_type(seg) == "table" or seg.get("english") not in ["", "[MISSING ENGLISH SOURCE]"])
    ]
    if not missing:
        return segments
    if not has_any_active_ai_provider():
        _record_error("لا يوجد أي مزود ذكاء اصطناعي مفعّل في Streamlit Secrets.", error_sink)
        return segments

    total_missing = len(missing)
    article_brief = ""
    if total_missing >= 2:
        article_brief = extract_article_brief(
            [s.get("english", "") for s in segments],
            error_sink=error_sink, pinned_provider=pinned_provider, failover_sink=failover_sink,
        )

    text_missing = [idx for idx in missing if _normalize_block_type(segments[idx]) != "table"]
    table_missing = [idx for idx in missing if _normalize_block_type(segments[idx]) == "table"]
    done_steps = 0

    if mode == "Translator Mode" and len(text_missing) >= 2:
        max_w, max_b = _get_batch_budget_for_role("pass1", pinned_provider=pinned_provider)
        retry_blocks = [
            {
                "id": int(segments[idx].get("id", idx + 1)),
                "block_type": _normalize_block_type(segments[idx]),
                "text": segments[idx].get("english", ""),
                "_orig_idx": idx,
            }
            for idx in text_missing
        ]
        idx_by_id = {b["id"]: b["_orig_idx"] for b in retry_blocks}
        retry_batches = _build_unified_batches(retry_blocks, max_w, max_b)
        max_workers = _get_effective_max_workers(len(retry_batches))
        exhausted_event = threading.Event()

        def _run_retry_batch(rb: list[dict]):
            if exhausted_event.is_set():
                return rb, [], "", [], [], True
            local_errs: list[str] = []
            local_fovers: list[str] = []
            try:
                p1_out, m1, sig1 = _translate_unified_batch_pass1(
                    rb, glossary_pairs, article_brief=article_brief,
                    pinned_provider=pinned_provider, error_sink=local_errs, failover_sink=local_fovers,
                )
                p2_out, m2 = _polish_unified_batch_pass2(
                    p1_out, glossary_pairs, article_brief=article_brief, exclude_model_signature=sig1,
                    pinned_provider=pinned_provider, error_sink=local_errs, failover_sink=local_fovers,
                    propagate_exhaustion=True,
                )
                return rb, p2_out, (m2 or m1), local_errs, local_fovers, False
            except AllProvidersExhaustedError as exc:
                exhausted_event.set()
                local_errs.append(str(exc))
                return rb, [], "", local_errs, local_fovers, True
            except Exception as exc:
                local_errs.append(f"[RetryBatchWorker] {exc}")
                return rb, [], "", local_errs, local_fovers, False

        if max_workers <= 1 or len(retry_batches) <= 1:
            for rb in retry_batches:
                _, p2_out, used_m, errs, fovers, hit_exhausted = _run_retry_batch(rb)
                _merge_failovers(failover_sink, fovers)
                for e in errs:
                    _record_error(e, error_sink)
                if hit_exhausted:
                    return segments
                for res_seg in p2_out:
                    orig_i = idx_by_id.get(int(res_seg["id"]))
                    if orig_i is not None and res_seg.get("arabic_translation"):
                        segments[orig_i]["arabic_translation"] = res_seg["arabic_translation"]
                        segments[orig_i]["user_arabic"] = res_seg["arabic_translation"]
                        segments[orig_i]["glossary_notes"] = res_seg.get("glossary_notes", "")
                done_steps += len(rb)
                if on_step_done:
                    on_step_done(min(done_steps, total_missing), total_missing, used_m)
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futs = [executor.submit(_run_retry_batch, rb) for rb in retry_batches]
                for fut in as_completed(futs):
                    rb, p2_out, used_m, errs, fovers, _ = fut.result()
                    _merge_failovers(failover_sink, fovers)
                    for e in errs:
                        _record_error(e, error_sink)
                    for res_seg in p2_out:
                        orig_i = idx_by_id.get(int(res_seg["id"]))
                        if orig_i is not None and res_seg.get("arabic_translation"):
                            segments[orig_i]["arabic_translation"] = res_seg["arabic_translation"]
                            segments[orig_i]["user_arabic"] = res_seg["arabic_translation"]
                            segments[orig_i]["glossary_notes"] = res_seg.get("glossary_notes", "")
                    done_steps += len(rb)
                    if on_step_done:
                        on_step_done(min(done_steps, total_missing), total_missing, used_m)
            if exhausted_event.is_set():
                return segments
        remaining = table_missing

    elif mode != "Translator Mode" and len(text_missing) >= 2:
        # Batched parallel retry for Reviewer Mode (first fills any missing originals, then batch-reviews)
        need_orig_blocks = []
        for idx in text_missing:
            orig_ar = str(segments[idx].get("original_arabic", "") or "").strip()
            if not orig_ar or orig_ar == "[MISSING ARABIC TRANSLATION]":
                need_orig_blocks.append({
                    "id": int(segments[idx].get("id", idx + 1)),
                    "block_type": _normalize_block_type(segments[idx]),
                    "text": segments[idx].get("english", ""),
                    "_orig_idx": idx,
                })

        if need_orig_blocks:
            max_w_tr, max_b_tr = _get_batch_budget_for_role("pass1", pinned_provider=pinned_provider)
            orig_idx_by_id = {b["id"]: b["_orig_idx"] for b in need_orig_blocks}
            for tr_b in _build_unified_batches(need_orig_blocks, max_w_tr, max_b_tr):
                try:
                    tr_out, _, _ = _translate_unified_batch_pass1(
                        tr_b, glossary_pairs, article_brief=article_brief,
                        pinned_provider=pinned_provider, error_sink=error_sink, failover_sink=failover_sink,
                    )
                    for res_seg in tr_out:
                        orig_i = orig_idx_by_id.get(int(res_seg["id"]))
                        if orig_i is not None and res_seg.get("arabic_translation"):
                            segments[orig_i]["original_arabic"] = res_seg["arabic_translation"]
                except AllProvidersExhaustedError as exc:
                    _record_error(str(exc), error_sink)
                    return segments

        rev_retry_drafts = []
        rev_idx_by_id = {}
        for idx in text_missing:
            orig_ar = str(segments[idx].get("original_arabic", "") or "").strip()
            if orig_ar and orig_ar != "[MISSING ARABIC TRANSLATION]":
                sid = int(segments[idx].get("id", idx + 1))
                rev_idx_by_id[sid] = idx
                rev_retry_drafts.append({
                    "id": sid,
                    "block_type": _normalize_block_type(segments[idx]),
                    "english": segments[idx].get("english", ""),
                    "arabic": orig_ar,
                    "glossary_notes": "",
                })

        if rev_retry_drafts:
            max_w_rev, max_b_rev = _get_batch_budget_for_role("review", pinned_provider=pinned_provider)
            rev_retry_batches = _build_unified_batches(rev_retry_drafts, max_w_rev, max_b_rev)
            max_workers = _get_effective_max_workers(len(rev_retry_batches))
            exhausted_event = threading.Event()

            def _run_rev_retry_batch(rb: list[dict]):
                if exhausted_event.is_set():
                    return rb, [], "", [], [], True
                local_errs: list[str] = []
                local_fovers: list[str] = []
                try:
                    out, m_lbl = _review_unified_batch(
                        rb, glossary_pairs, article_brief=article_brief,
                        pinned_provider=pinned_provider, error_sink=local_errs, failover_sink=local_fovers,
                    )
                    return rb, out, m_lbl, local_errs, local_fovers, False
                except AllProvidersExhaustedError as exc:
                    exhausted_event.set()
                    local_errs.append(str(exc))
                    return rb, [], "", local_errs, local_fovers, True
                except Exception as exc:
                    local_errs.append(f"[RetryReviewWorker] {exc}")
                    return rb, [], "", local_errs, local_fovers, False

            def _apply_rev_retry(out_segs):
                for res_seg in out_segs:
                    orig_i = rev_idx_by_id.get(int(res_seg["id"]))
                    if orig_i is None:
                        continue
                    suggested = str(res_seg.get("suggested_arabic", "") or "").strip()
                    if suggested and res_seg.get("reasoning") != "⚠ Error":
                        status = _normalize_review_status(res_seg.get("status", "minor_edits"))
                        segments[orig_i].update({
                            "status": status,
                            "suggested_arabic": suggested,
                            "reasoning": res_seg.get("reasoning", ""),
                            "user_arabic": suggested,
                            "is_approved": status == "perfect",
                        })

            if max_workers <= 1 or len(rev_retry_batches) <= 1:
                for rb in rev_retry_batches:
                    _, out, used_m, errs, fovers, hit_exhausted = _run_rev_retry_batch(rb)
                    _merge_failovers(failover_sink, fovers)
                    for e in errs:
                        _record_error(e, error_sink)
                    if hit_exhausted:
                        return segments
                    _apply_rev_retry(out)
                    done_steps += len(rb)
                    if on_step_done:
                        on_step_done(min(done_steps, total_missing), total_missing, used_m)
            else:
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futs = [executor.submit(_run_rev_retry_batch, rb) for rb in rev_retry_batches]
                    for fut in as_completed(futs):
                        rb, out, used_m, errs, fovers, _ = fut.result()
                        _merge_failovers(failover_sink, fovers)
                        for e in errs:
                            _record_error(e, error_sink)
                        _apply_rev_retry(out)
                        done_steps += len(rb)
                        if on_step_done:
                            on_step_done(min(done_steps, total_missing), total_missing, used_m)
                if exhausted_event.is_set():
                    return segments
        remaining = table_missing
    else:
        remaining = missing

    for idx in remaining:
        item = segments[idx]
        btype = _normalize_block_type(item)
        eng_text = item.get("english", "")
        prev_ctx = ""
        if idx > 0:
            ctx_parts = []
            prev_en = _extract_tail_context(segments[idx - 1].get("english", ""))
            prev_ar = _extract_tail_context(segments[idx - 1].get("user_arabic", ""))
            if prev_en:
                ctx_parts.append(f"Immediately Preceding English Sentence(s): {prev_en}")
            if prev_ar:
                ctx_parts.append(f"Immediately Preceding Arabic Translation: {prev_ar}")
            prev_ctx = "\n".join(ctx_parts)

        used_m = ""
        if btype == "table":
            src_rows = item.get("table_rows") or []
            if src_rows:
                if mode == "Translator Mode":
                    existing_ar = item.get("user_table_rows") or []
                    if _table_rows_shape_valid(src_rows, existing_ar) and any(
                        _cell_is_complete(en_c, ar_c)
                        for s_r, a_r in zip(src_rows, existing_ar)
                        for en_c, ar_c in zip(s_r, a_r)
                        if _clean_cell_text(en_c)
                    ):
                        header_en = src_rows[0]
                        for r_i, s_row in enumerate(src_rows):
                            header_ar = existing_ar[0] if r_i > 0 else []
                            if not all(_cell_is_complete(en_c, ar_c) for en_c, ar_c in zip(s_row, existing_ar[r_i])):
                                try:
                                    fixed_row, m_row = _translate_table_row_with_ai(
                                        row_idx=r_i, row_cells=s_row, header_row_en=header_en,
                                        header_row_ar=header_ar, glossary_pairs=glossary_pairs,
                                        error_sink=error_sink, article_brief=article_brief,
                                        prev_context=prev_ctx, pinned_provider=pinned_provider,
                                        failover_sink=failover_sink,
                                    )
                                    for c_i, en_c in enumerate(s_row):
                                        if not _cell_is_complete(en_c, existing_ar[r_i][c_i]) and fixed_row[c_i]:
                                            existing_ar[r_i][c_i] = fixed_row[c_i]
                                    if m_row:
                                        used_m = m_row
                                except AllProvidersExhaustedError as exc:
                                    _record_error(str(exc), error_sink)
                                    return segments
                        mirrored = mirror_table_rows_to_text(existing_ar)
                        item["arabic_table_rows"] = [list(r) for r in existing_ar]
                        item["user_table_rows"] = [list(r) for r in existing_ar]
                        item["arabic_translation"] = mirrored
                        item["user_arabic"] = mirrored
                        item["glossary_notes"] = compute_local_glossary_notes(mirror_table_rows_to_text(src_rows), glossary_pairs)
                    else:
                        tr_res = translate_table_with_ai(
                            src_rows, glossary_pairs, error_sink=error_sink, article_brief=article_brief,
                            prev_context=prev_ctx, auto_polish=True, pinned_provider=pinned_provider,
                            failover_sink=failover_sink,
                        )
                        used_m = tr_res.get("model_used", "")
                        ar_rows = tr_res.get("user_table_rows") or []
                        mirrored = mirror_table_rows_to_text(ar_rows)
                        if mirrored:
                            item["arabic_table_rows"] = tr_res.get("arabic_table_rows") or ar_rows
                            item["user_table_rows"] = ar_rows
                            item["arabic_translation"] = mirrored
                            item["user_arabic"] = mirrored
                            item["glossary_notes"] = tr_res.get("glossary_notes", "None")
                else:
                    orig_rows = item.get("original_table_rows") or item.get("user_table_rows") or []
                    rev_res = review_table_with_ai(
                        src_rows=src_rows, orig_ar_rows=orig_rows, glossary_pairs=glossary_pairs,
                        error_sink=error_sink, article_brief=article_brief, prev_context=prev_ctx,
                        pinned_provider=pinned_provider, failover_sink=failover_sink,
                    )
                    used_m = rev_res.get("model_used", "")
                    orig_f = rev_res.get("original_table_rows") or orig_rows
                    sug_f = rev_res.get("suggested_table_rows") or orig_f
                    user_f = rev_res.get("user_table_rows") or [list(r) for r in sug_f]
                    status = _normalize_review_status(rev_res.get("status", "minor_edits"))
                    item.update({
                        "status": status, "original_table_rows": orig_f,
                        "suggested_table_rows": sug_f, "user_table_rows": user_f,
                        "original_arabic": mirror_table_rows_to_text(orig_f),
                        "suggested_arabic": mirror_table_rows_to_text(sug_f),
                        "user_arabic": mirror_table_rows_to_text(user_f),
                        "reasoning": rev_res.get("reasoning", ""),
                        "is_approved": (status == "perfect") and _table_rows_all_complete(src_rows, user_f),
                    })
        elif mode == "Translator Mode":
            try:
                retry_res = translate_with_ai(
                    eng_text, glossary_pairs, error_sink=error_sink, article_brief=article_brief,
                    prev_context=prev_ctx, auto_polish=True, block_type=btype,
                    pinned_provider=pinned_provider, failover_sink=failover_sink,
                    propagate_exhaustion=True,
                )
            except AllProvidersExhaustedError as exc:
                _record_error(str(exc), error_sink)
                return segments
            ar_txt = retry_res.get("arabic_translation", "").strip()
            used_m = retry_res.get("model_used", "")
            if ar_txt:
                item["arabic_translation"] = ar_txt
                item["user_arabic"] = ar_txt
                item["glossary_notes"] = retry_res.get("glossary_notes", "")
        else:
            orig_ar = str(item.get("original_arabic", "") or "").strip()
            if not orig_ar or orig_ar == "[MISSING ARABIC TRANSLATION]":
                try:
                    tr_res = translate_with_ai(
                        eng_text, glossary_pairs, error_sink=error_sink, article_brief=article_brief,
                        prev_context=prev_ctx, auto_polish=False, block_type=btype,
                        pinned_provider=pinned_provider, failover_sink=failover_sink,
                        propagate_exhaustion=True,
                    )
                except AllProvidersExhaustedError as exc:
                    _record_error(str(exc), error_sink)
                    return segments
                orig_ar = tr_res.get("arabic_translation", "").strip()
                item["original_arabic"] = orig_ar
            if orig_ar and orig_ar != "[MISSING ARABIC TRANSLATION]":
                try:
                    rev_res = review_with_ai(
                        eng_text, orig_ar, glossary_pairs, error_sink=error_sink,
                        article_brief=article_brief, prev_context=prev_ctx,
                        pinned_provider=pinned_provider, failover_sink=failover_sink,
                        propagate_exhaustion=True,
                    )
                except AllProvidersExhaustedError as exc:
                    _record_error(str(exc), error_sink)
                    return segments
                suggested = rev_res.get("suggested_arabic", "").strip() or orig_ar
                used_m = rev_res.get("model_used", "")
                status = _normalize_review_status(rev_res.get("status", "minor_edits"))
                item.update({
                    "status": status, "suggested_arabic": suggested,
                    "reasoning": rev_res.get("reasoning", ""),
                    "user_arabic": suggested, "is_approved": status == "perfect",
                })
        done_steps += 1
        if on_step_done:
            on_step_done(min(done_steps, total_missing), total_missing, used_m)
    return segments


# ==========================================
# 12. ADMIN TRANSLATOR & AI LAB DIAGNOSTICS
# ==========================================
def _build_admin_manual_brief(narrator_gender: str, tone_preset: str, context_hint: str) -> str:
    gender_map = {
        "male": "Male speaker (مذكر — use masculine Arabic verbs, adjectives, and pronouns for the narrator).",
        "female": "Female speaker (مؤنث — use feminine Arabic verbs, adjectives, and pronouns for the narrator).",
        "plural": "Plural group voice (جمع / نحن — use plural first-person Arabic forms).",
        "neutral": "Impersonal / Neutral voice (محايد / غير شخصي).",
    }
    lines = []
    g_key = str(narrator_gender or "auto").strip().lower()
    if g_key in gender_map:
        lines.append(f"- Narrator Gender: {gender_map[g_key]}")
    if tone_preset and str(tone_preset).strip():
        lines.append(f"- Target Style & Tone: {str(tone_preset).strip()}")
    if context_hint and str(context_hint).strip():
        lines.append(f"- Specific Context Note: {str(context_hint).strip()}")
    return "\n".join(lines)


def translate_admin_adhoc_text(
    source_text: str,
    glossary_pairs=None,
    narrator_gender: str = "auto",
    tone_preset: str = "12-Step Personal Story (humble, warm, authentic fellowship tone)",
    context_hint: str = "",
    use_pro_models: bool = True,
    auto_polish: bool = True,
    on_batch_done=None,
    provider_choice: str = "auto",
):
    refresh_provider_registry_from_secrets()
    raw = (source_text or "").strip()
    if not raw:
        return {"ok": False, "error": "الرجاء لصق فقرة أو مقال باللغة الإنجليزية أولاً."}
    if not has_any_active_ai_provider():
        return {"ok": False, "error": "لا يوجد أي مزود ذكاء اصطناعي مفعّل في Streamlit Secrets."}

    active_glossary = glossary_pairs or []
    pinned_prov = "" if str(provider_choice or "auto").strip().lower() == "auto" else str(provider_choice).strip().lower()
    manual_brief = _build_admin_manual_brief(narrator_gender, tone_preset, context_hint)
    paras = [p.strip() for p in re.split(r"\r?\n+", raw) if p.strip()]
    errs, failovers = [], []
    t0 = time.time()

    if len(paras) == 1:
        eng = paras[0]
        res = translate_with_ai(
            eng, active_glossary, error_sink=errs, article_brief=manual_brief,
            auto_polish=auto_polish, is_admin=use_pro_models,
            pinned_provider=pinned_prov, failover_sink=failovers,
        )
        if on_batch_done:
            on_batch_done(1, 1, res.get("model_used", ""))
        ar_txt = res.get("arabic_translation", "").strip()
        elapsed = round(time.time() - t0, 2)
        if not ar_txt:
            return {"ok": False, "error": errs[-1] if errs else "تعذر الحصول على ترجمة عربية من النموذج."}
        return {
            "ok": True,
            "arabic_text": ar_txt,
            "segments": [{
                "id": 1, "english": eng, "arabic": ar_txt,
                "glossary_notes": res.get("glossary_notes", "None"),
                "audit_notes": res.get("audit_notes", ""),
            }],
            "model_used": res.get("model_used", "unknown"),
            "elapsed": elapsed,
            "matched_glossary": res.get("glossary_notes", "None"),
            "audit_notes": res.get("audit_notes", ""),
            "manual_brief": manual_brief,
            "failover_notes": failovers,
        }

    para_objs = [{"text": p, "block_type": "paragraph"} for p in paras]
    segments, model_used = run_translator_ai_pipeline(
        para_objs, active_glossary, on_batch_done=on_batch_done, error_sink=errs,
        auto_polish=auto_polish, manual_brief_override=manual_brief, skip_drive_import=True,
        is_admin=use_pro_models, pinned_provider=pinned_prov, failover_sink=failovers,
    )
    elapsed = round(time.time() - t0, 2)
    if not segments or not any(str(s.get("arabic_translation", "")).strip() for s in segments):
        return {"ok": False, "error": errs[-1] if errs else "تعذر إكمال ترجمة المقال."}

    formatted_segments = [
        {
            "id": s.get("id", idx + 1),
            "english": s.get("english", ""),
            "arabic": s.get("arabic_translation", ""),
            "glossary_notes": s.get("glossary_notes", "None"),
            "audit_notes": s.get("audit_notes", ""),
        }
        for idx, s in enumerate(segments)
    ]
    return {
        "ok": True,
        "arabic_text": "\n\n".join(s["arabic"] for s in formatted_segments if s["arabic"].strip()),
        "segments": formatted_segments,
        "model_used": model_used or "unknown",
        "elapsed": elapsed,
        "matched_glossary": compute_local_glossary_notes(raw, active_glossary),
        "audit_notes": "",
        "manual_brief": manual_brief,
        "failover_notes": failovers,
    }


def deep_polish_admin_segments(
    segments,
    glossary_pairs=None,
    manual_brief: str = "",
    use_pro_models: bool = True,
    on_batch_done=None,
    provider_choice: str = "auto",
):
    refresh_provider_registry_from_secrets()
    if not segments:
        return {"ok": False, "error": "لا توجد ترجمة حالية لتعميق صياغتها."}
    if not has_any_active_ai_provider():
        return {"ok": False, "error": "لا يوجد أي مزود ذكاء اصطناعي مفعّل في Streamlit Secrets."}

    active_glossary = glossary_pairs or []
    pinned_prov = "" if str(provider_choice or "auto").strip().lower() == "auto" else str(provider_choice).strip().lower()
    errs, failovers = [], []
    t0 = time.time()

    if len(segments) == 1:
        seg = segments[0]
        pol = _polish_single_with_ai(
            seg.get("english", ""), seg.get("arabic", ""), active_glossary,
            error_sink=errs, article_brief=manual_brief,
            system_instruction_override=ADMIN_DEEP_POLISH_SYSTEM_INSTRUCTION,
            is_admin=use_pro_models, pinned_provider=pinned_prov, failover_sink=failovers,
        )
        if on_batch_done:
            on_batch_done(1, 1, pol.get("model_used", ""))
        if not pol.get("model_used"):
            return {"ok": False, "error": errs[-1] if errs else "تعذّر تعميق الصياغة من مزودي الذكاء الاصطناعي."}
        final_ar = _safe_select_polished(seg.get("english", ""), seg.get("arabic", ""), pol.get("polished_arabic", ""), active_glossary)
        return {
            "ok": True,
            "arabic_text": final_ar,
            "segments": [{
                "id": 1, "english": seg.get("english", ""), "arabic": final_ar,
                "glossary_notes": seg.get("glossary_notes", "None"),
                "audit_notes": pol.get("audit_notes", ""),
            }],
            "model_used": pol.get("model_used", "unknown"),
            "elapsed": round(time.time() - t0, 2),
            "matched_glossary": seg.get("glossary_notes", "None"),
            "audit_notes": pol.get("audit_notes", ""),
            "manual_brief": manual_brief,
            "failover_notes": failovers,
        }

    pair_items = [
        {
            "id": int(s.get("id", idx + 1)),
            "block_type": _normalize_block_type(s),
            "english": s.get("english", ""),
            "arabic_translation": s.get("arabic", ""),
            "model_used": "",
        }
        for idx, s in enumerate(segments)
    ]
    max_w, max_b = _get_batch_budget_for_role("pass2", pinned_provider=pinned_prov)
    batches = build_word_budget_batches(pair_items, lambda x: x["english"], max_w, max_b)
    batch_results: list[Optional[list[dict]]] = [None] * len(batches)
    used_model = ""
    completed = 0
    exhausted_event = threading.Event()

    def _run_deep_batch(b_idx: int, batch: list[dict]):
        if exhausted_event.is_set():
            return b_idx, batch, "", [], []
        local_errs: list[str] = []
        local_fovers: list[str] = []
        prev_tail = (
            _extract_tail_context(batches[b_idx - 1][-1].get("arabic_translation", ""))
            if (b_idx > 0 and batches[b_idx - 1]) else ""
        )
        prev_ctx = _build_batch_read_only_context(batches, b_idx, lambda x: x["english"], prev_arabic_tail=prev_tail)
        try:
            pol_res, m_lbl = _polish_unified_batch_pass2(
                batch, active_glossary, article_brief=manual_brief, prev_context=prev_ctx,
                system_instruction_override=ADMIN_DEEP_POLISH_SYSTEM_INSTRUCTION,
                is_admin=use_pro_models, pinned_provider=pinned_prov,
                error_sink=local_errs, failover_sink=local_fovers,
                propagate_exhaustion=True,
            )
            return b_idx, pol_res, m_lbl, local_errs, local_fovers
        except AllProvidersExhaustedError as exc:
            exhausted_event.set()
            local_errs.append(str(exc))
            return b_idx, batch, "", local_errs, local_fovers
        except Exception as exc:
            local_errs.append(f"[DeepPolishWorker] {exc}")
            return b_idx, batch, "", local_errs, local_fovers

    max_workers = _get_effective_max_workers(len(batches))
    if max_workers <= 1 or len(batches) <= 1:
        for b_idx, batch in enumerate(batches):
            _, pol_res, m_lbl, local_errs, local_fovers = _run_deep_batch(b_idx, batch)
            batch_results[b_idx] = pol_res
            if m_lbl:
                used_model = m_lbl
            _merge_failovers(failovers, local_fovers)
            for e in local_errs:
                _record_error(e, errs)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, len(batches), used_model)
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futs = [executor.submit(_run_deep_batch, b_idx, batch) for b_idx, batch in enumerate(batches)]
            for fut in as_completed(futs):
                b_idx, pol_res, m_lbl, local_errs, local_fovers = fut.result()
                batch_results[b_idx] = pol_res
                if m_lbl:
                    used_model = m_lbl
                _merge_failovers(failovers, local_fovers)
                for e in local_errs:
                    _record_error(e, errs)
                completed += 1
                if on_batch_done:
                    on_batch_done(completed, len(batches), used_model)

    if not used_model:
        return {"ok": False, "error": errs[-1] if errs else "تعذّر تعميق الصياغة من مزودي الذكاء الاصطناعي."}

    updated_segments = []
    for b_idx, batch in enumerate(batches):
        pol_by_id = {int(r["id"]): r for r in (batch_results[b_idx] or [])}
        for item in batch:
            pr = pol_by_id.get(item["id"], {})
            updated_segments.append({
                "id": item["id"], "english": item["english"],
                "arabic": pr.get("arabic_translation", "") or item["arabic_translation"],
                "glossary_notes": pr.get("glossary_notes", "None"),
                "audit_notes": pr.get("audit_notes", ""),
            })

    return {
        "ok": True,
        "arabic_text": "\n\n".join(s["arabic"] for s in updated_segments if s["arabic"].strip()),
        "segments": updated_segments,
        "model_used": used_model,
        "elapsed": round(time.time() - t0, 2),
        "matched_glossary": compute_local_glossary_notes("\n".join(s["english"] for s in updated_segments), active_glossary),
        "audit_notes": "",
        "manual_brief": manual_brief,
        "failover_notes": failovers,
    }


def test_ai_engine_sample(sample_en: str, glossary_pairs):
    refresh_provider_registry_from_secrets()
    if not has_any_active_ai_provider():
        return {"ok": False, "error": "لا يوجد أي مزود ذكاء اصطناعي مفعّل في Streamlit Secrets."}
    errs, failovers = [], []
    t0 = time.time()
    res = translate_with_ai(
        sample_en, glossary_pairs, error_sink=errs, auto_polish=True, failover_sink=failovers
    )
    elapsed = round(time.time() - t0, 2)
    ar_out = res.get("arabic_translation", "")
    if ar_out:
        pure_ok, pure_note = check_arabic_purity(ar_out)
        return {
            "ok": True, "elapsed": elapsed, "model": res.get("model_used", "unknown"),
            "arabic": ar_out, "glossary_notes": res.get("glossary_notes", "None"),
            "purity_ok": pure_ok, "purity_note": "Passed" if pure_ok else pure_note,
            "failover_notes": failovers,
        }
    return {"ok": False, "error": errs[-1] if errs else "لم يُعد المحرك أي نص عربي."}


def test_provider_sample_for_lab(provider_id: str, sample_en: str, glossary_pairs) -> dict[str, Any]:
    """Direct per-provider live diagnostic helper for the AI Lab Command Center."""
    refresh_provider_registry_from_secrets()
    return test_single_provider_sample(
        provider_id=provider_id,
        sample_en=sample_en,
        system_instruction=TRANSLATOR_SYSTEM_INSTRUCTION,
        schema_type=LeanTranslationResult,
        glossary_block=format_micro_glossary(sample_en, glossary_pairs),
    )
