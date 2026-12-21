import html as html_lib
import re

import streamlit as st

from ai_engine import (
    is_segment_complete,
    mirror_table_rows_to_text,
    run_reviewer_ai_pipeline,
    run_translator_ai_pipeline,
)
from services import (
    DOC_SEPARATOR,
    acquire_document_lock,
    apply_doc_profile_to_blocks,
    extract_text_from_drive,
    fetch_glossary_pairs,
    generate_cell_html_diff,
    generate_html_diff,
    get_doc_format_prefs,
    manage_document_lock,
    release_lock_keep_draft,
    save_draft_to_sheet,
)
from ui_modals import start_live_operation
from ui_shared import (
    build_block_type_badge_html,
    render_workspace_deadline_bar,
)


def _get_block_type(item) -> str:
    if isinstance(item, dict):
        return str(item.get("block_type") or "paragraph").strip().lower()
    return "paragraph"


def _sync_ui_widgets_to_state(file_id: str, app_mode: str):
    if st.session_state.get("processed_data"):
        for i, item in enumerate(st.session_state["processed_data"]):
            btype = _get_block_type(item)
            if btype == "table":
                src_rows = item.get("table_rows") or []
                u_rows = item.get("user_table_rows") or []
                num_rows = len(src_rows) if src_rows else len(u_rows)
                if num_rows > 0:
                    synced_rows = []
                    for r_idx in range(num_rows):
                        row_len = (
                            len(src_rows[r_idx])
                            if r_idx < len(src_rows)
                            else (len(u_rows[r_idx]) if r_idx < len(u_rows) else 0)
                        )
                        synced_row = []
                        for c_idx in range(row_len):
                            cell_key = f"edit_tbl_{file_id}_{i}_{r_idx}_{c_idx}"
                            if cell_key in st.session_state:
                                synced_row.append(str(st.session_state[cell_key]))
                            elif r_idx < len(u_rows) and c_idx < len(u_rows[r_idx]):
                                synced_row.append(str(u_rows[r_idx][c_idx]))
                            else:
                                synced_row.append("")
                        synced_rows.append(synced_row)
                    item["user_table_rows"] = synced_rows
                    item["user_arabic"] = mirror_table_rows_to_text(synced_rows)
            else:
                t_key = f"edit_{file_id}_{i}" if app_mode == "Translator Mode" else f"edit_ar_{file_id}_{i}"
                if t_key in st.session_state:
                    item["user_arabic"] = st.session_state[t_key]

            c_key = f"chk_{file_id}_{i}"
            if c_key in st.session_state:
                item["is_approved"] = st.session_state[c_key]


def _flush_and_save_draft(file_id: str, app_mode: str):
    _sync_ui_widgets_to_state(file_id, app_mode)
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


def _build_spoken_table_html(table_rows: list) -> str:
    """Converts an Arabic table into a shaded natural spoken-script card for Audio Recorders."""
    clean_rows = [
        [str(c or "").strip() for c in row]
        for row in (table_rows or [])
        if isinstance(row, list) and any(str(c or "").strip() for c in row)
    ]
    if not clean_rows:
        return ""

    items_html = []
    if len(clean_rows) >= 2 and len(clean_rows[0]) >= 2:
        headers = clean_rows[0]
        for data_row in clean_rows[1:]:
            lead = html_lib.escape(data_row[0]) if len(data_row) > 0 else ""
            parts = []
            for c_idx in range(1, len(data_row)):
                val = str(data_row[c_idx] or "").strip()
                if not val:
                    continue
                hdr = str(headers[c_idx] or "").strip() if c_idx < len(headers) else ""
                if hdr:
                    parts.append(f"في <strong>{html_lib.escape(hdr)}</strong>: {html_lib.escape(val)}")
                else:
                    parts.append(html_lib.escape(val))
            if lead and parts:
                sentence = f"بالنسبة لـ <strong>{lead}</strong>: " + "، بينما ".join(parts) + "."
            elif lead:
                sentence = f"<strong>{lead}</strong>."
            elif parts:
                sentence = "، ".join(parts) + "."
            else:
                continue
            items_html.append(f"<div class='rec-spoken-item'>{sentence}</div>")
    else:
        for row in clean_rows:
            line = " — ".join(html_lib.escape(c) for c in row if c)
            if line:
                items_html.append(f"<div class='rec-spoken-item'>{line}</div>")

    return (
        "<div class='rec-spoken-card'>"
        "<div class='rec-spoken-title'>🎙️ قراءة الجدول صوتياً</div>"
        + "".join(items_html)
        + "</div>"
    )


def _build_rtl_table_html(table_rows: list) -> str:
    """Renders an Arabic table cleanly in RTL for the Audio Recorder's original-table toggle."""
    clean_rows = [
        [str(c or "").strip() for c in row]
        for row in (table_rows or [])
        if isinstance(row, list) and any(str(c or "").strip() for c in row)
    ]
    if not clean_rows:
        return ""

    html_parts = ["<table class='rec-rtl-table'>"]
    for r_idx, row in enumerate(clean_rows):
        tag = "th" if r_idx == 0 else "td"
        cells_html = "".join(f"<{tag}>{html_lib.escape(c)}</{tag}>" for c in row)
        html_parts.append(f"<tr>{cells_html}</tr>")
    html_parts.append("</table>")
    return "".join(html_parts)


def _render_recorder_blocks_html(ar_blocks: list, table_view_mode: str) -> str:
    """Renders structured Arabic blocks safely (with html.escape) for the Recording Studio."""
    out = ["<div class='reading-mode'>"]
    in_list_tag = None

    def _close_list():
        nonlocal in_list_tag
        if in_list_tag:
            out.append(f"</{in_list_tag}>")
            in_list_tag = None

    for blk in ar_blocks:
        btype = _get_block_type(blk)
        if btype == "table":
            _close_list()
            t_rows = blk.get("table_rows") or []
            if table_view_mode == "table":
                out.append(_build_rtl_table_html(t_rows))
            else:
                out.append(_build_spoken_table_html(t_rows))
            continue

        safe_txt = html_lib.escape(str(blk.get("text", "")).strip())
        if not safe_txt:
            continue

        if btype == "bullet":
            if in_list_tag != "ul":
                _close_list()
                out.append("<ul>")
                in_list_tag = "ul"
            out.append(f"<li>{safe_txt}</li>")
        elif btype == "numbered":
            if in_list_tag != "ol":
                _close_list()
                out.append("<ol>")
                in_list_tag = "ol"
            out.append(f"<li>{safe_txt}</li>")
        else:
            _close_list()
            if btype == "title":
                out.append(f"<h1>{safe_txt}</h1>")
            elif btype == "heading_1":
                out.append(f"<h2>{safe_txt}</h2>")
            elif btype in ("heading_2", "heading_3"):
                out.append(f"<h3>{safe_txt}</h3>")
            else:
                out.append(f"<p>{safe_txt}</p>")

    _close_list()
    out.append("</div>")
    return "".join(out)


def _render_recorder_workspace(task: dict, file_id: str, app_mode: str):
    c1, c2 = st.columns([5, 1])
    with c1:
        st.markdown(f"## 🎙️ Recording Studio: `{task.get('doc_name')}`")
        render_workspace_deadline_bar(task, app_mode)
    if c2.button("⬅️ Back to Inbox", use_container_width=True, key="rec_back_btn"):
        st.session_state.update({
            "active_task": None,
            "source_file_id": None,
            "session_row_index": None,
            "app_mode": "Volunteer Dashboard",
        })
        st.rerun()

    st.markdown(f"[🔗 Open Original Document](https://docs.google.com/document/d/{file_id}/edit)")

    blocks = extract_text_from_drive(file_id) or []
    sep_idx = next(
        (idx for idx, b in enumerate(blocks) if DOC_SEPARATOR in str(b.get("text", ""))),
        None,
    )
    if sep_idx is not None:
        candidate_blocks = blocks[:sep_idx]
    else:
        candidate_blocks = blocks

    ar_blocks = []
    for b in candidate_blocks:
        if _get_block_type(b) == "table":
            has_ar_cell = any(
                re.search(r"[\u0600-\u06FF]", str(c or ""))
                for r in (b.get("table_rows") or [])
                for c in (r if isinstance(r, list) else [])
            )
            if has_ar_cell:
                ar_blocks.append(b)
        elif re.search(r"[\u0600-\u06FF]", str(b.get("text", ""))):
            ar_blocks.append(b)

    if not ar_blocks:
        st.error("⚠️ تنبيه: هذا الملف في Google Drive لا يحتوي على نص عربي بعد! يرجى إبلاغ المدير.")
        return

    reset_key = f"rec_reset_{file_id}"
    rec_gen = st.session_state.get(reset_key, 0)

    st.markdown("<div class='sticky-recorder'>", unsafe_allow_html=True)
    c_rec, c_up = st.columns(2)
    recorded_audio = c_rec.audio_input("🎙️ Record from mic:", key=f"mic_{file_id}_{rec_gen}")
    uploaded_audio = c_up.file_uploader(
        "📂 Upload audio (MP3/WAV/M4A):",
        type=["mp3", "wav", "m4a"],
        key=f"up_{file_id}_{rec_gen}",
    )
    final_audio = recorded_audio or uploaded_audio

    if final_audio:
        st.audio(final_audio)
        btn1, btn2 = st.columns([3, 1])
        with btn1:
            if st.button("🚀 Upload & Complete Task", type="primary", use_container_width=True, key="rec_upload_btn"):
                audio_bytes = final_audio.getvalue()
                audio_filename = getattr(final_audio, "name", None) or "recording.wav"
                if not audio_bytes:
                    st.error("❌ الملف الصوتي فارغ. يرجى إعادة التسجيل أو اختيار ملف صالح.")
                else:
                    start_live_operation(
                        op_type="recorder_upload",
                        title=f"🎙️ رفع التسجيل الصوتي: {task.get('doc_name')}",
                        payload={
                            "file_id": file_id,
                            "doc_name": task.get("doc_name"),
                            "parent_folder_id": st.session_state.get("active_task_parent_folder", ""),
                            "audio_filename": audio_filename,
                            "audio_bytes": audio_bytes,
                            "user_name": st.session_state.get("user_name", ""),
                        },
                        close_label="✅ العودة لقائمة المهام",
                        on_close_action="return_to_inbox",
                    )
        with btn2:
            with st.popover("🗑️ حذف التسجيل", use_container_width=True):
                st.warning("هل أنت متأكد من حذف هذا التسجيل؟")
                if st.button("نعم، احذف", type="primary", use_container_width=True, key="rec_confirm_del_btn"):
                    st.session_state[reset_key] = rec_gen + 1
                    st.rerun()

    st.markdown("</div>", unsafe_allow_html=True)
    st.divider()

    has_tables = any(_get_block_type(b) == "table" for b in ar_blocks)
    table_view_mode = "spoken"
    if has_tables:
        view_choice = st.radio(
            "طريقة عرض الجداول أثناء التسجيل:",
            ["🎙️ صيغة القراءة الصوتية", "📊 عرض الجدول الأصلي"],
            horizontal=True,
            key=f"rec_tbl_view_{file_id}",
        )
        table_view_mode = "table" if view_choice.startswith("📊") else "spoken"

    st.markdown(_render_recorder_blocks_html(ar_blocks, table_view_mode), unsafe_allow_html=True)


def _render_table_segment_card(item: dict, i: int, file_id: str, app_mode: str) -> bool:
    """
    Renders a table block inside one unified RTL row-by-row card (NO st.data_editor).
    Returns True if any cell value was modified.
    """
    seg_id = item.get("id", i + 1)
    src_rows = item.get("table_rows") or []
    u_rows = item.get("user_table_rows") or [["" for _ in r] for r in src_rows]
    orig_rows = item.get("original_table_rows") or []
    sugg_rows = item.get("suggested_table_rows") or []

    # Ensure u_rows matches src_rows dimensions safely
    if src_rows and (len(u_rows) != len(src_rows) or any(len(a) != len(s) for a, s in zip(u_rows, src_rows))):
        fitted = []
        for r_idx, s_row in enumerate(src_rows):
            cur_r = u_rows[r_idx] if r_idx < len(u_rows) and isinstance(u_rows[r_idx], list) else []
            fitted.append([str(cur_r[c_idx]) if c_idx < len(cur_r) else "" for c_idx in range(len(s_row))])
        u_rows = fitted
        item["user_table_rows"] = u_rows

    if app_mode == "Translator Mode":
        st.markdown(
            f"### 📊 Table — Segment {seg_id} {build_block_type_badge_html('table')}",
            unsafe_allow_html=True,
        )
        if item.get("glossary_notes") and item.get("glossary_notes") != "None":
            st.caption(f"💡 {item.get('glossary_notes')}")
    else:
        color = "🟢" if item.get("status") == "perfect" else ("🟡" if item.get("status") == "minor_edits" else "🔴")
        st.markdown(
            f"### 📊 Table — Segment {seg_id} | Status: {color} {item.get('status', 'minor_edits').upper()}",
            unsafe_allow_html=True,
        )
        if item.get("reasoning"):
            with st.expander("💡 Reasoning"):
                st.write(item.get("reasoning", ""))

    modified = False
    new_rows = []
    num_rows = len(src_rows) if src_rows else len(u_rows)

    for r_idx in range(num_rows):
        s_row = src_rows[r_idx] if r_idx < len(src_rows) else []
        a_row = u_rows[r_idx] if r_idx < len(u_rows) else []
        o_row = orig_rows[r_idx] if r_idx < len(orig_rows) else []
        sg_row = sugg_rows[r_idx] if r_idx < len(sugg_rows) else []

        if r_idx == 0:
            st.markdown("<div class='tbl-row-header'>🏷️ صف العناوين (Header Row)</div>", unsafe_allow_html=True)
        else:
            st.markdown(f"<div class='tbl-row-label'>الصف {r_idx}</div>", unsafe_allow_html=True)

        row_len = max(len(s_row), len(a_row))
        updated_row = []

        for c_idx in range(row_len):
            en_val = str(s_row[c_idx]) if c_idx < len(s_row) else ""
            ar_val = str(a_row[c_idx]) if c_idx < len(a_row) else ""
            col_hdr_en = str(src_rows[0][c_idx]) if (r_idx > 0 and src_rows and c_idx < len(src_rows[0])) else f"Col {c_idx + 1}"

            c_en, c_ar = st.columns([1.0, 1.35])
            with c_en:
                prefix_lbl = f"<strong>{html_lib.escape(col_hdr_en)}:</strong> " if r_idx > 0 else f"<strong>Header {c_idx + 1}:</strong> "
                st.markdown(
                    f"<div class='tbl-en-cell'>{prefix_lbl}{html_lib.escape(en_val)}</div>",
                    unsafe_allow_html=True,
                )
            with c_ar:
                if app_mode == "Reviewer Mode":
                    orig_c = str(o_row[c_idx]) if c_idx < len(o_row) else ""
                    sugg_c = str(sg_row[c_idx]) if c_idx < len(sg_row) else ""
                    cell_diff_html = generate_cell_html_diff(orig_c, sugg_c)
                    if cell_diff_html:
                        st.markdown(cell_diff_html, unsafe_allow_html=True)

                cell_key = f"edit_tbl_{file_id}_{i}_{r_idx}_{c_idx}"
                if len(en_val) > 65 or len(ar_val) > 65:
                    new_cell = st.text_area(
                        f"Cell {r_idx}-{c_idx}",
                        value=ar_val,
                        height=75,
                        key=cell_key,
                        label_visibility="collapsed",
                    )
                else:
                    new_cell = st.text_input(
                        f"Cell {r_idx}-{c_idx}",
                        value=ar_val,
                        key=cell_key,
                        label_visibility="collapsed",
                    )

                if new_cell != ar_val:
                    modified = True
                updated_row.append(new_cell)

        new_rows.append(updated_row)

    if modified:
        item["user_table_rows"] = new_rows
        item["user_arabic"] = mirror_table_rows_to_text(new_rows)
    elif not item.get("user_arabic") and new_rows:
        item["user_arabic"] = mirror_table_rows_to_text(new_rows)

    return modified


def _render_editor_workspace(task: dict, file_id: str, app_mode: str):
    glossary_pairs = fetch_glossary_pairs()
    c1, c2 = st.columns([3.5, 2.5])
    with c1:
        st.markdown(f"## 📝 Workspace: `{task.get('doc_name', 'Document')}`")
        render_workspace_deadline_bar(task, app_mode)
    with c2:
        b_col, s_col, g_col = st.columns([1, 1.1, 1.3])
        if b_col.button("⬅️ Back", use_container_width=True, key="ws_back_btn"):
            if st.session_state.get("processed_data") is not None and st.session_state.get("session_row_index"):
                _flush_and_save_draft(file_id, app_mode)
                release_lock_keep_draft(file_id, st.session_state.get("session_row_index"))
            st.session_state.update({
                "active_task": None,
                "source_file_id": None,
                "processed_data": None,
                "session_row_index": None,
                "review_unlocked": False,
                "app_mode": "Volunteer Dashboard",
            })
            st.rerun()
        if s_col.button("💾 Save Draft", use_container_width=True, key="ws_save_draft_btn"):
            if _flush_and_save_draft(file_id, app_mode):
                st.toast("Draft saved successfully!", icon="💾")
        if glossary_pairs:
            g_col.success(f"📖 {len(glossary_pairs)} terms")
        else:
            g_col.warning("⚠️ No Glossary")

    if st.session_state.get("processed_data") is None:
        lock = manage_document_lock(file_id, st.session_state.get("user_email"), expected_mode=app_mode)
        if lock["status"] == "blocked":
            st.error(f"🛑 **Locked:** by `{lock.get('locked_by')}`.")
            return
        elif lock["status"] == "recovered":
            st.session_state.update({"session_row_index": lock["row_index"], "processed_data": lock["data"]})
            acquire_document_lock(file_id, st.session_state.get("user_email"), lock["row_index"])
            st.success("⚡ مسودة الذكاء الاصطناعي جاهزة ومسترجعة فوراً — يمكنك البدء مباشرة.")
        elif lock["status"] == "clear":
            st.session_state["session_row_index"] = lock["row_index"]
            acquire_document_lock(file_id, st.session_state.get("user_email"), lock["row_index"])
            raw_paras = extract_text_from_drive(file_id)
            if not raw_paras:
                st.error("❌ تعذّر قراءة نص المقالة من Google Drive أو أن الملف فارغ.")
                return

            doc_prefs = get_doc_format_prefs(file_id)
            paras = apply_doc_profile_to_blocks(raw_paras, doc_prefs.get("doc_profile", "auto"))

            progress_bar = st.progress(0)
            live_status = st.empty()
            live_status.info("⏳ جاري معالجة المقالة عبر الذكاء الاصطناعي... يرجى الانتظار.")
            errs = []

            if app_mode == "Translator Mode":
                processed_results, _ = run_translator_ai_pipeline(
                    paras,
                    glossary_pairs,
                    on_batch_done=lambda cur, tot, m: (
                        progress_bar.progress(cur / max(tot, 1)),
                        live_status.info(f"⚡ المرحلة {cur}/{tot} ({m or 'جارٍ...'})..."),
                    ),
                    error_sink=errs,
                )
            else:
                processed_results = run_reviewer_ai_pipeline(
                    paras,
                    glossary_pairs,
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
                err_msg = (
                    errs[-1]
                    if errs
                    else "لم يتمكن محرك الذكاء الاصطناعي من تجهيز الفقرات (تحقق من مفاتيح GEMINI_API_KEYS)."
                )
                st.error(f"❌ تعذّرت معالجة المقالة: `{err_msg}`")
                return

            if any(re.search(r"[\u0600-\u06FF]", str(item.get("user_arabic", ""))) for item in processed_results):
                save_draft_to_sheet(
                    file_id,
                    st.session_state.get("user_email"),
                    st.session_state.get("session_row_index"),
                    processed_results,
                    mode=app_mode,
                )
            st.session_state["processed_data"] = processed_results
            st.rerun()

    processed_segments = st.session_state.get("processed_data") or []
    empty_segments_count = sum(1 for item in processed_segments if not is_segment_complete(item))
    if empty_segments_count > 0:
        err_detail = st.session_state.get("last_ai_error", "")
        st.warning(f"⚠️ توجد {empty_segments_count} فقرة/جدول لم تكتمل ترجمتها.")
        if err_detail:
            st.error(f"سبب توقف الذكاء الاصطناعي: `{err_detail}`")
        if st.button("🔄 إعادة توليد الفقرات الفارغة بالذكاء الاصطناعي", type="primary", key="ws_retry_empty_btn"):
            _sync_ui_widgets_to_state(file_id, app_mode)
            start_live_operation(
                op_type="workspace_ai_retry",
                title=f"🔄 إكمال العناصر الناقصة: {task.get('doc_name', 'Document')}",
                payload={
                    "file_id": file_id,
                    "app_mode": app_mode,
                    "segments": list(st.session_state.get("processed_data") or []),
                    "glossary_pairs": glossary_pairs,
                    "user_email": st.session_state.get("user_email", ""),
                    "session_row_index": st.session_state.get("session_row_index"),
                },
                close_label="✅ إغلاق وتحديث المحرر",
            )

    approved_count, finalized_blocks, state_modified = 0, [], False
    st.divider()

    for i, item in enumerate(processed_segments):
        seg_id = item.get("id", i + 1)
        btype = _get_block_type(item)
        badge_html = build_block_type_badge_html(btype)

        with st.container(border=True):
            if btype == "table":
                if _render_table_segment_card(item, i, file_id, app_mode):
                    state_modified = True
                chk_label = f"✅ Approve Table (Segment {seg_id})"
            else:
                area_height = 75 if btype in ("title", "heading_1", "heading_2", "heading_3") else 120
                if app_mode == "Translator Mode":
                    st.markdown(f"### Segment {seg_id} {badge_html}", unsafe_allow_html=True)
                    c_en, c_ar = st.columns(2)
                    c_en.info(item.get("english", ""))
                    if item.get("glossary_notes") and item.get("glossary_notes") != "None":
                        c_en.caption(f"💡 {item.get('glossary_notes')}")
                    final_text = c_ar.text_area(
                        "Final text",
                        value=item.get("user_arabic", ""),
                        height=area_height,
                        key=f"edit_{file_id}_{i}",
                        label_visibility="collapsed",
                    )
                    if final_text != item.get("user_arabic"):
                        item["user_arabic"] = final_text
                        state_modified = True
                else:
                    color = "🟢" if item.get("status") == "perfect" else ("🟡" if item.get("status") == "minor_edits" else "🔴")
                    st.markdown(
                        f"### Segment {seg_id} {badge_html} | Status: {color} {item.get('status', 'minor_edits').upper()}",
                        unsafe_allow_html=True,
                    )
                    c_en, c_ar = st.columns(2)
                    c_en.info(item.get("english", ""))
                    c_ar.markdown(
                        generate_html_diff(item.get("original_arabic", ""), item.get("suggested_arabic", "")),
                        unsafe_allow_html=True,
                    )
                    c_ar.expander("💡 Reasoning").write(item.get("reasoning", ""))
                    final_text = c_ar.text_area(
                        "Final Output",
                        value=item.get("user_arabic", ""),
                        height=area_height,
                        key=f"edit_ar_{file_id}_{i}",
                        label_visibility="collapsed",
                    )
                    if final_text != item.get("user_arabic"):
                        item["user_arabic"] = final_text
                        state_modified = True
                chk_label = f"✅ Approve Segment {seg_id}"

            chk = st.checkbox(
                chk_label,
                key=f"chk_{file_id}_{i}",
                value=item.get("is_approved", False),
            )
            if chk != item.get("is_approved"):
                item["is_approved"] = chk
                state_modified = True
            if chk:
                approved_count += 1
                block_payload = {
                    "block_type": btype,
                    "user_arabic": item.get("user_arabic", ""),
                }
                if btype == "table":
                    block_payload["table_rows"] = item.get("table_rows") or []
                    block_payload["user_table_rows"] = item.get("user_table_rows") or []
                    block_payload["has_merged_cells"] = bool(item.get("has_merged_cells", False))
                finalized_blocks.append(block_payload)

    if state_modified:
        save_draft_to_sheet(
            file_id,
            st.session_state.get("user_email"),
            st.session_state.get("session_row_index"),
            processed_segments,
            mode=app_mode,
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
                _sync_ui_widgets_to_state(file_id, app_mode)
                doc_prefs = get_doc_format_prefs(file_id)
                push_blocks = []
                for seg in st.session_state.get("processed_data") or []:
                    if seg.get("is_approved"):
                        bt = _get_block_type(seg)
                        bp = {
                            "block_type": bt,
                            "user_arabic": seg.get("user_arabic", ""),
                        }
                        if bt == "table":
                            bp["table_rows"] = seg.get("table_rows") or []
                            bp["user_table_rows"] = seg.get("user_table_rows") or []
                            bp["has_merged_cells"] = bool(seg.get("has_merged_cells", False))
                        push_blocks.append(bp)

                start_live_operation(
                    op_type="workspace_push",
                    title=f"🚀 تسليم المهمة: {task.get('doc_name', 'Document')}",
                    payload={
                        "file_id": file_id,
                        "task": task,
                        "app_mode": app_mode,
                        "finalized_paragraphs": push_blocks,
                        "table_output": doc_prefs.get("table_output", "native_table"),
                        "session_row_index": st.session_state.get("session_row_index"),
                    },
                    close_label="✅ العودة لقائمة المهام",
                    on_close_action="return_to_inbox",
                )


def render_active_workspace(app_mode: str, task: dict, file_id: str):
    if app_mode == "Recorder Mode":
        _render_recorder_workspace(task=task, file_id=file_id, app_mode=app_mode)
    else:
        _render_editor_workspace(task=task, file_id=file_id, app_mode=app_mode)
