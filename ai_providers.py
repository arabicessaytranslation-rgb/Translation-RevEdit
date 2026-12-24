from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
import threading
import time
from typing import Any

from pydantic import BaseModel
import requests

try:
    import streamlit as st
except ImportError:  # pragma: no cover
    st = None

try:
    from streamlit.runtime.scriptrunner import get_script_run_ctx as _get_script_run_ctx
except Exception:
    try:
        from streamlit.runtime.scriptrunner.script_run_context import (
            get_script_run_ctx as _get_script_run_ctx,
        )
    except Exception:
        _get_script_run_ctx = None

try:
    from google import genai
    from google.genai import types as genai_types

    GENAI_AVAILABLE = True
except ImportError:
    genai = None
    genai_types = None
    GENAI_AVAILABLE = False


# ==========================================
# 1. EXCEPTIONS
# ==========================================
class ProviderError(RuntimeError):
    """Base error raised by the multi-provider AI router."""


class TruncatedOutputError(ProviderError):
    """Raised when a model hits max_tokens / MAX_TOKENS or truncates JSON output."""

    def __init__(self, message: str, model_tag: str = ""):
        super().__init__(message)
        self.model_tag = model_tag


class SchemaValidationError(ProviderError):
    """Raised when JSON parsing or Pydantic validation fails."""


class PurityViolationError(ProviderError):
    """Raised when output violates Arabic purity rules."""


class AllProvidersExhaustedError(ProviderError):
    """Raised when every healthy bucket across all allowed providers is exhausted or cooling down."""

    def __init__(self, message: str, shortest_cooldown_s: int = 0, last_error: str = ""):
        super().__init__(message)
        self.shortest_cooldown_s = max(0, int(shortest_cooldown_s or 0))
        self.last_error = last_error or ""


# ==========================================
# 2. CONSTANTS, CURATED FALLBACKS & FILTERS
# ==========================================
PROVIDER_DISPLAY_NAMES = {
    "gemini": "Gemini",
    "groq": "Groq",
    "cloudflare": "Cloudflare",
    "cohere": "Cohere",
    "mistral": "Mistral",
    "openrouter": "OpenRouter",
}

PROVIDER_BASE_TIERS = {
    "gemini": 1,
    "groq": 1,
    "cohere": 2,
    "mistral": 2,
    "openrouter": 2,
    "custom": 2,
    "cloudflare": 3,
}

# Batch-packing limits (words, blocks) tuned per provider TPM/context characteristics
PROVIDER_BATCH_LIMITS = {
    "gemini": (1500, 45),
    "cloudflare": (1500, 45),
    "groq": (750, 35),
    "cohere": (1100, 40),
    "mistral": (1100, 40),
    "openrouter": (900, 35),
    "custom": (800, 35),
}

DEFAULT_MAX_OUTPUT_TOKENS = {
    "gemini": 8192,
    "groq": 8192,
    "cloudflare": 4096,
    "cohere": 4096,
    "mistral": 8192,
    "openrouter": 4096,
    "custom": 4096,
}

HTTP_TIMEOUT_CONNECT_S = 15
HTTP_TIMEOUT_READ_S = 70
GEMINI_REQUEST_TIMEOUT_MS = 65000

MODEL_DISCOVERY_TTL_SECONDS = 3600
DISCOVERY_RETRY_COOLDOWN_SECONDS = 60
MODEL_QUARANTINE_TTL_SECONDS = 2700  # 45 minutes
SCHEMA_QUARANTINE_TTL_SECONDS = 1200  # 20 minutes after 3 consecutive schema failures
RPM_COOLDOWN_SECONDS = 60
RPD_COOLDOWN_SECONDS = 18000  # 5 hours (Gemini / generic)
ESCALATED_RPD_COOLDOWN_SECONDS = 14400  # 4 hours after 3 consecutive 429s
DEFAULT_CALL_WALL_CLOCK_SECONDS = 150.0
DEFAULT_MAX_HOPS = 10

VALID_ROUTING_STRATEGIES = ("two_brain", "gemini_first", "groq_first")

# Gemini model filters (excludes legacy/retired & non-text models)
GEMINI_EXCLUDED_TAGS = (
    "omni", "image", "imagen", "tts", "live", "audio", "transcribe",
    "embed", "embedding", "lyria", "nano-banana", "veo", "preview",
    "exp", "thinking", "legacy", "robotics", "aqa", "vision", "gemma",
    "learnlm", "computer-use", "deep-research", "-001",
)
_GEMINI_LEGACY_VERSION_RE = re.compile(r"(?:^|[-_])(?:1\.0|1\.5|2\.0)(?:$|[-_])")
_GEMINI_VERSION_RE = re.compile(r"gemini-(\d+)(?:\.(\d+))?")
_DATED_VARIANT_RE = re.compile(r"(?:-\d{3,}$|-\d{2}-\d{4}$|-\d{4}-\d{2}-\d{2}$)")

GEMINI_FALLBACK_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
]
GEMINI_ADMIN_FALLBACK_MODELS = [
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
]

# Groq model filters (excludes audio/guard/vision/tiny <14B models)
GROQ_EXCLUDED_TAGS = (
    "whisper", "tts", "guard", "safeguard", "prompt-guard", "vision",
    "embed", "embedding", "audio", "transcribe", "playai", "orpheus",
    "rerank", "moderat", "ocr", "compound-beta-mini", "distil-whisper",
    "-vl", "vl-",
)
GROQ_FALLBACK_MODELS = [
    "qwen/qwen3-32b",
    "openai/gpt-oss-120b",
    "llama-3.3-70b-versatile",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "openai/gpt-oss-20b",
]

# Cloudflare Workers AI curated Neuron-efficient Arabic-strong pool (Tier 3 overflow)
CLOUDFLARE_CURATED_MODELS = [
    "@cf/mistralai/mistral-small-3.1-24b-instruct",
    "@cf/google/gemma-4-26b-a4b-it",
    "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    "@cf/qwen/qwen3-30b-a3b-fp8",
]

# Optional no-card OpenAI-compatible provider defaults
COHERE_BASE_URL = "https://api.cohere.ai/compatibility/v1"
COHERE_FALLBACK_MODELS = [
    "command-a-03-2025",
    "command-r-plus-08-2024",
    "command-r-08-2024",
]

MISTRAL_BASE_URL = "https://api.mistral.ai/v1"
MISTRAL_FALLBACK_MODELS = [
    "mistral-large-latest",
    "mistral-small-latest",
]

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_FALLBACK_MODELS = [
    "meta-llama/llama-3.3-70b-instruct:free",
    "mistralai/mistral-small-3.1-24b-instruct:free",
    "google/gemma-3-27b-it:free",
]

# Shared exclusion keywords for OpenAI-compatible discovery
OPENAI_EXCLUDED_TAGS = (
    "whisper", "tts", "guard", "safeguard", "prompt-guard", "vision",
    "embed", "embedding", "audio", "transcribe", "rerank", "moderat",
    "image", "imagen", "flux", "sdxl", "sora", "veo", "ocr",
    "playai", "orpheus", "command-light", "pixtral", "voxtral",
)

# Purity & classification regexes
_FOREIGN_SCRIPT_RE = re.compile(r"[\u4E00-\u9FFF\u3040-\u30FF\uAC00-\uD7AF\u0400-\u04FF]")
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_THINK_TAG_LEFTOVER_RE = re.compile(r"</?\s*think\s*>", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_PARAM_SIZE_RE = re.compile(r"(?:^|[-_/:])(\d+(?:\.\d+)?)b(?=$|[-_/:])", re.IGNORECASE)
_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)", re.IGNORECASE)
_URL_EMAIL_RE = re.compile(r"https?://\S+|www\.\S+|\S+@\S+")
_EN_WORD_RE = re.compile(r"[a-zA-Z]+")
_EN_CLAUSE_RE = re.compile(r"[A-Za-z]+(?:\s+[A-Za-z]+){2,}")

# Error detection keywords
_AUTH_INVALID_KEYWORDS = (
    "invalid api key",
    "api_key_invalid",
    "api key not valid",
    "invalid_api_key",
    "authentication failed",
    "invalid authentication",
    "unauthorized",
    "unauthenticated",
    "incorrect api key",
    "invalid token",
    "bad credentials",
)
_MODEL_UNAVAILABLE_KEYWORDS = (
    "404",
    "not found",
    "model_not_found",
    "model not found",
    "does not exist",
    "deprecated",
    "retired",
    "decommissioned",
    "no longer available",
    "is not found for api version",
    "no such model",
    "unknown model",
    "model is not supported",
    "not supported for generatecontent",
    "response_schema",
    "json schema",
)
_RPD_KEYWORDS = (
    "perday",
    "per_day",
    "per day",
    "generaterequestsperday",
    "requestsperday",
    "tokens per day",
    "requests per day",
    "daily",
    "limit: 0",
    "limit\":0",
    "limit\": 0",
    "10000 neurons",
    "daily free allocation",
    "daily allocation",
    "daily quota",
    "daily limit",
    "free allocation exceeded",
)
_CF_NEURON_KEYWORDS = (
    "neurons",
    "free allocation",
    "4006",
    "40006",
    "ai inference allocation",
)
_RPM_OR_TRANSIENT_KEYWORDS = (
    "429",
    "503",
    "500",
    "502",
    "504",
    "rate limit",
    "rate_limit",
    "too many requests",
    "resource_exhausted",
    "quota",
    "high demand",
    "overloaded",
    "unavailable",
    "timeout",
    "timed out",
    "connection reset",
    "read timed out",
)
_JSON_MODE_UNSUPPORTED_KEYWORDS = (
    "json_object",
    "response_format",
    "json mode",
    "not support json",
    "unsupported parameter",
    "json_validate_failed",
    "failed to validate json",
)
_TRUNCATION_ERROR_KEYWORDS = (
    "max_tokens",
    "max completion tokens",
    "output token limit",
    "truncated",
)

# Fields exempt from 3+ Latin word English-leakage checks (still checked for foreign scripts / <think>)
_DEFAULT_LATIN_ALLOWED_FIELDS = {
    "reasoning",
    "audit_notes",
    "narrator_gender",
    "speaker_perspective",
    "tone_and_genre",
    "key_entities_and_pronouns",
    "status",
    "id",
    "row_id",
}


# ==========================================
# 3. THREAD-SAFE MODULE STATE
# ==========================================
_CONFIG_LOCK = threading.Lock()
_REGISTRY_INITIALIZED = False
_PROVIDERS_CONFIG: dict[str, dict[str, Any]] = {}
_SECRET_VALUES_FOR_REDACTION: list[str] = []
_ADMIN_SECRET_OVERRIDES: dict[str, str] = {"bulk": "", "admin": ""}
_ROUTING_STRATEGY = "two_brain"
_ENABLED_PROVIDERS: dict[str, bool] = {}

_DISCOVERY_LOCK = threading.Lock()
# (provider_id, key_fp, is_admin) -> {"models": [...], "discovered_set": set(), "ts": float}
_DISCOVERY_CACHE: dict[tuple[str, str, bool], dict[str, Any]] = {}
_LAST_FORCE_REFRESH_TS: dict[str, float] = {}

_BUCKET_LOCK = threading.Lock()
# f"{provider_id}:{key_fp}:{model_name}" -> state dict
_BUCKETS: dict[str, dict[str, Any]] = {}
# (provider_id, key_fp) -> reason str
_AUTH_INVALID_KEYS: dict[tuple[str, str], str] = {}
# (provider_id, model_name) -> expiry timestamp
_QUARANTINED_MODELS: dict[tuple[str, str], float] = {}

_CURSOR_LOCK = threading.Lock()
_KEY_CURSOR: dict[str, int] = {}

_GEMINI_SAFETY_SETTINGS = []
if GENAI_AVAILABLE and genai_types is not None:
    _GEMINI_SAFETY_SETTINGS = [
        genai_types.SafetySetting(
            category=genai_types.HarmCategory.HARM_CATEGORY_HARASSMENT,
            threshold=genai_types.HarmBlockThreshold.BLOCK_NONE,
        ),
        genai_types.SafetySetting(
            category=genai_types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
            threshold=genai_types.HarmBlockThreshold.BLOCK_NONE,
        ),
        genai_types.SafetySetting(
            category=genai_types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
            threshold=genai_types.HarmBlockThreshold.BLOCK_NONE,
        ),
        genai_types.SafetySetting(
            category=genai_types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
            threshold=genai_types.HarmBlockThreshold.BLOCK_NONE,
        ),
    ]


# ==========================================
# 4. UTILITY HELPERS
# ==========================================
def _key_fingerprint(api_key: str) -> str:
    return hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:8]


def _normalize_model_name(name: str) -> str:
    return str(name or "").replace("models/", "").strip()


def format_model_tag(provider_id: str, model_name: str) -> str:
    with _CONFIG_LOCK:
        cfg = _PROVIDERS_CONFIG.get(provider_id)
        label = cfg["display_name"] if cfg else PROVIDER_DISPLAY_NAMES.get(provider_id, provider_id.title())
    return f"[{label}] {_normalize_model_name(model_name)}"


def sanitize_error_message(msg: Any) -> str:
    """Scrubs any registered API key or token substrings out of error messages."""
    text = str(msg or "")
    if not text:
        return ""
    with _CONFIG_LOCK:
        secrets_list = list(_SECRET_VALUES_FOR_REDACTION)
    for sec in secrets_list:
        if sec and len(sec) >= 8 and sec in text:
            text = text.replace(sec, "***REDACTED***")
    # Also redact common Bearer/key query patterns defensively
    text = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]{12,}", r"\1***REDACTED***", text, flags=re.IGNORECASE)
    text = re.sub(r"([?&]key=)[A-Za-z0-9._\-]{12,}", r"\1***REDACTED***", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:360]


def _seconds_until_next_utc_midnight() -> int:
    now_utc = datetime.now(timezone.utc)
    next_midnight = datetime(
        now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc
    ).timestamp() + 86400.0
    diff = int(next_midnight - now_utc.timestamp())
    return max(300, min(diff + 60, 86460))


def _parse_duration_header(raw_val: Any) -> float | None:
    """Parses Groq/HTTP reset headers like '2m59.56s', '7.66s', '500ms', '1h2m', or '12.5'."""
    if raw_val is None:
        return None
    s = str(raw_val).strip()
    if not s:
        return None
    try:
        return max(0.0, float(s))
    except ValueError:
        pass
    matches = _DURATION_TOKEN_RE.findall(s)
    if not matches:
        return None
    total = 0.0
    for num_str, unit in matches:
        val = float(num_str)
        u = unit.lower()
        if u == "ms":
            total += val / 1000.0
        elif u == "s":
            total += val
        elif u == "m":
            total += val * 60.0
        elif u == "h":
            total += val * 3600.0
    return max(0.0, total)


def _estimate_tokens(text: str) -> int:
    """Conservative token estimate (Arabic averages ~1.5x English density)."""
    if not text:
        return 0
    return max(1, int(len(text) / 3.0))


def _is_on_streamlit_script_thread() -> bool:
    if st is None:
        return False
    if _get_script_run_ctx is None:
        return threading.current_thread() is threading.main_thread()
    try:
        return _get_script_run_ctx() is not None
    except Exception:
        return False


def _parse_secret_list(raw_val: Any) -> list[str]:
    if raw_val is None:
        return []
    if isinstance(raw_val, str):
        items = [x.strip() for x in raw_val.replace("\n", ",").split(",")]
        return [x for x in items if x]
    if isinstance(raw_val, (list, tuple, set)):
        out = []
        for x in raw_val:
            s = str(x or "").strip()
            if s:
                out.append(s)
        return out
    return []


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen = set()
    out = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


# ==========================================
# 5. MAIN-THREAD SECRETS SNAPSHOT (MITIGATION #11)
# ==========================================
def _read_secrets_dict_safe() -> dict[str, Any]:
    if st is None or not _is_on_streamlit_script_thread():
        return {}
    try:
        return dict(st.secrets)
    except Exception:
        return {}


def refresh_provider_registry_from_secrets(force: bool = False, only_if_empty: bool = False) -> bool:
    """
    Snapshots provider keys and endpoints from st.secrets into a thread-safe module cache.
    Safe to call from Streamlit script threads; ThreadPoolExecutor worker threads skip st.secrets
    and always read solely from the cached snapshot.
    """
    global _REGISTRY_INITIALIZED, _PROVIDERS_CONFIG, _SECRET_VALUES_FOR_REDACTION, _ADMIN_SECRET_OVERRIDES

    with _CONFIG_LOCK:
        if only_if_empty and _REGISTRY_INITIALIZED and _PROVIDERS_CONFIG:
            return True
        if not force and _REGISTRY_INITIALIZED and _PROVIDERS_CONFIG:
            return True

    if not _is_on_streamlit_script_thread():
        return bool(_PROVIDERS_CONFIG)

    secrets = _read_secrets_dict_safe()
    if not secrets:
        return bool(_PROVIDERS_CONFIG)

    new_configs: dict[str, dict[str, Any]] = {}
    redaction_pool: list[str] = []

    def _register_keys(keys: list[str]) -> list[str]:
        cleaned = _dedupe_preserve_order([k.strip() for k in keys if k and k.strip()])
        redaction_pool.extend(cleaned)
        return cleaned

    # 1. Google Gemini (2+ free keys from separate Gmail accounts)
    gemini_keys = _parse_secret_list(secrets.get("GEMINI_API_KEYS"))
    if not gemini_keys:
        gemini_keys = _parse_secret_list(secrets.get("GEMINI_API_KEY"))
    gemini_keys = _register_keys(gemini_keys)
    if gemini_keys:
        new_configs["gemini"] = {
            "provider_id": "gemini",
            "display_name": "Gemini",
            "kind": "gemini",
            "tier": PROVIDER_BASE_TIERS["gemini"],
            "base_url": "",
            "api_keys": gemini_keys,
            "curated_models": [],
            "max_tokens": DEFAULT_MAX_OUTPUT_TOKENS["gemini"],
            "batch_words": PROVIDER_BATCH_LIMITS["gemini"][0],
            "batch_blocks": PROVIDER_BATCH_LIMITS["gemini"][1],
            "free_only": False,
        }

    # 2. Groq (1+ free key)
    groq_keys = _parse_secret_list(secrets.get("GROQ_API_KEYS"))
    if not groq_keys:
        groq_keys = _parse_secret_list(secrets.get("GROQ_API_KEY"))
    groq_keys = _register_keys(groq_keys)
    if groq_keys:
        new_configs["groq"] = {
            "provider_id": "groq",
            "display_name": "Groq",
            "kind": "openai_compat",
            "tier": PROVIDER_BASE_TIERS["groq"],
            "base_url": "https://api.groq.com/openai/v1",
            "api_keys": groq_keys,
            "curated_models": [],
            "max_tokens": DEFAULT_MAX_OUTPUT_TOKENS["groq"],
            "batch_words": PROVIDER_BATCH_LIMITS["groq"][0],
            "batch_blocks": PROVIDER_BATCH_LIMITS["groq"][1],
            "free_only": False,
        }

    # 3. Cloudflare Workers AI (Tier 3 overflow — protects 10,000 daily Neurons)
    cf_account = str(secrets.get("CLOUDFLARE_ACCOUNT_ID", "") or "").strip()
    cf_tokens = _parse_secret_list(secrets.get("CLOUDFLARE_API_TOKENS"))
    if not cf_tokens:
        cf_tokens = _parse_secret_list(secrets.get("CLOUDFLARE_API_TOKEN"))
    cf_tokens = _register_keys(cf_tokens)
    if cf_account and cf_tokens:
        cf_override_models = _parse_secret_list(secrets.get("CLOUDFLARE_MODELS"))
        new_configs["cloudflare"] = {
            "provider_id": "cloudflare",
            "display_name": "Cloudflare",
            "kind": "cloudflare",
            "tier": PROVIDER_BASE_TIERS["cloudflare"],
            "base_url": f"https://api.cloudflare.com/client/v4/accounts/{cf_account}/ai/v1",
            "account_id": cf_account,
            "api_keys": cf_tokens,
            "curated_models": cf_override_models or list(CLOUDFLARE_CURATED_MODELS),
            "max_tokens": DEFAULT_MAX_OUTPUT_TOKENS["cloudflare"],
            "batch_words": PROVIDER_BATCH_LIMITS["cloudflare"][0],
            "batch_blocks": PROVIDER_BATCH_LIMITS["cloudflare"][1],
            "free_only": False,
        }

    # 4. Optional no-card Cohere
    cohere_keys = _parse_secret_list(secrets.get("COHERE_API_KEYS")) or _parse_secret_list(
        secrets.get("COHERE_API_KEY")
    )
    cohere_keys = _register_keys(cohere_keys)
    if cohere_keys:
        new_configs["cohere"] = {
            "provider_id": "cohere",
            "display_name": "Cohere",
            "kind": "openai_compat",
            "tier": PROVIDER_BASE_TIERS["cohere"],
            "base_url": COHERE_BASE_URL,
            "api_keys": cohere_keys,
            "curated_models": [],
            "max_tokens": DEFAULT_MAX_OUTPUT_TOKENS["cohere"],
            "batch_words": PROVIDER_BATCH_LIMITS["cohere"][0],
            "batch_blocks": PROVIDER_BATCH_LIMITS["cohere"][1],
            "free_only": False,
        }

    # 5. Optional no-card Mistral
    mistral_keys = _parse_secret_list(secrets.get("MISTRAL_API_KEYS")) or _parse_secret_list(
        secrets.get("MISTRAL_API_KEY")
    )
    mistral_keys = _register_keys(mistral_keys)
    if mistral_keys:
        new_configs["mistral"] = {
            "provider_id": "mistral",
            "display_name": "Mistral",
            "kind": "openai_compat",
            "tier": PROVIDER_BASE_TIERS["mistral"],
            "base_url": MISTRAL_BASE_URL,
            "api_keys": mistral_keys,
            "curated_models": [],
            "max_tokens": DEFAULT_MAX_OUTPUT_TOKENS["mistral"],
            "batch_words": PROVIDER_BATCH_LIMITS["mistral"][0],
            "batch_blocks": PROVIDER_BATCH_LIMITS["mistral"][1],
            "free_only": False,
        }

    # 6. Optional no-card OpenRouter (:free models ONLY)
    openrouter_keys = _parse_secret_list(secrets.get("OPENROUTER_API_KEYS")) or _parse_secret_list(
        secrets.get("OPENROUTER_API_KEY")
    )
    openrouter_keys = _register_keys(openrouter_keys)
    if openrouter_keys:
        new_configs["openrouter"] = {
            "provider_id": "openrouter",
            "display_name": "OpenRouter",
            "kind": "openai_compat",
            "tier": PROVIDER_BASE_TIERS["openrouter"],
            "base_url": OPENROUTER_BASE_URL,
            "api_keys": openrouter_keys,
            "curated_models": [],
            "max_tokens": DEFAULT_MAX_OUTPUT_TOKENS["openrouter"],
            "batch_words": PROVIDER_BATCH_LIMITS["openrouter"][0],
            "batch_blocks": PROVIDER_BATCH_LIMITS["openrouter"][1],
            "free_only": True,
        }

    # 7. Optional CUSTOM_OPENAI_PROVIDERS JSON array
    raw_custom = secrets.get("CUSTOM_OPENAI_PROVIDERS")
    custom_entries = []
    if isinstance(raw_custom, str) and raw_custom.strip():
        try:
            parsed_custom = json.loads(raw_custom)
            if isinstance(parsed_custom, list):
                custom_entries = parsed_custom
            elif isinstance(parsed_custom, dict):
                custom_entries = [parsed_custom]
        except Exception:
            custom_entries = []
    elif isinstance(raw_custom, list):
        custom_entries = raw_custom

    for idx, entry in enumerate(custom_entries):
        if not isinstance(entry, dict):
            continue
        raw_id = re.sub(r"[^a-z0-9_]", "_", str(entry.get("id") or f"custom_{idx + 1}").strip().lower())
        if not raw_id or raw_id in ("gemini", "groq", "cloudflare", "cohere", "mistral", "openrouter"):
            continue
        base_url = str(entry.get("base_url") or "").strip().rstrip("/")
        c_keys = _parse_secret_list(entry.get("api_keys") or entry.get("api_key"))
        c_keys = _register_keys(c_keys)
        if not base_url or not c_keys:
            continue
        c_models = _parse_secret_list(entry.get("models"))
        new_configs[raw_id] = {
            "provider_id": raw_id,
            "display_name": str(entry.get("name") or raw_id.title()).strip(),
            "kind": "openai_compat",
            "tier": int(entry.get("tier") or 2),
            "base_url": base_url,
            "api_keys": c_keys,
            "curated_models": c_models,
            "max_tokens": int(entry.get("max_tokens") or 4096),
            "batch_words": int(entry.get("batch_words") or 800),
            "batch_blocks": int(entry.get("batch_blocks") or 35),
            "free_only": bool(entry.get("free_only", False)),
        }

    # Optional Gemini secret overrides
    bulk_override = _normalize_model_name(str(secrets.get("ACTIVE_MODEL", "") or ""))
    admin_override = _normalize_model_name(str(secrets.get("ADMIN_ACTIVE_MODEL", "") or ""))

    redaction_pool = sorted(set(redaction_pool), key=len, reverse=True)
    with _CONFIG_LOCK:
        _PROVIDERS_CONFIG = new_configs
        _SECRET_VALUES_FOR_REDACTION = redaction_pool
        _ADMIN_SECRET_OVERRIDES = {"bulk": bulk_override, "admin": admin_override}
        for pid in new_configs:
            _ENABLED_PROVIDERS.setdefault(pid, True)
        _REGISTRY_INITIALIZED = True

    return bool(new_configs)


def _ensure_snapshot():
    with _CONFIG_LOCK:
        initialized = _REGISTRY_INITIALIZED
    if not initialized:
        refresh_provider_registry_from_secrets(only_if_empty=True)


def get_gemini_api_keys() -> list[str]:
    _ensure_snapshot()
    with _CONFIG_LOCK:
        cfg = _PROVIDERS_CONFIG.get("gemini")
        return list(cfg["api_keys"]) if cfg else []


def get_configured_provider_ids() -> list[str]:
    _ensure_snapshot()
    with _CONFIG_LOCK:
        return list(_PROVIDERS_CONFIG.keys())


def get_configured_providers() -> list[dict[str, Any]]:
    """Returns provider metadata snapshots WITHOUT raw API keys."""
    _ensure_snapshot()
    with _CONFIG_LOCK:
        out = []
        for pid, cfg in _PROVIDERS_CONFIG.items():
            out.append({
                "provider_id": pid,
                "display_name": cfg["display_name"],
                "kind": cfg["kind"],
                "tier": cfg["tier"],
                "keys_count": len(cfg["api_keys"]),
                "enabled": _ENABLED_PROVIDERS.get(pid, True),
                "batch_words": cfg["batch_words"],
                "batch_blocks": cfg["batch_blocks"],
            })
        return out


def get_provider_keys_count(provider_id: str) -> int:
    _ensure_snapshot()
    with _CONFIG_LOCK:
        cfg = _PROVIDERS_CONFIG.get(provider_id)
        return len(cfg["api_keys"]) if cfg else 0


def get_total_active_key_count() -> int:
    _ensure_snapshot()
    with _CONFIG_LOCK:
        total = 0
        for pid, cfg in _PROVIDERS_CONFIG.items():
            if not _ENABLED_PROVIDERS.get(pid, True):
                continue
            total += len(cfg["api_keys"])
        return total


def has_any_active_ai_provider() -> bool:
    """True when at least one enabled provider has at least one non-invalidated key."""
    _ensure_snapshot()
    with _CONFIG_LOCK:
        active_configs = [
            (pid, list(cfg["api_keys"]))
            for pid, cfg in _PROVIDERS_CONFIG.items()
            if _ENABLED_PROVIDERS.get(pid, True) and cfg["api_keys"]
        ]
    if not active_configs:
        return False
    with _BUCKET_LOCK:
        for pid, keys in active_configs:
            if pid == "gemini" and not GENAI_AVAILABLE:
                continue
            for k in keys:
                if (pid, _key_fingerprint(k)) not in _AUTH_INVALID_KEYS:
                    return True
    return False


# ==========================================
# 6. RUNTIME ROUTING CONTROLS
# ==========================================
def get_routing_strategy() -> str:
    with _CONFIG_LOCK:
        return _ROUTING_STRATEGY


def set_routing_strategy(strategy: str) -> str:
    global _ROUTING_STRATEGY
    norm = str(strategy or "two_brain").strip().lower()
    if norm not in VALID_ROUTING_STRATEGIES:
        norm = "two_brain"
    with _CONFIG_LOCK:
        _ROUTING_STRATEGY = norm
    return norm


def get_provider_enabled_map() -> dict[str, bool]:
    _ensure_snapshot()
    with _CONFIG_LOCK:
        return {pid: _ENABLED_PROVIDERS.get(pid, True) for pid in _PROVIDERS_CONFIG}


def set_provider_enabled(provider_id: str, enabled: bool):
    with _CONFIG_LOCK:
        if provider_id in _PROVIDERS_CONFIG:
            _ENABLED_PROVIDERS[provider_id] = bool(enabled)


def _get_provider_order(task_role: str = "pass1", pinned_provider: str | None = None) -> list[str]:
    _ensure_snapshot()
    with _CONFIG_LOCK:
        configured = [pid for pid, cfg in _PROVIDERS_CONFIG.items() if cfg["api_keys"]]
        enabled_map = dict(_ENABLED_PROVIDERS)
        strategy = _ROUTING_STRATEGY

    if pinned_provider and str(pinned_provider).strip().lower() not in ("", "auto"):
        p_id = str(pinned_provider).strip().lower()
        return [p_id] if (p_id in configured and enabled_map.get(p_id, True)) else []

    active = [pid for pid in configured if enabled_map.get(pid, True)]
    if not active:
        return []

    optional_pids = [pid for pid in active if pid not in ("gemini", "groq", "cloudflare")]
    role = str(task_role or "pass1").strip().lower()

    if strategy == "gemini_first":
        preferred = ["gemini", "groq"] + optional_pids + ["cloudflare"]
    elif strategy == "groq_first":
        preferred = ["groq", "gemini"] + optional_pids + ["cloudflare"]
    else:
        # Default: Two-Brain Adversarial Studio (Cloudflare stays Tier-3 overflow to protect 10K daily Neurons)
        if role in ("pass1", "brief"):
            preferred = ["groq", "gemini"] + optional_pids + ["cloudflare"]
        elif role in ("pass2", "reviewer", "admin"):
            preferred = ["gemini", "cloudflare", "groq"] + optional_pids
        elif role == "repair":
            preferred = ["gemini", "groq"] + optional_pids + ["cloudflare"]
        else:
            preferred = ["gemini", "groq"] + optional_pids + ["cloudflare"]

    ordered = [pid for pid in preferred if pid in active]
    for pid in active:
        if pid not in ordered:
            ordered.append(pid)
    return ordered


def get_provider_batch_limits(task_role: str = "pass1", pinned_provider: str | None = None) -> tuple[int, int]:
    """
    Returns (max_words, max_blocks) matching the primary healthy provider for this role.
    - Groq-led batches stay <= 750 words / 35 blocks (fits 8K TPM cleanly).
    - Gemini/Cloudflare-led batches pack up to 1,500 words / 45 blocks.
    """
    ordered = _get_provider_order(task_role=task_role, pinned_provider=pinned_provider)
    for pid in ordered:
        with _CONFIG_LOCK:
            cfg = _PROVIDERS_CONFIG.get(pid)
        if not cfg:
            continue
        if _provider_has_healthy_bucket_quick(pid, cfg["api_keys"]):
            return int(cfg["batch_words"]), int(cfg["batch_blocks"])
    return PROVIDER_BATCH_LIMITS["groq"]


def get_recommended_worker_count(max_cap: int = 4) -> int:
    """Calculates safe parallel article worker count based on healthy provider keys/buckets."""
    _ensure_snapshot()
    total_slots = 0
    with _CONFIG_LOCK:
        active_cfgs = [
            cfg for pid, cfg in _PROVIDERS_CONFIG.items()
            if _ENABLED_PROVIDERS.get(pid, True) and cfg["api_keys"]
        ]
    for cfg in active_cfgs:
        pid = cfg["provider_id"]
        if pid == "gemini":
            total_slots += len(cfg["api_keys"])
        elif pid == "groq":
            # Groq allows concurrent calls across DIFFERENT models on the same key
            total_slots += max(1, min(len(cfg["api_keys"]) * 2, 3))
        elif pid == "cloudflare":
            total_slots += 1
        else:
            total_slots += len(cfg["api_keys"])
    return max(1, min(total_slots, max_cap))


# ==========================================
# 7. LIVE MODEL DISCOVERY & ARABIC QUALITY SCORING
# ==========================================
def _parse_gemini_version(name: str) -> tuple[int, int]:
    match = _GEMINI_VERSION_RE.search((name or "").lower())
    if not match:
        return (0, 0)
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    return (major, minor)


def _is_gemini_eligible(name: str, is_admin: bool = False) -> bool:
    low = (name or "").lower().strip()
    if not low.startswith("gemini-"):
        return False
    if any(tag in low for tag in GEMINI_EXCLUDED_TAGS):
        return False
    if _GEMINI_LEGACY_VERSION_RE.search(low):
        return False
    major, minor = _parse_gemini_version(low)
    if major > 0 and (major, minor) < (2, 5):
        return False
    if "neon" in low or "carbon" in low or "ultra" in low:
        return False
    if is_admin:
        return ("pro" in low) or ("flash" in low) or ("hydrogen" in low)
    if "pro" in low:
        return False
    return ("flash" in low) or ("hydrogen" in low)


def _rank_gemini_models(models: list[str], is_admin: bool = False) -> list[str]:
    unique = list(dict.fromkeys(models))

    def _sort_key(name: str):
        low = name.lower()
        major, minor = _parse_gemini_version(low)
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

    return sorted(unique, key=_sort_key, reverse=True)


def _extract_param_size_b(model_id: str) -> float | None:
    low = (model_id or "").lower()
    matches = _PARAM_SIZE_RE.findall(low)
    if not matches:
        return None
    try:
        vals = [float(m) for m in matches]
        return max(vals) if vals else None
    except ValueError:
        return None


def _is_groq_eligible(model_id: str) -> bool:
    low = (model_id or "").lower().strip()
    if not low:
        return False
    if any(tag in low for tag in GROQ_EXCLUDED_TAGS):
        return False
    # Exclude pure compound agent routers or tiny <14B models
    if low.startswith("groq/compound"):
        return False
    size_b = _extract_param_size_b(low)
    if size_b is not None and size_b < 14.0:
        return False
    # Known tiny families without explicit "b" suffix
    if any(tok in low for tok in ("gemma-7b", "gemma2-9b", "allam", "llama3-8b")):
        return False
    return True


def _rank_groq_models(models: list[str]) -> list[str]:
    unique = list(dict.fromkeys(models))

    def _sort_key(name: str):
        low = name.lower()
        is_preview = 1 if "preview" in low else 0
        if "gpt-oss-120b" in low:
            tier = 6
        elif "qwen" in low and "32b" in low:
            tier = 6
        elif "qwen" in low:
            tier = 5
        elif "llama-3.3-70b" in low:
            tier = 5
        elif "llama-4-maverick" in low:
            tier = 4
        elif "llama-4-scout" in low:
            tier = 4
        elif "gpt-oss-20b" in low:
            tier = 3
        elif "kimi-k2" in low:
            tier = 3
        elif "70b" in low:
            tier = 3
        else:
            size_b = _extract_param_size_b(low) or 0.0
            tier = 2 if size_b >= 20.0 else 1
        return (tier, -is_preview, low)

    return sorted(unique, key=_sort_key, reverse=True)


def _is_openai_compat_eligible(model_id: str, free_only: bool = False) -> bool:
    low = (model_id or "").lower().strip()
    if not low:
        return False
    if free_only and not low.endswith(":free"):
        return False
    if any(tag in low for tag in OPENAI_EXCLUDED_TAGS):
        return False
    size_b = _extract_param_size_b(low)
    if size_b is not None and size_b < 14.0:
        return False
    return True


def _rank_openai_compat_models(models: list[str]) -> list[str]:
    unique = list(dict.fromkeys(models))

    def _sort_key(name: str):
        low = name.lower()
        if "command-a" in low or "mistral-large" in low:
            tier = 6
        elif "llama-3.3-70b" in low or "qwen" in low:
            tier = 5
        elif "mistral-small-3" in low or "command-r-plus" in low or "gemma-4" in low or "gemma-3-27b" in low:
            tier = 4
        elif "mistral-small" in low or "command-r" in low or "70b" in low:
            tier = 3
        else:
            size_b = _extract_param_size_b(low) or 0.0
            tier = 2 if size_b >= 20.0 else 1
        return (tier, low)

    return sorted(unique, key=_sort_key, reverse=True)


def _make_gemini_client(api_key: str):
    if not GENAI_AVAILABLE or genai is None:
        raise ProviderError("google-genai SDK is not installed.")
    try:
        return genai.Client(
            api_key=api_key,
            http_options=genai_types.HttpOptions(timeout=GEMINI_REQUEST_TIMEOUT_MS),
        )
    except Exception:
        return genai.Client(api_key=api_key)


def _fallback_models_for_provider(provider_id: str, is_admin: bool = False) -> list[str]:
    if provider_id == "gemini":
        return list(GEMINI_ADMIN_FALLBACK_MODELS if is_admin else GEMINI_FALLBACK_MODELS)
    if provider_id == "groq":
        return list(GROQ_FALLBACK_MODELS)
    if provider_id == "cloudflare":
        with _CONFIG_LOCK:
            cfg = _PROVIDERS_CONFIG.get("cloudflare")
            return list(cfg["curated_models"]) if cfg and cfg.get("curated_models") else list(CLOUDFLARE_CURATED_MODELS)
    if provider_id == "cohere":
        return list(COHERE_FALLBACK_MODELS)
    if provider_id == "mistral":
        return list(MISTRAL_FALLBACK_MODELS)
    if provider_id == "openrouter":
        return list(OPENROUTER_FALLBACK_MODELS)
    with _CONFIG_LOCK:
        cfg = _PROVIDERS_CONFIG.get(provider_id)
        return list(cfg["curated_models"]) if cfg and cfg.get("curated_models") else []


def _discover_models_for_key(
    provider_id: str,
    api_key: str,
    cfg: dict[str, Any],
    is_admin: bool = False,
    force_refresh: bool = False,
) -> list[str]:
    """
    Per-key live model discovery with timestamped cache.
    NEVER caches failed or empty discoveries.
    """
    k_fp = _key_fingerprint(api_key)
    cache_key = (provider_id, k_fp, bool(is_admin))

    # Curated Cloudflare / custom providers with fixed model list skip /models call
    if cfg["kind"] == "cloudflare":
        models = list(cfg.get("curated_models") or CLOUDFLARE_CURATED_MODELS)
        return models
    if cfg["kind"] == "openai_compat" and provider_id not in ("groq", "cohere", "mistral", "openrouter"):
        if cfg.get("curated_models"):
            return list(cfg["curated_models"])

    if not force_refresh:
        with _DISCOVERY_LOCK:
            cached = _DISCOVERY_CACHE.get(cache_key)
            if cached and cached.get("models") and (time.time() - cached["ts"]) < MODEL_DISCOVERY_TTL_SECONDS:
                ordered = list(cached["models"])
                if provider_id == "gemini":
                    with _CONFIG_LOCK:
                        ov = _ADMIN_SECRET_OVERRIDES.get("admin" if is_admin else "bulk", "")
                    if ov and ov in cached["discovered_set"]:
                        ordered = [ov] + [m for m in ordered if m != ov]
                return ordered

    discovered: list[str] = []
    if provider_id == "gemini":
        if GENAI_AVAILABLE and api_key:
            try:
                client = _make_gemini_client(api_key)
                found = []
                for m in client.models.list():
                    clean_name = _normalize_model_name(getattr(m, "name", "") or "")
                    supported = (
                        getattr(m, "supported_actions", None)
                        or getattr(m, "supported_generation_methods", None)
                        or []
                    )
                    if supported and not any("generateContent" in str(a) for a in supported):
                        continue
                    if clean_name and _is_gemini_eligible(clean_name, is_admin=is_admin):
                        found.append(clean_name)
                if found:
                    discovered = _rank_gemini_models(found, is_admin=is_admin)
            except Exception as exc:
                err_s = str(exc).lower()
                if any(kw in err_s for kw in _AUTH_INVALID_KEYWORDS) or "401" in err_s:
                    _mark_key_auth_invalid(provider_id, k_fp, sanitize_error_message(exc))
    else:
        base_url = str(cfg.get("base_url") or "").rstrip("/")
        if base_url and api_key:
            try:
                resp = requests.get(
                    f"{base_url}/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=(HTTP_TIMEOUT_CONNECT_S, 20),
                )
                if resp.status_code in (401, 403):
                    _mark_key_auth_invalid(provider_id, k_fp, f"HTTP {resp.status_code}: invalid API key")
                elif resp.status_code == 200:
                    payload = resp.json()
                    raw_items = payload.get("data") if isinstance(payload, dict) else []
                    ids = []
                    for item in raw_items or []:
                        if isinstance(item, dict):
                            mid = str(item.get("id") or "").strip()
                            if not mid:
                                continue
                            if provider_id == "groq":
                                if item.get("active") is False:
                                    continue
                                if _is_groq_eligible(mid):
                                    ids.append(mid)
                            else:
                                if _is_openai_compat_eligible(mid, free_only=bool(cfg.get("free_only", False))):
                                    ids.append(mid)
                    if ids:
                        discovered = (
                            _rank_groq_models(ids) if provider_id == "groq" else _rank_openai_compat_models(ids)
                        )
            except Exception:
                discovered = []

    if discovered:
        with _DISCOVERY_LOCK:
            _DISCOVERY_CACHE[cache_key] = {
                "models": list(discovered),
                "discovered_set": set(discovered),
                "ts": time.time(),
            }
        ordered = list(discovered)
        if provider_id == "gemini":
            with _CONFIG_LOCK:
                ov = _ADMIN_SECRET_OVERRIDES.get("admin" if is_admin else "bulk", "")
            if ov and ov in set(discovered):
                ordered = [ov] + [m for m in ordered if m != ov]
        return ordered

    # Failed/empty discovery is NEVER cached
    return _fallback_models_for_provider(provider_id, is_admin=is_admin)


def discover_provider_models(
    provider_id: str,
    is_admin: bool = False,
    force_refresh: bool = False,
) -> list[str]:
    """Discovers and merges healthy models across ALL configured keys of a provider."""
    _ensure_snapshot()
    with _CONFIG_LOCK:
        cfg = _PROVIDERS_CONFIG.get(provider_id)
    if not cfg:
        return []

    merged: list[str] = []
    for k in cfg["api_keys"]:
        k_fp = _key_fingerprint(k)
        with _BUCKET_LOCK:
            if (provider_id, k_fp) in _AUTH_INVALID_KEYS:
                continue
        found = _discover_models_for_key(provider_id, k, cfg, is_admin=is_admin, force_refresh=force_refresh)
        for m in found:
            if m not in merged:
                merged.append(m)

    if not merged:
        merged = _fallback_models_for_provider(provider_id, is_admin=is_admin)

    now = time.time()
    healthy = []
    with _BUCKET_LOCK:
        for m in merged:
            exp = _QUARANTINED_MODELS.get((provider_id, m))
            if exp is not None and now >= exp:
                del _QUARANTINED_MODELS[(provider_id, m)]
                exp = None
            if exp is None:
                healthy.append(m)
    return healthy if healthy else merged


def get_gemini_live_models(is_admin: bool = False, force_refresh: bool = False) -> list[str]:
    return discover_provider_models("gemini", is_admin=is_admin, force_refresh=force_refresh)


# ==========================================
# 8. PER-BUCKET STATE MACHINE & CONCURRENCY LOCK (MITIGATIONS #3, #8, #9)
# ==========================================
def _bucket_id(provider_id: str, key_fp: str, model_name: str) -> str:
    return f"{provider_id}:{key_fp}:{_normalize_model_name(model_name)}"


def _get_or_create_bucket_unlocked(provider_id: str, key_fp: str, model_name: str) -> dict[str, Any]:
    bid = _bucket_id(provider_id, key_fp, model_name)
    b = _BUCKETS.get(bid)
    if b is None:
        b = {
            "bucket_id": bid,
            "provider_id": provider_id,
            "key_fp": key_fp,
            "model_name": _normalize_model_name(model_name),
            "state": "READY",
            "cooldown_until": 0.0,
            "consecutive_429": 0,
            "consecutive_schema_fails": 0,
            "in_flight": False,
            "last_remaining_req": None,
            "last_remaining_tok": None,
            "last_reset_tok_s": None,
            "success_count": 0,
            "fail_count": 0,
            "rpm_429_count": 0,
            "rpd_exhausted_count": 0,
            "truncation_count": 0,
            "purity_reject_count": 0,
            "schema_fail_count": 0,
            "total_latency_s": 0.0,
            "last_error": "",
        }
        _BUCKETS[bid] = b
    return b


def _refresh_bucket_expiry_unlocked(b: dict[str, Any], now: float):
    if b["state"] in ("RPM_COOLDOWN", "RPD_EXHAUSTED", "MODEL_QUARANTINED"):
        if now >= b["cooldown_until"]:
            b["state"] = "READY"
            b["cooldown_until"] = 0.0


def _mark_key_auth_invalid(provider_id: str, key_fp: str, reason: str):
    with _BUCKET_LOCK:
        _AUTH_INVALID_KEYS[(provider_id, key_fp)] = reason
        for b in _BUCKETS.values():
            if b["provider_id"] == provider_id and b["key_fp"] == key_fp:
                b["state"] = "AUTH_INVALID"
                b["last_error"] = reason


def _quarantine_model(provider_id: str, model_name: str, ttl_s: int, reason: str):
    clean = _normalize_model_name(model_name)
    exp = time.time() + max(60, int(ttl_s))
    with _BUCKET_LOCK:
        _QUARANTINED_MODELS[(provider_id, clean)] = exp
        for b in _BUCKETS.values():
            if b["provider_id"] == provider_id and b["model_name"] == clean:
                b["state"] = "MODEL_QUARANTINED"
                b["cooldown_until"] = exp
                b["last_error"] = reason


def _maybe_force_refresh_discovery(provider_id: str, is_admin: bool):
    now = time.time()
    with _DISCOVERY_LOCK:
        last_ts = _LAST_FORCE_REFRESH_TS.get(provider_id, 0.0)
        if (now - last_ts) < DISCOVERY_RETRY_COOLDOWN_SECONDS:
            return
        _LAST_FORCE_REFRESH_TS[provider_id] = now
    discover_provider_models(provider_id, is_admin=is_admin, force_refresh=True)


def _provider_has_healthy_bucket_quick(provider_id: str, api_keys: list[str]) -> bool:
    if provider_id == "gemini" and not GENAI_AVAILABLE:
        return False
    now = time.time()
    with _BUCKET_LOCK:
        valid_fps = [
            _key_fingerprint(k) for k in api_keys if (provider_id, _key_fingerprint(k)) not in _AUTH_INVALID_KEYS
        ]
        if not valid_fps:
            return False
        known = [
            b for b in _BUCKETS.values()
            if b["provider_id"] == provider_id and b["key_fp"] in valid_fps
        ]
        if not known:
            return True
        for b in known:
            _refresh_bucket_expiry_unlocked(b, now)
            q_exp = _QUARANTINED_MODELS.get((provider_id, b["model_name"]))
            if q_exp is not None and now < q_exp:
                continue
            if b["state"] == "READY":
                return True
        # If there is at least one valid key whose discovered models aren't all tracked yet
        tracked_fps = {b["key_fp"] for b in known}
        if any(fp not in tracked_fps for fp in valid_fps):
            return True
    return False


def _record_bucket_success(provider_id: str, key_fp: str, model_name: str, latency_s: float):
    with _BUCKET_LOCK:
        b = _get_or_create_bucket_unlocked(provider_id, key_fp, model_name)
        b["success_count"] += 1
        b["total_latency_s"] += max(0.0, latency_s)
        b["consecutive_429"] = 0
        b["consecutive_schema_fails"] = 0
        b["last_error"] = ""


def _record_bucket_proactive_headers(
    provider_id: str,
    key_fp: str,
    model_name: str,
    headers: Any,
    est_needed_tokens: int,
):
    """Proactive header steering (especially Groq) before hitting HTTP 429."""
    if not headers:
        return
    h_low = {str(k).lower(): v for k, v in dict(headers).items()}

    def _safe_int(val) -> int | None:
        try:
            return int(float(str(val).strip()))
        except Exception:
            return None

    rem_req = _safe_int(h_low.get("x-ratelimit-remaining-requests"))
    rem_tok = _safe_int(h_low.get("x-ratelimit-remaining-tokens"))
    reset_req_s = _parse_duration_header(h_low.get("x-ratelimit-reset-requests"))
    reset_tok_s = _parse_duration_header(h_low.get("x-ratelimit-reset-tokens"))

    if rem_req is None and rem_tok is None:
        return

    now = time.time()
    with _BUCKET_LOCK:
        b = _get_or_create_bucket_unlocked(provider_id, key_fp, model_name)
        if rem_req is not None:
            b["last_remaining_req"] = rem_req
        if rem_tok is not None:
            b["last_remaining_tok"] = rem_tok
        if reset_tok_s is not None:
            b["last_reset_tok_s"] = reset_tok_s

        if rem_req is not None and rem_req <= 0:
            wait_s = reset_req_s if (reset_req_s and reset_req_s > 0) else RPM_COOLDOWN_SECONDS
            if wait_s > 600:
                b["state"] = "RPD_EXHAUSTED"
                b["cooldown_until"] = now + min(wait_s, 21600.0)
                b["rpd_exhausted_count"] += 1
            else:
                b["state"] = "RPM_COOLDOWN"
                b["cooldown_until"] = now + max(wait_s, 30.0)
            return

        if rem_req is not None and rem_req <= 1:
            wait_s = reset_req_s if (reset_req_s and reset_req_s > 0) else RPM_COOLDOWN_SECONDS
            b["state"] = "RPM_COOLDOWN"
            b["cooldown_until"] = now + max(15.0, min(wait_s, 180.0))
            return

        if rem_tok is not None and rem_tok < est_needed_tokens:
            wait_s = reset_tok_s if (reset_tok_s and reset_tok_s > 0) else RPM_COOLDOWN_SECONDS
            b["state"] = "RPM_COOLDOWN"
            b["cooldown_until"] = now + max(5.0, min(wait_s, 180.0))


def _record_bucket_rate_limit(
    provider_id: str,
    key_fp: str,
    model_name: str,
    err_text: str,
    headers: Any = None,
):
    low = (err_text or "").lower()
    h_low = {str(k).lower(): v for k, v in dict(headers or {}).items()}
    retry_after_s = _parse_duration_header(h_low.get("retry-after"))
    reset_tok_s = _parse_duration_header(h_low.get("x-ratelimit-reset-tokens"))
    reset_req_s = _parse_duration_header(h_low.get("x-ratelimit-reset-requests"))
    clean_err = sanitize_error_message(err_text)

    is_rpd = any(kw in low for kw in _RPD_KEYWORDS)
    if provider_id == "cloudflare" and any(kw in low for kw in _CF_NEURON_KEYWORDS):
        is_rpd = True

    now = time.time()
    with _BUCKET_LOCK:
        b = _get_or_create_bucket_unlocked(provider_id, key_fp, model_name)
        b["fail_count"] += 1
        b["last_error"] = clean_err
        b["consecutive_429"] += 1

        if is_rpd:
            b["state"] = "RPD_EXHAUSTED"
            b["rpd_exhausted_count"] += 1
            if provider_id == "cloudflare":
                wait_s = float(_seconds_until_next_utc_midnight())
            elif reset_req_s and reset_req_s > 600:
                wait_s = min(reset_req_s, 21600.0)
            else:
                wait_s = float(RPD_COOLDOWN_SECONDS)
            b["cooldown_until"] = now + wait_s
        elif b["consecutive_429"] >= 3:
            # 3-strike auto-escalation from RPM cooldown -> RPD exhausted
            b["state"] = "RPD_EXHAUSTED"
            b["rpd_exhausted_count"] += 1
            b["rpm_429_count"] += 1
            wait_s = float(_seconds_until_next_utc_midnight() if provider_id == "cloudflare" else ESCALATED_RPD_COOLDOWN_SECONDS)
            b["cooldown_until"] = now + wait_s
        else:
            b["state"] = "RPM_COOLDOWN"
            b["rpm_429_count"] += 1
            header_wait = retry_after_s or reset_tok_s or 0.0
            wait_s = max(float(RPM_COOLDOWN_SECONDS), min(header_wait, 300.0)) if header_wait > 0 else float(RPM_COOLDOWN_SECONDS)
            b["cooldown_until"] = now + wait_s


def _record_bucket_generic_fail(
    provider_id: str,
    key_fp: str,
    model_name: str,
    err_text: str,
    kind: str = "fail",
):
    clean_err = sanitize_error_message(err_text)
    now = time.time()
    quarantine_now = False
    with _BUCKET_LOCK:
        b = _get_or_create_bucket_unlocked(provider_id, key_fp, model_name)
        b["fail_count"] += 1
        b["last_error"] = clean_err
        if kind == "truncation":
            b["truncation_count"] += 1
        elif kind == "purity":
            b["purity_reject_count"] += 1
        elif kind == "schema":
            b["schema_fail_count"] += 1
            b["consecutive_schema_fails"] += 1
            if b["consecutive_schema_fails"] >= 3:
                b["state"] = "MODEL_QUARANTINED"
                b["cooldown_until"] = now + SCHEMA_QUARANTINE_TTL_SECONDS
                b["consecutive_schema_fails"] = 0
                quarantine_now = True
        elif kind == "transient":
            b["state"] = "RPM_COOLDOWN"
            b["cooldown_until"] = now + 45.0
    if quarantine_now:
        # Leave cooldown localized to the bucket or short-term model cooldown
        pass


def _release_in_flight(provider_id: str, key_fp: str, model_name: str):
    with _BUCKET_LOCK:
        bid = _bucket_id(provider_id, key_fp, model_name)
        b = _BUCKETS.get(bid)
        if b is not None:
            b["in_flight"] = False


def get_shortest_cooldown_seconds(provider_ids: list[str] | None = None) -> int:
    now = time.time()
    shortest = None
    with _BUCKET_LOCK:
        for b in _BUCKETS.values():
            if provider_ids is not None and b["provider_id"] not in provider_ids:
                continue
            if b["state"] in ("RPM_COOLDOWN", "RPD_EXHAUSTED"):
                rem = max(0, int(b["cooldown_until"] - now))
                if rem > 0 and (shortest is None or rem < shortest):
                    shortest = rem
    return int(shortest or 0)


def reset_provider_cooldowns(refresh_discovery: bool = False):
    """Clears transient RPM/RPD/model-quarantine cooldowns (re-enables auth checks if refreshed)."""
    with _BUCKET_LOCK:
        _QUARANTINED_MODELS.clear()
        if refresh_discovery:
            _AUTH_INVALID_KEYS.clear()
        for b in _BUCKETS.values():
            if b["state"] != "AUTH_INVALID" or refresh_discovery:
                b["state"] = "READY"
                b["cooldown_until"] = 0.0
                b["consecutive_429"] = 0
                b["consecutive_schema_fails"] = 0
                b["last_remaining_req"] = None
                b["last_remaining_tok"] = None
    if refresh_discovery:
        with _DISCOVERY_LOCK:
            _DISCOVERY_CACHE.clear()
            _LAST_FORCE_REFRESH_TS.clear()
        for pid in get_configured_provider_ids():
            discover_provider_models(pid, is_admin=False, force_refresh=True)
            if pid == "gemini":
                discover_provider_models(pid, is_admin=True, force_refresh=True)


# ==========================================
# 9. CANDIDATE BUCKET SELECTION (TWO-BRAIN + ROUND-ROBIN)
# ==========================================
def _rotated_keys(provider_id: str, keys: list[str]) -> list[str]:
    if len(keys) <= 1:
        return list(keys)
    with _CURSOR_LOCK:
        start = _KEY_CURSOR.get(provider_id, 0) % len(keys)
        _KEY_CURSOR[provider_id] = (start + 1) % len(keys)
    return keys[start:] + keys[:start]


def _build_candidate_list(
    provider_order: list[str],
    is_admin: bool,
    exclude_models: set[str],
    attempted_buckets: set[str],
) -> tuple[list[tuple[str, str, str, dict[str, Any]]], bool]:
    """
    Returns (available_candidates, has_busy_only_bucket).
    Each candidate is (provider_id, api_key, model_name, provider_cfg).
    Respects model-tier ranking while alternating keys round-robin per tier,
    and deprioritizes exclude_models (used for Two-Brain adversarial diversity).
    """
    primary_cands: list[tuple[str, str, str, dict[str, Any]]] = []
    deferred_cands: list[tuple[str, str, str, dict[str, Any]]] = []
    busy_exists = False
    now = time.time()

    for pid in provider_order:
        with _CONFIG_LOCK:
            cfg = _PROVIDERS_CONFIG.get(pid)
        if not cfg or not cfg["api_keys"]:
            continue
        if pid == "gemini" and not GENAI_AVAILABLE:
            continue

        keys_rot = _rotated_keys(pid, cfg["api_keys"])
        valid_keys = []
        with _BUCKET_LOCK:
            for k in keys_rot:
                if (pid, _key_fingerprint(k)) not in _AUTH_INVALID_KEYS:
                    valid_keys.append(k)
        if not valid_keys:
            continue

        # Discover models across valid keys (cached for 1h after first call)
        key_models_map: dict[str, list[str]] = {}
        ordered_union: list[str] = []
        for k in valid_keys:
            k_fp = _key_fingerprint(k)
            ms = _discover_models_for_key(pid, k, cfg, is_admin=is_admin, force_refresh=False)
            key_models_map[k_fp] = ms
            for m in ms:
                if m not in ordered_union:
                    ordered_union.append(m)

        # Rank model tier first, alternating keys across each model (spreads RPD evenly across Gemini keys)
        for model_name in ordered_union:
            for k in valid_keys:
                k_fp = _key_fingerprint(k)
                if model_name not in key_models_map.get(k_fp, []):
                    continue
                bid = _bucket_id(pid, k_fp, model_name)
                if bid in attempted_buckets:
                    continue
                with _BUCKET_LOCK:
                    q_exp = _QUARANTINED_MODELS.get((pid, _normalize_model_name(model_name)))
                    if q_exp is not None:
                        if now >= q_exp:
                            del _QUARANTINED_MODELS[(pid, _normalize_model_name(model_name))]
                        else:
                            continue
                    b = _get_or_create_bucket_unlocked(pid, k_fp, model_name)
                    _refresh_bucket_expiry_unlocked(b, now)
                    if b["state"] != "READY":
                        continue
                    if b["in_flight"]:
                        busy_exists = True
                        continue

                tag_key = f"{pid}:{_normalize_model_name(model_name)}"
                is_excluded = (
                    _normalize_model_name(model_name) in exclude_models
                    or tag_key in exclude_models
                    or format_model_tag(pid, model_name) in exclude_models
                )
                entry = (pid, k, _normalize_model_name(model_name), cfg)
                if is_excluded:
                    deferred_cands.append(entry)
                else:
                    primary_cands.append(entry)

    return primary_cands + deferred_cands, busy_exists


def _try_acquire_bucket(provider_id: str, key_fp: str, model_name: str) -> bool:
    now = time.time()
    with _BUCKET_LOCK:
        if (provider_id, key_fp) in _AUTH_INVALID_KEYS:
            return False
        q_exp = _QUARANTINED_MODELS.get((provider_id, _normalize_model_name(model_name)))
        if q_exp is not None and now < q_exp:
            return False
        b = _get_or_create_bucket_unlocked(provider_id, key_fp, model_name)
        _refresh_bucket_expiry_unlocked(b, now)
        if b["state"] != "READY" or b["in_flight"]:
            return False
        b["in_flight"] = True
        return True


# ==========================================
# 10. SCHEMA SPEC, JSON REPAIR & ARABIC PURITY GUARD (MITIGATIONS #5, #6)
# ==========================================
def _build_compact_schema_spec(schema_type: type[BaseModel]) -> str:
    """Produces a compact, cache-friendly JSON contract string for OpenAI-compatible models."""
    try:
        raw_schema = schema_type.model_json_schema()
    except Exception:
        return "Return a single valid JSON object matching the requested fields."

    defs = raw_schema.get("$defs") or raw_schema.get("definitions") or {}

    def _describe_prop(prop_schema: dict[str, Any]) -> Any:
        if "$ref" in prop_schema:
            ref_name = prop_schema["$ref"].split("/")[-1]
            ref_obj = defs.get(ref_name, {})
            return _describe_obj(ref_obj)
        p_type = prop_schema.get("type", "string")
        if p_type == "array":
            item_s = prop_schema.get("items") or {}
            return [_describe_prop(item_s)]
        if p_type == "object":
            return _describe_obj(prop_schema)
        if p_type == "integer":
            return "integer"
        if p_type == "boolean":
            return "boolean"
        if p_type == "number":
            return "number"
        desc = str(prop_schema.get("description") or "").strip()
        if desc and len(desc) <= 90:
            return f"string ({desc})"
        return "string"

    def _describe_obj(obj_schema: dict[str, Any]) -> dict[str, Any]:
        props = obj_schema.get("properties") or {}
        out = {}
        for k, v in props.items():
            out[k] = _describe_prop(v if isinstance(v, dict) else {})
        return out

    compact = _describe_obj(raw_schema)
    return (
        "OUTPUT FORMAT (STRICT JSON ONLY — NO markdown fences, NO prose, NO <think> tags):\n"
        + json.dumps(compact, ensure_ascii=False)
    )


def _coerce_id_fields(obj: Any) -> Any:
    """Coerces stringified integer IDs ('1' -> 1) recursively for 'id' and 'row_id'."""
    if isinstance(obj, dict):
        new_d = {}
        for k, v in obj.items():
            if k in ("id", "row_id") and isinstance(v, str):
                s = v.strip()
                if re.fullmatch(r"-?\d+", s):
                    new_d[k] = int(s)
                else:
                    new_d[k] = v
            else:
                new_d[k] = _coerce_id_fields(v)
        return new_d
    if isinstance(obj, list):
        return [_coerce_id_fields(x) for x in obj]
    return obj


def _parse_and_validate_json(raw_text: str, schema_type: type[BaseModel]) -> dict[str, Any]:
    if not raw_text or not str(raw_text).strip():
        raise SchemaValidationError("Model returned empty response text.")

    cleaned = _THINK_BLOCK_RE.sub("", str(raw_text)).strip()
    cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()

    # Try direct parse first, then extract outermost {...} object
    parsed = None
    try:
        parsed = json.loads(cleaned)
    except Exception:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            raise SchemaValidationError("No JSON object found in model output.")
        candidate = match.group(0)
        try:
            parsed = json.loads(candidate)
        except Exception as exc:
            raise SchemaValidationError(f"Malformed JSON: {exc}") from exc

    if not isinstance(parsed, dict):
        raise SchemaValidationError("Model returned non-object JSON payload.")

    coerced = _coerce_id_fields(parsed)
    try:
        validated = schema_type.model_validate(coerced)
        return validated.model_dump()
    except Exception as exc:
        raise SchemaValidationError(f"Schema validation failed: {exc}") from exc


def check_arabic_purity(
    text: str,
    source_text: str = "",
    check_english_leakage: bool = True,
) -> list[str]:
    """
    Returns purity defect tags found in an Arabic output string:
    - CJK / Cyrillic / Hangul characters
    - Leftover <think> tags
    - Raw Markdown ** bold markers
    - Untranslated English clauses (3+ consecutive Latin words outside URLs/emails)
    """
    s = str(text or "")
    if not s.strip():
        return []
    issues = []
    if _FOREIGN_SCRIPT_RE.search(s):
        issues.append("foreign_script_leakage")
    if _THINK_TAG_LEFTOVER_RE.search(s):
        issues.append("think_tag_leakage")
    if "**" in s:
        issues.append("raw_markdown_bold")
    if check_english_leakage:
        cleaned = _URL_EMAIL_RE.sub(" ", s)
        runs = _EN_CLAUSE_RE.findall(cleaned)
        if any(len(re.sub(r"\s+", "", r)) >= 12 for r in runs):
            # If caller provided source text, ignore only when source itself had < 4 English words
            if not source_text or len(_EN_WORD_RE.findall(source_text)) >= 4:
                issues.append("english_clause_leakage")
    return issues


def _inspect_payload_purity(
    data: dict[str, Any],
    arabic_fields: tuple[str, ...] | None = None,
    latin_allowed_fields: set[str] | None = None,
) -> list[str]:
    allowed_latin = latin_allowed_fields if latin_allowed_fields is not None else _DEFAULT_LATIN_ALLOWED_FIELDS
    found: list[str] = []

    def _walk(node: Any, field_name: str):
        if isinstance(node, dict):
            for k, v in node.items():
                _walk(v, str(k))
        elif isinstance(node, list):
            for item in node:
                _walk(item, field_name)
        elif isinstance(node, str):
            check_this_for_english = (
                (arabic_fields is not None and field_name in arabic_fields)
                or (arabic_fields is None and field_name not in allowed_latin)
            )
            # Only run strict foreign-script / <think> on metadata fields; full purity on Arabic fields
            if check_this_for_english:
                found.extend(check_arabic_purity(node, check_english_leakage=True))
            else:
                if _FOREIGN_SCRIPT_RE.search(node):
                    found.append("foreign_script_leakage")
                if _THINK_TAG_LEFTOVER_RE.search(node):
                    found.append("think_tag_leakage")

    _walk(data, "")
    return list(dict.fromkeys(found))


# ==========================================
# 11. LOW-LEVEL PROVIDER INVOCATIONS
# ==========================================
def _invoke_gemini_raw(
    api_key: str,
    model_name: str,
    system_instruction: str,
    cacheable_prefix: str,
    user_prompt: str,
    schema_type: type[BaseModel],
    temperature: float,
    max_output_tokens: int,
) -> tuple[str, Any]:
    client = _make_gemini_client(api_key)
    sys_parts = [p.strip() for p in (system_instruction, cacheable_prefix) if p and p.strip()]
    full_sys = "\n\n".join(sys_parts) if sys_parts else None

    cfg_kwargs: dict[str, Any] = {
        "response_mime_type": "application/json",
        "response_schema": schema_type,
        "safety_settings": _GEMINI_SAFETY_SETTINGS,
        "temperature": temperature,
        "max_output_tokens": max_output_tokens,
    }
    if full_sys:
        cfg_kwargs["system_instruction"] = full_sys

    cfg = genai_types.GenerateContentConfig(**cfg_kwargs)
    response = client.models.generate_content(
        model=model_name,
        contents=user_prompt,
        config=cfg,
    )

    # Immediate truncation check before JSON parsing
    candidates = getattr(response, "candidates", None) or []
    for cand in candidates:
        f_reason = getattr(cand, "finish_reason", None)
        f_name = str(getattr(f_reason, "name", f_reason) or "").upper()
        if "MAX_TOKENS" in f_name or "LENGTH" in f_name:
            raise TruncatedOutputError(f"Gemini output truncated ({f_name}).", model_tag=format_model_tag("gemini", model_name))

    raw_text = ""
    try:
        raw_text = getattr(response, "text", None) or ""
    except Exception:
        raw_text = ""
    if not raw_text and candidates:
        parts = getattr(getattr(candidates[0], "content", None), "parts", None) or []
        raw_text = "".join(str(getattr(p, "text", "") or "") for p in parts)
    return raw_text, {}


def _extract_openai_error_text(resp: requests.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            if "error" in data:
                return json.dumps(data["error"], ensure_ascii=False)
            if "errors" in data:
                return json.dumps(data["errors"], ensure_ascii=False)
            return json.dumps(data, ensure_ascii=False)
    except Exception:
        pass
    return (resp.text or f"HTTP {resp.status_code}")[:600]


def _invoke_openai_compat_raw(
    cfg: dict[str, Any],
    api_key: str,
    model_name: str,
    system_instruction: str,
    cacheable_prefix: str,
    user_prompt: str,
    schema_type: type[BaseModel],
    temperature: float,
    max_tokens: int,
    use_json_mode: bool = True,
) -> tuple[str, dict[str, Any]]:
    base_url = str(cfg.get("base_url") or "").rstrip("/")
    url = f"{base_url}/chat/completions"

    # Prompt caching prefix stability: static instructions + schema + micro-glossary in system; variable chunk in user
    schema_spec = _build_compact_schema_spec(schema_type)
    sys_parts = [p.strip() for p in (system_instruction, schema_spec, cacheable_prefix) if p and p.strip()]
    system_content = "\n\n".join(sys_parts)

    body: dict[str, Any] = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system_content},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if use_json_mode:
        body["response_format"] = {"type": "json_object"}

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if cfg["provider_id"] == "openrouter":
        headers["HTTP-Referer"] = "https://streamlit.app"
        headers["X-Title"] = "Arabic Essay Service Hub"

    resp = requests.post(
        url,
        headers=headers,
        json=body,
        timeout=(HTTP_TIMEOUT_CONNECT_S, HTTP_TIMEOUT_READ_S),
    )

    if resp.status_code == 200:
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise SchemaValidationError(f"{cfg['display_name']} returned no choices.")
        choice0 = choices[0] or {}
        finish_reason = str(choice0.get("finish_reason") or "").lower()
        if finish_reason == "length":
            raise TruncatedOutputError(
                f"{cfg['display_name']} output truncated (finish_reason=length).",
                model_tag=format_model_tag(cfg["provider_id"], model_name),
            )
        msg_obj = choice0.get("message") or {}
        content = msg_obj.get("content", "")
        if isinstance(content, list):
            content = "".join(
                str(part.get("text", "") if isinstance(part, dict) else part) for part in content
            )
        return str(content or ""), dict(resp.headers or {})

    err_text = _extract_openai_error_text(resp)
    err_low = err_text.lower()

    # Handle HTTP 400 max_tokens too large once with 4096 fallback
    if resp.status_code == 400 and "max_tokens" in err_low and max_tokens > 4096:
        return _invoke_openai_compat_raw(
            cfg, api_key, model_name, system_instruction, cacheable_prefix,
            user_prompt, schema_type, temperature, 4096, use_json_mode=use_json_mode,
        )

    # Single automatic retry without response_format if provider rejects JSON mode
    if resp.status_code == 400 and use_json_mode and any(kw in err_low for kw in _JSON_MODE_UNSUPPORTED_KEYWORDS):
        # If Groq's json_validate_failed looks truncated rather than unsupported, surface TruncatedOutputError
        if "json_validate_failed" in err_low and any(kw in err_low for kw in _TRUNCATION_ERROR_KEYWORDS):
            raise TruncatedOutputError(
                f"{cfg['display_name']} truncated JSON validation.",
                model_tag=format_model_tag(cfg["provider_id"], model_name),
            )
        return _invoke_openai_compat_raw(
            cfg, api_key, model_name, system_instruction, cacheable_prefix,
            user_prompt, schema_type, temperature, max_tokens, use_json_mode=False,
        )

    err = RuntimeError(f"HTTP {resp.status_code}: {err_text}")
    setattr(err, "status_code", resp.status_code)
    setattr(err, "response_headers", dict(resp.headers or {}))
    setattr(err, "raw_error_text", err_text)
    raise err


# ==========================================
# 12. PUBLIC UNIFIED ROUTER ENTRY POINT
# ==========================================
def generate_structured_json(
    system_instruction: str,
    user_prompt: str,
    schema_type: type[BaseModel],
    cacheable_prefix: str = "",
    task_role: str = "pass1",
    temperature: float = 0.1,
    pinned_provider: str | None = None,
    exclude_models: set[str] | list[str] | None = None,
    max_hops: int = DEFAULT_MAX_HOPS,
    deadline_ts: float | None = None,
    check_purity: bool = True,
    arabic_fields: tuple[str, ...] | None = None,
    allow_truncation_raise: bool = True,
) -> dict[str, Any]:
    """
    Executes a structured JSON call across configured free-tier AI providers with:
    - Per-bucket concurrency lock (max 1 in-flight call per bucket)
    - Groq live header proactive steering & RPM/RPD state machine
    - Gemini/Cloudflare accurate RPM vs RPD / 401 / 404 classification
    - Prompt-caching prefix stability
    - Resilient JSON parsing & schema validation
    - Arabic purity guard

    Returns dict:
        data, provider_id, provider_label, model, model_tag, key_fp, latency_s, failover_notes
    """
    _ensure_snapshot()
    is_admin = (str(task_role or "").strip().lower() == "admin")
    excl_set = {_normalize_model_name(x) for x in (exclude_models or []) if x}
    excl_set.update(str(x).strip() for x in (exclude_models or []) if x)

    provider_order = _get_provider_order(task_role=task_role, pinned_provider=pinned_provider)
    if not provider_order:
        raise AllProvidersExhaustedError(
            "لا توجد مزوّدات ذكاء اصطناعي مفعّلة في Streamlit Secrets.",
            shortest_cooldown_s=0,
        )

    wall_deadline = deadline_ts if deadline_ts is not None else (time.time() + DEFAULT_CALL_WALL_CLOCK_SECONDS)
    attempted_buckets: set[str] = set()
    failover_notes: list[str] = []
    last_err = ""
    hops = 0
    busy_wait_deadline = min(wall_deadline, time.time() + 12.0)

    while hops < max_hops and time.time() < wall_deadline:
        candidates, busy_exists = _build_candidate_list(
            provider_order=provider_order,
            is_admin=is_admin,
            exclude_models=excl_set,
            attempted_buckets=attempted_buckets,
        )

        if not candidates:
            if busy_exists and time.time() < busy_wait_deadline:
                time.sleep(0.5)
                continue
            break

        acquired = None
        for cand in candidates:
            pid, api_key, model_name, cfg = cand
            k_fp = _key_fingerprint(api_key)
            if _try_acquire_bucket(pid, k_fp, model_name):
                acquired = (pid, api_key, k_fp, model_name, cfg)
                break

        if acquired is None:
            if time.time() < busy_wait_deadline:
                time.sleep(0.4)
                continue
            break

        pid, api_key, k_fp, model_name, cfg = acquired
        bid = _bucket_id(pid, k_fp, model_name)
        attempted_buckets.add(bid)
        hops += 1
        m_tag = format_model_tag(pid, model_name)
        max_toks = int(cfg.get("max_tokens") or 4096)

        # Conservative estimate for Groq TPM header steering
        est_prompt_toks = _estimate_tokens(system_instruction) + _estimate_tokens(cacheable_prefix) + _estimate_tokens(user_prompt)
        est_needed_toks = min(6500, max(1200, int(est_prompt_toks * 2.2) + 350))

        t0 = time.time()
        try:
            if cfg["kind"] == "gemini":
                raw_text, resp_headers = _invoke_gemini_raw(
                    api_key=api_key,
                    model_name=model_name,
                    system_instruction=system_instruction,
                    cacheable_prefix=cacheable_prefix,
                    user_prompt=user_prompt,
                    schema_type=schema_type,
                    temperature=temperature,
                    max_output_tokens=max_toks,
                )
            else:
                raw_text, resp_headers = _invoke_openai_compat_raw(
                    cfg=cfg,
                    api_key=api_key,
                    model_name=model_name,
                    system_instruction=system_instruction,
                    cacheable_prefix=cacheable_prefix,
                    user_prompt=user_prompt,
                    schema_type=schema_type,
                    temperature=temperature,
                    max_tokens=max_toks,
                    use_json_mode=True,
                )

            if resp_headers:
                _record_bucket_proactive_headers(pid, k_fp, model_name, resp_headers, est_needed_toks)

            validated_data = _parse_and_validate_json(raw_text, schema_type)

            if check_purity:
                purity_issues = _inspect_payload_purity(validated_data, arabic_fields=arabic_fields)
                if purity_issues:
                    raise PurityViolationError(f"Purity check failed ({', '.join(purity_issues)})")

            latency = time.time() - t0
            _record_bucket_success(pid, k_fp, model_name, latency)
            return {
                "data": validated_data,
                "provider_id": pid,
                "provider_label": cfg["display_name"],
                "model": model_name,
                "model_tag": m_tag,
                "key_fp": k_fp,
                "latency_s": round(latency, 2),
                "failover_notes": failover_notes,
            }

        except TruncatedOutputError as exc:
            last_err = sanitize_error_message(exc)
            _record_bucket_generic_fail(pid, k_fp, model_name, last_err, kind="truncation")
            if allow_truncation_raise:
                raise
            failover_notes.append(f"{m_tag}: output truncated")

        except PurityViolationError as exc:
            last_err = sanitize_error_message(exc)
            _record_bucket_generic_fail(pid, k_fp, model_name, last_err, kind="purity")
            failover_notes.append(f"{m_tag}: purity guard -> failover")

        except SchemaValidationError as exc:
            last_err = sanitize_error_message(exc)
            _record_bucket_generic_fail(pid, k_fp, model_name, last_err, kind="schema")
            failover_notes.append(f"{m_tag}: JSON validation failed -> failover")

        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            resp_headers = getattr(exc, "response_headers", None)
            raw_err = getattr(exc, "raw_error_text", None) or str(exc)
            err_low = raw_err.lower()
            clean_err = sanitize_error_message(raw_err)
            last_err = f"{m_tag}: {clean_err}"

            is_model_missing = (
                status_code == 404
                or any(kw in err_low for kw in _MODEL_UNAVAILABLE_KEYWORDS)
            )
            is_auth_err = (
                status_code == 401
                or (
                    status_code == 403
                    and not is_model_missing
                    and ("model" not in err_low or "api key" in err_low or "unauth" in err_low)
                )
                or (not is_model_missing and any(kw in err_low for kw in _AUTH_INVALID_KEYWORDS))
            )
            is_rate_or_quota = (
                status_code == 429
                or "429" in err_low
                or "resource_exhausted" in err_low
                or "rate limit" in err_low
                or "rate_limit" in err_low
                or "too many requests" in err_low
                or ("quota" in err_low and not is_model_missing)
                or (pid == "cloudflare" and any(kw in err_low for kw in _CF_NEURON_KEYWORDS))
            )
            is_transient = (
                status_code in (500, 502, 503, 504)
                or any(kw in err_low for kw in _RPM_OR_TRANSIENT_KEYWORDS)
            )

            if is_auth_err:
                _mark_key_auth_invalid(pid, k_fp, clean_err)
                failover_notes.append(f"{cfg['display_name']} key #{k_fp}: invalid key disabled")
            elif is_model_missing:
                _quarantine_model(pid, model_name, MODEL_QUARANTINE_TTL_SECONDS, clean_err)
                _maybe_force_refresh_discovery(pid, is_admin=is_admin)
                failover_notes.append(f"{m_tag}: quarantined (unavailable)")
            elif is_rate_or_quota:
                _record_bucket_rate_limit(pid, k_fp, model_name, raw_err, headers=resp_headers)
                failover_notes.append(f"{m_tag}: cooldown (429/quota) -> failover")
            elif is_transient:
                _record_bucket_generic_fail(pid, k_fp, model_name, clean_err, kind="transient")
                failover_notes.append(f"{m_tag}: temporary error -> failover")
            else:
                _record_bucket_generic_fail(pid, k_fp, model_name, clean_err, kind="fail")
                failover_notes.append(f"{m_tag}: failed -> failover")
        finally:
            _release_in_flight(pid, k_fp, model_name)

    shortest_cd = get_shortest_cooldown_seconds(provider_order)
    if shortest_cd > 0:
        mins, secs = divmod(shortest_cd, 60)
        wait_ar = f"{mins} دقيقة و{secs} ثانية" if mins > 0 else f"{secs} ثانية"
        msg = f"جميع مفاتيح ونماذج الذكاء الاصطناعي في فترة انتظار حالياً (أقرب عودة متوقعة بعد {wait_ar})."
    else:
        msg = "تعذّر العثور على نموذج ذكاء اصطناعي متاح حالياً."
    if last_err:
        msg = f"{msg} [{last_err}]"
    raise AllProvidersExhaustedError(msg, shortest_cooldown_s=shortest_cd, last_error=last_err)


# ==========================================
# 13. SESSION TELEMETRY (ZERO RAW KEY EXPOSURE)
# ==========================================
def get_provider_telemetry_snapshot() -> dict[str, Any]:
    """Builds a live, key-redacted status snapshot for Admin Ops & AI Lab."""
    _ensure_snapshot()
    now = time.time()

    with _CONFIG_LOCK:
        strategy = _ROUTING_STRATEGY
        configs_copy = {pid: dict(cfg) for pid, cfg in _PROVIDERS_CONFIG.items()}
        enabled_copy = dict(_ENABLED_PROVIDERS)

    # Always show core 3 slots + any configured optional providers
    display_order = ["gemini", "groq", "cloudflare"]
    for pid in configs_copy:
        if pid not in display_order:
            display_order.append(pid)

    providers_out: list[dict[str, Any]] = []
    buckets_out: list[dict[str, Any]] = []
    total_active_keys = 0

    with _BUCKET_LOCK:
        for pid in display_order:
            cfg = configs_copy.get(pid)
            display_name = cfg["display_name"] if cfg else PROVIDER_DISPLAY_NAMES.get(pid, pid.title())
            if not cfg or not cfg.get("api_keys"):
                providers_out.append({
                    "provider_id": pid,
                    "display_name": display_name,
                    "tier": PROVIDER_BASE_TIERS.get(pid, 2),
                    "configured": False,
                    "enabled": False,
                    "status_code": "NOT_CONFIGURED",
                    "status_badge": "⚪ Not Configured",
                    "keys_total": 0,
                    "keys_valid": 0,
                    "discovered_models": [],
                    "healthy_buckets": 0,
                    "total_buckets": 0,
                    "success": 0,
                    "failed": 0,
                    "rpm_429": 0,
                    "rpd_exhausted": 0,
                    "truncation_splits": 0,
                    "purity_rejects": 0,
                    "avg_latency_s": 0.0,
                    "active_cooldown_sec": 0,
                    "last_error": "",
                })
                continue

            is_enabled = enabled_copy.get(pid, True)
            fps = [_key_fingerprint(k) for k in cfg["api_keys"]]
            valid_fps = [fp for fp in fps if (pid, fp) not in _AUTH_INVALID_KEYS]
            if is_enabled:
                total_active_keys += len(valid_fps)

            # Gather cached discovered models without triggering network calls inside UI render
            disc_models: list[str] = []
            with _DISCOVERY_LOCK:
                for (c_pid, c_fp, _is_adm), c_val in _DISCOVERY_CACHE.items():
                    if c_pid == pid and c_fp in fps:
                        for m in c_val.get("models") or []:
                            if m not in disc_models:
                                disc_models.append(m)
            if not disc_models:
                disc_models = _fallback_models_for_provider(pid, is_admin=False)

            p_buckets = [b for b in _BUCKETS.values() if b["provider_id"] == pid]
            for b in p_buckets:
                _refresh_bucket_expiry_unlocked(b, now)

            succ = sum(b["success_count"] for b in p_buckets)
            fail = sum(b["fail_count"] for b in p_buckets)
            rpm_429 = sum(b["rpm_429_count"] for b in p_buckets)
            rpd_ex = sum(b["rpd_exhausted_count"] for b in p_buckets)
            trunc = sum(b["truncation_count"] for b in p_buckets)
            purity = sum(b["purity_reject_count"] for b in p_buckets)
            tot_lat = sum(b["total_latency_s"] for b in p_buckets)
            avg_lat = round(tot_lat / succ, 2) if succ > 0 else 0.0

            healthy_cnt = 0
            cooling_rems = []
            has_rpd = False
            has_rpm = False
            last_err = ""

            for b in p_buckets:
                rem_s = max(0, int(b["cooldown_until"] - now)) if b["state"] in ("RPM_COOLDOWN", "RPD_EXHAUSTED", "MODEL_QUARANTINED") else 0
                if b["state"] == "READY":
                    healthy_cnt += 1
                elif b["state"] == "RPM_COOLDOWN":
                    has_rpm = True
                    cooling_rems.append(rem_s)
                elif b["state"] == "RPD_EXHAUSTED":
                    has_rpd = True
                    cooling_rems.append(rem_s)
                if b["last_error"]:
                    last_err = b["last_error"]

                buckets_out.append({
                    "provider_id": pid,
                    "display_name": display_name,
                    "key_fp": b["key_fp"],
                    "model_name": b["model_name"],
                    "state": b["state"],
                    "in_flight": b["in_flight"],
                    "cooldown_sec": rem_s,
                    "success": b["success_count"],
                    "failed": b["fail_count"],
                    "rpm_429": b["rpm_429_count"],
                    "rpd_exhausted": b["rpd_exhausted_count"],
                    "remaining_req": b["last_remaining_req"],
                    "remaining_tok": b["last_remaining_tok"],
                    "last_error": b["last_error"],
                })

            total_expected_buckets = max(len(p_buckets), len(valid_fps) * max(len(disc_models), 1))
            untracked_healthy = max(0, len(valid_fps) * len(disc_models) - len(p_buckets)) if valid_fps else 0
            effective_healthy = healthy_cnt + untracked_healthy
            min_cd = min(cooling_rems) if cooling_rems else 0

            if not is_enabled:
                st_code, st_badge = "DISABLED", "⏸️ Disabled"
            elif not valid_fps:
                st_code, st_badge = "AUTH_INVALID", "🔑 Invalid Key"
                if not last_err:
                    for fp in fps:
                        if (pid, fp) in _AUTH_INVALID_KEYS:
                            last_err = _AUTH_INVALID_KEYS[(pid, fp)]
                            break
            elif effective_healthy > 0:
                st_code, st_badge = "READY", "🟢 Ready"
            elif has_rpm:
                st_code, st_badge = "RPM_COOLDOWN", "⏳ RPM Cooldown"
            elif has_rpd:
                st_code, st_badge = "RPD_EXHAUSTED", "🔴 RPD Exhausted"
            else:
                st_code, st_badge = "READY", "🟢 Ready"

            providers_out.append({
                "provider_id": pid,
                "display_name": display_name,
                "tier": cfg["tier"],
                "configured": True,
                "enabled": is_enabled,
                "status_code": st_code,
                "status_badge": st_badge,
                "keys_total": len(fps),
                "keys_valid": len(valid_fps),
                "discovered_models": disc_models,
                "healthy_buckets": effective_healthy,
                "total_buckets": total_expected_buckets,
                "success": succ,
                "failed": fail,
                "rpm_429": rpm_429,
                "rpd_exhausted": rpd_ex,
                "truncation_splits": trunc,
                "purity_rejects": purity,
                "avg_latency_s": avg_lat,
                "active_cooldown_sec": min_cd,
                "last_error": last_err,
            })

    return {
        "routing_strategy": strategy,
        "total_configured_providers": sum(1 for p in providers_out if p["configured"]),
        "total_active_keys": total_active_keys,
        "shortest_cooldown_s": get_shortest_cooldown_seconds(),
        "providers": providers_out,
        "buckets": buckets_out,
    }