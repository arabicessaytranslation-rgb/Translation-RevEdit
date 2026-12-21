from datetime import datetime

import pandas as pd
import requests
import streamlit as st

from ai_engine import (
    get_admin_best_models,
    get_api_key_list,
    get_filtered_live_models,
    test_ai_engine_sample,
)
from services import (
    GLOSSARY_RANGE,
    GLOSSARY_SPREADSHEET_ID,
    STATUS_REC_COMPLETED,
    STATUS_SUBMITTED,
    VOLUNTEERS_RANGE,
    clear_all_caches,
    clear_all_sessions,
    fetch_assignments,
    get_phase_from_status,
    overwrite_sheet_data,
    parse_sheet_date,
    send_bcc_broadcast,
    send_bulk_system_emails,
)
from ui_modals import trigger_result_modal
from ui_shared import format_vol_label, format_vol_name


# ==========================================
# TAB 2: TEAM OPERATIONS
# ==========================================
def render_team_operations_tab(sheets_service, vols):
    vols = vols or {}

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
                "Role": st.column_config.SelectboxColumn(
                    "Role",
                    options=[
                        "translator",
                        "reviewer",
                        "recorder",
                        "translator, reviewer",
                        "reviewer, recorder",
                        "translator, recorder",
                        "translator, reviewer, recorder",
                    ],
                    required=True,
                ),
                "Status": st.column_config.SelectboxColumn(
                    "Status",
                    options=["Active", "Suspended"],
                    required=True,
                ),
            },
        )
        if st.button("💾 Save Volunteers", type="primary", key="save_volunteers_btn"):
            try:
                with st.spinner("جاري حفظ قاعدة بيانات المتطوعين..."):
                    overwrite_sheet_data(
                        VOLUNTEERS_RANGE,
                        [edited_vol.columns.tolist()] + edited_vol.fillna("").values.tolist(),
                    )
                    clear_all_caches()
                trigger_result_modal(
                    level="success",
                    title="💾 تم تحديث قاعدة بيانات المتطوعين",
                    summary=f"✅ تم حفظ بيانات المتطوعين بنجاح ({len(edited_vol)} سجل).",
                    details=["تم تحديث ورقة Volunteers في Google Sheets وتفريغ الكاش."],
                )
            except Exception as save_err:
                trigger_result_modal(
                    level="error",
                    title="❌ فشل حفظ المتطوعين",
                    summary=f"تعذّر تحديث قاعدة بيانات المتطوعين: {save_err}",
                )
    except Exception as e:
        st.error(f"Error fetching volunteers: {e}")

    st.divider()
    st.subheader("📣 Team Broadcast System (المراسلة المخصّصة)")
    active_vols_map = {e: d for e, d in vols.items() if d.get("status", "").lower() == "active"}
    all_active_emails = sorted(
        active_vols_map.keys(),
        key=lambda e: active_vols_map[e].get("name", e).lower(),
    )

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
                e
                for e in all_active_emails
                if any(rk in active_vols_map[e].get("role", "") for rk in role_keywords)
            ]
            mode_sig = f"roles_{'_'.join(sorted(role_keywords))}"
        elif audience_mode.startswith("📌"):
            active_pipe = [
                t
                for t in fetch_assignments()
                if t.get("status") not in [STATUS_SUBMITTED, STATUS_REC_COMPLETED]
            ]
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
            format_func=lambda e: format_vol_label(e, vols),
            key=f"broadcast_recipients_{mode_sig}",
        )

        names_preview = " ، ".join(format_vol_name(e, vols) for e in selected_recipients)
        if selected_recipients:
            st.info(f"📬 سيتم الإرسال (BCC) إلى **{len(selected_recipients)}** عضو: {names_preview}")
        else:
            st.warning("⚠️ لم يتم اختيار أي مستلم بعد.")

        broadcast_subject = st.text_input("Subject", key="broadcast_subj")
        broadcast_message = st.text_area("Message Body", height=150, key="broadcast_body")

        if st.button("🚀 Send Broadcast", type="primary", key="send_broadcast_btn"):
            if not selected_recipients:
                trigger_result_modal(
                    level="error",
                    title="⚠️ تعذّر إرسال الرسالة الجماعية",
                    summary="❌ يرجى اختيار مستلم واحد على الأقل قبل الإرسال.",
                )
            elif not broadcast_subject.strip() or not broadcast_message.strip():
                trigger_result_modal(
                    level="error",
                    title="⚠️ بيانات الرسالة ناقصة",
                    summary="❌ يرجى إدخال عنوان الرسالة ونصّها قبل الإرسال.",
                )
            else:
                with st.spinner(f"Dispatching email to {len(selected_recipients)} volunteers..."):
                    sent_cnt, err_msg = send_bcc_broadcast(
                        selected_recipients,
                        broadcast_subject.strip(),
                        broadcast_message.strip(),
                    )
                if sent_cnt > 0:
                    trigger_result_modal(
                        level="success",
                        title="📣 تم إرسال الرسالة الجماعية",
                        summary=f"✅ تم إرسال الرسالة بنجاح (BCC) إلى {sent_cnt} عضو!",
                        details=[
                            f"📌 **العنوان:** {broadcast_subject.strip()}",
                            f"👥 **المستلمون ({sent_cnt}):** {names_preview}",
                        ],
                    )
                else:
                    trigger_result_modal(
                        level="error",
                        title="❌ فشل إرسال الرسالة الجماعية",
                        summary=f"تعذّر إرسال الرسالة: {err_msg}",
                    )

    st.divider()
    with st.expander("🚨 Automated Overdue Nudges"):
        st.write("Scan the active pipeline and email anyone who has missed their phase deadline.")
        if st.button("🔔 Send Overdue Reminders", type="primary", key="send_overdue_btn"):
            with st.spinner("Scanning deadlines..."):
                fetch_assignments.clear()
                active = [
                    t
                    for t in fetch_assignments()
                    if t.get("status") not in [STATUS_SUBMITTED, STATUS_REC_COMPLETED]
                ]
                overdue_outbox = []
                overdue_details = []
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
                            overdue_details.append(
                                f"📄 **{t.get('doc_name')}** — {phase} | {format_vol_name(target_email, vols)} (الموعد: `{due_str}`)"
                            )

                if not overdue_outbox:
                    trigger_result_modal(
                        level="info",
                        title="🔔 فحص المواعيد المتأخرة",
                        summary="✅ لا توجد أي مهام متأخرة عن موعد التسليم حالياً.",
                    )
                else:
                    sent_cnt, mail_errs = send_bulk_system_emails(overdue_outbox)
                    if mail_errs:
                        trigger_result_modal(
                            level="warning",
                            title="🔔 تقرير تذكيرات التأخير",
                            summary=f"⚠️ تم إرسال {sent_cnt} تذكير مع وجود تنبيهات بريدية.",
                            details=overdue_details + [f"⚠️ **تنبيه:** {err}" for err in mail_errs],
                        )
                    else:
                        trigger_result_modal(
                            level="success",
                            title="🔔 تم إرسال تذكيرات التأخير",
                            summary=f"✅ تم إرسال {sent_cnt} تذكير بالتأخير بنجاح!",
                            details=overdue_details,
                        )


# ==========================================
# TAB 3: SYSTEM TOOLS
# ==========================================
def render_system_tools_tab(sheets_service):
    st.subheader("🤖 Automated Edition Prep-Bot")
    with st.container(border=True):
        c_link, c_year, c_month = st.columns([3, 1, 1])
        raw_link = c_link.text_input("🔗 Raw Folder Link (Google Drive):", key="prep_raw_link")
        years = [str(y) for y in range(datetime.now().year - 1, datetime.now().year + 3)]
        sel_year = c_year.selectbox("Year:", years, index=1, key="prep_year_sel")
        months = [
            "1 - January",
            "2 - February",
            "3 - March",
            "4 - April",
            "5 - May",
            "6 - June",
            "7 - July",
            "8 - August",
            "9 - September",
            "10 - October",
            "11 - November",
            "12 - December",
        ]
        sel_month = c_month.selectbox("Month:", months, key="prep_month_sel")

        if st.button("🚀 Trigger Preparation Bot", type="primary", use_container_width=True, key="prep_trigger_btn"):
            gas_webhook_url = st.secrets.get("GAS_WEBAPP_URL", "")
            gas_token = st.secrets.get("GAS_ACCESS_TOKEN", "")
            if not raw_link:
                trigger_result_modal(
                    level="error",
                    title="🤖 تعذّر تشغيل Prep-Bot",
                    summary="❌ يرجى إدخال رابط مجلد Google Drive أولاً.",
                )
            elif not gas_webhook_url or not gas_token:
                trigger_result_modal(
                    level="error",
                    title="🤖 إعدادات ناقصة",
                    summary="❌ إعدادات GAS_WEBAPP_URL أو GAS_ACCESS_TOKEN ناقصة في Streamlit Secrets.",
                )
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
                            trigger_result_modal(
                                level="success",
                                title="🤖 تم تشغيل Prep-Bot بنجاح",
                                summary=f"✅ {res_json.get('message', 'Prep-Bot triggered!')}",
                                details=[
                                    f"📅 **السنة:** {sel_year}",
                                    f"📂 **الشهر:** {sel_month}",
                                ],
                            )
                        else:
                            trigger_result_modal(
                                level="error",
                                title="⚠️ فشل تشغيل Prep-Bot",
                                summary=f"Error (HTTP {response.status_code}): {res_json.get('message', 'Unknown API Error')}",
                            )
                    except Exception as e:
                        trigger_result_modal(
                            level="error",
                            title="❌ خطأ اتصال بـ Prep-Bot",
                            summary=f"Connection Error: {e}",
                        )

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
            try:
                with st.spinner("جاري مزامنة القاموس الرسمي..."):
                    overwrite_sheet_data(
                        GLOSSARY_RANGE,
                        [edited_glos.columns.tolist()] + edited_glos.fillna("").values.tolist(),
                    )
                    clear_all_caches()
                trigger_result_modal(
                    level="success",
                    title="📖 تم تحديث القاموس الرسمي",
                    summary=f"✅ تمت مزامنة القاموس مع محرك الذكاء الاصطناعي بنجاح ({len(edited_glos)} مصطلح)!",
                    details=["تم تحديث ورقة المصطلحات في Google Sheets وتفريغ الكاش."],
                )
            except Exception as sync_err:
                trigger_result_modal(
                    level="error",
                    title="❌ فشل تحديث القاموس",
                    summary=f"تعذّرت مزامنة القاموس: {sync_err}",
                )
    except Exception as e:
        st.error(f"Error fetching glossary: {e}")

    st.divider()
    st.subheader("🧹 Emergency Session Reset")
    if st.button("⚠️ Force Clear All Active Sessions", type="primary", key="clear_sessions_btn"):
        try:
            with st.spinner("جاري مسح جميع الجلسات والأقفال..."):
                clear_all_sessions()
                preserved_auth = {
                    k: st.session_state.get(k)
                    for k in ("authenticated", "user_email", "user_role", "user_name", "app_mode")
                    if k in st.session_state
                }
                st.session_state.clear()
                st.session_state.update(preserved_auth)
            trigger_result_modal(
                level="success",
                title="🧹 تم تصفير جميع الجلسات والأقفال",
                summary="✅ تم مسح جميع الأقفال والجلسات النشطة بنجاح!",
                details=["تم تفريغ ورقة Sessions وكاش التطبيق بالكامل."],
            )
        except Exception as e:
            trigger_result_modal(
                level="error",
                title="❌ فشل تصفير الجلسات",
                summary=f"Failed to reset sessions: {e}",
            )


# ==========================================
# TAB 4: DEDICATED AI DIAGNOSTICS LAB
# ==========================================
def render_ai_lab_tab(glossary_pairs):
    glossary_pairs = glossary_pairs or []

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
                res = test_ai_engine_sample(sample_en, glossary_pairs)
                if res.get("ok"):
                    st.success(f"✅ نجح في **{res['elapsed']} ثانية** عبر النموذج `{res['model']}`")
                    st.markdown(f"**الترجمة:** {res['arabic']}")
                    st.caption(f"💡 المسرد المطابق: {res['glossary_notes']}")
                else:
                    st.error(f"❌ فشل الاختبار: {res.get('error')}")