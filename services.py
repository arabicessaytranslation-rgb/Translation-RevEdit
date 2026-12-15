import base64
from datetime import datetime
import difflib
from email.message import EmailMessage
import gc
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

_THREAD_LOCAL = threading.local()
_EMAIL_REGEX = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")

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
# 3. DATE, PHASE, URL & DIFF UTILITIES
# ==========================================
def parse_sheet_date(d_str):
    if not d_str:
        return None
    s = str(d_str).strip()
    if not s:
        return None

    # 1. Full-year and 2-digit-year formats (unambiguous first)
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

    # 2. Legacy yearless formats (e.g., "Jan 05", "5-Jan", "Jan-05")
    # Pick the valid date across (year-1, year, year+1) closest to today.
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
    if not original or original.startswith("[MISSING"):
        return (
            "<div dir='rtl' style='text-align: right; color: #0369a1; background-color: #e0f2fe; "
            "padding: 10px; border-radius: 5px; font-family: \"Cairo\";'>✨ Initial AI Draft</div>"
        )
    if original.strip() == suggested.strip():
        return (
            "<div dir='rtl' style='text-align: right; color: #155724; background-color: #d4edda; "
            "padding: 10px; border-radius: 5px; font-family: \"Cairo\";'>✨ Perfect Match — No Edits Needed</div>"
        )
    diff = difflib.ndiff(original.split(), suggested.split())
    html = [
        "<div dir='rtl' style='font-family: \"Cairo\", sans-serif; font-size: 18px; line-height: 2; "
        "text-align: right; background-color: #f8f9fa; padding: 15px; border-radius: 8px; border: 1px solid #e9ecef;'>"
    ]
    for word in diff:
        if word.startswith("- "):
            html.append(
                f"<span style='background-color: #ffcdd2; color: #b71c1c; text-decoration: line-through; "
                f"padding: 2px; border-radius: 4px;'>{word[2:]}</span>"
            )
        elif word.startswith("+ "):
            html.append(
                f"<span style='background-color: #c8e6c9; color: #1b5e20; font-weight: bold; "
                f"padding: 2px; border-radius: 4px;'>{word[2:]}</span>"
            )
        elif word.startswith("  "):
            html.append(f"<span style='color: #212529;'>{word[2:]}</span>")
    html.append("</div>")
    return " ".join(html)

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

def _fetch_assignments_live():
    _, _, sheets_svc = get_google_services()
    if not sheets_svc:
        return []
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
    except Exception:
        _reset_thread_google_services()
        return []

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
    assignments = _fetch_assignments_live()
    target_row_idx = None
    existing_audio = ""

    # Prefer exact row_index when provided and still matching doc_id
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

# ==========================================
# 6. SESSIONS, LOCKS & DRAFT PERSISTENCE
# ==========================================
def _is_seg_complete_local(seg):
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

def _parse_session_payload(saved_json):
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

def _summarize_segments_local(segments):
    if not segments:
        return "empty", 0, 0
    total = len(segments)
    done = sum(1 for s in segments if _is_seg_complete_local(s))
    has_any_arabic = any(
        re.search(r"[\u0600-\u06FF]", str(s.get("user_arabic", "")))
        for s in segments if isinstance(s, dict)
    )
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
                body={"values": [row_data[:26]]},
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
# 7. GOOGLE DRIVE & DOCS (CACHED LISTING + FIXED-SEPARATOR PUSH)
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
    return res.get("files", [])

@st.cache_data(ttl=120)
def list_drive_docs(parent_id):
    _, drive_svc, _ = get_google_services()
    if not drive_svc or not parent_id:
        return []
    q = f"'{parent_id}' in parents and mimeType='application/vnd.google-apps.document' and trashed=false"
    res = drive_svc.files().list(q=q, fields="files(id, name)", pageSize=100).execute()
    return res.get("files", [])

def _get_main_body_content(document):
    tabs = document.get("tabs", [])
    if tabs:
        return tabs[0].get("documentTab", {}).get("body", {}).get("content", [])
    return document.get("body", {}).get("content", [])

def _parse_docs_elements(elements):
    paras = []
    for elem in elements:
        if "paragraph" in elem:
            para_text = ""
            bullet_prefix = "• " if "bullet" in elem.get("paragraph", {}) else ""
            for run in elem.get("paragraph", {}).get("elements", []):
                if "textRun" in run:
                    para_text += run.get("textRun", {}).get("content", "")
                elif "richLink" in run:
                    para_text += run.get("richLink", {}).get("richLinkProperties", {}).get("title", "")
                elif "person" in run:
                    para_text += run.get("person", {}).get("personProperties", {}).get("name", "")

            clean_text = bullet_prefix + para_text.strip()
            if bool(re.search(r"[a-zA-Z0-9\u0600-\u06FF\*\-\=]", clean_text)):
                paras.append({
                    "text": clean_text,
                    "start": elem.get("startIndex"),
                    "end": elem.get("endIndex"),
                })
        elif "table" in elem:
            for row in elem.get("table", {}).get("tableRows", []):
                for cell in row.get("tableCells", []):
                    paras.extend(_parse_docs_elements(cell.get("content", [])))
    return paras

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
            return _parse_docs_elements(_get_main_body_content(document))
        return None
    except Exception as e:
        _reset_thread_google_services()
        if not is_retry:
            return extract_text_from_drive(file_id, is_retry=True, store_parent=store_parent)
        return None

def verify_drive_has_arabic(file_id: str) -> bool:
    paras = extract_text_from_drive(file_id, store_parent=False)
    if not paras:
        return False
    return any(re.search(r"[\u0600-\u06FF]", p.get("text", "")) for p in paras)

def push_to_drive_clean(file_id: str, finalized_paragraphs):
    """Fixed-separator clean push: replaces content above separator atomically."""
    cleaned_paras = []
    for item in finalized_paragraphs or []:
        raw = item.get("final_arabic", "") if isinstance(item, dict) else str(item)
        single_line = re.sub(r"\s*\r?\n+\s*", " ", raw).strip()
        if single_line:
            cleaned_paras.append(single_line)

    arabic_text = "\n\n".join(cleaned_paras)
    if not arabic_text or not re.search(r"[\u0600-\u06FF]", arabic_text):
        return False, "لا يوجد نص عربي صالح لرفعه إلى Google Drive."

    try:
        docs_svc, _, _ = _build_fresh_google_services()
        try:
            document = docs_svc.documents().get(documentId=file_id, includeTabsContent=True).execute()
        except Exception:
            document = docs_svc.documents().get(documentId=file_id).execute()

        body_content = _get_main_body_content(document)
        sep_start = None
        for elem in body_content:
            if "paragraph" in elem:
                p_text = "".join(
                    run.get("textRun", {}).get("content", "")
                    for run in elem.get("paragraph", {}).get("elements", [])
                    if "textRun" in run
                )
                if DOC_SEPARATOR in p_text:
                    sep_start = elem.get("startIndex")
                    break

        requests_arr = []
        if sep_start is not None:
            if sep_start > 1:
                requests_arr.append({
                    "deleteContentRange": {
                        "range": {"startIndex": 1, "endIndex": sep_start}
                    }
                })
            requests_arr.append({
                "insertText": {
                    "location": {"index": 1},
                    "text": arabic_text + "\n\n\n",
                }
            })
        else:
            requests_arr.append({
                "insertText": {
                    "location": {"index": 1},
                    "text": arabic_text + f"\n\n\n{DOC_SEPARATOR}\n\n",
                }
            })

        docs_svc.documents().batchUpdate(documentId=file_id, body={"requests": requests_arr}).execute()
        return True, ""
    except Exception as e:
        return False, str(e)

# ==========================================
# 8. LOCAL FFMPEG MP3 CONVERSION, UPLOAD & GAS PROXY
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
