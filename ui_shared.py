from datetime import datetime
import html as html_lib

import streamlit as st

from services import (
    ADMIN_STAGES,
    STATUS_REC_ASSIGNED,
    STATUS_REC_COMPLETED,
    STATUS_REC_PENDING,
    STATUS_REC_STARTED,
    STATUS_REV_ASSIGNED,
    STATUS_REV_COMPLETED,
    STATUS_REV_STARTED,
    STATUS_SUBMITTED,
    STATUS_TRANS_ASSIGNED,
    STATUS_TRANS_COMPLETED,
    STATUS_TRANS_STARTED,
    get_phase_from_status,
    parse_sheet_date,
)


# ==========================================
# 1. GLOBAL CUSTOM CSS
# ==========================================
def apply_custom_css():
    st.markdown(
        """
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800&family=Inter:wght@400;500;600;700&display=swap');

        html, body, [class*="css"] { font-family: 'Cairo', 'Inter', sans-serif; }

        textarea {
            font-family: 'Cairo', 'Inter', sans-serif !important;
            font-size: 16px !important;
            line-height: 1.6 !important;
            border-radius: 8px !important;
        }

        button[kind="primary"], button[kind="primaryFormSubmit"] {
            background-color: #10B981 !important;
            border-color: #10B981 !important;
            color: white !important;
            font-size: 15px !important;
            font-weight: 700 !important;
            border-radius: 8px !important;
            padding: 0.45rem 1rem !important;
            transition: all 0.2s ease-in-out !important;
        }
        button[kind="primary"]:hover, button[kind="primaryFormSubmit"]:hover {
            background-color: #059669 !important;
            border-color: #059669 !important;
            transform: translateY(-1px);
        }

        /* --- RTL ASSIGNMENT MATRIX STYLING --- */
        .mx-header-bar {
            direction: rtl;
            text-align: right;
            padding: 10px 14px;
            border-radius: 8px;
            margin-bottom: 4px;
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
        }
        .mx-title-link {
            font-family: 'Cairo', sans-serif;
            font-size: 17px;
            font-weight: 800;
            color: #F8FAFC !important;
            text-decoration: none !important;
        }
        .mx-title-link:hover { text-decoration: underline !important; color: #34D399 !important; }
        .mx-pills-wrap {
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            gap: 6px;
        }
        .mx-pill {
            display: inline-block;
            font-family: 'Cairo', 'Inter', sans-serif;
            font-size: 12px;
            font-weight: 700;
            padding: 3px 10px;
            border-radius: 999px;
            white-space: nowrap;
            vertical-align: middle;
        }
        .mx-pill-stage {
            font-size: 13px;
            font-weight: 800;
            padding: 3px 12px;
        }
        .vol-meta-bar {
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            gap: 8px;
            margin: 4px 0 10px 0;
            font-size: 13px;
            line-height: 1.5;
        }
        .vol-meta-sep {
            opacity: 0.45;
        }
        .vol-code {
            background: rgba(148, 163, 184, 0.16);
            padding: 2px 7px;
            border-radius: 5px;
            font-size: 12px;
            font-weight: 600;
        }
        .mx-row-label {
            direction: rtl;
            text-align: center;
            font-family: 'Cairo', sans-serif;
            font-size: 13px;
            font-weight: 700;
            color: #CBD5E1;
            background: rgba(148, 163, 184, 0.12);
            border: 1px solid rgba(148, 163, 184, 0.25);
            border-radius: 8px;
            padding: 9px 6px;
            margin-top: 2px;
        }
        .mx-article-num {
            direction: rtl;
            text-align: center;
            font-family: 'Cairo', sans-serif;
            font-size: 14px;
            font-weight: 800;
            color: #FFFFFF;
            border-radius: 8px;
            padding: 10px 6px;
        }
        .mx-role-head {
            direction: rtl;
            text-align: center;
            font-family: 'Cairo', sans-serif;
            font-size: 14px;
            font-weight: 700;
            padding: 6px 8px;
            border-radius: 7px;
            margin-bottom: 6px;
            transition: all 0.15s ease-in-out;
        }
        .mx-role-done {
            color: #6EE7B7;
            background: rgba(16, 185, 129, 0.09);
            border-top: 2px solid rgba(16, 185, 129, 0.4);
            opacity: 0.85;
        }
        .mx-role-upcoming {
            color: #94A3B8;
            background: rgba(148, 163, 184, 0.08);
            border-top: 2px solid rgba(148, 163, 184, 0.25);
            opacity: 0.72;
        }
        .mx-role-active-trans {
            color: #FDE68A;
            background: rgba(245, 158, 11, 0.22);
            border-top: 4px solid #F59E0B;
            box-shadow: 0 0 0 1px rgba(245, 158, 11, 0.5) inset;
            font-weight: 800;
        }
        .mx-role-active-rev {
            color: #BAE6FD;
            background: rgba(56, 189, 248, 0.22);
            border-top: 4px solid #38BDF8;
            box-shadow: 0 0 0 1px rgba(56, 189, 248, 0.5) inset;
            font-weight: 800;
        }
        .mx-role-active-rec {
            color: #DDD6FE;
            background: rgba(167, 139, 250, 0.24);
            border-top: 4px solid #A78BFA;
            box-shadow: 0 0 0 1px rgba(167, 139, 250, 0.5) inset;
            font-weight: 800;
        }
        .mx-role-active-alert {
            color: #FECACA;
            background: rgba(239, 68, 68, 0.24);
            border-top: 4px solid #EF4444;
            box-shadow: 0 0 0 1px rgba(239, 68, 68, 0.55) inset;
            font-weight: 800;
        }
        .mx-workload-bar {
            direction: rtl;
            text-align: right;
            font-family: 'Cairo', sans-serif;
            font-size: 13px;
            line-height: 1.9;
            background: rgba(30, 41, 59, 0.55);
            border: 1px solid rgba(148, 163, 184, 0.22);
            border-radius: 10px;
            padding: 10px 14px;
            margin-bottom: 12px;
        }

        /* --- BLOCK-TYPE BADGES & UNIFIED RTL TABLE EDITOR --- */
        .blk-badge {
            display: inline-block;
            font-family: 'Cairo', sans-serif;
            font-size: 12px;
            font-weight: 700;
            padding: 2px 10px;
            border-radius: 999px;
            margin-right: 8px;
            vertical-align: middle;
        }
        .blk-badge-heading {
            background: rgba(56, 189, 248, 0.18);
            color: #38BDF8;
            border: 1px solid rgba(56, 189, 248, 0.45);
        }
        .blk-badge-list {
            background: rgba(167, 139, 250, 0.18);
            color: #C4B5FD;
            border: 1px solid rgba(167, 139, 250, 0.45);
        }
        .blk-badge-table {
            background: rgba(16, 185, 129, 0.18);
            color: #34D399;
            border: 1px solid rgba(16, 185, 129, 0.45);
        }
        .tbl-row-header {
            direction: rtl;
            text-align: right;
            font-family: 'Cairo', sans-serif;
            font-size: 13px;
            font-weight: 800;
            color: #FDE68A;
            background: rgba(245, 158, 11, 0.14);
            border-right: 4px solid #F59E0B;
            padding: 6px 12px;
            border-radius: 6px;
            margin: 8px 0 6px 0;
        }
        .tbl-row-label {
            direction: rtl;
            text-align: right;
            font-family: 'Cairo', sans-serif;
            font-size: 13px;
            font-weight: 700;
            color: #CBD5E1;
            background: rgba(148, 163, 184, 0.12);
            border-right: 3px solid #64748B;
            padding: 5px 12px;
            border-radius: 6px;
            margin: 10px 0 6px 0;
        }
        .tbl-en-cell {
            direction: ltr;
            text-align: left;
            font-family: 'Inter', sans-serif;
            font-size: 13px;
            line-height: 1.5;
            background: rgba(56, 189, 248, 0.08);
            border: 1px solid rgba(56, 189, 248, 0.24);
            border-radius: 6px;
            padding: 7px 10px;
            margin-bottom: 6px;
        }
        .tbl-cell-diff {
            direction: rtl;
            text-align: right;
            font-family: 'Cairo', sans-serif;
            font-size: 14px;
            line-height: 1.7;
            background: #f8fafc;
            color: #0f172a;
            border: 1px solid #cbd5e1;
            border-radius: 6px;
            padding: 6px 10px;
            margin-bottom: 6px;
        }
        .tbl-diff-del {
            background-color: #ffcdd2;
            color: #b71c1c;
            text-decoration: line-through;
            padding: 1px 4px;
            border-radius: 4px;
        }
        .tbl-diff-add {
            background-color: #c8e6c9;
            color: #1b5e20;
            font-weight: 700;
            padding: 1px 4px;
            border-radius: 4px;
        }

        /* --- RECORDER STUDIO READING MODE & SPOKEN TABLE CARD --- */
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
        .reading-mode h1, .reading-mode h2, .reading-mode h3, .reading-mode h4 {
            font-family: 'Cairo', sans-serif !important;
            color: #0f172a !important;
            direction: rtl;
            text-align: right;
            margin: 18px 0 10px 0;
            line-height: 1.6;
        }
        .reading-mode h1 { font-size: 30px; font-weight: 800; border-bottom: 2px solid #e2e8f0; padding-bottom: 8px; }
        .reading-mode h2 { font-size: 26px; font-weight: 800; }
        .reading-mode h3 { font-size: 23px; font-weight: 700; color: #1e293b !important; }
        .reading-mode p {
            margin: 0 0 16px 0;
        }
        .reading-mode ul, .reading-mode ol {
            direction: rtl;
            text-align: right;
            padding-right: 28px;
            padding-left: 0;
            margin: 8px 0 18px 0;
        }
        .reading-mode li {
            margin-bottom: 8px;
        }
        .rec-spoken-card {
            direction: rtl;
            text-align: right;
            background-color: #f1f5f9;
            border-right: 5px solid #0284c7;
            border-radius: 10px;
            padding: 18px 22px;
            margin: 20px 0;
            color: #0f172a;
        }
        .rec-spoken-title {
            font-size: 18px;
            font-weight: 800;
            color: #0369a1;
            margin-bottom: 12px;
        }
        .rec-spoken-item {
            font-size: 21px;
            line-height: 2.1;
            margin-bottom: 10px;
            padding-bottom: 8px;
            border-bottom: 1px dashed #cbd5e1;
        }
        .rec-spoken-item:last-child {
            border-bottom: none;
            margin-bottom: 0;
            padding-bottom: 0;
        }
        .rec-rtl-table {
            width: 100%;
            border-collapse: collapse;
            direction: rtl;
            text-align: right;
            margin: 20px 0;
            font-size: 19px;
            line-height: 1.8;
            background: #ffffff;
        }
        .rec-rtl-table th {
            background: #e2e8f0;
            color: #0f172a;
            font-weight: 800;
            padding: 12px 14px;
            border: 1px solid #cbd5e1;
        }
        .rec-rtl-table td {
            padding: 10px 14px;
            border: 1px solid #cbd5e1;
            color: #0f172a;
            vertical-align: top;
        }
        .rec-rtl-table tr:nth-child(even) td {
            background: #f8fafc;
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


# ==========================================
# 2. DEADLINE & COUNTDOWN HELPERS
# ==========================================
def get_role_due_str(task, role_mode):
    if not task:
        return ""
    if role_mode == "Translator Mode":
        raw = task.get("t_due", "")
    elif role_mode == "Reviewer Mode":
        raw = task.get("r_due", "")
    elif role_mode == "Recorder Mode":
        raw = task.get("rec_due", "")
    else:
        raw = ""
    return str(raw).strip() if raw else ""


def build_countdown_pill_html(due_dt, today_dt=None, bilingual=False):
    if isinstance(due_dt, str):
        due_dt = parse_sheet_date(due_dt)
    elif isinstance(due_dt, datetime):
        due_dt = due_dt.date()
    if not due_dt:
        return ""
    if today_dt is None:
        today_dt = datetime.today().date()
    diff = (due_dt - today_dt).days
    if diff < 0:
        late = abs(diff)
        if late == 1:
            ar_txt = "متأخر بيوم واحد"
        elif late == 2:
            ar_txt = "متأخر بيومين"
        elif 3 <= late <= 10:
            ar_txt = f"متأخر {late} أيام"
        else:
            ar_txt = f"متأخر {late} يوماً"
        if bilingual:
            en_txt = f"Overdue by {late} {'day' if late == 1 else 'days'}"
            txt = f"🔴 {en_txt} • {ar_txt}"
        else:
            txt = f"🔴 {ar_txt}"
        return (
            f"<span class='mx-pill' "
            f"style='background:rgba(239,68,68,0.26);color:#FCA5A5;border:1px solid rgba(239,68,68,0.5);'>{txt}</span>"
        )
    if diff == 0:
        txt = "⚠️ Due Today • التسليم اليوم" if bilingual else "⚠️ التسليم اليوم"
        return (
            f"<span class='mx-pill' "
            f"style='background:rgba(245,158,11,0.25);color:#FCD34D;border:1px solid rgba(245,158,11,0.5);'>"
            f"{txt}</span>"
        )
    if diff == 1:
        txt = "⏳ Due Tomorrow • التسليم غداً" if bilingual else "⏳ التسليم غداً"
        return (
            f"<span class='mx-pill' "
            f"style='background:rgba(245,158,11,0.16);color:#FDE68A;border:1px solid rgba(245,158,11,0.35);'>"
            f"{txt}</span>"
        )
    if diff == 2:
        ar_txt = "متبقي يومان"
    elif 3 <= diff <= 10:
        ar_txt = f"متبقي {diff} أيام"
    else:
        ar_txt = f"متبقي {diff} يوماً"
    if bilingual:
        txt = f"⏳ {diff} days left • {ar_txt}"
    else:
        txt = f"⏳ {ar_txt}"
    return (
        f"<span class='mx-pill' "
        f"style='background:rgba(16,185,129,0.16);color:#6EE7B7;border:1px solid rgba(16,185,129,0.32);'>{txt}</span>"
    )


def format_ar_task_count(count, kind):
    if kind == "overdue":
        if count == 1:
            return "مهمة واحدة متأخرة"
        if count == 2:
            return "مهمتان متأخرتان"
        if 3 <= count <= 10:
            return f"{count} مهام متأخرة"
        return f"{count} مهمة متأخرة"
    if count == 1:
        return "مهمة واحدة تسليمها اليوم"
    if count == 2:
        return "مهمتان تسليمهما اليوم"
    if 3 <= count <= 10:
        return f"{count} مهام تسليمها اليوم"
    return f"{count} مهمة تسليمها اليوم"


def render_workspace_deadline_bar(task, role_mode):
    due_str = get_role_due_str(task, role_mode)
    safe_due = html_lib.escape(due_str if due_str else "N/A")
    countdown_pill = build_countdown_pill_html(due_str, bilingual=True)
    st.markdown(
        f"<div class='vol-meta-bar'>"
        f"<span class='vol-meta-text'>📅 <strong>Phase Deadline • موعد التسليم:</strong> "
        f"<code class='vol-code'>{safe_due}</code></span>"
        f"{countdown_pill}"
        f"</div>",
        unsafe_allow_html=True,
    )


def format_elapsed_ar(seconds):
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs} ثانية"
    mins, rem = divmod(secs, 60)
    if rem == 0:
        return f"{mins} دقيقة"
    return f"{mins} دقيقة و {rem} ثانية"


# ==========================================
# 3. BLOCK-TYPE & STRUCTURE BADGE HELPERS
# ==========================================
def build_block_type_badge_html(block_type: str) -> str:
    bt = str(block_type or "paragraph").strip().lower()
    if bt == "title":
        return "<span class='blk-badge blk-badge-heading'>🏷️ عنوان رئيسي</span>"
    if bt in ("heading_1", "heading_2", "heading_3"):
        return "<span class='blk-badge blk-badge-heading'>🏷️ عنوان</span>"
    if bt == "bullet":
        return "<span class='blk-badge blk-badge-list'>• نقطة</span>"
    if bt == "numbered":
        return "<span class='blk-badge blk-badge-list'>🔢 قائمة مرقمة</span>"
    if bt == "table":
        return "<span class='blk-badge blk-badge-table'>📊 جدول</span>"
    return ""


def build_structure_badge_text(stats: dict) -> str:
    """Compact Arabic structure badge for Admin Pre-Dispatch."""
    if not stats:
        return "📄 عادي"
    parts = []
    tbls = int(stats.get("tables", 0) or 0)
    hdgs = int(stats.get("headings", 0) or 0)
    lsts = int(stats.get("lists", 0) or 0)
    if tbls > 0:
        parts.append(f"📊 جدول ({tbls})")
    if hdgs > 0 or lsts > 0:
        parts.append("📑 عناوين وقوائم")
    return " • ".join(parts) if parts else "📄 عادي"


# ==========================================
# 4. MATRIX STAGE BADGES & VOLUNTEER FORMATTERS
# ==========================================
STAGE_DROPDOWN_LABELS_AR = {
    STATUS_TRANS_ASSIGNED: "🟠 إسناد للترجمة",
    STATUS_TRANS_STARTED: "🟠 الترجمة (جاري العمل)",
    STATUS_TRANS_COMPLETED: "🔵 اكتملت الترجمة (بانتظار التدقيق)",
    STATUS_REV_ASSIGNED: "🔵 إسناد للتدقيق",
    STATUS_REV_STARTED: "🔵 التدقيق (جاري العمل)",
    STATUS_REV_COMPLETED: "🟣 اكتمل التدقيق",
    STATUS_REC_PENDING: "🔴 بانتظار تعيين مسجّل",
    STATUS_REC_ASSIGNED: "🟣 إسناد للتسجيل الصوتي",
    STATUS_REC_STARTED: "🟣 التسجيل الصوتي (جاري العمل)",
    STATUS_REC_COMPLETED: "🟢 جاهز للتسليم النهائي",
    STATUS_SUBMITTED: "✅ تم التسليم للعميل",
}


def format_stage_dropdown(status_str, cur_status):
    lbl = STAGE_DROPDOWN_LABELS_AR.get(status_str, status_str)
    if status_str == cur_status and status_str not in ADMIN_STAGES:
        return f"{lbl} • حالية"
    return lbl


def build_stage_pill_html(status_str):
    pill_map = {
        STATUS_TRANS_ASSIGNED: ("🟠 الترجمة • لم يبدأ", "rgba(245,158,11,0.25)", "#FDE68A", "rgba(245,158,11,0.55)"),
        STATUS_TRANS_STARTED: ("🟠 الترجمة • جاري العمل", "rgba(245,158,11,0.34)", "#FEF3C7", "#F59E0B"),
        STATUS_TRANS_COMPLETED: ("🔵 التدقيق • لم يبدأ", "rgba(56,189,248,0.24)", "#BAE6FD", "rgba(56,189,248,0.55)"),
        STATUS_REV_ASSIGNED: ("🔵 التدقيق • لم يبدأ", "rgba(56,189,248,0.24)", "#BAE6FD", "rgba(56,189,248,0.55)"),
        STATUS_REV_STARTED: ("🔵 التدقيق • جاري العمل", "rgba(56,189,248,0.34)", "#E0F2FE", "#38BDF8"),
        STATUS_REV_COMPLETED: ("🟣 بانتظار التسجيل", "rgba(167,139,250,0.24)", "#DDD6FE", "rgba(167,139,250,0.55)"),
        STATUS_REC_PENDING: ("🔴 بانتظار تعيين مسجّل", "rgba(239,68,68,0.28)", "#FECACA", "#EF4444"),
        STATUS_REC_ASSIGNED: ("🟣 التسجيل • لم يبدأ", "rgba(167,139,250,0.25)", "#DDD6FE", "rgba(167,139,250,0.55)"),
        STATUS_REC_STARTED: ("🟣 التسجيل • جاري العمل", "rgba(167,139,250,0.35)", "#EDE9FE", "#A78BFA"),
        STATUS_REC_COMPLETED: ("🟢 جاهز للتسليم النهائي", "rgba(16,185,129,0.28)", "#A7F3D0", "#10B981"),
        STATUS_SUBMITTED: ("✅ تم التسليم", "rgba(16,185,129,0.2)", "#A7F3D0", "#10B981"),
    }
    text, bg, fg, bdr = pill_map.get(
        status_str,
        (html_lib.escape(status_str or "غير محدد"), "rgba(100,116,139,0.22)", "#E2E8F0", "rgba(148,163,184,0.4)"),
    )
    return (
        f"<span class='mx-pill mx-pill-stage' "
        f"style='background:{bg};color:{fg};border:1px solid {bdr};'>{text}</span>"
    )


def get_role_header_meta(role_key, cur_status, cur_phase, cur_t, cur_rec):
    """Returns (css_class, label_text) so ONLY the active column spotlights brightly."""
    if role_key == "Translation":
        if cur_phase == "Translation":
            return "mx-role-head mx-role-active-trans", "🟠 المترجم ◄ الآن"
        suffix = "(AI)" if not cur_t else "(تم)"
        return "mx-role-head mx-role-done", f"✅ المترجم {suffix}"

    if role_key == "Review":
        if cur_phase == "Review":
            return "mx-role-head mx-role-active-rev", "🔵 المدقق ◄ الآن"
        if cur_phase == "Translation":
            return "mx-role-head mx-role-upcoming", "⚪ المدقق (لاحقاً)"
        return "mx-role-head mx-role-done", "✅ المدقق (تم)"

    if cur_status == STATUS_REC_PENDING:
        return "mx-role-head mx-role-active-alert", "🔴 المسجل ◄ مطلوب تعيين"
    if cur_phase == "Recording":
        return "mx-role-head mx-role-active-rec", "🟣 المسجل ◄ الآن"
    if cur_status == STATUS_REC_COMPLETED:
        suffix = "(معفى)" if cur_rec == "SKIP_AUDIO" else "(تم)"
        return "mx-role-head mx-role-done", f"✅ المسجل {suffix}"
    suffix = "(معفى)" if cur_rec == "SKIP_AUDIO" else "(لاحقاً)"
    return "mx-role-head mx-role-upcoming", f"⚪ المسجل {suffix}"


def format_vol_label(email_key, vols):
    if not email_key or email_key.startswith("["):
        return email_key
    v_info = (vols or {}).get(email_key, {})
    return f"{v_info.get('name', email_key)} ({email_key})"


def format_vol_name(email_key, vols):
    if not email_key:
        return "غير معين"
    if email_key == "SKIP_AUDIO":
        return "🚫 معفى من التسجيل"
    v_info = (vols or {}).get(email_key, {})
    return v_info.get("name", email_key.split("@")[0])


def get_phase_accent(status_str):
    phase = get_phase_from_status(status_str)
    if status_str == STATUS_REC_COMPLETED:
        return "#10B981", "rgba(16, 185, 129, 0.14)"
    if status_str == STATUS_REC_PENDING:
        return "#EF4444", "rgba(239, 68, 68, 0.14)"
    if phase == "Translation":
        return "#F59E0B", "rgba(245, 158, 11, 0.12)"
    if phase == "Review":
        return "#38BDF8", "rgba(56, 189, 248, 0.12)"
    if phase == "Recording":
        return "#A78BFA", "rgba(167, 139, 250, 0.13)"
    return "#64748B", "rgba(100, 116, 139, 0.12)"


def resolve_updated_due(new_dt, orig_dt, orig_str):
    if new_dt is None:
        return orig_str if orig_dt is None else ""
    return new_dt.strftime("%b %d, %Y")


def clear_matrix_widget_keys():
    for k in list(st.session_state.keys()):
        if k.startswith("mx_"):
            del st.session_state[k]
