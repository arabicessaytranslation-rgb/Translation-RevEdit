from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import gc
import html as html_lib
import queue
import re
import time

import pandas as pd
import requests
import streamlit as st
import streamlit.components.v1 as components

from ai_engine import (
    deep_polish_admin_segments,
    get_admin_best_models,
    get_api_key_list,
    get_filtered_live_models,
    import_existing_drive_translation,
    is_segment_complete,
    retry_incomplete_segments,
    run_reviewer_ai_pipeline,
    run_translator_ai_pipeline,
    summarize_segments,
    test_ai_engine_sample,
    translate_admin_adhoc_text,
)
from services import (
    ADMIN_REFRESH_COOLDOWN_SECONDS,
    ADMIN_STAGES,
    GLOSSARY_RANGE,
    GLOSSARY_SPREADSHEET_ID,
    LOCK_TIMEOUT_SECONDS,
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
    VOLUNTEERS_RANGE,
    acquire_document_lock,
    admin_force_unlock,
    assign_task_to_sheet,
    clear_all_caches,
    clear_all_sessions,
    ensure_session_row_for_admin,
    extract_id_from_url,
    extract_text_from_drive,
    fetch_assignments,
    fetch_glossary_pairs,
    fetch_sessions_map,
    fetch_volunteers,
    format_role_notification_email,
    generate_html_diff,
    get_google_services,
    get_phase_from_status,
    is_session_actively_locked,
    is_task_overdue,
    list_drive_docs,
    list_drive_folders,
    manage_document_lock,
    overwrite_sheet_data,
    parse_sheet_date,
    proxy_deploy_to_gas,
    push_to_drive_clean,
    release_document_lock,
    release_lock_keep_draft,
    save_draft_to_sheet,
    send_bcc_broadcast,
    send_bulk_system_emails,
    send_system_email,
    transition_task_and_notify,
    update_assignment_audio_link,
    update_assignment_status,
    upload_audio_to_drive,
    verify_drive_has_arabic,
)

# ==========================================
# 1. PAGE CONFIG, CUSTOM CSS & GUARDRAILS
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

docs_service, drive_service, sheets_service = get_google_services()
if not sheets_service:
    st.stop()


# ==========================================
# 1A. SHARED DEADLINE COUNTDOWN HELPERS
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


def _format_ar_task_count(count, kind):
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


# ==========================================
# 1B. ADMIN-ONLY INSTANT TRANSLATOR RENDERER
# ==========================================
def _clear_admin_translator_state():
    st.session_state["admin_tr_result"] = None
    st.session_state["admin_tr_source_input"] = ""
    st.session_state["admin_tr_context_hint"] = ""


def render_admin_best_translator_tab(glossary_pairs, is_admin: bool = False):
    """Strictly Admin-only highest-accuracy paragraph & article translator."""
    if not is_admin or st.session_state.get("user_role") != "admin":
        st.error("⛔ هذه الأداة مخصصة للإدارة فقط.")
        return

    glossary_pairs = glossary_pairs or []

    st.subheader("🌐 مترجم الإدارة الفوري (أعلى دقة)")
    st.caption(
        "ترجمة فورية لأي فقرة أو مقال كامل بأولوية نماذج Pro + المراجعة الآلية المزدوجة (2-Pass) "
        "+ فحص القاموس تلقائياً دون أي تعديل على Google Drive أو جداول المهام."
    )

    c1, c2 = st.columns(2)
    gender_options = {
        "تلقائي (حسب النص)": "auto",
        "مذكر (Male)": "male",
        "مؤنث (Female)": "female",
        "جمع / نحن (Plural)": "plural",
        "محايد / غير شخصي (Neutral)": "neutral",
    }
    tone_options = {
        "قصة تعافي شخصية (أسلوب الزمالة الدافئ)": "12-Step Personal Story (humble, warm, honest, non-moralizing fellowship voice)",
        "قراءة أو نص أدبي تعافي (رصين وملهم)": "12-Step Recovery Literature Reading (lucid, resonant, dignified Modern Standard Arabic)",
        "إعلان أو رسالة رسمية للفريق": "Formal Fellowship Announcement (clear, courteous, structured Arabic)",
        "مقال عام (فصيح وسلس)": "General High-Quality Literary Arabic (accurate, natural, idiomatic)",
    }

    with c1:
        gender_label = st.selectbox(
            "جنس المتحدث / الضمائر",
            options=list(gender_options.keys()),
            key="admin_tr_gender",
        )
    with c2:
        tone_label = st.selectbox(
            "أسلوب ونبرة الترجمة",
            options=list(tone_options.keys()),
            key="admin_tr_tone",
        )

    context_hint = st.text_input(
        "ملاحظة سياقية اختيارية (مثال: المتحدثة أم تروي تجربتها في الخطوة الرابعة)",
        placeholder="اختياري — مفيد جداً عند لصق فقرة واحدة معزولة...",
        key="admin_tr_context_hint",
    )

    t1, t2, t3 = st.columns(3)
    with t1:
        use_glossary = st.checkbox(
            f"تطبيق القاموس الرسمي ({len(glossary_pairs)} مصطلح)",
            value=True,
            key="admin_tr_use_glossary",
        )
    with t2:
        use_pro = st.checkbox(
            "أولوية نماذج Pro (أعلى دقة)",
            value=True,
            key="admin_tr_use_pro",
        )
    with t3:
        use_two_pass = st.checkbox(
            "المراجعة الآلية المزدوجة (2-Pass)",
            value=True,
            key="admin_tr_two_pass",
        )

    source_text = st.text_area(
        "النص الإنجليزي (فقرة واحدة أو مقال كامل)",
        height=210,
        placeholder="الصق هنا أي فقرة أو مقال باللغة الإنجليزية...",
        key="admin_tr_source_input",
    )

    if source_text.strip():
        p_count = len([p for p in source_text.splitlines() if p.strip()])
        w_count = len(source_text.split())
        st.caption(f"📊 الإحصائيات: **{w_count}** كلمة | **{p_count}** فقرة")

    current_res = st.session_state.get("admin_tr_result")
    has_result = isinstance(current_res, dict) and bool(current_res.get("ok"))

    b1, b2, b3 = st.columns([2, 2, 1])
    with b1:
        run_translate = st.button(
            "✨ ترجمة بأعلى دقة",
            type="primary",
            use_container_width=True,
            key="admin_tr_run_btn",
        )
    with b2:
        run_deep_polish = st.button(
            "🪄 تعميق الصياغة الأدبية (Pass 3)",
            disabled=not has_result,
            use_container_width=True,
            key="admin_tr_polish_btn",
        )
    with b3:
        st.button(
            "🗑️ مسح",
            use_container_width=True,
            key="admin_tr_clear_btn",
            on_click=_clear_admin_translator_state,
        )

    if run_translate:
        if not source_text.strip():
            st.warning("الرجاء لصق النص الإنجليزي أولاً.")
        else:
            prog_bar = st.progress(0.0, text="⏳ جاري تهيئة محرك الترجمة...")

            def _on_progress(done, total, model_name):
                ratio = min(max(done / max(total, 1), 0.05), 1.0)
                m_lbl = f" ({model_name})" if model_name else ""
                prog_bar.progress(ratio, text=f"⚙️ المرحلة {done} من {total}{m_lbl}...")

            active_glossary = glossary_pairs if use_glossary else []
            res = translate_admin_adhoc_text(
                source_text=source_text,
                glossary_pairs=active_glossary,
                narrator_gender=gender_options[gender_label],
                tone_preset=tone_options[tone_label],
                context_hint=context_hint,
                use_pro_models=use_pro,
                auto_polish=use_two_pass,
                on_batch_done=_on_progress,
            )
            prog_bar.empty()
            st.session_state["admin_tr_result"] = res
            st.rerun()

    if run_deep_polish and has_result:
        prev_res = current_res or {}
        prog_bar = st.progress(0.0, text="🪄 جاري تعميق الصياغة الأدبية (Pass 3)...")

        def _on_polish_progress(done, total, model_name):
            ratio = min(max(done / max(total, 1), 0.05), 1.0)
            m_lbl = f" ({model_name})" if model_name else ""
            prog_bar.progress(ratio, text=f"🪄 تنقيح الدفعة {done} من {total}{m_lbl}...")

        active_glossary = glossary_pairs if use_glossary else []
        pol_res = deep_polish_admin_segments(
            segments=prev_res.get("segments", []),
            glossary_pairs=active_glossary,
            manual_brief=prev_res.get("manual_brief", ""),
            use_pro_models=use_pro,
            on_batch_done=_on_polish_progress,
        )
        prog_bar.empty()
        if isinstance(pol_res, dict) and pol_res.get("ok"):
            pol_res["deep_polished"] = True
            st.session_state["admin_tr_result"] = pol_res
            st.rerun()
        else:
            err_msg = pol_res.get("error", "تعذر تعميق الصياغة.") if isinstance(pol_res, dict) else "تعذر تعميق الصياغة."
            st.error(f"❌ {err_msg}")

    res = st.session_state.get("admin_tr_result")
    if isinstance(res, dict):
        if not res.get("ok"):
            st.error(f"❌ {res.get('error', 'حدث خطأ أثناء الترجمة.')}")
        else:
            st.divider()
            badge = " • ✨ Pass 3 (تنقيح أدبي)" if res.get("deep_polished") else ""
            st.markdown(
                f"**النموذج المستخدم:** `{res.get('model_used', 'unknown')}` | "
                f"**الزمن:** `{res.get('elapsed', 0)} ثانية`{badge}"
            )

            safe_html = html_lib.escape(res.get("arabic_text", "")).replace("\n", "<br>")
            st.markdown(
                f"""
                <div dir="rtl" style="
                    background-color: #f8fafc;
                    color: #0f172a;
                    border: 1px solid #cbd5e1;
                    border-right: 4px solid #10B981;
                    border-radius: 8px;
                    padding: 18px 22px;
                    font-family: 'Cairo', sans-serif;
                    font-size: 1.08rem;
                    line-height: 1.95;
                    text-align: right;
                    margin-bottom: 12px;
                ">{safe_html}</div>
                """,
                unsafe_allow_html=True,
            )

            dl_col, copy_col = st.columns([1, 2])
            with dl_col:
                st.download_button(
                    label="⬇️ تحميل كملف نصي (.txt)",
                    data=res.get("arabic_text", ""),
                    file_name="admin_translation_ar.txt",
                    mime="text/plain; charset=utf-8",
                    use_container_width=True,
                    key="admin_tr_download_btn",
                )
            with copy_col:
                with st.expander("📋 نسخ سريع (اضغط أيقونة النسخ أعلى اليمين)", expanded=False):
                    st.code(res.get("arabic_text", ""), language=None)

            matched_gl = res.get("matched_glossary", "None")
            if matched_gl and matched_gl != "None":
                st.info(f"📖 **المصطلحات المطبّقة من القاموس:** {matched_gl}")

            if res.get("audit_notes"):
                st.caption(f"📝 **ملاحظات المراجعة الداخلية:** {res['audit_notes']}")

            segs = res.get("segments", [])
            if len(segs) > 1:
                with st.expander(f"🔍 مقارنة الفقرات ({len(segs)} فقرة)", expanded=False):
                    for s in segs:
                        col_en, col_ar = st.columns(2)
                        with col_en:
                            st.markdown(f"**EN #{s.get('id', '')}**")
                            st.write(s.get("english", ""))
                        with col_ar:
                            st.markdown(f"**AR #{s.get('id', '')}**")
                            safe_seg = html_lib.escape(s.get("arabic", "")).replace("\n", "<br>")
                            st.markdown(
                                f"<div dir='rtl' style='text-align:right; line-height:1.85;'>{safe_seg}</div>",
                                unsafe_allow_html=True,
                            )
                            if s.get("audit_notes"):
                                st.caption(f"📝 {s['audit_notes']}")
                        st.markdown("---")


# ==========================================
# 2. LOGIN & SESSION STATE INIT
# ==========================================
def login_screen():
    if st.session_state.get("authenticated"):
        return True
    _, col2, _ = st.columns([1, 2, 1])
    with col2:
        st.title("🤝 12-Step AI Suite")
        st.caption("Volunteer Translation, Review & Recording Portal")
        with st.container(border=True):
            with st.form("login_form"):
                email = st.text_input("Enter your registered email address:").strip().lower()
                password = st.text_input(
                    "Admin Password (Leave blank if you are a volunteer):",
                    type="password",
                )

                if st.form_submit_button("Access Portal", type="primary", use_container_width=True):
                    admin_email = str(st.secrets.get("ADMIN_EMAIL", "")).strip().lower()
                    admin_password = str(st.secrets.get("ADMIN_PASSWORD", ""))

                    if admin_email and email == admin_email:
                        if password == admin_password:
                            st.session_state.update({
                                "authenticated": True,
                                "user_email": email,
                                "user_role": "admin",
                                "user_name": "System Admin",
                                "app_mode": "Coordinator Hub",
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
                                    "authenticated": True,
                                    "user_email": email,
                                    "user_role": user_data.get("role"),
                                    "user_name": user_data.get("name"),
                                    "app_mode": "Volunteer Dashboard",
                                })
                                st.rerun()
                        else:
                            st.error("Email not recognized in the system.")
    return False


if not login_screen():
    st.stop()

for k, default_val in [
    ("processed_data", None),
    ("source_file_id", None),
    ("session_row_index", None),
    ("active_task", None),
    ("admin_last_refresh", 0),
    ("staging_proposal", None),
    ("last_ai_error", ""),
    ("last_audio_error", ""),
    ("auto_dispatch_open", False),
    ("admin_ai_notice", None),
    ("admin_tr_result", None),
]:
    if k not in st.session_state:
        st.session_state[k] = default_val

# ==========================================
# 3. COORDINATOR HUB (ADMIN DASHBOARD)
# ==========================================
if st.session_state.get("app_mode") == "Coordinator Hub" and not st.session_state.get("source_file_id"):
    col1, col2 = st.columns([5, 1])
    col1.title("⚡ Arabic Essay Service Coordinator Hub")
    if col2.button("🚪 Logout", type="primary", use_container_width=True, key="admin_logout_btn"):
        st.session_state.clear()
        st.rerun()

    tab_pipe, tab_team, tab_sys, tab_ai, tab_admin_tr = st.tabs([
        "🚀 The Pipeline",
        "👥 Team Operations",
        "⚙️ System Tools",
        "🧪 AI Lab",
        "🌐 مترجم الإدارة",
    ])
    vols = fetch_volunteers()
    sessions_map = fetch_sessions_map()
    glossary_pairs_admin = fetch_glossary_pairs()
    glossary_count_admin = len(glossary_pairs_admin)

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

        # Recording column
        if cur_status == STATUS_REC_PENDING:
            return "mx-role-head mx-role-active-alert", "🔴 المسجل ◄ مطلوب تعيين"
        if cur_phase == "Recording":
            return "mx-role-head mx-role-active-rec", "🟣 المسجل ◄ الآن"
        if cur_status == STATUS_REC_COMPLETED:
            suffix = "(معفى)" if cur_rec == "SKIP_AUDIO" else "(تم)"
            return "mx-role-head mx-role-done", f"✅ المسجل {suffix}"
        suffix = "(معفى)" if cur_rec == "SKIP_AUDIO" else "(لاحقاً)"
        return "mx-role-head mx-role-upcoming", f"⚪ المسجل {suffix}"

    def format_vol_label(email_key):
        if not email_key or email_key.startswith("["):
            return email_key
        v_info = vols.get(email_key, {})
        return f"{v_info.get('name', email_key)} ({email_key})"

    def format_vol_name(email_key):
        if not email_key:
            return "غير معين"
        if email_key == "SKIP_AUDIO":
            return "🚫 معفى من التسجيل"
        v_info = vols.get(email_key, {})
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

        # --- AUTO-DISPATCH NEW EDITION ---
        with st.expander("➕ Expand to Auto-Dispatch New Edition", expanded=st.session_state.get("auto_dispatch_open", False)):
            t_active = [e for e, d in vols.items() if "translator" in d.get("role", "") and d.get("status", "").lower() == "active"]
            r_active = [e for e, d in vols.items() if "reviewer" in d.get("role", "") and d.get("status", "").lower() == "active"]

            try:
                year_folders = [f for f in list_drive_folders() if "Edition" in f["name"] or "202" in f["name"]]

                if year_folders:
                    c1, c2 = st.columns(2)
                    year_options = {f["name"]: f["id"] for f in year_folders}
                    sel_year = c1.selectbox("📁 1. Target Year:", list(year_options.keys()), key="dispatch_year")
                    year_id = year_options[sel_year]

                    month_folders = list_drive_folders(parent_id=year_id)

                    if month_folders:
                        month_options = {f["name"]: f["id"] for f in month_folders}
                        sel_month = c2.selectbox("📂 2. Target Month:", list(month_options.keys()), key="dispatch_month")
                        month_id = month_options[sel_month]

                        docs = list_drive_docs(parent_id=month_id)
                        existing_tasks = fetch_assignments()
                        existing_ids = {t.get("doc_id") for t in existing_tasks}
                        new_docs = [d for d in docs if d["id"] not in existing_ids]

                        if not docs:
                            st.warning("No Google Docs found in this folder.")
                        elif not new_docs:
                            st.success("✅ All documents in this folder are already assigned or processed.")
                        else:
                            st.divider()
                            st.write("### 🧹 1. Pre-Dispatch Audit & Clean-up")
                            st.caption("Selected files will be moved to the global 'Dump' folder.")

                            name_counts = Counter(d["name"] for d in new_docs)
                            trash_label_to_id = {}
                            for d in new_docs:
                                lbl = f"{d['name']} ({d['id'][:6]})" if name_counts[d["name"]] > 1 else d["name"]
                                trash_label_to_id[lbl] = d["id"]

                            docs_to_trash_labels = st.multiselect(
                                "Select irrelevant files to discard:",
                                list(trash_label_to_id.keys()),
                                key="dispatch_trash_select",
                            )
                            trash_ids = {trash_label_to_id[lbl] for lbl in docs_to_trash_labels}

                            if st.button("📦 Move Selected to Dump Folder", type="primary", key="dispatch_dump_btn"):
                                st.session_state["auto_dispatch_open"] = True
                                if trash_ids:
                                    with st.spinner("Routing files to the Dump folder..."):
                                        DUMP_FOLDER_ID = "11A02NlrTcDmqzluBSYgur44ERiosd6GE"
                                        for d_id in trash_ids:
                                            drive_service.files().update(
                                                fileId=d_id,
                                                addParents=DUMP_FOLDER_ID,
                                                removeParents=month_id,
                                                fields="id, parents",
                                            ).execute()
                                    clear_all_caches()
                                    st.success(f"Moved {len(trash_ids)} files to Dump!")
                                    time.sleep(1.0)
                                    st.rerun()
                                else:
                                    st.warning("Please select at least one document to discard.")

                            valid_docs = [d for d in new_docs if d["id"] not in trash_ids]

                            if valid_docs:
                                st.divider()
                                active_keys = get_api_key_list()
                                st.write("### ⚡ 2. الترجمة السريعة المسبقة (قبل التوزيع)")
                                st.caption(
                                    f"تقطيع ذكي آمن + مسرد مجهري ({glossary_count_admin} مصطلح) + مراجعة آلية مزدوجة (2-Pass) + توازي على {len(active_keys)} مفتاح."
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

                                if pending_docs:
                                    if st.button(
                                        f"🚀 ترجمة جميع المقالات المتبقية دفعة واحدة ({len(pending_docs)} مقالة)",
                                        type="primary",
                                        use_container_width=True,
                                        key="translate_all_pending_btn",
                                    ):
                                        st.session_state["auto_dispatch_open"] = True
                                        st.session_state["staging_proposal"] = None
                                        if not active_keys:
                                            st.session_state["admin_ai_notice"] = ("error", "❌ لا توجد مفاتيح GEMINI_API_KEYS في Streamlit Secrets.")
                                            st.rerun()

                                        t0 = time.time()
                                        models_list = get_filtered_live_models()
                                        status_box = st.empty()
                                        prog = st.progress(0)

                                        status_box.info(f"📖 جاري قراءة {len(pending_docs)} مقالة من Google Drive...")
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

                                        completed_ok = 0
                                        partial_articles = []
                                        last_err = ""
                                        used_models = set()

                                        if work_queue:
                                            status_box.info(
                                                f"🚀 جاري ترجمة {len(work_queue)} مقالة عبر {min(len(active_keys), len(work_queue))} مسار... "
                                                f"(النماذج الحية: {', '.join(models_list[:3])})"
                                            )
                                            key_pool = queue.Queue()
                                            for k in active_keys:
                                                key_pool.put(k)
                                            event_queue = queue.Queue()

                                            def _article_worker(job):
                                                my_key = key_pool.get()
                                                errs = []
                                                d_name_local = job["doc_name"]
                                                try:
                                                    if job["kind"] == "retry":
                                                        segs = retry_incomplete_segments(
                                                            job["segments"], "Translator Mode", glossary_pairs_admin,
                                                            models=models_list, api_key=my_key,
                                                            on_step_done=lambda c, t, m: event_queue.put((d_name_local, c, t, m)),
                                                            error_sink=errs,
                                                        )
                                                        m_used = models_list[0] if models_list else ""
                                                    else:
                                                        segs, m_used = run_translator_ai_pipeline(
                                                            job["paras"], glossary_pairs_admin,
                                                            models=models_list, pinned_api_key=my_key,
                                                            on_batch_done=lambda c, t, m: event_queue.put((d_name_local, c, t, m)),
                                                            error_sink=errs,
                                                        )
                                                    return job["doc_id"], d_name_local, segs, m_used, errs
                                                finally:
                                                    key_pool.put(my_key)

                                            max_w = min(len(active_keys), len(work_queue))
                                            done_jobs = 0
                                            with ThreadPoolExecutor(max_workers=max_w) as executor:
                                                pending_futs = {executor.submit(_article_worker, j): j for j in work_queue}
                                                while pending_futs:
                                                    while not event_queue.empty():
                                                        try:
                                                            b_doc, b_cur, b_tot, b_mod = event_queue.get_nowait()
                                                            status_box.info(
                                                                f"⚡ قيد الترجمة ({done_jobs}/{len(work_queue)} مكتملة | {int(time.time() - t0)}ث) — "
                                                                f"{b_doc}: مرحلة {b_cur}/{b_tot} ({b_mod or 'جارٍ...'})"
                                                            )
                                                        except queue.Empty:
                                                            break

                                                    finished_now = [f for f in pending_futs if f.done()]
                                                    for fut in finished_now:
                                                        job_meta = pending_futs.pop(fut)
                                                        done_jobs += 1
                                                        try:
                                                            d_id, d_name, segs, m_used, errs = fut.result()
                                                        except Exception as exc:
                                                            partial_articles.append(f"{job_meta['doc_name']} (خطأ تقني)")
                                                            last_err = str(exc)
                                                            prog.progress(done_jobs / len(work_queue))
                                                            continue

                                                        if m_used:
                                                            used_models.add(m_used)
                                                        if errs:
                                                            last_err = errs[-1]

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
                                                        status_box.info(
                                                            f"✅ أُنجزت {done_jobs} / {len(work_queue)} مقالة "
                                                            f"({int(time.time() - t0)}ث) — آخر مقالة محفوظة: {d_name}"
                                                        )

                                                    if pending_futs:
                                                        time.sleep(0.25)

                                        elapsed = int(time.time() - t0)
                                        summary_parts = []
                                        if completed_ok:
                                            summary_parts.append(f"تمت ترجمة {completed_ok} مقالة بالكامل")
                                        if imported_count:
                                            summary_parts.append(f"تم استيراد {imported_count} مقالة مترجمة مسبقاً في Drive")
                                        if partial_articles:
                                            summary_parts.append(f"ناقص: {', '.join(partial_articles)}")
                                        if skipped_locked:
                                            summary_parts.append(f"مقفلة: {', '.join(skipped_locked)}")

                                        model_note = f" | النموذج: {', '.join(sorted(used_models))}" if used_models else ""
                                        msg = f"⚡ {' — '.join(summary_parts) if summary_parts else 'لم تتم معالجة مقالات جديدة'} (الزمن: {elapsed} ثانية{model_note})."
                                        if last_err and partial_articles:
                                            msg += f" آخر خطأ: {last_err}"
                                            st.session_state["admin_ai_notice"] = ("warning", msg)
                                        elif partial_articles:
                                            st.session_state["admin_ai_notice"] = ("warning", msg)
                                        else:
                                            st.session_state["admin_ai_notice"] = ("success", msg)
                                        st.rerun()

                                for d_idx, d in enumerate(valid_docs):
                                    d_id = d["id"]
                                    d_name = d["name"]
                                    d_uid = f"{d_id}_{d_idx}"
                                    sess_info = sessions_map.get(d_id)
                                    is_trans_session = sess_info and sess_info.get("mode") in ["Translator Mode", ""]
                                    d_status = sess_info["draft_status"] if is_trans_session else "empty"

                                    with st.container(border=True):
                                        p_col1, p_col2 = st.columns([4, 1.5])
                                        if d_status == "ready":
                                            p_col1.markdown(
                                                f"✅ **[{d_name}](https://docs.google.com/document/d/{d_id}/edit)** &nbsp; "
                                                f"`مترجمة وجاهزة ({sess_info['total_count']} فقرة)`"
                                            )
                                            with p_col2.popover("👁️ معاينة", use_container_width=True):
                                                segs_preview = sess_info.get("segments", [])
                                                st.caption(f"أول 5 فقرات من أصل {len(segs_preview)}:")
                                                for seg in segs_preview[:5]:
                                                    st.markdown(f"**#{seg.get('id')}:** {seg.get('user_arabic', '')}")
                                                    st.divider()
                                        elif d_status == "partial":
                                            done_c, tot_c = sess_info["done_count"], sess_info["total_count"]
                                            p_col1.markdown(
                                                f"⚠️ **[{d_name}](https://docs.google.com/document/d/{d_id}/edit)** &nbsp; "
                                                f"`ترجمة ناقصة ({done_c}/{tot_c} فقرة)`"
                                            )
                                            if p_col2.button("🔄 إكمال الناقص", key=f"pre_retry_{d_uid}", type="primary", use_container_width=True):
                                                st.session_state["auto_dispatch_open"] = True
                                                st.session_state["staging_proposal"] = None
                                                row_idx, locked_by = ensure_session_row_for_admin(d_id)
                                                if locked_by:
                                                    st.session_state["admin_ai_notice"] = ("warning", f"⚠️ المقالة '{d_name}' مفتوحة حالياً لدى {locked_by}.")
                                                    st.rerun()
                                                prog = st.progress(0)
                                                live_msg = st.empty()
                                                errs = []
                                                updated_segs = retry_incomplete_segments(
                                                    sess_info["segments"], "Translator Mode", glossary_pairs_admin,
                                                    on_step_done=lambda cur, tot, m: (
                                                        prog.progress(cur / max(tot, 1)),
                                                        live_msg.info(f"🔄 إكمال الفقرة {cur}/{tot} ({m})..."),
                                                    ),
                                                    error_sink=errs,
                                                )
                                                st_tag, d_cnt, t_cnt = summarize_segments(updated_segs)
                                                if d_cnt > 0:
                                                    save_draft_to_sheet(d_id, "", row_idx, updated_segs, mode="Translator Mode", keep_unlocked=True)
                                                if st_tag == "ready":
                                                    st.session_state["admin_ai_notice"] = ("success", f"✅ اكتملت ترجمة '{d_name}' ({t_cnt} فقرة)!")
                                                else:
                                                    err_txt = errs[-1] if errs else ""
                                                    st.session_state["admin_ai_notice"] = ("warning", f"⚠️ بقي {t_cnt - d_cnt} فقرة ناقصة. {err_txt}")
                                                st.rerun()
                                        else:
                                            p_col1.markdown(f"⚪ **[{d_name}](https://docs.google.com/document/d/{d_id}/edit)** &nbsp; `غير مترجمة بعد`")
                                            if p_col2.button("⚡ ترجم المقالة", key=f"pre_trans_{d_uid}", use_container_width=True):
                                                st.session_state["auto_dispatch_open"] = True
                                                st.session_state["staging_proposal"] = None
                                                row_idx, locked_by = ensure_session_row_for_admin(d_id)
                                                if locked_by:
                                                    st.session_state["admin_ai_notice"] = ("warning", f"⚠️ المقالة '{d_name}' مفتوحة حالياً لدى {locked_by}.")
                                                    st.rerun()
                                                paras = extract_text_from_drive(d_id, store_parent=False)
                                                if not paras:
                                                    st.session_state["admin_ai_notice"] = ("error", f"❌ تعذّر قراءة '{d_name}' من Drive.")
                                                    st.rerun()
                                                prog = st.progress(0)
                                                live_msg = st.empty()
                                                t0 = time.time()
                                                errs = []
                                                results, m_used = run_translator_ai_pipeline(
                                                    paras, glossary_pairs_admin,
                                                    on_batch_done=lambda cur, tot, m: (
                                                        prog.progress(cur / max(tot, 1)),
                                                        live_msg.info(f"⚡ المرحلة {cur}/{tot} — النموذج: {m or 'جارٍ...'} ({int(time.time() - t0)}ث)"),
                                                    ),
                                                    error_sink=errs,
                                                )
                                                elapsed = int(time.time() - t0)
                                                st_tag, d_cnt, t_cnt = summarize_segments(results)
                                                if d_cnt > 0:
                                                    save_draft_to_sheet(d_id, "", row_idx, results, mode="Translator Mode", keep_unlocked=True)
                                                if m_used == "Imported from Drive":
                                                    st.session_state["admin_ai_notice"] = ("success", f"📄 تم استيراد ترجمة '{d_name}' الموجودة في Drive ({t_cnt} فقرة).")
                                                elif st_tag == "ready":
                                                    st.session_state["admin_ai_notice"] = ("success", f"✅ تمت ترجمة '{d_name}' ({t_cnt} فقرة) في {elapsed} ثانية ({m_used})!")
                                                else:
                                                    err_txt = errs[-1] if errs else ""
                                                    st.session_state["admin_ai_notice"] = ("warning", f"⚠️ اكتمل {d_cnt}/{t_cnt} فقرة من '{d_name}'. {err_txt}")
                                                st.rerun()

                                st.divider()
                                st.write(f"### 📊 3. Distribution Setup — الجاهز للتوزيع: {len(ready_to_dispatch_docs)} / {len(valid_docs)}")

                                if not ready_to_dispatch_docs:
                                    st.info("ℹ️ قم بترجمة مقالة واحدة على الأقل بالكامل (✅) أعلاه لتفعيل التوزيع.")
                                else:
                                    c3, c4 = st.columns(2)
                                    sub_date = c3.date_input(
                                        "📅 Final Submission Date:",
                                        value=datetime.today().date() + timedelta(days=20),
                                        key="dispatch_sub_date",
                                    )
                                    with c4:
                                        pool_t = st.multiselect("Translators:", t_active, format_func=format_vol_label, key="dispatch_pool_t")
                                        pool_r = st.multiselect("Reviewers (Mandatory):", r_active, format_func=format_vol_label, key="dispatch_pool_r")

                                    if st.button(
                                        f"🔄 Analyze & Preview Distribution ({len(ready_to_dispatch_docs)} Ready Articles)",
                                        type="primary",
                                        use_container_width=True,
                                        key="dispatch_preview_btn",
                                    ):
                                        st.session_state["auto_dispatch_open"] = True
                                        if not pool_r:
                                            st.error("❌ At least one Reviewer must be selected.")
                                        else:
                                            with st.spinner("Calculating word counts and workloads..."):
                                                doc_stats = []
                                                for d in ready_to_dispatch_docs:
                                                    try:
                                                        document = docs_service.documents().get(documentId=d["id"]).execute()
                                                        content = document.get("body", {}).get("content", [])
                                                        text_str = "".join(
                                                            run.get("textRun", {}).get("content", "")
                                                            for elem in content if "paragraph" in elem
                                                            for run in elem["paragraph"].get("elements", []) if "textRun" in run
                                                        )
                                                        doc_stats.append({"id": d["id"], "name": d["name"], "wc": len(text_str.split())})
                                                        del document
                                                        gc.collect()
                                                    except Exception:
                                                        doc_stats.append({"id": d["id"], "name": d["name"], "wc": 500})

                                                doc_stats.sort(key=lambda x: x["wc"], reverse=True)
                                                today = datetime.today().date()
                                                total_days = max(4, (sub_date - today).days)
                                                t_due = today + timedelta(days=max(1, int(total_days * 0.35)))
                                                r_due = t_due + timedelta(days=max(1, int(total_days * 0.35)))
                                                rec_due = r_due + timedelta(days=max(1, int(total_days * 0.20)))

                                                s_t_due = t_due.strftime("%b %d, %Y")
                                                s_r_due = r_due.strftime("%b %d, %Y")
                                                s_rec_due = rec_due.strftime("%b %d, %Y")
                                                s_final = sub_date.strftime("%b %d, %Y")

                                                loads_t = {e: 0 for e in pool_t}
                                                loads_r = {e: 0 for e in pool_r}
                                                proposed_tasks = []

                                                for ds in doc_stats:
                                                    a_t = min(loads_t, key=loads_t.get) if loads_t else ""
                                                    if a_t:
                                                        loads_t[a_t] += ds["wc"]
                                                    a_r = min(loads_r, key=loads_r.get)
                                                    loads_r[a_r] += ds["wc"]
                                                    proposed_tasks.append({
                                                        "doc_id": ds["id"], "doc_name": ds["name"], "wc": ds["wc"],
                                                        "translator": a_t, "reviewer": a_r, "recorder": "",
                                                        "status": STATUS_TRANS_ASSIGNED if a_t else STATUS_REV_ASSIGNED,
                                                        "s_final": s_final, "s_t_due": s_t_due, "s_r_due": s_r_due, "s_rec_due": s_rec_due,
                                                    })

                                                st.session_state["staging_proposal"] = {
                                                    "month_id": month_id,
                                                    "tasks": proposed_tasks,
                                                    "loads_t": loads_t,
                                                    "loads_r": loads_r,
                                                }
                                                st.rerun()

                        proposal = st.session_state.get("staging_proposal")
                        if proposal and proposal.get("month_id") == month_id:
                            st.divider()
                            st.subheader("📋 4. Workload Staging Area")

                            cols = st.columns(2)
                            with cols[0]:
                                st.markdown("**Translators**")
                                for e, wc in proposal["loads_t"].items():
                                    st.write(f"- {format_vol_label(e)}: {wc} words")
                            with cols[1]:
                                st.markdown("**Reviewers**")
                                for e, wc in proposal["loads_r"].items():
                                    st.write(f"- {format_vol_label(e)}: {wc} words")

                            for pt in proposal["tasks"]:
                                t_disp = format_vol_label(pt["translator"]) if pt["translator"] else "🤖 AI Bypass"
                                st.caption(f"📄 **{pt['doc_name']}** ({pt['wc']} words) ➔ T: {t_disp} | R: {format_vol_label(pt['reviewer'])}")

                            c_app, c_can = st.columns(2)
                            if c_app.button("✅ Approve & Dispatch", type="primary", use_container_width=True, key="dispatch_approve_btn"):
                                active_proposal = st.session_state.get("staging_proposal")
                                st.session_state["staging_proposal"] = None
                                st.session_state["auto_dispatch_open"] = False

                                if active_proposal:
                                    with st.spinner("Committing assignments and sending emails..."):
                                        emails_to_send = []
                                        for pt in active_proposal["tasks"]:
                                            assign_task_to_sheet(
                                                pt["doc_id"], pt["doc_name"], pt["translator"], pt["reviewer"],
                                                pt["recorder"], pt["status"], pt["s_final"],
                                                pt["s_t_due"], pt["s_r_due"], pt["s_rec_due"],
                                            )
                                            t_n = vols.get(pt["translator"], {}).get("name", "")
                                            r_n = vols.get(pt["reviewer"], {}).get("name", "")
                                            if pt["translator"]:
                                                emails_to_send.append(
                                                    format_role_notification_email(pt["translator"], pt["doc_name"], pt["doc_id"], "Translation", t_n, r_n, "", pt["s_t_due"])
                                                )
                                            elif pt["reviewer"]:
                                                emails_to_send.append(
                                                    format_role_notification_email(pt["reviewer"], pt["doc_name"], pt["doc_id"], "Review", t_n, r_n, "", pt["s_r_due"])
                                                )
                                        sent_cnt, mail_errs = send_bulk_system_emails(emails_to_send)
                                        clear_all_caches()
                                        clear_matrix_widget_keys()
                                        if mail_errs:
                                            st.session_state["admin_ai_notice"] = ("warning", f"✅ تم التوزيع ({sent_cnt} إيميل) مع تنبيه: {mail_errs[0]}")
                                        else:
                                            st.session_state["admin_ai_notice"] = ("success", f"✅ تم توزيع {len(active_proposal['tasks'])} مقالة وإرسال {sent_cnt} إيميل بنجاح!")
                                        st.rerun()

                            if c_can.button("❌ Cancel / Adjust", use_container_width=True, key="dispatch_cancel_btn"):
                                st.session_state["staging_proposal"] = None
                                st.session_state["auto_dispatch_open"] = True
                                st.rerun()
                    else:
                        st.warning("No month subfolders found inside the selected year.")
                else:
                    st.warning("No Year folders found.")
            except Exception as e:
                st.error(f"Google Drive Error: {e}")

        # --- DEPLOYMENT DESK ---
        live_tasks = fetch_assignments()
        active_tasks = [t for t in live_tasks if t.get("status") != STATUS_SUBMITTED]
        ready_tasks = [t for t in live_tasks if t.get("status") == STATUS_REC_COMPLETED]
        needs_action_tasks = [t for t in active_tasks if is_task_overdue(t) or t.get("status") == STATUS_REC_PENDING]

        if ready_tasks:
            total_files = sum(2 if rt.get("audio_link") else 1 for rt in ready_tasks)
            with st.expander(f"📤 مكتب التسليم النهائي — {len(ready_tasks)} مقالات جاهزة ({total_files} ملف)", expanded=True):
                sub_link = st.text_input("🔗 Edition Submission Folder Link (Google Drive):", placeholder="https://drive.google.com/drive/folders/...", key="deploy_sub_link")
                client_email = st.text_input("📧 CC Client Email (Optional):", key="deploy_client_email")

                if len(ready_tasks) > 1 and st.button(f"🚀 Deploy ALL {total_files} Files", type="primary", use_container_width=True, key="deploy_all_btn"):
                    sub_id = extract_id_from_url(sub_link)
                    if not sub_id:
                        st.error("Please paste a valid Google Drive Folder URL above.")
                    else:
                        with st.spinner(f"Deploying {total_files} files via GAS Proxy..."):
                            success_files_count, deployed_names = 0, []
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
                                    st.error(f"Failed '{rt.get('doc_name')}': {e}")
                            if success_files_count > 0:
                                doc_list = "\n".join([f"- {n}" for n in deployed_names])
                                msg_body = f"Successfully deployed {success_files_count} deliverables:\n\n{doc_list}"
                                msgs = [{"to": st.secrets.get("ADMIN_EMAIL", ""), "subject": f"✅ Batch Deployed: {success_files_count} Deliverables", "body": msg_body}]
                                if client_email.strip():
                                    msgs.append({"to": client_email.strip(), "subject": f"New 12-Step Literature Available: {success_files_count} Deliverables", "body": msg_body})
                                send_bulk_system_emails(msgs)
                                clear_matrix_widget_keys()
                                st.success(f"Deployed {success_files_count} files!")
                                time.sleep(1.5)
                                st.rerun()

                st.markdown("---")
                for rt_idx, rt in enumerate(ready_tasks):
                    rt_uid = f"{rt.get('doc_id')}_{rt.get('row_index', rt_idx)}_{rt_idx}"
                    with st.container(border=True):
                        cd1, cd2 = st.columns([4, 1])
                        cd1.markdown(f"📄 **{rt.get('doc_name')}**")
                        qa_links = f"[📝 Review Text](https://docs.google.com/document/d/{rt.get('doc_id')}/edit)"
                        if rt.get("audio_link"):
                            qa_links += f" &nbsp;|&nbsp; [🎧 Listen to Audio]({rt.get('audio_link')})"
                        cd1.caption(f"**QA Check:** {qa_links}")
                        if cd2.button("Push to Client", key=f"push_{rt_uid}"):
                            sub_id = extract_id_from_url(sub_link)
                            if not sub_id:
                                st.error("Please paste a valid Google Drive Folder URL above.")
                            else:
                                with st.spinner("Copying via GAS Proxy..."):
                                    try:
                                        proxy_deploy_to_gas(rt.get("doc_id"), rt.get("doc_name"), rt.get("audio_link"), sub_id)
                                        update_assignment_status(rt.get("doc_id"), STATUS_SUBMITTED)
                                        files_pushed = 2 if rt.get("audio_link") else 1
                                        msg_body = f"Final deliverables for '{rt.get('doc_name')}' ({files_pushed} files) deployed to client folder."
                                        msgs = [{"to": st.secrets.get("ADMIN_EMAIL", ""), "subject": f"✅ Deployed: {rt.get('doc_name')}", "body": msg_body}]
                                        if client_email.strip():
                                            msgs.append({"to": client_email.strip(), "subject": f"New 12-Step Literature Available: {rt.get('doc_name')}", "body": msg_body})
                                        send_bulk_system_emails(msgs)
                                        clear_matrix_widget_keys()
                                        st.success("Deployed!")
                                        time.sleep(1.2)
                                        st.rerun()
                                    except Exception as e:
                                        st.error(f"Transfer failed: {e}")

        # --- ACTIVE TASK MATRIX (RTL VISUAL CARD-GRID) ---
        ch1, ch2 = st.columns([4, 1])
        ch1.subheader("📊 مصفوفة متابعة وإسناد المقالات النشطة")
        curr_time = time.time()
        time_since_refresh = curr_time - st.session_state["admin_last_refresh"]
        if ch2.button("🔄 تحديث البيانات", type="primary", use_container_width=True, key="admin_refresh_btn"):
            if time_since_refresh < ADMIN_REFRESH_COOLDOWN_SECONDS:
                mins_left = int((ADMIN_REFRESH_COOLDOWN_SECONDS - time_since_refresh) // 60)
                secs_left = int((ADMIN_REFRESH_COOLDOWN_SECONDS - time_since_refresh) % 60)
                st.warning(f"Cooldown active. Wait {mins_left}m {secs_left}s.")
            else:
                st.session_state["admin_last_refresh"] = curr_time
                clear_all_caches()
                clear_matrix_widget_keys()
                st.rerun()

        if not active_tasks:
            st.info("لا توجد مقالات نشطة في خط العمل حالياً.")
        else:
            doc_id_counts = Counter(t.get("doc_id") for t in active_tasks if t.get("doc_id"))
            dup_rows = [
                f"{t.get('doc_name')} (Row {t.get('row_index')})"
                for t in active_tasks
                if doc_id_counts.get(t.get("doc_id"), 0) > 1
            ]
            if dup_rows:
                st.warning(
                    "⚠️ تم اكتشاف صفوف مكررة في تاب Assignments داخل Google Sheets "
                    "(تمت حماية البوابة من التوقف، ويُفضّل حذف الصف المكرر من الشيت): "
                    + " ، ".join(dup_rows)
                )

            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("إجمالي النشط", len(active_tasks))
            m2.metric("🚨 يحتاج تدخل", len(needs_action_tasks))
            m3.metric("🟠 ترجمة", sum(1 for t in active_tasks if get_phase_from_status(t.get("status")) == "Translation"))
            m4.metric("🔵 تدقيق", sum(1 for t in active_tasks if get_phase_from_status(t.get("status")) == "Review"))
            m5.metric("🟢 جاهز للتسليم", len(ready_tasks))

            c_trans_load = Counter(format_vol_name(t.get("translator")) for t in active_tasks if t.get("translator"))
            c_rev_load = Counter(format_vol_name(t.get("reviewer")) for t in active_tasks if t.get("reviewer"))
            c_rec_load = Counter(
                format_vol_name(t.get("recorder"))
                for t in active_tasks
                if t.get("recorder") and t.get("recorder") != "SKIP_AUDIO"
            )
            t_load_str = " • ".join(f"{html_lib.escape(k)} ({v})" for k, v in c_trans_load.most_common()) or "لا يوجد"
            r_load_str = " • ".join(f"{html_lib.escape(k)} ({v})" for k, v in c_rev_load.most_common()) or "لا يوجد"
            rec_load_str = " • ".join(f"{html_lib.escape(k)} ({v})" for k, v in c_rec_load.most_common()) or "لا يوجد"
            st.markdown(
                f"<div class='mx-workload-bar'>"
                f"<strong style='color:#FBBF24;'>🟠 المترجمون:</strong> {t_load_str}<br>"
                f"<strong style='color:#38BDF8;'>🔵 المدققون:</strong> {r_load_str}<br>"
                f"<strong style='color:#C4B5FD;'>🎙️ المسجلون:</strong> {rec_load_str}"
                f"</div>",
                unsafe_allow_html=True,
            )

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
                label_visibility="collapsed",
                key="pipeline_quick_filter",
            )
            srch = cf2.text_input(
                "🔍 بحث:",
                "",
                label_visibility="collapsed",
                placeholder="🔍 بحث باسم المقالة أو المتطوع...",
                key="pipeline_search_input",
            ).strip().lower()

            base_t_opts = [""] + [e for e, d in vols.items() if "translator" in d.get("role", "") and d.get("status", "").lower() == "active"]
            base_r_opts = [""] + [e for e, d in vols.items() if "reviewer" in d.get("role", "") and d.get("status", "").lower() == "active"]
            base_rec_opts = [""] + [e for e, d in vols.items() if "recorder" in d.get("role", "") and d.get("status", "").lower() == "active"] + ["SKIP_AUDIO"]

            filtered_tasks = []
            for t_idx, t in enumerate(active_tasks):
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
                    blob = f"{t.get('doc_name', '')} {format_vol_name(t.get('translator'))} {format_vol_name(t.get('reviewer'))} {format_vol_name(t.get('recorder'))} {t.get('translator')} {t.get('reviewer')} {t.get('recorder')}".lower()
                    if srch not in blob:
                        continue
                filtered_tasks.append((t_idx, t))

            if not filtered_tasks:
                st.info("لا توجد مقالات مطابقة لهذا الفلتر.")
            else:
                today_dt = datetime.today().date()
                now_ts = time.time()

                with st.form("pipeline_matrix_form", border=False):
                    top_save_col, top_mail_col = st.columns([2.2, 2.8])
                    save_top = top_save_col.form_submit_button("💾 حفظ التعديلات الآن", type="primary", use_container_width=True)
                    send_auto_emails = top_mail_col.checkbox(
                        "📧 إرسال إيميلات التعيين/الإلغاء تلقائياً لأصحاب المرحلة النشطة عند التغيير",
                        value=True,
                        key="matrix_send_emails",
                    )

                    form_entries = []
                    for disp_num, (t_idx, t) in enumerate(filtered_tasks, start=1):
                        d_id = t.get("doc_id")
                        row_num = t.get("row_index", t_idx)
                        uid = f"{d_id}_{row_num}_{t_idx}"
                        cur_status = t.get("status", "")
                        cur_phase = get_phase_from_status(cur_status)
                        cur_t = t.get("translator", "")
                        cur_r = t.get("reviewer", "")
                        cur_rec = t.get("recorder", "")
                        accent_color, bg_tint = get_phase_accent(cur_status)

                        orig_t_date = parse_sheet_date(t.get("t_due", ""))
                        orig_r_date = parse_sheet_date(t.get("r_due", ""))
                        orig_rec_date = parse_sheet_date(t.get("rec_due", ""))

                        active_due_dt = None
                        if cur_phase == "Translation":
                            active_due_dt = orig_t_date
                        elif cur_phase == "Review":
                            active_due_dt = orig_r_date
                        elif cur_phase == "Recording":
                            active_due_dt = orig_rec_date

                        sess_info = sessions_map.get(d_id)
                        is_live_locked = bool(
                            sess_info
                            and sess_info.get("locked_by")
                            and (now_ts - sess_info.get("ts", 0.0)) < LOCK_TIMEOUT_SECONDS
                        )

                        # Build unified header pills: (1) Stage Pill, (2) Live Lock, (3) Countdown, (4) AI Draft, (5) Duplicate
                        pills_html = build_stage_pill_html(cur_status)

                        if is_live_locked and cur_phase in ("Translation", "Review"):
                            locker_name = html_lib.escape(format_vol_name(sess_info.get("locked_by", "")))
                            pills_html += (
                                f"<span class='mx-pill' "
                                f"style='background:rgba(16,185,129,0.22);color:#A7F3D0;border:1px solid rgba(16,185,129,0.5);'>"
                                f"✍️ مفتوح الآن ({locker_name})</span>"
                            )

                        if cur_status != STATUS_REC_COMPLETED:
                            pills_html += build_countdown_pill_html(active_due_dt, today_dt)

                        if cur_phase == "Translation" and sess_info and sess_info.get("mode") in ["Translator Mode", ""] and sess_info["draft_status"] == "ready":
                            pills_html += "<span class='mx-pill' style='background:rgba(16,185,129,0.16);color:#6EE7B7;'>⚡ مسودة ترجمة جاهزة</span>"
                        elif cur_phase == "Review" and sess_info and sess_info.get("mode") == "Reviewer Mode":
                            if sess_info["draft_status"] == "ready":
                                pills_html += "<span class='mx-pill' style='background:rgba(56,189,248,0.18);color:#7DD3FC;'>⚡ مسودة تدقيق جاهزة</span>"
                            elif sess_info["draft_status"] == "partial":
                                pills_html += f"<span class='mx-pill' style='background:rgba(245,158,11,0.2);color:#FCD34D;'>⚠️ تدقيق ناقص ({sess_info['done_count']}/{sess_info['total_count']})</span>"

                        if doc_id_counts.get(d_id, 0) > 1:
                            pills_html += f"<span class='mx-pill' style='background:rgba(245,158,11,0.28);color:#FDE68A;'>⚠️ صف مكرر #{row_num}</span>"

                        with st.container(border=True):
                            h_stage, h_title, h_lbl = st.columns([2.6, 5.2, 1.0])
                            stage_options = ADMIN_STAGES if cur_status in ADMIN_STAGES else [cur_status] + ADMIN_STAGES
                            new_s = h_stage.selectbox(
                                "المرحلة الإدارية",
                                stage_options,
                                index=stage_options.index(cur_status),
                                format_func=lambda s, cs=cur_status: format_stage_dropdown(s, cs),
                                key=f"mx_s_{uid}",
                                label_visibility="collapsed",
                            )
                            safe_doc_name = html_lib.escape(t.get("doc_name", "Untitled"))
                            h_title.markdown(
                                f"<div class='mx-header-bar' style='background:{bg_tint};border-right:5px solid {accent_color};'>"
                                f"<a class='mx-title-link' href='https://docs.google.com/document/d/{d_id}/edit' target='_blank'>📄 {safe_doc_name}</a>"
                                f"<div class='mx-pills-wrap'>{pills_html}</div>"
                                f"</div>",
                                unsafe_allow_html=True,
                            )
                            h_lbl.markdown(
                                f"<div class='mx-article-num' style='background:{accent_color};'>المقالة {disp_num}</div>",
                                unsafe_allow_html=True,
                            )

                            c_rec, c_rev, c_tr, c_lbl_vol = st.columns([2.6, 2.6, 2.6, 1.0])

                            row_t_opts = base_t_opts if cur_t in base_t_opts else base_t_opts + [cur_t]
                            row_r_opts = base_r_opts if cur_r in base_r_opts else base_r_opts + [cur_r]
                            row_rec_opts = base_rec_opts if cur_rec in base_rec_opts else base_rec_opts + [cur_rec]

                            tr_cls, tr_lbl = get_role_header_meta("Translation", cur_status, cur_phase, cur_t, cur_rec)
                            rev_cls, rev_lbl = get_role_header_meta("Review", cur_status, cur_phase, cur_t, cur_rec)
                            rec_cls, rec_lbl = get_role_header_meta("Recording", cur_status, cur_phase, cur_t, cur_rec)

                            with c_rec:
                                st.markdown(f"<div class='{rec_cls}'>{rec_lbl}</div>", unsafe_allow_html=True)
                                new_rec = st.selectbox(
                                    "المسجل",
                                    row_rec_opts,
                                    index=row_rec_opts.index(cur_rec),
                                    format_func=lambda x: format_vol_name(x),
                                    key=f"mx_rec_{uid}",
                                    label_visibility="collapsed",
                                )
                            with c_rev:
                                st.markdown(f"<div class='{rev_cls}'>{rev_lbl}</div>", unsafe_allow_html=True)
                                new_r = st.selectbox(
                                    "المدقق",
                                    row_r_opts,
                                    index=row_r_opts.index(cur_r),
                                    format_func=lambda x: format_vol_name(x),
                                    key=f"mx_r_{uid}",
                                    label_visibility="collapsed",
                                )
                            with c_tr:
                                st.markdown(f"<div class='{tr_cls}'>{tr_lbl}</div>", unsafe_allow_html=True)
                                new_t = st.selectbox(
                                    "المترجم",
                                    row_t_opts,
                                    index=row_t_opts.index(cur_t),
                                    format_func=lambda x: format_vol_name(x) if x else "🤖 AI Bypass / غير معين",
                                    key=f"mx_t_{uid}",
                                    label_visibility="collapsed",
                                )
                            with c_lbl_vol:
                                st.markdown("<div style='height:36px;'></div><div class='mx-row-label'>الخدم</div>", unsafe_allow_html=True)

                            d_rec, d_rev, d_tr, d_lbl_date = st.columns([2.6, 2.6, 2.6, 1.0])
                            new_rec_date = d_rec.date_input(
                                "موعد التسجيل",
                                value=orig_rec_date,
                                key=f"mx_recdue_{uid}",
                                label_visibility="collapsed",
                            )
                            new_r_date = d_rev.date_input(
                                "موعد التدقيق",
                                value=orig_r_date,
                                key=f"mx_rdue_{uid}",
                                label_visibility="collapsed",
                            )
                            new_t_date = d_tr.date_input(
                                "موعد الترجمة",
                                value=orig_t_date,
                                key=f"mx_tdue_{uid}",
                                label_visibility="collapsed",
                            )
                            d_lbl_date.markdown("<div class='mx-row-label'>تاريخ التسليم</div>", unsafe_allow_html=True)

                            form_entries.append({
                                "task": t,
                                "new_s": new_s,
                                "new_t": new_t,
                                "new_r": new_r,
                                "new_rec": new_rec,
                                "orig_t_date": orig_t_date,
                                "orig_r_date": orig_r_date,
                                "orig_rec_date": orig_rec_date,
                                "new_t_date": new_t_date,
                                "new_r_date": new_r_date,
                                "new_rec_date": new_rec_date,
                            })

                    save_bottom = st.form_submit_button("💾 حفظ جميع التعديلات في المصفوفة", type="primary", use_container_width=True)

                    if save_top or save_bottom:
                        updated_rows = 0
                        save_errors = []
                        matrix_email_outbox = []

                        with st.spinner("جاري حفظ التعديلات المعدّلة فقط..."):
                            for entry in form_entries:
                                t_orig = entry["task"]
                                skip_audio = (entry["new_rec"] == "SKIP_AUDIO")
                                changed = (
                                    entry["new_s"] != t_orig.get("status", "")
                                    or entry["new_t"] != t_orig.get("translator", "")
                                    or entry["new_r"] != t_orig.get("reviewer", "")
                                    or entry["new_rec"] != t_orig.get("recorder", "")
                                    or entry["new_t_date"] != entry["orig_t_date"]
                                    or entry["new_r_date"] != entry["orig_r_date"]
                                    or (not skip_audio and entry["new_rec_date"] != entry["orig_rec_date"])
                                    or (skip_audio and bool(t_orig.get("rec_due", "")))
                                )
                                if not changed:
                                    continue

                                final_t_due = resolve_updated_due(entry["new_t_date"], entry["orig_t_date"], t_orig.get("t_due", ""))
                                final_r_due = resolve_updated_due(entry["new_r_date"], entry["orig_r_date"], t_orig.get("r_due", ""))
                                final_rec_due = "" if skip_audio else resolve_updated_due(entry["new_rec_date"], entry["orig_rec_date"], t_orig.get("rec_due", ""))

                                try:
                                    transition_task_and_notify(
                                        task=t_orig,
                                        new_t=entry["new_t"],
                                        new_r=entry["new_r"],
                                        new_rec=entry["new_rec"],
                                        new_s=entry["new_s"],
                                        new_t_due=final_t_due,
                                        new_r_due=final_r_due,
                                        new_rec_due=final_rec_due,
                                        skip_audio=skip_audio,
                                        vols=vols,
                                        send_emails=send_auto_emails,
                                        email_outbox=matrix_email_outbox,
                                    )
                                    updated_rows += 1
                                except Exception as row_err:
                                    save_errors.append(f"{t_orig.get('doc_name')}: {row_err}")

                            total_emails_sent, mail_errs = send_bulk_system_emails(matrix_email_outbox)
                            if updated_rows > 0:
                                clear_all_caches()
                                clear_matrix_widget_keys()

                        if save_errors:
                            st.session_state["admin_ai_notice"] = (
                                "warning",
                                f"⚠️ تم تحديث {updated_rows} مقالة مع خطأ في الحفظ: {save_errors[0]}",
                            )
                        elif updated_rows == 0:
                            st.session_state["admin_ai_notice"] = ("warning", "ℹ️ لم يتم رصد أي تعديل جديد للحفظ.")
                        elif mail_errs:
                            st.session_state["admin_ai_notice"] = (
                                "warning",
                                f"✅ تم تحديث {updated_rows} مقالة (أُرسل {total_emails_sent} إيميل) مع تنبيه: {mail_errs[0]}",
                            )
                        else:
                            mail_note = f" وإرسال {total_emails_sent} إيميل" if total_emails_sent else ""
                            st.session_state["admin_ai_notice"] = ("success", f"✅ تم تحديث {updated_rows} مقالة بنجاح{mail_note}!")
                        st.rerun()

                # --- SECONDARY QUICK ACTIONS (PRE-WARM REVIEW & UNLOCK) ---
                review_action_tasks = []
                for t_idx, t in filtered_tasks:
                    d_id = t.get("doc_id")
                    if get_phase_from_status(t.get("status", "")) == "Review":
                        s_info = sessions_map.get(d_id)
                        if not (s_info and s_info.get("mode") == "Reviewer Mode" and s_info.get("draft_status") == "ready"):
                            is_part = bool(s_info and s_info.get("mode") == "Reviewer Mode" and s_info.get("draft_status") == "partial")
                            review_action_tasks.append((t_idx, t, s_info, is_part))

                with st.expander("🛠️ إجراءات متقدمة (تجهيز التدقيق بالذكاء الاصطناعي / فك أقفال الجلسات)", expanded=bool(review_action_tasks)):
                    if review_action_tasks:
                        st.markdown("**⚡ مقالات في مرحلة التدقيق تحتاج تجهيزاً مسبقاً:**")
                        for t_idx, t, s_info, is_part in review_action_tasks:
                            d_id = t.get("doc_id")
                            uid = f"{d_id}_{t.get('row_index', t_idx)}_{t_idx}"
                            rc1, rc2 = st.columns([4, 1.4])
                            rc1.markdown(f"📄 **{t.get('doc_name')}** — المدقق: `{format_vol_name(t.get('reviewer'))}`")
                            lbl = "🔄 إكمال التدقيق" if is_part else "⚡ تجهيز التدقيق"
                            if rc2.button(lbl, key=f"prewarm_rev_{uid}", use_container_width=True):
                                row_idx, locked_by = ensure_session_row_for_admin(d_id)
                                if locked_by:
                                    st.session_state["admin_ai_notice"] = ("warning", f"⚠️ المقالة مفتوحة حالياً لدى {locked_by}.")
                                    st.rerun()
                                prog = st.progress(0)
                                live_msg = st.empty()
                                t0 = time.time()
                                errs = []
                                if is_part and s_info:
                                    rev_results = retry_incomplete_segments(
                                        s_info["segments"], "Reviewer Mode", glossary_pairs_admin,
                                        on_step_done=lambda cur, tot, m: (
                                            prog.progress(cur / max(tot, 1)),
                                            live_msg.info(f"🔄 إكمال تدقيق {cur}/{tot} ({m})..."),
                                        ),
                                        error_sink=errs,
                                    )
                                else:
                                    paras = extract_text_from_drive(d_id, store_parent=False)
                                    if not paras:
                                        st.session_state["admin_ai_notice"] = ("error", f"❌ تعذّر قراءة '{t.get('doc_name')}' من Drive.")
                                        st.rerun()
                                    existing_trans = s_info["segments"] if (s_info and s_info.get("mode") == "Translator Mode") else None
                                    rev_results = run_reviewer_ai_pipeline(
                                        paras, glossary_pairs_admin,
                                        existing_trans_segments=existing_trans,
                                        on_batch_done=lambda cur, tot, m: (
                                            prog.progress(cur / max(tot, 1)),
                                            live_msg.info(f"⚡ دفعة التدقيق {cur}/{tot} ({m or 'جارٍ...'})..."),
                                        ),
                                        error_sink=errs,
                                    )
                                still_locked, who_locked = is_session_actively_locked(d_id)
                                if still_locked:
                                    st.session_state["admin_ai_notice"] = ("warning", f"⚠️ فتح المتطوع ({who_locked}) المقالة أثناء التجهيز، تم التراجع حفاظاً على عمله.")
                                    st.rerun()
                                elapsed = int(time.time() - t0)
                                st_tag, d_cnt, t_cnt = summarize_segments(rev_results)
                                if d_cnt > 0:
                                    save_draft_to_sheet(d_id, "", row_idx, rev_results, mode="Reviewer Mode", keep_unlocked=True)
                                if st_tag == "ready":
                                    st.session_state["admin_ai_notice"] = ("success", f"✅ مسودة التدقيق جاهزة لـ '{t.get('doc_name')}' ({t_cnt} فقرة في {elapsed}ث)!")
                                else:
                                    err_txt = errs[-1] if errs else ""
                                    st.session_state["admin_ai_notice"] = ("warning", f"⚠️ اكتمل {d_cnt}/{t_cnt} فقرة من التدقيق. {err_txt}")
                                st.rerun()
                        st.divider()

                    st.markdown("**🔓 فك قفل جلسة مقالة معينة (مع الحفاظ على المسودة):**")
                    u1, u2 = st.columns([4, 1.4])
                    unlock_options = {f"{t.get('doc_name')} (Row {t.get('row_index')})": t.get("doc_id") for _, t in filtered_tasks}
                    sel_unlock_lbl = u1.selectbox("اختر المقالة لفك قفلها:", list(unlock_options.keys()), key="quick_unlock_sel", label_visibility="collapsed")
                    if u2.button("🔓 فك القفل الآن", key="quick_unlock_btn", use_container_width=True):
                        admin_force_unlock(unlock_options[sel_unlock_lbl])
                        st.session_state["admin_ai_notice"] = ("success", f"🔓 تم فك قفل الجلسة لـ '{sel_unlock_lbl}' مع الحفاظ على المسودة.")
                        st.rerun()

    # ---------------------------------------------------------
    # TAB 2: TEAM OPERATIONS (UPGRADED TARGETED BROADCAST)
    # ---------------------------------------------------------
    with tab_team:
        st.subheader("Manage Volunteer Access")
        try:
            res = sheets_service.spreadsheets().values().get(
                spreadsheetId=GLOSSARY_SPREADSHEET_ID,
                range=VOLUNTEERS_RANGE,
            ).execute()
            vol_data = res.get("values", [])
            vol_headers = ["Email", "Name", "Role", "Status"]
            raw_vol_rows = vol_data[1:] if len(vol_data) > 1 else []
            cleaned_vol_rows = [(list(r) + [""] * 4)[:4] for r in raw_vol_rows]
            df_vol = pd.DataFrame(cleaned_vol_rows, columns=vol_headers)

            edited_vol = st.data_editor(
                df_vol,
                num_rows="dynamic",
                use_container_width=True,
                key="volunteers_data_editor",
                column_config={
                    "Role": st.column_config.SelectboxColumn("Role", options=[
                        "translator", "reviewer", "recorder",
                        "translator, reviewer", "reviewer, recorder",
                        "translator, recorder", "translator, reviewer, recorder",
                    ], required=True),
                    "Status": st.column_config.SelectboxColumn("Status", options=["Active", "Suspended"], required=True),
                },
            )
            if st.button("💾 Save Volunteers", type="primary", key="save_volunteers_btn"):
                overwrite_sheet_data(VOLUNTEERS_RANGE, [edited_vol.columns.tolist()] + edited_vol.fillna("").values.tolist())
                clear_all_caches()
                st.success("Volunteers database updated!")
        except Exception as e:
            st.error(f"Error fetching volunteers: {e}")

        st.divider()
        st.subheader("📣 Team Broadcast System (المراسلة المخصّصة)")
        active_vols_map = {e: d for e, d in vols.items() if d.get("status", "").lower() == "active"}
        all_active_emails = sorted(active_vols_map.keys(), key=lambda e: active_vols_map[e].get("name", e).lower())

        with st.container(border=True):
            audience_mode = st.radio(
                "1. اختر فئة المستلمين:",
                [
                    "👥 جميع الأعضاء النشطين",
                    "🎯 حسب الدور (مترجمون / مدققون / مسجلون)",
                    "📌 أصحاب المهام النشطة حالياً فقط",
                    "👤 اختيار أشخاص محددين يدوياً",
                ],
                horizontal=True,
                key="broadcast_audience_mode",
            )

            default_recipients = []
            mode_sig = audience_mode

            if audience_mode.startswith("👥"):
                default_recipients = list(all_active_emails)
                mode_sig = "all_active"
            elif audience_mode.startswith("🎯"):
                role_choices = st.multiselect(
                    "اختر الأدوار المطلوب مراسلتها:",
                    ["🟠 المترجمون", "🔵 المدققون", "🎙️ المسجلون الصوتيون"],
                    default=["🟠 المترجمون"],
                    key="broadcast_role_filter",
                )
                role_keywords = []
                if "🟠 المترجمون" in role_choices:
                    role_keywords.append("translator")
                if "🔵 المدققون" in role_choices:
                    role_keywords.append("reviewer")
                if "🎙️ المسجلون الصوتيون" in role_choices:
                    role_keywords.append("recorder")
                default_recipients = [
                    e for e in all_active_emails
                    if any(rk in active_vols_map[e].get("role", "") for rk in role_keywords)
                ]
                mode_sig = f"roles_{'_'.join(sorted(role_keywords))}"
            elif audience_mode.startswith("📌"):
                active_pipe = [t for t in fetch_assignments() if t.get("status") not in [STATUS_SUBMITTED, STATUS_REC_COMPLETED]]
                busy_emails = set()
                for t in active_pipe:
                    ph = get_phase_from_status(t.get("status", ""))
                    if ph == "Translation" and t.get("translator"):
                        busy_emails.add(t.get("translator"))
                    elif ph == "Review" and t.get("reviewer"):
                        busy_emails.add(t.get("reviewer"))
                    elif ph == "Recording" and t.get("recorder") and t.get("recorder") != "SKIP_AUDIO":
                        busy_emails.add(t.get("recorder"))
                default_recipients = [e for e in all_active_emails if e in busy_emails]
                mode_sig = f"busy_{len(default_recipients)}"
            else:
                default_recipients = []
                mode_sig = "manual"

            selected_recipients = st.multiselect(
                "2. قائمة المستلمين النهائية (يمكنك إضافة أو استبعاد أي شخص بالاسم):",
                options=all_active_emails,
                default=default_recipients,
                format_func=format_vol_label,
                key=f"broadcast_recipients_{mode_sig}",
            )

            if selected_recipients:
                names_preview = " ، ".join(format_vol_name(e) for e in selected_recipients)
                st.info(f"📬 سيتم الإرسال (BCC) إلى **{len(selected_recipients)}** عضو: {names_preview}")
            else:
                st.warning("⚠️ لم يتم اختيار أي مستلم بعد.")

            broadcast_subject = st.text_input("Subject", key="broadcast_subj")
            broadcast_message = st.text_area("Message Body", height=150, key="broadcast_body")

            if st.button("🚀 Send Broadcast", type="primary", key="send_broadcast_btn"):
                if not selected_recipients:
                    st.error("❌ يرجى اختيار مستلم واحد على الأقل.")
                elif not broadcast_subject.strip() or not broadcast_message.strip():
                    st.error("❌ يرجى إدخال عنوان الرسالة ونصّها.")
                else:
                    with st.spinner(f"Dispatching email to {len(selected_recipients)} volunteers..."):
                        sent_cnt, err_msg = send_bcc_broadcast(
                            selected_recipients,
                            broadcast_subject.strip(),
                            broadcast_message.strip(),
                        )
                        if sent_cnt > 0:
                            st.success(f"✅ تم إرسال الرسالة بنجاح إلى {sent_cnt} عضو!")
                        else:
                            st.error(f"❌ تعذّر إرسال الرسالة: {err_msg}")

        st.divider()
        with st.expander("🚨 Automated Overdue Nudges"):
            st.write("Scan the active pipeline and email anyone who has missed their phase deadline.")
            if st.button("🔔 Send Overdue Reminders", type="primary", key="send_overdue_btn"):
                with st.spinner("Scanning deadlines..."):
                    fetch_assignments.clear()
                    active = [t for t in fetch_assignments() if t.get("status") not in [STATUS_SUBMITTED, STATUS_REC_COMPLETED]]
                    overdue_outbox = []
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
                                overdue_outbox.append({
                                    "to": target_email,
                                    "subject": f"Urgent: '{t.get('doc_name')}' is Overdue",
                                    "body": (
                                        f"Hello,\n\nOur records indicate that the {phase} phase for '{t.get('doc_name')}' "
                                        f"was due on {due_str}.\n\nPlease log in to the portal to complete this task as soon as possible."
                                    ),
                                })
                    sent_cnt, mail_errs = send_bulk_system_emails(overdue_outbox)
                    if mail_errs:
                        st.warning(f"Sent {sent_cnt} overdue reminders. Warning: {mail_errs[0]}")
                    else:
                        st.success(f"Sent {sent_cnt} overdue reminders!")

    # ---------------------------------------------------------
    # TAB 3: SYSTEM TOOLS (CLEAN, FOCUSED ON OPERATIONS)
    # ---------------------------------------------------------
    with tab_sys:
        st.subheader("🤖 Automated Edition Prep-Bot")
        with st.container(border=True):
            c_link, c_year, c_month = st.columns([3, 1, 1])
            raw_link = c_link.text_input("🔗 Raw Folder Link (Google Drive):", key="prep_raw_link")
            years = [str(y) for y in range(datetime.now().year - 1, datetime.now().year + 3)]
            sel_year = c_year.selectbox("Year:", years, index=1, key="prep_year_sel")
            months = [
                "1 - January", "2 - February", "3 - March", "4 - April", "5 - May", "6 - June",
                "7 - July", "8 - August", "9 - September", "10 - October", "11 - November", "12 - December",
            ]
            sel_month = c_month.selectbox("Month:", months, key="prep_month_sel")

            if st.button("🚀 Trigger Preparation Bot", type="primary", use_container_width=True, key="prep_trigger_btn"):
                gas_webhook_url = st.secrets.get("GAS_WEBAPP_URL", "")
                gas_token = st.secrets.get("GAS_ACCESS_TOKEN", "")
                if not raw_link:
                    st.error("❌ Please enter folder link.")
                elif not gas_webhook_url or not gas_token:
                    st.error("❌ Missing GAS Webhook URL or Access Token in Secrets.")
                else:
                    with st.spinner("Sending command to Prep-Bot..."):
                        try:
                            payload = {
                                "url": raw_link,
                                "year": sel_year,
                                "monthNum": int(sel_month.split(" - ")[0]),
                                "chatId": st.secrets.get("TELEGRAM_ADMIN_CHAT_ID", ""),
                                "token": gas_token,
                            }
                            response = requests.post(gas_webhook_url, json=payload, timeout=15)
                            try:
                                res_json = response.json()
                            except ValueError:
                                res_json = {}
                            if response.status_code == 200 and res_json.get("status") == "success":
                                st.success(f"✅ {res_json.get('message', 'Prep-Bot triggered!')}")
                            else:
                                st.error(f"⚠️ Error (HTTP {response.status_code}): {res_json.get('message', 'Unknown API Error')}")
                        except Exception as e:
                            st.error(f"Connection Error: {e}")

        st.divider()
        st.subheader("Live Terminology Editor")
        try:
            res = sheets_service.spreadsheets().values().get(
                spreadsheetId=GLOSSARY_SPREADSHEET_ID,
                range=GLOSSARY_RANGE,
            ).execute()
            glos_data = res.get("values", [])
            headers = ["ID", "Category", "English", "Arabic"]
            has_header = bool(glos_data and len(glos_data[0]) >= 3 and not str(glos_data[0][0]).strip().isdigit())
            rows_to_display = glos_data[1:] if has_header else glos_data
            cleaned_rows = [(list(row) + [""] * 4)[:4] for row in rows_to_display] or [["1", "General", "", ""]]

            df_glos = pd.DataFrame(cleaned_rows, columns=headers)
            edited_glos = st.data_editor(
                df_glos,
                num_rows="dynamic",
                use_container_width=True,
                key="glossary_data_editor",
            )
            if st.button("💾 Sync Glossary to AI", type="primary", key="sync_glossary_btn"):
                overwrite_sheet_data(GLOSSARY_RANGE, [edited_glos.columns.tolist()] + edited_glos.fillna("").values.tolist())
                clear_all_caches()
                st.success("Glossary synced successfully!")
        except Exception as e:
            st.error(f"Error fetching glossary: {e}")

        st.divider()
        st.subheader("🧹 Emergency Session Reset")
        if st.button("⚠️ Force Clear All Active Sessions", type="primary", key="clear_sessions_btn"):
            try:
                clear_all_sessions()
                st.session_state.clear()
                st.success("All locks and sessions have been purged!")
                time.sleep(1)
                st.rerun()
            except Exception as e:
                st.error(f"Failed to reset sessions: {e}")

    # ---------------------------------------------------------
    # TAB 4: DEDICATED AI DIAGNOSTICS LAB
    # ---------------------------------------------------------
    with tab_ai:
        st.subheader("🧪 مختبر فحص الذكاء الاصطناعي والنماذج الحية")
        st.caption("بيئة اختبار معزولة تماماً لفحص المفاتيح والنماذج والمسرد المجهري دون لمس Google Drive أو Google Sheets.")
        with st.container(border=True):
            c_diag1, c_diag2 = st.columns([1.2, 2])
            if c_diag1.button("🔍 فحص المفاتيح والنماذج الحية", use_container_width=True, key="ai_lab_check_models"):
                keys = get_api_key_list()
                models = get_filtered_live_models(force_refresh=True)
                admin_models = get_admin_best_models(force_refresh=True)
                st.info(
                    f"🔑 عدد المفاتيح المفعّلة: **{len(keys)}**\n\n"
                    f"⚡ **نماذج خط العمل (المتطوعون):**\n`{', '.join(models)}`\n\n"
                    f"👑 **نماذج مترجم الإدارة (Pro أولاً):**\n`{', '.join(admin_models)}`"
                )

            sample_en = c_diag2.text_area(
                "نص إنجليزي تجريبي للاختبار السريع:",
                value="Recovery begins when we surrender our self-will and ask our Higher Power for help.",
                height=100,
                key="ai_lab_sample_input",
            )
            if st.button("⚡ اختبار ترجمة فوري (بدون لمس Drive)", type="primary", key="ai_lab_run_sample"):
                with st.spinner("جاري اختبار محرك الترجمة..."):
                    res = test_ai_engine_sample(sample_en, glossary_pairs_admin)
                    if res.get("ok"):
                        st.success(f"✅ نجح في **{res['elapsed']} ثانية** عبر النموذج `{res['model']}`")
                        st.markdown(f"**الترجمة:** {res['arabic']}")
                        st.caption(f"💡 المسرد المطابق: {res['glossary_notes']}")
                    else:
                        st.error(f"❌ فشل الاختبار: {res.get('error')}")

    # ---------------------------------------------------------
    # TAB 5: ADMIN-ONLY BEST-QUALITY TRANSLATOR
    # ---------------------------------------------------------
    with tab_admin_tr:
        render_admin_best_translator_tab(
            glossary_pairs_admin,
            is_admin=(st.session_state.get("user_role") == "admin"),
        )

    st.stop()

# ==========================================
# 4. VOLUNTEER INBOX & TASK DELEGATION
# ==========================================
if not st.session_state.get("source_file_id") and st.session_state.get("app_mode") != "Coordinator Hub":
    col_t, col_l = st.columns([5, 1])
    col_t.title("⚙ Arabic Essay Service Portal")
    if col_l.button("🚪 Logout", use_container_width=True, key="vol_logout_btn"):
        st.session_state.clear()
        st.rerun()

    st.subheader(f"👋 Welcome, {st.session_state.get('user_name')}")
    st.markdown("---")
    st.markdown("### 📬 Your Task Queue")

    assignments = fetch_assignments()
    usr_email = st.session_state.get("user_email")
    my_tasks = []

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
        today_dt = datetime.today().date()

        def _urgency_sort_key(t):
            due_dt = parse_sheet_date(get_role_due_str(t, t.get("task_mode")))
            if due_dt is None:
                return (1, 0)
            return (0, (due_dt - today_dt).days)

        my_tasks.sort(key=_urgency_sort_key)

        overdue_count = 0
        due_today_count = 0
        for t in my_tasks:
            d_dt = parse_sheet_date(get_role_due_str(t, t.get("task_mode")))
            if d_dt is not None:
                diff_days = (d_dt - today_dt).days
                if diff_days < 0:
                    overdue_count += 1
                elif diff_days == 0:
                    due_today_count += 1

        if overdue_count > 0 or due_today_count > 0:
            en_overdue = f"{overdue_count} overdue {'task' if overdue_count == 1 else 'tasks'}"
            en_today = f"{due_today_count} {'task' if due_today_count == 1 else 'tasks'} due today"
            if overdue_count > 0 and due_today_count > 0:
                st.error(
                    f"🚨 **Urgent Deadlines:** You have **{en_overdue}** and **{en_today}** — sorted to the top of your queue.\n\n"
                    f"🚨 **مواعيد عاجلة:** لديك **{_format_ar_task_count(overdue_count, 'overdue')}** "
                    f"و**{_format_ar_task_count(due_today_count, 'today')}** — تم ترتيبها في أعلى القائمة."
                )
            elif overdue_count > 0:
                st.error(
                    f"🚨 **Urgent Deadlines:** You have **{en_overdue}** — sorted to the top of your queue.\n\n"
                    f"🚨 **مواعيد عاجلة:** لديك **{_format_ar_task_count(overdue_count, 'overdue')}** — تم ترتيبها في أعلى القائمة."
                )
            else:
                st.warning(
                    f"⚠️ **Due Today:** You have **{en_today}** — sorted to the top of your queue.\n\n"
                    f"⚠️ **التسليم اليوم:** لديك **{_format_ar_task_count(due_today_count, 'today')}** — تم ترتيبها في أعلى القائمة."
                )

        vols = fetch_volunteers()
        for task_idx, task in enumerate(my_tasks):
            with st.container(border=True):
                c1, c2 = st.columns([4, 1.2])
                cur_s = task.get("status", "")
                task_mode = task.get("task_mode")
                task_uid = f"{task.get('doc_id')}_{task.get('row_index', task_idx)}_{task_mode}_{task_idx}"

                t_name = vols.get(task.get("translator", ""), {}).get("name", "AI Bypass")
                r_name = vols.get(task.get("reviewer", ""), {}).get("name", "Pending")
                rec_name = vols.get(task.get("recorder", ""), {}).get("name", "Pending Match")

                due_str = get_role_due_str(task, task_mode)
                due_dt = parse_sheet_date(due_str)
                countdown_pill = build_countdown_pill_html(due_dt, today_dt, bilingual=True)

                if task_mode == "Translator Mode":
                    roster_ui = f"👥 **Your Editor:** {r_name} &nbsp;|&nbsp; **Audio:** {rec_name}"
                elif task_mode == "Reviewer Mode":
                    roster_ui = f"👥 **Translated by:** {t_name} &nbsp;|&nbsp; **Audio:** {rec_name}"
                else:
                    roster_ui = f"👥 **Translator:** {t_name} &nbsp;|&nbsp; **Editor:** {r_name}"

                badge = "🟠" if "Assigned" in cur_s else ("🟡" if "Started" in cur_s else "⏳")
                safe_stage = html_lib.escape(f"{badge} {cur_s}")
                safe_due = html_lib.escape(due_str if due_str else "N/A")
                with c1:
                    st.markdown(f"### 📄 **[{task.get('doc_name')}](https://docs.google.com/document/d/{task.get('doc_id')}/edit)**")
                    st.markdown(
                        f"<div class='vol-meta-bar'>"
                        f"<span class='vol-meta-text'>Current Stage: <code class='vol-code'>{safe_stage}</code></span>"
                        f"<span class='vol-meta-sep'>|</span>"
                        f"<span class='vol-meta-text'><strong>Phase Deadline:</strong> <code class='vol-code'>{safe_due}</code></span>"
                        f"{countdown_pill}"
                        f"</div>",
                        unsafe_allow_html=True,
                    )
                    st.info(roster_ui)
                with c2:
                    st.write("")
                    btn_text = "🔄 Continue Working" if "Started" in cur_s else "🚀 Start Work"
                    if st.button(btn_text, key=f"start_{task_uid}", type="primary", use_container_width=True):
                        if cur_s == STATUS_TRANS_ASSIGNED:
                            update_assignment_status(task.get("doc_id"), STATUS_TRANS_STARTED)
                        elif cur_s in [STATUS_TRANS_COMPLETED, STATUS_REV_ASSIGNED]:
                            update_assignment_status(task.get("doc_id"), STATUS_REV_STARTED)
                        elif cur_s in [STATUS_REC_PENDING, STATUS_REC_ASSIGNED]:
                            update_assignment_status(task.get("doc_id"), STATUS_REC_STARTED)

                        st.session_state["app_mode"] = task_mode
                        st.session_state["active_task"] = task
                        st.session_state["source_file_id"] = task.get("doc_id")
                        st.session_state["session_row_index"] = None
                        st.session_state["processed_data"] = None
                        st.session_state["review_unlocked"] = False
                        st.rerun()
    st.stop()

# ==========================================
# 5. ACTIVE WORKSPACE
# ==========================================
app_mode = st.session_state.get("app_mode")
task = st.session_state.get("active_task")
if not task:
    st.session_state["source_file_id"] = None
    st.rerun()

file_id = task.get("doc_id")

# --- RECORDER WORKSPACE ---
if app_mode == "Recorder Mode":
    c1, c2 = st.columns([5, 1])
    with c1:
        st.markdown(f"## 🎙️ Recording Studio: `{task.get('doc_name')}`")
        render_workspace_deadline_bar(task, app_mode)
    if c2.button("⬅️ Back to Inbox", use_container_width=True, key="rec_back_btn"):
        st.session_state.update({
            "active_task": None, "source_file_id": None,
            "session_row_index": None, "app_mode": "Volunteer Dashboard",
        })
        st.rerun()
    st.markdown(f"[🔗 Open Original Document](https://docs.google.com/document/d/{file_id}/edit)")

    paras = extract_text_from_drive(file_id)
    ar_paras = [p.get("text", "") for p in (paras or []) if re.search(r"[\u0600-\u06FF]", p.get("text", ""))]
    if not ar_paras:
        st.error("⚠️ تنبيه: هذا الملف في Google Drive لا يحتوي على نص عربي بعد! يرجى إبلاغ المدير.")
        st.stop()

    reset_key = f"rec_reset_{file_id}"
    rec_gen = st.session_state.get(reset_key, 0)

    st.markdown("<div class='sticky-recorder'>", unsafe_allow_html=True)
    c_rec, c_up = st.columns(2)
    recorded_audio = c_rec.audio_input("🎙️ Record from mic:", key=f"mic_{file_id}_{rec_gen}")
    uploaded_audio = c_up.file_uploader("📂 Upload audio (MP3/WAV/M4A):", type=["mp3", "wav", "m4a"], key=f"up_{file_id}_{rec_gen}")
    final_audio = recorded_audio or uploaded_audio

    if final_audio:
        st.audio(final_audio)
        btn1, btn2 = st.columns([3, 1])
        with btn1:
            if st.button("🚀 Upload & Complete Task", type="primary", use_container_width=True, key="rec_upload_btn"):
                with st.spinner("Converting to MP3 & Uploading to Drive..."):
                    file_link = upload_audio_to_drive(
                        final_audio,
                        task.get("doc_name"),
                        st.session_state.get("active_task_parent_folder", ""),
                    )
                    if file_link:
                        update_assignment_audio_link(file_id, file_link)
                        update_assignment_status(file_id, STATUS_REC_COMPLETED)
                        send_system_email(
                            st.secrets.get("ADMIN_EMAIL", ""),
                            f"🎙️ Audio Ready: {task.get('doc_name')}",
                            f"Hello,\n\n{st.session_state.get('user_name')} has uploaded the MP3 audio for '{task.get('doc_name')}'. Ready for deployment.",
                        )
                        st.session_state.update({
                            "active_task": None, "source_file_id": None,
                            "session_row_index": None, "app_mode": "Volunteer Dashboard",
                        })
                        st.rerun()
                    else:
                        err_detail = st.session_state.get("last_audio_error", "")
                        st.error(f"❌ فشل تحويل أو رفع الملف الصوتي إلى Google Drive. {err_detail}")
        with btn2:
            with st.popover("🗑️ حذف التسجيل", use_container_width=True):
                st.warning("هل أنت متأكد من حذف هذا التسجيل؟")
                if st.button("نعم، احذف", type="primary", use_container_width=True, key="rec_confirm_del_btn"):
                    st.session_state[reset_key] = rec_gen + 1
                    st.rerun()

    st.markdown("</div>", unsafe_allow_html=True)
    st.divider()
    st.markdown(f"<div class='reading-mode'>{'<br><br>'.join(ar_paras)}</div>", unsafe_allow_html=True)
    st.stop()

# --- TRANSLATOR / REVIEWER WORKSPACE ---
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
    data = st.session_state.get("processed_data")
    row_idx = st.session_state.get("session_row_index")
    if row_idx and data and any(re.search(r"[\u0600-\u06FF]", str(item.get("user_arabic", ""))) for item in data):
        return save_draft_to_sheet(
            file_id,
            st.session_state.get("user_email"),
            row_idx,
            data,
            mode=app_mode,
        )
    return True


glossary_pairs = fetch_glossary_pairs()
c1, c2 = st.columns([3.5, 2.5])
with c1:
    st.markdown(f"## 📝 Workspace: `{task.get('doc_name', 'Document')}`")
    render_workspace_deadline_bar(task, app_mode)
with c2:
    b_col, s_col, g_col = st.columns([1, 1.1, 1.3])
    if b_col.button("⬅️ Back", use_container_width=True, key="ws_back_btn"):
        if st.session_state.get("processed_data") is not None and st.session_state.get("session_row_index"):
            flush_and_save_draft()
            release_lock_keep_draft(file_id, st.session_state.get("session_row_index"))
        st.session_state.update({
            "active_task": None, "source_file_id": None, "processed_data": None,
            "session_row_index": None, "review_unlocked": False, "app_mode": "Volunteer Dashboard",
        })
        st.rerun()
    if s_col.button("💾 Save Draft", use_container_width=True, key="ws_save_draft_btn"):
        if flush_and_save_draft():
            st.toast("Draft saved successfully!", icon="💾")
    if glossary_pairs:
        g_col.success(f"📖 {len(glossary_pairs)} terms")
    else:
        g_col.warning("⚠️ No Glossary")

if st.session_state.get("processed_data") is None:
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
        live_status = st.empty()
        live_status.info("⏳ جاري معالجة المقالة عبر الذكاء الاصطناعي... يرجى الانتظار.")
        errs = []

        if app_mode == "Translator Mode":
            processed_results, _ = run_translator_ai_pipeline(
                paras, glossary_pairs,
                on_batch_done=lambda cur, tot, m: (
                    progress_bar.progress(cur / max(tot, 1)),
                    live_status.info(f"⚡ المرحلة {cur}/{tot} ({m or 'جارٍ...'})..."),
                ),
                error_sink=errs,
            )
        else:
            processed_results = run_reviewer_ai_pipeline(
                paras, glossary_pairs,
                existing_trans_segments=lock.get("pretranslated_segments"),
                on_batch_done=lambda cur, tot, m: (
                    progress_bar.progress(cur / max(tot, 1)),
                    live_status.info(f"⚡ دفعة التدقيق {cur}/{tot} ({m or 'جارٍ...'})..."),
                ),
                error_sink=errs,
            )

        if errs:
            st.session_state["last_ai_error"] = errs[-1]

        if not processed_results:
            err_msg = errs[-1] if errs else "لم يتمكن محرك الذكاء الاصطناعي من تجهيز الفقرات (تحقق من مفاتيح GEMINI_API_KEYS)."
            st.error(f"❌ تعذّرت معالجة المقالة: `{err_msg}`")
            st.stop()

        if any(re.search(r"[\u0600-\u06FF]", str(item.get("user_arabic", ""))) for item in processed_results):
            save_draft_to_sheet(
                file_id, st.session_state.get("user_email"),
                st.session_state.get("session_row_index"), processed_results, mode=app_mode,
            )
        st.session_state["processed_data"] = processed_results
        st.rerun()

processed_segments = st.session_state.get("processed_data") or []
empty_segments_count = sum(1 for item in processed_segments if not is_segment_complete(item))
if empty_segments_count > 0:
    err_detail = st.session_state.get("last_ai_error", "")
    st.warning(f"⚠️ توجد {empty_segments_count} فقرة لم تكتمل ترجمتها.")
    if err_detail:
        st.error(f"سبب توقف الذكاء الاصطناعي: `{err_detail}`")
    if st.button("🔄 إعادة توليد الفقرات الفارغة بالذكاء الاصطناعي", type="primary", key="ws_retry_empty_btn"):
        with st.spinner("جاري إعادة معالجة الفقرات الفارغة..."):
            errs = []
            st.session_state["processed_data"] = retry_incomplete_segments(
                processed_segments, app_mode, glossary_pairs, error_sink=errs,
            )
            if errs:
                st.session_state["last_ai_error"] = errs[-1]
            flush_and_save_draft()
            st.rerun()

approved_count, finalized_paragraphs, state_modified = 0, [], False
st.divider()

for i, item in enumerate(processed_segments):
    seg_id = item.get("id", i + 1)
    with st.container(border=True):
        if app_mode == "Translator Mode":
            st.markdown(f"### Segment {seg_id}")
            c_en, c_ar = st.columns(2)
            c_en.info(item.get("english", ""))
            if item.get("glossary_notes") and item.get("glossary_notes") != "None":
                c_en.caption(f"💡 {item.get('glossary_notes')}")
            final_text = c_ar.text_area(
                "Final text",
                value=item.get("user_arabic", ""),
                height=120,
                key=f"edit_{file_id}_{i}",
                label_visibility="collapsed",
            )
            if final_text != item.get("user_arabic"):
                item["user_arabic"] = final_text
                state_modified = True
        else:
            color = "🟢" if item.get("status") == "perfect" else ("🟡" if item.get("status") == "minor_edits" else "🔴")
            st.markdown(f"### Segment {seg_id} | Status: {color} {item.get('status', 'minor_edits').upper()}")
            c_en, c_ar = st.columns(2)
            c_en.info(item.get("english", ""))
            c_ar.markdown(generate_html_diff(item.get("original_arabic", ""), item.get("suggested_arabic", "")), unsafe_allow_html=True)
            c_ar.expander("💡 Reasoning").write(item.get("reasoning", ""))
            final_text = c_ar.text_area(
                "Final Output",
                value=item.get("user_arabic", ""),
                height=120,
                key=f"edit_ar_{file_id}_{i}",
                label_visibility="collapsed",
            )
            if final_text != item.get("user_arabic"):
                item["user_arabic"] = final_text
                state_modified = True

        chk = st.checkbox(f"✅ Approve Segment {seg_id}", key=f"chk_{file_id}_{i}", value=item.get("is_approved", False))
        if chk != item.get("is_approved"):
            item["is_approved"] = chk
            state_modified = True
        if chk:
            approved_count += 1
            finalized_paragraphs.append(final_text)

if state_modified:
    save_draft_to_sheet(
        file_id, st.session_state.get("user_email"),
        st.session_state.get("session_row_index"), processed_segments, mode=app_mode,
    )

st.divider()
total_segments = len(processed_segments)
st.write(f"### **Approved Segments: {approved_count} / {total_segments}**")

if approved_count == total_segments and total_segments > 0:
    st.success("🎉 All segments approved!")
    if "review_unlocked" not in st.session_state:
        st.session_state["review_unlocked"] = False
    if not st.session_state["review_unlocked"]:
        st.error("🚨 **CRITICAL STEP:** Verify narrative flow.")
        if st.button("👀 Confirm final text", key="ws_confirm_flow_btn"):
            st.session_state["review_unlocked"] = True
            st.rerun()
    else:
        if st.button("🚀 Push to Drive & Conclude", type="primary", use_container_width=True, key="ws_push_drive_btn"):
            if st.session_state.get(f"pushing_{file_id}"):
                st.stop()
            st.session_state[f"pushing_{file_id}"] = True

            push_succeeded = False
            try:
                with st.spinner("Updating Google Doc safely..."):
                    success, err_msg = push_to_drive_clean(file_id, finalized_paragraphs)
                    if success and not verify_drive_has_arabic(file_id):
                        success = False
                        err_msg = "تعذّر التحقق من وجود النص العربي داخل ملف Google Drive بعد الرفع."

                    if not success:
                        st.error(f"❌ فشل رفع الترجمة إلى Google Drive: {err_msg}")
                    else:
                        fetch_assignments.clear()
                        fresh_assignments = fetch_assignments()
                        fresh_task = next((t for t in fresh_assignments if t.get("doc_id") == file_id), task)
                        t_email, r_email, rec_email = fresh_task.get("translator", ""), fresh_task.get("reviewer", ""), fresh_task.get("recorder", "")

                        if app_mode == "Translator Mode":
                            new_status = STATUS_REV_ASSIGNED if r_email else STATUS_TRANS_COMPLETED
                            if new_status == STATUS_REV_ASSIGNED:
                                vols = fetch_volunteers()
                                send_bulk_system_emails([format_role_notification_email(
                                    r_email, fresh_task.get("doc_name"), file_id, "Review",
                                    vols.get(t_email, {}).get("name", ""), vols.get(r_email, {}).get("name", ""),
                                    vols.get(rec_email, {}).get("name", ""), fresh_task.get("r_due", ""),
                                )])
                        else:
                            if rec_email == "SKIP_AUDIO":
                                new_status = STATUS_REC_COMPLETED
                            else:
                                new_status = STATUS_REC_ASSIGNED if rec_email else STATUS_REC_PENDING
                            if new_status == STATUS_REC_ASSIGNED:
                                vols = fetch_volunteers()
                                send_bulk_system_emails([format_role_notification_email(
                                    rec_email, fresh_task.get("doc_name"), file_id, "Recording",
                                    vols.get(t_email, {}).get("name", ""), vols.get(r_email, {}).get("name", ""),
                                    vols.get(rec_email, {}).get("name", ""), fresh_task.get("rec_due", ""),
                                )])

                        update_assignment_status(file_id, new_status)
                        release_document_lock(st.session_state.get("session_row_index"))
                        push_succeeded = True
            finally:
                st.session_state[f"pushing_{file_id}"] = False

            if push_succeeded:
                st.session_state.update({
                    "active_task": None, "source_file_id": None, "processed_data": None,
                    "session_row_index": None, "review_unlocked": False, "app_mode": "Volunteer Dashboard",
                })
                st.rerun()
