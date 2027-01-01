import base64
from datetime import datetime
import difflib
from email.message import EmailMessage
import gc
import html as html_lib
import json
import os
import re
import shutil
import smtplib
import subprocess
import tempfile
import threading
import time

from google.oauth2 import service_account
from googleapiclient.discovery import build
import requests
import streamlit as st

# ==========================================
# 1. CONSTANTS & WORKFLOW STAGES
# ==========================================
GLOSSARY_SPREADSHEET_ID = "1oc4TCY_iK9R7mBiXgb5rKWssjmrQywYg6UpOBXx8pUQ"
GLOSSARY_RANGE = "'المصطلحات'!A:D"
GLOSSARY_DATA_RANGE = "'المصطلحات'!C:D"
SESSIONS_RANGE = "'Sessions'!A:Z"
VOLUNTEERS_RANGE = "'Volunteers'!A:D"
ASSIGNMENTS_RANGE = "'Assignments'!A:K"

DOC_SEPARATOR = "--- Original English Document ---"

LOCK_TIMEOUT_SECONDS = 14400
ADMIN_REFRESH_COOLDOWN_SECONDS = 600
SMTP_TIMEOUT_SECONDS = 10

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

ADMIN_STAGES = [
    STATUS_TRANS_ASSIGNED,
    STATUS_REV_ASSIGNED,
    STATUS_REC_PENDING,
    STATUS_REC_ASSIGNED,
    STATUS_REC_COMPLETED,
    STATUS_SUBMITTED,
]

VALID_DOC_PROFILES = {"auto", "typical", "special"}
VALID_TABLE_OUTPUTS = {"native_table", "bullets"}
VALID_CLEAN_PDF_MODES = {"auto", "off", "on"}
DEFAULT_FORMAT_PREFS = {
    "doc_profile": "auto",
    "table_output": "native_table",
    "clean_pdf_breaks": "auto",
}

AUTO_CLEAN_PDF_MIN_BROKEN_LINES = 4

_NUMBERED_GLYPH_TYPES = {
    "DECIMAL",
    "ZERO_DECIMAL",
    "UPPER_ALPHA",
    "ALPHA",
    "UPPER_ROMAN",
    "ROMAN",
}

_HEADING_STYLE_MAP = {
    "title": "TITLE",
    "heading_1": "HEADING_1",
    "heading_2": "HEADING_2",
    "heading_3": "HEADING_3",
}

_THREAD_LOCAL = threading.local()
_EMAIL_REGEX = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
_MD_BOLD_RE = re.compile(r"\*\*([^\*\n]+?)\*\*")
_TERMINAL_PUNCT_RE = re.compile(r'(?:(?<!\.)\.|[!؟\?:])[»”"\'\)\]]*$')
_CONTINUATION_END_RE = re.compile(r"(?:\.\.\.|…|[,،؛;\-–—])\s*$")
_LIST_OR_SIG_START_RE = re.compile(r"^\s*(?:\d+[\.\)\-]|[-–—•●◦▪▫])\s*")
_NATURAL_SPLIT_RE = re.compile(r"(\d+)")
_LEADING_ARTICLE_NUM_RE = re.compile(
    r"^\s*(?:#|article\s*|مقالة\s*)?(\d{1,3})(?:\s*[\.\-\)_:]|\s+)",
    re.IGNORECASE,
)

_EN_DANGLING_WORDS = {
    "a", "an", "the", "of", "to", "in", "on", "at", "by", "for", "with",
    "from", "into", "and", "or", "but", "as", "while", "that", "which",
    "who", "my", "his", "her", "our", "their", "your", "was", "were",
    "is", "are", "be", "had", "have", "has", "not", "only", "even",
    "both", "very", "so", "than", "then", "because", "when", "where",
    "about", "through", "between", "without", "within", "after", "before",
}

_AR_DANGLING_WORDS = {
    "و", "في", "على", "عن", "إلى", "الى", "من", "مع", "أن", "ان", "إن",
    "كان", "كانت", "كنت", "أما", "اما", "وبينما", "بينما", "لأن", "لان",
    "حتى", "ثم", "أو", "او", "بل", "لكن", "غير", "منذ", "خلال", "نحو",
    "تجاه", "ضد", "بين", "عند", "لذا", "هذا", "هذه", "تلك", "ذلك",
    "أنا", "انا", "هو", "هي", "نحن", "هم", "قد", "لقد", "ما", "لا",
    "لم", "لن", "زلت", "التي", "الذي", "الذين", "اللواتي",
}


# ==========================================
# 2. THREAD-SAFE GOOGLE API CLIENTS & CACHE CONTROL
# ==========================================
@st.cache_resource
def _get_credentials():
    creds_dict = dict(st.secrets["gcp_service_account"])
    return service_account.Credentials.from_service_account_info(
        creds_dict,
        scopes=[
            "https://www.googleapis.com/auth/documents",
            "https://www.googleapis.com/auth/drive",
            "https://www.googleapis.com/auth/spreadsheets",
        ],
    )


def _build_fresh_google_services():
    credentials = _get_credentials()
    return (
        build("docs", "v1", credentials=credentials, cache_discovery=False),
        build("drive", "v3", credentials=credentials, cache_discovery=False),
        build("sheets", "v4", credentials=credentials, cache_discovery=False),
    )


def _reset_thread_google_services():
    for attr in ("docs_svc", "drive_svc", "sheets_svc"):
        if hasattr(_THREAD_LOCAL, attr):
            delattr(_THREAD_LOCAL, attr)


def get_google_services():
    """Returns per-thread Google API clients to eliminate httplib2 socket collisions across concurrent users."""
    try:
        if not getattr(_THREAD_LOCAL, "sheets_svc", None):
            docs_svc, drive_svc, sheets_svc = _build_fresh_google_services()
            _THREAD_LOCAL.docs_svc = docs_svc
            _THREAD_LOCAL.drive_svc = drive_svc
            _THREAD_LOCAL.sheets_svc = sheets_svc
        return _THREAD_LOCAL.docs_svc, _THREAD_LOCAL.drive_svc, _THREAD_LOCAL.sheets_svc
    except Exception as e:
        _reset_thread_google_services()
        try:
            st.error(f"Google Auth Error: {e}")
        except Exception:
            pass
        return None, None, None


def clear_all_caches():
    st.cache_data.clear()


# ==========================================
# 3. NATURAL SORTING, DATE, PHASE, URL & DIFF UTILITIES
# ==========================================
def extract_article_number(doc_name: str):
    """Extracts leading article number (1..999) from filenames like '3. DDDD_T - 712 - ...'."""
    m = _LEADING_ARTICLE_NUM_RE.match(str(doc_name or ""))
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None


def natural_sort_key(text: str):
    """Natural human sort key so '2. Title' always precedes '10. Title' and numbered items precede unnumbered."""
    parts = _NATURAL_SPLIT_RE.split(str(text or "").strip().lower())
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts if p)


def parse_sheet_date(d_str):
    if not d_str:
        return None
    s = str(d_str).strip()
    if not s:
        return None

    full_formats = (
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%b %d, %Y",
        "%B %d, %Y",
        "%b %d %Y",
        "%B %d %Y",
        "%d-%b-%Y",
        "%d-%B-%Y",
        "%d %b %Y",
        "%d %B %Y",
        "%d-%b-%y",
        "%b-%d-%y",
        "%m/%d/%Y",
        "%d/%m/%Y",
        "%m-%d-%Y",
        "%d-%m-%Y",
        "%m/%d/%y",
        "%d/%m/%y",
    )
    for fmt in full_formats:
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            continue

    today = datetime.today().date()
    yearless_formats = (
        "%b %d %Y",
        "%B %d %Y",
        "%d %b %Y",
        "%d %B %Y",
        "%d-%b %Y",
        "%b-%d %Y",
        "%d-%B %Y",
        "%B-%d %Y",
    )
    for fmt in yearless_formats:
        candidates = []
        for yr in (today.year - 1, today.year, today.year + 1):
            try:
                candidates.append(datetime.strptime(f"{s} {yr}", fmt).date())
            except Exception:
                continue
        if candidates:
            return min(candidates, key=lambda dt: abs((dt - today).days))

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
    phase = get_phase_from_status(task.get("status", ""))
    due_str = ""
    if phase == "Translation":
        due_str = task.get("t_due", "")
    elif phase == "Review":
        due_str = task.get("r_due", "")
    elif phase == "Recording":
        due_str = task.get("rec_due", "")

    due_date = parse_sheet_date(due_str)
    return bool(due_date and due_date < datetime.today().date())


def extract_id_from_url(url):
    if not url:
        return None
    for pattern in (r"folders/([a-zA-Z0-9-_]+)", r"d/([a-zA-Z0-9-_]+)", r"id=([a-zA-Z0-9-_]+)"):
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None


def generate_html_diff(original, suggested):
    orig_s = str(original or "")
    sugg_s = str(suggested or "")
    if not orig_s or orig_s.startswith("[MISSING"):
        return (
            "<div dir='rtl' style='text-align: right; color: #0369a1; background-color: #e0f2fe; "
            "padding: 10px; border-radius: 5px; font-family: \"Cairo\";'>✨ Initial AI Draft</div>"
        )
    if orig_s.strip() == sugg_s.strip():
        return (
            "<div dir='rtl' style='text-align: right; color: #155724; background-color: #d4edda; "
            "padding: 10px; border-radius: 5px; font-family: \"Cairo\";'>✨ Perfect Match — No Edits Needed</div>"
        )
    diff = difflib.ndiff(orig_s.split(), sugg_s.split())
    html = [
        "<div dir='rtl' style='font-family: \"Cairo\", sans-serif; font-size: 18px; line-height: 2; "
        "text-align: right; background-color: #f8f9fa; padding: 15px; border-radius: 8px; border: 1px solid #e9ecef;'>"
    ]
    for word in diff:
        token = html_lib.escape(word[2:])
        if word.startswith("- "):
            html.append(
                f"<span style='background-color: #ffcdd2; color: #b71c1c; text-decoration: line-through; "
                f"padding: 2px; border-radius: 4px;'>{token}</span>"
            )
        elif word.startswith("+ "):
            html.append(
                f"<span style='background-color: #c8e6c9; color: #1b5e20; font-weight: bold; "
                f"padding: 2px; border-radius: 4px;'>{token}</span>"
            )
        elif word.startswith("  "):
            html.append(f"<span style='color: #212529;'>{token}</span>")
    html.append("</div>")
    return " ".join(html)


def generate_cell_html_diff(original, suggested):
    """Compact inline RTL diff for table cells in Reviewer Mode."""
    orig_s = str(original or "").strip()
    sugg_s = str(suggested or "").strip()
    if orig_s == sugg_s:
        return ""
    if not orig_s:
        return (
            f"<div class='tbl-cell-diff' dir='rtl'>"
            f"<span class='tbl-diff-add'>{html_lib.escape(sugg_s)}</span></div>"
        )
    diff = difflib.ndiff(orig_s.split(), sugg_s.split())
    parts = ["<div class='tbl-cell-diff' dir='rtl'>"]
    for word in diff:
        token = html_lib.escape(word[2:])
        if word.startswith("- "):
            parts.append(f"<span class='tbl-diff-del'>{token}</span>")
        elif word.startswith("+ "):
            parts.append(f"<span class='tbl-diff-add'>{token}</span>")
        elif word.startswith("  "):
            parts.append(f"<span>{token}</span>")
    parts.append("</div>")
    return " ".join(parts)


# ==========================================
# 4. POOLED & VALIDATED SYSTEM EMAILS
# ==========================================
def _is_valid_email(addr: str) -> bool:
    if not addr or not isinstance(addr, str):
        return False
    return bool(_EMAIL_REGEX.match(addr.strip()))


def send_system_email(to_email, subject, body):
    sent_cnt, errs = send_bulk_system_emails([{"to": to_email, "subject": subject, "body": body}])
    return sent_cnt > 0, (errs[0] if errs else "")


def send_bulk_system_emails(messages):
    """Sends multiple emails over a single pooled SMTP_SSL connection with strict validation and 10s timeout."""
    if not messages:
        return 0, []

    smtp_user = str(st.secrets.get("SMTP_EMAIL", "")).strip()
    smtp_pass = str(st.secrets.get("SMTP_PASSWORD", "")).strip()
    if not _is_valid_email(smtp_user) or not smtp_pass:
        return 0, ["بيانات SMTP_EMAIL أو SMTP_PASSWORD غير مكتملة في Streamlit Secrets."]

    valid_msgs = []
    errors = []
    for m in messages:
        to_addr = str(m.get("to", "")).strip()
        if not to_addr:
            continue
        if not _is_valid_email(to_addr):
            errors.append(f"عنوان بريد غير صالح تم تخطيه: '{to_addr}'")
            continue
        valid_msgs.append({
            "to": to_addr,
            "subject": str(m.get("subject", "")).strip(),
            "body": str(m.get("body", "")),
        })

    if not valid_msgs:
        return 0, errors

    sent_count = 0
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=SMTP_TIMEOUT_SECONDS) as server:
            server.login(smtp_user, smtp_pass)
            for m in valid_msgs:
                try:
                    msg = EmailMessage()
                    msg.set_content(m["body"])
                    msg["Subject"] = m["subject"]
                    msg["From"] = smtp_user
                    msg["To"] = m["to"]
                    server.send_message(msg)
                    sent_count += 1
                except Exception as item_err:
                    errors.append(f"{m['to']}: {item_err}")
    except Exception as conn_err:
        errors.append(f"خطأ اتصال SMTP: {conn_err}")

    return sent_count, errors


def send_bcc_broadcast(recipients, subject, body):
    """Validates recipient emails and dispatches a single BCC broadcast with 10s SMTP timeout."""
    smtp_user = str(st.secrets.get("SMTP_EMAIL", "")).strip()
    smtp_pass = str(st.secrets.get("SMTP_PASSWORD", "")).strip()
    if not _is_valid_email(smtp_user) or not smtp_pass:
        return 0, "بيانات SMTP_EMAIL أو SMTP_PASSWORD غير مكتملة في Streamlit Secrets."

    clean_bcc = []
    invalid_addrs = []
    seen = set()
    for raw in recipients or []:
        addr = str(raw).strip().lower()
        if not addr or addr in seen:
            continue
        seen.add(addr)
        if _is_valid_email(addr):
            clean_bcc.append(addr)
        else:
            invalid_addrs.append(addr)

    if invalid_addrs:
        return 0, f"عناوين بريد غير صالحة في قائمة المستلمين: {', '.join(invalid_addrs)}"
    if not clean_bcc:
        return 0, "لا يوجد أي عنوان بريد إلكتروني صالح للإرسال."

    try:
        msg = EmailMessage()
        msg.set_content(f"12-Step Translation Project Update:\n\n{body}")
        msg["Subject"] = f"[Coordinator Hub] {subject}"
        msg["From"] = smtp_user
        msg["To"] = smtp_user
        msg["Bcc"] = ", ".join(clean_bcc)
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=SMTP_TIMEOUT_SECONDS) as server:
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
        return len(clean_bcc), ""
    except Exception as e:
        return 0, str(e)


def format_cancellation_email(target_email, doc_name, role):
    subject = f"⚪ Task Reassigned: {doc_name}"
    body = (
        f"Hello,\n\nYou have been unassigned from the {role} phase for '{doc_name}'.\n\n"
        "This task has been routed to another volunteer, and you no longer need to work on it. "
        "Thank you for your continued dedication!"
    )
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


def transition_task_and_notify(
    task,
    new_t,
    new_r,
    new_rec,
    new_s,
    new_t_due,
    new_r_due,
    new_rec_due,
    skip_audio,
    vols,
    send_emails=True,
    email_outbox=None,
):
    """Single source of truth for admin task updates, session unlocking, and strictly active-phase emails."""
    d_id = task.get("doc_id")
    doc_name = task.get("doc_name")
    cur_status = task.get("status", "")

    if skip_audio:
        new_rec = "SKIP_AUDIO"
        if new_s in [STATUS_REC_PENDING, STATUS_REC_ASSIGNED, STATUS_REC_STARTED]:
            new_s = STATUS_REC_COMPLETED
    elif new_rec and new_s == STATUS_REC_PENDING:
        new_s = STATUS_REC_ASSIGNED

    assign_task_to_sheet(
        d_id, doc_name, new_t, new_r, new_rec, new_s,
        task.get("final_due", ""), new_t_due, new_r_due, new_rec_due,
        audio_link=task.get("audio_link", ""),
        row_index=task.get("row_index"),
    )

    old_phase = get_phase_from_status(cur_status)
    new_phase = get_phase_from_status(new_s)
    phase_switched = (new_phase != old_phase)

    old_t = task.get("translator", "")
    old_r = task.get("reviewer", "")
    old_rec = task.get("recorder", "")

    t_n = vols.get(new_t, {}).get("name", "")
    r_n = vols.get(new_r, {}).get("name", "")
    rec_n = vols.get(new_rec, {}).get("name", "") if new_rec != "SKIP_AUDIO" else "Exempt"

    emails_to_send = []
    should_unlock = False

    if new_t != old_t and old_t and old_phase == "Translation":
        emails_to_send.append(format_cancellation_email(old_t, doc_name, "Translation"))
        should_unlock = True

    if new_r != old_r and old_r and old_phase == "Review":
        emails_to_send.append(format_cancellation_email(old_r, doc_name, "Review"))
        should_unlock = True

    if (
        new_rec != old_rec
        and old_rec
        and old_rec != "SKIP_AUDIO"
        and old_phase == "Recording"
        and cur_status in [STATUS_REC_ASSIGNED, STATUS_REC_STARTED]
    ):
        emails_to_send.append(format_cancellation_email(old_rec, doc_name, "Recording"))

    if phase_switched:
        should_unlock = True

    if new_phase == "Translation" and new_t and (new_t != old_t or phase_switched):
        emails_to_send.append(format_role_notification_email(new_t, doc_name, d_id, "Translation", t_n, r_n, rec_n, new_t_due))
    elif new_phase == "Review" and new_r and (new_r != old_r or phase_switched):
        emails_to_send.append(format_role_notification_email(new_r, doc_name, d_id, "Review", t_n, r_n, rec_n, new_r_due))
    elif (
        new_phase == "Recording"
        and new_rec
        and new_rec != "SKIP_AUDIO"
        and (new_rec != old_rec or phase_switched or cur_status == STATUS_REC_PENDING)
    ):
        emails_to_send.append(format_role_notification_email(new_rec, doc_name, d_id, "Recording", t_n, r_n, rec_n, new_rec_due))

    if should_unlock:
        admin_force_unlock(d_id)

    if send_emails and emails_to_send:
        if email_outbox is not None:
            email_outbox.extend(emails_to_send)
            return len(emails_to_send), new_s
        sent_cnt, _ = send_bulk_system_emails(emails_to_send)
        return sent_cnt, new_s

    return 0, new_s


# ==========================================
# 5. GOOGLE SHEETS DATA ACCESS (CACHED READS + LIVE WRITES)
# ==========================================
@st.cache_data(ttl=120)
def fetch_volunteers():
    _, _, sheets_svc = get_google_services()
    if not sheets_svc:
        return {}
    try:
        res = sheets_svc.spreadsheets().values().get(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=VOLUNTEERS_RANGE
        ).execute()
        rows = res.get("values", [])
        volunteers = {}
        if len(rows) > 1:
            for r in rows[1:]:
                if len(r) >= 4:
                    email = r[0].strip().lower()
                    volunteers[email] = {
                        "name": r[1].strip(),
                        "role": r[2].strip().lower(),
                        "status": r[3].strip(),
                    }
        return volunteers
    except Exception:
        _reset_thread_google_services()
        return {}


@st.cache_data(ttl=3600)
def fetch_glossary_pairs():
    """Returns list of (english_term, arabic_term) sorted longest-first for precise micro-glossary matching."""
    _, _, sheets_svc = get_google_services()
    if not sheets_svc:
        return []
    try:
        res = sheets_svc.spreadsheets().values().get(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=GLOSSARY_DATA_RANGE
        ).execute()
        vals = res.get("values", [])
        pairs, seen = [], set()
        for row in vals:
            if len(row) >= 2 and row[0].strip() and row[1].strip():
                en, ar = row[0].strip(), row[1].strip()
                if en.lower() == "english":
                    continue
                key = en.lower()
                if key not in seen:
                    seen.add(key)
                    pairs.append((en, ar))
        pairs.sort(key=lambda x: len(x[0]), reverse=True)
        return pairs
    except Exception:
        _reset_thread_google_services()
        return []


def _fetch_assignments_live(raise_on_error: bool = False):
    last_err = None
    for attempt in range(2):
        _, _, sheets_svc = get_google_services()
        if not sheets_svc:
            last_err = RuntimeError("Google Sheets service unavailable.")
            _reset_thread_google_services()
            if attempt == 0:
                time.sleep(0.3)
            continue
        try:
            res = sheets_svc.spreadsheets().values().get(
                spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=ASSIGNMENTS_RANGE
            ).execute()
            rows = res.get("values", [])
            assignments = []
            if len(rows) > 1:
                for idx, r in enumerate(rows[1:]):
                    padded = list(r) + [""] * max(0, 11 - len(r))
                    rec_val = padded[4].strip()
                    assignments.append({
                        "row_index": idx + 2,
                        "doc_id": padded[0].strip(),
                        "doc_name": padded[1],
                        "translator": padded[2].lower().strip(),
                        "reviewer": padded[3].lower().strip(),
                        "recorder": "SKIP_AUDIO" if rec_val.upper() == "SKIP_AUDIO" else rec_val.lower(),
                        "status": padded[5],
                        "final_due": padded[6],
                        "audio_link": padded[7],
                        "t_due": padded[8],
                        "r_due": padded[9],
                        "rec_due": padded[10],
                    })
            return assignments
        except Exception as e:
            last_err = e
            _reset_thread_google_services()
            if attempt == 0:
                time.sleep(0.3)

    if raise_on_error and last_err is not None:
        raise last_err
    return []


def fetch_assignment_by_doc_id_live(doc_id: str, row_index=None):
    """Fetches the latest live Assignments row for a document so matrix saves never clobber concurrent volunteer updates."""
    assignments = _fetch_assignments_live(raise_on_error=False)
    if row_index:
        for row in assignments:
            if row.get("row_index") == row_index and row.get("doc_id") == doc_id:
                return row
    for row in assignments:
        if row.get("doc_id") == doc_id:
            return row
    return None


@st.cache_data(ttl=30)
def fetch_assignments():
    return _fetch_assignments_live()


def overwrite_sheet_data(range_name, data_matrix):
    _, _, sheets_svc = get_google_services()
    sheets_svc.spreadsheets().values().clear(
        spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=range_name
    ).execute()
    sheets_svc.spreadsheets().values().update(
        spreadsheetId=GLOSSARY_SPREADSHEET_ID,
        range=range_name,
        valueInputOption="USER_ENTERED",
        body={"values": data_matrix},
    ).execute()
    clear_all_caches()


def assign_task_to_sheet(
    doc_id,
    doc_name,
    t_email,
    r_email,
    rec_email,
    status,
    final_due,
    t_due="",
    r_due="",
    rec_due="",
    audio_link="",
    row_index=None,
):
    _, _, sheets_svc = get_google_services()
    assignments = _fetch_assignments_live(raise_on_error=True)
    target_row_idx = None
    existing_audio = ""

    if row_index:
        for row in assignments:
            if row.get("row_index") == row_index and row.get("doc_id") == doc_id:
                target_row_idx = row_index
                existing_audio = row.get("audio_link", "")
                break

    if not target_row_idx:
        for row in assignments:
            if row.get("doc_id") == doc_id:
                target_row_idx = row.get("row_index")
                existing_audio = row.get("audio_link", "")
                break

    final_audio = audio_link if audio_link else existing_audio
    body = {
        "values": [[
            doc_id, doc_name, t_email, r_email, rec_email,
            status, final_due, final_audio, t_due, r_due, rec_due,
        ]]
    }
    if target_row_idx:
        sheets_svc.spreadsheets().values().update(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID,
            range=f"'Assignments'!A{target_row_idx}:K{target_row_idx}",
            valueInputOption="RAW",
            body=body,
        ).execute()
    else:
        sheets_svc.spreadsheets().values().append(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID,
            range=ASSIGNMENTS_RANGE,
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body=body,
        ).execute()
    fetch_assignments.clear()


def update_assignment_status(doc_id, new_status):
    _, _, sheets_svc = get_google_services()
    for task in _fetch_assignments_live():
        if task.get("doc_id") == doc_id:
            sheets_svc.spreadsheets().values().update(
                spreadsheetId=GLOSSARY_SPREADSHEET_ID,
                range=f"'Assignments'!F{task['row_index']}",
                valueInputOption="RAW",
                body={"values": [[new_status]]},
            ).execute()
            break
    fetch_assignments.clear()


def update_assignment_audio_link(doc_id, link):
    _, _, sheets_svc = get_google_services()
    for task in _fetch_assignments_live():
        if task.get("doc_id") == doc_id:
            sheets_svc.spreadsheets().values().update(
                spreadsheetId=GLOSSARY_SPREADSHEET_ID,
                range=f"'Assignments'!H{task['row_index']}",
                valueInputOption="RAW",
                body={"values": [[link]]},
            ).execute()
            break
    fetch_assignments.clear()


def complete_recorder_assignment(
    doc_id: str,
    audio_link: str,
    new_status: str = STATUS_REC_COMPLETED,
):
    """
    Atomically writes both Column F (status) and Column H (audio_link) in a single
    Google Sheets batchUpdate with retry and explicit error reporting.
    Returns (success: bool, error_message: str).
    """
    last_err = None
    for attempt in range(2):
        try:
            assignments = _fetch_assignments_live(raise_on_error=True)
            target = next((t for t in assignments if t.get("doc_id") == doc_id), None)
            if not target:
                return False, f"لم يتم العثور على صف المقالة ({doc_id}) في ورقة Assignments."

            row_idx = target["row_index"]
            _, _, sheets_svc = get_google_services()
            if not sheets_svc:
                raise RuntimeError("تعذّر الاتصال بخدمة Google Sheets.")

            sheets_svc.spreadsheets().values().batchUpdate(
                spreadsheetId=GLOSSARY_SPREADSHEET_ID,
                body={
                    "valueInputOption": "RAW",
                    "data": [
                        {"range": f"'Assignments'!F{row_idx}", "values": [[new_status]]},
                        {"range": f"'Assignments'!H{row_idx}", "values": [[audio_link]]},
                    ],
                },
            ).execute()
            fetch_assignments.clear()
            return True, ""
        except Exception as e:
            last_err = e
            _reset_thread_google_services()
            if attempt == 0:
                time.sleep(0.4)

    return False, str(last_err or "فشل تحديث حالة التسجيل ورابط الصوت في Google Sheets.")


# ==========================================
# 6. SESSIONS, LOCKS & DRAFT PERSISTENCE
# ==========================================
def _cell_complete_local(en_cell, ar_cell) -> bool:
    en_s = re.sub(r"\s*\r?\n+\s*", " ", str(en_cell or "")).strip()
    ar_s = re.sub(r"\s*\r?\n+\s*", " ", str(ar_cell or "")).strip()
    if not en_s or en_s == "[MISSING ENGLISH SOURCE]":
        return True
    if re.search(r"[a-zA-Z]", en_s):
        return bool(re.search(r"[\u0600-\u06FF]", ar_s))
    return bool(ar_s)


def _segment_has_arabic_local(seg) -> bool:
    if not isinstance(seg, dict):
        return False
    if re.search(r"[\u0600-\u06FF]", str(seg.get("user_arabic", ""))):
        return True
    if str(seg.get("block_type") or "paragraph").lower() == "table":
        for row in seg.get("user_table_rows") or []:
            if isinstance(row, list):
                for cell in row:
                    if re.search(r"[\u0600-\u06FF]", str(cell or "")):
                        return True
    return False


def _is_seg_complete_local(seg):
    if not isinstance(seg, dict):
        return False
    if seg.get("glossary_notes") == "⚠ Error" or seg.get("reasoning") == "⚠ Error":
        return False

    btype = str(seg.get("block_type") or "paragraph").strip().lower()
    if btype == "table":
        src_rows = seg.get("table_rows") or []
        ar_rows = seg.get("user_table_rows") or []
        if src_rows:
            if not isinstance(ar_rows, list) or len(ar_rows) != len(src_rows):
                return False
            for s_row, a_row in zip(src_rows, ar_rows):
                if not isinstance(s_row, list) or not isinstance(a_row, list) or len(a_row) != len(s_row):
                    return False
                for en_c, ar_c in zip(s_row, a_row):
                    if not _cell_complete_local(en_c, ar_c):
                        return False
            return True
        ar = str(seg.get("user_arabic", "")).strip()
        return bool(ar and re.search(r"[\u0600-\u06FF]", ar))

    ar = str(seg.get("user_arabic", "")).strip()
    if not ar:
        return False
    eng = str(seg.get("english", "")).strip()
    if eng and eng != "[MISSING ENGLISH SOURCE]" and re.search(r"[a-zA-Z]", eng):
        return bool(re.search(r"[\u0600-\u06FF]", ar))
    return True


def _parse_session_payload(saved_json):
    if not saved_json:
        return "", []
    try:
        raw = json.loads(saved_json)
    except Exception:
        return "", []
    if isinstance(raw, dict) and isinstance(raw.get("segments"), list):
        segs = raw.get("segments", [])
        for s in segs:
            if isinstance(s, dict) and not s.get("block_type"):
                s["block_type"] = "paragraph"
        return str(raw.get("mode", "")), segs
    if isinstance(raw, list):
        inferred_mode = ""
        if raw and isinstance(raw[0], dict):
            if "original_arabic" in raw[0] or "suggested_arabic" in raw[0]:
                inferred_mode = "Reviewer Mode"
            else:
                inferred_mode = "Translator Mode"
        for s in raw:
            if isinstance(s, dict) and not s.get("block_type"):
                s["block_type"] = "paragraph"
        return inferred_mode, raw
    return "", []


def _summarize_segments_local(segments):
    if not segments:
        return "empty", 0, 0
    total = len(segments)
    done = sum(1 for s in segments if _is_seg_complete_local(s))
    has_any_arabic = any(_segment_has_arabic_local(s) for s in segments if isinstance(s, dict))
    if done == total and has_any_arabic:
        return "ready", done, total
    if done > 0 and has_any_arabic:
        return "partial", done, total
    return "empty", done, total


def _fetch_sessions_map_live():
    _, _, sheets_svc = get_google_services()
    sessions = {}
    if not sheets_svc:
        return sessions
    try:
        res = sheets_svc.spreadsheets().values().get(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=SESSIONS_RANGE
        ).execute()
        for index, row in enumerate(res.get("values", [])):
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
                mode, segments = _parse_session_payload(saved_json)
                draft_status, done_cnt, total_cnt = _summarize_segments_local(segments)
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
        _reset_thread_google_services()
    return sessions


@st.cache_data(ttl=15)
def fetch_sessions_map():
    return _fetch_sessions_map_live()


def is_session_actively_locked(file_id: str, ignore_email: str = ""):
    """Live (uncached) lock check to prevent race conditions before writing."""
    sessions = _fetch_sessions_map_live()
    info = sessions.get(file_id)
    if not info:
        return False, ""
    locked_by = info.get("locked_by", "")
    ts = info.get("ts", 0.0)
    if locked_by and locked_by != ignore_email and (time.time() - ts) < LOCK_TIMEOUT_SECONDS:
        return True, locked_by
    return False, ""


def ensure_session_row_for_admin(file_id: str):
    """Locates or creates an unlocked Sessions row for admin pre-warming."""
    _, _, sheets_svc = get_google_services()
    sessions = _fetch_sessions_map_live()
    if file_id in sessions:
        info = sessions[file_id]
        if info["locked_by"] and (time.time() - info["ts"]) < LOCK_TIMEOUT_SECONDS:
            return None, info["locked_by"]
        return info["row_index"], ""

    sheets_svc.spreadsheets().values().append(
        spreadsheetId=GLOSSARY_SPREADSHEET_ID,
        range=SESSIONS_RANGE,
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": [[file_id, "", ""]]},
    ).execute()
    fetch_sessions_map.clear()

    sessions_after = _fetch_sessions_map_live()
    if file_id in sessions_after:
        return sessions_after[file_id]["row_index"], ""
    return 2, ""


def manage_document_lock(file_id: str, user_email: str, expected_mode: str = ""):
    _, _, sheets_svc = get_google_services()
    try:
        res = sheets_svc.spreadsheets().values().get(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=SESSIONS_RANGE
        ).execute()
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
                if locked_by and locked_by != user_email and (current_time - ts) < LOCK_TIMEOUT_SECONDS:
                    return {"status": "blocked", "locked_by": locked_by, "row_index": index + 1}

                saved_json = "".join([cell for cell in row[3:] if cell])
                saved_mode, parsed_draft = _parse_session_payload(saved_json)
                has_valid_draft = any(
                    _segment_has_arabic_local(item) for item in parsed_draft if isinstance(item, dict)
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

        sheets_svc.spreadsheets().values().append(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID,
            range=SESSIONS_RANGE,
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": [[file_id, user_email, str(current_time)]]},
        ).execute()
        fetch_sessions_map.clear()

        res_after = sheets_svc.spreadsheets().values().get(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=SESSIONS_RANGE
        ).execute()
        for index, row in enumerate(res_after.get("values", [])):
            if index == 0:
                continue
            if len(row) > 0 and row[0].strip() == file_id:
                return {"status": "clear", "row_index": index + 1}
        return {"status": "clear", "row_index": max(len(res_after.get("values", [])), 2)}
    except Exception:
        _reset_thread_google_services()
        return {"status": "clear", "row_index": 2}


def acquire_document_lock(file_id: str, user_email: str, row_index: int):
    if not row_index:
        return
    _, _, sheets_svc = get_google_services()
    try:
        sheets_svc.spreadsheets().values().update(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID,
            range=f"'Sessions'!A{row_index}:C{row_index}",
            valueInputOption="USER_ENTERED",
            body={"values": [[file_id, user_email, str(time.time())]]},
        ).execute()
        fetch_sessions_map.clear()
    except Exception:
        _reset_thread_google_services()


def release_lock_keep_draft(file_id: str, row_index: int):
    """Unlocks a session while preserving the saved JSON draft in columns D:Z."""
    if not row_index:
        return
    _, _, sheets_svc = get_google_services()
    try:
        sheets_svc.spreadsheets().values().update(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID,
            range=f"'Sessions'!A{row_index}:C{row_index}",
            valueInputOption="USER_ENTERED",
            body={"values": [[file_id, "", ""]]},
        ).execute()
        fetch_sessions_map.clear()
    except Exception:
        _reset_thread_google_services()


def save_draft_to_sheet(file_id, user_email, row_index, processed_data, mode="", keep_unlocked=False):
    if not row_index:
        return False
    payload = {"mode": mode, "segments": processed_data} if mode else processed_data
    json_data = json.dumps(payload, ensure_ascii=False)
    chunk_size = 45000
    chunks = [json_data[i : i + chunk_size] for i in range(0, len(json_data), chunk_size)]

    # Explicit 23-cell overflow guard: never silently slice & corrupt JSON on reload
    if len(chunks) > 23:
        try:
            st.toast(
                "⚠️ تعذّر حفظ المسودة: تجاوز حجم البيانات الحد الأقصى المسموح في Google Sheets (23 خلية). "
                "تم الإبقاء على آخر مسودة سليمة دون تغيير.",
                icon="⚠️",
            )
        except Exception:
            pass
        return False

    lock_owner = "" if keep_unlocked else user_email
    lock_ts = "" if keep_unlocked else str(time.time())
    row_data = [file_id, lock_owner, lock_ts] + chunks
    if len(row_data) < 26:
        row_data.extend([""] * (26 - len(row_data)))

    last_err = None
    for attempt in range(2):
        try:
            _, _, sheets_svc = get_google_services()
            sheets_svc.spreadsheets().values().update(
                spreadsheetId=GLOSSARY_SPREADSHEET_ID,
                range=f"'Sessions'!A{row_index}:Z{row_index}",
                valueInputOption="USER_ENTERED",
                body={"values": [row_data]},
            ).execute()
            fetch_sessions_map.clear()
            return True
        except Exception as e:
            last_err = e
            _reset_thread_google_services()
            if attempt == 0:
                time.sleep(0.3)

    try:
        st.toast(f"⚠️ تعذّر حفظ المسودة مؤقتاً: {last_err}", icon="⚠️")
    except Exception:
        pass
    return False


def release_document_lock(row_index):
    if not row_index:
        return
    _, _, sheets_svc = get_google_services()
    try:
        sheets_svc.spreadsheets().values().update(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID,
            range=f"'Sessions'!A{row_index}:Z{row_index}",
            valueInputOption="USER_ENTERED",
            body={"values": [[""] * 26]},
        ).execute()
        fetch_sessions_map.clear()
    except Exception:
        _reset_thread_google_services()


def admin_force_unlock(doc_id):
    _, _, sheets_svc = get_google_services()
    try:
        res = sheets_svc.spreadsheets().values().get(
            spreadsheetId=GLOSSARY_SPREADSHEET_ID, range=SESSIONS_RANGE
        ).execute()
        for index, row in enumerate(res.get("values", [])):
            if index == 0:
                continue
            if len(row) > 0 and row[0].strip() == doc_id:
                sheets_svc.spreadsheets().values().update(
                    spreadsheetId=GLOSSARY_SPREADSHEET_ID,
                    range=f"'Sessions'!B{index + 1}:C{index + 1}",
                    valueInputOption="USER_ENTERED",
                    body={"values": [["", ""]]},
                ).execute()
                fetch_sessions_map.clear()
                break
    except Exception:
        _reset_thread_google_services()


def clear_all_sessions():
    _, _, sheets_svc = get_google_services()
    sheets_svc.spreadsheets().values().clear(
        spreadsheetId=GLOSSARY_SPREADSHEET_ID, range="'Sessions'!A2:Z"
    ).execute()
    clear_all_caches()


# ==========================================
# 7. GOOGLE DRIVE, FORMAT PREFS & BROKEN-LINE CLEANER
# ==========================================
@st.cache_data(ttl=120)
def list_drive_folders(parent_id=None):
    _, drive_svc, _ = get_google_services()
    if not drive_svc:
        return []
    q = "mimeType='application/vnd.google-apps.folder' and trashed=false"
    if parent_id:
        q = f"'{parent_id}' in parents and " + q
    res = drive_svc.files().list(q=q, fields="files(id, name)", pageSize=100).execute()
    files = res.get("files", [])
    files.sort(key=lambda f: natural_sort_key(f.get("name", "")))
    return files


@st.cache_data(ttl=120)
def list_drive_docs(parent_id):
    _, drive_svc, _ = get_google_services()
    if not drive_svc or not parent_id:
        return []
    q = f"'{parent_id}' in parents and mimeType='application/vnd.google-apps.document' and trashed=false"
    res = drive_svc.files().list(q=q, fields="files(id, name)", pageSize=100).execute()
    files = res.get("files", [])
    files.sort(key=lambda f: natural_sort_key(f.get("name", "")))
    return files


@st.cache_data(ttl=120)
def list_drive_word_files(parent_id):
    """Detects raw .docx Word files sitting unconverted inside a Google Drive folder."""
    _, drive_svc, _ = get_google_services()
    if not drive_svc or not parent_id:
        return []
    try:
        q = (
            f"'{parent_id}' in parents and "
            "mimeType='application/vnd.openxmlformats-officedocument.wordprocessingml.document' "
            "and trashed=false"
        )
        res = drive_svc.files().list(q=q, fields="files(id, name)", pageSize=100).execute()
        files = res.get("files", [])
        files.sort(key=lambda f: natural_sort_key(f.get("name", "")))
        return files
    except Exception:
        _reset_thread_google_services()
        return []


@st.cache_data(ttl=120)
def get_doc_format_prefs(file_id: str) -> dict:
    """Reads per-document formatting preferences from Drive appProperties safely."""
    if not file_id:
        return dict(DEFAULT_FORMAT_PREFS)
    try:
        _, drive_svc, _ = get_google_services()
        if not drive_svc:
            return dict(DEFAULT_FORMAT_PREFS)
        meta = drive_svc.files().get(fileId=file_id, fields="appProperties").execute()
        props = meta.get("appProperties") or {}
        doc_profile = str(props.get("doc_profile", "auto")).strip().lower()
        table_output = str(props.get("table_output", "native_table")).strip().lower()
        clean_pdf_breaks = str(props.get("clean_pdf_breaks", "auto")).strip().lower()
        return {
            "doc_profile": doc_profile if doc_profile in VALID_DOC_PROFILES else "auto",
            "table_output": table_output if table_output in VALID_TABLE_OUTPUTS else "native_table",
            "clean_pdf_breaks": clean_pdf_breaks if clean_pdf_breaks in VALID_CLEAN_PDF_MODES else "auto",
        }
    except Exception:
        return dict(DEFAULT_FORMAT_PREFS)


def set_doc_format_prefs(
    file_id: str,
    doc_profile: str = None,
    table_output: str = None,
    clean_pdf_breaks: str = None,
) -> bool:
    """Persists per-document formatting preferences in Drive appProperties with safe fallback."""
    if not file_id:
        return False
    updates = {}
    if doc_profile is not None:
        dp = str(doc_profile).strip().lower()
        if dp in VALID_DOC_PROFILES:
            updates["doc_profile"] = dp
    if table_output is not None:
        to = str(table_output).strip().lower()
        if to in VALID_TABLE_OUTPUTS:
            updates["table_output"] = to
    if clean_pdf_breaks is not None:
        cp = str(clean_pdf_breaks).strip().lower()
        if cp in VALID_CLEAN_PDF_MODES:
            updates["clean_pdf_breaks"] = cp
    if not updates:
        return True
    try:
        _, drive_svc, _ = get_google_services()
        if not drive_svc:
            return False
        drive_svc.files().update(
            fileId=file_id,
            body={"appProperties": updates},
            fields="id, appProperties",
        ).execute()
        get_doc_format_prefs.clear()
        return True
    except Exception:
        return False


def _is_arabic_text(text: str) -> bool:
    return bool(re.search(r"[\u0600-\u06FF]", str(text or "")))


def _ends_with_dangling_word(text: str, is_arabic: bool) -> bool:
    tokens = re.findall(r"[\u0600-\u06FF]+|[A-Za-z]+", str(text or ""))
    if not tokens:
        return False
    last_tok = tokens[-1].lower()
    if is_arabic:
        return last_tok in _AR_DANGLING_WORDS
    return last_tok in _EN_DANGLING_WORDS


def _looks_like_standalone_block(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return True
    if _LIST_OR_SIG_START_RE.match(s):
        return True
    if len(s) <= 55 and s.endswith(":"):
        return True
    if _find_auto_bold_leadin_end(s) > 0:
        return True
    return False


def _should_merge_broken_line(
    acc_text: str,
    last_raw_line: str,
    next_text: str,
    prev_is_first: bool,
    next_is_last_short: bool,
) -> bool:
    """
    Conservative PDF hard-line-break merger:
    - Never touches titles/headings/lists/tables/signatures or first line of a section.
    - Never merges across language boundary or across inline lead-in labels ('Label:').
    - Merges ONLY when previous line lacks terminal punctuation AND shows an explicit
      continuation cue or is a long wrapped line (>= 48 chars).
    """
    if prev_is_first or next_is_last_short:
        return False
    p = str(acc_text or "").strip()
    last_ln = str(last_raw_line or "").strip()
    n = str(next_text or "").strip()
    if not p or not n:
        return False
    ar_p = _is_arabic_text(p)
    ar_n = _is_arabic_text(n)
    if ar_p != ar_n:
        return False
    if _looks_like_standalone_block(n):
        return False
    if _TERMINAL_PUNCT_RE.search(p):
        return False

    # Explicit continuation signals
    if _CONTINUATION_END_RE.search(p):
        return True
    if (not ar_p) and n[0].islower():
        return True
    if _ends_with_dangling_word(p, ar_p):
        return True

    # Long PDF-wrapped line lacking terminal punctuation
    if len(last_ln) >= 48 or len(last_ln.split()) >= 9:
        return True

    return False


def _rejoin_section_broken_lines(section_blocks: list) -> list:
    if len(section_blocks) <= 1:
        return [dict(b) if isinstance(b, dict) else b for b in section_blocks]

    last_idx = len(section_blocks) - 1
    out = []
    last_raw_line = ""
    prev_was_first = False

    for idx, blk in enumerate(section_blocks):
        if not isinstance(blk, dict):
            out.append(blk)
            last_raw_line = ""
            prev_was_first = False
            continue

        btype = str(blk.get("block_type") or "paragraph").strip().lower()
        txt = str(blk.get("text", "")).strip()

        if not out:
            out.append(dict(blk))
            last_raw_line = txt
            prev_was_first = True
            continue

        prev_blk = out[-1]
        prev_btype = str(prev_blk.get("block_type") or "paragraph").strip().lower() if isinstance(prev_blk, dict) else ""
        next_is_last_short = (
            idx == last_idx
            and len(txt) <= 45
            and (txt.startswith(("-", "—", "–")) or "," in txt or len(txt.split()) <= 5)
        )

        if (
            btype == "paragraph"
            and prev_btype == "paragraph"
            and _should_merge_broken_line(
                prev_blk.get("text", ""),
                last_raw_line,
                txt,
                prev_is_first=prev_was_first,
                next_is_last_short=next_is_last_short,
            )
        ):
            prev_blk["text"] = f"{prev_blk.get('text', '').strip()} {txt}".strip()
            prev_blk["end"] = blk.get("end", prev_blk.get("end"))
            last_raw_line = txt
            prev_was_first = False
        else:
            out.append(dict(blk))
            last_raw_line = txt
            prev_was_first = False

    return out


def rejoin_broken_pdf_lines(blocks) -> list:
    """
    Non-destructively rejoins hard PDF line-breaks inside plain paragraph runs while
    preserving DOC_SEPARATOR, headings, lists, tables, titles, and author signatures.
    """
    if not blocks:
        return []
    sep_idx = next(
        (idx for idx, b in enumerate(blocks) if isinstance(b, dict) and DOC_SEPARATOR in str(b.get("text", ""))),
        None,
    )
    if sep_idx is not None:
        top_clean = _rejoin_section_broken_lines(blocks[:sep_idx])
        sep_blk = dict(blocks[sep_idx])
        bot_clean = _rejoin_section_broken_lines(blocks[sep_idx + 1 :])
        return top_clean + [sep_blk] + bot_clean
    return _rejoin_section_broken_lines(blocks)


def detect_broken_pdf_lines(blocks) -> dict:
    """
    Inspects blocks without modifying Drive and reports how many broken PDF lines
    would be rejoined if PDF-line cleaning is active ('auto' or 'on').
    """
    blocks = blocks or []
    sep_idx = next(
        (idx for idx, b in enumerate(blocks) if isinstance(b, dict) and DOC_SEPARATOR in str(b.get("text", ""))),
        None,
    )
    if sep_idx is not None:
        after_sep = blocks[sep_idx + 1 :]
        target = after_sep if after_sep else blocks[:sep_idx]
    else:
        target = blocks

    cleaned = _rejoin_section_broken_lines(target)
    raw_count = len(target)
    cleaned_count = len(cleaned)
    broken_count = max(0, raw_count - cleaned_count)

    preview_snippets = []
    for blk in cleaned[:4]:
        if isinstance(blk, dict):
            t = str(blk.get("text", "")).strip()
            if t:
                preview_snippets.append(t[:180] + ("..." if len(t) > 180 else ""))

    return {
        "has_broken_lines": broken_count >= 2,
        "broken_count": broken_count,
        "raw_block_count": raw_count,
        "cleaned_block_count": cleaned_count,
        "preview_snippets": preview_snippets,
    }


def _blocks_contain_arabic(blocks) -> bool:
    for b in blocks or []:
        if not isinstance(b, dict):
            if re.search(r"[\u0600-\u06FF]", str(b or "")):
                return True
            continue
        if re.search(r"[\u0600-\u06FF]", str(b.get("text", ""))):
            return True
        if b.get("block_type") == "table":
            for r in b.get("table_rows") or []:
                if isinstance(r, list):
                    for c in r:
                        if re.search(r"[\u0600-\u06FF]", str(c or "")):
                            return True
    return False


def analyze_doc_structure(blocks) -> dict:
    """Counts tables, headings, list items, and broken PDF line-breaks in a document."""
    blocks = blocks or []
    sep_idx = next(
        (idx for idx, b in enumerate(blocks) if isinstance(b, dict) and DOC_SEPARATOR in str(b.get("text", ""))),
        None,
    )
    if sep_idx is not None:
        after_sep = blocks[sep_idx + 1 :]
        target_blocks = after_sep if after_sep else blocks[:sep_idx]
    else:
        target_blocks = blocks

    tables = 0
    headings = 0
    bullets = 0
    numbered = 0
    paragraphs = 0
    word_count = 0

    for b in target_blocks:
        if not isinstance(b, dict):
            continue
        bt = str(b.get("block_type") or "paragraph").lower()
        txt = str(b.get("text") or "")
        word_count += len(txt.split())
        if bt == "table":
            tables += 1
        elif bt in ("title", "heading_1", "heading_2", "heading_3"):
            headings += 1
        elif bt == "bullet":
            bullets += 1
        elif bt == "numbered":
            numbered += 1
        else:
            paragraphs += 1

    lists_total = bullets + numbered
    pdf_info = detect_broken_pdf_lines(blocks)
    has_arabic = _blocks_contain_arabic(blocks)
    auto_clean_eligible = bool(
        (not has_arabic) and pdf_info["broken_count"] >= AUTO_CLEAN_PDF_MIN_BROKEN_LINES
    )
    return {
        "tables": tables,
        "headings": headings,
        "bullets": bullets,
        "numbered": numbered,
        "lists": lists_total,
        "paragraphs": paragraphs,
        "total_blocks": len(target_blocks),
        "word_count": word_count,
        "is_special": bool(tables > 0 or headings > 0 or lists_total > 0),
        "broken_lines": pdf_info["broken_count"],
        "has_broken_lines": pdf_info["has_broken_lines"],
        "auto_clean_eligible": auto_clean_eligible,
        "cleaned_block_count": pdf_info["cleaned_block_count"],
        "broken_preview": pdf_info["preview_snippets"],
    }


def apply_doc_profile_to_blocks(blocks, doc_profile: str = "auto", clean_pdf_breaks: str = "auto"):
    """
    Applies the Admin's doc_profile and clean_pdf_breaks preferences (Failure Mitigation #10):
    - clean_pdf_breaks == 'auto': runs conservative broken-line rejoining ONLY when the
      document has ZERO Arabic blocks (fresh English source) AND broken_count >= 4.
    - clean_pdf_breaks == 'on': always runs conservative broken-line rejoining.
    - clean_pdf_breaks == 'off': leaves line breaks untouched.
    - doc_profile == 'auto' / 'special': keeps all structured block types.
    - doc_profile == 'typical': flattens headings, lists, and tables to plain paragraphs.
    """
    if not blocks:
        return []

    working = list(blocks)
    clean_mode = str(clean_pdf_breaks or "auto").strip().lower()
    if clean_mode == "on":
        working = rejoin_broken_pdf_lines(working)
    elif clean_mode == "auto":
        if not _blocks_contain_arabic(working):
            pdf_diag = detect_broken_pdf_lines(working)
            if int(pdf_diag.get("broken_count", 0)) >= AUTO_CLEAN_PDF_MIN_BROKEN_LINES:
                working = rejoin_broken_pdf_lines(working)

    prof = str(doc_profile or "auto").strip().lower()
    if prof != "typical":
        return working

    flattened = []
    for b in working:
        if not isinstance(b, dict):
            txt = str(b or "").strip()
            if txt:
                flattened.append({"text": txt, "start": None, "end": None, "block_type": "paragraph"})
            continue
        bt = str(b.get("block_type") or "paragraph").lower()
        if bt == "table":
            t_rows = b.get("table_rows") or []
            if t_rows:
                for row in t_rows:
                    row_line = " | ".join(str(c or "").strip() for c in row if str(c or "").strip())
                    if row_line:
                        flattened.append({
                            "text": row_line,
                            "start": b.get("start"),
                            "end": b.get("end"),
                            "block_type": "paragraph",
                        })
            elif str(b.get("text", "")).strip():
                flattened.append({
                    "text": str(b.get("text", "")).strip(),
                    "start": b.get("start"),
                    "end": b.get("end"),
                    "block_type": "paragraph",
                })
        else:
            flattened.append({
                "text": str(b.get("text", "")).strip(),
                "start": b.get("start"),
                "end": b.get("end"),
                "block_type": "paragraph",
            })
    return flattened


def _get_main_tab_doc(document):
    tabs = document.get("tabs", [])
    if tabs:
        return tabs[0].get("documentTab", {})
    return document or {}


def _get_main_body_content(document):
    return _get_main_tab_doc(document).get("body", {}).get("content", [])


def _extract_paragraph_text(p_obj: dict) -> str:
    para_text = ""
    for run in p_obj.get("elements", []):
        if "textRun" in run:
            para_text += run.get("textRun", {}).get("content", "")
        elif "richLink" in run:
            para_text += run.get("richLink", {}).get("richLinkProperties", {}).get("title", "")
        elif "person" in run:
            para_text += run.get("person", {}).get("personProperties", {}).get("name", "")
    return para_text.strip()


def _detect_list_block_type(bullet_obj: dict, doc_lists: dict) -> str:
    list_id = str(bullet_obj.get("listId", "") or "")
    nesting = int(bullet_obj.get("nestingLevel", 0) or 0)
    list_info = (doc_lists or {}).get(list_id, {})
    levels = list_info.get("listProperties", {}).get("nestingLevels", [])
    if levels and nesting < len(levels):
        lvl = levels[nesting]
        glyph_type = str(lvl.get("glyphType", "") or "").upper()
        glyph_format = str(lvl.get("glyphFormat", "") or "")
        glyph_symbol = str(lvl.get("glyphSymbol", "") or "")
        if glyph_type in _NUMBERED_GLYPH_TYPES:
            return "numbered"
        if "%0" in glyph_format and not glyph_symbol:
            return "numbered"
    return "bullet"


def _extract_cell_text(cell_content: list) -> str:
    parts = []
    for sub in cell_content or []:
        if "paragraph" in sub:
            txt = _extract_paragraph_text(sub.get("paragraph", {}))
            if txt:
                parts.append(re.sub(r"\s*\r?\n+\s*", " ", txt).strip())
        elif "table" in sub:
            for row in sub.get("table", {}).get("tableRows", []):
                for nested_cell in row.get("tableCells", []):
                    nt = _extract_cell_text(nested_cell.get("content", []))
                    if nt:
                        parts.append(nt)
    return " ".join(parts).strip()


def _parse_docs_elements(elements, doc_lists=None):
    blocks = []
    for elem in elements or []:
        if "paragraph" in elem:
            p_obj = elem.get("paragraph", {})
            raw_text = _extract_paragraph_text(p_obj)
            if not bool(re.search(r"[a-zA-Z0-9\u0600-\u06FF\*\-\=]", raw_text)):
                continue

            if DOC_SEPARATOR in raw_text:
                blocks.append({
                    "text": raw_text,
                    "start": elem.get("startIndex"),
                    "end": elem.get("endIndex"),
                    "block_type": "paragraph",
                })
                continue

            named_style = str(
                p_obj.get("paragraphStyle", {}).get("namedStyleType", "NORMAL_TEXT")
            ).upper()

            if "bullet" in p_obj:
                btype = _detect_list_block_type(p_obj.get("bullet", {}), doc_lists)
                clean_text = re.sub(r"^[•●◦▪▫]\s*", "", raw_text).strip()
            elif named_style == "TITLE":
                btype = "title"
                clean_text = raw_text
            elif named_style == "HEADING_1":
                btype = "heading_1"
                clean_text = raw_text
            elif named_style == "HEADING_2":
                btype = "heading_2"
                clean_text = raw_text
            elif named_style in ("HEADING_3", "SUBTITLE"):
                btype = "heading_3"
                clean_text = raw_text
            else:
                btype = "paragraph"
                clean_text = raw_text

            if clean_text:
                blocks.append({
                    "text": clean_text,
                    "start": elem.get("startIndex"),
                    "end": elem.get("endIndex"),
                    "block_type": btype,
                })

        elif "table" in elem:
            tbl = elem.get("table", {})
            table_rows = []
            has_merged = False
            for row in tbl.get("tableRows", []):
                row_cells = []
                for cell in row.get("tableCells", []):
                    c_style = cell.get("tableCellStyle", {})
                    if int(c_style.get("rowSpan", 1) or 1) > 1 or int(c_style.get("columnSpan", 1) or 1) > 1:
                        has_merged = True
                    row_cells.append(_extract_cell_text(cell.get("content", [])))
                table_rows.append(row_cells)

            non_empty_rows = [r for r in table_rows if any(c.strip() for c in r)]
            if not non_empty_rows:
                continue

            col_counts = {len(r) for r in non_empty_rows}
            if len(col_counts) > 1:
                has_merged = True

            num_rows = len(non_empty_rows)
            num_cols = max((len(r) for r in non_empty_rows), default=0)
            summary_text = "\n".join(" | ".join(r) for r in non_empty_rows).strip()

            if bool(re.search(r"[a-zA-Z0-9\u0600-\u06FF]", summary_text)):
                blocks.append({
                    "text": summary_text,
                    "start": elem.get("startIndex"),
                    "end": elem.get("endIndex"),
                    "block_type": "table",
                    "table_rows": non_empty_rows,
                    "num_rows": num_rows,
                    "num_cols": num_cols,
                    "has_merged_cells": has_merged,
                })
    return blocks


def extract_text_from_drive(file_id: str, is_retry=False, store_parent=True):
    try:
        if is_retry:
            _reset_thread_google_services()
        docs_svc, drive_svc, _ = get_google_services()
        file_meta = drive_svc.files().get(fileId=file_id, fields="mimeType, parents").execute()
        if store_parent:
            st.session_state["active_task_parent_folder"] = file_meta.get("parents", [""])[0]
        if file_meta.get("mimeType") == "application/vnd.google-apps.document":
            try:
                document = docs_svc.documents().get(documentId=file_id, includeTabsContent=True).execute()
            except Exception:
                document = docs_svc.documents().get(documentId=file_id).execute()
            tab_doc = _get_main_tab_doc(document)
            return _parse_docs_elements(
                tab_doc.get("body", {}).get("content", []),
                doc_lists=tab_doc.get("lists", {}),
            )
        return None
    except Exception:
        _reset_thread_google_services()
        if not is_retry:
            return extract_text_from_drive(file_id, is_retry=True, store_parent=store_parent)
        return None


def verify_drive_has_arabic(file_id: str) -> bool:
    """Verifies Arabic characters across both paragraphs and table cells above DOC_SEPARATOR."""
    blocks = extract_text_from_drive(file_id, store_parent=False)
    if not blocks:
        return False
    sep_idx = next(
        (idx for idx, b in enumerate(blocks) if DOC_SEPARATOR in str(b.get("text", ""))),
        None,
    )
    top_blocks = blocks[:sep_idx] if sep_idx is not None else blocks
    for b in top_blocks:
        if re.search(r"[\u0600-\u06FF]", str(b.get("text", ""))):
            return True
        if b.get("block_type") == "table":
            for row in b.get("table_rows") or []:
                for cell in row:
                    if re.search(r"[\u0600-\u06FF]", str(cell or "")):
                        return True
    return False


# ==========================================
# 8. NATIVE RTL GOOGLE DOCS REBUILDER (UTF-16 SAFE)
# ==========================================
def _utf16_len(s: str) -> int:
    """Exact UTF-16 code unit count required by Google Docs API index arithmetic."""
    return len((s or "").encode("utf-16-le")) // 2


def _clean_single_line(text: str) -> str:
    cleaned = _MD_BOLD_RE.sub(r"\1", str(text or ""))
    return re.sub(r"\s*\r?\n+\s*", " ", cleaned).strip()


def _find_auto_bold_leadin_end(text: str) -> int:
    """
    Returns character count up to and including the first ':' ONLY when:
    - Lead-in starts the block (not inside quotes)
    - 1 to 6 words (<= 45 chars)
    - No http/www and no digit-colon timestamps (e.g., 6:00)
    - Non-empty body text follows the colon
    """
    if not text or ":" not in text:
        return 0
    colon_idx = text.find(":")
    if colon_idx <= 0:
        return 0

    raw_prefix = text[:colon_idx]
    prefix = raw_prefix.strip()
    rest = text[colon_idx + 1 :].strip()

    if not prefix or not rest:
        return 0
    if len(prefix) > 45:
        return 0
    if prefix.startswith(('"', "'", "“", "”", "«", "(")):
        return 0

    words = prefix.split()
    if not (1 <= len(words) <= 6):
        return 0

    low_prefix = prefix.lower()
    if "http" in low_prefix or "www" in low_prefix:
        return 0

    # Exclude digit-colon timestamps or ratios like "6:00" or "12:30"
    if re.search(r"\d$", raw_prefix) and re.match(r"^\d", text[colon_idx + 1 :]):
        return 0

    return colon_idx + 1


def _table_rows_to_comparison_bullets(rows) -> list[dict]:
    """Converts a 2D Arabic table cleanly into formatted RTL comparison bullet blocks."""
    clean_rows = [
        [_clean_single_line(c) for c in row]
        for row in (rows or [])
        if isinstance(row, list) and any(_clean_single_line(c) for c in row)
    ]
    if not clean_rows:
        return []

    bullet_blocks = []
    if len(clean_rows) >= 2 and len(clean_rows[0]) >= 2:
        headers = clean_rows[0]
        for data_row in clean_rows[1:]:
            lead = data_row[0] if len(data_row) > 0 else ""
            parts = []
            for c_idx in range(1, len(data_row)):
                val = data_row[c_idx]
                if not val:
                    continue
                hdr = headers[c_idx] if c_idx < len(headers) else ""
                parts.append(f"{hdr}: {val}" if hdr else val)
            if lead and parts:
                line = f"{lead}: " + " — ".join(parts)
            elif lead:
                line = lead
            elif parts:
                line = " — ".join(parts)
            else:
                continue
            bullet_blocks.append({"block_type": "bullet", "text": line})
        return bullet_blocks

    for row in clean_rows:
        line = " — ".join(c for c in row if c)
        if line:
            bullet_blocks.append({"block_type": "bullet", "text": line})
    return bullet_blocks


def _normalize_blocks_for_push(finalized_paragraphs, table_output: str = "native_table"):
    """Normalizes plain strings or structured block dicts into push-ready blocks."""
    normalized = []
    saw_table = False
    used_native_table = False
    converted_table_to_bullets = False

    for item in finalized_paragraphs or []:
        if isinstance(item, dict):
            btype = str(item.get("block_type") or "paragraph").strip().lower()
            if btype == "table":
                saw_table = True
                rows_raw = (
                    item.get("user_table_rows")
                    or item.get("arabic_table_rows")
                    or item.get("table_rows")
                    or []
                )
                clean_rows = [
                    [_clean_single_line(c) for c in r]
                    for r in rows_raw
                    if isinstance(r, list) and any(_clean_single_line(c) for c in r)
                ]
                if not clean_rows:
                    fallback_txt = _clean_single_line(item.get("user_arabic") or item.get("final_arabic") or "")
                    if fallback_txt:
                        normalized.append({"block_type": "paragraph", "text": fallback_txt})
                    continue

                has_merged = bool(item.get("has_merged_cells", False))
                col_counts = {len(r) for r in clean_rows}
                is_rectangular = len(col_counts) == 1 and next(iter(col_counts), 0) >= 1

                if table_output == "native_table" and not has_merged and is_rectangular:
                    used_native_table = True
                    normalized.append({
                        "block_type": "table",
                        "table_rows": clean_rows,
                        "num_rows": len(clean_rows),
                        "num_cols": len(clean_rows[0]),
                    })
                else:
                    converted_table_to_bullets = True
                    normalized.extend(_table_rows_to_comparison_bullets(clean_rows))
            else:
                raw_txt = (
                    item.get("user_arabic")
                    if item.get("user_arabic") is not None
                    else item.get("final_arabic", "")
                )
                single_line = _clean_single_line(raw_txt)
                if single_line:
                    if btype in ("bullet", "numbered"):
                        single_line = re.sub(r"^[•●◦▪▫]\s*", "", single_line).strip()
                    normalized.append({
                        "block_type": btype if btype in ("title", "heading_1", "heading_2", "heading_3", "bullet", "numbered", "paragraph") else "paragraph",
                        "text": single_line,
                    })
        else:
            single_line = _clean_single_line(item)
            if single_line:
                normalized.append({"block_type": "paragraph", "text": single_line})

    return normalized, saw_table, used_native_table, converted_table_to_bullets


def _find_separator_index(body_content):
    for elem in body_content or []:
        if "paragraph" in elem:
            p_text = _extract_paragraph_text(elem.get("paragraph", {}))
            if DOC_SEPARATOR in p_text:
                return elem.get("startIndex")
    return None


def _fetch_doc_body(docs_svc, file_id: str):
    try:
        document = docs_svc.documents().get(documentId=file_id, includeTabsContent=True).execute()
    except Exception:
        document = docs_svc.documents().get(documentId=file_id).execute()
    return _get_main_body_content(document)


def _clear_above_separator(docs_svc, file_id: str) -> bool:
    """
    Safely deletes all existing Arabic content above DOC_SEPARATOR, even if
    the previous Arabic draft ends with a table touching DOC_SEPARATOR.
    Returns True if DOC_SEPARATOR existed in the document.
    """
    body_content = _fetch_doc_body(docs_svc, file_id)
    sep_start = _find_separator_index(body_content)

    if sep_start is None:
        return False
    if sep_start <= 1:
        return True

    try:
        docs_svc.documents().batchUpdate(
            documentId=file_id,
            body={
                "requests": [{
                    "deleteContentRange": {
                        "range": {"startIndex": 1, "endIndex": sep_start}
                    }
                }]
            },
        ).execute()
        return True
    except Exception:
        table_ranges = [
            (elem.get("startIndex"), elem.get("endIndex"))
            for elem in body_content
            if "table" in elem and elem.get("endIndex") and elem.get("endIndex") <= sep_start
        ]
        if table_ranges:
            del_reqs = [
                {"deleteContentRange": {"range": {"startIndex": t_s, "endIndex": t_e}}}
                for t_s, t_e in sorted(table_ranges, key=lambda x: x[0], reverse=True)
                if t_s and t_e and t_e > t_s
            ]
            if del_reqs:
                docs_svc.documents().batchUpdate(
                    documentId=file_id, body={"requests": del_reqs}
                ).execute()

        body_after = _fetch_doc_body(docs_svc, file_id)
        sep_after = _find_separator_index(body_after)
        if sep_after is not None and sep_after > 1:
            docs_svc.documents().batchUpdate(
                documentId=file_id,
                body={
                    "requests": [{
                        "deleteContentRange": {
                            "range": {"startIndex": 1, "endIndex": sep_after}
                        }
                    }]
                },
            ).execute()
        return True


def _build_text_chunk_requests_at_index_1(chunk_blocks: list) -> list:
    """Builds exact UTF-16-indexed insert + RTL + heading/list + auto-bold lead-in requests at index 1."""
    if not chunk_blocks:
        return []

    chunk_text = "".join(b["text"] + "\n" for b in chunk_blocks)
    total_u16 = _utf16_len(chunk_text)

    reqs = [
        {
            "insertText": {
                "location": {"index": 1},
                "text": chunk_text,
            }
        },
        {
            "updateTextStyle": {
                "range": {"startIndex": 1, "endIndex": 1 + total_u16},
                "textStyle": {"bold": False},
                "fields": "bold",
            }
        },
    ]

    cursor = 1
    list_runs = []
    cur_list_type = None
    cur_list_start = None
    cur_list_end = None

    for b in chunk_blocks:
        text = b["text"]
        btype = b["block_type"]
        line_u16 = _utf16_len(text)
        p_start = cursor
        p_end = cursor + line_u16 + 1

        named_style = _HEADING_STYLE_MAP.get(btype, "NORMAL_TEXT")
        para_style = {
            "namedStyleType": named_style,
            "direction": "RIGHT_TO_LEFT",
        }
        fields = ["namedStyleType", "direction"]

        if btype in _HEADING_STYLE_MAP:
            para_style["spaceAbove"] = {"magnitude": 10, "unit": "PT"}
            para_style["spaceBelow"] = {"magnitude": 4, "unit": "PT"}
            fields.extend(["spaceAbove", "spaceBelow"])
        elif btype in ("bullet", "numbered"):
            para_style["spaceBelow"] = {"magnitude": 3, "unit": "PT"}
            fields.append("spaceBelow")
        else:
            para_style["spaceBelow"] = {"magnitude": 6, "unit": "PT"}
            fields.append("spaceBelow")

        reqs.append({
            "updateParagraphStyle": {
                "range": {"startIndex": p_start, "endIndex": p_end},
                "paragraphStyle": para_style,
                "fields": ",".join(fields),
            }
        })

        if btype in ("paragraph", "bullet", "numbered"):
            lead_chars = _find_auto_bold_leadin_end(text)
            if lead_chars > 0:
                lead_u16 = _utf16_len(text[:lead_chars])
                if lead_u16 > 0:
                    reqs.append({
                        "updateTextStyle": {
                            "range": {"startIndex": p_start, "endIndex": p_start + lead_u16},
                            "textStyle": {"bold": True},
                            "fields": "bold",
                        }
                    })

        if btype in ("bullet", "numbered"):
            if cur_list_type == btype:
                cur_list_end = p_end
            else:
                if cur_list_type is not None:
                    list_runs.append((cur_list_type, cur_list_start, cur_list_end))
                cur_list_type = btype
                cur_list_start = p_start
                cur_list_end = p_end
        else:
            if cur_list_type is not None:
                list_runs.append((cur_list_type, cur_list_start, cur_list_end))
                cur_list_type = None
                cur_list_start = None
                cur_list_end = None

        cursor = p_end

    if cur_list_type is not None:
        list_runs.append((cur_list_type, cur_list_start, cur_list_end))

    for l_type, l_start, l_end in list_runs:
        preset = "NUMBERED_DECIMAL_ALPHA_ROMAN" if l_type == "numbered" else "BULLET_DISC_CIRCLE_SQUARE"
        reqs.append({
            "createParagraphBullets": {
                "range": {"startIndex": l_start, "endIndex": l_end},
                "bulletPreset": preset,
            }
        })

    return reqs


def _execute_structured_docs_push(docs_svc, file_id: str, blocks: list):
    """
    Executes the multi-pass Google Docs API build:
    - Clears above DOC_SEPARATOR (or inserts DOC_SEPARATOR buffer if missing).
    - Pass 1: Inserts text chunks and native table skeletons from bottom to top at index 1.
    - Pass 2: Re-fetches live Document JSON to read exact Google-generated cell startIndex values
      and populates every cell + RIGHT_TO_LEFT + bold header row (row 0) in strictly reverse order.
    """
    sep_existed = _clear_above_separator(docs_svc, file_id)

    groups = []
    cur_text_chunk = []
    native_tables_ordered = []

    for b in blocks:
        if b["block_type"] == "table":
            if cur_text_chunk:
                groups.append(("text", cur_text_chunk))
                cur_text_chunk = []
            groups.append(("table", b))
            native_tables_ordered.append(b)
        else:
            cur_text_chunk.append(b)
    if cur_text_chunk:
        groups.append(("text", cur_text_chunk))

    pass1_reqs = []
    if sep_existed:
        pass1_reqs.append({
            "insertText": {
                "location": {"index": 1},
                "text": "\n\n",
            }
        })
        pass1_reqs.append({
            "updateParagraphStyle": {
                "range": {"startIndex": 1, "endIndex": 3},
                "paragraphStyle": {"namedStyleType": "NORMAL_TEXT", "direction": "RIGHT_TO_LEFT"},
                "fields": "namedStyleType,direction",
            }
        })
    else:
        sep_text = f"\n\n{DOC_SEPARATOR}\n\n"
        pass1_reqs.append({
            "insertText": {
                "location": {"index": 1},
                "text": sep_text,
            }
        })
        pass1_reqs.append({
            "updateParagraphStyle": {
                "range": {"startIndex": 1, "endIndex": 1 + _utf16_len(sep_text)},
                "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                "fields": "namedStyleType",
            }
        })

    for kind, data in reversed(groups):
        if kind == "text":
            pass1_reqs.extend(_build_text_chunk_requests_at_index_1(data))
        else:
            pass1_reqs.append({
                "insertTable": {
                    "rows": int(data["num_rows"]),
                    "columns": int(data["num_cols"]),
                    "location": {"index": 1},
                }
            })

    docs_svc.documents().batchUpdate(
        documentId=file_id, body={"requests": pass1_reqs}
    ).execute()

    if native_tables_ordered:
        body_after = _fetch_doc_body(docs_svc, file_id)
        sep_after = _find_separator_index(body_after)
        found_tables = [
            elem for elem in body_after
            if "table" in elem and (sep_after is None or (elem.get("startIndex") or 0) < sep_after)
        ]
        if len(found_tables) != len(native_tables_ordered):
            raise RuntimeError(
                f"Table skeleton count mismatch: expected {len(native_tables_ordered)}, found {len(found_tables)}"
            )

        cell_ops = []
        for tbl_elem, tbl_data in zip(found_tables, native_tables_ordered):
            api_rows = tbl_elem.get("table", {}).get("tableRows", [])
            src_ar_rows = tbl_data["table_rows"]
            if len(api_rows) != len(src_ar_rows):
                raise RuntimeError("Table row count mismatch after Docs skeleton creation.")

            for r_idx, (api_row, ar_row) in enumerate(zip(api_rows, src_ar_rows)):
                api_cells = api_row.get("tableCells", [])
                if len(api_cells) != len(ar_row):
                    raise RuntimeError("Table column count mismatch after Docs skeleton creation.")
                for c_idx, (api_cell, cell_text) in enumerate(zip(api_cells, ar_row)):
                    cell_content = api_cell.get("content", [])
                    cell_start = None
                    for sub in cell_content:
                        if "paragraph" in sub and sub.get("startIndex") is not None:
                            cell_start = int(sub["startIndex"])
                            break
                    if cell_start is None:
                        raise RuntimeError("Unable to locate startIndex for Google Docs table cell.")
                    cell_ops.append((cell_start, cell_text, r_idx == 0))

        cell_ops.sort(key=lambda x: x[0], reverse=True)
        pass2_reqs = []
        for cell_start, cell_text, is_header in cell_ops:
            if cell_text:
                u16_len = _utf16_len(cell_text)
                pass2_reqs.append({
                    "insertText": {
                        "location": {"index": cell_start},
                        "text": cell_text,
                    }
                })
                pass2_reqs.append({
                    "updateParagraphStyle": {
                        "range": {"startIndex": cell_start, "endIndex": cell_start + u16_len + 1},
                        "paragraphStyle": {"direction": "RIGHT_TO_LEFT"},
                        "fields": "direction",
                    }
                })
                pass2_reqs.append({
                    "updateTextStyle": {
                        "range": {"startIndex": cell_start, "endIndex": cell_start + u16_len},
                        "textStyle": {"bold": bool(is_header)},
                        "fields": "bold",
                    }
                })
            else:
                pass2_reqs.append({
                    "updateParagraphStyle": {
                        "range": {"startIndex": cell_start, "endIndex": cell_start + 1},
                        "paragraphStyle": {"direction": "RIGHT_TO_LEFT"},
                        "fields": "direction",
                    }
                })

        if pass2_reqs:
            docs_svc.documents().batchUpdate(
                documentId=file_id, body={"requests": pass2_reqs}
            ).execute()


def push_to_drive_clean(file_id: str, finalized_paragraphs, table_output: str = "native_table"):
    """
    Format-preserving native RTL Google Docs rebuilder with UTF-16 safety and
    automatic bullet fallback whenever native table creation fails or has merged cells.
    Backward-compatible with plain list[str] inputs.
    Returns (success: bool, info_or_error: str).
    """
    effective_table_mode = table_output if table_output in VALID_TABLE_OUTPUTS else "native_table"
    blocks, saw_table, used_native_table, converted_to_bullets = _normalize_blocks_for_push(
        finalized_paragraphs, table_output=effective_table_mode
    )

    if not blocks or not _blocks_contain_arabic(blocks):
        return False, "لا يوجد نص عربي صالح لرفعه إلى Google Drive."

    try:
        docs_svc, _, _ = _build_fresh_google_services()
        if used_native_table:
            try:
                _execute_structured_docs_push(docs_svc, file_id, blocks)
                return True, "native_table"
            except Exception:
                fallback_blocks, _, _, _ = _normalize_blocks_for_push(
                    finalized_paragraphs, table_output="bullets"
                )
                _execute_structured_docs_push(docs_svc, file_id, fallback_blocks)
                return True, "bullets_fallback"

        _execute_structured_docs_push(docs_svc, file_id, blocks)
        if saw_table and converted_to_bullets:
            return True, "bullets"
        return True, ""
    except Exception as e:
        return False, str(e)


# ==========================================
# 9. LOCAL FFMPEG MP3 CONVERSION, UPLOAD & GAS PROXY
# ==========================================
def _set_audio_error(msg: str):
    try:
        st.session_state["last_audio_error"] = msg
    except Exception:
        pass


def _convert_bytes_to_mp3(audio_bytes: bytes, source_ext: str) -> bytes:
    """Converts WAV/M4A/non-MP3 audio bytes into mono 128kbps MP3 locally using ffmpeg."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("أداة ffmpeg غير مثبتة على الخادم (تأكد من وجود ملف packages.txt يحتوي على ffmpeg).")

    in_path, out_path = "", ""
    try:
        with tempfile.NamedTemporaryFile(suffix=f".{source_ext}", delete=False) as f_in:
            f_in.write(audio_bytes)
            in_path = f_in.name
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f_out:
            out_path = f_out.name

        cmd = [
            ffmpeg_bin,
            "-y",
            "-i", in_path,
            "-vn",
            "-ar", "44100",
            "-ac", "1",
            "-b:a", "128k",
            "-f", "mp3",
            out_path,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
            err_tail = (proc.stderr or "")[-250:].strip()
            raise RuntimeError(f"فشل تحويل الصوت عبر ffmpeg: {err_tail or 'ملف مخرجات فارغ'}")

        with open(out_path, "rb") as f_res:
            return f_res.read()
    finally:
        for p in (in_path, out_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass


def upload_audio_to_drive(uploaded_file, doc_name, parent_folder_id):
    _set_audio_error("")
    try:
        gas_url = st.secrets.get("GAS_WEBAPP_URL")
        gas_token = st.secrets.get("GAS_ACCESS_TOKEN")
        if not gas_url or not gas_token:
            _set_audio_error("إعدادات GAS_WEBAPP_URL أو GAS_ACCESS_TOKEN ناقصة في Secrets.")
            return None

        file_name_clean = re.sub(r'[\\/*?:<>]', "", doc_name).strip()
        file_ext = (
            uploaded_file.name.split(".")[-1].lower()
            if hasattr(uploaded_file, "name") and "." in uploaded_file.name
            else "wav"
        )
        raw_bytes = uploaded_file.getvalue()
        if not raw_bytes:
            _set_audio_error("الملف الصوتي فارغ.")
            return None

        if file_ext != "mp3":
            mp3_bytes = _convert_bytes_to_mp3(raw_bytes, file_ext)
            del raw_bytes
            gc.collect()
        else:
            mp3_bytes = raw_bytes

        b64_payload = base64.b64encode(mp3_bytes).decode("utf-8")
        del mp3_bytes
        gc.collect()

        payload = {
            "action": "upload_audio",
            "parent_folder_id": parent_folder_id,
            "file_name": f"{file_name_clean}.mp3",
            "mime_type": "audio/mpeg",
            "file_base64": b64_payload,
            "token": gas_token,
        }
        del b64_payload

        response = requests.post(gas_url, json=payload, timeout=90).json()
        if response.get("status") == "success" and response.get("webViewLink"):
            return response.get("webViewLink")

        _set_audio_error(response.get("message", "فشل رفع ملف MP3 عبر Google Apps Script."))
        return None
    except Exception as e:
        _set_audio_error(str(e))
        return None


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
        "audio_name": f"[Audio] {doc_name}.mp3" if aud_id else "",
    }
    response = requests.post(gas_url, json=payload, timeout=30).json()
    if response.get("status") != "success":
        raise Exception(response.get("message", "Unknown GAS Error"))
