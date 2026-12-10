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

TARGET_TRANS_WORDS = 600
MAX_TRANS_PARAS = 8
TARGET_REVIEW_WORDS = 450
MAX_REVIEW_PARAS = 6

REQUEST_TIMEOUT_MS = 45000  # 45 seconds per API call (google-genai uses milliseconds)
MAX_BATCH_RETRIES = 2
MAX_SINGLE_RETRIES = 2
BASE_BACKOFF_SECONDS = 1.5
MAX_BACKOFF_SECONDS = 10.0

RETRYABLE_KEYWORDS = (
    "503", "500", "504", "high demand", "overloaded",
    "429", "timeout", "timed out", "quota", "resource_exhausted", "unavailable",
)

EXCLUDED_MODEL_TAGS = (
    "omni", "image", "imagen", "tts", "live", "audio", "transcribe",
    "embed", "embedding", "lyria", "nano-banana", "veo", "preview",
    "exp", "thinking", "legacy", "robotics", "aqa", "vision", "gemma",
    "learnlm", "computer-use", "deep-research",
)

PREFERRED_LIVE_ORDER = (
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-4-hydrogen",
    "gemini-2.0-flash-lite",
    "gemini-2.0-flash",
)

FALLBACK_MODELS_DEFAULT = [
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
]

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
# 2. STRUCTURED OUTPUT SCHEMAS
# ==========================================
class LeanTranslationResult(BaseModel):
    arabic_translation: str = Field(description="The finalized Arabic translation")

class LeanTranslationBatchItem(BaseModel):
    id: int
    arabic_translation: str

class LeanTranslationBatchResult(BaseModel):
    items: list[LeanTranslationBatchItem]

class ReviewResult(BaseModel):
    status: str = Field(description="Must be 'perfect', 'minor_edits', or 'major_rewrite'")
    suggested_arabic: str = Field(description="The finalized Arabic text")
    reasoning: str = Field(description="Detailed explanation of changes based on semantics and glossary")

class ReviewBatchItem(BaseModel):
    id: int
    status: str
    suggested_arabic: str
    reasoning: str

class ReviewBatchResult(BaseModel):
    items: list[ReviewBatchItem]

# ==========================================
# 3. API KEYS & FILTERED LIVE DISCOVERY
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

    for m in sorted(discovered_set, reverse=True):
        if m not in ordered:
            ordered.append(m)

    if not ordered:
        ordered = list(FALLBACK_MODELS_DEFAULT)

    return ordered

def get_filtered_live_models(force_refresh: bool = False):
    if force_refresh:
        _discover_live_models_cached.clear()
    return list(_discover_live_models_cached())

# ==========================================
# 4. MICRO-GLOSSARY, ALIGNMENT & SEGMENT HELPERS
# ==========================================
def _term_in_text(en_term: str, text_lower: str) -> bool:
    t = en_term.strip().lower()
    if not t:
        return False
    if len(t) > 3 and t.endswith("y"):
        stem = re.escape(t[:-1])
        pattern = rf"(?<!\w){stem}(?:y|ies|ied)(?!\w)"
    else:
        pattern = rf"(?<!\w){re.escape(t)}(?:s|es|ed|ing|'s)?(?!\w)"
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

def _looks_truncated(english_text: str, arabic_text: str) -> bool:
    """Length-ratio guard: flags long English paragraphs (>=40 words) whose Arabic translation looks summarized."""
    en_words = len(re.findall(r"[a-zA-Z]+", english_text or ""))
    if en_words < 40:
        return False
    ar_words = len(re.findall(r"[\u0600-\u06FF]+", arabic_text or ""))
    return ar_words < int(en_words * 0.45)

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
# 5. CORE GEMINI CALLER (THREAD-SAFE, NO THINKING OVERRIDES)
# ==========================================
def _is_retryable(err_str: str) -> bool:
    low = err_str.lower()
    return any(kw in low for kw in RETRYABLE_KEYWORDS)

def _backoff_sleep(attempt: int):
    time.sleep(min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS))

def _record_error(msg: str, error_sink=None):
    if error_sink is not None:
        error_sink.append(msg)

def _call_gemini(model_name: str, prompt: str, schema_type, api_key: str):
    if not GENAI_AVAILABLE or not api_key:
        raise ValueError("Google GenAI SDK missing or no Gemini API key configured.")
    client = _make_client(api_key)
    cfg = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=schema_type,
        safety_settings=safety_settings,
        temperature=0.2,
    )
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
# 6. LITERARY 12-STEP TRANSLATION & REVIEW FUNCTIONS
# ==========================================
def translate_with_ai(english: str, glossary_pairs, models=None, api_key=None, error_sink=None):
    models = models or get_filtered_live_models()
    chosen_key = api_key or _get_next_api_key_threadsafe()
    micro_glossary = format_micro_glossary(english, glossary_pairs)
    local_notes = compute_local_glossary_notes(english, glossary_pairs)

    prompt = f"""You are a master literary and technical translator between Arabic and English, endowed with deep bilingual erudition and extensive literary appreciation in both tongues. Above all, you possess profound, specialized expertise in the culture, ethos, and literature of 12-Step recovery fellowships.

YOUR IDENTITY & PHILOSOPHY:
- Tone of Fellowship: You convey the core spirit of recovery: humble, compassionate, clinically sound, non-judgmental, and non-moralizing. You write as an experienced fellow speaking to another.
- Literary Eloquence without Affectation: Your Arabic is fluid, resonant, and natural (فصيحة، رصينة، منسابة بلا تقعر). You respect Arabic rhetoric, avoiding robotic literalism.
- Pronoun & Context Awareness: Actively resolve pronouns (e.g., "it", "the program") to reflect the correct grammatical gender and cultural noun in Arabic context.

MANDATORY GLOSSARY ENFORCEMENT:
- You treat the provided recovery glossary as inviolable dogma.
- Whenever an English recovery term matches the glossary, you MUST use the exact Arabic term provided. Never substitute it with synonyms.

CRITICAL DIRECTIVE: You are strictly forbidden from summarizing, condensing, or skipping any text. You must translate every single sentence comprehensively. If a paragraph is long, process it line-by-line to ensure zero data loss.

OFFICIAL GLOSSARY (MATCHED FOR THIS TEXT):
{micro_glossary}

Translate:
English Source: "{english}"
"""
    for model_name in models:
        for attempt in range(MAX_SINGLE_RETRIES):
            try:
                parsed = _call_gemini(model_name, prompt, LeanTranslationResult, api_key=chosen_key)
                ar_out = str(parsed.get("arabic_translation", "")).strip()
                if ar_out:
                    return {"arabic_translation": ar_out, "glossary_notes": local_notes, "model_used": model_name}
            except Exception as e:
                _record_error(f"[{model_name}] {e}", error_sink)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
    return {"arabic_translation": "", "glossary_notes": "⚠ Error", "model_used": ""}

def review_with_ai(english: str, arabic: str, glossary_pairs, models=None, api_key=None, error_sink=None):
    models = models or get_filtered_live_models()
    chosen_key = api_key or _get_next_api_key_threadsafe()
    micro_glossary = format_micro_glossary(english, glossary_pairs)

    prompt = f"""You are a senior bilingual literary editor and a renowned 12-Step recovery literature specialist. You master the rhetoric of both Arabic and English, with acute sensitivity to fellowship semantics.

YOUR EDITORIAL CRITERIA:
1. Spiritual & Emotional Integrity: Ensure the Arabic translation captures the exact nuance of the original English—neither diluting its psychological gravity nor turning it into moralistic preaching.
2. Narrative Flow & Arabic Idiom: Ensure sentences flow naturally with proper Arabic syntax, punctuation, and rhythm. Eliminate clunky translative traces.
3. Strict Terminology Audit: Verify that recovery concepts strictly adhere to the official glossary. If a term misses the specific fellowship consensus, correct it to the exact glossary equivalent and explain the recovery rationale in 'reasoning'.

CRITICAL DIRECTIVE: You are strictly forbidden from summarizing, condensing, or skipping any text. You must review and reconstruct every single sentence comprehensively to ensure zero data loss.

OFFICIAL GLOSSARY (MATCHED FOR THIS TEXT):
{micro_glossary}

Review this pair:
English Source: "{english}"
Original Arabic: "{arabic}"
"""
    for model_name in models:
        for attempt in range(MAX_SINGLE_RETRIES):
            try:
                parsed = _call_gemini(model_name, prompt, ReviewResult, api_key=chosen_key)
                sug_out = str(parsed.get("suggested_arabic", "")).strip()
                if sug_out:
                    return {
                        "status": parsed.get("status", "minor_edits"),
                        "suggested_arabic": sug_out,
                        "reasoning": parsed.get("reasoning", ""),
                        "model_used": model_name,
                    }
            except Exception as e:
                _record_error(f"[{model_name}] {e}", error_sink)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
    return {"status": "major_rewrite", "suggested_arabic": arabic, "reasoning": "⚠ Error", "model_used": ""}

def translate_batch_with_fallback(batch_segments, glossary_pairs, models=None, api_key=None, error_sink=None):
    models = models or get_filtered_live_models()
    chosen_key = api_key or _get_next_api_key_threadsafe()
    if not GENAI_AVAILABLE or not chosen_key:
        _record_error("Google GenAI SDK missing or GEMINI_API_KEYS not configured.", error_sink)
        return [
            {"id": s.get("id", 0), "arabic_translation": "", "glossary_notes": "⚠ Error", "model_used": ""}
            for s in batch_segments
        ]

    combined_eng = "\n".join([s.get("english", "") for s in batch_segments])
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    input_payload = "\n\n".join([f"ID: {s.get('id', 0)}\nText: {s.get('english', '')}" for s in batch_segments])

    prompt = f"""You are a master literary and technical translator between Arabic and English, endowed with deep bilingual erudition. Above all, you possess profound, specialized expertise in the culture, ethos, and literature of 12-Step recovery fellowships.

YOUR IDENTITY & PHILOSOPHY:
- Tone of Fellowship: You convey the core spirit of recovery: humble, compassionate, clinically sound, non-judgmental, and non-moralizing. You write as an experienced fellow speaking to another.
- Literary Eloquence without Affectation: Your Arabic is fluid, resonant, and natural (فصيحة، رصينة، منسابة بلا تقعر). You respect Arabic rhetoric, avoiding robotic literalism.
- Pronoun & Context Awareness: Actively resolve pronouns (e.g., "it", "the program") to reflect the correct grammatical gender and cultural noun in Arabic context.

MANDATORY GLOSSARY ENFORCEMENT:
- You treat the provided recovery glossary as inviolable dogma.
- Whenever an English recovery term matches the glossary, you MUST use the exact Arabic term provided. Never substitute it with synonyms.

CRITICAL DIRECTIVE: You are strictly forbidden from summarizing, condensing, or skipping any text. You must translate every single sentence comprehensively. If a paragraph is long, process it line-by-line to ensure zero data loss.

OFFICIAL GLOSSARY (MATCHED FOR THIS BATCH):
{micro_glossary}

Segments to Translate:
{input_payload}"""

    by_id = {}
    used_model = ""
    for model_name in models:
        for attempt in range(MAX_BATCH_RETRIES):
            try:
                parsed = _call_gemini(model_name, prompt, LeanTranslationBatchResult, api_key=chosen_key)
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
        local_notes = compute_local_glossary_notes(eng_text, glossary_pairs)
        ar_val = by_id.get(seg_id, "")

        # Length-ratio guard + missing segment recovery
        if not ar_val or _looks_truncated(eng_text, ar_val):
            res = translate_with_ai(eng_text, glossary_pairs, models=models, api_key=chosen_key, error_sink=error_sink)
            retry_ar = res.get("arabic_translation", "").strip()
            if len(retry_ar) > len(ar_val):
                ar_val = retry_ar
                if res.get("model_used"):
                    used_model = res["model_used"]
            if not ar_val:
                local_notes = "⚠ Error"

        results.append({
            "id": seg_id,
            "arabic_translation": ar_val,
            "glossary_notes": local_notes,
            "model_used": used_model,
        })
    return results

def review_batch_with_fallback(batch_segments, glossary_pairs, models=None, api_key=None, error_sink=None):
    models = models or get_filtered_live_models()
    chosen_key = api_key or _get_next_api_key_threadsafe()
    if not GENAI_AVAILABLE or not chosen_key:
        _record_error("Google GenAI SDK missing or GEMINI_API_KEYS not configured.", error_sink)
        return [
            {"id": s.get("id", 0), "status": "major_rewrite", "suggested_arabic": s.get("arabic", ""), "reasoning": "⚠ Error", "model_used": ""}
            for s in batch_segments
        ]

    combined_eng = "\n".join([s.get("english", "") for s in batch_segments])
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    input_payload = "\n\n".join(
        [f"ID: {s.get('id', 0)}\nEnglish: {s.get('english', '')}\nArabic: {s.get('arabic', '')}" for s in batch_segments]
    )

    prompt = f"""You are a senior bilingual literary editor and a renowned 12-Step recovery literature specialist. You master the rhetoric of both Arabic and English, with acute sensitivity to fellowship semantics.

YOUR EDITORIAL CRITERIA FOR THIS BATCH:
1. Spiritual & Emotional Integrity: Ensure the Arabic translation captures the exact nuance of the original English—neither diluting its psychological gravity nor turning it into moralistic preaching.
2. Narrative Flow & Arabic Idiom: Ensure sentences flow naturally with proper Arabic syntax, punctuation, and rhythm. Eliminate clunky translative traces.
3. Strict Terminology Audit: Verify that recovery concepts strictly adhere to the official glossary. If a term misses the specific fellowship consensus, correct it to the exact glossary equivalent and explain the recovery rationale in 'reasoning'.
4. Status Assignment: 'perfect' (no edits needed), 'minor_edits' (small grammar/term corrections), 'major_rewrite' (missed core meaning or severely awkward).

CRITICAL DIRECTIVE: You are strictly forbidden from summarizing, condensing, or skipping any text. You must review and reconstruct every single sentence comprehensively to ensure zero data loss.

OFFICIAL GLOSSARY (MATCHED FOR THIS BATCH):
{micro_glossary}

Pairs to Review:
{input_payload}"""

    by_id = {}
    used_model = ""
    for model_name in models:
        for attempt in range(MAX_BATCH_RETRIES):
            try:
                parsed = _call_gemini(model_name, prompt, ReviewBatchResult, api_key=chosen_key)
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
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
        if len(by_id) == len(batch_segments):
            break

    results = []
    for s in batch_segments:
        seg_id = int(s.get("id", 0))
        if seg_id in by_id:
            item = by_id[seg_id]
            results.append({
                "id": seg_id,
                "status": item.get("status", "minor_edits"),
                "suggested_arabic": item.get("suggested_arabic", ""),
                "reasoning": item.get("reasoning", ""),
                "model_used": used_model,
            })
        else:
            res = review_with_ai(s.get("english", ""), s.get("arabic", ""), glossary_pairs, models=models, api_key=chosen_key, error_sink=error_sink)
            results.append({
                "id": seg_id,
                "status": res.get("status", "minor_edits"),
                "suggested_arabic": res.get("suggested_arabic", ""),
                "reasoning": res.get("reasoning", ""),
                "model_used": res.get("model_used", used_model),
            })
    return results

# ==========================================
# 7. HIGH-LEVEL PIPELINES (TRANSLATOR, REVIEWER, RETRY & DIAGNOSTICS)
# ==========================================
def run_translator_ai_pipeline(
    paras,
    glossary_pairs,
    models=None,
    api_keys=None,
    pinned_api_key=None,
    on_batch_done=None,
    error_sink=None,
):
    """Returns (processed_segments, model_used). Safe for both main-thread and multi-article workers."""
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

    def _process_one_batch(batch, key_to_use, local_errs=None):
        payload = [{"id": p["id"], "english": p["text"]} for p in batch]
        ai_results = translate_batch_with_fallback(payload, glossary_pairs, models=models, api_key=key_to_use, error_sink=local_errs)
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
            })
        return out, used_m

    # Pinned key mode (called inside multi-article worker or single-key mode)
    if pinned_api_key:
        processed_results, model_used = [], ""
        total_b = len(batches)
        for idx, batch in enumerate(batches):
            out, m = _process_one_batch(batch, pinned_api_key, error_sink)
            processed_results.extend(out)
            if m:
                model_used = m
            if on_batch_done:
                on_batch_done(idx + 1, total_b, model_used)
        return processed_results, model_used

    keys = api_keys if api_keys is not None else get_api_key_list()
    if not keys:
        _record_error("No Gemini API keys configured.", error_sink)
        return [], ""

    if len(keys) == 1 or len(batches) == 1:
        return run_translator_ai_pipeline(
            paras, glossary_pairs, models=models, pinned_api_key=keys[0],
            on_batch_done=on_batch_done, error_sink=error_sink,
        )

    key_pool = queue.Queue()
    for k in keys:
        key_pool.put(k)

    def _batch_worker(b_idx, batch):
        my_key = key_pool.get()
        local_errs = []
        try:
            out, m = _process_one_batch(batch, my_key, local_errs)
            return b_idx, out, m, local_errs
        finally:
            key_pool.put(my_key)

    ordered_outputs = [None] * len(batches)
    completed, model_used = 0, ""
    all_errors = []
    with ThreadPoolExecutor(max_workers=min(len(keys), len(batches))) as executor:
        futures = [executor.submit(_batch_worker, idx, batch) for idx, batch in enumerate(batches)]
        for fut in as_completed(futures):
            b_idx, out, m, errs = fut.result()
            ordered_outputs[b_idx] = out
            if m:
                model_used = m
            all_errors.extend(errs)
            completed += 1
            if on_batch_done:
                on_batch_done(completed, len(batches), model_used)

    if all_errors:
        _record_error(all_errors[-1], error_sink)

    return [seg for chunk in ordered_outputs if chunk for seg in chunk], model_used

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
            trans_segs, _ = run_translator_ai_pipeline(
                paras, glossary_pairs, models=models, api_keys=keys, error_sink=error_sink,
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
                tr_res = translate_with_ai(s.get("english", ""), glossary_pairs, models=models, api_key=keys[0], error_sink=error_sink)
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

    def _run_rev_batch(r_batch, key_to_use, local_errs=None):
        ai_revs = review_batch_with_fallback(r_batch, glossary_pairs, models=models, api_key=key_to_use, error_sink=local_errs)
        rev_by_id = {int(r.get("id", -1)): r for r in ai_revs}
        out, used_m = [], ""
        for d_seg in r_batch:
            seg_id = int(d_seg.get("id", 0))
            ai_r = rev_by_id.get(seg_id, {})
            if ai_r.get("model_used"):
                used_m = ai_r["model_used"]
            suggested = ai_r.get("suggested_arabic", "") or d_seg.get("arabic", "")
            notes_suffix = f" | {d_seg.get('glossary_notes', '')}" if d_seg.get("glossary_notes") else ""
            out.append({
                "id": seg_id,
                "status": ai_r.get("status", "minor_edits"),
                "english": d_seg.get("english", ""),
                "original_arabic": d_seg.get("arabic", ""),
                "suggested_arabic": suggested,
                "reasoning": ai_r.get("reasoning", "") + notes_suffix,
                "user_arabic": suggested,
                "is_approved": ai_r.get("status") == "perfect" and bool(suggested.strip()),
            })
        return out, used_m

    if len(keys) == 1 or len(rev_batches) == 1:
        processed_results = []
        for idx, r_batch in enumerate(rev_batches):
            out, m = _run_rev_batch(r_batch, keys[0], error_sink)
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
            out, m = _run_rev_batch(r_batch, my_key, local_errs)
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

    for step, idx in enumerate(missing):
        item = segments[idx]
        eng_text = item.get("english", "")
        chosen_key = api_key or _get_next_api_key_threadsafe()
        used_m = ""
        if mode == "Translator Mode":
            retry_res = translate_with_ai(eng_text, glossary_pairs, models=active_models, api_key=chosen_key, error_sink=error_sink)
            ar_txt = retry_res.get("arabic_translation", "").strip()
            used_m = retry_res.get("model_used", "")
            if ar_txt:
                item["arabic_translation"] = ar_txt
                item["user_arabic"] = ar_txt
                item["glossary_notes"] = retry_res.get("glossary_notes", "")
        else:
            orig_ar = str(item.get("original_arabic", "")).strip()
            if not orig_ar:
                tr_res = translate_with_ai(eng_text, glossary_pairs, models=active_models, api_key=chosen_key, error_sink=error_sink)
                orig_ar = tr_res.get("arabic_translation", "").strip()
                item["original_arabic"] = orig_ar
            if orig_ar:
                rev_res = review_with_ai(eng_text, orig_ar, glossary_pairs, models=active_models, api_key=chosen_key, error_sink=error_sink)
                suggested = rev_res.get("suggested_arabic", "").strip() or orig_ar
                used_m = rev_res.get("model_used", "")
                item["status"] = rev_res.get("status", "minor_edits")
                item["suggested_arabic"] = suggested
                item["reasoning"] = rev_res.get("reasoning", "")
                item["user_arabic"] = suggested
                item["is_approved"] = (rev_res.get("status") == "perfect")
        if on_step_done:
            on_step_done(step + 1, total_missing, used_m)
    return segments

def test_ai_engine_sample(sample_en: str, glossary_pairs):
    """Diagnostics helper used in System Tools to verify keys, live models, and latency."""
    keys = get_api_key_list()
    if not keys:
        return {"ok": False, "error": "لا توجد مفاتيح GEMINI_API_KEYS في Streamlit Secrets."}
    models = get_filtered_live_models(force_refresh=True)
    errs = []
    t0 = time.time()
    res = translate_with_ai(sample_en, glossary_pairs, models=models, api_key=keys[0], error_sink=errs)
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
