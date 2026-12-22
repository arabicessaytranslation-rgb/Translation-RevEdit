from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import queue
import re
import threading
import time

from pydantic import BaseModel, Field
import streamlit as st

try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except ImportError:
    GENAI_AVAILABLE = False

# ==========================================
# 1. ENGINE CONSTANTS, DISCOVERY & QUARANTINE
# ==========================================
DOC_SEPARATOR = "--- Original English Document ---"

# Tighter word/paragraph budgets reduce attention drift and skipped clauses
TARGET_TRANS_WORDS = 400
MAX_TRANS_PARAS = 5
TARGET_REVIEW_WORDS = 400
MAX_REVIEW_PARAS = 5

REQUEST_TIMEOUT_MS = 60000  # 60 seconds per API call (google-genai uses milliseconds)
MAX_BATCH_RETRIES = 2
MAX_SINGLE_RETRIES = 2
MAX_SINGLE_REVIEW_MODELS = 2
MAX_SINGLE_REVIEW_SECONDS = 45.0
BASE_BACKOFF_SECONDS = 1.5
MAX_BACKOFF_SECONDS = 10.0

MODEL_DISCOVERY_TTL_SECONDS = 3600
MODEL_QUARANTINE_TTL_SECONDS = 1800  # 30 minutes

RETRYABLE_KEYWORDS = (
    "503", "500", "504", "high demand", "overloaded",
    "429", "timeout", "timed out", "quota", "resource_exhausted", "unavailable",
)

QUOTA_KEYWORDS = (
    "429", "quota", "resource_exhausted", "rate limit",
)

MODEL_UNAVAILABLE_KEYWORDS = (
    "404",
    "not found",
    "model_not_found",
    "deprecated",
    "retired",
    "no longer available",
    "not supported",
    "unsupported",
    "response_schema",
    "json schema",
    "is not found for api version",
    "does not exist",
)

EXCLUDED_MODEL_TAGS = (
    "omni", "image", "imagen", "tts", "live", "audio", "transcribe",
    "embed", "embedding", "lyria", "nano-banana", "veo", "preview",
    "exp", "thinking", "legacy", "robotics", "aqa", "vision", "gemma",
    "learnlm", "computer-use", "deep-research", "-001",
)

_LEGACY_VERSION_TOKEN_RE = re.compile(r"(?:^|[-_])(?:1\.0|1\.5|2\.0)(?:$|[-_])")
_MODEL_VERSION_RE = re.compile(r"gemini-(\d+)(?:\.(\d+))?")
_DATED_VARIANT_RE = re.compile(r"(?:-\d{3,}$|-\d{2}-\d{4}$|-\d{4}-\d{2}-\d{2}$)")

FALLBACK_MODELS_DEFAULT = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
]

FALLBACK_ADMIN_MODELS_DEFAULT = [
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
]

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

_KEY_CURSOR_LOCK = threading.Lock()
_KEY_CURSOR = 0
_LAST_KNOWN_KEYS = []

# Thread-safe timestamped discovery cache (ONLY stores successful, non-empty discoveries)
_MODEL_CACHE_LOCK = threading.Lock()
_MODEL_DISCOVERY_CACHE = {}

# Thread-safe dead-model quarantine: model_name -> expiry_timestamp
_QUARANTINE_LOCK = threading.Lock()
_QUARANTINED_MODELS = {}

safety_settings = []
if GENAI_AVAILABLE:
    safety_settings = [
        types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_HARASSMENT, threshold=types.HarmBlockThreshold.BLOCK_NONE),
        types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH, threshold=types.HarmBlockThreshold.BLOCK_NONE),
        types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT, threshold=types.HarmBlockThreshold.BLOCK_NONE),
        types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT, threshold=types.HarmBlockThreshold.BLOCK_NONE),
    ]

# ==========================================
# 2. SYSTEM INSTRUCTIONS (SEPARATED FROM DATA)
# ==========================================
BRIEF_SYSTEM_INSTRUCTION = """You are a senior literary analyst for 12-Step recovery publications.
Read the excerpt and extract a concise continuity brief to guide Arabic translation across parallel batches:
- Determine narrator gender ONLY from explicit textual cues (names, pronouns, spouse/family references like "my husband", "as a mother", etc.). If unclear, set 'neutral_or_impersonal'.
- Identify speaker perspective, emotional tone, and recurring names/pronouns/terms that must remain consistent.
Be brief, factual, and never invent details not present in the text."""

TRANSLATOR_SYSTEM_INSTRUCTION = """You are a senior English-to-Arabic translator specializing in 12-Step recovery fellowship literature.

CORE STANDARDS:
1. Recovery Voice: Humble, compassionate, honest, grounded, and non-moralizing—like one recovering fellow speaking to another. Never turn personal sharing into religious preaching or cold academic jargon.
2. Natural, Clear Modern Standard Arabic: Write smooth, idiomatic Arabic (فصيحة، سلسة، طبيعية بلا تكلف). Translate idioms, phrasal verbs, and emotional expressions by their true contextual meaning—never word-for-word literal calques.
3. Strict Accuracy & Completeness: Translate every single sentence, clause, negation, number, Step/Tradition reference, and nuance. NEVER summarize, condense, skip, or add ideas not in the English source.
4. Gender & Pronoun Continuity: Follow the provided Article Brief and Read-Only Context to keep narrator gender, grammatical agreement, and pronouns consistent throughout. Never translate content inside <read_only_context>.
5. Mandatory Glossary Enforcement: Whenever an English term matches the provided <glossary>, you MUST use the exact official Arabic equivalent given (adjusting only Arabic grammatical inflection/prefixes naturally, never replacing it with another synonym).
6. Zero English Leakage: Translate all English clauses into Arabic. Keep Latin text only for unavoidable URLs, emails, or untranslatable proper acronyms.
7. Clean Plain Text Formatting: NEVER wrap words in raw Markdown asterisks (** or *) or Markdown heading hashes (#). For titles/headings, translate concisely and naturally. For bullet or numbered items, do NOT prepend extra bullet symbols or numbers (formatting is applied automatically). For short inline lead-ins like "Take Full Responsibility: ...", keep the colon cleanly in Arabic ("تحمّل المسؤولية الكاملة: ...")."""

TABLE_TRANSLATOR_SYSTEM_INSTRUCTION = """You are a senior English-to-Arabic translator specializing in 12-Step recovery literature tables.

STRICT TABLE RULES:
1. Preserve the EXACT row count, row_id ordering (0-based), and EXACT column count in every row.
2. Translate every non-empty cell naturally into clear, warm Modern Standard Arabic following 12-Step recovery voice and the provided <glossary> and <article_brief>.
3. Keep empty source cells empty (""). Never merge, split, or drop cells or rows.
4. Keep cell text concise and clear for table display, without raw Markdown asterisks (** or *) or line breaks."""

AUTO_POLISH_SYSTEM_INSTRUCTION = """You are an independent senior Arabic literary editor specializing in 12-Step recovery literature.
You are performing Pass 2 (Quality Polish) on a Pass 1 Arabic draft alongside its English source.

YOUR AUDIT CHECKLIST FOR EVERY SEGMENT:
1. Meaning & Omissions: Compare sentence-by-sentence against the English source. Restore any skipped clause, softened emotion, flipped negation, or misread English idiom/phrasal verb.
2. Arabic Fluency & Idiom: Eliminate literal "translationese" (الترجمة الحرفية الركيكة), awkward calques, and stiff word order so the Arabic reads naturally and warmly.
3. Gender & Pronoun Agreement: Verify verbs, adjectives, and pronouns match the Article Brief and Read-Only Context consistently.
4. Strict Glossary Audit: Verify every term in <glossary> uses the exact official Arabic equivalent.
5. Discipline Against Over-Editing: Do NOT summarize, omit concrete details, or add moralizing commentary. If a Pass 1 sentence is already accurate and natural, preserve it. Never insert raw Markdown asterisks (** or *).

In 'audit_notes', briefly note any defect found in Arabic (or 'ممتازة دون تعديل' if none), then output the finalized text in 'polished_arabic'."""

TABLE_POLISH_SYSTEM_INSTRUCTION = """You are an independent senior Arabic literary editor polishing a Pass 1 Arabic translation of a 12-Step recovery comparison table.

AUDIT CHECKLIST:
1. Preserve the EXACT row count, row_id indices, and EXACT column count in every row.
2. Ensure column headers (row 0) and corresponding data cells read naturally, consistently, and idiomatically in Arabic.
3. Verify strict <glossary> compliance, zero English leakage, and zero omissions.
4. Never insert raw Markdown asterisks (** or *) or drop/merge cells.

In 'audit_notes', summarize refinements in Arabic (or 'ممتازة دون تعديل'), then output the complete polished rows."""

ADMIN_DEEP_POLISH_SYSTEM_INSTRUCTION = """You are a master Arabic literary editor performing a final publication-grade polish on an already accurate Arabic translation.

YOUR GOALS:
1. Elevate prose rhythm, cohesive Arabic connectors (الروابط العربية الأصيلة), and emotional resonance so the text reads as if originally written in warm, lucid Arabic.
2. Preserve 100% of factual details, negations, numbers, speaker gender, and every exact term in <glossary> without summarizing or adding moralistic commentary.
3. Avoid archaic or stiff wording (بلا تقعر أو تكلف). Keep the authentic fellowship spirit intact. Never use raw Markdown asterisks (**).

In 'audit_notes', summarize the stylistic refinements made in Arabic, then output the publication-ready Arabic in 'polished_arabic'."""

REVIEWER_SYSTEM_INSTRUCTION = """You are a senior bilingual literary editor and 12-Step recovery literature specialist reviewing human or AI Arabic translations.

EDITORIAL CRITERIA:
1. Emotional & Meaning Fidelity: Ensure the Arabic conveys the exact psychological gravity, honesty, and nuance of the English source without diluting meaning or turning it into moralistic preaching.
2. Natural Arabic Flow: Fix grammar errors, broken syntax, literal calques, and awkward phrasing while preserving the translator's authentic voice.
3. Gender & Context Continuity: Verify consistent narrator gender and pronoun references using the Article Brief and Read-Only Context.
4. Strict Terminology Audit: Verify recovery terms strictly follow <glossary>. When correcting a term, explain the recovery rationale concisely in 'reasoning'.
5. RESPECT GOOD HUMAN TRANSLATIONS (RESTRAINT RULE): If the existing Arabic is already accurate, grammatically sound, natural, and compliant with the glossary, mark status as 'perfect' and return the exact original Arabic unchanged. NEVER flag 'minor_edits' or 'major_rewrite' merely for stylistic preference when the original phrasing is valid.
6. Status Definitions:
   - 'perfect': Accurate, natural, glossary-compliant—keep original Arabic verbatim.
   - 'minor_edits': Real grammar, clarity, naturalness, or glossary fixes needed while core meaning holds.
   - 'major_rewrite': Missed core meaning, skipped sentences, wrong gender/negation, or severely literal phrasing.
7. Completeness & Clean Text: NEVER summarize, condense, or omit any sentence. Never use raw Markdown asterisks (**).
8. Reasoning Language: Write concise, helpful 'reasoning' in clear Arabic (referencing English terms where helpful). If 'perfect', briefly confirm accuracy."""

TABLE_REVIEWER_SYSTEM_INSTRUCTION = """You are a senior bilingual literary editor reviewing a translated Arabic table from 12-Step recovery literature against its English source table.

EDITORIAL CRITERIA:
1. Preserve the EXACT row count, 0-based row_id indices, and EXACT column count for every row.
2. Check every cell for meaning accuracy, natural Arabic wording, consistent terminology across columns, and strict <glossary> compliance.
3. RESTRAINT RULE: If the existing Arabic table is already accurate, natural, and glossary-compliant, set status to 'perfect' and return the original Arabic cells verbatim.
4. Set status to 'perfect', 'minor_edits', or 'major_rewrite' and write concise Arabic 'reasoning' describing any cell corrections made.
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


class TableTranslationResult(BaseModel):
    rows: list[TableRowItem]


class SingleTableRowResult(BaseModel):
    cells: list[str] = Field(description="Translated Arabic cells for this row in exact column order")


class TablePolishResult(BaseModel):
    audit_notes: str = Field(
        description="Brief Arabic summary of table polish improvements or 'ممتازة دون تعديل'"
    )
    rows: list[TableRowItem]


class TableReviewResult(BaseModel):
    status: str = Field(description="Must be 'perfect', 'minor_edits', or 'major_rewrite'")
    rows: list[TableRowItem] = Field(description="Finalized Arabic table rows with exact dimensions")
    reasoning: str = Field(description="Concise Arabic explanation of table edits and glossary checks")


class PolishSingleResult(BaseModel):
    audit_notes: str = Field(
        description="Brief Arabic list of fixed issues (idioms, gender, omissions, glossary) or 'ممتازة دون تعديل'"
    )
    polished_arabic: str = Field(description="The final polished Arabic translation")


class PolishBatchItem(BaseModel):
    id: int
    audit_notes: str = Field(
        description="Brief Arabic list of fixed issues (idioms, gender, omissions, glossary) or 'ممتازة دون تعديل'"
    )
    polished_arabic: str = Field(description="The final polished Arabic translation")


class PolishBatchResult(BaseModel):
    items: list[PolishBatchItem]


class ReviewResult(BaseModel):
    status: str = Field(description="Must be 'perfect', 'minor_edits', or 'major_rewrite'")
    suggested_arabic: str = Field(description="The finalized Arabic text")
    reasoning: str = Field(description="Concise Arabic explanation of changes based on semantics and glossary")


class ReviewBatchItem(BaseModel):
    id: int
    status: str
    suggested_arabic: str
    reasoning: str


class ReviewBatchResult(BaseModel):
    items: list[ReviewBatchItem]


# ==========================================
# 4. API KEYS, DYNAMIC LIVE DISCOVERY & QUARANTINE
# ==========================================
def _get_secret_str(secret_name: str) -> str:
    try:
        return str(st.secrets.get(secret_name, "") or "").strip()
    except Exception:
        return ""


def get_api_key_list():
    global _LAST_KNOWN_KEYS
    try:
        keys = st.secrets.get("GEMINI_API_KEYS")
        if isinstance(keys, str):
            parsed = [k.strip() for k in keys.split(",") if k.strip()]
        elif isinstance(keys, list):
            parsed = [str(k).strip() for k in keys if str(k).strip()]
        elif "GEMINI_API_KEY" in st.secrets and str(st.secrets["GEMINI_API_KEY"]).strip():
            parsed = [str(st.secrets["GEMINI_API_KEY"]).strip()]
        else:
            parsed = []
        if parsed:
            _LAST_KNOWN_KEYS = list(parsed)
        return parsed
    except Exception:
        return list(_LAST_KNOWN_KEYS)


def _get_next_api_key_threadsafe(api_keys=None):
    global _KEY_CURSOR
    keys = api_keys if api_keys is not None else get_api_key_list()
    if not keys:
        return None
    with _KEY_CURSOR_LOCK:
        chosen = keys[_KEY_CURSOR % len(keys)]
        _KEY_CURSOR = (_KEY_CURSOR + 1) % len(keys)
    return chosen


def _pick_alternate_api_key(current_key: str, api_keys=None):
    """Returns a different API key when available (used when a key hits 429/quota)."""
    keys = api_keys if api_keys is not None else get_api_key_list()
    if not keys or len(keys) <= 1:
        return current_key
    for _ in range(len(keys)):
        candidate = _get_next_api_key_threadsafe(keys)
        if candidate and candidate != current_key:
            return candidate
    return current_key


def _make_client(api_key: str):
    try:
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
        )
    except Exception:
        return genai.Client(api_key=api_key)


def _normalize_model_name(name: str) -> str:
    return (name or "").replace("models/", "").strip()


def _parse_model_version(name: str) -> tuple[int, int]:
    match = _MODEL_VERSION_RE.search((name or "").lower())
    if not match:
        return (0, 0)
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    return (major, minor)


def _is_legacy_or_excluded(name: str) -> bool:
    low = (name or "").lower().strip()
    if not low.startswith("gemini-"):
        return True
    if any(tag in low for tag in EXCLUDED_MODEL_TAGS):
        return True
    if _LEGACY_VERSION_TOKEN_RE.search(low):
        return True
    major, minor = _parse_model_version(low)
    if major > 0 and (major, minor) < (2, 5):
        return True
    return False


def _is_eligible_text_model(name: str) -> bool:
    if _is_legacy_or_excluded(name):
        return False
    low = name.lower()
    if "pro" in low or "neon" in low or "carbon" in low or "ultra" in low:
        return False
    return ("flash" in low) or ("hydrogen" in low)


def _is_eligible_admin_text_model(name: str) -> bool:
    """Allows Pro models in addition to Flash/Hydrogen exclusively for Admin-only translator."""
    if _is_legacy_or_excluded(name):
        return False
    low = name.lower()
    if "neon" in low or "carbon" in low or "ultra" in low:
        return False
    return ("pro" in low) or ("flash" in low) or ("hydrogen" in low)


def _rank_discovered_models(discovered, is_admin: bool = False):
    """Dynamic semantic-version ranking so newer live Flash/Pro models automatically rank first."""
    unique_names = list(dict.fromkeys(discovered))

    def _sort_key(model_name: str):
        low = model_name.lower()
        major, minor = _parse_model_version(low)
        is_dated = 1 if _DATED_VARIANT_RE.search(low) else 0
        if is_admin and "pro" in low:
            tier = 4
        elif "flash" in low and "lite" not in low:
            tier = 3
        elif "flash" in low and "lite" in low:
            tier = 2
        else:
            tier = 1
        return (tier, major, minor, -is_dated, low)

    return sorted(unique_names, key=_sort_key, reverse=True)


def _is_model_quarantined(model_name: str) -> bool:
    clean = _normalize_model_name(model_name)
    if not clean:
        return False
    now = time.time()
    with _QUARANTINE_LOCK:
        exp = _QUARANTINED_MODELS.get(clean)
        if exp is None:
            return False
        if now >= exp:
            del _QUARANTINED_MODELS[clean]
            return False
        return True


def _quarantine_model(model_name: str, ttl_seconds: int = MODEL_QUARANTINE_TTL_SECONDS):
    clean = _normalize_model_name(model_name)
    if not clean:
        return
    with _QUARANTINE_LOCK:
        _QUARANTINED_MODELS[clean] = time.time() + max(60, int(ttl_seconds))


def _filter_healthy_models(models):
    return [m for m in (models or []) if m and not _is_model_quarantined(m)]


def _is_admin_model_list(models) -> bool:
    return any("pro" in str(m or "").lower() for m in (models or []))


def _discover_models_live(is_admin: bool = False, force_refresh: bool = False):
    """
    Thread-safe timestamped live model discovery:
    - Iterates through ALL API keys until client.models.list() succeeds.
    - NEVER caches failed or empty discoveries.
    - Validates secret overrides against live discovered models and quarantine state.
    - Dynamically ranks by semantic version tuple (major, minor).
    """
    cache_key = "admin" if is_admin else "bulk"
    secret_key_name = "ADMIN_ACTIVE_MODEL" if is_admin else "ACTIVE_MODEL"
    secret_model = _normalize_model_name(_get_secret_str(secret_key_name))
    eligibility_fn = _is_eligible_admin_text_model if is_admin else _is_eligible_text_model
    fallback_defaults = FALLBACK_ADMIN_MODELS_DEFAULT if is_admin else FALLBACK_MODELS_DEFAULT

    if not force_refresh:
        with _MODEL_CACHE_LOCK:
            cached = _MODEL_DISCOVERY_CACHE.get(cache_key)
            if cached and cached.get("models") and (time.time() - cached.get("ts", 0.0)) < MODEL_DISCOVERY_TTL_SECONDS:
                discovered_set = cached.get("discovered_set", set())
                ordered = list(cached["models"])
                if secret_model and secret_model in discovered_set and not _is_model_quarantined(secret_model):
                    ordered = [secret_model] + [m for m in ordered if m != secret_model]
                healthy = _filter_healthy_models(ordered)
                if healthy:
                    return healthy

    discovered = []
    keys = get_api_key_list()
    if GENAI_AVAILABLE and keys:
        for k in keys:
            if not k:
                continue
            try:
                client = _make_client(k)
                found_for_key = []
                for m in client.models.list():
                    clean_name = _normalize_model_name(getattr(m, "name", "") or "")
                    supported = (
                        getattr(m, "supported_actions", None)
                        or getattr(m, "supported_generation_methods", None)
                        or []
                    )
                    if supported and not any("generateContent" in str(a) for a in supported):
                        continue
                    if clean_name and eligibility_fn(clean_name):
                        found_for_key.append(clean_name)
                if found_for_key:
                    discovered = found_for_key
                    break
            except Exception:
                continue

    if discovered:
        ranked = _rank_discovered_models(discovered, is_admin=is_admin)
        discovered_set = set(discovered)
        with _MODEL_CACHE_LOCK:
            _MODEL_DISCOVERY_CACHE[cache_key] = {
                "models": list(ranked),
                "discovered_set": discovered_set,
                "ts": time.time(),
            }
        ordered = list(ranked)
        if secret_model and secret_model in discovered_set and not _is_model_quarantined(secret_model):
            ordered = [secret_model] + [m for m in ordered if m != secret_model]
        healthy = _filter_healthy_models(ordered)
        return healthy if healthy else ordered

    # Failed/empty discovery is NEVER cached
    healthy_fallback = _filter_healthy_models(list(fallback_defaults))
    return healthy_fallback if healthy_fallback else list(fallback_defaults)


def get_filtered_live_models(force_refresh: bool = False):
    return list(_discover_models_live(is_admin=False, force_refresh=force_refresh))


def get_admin_best_models(force_refresh: bool = False):
    return list(_discover_models_live(is_admin=True, force_refresh=force_refresh))


# ==========================================
# 5. BLOCK/TABLE HELPERS, MICRO-GLOSSARY & DP ALIGNMENT
# ==========================================
def _clean_cell_text(val) -> str:
    return re.sub(r"\s*\r?\n+\s*", " ", str(val or "")).strip()


def _strip_markdown_bold(text: str) -> str:
    """Removes stray **...** Markdown wrappers so volunteers never see raw asterisks."""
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
            cells = [_clean_cell_text(c) for c in row]
            lines.append(" | ".join(cells))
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
        if not isinstance(s_row, list) or not isinstance(a_row, list):
            return False
        if len(a_row) != len(s_row):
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
    """Best-effort alignment of an existing 2D array to match src_rows dimensions."""
    out = []
    cand_rows = cand_rows if isinstance(cand_rows, list) else []
    for r_idx, s_row in enumerate(src_rows or []):
        c_row = cand_rows[r_idx] if r_idx < len(cand_rows) and isinstance(cand_rows[r_idx], list) else []
        fitted_row = []
        for c_idx in range(len(s_row)):
            val = _clean_output_text(_clean_cell_text(c_row[c_idx])) if c_idx < len(c_row) else ""
            fitted_row.append(val)
        out.append(fitted_row)
    return out


def _word_inflection_pattern(word: str) -> str:
    w = word.strip().lower()
    if not w:
        return ""
    if w in _IRREGULAR_VERB_FORMS:
        forms = "|".join(re.escape(f) for f in _IRREGULAR_VERB_FORMS[w])
        return rf"(?:{forms})"
    if len(w) > 3 and w.endswith("y") and w[-2] not in "aeiou":
        stem = re.escape(w[:-1])
        return rf"{stem}(?:y|ies|ied|ying|y's)"
    if len(w) > 3 and w.endswith("e") and not w.endswith(("ee", "ye", "oe")):
        stem = re.escape(w[:-1])
        return rf"{stem}(?:e|es|ed|ing|e's)"
    return rf"{re.escape(w)}(?:s|es|ed|ing|'s)?"


def _term_in_text(en_term: str, text_lower: str) -> bool:
    t = en_term.strip().lower()
    if not t:
        return False
    tokens = t.split()
    if len(tokens) == 1:
        pattern = rf"(?<!\w){_word_inflection_pattern(tokens[0])}(?!\w)"
    else:
        part_patterns = [_word_inflection_pattern(tok) for tok in tokens]
        joined_parts = r"\s+".join(part_patterns)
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
    return "\n".join([f"- {en} -> {ar}" for en, ar in matched])


def compute_local_glossary_notes(english_text: str, glossary_pairs) -> str:
    matched = filter_glossary_pairs(english_text, glossary_pairs)
    if not matched:
        return "None"
    return " | ".join([f"{en} -> {ar}" for en, ar in matched])


def _normalize_arabic_for_match(text: str) -> str:
    if not text:
        return ""
    s = _ARABIC_DIACRITICS_RE.sub("", text)
    s = s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    s = s.replace("ة", "ه").replace("ى", "ي")
    return s


def _arabic_glossary_term_present(glossary_ar: str, arabic_text: str) -> bool:
    """Checks whether any valid variant of a glossary Arabic term appears in the translation."""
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
        cores = []
        for w in words:
            core = w[2:] if (w.startswith("ال") and len(w) >= 4) else w
            if len(core) >= 3:
                cores.append(core)
        if not cores:
            cores = words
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


def _looks_truncated(english_text: str, arabic_text: str) -> bool:
    """Length-ratio guard: flags English paragraphs whose Arabic translation looks summarized."""
    en_words = len(re.findall(r"[a-zA-Z]+", english_text or ""))
    if en_words < 20:
        return False
    ar_words = len(re.findall(r"[\u0600-\u06FF]+", arabic_text or ""))
    if en_words >= 40:
        return ar_words < int(en_words * 0.45)
    return ar_words < int(en_words * 0.35)


def _has_english_leakage(english_text: str, arabic_text: str) -> bool:
    """Flags untranslated English clauses (3+ consecutive Latin words) left inside Arabic text."""
    en_words = len(re.findall(r"[a-zA-Z]+", english_text or ""))
    if en_words < 4 or not arabic_text:
        return False
    cleaned = re.sub(r"https?://\S+|www\.\S+|\S+@\S+", " ", arabic_text)
    runs = re.findall(r"[A-Za-z]+(?:\s+[A-Za-z]+){2,}", cleaned)
    return any(len(re.sub(r"\s+", "", r)) >= 12 for r in runs)


def _pass2_over_condensed(english_text: str, pass1_ar: str, pass2_ar: str) -> bool:
    """Protects against Pass 2/3 accidentally shrinking a solid draft."""
    en_words = len(re.findall(r"[a-zA-Z]+", english_text or ""))
    if en_words < 25:
        return False
    p1_words = len(re.findall(r"[\u0600-\u06FF]+", pass1_ar or ""))
    p2_words = len(re.findall(r"[\u0600-\u06FF]+", pass2_ar or ""))
    if p1_words == 0:
        return False
    return p2_words < int(p1_words * 0.72)


def _is_review_suggestion_bad(eng_text: str, orig_ar: str, suggested: str) -> bool:
    """
    Safe quality guard for Reviewer suggestions that breaks the retry/hang trap:
    Never rejects a suggestion for being short when orig_ar itself was already short
    relative to eng_text (e.g., concise phrasing or partial line breaks).
    """
    if not suggested or not suggested.strip():
        return True
    if _has_english_leakage(eng_text, suggested) and not _has_english_leakage(eng_text, orig_ar):
        return True
    if _pass2_over_condensed(eng_text, orig_ar, suggested):
        return True
    # Only flag truncation if the original Arabic wasn't already shorter than the threshold
    if _looks_truncated(eng_text, suggested) and not _looks_truncated(eng_text, orig_ar):
        return True
    return False


def _inspect_translation_issues(english_text: str, arabic_text: str, glossary_pairs) -> list[str]:
    """Returns a list of concrete quality defects found in a translated segment."""
    eng = (english_text or "").strip()
    if not eng or eng == "[MISSING ENGLISH SOURCE]" or not re.search(r"[a-zA-Z]", eng):
        return []
    ar = (arabic_text or "").strip()
    if not ar or not re.search(r"[\u0600-\u06FF]", ar):
        return ["missing_arabic_translation"]

    issues = []
    if _looks_truncated(eng, ar):
        issues.append("translation_looks_truncated_or_summarized")
    if _has_english_leakage(eng, ar):
        issues.append("untranslated_english_text_remaining")
    missed = _find_missing_glossary_terms(eng, ar, glossary_pairs)
    for en_t, ar_t in missed:
        issues.append(f"mandatory_glossary_missed: '{en_t}' MUST use '{ar_t}'")
    return issues


def _extract_tail_context(text: str, max_words: int = 55) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned:
        return ""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?؟])\s+", cleaned) if s.strip()]
    tail = " ".join(sentences[-2:]) if sentences else cleaned
    words = tail.split()
    if len(words) > max_words:
        return " ".join(words[-max_words:])
    return tail


def _build_batch_read_only_context(batches, batch_idx: int, text_getter, prev_arabic_tail: str = "") -> str:
    """Builds a compact read-only continuity block from paragraph 1 and the previous batch tail."""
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


def build_word_budget_batches(items, text_getter, max_words=TARGET_TRANS_WORDS, max_items=MAX_TRANS_PARAS):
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


def _split_blocks_by_tables(blocks):
    """Splits a sequence of blocks into alternating (non_table_chunk, table_block) groups."""
    chunks = []
    tables = []
    cur_chunk = []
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
    """Combines a monotonic slice of narrative blocks into one cleanly joined block."""
    if not blocks:
        return None
    if len(blocks) == 1:
        return blocks[0]
    texts = [str(b.get("text", "")).strip() for b in blocks if str(b.get("text", "")).strip()]
    primary_type = _normalize_block_type(blocks[0])
    return {
        "text": " ".join(texts).strip(),
        "start": blocks[0].get("start"),
        "end": blocks[-1].get("end"),
        "block_type": primary_type,
    }


def _align_chunk_proportionally(a_chunk: list, e_chunk: list) -> list[tuple]:
    """
    Monotonic Dynamic Programming (DP) proportional alignment for mismatched paragraph counts
    (e.g., broken PDF line breaks causing 31 Arabic lines vs 34 English lines).
    Guarantees zero cascading drift and aligns matching content by normalized character weight
    and global document position.
    """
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

    # Fast greedy fallback for extraordinarily large chunks (> 160x160)
    if na * ne > 25000:
        pairs = []
        i = j = 0
        while i < na and j < ne:
            a_grp = [a_chunk[i]]
            e_grp = [e_chunk[j]]
            i += 1
            j += 1
            while i < na and j < ne:
                pos_a = cum_a[i] / tot_a
                pos_e = cum_e[j] / tot_e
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

    # Dynamic Programming monotonic alignment supporting 1:1, k:1, and 1:k merges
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

                step_cost = (pos_diff * 2.5) + (len_diff * 0.85) + merge_pen + punct_pen
                cand = cur_cost + step_cost
                if cand < dp[ni][nj]:
                    dp[ni][nj] = cand
                    back[ni][nj] = (i, j)

    if dp[na][ne] == inf:
        # Safety fallback if extreme count disparity exceeded max_step
        return [(_merge_block_group(a_chunk), _merge_block_group(e_chunk))]

    spans = []
    ci, cj = na, ne
    while ci > 0 or cj > 0:
        pi, pj = back[ci][cj]
        spans.append((pi, ci, pj, cj))
        ci, cj = pi, pj
    spans.reverse()

    return [
        (_merge_block_group(a_chunk[pi:ci]), _merge_block_group(e_chunk[pj:cj]))
        for pi, ci, pj, cj in spans
    ]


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
        num_rows = len(src_rows) if src_rows else len(ar_rows)
        num_cols = max((len(r) for r in (src_rows or ar_rows)), default=0)
        entry["table_rows"] = src_rows
        entry["arabic_table_rows"] = ar_rows
        entry["num_rows"] = num_rows
        entry["num_cols"] = num_cols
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
    arabic_blocks, english_blocks = [], []

    if sep_idx is not None:
        arabic_blocks = [
            p for p in paras[:sep_idx]
            if str(p.get("text", "")).strip() or p.get("table_rows")
        ]
        english_blocks = [
            p for p in paras[sep_idx + 1 :]
            if str(p.get("text", "")).strip() or p.get("table_rows")
        ]
    else:
        for p in paras or []:
            text = str(p.get("text", "")).strip()
            has_rows = bool(p.get("table_rows"))
            if (not text and not has_rows) or text.startswith("--- Original"):
                continue
            if _block_has_arabic(p):
                arabic_blocks.append(p)
            else:
                english_blocks.append(p)
    return arabic_blocks, english_blocks


def diagnose_alignment(paras) -> dict:
    """Inspects Arabic vs English block balance before review to report misalignment early."""
    ar_blocks, en_blocks = _partition_arabic_english_blocks(paras)
    ar_chunks, ar_tables = _split_blocks_by_tables(ar_blocks)
    en_chunks, en_tables = _split_blocks_by_tables(en_blocks)

    ar_cnt = len(ar_blocks)
    en_cnt = len(en_blocks)
    mismatch_diff = abs(ar_cnt - en_cnt)
    has_both = ar_cnt > 0 and en_cnt > 0
    needs_dp = has_both and (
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
        "mismatch_diff": mismatch_diff,
        "used_proportional_dp": needs_dp,
        "warning_ar": warning_ar,
    }


def smart_align(paras):
    """
    Aligns Arabic blocks above DOC_SEPARATOR with English blocks below DOC_SEPARATOR:
    - Tables always anchor to tables.
    - Equal-length narrative chunks align 1-to-1 verbatim.
    - Mismatched narrative chunks (e.g., PDF line breaks) automatically use monotonic DP
      proportional alignment so paragraphs never drift out of sync.
    """
    arabic_blocks, english_blocks = _partition_arabic_english_blocks(paras)
    ar_chunks, ar_tables = _split_blocks_by_tables(arabic_blocks)
    en_chunks, en_tables = _split_blocks_by_tables(english_blocks)

    segments = []
    seg_id = 1

    if len(ar_tables) == len(en_tables):
        for idx in range(len(en_chunks)):
            a_chunk = ar_chunks[idx]
            e_chunk = en_chunks[idx]
            if len(a_chunk) == len(e_chunk):
                for ar_p, en_p in zip(a_chunk, e_chunk):
                    segments.append(_make_aligned_entry(seg_id, en_p, ar_p))
                    seg_id += 1
            elif a_chunk and e_chunk:
                for ar_p, en_p in _align_chunk_proportionally(a_chunk, e_chunk):
                    segments.append(_make_aligned_entry(seg_id, en_p, ar_p))
                    seg_id += 1
            else:
                for j in range(max(len(a_chunk), len(e_chunk))):
                    ar_p = a_chunk[j] if j < len(a_chunk) else None
                    en_p = e_chunk[j] if j < len(e_chunk) else None
                    segments.append(_make_aligned_entry(seg_id, en_p, ar_p))
                    seg_id += 1

            if idx < len(en_tables):
                segments.append(_make_aligned_entry(seg_id, en_tables[idx], ar_tables[idx]))
                seg_id += 1
        return segments

    # Mismatched table counts (e.g., Arabic pushed as bullets while English has a native table)
    flat_ar_non_tables = [b for ch in ar_chunks for b in ch]
    flat_en_non_tables = [b for ch in en_chunks for b in ch]
    paired_non_tables = _align_chunk_proportionally(flat_ar_non_tables, flat_en_non_tables)

    nt_cursor = 0
    ar_tbl_cursor = 0
    en_non_tbl_idx = 0

    for en_b in english_blocks:
        if _normalize_block_type(en_b) == "table":
            ar_t = ar_tables[ar_tbl_cursor] if ar_tbl_cursor < len(ar_tables) else None
            if ar_t is not None:
                ar_tbl_cursor += 1
            segments.append(_make_aligned_entry(seg_id, en_b, ar_t))
            seg_id += 1
        else:
            if nt_cursor < len(paired_non_tables):
                ar_p, en_p = paired_non_tables[nt_cursor]
                segments.append(_make_aligned_entry(seg_id, en_p, ar_p))
                seg_id += 1
                nt_cursor += 1
            en_non_tbl_idx += 1

    while nt_cursor < len(paired_non_tables):
        ar_p, en_p = paired_non_tables[nt_cursor]
        segments.append(_make_aligned_entry(seg_id, en_p, ar_p))
        seg_id += 1
        nt_cursor += 1

    while ar_tbl_cursor < len(ar_tables):
        segments.append(_make_aligned_entry(seg_id, None, ar_tables[ar_tbl_cursor]))
        ar_tbl_cursor += 1
        seg_id += 1

    return segments


def import_existing_drive_translation(paras, glossary_pairs):
    """Imports a Google Doc that already has Arabic text/tables inside Drive without calling AI."""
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
# 6. CORE GEMINI CALLER (AUTO-QUARANTINE & SEAMLESS LIVE RECOVERY)
# ==========================================
def _is_retryable(err_str: str) -> bool:
    low = (err_str or "").lower()
    return any(kw in low for kw in RETRYABLE_KEYWORDS)


def _is_quota_error(err_str: str) -> bool:
    low = (err_str or "").lower()
    return any(kw in low for kw in QUOTA_KEYWORDS)


def _is_model_unavailable_error(err_str: str) -> bool:
    low = (err_str or "").lower()
    return any(kw in low for kw in MODEL_UNAVAILABLE_KEYWORDS)


def _backoff_sleep(attempt: int):
    time.sleep(min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS))


def _record_error(msg: str, error_sink=None):
    if error_sink is not None:
        error_sink.append(msg)


def _invoke_gemini_once(
    model_name: str,
    prompt: str,
    schema_type,
    api_key: str,
    system_instruction: str = None,
    temperature: float = 0.1,
):
    client = _make_client(api_key)
    cfg_kwargs = {
        "response_mime_type": "application/json",
        "response_schema": schema_type,
        "safety_settings": safety_settings,
        "temperature": temperature,
    }
    if system_instruction:
        cfg_kwargs["system_instruction"] = system_instruction
    cfg = types.GenerateContentConfig(**cfg_kwargs)
    response = client.models.generate_content(model=model_name, contents=prompt, config=cfg)
    raw_text = (getattr(response, "text", None) or "").replace("```json", "").replace("```", "").strip()
    match = re.search(r"\{.*\}", raw_text, re.DOTALL)
    if match:
        raw_text = match.group(0)
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError("Model returned non-object JSON payload.")
    return parsed


def _call_gemini(
    model_name: str,
    prompt: str,
    schema_type,
    api_key: str,
    system_instruction: str = None,
    temperature: float = 0.1,
    is_admin_pool: bool = False,
    used_model_out=None,
    error_sink=None,
):
    """
    Calls Gemini with automatic dead-model quarantine and seamless live recovery:
    If model_name is deprecated/404/retired/unsupported, immediately quarantines it
    across all threads, force-refreshes live model discovery once, and retries on
    the next healthy live model within the same execution.
    """
    if not GENAI_AVAILABLE or not api_key:
        raise ValueError("Google GenAI SDK missing or no Gemini API key configured.")

    clean_model = _normalize_model_name(model_name)
    tried = set()
    active_key = api_key
    last_exc = None

    if clean_model and not _is_model_quarantined(clean_model):
        tried.add(clean_model)
        try:
            parsed = _invoke_gemini_once(
                clean_model,
                prompt,
                schema_type,
                api_key=active_key,
                system_instruction=system_instruction,
                temperature=temperature,
            )
            if isinstance(used_model_out, list):
                used_model_out.append(clean_model)
            return parsed
        except Exception as e:
            last_exc = e
            err_s = str(e)
            if not _is_model_unavailable_error(err_s):
                raise
            _quarantine_model(clean_model)
            _record_error(f"[Quarantined:{clean_model}] {err_s}", error_sink)
    else:
        tried.add(clean_model)

    refreshed_models = _discover_models_live(is_admin=is_admin_pool, force_refresh=True)
    for cand in refreshed_models:
        cand_clean = _normalize_model_name(cand)
        if not cand_clean or cand_clean in tried or _is_model_quarantined(cand_clean):
            continue
        tried.add(cand_clean)
        try:
            parsed = _invoke_gemini_once(
                cand_clean,
                prompt,
                schema_type,
                api_key=active_key,
                system_instruction=system_instruction,
                temperature=temperature,
            )
            if isinstance(used_model_out, list):
                used_model_out.append(cand_clean)
            return parsed
        except Exception as rec_err:
            last_exc = rec_err
            rec_s = str(rec_err)
            if _is_model_unavailable_error(rec_s):
                _quarantine_model(cand_clean)
                _record_error(f"[Quarantined:{cand_clean}] {rec_s}", error_sink)
                continue
            if _is_quota_error(rec_s):
                alt_key = _pick_alternate_api_key(active_key)
                if alt_key and alt_key != active_key:
                    active_key = alt_key
                    try:
                        parsed = _invoke_gemini_once(
                            cand_clean,
                            prompt,
                            schema_type,
                            api_key=active_key,
                            system_instruction=system_instruction,
                            temperature=temperature,
                        )
                        if isinstance(used_model_out, list):
                            used_model_out.append(cand_clean)
                        return parsed
                    except Exception as retry_err:
                        last_exc = retry_err
                        if _is_model_unavailable_error(str(retry_err)):
                            _quarantine_model(cand_clean)
                            continue
            raise

    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"No healthy Gemini models available after quarantining '{clean_model}'.")


# ==========================================
# 7. STAGE 0: ARTICLE CONTINUITY BRIEF
# ==========================================
def extract_article_brief(english_paragraphs, models=None, api_key=None, error_sink=None) -> str:
    """Runs one lightweight call over the opening ~350 words to lock in speaker gender & tone."""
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
    models = models or get_filtered_live_models()
    is_admin_pool = _is_admin_model_list(models)
    chosen_key = api_key or _get_next_api_key_threadsafe()
    if not GENAI_AVAILABLE or not chosen_key:
        return ""

    prompt = f"""Analyze this opening excerpt from a 12-Step recovery article and produce the continuity brief.

<excerpt>
{excerpt}
</excerpt>"""

    active_key = chosen_key
    for model_name in models[:2]:
        if _is_model_quarantined(model_name):
            continue
        try:
            parsed = _call_gemini(
                model_name,
                prompt,
                ArticleBriefResult,
                api_key=active_key,
                system_instruction=BRIEF_SYSTEM_INSTRUCTION,
                temperature=0.0,
                is_admin_pool=is_admin_pool,
                error_sink=error_sink,
            )
            gender = str(parsed.get("narrator_gender", "neutral_or_impersonal")).strip()
            perspective = str(parsed.get("speaker_perspective", "")).strip()
            tone = str(parsed.get("tone_and_genre", "")).strip()
            entities = str(parsed.get("key_entities_and_pronouns", "")).strip()
            lines = [
                f"- Narrator Gender: {gender}",
                f"- Perspective: {perspective}" if perspective else "",
                f"- Tone & Genre: {tone}" if tone else "",
                f"- Key Entities & Pronouns: {entities}" if entities else "",
            ]
            return "\n".join([ln for ln in lines if ln])
        except Exception as e:
            _record_error(f"[Brief:{model_name}] {e}", error_sink)
            if _is_quota_error(str(e)):
                active_key = _pick_alternate_api_key(active_key)
    return ""


# ==========================================
# 8. LITERARY 12-STEP TRANSLATION, AUTO-POLISH & REVIEW FUNCTIONS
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
):
    models = models or get_filtered_live_models()
    is_admin_pool = _is_admin_model_list(models)
    active_key = api_key or _get_next_api_key_threadsafe()
    if not GENAI_AVAILABLE or not active_key or not draft_arabic.strip():
        return {"polished_arabic": draft_arabic, "audit_notes": "", "model_used": ""}

    micro_glossary = format_micro_glossary(english, glossary_pairs)
    brief_block = f"<article_brief>\n{article_brief}\n</article_brief>\n\n" if article_brief else ""
    ctx_block = (
        f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n"
        if prev_context else ""
    )
    prompt = f"""{brief_block}{ctx_block}<glossary>
{micro_glossary}
</glossary>

Audit and polish this Arabic translation against its English source:

<english_source>
{english}
</english_source>

<pass1_arabic_draft>
{draft_arabic}
</pass1_arabic_draft>"""

    sys_inst = system_instruction_override or AUTO_POLISH_SYSTEM_INSTRUCTION
    candidate_models = _filter_healthy_models(models) or _discover_models_live(is_admin=is_admin_pool, force_refresh=True)

    for model_name in candidate_models[:3]:
        if _is_model_quarantined(model_name):
            continue
        for attempt in range(MAX_SINGLE_RETRIES):
            try:
                used_out = []
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    PolishSingleResult,
                    api_key=active_key,
                    system_instruction=sys_inst,
                    temperature=0.1,
                    is_admin_pool=is_admin_pool,
                    used_model_out=used_out,
                    error_sink=error_sink,
                )
                pol_out = _clean_output_text(parsed.get("polished_arabic", ""))
                if pol_out:
                    return {
                        "polished_arabic": pol_out,
                        "audit_notes": str(parsed.get("audit_notes", "")).strip(),
                        "model_used": used_out[-1] if used_out else model_name,
                    }
            except Exception as e:
                _record_error(f"[Polish:{model_name}] {e}", error_sink)
                if _is_quota_error(str(e)):
                    active_key = _pick_alternate_api_key(active_key)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
    return {"polished_arabic": draft_arabic, "audit_notes": "", "model_used": ""}


def _safe_select_polished(english_text: str, pass1_ar: str, pass2_ar: str, glossary_pairs) -> str:
    """Accepts Pass 2/3 only if it does not truncate, leak English, or drop glossary terms Pass 1 got right."""
    p1 = _clean_output_text(pass1_ar)
    p2 = _clean_output_text(pass2_ar)
    if not p2:
        return p1
    if not p1:
        return p2
    if _pass2_over_condensed(english_text, p1, p2):
        return p1
    if _looks_truncated(english_text, p2) and not _looks_truncated(english_text, p1):
        return p1
    if _has_english_leakage(english_text, p2) and not _has_english_leakage(english_text, p1):
        return p1
    p1_missed = _find_missing_glossary_terms(english_text, p1, glossary_pairs)
    p2_missed = _find_missing_glossary_terms(english_text, p2, glossary_pairs)
    if len(p2_missed) > len(p1_missed):
        return p1
    return p2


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
):
    models = models or get_filtered_live_models()
    is_admin_pool = _is_admin_model_list(models)
    active_key = api_key or _get_next_api_key_threadsafe()
    micro_glossary = format_micro_glossary(english, glossary_pairs)
    local_notes = compute_local_glossary_notes(english, glossary_pairs)

    brief_block = f"<article_brief>\n{article_brief}\n</article_brief>\n\n" if article_brief else ""
    ctx_block = (
        f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n"
        if prev_context else ""
    )
    repair_block = ""
    if repair_issues:
        issue_lines = "\n".join(f"- {iss}" for iss in repair_issues)
        repair_block = (
            f"<quality_correction_required>\n"
            f"A previous attempt failed automated quality checks:\n{issue_lines}\n"
            f"Fix ALL listed issues completely while translating every single sentence faithfully.\n"
            f"</quality_correction_required>\n\n"
        )
        if previous_draft:
            repair_block += f"<previous_flawed_attempt>\n{previous_draft}\n</previous_flawed_attempt>\n\n"

    type_attr = f' type="{block_type}"' if block_type and block_type != "paragraph" else ""
    prompt = f"""{brief_block}{ctx_block}{repair_block}<glossary>
{micro_glossary}
</glossary>

Translate the following English block completely into natural Arabic:

<source{type_attr}>
{english}
</source>"""

    ar_out = ""
    used_model = ""
    audit_notes = ""
    candidate_models = _filter_healthy_models(models) or _discover_models_live(is_admin=is_admin_pool, force_refresh=True)

    for model_name in candidate_models[:3]:
        if _is_model_quarantined(model_name):
            continue
        for attempt in range(MAX_SINGLE_RETRIES):
            try:
                used_out = []
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    LeanTranslationResult,
                    api_key=active_key,
                    system_instruction=TRANSLATOR_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                    is_admin_pool=is_admin_pool,
                    used_model_out=used_out,
                    error_sink=error_sink,
                )
                candidate = _clean_output_text(parsed.get("arabic_translation", ""))
                if candidate:
                    ar_out = candidate
                    used_model = used_out[-1] if used_out else model_name
                    break
            except Exception as e:
                _record_error(f"[{model_name}] {e}", error_sink)
                if _is_quota_error(str(e)):
                    active_key = _pick_alternate_api_key(active_key)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
        if ar_out:
            break

    if not ar_out:
        return {"arabic_translation": "", "glossary_notes": "⚠ Error", "model_used": "", "audit_notes": ""}

    if auto_polish and not repair_issues:
        pol = _polish_single_with_ai(
            english,
            ar_out,
            glossary_pairs,
            models=models,
            api_key=active_key,
            error_sink=error_sink,
            article_brief=article_brief,
            prev_context=prev_context,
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
                models=models,
                api_key=active_key,
                error_sink=error_sink,
                article_brief=article_brief,
                prev_context=prev_context,
                auto_polish=False,
                repair_issues=issues,
                previous_draft=ar_out,
                block_type=block_type,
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


def polish_batch_with_fallback(
    batch_pairs,
    glossary_pairs,
    models=None,
    api_key=None,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
    system_instruction_override: str = None,
):
    """Pass 2 (or Pass 3) batch Polish with strict fallback to input drafts on any failure or regression."""
    models = models or get_filtered_live_models()
    is_admin_pool = _is_admin_model_list(models)
    active_key = api_key or _get_next_api_key_threadsafe()
    if not GENAI_AVAILABLE or not active_key or not batch_pairs:
        return [
            {
                "id": int(s.get("id", 0)),
                "arabic_translation": s.get("arabic_translation", ""),
                "glossary_notes": compute_local_glossary_notes(s.get("english", ""), glossary_pairs),
                "model_used": s.get("model_used", ""),
                "audit_notes": "",
            }
            for s in batch_pairs
        ]

    combined_eng = "\n".join([s.get("english", "") for s in batch_pairs])
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    brief_block = f"<article_brief>\n{article_brief}\n</article_brief>\n\n" if article_brief else ""
    ctx_block = (
        f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n"
        if prev_context else ""
    )
    payload_blocks = "\n\n".join(
        [
            f"<segment id=\"{s.get('id', 0)}\" type=\"{_normalize_block_type(s)}\">\n"
            f"<english_source>\n{s.get('english', '')}\n</english_source>\n"
            f"<pass1_arabic_draft>\n{s.get('arabic_translation', '')}\n</pass1_arabic_draft>\n"
            f"</segment>"
            for s in batch_pairs
        ]
    )

    prompt = f"""{brief_block}{ctx_block}<glossary>
{micro_glossary}
</glossary>

Audit and polish every segment below. Return one item per segment ID.

<segments>
{payload_blocks}
</segments>"""

    sys_inst = system_instruction_override or AUTO_POLISH_SYSTEM_INSTRUCTION
    by_id = {}
    notes_by_id = {}
    used_model = ""
    candidate_models = _filter_healthy_models(models) or _discover_models_live(is_admin=is_admin_pool, force_refresh=True)

    for model_name in candidate_models[:3]:
        if _is_model_quarantined(model_name):
            continue
        for attempt in range(MAX_BATCH_RETRIES):
            try:
                used_out = []
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    PolishBatchResult,
                    api_key=active_key,
                    system_instruction=sys_inst,
                    temperature=0.1,
                    is_admin_pool=is_admin_pool,
                    used_model_out=used_out,
                    error_sink=error_sink,
                )
                for item in parsed.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    try:
                        item_id = int(item.get("id"))
                    except (TypeError, ValueError):
                        continue
                    pol_val = _clean_output_text(item.get("polished_arabic", ""))
                    if pol_val:
                        by_id[item_id] = pol_val
                        notes_by_id[item_id] = str(item.get("audit_notes", "")).strip()
                if len(by_id) == len(batch_pairs):
                    used_model = used_out[-1] if used_out else model_name
                    break
            except Exception as e:
                _record_error(f"[PolishBatch:{model_name}] {e}", error_sink)
                if _is_quota_error(str(e)):
                    active_key = _pick_alternate_api_key(active_key)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
        if len(by_id) == len(batch_pairs):
            break

    results = []
    for s in batch_pairs:
        seg_id = int(s.get("id", 0))
        eng_text = s.get("english", "")
        btype = _normalize_block_type(s)
        pass1_ar = _clean_output_text(s.get("arabic_translation", ""))
        pass2_ar = by_id.get(seg_id, "")
        final_ar = _safe_select_polished(eng_text, pass1_ar, pass2_ar, glossary_pairs)
        seg_model = used_model or s.get("model_used", "")

        issues = _inspect_translation_issues(eng_text, final_ar, glossary_pairs)
        if issues:
            repaired = translate_with_ai(
                eng_text,
                glossary_pairs,
                models=models,
                api_key=active_key,
                error_sink=error_sink,
                article_brief=article_brief,
                prev_context=prev_context,
                auto_polish=False,
                repair_issues=issues,
                previous_draft=final_ar,
                block_type=btype,
            )
            rep_ar = _clean_output_text(repaired.get("arabic_translation", ""))
            if rep_ar:
                new_issues = _inspect_translation_issues(eng_text, rep_ar, glossary_pairs)
                if len(new_issues) < len(issues) or (
                    "translation_looks_truncated_or_summarized" in issues and len(rep_ar) > len(final_ar)
                ):
                    final_ar = rep_ar
                    if repaired.get("model_used"):
                        seg_model = repaired["model_used"]

        local_notes = compute_local_glossary_notes(eng_text, glossary_pairs)
        if not final_ar:
            local_notes = "⚠ Error"

        results.append({
            "id": seg_id,
            "arabic_translation": final_ar,
            "glossary_notes": local_notes,
            "model_used": seg_model,
            "audit_notes": notes_by_id.get(seg_id, ""),
        })
    return results


def translate_batch_with_fallback(
    batch_segments,
    glossary_pairs,
    models=None,
    api_key=None,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
    auto_polish: bool = False,
):
    models = models or get_filtered_live_models()
    is_admin_pool = _is_admin_model_list(models)
    active_key = api_key or _get_next_api_key_threadsafe()
    if not GENAI_AVAILABLE or not active_key:
        _record_error("Google GenAI SDK missing or GEMINI_API_KEYS not configured.", error_sink)
        return [
            {"id": s.get("id", 0), "arabic_translation": "", "glossary_notes": "⚠ Error", "model_used": ""}
            for s in batch_segments
        ]

    combined_eng = "\n".join([s.get("english", "") for s in batch_segments])
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    brief_block = f"<article_brief>\n{article_brief}\n</article_brief>\n\n" if article_brief else ""
    ctx_block = (
        f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n"
        if prev_context else ""
    )
    input_payload = "\n\n".join(
        [
            f"<segment id=\"{s.get('id', 0)}\" type=\"{_normalize_block_type(s)}\">\n{s.get('english', '')}\n</segment>"
            for s in batch_segments
        ]
    )

    prompt = f"""{brief_block}{ctx_block}<glossary>
{micro_glossary}
</glossary>

Translate every segment inside <segments> completely into natural Arabic. Return one item per segment ID.

<segments>
{input_payload}
</segments>"""

    by_id = {}
    used_model = ""
    candidate_models = _filter_healthy_models(models) or _discover_models_live(is_admin=is_admin_pool, force_refresh=True)

    for model_name in candidate_models[:3]:
        if _is_model_quarantined(model_name):
            continue
        for attempt in range(MAX_BATCH_RETRIES):
            try:
                used_out = []
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    LeanTranslationBatchResult,
                    api_key=active_key,
                    system_instruction=TRANSLATOR_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                    is_admin_pool=is_admin_pool,
                    used_model_out=used_out,
                    error_sink=error_sink,
                )
                for item in parsed.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    try:
                        item_id = int(item.get("id"))
                    except (TypeError, ValueError):
                        continue
                    ar_val = _clean_output_text(item.get("arabic_translation", ""))
                    if ar_val:
                        by_id[item_id] = ar_val
                if len(by_id) == len(batch_segments):
                    used_model = used_out[-1] if used_out else model_name
                    break
            except Exception as e:
                _record_error(f"[{model_name}] {e}", error_sink)
                if _is_quota_error(str(e)):
                    active_key = _pick_alternate_api_key(active_key)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
        if len(by_id) == len(batch_segments):
            break

    pass1_results = []
    for s in batch_segments:
        seg_id = int(s.get("id", 0))
        eng_text = s.get("english", "")
        btype = _normalize_block_type(s)
        local_notes = compute_local_glossary_notes(eng_text, glossary_pairs)
        ar_val = by_id.get(seg_id, "")
        seg_model = used_model

        if not ar_val or _looks_truncated(eng_text, ar_val):
            res = translate_with_ai(
                eng_text,
                glossary_pairs,
                models=models,
                api_key=active_key,
                error_sink=error_sink,
                article_brief=article_brief,
                prev_context=prev_context,
                auto_polish=False,
                block_type=btype,
            )
            retry_ar = _clean_output_text(res.get("arabic_translation", ""))
            if len(retry_ar) > len(ar_val):
                ar_val = retry_ar
                if res.get("model_used"):
                    seg_model = res["model_used"]

        if not auto_polish and ar_val:
            issues = _inspect_translation_issues(eng_text, ar_val, glossary_pairs)
            if issues:
                repaired = translate_with_ai(
                    eng_text,
                    glossary_pairs,
                    models=models,
                    api_key=active_key,
                    error_sink=error_sink,
                    article_brief=article_brief,
                    prev_context=prev_context,
                    auto_polish=False,
                    repair_issues=issues,
                    previous_draft=ar_val,
                    block_type=btype,
                )
                rep_ar = _clean_output_text(repaired.get("arabic_translation", ""))
                if rep_ar:
                    new_issues = _inspect_translation_issues(eng_text, rep_ar, glossary_pairs)
                    if len(new_issues) < len(issues) or (
                        "translation_looks_truncated_or_summarized" in issues and len(rep_ar) > len(ar_val)
                    ):
                        ar_val = rep_ar
                        if repaired.get("model_used"):
                            seg_model = repaired["model_used"]

        if not ar_val:
            local_notes = "⚠ Error"

        pass1_results.append({
            "id": seg_id,
            "block_type": btype,
            "english": eng_text,
            "arabic_translation": ar_val,
            "glossary_notes": local_notes,
            "model_used": seg_model,
        })

    if auto_polish:
        return polish_batch_with_fallback(
            pass1_results,
            glossary_pairs,
            models=models,
            api_key=active_key,
            error_sink=error_sink,
            article_brief=article_brief,
            prev_context=prev_context,
        )

    return [
        {
            "id": r["id"],
            "arabic_translation": r["arabic_translation"],
            "glossary_notes": r["glossary_notes"],
            "model_used": r["model_used"],
        }
        for r in pass1_results
    ]


# ==========================================
# 9. STRUCTURED TABLE TRANSLATION, POLISH & REVIEW
# ==========================================
def _extract_validated_table_rows(parsed_rows_raw, src_rows):
    """Validates exact row_id coverage and exact column counts for every row."""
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
        if r_idx not in by_rid:
            return None
        a_row = by_rid[r_idx]
        if len(a_row) != len(s_row):
            return None
        ordered.append(a_row)
    return ordered


def _translate_table_row_with_ai(
    row_idx: int,
    row_cells: list,
    header_row_en: list,
    header_row_ar: list,
    glossary_pairs,
    models=None,
    api_key=None,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
):
    """Translates a single table row with exact column count validation and cell-by-cell fallback."""
    models = models or get_filtered_live_models()
    is_admin_pool = _is_admin_model_list(models)
    active_key = api_key or _get_next_api_key_threadsafe()
    expected_cols = len(row_cells)
    row_text_joined = " | ".join(_clean_cell_text(c) for c in row_cells)
    micro_glossary = format_micro_glossary(row_text_joined, glossary_pairs)

    brief_block = f"<article_brief>\n{article_brief}\n</article_brief>\n\n" if article_brief else ""
    ctx_parts = []
    if prev_context:
        ctx_parts.append(prev_context)
    if row_idx > 0 and header_row_en:
        ctx_parts.append(f"Table Header Row (English): {json.dumps(header_row_en, ensure_ascii=False)}")
    if row_idx > 0 and header_row_ar:
        ctx_parts.append(f"Table Header Row (Arabic): {json.dumps(header_row_ar, ensure_ascii=False)}")
    ctx_block = (
        f"<read_only_context>\n" + "\n".join(ctx_parts) + "\n</read_only_context>\n\n"
        if ctx_parts else ""
    )

    prompt = f"""{brief_block}{ctx_block}<glossary>
{micro_glossary}
</glossary>

Translate row #{row_idx} below into Arabic. You MUST return EXACTLY {expected_cols} strings in 'cells' matching the exact column order.

<source_row>
{json.dumps(row_cells, ensure_ascii=False)}
</source_row>"""

    ar_row = None
    used_model = ""
    candidate_models = _filter_healthy_models(models) or _discover_models_live(is_admin=is_admin_pool, force_refresh=True)

    for model_name in candidate_models[:3]:
        if _is_model_quarantined(model_name):
            continue
        for attempt in range(MAX_SINGLE_RETRIES):
            try:
                used_out = []
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    SingleTableRowResult,
                    api_key=active_key,
                    system_instruction=TABLE_TRANSLATOR_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                    is_admin_pool=is_admin_pool,
                    used_model_out=used_out,
                    error_sink=error_sink,
                )
                cells = parsed.get("cells")
                if isinstance(cells, list) and len(cells) == expected_cols:
                    ar_row = [_clean_output_text(_clean_cell_text(c)) for c in cells]
                    used_model = used_out[-1] if used_out else model_name
                    break
            except Exception as e:
                _record_error(f"[TableRow:{model_name}] {e}", error_sink)
                if _is_quota_error(str(e)):
                    active_key = _pick_alternate_api_key(active_key)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
        if ar_row is not None:
            break

    if ar_row is None:
        ar_row = [""] * expected_cols

    for c_idx, en_cell in enumerate(row_cells):
        en_s = _clean_cell_text(en_cell)
        if not en_s:
            ar_row[c_idx] = ""
            continue
        if not _cell_is_complete(en_s, ar_row[c_idx]):
            col_hdr = header_row_en[c_idx] if header_row_en and c_idx < len(header_row_en) else ""
            cell_ctx = f"Table cell in column '{col_hdr}' (row {row_idx}). Keep concise for table cell." if col_hdr else f"Table cell (row {row_idx})."
            if prev_context:
                cell_ctx = f"{prev_context}\n{cell_ctx}"
            cell_res = translate_with_ai(
                en_s,
                glossary_pairs,
                models=models,
                api_key=active_key,
                error_sink=error_sink,
                article_brief=article_brief,
                prev_context=cell_ctx,
                auto_polish=False,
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
    models=None,
    api_key=None,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
):
    """Pass 2 auto-polish for tables with per-cell _safe_select_polished guards."""
    models = models or get_filtered_live_models()
    is_admin_pool = _is_admin_model_list(models)
    active_key = api_key or _get_next_api_key_threadsafe()
    if not GENAI_AVAILABLE or not active_key or not src_rows or not _table_rows_shape_valid(src_rows, pass1_rows):
        return pass1_rows, "", ""

    combined_eng = mirror_table_rows_to_text(src_rows)
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    brief_block = f"<article_brief>\n{article_brief}\n</article_brief>\n\n" if article_brief else ""
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""

    src_payload = [{"row_id": r_idx, "cells": r} for r_idx, r in enumerate(src_rows)]
    p1_payload = [{"row_id": r_idx, "cells": r} for r_idx, r in enumerate(pass1_rows)]

    prompt = f"""{brief_block}{ctx_block}<glossary>
{micro_glossary}
</glossary>

Audit and polish this Arabic table translation against the English source table.
Return EXACTLY {len(src_rows)} rows with the exact same column count per row.

<english_source_table>
{json.dumps(src_payload, ensure_ascii=False)}
</english_source_table>

<pass1_arabic_table>
{json.dumps(p1_payload, ensure_ascii=False)}
</pass1_arabic_table>"""

    candidate_models = _filter_healthy_models(models) or _discover_models_live(is_admin=is_admin_pool, force_refresh=True)
    for model_name in candidate_models[:3]:
        if _is_model_quarantined(model_name):
            continue
        for attempt in range(MAX_SINGLE_RETRIES):
            try:
                used_out = []
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    TablePolishResult,
                    api_key=active_key,
                    system_instruction=TABLE_POLISH_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                    is_admin_pool=is_admin_pool,
                    used_model_out=used_out,
                    error_sink=error_sink,
                )
                pol_rows = _extract_validated_table_rows(parsed.get("rows"), src_rows)
                if pol_rows is not None:
                    safe_rows = []
                    for s_row, p1_row, p2_row in zip(src_rows, pass1_rows, pol_rows):
                        safe_row = []
                        for en_c, p1_c, p2_c in zip(s_row, p1_row, p2_row):
                            if not _clean_cell_text(en_c):
                                safe_row.append("")
                            else:
                                safe_row.append(
                                    _clean_cell_text(_safe_select_polished(en_c, p1_c, p2_c, glossary_pairs))
                                )
                        safe_rows.append(safe_row)
                    return (
                        safe_rows,
                        str(parsed.get("audit_notes", "")).strip(),
                        used_out[-1] if used_out else model_name,
                    )
            except Exception as e:
                _record_error(f"[TablePolish:{model_name}] {e}", error_sink)
                if _is_quota_error(str(e)):
                    active_key = _pick_alternate_api_key(active_key)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break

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
):
    """
    Translates an entire table in one structured call with strict row/column validation,
    automatic row-by-row fallback, cell-by-cell fallback, and Pass 2 cell-guarded polish.
    Always mirrors user_table_rows into user_arabic.
    """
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

    models = models or get_filtered_live_models()
    is_admin_pool = _is_admin_model_list(models)
    active_key = api_key or _get_next_api_key_threadsafe()
    combined_eng = mirror_table_rows_to_text(src_rows)
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    local_notes = compute_local_glossary_notes(combined_eng, glossary_pairs)

    if not GENAI_AVAILABLE or not active_key:
        _record_error("Google GenAI SDK missing or GEMINI_API_KEYS not configured.", error_sink)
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

    brief_block = f"<article_brief>\n{article_brief}\n</article_brief>\n\n" if article_brief else ""
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""
    src_payload = [{"row_id": r_idx, "cells": r} for r_idx, r in enumerate(src_rows)]
    col_counts_desc = ", ".join(f"row {idx}: {len(r)} cells" for idx, r in enumerate(src_rows))

    prompt = f"""{brief_block}{ctx_block}<glossary>
{micro_glossary}
</glossary>

Translate the entire table below into natural Arabic.
MANDATORY STRUCTURE: Return EXACTLY {len(src_rows)} rows with row_id 0..{len(src_rows) - 1} and exact cell counts ({col_counts_desc}).

<source_table>
{json.dumps(src_payload, ensure_ascii=False)}
</source_table>"""

    ar_rows = None
    used_model = ""
    candidate_models = _filter_healthy_models(models) or _discover_models_live(is_admin=is_admin_pool, force_refresh=True)

    for model_name in candidate_models[:3]:
        if _is_model_quarantined(model_name):
            continue
        for attempt in range(MAX_BATCH_RETRIES):
            try:
                used_out = []
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    TableTranslationResult,
                    api_key=active_key,
                    system_instruction=TABLE_TRANSLATOR_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                    is_admin_pool=is_admin_pool,
                    used_model_out=used_out,
                    error_sink=error_sink,
                )
                validated = _extract_validated_table_rows(parsed.get("rows"), src_rows)
                if validated is not None:
                    ar_rows = validated
                    used_model = used_out[-1] if used_out else model_name
                    break
            except Exception as e:
                _record_error(f"[Table:{model_name}] {e}", error_sink)
                if _is_quota_error(str(e)):
                    active_key = _pick_alternate_api_key(active_key)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
        if ar_rows is not None:
            break

    if ar_rows is None or not _table_rows_all_complete(src_rows, ar_rows):
        if ar_rows is None:
            ar_rows = [["" for _ in r] for r in src_rows]
        header_en = src_rows[0] if src_rows else []
        header_ar = []
        for r_idx, s_row in enumerate(src_rows):
            if r_idx > 0 and ar_rows:
                header_ar = ar_rows[0]
            row_ok = len(ar_rows[r_idx]) == len(s_row) and all(
                _cell_is_complete(en_c, ar_c) for en_c, ar_c in zip(s_row, ar_rows[r_idx])
            )
            if not row_ok:
                fixed_row, m_row = _translate_table_row_with_ai(
                    row_idx=r_idx,
                    row_cells=s_row,
                    header_row_en=header_en,
                    header_row_ar=header_ar,
                    glossary_pairs=glossary_pairs,
                    models=models,
                    api_key=active_key,
                    error_sink=error_sink,
                    article_brief=article_brief,
                    prev_context=prev_context,
                )
                ar_rows[r_idx] = fixed_row
                if m_row:
                    used_model = m_row

    audit_notes = ""
    if auto_polish and _table_rows_shape_valid(src_rows, ar_rows):
        pol_rows, pol_notes, pol_model = _polish_table_with_ai(
            src_rows=src_rows,
            pass1_rows=ar_rows,
            glossary_pairs=glossary_pairs,
            models=models,
            api_key=active_key,
            error_sink=error_sink,
            article_brief=article_brief,
            prev_context=prev_context,
        )
        if _table_rows_shape_valid(src_rows, pol_rows):
            ar_rows = pol_rows
            audit_notes = pol_notes
            if pol_model:
                used_model = pol_model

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
):
    """
    Reviews a translated table as a structured table, returning cell-level suggestions,
    exact row/column dimensions, status, concise Arabic reasoning, and mirrored text.
    """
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

    models = models or get_filtered_live_models()
    is_admin_pool = _is_admin_model_list(models)
    active_key = api_key or _get_next_api_key_threadsafe()

    if not _table_rows_all_complete(clean_src, clean_orig):
        tr_fill = translate_table_with_ai(
            clean_src,
            glossary_pairs,
            models=models,
            api_key=active_key,
            error_sink=error_sink,
            article_brief=article_brief,
            prev_context=prev_context,
            auto_polish=False,
        )
        filled_rows = tr_fill.get("user_table_rows") or []
        if _table_rows_shape_valid(clean_src, filled_rows):
            for r_idx in range(len(clean_src)):
                for c_idx in range(len(clean_src[r_idx])):
                    if not _cell_is_complete(clean_src[r_idx][c_idx], clean_orig[r_idx][c_idx]):
                        clean_orig[r_idx][c_idx] = filled_rows[r_idx][c_idx]

    combined_eng = mirror_table_rows_to_text(clean_src)
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    brief_block = f"<article_brief>\n{article_brief}\n</article_brief>\n\n" if article_brief else ""
    ctx_block = f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n" if prev_context else ""

    src_payload = [{"row_id": r_idx, "cells": r} for r_idx, r in enumerate(clean_src)]
    orig_payload = [{"row_id": r_idx, "cells": r} for r_idx, r in enumerate(clean_orig)]

    prompt = f"""{brief_block}{ctx_block}<glossary>
{micro_glossary}
</glossary>

Review this Arabic table translation against its English source table.
MANDATORY: Return EXACTLY {len(clean_src)} rows matching the exact source row_id and column counts.

<english_source_table>
{json.dumps(src_payload, ensure_ascii=False)}
</english_source_table>

<original_arabic_table>
{json.dumps(orig_payload, ensure_ascii=False)}
</original_arabic_table>"""

    candidate_models = _filter_healthy_models(models) or _discover_models_live(is_admin=is_admin_pool, force_refresh=True)
    for model_name in candidate_models[:3]:
        if _is_model_quarantined(model_name):
            continue
        for attempt in range(MAX_SINGLE_RETRIES):
            try:
                used_out = []
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    TableReviewResult,
                    api_key=active_key,
                    system_instruction=TABLE_REVIEWER_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                    is_admin_pool=is_admin_pool,
                    used_model_out=used_out,
                    error_sink=error_sink,
                )
                sug_rows = _extract_validated_table_rows(parsed.get("rows"), clean_src)
                if sug_rows is not None:
                    status = _normalize_review_status(parsed.get("status", "minor_edits"))
                    reasoning = str(parsed.get("reasoning", "")).strip()
                    if status == "perfect":
                        sug_rows = [list(r) for r in clean_orig]
                    else:
                        safe_rows = []
                        for s_row, o_row, sug_row in zip(clean_src, clean_orig, sug_rows):
                            safe_r = []
                            for en_c, o_c, sug_c in zip(s_row, o_row, sug_row):
                                if not _clean_cell_text(en_c):
                                    safe_r.append("")
                                else:
                                    safe_r.append(
                                        _clean_cell_text(_safe_select_polished(en_c, o_c, sug_c, glossary_pairs))
                                    )
                            safe_rows.append(safe_r)
                        sug_rows = safe_rows
                    return {
                        "status": status,
                        "original_table_rows": clean_orig,
                        "suggested_table_rows": sug_rows,
                        "user_table_rows": [list(r) for r in sug_rows],
                        "reasoning": reasoning,
                        "model_used": used_out[-1] if used_out else model_name,
                    }
            except Exception as e:
                _record_error(f"[TableReview:{model_name}] {e}", error_sink)
                if _is_quota_error(str(e)):
                    active_key = _pick_alternate_api_key(active_key)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break

    pol_rows, pol_notes, pol_model = _polish_table_with_ai(
        src_rows=clean_src,
        pass1_rows=clean_orig,
        glossary_pairs=glossary_pairs,
        models=models,
        api_key=active_key,
        error_sink=error_sink,
        article_brief=article_brief,
        prev_context=prev_context,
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

    return {
        "status": "major_rewrite",
        "original_table_rows": clean_orig,
        "suggested_table_rows": [list(r) for r in clean_orig],
        "user_table_rows": [list(r) for r in clean_orig],
        "reasoning": "⚠ Error",
        "model_used": "",
    }


def _normalize_review_status(raw_status: str) -> str:
    st_val = str(raw_status or "").strip().lower()
    if st_val in VALID_REVIEW_STATUSES:
        return st_val
    return "minor_edits"


def review_with_ai(
    english: str,
    arabic: str,
    glossary_pairs,
    models=None,
    api_key=None,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
):
    """
    Single-segment Reviewer fallback with circuit-breaker time budget (MAX_SINGLE_REVIEW_SECONDS)
    and safe length-guard so mismatched or short lines NEVER trap the app in endless retries.
    """
    models = models or get_filtered_live_models()
    is_admin_pool = _is_admin_model_list(models)
    active_key = api_key or _get_next_api_key_threadsafe()
    micro_glossary = format_micro_glossary(english, glossary_pairs)

    brief_block = f"<article_brief>\n{article_brief}\n</article_brief>\n\n" if article_brief else ""
    ctx_block = (
        f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n"
        if prev_context else ""
    )
    prompt = f"""{brief_block}{ctx_block}<glossary>
{micro_glossary}
</glossary>

Review this translation pair:

<english_source>
{english}
</english_source>

<original_arabic>
{arabic}
</original_arabic>"""

    t_start = time.time()
    candidate_models = (
        _filter_healthy_models(models)
        or _discover_models_live(is_admin=is_admin_pool, force_refresh=True)
    )[:MAX_SINGLE_REVIEW_MODELS]

    got_api_response = False
    last_model_used = ""

    for model_name in candidate_models:
        if _is_model_quarantined(model_name):
            continue
        if (time.time() - t_start) >= MAX_SINGLE_REVIEW_SECONDS:
            break
        for attempt in range(MAX_SINGLE_RETRIES):
            if (time.time() - t_start) >= MAX_SINGLE_REVIEW_SECONDS:
                break
            try:
                used_out = []
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    ReviewResult,
                    api_key=active_key,
                    system_instruction=REVIEWER_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                    is_admin_pool=is_admin_pool,
                    used_model_out=used_out,
                    error_sink=error_sink,
                )
                got_api_response = True
                last_model_used = used_out[-1] if used_out else model_name
                sug_out = _clean_output_text(parsed.get("suggested_arabic", ""))
                status = _normalize_review_status(parsed.get("status", "minor_edits"))
                if sug_out:
                    if status == "perfect" and arabic.strip():
                        sug_out = arabic.strip()
                    elif _is_review_suggestion_bad(english, arabic, sug_out):
                        # Break cleanly to next model or safe fallback—never burn endless retries
                        break
                    return {
                        "status": status,
                        "suggested_arabic": sug_out,
                        "reasoning": str(parsed.get("reasoning", "")).strip(),
                        "model_used": last_model_used,
                    }
            except Exception as e:
                _record_error(f"[{model_name}] {e}", error_sink)
                if _is_quota_error(str(e)):
                    active_key = _pick_alternate_api_key(active_key)
                if _is_retryable(str(e)) and (time.time() - t_start) < (MAX_SINGLE_REVIEW_SECONDS - 5):
                    _backoff_sleep(attempt)
                else:
                    break

    # If the API responded but length-guard rejected the draft, preserve original Arabic safely
    if got_api_response and arabic.strip():
        return {
            "status": "minor_edits",
            "suggested_arabic": arabic.strip(),
            "reasoning": "⚠️ تم الإبقاء على النص العربي الأصلي لحماية اكتمال المعنى (يُرجى مراجعة تطابق هذه الفقرة يدوياً).",
            "model_used": last_model_used,
        }

    return {"status": "major_rewrite", "suggested_arabic": arabic, "reasoning": "⚠ Error", "model_used": ""}


def review_batch_with_fallback(
    batch_segments,
    glossary_pairs,
    models=None,
    api_key=None,
    error_sink=None,
    article_brief: str = "",
    prev_context: str = "",
):
    models = models or get_filtered_live_models()
    is_admin_pool = _is_admin_model_list(models)
    active_key = api_key or _get_next_api_key_threadsafe()
    if not GENAI_AVAILABLE or not active_key:
        _record_error("Google GenAI SDK missing or GEMINI_API_KEYS not configured.", error_sink)
        return [
            {"id": s.get("id", 0), "status": "major_rewrite", "suggested_arabic": s.get("arabic", ""), "reasoning": "⚠ Error", "model_used": ""}
            for s in batch_segments
        ]

    combined_eng = "\n".join([s.get("english", "") for s in batch_segments])
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    brief_block = f"<article_brief>\n{article_brief}\n</article_brief>\n\n" if article_brief else ""
    ctx_block = (
        f"<read_only_context>\n{prev_context}\n</read_only_context>\n\n"
        if prev_context else ""
    )
    input_payload = "\n\n".join(
        [
            f"<segment id=\"{s.get('id', 0)}\" type=\"{_normalize_block_type(s)}\">\n"
            f"<english_source>\n{s.get('english', '')}\n</english_source>\n"
            f"<original_arabic>\n{s.get('arabic', '')}\n</original_arabic>\n"
            f"</segment>"
            for s in batch_segments
        ]
    )

    prompt = f"""{brief_block}{ctx_block}<glossary>
{micro_glossary}
</glossary>

Review every segment pair inside <segments>. Return one item per segment ID.

<segments>
{input_payload}
</segments>"""

    by_id = {}
    used_model = ""
    candidate_models = _filter_healthy_models(models) or _discover_models_live(is_admin=is_admin_pool, force_refresh=True)

    for model_name in candidate_models[:3]:
        if _is_model_quarantined(model_name):
            continue
        for attempt in range(MAX_BATCH_RETRIES):
            try:
                used_out = []
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    ReviewBatchResult,
                    api_key=active_key,
                    system_instruction=REVIEWER_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                    is_admin_pool=is_admin_pool,
                    used_model_out=used_out,
                    error_sink=error_sink,
                )
                for item in parsed.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    try:
                        item_id = int(item.get("id"))
                    except (TypeError, ValueError):
                        continue
                    if _clean_output_text(item.get("suggested_arabic", "")):
                        by_id[item_id] = item
                if len(by_id) == len(batch_segments):
                    used_model = used_out[-1] if used_out else model_name
                    break
            except Exception as e:
                _record_error(f"[{model_name}] {e}", error_sink)
                if _is_quota_error(str(e)):
                    active_key = _pick_alternate_api_key(active_key)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
        if len(by_id) == len(batch_segments):
            break

    results = []
    for s in batch_segments:
        seg_id = int(s.get("id", 0))
        eng_text = s.get("english", "")
        orig_ar = s.get("arabic", "")

        item = by_id.get(seg_id)
        if item:
            status = _normalize_review_status(item.get("status", "minor_edits"))
            suggested = _clean_output_text(item.get("suggested_arabic", ""))
            reasoning = str(item.get("reasoning", "")).strip()
            if status == "perfect" and orig_ar.strip():
                suggested = orig_ar.strip()

            if not _is_review_suggestion_bad(eng_text, orig_ar, suggested):
                results.append({
                    "id": seg_id,
                    "status": status,
                    "suggested_arabic": suggested,
                    "reasoning": reasoning,
                    "model_used": used_model,
                })
                continue

        res = review_with_ai(
            eng_text,
            orig_ar,
            glossary_pairs,
            models=models,
            api_key=active_key,
            error_sink=error_sink,
            article_brief=article_brief,
            prev_context=prev_context,
        )
        results.append({
            "id": seg_id,
            "status": _normalize_review_status(res.get("status", "minor_edits")),
            "suggested_arabic": res.get("suggested_arabic", "") or orig_ar,
            "reasoning": res.get("reasoning", ""),
            "model_used": res.get("model_used", used_model),
        })
    return results


# ==========================================
# 10. HIGH-LEVEL PIPELINES (TRANSLATOR, REVIEWER, RETRY & DIAGNOSTICS)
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
):
    """
    Returns (processed_segments, model_used).
    Preserves block_type metadata (titles, headings, lists, paragraphs, native tables)
    while running 2-Pass translation (Article Brief -> Pass 1 -> Pass 2 Polish + Guards).
    """
    if not skip_drive_import:
        has_arabic_in_drive = any(_block_has_arabic(p) for p in (paras or []))
        if has_arabic_in_drive:
            imported = import_existing_drive_translation(paras, glossary_pairs)
            if on_batch_done:
                on_batch_done(1, 1, "Imported from Drive")
            return imported, "Imported from Drive"

    models = models or get_filtered_live_models()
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

    text_blocks = [b for b in indexed_blocks if b["block_type"] != "table"]
    table_blocks = [b for b in indexed_blocks if b["block_type"] == "table"]
    batches = build_word_budget_batches(text_blocks, lambda x: x["text"], TARGET_TRANS_WORDS, MAX_TRANS_PARAS)

    keys = [pinned_api_key] if pinned_api_key else (api_keys if api_keys is not None else get_api_key_list())
    keys = [k for k in keys if k]
    if not keys:
        _record_error("No Gemini API keys configured.", error_sink)
        return [], ""

    auto_brief = extract_article_brief(
        [b["text"] for b in indexed_blocks],
        models=models,
        api_key=keys[0],
        error_sink=error_sink,
    )
    if manual_brief_override and auto_brief:
        article_brief = f"MANDATORY ADMIN DIRECTIVES (HIGHEST PRIORITY):\n{manual_brief_override}\n\nAUTO-DETECTED CONTEXT:\n{auto_brief}"
    else:
        article_brief = manual_brief_override or auto_brief

    total_text_batches = len(batches)
    total_table_jobs = len(table_blocks)
    total_steps = (total_text_batches * (2 if auto_polish else 1)) + total_table_jobs
    total_steps = max(total_steps, 1)

    def _run_pass1_batch(b_idx, batch, key_to_use, local_errs=None):
        payload = [{"id": p["id"], "block_type": p["block_type"], "english": p["text"]} for p in batch]
        prev_ctx = _build_batch_read_only_context(batches, b_idx, lambda x: x["text"])
        ai_results = translate_batch_with_fallback(
            payload,
            glossary_pairs,
            models=models,
            api_key=key_to_use,
            error_sink=local_errs,
            article_brief=article_brief,
            prev_context=prev_ctx,
            auto_polish=False,
        )
        res_by_id = {int(r.get("id", -1)): r for r in ai_results}
        out, used_m = [], ""
        for p in batch:
            ai_res = res_by_id.get(p["id"], {})
            ar_txt = ai_res.get("arabic_translation", "")
            if ai_res.get("model_used"):
                used_m = ai_res["model_used"]
            out.append({
                "id": p["id"],
                "block_type": p["block_type"],
                "english": p["text"],
                "arabic_translation": ar_txt,
                "glossary_notes": ai_res.get("glossary_notes", ""),
                "user_arabic": ar_txt,
                "is_approved": False,
                "model_used": ai_res.get("model_used", used_m),
            })
        return out, used_m

    def _run_pass2_batch(b_idx, pass1_chunk, prev_ar_tail, key_to_use, local_errs=None):
        prev_ctx = _build_batch_read_only_context(
            batches,
            b_idx,
            lambda x: x["text"],
            prev_arabic_tail=prev_ar_tail,
        )
        polished = polish_batch_with_fallback(
            pass1_chunk,
            glossary_pairs,
            models=models,
            api_key=key_to_use,
            error_sink=local_errs,
            article_brief=article_brief,
            prev_context=prev_ctx,
        )
        pol_by_id = {int(r.get("id", -1)): r for r in polished}
        out, used_m = [], ""
        for seg in pass1_chunk:
            p_res = pol_by_id.get(seg["id"], {})
            ar_txt = p_res.get("arabic_translation", "") or seg.get("arabic_translation", "")
            if p_res.get("model_used"):
                used_m = p_res["model_used"]
            out.append({
                "id": seg["id"],
                "block_type": seg.get("block_type", "paragraph"),
                "english": seg["english"],
                "arabic_translation": ar_txt,
                "glossary_notes": p_res.get("glossary_notes", seg.get("glossary_notes", "")),
                "user_arabic": ar_txt,
                "is_approved": False,
                "audit_notes": p_res.get("audit_notes", ""),
            })
        return out, used_m

    def _run_table_job(tbl_blk, key_to_use, local_errs=None):
        prev_ctx = ""
        tbl_id = tbl_blk["id"]
        if tbl_id > 1:
            prev_blk = indexed_blocks[tbl_id - 2]
            prev_en_tail = _extract_tail_context(prev_blk.get("text", ""))
            if prev_en_tail:
                prev_ctx = f"Immediately Preceding English Context: {prev_en_tail}"
        res = translate_table_with_ai(
            table_rows=tbl_blk.get("table_rows") or [],
            glossary_pairs=glossary_pairs,
            models=models,
            api_key=key_to_use,
            error_sink=local_errs,
            article_brief=article_brief,
            prev_context=prev_ctx,
            auto_polish=auto_polish,
        )
        mirrored_ar = res.get("user_arabic", "")
        seg = {
            "id": tbl_id,
            "block_type": "table",
            "english": tbl_blk.get("text", "") or mirror_table_rows_to_text(res.get("table_rows") or []),
            "table_rows": res.get("table_rows") or tbl_blk.get("table_rows") or [],
            "arabic_table_rows": res.get("arabic_table_rows") or [],
            "user_table_rows": res.get("user_table_rows") or [],
            "num_rows": tbl_blk.get("num_rows", len(res.get("table_rows") or [])),
            "num_cols": tbl_blk.get("num_cols", max((len(r) for r in (res.get("table_rows") or [])), default=0)),
            "has_merged_cells": bool(tbl_blk.get("has_merged_cells", False)),
            "arabic_translation": mirrored_ar,
            "user_arabic": mirrored_ar,
            "glossary_notes": res.get("glossary_notes", "None"),
            "is_approved": False,
        }
        if res.get("audit_notes"):
            seg["audit_notes"] = res["audit_notes"]
        return seg, res.get("model_used", "")

    def _finalize_ordered(text_chunks, table_segments_map):
        by_id = {}
        for chunk in text_chunks:
            if not chunk:
                continue
            for seg in chunk:
                item = {
                    "id": seg["id"],
                    "block_type": seg.get("block_type", "paragraph"),
                    "english": seg["english"],
                    "arabic_translation": seg["arabic_translation"],
                    "glossary_notes": seg["glossary_notes"],
                    "user_arabic": seg["user_arabic"],
                    "is_approved": seg["is_approved"],
                }
                if seg.get("audit_notes"):
                    item["audit_notes"] = seg["audit_notes"]
                by_id[item["id"]] = item
        for tid, tseg in table_segments_map.items():
            by_id[tid] = tseg
        return [by_id[b["id"]] for b in indexed_blocks if b["id"] in by_id]

    completed = 0
    model_used = ""
    table_segments_map = {}

    if pinned_api_key or len(keys) == 1 or (total_text_batches <= 1 and total_table_jobs == 0):
        use_key = keys[0]
        pass1_chunks = [None] * total_text_batches
        final_chunks = [None] * total_text_batches

        for b_idx, batch in enumerate(batches):
            p1_out, m = _run_pass1_batch(b_idx, batch, use_key, error_sink)
            pass1_chunks[b_idx] = p1_out
            if m:
                model_used = m
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_steps, model_used)

        if auto_polish:
            for b_idx, p1_chunk in enumerate(pass1_chunks):
                prev_ar_tail = ""
                if b_idx > 0 and final_chunks[b_idx - 1]:
                    prev_ar_tail = _extract_tail_context(final_chunks[b_idx - 1][-1].get("arabic_translation", ""))
                p2_out, m = _run_pass2_batch(b_idx, p1_chunk, prev_ar_tail, use_key, error_sink)
                final_chunks[b_idx] = p2_out
                if m:
                    model_used = m
                completed += 1
                if on_batch_done:
                    on_batch_done(completed, total_steps, model_used)
        else:
            final_chunks = pass1_chunks

        for tbl_blk in table_blocks:
            t_seg, m = _run_table_job(tbl_blk, use_key, error_sink)
            table_segments_map[t_seg["id"]] = t_seg
            if m:
                model_used = m
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_steps, model_used)

        return _finalize_ordered(final_chunks, table_segments_map), model_used

    key_pool = queue.Queue()
    for k in keys:
        key_pool.put(k)

    all_errors = []
    pass1_chunks = [None] * total_text_batches

    def _pass1_worker(b_idx, batch):
        my_key = key_pool.get()
        local_errs = []
        try:
            out, m = _run_pass1_batch(b_idx, batch, my_key, local_errs)
            return ("text", b_idx, out, m, local_errs)
        finally:
            key_pool.put(my_key)

    def _table_worker(tbl_blk):
        my_key = key_pool.get()
        local_errs = []
        try:
            t_seg, m = _run_table_job(tbl_blk, my_key, local_errs)
            return ("table", t_seg["id"], t_seg, m, local_errs)
        finally:
            key_pool.put(my_key)

    max_workers_p1 = min(len(keys), max(total_text_batches + total_table_jobs, 1))
    with ThreadPoolExecutor(max_workers=max_workers_p1) as executor:
        futures = [executor.submit(_pass1_worker, idx, batch) for idx, batch in enumerate(batches)]
        futures.extend(executor.submit(_table_worker, tb) for tb in table_blocks)
        for fut in as_completed(futures):
            kind, key_id, payload_res, m, errs = fut.result()
            if kind == "text":
                pass1_chunks[key_id] = payload_res
            else:
                table_segments_map[key_id] = payload_res
            if m:
                model_used = m
            all_errors.extend(errs)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_steps, model_used)

    if not auto_polish or total_text_batches == 0:
        if all_errors:
            _record_error(all_errors[-1], error_sink)
        return _finalize_ordered(pass1_chunks, table_segments_map), model_used

    final_chunks = [None] * total_text_batches

    def _pass2_worker(b_idx, p1_chunk, prev_ar_tail):
        my_key = key_pool.get()
        local_errs = []
        try:
            out, m = _run_pass2_batch(b_idx, p1_chunk, prev_ar_tail, my_key, local_errs)
            return b_idx, out, m, local_errs
        finally:
            key_pool.put(my_key)

    with ThreadPoolExecutor(max_workers=min(len(keys), total_text_batches)) as executor:
        futures = []
        for idx, p1_chunk in enumerate(pass1_chunks):
            prev_ar_tail = ""
            if idx > 0 and pass1_chunks[idx - 1]:
                prev_ar_tail = _extract_tail_context(pass1_chunks[idx - 1][-1].get("arabic_translation", ""))
            futures.append(executor.submit(_pass2_worker, idx, p1_chunk, prev_ar_tail))
        for fut in as_completed(futures):
            b_idx, out, m, errs = fut.result()
            final_chunks[b_idx] = out
            if m:
                model_used = m
            all_errors.extend(errs)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_steps, model_used)

    if all_errors:
        _record_error(all_errors[-1], error_sink)

    return _finalize_ordered(final_chunks, table_segments_map), model_used


def run_reviewer_ai_pipeline(
    paras,
    glossary_pairs,
    existing_trans_segments=None,
    models=None,
    api_keys=None,
    on_batch_done=None,
    error_sink=None,
):
    """
    Returns list of block-aware reviewer segments ready for side-by-side Diff workspace.
    Eliminates silent sequential translation hangs and uses proportional DP alignment
    whenever Arabic/English paragraph counts differ.
    """
    models = models or get_filtered_live_models()
    keys = api_keys if api_keys is not None else get_api_key_list()
    if not keys:
        _record_error("No Gemini API keys configured.", error_sink)
        return []

    has_arabic = any(_block_has_arabic(p) for p in (paras or []))
    draft_segments = []

    if not has_arabic:
        reusable = bool(existing_trans_segments and summarize_segments(existing_trans_segments)[0] == "ready")
        source_segs = existing_trans_segments
        if not reusable:
            source_segs, _ = run_translator_ai_pipeline(
                paras,
                glossary_pairs,
                models=models,
                api_keys=keys,
                on_batch_done=on_batch_done,
                error_sink=error_sink,
                auto_polish=False,
            )

        for idx, seg in enumerate(source_segs or []):
            btype = _normalize_block_type(seg)
            item = {
                "id": seg.get("id", idx + 1),
                "block_type": btype,
                "english": seg.get("english", ""),
                "arabic": seg.get("user_arabic", ""),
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
            draft_segments.append(item)
    else:
        aligned = smart_align(paras)

        # Batch-translate any genuinely missing text segments concurrently (no silent single-key loop)
        missing_text_items = [
            s for s in aligned
            if _normalize_block_type(s) != "table"
            and s.get("arabic") == "[MISSING ARABIC TRANSLATION]"
            and s.get("english") not in ("", "[MISSING ENGLISH SOURCE]")
        ]
        if missing_text_items:
            miss_batches = build_word_budget_batches(
                missing_text_items, lambda x: x.get("english", ""), TARGET_TRANS_WORDS, MAX_TRANS_PARAS
            )
            filled_by_id = {}
            for mb_idx, mb in enumerate(miss_batches):
                tr_key = keys[mb_idx % len(keys)]
                tr_out = translate_batch_with_fallback(
                    mb,
                    glossary_pairs,
                    models=models,
                    api_key=tr_key,
                    error_sink=error_sink,
                    auto_polish=False,
                )
                for r in tr_out:
                    filled_by_id[int(r.get("id", -1))] = r.get("arabic_translation", "")
                if on_batch_done:
                    on_batch_done(mb_idx + 1, len(miss_batches) + 1, "تجهيز الفقرات الناقصة")
            for s in missing_text_items:
                s["arabic"] = filled_by_id.get(int(s["id"]), "")

        for s in aligned:
            btype = _normalize_block_type(s)
            if btype == "table":
                src_rows = s.get("table_rows") or []
                ar_rows = s.get("arabic_table_rows") or []
                if src_rows and not _table_rows_all_complete(src_rows, ar_rows):
                    tr_t = translate_table_with_ai(
                        src_rows,
                        glossary_pairs,
                        models=models,
                        api_key=_get_next_api_key_threadsafe(keys),
                        error_sink=error_sink,
                        auto_polish=False,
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
                        "id": s["id"],
                        "block_type": "table",
                        "english": s.get("english", "") or mirror_table_rows_to_text(src_rows),
                        "arabic": mirrored,
                        "table_rows": src_rows,
                        "arabic_table_rows": ar_rows,
                        "num_rows": s.get("num_rows", len(src_rows)),
                        "num_cols": s.get("num_cols", max((len(r) for r in src_rows), default=0)),
                        "has_merged_cells": bool(s.get("has_merged_cells", False)),
                        "glossary_notes": "",
                    })
            else:
                if s.get("arabic") and s.get("arabic") != "[MISSING ARABIC TRANSLATION]":
                    draft_segments.append({
                        "id": s["id"],
                        "block_type": btype,
                        "english": s.get("english", ""),
                        "arabic": s.get("arabic", ""),
                        "glossary_notes": "",
                    })

    if not draft_segments:
        return []

    text_drafts = [d for d in draft_segments if _normalize_block_type(d) != "table"]
    table_drafts = [d for d in draft_segments if _normalize_block_type(d) == "table"]
    rev_batches = build_word_budget_batches(text_drafts, lambda x: x.get("english", ""), TARGET_REVIEW_WORDS, MAX_REVIEW_PARAS)

    total_jobs = max(len(rev_batches) + len(table_drafts), 1)
    if on_batch_done:
        on_batch_done(0, total_jobs, "تحليل سياق المقالة...")

    article_brief = extract_article_brief(
        [d.get("english", "") for d in draft_segments],
        models=models,
        api_key=keys[0],
        error_sink=error_sink,
    )

    def _run_rev_batch(b_idx, r_batch, key_to_use, local_errs=None):
        prev_ar_tail = ""
        if b_idx > 0 and rev_batches[b_idx - 1]:
            prev_ar_tail = _extract_tail_context(rev_batches[b_idx - 1][-1].get("arabic", ""))
        prev_ctx = _build_batch_read_only_context(
            rev_batches,
            b_idx,
            lambda x: x.get("english", ""),
            prev_arabic_tail=prev_ar_tail,
        )
        ai_revs = review_batch_with_fallback(
            r_batch,
            glossary_pairs,
            models=models,
            api_key=key_to_use,
            error_sink=local_errs,
            article_brief=article_brief,
            prev_context=prev_ctx,
        )
        rev_by_id = {int(r.get("id", -1)): r for r in ai_revs}
        out, used_m = [], ""
        for d_seg in r_batch:
            seg_id = int(d_seg.get("id", 0))
            ai_r = rev_by_id.get(seg_id, {})
            if ai_r.get("model_used"):
                used_m = ai_r["model_used"]
            status = _normalize_review_status(ai_r.get("status", "minor_edits"))
            suggested = ai_r.get("suggested_arabic", "") or d_seg.get("arabic", "")
            notes_suffix = f" | {d_seg.get('glossary_notes', '')}" if d_seg.get("glossary_notes") else ""
            out.append({
                "id": seg_id,
                "block_type": _normalize_block_type(d_seg),
                "status": status,
                "english": d_seg.get("english", ""),
                "original_arabic": d_seg.get("arabic", ""),
                "suggested_arabic": suggested,
                "reasoning": ai_r.get("reasoning", "") + notes_suffix,
                "user_arabic": suggested,
                "is_approved": status == "perfect" and bool(suggested.strip()),
            })
        return out, used_m

    def _run_rev_table(t_seg, key_to_use, local_errs=None):
        src_rows = t_seg.get("table_rows") or []
        orig_rows = t_seg.get("arabic_table_rows") or []
        res = review_table_with_ai(
            src_rows=src_rows,
            orig_ar_rows=orig_rows,
            glossary_pairs=glossary_pairs,
            models=models,
            api_key=key_to_use,
            error_sink=local_errs,
            article_brief=article_brief,
        )
        orig_final = res.get("original_table_rows") or orig_rows
        sug_final = res.get("suggested_table_rows") or orig_final
        user_final = res.get("user_table_rows") or [list(r) for r in sug_final]
        mirrored_orig = mirror_table_rows_to_text(orig_final)
        mirrored_sug = mirror_table_rows_to_text(sug_final)
        status = _normalize_review_status(res.get("status", "minor_edits"))
        notes_suffix = f" | {t_seg.get('glossary_notes', '')}" if t_seg.get("glossary_notes") else ""
        out_seg = {
            "id": int(t_seg.get("id", 0)),
            "block_type": "table",
            "status": status,
            "english": t_seg.get("english", "") or mirror_table_rows_to_text(src_rows),
            "table_rows": src_rows,
            "original_table_rows": orig_final,
            "suggested_table_rows": sug_final,
            "user_table_rows": user_final,
            "num_rows": t_seg.get("num_rows", len(src_rows)),
            "num_cols": t_seg.get("num_cols", max((len(r) for r in src_rows), default=0)),
            "has_merged_cells": bool(t_seg.get("has_merged_cells", False)),
            "original_arabic": mirrored_orig,
            "suggested_arabic": mirrored_sug,
            "user_arabic": mirrored_sug,
            "reasoning": res.get("reasoning", "") + notes_suffix,
            "is_approved": status == "perfect" and _table_rows_all_complete(src_rows, user_final),
        }
        return out_seg, res.get("model_used", "")

    def _assemble_review(text_chunks, table_map):
        by_id = {}
        for chunk in text_chunks:
            if not chunk:
                continue
            for seg in chunk:
                by_id[seg["id"]] = seg
        for tid, tseg in table_map.items():
            by_id[tid] = tseg
        return [by_id[d["id"]] for d in draft_segments if d["id"] in by_id]

    table_rev_map = {}
    completed = 0

    if len(keys) == 1 or total_jobs == 1:
        text_outputs = []
        for idx, r_batch in enumerate(rev_batches):
            out, m = _run_rev_batch(idx, r_batch, keys[0], error_sink)
            text_outputs.append(out)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_jobs, m)
        for t_seg in table_drafts:
            t_out, m = _run_rev_table(t_seg, keys[0], error_sink)
            table_rev_map[t_out["id"]] = t_out
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_jobs, m)
        return _assemble_review(text_outputs, table_rev_map)

    key_pool = queue.Queue()
    for k in keys:
        key_pool.put(k)

    def _rev_worker(b_idx, r_batch):
        my_key = key_pool.get()
        local_errs = []
        try:
            out, m = _run_rev_batch(b_idx, r_batch, my_key, local_errs)
            return ("text", b_idx, out, m, local_errs)
        finally:
            key_pool.put(my_key)

    def _rev_table_worker(t_seg):
        my_key = key_pool.get()
        local_errs = []
        try:
            out, m = _run_rev_table(t_seg, my_key, local_errs)
            return ("table", out["id"], out, m, local_errs)
        finally:
            key_pool.put(my_key)

    ordered_outputs = [None] * len(rev_batches)
    all_errors = []
    with ThreadPoolExecutor(max_workers=min(len(keys), total_jobs)) as executor:
        futures = [executor.submit(_rev_worker, idx, rb) for idx, rb in enumerate(rev_batches)]
        futures.extend(executor.submit(_rev_table_worker, ts) for ts in table_drafts)
        for fut in as_completed(futures):
            kind, key_id, out, m, errs = fut.result()
            if kind == "text":
                ordered_outputs[key_id] = out
            else:
                table_rev_map[key_id] = out
            all_errors.extend(errs)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_jobs, m)

    if all_errors:
        _record_error(all_errors[-1], error_sink)

    return _assemble_review(ordered_outputs, table_rev_map)


def retry_incomplete_segments(
    segments,
    mode,
    glossary_pairs,
    models=None,
    api_key=None,
    on_step_done=None,
    error_sink=None,
):
    missing = [
        idx for idx, seg in enumerate(segments)
        if not is_segment_complete(seg)
        and (
            _normalize_block_type(seg) == "table"
            or seg.get("english") not in ["", "[MISSING ENGLISH SOURCE]"]
        )
    ]
    if not missing:
        return segments

    active_models = models or get_filtered_live_models(force_refresh=(models is None))
    total_missing = len(missing)
    article_brief = extract_article_brief(
        [s.get("english", "") for s in segments],
        models=active_models,
        api_key=api_key or _get_next_api_key_threadsafe(),
        error_sink=error_sink,
    )

    for step, idx in enumerate(missing):
        item = segments[idx]
        btype = _normalize_block_type(item)
        eng_text = item.get("english", "")
        chosen_key = api_key or _get_next_api_key_threadsafe()
        prev_ctx = ""
        if idx > 0:
            prev_en = _extract_tail_context(segments[idx - 1].get("english", ""))
            prev_ar = _extract_tail_context(segments[idx - 1].get("user_arabic", ""))
            ctx_parts = []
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
                            row_complete = all(
                                _cell_is_complete(en_c, ar_c) for en_c, ar_c in zip(s_row, existing_ar[r_i])
                            )
                            if not row_complete:
                                fixed_row, m_row = _translate_table_row_with_ai(
                                    row_idx=r_i,
                                    row_cells=s_row,
                                    header_row_en=header_en,
                                    header_row_ar=header_ar,
                                    glossary_pairs=glossary_pairs,
                                    models=active_models,
                                    api_key=chosen_key,
                                    error_sink=error_sink,
                                    article_brief=article_brief,
                                    prev_context=prev_ctx,
                                )
                                for c_i, en_c in enumerate(s_row):
                                    if not _cell_is_complete(en_c, existing_ar[r_i][c_i]) and fixed_row[c_i]:
                                        existing_ar[r_i][c_i] = fixed_row[c_i]
                                if m_row:
                                    used_m = m_row
                        mirrored = mirror_table_rows_to_text(existing_ar)
                        item["arabic_table_rows"] = [list(r) for r in existing_ar]
                        item["user_table_rows"] = [list(r) for r in existing_ar]
                        item["arabic_translation"] = mirrored
                        item["user_arabic"] = mirrored
                        item["glossary_notes"] = compute_local_glossary_notes(
                            mirror_table_rows_to_text(src_rows), glossary_pairs
                        )
                    else:
                        tr_res = translate_table_with_ai(
                            src_rows,
                            glossary_pairs,
                            models=active_models,
                            api_key=chosen_key,
                            error_sink=error_sink,
                            article_brief=article_brief,
                            prev_context=prev_ctx,
                            auto_polish=True,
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
                        src_rows=src_rows,
                        orig_ar_rows=orig_rows,
                        glossary_pairs=glossary_pairs,
                        models=active_models,
                        api_key=chosen_key,
                        error_sink=error_sink,
                        article_brief=article_brief,
                        prev_context=prev_ctx,
                    )
                    used_m = rev_res.get("model_used", "")
                    orig_f = rev_res.get("original_table_rows") or orig_rows
                    sug_f = rev_res.get("suggested_table_rows") or orig_f
                    user_f = rev_res.get("user_table_rows") or [list(r) for r in sug_f]
                    status = _normalize_review_status(rev_res.get("status", "minor_edits"))
                    item["status"] = status
                    item["original_table_rows"] = orig_f
                    item["suggested_table_rows"] = sug_f
                    item["user_table_rows"] = user_f
                    item["original_arabic"] = mirror_table_rows_to_text(orig_f)
                    item["suggested_arabic"] = mirror_table_rows_to_text(sug_f)
                    item["user_arabic"] = mirror_table_rows_to_text(user_f)
                    item["reasoning"] = rev_res.get("reasoning", "")
                    item["is_approved"] = (status == "perfect") and _table_rows_all_complete(src_rows, user_f)
        elif mode == "Translator Mode":
            retry_res = translate_with_ai(
                eng_text,
                glossary_pairs,
                models=active_models,
                api_key=chosen_key,
                error_sink=error_sink,
                article_brief=article_brief,
                prev_context=prev_ctx,
                auto_polish=True,
                block_type=btype,
            )
            ar_txt = retry_res.get("arabic_translation", "").strip()
            used_m = retry_res.get("model_used", "")
            if ar_txt:
                item["arabic_translation"] = ar_txt
                item["user_arabic"] = ar_txt
                item["glossary_notes"] = retry_res.get("glossary_notes", "")
        else:
            orig_ar = str(item.get("original_arabic", "")).strip()
            if not orig_ar:
                tr_res = translate_with_ai(
                    eng_text,
                    glossary_pairs,
                    models=active_models,
                    api_key=chosen_key,
                    error_sink=error_sink,
                    article_brief=article_brief,
                    prev_context=prev_ctx,
                    auto_polish=False,
                    block_type=btype,
                )
                orig_ar = tr_res.get("arabic_translation", "").strip()
                item["original_arabic"] = orig_ar
            if orig_ar:
                rev_res = review_with_ai(
                    eng_text,
                    orig_ar,
                    glossary_pairs,
                    models=active_models,
                    api_key=chosen_key,
                    error_sink=error_sink,
                    article_brief=article_brief,
                    prev_context=prev_ctx,
                )
                suggested = rev_res.get("suggested_arabic", "").strip() or orig_ar
                used_m = rev_res.get("model_used", "")
                status = _normalize_review_status(rev_res.get("status", "minor_edits"))
                item["status"] = status
                item["suggested_arabic"] = suggested
                item["reasoning"] = rev_res.get("reasoning", "")
                item["user_arabic"] = suggested
                item["is_approved"] = (status == "perfect")
        if on_step_done:
            on_step_done(step + 1, total_missing, used_m)
    return segments


# ==========================================
# 11. ADMIN-ONLY BEST-QUALITY AD-HOC TRANSLATOR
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
):
    """
    Admin-only highest-accuracy translator for any pasted paragraph or full English article.
    Completely decoupled from Google Drive/Sheets. Uses Pro -> Full Flash fallback + 2-Pass + Quality Guards.
    """
    raw = (source_text or "").strip()
    if not raw:
        return {"ok": False, "error": "الرجاء لصق فقرة أو مقال باللغة الإنجليزية أولاً."}

    keys = get_api_key_list()
    if not keys:
        return {"ok": False, "error": "لا توجد مفاتيح GEMINI_API_KEYS في Streamlit Secrets."}

    active_glossary = glossary_pairs or []
    models = get_admin_best_models() if use_pro_models else get_filtered_live_models()
    manual_brief = _build_admin_manual_brief(narrator_gender, tone_preset, context_hint)
    paras = [p.strip() for p in re.split(r"\r?\n+", raw) if p.strip()]
    errs = []
    t0 = time.time()

    if len(paras) == 1:
        eng = paras[0]
        res = translate_with_ai(
            eng,
            active_glossary,
            models=models,
            api_key=_get_next_api_key_threadsafe(keys),
            error_sink=errs,
            article_brief=manual_brief,
            auto_polish=auto_polish,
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
            "segments": [
                {
                    "id": 1,
                    "english": eng,
                    "arabic": ar_txt,
                    "glossary_notes": res.get("glossary_notes", "None"),
                    "audit_notes": res.get("audit_notes", ""),
                }
            ],
            "model_used": res.get("model_used", "unknown"),
            "elapsed": elapsed,
            "matched_glossary": res.get("glossary_notes", "None"),
            "audit_notes": res.get("audit_notes", ""),
            "manual_brief": manual_brief,
        }

    para_objs = [{"text": p, "block_type": "paragraph"} for p in paras]
    segments, model_used = run_translator_ai_pipeline(
        para_objs,
        active_glossary,
        models=models,
        api_keys=keys,
        on_batch_done=on_batch_done,
        error_sink=errs,
        auto_polish=auto_polish,
        manual_brief_override=manual_brief,
        skip_drive_import=True,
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
    full_arabic = "\n\n".join(s["arabic"] for s in formatted_segments if s["arabic"].strip())
    all_glossary = compute_local_glossary_notes(raw, active_glossary)
    return {
        "ok": True,
        "arabic_text": full_arabic,
        "segments": formatted_segments,
        "model_used": model_used or "unknown",
        "elapsed": elapsed,
        "matched_glossary": all_glossary,
        "audit_notes": "",
        "manual_brief": manual_brief,
    }


def deep_polish_admin_segments(
    segments,
    glossary_pairs=None,
    manual_brief: str = "",
    use_pro_models: bool = True,
    on_batch_done=None,
):
    """Optional Pass 3 Literary Deep-Polish on an existing Admin Translator output."""
    if not segments:
        return {"ok": False, "error": "لا توجد ترجمة حالية لتعميق صياغتها."}
    keys = get_api_key_list()
    if not keys:
        return {"ok": False, "error": "لا توجد مفاتيح GEMINI_API_KEYS في Streamlit Secrets."}

    active_glossary = glossary_pairs or []
    models = get_admin_best_models() if use_pro_models else get_filtered_live_models()
    errs = []
    t0 = time.time()

    if len(segments) == 1:
        seg = segments[0]
        pol = _polish_single_with_ai(
            seg.get("english", ""),
            seg.get("arabic", ""),
            active_glossary,
            models=models,
            api_key=_get_next_api_key_threadsafe(keys),
            error_sink=errs,
            article_brief=manual_brief,
            system_instruction_override=ADMIN_DEEP_POLISH_SYSTEM_INSTRUCTION,
        )
        if on_batch_done:
            on_batch_done(1, 1, pol.get("model_used", ""))
        final_ar = _safe_select_polished(
            seg.get("english", ""),
            seg.get("arabic", ""),
            pol.get("polished_arabic", ""),
            active_glossary,
        )
        updated = [{
            "id": 1,
            "english": seg.get("english", ""),
            "arabic": final_ar,
            "glossary_notes": seg.get("glossary_notes", "None"),
            "audit_notes": pol.get("audit_notes", ""),
        }]
        return {
            "ok": True,
            "arabic_text": final_ar,
            "segments": updated,
            "model_used": pol.get("model_used", "unknown"),
            "elapsed": round(time.time() - t0, 2),
            "matched_glossary": seg.get("glossary_notes", "None"),
            "audit_notes": pol.get("audit_notes", ""),
            "manual_brief": manual_brief,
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
    batches = build_word_budget_batches(pair_items, lambda x: x["english"], TARGET_TRANS_WORDS, MAX_TRANS_PARAS)
    updated_segments = []
    used_model = ""
    for b_idx, batch in enumerate(batches):
        prev_ar_tail = ""
        if updated_segments:
            prev_ar_tail = _extract_tail_context(updated_segments[-1].get("arabic", ""))
        prev_ctx = _build_batch_read_only_context(
            batches, b_idx, lambda x: x["english"], prev_arabic_tail=prev_ar_tail
        )
        pol_res = polish_batch_with_fallback(
            batch,
            active_glossary,
            models=models,
            api_key=_get_next_api_key_threadsafe(keys),
            error_sink=errs,
            article_brief=manual_brief,
            prev_context=prev_ctx,
            system_instruction_override=ADMIN_DEEP_POLISH_SYSTEM_INSTRUCTION,
        )
        pol_by_id = {int(r["id"]): r for r in pol_res}
        for item in batch:
            pr = pol_by_id.get(item["id"], {})
            if pr.get("model_used"):
                used_model = pr["model_used"]
            updated_segments.append({
                "id": item["id"],
                "english": item["english"],
                "arabic": pr.get("arabic_translation", "") or item["arabic_translation"],
                "glossary_notes": pr.get("glossary_notes", "None"),
                "audit_notes": pr.get("audit_notes", ""),
            })
        if on_batch_done:
            on_batch_done(b_idx + 1, len(batches), used_model)

    full_arabic = "\n\n".join(s["arabic"] for s in updated_segments if s["arabic"].strip())
    all_glossary = compute_local_glossary_notes("\n".join(s["english"] for s in updated_segments), active_glossary)
    return {
        "ok": True,
        "arabic_text": full_arabic,
        "segments": updated_segments,
        "model_used": used_model or "unknown",
        "elapsed": round(time.time() - t0, 2),
        "matched_glossary": all_glossary,
        "audit_notes": "",
        "manual_brief": manual_brief,
    }


def test_ai_engine_sample(sample_en: str, glossary_pairs):
    """Diagnostics helper used in System Tools to verify keys, live models, and 2-Pass latency."""
    keys = get_api_key_list()
    if not keys:
        return {"ok": False, "error": "لا توجد مفاتيح GEMINI_API_KEYS في Streamlit Secrets."}
    models = get_filtered_live_models(force_refresh=True)
    errs = []
    t0 = time.time()
    res = translate_with_ai(
        sample_en,
        glossary_pairs,
        models=models,
        api_key=keys[0],
        error_sink=errs,
        auto_polish=True,
    )
    elapsed = round(time.time() - t0, 2)
    if res.get("arabic_translation"):
        return {
            "ok": True,
            "elapsed": elapsed,
            "model": res.get("model_used", "unknown"),
            "arabic": res["arabic_translation"],
            "glossary_notes": res.get("glossary_notes", "None"),
        }
    return {
        "ok": False,
        "error": errs[-1] if errs else "لم يُعد النموذج أي نص عربي.",
    }
