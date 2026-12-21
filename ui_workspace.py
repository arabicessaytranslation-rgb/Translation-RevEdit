import re

import streamlit as st

from ai_engine import (
    is_segment_complete,
    retry_incomplete_segments,
    run_reviewer_ai_pipeline,
    run_translator_ai_pipeline,
)
from services import (
    acquire_document_lock,
    extract_text_from_drive,
    fetch_glossary_pairs,
    generate_html_diff,
    manage_document_lock,
    release_lock_keep_draft,
    save_draft_to_sheet,
)
from ui_modals import start_live_operation
from ui_shared import render_workspace_deadline_bar


def _sync_ui_widgets_to_state(file_id: str, app_mode: str):
    if st.session_state.get("processed_data"):
        for i, item in enumerate(st.session_state["processed_data"]):
            t_key = f"edit_{file_id}_{i}" if app_mode == "Translator Mode" else f"edit_ar_{file_id}_{i}"
            c_key = f"chk_{file_id}_{i}"
            if t_key in st.session_state:
                item["user_arabic"] = st.session_state[t_key]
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

    paras = extract_text_from_drive(file_id)
    ar_paras = [p.get("text", "") for p in (paras or []) if re.search(r"[\u0600-\u06FF]", p.get("text", ""))]
    if not ar_paras:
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
    st.markdown(f"<div class='reading-mode'>{'<br><br>'.join(ar_paras)}</div>", unsafe_allow_html=True)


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
            paras = extract_text_from_drive(file_id)
            if not paras:
                st.error("❌ تعذّر قراءة نص المقالة من Google Drive أو أن الملف فارغ.")
                return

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
        st.warning(f"⚠️ توجد {empty_segments_count} فقرة لم تكتمل ترجمتها.")
        if err_detail:
            st.error(f"سبب توقف الذكاء الاصطناعي: `{err_detail}`")
        if st.button("🔄 إعادة توليد الفقرات الفارغة بالذكاء الاصطناعي", type="primary", key="ws_retry_empty_btn"):
            with st.spinner("جاري إعادة معالجة الفقرات الفارغة..."):
                errs = []
                st.session_state["processed_data"] = retry_incomplete_segments(
                    processed_segments,
                    app_mode,
                    glossary_pairs,
                    error_sink=errs,
                )
                if errs:
                    st.session_state["last_ai_error"] = errs[-1]
                _flush_and_save_draft(file_id, app_mode)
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
                c_ar.markdown(
                    generate_html_diff(item.get("original_arabic", ""), item.get("suggested_arabic", "")),
                    unsafe_allow_html=True,
                )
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

            chk = st.checkbox(
                f"✅ Approve Segment {seg_id}",
                key=f"chk_{file_id}_{i}",
                value=item.get("is_approved", False),
            )
            if chk != item.get("is_approved"):
                item["is_approved"] = chk
                state_modified = True
            if chk:
                approved_count += 1
                finalized_paragraphs.append(final_text)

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
                start_live_operation(
                    op_type="workspace_push",
                    title=f"🚀 تسليم المهمة: {task.get('doc_name', 'Document')}",
                    payload={
                        "file_id": file_id,
                        "task": task,
                        "app_mode": app_mode,
                        "finalized_paragraphs": list(finalized_paragraphs),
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