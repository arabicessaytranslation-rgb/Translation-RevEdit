from datetime import datetime
import html as html_lib

import pandas as pd
import requests
import streamlit as st

from ai_engine import (
    test_ai_engine_sample,
    test_provider_sample_for_lab,
)
from ai_providers import (
    VALID_ROUTING_STRATEGIES,
    get_configured_providers,
    get_provider_model_details,
    get_provider_telemetry_snapshot,
    get_routing_strategy,
    refresh_provider_registry_from_secrets,
    reset_provider_cooldowns,
    run_all_providers_key_audit,
    set_provider_enabled,
    set_routing_strategy,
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
# TAB 4: MULTI-PROVIDER AI COMMAND CENTER & LAB
# ==========================================
def render_ai_lab_tab(glossary_pairs):
    refresh_provider_registry_from_secrets()
    glossary_pairs = glossary_pairs or []

    st.subheader("🎛️ مركز قيادة مزودي الذكاء الاصطناعي (Multi-Provider Command Center)")
    st.caption(
        "مراقبة حية لجميع المزودين (Gemini / Groq / Cloudflare وأي مزود إضافي) والتحكم في استراتيجية التوجيه "
        "وفحص جودة العربية واستقلالية المفاتيح دون لمس Google Drive أو Google Sheets."
    )

    # ---------------------------------------------------------
    # 1. LIVE PROVIDER STATUS TABLE & COOLDOWN TELEMETRY
    # ---------------------------------------------------------
    telemetry_rows = get_provider_telemetry_snapshot()

    table_display = []
    auth_alerts = []
    for row in telemetry_rows:
        models_list = row.get("models") or []
        models_preview = ", ".join(models_list[:4]) + (f" (+{len(models_list) - 4})" if len(models_list) > 4 else "")
        cd_s = int(row.get("cooldown_sec", 0) or 0)
        if row.get("status_badge") == "🔑 Invalid Key":
            auth_alerts.append(f"**{row['provider_name']}**: {row.get('last_error', 'مفتاح غير صالح')}")

        table_display.append({
            "المزود": row["provider_name"],
            "الحالة": row["status_badge"],
            "المفاتيح": row["active_keys"],
            "القنوات الجاهزة": f"{row['ready_buckets']}/{row['total_buckets']}",
            "النماذج الحية المكتشفة": models_preview or "—",
            "نجاح": row["success"],
            "429 (RPM)": row["rpm_429"],
            "نفاد يومي (RPD)": row["rpd_exhausted"],
            "متوسط الزمن (ث)": row["avg_latency_s"],
            "التهدئة المتبقية (ث)": cd_s,
        })

    if auth_alerts:
        st.error("🔑 **تنبيه مصادقة (Invalid Key):** " + " | ".join(auth_alerts))

    st.dataframe(
        pd.DataFrame(table_display),
        use_container_width=True,
        hide_index=True,
    )

    # Action Row: Refresh Discovery & Clear Cooldowns + Multi-Provider Live Model Inspector
    c_act1, c_act2 = st.columns([1.4, 1.4])
    if c_act1.button(
        "🔄 Refresh Discovery & Clear Cooldowns",
        type="primary",
        use_container_width=True,
        key="ai_lab_refresh_cooldowns",
    ):
        with st.spinner("جاري تحديث اكتشاف النماذج الحية وتصفير فترات التهدئة والعدادات..."):
            reset_provider_cooldowns(refresh_discovery=True, clear_telemetry=True)
            st.session_state.pop("ai_lab_model_inspector_details", None)
        st.toast("تم تحديث النماذج الحية وتصفير فترات التهدئة والعدادات بنجاح!", icon="✅")
        st.rerun()

    if c_act2.button(
        "🔍 فحص جميع النماذج الحية والسرعة (Gemini / Groq / Cloudflare)",
        use_container_width=True,
        key="ai_lab_check_models",
    ):
        with st.spinner("جاري سحب قائمة النماذج الحية من جميع المزودين..."):
            st.session_state["ai_lab_model_inspector_details"] = get_provider_model_details(force_refresh=True)

    inspected_details = st.session_state.get("ai_lab_model_inspector_details")
    if inspected_details:
        with st.expander("📋 تفاصيل النماذج الحية المكتشفة وترتيب السرعة التكيّفي", expanded=True):
            for p_det in inspected_details:
                pname = p_det["provider_name"]
                k_cnt = p_det["key_count"]
                t_out = p_det["timeout_s"]
                bulk_m = p_det.get("bulk_models") or []
                admin_m = p_det.get("admin_models") or []

                st.markdown(
                    f"**{pname}** — المفاتيح/الحسابات: `{k_cnt}` | مهلة الاستجابة: `{int(t_out)}ث` | "
                    f"النماذج النشطة: `{len(bulk_m)}`"
                )
                st.caption(f"⚡ خط العمل (مرتّب حسب الأولوية والسرعة): `{', '.join(bulk_m) or '—'}`")
                if admin_m:
                    st.caption(f"👑 نماذج الإدارة (Pro أولاً): `{', '.join(admin_m)}`")

                m_stats = p_det.get("model_stats") or []
                if any(s["success"] > 0 or s["failed"] > 0 or s["rpm_429"] > 0 for s in m_stats):
                    stat_rows = [
                        {
                            "الترتيب": s["rank"],
                            "النموذج": s["display"],
                            "نجاح": s["success"],
                            "فشل": s["failed"],
                            "429": s["rpm_429"],
                            "متوسط الزمن (ث)": s["avg_latency_s"],
                        }
                        for s in m_stats
                    ]
                    st.dataframe(pd.DataFrame(stat_rows), use_container_width=True, hide_index=True)

    # ---------------------------------------------------------
    # 2. PER-KEY HEALTH & PROJECT ISOLATION AUDIT (ZERO RAW SECRETS)
    # ---------------------------------------------------------
    st.divider()
    st.markdown("### 🔐 فحص صحة المفاتيح واستقلالية المشاريع والحسابات (Per-Key & Project Audit)")
    with st.container(border=True):
        audit_c1, audit_c2, audit_c3 = st.columns([2, 1, 1])
        with audit_c2:
            opt_live_ping = st.checkbox(
                "فحص استجابة حي (4–8 tokens)",
                value=True,
                key="ai_lab_all_audit_ping_chk",
            )
        with audit_c3:
            opt_project_probe = st.checkbox(
                "كشف مشاريع Gemini المشتركة",
                value=True,
                key="ai_lab_all_audit_proj_chk",
            )
        with audit_c1:
            if st.button(
                "🛡️ فحص جميع المفاتيح (Gemini / Groq / Cloudflare)",
                use_container_width=True,
                key="ai_lab_run_all_key_audit_btn",
            ):
                with st.spinner("جارٍ فحص جميع المفاتيح واستقلالية المشاريع والحسابات بدون كشف المفاتيح الخام..."):
                    st.session_state["ai_lab_all_key_audit_result"] = run_all_providers_key_audit(
                        run_live_ping=opt_live_ping,
                        run_project_probe=opt_project_probe,
                    )

        audit_res = st.session_state.get("ai_lab_all_key_audit_result")
        if audit_res:
            if audit_res.get("ok"):
                st.success(audit_res.get("summary_ar", ""))
            elif audit_res.get("valid_keys", 0) > 0:
                st.warning(audit_res.get("summary_ar", ""))
            else:
                st.error(audit_res.get("summary_ar", ""))

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("إجمالي المفاتيح", audit_res.get("total_keys", 0))
            m2.metric("المفاتيح الصالحة", audit_res.get("valid_keys", 0))
            m3.metric("الحصص المستقلة", audit_res.get("unique_pools", 0))
            m4.metric("مشاريع Gemini المستقلة", audit_res.get("gemini_unique_projects", 0))

            audit_rows = audit_res.get("rows") or []
            if audit_rows:
                display_audit = [
                    {
                        "المزود": r.get("provider", ""),
                        "المفتاح": f"Key #{r.get('key_index', '')}",
                        "المعرّف المخفي": r.get("masked_key", "***"),
                        "البصمة (SHA)": r.get("key_fp", ""),
                        "الحالة": r.get("ping_badge", ""),
                        "المشروع / الحساب": r.get("project_label", "—"),
                        "النماذج الحية": r.get("models_count", 0),
                        "الزمن (ث)": r.get("latency_s", 0.0),
                        "ملاحظات": r.get("notes", ""),
                    }
                    for r in audit_rows
                ]
                st.dataframe(pd.DataFrame(display_audit), use_container_width=True, hide_index=True)

            st.caption(
                f"آخر فحص: {audit_res.get('checked_at', '')} — لا يتم عرض أو تخزين أي مفتاح خام في الواجهة."
            )

    # ---------------------------------------------------------
    # 3. RUNTIME ROUTING STRATEGY & SESSION PROVIDER TOGGLES
    # ---------------------------------------------------------
    st.divider()
    st.markdown("### 🧭 استراتيجية التوجيه والتحكم الفوري بالجلسة")
    with st.container(border=True):
        strategy_keys = list(VALID_ROUTING_STRATEGIES.keys())
        cur_strategy = get_routing_strategy()
        new_strategy = st.radio(
            "استراتيجية توزيع المهام بين المزودين:",
            options=strategy_keys,
            index=strategy_keys.index(cur_strategy) if cur_strategy in strategy_keys else 0,
            format_func=lambda k: VALID_ROUTING_STRATEGIES[k],
            key="ai_lab_routing_strategy_radio",
        )
        if new_strategy != cur_strategy:
            set_routing_strategy(new_strategy)
            st.toast(f"تم تفعيل الاستراتيجية: {VALID_ROUTING_STRATEGIES[new_strategy]}", icon="🧭")
            st.rerun()

        configured_rows = [r for r in telemetry_rows if r.get("configured")]
        if configured_rows:
            st.markdown("**تفعيل / إيقاف مؤقت لكل مزود خلال الجلسة الحالية:**")
            toggle_cols = st.columns(min(len(configured_rows), 4))
            for idx, r in enumerate(configured_rows):
                col = toggle_cols[idx % len(toggle_cols)]
                pid = r["provider_id"]
                cur_enabled = bool(r.get("enabled", True))
                new_enabled = col.toggle(
                    f"{r['provider_name']} ({r['active_keys']}🔑)",
                    value=cur_enabled,
                    key=f"ai_lab_toggle_{pid}",
                )
                if new_enabled != cur_enabled:
                    set_provider_enabled(pid, new_enabled)
                    st.rerun()
        else:
            st.warning("⚠️ لم يتم إعداد أي مزود ذكاء اصطناعي في Streamlit Secrets بعد.")

    # ---------------------------------------------------------
    # 4. LIVE DIAGNOSTICS: TEST EACH PROVIDER + FULL 2-PASS TEST
    # ---------------------------------------------------------
    st.divider()
    st.markdown("### 🧪 اختبار حي لجودة العربية والنقاء والسرعة")
    with st.container(border=True):
        sample_en = st.text_area(
            "نص تعافي تجريبي (12-Step) للاختبار الفوري:",
            value=(
                "Recovery begins when we surrender our self-will, admit our powerlessness, "
                "and make living amends with the help of our Higher Power and sponsor."
            ),
            height=95,
            key="ai_lab_sample_input",
        )

        btn_c1, btn_c2 = st.columns(2)
        run_test_each = btn_c1.button(
            "🧪 Test Each Provider",
            type="primary",
            use_container_width=True,
            key="ai_lab_test_each_provider",
        )
        run_test_pipeline = btn_c2.button(
            "⚡ اختبار مسار 2-Pass الكامل (Two-Brain)",
            use_container_width=True,
            key="ai_lab_run_sample",
        )

        if run_test_each:
            active_pids = get_configured_providers(include_disabled=False)
            if not active_pids:
                st.error("❌ لا يوجد أي مزود نشط ومفعّل حالياً للاختبار.")
            else:
                st.markdown("#### 📊 نتائج فحص كل مزود على حدة")
                for pid in active_pids:
                    with st.spinner(f"جاري اختبار المزود `{pid}`..."):
                        res = test_provider_sample_for_lab(pid, sample_en, glossary_pairs)
                    with st.container(border=True):
                        if res.get("ok"):
                            purity_badge = "🟢 نقاء العربية: سليم" if res.get("purity_ok") else f"🔴 تحذير نقاء: {res.get('purity_note')}"
                            st.success(
                                f"✅ **{res.get('model_label')}** — الزمن: **{res.get('elapsed')} ثانية** | {purity_badge}"
                            )
                            safe_ar = html_lib.escape(res.get("arabic", ""))
                            st.markdown(
                                f"<div dir='rtl' style='text-align:right;font-family:\"Cairo\",sans-serif;"
                                f"font-size:1.05rem;line-height:1.9;padding:8px 12px;background:#f8fafc;"
                                f"color:#0f172a;border-radius:6px;border-right:4px solid #10B981;'>{safe_ar}</div>",
                                unsafe_allow_html=True,
                            )
                        else:
                            st.error(
                                f"❌ **{res.get('model_label')}** ({res.get('elapsed')}ث) — فشل الاختبار: `{res.get('error')}`"
                            )

        if run_test_pipeline:
            with st.spinner("جاري اختبار المسار الكامل (Pass 1 + Pass 2 + القاموس)..."):
                res = test_ai_engine_sample(sample_en, glossary_pairs)
            if res.get("ok"):
                purity_txt = "🟢 سليم" if res.get("purity_ok", True) else f"🔴 {res.get('purity_note')}"
                st.success(
                    f"✅ نجح في **{res['elapsed']} ثانية** عبر `{res['model']}` | النقاء: {purity_txt}"
                )
                safe_ar = html_lib.escape(res.get("arabic", ""))
                st.markdown(
                    f"<div dir='rtl' style='text-align:right;font-family:\"Cairo\",sans-serif;"
                    f"font-size:1.05rem;line-height:1.9;padding:10px 14px;background:#f8fafc;"
                    f"color:#0f172a;border-radius:6px;border-right:4px solid #10B981;'>{safe_ar}</div>",
                    unsafe_allow_html=True,
                )
                st.caption(f"💡 المسرد المطابق: {res['glossary_notes']}")
                if res.get("failover_notes"):
                    st.caption("🔀 " + " | ".join(res["failover_notes"]))
            else:
                st.error(f"❌ فشل الاختبار: {res.get('error')}")
