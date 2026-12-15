from concurrent.futures import ThreadPoolExecutor, as_completed
import json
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
# 1. ENGINE CONSTANTS & MODEL FILTERING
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
BASE_BACKOFF_SECONDS = 1.5
MAX_BACKOFF_SECONDS = 10.0

RETRYABLE_KEYWORDS = (
    "503", "500", "504", "high demand", "overloaded",
    "429", "timeout", "timed out", "quota", "resource_exhausted", "unavailable",
)

QUOTA_KEYWORDS = (
    "429", "quota", "resource_exhausted", "rate limit",
)

EXCLUDED_MODEL_TAGS = (
    "omni", "image", "imagen", "tts", "live", "audio", "transcribe",
    "embed", "embedding", "lyria", "nano-banana", "veo", "preview",
    "exp", "thinking", "legacy", "robotics", "aqa", "vision", "gemma",
    "learnlm", "computer-use", "deep-research",
)

# Bulk pipeline: full Flash prioritized above Flash-Lite (Pro excluded to preserve bulk quota)
PREFERRED_LIVE_ORDER = (
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-4-hydrogen",
    "gemini-2.0-flash",
    "gemini-2.0-flash-lite",
)

FALLBACK_MODELS_DEFAULT = [
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
]

# Admin-only translator: Pro models prioritized first, then full Flash, then Flash-Lite
PREFERRED_ADMIN_LIVE_ORDER = (
    "gemini-3.8-pro",
    "gemini-3.5-pro",
    "gemini-2.5-pro",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-4-hydrogen",
    "gemini-2.0-flash",
)

FALLBACK_ADMIN_MODELS_DEFAULT = [
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
]

VALID_REVIEW_STATUSES = {"perfect", "minor_edits", "major_rewrite"}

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

_KEY_CURSOR_LOCK = threading.Lock()
_KEY_CURSOR = 0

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
6. Zero English Leakage: Translate all English clauses into Arabic. Keep Latin text only for unavoidable URLs, emails, or untranslatable proper acronyms."""

AUTO_POLISH_SYSTEM_INSTRUCTION = """You are an independent senior Arabic literary editor specializing in 12-Step recovery literature.
You are performing Pass 2 (Quality Polish) on a Pass 1 Arabic draft alongside its English source.

YOUR AUDIT CHECKLIST FOR EVERY SEGMENT:
1. Meaning & Omissions: Compare sentence-by-sentence against the English source. Restore any skipped clause, softened emotion, flipped negation, or misread English idiom/phrasal verb.
2. Arabic Fluency & Idiom: Eliminate literal "translationese" (الترجمة الحرفية الركيكة), awkward calques, and stiff word order so the Arabic reads naturally and warmly.
3. Gender & Pronoun Agreement: Verify verbs, adjectives, and pronouns match the Article Brief and Read-Only Context consistently.
4. Strict Glossary Audit: Verify every term in <glossary> uses the exact official Arabic equivalent.
5. Discipline Against Over-Editing: Do NOT summarize, omit concrete details, or add moralizing commentary. If a Pass 1 sentence is already accurate and natural, preserve it.

In 'audit_notes', briefly note any defect found in Arabic (or 'ممتازة دون تعديل' if none), then output the finalized text in 'polished_arabic'."""

ADMIN_DEEP_POLISH_SYSTEM_INSTRUCTION = """You are a master Arabic literary editor performing a final publication-grade polish on an already accurate Arabic translation.

YOUR GOALS:
1. Elevate prose rhythm, cohesive Arabic connectors (الروابط العربية الأصيلة), and emotional resonance so the text reads as if originally written in warm, lucid Arabic.
2. Preserve 100% of factual details, negations, numbers, speaker gender, and every exact term in <glossary> without summarizing or adding moralistic commentary.
3. Avoid archaic or stiff wording (بلا تقعر أو تكلف). Keep the authentic fellowship spirit intact.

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
7. Completeness: NEVER summarize, condense, or omit any sentence.
8. Reasoning Language: Write concise, helpful 'reasoning' in clear Arabic (referencing English terms where helpful). If 'perfect', briefly confirm accuracy."""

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
# 4. API KEYS & FILTERED LIVE DISCOVERY
# ==========================================
def get_api_key_list():
    keys = st.secrets.get("GEMINI_API_KEYS")
    if isinstance(keys, str):
        return [k.strip() for k in keys.split(",") if k.strip()]
    if isinstance(keys, list):
        return [str(k).strip() for k in keys if str(k).strip()]
    if "GEMINI_API_KEY" in st.secrets and str(st.secrets["GEMINI_API_KEY"]).strip():
        return [str(st.secrets["GEMINI_API_KEY"]).strip()]
    return []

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

def _is_eligible_text_model(name: str) -> bool:
    low = name.lower()
    if not low.startswith("gemini-"):
        return False
    if any(tag in low for tag in EXCLUDED_MODEL_TAGS):
        return False
    if "pro" in low or "neon" in low or "carbon" in low or "ultra" in low:
        return False
    return ("flash" in low) or ("hydrogen" in low)

def _is_eligible_admin_text_model(name: str) -> bool:
    """Allows Pro models in addition to Flash/Hydrogen exclusively for Admin-only translator."""
    low = name.lower()
    if not low.startswith("gemini-"):
        return False
    if any(tag in low for tag in EXCLUDED_MODEL_TAGS):
        return False
    if "neon" in low or "carbon" in low or "ultra" in low:
        return False
    return ("pro" in low) or ("flash" in low) or ("hydrogen" in low)

@st.cache_resource(ttl=3600)
def _discover_live_models_cached():
    secret_model = str(st.secrets.get("ACTIVE_MODEL", "")).strip()
    discovered = []
    keys = get_api_key_list()

    if GENAI_AVAILABLE and keys:
        try:
            client = _make_client(keys[0])
            for m in client.models.list():
                clean_name = (getattr(m, "name", "") or "").replace("models/", "").strip()
                supported = getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or []
                if supported and not any("generateContent" in str(a) for a in supported):
                    continue
                if clean_name and _is_eligible_text_model(clean_name):
                    discovered.append(clean_name)
        except Exception:
            pass

    ordered = []
    if secret_model and secret_model not in ordered:
        ordered.append(secret_model)

    discovered_set = set(discovered)
    for pref in PREFERRED_LIVE_ORDER:
        if pref in discovered_set and pref not in ordered:
            ordered.append(pref)

    remaining = [m for m in discovered_set if m not in ordered]
    non_lite = sorted([m for m in remaining if "lite" not in m.lower()], reverse=True)
    lite_only = sorted([m for m in remaining if "lite" in m.lower()], reverse=True)
    ordered.extend(non_lite + lite_only)

    if not ordered:
        ordered = list(FALLBACK_MODELS_DEFAULT)

    return ordered

@st.cache_resource(ttl=3600)
def _discover_admin_live_models_cached():
    admin_secret_model = str(st.secrets.get("ADMIN_ACTIVE_MODEL", "")).strip()
    discovered = []
    keys = get_api_key_list()

    if GENAI_AVAILABLE and keys:
        try:
            client = _make_client(keys[0])
            for m in client.models.list():
                clean_name = (getattr(m, "name", "") or "").replace("models/", "").strip()
                supported = getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or []
                if supported and not any("generateContent" in str(a) for a in supported):
                    continue
                if clean_name and _is_eligible_admin_text_model(clean_name):
                    discovered.append(clean_name)
        except Exception:
            pass

    ordered = []
    if admin_secret_model and admin_secret_model not in ordered:
        ordered.append(admin_secret_model)

    discovered_set = set(discovered)
    for pref in PREFERRED_ADMIN_LIVE_ORDER:
        if pref in discovered_set and pref not in ordered:
            ordered.append(pref)

    remaining = [m for m in discovered_set if m not in ordered]
    pro_models = sorted([m for m in remaining if "pro" in m.lower()], reverse=True)
    flash_full = sorted([m for m in remaining if "pro" not in m.lower() and "lite" not in m.lower()], reverse=True)
    flash_lite = sorted([m for m in remaining if "lite" in m.lower()], reverse=True)
    ordered.extend(pro_models + flash_full + flash_lite)

    if not ordered:
        ordered = list(FALLBACK_ADMIN_MODELS_DEFAULT)

    return ordered

def get_filtered_live_models(force_refresh: bool = False):
    if force_refresh:
        _discover_live_models_cached.clear()
    return list(_discover_live_models_cached())

def get_admin_best_models(force_refresh: bool = False):
    if force_refresh:
        _discover_admin_live_models_cached.clear()
    return list(_discover_admin_live_models_cached())

# ==========================================
# 5. MICRO-GLOSSARY, QUALITY GUARDS & ALIGNMENT
# ==========================================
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
    ar = str(seg.get("user_arabic", "")).strip()
    if not ar:
        return False
    if seg.get("glossary_notes") == "⚠ Error" or seg.get("reasoning") == "⚠ Error":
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
    has_any_arabic = any(
        re.search(r"[\u0600-\u06FF]", str(s.get("user_arabic", "")))
        for s in segments if isinstance(s, dict)
    )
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

def smart_align(paras):
    """Aligns Arabic and English paragraphs cleanly using the fixed separator when present."""
    sep_idx = next(
        (idx for idx, p in enumerate(paras) if DOC_SEPARATOR in p.get("text", "")),
        None,
    )
    arabic_paras, english_paras = [], []

    if sep_idx is not None:
        arabic_paras = [p for p in paras[:sep_idx] if p.get("text", "").strip()]
        english_paras = [p for p in paras[sep_idx + 1 :] if p.get("text", "").strip()]
    else:
        for p in paras:
            text = p.get("text", "").strip()
            if not text or text.startswith("--- Original"):
                continue
            if re.search(r"[\u0600-\u06FF]", text):
                arabic_paras.append(p)
            else:
                english_paras.append(p)

    segments = []
    for i in range(max(len(arabic_paras), len(english_paras))):
        ar_p = arabic_paras[i] if i < len(arabic_paras) else None
        en_p = english_paras[i] if i < len(english_paras) else None
        segments.append({
            "id": i + 1,
            "english": en_p.get("text") if en_p else "[MISSING ENGLISH SOURCE]",
            "arabic": ar_p.get("text") if ar_p else "[MISSING ARABIC TRANSLATION]",
        })
    return segments

def import_existing_drive_translation(paras, glossary_pairs):
    """Imports a Google Doc that already has Arabic text inside Drive without calling AI."""
    aligned = smart_align(paras)
    imported = []
    for seg in aligned:
        ar_txt = seg.get("arabic", "")
        if ar_txt == "[MISSING ARABIC TRANSLATION]":
            ar_txt = ""
        eng_txt = seg.get("english", "")
        imported.append({
            "id": seg["id"],
            "english": eng_txt,
            "arabic_translation": ar_txt,
            "glossary_notes": compute_local_glossary_notes(eng_txt, glossary_pairs),
            "user_arabic": ar_txt,
            "is_approved": False,
        })
    return imported

# ==========================================
# 6. CORE GEMINI CALLER (THREAD-SAFE, SYSTEM INSTRUCTION, NO THINKING OVERRIDES)
# ==========================================
def _is_retryable(err_str: str) -> bool:
    low = err_str.lower()
    return any(kw in low for kw in RETRYABLE_KEYWORDS)

def _is_quota_error(err_str: str) -> bool:
    low = err_str.lower()
    return any(kw in low for kw in QUOTA_KEYWORDS)

def _backoff_sleep(attempt: int):
    time.sleep(min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS))

def _record_error(msg: str, error_sink=None):
    if error_sink is not None:
        error_sink.append(msg)

def _call_gemini(
    model_name: str,
    prompt: str,
    schema_type,
    api_key: str,
    system_instruction: str = None,
    temperature: float = 0.1,
):
    if not GENAI_AVAILABLE or not api_key:
        raise ValueError("Google GenAI SDK missing or no Gemini API key configured.")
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

# ==========================================
# 7. STAGE 0: ARTICLE CONTINUITY BRIEF
# ==========================================
def extract_article_brief(english_paragraphs, models=None, api_key=None, error_sink=None) -> str:
    """Runs one lightweight call over the opening ~350 words to lock in speaker gender & tone."""
    cleaned = [str(p).strip() for p in (english_paragraphs or []) if str(p).strip() and str(p).strip() != "[MISSING ENGLISH SOURCE]"]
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
    chosen_key = api_key or _get_next_api_key_threadsafe()
    if not GENAI_AVAILABLE or not chosen_key:
        return ""

    prompt = f"""Analyze this opening excerpt from a 12-Step recovery article and produce the continuity brief.

<excerpt>
{excerpt}
</excerpt>"""

    active_key = chosen_key
    for model_name in models[:3]:
        try:
            parsed = _call_gemini(
                model_name,
                prompt,
                ArticleBriefResult,
                api_key=active_key,
                system_instruction=BRIEF_SYSTEM_INSTRUCTION,
                temperature=0.0,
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
    for model_name in models:
        for attempt in range(MAX_SINGLE_RETRIES):
            try:
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    PolishSingleResult,
                    api_key=active_key,
                    system_instruction=sys_inst,
                    temperature=0.1,
                )
                pol_out = str(parsed.get("polished_arabic", "")).strip()
                if pol_out:
                    return {
                        "polished_arabic": pol_out,
                        "audit_notes": str(parsed.get("audit_notes", "")).strip(),
                        "model_used": model_name,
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
    p1 = (pass1_ar or "").strip()
    p2 = (pass2_ar or "").strip()
    if not p2:
        return p1
    if not p1:
        return p2
    if _looks_truncated(english_text, p2) or _pass2_over_condensed(english_text, p1, p2):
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
):
    models = models or get_filtered_live_models()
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

    prompt = f"""{brief_block}{ctx_block}{repair_block}<glossary>
{micro_glossary}
</glossary>

Translate the following English paragraph completely into natural Arabic:

<source>
{english}
</source>"""

    ar_out = ""
    used_model = ""
    audit_notes = ""
    for model_name in models:
        for attempt in range(MAX_SINGLE_RETRIES):
            try:
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    LeanTranslationResult,
                    api_key=active_key,
                    system_instruction=TRANSLATOR_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                )
                candidate = str(parsed.get("arabic_translation", "")).strip()
                if candidate:
                    ar_out = candidate
                    used_model = model_name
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

    # Targeted single-pass repair if defects remain (only when not already inside a repair call)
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
            )
            rep_ar = repaired.get("arabic_translation", "").strip()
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
            f"<segment id=\"{s.get('id', 0)}\">\n"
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
    for model_name in models:
        for attempt in range(MAX_BATCH_RETRIES):
            try:
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    PolishBatchResult,
                    api_key=active_key,
                    system_instruction=sys_inst,
                    temperature=0.1,
                )
                for item in parsed.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    try:
                        item_id = int(item.get("id"))
                    except (TypeError, ValueError):
                        continue
                    pol_val = str(item.get("polished_arabic", "")).strip()
                    if pol_val:
                        by_id[item_id] = pol_val
                        notes_by_id[item_id] = str(item.get("audit_notes", "")).strip()
                if len(by_id) == len(batch_pairs):
                    used_model = model_name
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
        pass1_ar = str(s.get("arabic_translation", "")).strip()
        pass2_ar = by_id.get(seg_id, "")
        final_ar = _safe_select_polished(eng_text, pass1_ar, pass2_ar, glossary_pairs)
        seg_model = used_model or s.get("model_used", "")

        # Stage 3: Targeted quality repair if any defect still persists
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
            )
            rep_ar = repaired.get("arabic_translation", "").strip()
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
            f"<segment id=\"{s.get('id', 0)}\">\n{s.get('english', '')}\n</segment>"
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
    for model_name in models:
        for attempt in range(MAX_BATCH_RETRIES):
            try:
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    LeanTranslationBatchResult,
                    api_key=active_key,
                    system_instruction=TRANSLATOR_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                )
                for item in parsed.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    try:
                        item_id = int(item.get("id"))
                    except (TypeError, ValueError):
                        continue
                    ar_val = str(item.get("arabic_translation", "")).strip()
                    if ar_val:
                        by_id[item_id] = ar_val
                if len(by_id) == len(batch_segments):
                    used_model = model_name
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
        local_notes = compute_local_glossary_notes(eng_text, glossary_pairs)
        ar_val = by_id.get(seg_id, "")
        seg_model = used_model

        # Missing segment or severe truncation recovery immediately after Pass 1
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
            )
            retry_ar = res.get("arabic_translation", "").strip()
            if len(retry_ar) > len(ar_val):
                ar_val = retry_ar
                if res.get("model_used"):
                    seg_model = res["model_used"]

        # When Pass 2 will NOT run, apply targeted quality repair right here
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
                )
                rep_ar = repaired.get("arabic_translation", "").strip()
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
    models = models or get_filtered_live_models()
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

    for model_name in models:
        for attempt in range(MAX_SINGLE_RETRIES):
            try:
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    ReviewResult,
                    api_key=active_key,
                    system_instruction=REVIEWER_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                )
                sug_out = str(parsed.get("suggested_arabic", "")).strip()
                status = _normalize_review_status(parsed.get("status", "minor_edits"))
                if sug_out:
                    if status == "perfect" and arabic.strip():
                        sug_out = arabic.strip()
                    elif _looks_truncated(english, sug_out) or _pass2_over_condensed(english, arabic, sug_out):
                        continue
                    return {
                        "status": status,
                        "suggested_arabic": sug_out,
                        "reasoning": str(parsed.get("reasoning", "")).strip(),
                        "model_used": model_name,
                    }
            except Exception as e:
                _record_error(f"[{model_name}] {e}", error_sink)
                if _is_quota_error(str(e)):
                    active_key = _pick_alternate_api_key(active_key)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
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
            f"<segment id=\"{s.get('id', 0)}\">\n"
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
    for model_name in models:
        for attempt in range(MAX_BATCH_RETRIES):
            try:
                parsed = _call_gemini(
                    model_name,
                    prompt,
                    ReviewBatchResult,
                    api_key=active_key,
                    system_instruction=REVIEWER_SYSTEM_INSTRUCTION,
                    temperature=0.1,
                )
                for item in parsed.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    try:
                        item_id = int(item.get("id"))
                    except (TypeError, ValueError):
                        continue
                    if str(item.get("suggested_arabic", "")).strip():
                        by_id[item_id] = item
                if len(by_id) == len(batch_segments):
                    used_model = model_name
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
            suggested = str(item.get("suggested_arabic", "")).strip()
            reasoning = str(item.get("reasoning", "")).strip()
            if status == "perfect" and orig_ar.strip():
                suggested = orig_ar.strip()

            bad_suggestion = (
                not suggested
                or _looks_truncated(eng_text, suggested)
                or _pass2_over_condensed(eng_text, orig_ar, suggested)
                or (_has_english_leakage(eng_text, suggested) and not _has_english_leakage(eng_text, orig_ar))
            )
            if not bad_suggestion:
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
# 9. HIGH-LEVEL PIPELINES (TRANSLATOR, REVIEWER, RETRY & DIAGNOSTICS)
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
    Runs automated 2-Pass translation (Stage 0 Article Brief -> Pass 1 Draft -> Pass 2 Auto-Polish + Quality Guards)
    by default while preserving full backward compatibility with app.py.
    """
    if not skip_drive_import:
        has_arabic_in_drive = any(re.search(r"[\u0600-\u06FF]", p.get("text", "")) for p in paras)
        if has_arabic_in_drive:
            imported = import_existing_drive_translation(paras, glossary_pairs)
            if on_batch_done:
                on_batch_done(1, 1, "Imported from Drive")
            return imported, "Imported from Drive"

    models = models or get_filtered_live_models()
    indexed_paras = [{"id": idx + 1, "text": p.get("text", "")} for idx, p in enumerate(paras)]
    batches = build_word_budget_batches(indexed_paras, lambda x: x["text"], TARGET_TRANS_WORDS, MAX_TRANS_PARAS)
    if not batches:
        return [], ""

    keys = [pinned_api_key] if pinned_api_key else (api_keys if api_keys is not None else get_api_key_list())
    keys = [k for k in keys if k]
    if not keys:
        _record_error("No Gemini API keys configured.", error_sink)
        return [], ""

    # Stage 0: Extract article-level continuity brief and merge any manual Admin overrides
    auto_brief = extract_article_brief(
        [p["text"] for p in indexed_paras],
        models=models,
        api_key=keys[0],
        error_sink=error_sink,
    )
    if manual_brief_override and auto_brief:
        article_brief = f"MANDATORY ADMIN DIRECTIVES (HIGHEST PRIORITY):\n{manual_brief_override}\n\nAUTO-DETECTED CONTEXT:\n{auto_brief}"
    else:
        article_brief = manual_brief_override or auto_brief

    total_batches = len(batches)
    total_steps = total_batches * (2 if auto_polish else 1)

    def _run_pass1_batch(b_idx, batch, key_to_use, local_errs=None):
        payload = [{"id": p["id"], "english": p["text"]} for p in batch]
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
                "english": seg["english"],
                "arabic_translation": ar_txt,
                "glossary_notes": p_res.get("glossary_notes", seg.get("glossary_notes", "")),
                "user_arabic": ar_txt,
                "is_approved": False,
                "audit_notes": p_res.get("audit_notes", ""),
            })
        return out, used_m

    def _strip_internal_fields(chunks):
        cleaned = []
        for chunk in chunks:
            if not chunk:
                continue
            for seg in chunk:
                item = {
                    "id": seg["id"],
                    "english": seg["english"],
                    "arabic_translation": seg["arabic_translation"],
                    "glossary_notes": seg["glossary_notes"],
                    "user_arabic": seg["user_arabic"],
                    "is_approved": seg["is_approved"],
                }
                if seg.get("audit_notes"):
                    item["audit_notes"] = seg["audit_notes"]
                cleaned.append(item)
        return cleaned

    if pinned_api_key or len(keys) == 1 or total_batches == 1:
        use_key = keys[0]
        pass1_chunks = [None] * total_batches
        final_chunks = [None] * total_batches
        completed = 0
        model_used = ""

        for b_idx, batch in enumerate(batches):
            p1_out, m = _run_pass1_batch(b_idx, batch, use_key, error_sink)
            pass1_chunks[b_idx] = p1_out
            if m:
                model_used = m
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_steps, model_used)

        if not auto_polish:
            return _strip_internal_fields(pass1_chunks), model_used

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

        return _strip_internal_fields(final_chunks), model_used

    key_pool = queue.Queue()
    for k in keys:
        key_pool.put(k)

    all_errors = []
    completed = 0
    model_used = ""
    pass1_chunks = [None] * total_batches

    def _pass1_worker(b_idx, batch):
        my_key = key_pool.get()
        local_errs = []
        try:
            out, m = _run_pass1_batch(b_idx, batch, my_key, local_errs)
            return b_idx, out, m, local_errs
        finally:
            key_pool.put(my_key)

    with ThreadPoolExecutor(max_workers=min(len(keys), total_batches)) as executor:
        futures = [executor.submit(_pass1_worker, idx, batch) for idx, batch in enumerate(batches)]
        for fut in as_completed(futures):
            b_idx, out, m, errs = fut.result()
            pass1_chunks[b_idx] = out
            if m:
                model_used = m
            all_errors.extend(errs)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, total_steps, model_used)

    if not auto_polish:
        if all_errors:
            _record_error(all_errors[-1], error_sink)
        return _strip_internal_fields(pass1_chunks), model_used

    final_chunks = [None] * total_batches

    def _pass2_worker(b_idx, p1_chunk, prev_ar_tail):
        my_key = key_pool.get()
        local_errs = []
        try:
            out, m = _run_pass2_batch(b_idx, p1_chunk, prev_ar_tail, my_key, local_errs)
            return b_idx, out, m, local_errs
        finally:
            key_pool.put(my_key)

    with ThreadPoolExecutor(max_workers=min(len(keys), total_batches)) as executor:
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

    return _strip_internal_fields(final_chunks), model_used

def run_reviewer_ai_pipeline(
    paras,
    glossary_pairs,
    existing_trans_segments=None,
    models=None,
    api_keys=None,
    on_batch_done=None,
    error_sink=None,
):
    """Returns list of reviewer segments ready for side-by-side Diff workspace."""
    models = models or get_filtered_live_models()
    keys = api_keys if api_keys is not None else get_api_key_list()
    if not keys:
        _record_error("No Gemini API keys configured.", error_sink)
        return []

    has_arabic = any(re.search(r"[\u0600-\u06FF]", p.get("text", "")) for p in paras)

    if not has_arabic:
        reusable = bool(existing_trans_segments and summarize_segments(existing_trans_segments)[0] == "ready")
        if reusable:
            draft_segments = [
                {
                    "id": seg.get("id", idx + 1),
                    "english": seg.get("english", ""),
                    "arabic": seg.get("user_arabic", ""),
                    "glossary_notes": seg.get("glossary_notes", ""),
                }
                for idx, seg in enumerate(existing_trans_segments)
            ]
        else:
            # Safeguard: auto_polish=False here prevents a redundant 3-pass run since Review serves as Pass 2
            trans_segs, _ = run_translator_ai_pipeline(
                paras,
                glossary_pairs,
                models=models,
                api_keys=keys,
                error_sink=error_sink,
                auto_polish=False,
            )
            draft_segments = [
                {
                    "id": seg["id"],
                    "english": seg.get("english", ""),
                    "arabic": seg.get("user_arabic", ""),
                    "glossary_notes": seg.get("glossary_notes", ""),
                }
                for seg in trans_segs
            ]
    else:
        aligned = smart_align(paras)
        draft_segments = []
        for s in aligned:
            if s.get("arabic") == "[MISSING ARABIC TRANSLATION]" and s.get("english") != "[MISSING ENGLISH SOURCE]":
                tr_res = translate_with_ai(
                    s.get("english", ""),
                    glossary_pairs,
                    models=models,
                    api_key=keys[0],
                    error_sink=error_sink,
                    auto_polish=False,
                )
                s["arabic"] = tr_res.get("arabic_translation", "")
            if s.get("arabic") and s.get("arabic") != "[MISSING ARABIC TRANSLATION]":
                draft_segments.append({
                    "id": s["id"],
                    "english": s.get("english", ""),
                    "arabic": s.get("arabic", ""),
                    "glossary_notes": "",
                })

    rev_batches = build_word_budget_batches(draft_segments, lambda x: x.get("english", ""), TARGET_REVIEW_WORDS, MAX_REVIEW_PARAS)
    if not rev_batches:
        return []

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
                "status": status,
                "english": d_seg.get("english", ""),
                "original_arabic": d_seg.get("arabic", ""),
                "suggested_arabic": suggested,
                "reasoning": ai_r.get("reasoning", "") + notes_suffix,
                "user_arabic": suggested,
                "is_approved": status == "perfect" and bool(suggested.strip()),
            })
        return out, used_m

    if len(keys) == 1 or len(rev_batches) == 1:
        processed_results = []
        for idx, r_batch in enumerate(rev_batches):
            out, m = _run_rev_batch(idx, r_batch, keys[0], error_sink)
            processed_results.extend(out)
            if on_batch_done:
                on_batch_done(idx + 1, len(rev_batches), m)
        return processed_results

    key_pool = queue.Queue()
    for k in keys:
        key_pool.put(k)

    def _rev_worker(b_idx, r_batch):
        my_key = key_pool.get()
        local_errs = []
        try:
            out, m = _run_rev_batch(b_idx, r_batch, my_key, local_errs)
            return b_idx, out, m, local_errs
        finally:
            key_pool.put(my_key)

    ordered_outputs = [None] * len(rev_batches)
    completed = 0
    all_errors = []
    with ThreadPoolExecutor(max_workers=min(len(keys), len(rev_batches))) as executor:
        futures = [executor.submit(_rev_worker, idx, rb) for idx, rb in enumerate(rev_batches)]
        for fut in as_completed(futures):
            b_idx, out, m, errs = fut.result()
            ordered_outputs[b_idx] = out
            all_errors.extend(errs)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, len(rev_batches), m)

    if all_errors:
        _record_error(all_errors[-1], error_sink)

    return [seg for chunk in ordered_outputs if chunk for seg in chunk]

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
        if not is_segment_complete(seg) and seg.get("english") not in ["", "[MISSING ENGLISH SOURCE]"]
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
        if mode == "Translator Mode":
            retry_res = translate_with_ai(
                eng_text,
                glossary_pairs,
                models=active_models,
                api_key=chosen_key,
                error_sink=error_sink,
                article_brief=article_brief,
                prev_context=prev_ctx,
                auto_polish=True,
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
# 10. ADMIN-ONLY BEST-QUALITY AD-HOC TRANSLATOR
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

    # Single-paragraph fast & ultra-accurate path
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

    # Multi-paragraph full-article path (preserves paragraph alignment + cross-batch continuity)
    para_objs = [{"text": p} for p in paras]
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
