from datetime import datetime, timezone
import hashlib
import json
import re
import threading
import time
from typing import Any, Optional, Type

from pydantic import BaseModel
import requests
from requests.adapters import HTTPAdapter

try:
    from google import genai
    from google.genai import types as genai_types
    GENAI_AVAILABLE = True
except ImportError:
    genai = None
    genai_types = None
    GENAI_AVAILABLE = False

try:
    import streamlit as st
    STREAMLIT_AVAILABLE = True
except ImportError:
    st = None
    STREAMLIT_AVAILABLE = False


# ==========================================
# 1. CUSTOM EXCEPTIONS
# ==========================================
class TruncatedOutputError(RuntimeError):
    """Raised immediately when a model stops due to max_tokens / length truncation."""

    def __init__(self, message: str, model_label: str = "", raw_preview: str = ""):
        super().__init__(message)
        self.model_label = model_label
        self.raw_preview = raw_preview


class ArabicPurityError(ValueError):
    """Raised when Arabic output leaks CJK/Cyrillic, <think> tags, or untranslated English."""

    def __init__(self, message: str, reason: str = ""):
        super().__init__(message)
        self.reason = reason


class AllProvidersExhaustedError(RuntimeError):
    """Raised when every healthy bucket across all enabled providers is exhausted or cooling down."""

    def __init__(self, message: str, shortest_cooldown_sec: int = 0, errors: Optional[list[str]] = None):
        super().__init__(message)
        self.shortest_cooldown_sec = max(0, int(shortest_cooldown_sec or 0))
        self.errors = list(errors or [])


# ==========================================
# 2. PROVIDER CONSTANTS & MODEL POLICIES
# ==========================================
PROVIDER_GEMINI = "gemini"
PROVIDER_GROQ = "groq"
PROVIDER_CLOUDFLARE = "cloudflare"
PROVIDER_COHERE = "cohere"
PROVIDER_MISTRAL = "mistral"
PROVIDER_OPENROUTER = "openrouter"

BUILTIN_PROVIDER_ORDER = (
    PROVIDER_GEMINI,
    PROVIDER_GROQ,
    PROVIDER_CLOUDFLARE,
    PROVIDER_COHERE,
    PROVIDER_MISTRAL,
    PROVIDER_OPENROUTER,
)

PROVIDER_DISPLAY_NAMES = {
    PROVIDER_GEMINI: "Gemini",
    PROVIDER_GROQ: "Groq",
    PROVIDER_CLOUDFLARE: "Cloudflare",
    PROVIDER_COHERE: "Cohere",
    PROVIDER_MISTRAL: "Mistral",
    PROVIDER_OPENROUTER: "OpenRouter",
}

VALID_ROUTING_STRATEGIES = {
    "two_brain": "🧠 Two-Brain Adversarial (Groq Pass 1 ➔ Gemini Pass 2/Review — موصى به)",
    "gemini_first": "💎 Gemini-First Cascade (Gemini ➔ Groq ➔ Cloudflare)",
    "groq_first": "⚡ Groq-First Cascade (Groq ➔ Cloudflare ➔ Gemini)",
}

# Bucket states
STATE_READY = "READY"
STATE_RPM_COOLDOWN = "RPM_COOLDOWN"
STATE_RPD_EXHAUSTED = "RPD_EXHAUSTED"
STATE_AUTH_INVALID = "AUTH_INVALID"
STATE_MODEL_QUARANTINED = "MODEL_QUARANTINED"

# Timing & limits (provider-tuned timeouts fail over fast instead of hanging 40s on congested endpoints)
DEFAULT_PER_CALL_TIMEOUT_SECONDS = 28.0
PROVIDER_PER_CALL_TIMEOUT_SECONDS = {
    PROVIDER_GROQ: 18.0,
    PROVIDER_CLOUDFLARE: 26.0,
    PROVIDER_GEMINI: 28.0,
    PROVIDER_COHERE: 26.0,
    PROVIDER_MISTRAL: 26.0,
    PROVIDER_OPENROUTER: 28.0,
}
TEST_PER_CALL_TIMEOUT_SECONDS = 20.0
DISCOVERY_TIMEOUT_SECONDS = 15
DISCOVERY_TTL_SECONDS = 3600
MODEL_QUARANTINE_SECONDS = 2700  # 45 minutes
DEFAULT_RPM_COOLDOWN_SECONDS = 60
DEFAULT_SERVER_TRANSIENT_COOLDOWN_SECONDS = 25
DEFAULT_503_COOLDOWN_SECONDS = 120  # 2-minute model-wide bypass during server-side 503 spikes
DEFAULT_RPD_COOLDOWN_SECONDS = 18000  # 5 hours
MAX_CONSECUTIVE_429_BEFORE_RPD = 3
MAX_CONSECUTIVE_SCHEMA_FAILURES = 3
BUCKET_LOCK_POLL_MAX_SECONDS = 30.0
BUCKET_LOCK_POLL_STEP_SECONDS = 0.25

# Output caps per provider (Failure Mitigation #1)
PROVIDER_MAX_TOKENS = {
    PROVIDER_GEMINI: 8192,
    PROVIDER_GROQ: 8192,
    PROVIDER_CLOUDFLARE: 4096,
    PROVIDER_COHERE: 4096,
    PROVIDER_MISTRAL: 8192,
    PROVIDER_OPENROUTER: 8192,
}

# Gemini model filters & fallbacks
GEMINI_EXCLUDED_TAGS = (
    "omni", "image", "imagen", "tts", "live", "audio", "transcribe",
    "embed", "embedding", "lyria", "nano-banana", "veo", "preview",
    "exp", "thinking", "legacy", "robotics", "aqa", "vision", "gemma",
    "learnlm", "computer-use", "deep-research", "-001",
)
_GEMINI_LEGACY_VERSION_RE = re.compile(r"(?:^|[-_])(?:1\.0|1\.5|2\.0)(?:$|[-_])")
_GEMINI_VERSION_RE = re.compile(r"gemini-(\d+)(?:\.(\d+))?")
_DATED_VARIANT_RE = re.compile(r"(?:-\d{3,}$|-\d{2}-\d{4}$|-\d{4}-\d{2}-\d{2}$)")

GEMINI_FALLBACK_BULK = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
]
GEMINI_FALLBACK_ADMIN = [
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
]

# Base URLs constructed without full scheme literals to remain immune to Markdown auto-linkifying
_HTTPS_SCHEME = "https://"
GEMINI_REST_BASE_URL = _HTTPS_SCHEME + "generativelanguage.googleapis.com"
GROQ_BASE_URL = _HTTPS_SCHEME + "api.groq.com/openai/v1"
CLOUDFLARE_API_HOST = "api.cloudflare.com"
COHERE_BASE_URL = _HTTPS_SCHEME + "api.cohere.ai/compatibility/v1"
MISTRAL_BASE_URL = _HTTPS_SCHEME + "api.mistral.ai/v1"
OPENROUTER_BASE_URL = _HTTPS_SCHEME + "openrouter.ai/api/v1"
OPENROUTER_REFERER = _HTTPS_SCHEME + "streamlit.app"

# Groq model filters & fallbacks
GROQ_EXCLUDED_TAGS = (
    "whisper", "tts", "guard", "safeguard", "prompt-guard", "vision",
    "playai", "orpheus", "distil", "embed", "rerank", "audio", "speech",
    "compound", "allam", "8b-instant", "instant", "specdec", "tool-use",
)
_TINY_MODEL_SIZE_RE = re.compile(r"(?:^|[-_/])(?:0\.5|1|1\.5|2|3|4|7|8|9|11|12|13)b(?:$|[-_/])", re.IGNORECASE)

GROQ_FALLBACK_MODELS = [
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3-32b",
    "llama-3.3-70b-versatile",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "moonshotai/kimi-k2-instruct",
]

# Cloudflare Workers AI live discovery filters & curated fallbacks (deprecated qwen3-30b-a3b removed)
CLOUDFLARE_MAX_DISCOVERED_MODELS = 8
CLOUDFLARE_EXCLUDED_TAGS = (
    "embed", "bge", "whisper", "tts", "asr", "speech", "audio", "guard",
    "safeguard", "llama-guard", "rerank", "flux", "stable-diffusion",
    "lucid", "image", "coder", "sql", "math", "tinyllama", "phi-2",
    "openchat", "zephyr", "starling", "hermes-2-pro", "una-cybertron",
    "discolm", "falcon-", "llama-2", "llama-3-8b", "llama-3.1-8b",
    "llama-3.2-1b", "llama-3.2-3b", "gemma-2b", "gemma-7b", "mistral-7b",
    "qwen1.5", "qwen2.5-coder", "deepseek-r1-distill", "qwen3-30b-a3b",
    "phonellm", "clef", "clairic", "sea-lion", "seallm", "micro", "nano",
    "awq", "lora",
)
CLOUDFLARE_FALLBACK_MODELS = [
    "@cf/google/gemma-4-26b-a4b-it",
    "@cf/qwen/qwen3.8-27b",
    "@cf/zai-org/glm-4.7-flash",
    "@cf/mistralai/mistral-small-3.1-24b-instruct",
    "@cf/meta/llama-4-scout-17b-16e-instruct",
    "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    "@cf/nvidia/nemotron-3-120b-a12b",
]
CLOUDFLARE_CURATED_MODELS = list(CLOUDFLARE_FALLBACK_MODELS)

# Optional no-card providers (silently skipped unless configured in secrets)
COHERE_CURATED_MODELS = [
    "command-a-03-2025",
    "command-r-plus-08-2024",
    "command-r-08-2024",
]

MISTRAL_FALLBACK_MODELS = [
    "mistral-small-latest",
    "mistral-medium-latest",
    "mistral-large-latest",
]

OPENROUTER_FALLBACK_FREE_MODELS = [
    "qwen/qwen3-235b-a22b:free",
    "meta-llama/llama-3.3-70b-instruct:free",
    "mistralai/mistral-small-3.1-24b-instruct:free",
    "google/gemma-3-27b-it:free",
]

# Purity & JSON cleanup regexes (Failure Mitigations #5 & #6)
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_UNCLOSED_THINK_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)
_MD_BOLD_RE = re.compile(r"\*\*([^\*\n]+?)\*\*")
_FOREIGN_SCRIPT_RE = re.compile(r"[\u4E00-\u9FFF\u3040-\u30FF\uAC00-\uD7AF\u0400-\u04FF]")
_LATIN_CLAUSE_RE = re.compile(r"[A-Za-z]+(?:\s+[A-Za-z]+){4,}")
_URL_OR_EMAIL_RE = re.compile(r"https?://\S+|www\.\S+|\S+@\S+")
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)", re.IGNORECASE)
_RETRY_HINT_RE = re.compile(
    r"(?:retryDelay[\"']?\s*[:=]\s*[\"']?|retry\s+in\s+|try\s+again\s+in\s+)([0-9]+(?:\.[0-9]+)?\s*(?:ms|h|m|s)(?:\s*[0-9]+(?:\.[0-9]+)?\s*(?:ms|h|m|s))?)",
    re.IGNORECASE,
)
_MD_LINK_PREFIX_RE = re.compile(r"^\[([^\]]+)\]\(([^)]+)\)")

# Error classification signatures (Failure Mitigation #9)
# Strictly daily/zero-quota indicators so per-minute Gemini 429 bursts stay RPM_COOLDOWN (~60s)
_RPD_ERROR_KEYWORDS = (
    "perday",
    "generaterequestsperday",
    "requestsperday",
    "tokensperday",
    "daily",
    "limit: 0",
    "limit\":0",
    "10000 neurons",
    "daily free allocation",
    "free daily",
    "per_day",
)
_OVERLOADED_503_KEYWORDS = (
    "503",
    "unavailable",
    "high demand",
    "overloaded",
    "temporarily unavailable",
    "service unavailable",
)
_SERVER_TRANSIENT_KEYWORDS = (
    "500",
    "502",
    "504",
    "deadline_exceeded",
    "deadline expired",
    "timeout",
    "timed out",
    "bad gateway",
    "gateway timeout",
    "internal server error",
    "connection aborted",
    "connection reset",
    "remote disconnected",
)
_RPM_ERROR_KEYWORDS = (
    "429",
    "rate limit",
    "rate_limit",
    "too many requests",
    "resource_exhausted",
    "tokens per minute",
    "requests per minute",
)
_STRICT_AUTH_KEY_KEYWORDS = (
    "invalid api key",
    "api_key_invalid",
    "api key not valid",
    "invalid authentication",
    "invalid token",
    "unauthorized",
    "authentication failed",
)
_AUTH_ERROR_KEYWORDS = (
    "401",
    "403",
    "invalid api key",
    "api_key_invalid",
    "api key not valid",
    "authentication",
    "unauthorized",
    "permission_denied",
    "invalid authentication",
    "invalid token",
)
_MODEL_UNAVAILABLE_KEYWORDS = (
    "404",
    "410",
    "gone",
    "not found",
    "model_not_found",
    "model_decommissioned",
    "decommissioned",
    "deprecated",
    "retired",
    "no longer available",
    "does not exist",
    "is not found for api version",
    "not supported",
    "unsupported model",
    "paid plan",
    "workers paid",
    "upgrade your plan",
    "requires a paid",
    "model access",
    "not allowed to use",
    "not available in your",
)
_JSON_MODE_UNSUPPORTED_KEYWORDS = (
    "json_validate_failed",
    "response_format",
    "failed to generate json",
    "json mode is not supported",
    "unsupported parameter",
)

# Fields validated for Arabic purity (deliberately excludes reasoning/audit_notes/status)
_ARABIC_DELIVERABLE_FIELDS = {
    "arabic_translation",
    "polished_arabic",
    "suggested_arabic",
    "cells",
}


# ==========================================
# 3. THREAD-SAFE GLOBAL STATE, PER-THREAD HTTP POOL & SECRETS SNAPSHOT
# ==========================================
_HTTP_THREAD_LOCAL = threading.local()


def _get_http_session() -> requests.Session:
    """Returns a per-thread requests.Session to prevent CookieJar/connection races across workers."""
    sess = getattr(_HTTP_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        _HTTP_THREAD_LOCAL.session = sess
    return sess


_REGISTRY_LOCK = threading.Lock()
_SECRETS_SNAPSHOT: dict[str, Any] = {
    "initialized": False,
    "gemini_keys": [],
    "gemini_active_model": "",
    "gemini_admin_model": "",
    "groq_keys": [],
    "cloudflare_accounts": [],
    "cloudflare_active_model": "",
    "cohere_keys": [],
    "mistral_keys": [],
    "openrouter_keys": [],
    "custom_providers": {},
}

_DISCOVERY_LOCK = threading.Lock()
_DISCOVERY_CACHE: dict[str, dict[str, Any]] = {}

_STATE_LOCK = threading.Lock()
_BUCKET_STATES: dict[tuple[str, str, str], dict[str, Any]] = {}
_PROVIDER_TELEMETRY: dict[str, dict[str, Any]] = {}
_MODEL_TELEMETRY: dict[tuple[str, str], dict[str, Any]] = {}
_PROVIDER_CURSOR: dict[str, int] = {}

_RUNTIME_CONFIG_LOCK = threading.Lock()
_ROUTING_STRATEGY: str = "two_brain"
_DISABLED_PROVIDERS: set[str] = set()

_SCHEMA_HINT_LOCK = threading.Lock()
_SCHEMA_HINT_CACHE: dict[Type[BaseModel], str] = {}

_GEMINI_SAFETY_SETTINGS = []
if GENAI_AVAILABLE:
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


def _sanitize_url(url: str) -> str:
    """Strips accidental Markdown [url](url) wrappers or surrounding whitespace."""
    s = str(url or "").strip()
    m = _MD_LINK_PREFIX_RE.match(s)
    if m:
        s = m.group(2).strip() + s[m.end():]
    return s


def _sanitize_cf_account_id(raw_id: str) -> str:
    s = str(raw_id or "").strip().strip("/")
    m = re.search(r"accounts/([a-fA-F0-9]{16,64})", s)
    if m:
        return m.group(1)
    return s


def _parse_key_list(raw_val: Any) -> list[str]:
    if raw_val is None:
        return []
    if isinstance(raw_val, str):
        items = [x.strip() for x in raw_val.split(",") if x.strip()]
    elif isinstance(raw_val, (list, tuple)):
        items = [str(x).strip() for x in raw_val if str(x).strip()]
    else:
        s = str(raw_val).strip()
        items = [s] if s else []
    return list(dict.fromkeys(items))


def _fingerprint_key(secret_val: str) -> str:
    if not secret_val:
        return "none"
    return hashlib.sha256(secret_val.encode("utf-8")).hexdigest()[:10]


def _mask_secret(secret_val: str) -> str:
    s = str(secret_val or "").strip()
    if len(s) <= 10:
        return "***"
    return f"{s[:6]}…{s[-4:]}"


def _scrub_keys_from_text(text: str, raw_secrets: list[str]) -> str:
    cleaned = str(text or "")
    for rs in raw_secrets or []:
        if rs and rs in cleaned:
            cleaned = cleaned.replace(rs, _mask_secret(rs))
    return cleaned


def _normalize_gemini_model_name(name: str) -> str:
    return (name or "").replace("models/", "").strip()


def format_model_label(provider_id: str, model_name: str) -> str:
    """Returns clean display attribution like '[Groq] qwen/qwen3.8-27b'."""
    pid = str(provider_id or "").strip().lower()
    with _REGISTRY_LOCK:
        custom_meta = _SECRETS_SNAPSHOT["custom_providers"].get(pid)
    if custom_meta:
        disp = custom_meta.get("label") or pid.title()
    else:
        disp = PROVIDER_DISPLAY_NAMES.get(pid, pid.title() or "AI")
    clean_m = str(model_name or "").strip()
    if pid == PROVIDER_CLOUDFLARE and (clean_m.startswith("@cf/") or clean_m.startswith("@hf/")):
        parts = clean_m.split("/")
        if len(parts) >= 3:
            clean_m = parts[-1]
    elif pid == PROVIDER_GEMINI:
        clean_m = _normalize_gemini_model_name(clean_m)
    return f"[{disp}] {clean_m}" if clean_m else f"[{disp}]"


def _model_family_signature(provider_id: str, model_name: str) -> str:
    """Produces a normalized signature so Pass 2 avoids the exact model that generated Pass 1."""
    clean = str(model_name or "").strip().lower()
    if clean.startswith("@cf/") or clean.startswith("@hf/"):
        clean = clean.split("/")[-1]
    elif "/" in clean:
        clean = clean.split("/")[-1]
    return f"{str(provider_id or '').strip().lower()}:{clean}"


def refresh_provider_registry_from_secrets() -> dict[str, Any]:
    """
    Safely snapshots all provider keys & settings from st.secrets on the main thread
    into a module-level thread-safe dictionary (Failure Mitigation #11).
    Worker threads NEVER touch st.secrets directly.
    """
    if not STREAMLIT_AVAILABLE or st is None:
        with _REGISTRY_LOCK:
            return dict(_SECRETS_SNAPSHOT)

    try:
        secrets_obj = st.secrets
    except Exception:
        with _REGISTRY_LOCK:
            return dict(_SECRETS_SNAPSHOT)

    def _sget(name: str, default: Any = None) -> Any:
        try:
            if name in secrets_obj:
                return secrets_obj[name]
            return secrets_obj.get(name, default)
        except Exception:
            return default

    def _collect_multi_keys(plural_name: str, singular_name: str) -> list[str]:
        """Merges PLURAL list/csv + SINGULAR + numbered keys (e.g., GROQ_API_KEY_1..10) seamlessly."""
        collected: list[str] = []
        collected.extend(_parse_key_list(_sget(plural_name)))
        collected.extend(_parse_key_list(_sget(singular_name)))
        for idx in range(1, 11):
            collected.extend(_parse_key_list(_sget(f"{singular_name}_{idx}")))
        return list(dict.fromkeys(collected))

    gemini_keys = _collect_multi_keys("GEMINI_API_KEYS", "GEMINI_API_KEY")
    groq_keys = _collect_multi_keys("GROQ_API_KEYS", "GROQ_API_KEY")

    # Cloudflare multi-account pairing (supports plural CSV/lists, singular, and numbered _1.._10)
    cf_accounts: list[dict[str, str]] = []
    seen_cf_pairs: set[tuple[str, str]] = set()

    def _add_cf_pair(raw_aid: str, raw_tok: str) -> None:
        aid = _sanitize_cf_account_id(raw_aid)
        tok = str(raw_tok or "").strip()
        if aid and tok and (aid, tok) not in seen_cf_pairs:
            seen_cf_pairs.add((aid, tok))
            cf_accounts.append({"account_id": aid, "api_token": tok})

    base_cf_ids = [_sanitize_cf_account_id(x) for x in (
        _parse_key_list(_sget("CLOUDFLARE_ACCOUNT_IDS")) + _parse_key_list(_sget("CLOUDFLARE_ACCOUNT_ID"))
    )]
    base_cf_ids = list(dict.fromkeys([x for x in base_cf_ids if x]))
    base_cf_tokens = list(dict.fromkeys(
        _parse_key_list(_sget("CLOUDFLARE_API_TOKENS")) + _parse_key_list(_sget("CLOUDFLARE_API_TOKEN"))
    ))
    if base_cf_ids and base_cf_tokens:
        if len(base_cf_ids) == len(base_cf_tokens):
            for aid, tok in zip(base_cf_ids, base_cf_tokens):
                _add_cf_pair(aid, tok)
        else:
            for idx, tok in enumerate(base_cf_tokens):
                aid = base_cf_ids[idx] if idx < len(base_cf_ids) else base_cf_ids[0]
                _add_cf_pair(aid, tok)

    for idx in range(1, 11):
        n_aids = _parse_key_list(_sget(f"CLOUDFLARE_ACCOUNT_ID_{idx}"))
        n_toks = _parse_key_list(_sget(f"CLOUDFLARE_API_TOKEN_{idx}"))
        if n_aids and n_toks:
            _add_cf_pair(n_aids[0], n_toks[0])
        elif n_toks and base_cf_ids:
            _add_cf_pair(base_cf_ids[0], n_toks[0])

    cohere_keys = _collect_multi_keys("COHERE_API_KEYS", "COHERE_API_KEY")
    mistral_keys = _collect_multi_keys("MISTRAL_API_KEYS", "MISTRAL_API_KEY")
    openrouter_keys = _collect_multi_keys("OPENROUTER_API_KEYS", "OPENROUTER_API_KEY")

    custom_providers: dict[str, dict[str, Any]] = {}
    raw_custom = _sget("CUSTOM_OPENAI_PROVIDERS")
    if raw_custom:
        parsed_custom = None
        if isinstance(raw_custom, str):
            try:
                parsed_custom = json.loads(raw_custom)
            except Exception:
                parsed_custom = None
        elif isinstance(raw_custom, (list, dict)):
            parsed_custom = raw_custom

        entries = []
        if isinstance(parsed_custom, list):
            entries = [e for e in parsed_custom if isinstance(e, dict)]
        elif isinstance(parsed_custom, dict):
            if "base_url" in parsed_custom:
                entries = [parsed_custom]
            else:
                for k, v in parsed_custom.items():
                    if isinstance(v, dict):
                        e_copy = dict(v)
                        e_copy.setdefault("id", k)
                        entries.append(e_copy)

        for idx, entry in enumerate(entries):
            pid = re.sub(r"[^a-z0-9_]+", "_", str(entry.get("id") or f"custom_{idx + 1}").strip().lower()).strip("_")
            base_url = _sanitize_url(str(entry.get("base_url") or "")).rstrip("/")
            c_keys = _parse_key_list(entry.get("api_keys") or entry.get("api_key"))
            c_models = _parse_key_list(entry.get("models") or entry.get("model"))
            if not pid or not base_url or not c_keys:
                continue
            if pid in ("github", "github_models", "cerebras"):
                continue
            custom_providers[pid] = {
                "id": pid,
                "label": str(entry.get("label") or pid.title()).strip(),
                "base_url": base_url,
                "keys": c_keys,
                "models": c_models,
                "max_tokens": int(entry.get("max_tokens") or 4096),
            }

    gemini_active_model = _normalize_gemini_model_name(str(_sget("ACTIVE_MODEL", "") or ""))
    gemini_admin_model = _normalize_gemini_model_name(str(_sget("ADMIN_ACTIVE_MODEL", "") or ""))
    cloudflare_active_model = str(_sget("CLOUDFLARE_ACTIVE_MODEL", "") or "").strip()

    with _REGISTRY_LOCK:
        _SECRETS_SNAPSHOT.update({
            "initialized": True,
            "gemini_keys": gemini_keys,
            "gemini_active_model": gemini_active_model,
            "gemini_admin_model": gemini_admin_model,
            "groq_keys": groq_keys,
            "cloudflare_accounts": cf_accounts,
            "cloudflare_active_model": cloudflare_active_model,
            "cohere_keys": cohere_keys,
            "mistral_keys": mistral_keys,
            "openrouter_keys": openrouter_keys,
            "custom_providers": custom_providers,
        })
        return dict(_SECRETS_SNAPSHOT)


def _ensure_snapshot() -> dict[str, Any]:
    with _REGISTRY_LOCK:
        if _SECRETS_SNAPSHOT.get("initialized"):
            return dict(_SECRETS_SNAPSHOT)
    return refresh_provider_registry_from_secrets()


def get_gemini_api_keys() -> list[str]:
    snap = _ensure_snapshot()
    return list(snap.get("gemini_keys") or [])


def _get_provider_credentials(provider_id: str) -> list[dict[str, str]]:
    """Returns normalized credential records for a provider without exposing raw keys in logs."""
    snap = _ensure_snapshot()
    pid = str(provider_id or "").strip().lower()
    if pid == PROVIDER_GEMINI:
        return [{"api_key": k, "key_fp": _fingerprint_key(k)} for k in (snap.get("gemini_keys") or [])]
    if pid == PROVIDER_GROQ:
        return [{"api_key": k, "key_fp": _fingerprint_key(k)} for k in (snap.get("groq_keys") or [])]
    if pid == PROVIDER_CLOUDFLARE:
        out = []
        for acc in snap.get("cloudflare_accounts") or []:
            aid = acc.get("account_id", "")
            tok = acc.get("api_token", "")
            if aid and tok:
                out.append({
                    "account_id": aid,
                    "api_key": tok,
                    "key_fp": _fingerprint_key(f"{aid}:{tok}"),
                })
        return out
    if pid == PROVIDER_COHERE:
        return [{"api_key": k, "key_fp": _fingerprint_key(k)} for k in (snap.get("cohere_keys") or [])]
    if pid == PROVIDER_MISTRAL:
        return [{"api_key": k, "key_fp": _fingerprint_key(k)} for k in (snap.get("mistral_keys") or [])]
    if pid == PROVIDER_OPENROUTER:
        return [{"api_key": k, "key_fp": _fingerprint_key(k)} for k in (snap.get("openrouter_keys") or [])]
    custom = (snap.get("custom_providers") or {}).get(pid)
    if custom:
        return [{"api_key": k, "key_fp": _fingerprint_key(k)} for k in (custom.get("keys") or [])]
    return []


def get_configured_providers(include_disabled: bool = False) -> list[str]:
    snap = _ensure_snapshot()
    found = []
    if snap.get("gemini_keys") and GENAI_AVAILABLE:
        found.append(PROVIDER_GEMINI)
    if snap.get("groq_keys"):
        found.append(PROVIDER_GROQ)
    if snap.get("cloudflare_accounts"):
        found.append(PROVIDER_CLOUDFLARE)
    if snap.get("cohere_keys"):
        found.append(PROVIDER_COHERE)
    if snap.get("mistral_keys"):
        found.append(PROVIDER_MISTRAL)
    if snap.get("openrouter_keys"):
        found.append(PROVIDER_OPENROUTER)
    for pid in sorted((snap.get("custom_providers") or {}).keys()):
        found.append(pid)

    if include_disabled:
        return found
    with _RUNTIME_CONFIG_LOCK:
        disabled = set(_DISABLED_PROVIDERS)
    return [p for p in found if p not in disabled]


def has_any_active_ai_provider() -> bool:
    """True if at least one configured & enabled provider has a non-invalid key."""
    providers = get_configured_providers(include_disabled=False)
    if not providers:
        return False
    for pid in providers:
        creds = _get_provider_credentials(pid)
        for cred in creds:
            if not _is_key_auth_invalid(pid, cred["key_fp"]):
                return True
    return False


# ==========================================
# 4. RUNTIME ROUTING CONTROLS
# ==========================================
def get_routing_strategy() -> str:
    with _RUNTIME_CONFIG_LOCK:
        return _ROUTING_STRATEGY


def set_routing_strategy(strategy: str) -> str:
    clean = str(strategy or "two_brain").strip().lower()
    if clean not in VALID_ROUTING_STRATEGIES:
        clean = "two_brain"
    with _RUNTIME_CONFIG_LOCK:
        global _ROUTING_STRATEGY
        _ROUTING_STRATEGY = clean
        return _ROUTING_STRATEGY


def get_disabled_providers() -> set[str]:
    with _RUNTIME_CONFIG_LOCK:
        return set(_DISABLED_PROVIDERS)


def set_provider_enabled(provider_id: str, enabled: bool) -> None:
    pid = str(provider_id or "").strip().lower()
    if not pid:
        return
    with _RUNTIME_CONFIG_LOCK:
        if enabled:
            _DISABLED_PROVIDERS.discard(pid)
        else:
            _DISABLED_PROVIDERS.add(pid)


def _get_provider_order_for_role(role: str, pinned_provider: str = "") -> list[str]:
    configured = get_configured_providers(include_disabled=False)
    if not configured:
        return []

    pin = str(pinned_provider or "").strip().lower()
    if pin and pin != "auto":
        return [pin] if pin in configured else []

    strategy = get_routing_strategy()
    optional_tail = [
        p for p in configured
        if p not in (PROVIDER_GEMINI, PROVIDER_GROQ, PROVIDER_CLOUDFLARE)
    ]

    if strategy == "gemini_first":
        pref = [PROVIDER_GEMINI, PROVIDER_GROQ, PROVIDER_CLOUDFLARE] + optional_tail
    elif strategy == "groq_first":
        pref = [PROVIDER_GROQ, PROVIDER_CLOUDFLARE, PROVIDER_GEMINI] + optional_tail
    else:
        r = str(role or "pass1").strip().lower()
        if r in ("pass1", "brief"):
            pref = [PROVIDER_GROQ, PROVIDER_GEMINI, PROVIDER_CLOUDFLARE] + optional_tail
        else:
            pref = [PROVIDER_GEMINI, PROVIDER_CLOUDFLARE, PROVIDER_GROQ] + optional_tail

    return [p for p in pref if p in configured]


# ==========================================
# 5. PER-BUCKET STATE MACHINE & TELEMETRY
# ==========================================
def _ensure_bucket_state_locked(bucket_key: tuple[str, str, str]) -> dict[str, Any]:
    st_obj = _BUCKET_STATES.get(bucket_key)
    if st_obj is None:
        st_obj = {
            "state": STATE_READY,
            "cooldown_until": 0.0,
            "in_flight": False,
            "consecutive_429": 0,
            "consecutive_schema_failures": 0,
            "last_error": "",
            "last_remaining_req": None,
            "last_remaining_tok": None,
        }
        _BUCKET_STATES[bucket_key] = st_obj
    return st_obj


def _ensure_provider_telemetry_locked(provider_id: str) -> dict[str, Any]:
    rec = _PROVIDER_TELEMETRY.get(provider_id)
    if rec is None:
        rec = {
            "success": 0,
            "failed": 0,
            "rpm_429": 0,
            "rpd_exhausted": 0,
            "truncation_splits": 0,
            "purity_rejects": 0,
            "total_latency_s": 0.0,
            "last_error": "",
        }
        _PROVIDER_TELEMETRY[provider_id] = rec
    return rec


def _ensure_model_telemetry_locked(provider_id: str, model_name: str) -> dict[str, Any]:
    key = (provider_id, model_name)
    rec = _MODEL_TELEMETRY.get(key)
    if rec is None:
        rec = {
            "success": 0,
            "failed": 0,
            "rpm_429": 0,
            "rpd_exhausted": 0,
            "truncation_splits": 0,
            "total_latency_s": 0.0,
        }
        _MODEL_TELEMETRY[key] = rec
    return rec


def _is_key_auth_invalid(provider_id: str, key_fp: str) -> bool:
    with _STATE_LOCK:
        for (pid, kfp, _), b_st in _BUCKET_STATES.items():
            if pid == provider_id and kfp == key_fp and b_st.get("state") == STATE_AUTH_INVALID:
                return True
    return False


def _clear_key_auth_invalid(provider_id: str, key_fp: str) -> None:
    """Clears stale AUTH_INVALID flags when a live audit confirms the key is valid."""
    with _STATE_LOCK:
        stale_sentinels = []
        for bk, b_st in _BUCKET_STATES.items():
            pid, kfp, mname = bk
            if pid == provider_id and kfp == key_fp and b_st.get("state") == STATE_AUTH_INVALID:
                if mname == "*":
                    stale_sentinels.append(bk)
                else:
                    b_st["state"] = STATE_READY
                    b_st["cooldown_until"] = 0.0
                    b_st["last_error"] = ""
        for bk in stale_sentinels:
            _BUCKET_STATES.pop(bk, None)


def _refresh_bucket_expiry_locked(b_st: dict[str, Any], now: float) -> str:
    state = b_st.get("state", STATE_READY)
    if state in (STATE_RPM_COOLDOWN, STATE_RPD_EXHAUSTED, STATE_MODEL_QUARANTINED):
        if now >= float(b_st.get("cooldown_until", 0.0) or 0.0):
            b_st["state"] = STATE_READY
            b_st["cooldown_until"] = 0.0
            if state == STATE_RPD_EXHAUSTED:
                b_st["consecutive_429"] = 0
            if state == STATE_MODEL_QUARANTINED:
                b_st["consecutive_schema_failures"] = 0
            return STATE_READY
    return state


def _mark_key_auth_invalid(provider_id: str, key_fp: str, err_msg: str) -> None:
    with _STATE_LOCK:
        marked = False
        for (pid, kfp, _), b_st in _BUCKET_STATES.items():
            if pid == provider_id and kfp == key_fp:
                b_st["state"] = STATE_AUTH_INVALID
                b_st["cooldown_until"] = 0.0
                b_st["last_error"] = err_msg[:300]
                marked = True
        if not marked:
            b_st = _ensure_bucket_state_locked((provider_id, key_fp, "*"))
            b_st["state"] = STATE_AUTH_INVALID
            b_st["last_error"] = err_msg[:300]
        pt = _ensure_provider_telemetry_locked(provider_id)
        pt["failed"] += 1
        pt["last_error"] = err_msg[:300]


def _mark_model_quarantined_all_keys(provider_id: str, model_name: str, err_msg: str) -> None:
    until = time.time() + MODEL_QUARANTINE_SECONDS
    creds = _get_provider_credentials(provider_id)
    with _STATE_LOCK:
        if creds:
            for c in creds:
                b_st = _ensure_bucket_state_locked((provider_id, c["key_fp"], model_name))
                if b_st.get("state") != STATE_AUTH_INVALID:
                    b_st["state"] = STATE_MODEL_QUARANTINED
                    b_st["cooldown_until"] = until
                    b_st["last_error"] = err_msg[:300]
        else:
            b_st = _ensure_bucket_state_locked((provider_id, "*", model_name))
            b_st["state"] = STATE_MODEL_QUARANTINED
            b_st["cooldown_until"] = until
            b_st["last_error"] = err_msg[:300]


def _record_model_overloaded_all_keys(
    provider_id: str,
    model_name: str,
    cooldown_seconds: float,
    err_msg: str,
) -> None:
    """
    Cools down an overloaded model (HTTP 503 high demand) across ALL keys for that provider
    without incrementing consecutive_429, so parallel workers immediately fail over to the
    next healthy model/provider instead of burning all keys on the same server-side spike.
    """
    dur = max(float(cooldown_seconds or DEFAULT_503_COOLDOWN_SECONDS), 30.0)
    until = time.time() + dur
    creds = _get_provider_credentials(provider_id)
    with _STATE_LOCK:
        if creds:
            for c in creds:
                b_st = _ensure_bucket_state_locked((provider_id, c["key_fp"], model_name))
                if b_st.get("state") not in (STATE_AUTH_INVALID, STATE_RPD_EXHAUSTED):
                    b_st["state"] = STATE_RPM_COOLDOWN
                    b_st["cooldown_until"] = until
                    b_st["last_error"] = err_msg[:300]
        else:
            b_st = _ensure_bucket_state_locked((provider_id, "*", model_name))
            b_st["state"] = STATE_RPM_COOLDOWN
            b_st["cooldown_until"] = until
            b_st["last_error"] = err_msg[:300]
        pt = _ensure_provider_telemetry_locked(provider_id)
        mt = _ensure_model_telemetry_locked(provider_id, model_name)
        pt["failed"] += 1
        pt["last_error"] = err_msg[:300]
        mt["failed"] += 1


def _seconds_until_next_utc_midnight() -> int:
    now_utc = datetime.now(timezone.utc)
    next_mid = datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc)
    rem = int(86400 - (now_utc - next_mid).total_seconds())
    return max(300, min(rem, 21600))


def _record_bucket_cooldown(
    bucket_key: tuple[str, str, str],
    is_rpd: bool,
    cooldown_seconds: float,
    err_msg: str,
    count_as_429: bool = True,
    count_as_failure: bool = False,
) -> None:
    pid, _, model_name = bucket_key
    now = time.time()
    with _STATE_LOCK:
        b_st = _ensure_bucket_state_locked(bucket_key)
        pt = _ensure_provider_telemetry_locked(pid)
        mt = _ensure_model_telemetry_locked(pid, model_name)

        if count_as_429:
            b_st["consecutive_429"] = int(b_st.get("consecutive_429", 0)) + 1

        escalated_rpd = is_rpd or (
            count_as_429 and int(b_st.get("consecutive_429", 0)) >= MAX_CONSECUTIVE_429_BEFORE_RPD
        )
        if escalated_rpd:
            dur = max(float(cooldown_seconds or 0), float(DEFAULT_RPD_COOLDOWN_SECONDS))
            if pid == PROVIDER_CLOUDFLARE:
                dur = float(_seconds_until_next_utc_midnight())
            b_st["state"] = STATE_RPD_EXHAUSTED
            b_st["cooldown_until"] = now + dur
            pt["rpd_exhausted"] += 1
            mt["rpd_exhausted"] += 1
        else:
            dur = max(float(cooldown_seconds or DEFAULT_RPM_COOLDOWN_SECONDS), 5.0)
            b_st["state"] = STATE_RPM_COOLDOWN
            b_st["cooldown_until"] = now + dur
            if count_as_429:
                pt["rpm_429"] += 1
                mt["rpm_429"] += 1
            elif count_as_failure:
                pt["failed"] += 1
                mt["failed"] += 1

        b_st["last_error"] = err_msg[:300]
        if err_msg:
            pt["last_error"] = err_msg[:300]


def _record_bucket_success(bucket_key: tuple[str, str, str], latency_s: float) -> None:
    pid, _, model_name = bucket_key
    with _STATE_LOCK:
        b_st = _ensure_bucket_state_locked(bucket_key)
        b_st["consecutive_429"] = 0
        b_st["consecutive_schema_failures"] = 0
        pt = _ensure_provider_telemetry_locked(pid)
        mt = _ensure_model_telemetry_locked(pid, model_name)
        pt["success"] += 1
        pt["total_latency_s"] += max(0.0, float(latency_s))
        mt["success"] += 1
        mt["total_latency_s"] += max(0.0, float(latency_s))


def _record_bucket_schema_failure(bucket_key: tuple[str, str, str], err_msg: str) -> None:
    """Does NOT quarantine on a single malformed JSON; quarantines only after 3 consecutive failures."""
    pid, _, model_name = bucket_key
    with _STATE_LOCK:
        b_st = _ensure_bucket_state_locked(bucket_key)
        b_st["consecutive_schema_failures"] = int(b_st.get("consecutive_schema_failures", 0)) + 1
        b_st["last_error"] = err_msg[:300]
        pt = _ensure_provider_telemetry_locked(pid)
        mt = _ensure_model_telemetry_locked(pid, model_name)
        pt["failed"] += 1
        pt["last_error"] = err_msg[:300]
        mt["failed"] += 1
        if b_st["consecutive_schema_failures"] >= MAX_CONSECUTIVE_SCHEMA_FAILURES:
            b_st["state"] = STATE_MODEL_QUARANTINED
            b_st["cooldown_until"] = time.time() + MODEL_QUARANTINE_SECONDS


def _record_truncation_split(provider_id: str, model_name: str) -> None:
    with _STATE_LOCK:
        pt = _ensure_provider_telemetry_locked(provider_id)
        mt = _ensure_model_telemetry_locked(provider_id, model_name)
        pt["truncation_splits"] += 1
        mt["truncation_splits"] += 1


def _record_purity_reject(provider_id: str, err_msg: str) -> None:
    with _STATE_LOCK:
        pt = _ensure_provider_telemetry_locked(provider_id)
        pt["purity_rejects"] += 1
        pt["failed"] += 1
        pt["last_error"] = err_msg[:300]


def reset_provider_cooldowns(refresh_discovery: bool = True, clear_telemetry: bool = True) -> None:
    """Clears all RPM/RPD/Quarantine states, purges synthetic sentinels, and refreshes live discovery."""
    refresh_provider_registry_from_secrets()
    with _STATE_LOCK:
        sentinel_keys = [bk for bk in _BUCKET_STATES if bk[1] == "*" or bk[2] == "*"]
        for bk in sentinel_keys:
            _BUCKET_STATES.pop(bk, None)
        for b_st in _BUCKET_STATES.values():
            b_st["state"] = STATE_READY
            b_st["cooldown_until"] = 0.0
            b_st["consecutive_429"] = 0
            b_st["consecutive_schema_failures"] = 0
            b_st["last_error"] = ""
        if clear_telemetry:
            _PROVIDER_TELEMETRY.clear()
            _MODEL_TELEMETRY.clear()
    if refresh_discovery:
        with _DISCOVERY_LOCK:
            _DISCOVERY_CACHE.clear()
        for pid in get_configured_providers(include_disabled=True):
            try:
                discover_provider_models(pid, is_admin=False, force_refresh=True)
                if pid == PROVIDER_GEMINI:
                    discover_provider_models(pid, is_admin=True, force_refresh=True)
            except Exception:
                continue


def get_shortest_cooldown_seconds(provider_filter: Optional[list[str]] = None) -> int:
    now = time.time()
    allowed = set(provider_filter) if provider_filter else set(get_configured_providers(include_disabled=False))
    shortest = None
    with _STATE_LOCK:
        for (pid, kfp, mname), b_st in _BUCKET_STATES.items():
            if kfp == "*" or mname == "*":
                continue
            if allowed and pid not in allowed:
                continue
            state = _refresh_bucket_expiry_locked(b_st, now)
            if state == STATE_READY:
                return 0
            if state in (STATE_RPM_COOLDOWN, STATE_RPD_EXHAUSTED, STATE_MODEL_QUARANTINED):
                rem = max(1, int(float(b_st.get("cooldown_until", 0.0)) - now))
                if shortest is None or rem < shortest:
                    shortest = rem
    return int(shortest or 0)


# ==========================================
# 6. LIVE MODEL DISCOVERY, RANKING & ADAPTIVE LATENCY SORT
# ==========================================
def _parse_gemini_version(name: str) -> tuple[int, int]:
    m = _GEMINI_VERSION_RE.search((name or "").lower())
    if not m:
        return (0, 0)
    major = int(m.group(1))
    minor = int(m.group(2)) if m.group(2) is not None else 0
    return (major, minor)


def _is_gemini_legacy_or_excluded(name: str) -> bool:
    low = (name or "").lower().strip()
    if not low.startswith("gemini-"):
        return True
    if any(tag in low for tag in GEMINI_EXCLUDED_TAGS):
        return True
    if _GEMINI_LEGACY_VERSION_RE.search(low):
        return True
    major, minor = _parse_gemini_version(low)
    if major > 0 and (major, minor) < (2, 5):
        return True
    return False


def _is_gemini_eligible(name: str, is_admin: bool = False) -> bool:
    if _is_gemini_legacy_or_excluded(name):
        return False
    low = name.lower()
    if any(t in low for t in ("neon", "carbon", "ultra")):
        return False
    if is_admin:
        return ("pro" in low) or ("flash" in low) or ("hydrogen" in low)
    if "pro" in low:
        return False
    return ("flash" in low) or ("hydrogen" in low)


def _rank_gemini_models(discovered: list[str], is_admin: bool = False) -> list[str]:
    unique = list(dict.fromkeys(discovered))

    def _sort_key(model_name: str):
        low = model_name.lower()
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


def _is_groq_eligible(model_id: str) -> bool:
    low = (model_id or "").lower().strip()
    if not low:
        return False
    if any(tag in low for tag in GROQ_EXCLUDED_TAGS):
        return False
    if _TINY_MODEL_SIZE_RE.search(low):
        return False
    return True


def _rank_groq_models(discovered: list[str]) -> list[str]:
    unique = list(dict.fromkeys(discovered))

    def _score(model_id: str):
        low = model_id.lower()
        if "qwen" in low and ("3.8" in low or "32b" in low or "72b" in low or "qwen3" in low):
            tier = 96
        elif "gpt-oss-120b" in low:
            tier = 93
        elif "llama-3.3-70b" in low:
            tier = 90
        elif "llama-4-maverick" in low:
            tier = 88
        elif "gpt-oss-20b" in low:
            tier = 86
        elif "llama-4-scout" in low:
            tier = 84
        elif "kimi-k2" in low:
            tier = 82
        elif "qwen" in low:
            tier = 78
        elif "70b" in low or "120b" in low:
            tier = 74
        elif "32b" in low or "24b" in low or "27b" in low:
            tier = 68
        else:
            tier = 50
        return (tier, low)

    return sorted(unique, key=_score, reverse=True)


def _is_cloudflare_eligible(model_name: str, properties: Optional[list[dict[str, Any]]] = None) -> bool:
    low = (model_name or "").lower().strip()
    if not (low.startswith("@cf/") or low.startswith("@hf/")):
        return False
    if any(tag in low for tag in CLOUDFLARE_EXCLUDED_TAGS):
        return False
    if _TINY_MODEL_SIZE_RE.search(low):
        return False

    for prop in properties or []:
        if not isinstance(prop, dict):
            continue
        pid = str(prop.get("property_id") or "").strip().lower()
        val = str(prop.get("value") or "").strip().lower()
        if pid in ("deprecated", "lora") and val == "true":
            return False
        if pid == "planned_deprecation_date" and val:
            try:
                dep_dt = datetime.strptime(val[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                if dep_dt <= datetime.now(timezone.utc):
                    return False
            except Exception:
                pass
    return True


def _rank_cloudflare_models(discovered: list[str]) -> list[str]:
    unique = list(dict.fromkeys(discovered))

    def _score(model_id: str):
        low = model_id.lower()
        is_cf_native = 1 if low.startswith("@cf/") else 0
        if "gemma-4-26b" in low or "gemma-4" in low:
            tier = 96
        elif "qwen3.8" in low or ("qwen3" in low and "30b-a3b" not in low):
            tier = 95
        elif "glm-4.7-flash" in low or "glm-4" in low:
            tier = 92
        elif "mistral-small-3.1" in low or "mistral-small-3" in low:
            tier = 90
        elif "llama-4-scout" in low or "llama-4-maverick" in low:
            tier = 88
        elif "llama-3.3-70b" in low:
            tier = 86
        elif "nemotron-3-120b" in low or "nemotron" in low:
            tier = 83
        elif "gpt-oss-120b" in low or "gpt-oss-20b" in low:
            tier = 80
        elif "gemma-3-27b" in low:
            tier = 78
        elif "llama-3.1-70b" in low or "qwen2.5-72b" in low or "mistral-large" in low:
            tier = 74
        elif "qwen" in low or "mistral" in low or "llama-3" in low:
            tier = 65
        else:
            tier = 50
        return (tier, is_cf_native, low)

    ranked = sorted(unique, key=_score, reverse=True)
    return ranked[:CLOUDFLARE_MAX_DISCOVERED_MODELS]


def _rank_openrouter_free_models(discovered: list[str]) -> list[str]:
    unique = [m for m in dict.fromkeys(discovered) if str(m).endswith(":free")]

    def _score(model_id: str):
        low = model_id.lower()
        if any(t in low for t in ("vision", "vl", "embed", "guard", "audio", "whisper")):
            return (-1, low)
        if "qwen3" in low or "qwen-2.5-72b" in low:
            tier = 90
        elif "llama-3.3-70b" in low:
            tier = 88
        elif "mistral-small-3" in low or "mistral-large" in low:
            tier = 84
        elif "gemma-4" in low or "gemma-3-27b" in low:
            tier = 80
        elif "deepseek" in low and "r1" not in low:
            tier = 75
        else:
            tier = 50
        return (tier, low)

    filtered = [m for m in unique if _score(m)[0] >= 0]
    return sorted(filtered, key=_score, reverse=True)


def _apply_adaptive_latency_order(provider_id: str, models: list[str]) -> list[str]:
    """
    Gently demotes models that have proven slow (>15s avg) or repeatedly failing during
    this session behind faster/untested models, without thrashing on minor latency jitter.
    """
    if len(models) <= 1:
        return list(models)
    with _STATE_LOCK:
        scored: list[tuple[int, int, str]] = []
        for idx, m in enumerate(models):
            mt = _MODEL_TELEMETRY.get((provider_id, m))
            if not mt or (int(mt.get("success", 0)) < 2 and int(mt.get("failed", 0)) < 2):
                band = 0  # Neutral: untested or insufficient samples keeps static priority
            else:
                succ = int(mt.get("success", 0))
                fail = int(mt.get("failed", 0))
                avg_lat = (float(mt.get("total_latency_s", 0.0)) / succ) if succ > 0 else 99.0
                if fail >= 2 and succ == 0:
                    band = 3  # Consistently failing
                elif avg_lat <= 8.0:
                    band = 0  # Fast tier
                elif avg_lat <= 15.0:
                    band = 1  # Moderate tier
                else:
                    band = 2  # Sluggish tier (>15s avg)
            scored.append((band, idx, m))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [m for _, _, m in scored]


def _discover_gemini_live(is_admin: bool = False, force_refresh: bool = False) -> list[str]:
    snap = _ensure_snapshot()
    cache_key = f"gemini:{'admin' if is_admin else 'bulk'}"
    secret_override = snap.get("gemini_admin_model" if is_admin else "gemini_active_model", "")
    fallbacks = list(GEMINI_FALLBACK_ADMIN if is_admin else GEMINI_FALLBACK_BULK)

    if not force_refresh:
        with _DISCOVERY_LOCK:
            cached = _DISCOVERY_CACHE.get(cache_key)
            if cached and cached.get("models") and (time.time() - cached.get("ts", 0.0)) < DISCOVERY_TTL_SECONDS:
                ordered = list(cached["models"])
                disc_set = cached.get("discovered_set", set())
                if secret_override and secret_override in disc_set:
                    ordered = [secret_override] + [m for m in ordered if m != secret_override]
                return ordered

    keys = snap.get("gemini_keys") or []
    discovered: list[str] = []
    if GENAI_AVAILABLE and keys:
        for k in keys:
            if not k or _is_key_auth_invalid(PROVIDER_GEMINI, _fingerprint_key(k)):
                continue
            try:
                client = _make_gemini_client(k, timeout_ms=DISCOVERY_TIMEOUT_SECONDS * 1000)
                found_for_key = []
                for m in client.models.list():
                    clean_name = _normalize_gemini_model_name(getattr(m, "name", "") or "")
                    supported = (
                        getattr(m, "supported_actions", None)
                        or getattr(m, "supported_generation_methods", None)
                        or []
                    )
                    if supported and not any("generateContent" in str(a) for a in supported):
                        continue
                    if clean_name and _is_gemini_eligible(clean_name, is_admin=is_admin):
                        found_for_key.append(clean_name)
                if found_for_key:
                    discovered = list(dict.fromkeys(discovered + found_for_key))
                    break
            except Exception:
                continue

    if discovered:
        ranked = _rank_gemini_models(discovered, is_admin=is_admin)
        disc_set = set(discovered)
        with _DISCOVERY_LOCK:
            _DISCOVERY_CACHE[cache_key] = {
                "models": list(ranked),
                "discovered_set": disc_set,
                "ts": time.time(),
            }
        ordered = list(ranked)
        if secret_override and secret_override in disc_set:
            ordered = [secret_override] + [m for m in ordered if m != secret_override]
        return ordered

    # Failed/empty discovery is NEVER cached
    return fallbacks


def _discover_cloudflare_live(force_refresh: bool = False) -> list[str]:
    snap = _ensure_snapshot()
    cache_key = "cloudflare:bulk"
    secret_override = str(snap.get("cloudflare_active_model") or "").strip()

    if not force_refresh:
        with _DISCOVERY_LOCK:
            cached = _DISCOVERY_CACHE.get(cache_key)
            if cached and cached.get("models") and (time.time() - cached.get("ts", 0.0)) < DISCOVERY_TTL_SECONDS:
                ordered = list(cached["models"])
                disc_set = cached.get("discovered_set", set())
                if secret_override and secret_override in disc_set:
                    ordered = [secret_override] + [m for m in ordered if m != secret_override]
                return ordered

    accounts = snap.get("cloudflare_accounts") or []
    discovered: list[str] = []
    sess = _get_http_session()
    for acc in accounts:
        aid = _sanitize_cf_account_id(acc.get("account_id", ""))
        tok = str(acc.get("api_token", "") or "").strip()
        if not aid or not tok:
            continue
        kfp = _fingerprint_key(f"{aid}:{tok}")
        if _is_key_auth_invalid(PROVIDER_CLOUDFLARE, kfp):
            continue
        url = (
            _HTTPS_SCHEME + CLOUDFLARE_API_HOST
            + f"/client/v4/accounts/{aid}/ai/models/search"
        )
        try:
            resp = sess.get(
                url,
                headers={"Authorization": f"Bearer {tok}"},
                params={
                    "task": "Text Generation",
                    "hide_experimental": "true",
                    "include_deprecated": "false",
                    "per_page": 100,
                },
                timeout=DISCOVERY_TIMEOUT_SECONDS,
            )
            if resp.status_code in (401, 403):
                _mark_key_auth_invalid(PROVIDER_CLOUDFLARE, kfp, f"HTTP {resp.status_code} during /ai/models/search")
                continue
            if resp.status_code != 200:
                continue
            body = resp.json()
            items = body.get("result") if isinstance(body, dict) else []
            if not isinstance(items, list):
                continue
            found = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                mname = str(item.get("name") or "").strip()
                props = item.get("properties") if isinstance(item.get("properties"), list) else []
                if mname and _is_cloudflare_eligible(mname, props):
                    found.append(mname)
            if found:
                discovered = list(dict.fromkeys(discovered + found))
                break
        except Exception:
            continue

    if discovered:
        ranked = _rank_cloudflare_models(discovered)
        if ranked:
            disc_set = set(ranked)
            with _DISCOVERY_LOCK:
                _DISCOVERY_CACHE[cache_key] = {
                    "models": list(ranked),
                    "discovered_set": disc_set,
                    "ts": time.time(),
                }
            ordered = list(ranked)
            if secret_override and secret_override in disc_set:
                ordered = [secret_override] + [m for m in ordered if m != secret_override]
            return ordered

    return list(CLOUDFLARE_FALLBACK_MODELS)


def _discover_openai_compat_models(
    provider_id: str,
    base_url: str,
    keys: list[str],
    eligibility_fn,
    rank_fn,
    fallbacks: list[str],
    force_refresh: bool = False,
) -> list[str]:
    cache_key = f"{provider_id}:bulk"
    if not force_refresh:
        with _DISCOVERY_LOCK:
            cached = _DISCOVERY_CACHE.get(cache_key)
            if cached and cached.get("models") and (time.time() - cached.get("ts", 0.0)) < DISCOVERY_TTL_SECONDS:
                return list(cached["models"])

    discovered: list[str] = []
    url = _sanitize_url(base_url).rstrip("/") + "/models"
    sess = _get_http_session()
    for k in keys or []:
        if not k or _is_key_auth_invalid(provider_id, _fingerprint_key(k)):
            continue
        try:
            resp = sess.get(
                url,
                headers={"Authorization": f"Bearer {k}"},
                timeout=DISCOVERY_TIMEOUT_SECONDS,
            )
            if resp.status_code in (401, 403):
                _mark_key_auth_invalid(provider_id, _fingerprint_key(k), f"HTTP {resp.status_code} during /models")
                continue
            if resp.status_code != 200:
                continue
            data = resp.json()
            items = data.get("data", []) if isinstance(data, dict) else []
            found = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("active") is False:
                    continue
                mid = str(item.get("id") or "").strip()
                if mid and eligibility_fn(mid):
                    found.append(mid)
            if found:
                discovered = list(dict.fromkeys(discovered + found))
                break
        except Exception:
            continue

    if discovered:
        ranked = rank_fn(discovered)
        if ranked:
            with _DISCOVERY_LOCK:
                _DISCOVERY_CACHE[cache_key] = {
                    "models": list(ranked),
                    "discovered_set": set(ranked),
                    "ts": time.time(),
                }
            return list(ranked)

    return list(fallbacks)


def discover_provider_models(provider_id: str, is_admin: bool = False, force_refresh: bool = False) -> list[str]:
    pid = str(provider_id or "").strip().lower()
    snap = _ensure_snapshot()

    if pid == PROVIDER_GEMINI:
        return _discover_gemini_live(is_admin=is_admin, force_refresh=force_refresh)
    if pid == PROVIDER_GROQ:
        return _discover_openai_compat_models(
            PROVIDER_GROQ,
            GROQ_BASE_URL,
            snap.get("groq_keys") or [],
            _is_groq_eligible,
            _rank_groq_models,
            GROQ_FALLBACK_MODELS,
            force_refresh=force_refresh,
        )
    if pid == PROVIDER_CLOUDFLARE:
        return _discover_cloudflare_live(force_refresh=force_refresh)
    if pid == PROVIDER_COHERE:
        return list(COHERE_CURATED_MODELS)
    if pid == PROVIDER_MISTRAL:
        return _discover_openai_compat_models(
            PROVIDER_MISTRAL,
            MISTRAL_BASE_URL,
            snap.get("mistral_keys") or [],
            lambda m: any(t in m.lower() for t in ("mistral", "ministral")) and "embed" not in m.lower() and "ocr" not in m.lower(),
            lambda ms: sorted(
                list(dict.fromkeys(ms)),
                key=lambda x: (
                    3 if "large" in x.lower() else (2 if "medium" in x.lower() else (1 if "small" in x.lower() else 0)),
                    "latest" in x.lower(),
                    x.lower(),
                ),
                reverse=True,
            ),
            MISTRAL_FALLBACK_MODELS,
            force_refresh=force_refresh,
        )
    if pid == PROVIDER_OPENROUTER:
        return _discover_openai_compat_models(
            PROVIDER_OPENROUTER,
            OPENROUTER_BASE_URL,
            snap.get("openrouter_keys") or [],
            lambda m: str(m).endswith(":free"),
            _rank_openrouter_free_models,
            OPENROUTER_FALLBACK_FREE_MODELS,
            force_refresh=force_refresh,
        )

    custom = (snap.get("custom_providers") or {}).get(pid)
    if custom:
        if custom.get("models"):
            return list(custom["models"])
        return _discover_openai_compat_models(
            pid,
            custom["base_url"],
            custom.get("keys") or [],
            lambda m: bool(m),
            lambda ms: list(dict.fromkeys(ms)),
            [],
            force_refresh=force_refresh,
        )
    return []


# ==========================================
# 7. HEADER PARSING, JSON HARDENING & ARABIC PURITY GUARD
# ==========================================
def _parse_duration_to_seconds(raw: Any) -> float:
    """Parses Groq/HTTP reset headers like '1m14.5s', '450ms', '2h3m', or '30'."""
    if raw is None:
        return 0.0
    s = str(raw).strip()
    if not s:
        return 0.0
    try:
        return max(0.0, float(s))
    except ValueError:
        pass
    total = 0.0
    matched = False
    for num_str, unit in _DURATION_PART_RE.findall(s):
        matched = True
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
    return max(0.0, total) if matched else 0.0


def _parse_retry_delay_from_error(err_msg: str) -> float:
    """Extracts server retry hints like Gemini's retryDelay='42s' or 'Please retry in 35.2s'."""
    if not err_msg:
        return 0.0
    m = _RETRY_HINT_RE.search(str(err_msg))
    if not m:
        return 0.0
    secs = _parse_duration_to_seconds(m.group(1))
    return min(secs, 3600.0) if secs > 0 else 0.0


def _apply_proactive_rate_headers(
    bucket_key: tuple[str, str, str],
    headers: dict[str, Any],
    estimated_tokens: int,
    status_code: int,
) -> float:
    """
    Inspects x-ratelimit-* and retry-after headers on EVERY response (200 and 429).
    Proactively places a Groq/OpenAI-compat bucket into cooldown BEFORE hitting 429 (Mitigation #8).
    """
    if not headers:
        return 0.0
    low_h = {str(k).lower(): v for k, v in headers.items()}

    retry_after_s = _parse_duration_to_seconds(low_h.get("retry-after"))
    reset_req_s = _parse_duration_to_seconds(low_h.get("x-ratelimit-reset-requests"))
    reset_tok_s = _parse_duration_to_seconds(low_h.get("x-ratelimit-reset-tokens"))

    rem_req = None
    rem_tok = None
    try:
        if low_h.get("x-ratelimit-remaining-requests") is not None:
            rem_req = int(float(str(low_h["x-ratelimit-remaining-requests"]).strip()))
    except Exception:
        rem_req = None
    try:
        if low_h.get("x-ratelimit-remaining-tokens") is not None:
            rem_tok = int(float(str(low_h["x-ratelimit-remaining-tokens"]).strip()))
    except Exception:
        rem_tok = None

    with _STATE_LOCK:
        b_st = _ensure_bucket_state_locked(bucket_key)
        if rem_req is not None:
            b_st["last_remaining_req"] = rem_req
        if rem_tok is not None:
            b_st["last_remaining_tok"] = rem_tok

    if status_code == 200:
        token_threshold = max(1200, int(estimated_tokens or 1500))
        if rem_req is not None and rem_req <= 1:
            is_daily = reset_req_s > 600.0
            wait_s = reset_req_s if reset_req_s > 0 else (DEFAULT_RPD_COOLDOWN_SECONDS if is_daily else 60.0)
            _record_bucket_cooldown(
                bucket_key,
                is_rpd=is_daily,
                cooldown_seconds=wait_s + 1.0,
                err_msg=f"Proactive header steer: remaining_requests={rem_req}",
                count_as_429=False,
            )
        elif rem_tok is not None and rem_tok < token_threshold:
            wait_s = reset_tok_s if reset_tok_s > 0 else 45.0
            _record_bucket_cooldown(
                bucket_key,
                is_rpd=False,
                cooldown_seconds=wait_s + 1.0,
                err_msg=f"Proactive header steer: remaining_tokens={rem_tok} < {token_threshold}",
                count_as_429=False,
            )

    return max(retry_after_s, reset_tok_s if status_code == 429 else 0.0)


def _get_compact_schema_spec(schema_type: Type[BaseModel]) -> str:
    """Caches a concise JSON structure blueprint derived from a Pydantic v2 schema."""
    with _SCHEMA_HINT_LOCK:
        cached = _SCHEMA_HINT_CACHE.get(schema_type)
        if cached:
            return cached

    schema = schema_type.model_json_schema()
    defs = schema.get("$defs") or {}

    def _describe(prop_schema: dict[str, Any]) -> Any:
        if "$ref" in prop_schema:
            ref_name = prop_schema["$ref"].split("/")[-1]
            return _describe(defs.get(ref_name, {}))
        ptype = prop_schema.get("type")
        if ptype == "object" or "properties" in prop_schema:
            props = prop_schema.get("properties") or {}
            return {k: _describe(v) for k, v in props.items()}
        if ptype == "array":
            return [_describe(prop_schema.get("items") or {})]
        if ptype == "integer":
            return 0
        if ptype == "boolean":
            return False
        if ptype == "number":
            return 0.0
        desc = str(prop_schema.get("description") or "").strip()
        return f"string ({desc[:75]})" if desc else "string"

    example_obj = _describe(schema)
    spec_text = (
        "OUTPUT FORMAT (STRICT JSON ONLY):\n"
        "Return ONLY one valid JSON object matching this exact schema (no Markdown fences, no <think> tags, no commentary):\n"
        + json.dumps(example_obj, ensure_ascii=False)
    )
    with _SCHEMA_HINT_LOCK:
        _SCHEMA_HINT_CACHE[schema_type] = spec_text
    return spec_text


def _strip_reasoning_and_fences(raw_text: str) -> str:
    text = str(raw_text or "")
    text = _THINK_BLOCK_RE.sub("", text)
    text = _UNCLOSED_THINK_RE.sub("", text)
    text = text.replace("```json", "").replace("```JSON", "").replace("```", "").strip()
    return text


def _strip_md_bold(text: str) -> str:
    if not text or "**" not in text:
        return text
    return _MD_BOLD_RE.sub(r"\1", text).replace("**", "")


def _coerce_schema_types(obj: Any) -> Any:
    """Coerces stringified integer IDs ('1' -> 1), strips raw '**' on Arabic fields, and normalizes table cells."""
    if isinstance(obj, list):
        return [_coerce_schema_types(x) for x in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("id", "row_id", "table_id") and isinstance(v, str):
                m = re.search(r"-?\d+", v.strip())
                out[k] = int(m.group(0)) if m else v
            elif k == "cells" and isinstance(v, list):
                out[k] = ["" if c is None else _strip_md_bold(str(c)) for c in v]
            elif k in _ARABIC_DELIVERABLE_FIELDS and isinstance(v, str):
                out[k] = _strip_md_bold(v)
            else:
                out[k] = _coerce_schema_types(v)
        return out
    return obj


def _extract_and_validate_json(raw_text: str, schema_type: Type[BaseModel]) -> dict[str, Any]:
    cleaned = _strip_reasoning_and_fences(raw_text)
    if not cleaned:
        raise ValueError("Empty response body from model.")

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            coerced = _coerce_schema_types(parsed)
            validated = schema_type.model_validate(coerced)
            return validated.model_dump()
    except Exception:
        pass

    decoder = json.JSONDecoder()
    first_validation_err: Optional[Exception] = None
    pos = cleaned.find("{")
    while pos != -1:
        try:
            cand, _ = decoder.raw_decode(cleaned, pos)
            if isinstance(cand, dict):
                try:
                    coerced = _coerce_schema_types(cand)
                    validated = schema_type.model_validate(coerced)
                    return validated.model_dump()
                except Exception as val_err:
                    if first_validation_err is None:
                        first_validation_err = val_err
        except Exception:
            pass
        pos = cleaned.find("{", pos + 1)

    if first_validation_err is not None:
        raise first_validation_err
    raise ValueError("Model response did not contain a valid JSON object.")


def check_arabic_purity(parsed_payload: Any, allow_raw_english: bool = False) -> tuple[bool, str]:
    """
    Validates all Arabic deliverable strings inside a parsed response (Failure Mitigation #6).
    Rejects CJK/Japanese/Hangul/Cyrillic characters, <think> tags, or untranslated
    English clauses (5+ consecutive Latin words).
    """
    def _inspect_str(text: str, field_name: str) -> tuple[bool, str]:
        s = str(text or "")
        if not s.strip():
            return True, ""
        if _FOREIGN_SCRIPT_RE.search(s):
            return False, f"Foreign CJK/Cyrillic script detected in '{field_name}'"
        if "<think" in s.lower() or "</think>" in s.lower():
            return False, f"Reasoning <think> tag leaked in '{field_name}'"
        if not allow_raw_english:
            scrubbed = _URL_OR_EMAIL_RE.sub(" ", s)
            runs = _LATIN_CLAUSE_RE.findall(scrubbed)
            if any(len(re.sub(r"\s+", "", r)) >= 24 for r in runs):
                return False, f"Untranslated English clause leaked in '{field_name}'"
        return True, ""

    def _walk(node: Any, parent_key: str = "") -> tuple[bool, str]:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in _ARABIC_DELIVERABLE_FIELDS:
                    if isinstance(v, str):
                        ok, reason = _inspect_str(v, k)
                        if not ok:
                            return False, reason
                    elif isinstance(v, list):
                        for elem in v:
                            if isinstance(elem, str):
                                ok, reason = _inspect_str(elem, k)
                                if not ok:
                                    return False, reason
                elif isinstance(v, (dict, list)):
                    ok, reason = _walk(v, k)
                    if not ok:
                        return False, reason
        elif isinstance(node, list):
            for item in node:
                ok, reason = _walk(item, parent_key)
                if not ok:
                    return False, reason
        elif isinstance(node, str) and parent_key in _ARABIC_DELIVERABLE_FIELDS:
            return _inspect_str(node, parent_key)
        return True, ""

    if isinstance(parsed_payload, str):
        return _inspect_str(parsed_payload, "text")
    return _walk(parsed_payload)


def _classify_error(provider_id: str, status_code: Optional[int], err_msg: str) -> str:
    low = (err_msg or "").lower()
    if status_code == 401 or any(k in low for k in _STRICT_AUTH_KEY_KEYWORDS):
        return STATE_AUTH_INVALID
    if status_code in (404, 410) or any(k in low for k in _MODEL_UNAVAILABLE_KEYWORDS):
        return STATE_MODEL_QUARANTINED
    if status_code == 403 or any(k in low for k in _AUTH_ERROR_KEYWORDS):
        return STATE_AUTH_INVALID
    if provider_id == PROVIDER_CLOUDFLARE and (
        status_code == 429 or any(k in low for k in ("10000 neurons", "daily free allocation", "neurons", "quota"))
    ):
        return STATE_RPD_EXHAUSTED
    if any(k in low for k in _RPD_ERROR_KEYWORDS):
        return STATE_RPD_EXHAUSTED
    if status_code == 503 or any(k in low for k in _OVERLOADED_503_KEYWORDS):
        return "OVERLOADED_503"
    if status_code == 429 or any(k in low for k in _RPM_ERROR_KEYWORDS):
        return STATE_RPM_COOLDOWN
    if status_code in (500, 502, 504) or any(k in low for k in _SERVER_TRANSIENT_KEYWORDS):
        return "SERVER_TRANSIENT"
    return "TRANSIENT"


# ==========================================
# 8. LOW-LEVEL PROVIDER INVOCATION
# ==========================================
def _make_gemini_client(api_key: str, timeout_ms: int = 28000):
    try:
        return genai.Client(
            api_key=api_key,
            http_options=genai_types.HttpOptions(timeout=max(10000, int(timeout_ms))),
        )
    except Exception:
        return genai.Client(api_key=api_key)


def _invoke_gemini_bucket(
    cred: dict[str, str],
    model_name: str,
    system_instruction: str,
    static_prefix: str,
    user_content: str,
    schema_type: Type[BaseModel],
    temperature: float,
    max_tokens: int,
    call_timeout_s: float = DEFAULT_PER_CALL_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    if not GENAI_AVAILABLE:
        raise RuntimeError("google-genai package is not installed.")

    client = _make_gemini_client(cred["api_key"], timeout_ms=int(max(10.0, call_timeout_s) * 1000))
    combined_prompt = f"{static_prefix}\n\n{user_content}".strip() if static_prefix else user_content

    base_cfg_kwargs: dict[str, Any] = {
        "response_mime_type": "application/json",
        "response_schema": schema_type,
        "safety_settings": _GEMINI_SAFETY_SETTINGS,
        "temperature": temperature,
        "max_output_tokens": int(max_tokens or PROVIDER_MAX_TOKENS[PROVIDER_GEMINI]),
    }
    if system_instruction:
        base_cfg_kwargs["system_instruction"] = system_instruction

    # Disable unnecessary thinking overhead on non-Pro Flash models to avoid 504 timeouts
    disable_thinking = (
        "flash" in model_name.lower()
        and "pro" not in model_name.lower()
        and hasattr(genai_types, "ThinkingConfig")
    )

    response = None
    for attempt in range(2):
        cfg_kwargs = dict(base_cfg_kwargs)
        if disable_thinking and attempt == 0:
            try:
                cfg_kwargs["thinking_config"] = genai_types.ThinkingConfig(thinking_budget=0)
            except Exception:
                pass
        try:
            cfg = genai_types.GenerateContentConfig(**cfg_kwargs)
            response = client.models.generate_content(
                model=model_name,
                contents=combined_prompt,
                config=cfg,
            )
            break
        except Exception as exc:
            low_err = str(exc).lower()
            if (
                disable_thinking
                and attempt == 0
                and ("thinking" in low_err or "budget" in low_err)
                and ("400" in low_err or "invalid" in low_err or "unsupported" in low_err)
            ):
                disable_thinking = False
                continue
            raise

    candidates = getattr(response, "candidates", None) or []
    if candidates:
        fin = str(getattr(candidates[0], "finish_reason", "") or "").upper()
        if "MAX_TOKENS" in fin or fin == "LENGTH":
            raw_prev = str(getattr(response, "text", "") or "")[:200]
            raise TruncatedOutputError(
                f"Gemini truncated output (finish_reason={fin})",
                model_label=format_model_label(PROVIDER_GEMINI, model_name),
                raw_preview=raw_prev,
            )

    raw_text = str(getattr(response, "text", "") or "")
    return _extract_and_validate_json(raw_text, schema_type)


def _get_openai_compat_endpoint(provider_id: str, cred: dict[str, str]) -> tuple[str, dict[str, str], int]:
    pid = provider_id.lower()
    headers = {
        "Authorization": f"Bearer {cred['api_key']}",
        "Content-Type": "application/json",
    }
    if pid == PROVIDER_GROQ:
        return _sanitize_url(GROQ_BASE_URL) + "/chat/completions", headers, PROVIDER_MAX_TOKENS[PROVIDER_GROQ]
    if pid == PROVIDER_CLOUDFLARE:
        aid = _sanitize_cf_account_id(cred.get("account_id", ""))
        url = _HTTPS_SCHEME + CLOUDFLARE_API_HOST + f"/client/v4/accounts/{aid}/ai/v1/chat/completions"
        return url, headers, PROVIDER_MAX_TOKENS[PROVIDER_CLOUDFLARE]
    if pid == PROVIDER_COHERE:
        return _sanitize_url(COHERE_BASE_URL) + "/chat/completions", headers, PROVIDER_MAX_TOKENS[PROVIDER_COHERE]
    if pid == PROVIDER_MISTRAL:
        return _sanitize_url(MISTRAL_BASE_URL) + "/chat/completions", headers, PROVIDER_MAX_TOKENS[PROVIDER_MISTRAL]
    if pid == PROVIDER_OPENROUTER:
        headers["HTTP-Referer"] = OPENROUTER_REFERER
        headers["X-Title"] = "Arabic Essay Service Coordinator Hub"
        return _sanitize_url(OPENROUTER_BASE_URL) + "/chat/completions", headers, PROVIDER_MAX_TOKENS[PROVIDER_OPENROUTER]

    snap = _ensure_snapshot()
    custom = (snap.get("custom_providers") or {}).get(pid)
    if not custom:
        raise ValueError(f"Unknown provider '{provider_id}'")
    base = _sanitize_url(str(custom["base_url"])).rstrip("/")
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    return url, headers, int(custom.get("max_tokens") or 4096)


def _invoke_openai_compat_bucket(
    provider_id: str,
    cred: dict[str, str],
    model_name: str,
    system_instruction: str,
    static_prefix: str,
    user_content: str,
    schema_type: Type[BaseModel],
    temperature: float,
    max_tokens: Optional[int],
    estimated_tokens: int,
    call_timeout_s: float = DEFAULT_PER_CALL_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """
    Calls OpenAI-compatible Chat Completions (Groq, Cloudflare, Cohere, Mistral, OpenRouter, Custom).
    Places static instructions + schema + article brief/micro-glossary in 'system' for prompt caching (#4),
    suppresses hidden reasoning token burn on Groq Qwen3/gpt-oss models, and retries gracefully on HTTP 400 (#5).
    """
    bucket_key = (provider_id, cred["key_fp"], model_name)
    url, headers, default_cap = _get_openai_compat_endpoint(provider_id, cred)
    eff_max_tokens = int(max_tokens or default_cap)
    if provider_id == PROVIDER_CLOUDFLARE:
        eff_max_tokens = min(eff_max_tokens, PROVIDER_MAX_TOKENS[PROVIDER_CLOUDFLARE])

    schema_spec = _get_compact_schema_spec(schema_type)
    sys_parts = [p.strip() for p in (system_instruction, schema_spec, static_prefix) if p and p.strip()]
    system_message = "\n\n".join(sys_parts)

    messages = [
        {"role": "system", "content": system_message},
        {"role": "user", "content": user_content},
    ]

    use_json_mode = True
    groq_reasoning_mode = ""
    if provider_id == PROVIDER_GROQ:
        m_low = model_name.lower()
        if "qwen" in m_low:
            groq_reasoning_mode = "qwen_none"
        elif "gpt-oss" in m_low:
            groq_reasoning_mode = "gpt_oss_low"

    last_resp_text = ""
    sess = _get_http_session()

    for _ in range(3):
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": eff_max_tokens,
        }
        if use_json_mode:
            payload["response_format"] = {"type": "json_object"}
        if groq_reasoning_mode == "qwen_none":
            payload["reasoning_effort"] = "none"
        elif groq_reasoning_mode == "gpt_oss_low":
            payload["reasoning_effort"] = "low"
            payload["include_reasoning"] = False

        resp = sess.post(url, headers=headers, json=payload, timeout=max(10.0, float(call_timeout_s)))
        retry_hdr_s = _apply_proactive_rate_headers(bucket_key, dict(resp.headers), estimated_tokens, resp.status_code)

        if resp.status_code == 200:
            body = resp.json()
            choices = body.get("choices") or []
            if not choices:
                raise ValueError(f"Empty choices returned by {provider_id}/{model_name}.")
            choice0 = choices[0]
            finish_reason = str(choice0.get("finish_reason") or "").lower()
            content = str((choice0.get("message") or {}).get("content") or "")
            if finish_reason in ("length", "max_tokens"):
                raise TruncatedOutputError(
                    f"{provider_id}/{model_name} truncated output (finish_reason={finish_reason})",
                    model_label=format_model_label(provider_id, model_name),
                    raw_preview=content[:200],
                )
            return _extract_and_validate_json(content, schema_type)

        last_resp_text = (resp.text or "")[:500]
        low_body = last_resp_text.lower()

        if (
            resp.status_code == 400
            and groq_reasoning_mode
            and ("reasoning" in low_body or "include_reasoning" in low_body or "reasoning_effort" in low_body)
        ):
            groq_reasoning_mode = ""
            continue

        if (
            resp.status_code == 400
            and use_json_mode
            and any(k in low_body for k in _JSON_MODE_UNSUPPORTED_KEYWORDS)
        ):
            use_json_mode = False
            continue

        err = RuntimeError(f"HTTP {resp.status_code}: {last_resp_text}")
        setattr(err, "status_code", resp.status_code)
        setattr(err, "retry_after_s", retry_hdr_s)
        raise err

    raise RuntimeError(f"Unexpected failure calling {provider_id}/{model_name}: {last_resp_text}")


# ==========================================
# 9. BUCKET CANDIDATE BUILDER & CONCURRENCY SEMAPHORE
# ==========================================
def _next_provider_offsets(provider_order: list[str]) -> dict[str, int]:
    """Advances round-robin key rotation once per call (not per retry hop)."""
    offsets: dict[str, int] = {}
    for pid in provider_order:
        creds = _get_provider_credentials(pid)
        if not creds:
            continue
        with _STATE_LOCK:
            cur = _PROVIDER_CURSOR.get(pid, 0)
            _PROVIDER_CURSOR[pid] = (cur + 1) % max(len(creds), 1)
        offsets[pid] = cur % len(creds)
    return offsets


def _build_candidate_buckets(
    provider_order: list[str],
    is_admin: bool = False,
    exclude_model_signature: str = "",
    provider_offsets: Optional[dict[str, int]] = None,
) -> list[dict[str, Any]]:
    """Harvests ALL independent (provider, key_fp, model) buckets with adaptive latency ordering."""
    candidates: list[dict[str, Any]] = []
    deferred_same_brain: list[dict[str, Any]] = []
    excl_sig = str(exclude_model_signature or "").strip().lower()

    for pid in provider_order:
        creds = _get_provider_credentials(pid)
        if not creds:
            continue
        models = discover_provider_models(pid, is_admin=(is_admin and pid == PROVIDER_GEMINI), force_refresh=False)
        if not models:
            continue
        models = _apply_adaptive_latency_order(pid, models)

        if provider_offsets is not None:
            cur = int(provider_offsets.get(pid, 0)) % len(creds)
        else:
            with _STATE_LOCK:
                cur = _PROVIDER_CURSOR.get(pid, 0)
                _PROVIDER_CURSOR[pid] = (cur + 1) % max(len(creds), 1)
            cur = cur % len(creds)
        rotated_creds = creds[cur:] + creds[:cur]

        for model_name in models:
            for cred in rotated_creds:
                entry = {
                    "provider_id": pid,
                    "cred": cred,
                    "model_name": model_name,
                    "bucket_key": (pid, cred["key_fp"], model_name),
                    "signature": _model_family_signature(pid, model_name),
                }
                if excl_sig and entry["signature"] == excl_sig:
                    deferred_same_brain.append(entry)
                else:
                    candidates.append(entry)

    candidates.extend(deferred_same_brain)
    return candidates


def _try_acquire_bucket(bucket_key: tuple[str, str, str]) -> str:
    """Atomically checks bucket readiness and acquires the 1-in-flight concurrency lock (#3)."""
    now = time.time()
    pid, kfp, _ = bucket_key
    with _STATE_LOCK:
        for (p_i, k_i, _), st_i in _BUCKET_STATES.items():
            if p_i == pid and k_i == kfp and st_i.get("state") == STATE_AUTH_INVALID:
                return STATE_AUTH_INVALID

        b_st = _ensure_bucket_state_locked(bucket_key)
        state = _refresh_bucket_expiry_locked(b_st, now)
        if state != STATE_READY:
            return state
        if b_st.get("in_flight"):
            return "BUSY"
        b_st["in_flight"] = True
        return "ACQUIRED"


def _release_bucket(bucket_key: tuple[str, str, str]) -> None:
    with _STATE_LOCK:
        b_st = _BUCKET_STATES.get(bucket_key)
        if b_st is not None:
            b_st["in_flight"] = False


def _estimate_prompt_tokens(system_instruction: str, static_prefix: str, user_content: str) -> int:
    total_chars = len(system_instruction or "") + len(static_prefix or "") + len(user_content or "")
    return max(600, int(total_chars / 2.8) + 600)


# ==========================================
# 10. UNIFIED STRUCTURED CALL ROUTER
# ==========================================
def call_structured_ai(
    role: str,
    schema_type: Type[BaseModel],
    system_instruction: str,
    user_content: str,
    static_prefix: str = "",
    temperature: float = 0.1,
    is_admin: bool = False,
    pinned_provider: str = "",
    exclude_model_signature: str = "",
    enforce_arabic_purity: bool = True,
    max_hops: int = 8,
    max_wall_seconds: float = 105.0,
    per_call_timeout_s: Optional[float] = None,
    error_sink: Optional[list[str]] = None,
    failover_sink: Optional[list[str]] = None,
) -> tuple[dict[str, Any], str, str]:
    """
    Unified multi-provider structured-JSON router.
    Returns (parsed_dict, model_label, model_signature).
    """
    provider_order = _get_provider_order_for_role(role, pinned_provider=pinned_provider)
    if not provider_order:
        raise AllProvidersExhaustedError(
            "لا يوجد أي مزود ذكاء اصطناعي مفعّل في Streamlit Secrets.",
            shortest_cooldown_sec=0,
            errors=["No AI providers configured."],
        )

    t_start = time.time()
    est_tokens = _estimate_prompt_tokens(system_instruction, static_prefix, user_content)
    provider_offsets = _next_provider_offsets(provider_order)
    tried_buckets: set[tuple[str, str, str]] = set()
    refreshed_providers: set[str] = set()
    local_errors: list[str] = []
    hops_used = 0
    hops_by_provider: dict[str, int] = {}
    saw_purity_error = False
    saw_non_purity_error = False
    initial_provider = provider_order[0]

    max_keys_in_pool = max((len(_get_provider_credentials(p)) for p in provider_order), default=1)
    per_provider_soft_cap = max(3, min(max_keys_in_pool, 4)) if len(provider_order) > 1 else max(int(max_hops or 8), max_keys_in_pool + 5)
    eff_max_hops = max(int(max_hops or 8), len(provider_order) * per_provider_soft_cap + 2)

    while hops_used < eff_max_hops and (time.time() - t_start) < max_wall_seconds:
        candidates = _build_candidate_buckets(
            provider_order,
            is_admin=is_admin,
            exclude_model_signature=exclude_model_signature,
            provider_offsets=provider_offsets,
        )
        if not candidates:
            break

        chosen = None
        saw_busy_ready = False

        # Pass A: respect per-provider soft cap so fallback providers always get a turn
        for cand in candidates:
            bk = cand["bucket_key"]
            if bk in tried_buckets:
                continue
            if hops_by_provider.get(cand["provider_id"], 0) >= per_provider_soft_cap:
                continue
            status = _try_acquire_bucket(bk)
            if status == "ACQUIRED":
                chosen = cand
                break
            if status == "BUSY":
                saw_busy_ready = True

        # Pass B: if no uncapped provider is available, allow remaining untried buckets
        if chosen is None and not saw_busy_ready:
            for cand in candidates:
                bk = cand["bucket_key"]
                if bk in tried_buckets:
                    continue
                status = _try_acquire_bucket(bk)
                if status == "ACQUIRED":
                    chosen = cand
                    break
                if status == "BUSY":
                    saw_busy_ready = True

        if chosen is None:
            if saw_busy_ready:
                remaining_for_poll = (max_wall_seconds - (time.time() - t_start)) - 5.0
                poll_budget = min(BUCKET_LOCK_POLL_MAX_SECONDS, max(2.0, remaining_for_poll))
                poll_start = time.time()
                while (
                    (time.time() - poll_start) < poll_budget
                    and (time.time() - t_start) < max_wall_seconds
                ):
                    time.sleep(BUCKET_LOCK_POLL_STEP_SECONDS)
                    for cand in candidates:
                        bk = cand["bucket_key"]
                        if bk in tried_buckets:
                            continue
                        if _try_acquire_bucket(bk) == "ACQUIRED":
                            chosen = cand
                            break
                    if chosen is not None:
                        break
            if chosen is None:
                break

        bk = chosen["bucket_key"]
        pid = chosen["provider_id"]
        model_name = chosen["model_name"]
        cred = chosen["cred"]
        label = format_model_label(pid, model_name)
        tried_buckets.add(bk)
        hops_used += 1
        hops_by_provider[pid] = hops_by_provider.get(pid, 0) + 1
        call_t0 = time.time()
        remaining_wall = max_wall_seconds - (call_t0 - t_start)
        prov_timeout = (
            float(per_call_timeout_s)
            if per_call_timeout_s is not None
            else PROVIDER_PER_CALL_TIMEOUT_SECONDS.get(pid, DEFAULT_PER_CALL_TIMEOUT_SECONDS)
        )
        eff_timeout = min(prov_timeout, max(10.0, remaining_wall - 1.5))

        try:
            if pid == PROVIDER_GEMINI:
                parsed = _invoke_gemini_bucket(
                    cred=cred,
                    model_name=model_name,
                    system_instruction=system_instruction,
                    static_prefix=static_prefix,
                    user_content=user_content,
                    schema_type=schema_type,
                    temperature=temperature,
                    max_tokens=PROVIDER_MAX_TOKENS[PROVIDER_GEMINI],
                    call_timeout_s=eff_timeout,
                )
            else:
                parsed = _invoke_openai_compat_bucket(
                    provider_id=pid,
                    cred=cred,
                    model_name=model_name,
                    system_instruction=system_instruction,
                    static_prefix=static_prefix,
                    user_content=user_content,
                    schema_type=schema_type,
                    temperature=temperature,
                    max_tokens=None,
                    estimated_tokens=est_tokens,
                    call_timeout_s=eff_timeout,
                )

            if enforce_arabic_purity:
                pure_ok, pure_reason = check_arabic_purity(parsed)
                if not pure_ok:
                    raise ArabicPurityError(f"{label} purity rejected: {pure_reason}", reason=pure_reason)

            _record_bucket_success(bk, time.time() - call_t0)

            if failover_sink is not None and pid != initial_provider:
                note = f"تم التحويل التلقائي إلى {label}"
                if note not in failover_sink:
                    failover_sink.append(note)

            return parsed, label, chosen["signature"]

        except TruncatedOutputError:
            _record_truncation_split(pid, model_name)
            raise

        except ArabicPurityError as pe:
            saw_purity_error = True
            err_text = str(pe)
            _record_purity_reject(pid, err_text)
            local_errors.append(err_text)
            if error_sink is not None:
                error_sink.append(err_text)

        except Exception as exc:
            saw_non_purity_error = True
            err_str = str(exc)
            status_code = getattr(exc, "status_code", None)
            retry_after_s = float(getattr(exc, "retry_after_s", 0.0) or 0.0)
            if retry_after_s <= 0.0:
                retry_after_s = _parse_retry_delay_from_error(err_str)
            formatted_err = f"{label}: {err_str}"
            local_errors.append(formatted_err)
            if error_sink is not None:
                error_sink.append(formatted_err)

            err_kind = _classify_error(pid, status_code, err_str)
            if err_kind == STATE_AUTH_INVALID:
                _mark_key_auth_invalid(pid, cred["key_fp"], err_str)
            elif err_kind == STATE_MODEL_QUARANTINED:
                _mark_model_quarantined_all_keys(pid, model_name, err_str)
                if pid not in refreshed_providers:
                    refreshed_providers.add(pid)
                    try:
                        discover_provider_models(pid, is_admin=(is_admin and pid == PROVIDER_GEMINI), force_refresh=True)
                    except Exception:
                        pass
            elif err_kind == STATE_RPD_EXHAUSTED:
                _record_bucket_cooldown(bk, is_rpd=True, cooldown_seconds=retry_after_s, err_msg=err_str)
            elif err_kind == "OVERLOADED_503":
                wait_s = retry_after_s if retry_after_s > 0 else DEFAULT_503_COOLDOWN_SECONDS
                _record_model_overloaded_all_keys(pid, model_name, cooldown_seconds=wait_s, err_msg=err_str)
            elif err_kind == STATE_RPM_COOLDOWN:
                wait_s = retry_after_s if retry_after_s > 0 else DEFAULT_RPM_COOLDOWN_SECONDS
                _record_bucket_cooldown(bk, is_rpd=False, cooldown_seconds=wait_s, err_msg=err_str, count_as_429=True)
            elif err_kind == "SERVER_TRANSIENT":
                wait_s = retry_after_s if retry_after_s > 0 else DEFAULT_SERVER_TRANSIENT_COOLDOWN_SECONDS
                _record_bucket_cooldown(
                    bk,
                    is_rpd=False,
                    cooldown_seconds=wait_s,
                    err_msg=err_str,
                    count_as_429=False,
                    count_as_failure=True,
                )
            else:
                _record_bucket_schema_failure(bk, err_str)

        finally:
            _release_bucket(bk)

    if saw_purity_error and not saw_non_purity_error and local_errors:
        raise ArabicPurityError(local_errors[-1], reason="Purity checks rejected all attempted outputs.")

    shortest_cd = get_shortest_cooldown_seconds(provider_order)
    if shortest_cd >= 3600:
        hrs = round(shortest_cd / 3600.0, 1)
        cd_text = f"حوالي {hrs} ساعة"
    elif shortest_cd >= 60:
        mins = max(1, int((shortest_cd + 59) // 60))
        cd_text = f"حوالي {mins} دقيقة"
    elif shortest_cd > 0:
        cd_text = f"{shortest_cd} ثانية"
    else:
        cd_text = "لحظات قليلة"

    summary_ar = (
        f"⏳ جميع مزودي الذكاء الاصطناعي في فترة تهدئة أو استُنفدت حصصهم مؤقتاً "
        f"(أقرب إعادة فتح متوقعة خلال {cd_text})."
    )
    raise AllProvidersExhaustedError(summary_ar, shortest_cooldown_sec=shortest_cd, errors=local_errors)


# ==========================================
# 11. ADMIN TELEMETRY, MODEL INSPECTOR & CAPACITY
# ==========================================
def get_active_pool_capacity() -> dict[str, Any]:
    """Returns active provider/key/bucket counts for Pipeline captions and thread-pool sizing."""
    providers = get_configured_providers(include_disabled=False)
    total_keys = 0
    ready_buckets = 0
    now = time.time()

    for pid in providers:
        creds = _get_provider_credentials(pid)
        valid_creds = [c for c in creds if not _is_key_auth_invalid(pid, c["key_fp"])]
        total_keys += len(valid_creds)
        models = discover_provider_models(pid, is_admin=False, force_refresh=False)
        for m in models:
            for c in valid_creds:
                bk = (pid, c["key_fp"], m)
                with _STATE_LOCK:
                    b_st = _BUCKET_STATES.get(bk)
                    if b_st is None or _refresh_bucket_expiry_locked(b_st, now) == STATE_READY:
                        ready_buckets += 1

    return {
        "active_providers": len(providers),
        "provider_names": [PROVIDER_DISPLAY_NAMES.get(p, p.title()) for p in providers],
        "total_keys": total_keys,
        "ready_buckets": ready_buckets,
    }


def get_provider_telemetry_snapshot() -> list[dict[str, Any]]:
    """Returns clean per-provider telemetry & status without ever exposing raw API keys."""
    snap = _ensure_snapshot()
    now = time.time()
    all_provider_ids = list(BUILTIN_PROVIDER_ORDER) + sorted((snap.get("custom_providers") or {}).keys())
    disabled = get_disabled_providers()
    rows = []

    for pid in all_provider_ids:
        creds = _get_provider_credentials(pid)
        custom_meta = (snap.get("custom_providers") or {}).get(pid)
        label = custom_meta["label"] if custom_meta else PROVIDER_DISPLAY_NAMES.get(pid, pid.title())
        is_configured = len(creds) > 0 and (pid != PROVIDER_GEMINI or GENAI_AVAILABLE)

        if not is_configured:
            if pid in (PROVIDER_GEMINI, PROVIDER_GROQ, PROVIDER_CLOUDFLARE):
                rows.append({
                    "provider_id": pid,
                    "provider_name": label,
                    "status_badge": "⚪ Not Configured",
                    "enabled": False,
                    "configured": False,
                    "active_keys": 0,
                    "models": [],
                    "ready_buckets": 0,
                    "total_buckets": 0,
                    "success": 0,
                    "failed": 0,
                    "rpm_429": 0,
                    "rpd_exhausted": 0,
                    "truncation_splits": 0,
                    "avg_latency_s": 0.0,
                    "cooldown_sec": 0,
                    "last_error": "",
                })
            continue

        models = _apply_adaptive_latency_order(pid, discover_provider_models(pid, is_admin=False, force_refresh=False))
        total_buckets = len(creds) * len(models)
        ready_cnt = 0
        rpm_cnt = 0
        rpd_cnt = 0
        auth_bad_keys = 0
        shortest_cd = None

        for c in creds:
            if _is_key_auth_invalid(pid, c["key_fp"]):
                auth_bad_keys += 1
                continue
            for m in models:
                bk = (pid, c["key_fp"], m)
                with _STATE_LOCK:
                    b_st = _BUCKET_STATES.get(bk)
                    if b_st is None:
                        ready_cnt += 1
                    else:
                        st_val = _refresh_bucket_expiry_locked(b_st, now)
                        if st_val == STATE_READY:
                            ready_cnt += 1
                        elif st_val == STATE_RPM_COOLDOWN:
                            rpm_cnt += 1
                            rem = max(1, int(float(b_st.get("cooldown_until", 0.0)) - now))
                            shortest_cd = rem if shortest_cd is None else min(shortest_cd, rem)
                        elif st_val == STATE_RPD_EXHAUSTED:
                            rpd_cnt += 1
                            rem = max(1, int(float(b_st.get("cooldown_until", 0.0)) - now))
                            shortest_cd = rem if shortest_cd is None else min(shortest_cd, rem)
                        elif st_val == STATE_MODEL_QUARANTINED:
                            rem = max(1, int(float(b_st.get("cooldown_until", 0.0)) - now))
                            shortest_cd = rem if shortest_cd is None else min(shortest_cd, rem)

        with _STATE_LOCK:
            pt = dict(_ensure_provider_telemetry_locked(pid))

        succ = int(pt.get("success", 0))
        avg_lat = round(float(pt.get("total_latency_s", 0.0)) / succ, 2) if succ > 0 else 0.0
        is_enabled = pid not in disabled

        if not is_enabled:
            badge = "⏸️ Paused (Session)"
        elif auth_bad_keys >= len(creds):
            badge = "🔑 Invalid Key"
        elif ready_cnt > 0:
            badge = "🟢 Ready"
        elif rpm_cnt > 0:
            badge = "⏳ RPM Cooldown"
        elif rpd_cnt > 0:
            badge = "🔴 RPD Exhausted"
        else:
            badge = "⏳ Cooldown"

        rows.append({
            "provider_id": pid,
            "provider_name": label,
            "status_badge": badge,
            "enabled": is_enabled,
            "configured": True,
            "active_keys": max(0, len(creds) - auth_bad_keys),
            "models": [format_model_label(pid, m).replace(f"[{label}] ", "") for m in models],
            "ready_buckets": ready_cnt,
            "total_buckets": total_buckets,
            "success": succ,
            "failed": int(pt.get("failed", 0)),
            "rpm_429": int(pt.get("rpm_429", 0)),
            "rpd_exhausted": int(pt.get("rpd_exhausted", 0)),
            "truncation_splits": int(pt.get("truncation_splits", 0)),
            "avg_latency_s": avg_lat,
            "cooldown_sec": int(shortest_cd or 0) if ready_cnt == 0 else 0,
            "last_error": str(pt.get("last_error", "") or ""),
        })

    return rows


def get_provider_model_details(force_refresh: bool = False) -> list[dict[str, Any]]:
    """
    Returns detailed live-discovered models + rolling per-model latency stats across
    all configured providers (for the upgraded AI Lab Model Inspector).
    """
    snap = refresh_provider_registry_from_secrets() if force_refresh else _ensure_snapshot()
    providers = get_configured_providers(include_disabled=True)
    details: list[dict[str, Any]] = []

    for pid in providers:
        creds = _get_provider_credentials(pid)
        custom_meta = (snap.get("custom_providers") or {}).get(pid)
        label = custom_meta["label"] if custom_meta else PROVIDER_DISPLAY_NAMES.get(pid, pid.title())
        bulk_models = _apply_adaptive_latency_order(
            pid, discover_provider_models(pid, is_admin=False, force_refresh=force_refresh)
        )
        admin_models = (
            discover_provider_models(pid, is_admin=True, force_refresh=force_refresh)
            if pid == PROVIDER_GEMINI
            else []
        )

        model_rows = []
        with _STATE_LOCK:
            for rank_idx, m in enumerate(bulk_models, start=1):
                mt = _MODEL_TELEMETRY.get((pid, m)) or {}
                succ = int(mt.get("success", 0))
                avg_lat = round(float(mt.get("total_latency_s", 0.0)) / succ, 2) if succ > 0 else 0.0
                model_rows.append({
                    "rank": rank_idx,
                    "model": m,
                    "display": format_model_label(pid, m).replace(f"[{label}] ", ""),
                    "success": succ,
                    "failed": int(mt.get("failed", 0)),
                    "rpm_429": int(mt.get("rpm_429", 0)),
                    "avg_latency_s": avg_lat,
                })

        details.append({
            "provider_id": pid,
            "provider_name": label,
            "key_count": len(creds),
            "timeout_s": PROVIDER_PER_CALL_TIMEOUT_SECONDS.get(pid, DEFAULT_PER_CALL_TIMEOUT_SECONDS),
            "bulk_models": bulk_models,
            "admin_models": admin_models,
            "model_stats": model_rows,
        })

    return details


# ==========================================
# 12. PER-KEY HEALTH & PROJECT ISOLATION AUDITS (ZERO RAW KEY LEAKAGE)
# ==========================================
def _audit_upload_probe_file(api_key: str, timeout_s: int = 15) -> tuple[str, str]:
    """Uploads a 20-byte temp file via Gemini Files API (0 LLM tokens). Returns (file_name, err)."""
    probe_bytes = b"gemini-project-probe"
    start_url = f"{GEMINI_REST_BASE_URL}/upload/v1beta/files"
    start_headers = {
        "x-goog-api-key": api_key,
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(len(probe_bytes)),
        "X-Goog-Upload-Header-Content-Type": "text/plain",
        "Content-Type": "application/json",
    }
    sess = _get_http_session()
    try:
        r1 = sess.post(
            start_url,
            headers=start_headers,
            json={"file": {"display_name": "ai_lab_project_probe.txt"}},
            timeout=timeout_s,
        )
        if r1.status_code not in (200, 201):
            return "", f"Probe start HTTP {r1.status_code}"

        upload_url = r1.headers.get("x-goog-upload-url") or r1.headers.get("X-Goog-Upload-URL")
        if not upload_url:
            return "", "Probe missing upload URL"

        r2 = sess.post(
            upload_url,
            headers={
                "Content-Length": str(len(probe_bytes)),
                "X-Goog-Upload-Offset": "0",
                "X-Goog-Upload-Command": "upload, finalize",
            },
            data=probe_bytes,
            timeout=timeout_s,
        )
        if r2.status_code not in (200, 201):
            return "", f"Probe finalize HTTP {r2.status_code}"

        body = r2.json()
        file_name = str((body.get("file") or {}).get("name") or body.get("name") or "").strip()
        if not file_name:
            return "", "Probe returned empty file name"
        return file_name, ""
    except Exception as exc:
        return "", f"Probe error: {str(exc)[:80]}"


def _audit_can_read_probe_file(api_key: str, file_name: str, timeout_s: int = 12) -> tuple[bool, int]:
    """True (HTTP 200) if api_key belongs to the SAME Google Cloud project as the probe uploader."""
    clean_name = str(file_name or "").lstrip("/")
    url = f"{GEMINI_REST_BASE_URL}/v1beta/{clean_name}"
    try:
        resp = _get_http_session().get(url, headers={"x-goog-api-key": api_key}, timeout=timeout_s)
        return resp.status_code == 200, resp.status_code
    except Exception:
        return False, 0


def _audit_delete_probe_file(api_key: str, file_name: str, timeout_s: int = 12) -> None:
    if not file_name:
        return
    clean_name = str(file_name or "").lstrip("/")
    url = f"{GEMINI_REST_BASE_URL}/v1beta/{clean_name}"
    try:
        _get_http_session().delete(url, headers={"x-goog-api-key": api_key}, timeout=timeout_s)
    except Exception:
        pass


def run_gemini_key_health_and_project_audit(
    run_live_ping: bool = True,
    run_project_probe: bool = True,
) -> dict[str, Any]:
    """
    Safely audits every configured Gemini key from Streamlit Secrets without EVER returning raw keys.
    Checks /v1beta/models auth, optional 4-token ping, and optional Files API project clustering.
    """
    snap = refresh_provider_registry_from_secrets()
    raw_keys = list(snap.get("gemini_keys") or [])
    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    if not raw_keys:
        return {
            "ok": False,
            "total_keys": 0,
            "valid_keys": 0,
            "unique_projects": 0,
            "shared_project_groups": [],
            "rows": [],
            "summary_ar": "⚪ لا توجد مفاتيح Gemini مضافة في Streamlit Secrets.",
            "checked_at": checked_at,
        }

    records: list[dict[str, Any]] = []
    valid_indices: list[int] = []
    sess = _get_http_session()

    for idx, key in enumerate(raw_keys, start=1):
        kfp = _fingerprint_key(key)
        rec: dict[str, Any] = {
            "provider": "Gemini",
            "key_index": idx,
            "masked_key": _mask_secret(key),
            "key_fp": kfp,
            "auth_ok": False,
            "models_count": 0,
            "flash_models": 0,
            "ping_badge": "⚪ Skipped",
            "ping_status": "SKIP",
            "ping_model": "",
            "latency_s": 0.0,
            "project_group": None,
            "project_label": "—",
            "notes": "",
        }

        try:
            r_mod = sess.get(
                f"{GEMINI_REST_BASE_URL}/v1beta/models",
                headers={"x-goog-api-key": key},
                timeout=DISCOVERY_TIMEOUT_SECONDS,
            )
            if r_mod.status_code == 200:
                data = r_mod.json()
                flash_list = []
                for m in data.get("models", []):
                    cname = _normalize_gemini_model_name(str(m.get("name") or ""))
                    methods = m.get("supportedGenerationMethods") or []
                    if "generateContent" in methods and _is_gemini_eligible(cname, is_admin=False):
                        flash_list.append(cname)
                ranked_flash = _rank_gemini_models(flash_list, is_admin=False)
                rec["auth_ok"] = True
                rec["models_count"] = len(ranked_flash)
                rec["flash_models"] = len(ranked_flash)

                if run_live_ping:
                    lite_models = [m for m in ranked_flash if "lite" in m.lower()]
                    ping_model = lite_models[0] if lite_models else (ranked_flash[-1] if ranked_flash else "gemini-2.5-flash-lite")
                    rec["ping_model"] = ping_model
                    t0 = time.time()
                    try:
                        r_ping = sess.post(
                            f"{GEMINI_REST_BASE_URL}/v1beta/models/{ping_model}:generateContent",
                            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                            json={
                                "contents": [{"parts": [{"text": "Reply OK"}]}],
                                "generationConfig": {"maxOutputTokens": 4, "temperature": 0.0},
                            },
                            timeout=TEST_PER_CALL_TIMEOUT_SECONDS,
                        )
                        rec["latency_s"] = round(time.time() - t0, 2)
                        if r_ping.status_code == 200:
                            rec["ping_status"] = "OK"
                            rec["ping_badge"] = "🟢 Ready"
                            rec["notes"] = f"OK ({ping_model})"
                        elif r_ping.status_code == 429:
                            low_body = (r_ping.text or "").lower()
                            if "limit: 0" in low_body or '"limit":0' in low_body:
                                rec["ping_status"] = "ZERO_QUOTA"
                                rec["ping_badge"] = "🔴 Quota 0"
                                rec["notes"] = f"429 limit:0 ({ping_model})"
                            else:
                                rec["ping_status"] = "RATE_LIMIT"
                                rec["ping_badge"] = "⏳ 429 Limit"
                                rec["notes"] = f"429 RPM/RPD ({ping_model})"
                        elif r_ping.status_code == 503:
                            rec["ping_status"] = "503_BUSY"
                            rec["ping_badge"] = "🟠 503 Busy"
                            rec["notes"] = f"503 High Demand ({ping_model})"
                        elif r_ping.status_code in (401, 403):
                            rec["auth_ok"] = False
                            rec["ping_status"] = "DENIED"
                            rec["ping_badge"] = "🔑 Denied"
                            rec["notes"] = f"HTTP {r_ping.status_code} ({ping_model})"
                            _mark_key_auth_invalid(PROVIDER_GEMINI, kfp, f"Audit ping HTTP {r_ping.status_code}")
                        else:
                            rec["ping_status"] = f"HTTP_{r_ping.status_code}"
                            rec["ping_badge"] = f"⚠️ HTTP {r_ping.status_code}"
                            rec["notes"] = _scrub_keys_from_text((r_ping.text or "")[:100], raw_keys)
                    except Exception as exc:
                        rec["latency_s"] = round(time.time() - t0, 2)
                        rec["ping_status"] = "NET_ERR"
                        rec["ping_badge"] = "⚠️ Timeout/Net"
                        rec["notes"] = _scrub_keys_from_text(str(exc)[:100], raw_keys)
                else:
                    rec["ping_status"] = "AUTH_OK"
                    rec["ping_badge"] = "🟢 Auth OK"
                    rec["notes"] = f"{len(ranked_flash)} Flash models"

                if rec["auth_ok"]:
                    _clear_key_auth_invalid(PROVIDER_GEMINI, kfp)
                    valid_indices.append(idx - 1)
            else:
                rec["ping_status"] = "INVALID"
                rec["ping_badge"] = "🔑 Invalid Key"
                rec["notes"] = f"HTTP {r_mod.status_code} on /models"
                if r_mod.status_code in (401, 403):
                    _mark_key_auth_invalid(PROVIDER_GEMINI, kfp, f"Audit /models HTTP {r_mod.status_code}")
        except Exception as exc:
            rec["ping_status"] = "NET_ERR"
            rec["ping_badge"] = "⚠️ Network Err"
            rec["notes"] = _scrub_keys_from_text(str(exc)[:100], raw_keys)

        records.append(rec)

    if run_project_probe and valid_indices:
        next_group = 1
        for i in valid_indices:
            if records[i]["project_group"] is not None:
                continue
            gid = next_group
            next_group += 1
            records[i]["project_group"] = gid
            records[i]["project_label"] = f"Project #{gid}"

            remaining = [j for j in valid_indices if j > i and records[j]["project_group"] is None]
            if not remaining:
                continue

            probe_file, probe_err = _audit_upload_probe_file(raw_keys[i])
            if probe_err:
                prev_note = records[i]["notes"]
                records[i]["notes"] = f"{prev_note} | {probe_err}".strip(" |")
                continue

            try:
                for j in remaining:
                    same_proj, code = _audit_can_read_probe_file(raw_keys[j], probe_file)
                    if same_proj:
                        records[j]["project_group"] = gid
                        records[j]["project_label"] = f"Project #{gid} ⚠️ مشترك"
                        prev_note = records[j]["notes"]
                        share_note = f"يشترك بنفس المشروع مع Key #{records[i]['key_index']} (HTTP {code})"
                        records[j]["notes"] = f"{prev_note} | {share_note}".strip(" |")
            finally:
                _audit_delete_probe_file(raw_keys[i], probe_file)

    grouped: dict[int, list[int]] = {}
    for rec in records:
        pg = rec.get("project_group")
        if pg is not None:
            grouped.setdefault(pg, []).append(rec["key_index"])

    shared_groups = [
        {"project_group": pg, "key_indices": idxs}
        for pg, idxs in sorted(grouped.items())
        if len(idxs) > 1
    ]
    shared_pg_ids = {g["project_group"] for g in shared_groups}
    for rec in records:
        if rec.get("project_group") in shared_pg_ids and "⚠️" not in rec["project_label"]:
            rec["project_label"] = f"Project #{rec['project_group']} ⚠️ مشترك"

    total_keys = len(records)
    valid_keys = len(valid_indices)
    unique_projects = len(grouped) if run_project_probe else valid_keys

    if valid_keys == 0:
        summary_ar = "🔑 لا يوجد أي مفتاح Gemini صالح حالياً — يرجى مراجعة المفاتيح في Streamlit Secrets."
    elif shared_groups:
        details = " ، ".join(
            f"Project #{g['project_group']} ({', '.join(f'Key #{x}' for x in g['key_indices'])})"
            for g in shared_groups
        )
        summary_ar = (
            f"⚠️ تم اكتشاف {unique_projects} مشاريع مستقلة فقط من أصل {total_keys} مفاتيح Gemini — "
            f"توجد مفاتيح مشتركة بنفس الحصة: {details}."
        )
    elif valid_keys < total_keys:
        summary_ar = (
            f"⚠️ {valid_keys} من أصل {total_keys} مفاتيح Gemini صالحة ({unique_projects} مشاريع مستقلة) — "
            "يوجد مفتاح واحد أو أكثر غير صالح."
        )
    else:
        summary_ar = (
            f"✅ ممتاز! جميع مفاتيح Gemini ({total_keys}/{total_keys}) صالحة وتعمل على "
            f"{unique_projects} مشاريع Google Cloud مستقلة تماماً (حصص منفصلة 100%)."
        )

    return {
        "ok": (valid_keys == total_keys) and (not shared_groups) and (total_keys > 0),
        "total_keys": total_keys,
        "valid_keys": valid_keys,
        "unique_projects": unique_projects,
        "shared_project_groups": shared_groups,
        "rows": records,
        "summary_ar": summary_ar,
        "checked_at": checked_at,
    }


def run_all_providers_key_audit(
    run_live_ping: bool = True,
    run_project_probe: bool = True,
) -> dict[str, Any]:
    """
    Unified safe audit across Gemini (with shared-project probe), Groq, and Cloudflare accounts.
    Returns ONLY masked credentials, SHA-256 fingerprints, model counts, latency, and health badges.
    """
    snap = refresh_provider_registry_from_secrets()
    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    sess = _get_http_session()

    # 1. Gemini audit
    gemini_audit = run_gemini_key_health_and_project_audit(
        run_live_ping=run_live_ping,
        run_project_probe=run_project_probe,
    )
    all_rows: list[dict[str, Any]] = list(gemini_audit.get("rows") or [])

    # 2. Groq keys audit
    groq_keys = list(snap.get("groq_keys") or [])
    groq_valid = 0
    for idx, gkey in enumerate(groq_keys, start=1):
        kfp = _fingerprint_key(gkey)
        rec: dict[str, Any] = {
            "provider": "Groq",
            "key_index": idx,
            "masked_key": _mask_secret(gkey),
            "key_fp": kfp,
            "auth_ok": False,
            "models_count": 0,
            "ping_badge": "⚪ Skipped",
            "ping_status": "SKIP",
            "ping_model": "",
            "latency_s": 0.0,
            "project_group": None,
            "project_label": f"Groq Account #{idx}",
            "notes": "",
        }
        try:
            r_mod = sess.get(
                _sanitize_url(GROQ_BASE_URL) + "/models",
                headers={"Authorization": f"Bearer {gkey}"},
                timeout=DISCOVERY_TIMEOUT_SECONDS,
            )
            if r_mod.status_code == 200:
                items = (r_mod.json() or {}).get("data") or []
                eligible = [
                    str(it.get("id") or "").strip()
                    for it in items
                    if isinstance(it, dict) and it.get("active") is not False and _is_groq_eligible(str(it.get("id") or ""))
                ]
                ranked = _rank_groq_models(eligible)
                rec["auth_ok"] = True
                rec["models_count"] = len(ranked)

                if run_live_ping:
                    fast_cands = [m for m in ranked if "20b" in m.lower() or "qwen3.8" in m.lower()]
                    ping_model = fast_cands[0] if fast_cands else (ranked[0] if ranked else GROQ_FALLBACK_MODELS[0])
                    rec["ping_model"] = ping_model
                    payload: dict[str, Any] = {
                        "model": ping_model,
                        "messages": [{"role": "user", "content": "Reply OK"}],
                        "max_tokens": 8,
                        "temperature": 0.0,
                    }
                    if "qwen" in ping_model.lower():
                        payload["reasoning_effort"] = "none"
                    elif "gpt-oss" in ping_model.lower():
                        payload["reasoning_effort"] = "low"
                        payload["include_reasoning"] = False
                    t0 = time.time()
                    r_ping = sess.post(
                        _sanitize_url(GROQ_BASE_URL) + "/chat/completions",
                        headers={"Authorization": f"Bearer {gkey}", "Content-Type": "application/json"},
                        json=payload,
                        timeout=TEST_PER_CALL_TIMEOUT_SECONDS,
                    )
                    rec["latency_s"] = round(time.time() - t0, 2)
                    if r_ping.status_code == 200:
                        rec["ping_status"] = "OK"
                        rec["ping_badge"] = "🟢 Ready"
                        rec["notes"] = f"OK ({ping_model})"
                    elif r_ping.status_code == 429:
                        rec["ping_status"] = "RATE_LIMIT"
                        rec["ping_badge"] = "⏳ 429 Limit"
                        rec["notes"] = f"429 TPM/RPD ({ping_model})"
                    elif r_ping.status_code in (401, 403):
                        rec["auth_ok"] = False
                        rec["ping_status"] = "DENIED"
                        rec["ping_badge"] = "🔑 Denied"
                        rec["notes"] = f"HTTP {r_ping.status_code}"
                        _mark_key_auth_invalid(PROVIDER_GROQ, kfp, f"Audit ping HTTP {r_ping.status_code}")
                    else:
                        rec["ping_status"] = f"HTTP_{r_ping.status_code}"
                        rec["ping_badge"] = f"⚠️ HTTP {r_ping.status_code}"
                        rec["notes"] = _scrub_keys_from_text((r_ping.text or "")[:100], groq_keys)
                else:
                    rec["ping_status"] = "AUTH_OK"
                    rec["ping_badge"] = "🟢 Auth OK"
                    rec["notes"] = f"{len(ranked)} eligible models"

                if rec["auth_ok"]:
                    _clear_key_auth_invalid(PROVIDER_GROQ, kfp)
                    groq_valid += 1
            else:
                rec["ping_status"] = "INVALID"
                rec["ping_badge"] = "🔑 Invalid Key"
                rec["notes"] = f"HTTP {r_mod.status_code} on /models"
                if r_mod.status_code in (401, 403):
                    _mark_key_auth_invalid(PROVIDER_GROQ, kfp, f"Audit /models HTTP {r_mod.status_code}")
        except Exception as exc:
            rec["ping_status"] = "NET_ERR"
            rec["ping_badge"] = "⚠️ Network Err"
            rec["notes"] = _scrub_keys_from_text(str(exc)[:100], groq_keys)
        all_rows.append(rec)

    # 3. Cloudflare accounts audit
    cf_accounts = list(snap.get("cloudflare_accounts") or [])
    cf_secrets = [x for a in cf_accounts for x in (a.get("account_id", ""), a.get("api_token", "")) if x]
    cf_valid = 0
    seen_cf_aids: dict[str, int] = {}
    for idx, acc in enumerate(cf_accounts, start=1):
        aid = _sanitize_cf_account_id(acc.get("account_id", ""))
        tok = str(acc.get("api_token", "") or "").strip()
        kfp = _fingerprint_key(f"{aid}:{tok}")
        shared_idx = seen_cf_aids.get(aid)
        if shared_idx is None:
            seen_cf_aids[aid] = idx
            acct_label = f"CF Account #{idx}"
        else:
            acct_label = f"CF Account #{shared_idx} ⚠️ مشترك"

        rec = {
            "provider": "Cloudflare",
            "key_index": idx,
            "masked_key": f"{_mask_secret(aid)} / {_mask_secret(tok)}",
            "key_fp": kfp,
            "auth_ok": False,
            "models_count": 0,
            "ping_badge": "⚪ Skipped",
            "ping_status": "SKIP",
            "ping_model": "",
            "latency_s": 0.0,
            "project_group": None,
            "project_label": acct_label,
            "notes": "",
        }
        try:
            search_url = _HTTPS_SCHEME + CLOUDFLARE_API_HOST + f"/client/v4/accounts/{aid}/ai/models/search"
            r_mod = sess.get(
                search_url,
                headers={"Authorization": f"Bearer {tok}"},
                params={
                    "task": "Text Generation",
                    "hide_experimental": "true",
                    "include_deprecated": "false",
                    "per_page": 100,
                },
                timeout=DISCOVERY_TIMEOUT_SECONDS,
            )
            if r_mod.status_code == 200:
                items = (r_mod.json() or {}).get("result") or []
                eligible = [
                    str(it.get("name") or "").strip()
                    for it in items
                    if isinstance(it, dict)
                    and _is_cloudflare_eligible(
                        str(it.get("name") or ""),
                        it.get("properties") if isinstance(it.get("properties"), list) else [],
                    )
                ]
                ranked = _rank_cloudflare_models(eligible)
                rec["auth_ok"] = True
                rec["models_count"] = len(ranked)

                if run_live_ping:
                    ping_model = ranked[0] if ranked else CLOUDFLARE_FALLBACK_MODELS[0]
                    rec["ping_model"] = ping_model
                    chat_url = _HTTPS_SCHEME + CLOUDFLARE_API_HOST + f"/client/v4/accounts/{aid}/ai/v1/chat/completions"
                    t0 = time.time()
                    r_ping = sess.post(
                        chat_url,
                        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                        json={
                            "model": ping_model,
                            "messages": [{"role": "user", "content": "Reply OK"}],
                            "max_tokens": 8,
                            "temperature": 0.0,
                        },
                        timeout=TEST_PER_CALL_TIMEOUT_SECONDS,
                    )
                    rec["latency_s"] = round(time.time() - t0, 2)
                    short_m = format_model_label(PROVIDER_CLOUDFLARE, ping_model).replace("[Cloudflare] ", "")
                    if r_ping.status_code == 200:
                        rec["ping_status"] = "OK"
                        rec["ping_badge"] = "🟢 Ready"
                        rec["notes"] = f"OK ({short_m})"
                    elif r_ping.status_code == 429:
                        rec["ping_status"] = "RATE_LIMIT"
                        rec["ping_badge"] = "🔴 Neurons/429"
                        rec["notes"] = f"429 Neurons ({short_m})"
                    elif r_ping.status_code == 410:
                        rec["ping_status"] = "DEPRECATED"
                        rec["ping_badge"] = "🟠 410 Gone"
                        rec["notes"] = f"410 Deprecated ({short_m})"
                    elif r_ping.status_code in (401, 403):
                        rec["auth_ok"] = False
                        rec["ping_status"] = "DENIED"
                        rec["ping_badge"] = "🔑 Denied"
                        rec["notes"] = f"HTTP {r_ping.status_code}"
                        _mark_key_auth_invalid(PROVIDER_CLOUDFLARE, kfp, f"Audit ping HTTP {r_ping.status_code}")
                    else:
                        rec["ping_status"] = f"HTTP_{r_ping.status_code}"
                        rec["ping_badge"] = f"⚠️ HTTP {r_ping.status_code}"
                        rec["notes"] = _scrub_keys_from_text((r_ping.text or "")[:100], cf_secrets)
                else:
                    rec["ping_status"] = "AUTH_OK"
                    rec["ping_badge"] = "🟢 Auth OK"
                    rec["notes"] = f"{len(ranked)} live text models"

                if rec["auth_ok"]:
                    _clear_key_auth_invalid(PROVIDER_CLOUDFLARE, kfp)
                    cf_valid += 1
            else:
                rec["ping_status"] = "INVALID"
                rec["ping_badge"] = "🔑 Invalid Token"
                rec["notes"] = f"HTTP {r_mod.status_code} on /ai/models/search"
                if r_mod.status_code in (401, 403):
                    _mark_key_auth_invalid(PROVIDER_CLOUDFLARE, kfp, f"Audit /ai/models/search HTTP {r_mod.status_code}")
        except Exception as exc:
            rec["ping_status"] = "NET_ERR"
            rec["ping_badge"] = "⚠️ Network Err"
            rec["notes"] = _scrub_keys_from_text(str(exc)[:100], cf_secrets)
        all_rows.append(rec)

    total_creds = len(all_rows)
    valid_creds = int(gemini_audit.get("valid_keys", 0)) + groq_valid + cf_valid
    unique_cf_accounts = len(seen_cf_aids)
    total_independent_pools = int(gemini_audit.get("unique_projects", 0)) + groq_valid + unique_cf_accounts
    has_shared_gemini = bool(gemini_audit.get("shared_project_groups"))
    has_shared_cf = unique_cf_accounts < len(cf_accounts)

    all_ok = (total_creds > 0) and (valid_creds == total_creds) and (not has_shared_gemini) and (not has_shared_cf)
    if all_ok:
        summary_ar = (
            f"✅ ممتاز! جميع المفاتيح والحسابات ({valid_creds}/{total_creds}) صالحة وتعمل على "
            f"{total_independent_pools} حصص مستقلة (Gemini: {gemini_audit.get('unique_projects', 0)} مشاريع | "
            f"Groq: {groq_valid} | Cloudflare: {unique_cf_accounts})."
        )
    else:
        parts = [gemini_audit.get("summary_ar", "")]
        if groq_keys and groq_valid < len(groq_keys):
            parts.append(f"⚠️ Groq: {groq_valid}/{len(groq_keys)} مفاتيح صالحة.")
        if cf_accounts and (cf_valid < len(cf_accounts) or has_shared_cf):
            parts.append(f"⚠️ Cloudflare: {cf_valid}/{len(cf_accounts)} صالحة ({unique_cf_accounts} حسابات مستقلة).")
        summary_ar = " ".join(p for p in parts if p)

    return {
        "ok": all_ok,
        "total_keys": total_creds,
        "valid_keys": valid_creds,
        "unique_pools": total_independent_pools,
        "gemini_unique_projects": int(gemini_audit.get("unique_projects", 0)),
        "groq_valid_keys": groq_valid,
        "cloudflare_unique_accounts": unique_cf_accounts,
        "shared_gemini_groups": gemini_audit.get("shared_project_groups") or [],
        "rows": all_rows,
        "summary_ar": summary_ar,
        "checked_at": checked_at,
    }


def test_single_provider_sample(
    provider_id: str,
    sample_en: str,
    system_instruction: str,
    schema_type: Type[BaseModel],
    glossary_block: str = "None for this excerpt.",
) -> dict[str, Any]:
    """Runs a direct live smoke test against ONE specific provider with fast failover across models."""
    pid = str(provider_id or "").strip().lower()
    t0 = time.time()
    errs: list[str] = []
    static_prefix = f"<glossary>\n{glossary_block}\n</glossary>"
    user_content = f"Translate the following English block completely into natural Arabic:\n\n<source>\n{sample_en}\n</source>"

    try:
        parsed, model_label, _ = call_structured_ai(
            role="pass1",
            schema_type=schema_type,
            system_instruction=system_instruction,
            static_prefix=static_prefix,
            user_content=user_content,
            temperature=0.1,
            pinned_provider=pid,
            enforce_arabic_purity=True,
            max_hops=5,
            max_wall_seconds=60.0,
            per_call_timeout_s=TEST_PER_CALL_TIMEOUT_SECONDS,
            error_sink=errs,
        )
        elapsed = round(time.time() - t0, 2)
        ar_txt = str(parsed.get("arabic_translation", "") or "").strip()
        pure_ok, pure_reason = check_arabic_purity(parsed)
        return {
            "ok": bool(ar_txt),
            "provider_id": pid,
            "model_label": model_label,
            "elapsed": elapsed,
            "arabic": ar_txt,
            "purity_ok": pure_ok,
            "purity_note": "Passed" if pure_ok else pure_reason,
            "error": "" if ar_txt else "Empty Arabic output",
        }
    except Exception as exc:
        elapsed = round(time.time() - t0, 2)
        return {
            "ok": False,
            "provider_id": pid,
            "model_label": format_model_label(pid, ""),
            "elapsed": elapsed,
            "arabic": "",
            "purity_ok": False,
            "purity_note": "Failed",
            "error": errs[-1] if errs else str(exc),
        }
