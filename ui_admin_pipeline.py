from collections import Counter
from datetime import datetime, timedelta
import gc
import hashlib
import html as html_lib
import time

import streamlit as st

from ai_providers import (
    get_active_pool_capacity,
    has_any_active_ai_provider,
    refresh_provider_registry_from_secrets,
)
from services import (
    ADMIN_REFRESH_COOLDOWN_SECONDS,
    ADMIN_STAGES,
    LOCK_TIMEOUT_SECONDS,
    STATUS_REC_COMPLETED,
    STATUS_REC_PENDING,
    STATUS_REV_ASSIGNED,
    STATUS_SUBMITTED,
    STATUS_TRANS_ASSIGNED,
    admin_force_unlock,
    analyze_doc_structure,
    assign_task_to_sheet,
    clear_all_caches,
    extract_article_number,
    extract_id_from_url,
    extract_text_from_drive,
    fetch_assignments,
    format_role_notification_email,
    get_doc_format_prefs,
    get_phase_from_status,
    is_task_overdue,
    list_drive_docs,
    list_drive_folders,
    list_drive_word_files,
    natural_sort_key,
    parse_sheet_date,
    proxy_deploy_to_gas,
    send_bulk_system_emails,
    set_doc_format_prefs,
    update_assignment_status,
)
from ui_modals import start_live_operation, trigger_result_modal
from ui_shared import (
    build_countdown_pill_html,
    build_stage_pill_html,
    build_structure_badge_text,
    clear_matrix_widget_keys,
    format_stage_dropdown,
    format_vol_label,
    format_vol_name,
    get_phase_accent,
    get_role_header_meta,
)

DUMP_FOLDER_ID = "11A02NlrTcDmqzluBSYgur44ERiosd6GE"

_DOC_PROFILE_OPTIONS = {
    "auto": "🤖 تلقائي (Auto)",
    "special": "📑 منسّق (Special)",
    "typical": "📄 عادي (Typical)",
}

_TABLE_OUTPUT_OPTIONS = {
    "native_table": "📊 جدول أصلي RTL",
    "bullets": "• نقاط مقارنة RTL",
}

_CLEAN_PDF_OPTIONS = {
    "auto": "🤖 تلقائي (دمج عند رصد ≥4 أسطر مكسورة)",
    "on": "🧹 مفعّل دائماً (دمج الأسطر المكسورة)",
    "off": "⛔ معطّل (النص كما هو)",
}

_MATRIX_SORT_OPTIONS = {
    "number": "🔢 رقم المقالة (1 ➔ N)",
    "urgency": "🚨 الأكثر إلحاحاً أولاً",
    "stage": "📊 حسب المرحلة",
}

_MATRIX_KEY_PREFIXES = (
    "mx_s_",
    "mx_rec_",
    "mx_r_",
    "mx_t_",
    "mx_recdue_",
    "mx_rdue_",
    "mx_tdue_",
)


def _article_sort_key(doc_name: str):
    """Places numbered articles (1, 2, ..., 10) in exact numeric order ahead of unnumbered files."""
    num = extract_article_number(doc_name)
    if num is not None:
        return (0, num, natural_sort_key(doc_name))
    return (1, 0, natural_sort_key(doc_name))


def _row_state_fingerprint(
    cur_status: str,
    cur_t: str,
    cur_r: str,
    cur_rec: str,
    orig_t_date,
    orig_r_date,
    orig_rec_date,
) -> str:
    """Short hash of a row's live Sheet values so background volunteer updates invalidate stale admin widgets."""
    raw = f"{cur_status}|{cur_t}|{cur_r}|{cur_rec}|{orig_t_date}|{orig_r_date}|{orig_rec_date}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:8]


def _matrix_task_sort_key(task_entry, sort_mode: str, today_dt):
    _, t = task_entry
    art_key = _article_sort_key(t.get("doc_name", ""))
    if sort_mode == "number":
        return art_key

    cur_status = t.get("status", "")
    cur_phase = get_phase_from_status(cur_status)

    if sort_mode == "stage":
        if cur_phase == "Translation":
            stage_rank = 0
        elif cur_phase == "Review":
            stage_rank = 1
        elif cur_status == STATUS_REC_PENDING:
            stage_rank = 2
        elif cur_phase == "Recording":
            stage_rank = 3
        elif cur_status == STATUS_REC_COMPLETED:
            stage_rank = 4
        else:
            stage_rank = 5
        return (stage_rank, art_key)

    # Urgency sort: overdue & pending recorder first, then soonest active deadline, ready-to-deploy last
    if cur_status == STATUS_REC_COMPLETED:
        return (3, 9999, art_key)

    due_str = ""
    if cur_phase == "Translation":
        due_str = t.get("t_due", "")
    elif cur_phase == "Review":
        due_str = t.get("r_due", "")
    elif cur_phase == "Recording":
        due_str = t.get("rec_due", "")

    due_dt = parse_sheet_date(due_str)
    diff_days = (due_dt - today_dt).days if due_dt is not None else 9999

    if cur_status == STATUS_REC_PENDING:
        return (0, min(diff_days, 0), art_key)
    if diff_days < 0:
        return (0, diff_days, art_key)
    if diff_days <= 1:
        return (1, diff_days, art_key)
    return (2, diff_days, art_key)


@st.cache_data(ttl=180)
def _inspect_doc_structure_cached(doc_id: str) -> dict:
    """Cached structural & PDF broken-line inspection for Pre-Dispatch badges."""
    blocks = extract_text_from_drive(doc_id, store_parent=False)
    if not blocks:
        return analyze_doc_structure([])
    return analyze_doc_structure(blocks)


def render_pipeline_tab(docs_service, drive_service, vols, sessions_map, glossary_pairs_admin):
    refresh_provider_registry_from_secrets()
    vols = vols or {}
    sessions_map = sessions_map or {}
    glossary_pairs_admin = glossary_pairs_admin or []
    glossary_count_admin = len(glossary_pairs_admin)

    # ---------------------------------------------------------
    # 1. AUTO-DISPATCH NEW EDITION
    # ---------------------------------------------------------
    with st.expander(
        "➕ Expand to Auto-Dispatch New Edition",
        expanded=st.session_state.get("auto_dispatch_open", False),
    ):
        t_active = [
            e
            for e, d in vols.items()
            if "translator" in d.get("role", "") and d.get("status", "").lower() == "active"
        ]
        r_active = [
            e
            for e, d in vols.items()
            if "reviewer" in d.get("role", "") and d.get("status", "").lower() == "active"
        ]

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

                    # Stray .docx detector warning banner
                    stray_docx = list_drive_word_files(parent_id=month_id)
                    if stray_docx:
                        docx_names = " ، ".join(f"`{w['name']}`" for w in stray_docx)
                        st.warning(
                            f"⚠️ **تنبيه ملفات Word غير محوّلة (.docx):** تم رصد {len(stray_docx)} ملف بصيغة `.docx` "
                            f"داخل هذا المجلد ({docx_names}).\n\n"
                            "يرجى تشغيل **Prep-Bot** أو تحويلها إلى **Google Docs** أولاً حتى تظهر في قائمة التوزيع "
                            "ويُحافظ على تنسيق الجداول والعناوين."
                        )

                    docs = sorted(
                        list_drive_docs(parent_id=month_id),
                        key=lambda d: _article_sort_key(d.get("name", "")),
                    )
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
                            if not trash_ids:
                                trigger_result_modal(
                                    level="warning",
                                    title="📦 نقل الملفات إلى Dump",
                                    summary="⚠️ يرجى اختيار ملف واحد على الأقل قبل النقل.",
                                    keep_dispatch_open=True,
                                )
                            else:
                                moved_labels = []
                                move_errors = []
                                with st.spinner("Routing files to the Dump folder..."):
                                    for lbl in docs_to_trash_labels:
                                        d_id = trash_label_to_id[lbl]
                                        try:
                                            drive_service.files().update(
                                                fileId=d_id,
                                                addParents=DUMP_FOLDER_ID,
                                                removeParents=month_id,
                                                fields="id, parents",
                                            ).execute()
                                            moved_labels.append(lbl)
                                        except Exception as mv_err:
                                            move_errors.append(f"{lbl}: {mv_err}")
                                    clear_all_caches()

                                if move_errors:
                                    trigger_result_modal(
                                        level="warning",
                                        title="📦 تقرير النقل إلى Dump",
                                        summary=f"⚠️ تم نقل {len(moved_labels)} ملف مع وجود أخطاء في بعض الملفات.",
                                        details=[f"✅ **المنقول:** {', '.join(moved_labels) or 'لا يوجد'}"]
                                        + [f"❌ {err}" for err in move_errors],
                                        keep_dispatch_open=True,
                                    )
                                else:
                                    trigger_result_modal(
                                        level="success",
                                        title="📦 تم النقل إلى Dump بنجاح",
                                        summary=f"✅ تم نقل {len(moved_labels)} ملف إلى مجلد Dump وتحديث القائمة.",
                                        details=[f"📄 {lbl}" for lbl in moved_labels],
                                        keep_dispatch_open=True,
                                    )

                        valid_docs = sorted(
                            [d for d in new_docs if d["id"] not in trash_ids],
                            key=lambda d: _article_sort_key(d.get("name", "")),
                        )

                        if valid_docs:
                            st.divider()
                            pool_cap = get_active_pool_capacity()
                            prov_list_str = " + ".join(pool_cap.get("provider_names") or []) or "لا يوجد مزود نشط"
                            st.write("### ⚡ 2. الترجمة السريعة المسبقة (قبل التوزيع)")
                            st.caption(
                                f"تعبئة ذكية موزونة بالكلمات + حفظ التنسيق والجداول (RTL) + مسرد مجهري ({glossary_count_admin} مصطلح) "
                                f"+ مراجعة مزدوجة (2-Pass Two-Brain) | المزودون النشطون: {prov_list_str} "
                                f"({pool_cap.get('total_keys', 0)} مفتاح • {pool_cap.get('ready_buckets', 0)} قناة جاهزة)."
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
                                    if not has_any_active_ai_provider():
                                        trigger_result_modal(
                                            level="error",
                                            title="❌ مزودو الذكاء الاصطناعي غير مفعّلين",
                                            summary="لا يوجد أي مزود ذكاء اصطناعي مفعّل في Streamlit Secrets (Gemini / Groq / Cloudflare).",
                                            keep_dispatch_open=True,
                                        )
                                    else:
                                        pending_items_payload = [
                                            {
                                                "doc_id": d["id"],
                                                "doc_name": d["name"],
                                                "d_status": d_status,
                                                "segments": list(s_info["segments"])
                                                if (d_status == "partial" and s_info)
                                                else [],
                                            }
                                            for d, d_status, s_info in pending_docs
                                        ]
                                        start_live_operation(
                                            op_type="ai_batch_pretranslate",
                                            title=f"🚀 الترجمة المسبقة الجماعية ({len(pending_docs)} مقالة)",
                                            payload={
                                                "pending_items": pending_items_payload,
                                                "glossary_pairs": glossary_pairs_admin,
                                            },
                                            close_label="✅ إغلاق وتحديث القائمة",
                                            keep_dispatch_open=True,
                                        )

                            for d_idx, d in enumerate(valid_docs):
                                d_id = d["id"]
                                d_name = d["name"]
                                d_uid = f"{d_id}_{d_idx}"
                                sess_info = sessions_map.get(d_id)
                                is_trans_session = sess_info and sess_info.get("mode") in ["Translator Mode", ""]
                                d_status = sess_info["draft_status"] if is_trans_session else "empty"

                                doc_struct = _inspect_doc_structure_cached(d_id)
                                struct_badge = build_structure_badge_text(doc_struct)
                                doc_prefs = get_doc_format_prefs(d_id)
                                cur_profile = doc_prefs.get("doc_profile", "auto")
                                cur_tbl_out = doc_prefs.get("table_output", "native_table")
                                cur_clean_pdf = doc_prefs.get("clean_pdf_breaks", "auto")
                                has_broken_pdf = bool(doc_struct.get("has_broken_lines"))
                                auto_clean_eligible = bool(doc_struct.get("auto_clean_eligible"))

                                pdf_badge = ""
                                if cur_clean_pdf == "on":
                                    pdf_badge = " &nbsp; `🧹 تنظيف PDF مفعّل`"
                                elif cur_clean_pdf == "auto" and auto_clean_eligible:
                                    pdf_badge = " &nbsp; `🧹 تنظيف PDF تلقائي`"
                                elif cur_clean_pdf == "off" and has_broken_pdf:
                                    pdf_badge = " &nbsp; `⚠️ أسطر مكسورة (PDF)`"

                                with st.container(border=True):
                                    p_col1, p_fmt, p_col2 = st.columns([3.5, 1.3, 1.5])
                                    if d_status == "ready":
                                        p_col1.markdown(
                                            f"✅ **[{d_name}](https://docs.google.com/document/d/{d_id}/edit)** &nbsp; "
                                            f"`{struct_badge}`{pdf_badge} &nbsp; `مترجمة وجاهزة ({sess_info['total_count']} فقرة)`"
                                        )
                                        with p_col2.popover("👁️ معاينة", use_container_width=True):
                                            segs_preview = sess_info.get("segments", [])
                                            st.caption(f"أول 5 عناصر من أصل {len(segs_preview)}:")
                                            for seg in segs_preview[:5]:
                                                st.markdown(f"**#{seg.get('id')}:** {seg.get('user_arabic', '')}")
                                                st.divider()
                                    elif d_status == "partial":
                                        done_c, tot_c = sess_info["done_count"], sess_info["total_count"]
                                        p_col1.markdown(
                                            f"⚠️ **[{d_name}](https://docs.google.com/document/d/{d_id}/edit)** &nbsp; "
                                            f"`{struct_badge}`{pdf_badge} &nbsp; `ترجمة ناقصة ({done_c}/{tot_c} فقرة)`"
                                        )
                                        if p_col2.button(
                                            "🔄 إكمال الناقص",
                                            key=f"pre_retry_{d_uid}",
                                            type="primary",
                                            use_container_width=True,
                                        ):
                                            st.session_state["auto_dispatch_open"] = True
                                            st.session_state["staging_proposal"] = None
                                            start_live_operation(
                                                op_type="ai_single_retry",
                                                title=f"🔄 إكمال الفقرات الناقصة: {d_name}",
                                                payload={
                                                    "doc_id": d_id,
                                                    "doc_name": d_name,
                                                    "segments": list(sess_info["segments"]),
                                                    "glossary_pairs": glossary_pairs_admin,
                                                },
                                                close_label="✅ إغلاق وتحديث القائمة",
                                                keep_dispatch_open=True,
                                            )
                                    else:
                                        p_col1.markdown(
                                            f"⚪ **[{d_name}](https://docs.google.com/document/d/{d_id}/edit)** &nbsp; "
                                            f"`{struct_badge}`{pdf_badge} &nbsp; `غير مترجمة بعد`"
                                        )
                                        if p_col2.button(
                                            "⚡ ترجم المقالة",
                                            key=f"pre_trans_{d_uid}",
                                            use_container_width=True,
                                        ):
                                            st.session_state["auto_dispatch_open"] = True
                                            st.session_state["staging_proposal"] = None
                                            start_live_operation(
                                                op_type="ai_single_pretranslate",
                                                title=f"⚡ الترجمة المسبقة: {d_name}",
                                                payload={
                                                    "doc_id": d_id,
                                                    "doc_name": d_name,
                                                    "glossary_pairs": glossary_pairs_admin,
                                                },
                                                close_label="✅ إغلاق وتحديث القائمة",
                                                keep_dispatch_open=True,
                                            )

                                    # Compact Format & Broken-Line Override Popover
                                    fmt_btn_label = (
                                        "⚙️ التنسيق ⚠️"
                                        if (has_broken_pdf and cur_clean_pdf == "off")
                                        else "⚙️ التنسيق"
                                    )
                                    with p_fmt.popover(fmt_btn_label, use_container_width=True):
                                        st.caption(
                                            f"المكتشف: {struct_badge} "
                                            f"({doc_struct.get('headings', 0)} عنوان | "
                                            f"{doc_struct.get('lists', 0)} قائمة | "
                                            f"{doc_struct.get('tables', 0)} جدول)"
                                        )
                                        if has_broken_pdf:
                                            if cur_clean_pdf == "auto" and auto_clean_eligible:
                                                st.info(
                                                    f"🧹 **تنظيف PDF التلقائي نشط:** تم رصد **{doc_struct.get('broken_lines', 0)} سطر مكسور**.\n\n"
                                                    f"ستُدمج تلقائياً من `{doc_struct.get('total_blocks', 0)}` سطر "
                                                    f"إلى `{doc_struct.get('cleaned_block_count', 0)}` فقرة متصلة قبل الترجمة دون تعديل الملف الأصلي."
                                                )
                                            elif cur_clean_pdf == "on":
                                                st.info(
                                                    f"🧹 **تنظيف PDF مفعّل يدوياً:** ستُدمج `{doc_struct.get('total_blocks', 0)}` سطر "
                                                    f"إلى `{doc_struct.get('cleaned_block_count', 0)}` فقرة متصلة قبل الترجمة."
                                                )
                                            else:
                                                st.warning(
                                                    f"⚠️ تم رصد **{doc_struct.get('broken_lines', 0)} سطر مكسور (PDF)**.\n\n"
                                                    f"عند التفعيل ستتحول المقالة من `{doc_struct.get('total_blocks', 0)}` سطر "
                                                    f"إلى `{doc_struct.get('cleaned_block_count', 0)}` فقرة متصلة دون تعديل الملف الأصلي."
                                                )
                                            previews = doc_struct.get("broken_preview") or []
                                            if previews:
                                                st.caption("👁️ معاينة أول الفقرات بعد الدمج:")
                                                for p_idx, snip in enumerate(previews[:3], start=1):
                                                    st.markdown(f"> **{p_idx}.** {html_lib.escape(snip)}")

                                        prof_keys = list(_DOC_PROFILE_OPTIONS.keys())
                                        new_prof = st.selectbox(
                                            "نمط المقالة:",
                                            prof_keys,
                                            index=prof_keys.index(cur_profile) if cur_profile in prof_keys else 0,
                                            format_func=lambda k: _DOC_PROFILE_OPTIONS[k],
                                            key=f"fmt_prof_{d_uid}",
                                        )
                                        tbl_keys = list(_TABLE_OUTPUT_OPTIONS.keys())
                                        new_tbl = st.selectbox(
                                            "إخراج الجداول في Drive:",
                                            tbl_keys,
                                            index=tbl_keys.index(cur_tbl_out) if cur_tbl_out in tbl_keys else 0,
                                            format_func=lambda k: _TABLE_OUTPUT_OPTIONS[k],
                                            key=f"fmt_tbl_{d_uid}",
                                        )
                                        pdf_keys = list(_CLEAN_PDF_OPTIONS.keys())
                                        new_pdf = st.selectbox(
                                            "تنظيف أسطر PDF المكسورة:",
                                            pdf_keys,
                                            index=pdf_keys.index(cur_clean_pdf) if cur_clean_pdf in pdf_keys else 0,
                                            format_func=lambda k: _CLEAN_PDF_OPTIONS[k],
                                            key=f"fmt_pdf_{d_uid}",
                                        )
                                        if st.button(
                                            "💾 حفظ إعدادات التنسيق",
                                            key=f"fmt_save_{d_uid}",
                                            use_container_width=True,
                                        ):
                                            st.session_state["auto_dispatch_open"] = True
                                            ok_save = set_doc_format_prefs(
                                                d_id,
                                                doc_profile=new_prof,
                                                table_output=new_tbl,
                                                clean_pdf_breaks=new_pdf,
                                            )
                                            if ok_save:
                                                st.toast("تم حفظ إعدادات التنسيق للمستند.", icon="✅")
                                                st.rerun()
                                            else:
                                                st.warning("⚠️ تعذّر حفظ إعدادات التنسيق (سيُستخدم الوضع التلقائي).")

                            st.divider()
                            st.write(
                                f"### 📊 3. Distribution Setup — الجاهز للتوزيع: {len(ready_to_dispatch_docs)} / {len(valid_docs)}"
                            )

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
                                    pool_t = st.multiselect(
                                        "Translators:",
                                        t_active,
                                        format_func=lambda e: format_vol_label(e, vols),
                                        key="dispatch_pool_t",
                                    )
                                    pool_r = st.multiselect(
                                        "Reviewers (Mandatory):",
                                        r_active,
                                        format_func=lambda e: format_vol_label(e, vols),
                                        key="dispatch_pool_r",
                                    )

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
                                                    st_info = _inspect_doc_structure_cached(d["id"])
                                                    wc_val = int(st_info.get("word_count", 0) or 0)
                                                    doc_stats.append({
                                                        "id": d["id"],
                                                        "name": d["name"],
                                                        "wc": wc_val if wc_val > 0 else 500,
                                                    })
                                                    gc.collect()
                                                except Exception:
                                                    doc_stats.append({"id": d["id"], "name": d["name"], "wc": 500})

                                            # Sort longest-first strictly for fair greedy load balancing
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
                                                    "doc_id": ds["id"],
                                                    "doc_name": ds["name"],
                                                    "wc": ds["wc"],
                                                    "translator": a_t,
                                                    "reviewer": a_r,
                                                    "recorder": "",
                                                    "status": STATUS_TRANS_ASSIGNED if a_t else STATUS_REV_ASSIGNED,
                                                    "s_final": s_final,
                                                    "s_t_due": s_t_due,
                                                    "s_r_due": s_r_due,
                                                    "s_rec_due": s_rec_due,
                                                })

                                            # Restore natural 1 -> N Drive order before staging preview & Sheet write
                                            proposed_tasks.sort(key=lambda pt: _article_sort_key(pt.get("doc_name", "")))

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
                                st.write(f"- {format_vol_label(e, vols)}: {wc} words")
                        with cols[1]:
                            st.markdown("**Reviewers**")
                            for e, wc in proposal["loads_r"].items():
                                st.write(f"- {format_vol_label(e, vols)}: {wc} words")

                        ordered_proposal_tasks = sorted(
                            proposal["tasks"],
                            key=lambda pt: _article_sort_key(pt.get("doc_name", "")),
                        )
                        for pt in ordered_proposal_tasks:
                            t_disp = format_vol_label(pt["translator"], vols) if pt["translator"] else "🤖 AI Bypass"
                            st.caption(
                                f"📄 **{pt['doc_name']}** ({pt['wc']} words) ➔ T: {t_disp} | R: {format_vol_label(pt['reviewer'], vols)}"
                            )

                        c_app, c_can = st.columns(2)
                        if c_app.button(
                            "✅ Approve & Dispatch",
                            type="primary",
                            use_container_width=True,
                            key="dispatch_approve_btn",
                        ):
                            active_proposal = st.session_state.get("staging_proposal")
                            st.session_state["staging_proposal"] = None
                            st.session_state["auto_dispatch_open"] = False

                            if active_proposal:
                                ordered_to_commit = sorted(
                                    active_proposal["tasks"],
                                    key=lambda pt: _article_sort_key(pt.get("doc_name", "")),
                                )
                                with st.spinner("Committing assignments and sending emails..."):
                                    emails_to_send = []
                                    dispatched_details = []
                                    for pt in ordered_to_commit:
                                        assign_task_to_sheet(
                                            pt["doc_id"],
                                            pt["doc_name"],
                                            pt["translator"],
                                            pt["reviewer"],
                                            pt["recorder"],
                                            pt["status"],
                                            pt["s_final"],
                                            pt["s_t_due"],
                                            pt["s_r_due"],
                                            pt["s_rec_due"],
                                        )
                                        t_n = vols.get(pt["translator"], {}).get("name", "")
                                        r_n = vols.get(pt["reviewer"], {}).get("name", "")
                                        dispatched_details.append(
                                            f"📄 **{pt['doc_name']}** — المترجم: `{t_n or 'AI Bypass'}` | المدقق: `{r_n}`"
                                        )
                                        if pt["translator"]:
                                            emails_to_send.append(
                                                format_role_notification_email(
                                                    pt["translator"],
                                                    pt["doc_name"],
                                                    pt["doc_id"],
                                                    "Translation",
                                                    t_n,
                                                    r_n,
                                                    "",
                                                    pt["s_t_due"],
                                                )
                                            )
                                        elif pt["reviewer"]:
                                            emails_to_send.append(
                                                format_role_notification_email(
                                                    pt["reviewer"],
                                                    pt["doc_name"],
                                                    pt["doc_id"],
                                                    "Review",
                                                    t_n,
                                                    r_n,
                                                    "",
                                                    pt["s_r_due"],
                                                )
                                            )
                                    sent_cnt, mail_errs = send_bulk_system_emails(emails_to_send)
                                    clear_all_caches()
                                    clear_matrix_widget_keys()

                                if mail_errs:
                                    trigger_result_modal(
                                        level="warning",
                                        title="📋 تقرير التوزيع التلقائي",
                                        summary=f"✅ تم توزيع {len(ordered_to_commit)} مقالة ({sent_cnt} إيميل) مع تنبيه بريدي.",
                                        details=dispatched_details + [f"⚠️ **تنبيه البريد:** {err}" for err in mail_errs],
                                        keep_dispatch_open=False,
                                    )
                                else:
                                    trigger_result_modal(
                                        level="success",
                                        title="✅ تم التوزيع التلقائي بنجاح",
                                        summary=f"✅ تم توزيع {len(ordered_to_commit)} مقالة وإرسال {sent_cnt} إيميل بنجاح!",
                                        details=dispatched_details,
                                        keep_dispatch_open=False,
                                    )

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

    # ---------------------------------------------------------
    # 2. DEPLOYMENT DESK (NATURAL 1 -> N ORDER)
    # ---------------------------------------------------------
    live_tasks = fetch_assignments()
    active_tasks = [t for t in live_tasks if t.get("status") != STATUS_SUBMITTED]
    ready_tasks = sorted(
        [t for t in live_tasks if t.get("status") == STATUS_REC_COMPLETED],
        key=lambda t: _article_sort_key(t.get("doc_name", "")),
    )
    needs_action_tasks = [
        t for t in active_tasks if is_task_overdue(t) or t.get("status") == STATUS_REC_PENDING
    ]

    if ready_tasks:
        total_files = sum(2 if rt.get("audio_link") else 1 for rt in ready_tasks)
        with st.expander(
            f"📤 مكتب التسليم النهائي — {len(ready_tasks)} مقالات جاهزة ({total_files} ملف)",
            expanded=True,
        ):
            sub_link = st.text_input(
                "🔗 Edition Submission Folder Link (Google Drive):",
                placeholder="https://drive.google.com/drive/folders/...",
                key="deploy_sub_link",
            )
            client_email = st.text_input("📧 CC Client Email (Optional):", key="deploy_client_email")

            if len(ready_tasks) > 1 and st.button(
                f"🚀 Deploy ALL {total_files} Files",
                type="primary",
                use_container_width=True,
                key="deploy_all_btn",
            ):
                sub_id = extract_id_from_url(sub_link)
                if not sub_id:
                    trigger_result_modal(
                        level="error",
                        title="❌ رابط مجلد التسليم غير صالح",
                        summary="يرجى لصق رابط مجلد Google Drive صحيح قبل التسليم النهائي.",
                    )
                else:
                    with st.spinner(f"Deploying {total_files} files via GAS Proxy..."):
                        success_files_count, deployed_names, deploy_errors = 0, [], []
                        for rt in ready_tasks:
                            try:
                                proxy_deploy_to_gas(
                                    rt.get("doc_id"),
                                    rt.get("doc_name"),
                                    rt.get("audio_link"),
                                    sub_id,
                                )
                                update_assignment_status(rt.get("doc_id"), STATUS_SUBMITTED)
                                success_files_count += 1
                                deployed_names.append(f"📄 [Final Arabic] {rt.get('doc_name')}")
                                if rt.get("audio_link"):
                                    success_files_count += 1
                                    deployed_names.append(f"🎙️ [Audio] {rt.get('doc_name')}.mp3")
                            except Exception as e:
                                deploy_errors.append(f"{rt.get('doc_name')}: {e}")

                        mail_sent, mail_errs = 0, []
                        if success_files_count > 0:
                            doc_list = "\n".join([f"- {n}" for n in deployed_names])
                            msg_body = f"Successfully deployed {success_files_count} deliverables:\n\n{doc_list}"
                            msgs = [{
                                "to": st.secrets.get("ADMIN_EMAIL", ""),
                                "subject": f"✅ Batch Deployed: {success_files_count} Deliverables",
                                "body": msg_body,
                            }]
                            if client_email.strip():
                                msgs.append({
                                    "to": client_email.strip(),
                                    "subject": f"New 12-Step Literature Available: {success_files_count} Deliverables",
                                    "body": msg_body,
                                })
                            mail_sent, mail_errs = send_bulk_system_emails(msgs)
                            clear_matrix_widget_keys()

                    details = list(deployed_names)
                    if mail_sent:
                        details.append(f"📧 **الإيميلات المرسلة:** {mail_sent}")
                    if deploy_errors:
                        details.extend([f"❌ **فشل تسليم:** {err}" for err in deploy_errors])
                    if mail_errs:
                        details.extend([f"⚠️ **تنبيه البريد:** {err}" for err in mail_errs])

                    if success_files_count == 0:
                        trigger_result_modal(
                            level="error",
                            title="❌ فشل التسليم النهائي الجماعي",
                            summary="لم يتم تسليم أي ملفات بنجاح.",
                            details=details,
                        )
                    elif deploy_errors or mail_errs:
                        trigger_result_modal(
                            level="warning",
                            title="📤 تقرير التسليم النهائي الجماعي",
                            summary=f"⚠️ تم تسليم {success_files_count} ملف مع وجود ملاحظات.",
                            details=details,
                        )
                    else:
                        trigger_result_modal(
                            level="success",
                            title="✅ تم التسليم النهائي الجماعي بنجاح",
                            summary=f"🚀 تم تسليم {success_files_count} ملف إلى مجلد العميل بنجاح!",
                            details=details,
                        )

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
                            trigger_result_modal(
                                level="error",
                                title="❌ رابط مجلد التسليم غير صالح",
                                summary="يرجى لصق رابط مجلد Google Drive صحيح قبل التسليم.",
                            )
                        else:
                            with st.spinner("Copying via GAS Proxy..."):
                                try:
                                    proxy_deploy_to_gas(
                                        rt.get("doc_id"),
                                        rt.get("doc_name"),
                                        rt.get("audio_link"),
                                        sub_id,
                                    )
                                    update_assignment_status(rt.get("doc_id"), STATUS_SUBMITTED)
                                    files_pushed = 2 if rt.get("audio_link") else 1
                                    msg_body = (
                                        f"Final deliverables for '{rt.get('doc_name')}' "
                                        f"({files_pushed} files) deployed to client folder."
                                    )
                                    msgs = [{
                                        "to": st.secrets.get("ADMIN_EMAIL", ""),
                                        "subject": f"✅ Deployed: {rt.get('doc_name')}",
                                        "body": msg_body,
                                    }]
                                    if client_email.strip():
                                        msgs.append({
                                            "to": client_email.strip(),
                                            "subject": f"New 12-Step Literature Available: {rt.get('doc_name')}",
                                            "body": msg_body,
                                        })
                                    mail_sent, mail_errs = send_bulk_system_emails(msgs)
                                    clear_matrix_widget_keys()
                                except Exception as e:
                                    trigger_result_modal(
                                        level="error",
                                        title="❌ فشل تسليم المقالة للعميل",
                                        summary=f"تعذّر نقل '{rt.get('doc_name')}': {e}",
                                    )
                                else:
                                    details = [
                                        f"📄 **المقالة:** {rt.get('doc_name')}",
                                        f"📦 **عدد الملفات المنسوخة:** {files_pushed}",
                                        f"📧 **الإيميلات المرسلة:** {mail_sent}",
                                    ]
                                    if mail_errs:
                                        details.extend([f"⚠️ **تنبيه البريد:** {err}" for err in mail_errs])
                                    trigger_result_modal(
                                        level="warning" if mail_errs else "success",
                                        title="📤 تم تسليم المقالة للعميل",
                                        summary=f"✅ تم تسليم '{rt.get('doc_name')}' ({files_pushed} ملف) إلى مجلد العميل بنجاح!",
                                        details=details,
                                    )

    # ---------------------------------------------------------
    # 3. ACTIVE TASK MATRIX (RTL VISUAL CARD-GRID)
    # ---------------------------------------------------------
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
        return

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

    c_trans_load = Counter(format_vol_name(t.get("translator"), vols) for t in active_tasks if t.get("translator"))
    c_rev_load = Counter(format_vol_name(t.get("reviewer"), vols) for t in active_tasks if t.get("reviewer"))
    c_rec_load = Counter(
        format_vol_name(t.get("recorder"), vols)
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

    cf1, cf_sort, cf2 = st.columns([2.6, 1.4, 1.4])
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
    sort_keys = list(_MATRIX_SORT_OPTIONS.keys())
    matrix_sort_mode = cf_sort.selectbox(
        "ترتيب المقالات:",
        options=sort_keys,
        index=0,
        format_func=lambda k: _MATRIX_SORT_OPTIONS[k],
        label_visibility="collapsed",
        key="pipeline_sort_mode",
    )
    srch = cf2.text_input(
        "🔍 بحث:",
        "",
        label_visibility="collapsed",
        placeholder="🔍 بحث باسم المقالة أو المتطوع...",
        key="pipeline_search_input",
    ).strip().lower()

    base_t_opts = [""] + [
        e
        for e, d in vols.items()
        if "translator" in d.get("role", "") and d.get("status", "").lower() == "active"
    ]
    base_r_opts = [""] + [
        e
        for e, d in vols.items()
        if "reviewer" in d.get("role", "") and d.get("status", "").lower() == "active"
    ]
    base_rec_opts = (
        [""]
        + [
            e
            for e, d in vols.items()
            if "recorder" in d.get("role", "") and d.get("status", "").lower() == "active"
        ]
        + ["SKIP_AUDIO"]
    )

    today_dt = datetime.today().date()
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
            blob = (
                f"{t.get('doc_name', '')} "
                f"{format_vol_name(t.get('translator'), vols)} "
                f"{format_vol_name(t.get('reviewer'), vols)} "
                f"{format_vol_name(t.get('recorder'), vols)} "
                f"{t.get('translator')} {t.get('reviewer')} {t.get('recorder')}"
            ).lower()
            if srch not in blob:
                continue
        filtered_tasks.append((t_idx, t))

    if not filtered_tasks:
        st.info("لا توجد مقالات مطابقة لهذا الفلتر.")
        return

    filtered_tasks.sort(key=lambda entry: _matrix_task_sort_key(entry, matrix_sort_mode, today_dt))
    now_ts = time.time()
    active_fps = st.session_state.setdefault("_mx_active_fp", {})
    drifted_docs = []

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

            # State-fingerprinted widget suffix prevents stale session dropdowns from reverting live Sheet updates
            row_fp = _row_state_fingerprint(
                cur_status, cur_t, cur_r, cur_rec, orig_t_date, orig_r_date, orig_rec_date
            )
            prev_fp = active_fps.get(uid)
            if prev_fp and prev_fp != row_fp:
                for pref in _MATRIX_KEY_PREFIXES:
                    st.session_state.pop(f"{pref}{uid}_{prev_fp}", None)
                drifted_docs.append(t.get("doc_name", "Untitled"))
            active_fps[uid] = row_fp
            w_uid = f"{uid}_{row_fp}"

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

            pills_html = build_stage_pill_html(cur_status)

            if is_live_locked and cur_phase in ("Translation", "Review"):
                locker_name = html_lib.escape(format_vol_name(sess_info.get("locked_by", ""), vols))
                pills_html += (
                    f"<span class='mx-pill' "
                    f"style='background:rgba(16,185,129,0.22);color:#A7F3D0;border:1px solid rgba(16,185,129,0.5);'>"
                    f"✍️ مفتوح الآن ({locker_name})</span>"
                )

            if cur_status != STATUS_REC_COMPLETED:
                pills_html += build_countdown_pill_html(active_due_dt, today_dt)

            if (
                cur_phase == "Translation"
                and sess_info
                and sess_info.get("mode") in ["Translator Mode", ""]
                and sess_info["draft_status"] == "ready"
            ):
                pills_html += "<span class='mx-pill' style='background:rgba(16,185,129,0.16);color:#6EE7B7;'>⚡ مسودة ترجمة جاهزة</span>"
            elif cur_phase == "Review" and sess_info and sess_info.get("mode") == "Reviewer Mode":
                if sess_info["draft_status"] == "ready":
                    pills_html += "<span class='mx-pill' style='background:rgba(56,189,248,0.18);color:#7DD3FC;'>⚡ مسودة تدقيق جاهزة</span>"
                elif sess_info["draft_status"] == "partial":
                    pills_html += f"<span class='mx-pill' style='background:rgba(245,158,11,0.2);color:#FCD34D;'>⚠️ تدقيق ناقص ({sess_info['done_count']}/{sess_info['total_count']})</span>"

            if doc_id_counts.get(d_id, 0) > 1:
                pills_html += f"<span class='mx-pill' style='background:rgba(245,158,11,0.28);color:#FDE68A;'>⚠️ صف مكرر #{row_num}</span>"

            art_num = extract_article_number(t.get("doc_name", ""))
            badge_label = f"المقالة {art_num}" if art_num is not None else f"مقالة #{disp_num}"

            with st.container(border=True):
                h_stage, h_title, h_lbl = st.columns([2.6, 5.2, 1.0])
                stage_options = ADMIN_STAGES if cur_status in ADMIN_STAGES else [cur_status] + ADMIN_STAGES
                new_s = h_stage.selectbox(
                    "المرحلة الإدارية",
                    stage_options,
                    index=stage_options.index(cur_status),
                    format_func=lambda s, cs=cur_status: format_stage_dropdown(s, cs),
                    key=f"mx_s_{w_uid}",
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
                    f"<div class='mx-article-num' style='background:{accent_color};'>{badge_label}</div>",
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
                        format_func=lambda x: format_vol_name(x, vols),
                        key=f"mx_rec_{w_uid}",
                        label_visibility="collapsed",
                    )
                with c_rev:
                    st.markdown(f"<div class='{rev_cls}'>{rev_lbl}</div>", unsafe_allow_html=True)
                    new_r = st.selectbox(
                        "المدقق",
                        row_r_opts,
                        index=row_r_opts.index(cur_r),
                        format_func=lambda x: format_vol_name(x, vols),
                        key=f"mx_r_{w_uid}",
                        label_visibility="collapsed",
                    )
                with c_tr:
                    st.markdown(f"<div class='{tr_cls}'>{tr_lbl}</div>", unsafe_allow_html=True)
                    new_t = st.selectbox(
                        "المترجم",
                        row_t_opts,
                        index=row_t_opts.index(cur_t),
                        format_func=lambda x: format_vol_name(x, vols) if x else "🤖 AI Bypass / غير معين",
                        key=f"mx_t_{w_uid}",
                        label_visibility="collapsed",
                    )
                with c_lbl_vol:
                    st.markdown(
                        "<div style='height:36px;'></div><div class='mx-row-label'>الخدم</div>",
                        unsafe_allow_html=True,
                    )

                d_rec, d_rev, d_tr, d_lbl_date = st.columns([2.6, 2.6, 2.6, 1.0])
                new_rec_date = d_rec.date_input(
                    "موعد التسجيل",
                    value=orig_rec_date,
                    key=f"mx_recdue_{w_uid}",
                    label_visibility="collapsed",
                )
                new_r_date = d_rev.date_input(
                    "موعد التدقيق",
                    value=orig_r_date,
                    key=f"mx_rdue_{w_uid}",
                    label_visibility="collapsed",
                )
                new_t_date = d_tr.date_input(
                    "موعد الترجمة",
                    value=orig_t_date,
                    key=f"mx_tdue_{w_uid}",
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

        save_bottom = st.form_submit_button(
            "💾 حفظ جميع التعديلات في المصفوفة",
            type="primary",
            use_container_width=True,
        )

    if drifted_docs:
        st.toast(
            f"🔄 تم تحديث {len(drifted_docs)} مقالة تلقائياً من Google Sheets دون استبدالها.",
            icon="🔄",
        )

    # Processing block intentionally placed OUTSIDE st.form(...) so dialogs trigger cleanly
    if save_top or save_bottom:
        changed_entries = []
        for entry in form_entries:
            t_orig = entry["task"]
            skip_audio = entry["new_rec"] == "SKIP_AUDIO"
            changed_fields = []
            if entry["new_s"] != t_orig.get("status", ""):
                changed_fields.append("status")
            if entry["new_t"] != t_orig.get("translator", ""):
                changed_fields.append("translator")
            if entry["new_r"] != t_orig.get("reviewer", ""):
                changed_fields.append("reviewer")
            if entry["new_rec"] != t_orig.get("recorder", ""):
                changed_fields.append("recorder")
            if entry["new_t_date"] != entry["orig_t_date"]:
                changed_fields.append("t_due")
            if entry["new_r_date"] != entry["orig_r_date"]:
                changed_fields.append("r_due")
            if (not skip_audio and entry["new_rec_date"] != entry["orig_rec_date"]) or (
                skip_audio and bool(t_orig.get("rec_due", ""))
            ):
                changed_fields.append("rec_due")

            if changed_fields:
                entry["changed_fields"] = changed_fields
                changed_entries.append(entry)

        if not changed_entries:
            trigger_result_modal(
                level="info",
                title="ℹ️ لا توجد تعديلات للحفظ",
                summary="لم يتم رصد أي تعديل جديد في مصفوفة المتابعة.",
            )
        else:
            start_live_operation(
                op_type="matrix_save",
                title=f"💾 حفظ تعديلات مصفوفة المتابعة ({len(changed_entries)} مقالة)",
                payload={
                    "changed_entries": changed_entries,
                    "send_auto_emails": send_auto_emails,
                    "vols": vols,
                },
                close_label="✅ إغلاق وتحديث المصفوفة",
            )

    # ---------------------------------------------------------
    # 4. SECONDARY QUICK ACTIONS (PRE-WARM REVIEW & UNLOCK)
    # ---------------------------------------------------------
    review_action_tasks = []
    for t_idx, t in filtered_tasks:
        d_id = t.get("doc_id")
        if get_phase_from_status(t.get("status", "")) == "Review":
            s_info = sessions_map.get(d_id)
            if not (s_info and s_info.get("mode") == "Reviewer Mode" and s_info.get("draft_status") == "ready"):
                is_part = bool(
                    s_info and s_info.get("mode") == "Reviewer Mode" and s_info.get("draft_status") == "partial"
                )
                review_action_tasks.append((t_idx, t, s_info, is_part))

    with st.expander(
        "🛠️ إجراءات متقدمة (تجهيز التدقيق بالذكاء الاصطناعي / فك أقفال الجلسات)",
        expanded=bool(review_action_tasks),
    ):
        if review_action_tasks:
            st.markdown("**⚡ مقالات في مرحلة التدقيق تحتاج تجهيزاً مسبقاً:**")
            for t_idx, t, s_info, is_part in review_action_tasks:
                d_id = t.get("doc_id")
                uid = f"{d_id}_{t.get('row_index', t_idx)}_{t_idx}"
                rc1, rc2 = st.columns([4, 1.4])
                rc1.markdown(f"📄 **{t.get('doc_name')}** — المدقق: `{format_vol_name(t.get('reviewer'), vols)}`")
                lbl = "🔄 إكمال التدقيق" if is_part else "⚡ تجهيز التدقيق"
                if rc2.button(lbl, key=f"prewarm_rev_{uid}", use_container_width=True):
                    start_live_operation(
                        op_type="ai_prewarm_review",
                        title=f"{lbl}: {t.get('doc_name')}",
                        payload={
                            "doc_id": d_id,
                            "doc_name": t.get("doc_name"),
                            "is_part": is_part,
                            "session_segments": list(s_info["segments"]) if s_info else None,
                            "session_mode": s_info.get("mode", "") if s_info else "",
                            "glossary_pairs": glossary_pairs_admin,
                        },
                        close_label="✅ إغلاق وتحديث المصفوفة",
                    )
            st.divider()

        st.markdown("**🔓 فك قفل جلسة مقالة معينة (مع الحفاظ على المسودة):**")
        u1, u2 = st.columns([4, 1.4])
        unlock_options = {
            f"{t.get('doc_name')} (Row {t.get('row_index')})": t.get("doc_id") for _, t in filtered_tasks
        }
        sel_unlock_lbl = u1.selectbox(
            "اختر المقالة لفك قفلها:",
            list(unlock_options.keys()),
            key="quick_unlock_sel",
            label_visibility="collapsed",
        )
        if u2.button("🔓 فك القفل الآن", key="quick_unlock_btn", use_container_width=True):
            admin_force_unlock(unlock_options[sel_unlock_lbl])
            trigger_result_modal(
                level="success",
                title="🔓 تم فك قفل الجلسة",
                summary=f"تم فك قفل الجلسة لـ '{sel_unlock_lbl}' مع الحفاظ الكامل على المسودة المحفوظة.",
            )
