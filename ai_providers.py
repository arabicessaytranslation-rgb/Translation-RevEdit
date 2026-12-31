from datetime import datetime, timezone
import hashlib
import json
import re
import threading
import time
from typing import Any, Optional, Type

from pydantic import BaseModel
import requests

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
    """Raised when Arabic output leaks CJK/Cyrillic, <think> tags, raw **, or untranslated English."""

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

# Timing & limits (per-call timeouts stay well below wall-clock cap so failover always runs)
DEFAULT_PER_CALL_TIMEOUT_SECONDS = 40.0
TEST_PER_CALL_TIMEOUT_SECONDS = 22.0
DISCOVERY_TIMEOUT_SECONDS = 15
DISCOVERY_TTL_SECONDS = 3600
MODEL_QUARANTINE_SECONDS = 2700  # 45 minutes
DEFAULT_RPM_COOLDOWN_SECONDS = 60
DEFAULT_503_COOLDOWN_SECONDS = 120  # 2-minute model-wide bypass during Google/provider 503 spikes
DEFAULT_RPD_COOLDOWN_SECONDS = 18000  # 5 hours
MAX_CONSECUTIVE_429_BEFORE_RPD = 3
MAX_CONSECUTIVE_SCHEMA_FAILURES = 3
BUCKET_LOCK_POLL_MAX_SECONDS = 12.0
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
_GEMINI_LEGACY_VERSION_RE = re.compile(r"(?:^|[-_])(?:1\.0|1\.5|2\.0)(?:\$|[-_])")
_GEMINI_VERSION_RE = re.compile(r"gemini-(\d+)(?:\.(\d+))?")
_DATED_VARIANT_RE = re.compile(r"(?:-\d{3,}\$|-\d{2}-\d{4}$\vert{}-\d{4}-\d{2}-\d{2}$)")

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
_TINY_MODEL_SIZE_RE = re.compile(r"(?:^|[-_/])(?:0\.5|1|1\.5|2|3|4|7|8|9|11|12|13)b(?:\$|[-_/])", re.IGNORECASE)

GROQ_FALLBACK_MODELS = [
    "qwen/qwen3-32b",
    "openai/gpt-oss-120b",
    "llama-3.3-70b-versatile",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "moonshotai/kimi-k2-instruct",
]

# Cloudflare Workers AI curated Neuron-efficient Arabic-strong models (Tier 3 Overflow)
CLOUDFLARE_CURATED_MODELS = [
    "@cf/mistralai/mistral-small-3.1-24b-instruct",
    "@cf/google/gemma-4-26b-a4b-it",
    "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    "@cf/qwen/qwen3-30b-a3b-fp8",
]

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
_UNCLOSED_THINK_RE = re.compile(r"<think>.*\$", re.DOTALL | re.IGNORECASE)
_FOREIGN_SCRIPT_RE = re.compile(r"[\u4E00-\u9FFF\u3040-\u30FF\uAC00-\uD7AF\u0400-\u04FF]")
_LATIN_CLAUSE_RE = re.compile(r"[A-Za-z]+(?:\s+[A-Za-z]+){2,}")
_URL_OR_EMAIL_RE = re.compile(r"https?://\S+|www\.\S+|\S+@\S+")
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)", re.IGNORECASE)
_MD_LINK_PREFIX_RE = re.compile(r"^\[([^\]]+)\]\(([^)]+)\)")

# Error classification signatures (Failure Mitigation #9)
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
    "exceeded your current quota",
    "quota exceeded for metric",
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
_RPM_ERROR_KEYWORDS = (
    "429",
    "502",
    "504",
    "500",
    "deadline_exceeded",
    "deadline expired",
    "rate limit",
    "rate_limit",
    "too many requests",
    "resource_exhausted",
    "tokens per minute",
    "requests per minute",
    "timeout",
    "timed out",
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
# 3. THREAD-SAFE GLOBAL STATE & SECRETS SNAPSHOT
# ==========================================
_REGISTRY_LOCK = threading.Lock()
_SECRETS_SNAPSHOT: dict[str, Any] = {
    "initialized": False,
    "gemini_keys": [],
    "gemini_active_model": "",
    "gemini_admin_model": "",
    "groq_keys": [],
    "cloudflare_accounts": [],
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


def _normalize_gemini_model_name(name: str) -> str:
    return (name or "").replace("models/", "").strip()


def format_model_label(provider_id: str, model_name: str) -> str:
    """Returns clean display attribution like '[Groq] llama-3.3-70b-versatile'."""
    pid = str(provider_id or "").strip().lower()
    with _REGISTRY_LOCK:
        custom_meta = _SECRETS_SNAPSHOT["custom_providers"].get(pid)
    if custom_meta:
        disp = custom_meta.get("label") or pid.title()
    else:
        disp = PROVIDER_DISPLAY_NAMES.get(pid, pid.title() or "AI")
    clean_m = str(model_name or "").strip()
    if pid == PROVIDER_CLOUDFLARE and clean_m.startswith("@cf/"):
        parts = clean_m.split("/")
        if len(parts) >= 3:
            clean_m = parts[-1]
    elif pid == PROVIDER_GEMINI:
        clean_m = _normalize_gemini_model_name(clean_m)
    return f"[{disp}] {clean_m}" if clean_m else f"[{disp}]"


def _model_family_signature(provider_id: str, model_name: str) -> str:
    """Produces a normalized signature so Pass 2 avoids the exact model that generated Pass 1."""
    clean = str(model_name or "").strip().lower()
    if clean.startswith("@cf/"):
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
        """Merges PLURAL list/csv + SINGULAR + numbered keys (e.g., GEMINI_API_KEY_2, _3) seamlessly."""
        collected: list[str] = []
        collected.extend(_parse_key_list(_sget(plural_name)))
        collected.extend(_parse_key_list(_sget(singular_name)))
        for idx in range(1, 11):
            collected.extend(_parse_key_list(_sget(f"{singular_name}_{idx}")))
        return list(dict.fromkeys(collected))

    gemini_keys = _collect_multi_keys("GEMINI_API_KEYS", "GEMINI_API_KEY")
    groq_keys = _collect_multi_keys("GROQ_API_KEYS", "GROQ_API_KEY")

    cf_ids = [_sanitize_cf_account_id(x) for x in _parse_key_list(_sget("CLOUDFLARE_ACCOUNT_ID"))]
    if not cf_ids:
        cf_ids = [_sanitize_cf_account_id(x) for x in _parse_key_list(_sget("CLOUDFLARE_ACCOUNT_IDS"))]
    cf_ids = [x for x in cf_ids if x]

    cf_tokens = _parse_key_list(_sget("CLOUDFLARE_API_TOKEN"))
    if not cf_tokens:
        cf_tokens = _parse_key_list(_sget("CLOUDFLARE_API_TOKENS"))

    cf_accounts = []
    if cf_ids and cf_tokens:
        if len(cf_ids) == len(cf_tokens):
            for aid, tok in zip(cf_ids, cf_tokens):
                cf_accounts.append({"account_id": aid, "api_token": tok})
        else:
            for tok in cf_tokens:
                cf_accounts.append({"account_id": cf_ids[0], "api_token": tok})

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

    with _REGISTRY_LOCK:
        _SECRETS_SNAPSHOT.update({
            "initialized": True,
            "gemini_keys": gemini_keys,
            "gemini_active_model": gemini_active_model,
            "gemini_admin_model": gemini_admin_model,
            "groq_keys": groq_keys,
            "cloudflare_accounts": cf_accounts,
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
) -> None:
    pid, _, model_name = bucket_key
    now = time.time()
    with _STATE_LOCK:
        b_st = _ensure_bucket_state_locked(bucket_key)
        pt = _ensure_provider_telemetry_locked(pid)
        mt = _ensure_model_telemetry_locked(pid, model_name)

        if count_as_429:
            b_st["consecutive_429"] = int(b_st.get("consecutive_429", 0)) + 1

        escalated_rpd = is_rpd or (int(b_st.get("consecutive_429", 0)) >= MAX_CONSECUTIVE_429_BEFORE_RPD)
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
        mt = _ensure_model_telemetry_locked(pid, model_
