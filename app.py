import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
import difflib
from email.message import EmailMessage
import gc
import json
import queue
import re
import smtplib
import threading
import time
from google.oauth2 import service_account
from googleapiclient.discovery import build
import pandas as pd
from pydantic import BaseModel, Field
import requests
import streamlit as st
import streamlit.components.v1 as components

# --- Google GenAI SDK ---
try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except ImportError:
    GENAI_AVAILABLE = False

# ==========================================
# 1. CONFIGURATION, SECRETS & CUSTOM CSS
# ==========================================
st.set_page_config(
    page_title="Arabic Essay Service Coordinator Hub",
    layout="wide",
    initial_sidebar_state="collapsed",
)

def apply_custom_css():
    st.markdown(
        """
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700&family=Inter:wght@400;500;600;700&display=swap');
        
        html, body, [class*="css"] { font-family: 'Inter', sans-serif; }
        
        textarea {
            font-family: 'Cairo', 'Inter', sans-serif !important;
            font-size: 16px !important;
            line-height: 1.6 !important;
            border-radius: 8px !important;
        }
        
        button[kind="primary"] {
            background-color: #10B981 !important;
            border-color: #10B981 !important;
            color: white !important;
            font-size: 16px !important;
            font-weight: 600 !important;
            border-radius: 8px !important;
            padding: 0.5rem 1rem !important;
            transition: all 0.2s ease-in-out !important;
        }
        button[kind="primary"]:hover {
            background-color: #059669 !important;
            border-color: #059669 !important;
            transform: translateY(-2px);
        }

        .task-card {
            background-color: #F8FAFC;
            border: 1px solid #E2E8F0;
            padding: 20px;
            border-radius: 10px;
            margin-bottom: 15px;
            border-left: 5px solid #3B82F6;
        }
        
        div[data-testid="stAlert"]:has(p:contains("CRITICAL STEP")) {
            background-color: #FEF2F2 !important;
            border: 1px solid #F87171 !important;
            color: #991B1B !important;
            border-radius: 8px !important;
        }
        
        .reading-mode {
            font-family: 'Cairo', sans-serif;
            font-size: 22px;
            line-height: 2.2;
            text-align: justify;
            direction: rtl;
            background-color: #ffffff !important;
            color: #0f172a !important;
            padding: 30px;
            border-radius: 10px;
            box-shadow: 0 4px 6px rgba(0,0,0,0.05);
            border: 1px solid #e0e0e0;
        }

        .sticky-recorder {
            position: sticky;
            top: 2rem;
            z-index: 999;
            background-color: #f8fafc;
            padding: 15px;
            border-radius: 10px;
            border: 1px solid #e2e8f0;
            box-shadow: 0 4px 6px rgba(0,0,0,0.05);
            margin-bottom: 20px;
        }
    </style>
    """,
        unsafe_allow_html=True,
    )

apply_custom_css()

# --- Prevent Accidental Refresh / Back Button Data Loss ---
components.html(
    """
    <script>
    window.parent.addEventListener('beforeunload', function (e) {
        e.preventDefault();
        e.returnValue = '';
    });
    </script>
    """,
    height=0,
    width=0,
)

GLOSSARY_SPREADSHEET_ID = "1oc4TCY_iK9R7mBiXgb5rKWssjmrQywYg6UpOBXx8pUQ"
GLOSSARY_RANGE = "'المصطلحات'!A:D"
GLOSSARY_DATA_RANGE = "'المصطلحات'!C:D"
SESSIONS_RANGE = "'Sessions'!A:Z"
VOLUNTEERS_RANGE = "'Volunteers'!A:D"
ASSIGNMENTS_RANGE = "'Assignments'!A:K"

LOCK_TIMEOUT_SECONDS = 14400
ADMIN_REFRESH_COOLDOWN_SECONDS = 600

STATUS_TRANS_ASSIGNED = "Translation Assigned"
STATUS_TRANS_STARTED = "Translation Started"
STATUS_TRANS_COMPLETED = "Translation Completed"
STATUS_REV_ASSIGNED = "Reviewer Assigned"
STATUS_REV_STARTED = "Reviewer Started"
STATUS_REV_COMPLETED = "Reviewer Completed"
STATUS_REC_PENDING = "Pending Audio Recorder"
STATUS_REC_ASSIGNED = "Recording Assigned"
STATUS_REC_STARTED = "Recording Started"
STATUS_REC_COMPLETED = "Recording Completed"
STATUS_SUBMITTED = "Submitted to Client"

ALL_STATUSES = [
    STATUS_TRANS_ASSIGNED, STATUS_TRANS_STARTED, STATUS_TRANS_COMPLETED,
    STATUS_REV_ASSIGNED, STATUS_REV_STARTED, STATUS_REV_COMPLETED,
    STATUS_REC_PENDING, STATUS_REC_ASSIGNED, STATUS_REC_STARTED,
    STATUS_REC_COMPLETED, STATUS_SUBMITTED
]

ADMIN_STAGES = [
    STATUS_TRANS_ASSIGNED,
    STATUS_REV_ASSIGNED,
    STATUS_REC_PENDING,
    STATUS_REC_ASSIGNED,
    STATUS_REC_COMPLETED,
    STATUS_SUBMITTED,
]

# Word-budget batching settings
TARGET_TRANS_WORDS = 1200
MAX_TRANS_PARAS = 20
TARGET_REVIEW_WORDS = 700
MAX_REVIEW_PARAS = 10

MAX_RETRIES_PER_MODEL = 3
BASE_BACKOFF_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 15.0
RETRYABLE_KEYWORDS = ("503", "500", "high demand", "429", "timeout", "quota", "resource_exhausted")

# Thread-safe cache of models that reject thinking_config so we never repeat a 400 error
_THINKING_LOCK = threading.Lock()
_MODELS_NO_THINKING = set()

# ==========================================
# 2. GOOGLE SERVICES & SYSTEM EMAILS
# ==========================================
def get_google_services():
    try:
        creds_dict = dict(st.secrets["gcp_service_account"])
        credentials = service_account.Credentials.from_service_account_info(
            creds_dict,
            scopes=[
                "https://www.googleapis.com/auth/documents",
                "https://www.googleapis.com/auth/drive",
                "https://www.googleapis.com/auth/spreadsheets",
            ],
        )
        return (
            build("docs", "v1", credentials=credentials, cache_discovery=False),
            build("drive", "v3", credentials=credentials, cache_discovery=False),
            build("sheets", "v4", credentials=credentials, cache_discovery=False),
        )
    except Exception as e:
        st.error(f"Google Auth Error: {e}")
        return None, None, None

docs_service, drive_service, sheets_service = get_google_services()

def parse_sheet_date(d_str):
    if not d_str:
        return None
    today = datetime.today().date()
    try:
        parsed = datetime.strptime(f"{d_str} {today.year}", "%b %d %Y").date()
        if (parsed - today).days < -180:
            parsed = parsed.replace(year=today.year + 1)
        elif (parsed - today).days > 180:
            parsed = parsed.replace(year=today.year - 1)
        return parsed
    except Exception:
        return None

def get_phase_from_status(status):
    if status in [STATUS_TRANS_ASSIGNED, STATUS_TRANS_STARTED]:
        return "Translation"
    if status in [STATUS_TRANS_COMPLETED, STATUS_REV_ASSIGNED, STATUS_REV_STARTED]:
        return "Review"
    if status in [STATUS_REC_PENDING, STATUS_REC_ASSIGNED, STATUS_REC_STARTED]:
        return "Recording"
    return None

def is_task_overdue(task):
    status = task.get("status", "")
    phase = get_phase_from_status(status)
    due_str = ""
    if phase == "Translation":
        due_str = task.get("t_due", "")
    elif phase == "Review":
        due_str = task.get("r_due", "")
    elif phase == "Recording":
        due_str = task.get("rec_due", "")

    due_date = parse_sheet_date(due_str)
    if due_date and due_date < datetime.today().date():
        return True
    return False

def admin_force_unlock(doc_id):
    try:
        res = sheets_service.spreadsheets().values().get(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=SESSIONS_RANGE
        ).execute()
        for index, row in enumerate(res.get("values", [])):
            if index == 0:
                continue
            if len(row) > 0 and row[0].strip() == doc_id:
                sheets_service.spreadsheets().values().update(
                    spreadsheetId=GLOSSARY_SPREADSHEET_ID,
                    range=f"'Sessions'!B{index + 1}:C{index + 1}",
                    valueInputOption="USER_ENTERED",
                    body={"values": [["", ""]]}
                ).execute()
    except Exception:
        pass

def send_system_email(to_email, subject, body):
    if not to_email:
        return
    try:
        msg = EmailMessage()
        msg.set_content(body)
        msg["Subject"] = subject
        msg["From"] = st.secrets.get("SMTP_EMAIL", "admin@localhost")
        msg["To"] = to_email
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(st.secrets.get("SMTP_EMAIL"), st.secrets.get("SMTP_PASSWORD"))
            server.send_message(msg)
    except Exception as e:
        print(f"Failed to send email to {to_email}: {e}")

def send_bulk_system_emails(messages):
    if not messages:
        return
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(st.secrets.get("SMTP_EMAIL"), st.secrets.get("SMTP_PASSWORD"))
            for m in messages:
                if not m.get("to"):
                    continue
                msg = EmailMessage()
                msg.set_content(m["body"])
                msg["Subject"] = m["subject"]
                msg["From"] = st.secrets.get("SMTP_EMAIL", "admin@localhost")
                msg["To"] = m["to"]
                server.send_message(msg)
    except Exception as e:
        print(f"Bulk email failed: {e}")

def format_cancellation_email(target_email, doc_name, role):
    subject = f"⚪ Task Reassigned: {doc_name}"
    body = f"Hello,\n\nYou have been unassigned from the {role} phase for '{doc_name}'.\n\nThis task has been routed to another volunteer, and you no longer need to work on it. Thank you for your continued dedication!"
    return {"to": target_email, "subject": subject, "body": body}

def format_role_notification_email(target_email, doc_name, doc_id, role, t_name, r_name, rec_name, due_date=""):
    portal_url = st.secrets.get("PORTAL_URL", "https://your-app-url.streamlit.app")
    t_disp = t_name if t_name else "AI Bypass"
    r_disp = r_name if r_name else "To Be Assigned"
    rec_disp = rec_name if rec_name else "To Be Assigned (Pending Gender Match)"

    due_text = f"\n⏰ Your Phase Deadline: {due_date}\n" if due_date else ""

    subject = f"🟢 New {role} Task: {doc_name}"
    body = f"""Hello,

The text for '{doc_name}' is ready for your phase: {role}.
{due_text}
📋 Team Roster for this Article:
- Translator: {t_disp}
- Editor: {r_disp}
- Audio Recorder: {rec_disp}

🔗 Quick Links:
- Open the Portal to start working: {portal_url}
- View the Original Google Doc: https://docs.google.com/document/d/{doc_id}/edit
"""
    return {"to": target_email, "subject": subject, "body": body}

def fetch_volunteers():
    try:
        res = sheets_service.spreadsheets().values().get(spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=VOLUNTEERS_RANGE).execute()
        rows = res.get("values", [])
        volunteers = {}
        if len(rows) > 1:
            for r in rows[1:]:
                if len(r) >= 4:
                    email, name, role, status = r[0].strip().lower(), r[1], r[2].lower(), r[3]
                    volunteers[email] = {"name": name, "role": role, "status": status}
        return volunteers
    except Exception:
        return {}

def overwrite_sheet_data(range_name, data_matrix):
    sheets_service.spreadsheets().values().clear(spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=range_name).execute()
    sheets_service.spreadsheets().values().update(
        spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=range_name,
        valueInputOption="USER_ENTERED", body={"values": data_matrix}
    ).execute()

def fetch_assignments():
    try:
        res = sheets_service.spreadsheets().values().get(spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=ASSIGNMENTS_RANGE).execute()
        rows = res.get("values", [])
        assignments = []
        if len(rows) > 1:
            for idx, r in enumerate(rows[1:]):
                r.extend([""] * (11 - len(r)))
                assignments.append({
                    "row_index": idx + 2,
                    "doc_id": r[0].strip(),
                    "doc_name": r[1],
                    "translator": r[2].lower().strip(),
                    "reviewer": r[3].lower().strip(),
                    "recorder": r[4].strip() if r[4].strip().upper() == "SKIP_AUDIO" else r[4].lower().strip(),
                    "status": r[5],
                    "final_due": r[6],
                    "audio_link": r[7],
                    "t_due": r[8],
                    "r_due": r[9],
                    "rec_due": r[10]
                })
        return assignments
    except Exception:
        return []

def assign_task_to_sheet(doc_id, doc_name, t_email, r_email, rec_email, status, final_due, t_due="", r_due="", rec_due="", audio_link=""):
    assignments = fetch_assignments()
    row_idx = None
    existing_audio = ""
    for row in assignments:
        if row.get("doc_id") == doc_id:
            row_idx = row.get("row_index")
            existing_audio = row.get("audio_link", "")
            break

    final_audio = audio_link if audio_link else existing_audio
    body = {"values": [[doc_id, doc_name, t_email, r_email, rec_email, status, final_due, final_audio, t_due, r_due, rec_due]]}
    if row_idx:
        range_name = f"'Assignments'!A{row_idx}:K{row_idx}"
        sheets_service.spreadsheets().values().update(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=range_name,
            valueInputOption="USER_ENTERED", body=body,
        ).execute()
    else:
        range_name = "'Assignments'!A:K"
        sheets_service.spreadsheets().values().append(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=range_name,
            valueInputOption="USER_ENTERED", insertDataOption="INSERT_ROWS", body=body,
        ).execute()

def update_assignment_status(doc_id, new_status):
    assignments = fetch_assignments()
    for task in assignments:
        if task.get("doc_id") == doc_id:
            range_name = f"'Assignments'!F{task.get('row_index')}"
            sheets_service.spreadsheets().values().update(
                spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=range_name,
                valueInputOption="USER_ENTERED", body={"values": [[new_status]]},
            ).execute()
            break

def update_assignment_roles(doc_id, t_email, r_email, rec_email):
    assignments = fetch_assignments()
    for task in assignments:
        if task.get("doc_id") == doc_id:
            range_name = f"'Assignments'!C{task.get('row_index')}:E{task.get('row_index')}"
            sheets_service.spreadsheets().values().update(
                spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=range_name,
                valueInputOption="USER_ENTERED", body={"values": [[t_email, r_email, rec_email]]},
            ).execute()
            break

def update_assignment_audio_link(doc_id, link):
    assignments = fetch_assignments()
    for task in assignments:
        if task.get("doc_id") == doc_id:
            range_name = f"'Assignments'!H{task.get('row_index')}"
            sheets_service.spreadsheets().values().update(
                spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=range_name,
                valueInputOption="USER_ENTERED", body={"values": [[link]]},
            ).execute()
            break

def extract_id_from_url(url):
    match_folder = re.search(r'folders/([a-zA-Z0-9-_]+)', url)
    if match_folder:
        return match_folder.group(1)
    match_file = re.search(r'd/([a-zA-Z0-9-_]+)', url)
    if match_file:
        return match_file.group(1)
    match_id = re.search(r'id=([a-zA-Z0-9-_]+)', url)
    if match_id:
        return match_id.group(1)
    return None


# ==========================================
# 3. AI ENGINE, MICRO-GLOSSARY, SESSIONS & DRIVE HANDLERS
# ==========================================
safety_settings = []
if GENAI_AVAILABLE:
    safety_settings = [
        types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_HARASSMENT, threshold=types.HarmBlockThreshold.BLOCK_NONE),
        types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH, threshold=types.HarmBlockThreshold.BLOCK_NONE),
        types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT, threshold=types.HarmBlockThreshold.BLOCK_NONE),
        types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT, threshold=types.HarmBlockThreshold.BLOCK_NONE),
    ]

def get_api_key_list():
    keys = st.secrets.get("GEMINI_API_KEYS")
    if isinstance(keys, str):
        return [k.strip() for k in keys.split(",") if k.strip()]
    elif isinstance(keys, list):
        return [str(k).strip() for k in keys]
    elif "GEMINI_API_KEY" in st.secrets:
        return [st.secrets["GEMINI_API_KEY"]]
    return []

def get_next_api_key():
    """Deterministic round-robin rotation across independent project API keys (main thread only)."""
    keys = get_api_key_list()
    if not keys:
        return None
    idx = st.session_state.get("gemini_key_cursor", 0) % len(keys)
    st.session_state["gemini_key_cursor"] = (idx + 1) % len(keys)
    return keys[idx]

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

@st.cache_resource(ttl=3600)
def get_fallback_models():
    secret_model = st.secrets.get("ACTIVE_MODEL", "").strip()
    discovered = []
    keys = get_api_key_list()
    client = genai.Client(api_key=keys[0]) if (GENAI_AVAILABLE and keys) else None
    if client is not None:
        try:
            for m in client.models.list():
                clean_name = m.name.replace("models/", "")
                if "flash" in clean_name.lower() and not any(tag in clean_name.lower() for tag in ["legacy", "embed", "imagen", "tts", "audio", "live"]):
                    discovered.append(clean_name)
            discovered.sort(reverse=True)
        except Exception:
            pass

    models = []
    if secret_model:
        models.append(secret_model)
    for m in discovered:
        if m not in models:
            models.append(m)
    if not models:
        models = ["gemini-2.5-flash", "gemini-1.5-flash"]
    return models

@st.cache_data(ttl=3600)
def fetch_glossary_pairs():
    """Returns list of (english_term, arabic_term) sorted longest-first for precise micro-glossary matching."""
    try:
        res = sheets_service.spreadsheets().values().get(spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=GLOSSARY_DATA_RANGE).execute()
        vals = res.get("values", [])
        pairs = []
        seen = set()
        for row in vals:
            if len(row) >= 2 and row[0].strip() and row[1].strip():
                en = row[0].strip()
                ar = row[1].strip()
                if en.lower() == "english":
                    continue
                key = en.lower()
                if key not in seen:
                    seen.add(key)
                    pairs.append((en, ar))
        pairs.sort(key=lambda x: len(x[0]), reverse=True)
        return pairs
    except Exception:
        return []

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

def is_segment_complete(seg):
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

def _looks_truncated(english_text: str, arabic_text: str) -> bool:
    """Length-ratio guard: flags long English paragraphs (>40 words) whose Arabic translation looks summarized."""
    en_words = len(re.findall(r"[a-zA-Z]+", english_text or ""))
    if en_words < 40:
        return False
    ar_words = len(re.findall(r"[\u0600-\u06FF]+", arabic_text or ""))
    return ar_words < int(en_words * 0.45)

def build_word_budget_batches(items, text_getter, max_words=TARGET_TRANS_WORDS, max_items=MAX_TRANS_PARAS):
    batches = []
    current_batch = []
    current_words = 0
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

def parse_session_payload(saved_json):
    """Backwards-compatible session parser supporting both tagged dicts and legacy lists."""
    if not saved_json:
        return "", []
    try:
        raw = json.loads(saved_json)
    except Exception:
        return "", []
    if isinstance(raw, dict) and isinstance(raw.get("segments"), list):
        return str(raw.get("mode", "")), raw.get("segments", [])
    if isinstance(raw, list):
        inferred_mode = ""
        if raw and isinstance(raw[0], dict):
            if "original_arabic" in raw[0] or "suggested_arabic" in raw[0]:
                inferred_mode = "Reviewer Mode"
            else:
                inferred_mode = "Translator Mode"
        return inferred_mode, raw
    return "", []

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

def fetch_sessions_map():
    """Fetches all rows from Sessions in a single API call."""
    sessions = {}
    try:
        res = sheets_service.spreadsheets().values().get(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=SESSIONS_RANGE
        ).execute()
        rows = res.get("values", [])
        for index, row in enumerate(rows):
            if index == 0:
                continue
            if len(row) > 0 and row[0].strip():
                doc_id = row[0].strip()
                locked_by = row[1].strip() if len(row) > 1 else ""
                try:
                    ts = float(row[2]) if len(row) > 2 and row[2] else 0.0
                except Exception:
                    ts = 0.0
                saved_json = "".join([cell for cell in row[3:] if cell])
                mode, segments = parse_session_payload(saved_json)
                draft_status, done_cnt, total_cnt = summarize_segments(segments)
                sessions[doc_id] = {
                    "row_index": index + 1,
                    "locked_by": locked_by,
                    "ts": ts,
                    "mode": mode,
                    "segments": segments,
                    "draft_status": draft_status,
                    "done_count": done_cnt,
                    "total_count": total_cnt,
                }
    except Exception:
        pass
    return sessions

def is_session_actively_locked(file_id: str, ignore_email: str = ""):
    """Live lock check against Sessions to prevent race conditions before writing."""
    try:
        res = sheets_service.spreadsheets().values().get(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=SESSIONS_RANGE
        ).execute()
        now = time.time()
        for index, row in enumerate(res.get("values", [])):
            if index == 0:
                continue
            if len(row) > 0 and row[0].strip() == file_id:
                locked_by = row[1].strip() if len(row) > 1 else ""
                try:
                    ts = float(row[2]) if len(row) > 2 and row[2] else 0.0
                except Exception:
                    ts = 0.0
                if locked_by and locked_by != ignore_email and (now - ts) < LOCK_TIMEOUT_SECONDS:
                    return True, locked_by
    except Exception:
        pass
    return False, ""

def ensure_session_row_for_admin(file_id: str):
    """Allocates or locates a Sessions row for admin pre-warming without locking it (main thread only)."""
    sessions = fetch_sessions_map()
    if file_id in sessions:
        info = sessions[file_id]
        if info["locked_by"] and (time.time() - info["ts"]) < LOCK_TIMEOUT_SECONDS:
            return None, info["locked_by"]
        return info["row_index"], ""

    sheets_service.spreadsheets().values().append(
        spreadsheetId=GLOSSARY_SPREADSHEET_ID,
        range=SESSIONS_RANGE,
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": [[file_id, "", ""]]},
    ).execute()

    sessions_after = fetch_sessions_map()
    if file_id in sessions_after:
        return sessions_after[file_id]["row_index"], ""
    return 2, ""

def manage_document_lock(file_id: str, user_email: str, expected_mode: str = ""):
    try:
        res = sheets_service.spreadsheets().values().get(spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=SESSIONS_RANGE).execute()
        rows = res.get("values", [])
        current_time = time.time()
        for index, row in enumerate(rows):
            if index == 0:
                continue
            if len(row) > 0 and row[0].strip() == file_id:
                locked_by = row[1].strip() if len(row) > 1 else ""
                try:
                    ts = float(row[2]) if len(row) > 2 and row[2] else 0.0
                except Exception:
                    ts = 0.0
                saved_json = "".join([cell for cell in row[3:] if cell])
                is_active_other = locked_by and locked_by != user_email and (current_time - ts) < LOCK_TIMEOUT_SECONDS

                if is_active_other:
                    return {"status": "blocked", "locked_by": locked_by, "row_index": index + 1}

                saved_mode, parsed_draft = parse_session_payload(saved_json)
                has_valid_draft = any(
                    re.search(r"[\u0600-\u06FF]", str(item.get("user_arabic", "")))
                    for item in parsed_draft if isinstance(item, dict)
                )

                if has_valid_draft:
                    if not expected_mode or not saved_mode or saved_mode == expected_mode:
                        return {"status": "recovered", "data": parsed_draft, "row_index": index + 1}
                    if expected_mode == "Reviewer Mode" and saved_mode == "Translator Mode":
                        return {
                            "status": "clear",
                            "row_index": index + 1,
                            "pretranslated_segments": parsed_draft,
                        }

                return {"status": "clear", "row_index": index + 1}

        sheets_service.spreadsheets().values().append(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID,
            range=SESSIONS_RANGE,
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": [[file_id, user_email, str(current_time)]]},
        ).execute()

        res_after = sheets_service.spreadsheets().values().get(spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=SESSIONS_RANGE).execute()
        for index, row in enumerate(res_after.get("values", [])):
            if index == 0:
                continue
            if len(row) > 0 and row[0].strip() == file_id:
                return {"status": "clear", "row_index": index + 1}

        return {"status": "clear", "row_index": max(len(res_after.get("values", [])), 2)}
    except Exception:
        return {"status": "clear", "row_index": 2}

def acquire_document_lock(file_id: str, user_email: str, row_index: int):
    try:
        row_data = [file_id, user_email, str(time.time())]
        sheets_service.spreadsheets().values().update(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID,
            range=f"'Sessions'!A{row_index}:C{row_index}",
            valueInputOption="USER_ENTERED",
            body={"values": [row_data]},
        ).execute()
    except Exception:
        pass

def release_lock_keep_draft(file_id: str, row_index: int):
    """Unlocks the session when a user clicks Back while preserving their saved draft in D:Z."""
    if not row_index:
        return
    try:
        sheets_service.spreadsheets().values().update(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID,
            range=f"'Sessions'!A{row_index}:C{row_index}",
            valueInputOption="USER_ENTERED",
            body={"values": [[file_id, "", ""]]},
        ).execute()
    except Exception:
        pass

def save_draft_to_sheet(file_id, user_email, row_index, processed_data, mode="", keep_unlocked=False):
    if not row_index:
        return
    try:
        payload = {"mode": mode, "segments": processed_data} if mode else processed_data
        json_data = json.dumps(payload, ensure_ascii=False)
        chunk_size = 45000
        chunks = [json_data[i:i + chunk_size] for i in range(0, len(json_data), chunk_size)]
        lock_owner = "" if keep_unlocked else user_email
        lock_ts = "" if keep_unlocked else str(time.time())
        row_data = [file_id, lock_owner, lock_ts] + chunks
        if len(row_data) < 26:
            row_data.extend([""] * (26 - len(row_data)))
        sheets_service.spreadsheets().values().update(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=f"'Sessions'!A{row_index}:Z{row_index}",
            valueInputOption="USER_ENTERED", body={"values": [row_data[:26]]},
        ).execute()
    except Exception:
        pass

def release_document_lock(row_index):
    if not row_index:
        return
    try:
        empty_row = [""] * 26
        sheets_service.spreadsheets().values().update(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=f"'Sessions'!A{row_index}:Z{row_index}",
            valueInputOption="USER_ENTERED", body={"values": [empty_row]},
        ).execute()
    except Exception:
        pass

def generate_html_diff(original, suggested):
    if not original or original.startswith("[MISSING"):
        return ("<div dir='rtl' style='text-align: right; color: #0369a1; background-color: #e0f2fe; padding: 10px; border-radius: 5px; font-family: \"Cairo\";'>✨ Initial AI Draft</div>")
    if original.strip() == suggested.strip():
        return ("<div dir='rtl' style='text-align: right; color: #155724; background-color: #d4edda; padding: 10px; border-radius: 5px; font-family: \"Cairo\";'>✨ Perfect Match — No Edits Needed</div>")
    diff = difflib.ndiff(original.split(), suggested.split())
    html = ["<div dir='rtl' style='font-family: \"Cairo\", sans-serif; font-size: 18px; line-height: 2; text-align: right; background-color: #f8f9fa; padding: 15px; border-radius: 8px; border: 1px solid #e9ecef;'>"]
    for word in diff:
        if word.startswith("- "):
            html.append(f"<span style='background-color: #ffcdd2; color: #b71c1c; text-decoration: line-through; padding: 2px; border-radius: 4px;'>{word[2:]}</span>")
        elif word.startswith("+ "):
            html.append(f"<span style='background-color: #c8e6c9; color: #1b5e20; font-weight: bold; padding: 2px; border-radius: 4px;'>{word[2:]}</span>")
        elif word.startswith("  "):
            html.append(f"<span style='color: #212529;'>{word[2:]}</span>")
    html.append("</div>")
    return " ".join(html)

def _is_retryable(err_str):
    return any(kw.lower() in err_str.lower() for kw in RETRYABLE_KEYWORDS)

def _backoff_sleep(attempt):
    time.sleep(min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS))

def _record_error(msg, error_sink=None):
    if error_sink is not None:
        error_sink.append(msg)
    else:
        st.session_state["last_ai_error"] = msg

def _clear_error(error_sink=None):
    if error_sink is None:
        st.session_state["last_ai_error"] = ""

def _call_gemini(model_name, prompt, schema_type, api_key):
    """Thread-safe Gemini call with Safe Thinking Off and automatic 400 fallback."""
    if not GENAI_AVAILABLE or not api_key:
        raise ValueError("No Gemini API key available.")
    client = genai.Client(api_key=api_key)

    base_kwargs = {
        "response_mime_type": "application/json",
        "response_schema": schema_type,
        "safety_settings": safety_settings,
        "temperature": 0.2,
    }

    with _THINKING_LOCK:
        try_thinking_off = ("2.5" in model_name) and (model_name not in _MODELS_NO_THINKING)

    response = None
    if try_thinking_off:
        try:
            cfg = types.GenerateContentConfig(
                **base_kwargs,
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            )
            response = client.models.generate_content(model=model_name, contents=prompt, config=cfg)
        except Exception as e:
            err_low = str(e).lower()
            if any(tok in err_low for tok in ("thinking", "invalid_argument", "400", "not supported", "budget")):
                with _THINKING_LOCK:
                    _MODELS_NO_THINKING.add(model_name)
                response = None
            else:
                raise

    if response is None:
        cfg = types.GenerateContentConfig(**base_kwargs)
        response = client.models.generate_content(model=model_name, contents=prompt, config=cfg)

    clean_text = (response.text or "").replace("```json", "").replace("```", "").strip()
    match = re.search(r"\{.*\}", clean_text, re.DOTALL)
    if match:
        clean_text = match.group(0)
    return json.loads(clean_text)

# --- RECOVERY FELLOWSHIP LITERARY PROMPTS (VERBATIM CORE + MICRO-GLOSSARY) ---
def translate_with_ai(english: str, glossary_pairs, models=None, api_key=None, error_sink=None):
    models = models or get_fallback_models()
    chosen_key = api_key or get_next_api_key()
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
        for attempt in range(MAX_RETRIES_PER_MODEL):
            try:
                parsed = _call_gemini(model_name, prompt, LeanTranslationResult, api_key=chosen_key)
                ar_out = parsed.get("arabic_translation", "")
                if ar_out.strip():
                    _clear_error(error_sink)
                    return {"arabic_translation": ar_out, "glossary_notes": local_notes, "model_used": model_name}
            except Exception as e:
                _record_error(f"[{model_name}] {e}", error_sink)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
    return {"arabic_translation": "", "glossary_notes": "⚠ Error", "model_used": ""}

def review_with_ai(english: str, arabic: str, glossary_pairs, models=None, api_key=None, error_sink=None):
    models = models or get_fallback_models()
    chosen_key = api_key or get_next_api_key()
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
        for attempt in range(MAX_RETRIES_PER_MODEL):
            try:
                parsed = _call_gemini(model_name, prompt, ReviewResult, api_key=chosen_key)
                sug_out = parsed.get("suggested_arabic", "")
                if sug_out.strip():
                    _clear_error(error_sink)
                    return {"status": parsed.get("status", "minor_edits"), "suggested_arabic": sug_out, "reasoning": parsed.get("reasoning", "")}
            except Exception as e:
                _record_error(f"[{model_name}] {e}", error_sink)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break
    return {"status": "major_rewrite", "suggested_arabic": arabic, "reasoning": "⚠ Error"}

def translate_batch_with_fallback(batch_segments, glossary_pairs, models=None, api_key=None, error_sink=None):
    models = models or get_fallback_models()
    chosen_key = api_key or get_next_api_key()
    if not GENAI_AVAILABLE or not chosen_key:
        _record_error("Google GenAI SDK missing or GEMINI_API_KEYS not configured.", error_sink)
        return [
            {"id": s.get("id", 0), **translate_with_ai(s.get("english", ""), glossary_pairs, models, chosen_key, error_sink)}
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
        for attempt in range(2):
            try:
                parsed = _call_gemini(model_name, prompt, LeanTranslationBatchResult, api_key=chosen_key)
                items = parsed.get("items", [])
                for item in items:
                    item_id = int(item.get("id", -1))
                    ar_val = item.get("arabic_translation", "").strip()
                    if ar_val:
                        by_id[item_id] = ar_val
                if len(by_id) == len(batch_segments):
                    used_model = model_name
                    _clear_error(error_sink)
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
            res = translate_with_ai(eng_text, glossary_pairs, models, chosen_key, error_sink)
            retry_ar = res.get("arabic_translation", "").strip()
            if len(retry_ar) > len(ar_val):
                ar_val = retry_ar
                used_model = res.get("model_used", used_model)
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
    models = models or get_fallback_models()
    chosen_key = api_key or get_next_api_key()
    if not GENAI_AVAILABLE or not chosen_key:
        _record_error("Google GenAI SDK missing or GEMINI_API_KEYS not configured.", error_sink)
        return [
            {"id": s.get("id", 0), **review_with_ai(s.get("english", ""), s.get("arabic", ""), glossary_pairs, models, chosen_key, error_sink)}
            for s in batch_segments
        ]

    combined_eng = "\n".join([s.get("english", "") for s in batch_segments])
    micro_glossary = format_micro_glossary(combined_eng, glossary_pairs)
    input_payload = "\n\n".join([f"ID: {s.get('id', 0)}\nEnglish: {s.get('english', '')}\nArabic: {s.get('arabic', '')}" for s in batch_segments])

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
    for model_name in models:
        for attempt in range(2):
            try:
                parsed = _call_gemini(model_name, prompt, ReviewBatchResult, api_key=chosen_key)
                items = parsed.get("items", [])
                for item in items:
                    item_id = int(item.get("id", -1))
                    if item.get("suggested_arabic", "").strip():
                        by_id[item_id] = item
                if len(by_id) == len(batch_segments):
                    _clear_error(error_sink)
                    return [by_id[int(s.get("id", 0))] for s in batch_segments]
            except Exception as e:
                _record_error(f"[{model_name}] {e}", error_sink)
                if _is_retryable(str(e)):
                    _backoff_sleep(attempt)
                else:
                    break

    results = []
    for s in batch_segments:
        seg_id = int(s.get("id", 0))
        if seg_id in by_id:
            results.append(by_id[seg_id])
        else:
            res = review_with_ai(s.get("english", ""), s.get("arabic", ""), glossary_pairs, models, chosen_key, error_sink)
            results.append({"id": seg_id, "status": res.get("status", "minor_edits"), "suggested_arabic": res.get("suggested_arabic", ""), "reasoning": res.get("reasoning", "")})
    return results

# --- DOCUMENT & DRIVE HANDLERS ---
def _parse_docs_elements(elements):
    paras = []
    for elem in elements:
        if "paragraph" in elem:
            para_text = ""
            bullet_prefix = ""
            if "bullet" in elem.get("paragraph", {}):
                bullet_prefix = "• "

            for run in elem.get("paragraph", {}).get("elements", []):
                if "textRun" in run:
                    para_text += run.get("textRun", {}).get("content", "")
                elif "richLink" in run:
                    para_text += run.get("richLink", {}).get("richLinkProperties", {}).get("title", "")
                elif "person" in run:
                    para_text += run.get("person", {}).get("personProperties", {}).get("name", "")

            clean_text = bullet_prefix + para_text.strip()
            if bool(re.search(r"[a-zA-Z0-9\u0600-\u06FF\*\-\=]", clean_text)):
                paras.append({"text": clean_text, "start": elem.get("startIndex"), "end": elem.get("endIndex")})

        elif "table" in elem:
            for row in elem.get("table", {}).get("tableRows", []):
                for cell in row.get("tableCells", []):
                    paras.extend(_parse_docs_elements(cell.get("content", [])))
    return paras

def extract_text_from_drive(file_id: str, is_retry=False, store_parent=True):
    try:
        docs_svc, drive_svc, _ = get_google_services()
        file_meta = drive_svc.files().get(fileId=file_id, fields="mimeType, parents").execute()
        if store_parent:
            st.session_state["active_task_parent_folder"] = file_meta.get("parents", [""])[0]
        if file_meta.get("mimeType") == "application/vnd.google-apps.document":
            try:
                document = docs_svc.documents().get(documentId=file_id, includeTabsContent=True).execute()
            except Exception:
                document = docs_svc.documents().get(documentId=file_id).execute()

            # Read strictly from the main body so startIndex/endIndex always match body coordinates
            tabs = document.get("tabs", [])
            if tabs:
                body_content = tabs[0].get("documentTab", {}).get("body", {}).get("content", [])
            else:
                body_content = document.get("body", {}).get("content", [])

            return _parse_docs_elements(body_content)
        return None
    except Exception as e:
        if ("Broken pipe" in str(e) or "Errno 32" in str(e)) and not is_retry:
            return extract_text_from_drive(file_id, True, store_parent=store_parent)
        return None

def verify_drive_has_arabic(file_id: str) -> bool:
    """Confirms that the Google Doc in Drive actually contains Arabic text before advancing stages."""
    paras = extract_text_from_drive(file_id, store_parent=False)
    if not paras:
        return False
    return any(re.search(r"[\u0600-\u06FF]", p.get("text", "")) for p in paras)

def upload_audio_to_drive(uploaded_file, doc_name, parent_folder_id):
    try:
        gas_url = st.secrets.get("GAS_WEBAPP_URL")
        gas_token = st.secrets.get("GAS_ACCESS_TOKEN")
        cc_api_key = st.secrets.get("CLOUDCONVERT_API_KEY")

        if not gas_url or not gas_token:
            return None

        file_name_clean = re.sub(r'[\\/*?:<>]', '', doc_name).strip()
        file_ext = uploaded_file.name.split('.')[-1].lower() if hasattr(uploaded_file, 'name') and '.' in uploaded_file.name else 'wav'
        file_bytes = uploaded_file.getvalue()
        mime_type = "audio/wav" if file_ext == "wav" else "audio/mpeg"

        if cc_api_key and file_ext != "mp3":
            headers = {"Authorization": f"Bearer {cc_api_key}"}
            job_payload = {
                "tasks": {
                    "import-task": {"operation": "import/upload"},
                    "convert-task": {"operation": "convert", "input": "import-task", "output_format": "mp3"},
                    "export-task": {"operation": "export/url", "input": "convert-task"}
                }
            }
            res = requests.post("https://api.cloudconvert.com/v2/jobs", json=job_payload, headers=headers).json()
            job_data = res.get("data", {})

            import_task = next((t for t in job_data.get("tasks", []) if t["name"] == "import-task"), None)
            if import_task and "result" in import_task:
                upload_url = import_task["result"]["form"]["url"]
                upload_params = import_task["result"]["form"]["parameters"]

                requests.post(upload_url, data=upload_params, files={'file': (f"audio.{file_ext}", file_bytes)})
                wait_res = requests.get(f"https://sync.api.cloudconvert.com/v2/jobs/{job_data['id']}", headers=headers).json()

                export_task = next((t for t in wait_res.get("data", {}).get("tasks", []) if t["name"] == "export-task"), None)
                if export_task and "result" in export_task and export_task["result"].get("files"):
                    mp3_url = export_task["result"]["files"][0]["url"]
                    file_bytes = requests.get(mp3_url).content
                    file_ext = "mp3"
                    mime_type = "audio/mpeg"

        payload = {
            "action": "upload_audio", "parent_folder_id": parent_folder_id,
            "file_name": f"{file_name_clean}.{file_ext}",
            "mime_type": mime_type,
            "file_base64": base64.b64encode(file_bytes).decode('utf-8'),
            "token": gas_token
        }
        response = requests.post(gas_url, json=payload).json()
        return response.get("webViewLink") if response.get("status") == "success" else None
    except Exception as e:
        print(f"Audio upload error: {e}")
        return None

def smart_align(paras):
    arabic_paras, english_paras = [], []
    for p in paras:
        text = p.get("text", "").strip()
        if not text or text.startswith("--- Original"):
            continue
        if bool(re.search(r"[\u0600-\u06FF]", text)):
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
            "en_start": en_p.get("start") if en_p else None,
            "arabic": ar_p.get("text") if ar_p else "[MISSING ARABIC TRANSLATION]",
            "ar_start": ar_p.get("start") if ar_p else None,
            "ar_end": ar_p.get("end") if ar_p else None
        })
    return segments

def import_existing_drive_translation(paras, glossary_pairs):
    """Imports a Google Doc that already has Arabic text inside Drive without calling AI or overwriting it."""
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
            "en_start": seg.get("en_start"),
            "ar_start": seg.get("ar_start"),
            "ar_end": seg.get("ar_end"),
            "arabic_translation": ar_txt,
            "glossary_notes": compute_local_glossary_notes(eng_txt, glossary_pairs),
            "user_arabic": ar_txt,
            "is_approved": False,
        })
    return imported

def push_to_drive_translator(file_id, finalized_data):
    try:
        docs_svc, _, _ = get_google_services()
        arabic_paragraphs = [
            (item.get("final_arabic", "") if isinstance(item, dict) else str(item)).strip()
            for item in finalized_data
        ]
        arabic_text = "\n\n".join([p for p in arabic_paragraphs if p])

        if not arabic_text or not re.search(r"[\u0600-\u06FF]", arabic_text):
            return False, "لا يوجد نص عربي صالح لرفعه إلى Google Drive."

        insert_text = arabic_text + "\n\n\n--- Original English Document ---\n\n"
        docs_svc.documents().batchUpdate(
            documentId=file_id,
            body={"requests": [{"insertText": {"location": {"index": 1}, "text": insert_text}}]},
        ).execute()
        return True, ""
    except Exception as e:
        return False, str(e)

def push_to_drive_reviewer(file_id, finalized_data):
    try:
        valid_edits = sorted(
            [i for i in finalized_data if i.get("ar_start") is not None and i.get("ar_end") is not None],
            key=lambda x: x["ar_start"],
            reverse=True,
        )
        if not valid_edits:
            return push_to_drive_translator(file_id, finalized_data)

        docs_svc, _, _ = get_google_services()
        requests_arr = []
        for item in valid_edits:
            final_ar = item.get("final_arabic", "").strip()
            if not final_ar:
                continue
            start_idx = item["ar_start"]
            end_idx = item["ar_end"] - 1
            if end_idx > start_idx:
                requests_arr.append({"deleteContentRange": {"range": {"startIndex": start_idx, "endIndex": end_idx}}})
            requests_arr.append({"insertText": {"location": {"index": start_idx}, "text": final_ar}})

        if not requests_arr:
            return False, "لا توجد تعديلات عربية صالحة لكتابتها في Google Drive."

        docs_svc.documents().batchUpdate(documentId=file_id, body={"requests": requests_arr}).execute()
        return True, ""
    except Exception as e:
        return False, str(e)

# --- FAST WORD-BUDGET AI PIPELINES (PARALLEL ACROSS INDEPENDENT KEYS) ---
def run_translator_ai_pipeline(paras, glossary_pairs, models=None, api_keys=None, pinned_api_key=None, progress_bar=None, error_sink=None):
    """Translates paragraphs using word-budget chunking, micro-glossary, and 1-key-per-worker parallelism."""
    # Safety check: if the Google Doc ALREADY contains Arabic text in Drive, import it without re-translating
    has_arabic_in_drive = any(re.search(r"[\u0600-\u06FF]", p.get("text", "")) for p in paras)
    if has_arabic_in_drive:
        imported = import_existing_drive_translation(paras, glossary_pairs)
        if progress_bar is not None:
            progress_bar.progress(1.0)
        return imported, "Imported from Drive"

    models = models or get_fallback_models()
    indexed_paras = [{"id": idx + 1, "text": p.get("text", ""), "start": p.get("start")} for idx, p in enumerate(paras)]
    batches = build_word_budget_batches(indexed_paras, lambda x: x["text"], TARGET_TRANS_WORDS, MAX_TRANS_PARAS)
    if not batches:
        return [], ""

    def _process_one_batch(batch, key_to_use):
        payload = [{"id": p["id"], "english": p["text"]} for p in batch]
        ai_results = translate_batch_with_fallback(payload, glossary_pairs, models=models, api_key=key_to_use, error_sink=error_sink)
        res_by_id = {int(r.get("id", -1)): r for r in ai_results}
        out = []
        used_m = ""
        for p in batch:
            ai_res = res_by_id.get(p["id"], {})
            ar_txt = ai_res.get("arabic_translation", "")
            if ai_res.get("model_used"):
                used_m = ai_res["model_used"]
            out.append({
                "id": p["id"],
                "english": p["text"],
                "en_start": p["start"],
                "arabic_translation": ar_txt,
                "glossary_notes": ai_res.get("glossary_notes", ""),
                "user_arabic": ar_txt,
                "is_approved": False,
            })
        return out, used_m

    # If called from a multi-article worker (already parallel across articles), run sequentially on the pinned key
    if pinned_api_key:
        processed_results = []
        model_used = ""
        for idx, batch in enumerate(batches):
            out, m = _process_one_batch(batch, pinned_api_key)
            processed_results.extend(out)
            if m:
                model_used = m
            if progress_bar is not None:
                progress_bar.progress((idx + 1) / len(batches))
        return processed_results, model_used

    # Single-article mode: parallelize batches across exclusive key_pool (1 key = 1 worker)
    keys = api_keys if api_keys is not None else get_api_key_list()
    if not keys:
        _record_error("No Gemini API keys configured.", error_sink)
        return [], ""

    if len(keys) == 1 or len(batches) == 1:
        return run_translator_ai_pipeline(
            paras, glossary_pairs, models=models, pinned_api_key=keys[0],
            progress_bar=progress_bar, error_sink=error_sink
        )

    key_pool = queue.Queue()
    for k in keys:
        key_pool.put(k)

    def _batch_worker(b_idx, batch):
        my_key = key_pool.get()
        local_errs = []
        try:
            out, m = _process_one_batch(batch, my_key)
            return b_idx, out, m, local_errs
        finally:
            key_pool.put(my_key)

    ordered_outputs = [None] * len(batches)
    completed = 0
    model_used = ""
    all_errors = []
    max_workers = min(len(keys), len(batches))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(_batch_worker, idx, batch) for idx, batch in enumerate(batches)]
        for fut in as_completed(futures):
            b_idx, out, m, errs = fut.result()
            ordered_outputs[b_idx] = out
            if m:
                model_used = m
            all_errors.extend(errs)
            completed += 1
            if progress_bar is not None:
                progress_bar.progress(completed / len(batches))

    if all_errors:
        _record_error(all_errors[-1], error_sink)

    processed_results = [seg for chunk in ordered_outputs if chunk for seg in chunk]
    return processed_results, model_used

def run_reviewer_ai_pipeline(paras, glossary_pairs, existing_trans_segments=None, models=None, api_keys=None, progress_bar=None, error_sink=None):
    models = models or get_fallback_models()
    keys = api_keys if api_keys is not None else get_api_key_list()
    if not keys:
        _record_error("No Gemini API keys configured.", error_sink)
        return []

    has_arabic = any(re.search(r"[\u0600-\u06FF]", p.get("text", "")) for p in paras)

    if not has_arabic:
        reusable = (
            existing_trans_segments
            and summarize_segments(existing_trans_segments)[0] == "ready"
        )
        if reusable:
            draft_segments = [
                {
                    "id": seg.get("id", idx + 1),
                    "english": seg.get("english", ""),
                    "en_start": seg.get("en_start"),
                    "arabic": seg.get("user_arabic", ""),
                    "glossary_notes": seg.get("glossary_notes", ""),
                    "ar_start": None,
                    "ar_end": None,
                }
                for idx, seg in enumerate(existing_trans_segments)
            ]
            progress_offset, progress_span = 0.0, 1.0
        else:
            trans_segs, _ = run_translator_ai_pipeline(
                paras, glossary_pairs, models=models, api_keys=keys,
                progress_bar=None, error_sink=error_sink
            )
            if progress_bar is not None:
                progress_bar.progress(0.5)
            draft_segments = [
                {
                    "id": seg["id"],
                    "english": seg.get("english", ""),
                    "en_start": seg.get("en_start"),
                    "arabic": seg.get("user_arabic", ""),
                    "glossary_notes": seg.get("glossary_notes", ""),
                    "ar_start": None,
                    "ar_end": None,
                }
                for seg in trans_segs
            ]
            progress_offset, progress_span = 0.5, 0.5
    else:
        segments = smart_align(paras)
        draft_segments = []
        for s in segments:
            if s.get("arabic") == "[MISSING ARABIC TRANSLATION]" and s.get("english") != "[MISSING ENGLISH SOURCE]":
                tr_res = translate_with_ai(s.get("english", ""), glossary_pairs, models=models, api_key=keys[0], error_sink=error_sink)
                s["arabic"] = tr_res.get("arabic_translation", "")
            if s.get("arabic") and s.get("arabic") != "[MISSING ARABIC TRANSLATION]":
                draft_segments.append({
                    "id": s["id"],
                    "english": s.get("english", ""),
                    "en_start": None,
                    "arabic": s.get("arabic", ""),
                    "glossary_notes": "",
                    "ar_start": s.get("ar_start"),
                    "ar_end": s.get("ar_end"),
                })
        progress_offset, progress_span = 0.0, 1.0

    rev_batches = build_word_budget_batches(draft_segments, lambda x: x.get("english", ""), TARGET_REVIEW_WORDS, MAX_REVIEW_PARAS)
    if not rev_batches:
        return []

    def _run_rev_batch(r_batch, key_to_use, local_errs=None):
        ai_revs = review_batch_with_fallback(r_batch, glossary_pairs, models=models, api_key=key_to_use, error_sink=local_errs)
        rev_by_id = {int(r.get("id", -1)): r for r in ai_revs}
        out = []
        for d_seg in r_batch:
            seg_id = int(d_seg.get("id", 0))
            ai_r = rev_by_id.get(seg_id, {})
            suggested = ai_r.get("suggested_arabic", "") or d_seg.get("arabic", "")
            notes_suffix = f" | {d_seg.get('glossary_notes', '')}" if d_seg.get("glossary_notes") else ""
            out.append({
                "id": seg_id,
                "status": ai_r.get("status", "minor_edits"),
                "english": d_seg.get("english", ""),
                "en_start": d_seg.get("en_start"),
                "original_arabic": d_seg.get("arabic", ""),
                "suggested_arabic": suggested,
                "reasoning": ai_r.get("reasoning", "") + notes_suffix,
                "ar_start": d_seg.get("ar_start"),
                "ar_end": d_seg.get("ar_end"),
                "user_arabic": suggested,
                "is_approved": ai_r.get("status") == "perfect" and bool(suggested.strip()),
            })
        return out

    if len(keys) == 1 or len(rev_batches) == 1:
        processed_results = []
        for idx, r_batch in enumerate(rev_batches):
            processed_results.extend(_run_rev_batch(r_batch, keys[0], error_sink))
            if progress_bar is not None:
                progress_bar.progress(min(1.0, progress_offset + ((idx + 1) / len(rev_batches)) * progress_span))
        return processed_results

    key_pool = queue.Queue()
    for k in keys:
        key_pool.put(k)

    def _rev_worker(b_idx, r_batch):
        my_key = key_pool.get()
        local_errs = []
        try:
            return b_idx, _run_rev_batch(r_batch, my_key, local_errs), local_errs
        finally:
            key_pool.put(my_key)

    ordered_outputs = [None] * len(rev_batches)
    completed = 0
    all_errors = []
    with ThreadPoolExecutor(max_workers=min(len(keys), len(rev_batches))) as executor:
        futures = [executor.submit(_rev_worker, idx, rb) for idx, rb in enumerate(rev_batches)]
        for fut in as_completed(futures):
            b_idx, out, errs = fut.result()
            ordered_outputs[b_idx] = out
            all_errors.extend(errs)
            completed += 1
            if progress_bar is not None:
                progress_bar.progress(min(1.0, progress_offset + (completed / len(rev_batches)) * progress_span))

    if all_errors:
        _record_error(all_errors[-1], error_sink)

    return [seg for chunk in ordered_outputs if chunk for seg in chunk]

def retry_incomplete_segments(segments, mode, glossary_pairs, models=None, api_key=None, progress_bar=None, error_sink=None):
    missing = [
        idx for idx, seg in enumerate(segments)
        if not is_segment_complete(seg) and seg.get("english") not in ["", "[MISSING ENGLISH SOURCE]"]
    ]
    if not missing:
        return segments

    if models is None:
        get_fallback_models.clear()
        models = get_fallback_models()

    for step, idx in enumerate(missing):
        item = segments[idx]
        eng_text = item.get("english", "")
        chosen_key = api_key or get_next_api_key()
        if mode == "Translator Mode":
            retry_res = translate_with_ai(eng_text, glossary_pairs, models=models, api_key=chosen_key, error_sink=error_sink)
            ar_txt = retry_res.get("arabic_translation", "").strip()
            if ar_txt:
                item["arabic_translation"] = ar_txt
                item["user_arabic"] = ar_txt
                item["glossary_notes"] = retry_res.get("glossary_notes", "")
        else:
            orig_ar = str(item.get("original_arabic", "")).strip()
            if not orig_ar:
                tr_res = translate_with_ai(eng_text, glossary_pairs, models=models, api_key=chosen_key, error_sink=error_sink)
                orig_ar = tr_res.get("arabic_translation", "").strip()
                item["original_arabic"] = orig_ar
            if orig_ar:
                rev_res = review_with_ai(eng_text, orig_ar, glossary_pairs, models=models, api_key=chosen_key, error_sink=error_sink)
                suggested = rev_res.get("suggested_arabic", "").strip() or orig_ar
                item["status"] = rev_res.get("status", "minor_edits")
                item["suggested_arabic"] = suggested
                item["reasoning"] = rev_res.get("reasoning", "")
                item["user_arabic"] = suggested
                item["is_approved"] = (rev_res.get("status") == "perfect")
        if progress_bar is not None:
            progress_bar.progress((step + 1) / len(missing))
    return segments


# --- LOGIN SCREEN ---
def login_screen():
    if st.session_state.get("authenticated"):
        return True
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        st.title("🤝 12-Step AI Suite")
        st.caption("Volunteer Translation, Review & Recording Portal")
        with st.container(border=True):
            with st.form("login_form"):
                email = st.text_input("Enter your registered email address:").strip().lower()
                password = st.text_input("Admin Password (Leave blank if you are a volunteer):", type="password")

                if st.form_submit_button("Access Portal", type="primary", use_container_width=True):
                    admin_email = st.secrets.get("ADMIN_EMAIL", "").strip().lower()
                    admin_password = st.secrets.get("ADMIN_PASSWORD", "")

                    if admin_email and email == admin_email:
                        if password == admin_password:
                            st.session_state.update({
                                "authenticated": True, "user_email": email, "user_role": "admin",
                                "user_name": "System Admin", "app_mode": "Coordinator Hub"
                            })
                            st.rerun()
                        else:
                            st.error("Incorrect Admin Password.")
                    else:
                        volunteers = fetch_volunteers()
                        if email in volunteers:
                            user_data = volunteers[email]
                            if user_data.get("status", "").lower() != "active":
                                st.error("Account suspended. Please contact the coordinator.")
                            else:
                                st.session_state.update({
                                    "authenticated": True, "user_email": email, "user_role": user_data.get("role"),
                                    "user_name": user_data.get("name"), "app_mode": "Volunteer Dashboard"
                                })
                                st.rerun()
                        else:
                            st.error("Email not recognized in the system.")
    return False

if not login_screen():
    st.stop()

if "processed_data" not in st.session_state:
    st.session_state["processed_data"] = None
if "source_file_id" not in st.session_state:
    st.session_state["source_file_id"] = None
if "session_row_index" not in st.session_state:
    st.session_state["session_row_index"] = None
if "active_task" not in st.session_state:
    st.session_state["active_task"] = None
if "admin_last_refresh" not in st.session_state:
    st.session_state["admin_last_refresh"] = 0
if "staging_proposal" not in st.session_state:
    st.session_state["staging_proposal"] = None
if "last_ai_error" not in st.session_state:
    st.session_state["last_ai_error"] = ""
if "auto_dispatch_open" not in st.session_state:
    st.session_state["auto_dispatch_open"] = False
if "admin_ai_notice" not in st.session_state:
    st.session_state["admin_ai_notice"] = None

# ==========================================
# 4. COORDINATOR HUB (ADMIN DASHBOARD)
# ==========================================
if st.session_state.get("app_mode") == "Coordinator Hub" and not st.session_state.get("source_file_id"):
    col1, col2 = st.columns([5, 1])
    col1.title("⚡ Arabic Essay Service Coordinator Hub")
    if col2.button("🚪 Logout", type="primary"):
        st.session_state.clear()
        st.rerun()

    tab_pipe, tab_team, tab_sys = st.tabs(["🚀 The Pipeline", "👥 Team Operations", "⚙️ System Tools"])
    vols = fetch_volunteers()
    sessions_map = fetch_sessions_map()
    glossary_pairs_admin = fetch_glossary_pairs()
    glossary_count_admin = len(glossary_pairs_admin)

    def format_vol_label(email_key):
        if not email_key or email_key.startswith("["):
            return email_key
        v_info = vols.get(email_key, {})
        return f"{v_info.get('name', email_key)} ({email_key})"

    def format_vol_name(email_key):
        if not email_key:
            return "غير معين"
        if email_key == "SKIP_AUDIO":
            return "معفى"
        v_info = vols.get(email_key, {})
        return v_info.get("name", email_key.split("@")[0])

    def get_status_badge(st_str):
        badges = {
            STATUS_TRANS_ASSIGNED: "🟠", STATUS_TRANS_STARTED: "🟡", STATUS_TRANS_COMPLETED: "📑",
            STATUS_REV_ASSIGNED: "🔵", STATUS_REV_STARTED: "🟣", STATUS_REV_COMPLETED: "📑",
            STATUS_REC_PENDING: "⚠️", STATUS_REC_ASSIGNED: "🎧", STATUS_REC_STARTED: "🎙️",
            STATUS_REC_COMPLETED: "🟢", STATUS_SUBMITTED: "✅"
        }
        return f"{badges.get(st_str, '⚪')} {st_str}"

    def build_progress_line(t):
        st_str = t.get("status", "")
        phase = get_phase_from_status(st_str)

        t_name = format_vol_name(t.get("translator")) if t.get("translator") else "AI Bypass"
        t_due = f" • {t.get('t_due')}" if t.get("t_due") else ""
        if phase == "Translation":
            t_seg = f"**🟠 ترجمة ({t_name}{t_due})**"
        else:
            t_seg = f"✅ ترجمة ({t_name})"

        r_name = format_vol_name(t.get("reviewer"))
        r_due = f" • {t.get('r_due')}" if t.get("r_due") else ""
        if phase == "Review":
            r_seg = f"**🔵 تدقيق ({r_name}{r_due})**"
        elif phase == "Translation":
            r_seg = f"⚪ تدقيق ({r_name})"
        else:
            r_seg = f"✅ تدقيق ({r_name})"

        if t.get("recorder") == "SKIP_AUDIO":
            rec_seg = "🚫 معفى من التسجيل"
        else:
            rec_name = format_vol_name(t.get("recorder"))
            rec_due = f" • {t.get('rec_due')}" if t.get("rec_due") else ""
            if st_str == STATUS_REC_PENDING:
                rec_seg = "**⚠️ تسجيل (بانتظار تعيين مسجل)**"
            elif phase == "Recording":
                rec_seg = f"**🎙️ تسجيل ({rec_name}{rec_due})**"
            elif st_str in [STATUS_REC_COMPLETED, STATUS_SUBMITTED]:
                rec_seg = f"✅ تسجيل ({rec_name})"
            else:
                rec_seg = f"⚪ تسجيل ({rec_name})"

        return f"{t_seg} &nbsp;➔&nbsp; {r_seg} &nbsp;➔&nbsp; {rec_seg}"

    # ---------------------------------------------------------
    # TAB 1: THE PIPELINE
    # ---------------------------------------------------------
    with tab_pipe:
        if st.session_state.get("admin_ai_notice"):
            n_type, n_msg = st.session_state["admin_ai_notice"]
            st.session_state["admin_ai_notice"] = None
            if n_type == "success":
                st.success(n_msg)
            elif n_type == "warning":
                st.warning(n_msg)
            else:
                st.error(n_msg)

        with st.expander("➕ Expand to Auto-Dispatch New Edition", expanded=st.session_state.get("auto_dispatch_open", False)):
            t_active = [e for e, d in vols.items() if "translator" in d.get("role") and d.get("status", "").lower() == "active"]
            r_active = [e for e, d in vols.items() if "reviewer" in d.get("role") and d.get("status", "").lower() == "active"]

            try:
                folder_res = drive_service.files().list(q="mimeType='application/vnd.google-apps.folder' and trashed=false", fields="files(id, name)").execute()
                year_folders = [f for f in folder_res.get("files", []) if "Edition" in f["name"] or "202" in f["name"]]

                if year_folders:
                    c1, c2 = st.columns(2)
                    year_options = {f["name"]: f["id"] for f in year_folders}
                    sel_year = c1.selectbox("📁 1. Target Year:", list(year_options.keys()), key="dispatch_year")
                    year_id = year_options[sel_year]

                    month_res = drive_service.files().list(q=f"'{year_id}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false", fields="files(id, name)").execute()
                    month_folders = month_res.get("files", [])

                    if month_folders:
                        month_options = {f["name"]: f["id"] for f in month_folders}
                        sel_month = c2.selectbox("📂 2. Target Month:", list(month_options.keys()), key="dispatch_month")
                        month_id = month_options[sel_month]

                        doc_res = drive_service.files().list(q=f"'{month_id}' in parents and mimeType='application/vnd.google-apps.document' and trashed=false", fields="files(id, name)").execute()
                        docs = doc_res.get("files", [])
                        existing_tasks = fetch_assignments()
                        existing_ids = {t.get("doc_id") for t in existing_tasks}
                        new_docs = [d for d in docs if d['id'] not in existing_ids]

                        if not docs:
                            st.warning("No Google Docs found in this folder.")
                        elif not new_docs:
                            st.success("✅ All documents in this folder are already assigned or processed. No new tasks to add.")
                        else:
                            st.divider()
                            st.write("### 🧹 1. Pre-Dispatch Audit & Clean-up")
                            st.caption("Selected files will be moved to the global 'Dump' folder to keep your main workspace clean.")
                            docs_to_trash = st.multiselect("Select irrelevant files to discard:", [d['name'] for d in new_docs])

                            if st.button("📦 Move Selected to Dump Folder", type="primary"):
                                st.session_state["auto_dispatch_open"] = True
                                if docs_to_trash:
                                    with st.spinner("Routing files to the Dump folder..."):
                                        DUMP_FOLDER_ID = "11A02NlrTcDmqzluBSYgur44ERiosd6GE"
                                        for d_name in docs_to_trash:
                                            d_id = next(d['id'] for d in new_docs if d['name'] == d_name)
                                            drive_service.files().update(
                                                fileId=d_id,
                                                addParents=DUMP_FOLDER_ID,
                                                removeParents=month_id,
                                                fields='id, parents'
                                            ).execute()
                                    st.success(f"Successfully moved {len(docs_to_trash)} files to the Dump folder!")
                                    time.sleep(1.5)
                                    st.rerun()
                                else:
                                    st.warning("Please select at least one document to discard.")

                            valid_docs = [d for d in new_docs if d['name'] not in docs_to_trash]

                            if valid_docs:
                                # ---------------------------------------------------------
                                # PRE-TRANSLATION GATE (ONE-CLICK BATCH + SINGLE OVERRIDE)
                                # ---------------------------------------------------------
                                st.divider()
                                active_keys = get_api_key_list()
                                st.write("### ⚡ 2. الترجمة السريعة المسبقة (قبل التوزيع)")
                                st.caption(
                                    f"تقطيع ذكي (1,200 كلمة/دفعة) + مسرد مجهري ({glossary_count_admin} مصطلح) + توازي على {len(active_keys)} مفتاح. "
                                    "المقالات المترجمة مسبقاً تُتخطى تلقائياً ولا يُعاد ترجمتها."
                                )

                                ready_to_dispatch_docs = []
                                pending_docs = []

                                for d in valid_docs:
                                    d_id = d["id"]
                                    sess_info = sessions_map.get(d_id)
                                    is_trans_session = sess_info and sess_info.get("mode") in ["Translator Mode", ""]
                                    d_status = sess_info["draft_status"] if is_trans_session else "empty"
                                    if d_status == "ready":
                                        ready_to_dispatch_docs.append(d)
                                    else:
                                        pending_docs.append((d, d_status, sess_info if is_trans_session else None))

                                # ONE-CLICK TRANSLATE ALL PENDING ARTICLES
                                if pending_docs:
                                    if st.button(
                                        f"🚀 ترجمة جميع المقالات المتبقية دفعة واحدة ({len(pending_docs)} مقالة)",
                                        type="primary",
                                        use_container_width=True,
                                        key="translate_all_pending_btn"
                                    ):
                                        st.session_state["auto_dispatch_open"] = True
                                        st.session_state["staging_proposal"] = None
                                        if not active_keys:
                                            st.session_state["admin_ai_notice"] = ("error", "❌ لا توجد مفاتيح GEMINI_API_KEYS مهيأة في Streamlit Secrets.")
                                            st.rerun()

                                        t0 = time.time()
                                        models_list = get_fallback_models()
                                        status_box = st.empty()
                                        prog = st.progress(0)

                                        # Step A (Main Thread): Read Drive docs safely & filter locked / Drive-translated files
                                        status_box.info(f"📖 جاري قراءة {len(pending_docs)} مقالة من Google Drive وفحص حالتها...")
                                        work_queue = []
                                        imported_count = 0
                                        skipped_locked = []

                                        for d, d_status, s_info in pending_docs:
                                            d_id, d_name = d["id"], d["name"]
                                            locked, who = is_session_actively_locked(d_id)
                                            if locked:
                                                skipped_locked.append(f"{d_name} ({who})")
                                                continue

                                            if d_status == "partial" and s_info:
                                                work_queue.append({
                                                    "kind": "retry",
                                                    "doc_id": d_id,
                                                    "doc_name": d_name,
                                                    "segments": list(s_info["segments"]),
                                                })
                                            else:
                                                paras = extract_text_from_drive(d_id, store_parent=False)
                                                if not paras:
                                                    continue
                                                has_ar_drive = any(re.search(r"[\u0600-\u06FF]", p.get("text", "")) for p in paras)
                                                if has_ar_drive:
                                                    # Already translated inside Google Drive -> import cleanly, zero AI call
                                                    imported_segs = import_existing_drive_translation(paras, glossary_pairs_admin)
                                                    row_idx, locked_by = ensure_session_row_for_admin(d_id)
                                                    if not locked_by and imported_segs:
                                                        save_draft_to_sheet(d_id, "", row_idx, imported_segs, mode="Translator Mode", keep_unlocked=True)
                                                        imported_count += 1
                                                else:
                                                    work_queue.append({
                                                        "kind": "full",
                                                        "doc_id": d_id,
                                                        "doc_name": d_name,
                                                        "paras": paras,
                                                    })

                                        # Step B (Parallel across exclusive key_pool): Translate articles simultaneously
                                        completed_ok = 0
                                        partial_articles = []
                                        last_err = ""
                                        used_models = set()

                                        if work_queue:
                                            status_box.info(
                                                f"🚀 جاري ترجمة {len(work_queue)} مقالة بالتوازي عبر {min(len(active_keys), len(work_queue))} مسار مستقل... "
                                                "(يتم حفظ كل مقالة فور انتهائها تلقائياً)"
                                            )
                                            key_pool = queue.Queue()
                                            for k in active_keys:
                                                key_pool.put(k)

                                            def _article_worker(job):
                                                my_key = key_pool.get()
                                                errs = []
                                                try:
                                                    if job["kind"] == "retry":
                                                        segs = retry_incomplete_segments(
                                                            job["segments"], "Translator Mode", glossary_pairs_admin,
                                                            models=models_list, api_key=my_key, error_sink=errs
                                                        )
                                                        m_used = models_list[0] if models_list else ""
                                                    else:
                                                        segs, m_used = run_translator_ai_pipeline(
                                                            job["paras"], glossary_pairs_admin,
                                                            models=models_list, pinned_api_key=my_key, error_sink=errs
                                                        )
                                                    return job["doc_id"], job["doc_name"], segs, m_used, errs
                                                finally:
                                                    key_pool.put(my_key)

                                            max_w = min(len(active_keys), len(work_queue))
                                            done_jobs = 0
                                            with ThreadPoolExecutor(max_workers=max_w) as executor:
                                                futures = [executor.submit(_article_worker, j) for j in work_queue]
                                                for fut in as_completed(futures):
                                                    d_id, d_name, segs, m_used, errs = fut.result()
                                                    done_jobs += 1
                                                    if m_used:
                                                        used_models.add(m_used)
                                                    if errs:
                                                        last_err = errs[-1]

                                                    # Main thread checkpoint save (race-condition safe)
                                                    still_locked, _ = is_session_actively_locked(d_id)
                                                    st_tag, d_cnt, t_cnt = summarize_segments(segs)
                                                    if not still_locked and d_cnt > 0:
                                                        row_idx, l_by = ensure_session_row_for_admin(d_id)
                                                        if not l_by:
                                                            save_draft_to_sheet(d_id, "", row_idx, segs, mode="Translator Mode", keep_unlocked=True)

                                                    if st_tag == "ready":
                                                        completed_ok += 1
                                                    else:
                                                        partial_articles.append(f"{d_name} ({d_cnt}/{t_cnt})")

                                                    prog.progress(done_jobs / len(work_queue))
                                                    status_box.info(f"⏳ أُنجزت {done_jobs} / {len(work_queue)} مقالة... (آخر مقالة محفوظة: {d_name})")

                                        elapsed = int(time.time() - t0)
                                        summary_parts = []
                                        if completed_ok:
                                            summary_parts.append(f"تمت ترجمة {completed_ok} مقالة بالكامل")
                                        if imported_count:
                                            summary_parts.append(f"تم استيراد {imported_count} مقالة مترجمة مسبقاً في Drive دون إعادة ترجمة")
                                        if partial_articles:
                                            summary_parts.append(f"مقالات ناقصة يمكن إكمالها: {', '.join(partial_articles)}")
                                        if skipped_locked:
                                            summary_parts.append(f"مقفلة لدى متطوع: {', '.join(skipped_locked)}")

                                        model_note = f" | النموذج: {', '.join(sorted(used_models))}" if used_models else ""
                                        msg = f"⚡ {' — '.join(summary_parts)} (الزمن: {elapsed} ثانية{model_note})."
                                        if last_err and partial_articles:
                                            msg += f" آخر خطأ: {last_err}"
                                            st.session_state["admin_ai_notice"] = ("warning", msg)
                                        elif partial_articles:
                                            st.session_state["admin_ai_notice"] = ("warning", msg)
                                        else:
                                            st.session_state["admin_ai_notice"] = ("success", msg)
                                        st.rerun()

                                for d in valid_docs:
                                    d_id = d["id"]
                                    d_name = d["name"]
                                    sess_info = sessions_map.get(d_id)
                                    is_trans_session = sess_info and sess_info.get("mode") in ["Translator Mode", ""]
                                    d_status = sess_info["draft_status"] if is_trans_session else "empty"

                                    with st.container(border=True):
                                        p_col1, p_col2 = st.columns([4, 1.4])
                                        if d_status == "ready":
                                            p_col1.markdown(f"✅ **[{d_name}](https://docs.google.com/document/d/{d_id}/edit)** &nbsp; `مترجمة وجاهزة ({sess_info['total_count']} فقرة)`")
                                            p_col2.caption("جاهزة للتوزيع")
                                        elif d_status == "partial":
                                            done_c, tot_c = sess_info["done_count"], sess_info["total_count"]
                                            p_col1.markdown(f"⚠️ **[{d_name}](https://docs.google.com/document/d/{d_id}/edit)** &nbsp; `ترجمة ناقصة ({done_c}/{tot_c} فقرة)`")
                                            if p_col2.button("🔄 إكمال الناقص", key=f"pre_retry_{d_id}", type="primary", use_container_width=True):
                                                st.session_state["auto_dispatch_open"] = True
                                                st.session_state["staging_proposal"] = None
                                                row_idx, locked_by = ensure_session_row_for_admin(d_id)
                                                if locked_by:
                                                    st.session_state["admin_ai_notice"] = ("warning", f"⚠️ المقالة '{d_name}' مفتوحة حالياً لدى {locked_by}.")
                                                    st.rerun()
                                                prog = st.progress(0)
                                                with st.spinner(f"جاري إكمال الفقرات الناقصة لـ '{d_name}'..."):
                                                    updated_segs = retry_incomplete_segments(sess_info["segments"], "Translator Mode", glossary_pairs_admin, progress_bar=prog)
                                                    st_tag, d_cnt, t_cnt = summarize_segments(updated_segs)
                                                    if d_cnt > 0:
                                                        save_draft_to_sheet(d_id, "", row_idx, updated_segs, mode="Translator Mode", keep_unlocked=True)
                                                    if st_tag == "ready":
                                                        st.session_state["admin_ai_notice"] = ("success", f"✅ اكتملت ترجمة '{d_name}' ({t_cnt} فقرة) وهي جاهزة للتوزيع الآن!")
                                                    else:
                                                        err_txt = st.session_state.get("last_ai_error", "")
                                                        st.session_state["admin_ai_notice"] = ("warning", f"⚠️ بقي {t_cnt - d_cnt} فقرة ناقصة في '{d_name}'. {f'السبب: {err_txt}' if err_txt else ''}")
                                                st.rerun()
                                        else:
                                            p_col1.markdown(f"⚪ **[{d_name}](https://docs.google.com/document/d/{d_id}/edit)** &nbsp; `غير مترجمة بعد`")
                                            if p_col2.button("⚡ ترجم المقالة", key=f"pre_trans_{d_id}", use_container_width=True):
                                                st.session_state["auto_dispatch_open"] = True
                                                st.session_state["staging_proposal"] = None
                                                row_idx, locked_by = ensure_session_row_for_admin(d_id)
                                                if locked_by:
                                                    st.session_state["admin_ai_notice"] = ("warning", f"⚠️ المقالة '{d_name}' مفتوحة حالياً لدى {locked_by}.")
                                                    st.rerun()
                                                paras = extract_text_from_drive(d_id, store_parent=False)
                                                if not paras:
                                                    st.session_state["admin_ai_notice"] = ("error", f"❌ تعذّر قراءة نص '{d_name}' من Google Drive أو أن الملف فارغ.")
                                                    st.rerun()
                                                prog = st.progress(0)
                                                t0 = time.time()
                                                with st.spinner(f"جاري ترجمة '{d_name}' ({len(paras)} فقرة)..."):
                                                    results, m_used = run_translator_ai_pipeline(paras, glossary_pairs_admin, progress_bar=prog)
                                                    elapsed = int(time.time() - t0)
                                                    st_tag, d_cnt, t_cnt = summarize_segments(results)
                                                    if d_cnt > 0:
                                                        save_draft_to_sheet(d_id, "", row_idx, results, mode="Translator Mode", keep_unlocked=True)
                                                    if m_used == "Imported from Drive":
                                                        st.session_state["admin_ai_notice"] = ("success", f"📄 تم استيراد الترجمة الموجودة مسبقاً في Drive لـ '{d_name}' ({t_cnt} فقرة) دون إعادة ترجمتها.")
                                                    elif st_tag == "ready":
                                                        st.session_state["admin_ai_notice"] = ("success", f"✅ تمت ترجمة '{d_name}' بالكامل ({t_cnt} فقرة) في {elapsed} ثانية ({m_used})!")
                                                    else:
                                                        err_txt = st.session_state.get("last_ai_error", "")
                                                        st.session_state["admin_ai_notice"] = ("warning", f"⚠️ اكتمل {d_cnt}/{t_cnt} فقرة من '{d_name}'. {f'السبب: {err_txt}' if err_txt else ''}")
                                                st.rerun()

                                # ---------------------------------------------------------
                                # DISTRIBUTION SETUP (STRICTLY FULLY TRANSLATED ARTICLES ONLY)
                                # ---------------------------------------------------------
                                st.divider()
                                st.write(f"### 📊 3. Distribution Setup — الجاهز للتوزيع: {len(ready_to_dispatch_docs)} / {len(valid_docs)}")

                                if not ready_to_dispatch_docs:
                                    st.info("ℹ️ اضغط على زر الترجمة أعلاه لترجمة مقالة واحدة على الأقل بالكامل (✅) لتفعيل التوزيع والإرسال.")
                                else:
                                    c3, c4 = st.columns(2)
                                    sub_date = c3.date_input("📅 Final Submission Date:", value=datetime.today() + timedelta(days=20))

                                    with c4:
                                        pool_t = st.multiselect("Translators:", t_active, format_func=format_vol_label)
                                        pool_r = st.multiselect("Reviewers (Mandatory):", r_active, format_func=format_vol_label)

                                    if st.button(f"🔄 Analyze & Preview Distribution ({len(ready_to_dispatch_docs)} Ready Articles)", type="primary", use_container_width=True):
                                        st.session_state["auto_dispatch_open"] = True
                                        if not pool_r:
                                            st.error("❌ At least one Reviewer must be selected.")
                                        else:
                                            with st.spinner("Scanning translated documents and calculating workloads..."):
                                                doc_stats = []
                                                for d in ready_to_dispatch_docs:
                                                    try:
                                                        document = docs_service.documents().get(documentId=d['id']).execute()
                                                        content = document.get('body', {}).get('content', [])
                                                        text_str = ""
                                                        for elem in content:
                                                            if 'paragraph' in elem:
                                                                for run in elem['paragraph'].get('elements', []):
                                                                    if 'textRun' in run:
                                                                        text_str += run['textRun'].get('content', '')
                                                        word_count = len(text_str.split())
                                                        doc_stats.append({'id': d['id'], 'name': d['name'], 'wc': word_count})
                                                        del document
                                                        gc.collect()
                                                    except Exception:
                                                        doc_stats.append({'id': d['id'], 'name': d['name'], 'wc': 500})

                                                doc_stats.sort(key=lambda x: x['wc'], reverse=True)

                                                today = datetime.today().date()
                                                total_days = (sub_date - today).days
                                                if total_days < 4:
                                                    total_days = 4

                                                t_days = max(1, int(total_days * 0.35))
                                                r_days = max(1, int(total_days * 0.35))
                                                rec_days = max(1, int(total_days * 0.20))

                                                t_due = today + timedelta(days=t_days)
                                                r_due = t_due + timedelta(days=r_days)
                                                rec_due = r_due + timedelta(days=rec_days)

                                                s_t_due = t_due.strftime("%b %d")
                                                s_r_due = r_due.strftime("%b %d")
                                                s_rec_due = rec_due.strftime("%b %d")
                                                s_final = sub_date.strftime("%b %d, %Y")

                                                loads_t = {email: 0 for email in pool_t}
                                                loads_r = {email: 0 for email in pool_r}

                                                proposed_tasks = []
                                                for ds in doc_stats:
                                                    a_t = min(loads_t, key=loads_t.get) if loads_t else ""
                                                    if a_t:
                                                        loads_t[a_t] += ds['wc']

                                                    a_r = min(loads_r, key=loads_r.get)
                                                    loads_r[a_r] += ds['wc']

                                                    init_status = STATUS_TRANS_ASSIGNED if a_t else STATUS_REV_ASSIGNED
                                                    proposed_tasks.append({
                                                        'doc_id': ds['id'], 'doc_name': ds['name'], 'wc': ds['wc'],
                                                        'translator': a_t, 'reviewer': a_r, 'recorder': "", 'status': init_status,
                                                        's_final': s_final, 's_t_due': s_t_due, 's_r_due': s_r_due, 's_rec_due': s_rec_due
                                                    })

                                                st.session_state["staging_proposal"] = {
                                                    "tasks": proposed_tasks,
                                                    "loads_t": loads_t,
                                                    "loads_r": loads_r
                                                }
                                                st.rerun()

                        if st.session_state.get("staging_proposal"):
                            st.divider()
                            st.subheader("📋 4. Workload Staging Area")
                            proposal = st.session_state["staging_proposal"]

                            st.write("**Current Proposed Workload (Words):**")
                            cols = st.columns(2)
                            with cols[0]:
                                st.markdown("**Translators**")
                                for e, wc in proposal["loads_t"].items():
                                    st.write(f"- {format_vol_label(e)}: {wc} words")
                            with cols[1]:
                                st.markdown("**Reviewers**")
                                for e, wc in proposal["loads_r"].items():
                                    st.write(f"- {format_vol_label(e)}: {wc} words")

                            st.write("**Task Breakdown:**")
                            for pt in proposal["tasks"]:
                                t_disp = format_vol_label(pt['translator']) if pt['translator'] else "🤖 AI Bypass"
                                st.caption(f"📄 **{pt['doc_name']}** ({pt['wc']} words) ➔ T: {t_disp} | R: {format_vol_label(pt['reviewer'])}")

                            c_app, c_can = st.columns(2)
                            if c_app.button("✅ Approve & Dispatch", type="primary", use_container_width=True):
                                active_proposal = st.session_state.get("staging_proposal")
                                st.session_state["staging_proposal"] = None
                                st.session_state["auto_dispatch_open"] = False

                                if active_proposal:
                                    with st.spinner("Committing to database and dispatching emails..."):
                                        emails_to_send = []
                                        for pt in active_proposal["tasks"]:
                                            assign_task_to_sheet(pt['doc_id'], pt['doc_name'], pt['translator'], pt['reviewer'], pt['recorder'], pt['status'], pt['s_final'], pt['s_t_due'], pt['s_r_due'], pt['s_rec_due'])

                                            t_n = vols.get(pt['translator'], {}).get("name", "")
                                            r_n = vols.get(pt['reviewer'], {}).get("name", "")

                                            if pt['translator']:
                                                emails_to_send.append(format_role_notification_email(pt['translator'], pt['doc_name'], pt['doc_id'], "Translation", t_n, r_n, "", pt['s_t_due']))
                                            elif pt['reviewer']:
                                                emails_to_send.append(format_role_notification_email(pt['reviewer'], pt['doc_name'], pt['doc_id'], "Review", t_n, r_n, "", pt['s_r_due']))

                                        send_bulk_system_emails(emails_to_send)
                                        st.session_state["admin_ai_notice"] = ("success", f"✅ تم توزيع {len(active_proposal['tasks'])} مقالة مترجمة وإرسال الإيميلات بنجاح!")
                                        st.rerun()

                            if c_can.button("❌ Cancel / Adjust", use_container_width=True):
                                st.session_state["staging_proposal"] = None
                                st.session_state["auto_dispatch_open"] = True
                                st.rerun()
                    else:
                        st.warning("No month subfolders found inside the selected year.")
                else:
                    st.warning("No Year folders found.")
            except Exception as e:
                st.error(f"Google Drive Error: {e}")

        live_tasks = fetch_assignments()
        active_tasks = [t for t in live_tasks if t.get("status") != STATUS_SUBMITTED]
        ready_tasks = [t for t in live_tasks if t.get("status") == STATUS_REC_COMPLETED]
        needs_action_tasks = [t for t in active_tasks if is_task_overdue(t) or t.get("status") == STATUS_REC_PENDING]

        # --- PROMINENT DEPLOYMENT DESK (ONLY WHEN TASKS ARE READY) ---
        if ready_tasks:
            total_files = sum(2 if rt.get("audio_link") else 1 for rt in ready_tasks)
            with st.expander(f"📤 مكتب التسليم النهائي — {len(ready_tasks)} مقالات جاهزة ({total_files} ملف)", expanded=True):
                sub_link = st.text_input("🔗 Paste Edition Submission Folder Link (Google Drive):", placeholder="https://drive.google.com/drive/folders/...", key="deploy_sub_link")
                client_email = st.text_input("📧 CC Client Email (Optional - Leave blank to only notify Admin):", key="deploy_client_email")

                def proxy_deploy_to_gas(doc_id, doc_name, aud_link, sub_id):
                    gas_url = st.secrets.get("GAS_WEBAPP_URL")
                    gas_token = st.secrets.get("GAS_ACCESS_TOKEN")
                    aud_id = extract_id_from_url(aud_link) if aud_link else None

                    payload = {
                        "action": "deploy_files",
                        "token": gas_token,
                        "destination_folder_id": sub_id,
                        "doc_id": doc_id,
                        "doc_name": f"[Final Arabic] {doc_name}",
                        "audio_id": aud_id,
                        "audio_name": f"[Audio] {doc_name}.mp3" if aud_id else ""
                    }
                    response = requests.post(gas_url, json=payload, timeout=30).json()
                    if response.get("status") != "success":
                        raise Exception(response.get("message", "Unknown GAS Error"))

                if len(ready_tasks) > 1:
                    if st.button(f"🚀 Deploy ALL {total_files} Files", type="primary", use_container_width=True):
                        sub_id = extract_id_from_url(sub_link)
                        if not sub_id:
                            st.error("Please paste a valid Google Drive Folder URL above.")
                        else:
                            with st.spinner(f"Batch copying {total_files} files via GAS Proxy..."):
                                success_files_count = 0
                                deployed_names = []
                                for rt in ready_tasks:
                                    try:
                                        proxy_deploy_to_gas(rt.get("doc_id"), rt.get("doc_name"), rt.get("audio_link"), sub_id)
                                        update_assignment_status(rt.get("doc_id"), STATUS_SUBMITTED)
                                        success_files_count += 1
                                        deployed_names.append(f"📄 [Final Arabic] {rt.get('doc_name')}")
                                        if rt.get("audio_link"):
                                            success_files_count += 1
                                            deployed_names.append(f"🎙️ [Audio] {rt.get('doc_name')}.mp3")
                                    except Exception as e:
                                        st.error(f"Failed to transfer '{rt.get('doc_name')}': {e}")

                                if success_files_count > 0:
                                    admin_mail = st.secrets.get("ADMIN_EMAIL", "")
                                    doc_list = "\n".join([f"- {name}" for name in deployed_names])
                                    msg_body = f"Successfully deployed {success_files_count} deliverables to the client folder:\n\n{doc_list}"
                                    send_system_email(admin_mail, f"✅ Batch Deployed: {success_files_count} Deliverables", msg_body)
                                    if client_email:
                                        send_system_email(client_email, f"New 12-Step Literature Available: {success_files_count} Deliverables", msg_body)
                                    st.success(f"Batch transfer complete! {success_files_count} files deployed.")
                                    time.sleep(2)
                                    st.rerun()
                st.markdown("---")
                for rt in ready_tasks:
                    with st.container(border=True):
                        cd1, cd2 = st.columns([4, 1])
                        cd1.markdown(f"📄 **{rt.get('doc_name')}**")
                        qa_links = f"[📝 Review Text](https://docs.google.com/document/d/{rt.get('doc_id')}/edit)"
                        if rt.get("audio_link"):
                            qa_links += f" &nbsp;|&nbsp; [🎧 Listen to Audio]({rt.get('audio_link')})"
                        cd1.caption(f"**QA Check:** {qa_links}")
                        if cd2.button("Push to Client", key=f"push_{rt.get('doc_id')}"):
                            sub_id = extract_id_from_url(sub_link)
                            if not sub_id:
                                st.error("Please paste a valid Google Drive Folder URL above.")
                            else:
                                with st.spinner("Copying files via GAS Proxy..."):
                                    try:
                                        proxy_deploy_to_gas(rt.get("doc_id"), rt.get("doc_name"), rt.get("audio_link"), sub_id)
                                        update_assignment_status(rt.get("doc_id"), STATUS_SUBMITTED)
                                        files_pushed = 2 if rt.get("audio_link") else 1
                                        admin_mail = st.secrets.get("ADMIN_EMAIL", "")
                                        msg_body = f"The final translated document and audio for '{rt.get('doc_name')}' ({files_pushed} files) have been successfully deployed to the client folder."
                                        send_system_email(admin_mail, f"✅ Deployed: {rt.get('doc_name')}", msg_body)
                                        if client_email:
                                            send_system_email(client_email, f"New 12-Step Literature Available: {rt.get('doc_name')}", msg_body)
                                        st.success(f"Transfer complete! {files_pushed} files deployed & notifications sent!")
                                        time.sleep(1.5)
                                        st.rerun()
                                    except Exception as e:
                                        st.error(f"Transfer failed: {e}")

        # --- ACTIVE TASK TRACKER ---
        ch1, ch2 = st.columns([4, 1])
        ch1.subheader("📊 متابعة المقالات النشطة (The Pipeline)")
        curr_time = time.time()
        time_since_refresh = curr_time - st.session_state["admin_last_refresh"]
        if ch2.button("🔄 تحديث البيانات", type="primary", use_container_width=True):
            if time_since_refresh < ADMIN_REFRESH_COOLDOWN_SECONDS:
                mins_left = int((ADMIN_REFRESH_COOLDOWN_SECONDS - time_since_refresh) // 60)
                secs_left = int((ADMIN_REFRESH_COOLDOWN_SECONDS - time_since_refresh) % 60)
                st.warning(f"Cooldown active. Please wait {mins_left}m {secs_left}s.")
            else:
                st.session_state["admin_last_refresh"] = curr_time
                st.cache_data.clear()
                st.rerun()

        if not active_tasks:
            st.info("لا توجد مقالات نشطة في خط العمل حالياً.")
        else:
            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("إجمالي النشط", len(active_tasks))
            m2.metric("🚨 يحتاج تدخل", len(needs_action_tasks))
            m3.metric("🟠 ترجمة", sum(1 for t in active_tasks if get_phase_from_status(t.get("status")) == "Translation"))
            m4.metric("🔵 تدقيق", sum(1 for t in active_tasks if get_phase_from_status(t.get("status")) == "Review"))
            m5.metric("🟢 جاهز للتسليم", len(ready_tasks))

            st.markdown("")
            cf1, cf2 = st.columns([3, 1.5])
            quick_filter = cf1.radio(
                "عرض حسب الأولوية:",
                [
                    f"📋 الكل ({len(active_tasks)})",
                    f"🚨 يحتاج تدخل ({len(needs_action_tasks)})",
                    "⏳ قيد العمل",
                    f"🟢 جاهز للتسليم ({len(ready_tasks)})",
                ],
                horizontal=True,
                label_visibility="collapsed"
            )
            srch = cf2.text_input("🔍 بحث باسم المقالة أو المتطوع:", "", label_visibility="collapsed", placeholder="🔍 بحث باسم المقالة أو المتطوع...").strip().lower()

            t_opts = [""] + [e for e, d in vols.items() if "translator" in d.get("role") and d.get("status", "").lower() == "active"]
            r_opts = [""] + [e for e, d in vols.items() if "reviewer" in d.get("role") and d.get("status", "").lower() == "active"]
            rec_opts = [""] + [e for e, d in vols.items() if "recorder" in d.get("role") and d.get("status", "").lower() == "active"]

            displayed_count = 0
            for t in active_tasks:
                overdue = is_task_overdue(t)
                needs_action = overdue or t.get("status") == STATUS_REC_PENDING
                is_ready = t.get("status") == STATUS_REC_COMPLETED

                if quick_filter.startswith("🚨") and not needs_action:
                    continue
                elif quick_filter.startswith("⏳") and (needs_action or is_ready):
                    continue
                elif quick_filter.startswith("🟢") and not is_ready:
                    continue

                if srch:
                    search_blob = f"{t.get('doc_name', '')} {format_vol_name(t.get('translator'))} {format_vol_name(t.get('reviewer'))} {format_vol_name(t.get('recorder'))} {t.get('translator')} {t.get('reviewer')} {t.get('recorder')}".lower()
                    if srch not in search_blob:
                        continue

                displayed_count += 1
                d_id = t.get("doc_id")
                cur_status = t.get("status")
                cur_phase = get_phase_from_status(cur_status)
                overdue_tag = " &nbsp; `🔴 متأخر`" if overdue else ""

                sess_info = sessions_map.get(d_id)
                ai_badge = ""
                show_prewarm_review_btn = False
                is_partial_review = False

                if cur_phase == "Translation" and sess_info and sess_info.get("mode") in ["Translator Mode", ""]:
                    if sess_info["draft_status"] == "ready":
                        ai_badge = " &nbsp; `⚡ مسودة ترجمة جاهزة`"
                elif cur_phase == "Review":
                    if sess_info and sess_info.get("mode") == "Reviewer Mode":
                        if sess_info["draft_status"] == "ready":
                            ai_badge = " &nbsp; `⚡ مسودة تدقيق جاهزة`"
                        elif sess_info["draft_status"] == "partial":
                            ai_badge = f" &nbsp; `⚠️ تدقيق ناقص ({sess_info['done_count']}/{sess_info['total_count']})`"
                            show_prewarm_review_btn = True
                            is_partial_review = True
                        else:
                            show_prewarm_review_btn = True
                    else:
                        show_prewarm_review_btn = True

                with st.container(border=True):
                    ci, ca = st.columns([4.1, 1.3])
                    with ci:
                        st.markdown(f"**📄 [{t.get('doc_name')}](https://docs.google.com/document/d/{d_id}/edit)** &nbsp; `{get_status_badge(cur_status)}`{overdue_tag}{ai_badge}")
                        st.caption(build_progress_line(t))
                    with ca:
                        with st.popover("⚙️ إدارة المقالة", use_container_width=True):
                            if cur_status in ADMIN_STAGES:
                                stage_options = ADMIN_STAGES
                            else:
                                stage_options = [cur_status] + ADMIN_STAGES

                            def format_stage_opt(s):
                                if s == cur_status and s not in ADMIN_STAGES:
                                    return f"{s} (تلقائية - حالية)"
                                return s

                            new_s = st.selectbox(
                                "المرحلة الإدارية:",
                                stage_options,
                                index=stage_options.index(cur_status),
                                format_func=format_stage_opt,
                                key=f"s_{d_id}"
                            )

                            ct1, ct2 = st.columns([2, 1])
                            cur_t = t.get("translator") if t.get("translator") in t_opts else ""
                            new_t = ct1.selectbox("المترجم:", t_opts, index=t_opts.index(cur_t), format_func=lambda x: format_vol_name(x) if x else "AI Bypass / غير معين", key=f"t_{d_id}")
                            t_date = ct2.date_input("موعد الترجمة:", value=parse_sheet_date(t.get("t_due", "")), key=f"tdue_{d_id}")
                            new_t_due = t_date.strftime("%b %d") if t_date else ""

                            cr1, cr2 = st.columns([2, 1])
                            cur_r = t.get("reviewer") if t.get("reviewer") in r_opts else ""
                            new_r = cr1.selectbox("المدقق:", r_opts, index=r_opts.index(cur_r), format_func=lambda x: format_vol_name(x) if x else "غير معين", key=f"r_{d_id}")
                            r_date = cr2.date_input("موعد التدقيق:", value=parse_sheet_date(t.get("r_due", "")), key=f"rdue_{d_id}")
                            new_r_due = r_date.strftime("%b %d") if r_date else ""

                            skip_audio = st.checkbox("🚫 إعفاء المقالة من التسجيل الصوتي", value=(t.get("recorder") == "SKIP_AUDIO"), key=f"skip_{d_id}")

                            crec1, crec2 = st.columns([2, 1])
                            cur_rec = t.get("recorder") if t.get("recorder") in rec_opts else ""
                            new_rec = crec1.selectbox(
                                "المسجل الصوتي:",
                                rec_opts,
                                index=rec_opts.index(cur_rec),
                                format_func=lambda x: format_vol_name(x) if x else "غير معين",
                                disabled=skip_audio,
                                key=f"rec_{d_id}"
                            )
                            rec_date = crec2.date_input("موعد التسجيل:", value=parse_sheet_date(t.get("rec_due", "")), disabled=skip_audio, key=f"recdue_{d_id}")
                            new_rec_due = "" if skip_audio else (rec_date.strftime("%b %d") if rec_date else "")

                            c_save, c_unlock = st.columns(2)
                            if c_save.button("💾 حفظ التعديلات", key=f"b_up_{d_id}", type="primary", use_container_width=True):
                                if st.session_state.get(f"saving_{d_id}"):
                                    st.stop()
                                st.session_state[f"saving_{d_id}"] = True

                                if skip_audio:
                                    new_rec = "SKIP_AUDIO"
                                    if new_s in [STATUS_REC_PENDING, STATUS_REC_ASSIGNED, STATUS_REC_STARTED]:
                                        new_s = STATUS_REC_COMPLETED
                                elif new_rec and new_s == STATUS_REC_PENDING:
                                    new_s = STATUS_REC_ASSIGNED

                                assign_task_to_sheet(
                                    d_id, t.get("doc_name"), new_t, new_r, new_rec, new_s,
                                    t.get("final_due"), new_t_due, new_r_due, new_rec_due,
                                    audio_link=t.get("audio_link", "")
                                )

                                old_phase = get_phase_from_status(cur_status)
                                new_phase = get_phase_from_status(new_s)
                                phase_switched = (new_phase != old_phase)

                                old_t = t.get("translator", "")
                                old_r = t.get("reviewer", "")
                                old_rec = t.get("recorder", "")

                                t_n = vols.get(new_t, {}).get("name", "")
                                r_n = vols.get(new_r, {}).get("name", "")
                                rec_n = vols.get(new_rec, {}).get("name", "") if new_rec != "SKIP_AUDIO" else "Exempt"

                                emails_to_send = []
                                should_unlock = False

                                # 1. Cancellation emails: ONLY if the unassigned volunteer was the active-phase owner
                                if new_t != old_t and old_t and old_phase == "Translation":
                                    emails_to_send.append(format_cancellation_email(old_t, t.get("doc_name"), "Translation"))
                                    should_unlock = True

                                if new_r != old_r and old_r and old_phase == "Review":
                                    emails_to_send.append(format_cancellation_email(old_r, t.get("doc_name"), "Review"))
                                    should_unlock = True

                                if new_rec != old_rec and old_rec and old_rec != "SKIP_AUDIO" and old_phase == "Recording" and cur_status in [STATUS_REC_ASSIGNED, STATUS_REC_STARTED]:
                                    emails_to_send.append(format_cancellation_email(old_rec, t.get("doc_name"), "Recording"))

                                if phase_switched:
                                    should_unlock = True

                                # 2. New task notifications: ONLY for the active new_phase owner (never future phases)
                                if new_phase == "Translation" and new_t and (new_t != old_t or phase_switched):
                                    emails_to_send.append(format_role_notification_email(new_t, t.get("doc_name"), d_id, "Translation", t_n, r_n, rec_n, new_t_due))
                                elif new_phase == "Review" and new_r and (new_r != old_r or phase_switched):
                                    emails_to_send.append(format_role_notification_email(new_r, t.get("doc_name"), d_id, "Review", t_n, r_n, rec_n, new_r_due))
                                elif new_phase == "Recording" and new_rec and new_rec != "SKIP_AUDIO" and (new_rec != old_rec or phase_switched or cur_status == STATUS_REC_PENDING):
                                    emails_to_send.append(format_role_notification_email(new_rec, t.get("doc_name"), d_id, "Recording", t_n, r_n, rec_n, new_rec_due))

                                if should_unlock:
                                    admin_force_unlock(d_id)

                                if emails_to_send:
                                    send_bulk_system_emails(emails_to_send)
                                    st.toast(f"تم الحفظ وإرسال {len(emails_to_send)} إيميل!", icon="📧")
                                else:
                                    st.toast("تم حفظ التعديلات بنجاح!", icon="✅")
                                time.sleep(1.2)

                                st.session_state[f"saving_{d_id}"] = False
                                st.rerun()

                            if c_unlock.button("🔓 فك القفل", key=f"unlock_{d_id}", use_container_width=True):
                                admin_force_unlock(d_id)
                                st.success("تم فك قفل الجلسة مع الحفاظ على المسودة!")
                                time.sleep(1)
                                st.rerun()

                        # --- OPTIONAL PRE-WARM REVIEW BUTTON FOR ADMIN ---
                        if show_prewarm_review_btn:
                            rev_btn_label = "🔄 إكمال التدقيق" if is_partial_review else "⚡ تجهيز التدقيق"
                            if st.button(rev_btn_label, key=f"prewarm_rev_{d_id}", use_container_width=True):
                                row_idx, locked_by = ensure_session_row_for_admin(d_id)
                                if locked_by:
                                    st.session_state["admin_ai_notice"] = ("warning", f"⚠️ لا يمكن تجهيز التدقيق الآن لأن المقالة مفتوحة لدى {locked_by}.")
                                    st.rerun()

                                if is_partial_review and sess_info:
                                    prog = st.progress(0)
                                    with st.spinner(f"جاري إكمال فقرات التدقيق الناقصة لـ '{t.get('doc_name')}'..."):
                                        updated_segs = retry_incomplete_segments(sess_info["segments"], "Reviewer Mode", glossary_pairs_admin, progress_bar=prog)
                                        still_locked, who_locked = is_session_actively_locked(d_id)
                                        if still_locked:
                                            st.session_state["admin_ai_notice"] = ("warning", f"⚠️ فتح المتطوع ({who_locked}) المقالة أثناء التجهيز، تم التراجع حفاظاً على عمله.")
                                            st.rerun()
                                        st_tag, d_cnt, t_cnt = summarize_segments(updated_segs)
                                        if d_cnt > 0:
                                            save_draft_to_sheet(d_id, "", row_idx, updated_segs, mode="Reviewer Mode", keep_unlocked=True)
                                        if st_tag == "ready":
                                            st.session_state["admin_ai_notice"] = ("success", f"✅ اكتمل تجهيز مسودة التدقيق لـ '{t.get('doc_name')}' ({t_cnt} فقرة)!")
                                        else:
                                            err_txt = st.session_state.get("last_ai_error", "")
                                            st.session_state["admin_ai_notice"] = ("warning", f"⚠️ بقي {t_cnt - d_cnt} فقرة ناقصة في التدقيق. {f'السبب: {err_txt}' if err_txt else ''}")
                                    st.rerun()
                                else:
                                    paras = extract_text_from_drive(d_id, store_parent=False)
                                    if not paras:
                                        st.session_state["admin_ai_notice"] = ("error", f"❌ تعذّر قراءة نص '{t.get('doc_name')}' من Google Drive.")
                                        st.rerun()

                                    existing_trans = (
                                        sess_info["segments"]
                                        if (sess_info and sess_info.get("mode") == "Translator Mode")
                                        else None
                                    )
                                    prog = st.progress(0)
                                    t0 = time.time()
                                    with st.spinner(f"جاري تجهيز مسودة التدقيق والفروقات لـ '{t.get('doc_name')}'..."):
                                        rev_results = run_reviewer_ai_pipeline(
                                            paras, glossary_pairs_admin,
                                            existing_trans_segments=existing_trans,
                                            progress_bar=prog
                                        )
                                        elapsed = int(time.time() - t0)
                                        still_locked, who_locked = is_session_actively_locked(d_id)
                                        if still_locked:
                                            st.session_state["admin_ai_notice"] = ("warning", f"⚠️ فتح المتطوع ({who_locked}) المقالة أثناء التجهيز، تم التراجع حفاظاً على عمله.")
                                            st.rerun()
                                        st_tag, d_cnt, t_cnt = summarize_segments(rev_results)
                                        if d_cnt > 0:
                                            save_draft_to_sheet(d_id, "", row_idx, rev_results, mode="Reviewer Mode", keep_unlocked=True)
                                        if st_tag == "ready":
                                            st.session_state["admin_ai_notice"] = ("success", f"✅ مسودة التدقيق جاهزة للفتح الفوري لـ '{t.get('doc_name')}' ({t_cnt} فقرة في {elapsed} ثانية)!")
                                        else:
                                            err_txt = st.session_state.get("last_ai_error", "")
                                            st.session_state["admin_ai_notice"] = ("warning", f"⚠️ اكتمل {d_cnt}/{t_cnt} فقرة من التدقيق. {f'السبب: {err_txt}' if err_txt else ''}")
                                    st.rerun()

            if displayed_count == 0:
                st.info("لا توجد مقالات مطابقة لهذا الفلتر.")

    # ---------------------------------------------------------
    # TAB 2: TEAM OPERATIONS
    # ---------------------------------------------------------
    with tab_team:
        st.subheader("Manage Volunteer Access")
        try:
            res = sheets_service.spreadsheets().values().get(spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=VOLUNTEERS_RANGE).execute()
            vol_data = res.get("values", [])
            if not vol_data:
                vol_data = [["Email", "Name", "Role", "Status"]]
            df_vol = pd.DataFrame(vol_data[1:], columns=vol_data[0])
            edited_vol = st.data_editor(
                df_vol, num_rows="dynamic", use_container_width=True,
                column_config={
                    "Role": st.column_config.SelectboxColumn("Role", options=[
                        "translator", "reviewer", "recorder",
                        "translator, reviewer", "reviewer, recorder",
                        "translator, recorder", "translator, reviewer, recorder"
                    ], required=True),
                    "Status": st.column_config.SelectboxColumn("Status", options=["Active", "Suspended"], required=True),
                },
            )
            if st.button("💾 Save Volunteers", type="primary"):
                overwrite_sheet_data(VOLUNTEERS_RANGE, [edited_vol.columns.tolist()] + edited_vol.fillna("").values.tolist())
                st.success("Volunteers database updated!")
        except Exception as e:
            st.error(f"Error fetching volunteers: {e}")

        st.divider()
        st.subheader("Team Broadcast System")
        broadcast_subject = st.text_input("Subject")
        broadcast_message = st.text_area("Message Body", height=150)
        if st.button("🚀 Send Broadcast", type="primary"):
            if broadcast_subject and broadcast_message:
                active_emails = [email for email, d in vols.items() if d.get("status", "").lower() == "active"]
                if active_emails:
                    with st.spinner("Dispatching emails via secure SMTP..."):
                        try:
                            msg = EmailMessage()
                            msg.set_content(f"12-Step Translation Project Update:\n\n{broadcast_message}")
                            msg["Subject"] = f"[Coordinator Hub] {broadcast_subject}"
                            msg["From"] = st.secrets.get("SMTP_EMAIL", "admin@localhost")
                            msg["To"] = st.secrets.get("SMTP_EMAIL", "admin@localhost")
                            msg["Bcc"] = ", ".join(active_emails)

                            with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
                                server.login(st.secrets["SMTP_EMAIL"], st.secrets["SMTP_PASSWORD"])
                                server.send_message(msg)
                            st.success(f"Broadcast sent to {len(active_emails)} volunteers!")
                        except Exception as e:
                            st.error(f"Failed to send email. Error: {e}")
                else:
                    st.warning("No active volunteers found.")

        st.divider()
        with st.expander("🚨 Automated Overdue Nudges"):
            st.write("Click below to scan the active pipeline and email anyone who has missed their phase deadline.")
            if st.button("🔔 Send Overdue Reminders", type="primary"):
                with st.spinner("Scanning deadlines..."):
                    active = [t for t in fetch_assignments() if t.get("status") not in [STATUS_SUBMITTED, STATUS_REC_COMPLETED]]
                    reminders_sent = 0
                    today = datetime.today().date()

                    for t in active:
                        phase = get_phase_from_status(t.get("status", ""))
                        due_str, target_email = "", ""

                        if phase == "Translation":
                            due_str, target_email = t.get("t_due"), t.get("translator")
                        elif phase == "Review":
                            due_str, target_email = t.get("r_due"), t.get("reviewer")
                        elif phase == "Recording":
                            due_str, target_email = t.get("rec_due"), t.get("recorder")

                        if due_str and target_email and target_email != "SKIP_AUDIO":
                            due_date = parse_sheet_date(due_str)
                            if due_date and due_date < today:
                                send_system_email(target_email, f"Urgent: '{t.get('doc_name')}' is Overdue", f"Hello,\n\nOur records indicate that the {phase} phase for '{t.get('doc_name')}' was due on {due_str}.\n\nPlease log in to the portal to complete this task as soon as possible so the next volunteer can begin.")
                                reminders_sent += 1

                    st.success(f"Scanned pipeline. Sent {reminders_sent} overdue reminders!")

    # ---------------------------------------------------------
    # TAB 3: SYSTEM TOOLS
    # ---------------------------------------------------------
    with tab_sys:
        st.subheader("🤖 Automated Edition Prep-Bot")
        with st.container(border=True):
            c_link, c_year, c_month = st.columns([3, 1, 1])
            raw_link = c_link.text_input("🔗 Raw Folder Link (Google Drive):")
            years = [str(y) for y in range(datetime.now().year - 1, datetime.now().year + 3)]
            sel_year = c_year.selectbox("Year:", years, index=1)
            months = ["1 - January", "2 - February", "3 - March", "4 - April", "5 - May", "6 - June",
                      "7 - July", "8 - August", "9 - September", "10 - October", "11 - November", "12 - December"]
            sel_month = c_month.selectbox("Month:", months)

            if st.button("🚀 Trigger Preparation Bot", type="primary", use_container_width=True):
                if not raw_link:
                    st.error("❌ Please enter folder link.")
                else:
                    gas_webhook_url = st.secrets.get("GAS_WEBAPP_URL", "")
                    gas_token = st.secrets.get("GAS_ACCESS_TOKEN")

                    if not gas_webhook_url or not gas_token:
                        st.error("❌ Missing required GAS Webhook URL or Access Token in Streamlit Secrets.")
                    else:
                        with st.spinner("⏳ Sending command to Backend Bot..."):
                            try:
                                payload = {
                                    "url": raw_link,
                                    "year": sel_year,
                                    "monthNum": int(sel_month.split(" - ")[0]),
                                    "chatId": st.secrets.get("TELEGRAM_ADMIN_CHAT_ID", ""),
                                    "token": gas_token
                                }
                                response = requests.post(gas_webhook_url, json=payload, timeout=15)
                                if response.status_code == 200 and response.json().get("status") == "success":
                                    st.success(f"✅ {response.json().get('message')}")
                                else:
                                    st.error(f"⚠️ Error: {response.json().get('message', 'Unknown API Error')}")
                            except Exception as e:
                                st.error(f"Connection Error: {e}")

        st.divider()
        st.subheader("Live Terminology Editor")
        try:
            res = sheets_service.spreadsheets().values().get(spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=GLOSSARY_RANGE).execute()
            glos_data = res.get("values", [])
            headers = ["ID", "Category", "English", "Arabic"]
            rows_to_display = glos_data[1:] if (glos_data and len(glos_data[0]) == 4 and not glos_data[0][0].isdigit()) else glos_data
            cleaned_rows = [list(row) + [""] * (4 - len(row)) for row in rows_to_display]
            if not cleaned_rows:
                cleaned_rows = [["1", "General", "", ""]]

            df_glos = pd.DataFrame(cleaned_rows, columns=headers)
            edited_glos = st.data_editor(df_glos, num_rows="dynamic", use_container_width=True)
            if st.button("💾 Sync Glossary to AI", type="primary"):
                overwrite_sheet_data(GLOSSARY_RANGE, [edited_glos.columns.tolist()] + edited_glos.fillna("").values.tolist())
                st.success("Glossary synced successfully!")
                st.cache_data.clear()
        except Exception as e:
            st.error(f"Error fetching glossary: {e}")

        st.divider()
        st.subheader("🧹 Emergency Session Reset")
        if st.button("⚠️ Force Clear All Active Sessions", type="primary"):
            try:
                sheets_service.spreadsheets().values().clear(
                    spreadsheetId=GLOSSARY_SPREADSHEET_ID, range="'Sessions'!A2:Z"
                ).execute()
                st.session_state.clear()
                st.success("All locks and sessions have been purged!")
                time.sleep(1)
                st.rerun()
            except Exception as e:
                st.error(f"Failed to reset sessions: {e}")

    st.stop()

# ==========================================
# 5. USER INBOX & TASK DELEGATION
# ==========================================
if not st.session_state.get("source_file_id") and st.session_state.get("app_mode") != "Coordinator Hub":
    col_t, col_l = st.columns([5, 1])
    col_t.title("⚙ Arabic Essay Service Portal")
    if col_l.button("🚪 Logout", use_container_width=True):
        st.session_state.clear()
        st.rerun()

    st.subheader(f"👋 Welcome, {st.session_state.get('user_name')}")
    st.markdown("---")
    st.markdown("### 📬 Your Task Queue")

    assignments = fetch_assignments()
    my_tasks = []

    usr_email = st.session_state.get("user_email")
    for task in assignments:
        t_status = task.get("status")

        if task.get("translator") == usr_email and t_status in [STATUS_TRANS_ASSIGNED, STATUS_TRANS_STARTED]:
            my_tasks.append({**task, "task_mode": "Translator Mode"})
        elif task.get("reviewer") == usr_email and t_status in [STATUS_TRANS_COMPLETED, STATUS_REV_ASSIGNED, STATUS_REV_STARTED]:
            my_tasks.append({**task, "task_mode": "Reviewer Mode"})
        elif task.get("recorder") == usr_email and t_status in [STATUS_REC_PENDING, STATUS_REC_ASSIGNED, STATUS_REC_STARTED]:
            my_tasks.append({**task, "task_mode": "Recorder Mode"})

    if not my_tasks:
        st.success("🎉 You have no pending tasks in your queue. Great job!")
    else:
        vols = fetch_volunteers()
        for task in my_tasks:
            with st.container(border=True):
                c1, c2 = st.columns([4, 1.2])
                cur_s = task.get("status")
                task_mode = task.get("task_mode")

                t_name = vols.get(task.get("translator", ""), {}).get("name", "AI Bypass")
                r_name = vols.get(task.get("reviewer", ""), {}).get("name", "Pending")
                rec_name = vols.get(task.get("recorder", ""), {}).get("name", "Pending Match")

                if task_mode == "Translator Mode":
                    due_str = task.get('t_due')
                    roster_ui = f"👥 **Your Editor:** {r_name} &nbsp;|&nbsp; **Audio:** {rec_name}"
                elif task_mode == "Reviewer Mode":
                    due_str = task.get('r_due')
                    roster_ui = f"👥 **Translated by:** {t_name} &nbsp;|&nbsp; **Audio:** {rec_name}"
                else:
                    due_str = task.get('rec_due')
                    roster_ui = f"👥 **Translator:** {t_name} &nbsp;|&nbsp; **Editor:** {r_name}"

                badge = "🟠" if "Assigned" in cur_s else ("🟡" if "Started" in cur_s else "⏳")
                with c1:
                    st.markdown(f"### 📄 **[{task.get('doc_name')}](https://docs.google.com/document/d/{task.get('doc_id')}/edit)**")
                    st.caption(f"Current Stage: `{badge} {cur_s}` | **Phase Deadline:** `{due_str if due_str else 'N/A'}`")
                    st.info(roster_ui)
                with c2:
                    st.write("")
                    btn_text = "🔄 Continue Working" if "Started" in cur_s else "🚀 Start Work"
                    if st.button(btn_text, key=f"start_{task.get('doc_id')}", type="primary", use_container_width=True):
                        if cur_s in [STATUS_TRANS_ASSIGNED]:
                            update_assignment_status(task.get("doc_id"), STATUS_TRANS_STARTED)
                        elif cur_s in [STATUS_TRANS_COMPLETED, STATUS_REV_ASSIGNED]:
                            update_assignment_status(task.get("doc_id"), STATUS_REV_STARTED)
                        elif cur_s in [STATUS_REC_PENDING, STATUS_REC_ASSIGNED]:
                            update_assignment_status(task.get("doc_id"), STATUS_REC_STARTED)

                        st.session_state["app_mode"] = task_mode
                        st.session_state["active_task"] = task
                        st.session_state["source_file_id"] = task.get("doc_id")
                        st.rerun()
    st.stop()


# ==========================================
# 6. ACTIVE WORKSPACE
# ==========================================
app_mode = st.session_state.get("app_mode")
task = st.session_state.get("active_task")

if not task:
    st.session_state["source_file_id"] = None
    st.rerun()

file_id = task.get("doc_id")

# ---------------------------------------------------------
# RECORDER WORKSPACE
# ---------------------------------------------------------
if app_mode == "Recorder Mode":
    c1, c2 = st.columns([5, 1])
    c1.markdown(f"## 🎙️ Recording Studio: `{task.get('doc_name')}`")
    if c2.button("⬅️ Back to Inbox", use_container_width=True):
        st.session_state.update({"active_task": None, "source_file_id": None, "app_mode": "Volunteer Dashboard"})
        st.rerun()
    st.markdown(f"[🔗 Open Original Document](https://docs.google.com/document/d/{file_id}/edit)")

    paras = extract_text_from_drive(file_id)
    ar_paras = [p.get("text", "") for p in (paras or []) if re.search(r"[\u0600-\u06FF]", p.get("text", ""))]

    if not ar_paras:
        st.error("⚠️ تنبيه: هذا الملف في Google Drive لا يحتوي على نص عربي بعد! يرجى عدم تسجيله وإبلاغ المدير لإعادته إلى مرحلة الترجمة أو التدقيق.")
        st.stop()

    st.markdown("<div class='sticky-recorder'>", unsafe_allow_html=True)
    c_rec, c_up = st.columns(2)
    recorded_audio = c_rec.audio_input("🎙️ Record from mic:", key=f"mic_{file_id}")
    uploaded_audio = c_up.file_uploader("📂 Upload audio (MP3/WAV):", type=["mp3", "wav", "m4a"], key=f"up_{file_id}")
    final_audio = recorded_audio or uploaded_audio

    if final_audio:
        st.audio(final_audio)
        btn1, btn2 = st.columns([3, 1])
        with btn1:
            if st.button("🚀 Upload & Complete Task", type="primary", use_container_width=True):
                with st.spinner("Processing & Uploading... (this may take a moment if converting formats)"):
                    file_link = upload_audio_to_drive(final_audio, task.get("doc_name"), st.session_state.get("active_task_parent_folder", ""))
                    if file_link:
                        update_assignment_audio_link(file_id, file_link)
                        update_assignment_status(file_id, STATUS_REC_COMPLETED)
                        admin_mail = st.secrets.get("ADMIN_EMAIL", "")
                        send_system_email(admin_mail, f"🎙️ Audio Ready: {task.get('doc_name')}", f"Hello,\n\n{st.session_state.get('user_name')} has successfully uploaded the audio for '{task.get('doc_name')}'.\n\nIt is now ready for deployment in the Coordinator Hub.")
                        st.session_state.update({"active_task": None, "source_file_id": None, "app_mode": "Volunteer Dashboard"})
                        st.rerun()
                    else:
                        st.error("❌ فشل رفع الملف الصوتي إلى Google Drive. يرجى المحاولة مرة أخرى.")

        with btn2:
            with st.popover("🗑️ حذف التسجيل", use_container_width=True):
                st.warning("هل أنت متأكد من رغبتك في حذف هذا التسجيل والبدء من جديد؟")
                if st.button("نعم، احذف", type="primary", use_container_width=True):
                    if f"mic_{file_id}" in st.session_state:
                        del st.session_state[f"mic_{file_id}"]
                    if f"up_{file_id}" in st.session_state:
                        del st.session_state[f"up_{file_id}"]
                    st.rerun()

    st.markdown("</div>", unsafe_allow_html=True)
    st.divider()
    st.markdown(f"<div class='reading-mode'>{'<br><br>'.join(ar_paras)}</div>", unsafe_allow_html=True)

    st.stop()

# ---------------------------------------------------------
# TRANSLATOR / REVIEWER WORKSPACE
# ---------------------------------------------------------
def sync_ui_widgets_to_state():
    if st.session_state.get("processed_data"):
        for i, item in enumerate(st.session_state["processed_data"]):
            t_key = f"edit_{file_id}_{i}" if app_mode == "Translator Mode" else f"edit_ar_{file_id}_{i}"
            c_key = f"chk_{file_id}_{i}"
            if t_key in st.session_state:
                item["user_arabic"] = st.session_state[t_key]
            if c_key in st.session_state:
                item["is_approved"] = st.session_state[c_key]

def flush_and_save_draft():
    sync_ui_widgets_to_state()
    if st.session_state.get("processed_data"):
        has_valid_arabic = any(
            re.search(r"[\u0600-\u06FF]", str(item.get("user_arabic", "")))
            for item in st.session_state["processed_data"]
        )
        if has_valid_arabic:
            save_draft_to_sheet(
                file_id,
                st.session_state.get("user_email"),
                st.session_state.get("session_row_index"),
                st.session_state.get("processed_data"),
                mode=app_mode,
            )

glossary_pairs = fetch_glossary_pairs()
glossary_term_count = len(glossary_pairs)
c1, c2 = st.columns([3.5, 2.5])
c1.markdown(f"## 📝 Workspace: `{task.get('doc_name', 'Document')}`")
with c2:
    b_col, s_col, g_col = st.columns([1, 1.1, 1.3])
    if b_col.button("⬅️ Back", use_container_width=True):
        flush_and_save_draft()
        release_lock_keep_draft(file_id, st.session_state.get("session_row_index"))
        st.session_state.update({
            "active_task": None,
            "source_file_id": None,
            "processed_data": None,
            "review_unlocked": False,
            "app_mode": "Volunteer Dashboard"
        })
        st.rerun()
    if s_col.button("💾 Save Draft", use_container_width=True):
        flush_and_save_draft()
        st.toast("Draft saved successfully!", icon="💾")
    if glossary_term_count > 0:
        g_col.success(f"📖 {glossary_term_count} terms")
    else:
        g_col.warning("⚠️ No Glossary")

if not st.session_state.get("processed_data"):
    lock = manage_document_lock(file_id, st.session_state.get("user_email"), expected_mode=app_mode)
    if lock["status"] == "blocked":
        st.error(f"🛑 **Locked:** by `{lock.get('locked_by')}`.")
        st.stop()
    elif lock["status"] == "recovered":
        st.session_state.update({"session_row_index": lock["row_index"], "processed_data": lock["data"]})
        acquire_document_lock(file_id, st.session_state.get("user_email"), lock["row_index"])
        st.success("⚡ مسودة الذكاء الاصطناعي جاهزة ومسترجعة فوراً — يمكنك البدء مباشرة.")
    elif lock["status"] == "clear":
        st.session_state["session_row_index"] = lock["row_index"]
        acquire_document_lock(file_id, st.session_state.get("user_email"), lock["row_index"])
        paras = extract_text_from_drive(file_id)

        if not paras:
            st.error("❌ تعذّر قراءة نص المقالة من Google Drive أو أن الملف فارغ.")
            st.stop()

        progress_bar = st.progress(0)
        st.info("⏳ جاري معالجة المقالة عبر الذكاء الاصطناعي... يرجى الانتظار وعدم تحديث الصفحة لتجنب فقدان البيانات.")

        if app_mode == "Translator Mode":
            processed_results, _ = run_translator_ai_pipeline(paras, glossary_pairs, progress_bar=progress_bar)
        else:
            processed_results = run_reviewer_ai_pipeline(
                paras, glossary_pairs,
                existing_trans_segments=lock.get("pretranslated_segments"),
                progress_bar=progress_bar
            )

        has_valid_output = any(
            re.search(r"[\u0600-\u06FF]", str(item.get("user_arabic", "")))
            for item in processed_results
        )
        if has_valid_output:
            save_draft_to_sheet(
                file_id,
                st.session_state.get("user_email"),
                st.session_state.get("session_row_index"),
                processed_results,
                mode=app_mode,
            )

        st.session_state["processed_data"] = processed_results
        st.rerun()

# Show exact Gemini API error details + one-click retry if any segments are incomplete
empty_segments_count = sum(
    1 for item in st.session_state.get("processed_data", [])
    if not is_segment_complete(item)
)
if empty_segments_count > 0:
    err_detail = st.session_state.get("last_ai_error", "")
    st.warning(f"⚠️ تنبيه: توجد {empty_segments_count} فقرة لم تكتمل ترجمتها.")
    if err_detail:
        st.error(f"سبب توقف الذكاء الاصطناعي: `{err_detail}`")
    if st.button("🔄 إعادة توليد الفقرات الفارغة بالذكاء الاصطناعي", type="primary"):
        with st.spinner("جاري إعادة معالجة الفقرات الفارغة..."):
            st.session_state["processed_data"] = retry_incomplete_segments(
                st.session_state["processed_data"], app_mode, glossary_pairs
            )
            flush_and_save_draft()
            st.rerun()

approved_count, finalized_data, state_modified = 0, [], False
st.divider()

for i, item in enumerate(st.session_state.get("processed_data", [])):
    seg_id = item.get("id", i + 1)
    with st.container(border=True):
        if app_mode == "Translator Mode":
            st.markdown(f"### Segment {seg_id}")
            c_en, c_ar = st.columns(2)
            c_en.info(item.get("english", ""))
            if item.get("glossary_notes") and item.get("glossary_notes") != "None":
                c_en.caption(f"💡 {item.get('glossary_notes')}")
            final_text = c_ar.text_area("Final text", value=item.get("user_arabic", ""), height=120, key=f"edit_{file_id}_{i}", label_visibility="collapsed")
            if final_text != item.get("user_arabic"):
                item["user_arabic"] = final_text
                state_modified = True
        else:
            color = "🟢" if item.get("status") == "perfect" else ("🟡" if item.get("status") == "minor_edits" else "🔴")
            st.markdown(f"### Segment {seg_id} | Status: {color} {item.get('status').upper()}")
            c_en, c_ar = st.columns(2)
            c_en.info(item.get("english", ""))
            c_ar.markdown(generate_html_diff(item.get("original_arabic", ""), item.get("suggested_arabic", "")), unsafe_allow_html=True)
            c_ar.expander("💡 Reasoning").write(item.get("reasoning", ""))
            final_text = c_ar.text_area("Final Output", value=item.get("user_arabic", ""), height=120, key=f"edit_ar_{file_id}_{i}", label_visibility="collapsed")
            if final_text != item.get("user_arabic"):
                item["user_arabic"] = final_text
                state_modified = True

        chk = st.checkbox(f"✅ Approve Segment {seg_id}", key=f"chk_{file_id}_{i}", value=item.get("is_approved", False))
        if chk != item.get("is_approved"):
            item["is_approved"] = chk
            state_modified = True
        if chk:
            approved_count += 1
            finalized_data.append({
                "final_arabic": final_text,
                "ar_start": item.get("ar_start"),
                "ar_end": item.get("ar_end"),
                "en_start": item.get("en_start")
            })

if state_modified:
    save_draft_to_sheet(
        file_id,
        st.session_state.get("user_email"),
        st.session_state.get("session_row_index"),
        st.session_state.get("processed_data"),
        mode=app_mode,
    )

st.divider()
total_segments = len(st.session_state.get("processed_data", []))
st.write(f"### **Approved Segments: {approved_count} / {total_segments}**")

if approved_count == total_segments and total_segments > 0:
    st.success("🎉 All segments approved!")
    if "review_unlocked" not in st.session_state:
        st.session_state["review_unlocked"] = False
    if not st.session_state["review_unlocked"]:
        st.error("🚨 **CRITICAL STEP:** Verify narrative flow.")
        if st.button("👀 Confirm final text"):
            st.session_state["review_unlocked"] = True
            st.rerun()
    else:
        if st.button("🚀 Push to Drive & Conclude", type="primary", use_container_width=True):
            if st.session_state.get(f"pushing_{file_id}"):
                st.stop()
            st.session_state[f"pushing_{file_id}"] = True

            with st.spinner("Processing Drive updates..."):
                has_index_anchors = any(
                    i.get("ar_start") is not None and i.get("ar_end") is not None
                    for i in finalized_data
                )
                if has_index_anchors:
                    success, err_msg = push_to_drive_reviewer(file_id, finalized_data)
                else:
                    success, err_msg = push_to_drive_translator(file_id, finalized_data)

                if success and not verify_drive_has_arabic(file_id):
                    success = False
                    err_msg = "تعذّر التحقق من وجود النص العربي داخل ملف Google Drive بعد الرفع."

                if not success:
                    st.session_state[f"pushing_{file_id}"] = False
                    st.error(f"❌ فشل رفع الترجمة إلى Google Drive: {err_msg}")
                else:
                    fresh_assignments = fetch_assignments()
                    fresh_task = next((t for t in fresh_assignments if t.get("doc_id") == file_id), task)

                    t_email = fresh_task.get("translator", "")
                    r_email = fresh_task.get("reviewer", "")
                    rec_email = fresh_task.get("recorder", "")

                    if app_mode == "Translator Mode":
                        new_status = STATUS_REV_ASSIGNED if r_email else STATUS_TRANS_COMPLETED
                        if new_status == STATUS_REV_ASSIGNED:
                            vols = fetch_volunteers()
                            t_n = vols.get(t_email, {}).get("name", "")
                            r_n = vols.get(r_email, {}).get("name", "")
                            rec_n = vols.get(rec_email, {}).get("name", "")
                            send_bulk_system_emails([format_role_notification_email(r_email, fresh_task.get('doc_name'), file_id, "Review", t_n, r_n, rec_n, fresh_task.get('r_due', ''))])
                    else:
                        if rec_email == "SKIP_AUDIO":
                            new_status = STATUS_REC_COMPLETED
                        else:
                            new_status = STATUS_REC_ASSIGNED if rec_email else STATUS_REC_PENDING

                        if new_status == STATUS_REC_ASSIGNED:
                            vols = fetch_volunteers()
                            t_n = vols.get(t_email, {}).get("name", "")
                            r_n = vols.get(r_email, {}).get("name", "")
                            rec_n = vols.get(rec_email, {}).get("name", "")
                            send_bulk_system_emails([format_role_notification_email(rec_email, fresh_task.get('doc_name'), file_id, "Recording", t_n, r_n, rec_n, fresh_task.get('rec_due', ''))])

                    update_assignment_status(file_id, new_status)
                    release_document_lock(st.session_state.get("session_row_index"))
                    st.session_state[f"pushing_{file_id}"] = False
                    st.session_state.update({
                        "active_task": None,
                        "source_file_id": None,
                        "processed_data": None,
                        "review_unlocked": False,
                        "app_mode": "Volunteer Dashboard"
                    })
                    st.rerun()
