from concurrent.futures import ThreadPoolExecutor
import gc
import inspect
import queue
import re
import time
import uuid

import streamlit as st

from ai_engine import (
    diagnose_alignment,
    import_existing_drive_translation,
    retry_incomplete_segments,
    run_reviewer_ai_pipeline,
    run_translator_ai_pipeline,
    summarize_segments,
)
from ai_providers import (
    get_active_pool_capacity,
    get_shortest_cooldown_seconds,
    has_any_active_ai_provider,
    refresh_provider_registry_from_secrets,
)
from services import (
    STATUS_REC_ASSIGNED,
    STATUS_REC_COMPLETED,
    STATUS_REC_PENDING,
    STATUS_REV_ASSIGNED,
    STATUS_TRANS_COMPLETED,
    apply_doc_profile_to_blocks,
    clear_all_caches,
    complete_recorder_assignment,
    ensure_session_row_for_admin,
    extract_text_from_drive,
    fetch_assignment_by_doc_id_live,
    fetch_assignments,
    fetch_volunteers,
    format_role_notification_email,
    get_doc_format_prefs,
    is_session_actively_locked,
    push_to_drive_clean,
    release_document_lock,
    save_draft_to_sheet,
    send_bulk_system_emails,
    send_system_email,
    transition_task_and_notify,
    update_assignment_status,
    upload_audio_to_drive,
    verify_drive_has_arabic,
)
from ui_shared import (
    clear_matrix_widget_keys,
    format_elapsed_ar,
    resolve_updated_due,
)


# ==========================================
# 1. STREAMLIT >= 1.38.0 COMPATIBLE DIALOG WRAPPER
# ==========================================
def safe_dialog(title: str, width: str = "large", dismissible: bool = False):
    """Passes only the st.dialog parameters supported by the installed Streamlit version."""
    params = inspect.signature(st.dialog).parameters
    kwargs = {}
    if "width" in params:
        kwargs["width"] = width
    if "dismissible" in params:
        kwargs["dismissible"] = dismissible
    return st.dialog(title, **kwargs)


class _MemoryAudioFile:
    """In-memory file adapter so audio bytes are never lost across dialog reruns."""

    def __init__(self, name: str, data: bytes):
        self.name = name or "recording.wav"
        self._data = data or b""

    def getvalue(self) -> bytes:
        return self._data


def _blocks_have_arabic_drive(blocks) -> bool:
    for p in blocks or []:
        if re.search(r"[\u0600-\u06FF]", str(p.get("text", ""))):
            return True
        if p.get("block_type") == "table":
            for row in p.get("table_rows") or []:
                for cell in row:
                    if re.search(r"[\u0600-\u06FF]", str(cell or "")):
                        return True
    return False


def _is_model_attribution(label: str) -> bool:
    """Distinguishes real '[Provider] model' labels from Arabic status messages."""
    s = str(label or "").strip()
    if not s:
        return False
    if s.startswith("[") or "➔" in s or s == "Imported from Drive":
        return True
    return not bool(re.search(r"[\u0600-\u06FF]", s))


def _format_cooldown_hint() -> str:
    cd = get_shortest_cooldown_seconds()
    if cd <= 0:
        return ""
    if cd >= 3600:
        return f"⏳ **أقرب إعادة فتح متوقعة للحصص:** حوالي {round(cd / 3600.0, 1)} ساعة"
    if cd >= 60:
        return f"⏳ **أقرب إعادة فتح متوقعة للحصص:** حوالي {max(1, (cd + 59) // 60)} دقيقة"
    return f"⏳ **أقرب إعادة فتح متوقعة للحصص:** {cd} ثانية"


def _refresh_workspace_widget_keys(file_id: str, app_mode: str, segments: list):
    """Refreshes paragraph (edit_*, edit_ar_*) and table cell (edit_tbl_*) widget keys after AI generation/retry."""
    prefix_tbl = f"edit_tbl_{file_id}_"
    for k in list(st.session_state.keys()):
        if k.startswith(prefix_tbl):
            del st.session_state[k]

    for i, item in enumerate(segments or []):
        btype = str(item.get("block_type") or "paragraph").strip().lower()
        t_key = f"edit_{file_id}_{i}" if app_mode == "Translator Mode" else f"edit_ar_{file_id}_{i}"
        if btype == "table":
            u_rows = item.get("user_table_rows") or []
            for r_idx, row in enumerate(u_rows):
                if isinstance(row, list):
                    for c_idx, cell_val in enumerate(row):
                        st.session_state[f"edit_tbl_{file_id}_{i}_{r_idx}_{c_idx}"] = str(cell_val or "")
        else:
            st.session_state[t_key] = str(item.get("user_arabic", "") or "")

        c_key = f"chk_{file_id}_{i}"
        if c_key in st.session_state:
            st.session_state[c_key] = bool(item.get("is_approved", False))


# ==========================================
# 2. MODAL TRIGGERING HELPERS
# ==========================================
def trigger_result_modal(
    level: str,
    title: str,
    summary: str,
    details=None,
    button_label: str = "✅ إغلاق",
    keep_dispatch_open=None,
    rerun: bool = True,
):
    """Queues a mandatory-close result dialog. Never call from inside an open live dialog."""
    st.session_state["active_live_op"] = None
    st.session_state["pending_result_modal"] = {
        "id": uuid.uuid4().hex,
        "level": level,
        "title": title,
        "summary": summary,
        "details": list(details) if details else [],
        "button_label": button_label,
        "keep_dispatch_open": keep_dispatch_open,
    }
    if rerun:
        st.rerun()


def start_live_operation(
    op_type: str,
    title: str,
    payload: dict,
    close_label: str = "✅ إغلاق وتحديث الواجهة",
    keep_dispatch_open=None,
    on_close_action: str = None,
):
    """Creates a run_id-guarded live operation and opens the live progress dialog on rerun."""
    st.session_state["pending_result_modal"] = None
    st.session_state["active_live_op"] = {
        "run_id": uuid.uuid4().hex,
        "op_type": op_type,
        "title": title,
        "payload": payload,
        "done": False,
        "result": None,
        "close_label": close_label,
        "keep_dispatch_open": keep_dispatch_open,
        "on_close_action": on_close_action,
    }
    st.rerun()


# ==========================================
# 3. LIVE OPERATION EXECUTORS (RUN-ONCE INSIDE DIALOG)
# ==========================================
def _execute_ai_batch_pretranslate(payload: dict) -> dict:
    # Main-thread secrets snapshot before spawning any worker threads (Mitigation #11)
    refresh_provider_registry_from_secrets()

    pending_items = payload.get("pending_items") or []
    glossary_pairs = payload.get("glossary_pairs") or []
    t0 = time.time()

    if not has_any_active_ai_provider():
        return {
            "ok": False,
            "level": "error",
            "headline": "❌ لا يوجد أي مزود ذكاء اصطناعي مفعّل في Streamlit Secrets (Gemini / Groq / Cloudflare).",
            "details": [],
            "elapsed": 0,
        }

    pool_cap = get_active_pool_capacity()
    prog = st.progress(0.0, text="⏳ جاري التهيئة وفحص المقالات...")
    live_info = st.empty()

    work_queue = []
    imported_docs = []
    skipped_locked = []
    failed_read = []
    completed_docs = []
    partial_articles = []
    used_models = []
    failover_notes = []
    last_err = ""

    def _add_model(m_lbl: str):
        if _is_model_attribution(m_lbl) and m_lbl not in used_models:
            used_models.append(m_lbl)

    with st.status("⚡ جاري تنفيذ الترجمة المسبقة الجماعية...", expanded=True) as status_box:
        total_pending = max(len(pending_items), 1)
        st.write(f"📖 **المرحلة 1:** قراءة وفحص {len(pending_items)} مقالة من Google Drive...")

        for idx, item in enumerate(pending_items, start=1):
            d_id = item["doc_id"]
            d_name = item["doc_name"]
            d_status = item.get("d_status", "empty")
            existing_segs = item.get("segments") or []

            prep_ratio = min(0.20 * (idx / total_pending), 0.20)
            prog.progress(
                prep_ratio,
                text=f"📖 فحص المقالة {idx}/{len(pending_items)}: {d_name} ({format_elapsed_ar(time.time() - t0)})",
            )
            live_info.info(f"🔍 فحص القفل والمحتوى للمقالة: **{d_name}** ({idx}/{len(pending_items)})")

            locked, who = is_session_actively_locked(d_id)
            if locked:
                skipped_locked.append(f"{d_name} ({who})")
                st.write(f"🔒 تم تخطي **{d_name}** (مفتوحة حالياً لدى `{who}`).")
                continue

            if d_status == "partial" and existing_segs:
                work_queue.append({
                    "kind": "retry",
                    "doc_id": d_id,
                    "doc_name": d_name,
                    "segments": list(existing_segs),
                })
            else:
                raw_paras = extract_text_from_drive(d_id, store_parent=False)
                if not raw_paras:
                    failed_read.append(d_name)
                    st.write(f"⚠️ تعذّرت قراءة **{d_name}** من Drive.")
                    continue
                prefs = get_doc_format_prefs(d_id)
                clean_pdf = prefs.get("clean_pdf_breaks", "auto")
                paras = apply_doc_profile_to_blocks(
                    raw_paras,
                    prefs.get("doc_profile", "auto"),
                    clean_pdf_breaks=clean_pdf,
                )
                if clean_pdf in ("auto", "on") and len(paras) < len(raw_paras):
                    st.write(
                        f"🧹 تم دمج الأسطر المكسورة (PDF) لـ **{d_name}**: "
                        f"`{len(raw_paras)}` ➔ `{len(paras)}` عنصر."
                    )

                if _blocks_have_arabic_drive(paras):
                    imported_segs = import_existing_drive_translation(paras, glossary_pairs)
                    row_idx, locked_by = ensure_session_row_for_admin(d_id)
                    if not locked_by and imported_segs:
                        save_draft_to_sheet(
                            d_id, "", row_idx, imported_segs, mode="Translator Mode", keep_unlocked=True
                        )
                        imported_docs.append(d_name)
                        st.write(f"📄 تم استيراد الترجمة الموجودة في Drive لـ **{d_name}**.")
                    elif locked_by:
                        skipped_locked.append(f"{d_name} ({locked_by})")
                else:
                    work_queue.append({
                        "kind": "full",
                        "doc_id": d_id,
                        "doc_name": d_name,
                        "paras": paras,
                    })

        if work_queue:
            prov_names = " + ".join(pool_cap.get("provider_names") or []) or "AI"
            max_w = min(max(pool_cap.get("total_keys", 1), 1), 3, len(work_queue))
            st.write(
                f"🚀 **المرحلة 2:** ترجمة {len(work_queue)} مقالة بالتوازي عبر {max_w} مسار "
                f"(المزودون النشطون: `{prov_names}` — {pool_cap.get('ready_buckets', 0)} قناة جاهزة)..."
            )
            event_queue = queue.Queue()

            # Thread-safe worker: NEVER calls st.* or accesses st.session_state or st.secrets
            def _article_worker(job):
                errs = []
                fovers = []
                d_name_local = job["doc_name"]
                if job["kind"] == "retry":
                    last_m = [""]

                    def _on_step(c, t, m):
                        if m:
                            last_m[0] = m
                        event_queue.put((d_name_local, c, t, m))

                    segs = retry_incomplete_segments(
                        job["segments"],
                        "Translator Mode",
                        glossary_pairs,
                        on_step_done=_on_step,
                        error_sink=errs,
                        failover_sink=fovers,
                    )
                    m_used = last_m[0]
                else:
                    segs, m_used = run_translator_ai_pipeline(
                        job["paras"],
                        glossary_pairs,
                        on_batch_done=lambda c, t, m: event_queue.put((d_name_local, c, t, m)),
                        error_sink=errs,
                        failover_sink=fovers,
                    )
                return job["doc_id"], d_name_local, segs, m_used, errs, fovers

            done_jobs = 0
            total_jobs = len(work_queue)
            with ThreadPoolExecutor(max_workers=max_w) as executor:
                pending_futs = {executor.submit(_article_worker, j): j for j in work_queue}
                while pending_futs:
                    while not event_queue.empty():
                        try:
                            b_doc, b_cur, b_tot, b_mod = event_queue.get_nowait()
                            if b_mod:
                                _add_model(b_mod)
                            elapsed_now = format_elapsed_ar(time.time() - t0)
                            live_info.info(
                                f"⚡ **المقالة الحالية:** {b_doc}  |  "
                                f"**المرحلة/الدفعة:** {b_cur}/{b_tot}  |  "
                                f"**النموذج:** `{b_mod or 'جارٍ...'}`  |  "
                                f"**الوقت المنقضي:** {elapsed_now}"
                            )
                        except queue.Empty:
                            break

                    finished_now = [f for f in pending_futs if f.done()]
                    for fut in finished_now:
                        job_meta = pending_futs.pop(fut)
                        done_jobs += 1
                        try:
                            d_id, d_name, segs, m_used, errs, fovers = fut.result()
                        except Exception as exc:
                            partial_articles.append(f"{job_meta['doc_name']} (خطأ تقني)")
                            last_err = str(exc)
                            st.write(f"❌ خطأ أثناء معالجة **{job_meta['doc_name']}**: {exc}")
                            prog.progress(0.20 + 0.80 * (done_jobs / total_jobs))
                            continue

                        if m_used:
                            _add_model(m_used)
                        for fn in fovers:
                            if fn not in failover_notes:
                                failover_notes.append(fn)
                        if errs:
                            last_err = errs[-1]

                        still_locked, who_locked = is_session_actively_locked(d_id)
                        st_tag, d_cnt, t_cnt = summarize_segments(segs)
                        if still_locked:
                            skipped_locked.append(f"{d_name} ({who_locked})")
                            st.write(f"🔒 تم فتح **{d_name}** لدى `{who_locked}` أثناء المعالجة — لم تُستبدل المسودة.")
                        else:
                            if d_cnt > 0:
                                row_idx, l_by = ensure_session_row_for_admin(d_id)
                                if not l_by:
                                    save_draft_to_sheet(
                                        d_id, "", row_idx, segs, mode="Translator Mode", keep_unlocked=True
                                    )
                            if st_tag == "ready":
                                completed_docs.append(f"{d_name} ({t_cnt} فقرة)")
                                st.write(f"✅ اكتملت وحُفظت: **{d_name}** ({t_cnt} فقرة) — `{m_used or '—'}`")
                            else:
                                partial_articles.append(f"{d_name} ({d_cnt}/{t_cnt})")
                                st.write(f"⚠️ ترجمة ناقصة لـ **{d_name}** ({d_cnt}/{t_cnt} فقرة)")

                        pct = 0.20 + 0.80 * (done_jobs / total_jobs)
                        prog.progress(
                            min(pct, 1.0),
                            text=f"✅ أُنجزت {done_jobs} / {total_jobs} مقالة ({format_elapsed_ar(time.time() - t0)})",
                        )

                    if pending_futs:
                        time.sleep(0.25)

        prog.progress(1.0, text=f"✅ اكتملت المعالجة في {format_elapsed_ar(time.time() - t0)}")
        live_info.empty()
        has_warnings = bool(partial_articles or skipped_locked or failed_read)
        status_box.update(
            label="⚠️ اكتملت المعالجة الجماعية مع بعض الملاحظات" if has_warnings else "✅ اكتملت الترجمة المسبقة الجماعية بنجاح!",
            state="complete",
            expanded=False,
        )

    elapsed = int(time.time() - t0)
    details = [
        f"⏱️ **الزمن الإجمالي:** {format_elapsed_ar(elapsed)}",
        f"🤖 **المزودون والنماذج المستخدمة:** `{', '.join(used_models) if used_models else '—'}`",
    ]
    if failover_notes:
        details.append("🔀 **التبديل التلقائي بين المزودين:** " + " | ".join(failover_notes[:3]))
    if completed_docs:
        details.append(f"✅ **المكتمل بالكامل ({len(completed_docs)}):** " + " ، ".join(completed_docs))
    if imported_docs:
        details.append(f"📄 **المستورد من Drive ({len(imported_docs)}):** " + " ، ".join(imported_docs))
    if partial_articles:
        details.append(f"⚠️ **الناقص ({len(partial_articles)}):** " + " ، ".join(partial_articles))
    if skipped_locked:
        details.append(f"🔒 **المقفل ({len(skipped_locked)}):** " + " ، ".join(skipped_locked))
    if failed_read:
        details.append(f"❌ **تعذّرت قراءته ({len(failed_read)}):** " + " ، ".join(failed_read))
    if last_err and (partial_articles or failed_read):
        details.append(f"🛠️ **آخر رسالة خطأ تقني:** `{last_err}`")
        cd_hint = _format_cooldown_hint()
        if cd_hint:
            details.append(cd_hint)

    if partial_articles or skipped_locked or failed_read:
        level = "warning"
        headline = f"⚠️ اكتملت المعالجة: {len(completed_docs)} مكتمل | {len(imported_docs)} مستورد | {len(partial_articles)} ناقص | {len(skipped_locked)} مقفل."
    elif completed_docs or imported_docs:
        level = "success"
        headline = f"✅ تمت معالجة {len(completed_docs) + len(imported_docs)} مقالة بنجاح في {format_elapsed_ar(elapsed)}!"
    else:
        level = "warning"
        headline = "ℹ️ لم تتم معالجة أي مقالات جديدة."

    return {
        "ok": level == "success",
        "level": level,
        "headline": headline,
        "details": details,
        "elapsed": elapsed,
    }


def _execute_ai_single_pretranslate(payload: dict) -> dict:
    refresh_provider_registry_from_secrets()
    d_id = payload["doc_id"]
    d_name = payload["doc_name"]
    glossary_pairs = payload.get("glossary_pairs") or []
    t0 = time.time()

    if not has_any_active_ai_provider():
        return {
            "ok": False,
            "level": "error",
            "headline": "❌ لا يوجد أي مزود ذكاء اصطناعي مفعّل في Streamlit Secrets.",
            "details": [],
        }

    prog = st.progress(0.05, text=f"🔍 فحص قفل المقالة: {d_name}...")
    live_info = st.empty()
    pdf_clean_note = ""

    with st.status(f"⚡ جاري ترجمة المقالة: {d_name}", expanded=True) as status_box:
        st.write("🔒 التحقق من قفل الجلسة في Google Sheets...")
        row_idx, locked_by = ensure_session_row_for_admin(d_id)
        if locked_by:
            prog.progress(1.0, text="⚠️ المقالة مقفلة حالياً")
            status_box.update(label="⚠️ المقالة قيد العمل حالياً", state="error", expanded=False)
            return {
                "ok": False,
                "level": "warning",
                "headline": f"⚠️ المقالة '{d_name}' مفتوحة حالياً لدى {locked_by}.",
                "details": ["لم يتم تعديل المسودة حفاظاً على عمل المتطوع الحالي."],
            }

        prog.progress(0.15, text=f"📖 قراءة نص المقالة من Drive: {d_name}...")
        st.write("📖 قراءة الفقرات والعناصر البنيوية من Google Drive...")
        raw_paras = extract_text_from_drive(d_id, store_parent=False)
        if not raw_paras:
            prog.progress(1.0, text="❌ تعذّرت القراءة")
            status_box.update(label="❌ تعذّرت قراءة الملف من Drive", state="error", expanded=False)
            return {
                "ok": False,
                "level": "error",
                "headline": f"❌ تعذّر قراءة '{d_name}' من Google Drive.",
                "details": ["تأكد من أن الملف ليس فارغاً وأن صلاحيات الحساب صالحة."],
            }

        prefs = get_doc_format_prefs(d_id)
        clean_pdf = prefs.get("clean_pdf_breaks", "auto")
        paras = apply_doc_profile_to_blocks(
            raw_paras,
            prefs.get("doc_profile", "auto"),
            clean_pdf_breaks=clean_pdf,
        )
        if clean_pdf in ("auto", "on") and len(paras) < len(raw_paras):
            pdf_clean_note = f"🧹 **تنظيف أسطر PDF:** تم دمج الأسطر المكسورة (`{len(raw_paras)}` ➔ `{len(paras)}` عنصر)."
            st.write(pdf_clean_note)

        st.write(f"🤖 بدء الترجمة المزدوجة (2-Pass Two-Brain) لـ {len(paras)} عنصر...")
        errs = []
        failovers = []
        used_models = []

        def _on_batch(cur, tot, m):
            if _is_model_attribution(m) and m not in used_models:
                used_models.append(m)
            ratio = 0.15 + 0.75 * (cur / max(tot, 1))
            elapsed_now = format_elapsed_ar(time.time() - t0)
            prog.progress(min(ratio, 0.90), text=f"⚡ {d_name} — المرحلة {cur}/{tot} ({elapsed_now})")
            live_info.info(
                f"⚡ **المقالة:** {d_name}  |  **المرحلة:** {cur}/{tot}  |  "
                f"**النموذج:** `{m or 'جارٍ...'}`  |  **الزمن المنقضي:** {elapsed_now}"
            )

        results, m_used = run_translator_ai_pipeline(
            paras,
            glossary_pairs,
            on_batch_done=_on_batch,
            error_sink=errs,
            failover_sink=failovers,
        )
        if _is_model_attribution(m_used) and m_used not in used_models:
            used_models.append(m_used)

        prog.progress(0.95, text="💾 حفظ المسودة في Google Sheets...")
        st.write("💾 حفظ المسودة المترجمة في قاعدة البيانات...")
        still_locked, who_locked = is_session_actively_locked(d_id)
        if still_locked:
            live_info.empty()
            status_box.update(label="⚠️ تم فتح المقالة أثناء الترجمة", state="error", expanded=False)
            return {
                "ok": False,
                "level": "warning",
                "headline": f"⚠️ فتح المتطوع ({who_locked}) المقالة أثناء الترجمة — تم إلغاء الحفظ حفاظاً على عمله.",
                "details": [],
            }

        st_tag, d_cnt, t_cnt = summarize_segments(results)
        if d_cnt > 0:
            save_draft_to_sheet(d_id, "", row_idx, results, mode="Translator Mode", keep_unlocked=True)

        elapsed = int(time.time() - t0)
        prog.progress(1.0, text=f"✅ انتهت العملية ({format_elapsed_ar(elapsed)})")
        live_info.empty()
        status_box.update(
            label="✅ اكتملت العملية بنجاح" if (m_used == "Imported from Drive" or st_tag == "ready") else "⚠️ اكتملت العملية مع فقرات ناقصة",
            state="complete",
            expanded=False,
        )

    details = [
        f"📄 **المقالة:** {d_name}",
        f"📊 **الفقرات المكتملة:** {d_cnt} من {t_cnt}",
        f"🤖 **المزود والنموذج:** `{m_used or (', '.join(used_models) if used_models else '—')}`",
        f"⏱️ **الزمن المستغرق:** {format_elapsed_ar(elapsed)}",
    ]
    if pdf_clean_note:
        details.insert(1, pdf_clean_note)
    if failovers:
        details.append("🔀 **التبديل التلقائي:** " + " | ".join(failovers[:3]))
    if errs and st_tag != "ready":
        details.append(f"🛠️ **آخر خطأ:** `{errs[-1]}`")
        cd_hint = _format_cooldown_hint()
        if cd_hint:
            details.append(cd_hint)

    if m_used == "Imported from Drive":
        return {
            "ok": True,
            "level": "success",
            "headline": f"📄 تم استيراد ترجمة '{d_name}' الموجودة مسبقاً في Drive ({t_cnt} فقرة).",
            "details": details,
        }
    if st_tag == "ready":
        return {
            "ok": True,
            "level": "success",
            "headline": f"✅ تمت ترجمة '{d_name}' بالكامل ({t_cnt} فقرة) في {format_elapsed_ar(elapsed)}!",
            "details": details,
        }
    return {
        "ok": False,
        "level": "warning",
        "headline": f"⚠️ اكتمل {d_cnt}/{t_cnt} فقرة من '{d_name}'. يمكنك الضغط على (🔄 إكمال الناقص) لاحقاً.",
        "details": details,
    }


def _execute_ai_single_retry(payload: dict) -> dict:
    refresh_provider_registry_from_secrets()
    d_id = payload["doc_id"]
    d_name = payload["doc_name"]
    segments = list(payload.get("segments") or [])
    glossary_pairs = payload.get("glossary_pairs") or []
    t0 = time.time()

    prog = st.progress(0.05, text=f"🔍 فحص قفل المقالة: {d_name}...")
    live_info = st.empty()

    with st.status(f"🔄 جاري إكمال الفقرات الناقصة: {d_name}", expanded=True) as status_box:
        row_idx, locked_by = ensure_session_row_for_admin(d_id)
        if locked_by:
            prog.progress(1.0, text="⚠️ المقالة مقفلة حالياً")
            status_box.update(label="⚠️ المقالة قيد العمل حالياً", state="error", expanded=False)
            return {
                "ok": False,
                "level": "warning",
                "headline": f"⚠️ المقالة '{d_name}' مفتوحة حالياً لدى {locked_by}.",
                "details": [],
            }

        errs = []
        failovers = []
        used_models = []
        st.write("🔄 إعادة ترجمة الفقرات الناقصة فقط...")

        def _on_step(cur, tot, m):
            if _is_model_attribution(m) and m not in used_models:
                used_models.append(m)
            ratio = 0.10 + 0.80 * (cur / max(tot, 1))
            elapsed_now = format_elapsed_ar(time.time() - t0)
            prog.progress(min(ratio, 0.90), text=f"🔄 إكمال الفقرة {cur}/{tot} ({elapsed_now})")
            live_info.info(
                f"🔄 **المقالة:** {d_name}  |  **الفقرة:** {cur}/{tot}  |  "
                f"**النموذج:** `{m or 'جارٍ...'}`  |  **الزمن المنقضي:** {elapsed_now}"
            )

        updated_segs = retry_incomplete_segments(
            segments,
            "Translator Mode",
            glossary_pairs,
            on_step_done=_on_step,
            error_sink=errs,
            failover_sink=failovers,
        )

        prog.progress(0.95, text="💾 حفظ التحديث في Google Sheets...")
        still_locked, who_locked = is_session_actively_locked(d_id)
        if still_locked:
            live_info.empty()
            status_box.update(label="⚠️ تم فتح المقالة أثناء الإكمال", state="error", expanded=False)
            return {
                "ok": False,
                "level": "warning",
                "headline": f"⚠️ فتح المتطوع ({who_locked}) المقالة أثناء الإكمال — تم إلغاء الحفظ.",
                "details": [],
            }

        st_tag, d_cnt, t_cnt = summarize_segments(updated_segs)
        if d_cnt > 0:
            save_draft_to_sheet(d_id, "", row_idx, updated_segs, mode="Translator Mode", keep_unlocked=True)

        elapsed = int(time.time() - t0)
        prog.progress(1.0, text=f"✅ انتهت العملية ({format_elapsed_ar(elapsed)})")
        live_info.empty()
        status_box.update(
            label="✅ اكتملت جميع الفقرات!" if st_tag == "ready" else "⚠️ ما زالت هناك فقرات ناقصة",
            state="complete",
            expanded=False,
        )

    details = [
        f"📄 **المقالة:** {d_name}",
        f"📊 **الفقرات المكتملة:** {d_cnt} من {t_cnt}",
        f"🤖 **المزودون والنماذج:** `{', '.join(used_models) if used_models else '—'}`",
        f"⏱️ **الزمن المستغرق:** {format_elapsed_ar(elapsed)}",
    ]
    if failovers:
        details.append("🔀 **التبديل التلقائي:** " + " | ".join(failovers[:3]))
    if errs and st_tag != "ready":
        details.append(f"🛠️ **آخر خطأ:** `{errs[-1]}`")
        cd_hint = _format_cooldown_hint()
        if cd_hint:
            details.append(cd_hint)

    if st_tag == "ready":
        return {
            "ok": True,
            "level": "success",
            "headline": f"✅ اكتملت ترجمة '{d_name}' بالكامل ({t_cnt} فقرة)!",
            "details": details,
        }
    return {
        "ok": False,
        "level": "warning",
        "headline": f"⚠️ بقي {t_cnt - d_cnt} فقرة ناقصة في '{d_name}'.",
        "details": details,
    }


def _execute_ai_prewarm_review(payload: dict) -> dict:
    refresh_provider_registry_from_secrets()
    d_id = payload["doc_id"]
    d_name = payload["doc_name"]
    is_part = bool(payload.get("is_part"))
    session_segments = payload.get("session_segments")
    session_mode = payload.get("session_mode", "")
    glossary_pairs = payload.get("glossary_pairs") or []
    t0 = time.time()

    prog = st.progress(0.05, text=f"🔍 فحص قفل المقالة: {d_name}...")
    live_info = st.empty()
    align_note = ""

    with st.status(f"⚡ تجهيز مسودة التدقيق: {d_name}", expanded=True) as status_box:
        row_idx, locked_by = ensure_session_row_for_admin(d_id)
        if locked_by:
            prog.progress(1.0, text="⚠️ المقالة مقفلة حالياً")
            status_box.update(label="⚠️ المقالة قيد العمل حالياً", state="error", expanded=False)
            return {
                "ok": False,
                "level": "warning",
                "headline": f"⚠️ المقالة '{d_name}' مفتوحة حالياً لدى {locked_by}.",
                "details": [],
            }

        errs = []
        failovers = []
        used_models = []

        def _on_prog(cur, tot, m):
            if _is_model_attribution(m) and m not in used_models:
                used_models.append(m)
            ratio = 0.15 + 0.75 * (cur / max(tot, 1))
            elapsed_now = format_elapsed_ar(time.time() - t0)
            if cur == 0:
                prog.progress(min(ratio, 0.90), text=f"⚡ {m or 'تحليل السياق...'} ({elapsed_now})")
                live_info.info(f"⚡ **المقالة:** {d_name}  |  **الحالة:** {m or 'تحليل السياق...'}  |  **الزمن المنقضي:** {elapsed_now}")
            else:
                prog.progress(min(ratio, 0.90), text=f"⚡ دفعة التدقيق {cur}/{tot} ({elapsed_now})")
                live_info.info(
                    f"⚡ **المقالة:** {d_name}  |  **الدفعة/الفقرة:** {cur}/{tot}  |  "
                    f"**النموذج:** `{m or 'جارٍ...'}`  |  **الزمن المنقضي:** {elapsed_now}"
                )

        if is_part and session_segments:
            st.write("🔄 استكمال الفقرات الناقصة في مسودة التدقيق...")
            rev_results = retry_incomplete_segments(
                list(session_segments),
                "Reviewer Mode",
                glossary_pairs,
                on_step_done=_on_prog,
                error_sink=errs,
                failover_sink=failovers,
            )
        else:
            prog.progress(0.12, text="📖 قراءة المقالة من Google Drive...")
            st.write("📖 قراءة النص والعناصر البنيوية من Google Drive...")
            raw_paras = extract_text_from_drive(d_id, store_parent=False)
            if not raw_paras:
                prog.progress(1.0, text="❌ تعذّرت القراءة")
                status_box.update(label="❌ تعذّرت قراءة الملف من Drive", state="error", expanded=False)
                return {
                    "ok": False,
                    "level": "error",
                    "headline": f"❌ تعذّر قراءة '{d_name}' من Google Drive.",
                    "details": [],
                }
            prefs = get_doc_format_prefs(d_id)
            paras = apply_doc_profile_to_blocks(
                raw_paras,
                prefs.get("doc_profile", "auto"),
                clean_pdf_breaks=prefs.get("clean_pdf_breaks", "auto"),
            )

            if _blocks_have_arabic_drive(paras):
                align_diag = diagnose_alignment(paras)
                if align_diag.get("warning_ar"):
                    align_note = f"🧭 **المحاذاة الذكية:** {align_diag['warning_ar']}"
                    st.write(align_note)

            st.write("🤖 تشغيل محرك التدقيق الذكي ومقارنة القاموس...")
            existing_trans = session_segments if session_mode == "Translator Mode" else None
            rev_results = run_reviewer_ai_pipeline(
                paras,
                glossary_pairs,
                existing_trans_segments=existing_trans,
                on_batch_done=_on_prog,
                error_sink=errs,
                failover_sink=failovers,
            )

        prog.progress(0.95, text="🔒 التحقق من القفل وحفظ المسودة...")
        still_locked, who_locked = is_session_actively_locked(d_id)
        if still_locked:
            live_info.empty()
            status_box.update(label="⚠️ فتح المتطوع المقالة أثناء التجهيز", state="error", expanded=False)
            return {
                "ok": False,
                "level": "warning",
                "headline": f"⚠️ فتح المتطوع ({who_locked}) المقالة أثناء التجهيز، تم التراجع حفاظاً على عمله.",
                "details": [],
            }

        st_tag, d_cnt, t_cnt = summarize_segments(rev_results)
        if d_cnt > 0:
            save_draft_to_sheet(d_id, "", row_idx, rev_results, mode="Reviewer Mode", keep_unlocked=True)

        elapsed = int(time.time() - t0)
        prog.progress(1.0, text=f"✅ انتهى التجهيز ({format_elapsed_ar(elapsed)})")
        live_info.empty()
        status_box.update(
            label="✅ مسودة التدقيق جاهزة!" if st_tag == "ready" else "⚠️ اكتمل التجهيز مع فقرات ناقصة",
            state="complete",
            expanded=False,
        )

    details = [
        f"📄 **المقالة:** {d_name}",
        f"📊 **الفقرات المدققة:** {d_cnt} من {t_cnt}",
        f"🤖 **المزودون والنماذج:** `{', '.join(used_models) if used_models else '—'}`",
        f"⏱️ **الزمن المستغرق:** {format_elapsed_ar(elapsed)}",
    ]
    if align_note:
        details.insert(1, align_note)
    if failovers:
        details.append("🔀 **التبديل التلقائي:** " + " | ".join(failovers[:3]))
    if errs and st_tag != "ready":
        details.append(f"🛠️ **آخر خطأ:** `{errs[-1]}`")
        cd_hint = _format_cooldown_hint()
        if cd_hint:
            details.append(cd_hint)

    if st_tag == "ready":
        return {
            "ok": True,
            "level": "success",
            "headline": f"✅ مسودة التدقيق جاهزة لـ '{d_name}' ({t_cnt} فقرة في {format_elapsed_ar(elapsed)})!",
            "details": details,
        }
    return {
        "ok": False,
        "level": "warning",
        "headline": f"⚠️ اكتمل {d_cnt}/{t_cnt} فقرة من التدقيق لـ '{d_name}'.",
        "details": details,
    }


def _execute_workspace_initial_ai(payload: dict) -> dict:
    """Live progress popup for initial AI translation (Translator Mode) or review (Reviewer Mode)."""
    refresh_provider_registry_from_secrets()
    file_id = payload["file_id"]
    doc_name = payload.get("doc_name", "Document")
    app_mode = payload["app_mode"]
    glossary_pairs = payload.get("glossary_pairs") or []
    user_email = payload.get("user_email", "")
    session_row_index = payload.get("session_row_index")
    pretranslated_segments = payload.get("pretranslated_segments")
    is_translator = app_mode == "Translator Mode"
    t0 = time.time()

    fail_key = f"init_ai_failed_{file_id}"
    st.session_state.pop(fail_key, None)

    prog = st.progress(0.05, text=f"📖 جاري قراءة المقالة من Google Drive: {doc_name}...")
    live_info = st.empty()
    errs = []
    failovers = []
    used_models = []
    extra_notes = []

    status_title = (
        f"⚡ جاري تجهيز الترجمة الأولية: {doc_name}"
        if is_translator
        else f"⚡ جاري تجهيز مسودة التدقيق: {doc_name}"
    )

    with st.status(status_title, expanded=True) as status_box:
        st.write("📖 قراءة النص والعناصر البنيوية من Google Drive...")
        raw_paras = extract_text_from_drive(file_id)
        if not raw_paras:
            err_msg = "تعذّر قراءة نص المقالة من Google Drive أو أن الملف فارغ."
            st.session_state[fail_key] = err_msg
            prog.progress(1.0, text="❌ تعذّرت قراءة الملف")
            live_info.empty()
            status_box.update(label="❌ تعذّرت قراءة الملف من Drive", state="error", expanded=False)
            return {
                "ok": False,
                "level": "error",
                "headline": f"❌ {err_msg}",
                "details": ["تأكد من أن الملف غير فارغ ثم أعد المحاولة."],
            }

        doc_prefs = get_doc_format_prefs(file_id)
        clean_pdf = doc_prefs.get("clean_pdf_breaks", "auto")
        paras = apply_doc_profile_to_blocks(
            raw_paras,
            doc_prefs.get("doc_profile", "auto"),
            clean_pdf_breaks=clean_pdf,
        )
        if clean_pdf in ("auto", "on") and len(paras) < len(raw_paras):
            note_pdf = f"🧹 **تنظيف أسطر PDF:** تم دمج الأسطر المكسورة (`{len(raw_paras)}` ➔ `{len(paras)}` عنصر)."
            extra_notes.append(note_pdf)
            st.write(note_pdf)

        if not is_translator and _blocks_have_arabic_drive(paras):
            align_diag = diagnose_alignment(paras)
            if align_diag.get("warning_ar"):
                note_align = f"🧭 **المحاذاة الذكية:** {align_diag['warning_ar']}"
                extra_notes.append(note_align)
                st.write(note_align)

        prog.progress(0.15, text=f"🤖 بدء المعالجة بالذكاء الاصطناعي ({len(paras)} عنصر)...")

        if is_translator:
            st.write(f"🤖 تشغيل محرك الترجمة المزدوجة (2-Pass Two-Brain) لـ {len(paras)} عنصر...")
        else:
            st.write(f"🤖 تشغيل محرك التدقيق الذكي ومقارنة القاموس لـ {len(paras)} عنصر...")

        def _on_batch(cur, tot, m):
            if _is_model_attribution(m) and m not in used_models:
                used_models.append(m)
            ratio = 0.15 + 0.78 * (cur / max(tot, 1))
            elapsed_now = format_elapsed_ar(time.time() - t0)
            step_lbl = "المرحلة" if is_translator else "دفعة التدقيق"
            if cur == 0:
                prog.progress(min(ratio, 0.93), text=f"⚡ {m or 'تحليل السياق...'} ({elapsed_now})")
                live_info.info(
                    f"⚡ **المقالة:** {doc_name}  |  **الحالة:** {m or 'تحليل السياق...'}  |  "
                    f"**الزمن المنقضي:** {elapsed_now}"
                )
            else:
                prog.progress(min(ratio, 0.93), text=f"⚡ {step_lbl} {cur}/{tot} ({elapsed_now})")
                live_info.info(
                    f"⚡ **المقالة:** {doc_name}  |  **{step_lbl}:** {cur}/{tot}  |  "
                    f"**النموذج:** `{m or 'جارٍ...'}`  |  **الزمن المنقضي:** {elapsed_now}"
                )

        if is_translator:
            processed_results, m_used = run_translator_ai_pipeline(
                paras,
                glossary_pairs,
                on_batch_done=_on_batch,
                error_sink=errs,
                failover_sink=failovers,
            )
            if _is_model_attribution(m_used) and m_used not in used_models:
                used_models.append(m_used)
        else:
            processed_results = run_reviewer_ai_pipeline(
                paras,
                glossary_pairs,
                existing_trans_segments=pretranslated_segments,
                on_batch_done=_on_batch,
                error_sink=errs,
                failover_sink=failovers,
            )
            m_used = ""

        if errs:
            st.session_state["last_ai_error"] = errs[-1]

        if not processed_results:
            err_msg = (
                errs[-1]
                if errs
                else "لم يتمكن محرك الذكاء الاصطناعي من تجهيز الفقرات (تحقق من إعدادات المزودين في Streamlit Secrets)."
            )
            st.session_state[fail_key] = err_msg
            prog.progress(1.0, text="❌ تعذّرت المعالجة")
            live_info.empty()
            status_box.update(label="❌ تعذّرت معالجة المقالة", state="error", expanded=False)
            return {
                "ok": False,
                "level": "error",
                "headline": f"❌ تعذّرت معالجة '{doc_name}': {err_msg}",
                "details": ["يمكنك إغلاق النافذة والضغط على زر إعادة المحاولة."],
            }

        prog.progress(0.96, text="💾 حفظ المسودة الأولية في Google Sheets...")
        st.write("💾 حفظ المسودة وتجهيز مساحة العمل...")
        if session_row_index and any(
            re.search(r"[\u0600-\u06FF]", str(item.get("user_arabic", ""))) for item in processed_results
        ):
            save_draft_to_sheet(
                file_id,
                user_email,
                session_row_index,
                processed_results,
                mode=app_mode,
            )

        st.session_state["processed_data"] = processed_results
        _refresh_workspace_widget_keys(file_id, app_mode, processed_results)

        st_tag, d_cnt, t_cnt = summarize_segments(processed_results)
        elapsed = int(time.time() - t0)
        prog.progress(1.0, text=f"✅ اكتمل التجهيز ({format_elapsed_ar(elapsed)})")
        live_info.empty()
        status_box.update(
            label="✅ مساحة العمل جاهزة!" if st_tag == "ready" else "⚠️ اكتمل التجهيز مع بعض العناصر الناقصة",
            state="complete",
            expanded=False,
        )

    details = [
        f"📄 **المقالة:** {doc_name}",
        *extra_notes,
        f"📊 **العناصر الجاهزة:** {d_cnt} من {t_cnt}",
        f"🤖 **المزودون والنماذج:** `{', '.join(used_models) if used_models else '—'}`",
        f"⏱️ **الزمن المستغرق:** {format_elapsed_ar(elapsed)}",
    ]
    if failovers:
        details.append("🔀 **التبديل التلقائي:** " + " | ".join(failovers[:3]))
    if errs and st_tag != "ready":
        details.append(f"🛠️ **آخر خطأ:** `{errs[-1]}`")
        cd_hint = _format_cooldown_hint()
        if cd_hint:
            details.append(cd_hint)

    if m_used == "Imported from Drive":
        return {
            "ok": True,
            "level": "success",
            "headline": f"📄 تم استيراد الترجمة الموجودة مسبقاً في Drive لـ '{doc_name}' ({t_cnt} عنصر).",
            "details": details,
        }
    if st_tag == "ready":
        action_done = "الترجمة الأولية" if is_translator else "مسودة التدقيق"
        return {
            "ok": True,
            "level": "success",
            "headline": f"✅ تم تجهيز {action_done} بالكامل ({t_cnt} عنصر) في {format_elapsed_ar(elapsed)}!",
            "details": details,
        }
    return {
        "ok": True,
        "level": "warning",
        "headline": f"⚠️ اكتمل {d_cnt} من {t_cnt} عنصر. يمكنك إكمال الباقي بزر إعادة التوليد داخل المحرر.",
        "details": details,
    }


def _execute_workspace_ai_retry(payload: dict) -> dict:
    """Live retry modal for Translator/Reviewer workspace, refreshing both paragraph & table widget keys."""
    refresh_provider_registry_from_secrets()
    file_id = payload["file_id"]
    app_mode = payload["app_mode"]
    segments = list(payload.get("segments") or [])
    glossary_pairs = payload.get("glossary_pairs") or []
    user_email = payload.get("user_email", "")
    session_row_index = payload.get("session_row_index")
    t0 = time.time()

    prog = st.progress(0.05, text="🔄 جاري فحص الفقرات والجداول الناقصة...")
    live_info = st.empty()
    errs = []
    failovers = []
    used_models = []

    with st.status("🔄 جاري إعادة توليد العناصر الناقصة بالذكاء الاصطناعي...", expanded=True) as status_box:
        def _on_step(cur, tot, m):
            if _is_model_attribution(m) and m not in used_models:
                used_models.append(m)
            ratio = 0.10 + 0.80 * (cur / max(tot, 1))
            elapsed_now = format_elapsed_ar(time.time() - t0)
            prog.progress(min(ratio, 0.90), text=f"🔄 معالجة العنصر {cur}/{tot} ({elapsed_now})")
            live_info.info(
                f"🔄 **العنصر:** {cur}/{tot}  |  **النموذج:** `{m or 'جارٍ...'}`  |  "
                f"**الزمن المنقضي:** {elapsed_now}"
            )

        updated_segs = retry_incomplete_segments(
            segments,
            app_mode,
            glossary_pairs,
            on_step_done=_on_step,
            error_sink=errs,
            failover_sink=failovers,
        )

        prog.progress(0.95, text="💾 حفظ المسودة وتحديث الحقول...")
        st.session_state["processed_data"] = updated_segs
        if errs:
            st.session_state["last_ai_error"] = errs[-1]
        _refresh_workspace_widget_keys(file_id, app_mode, updated_segs)

        if session_row_index:
            save_draft_to_sheet(file_id, user_email, session_row_index, updated_segs, mode=app_mode)

        st_tag, d_cnt, t_cnt = summarize_segments(updated_segs)
        elapsed = int(time.time() - t0)
        prog.progress(1.0, text=f"✅ اكتملت المحاولة ({format_elapsed_ar(elapsed)})")
        live_info.empty()
        status_box.update(
            label="✅ اكتملت جميع العناصر!" if st_tag == "ready" else "⚠️ ما زالت بعض العناصر ناقصة",
            state="complete",
            expanded=False,
        )

    details = [
        f"📊 **العناصر المكتملة:** {d_cnt} من {t_cnt}",
        f"🤖 **المزودون والنماذج:** `{', '.join(used_models) if used_models else '—'}`",
        f"⏱️ **الزمن المستغرق:** {format_elapsed_ar(elapsed)}",
    ]
    if failovers:
        details.append("🔀 **التبديل التلقائي:** " + " | ".join(failovers[:3]))
    if errs and st_tag != "ready":
        details.append(f"🛠️ **آخر خطأ:** `{errs[-1]}`")
        cd_hint = _format_cooldown_hint()
        if cd_hint:
            details.append(cd_hint)

    if st_tag == "ready":
        return {
            "ok": True,
            "level": "success",
            "headline": f"✅ تم إكمال جميع العناصر الناقصة بنجاح ({t_cnt} عنصر)!",
            "details": details,
        }
    return {
        "ok": False,
        "level": "warning",
        "headline": f"⚠️ اكتمل {d_cnt} من {t_cnt} عنصر. يمكنك إعادة المحاولة أو تعديل المتبقي يدوياً.",
        "details": details,
    }


def _execute_matrix_save(payload: dict) -> dict:
    changed_entries = payload.get("changed_entries") or []
    send_auto_emails = bool(payload.get("send_auto_emails", True))
    vols = payload.get("vols") or {}
    t0 = time.time()

    total_steps = len(changed_entries) + 2
    prog = st.progress(0.0, text="⏳ بدء حفظ تعديلات المصفوفة...")
    live_info = st.empty()

    updated_names = []
    preserved_notes = []
    save_errors = []
    matrix_email_outbox = []
    total_emails_sent = 0
    mail_errs = []

    with st.status(f"💾 جاري حفظ تعديلات {len(changed_entries)} مقالة...", expanded=True) as status_box:
        for idx, entry in enumerate(changed_entries, start=1):
            t_orig = entry["task"]
            d_id = t_orig.get("doc_id")
            doc_name = t_orig.get("doc_name", "Untitled")
            changed_fields = set(entry.get("changed_fields") or [])

            prog.progress(
                idx / total_steps,
                text=f"📝 تحديث Google Sheets ({idx}/{len(changed_entries)}): {doc_name}",
            )
            live_info.info(f"📝 جاري حفظ تعديلات المقالة **{idx}/{len(changed_entries)}**: {doc_name}")

            # Re-fetch the live row right before writing so only explicitly edited fields are applied
            live_row = fetch_assignment_by_doc_id_live(d_id, row_index=t_orig.get("row_index"))
            base_task = live_row if live_row else t_orig

            if changed_fields:
                eff_s = entry["new_s"] if "status" in changed_fields else base_task.get("status", "")
                eff_t = entry["new_t"] if "translator" in changed_fields else base_task.get("translator", "")
                eff_r = entry["new_r"] if "reviewer" in changed_fields else base_task.get("reviewer", "")
                eff_rec = entry["new_rec"] if "recorder" in changed_fields else base_task.get("recorder", "")
                skip_audio = eff_rec == "SKIP_AUDIO"

                final_t_due = (
                    resolve_updated_due(entry["new_t_date"], entry["orig_t_date"], base_task.get("t_due", ""))
                    if "t_due" in changed_fields
                    else base_task.get("t_due", "")
                )
                final_r_due = (
                    resolve_updated_due(entry["new_r_date"], entry["orig_r_date"], base_task.get("r_due", ""))
                    if "r_due" in changed_fields
                    else base_task.get("r_due", "")
                )
                if skip_audio:
                    final_rec_due = ""
                elif "rec_due" in changed_fields:
                    final_rec_due = resolve_updated_due(
                        entry["new_rec_date"], entry["orig_rec_date"], base_task.get("rec_due", "")
                    )
                else:
                    final_rec_due = base_task.get("rec_due", "")

                if (
                    live_row
                    and "status" not in changed_fields
                    and live_row.get("status", "") != t_orig.get("status", "")
                ):
                    note = f"{doc_name} (أُبقيت الحالة المحدّثة: {live_row.get('status', '')})"
                    preserved_notes.append(note)
                    st.write(f"🛡️ تم الحفاظ على أحدث حالة من الشيت لـ **{doc_name}**: `{live_row.get('status', '')}`")
            else:
                eff_s = entry["new_s"]
                eff_t = entry["new_t"]
                eff_r = entry["new_r"]
                eff_rec = entry["new_rec"]
                skip_audio = eff_rec == "SKIP_AUDIO"
                final_t_due = resolve_updated_due(entry["new_t_date"], entry["orig_t_date"], base_task.get("t_due", ""))
                final_r_due = resolve_updated_due(entry["new_r_date"], entry["orig_r_date"], base_task.get("r_due", ""))
                final_rec_due = (
                    ""
                    if skip_audio
                    else resolve_updated_due(entry["new_rec_date"], entry["orig_rec_date"], base_task.get("rec_due", ""))
                )

            try:
                transition_task_and_notify(
                    task=base_task,
                    new_t=eff_t,
                    new_r=eff_r,
                    new_rec=eff_rec,
                    new_s=eff_s,
                    new_t_due=final_t_due,
                    new_r_due=final_r_due,
                    new_rec_due=final_rec_due,
                    skip_audio=skip_audio,
                    vols=vols,
                    send_emails=send_auto_emails,
                    email_outbox=matrix_email_outbox,
                )
                updated_names.append(doc_name)
                st.write(f"✅ تم تحديث: **{doc_name}**")
            except Exception as row_err:
                save_errors.append(f"{doc_name}: {row_err}")
                st.write(f"❌ تعذّر تحديث **{doc_name}**: {row_err}")

        prog.progress(
            (len(changed_entries) + 1) / total_steps,
            text=f"📧 إرسال الإشعارات البريدية ({len(matrix_email_outbox)} إيميل)...",
        )
        if send_auto_emails and matrix_email_outbox:
            live_info.info(f"📧 جاري إرسال {len(matrix_email_outbox)} إيميل عبر اتصال SMTP الموحد...")
            total_emails_sent, mail_errs = send_bulk_system_emails(matrix_email_outbox)
            st.write(f"📧 تم إرسال **{total_emails_sent}** إيميل.")
        else:
            st.write("📧 لا توجد إيميلات مطلوبة للإرسال.")

        prog.progress(1.0, text="🧹 تفريغ الكاش وتحديث المصفوفة...")
        live_info.info("🧹 جاري تفريغ الكاش وتحديث بيانات المصفوفة...")
        if updated_names:
            clear_all_caches()
            clear_matrix_widget_keys()
            st.session_state.pop("_mx_active_fp", None)
        st.write("🧹 تم تحديث الكاش.")

        live_info.empty()
        has_issue = bool(save_errors or mail_errs)
        status_box.update(
            label="⚠️ اكتمل الحفظ مع بعض الملاحظات" if has_issue else "✅ تم حفظ جميع تعديلات المصفوفة بنجاح!",
            state="complete",
            expanded=False,
        )

    elapsed = int(time.time() - t0)
    details = [
        f"⏱️ **الزمن المستغرق:** {format_elapsed_ar(elapsed)}",
        f"📧 **الإيميلات المرسلة:** {total_emails_sent}",
    ]
    if updated_names:
        details.append(f"✅ **المقالات المعدّلة ({len(updated_names)}):** " + " ، ".join(updated_names))
    if preserved_notes:
        details.append("🛡️ **حماية من الاستبدال المتزامن:** " + " ، ".join(preserved_notes))
    if save_errors:
        details.append("❌ **أخطاء الحفظ:** " + " | ".join(save_errors))
    if mail_errs:
        details.append("⚠️ **تنبيهات البريد:** " + " | ".join(mail_errs))

    if save_errors or mail_errs:
        level = "warning"
        headline = f"⚠️ تم تحديث {len(updated_names)} مقالة (أُرسل {total_emails_sent} إيميل) مع وجود تنبيهات."
    else:
        level = "success"
        mail_note = f" وإرسال {total_emails_sent} إيميل" if total_emails_sent else ""
        headline = f"✅ تم تحديث {len(updated_names)} مقالة بنجاح{mail_note}!"

    return {
        "ok": not save_errors,
        "level": level,
        "headline": headline,
        "details": details,
    }


def _execute_workspace_push(payload: dict) -> dict:
    file_id = payload["file_id"]
    task = payload["task"]
    app_mode = payload["app_mode"]
    finalized_paragraphs = payload.get("finalized_paragraphs") or []
    session_row_index = payload.get("session_row_index")
    table_output = payload.get("table_output") or get_doc_format_prefs(file_id).get("table_output", "native_table")
    doc_name = task.get("doc_name", "Document")
    t0 = time.time()

    prog = st.progress(0.05, text="1/4 📤 جاري رفع النص العربي المنسّق إلى Google Drive...")
    live_info = st.empty()

    with st.status(f"🚀 جاري تسليم المهمة: {doc_name}", expanded=True) as status_box:
        live_info.info("📤 **الخطوة 1 من 4:** رفع النص العربي المعتمد بالتنسيق الأصلي (RTL) إلى مستند Google Drive...")
        st.write("1️⃣ رفع النص والتنسيقات إلى Google Drive...")
        success, push_info = push_to_drive_clean(
            file_id, finalized_paragraphs, table_output=table_output
        )
        if not success:
            prog.progress(0.25, text="❌ فشل الرفع إلى Drive")
            live_info.empty()
            status_box.update(label="❌ فشل الرفع إلى Google Drive", state="error", expanded=False)
            return {
                "ok": False,
                "level": "error",
                "headline": f"❌ فشل رفع الترجمة إلى Google Drive: {push_info}",
                "details": ["مسودتك محفوظة بالكامل — يمكنك إغلاق النافذة وإعادة المحاولة."],
            }

        table_note = ""
        if push_info == "native_table":
            table_note = "📊 **الجداول:** تم بناء جدول عربي أصلي (RTL) داخل Google Docs بنجاح."
            st.write("✅ تم الرفع مع بناء جدول عربي أصلي (RTL).")
        elif push_info == "bullets_fallback":
            table_note = "📊 **الجداول:** تم تحويل الجدول تلقائياً وبأمان إلى نقاط مقارنة منسّقة (RTL) لتفادي قيود Google Docs."
            st.write("✅ تم الرفع (مع تحويل الجدول تلقائياً إلى نقاط مقارنة RTL).")
        elif push_info == "bullets":
            table_note = "📊 **الجداول:** تم إخراج الجدول كنقاط مقارنة منسّقة (RTL) حسب إعدادات المستند."
            st.write("✅ تم الرفع (الجداول كنقاط مقارنة RTL).")
        else:
            st.write("✅ تم الرفع إلى Google Drive بالتنسيق العربي (RTL).")

        prog.progress(0.30, text="2/4 🔍 التحقق من وجود النص العربي داخل الملف...")

        live_info.info("🔍 **الخطوة 2 من 4:** التحقق التلقائي من حفظ النص العربي داخل المستند...")
        st.write("2️⃣ التحقق من النص العربي داخل مستند Drive...")
        if not verify_drive_has_arabic(file_id):
            prog.progress(0.50, text="❌ تعذّر التحقق من النص العربي")
            live_info.empty()
            status_box.update(label="❌ تعذّر التحقق من النص العربي في الملف", state="error", expanded=False)
            return {
                "ok": False,
                "level": "error",
                "headline": "❌ تعذّر التحقق من وجود النص العربي داخل ملف Google Drive بعد الرفع.",
                "details": ["لم يتم إنهاء المهمة حفاظاً على عملك — يرجى إعادة المحاولة."],
            }
        st.write("✅ تم التحقق من سلامة النص العربي داخل Google Drive.")
        prog.progress(0.60, text="3/4 📧 إرسال الإيميل للمرحلة التالية...")

        live_info.info("📧 **الخطوة 3 من 4:** قراءة بيانات المهمة وإشعار مسؤول المرحلة التالية...")
        st.write("3️⃣ إرسال الإيميل للمرحلة التالية...")
        fetch_assignments.clear()
        fresh_assignments = fetch_assignments()
        fresh_task = next((t for t in fresh_assignments if t.get("doc_id") == file_id), task)
        t_email = fresh_task.get("translator", "")
        r_email = fresh_task.get("reviewer", "")
        rec_email = fresh_task.get("recorder", "")

        mail_sent = 0
        mail_errs = []
        notified_label = "لا يوجد إشعار مطلوب"

        if app_mode == "Translator Mode":
            new_status = STATUS_REV_ASSIGNED if r_email else STATUS_TRANS_COMPLETED
            if new_status == STATUS_REV_ASSIGNED:
                vols = fetch_volunteers()
                mail_sent, mail_errs = send_bulk_system_emails([
                    format_role_notification_email(
                        r_email,
                        fresh_task.get("doc_name"),
                        file_id,
                        "Review",
                        vols.get(t_email, {}).get("name", ""),
                        vols.get(r_email, {}).get("name", ""),
                        vols.get(rec_email, {}).get("name", ""),
                        fresh_task.get("r_due", ""),
                    )
                ])
                notified_label = f"تم إشعار المدقق ({vols.get(r_email, {}).get('name', r_email)})"
        else:
            if rec_email == "SKIP_AUDIO":
                new_status = STATUS_REC_COMPLETED
                notified_label = "المقالة معفاة من التسجيل — جاهزة للتسليم النهائي"
            else:
                new_status = STATUS_REC_ASSIGNED if rec_email else STATUS_REC_PENDING
            if new_status == STATUS_REC_ASSIGNED:
                vols = fetch_volunteers()
                mail_sent, mail_errs = send_bulk_system_emails([
                    format_role_notification_email(
                        rec_email,
                        fresh_task.get("doc_name"),
                        file_id,
                        "Recording",
                        vols.get(t_email, {}).get("name", ""),
                        vols.get(r_email, {}).get("name", ""),
                        vols.get(rec_email, {}).get("name", ""),
                        fresh_task.get("rec_due", ""),
                    )
                ])
                notified_label = f"تم إشعار المسجّل ({vols.get(rec_email, {}).get('name', rec_email)})"
            elif new_status == STATUS_REC_PENDING:
                notified_label = "بانتظار تعيين مسجّل صوتي من الإدارة"

        st.write(f"✅ {notified_label}")
        prog.progress(0.85, text="4/4 🔓 تحديث الحالة وفك القفل...")

        live_info.info("🔓 **الخطوة 4 من 4:** تحديث حالة المقالة في الجدول وفك قفل الجلسة...")
        st.write("4️⃣ تحديث الحالة وفك القفل...")
        update_assignment_status(file_id, new_status)
        release_document_lock(session_row_index)
        st.session_state[f"pushing_{file_id}"] = False

        elapsed = int(time.time() - t0)
        prog.progress(1.0, text=f"✅ تم التسليم بنجاح ({format_elapsed_ar(elapsed)})")
        live_info.empty()
        status_box.update(label="✅ تم تسليم المهمة بنجاح!", state="complete", expanded=False)

    details = [
        f"📄 **المقالة:** {doc_name}",
        f"📌 **الحالة الجديدة:** `{new_status}`",
        f"📧 **إشعار المرحلة التالية:** {notified_label} (إيميلات مرسلة: {mail_sent})",
        f"⏱️ **الزمن المستغرق:** {format_elapsed_ar(elapsed)}",
    ]
    if table_note:
        details.insert(1, table_note)
    if mail_errs:
        details.append(f"⚠️ **ملاحظة البريد:** `{mail_errs[0]}`")

    return {
        "ok": True,
        "level": "warning" if mail_errs else "success",
        "headline": f"🎉 تم تسليم '{doc_name}' إلى Google Drive وإغلاق المهمة بنجاح!",
        "details": details,
    }


def _execute_recorder_upload(payload: dict) -> dict:
    file_id = payload["file_id"]
    doc_name = payload["doc_name"]
    parent_folder_id = payload.get("parent_folder_id", "")
    audio_name = payload.get("audio_filename", "recording.wav")
    audio_bytes = payload.get("audio_bytes", b"")
    user_name = payload.get("user_name", "")
    t0 = time.time()

    prog = st.progress(0.10, text="1/3 🎙️ جاري تحويل ورفع الصوت إلى Google Drive...")
    live_info = st.empty()

    try:
        with st.status(f"🎙️ جاري رفع التسجيل الصوتي: {doc_name}", expanded=True) as status_box:
            live_info.info("🎙️ **الخطوة 1 من 3:** تحويل التسجيل إلى صيغة MP3 ورفعه إلى Google Drive...")
            st.write("1️⃣ تحويل الصوت إلى MP3 ورفعه إلى Google Drive...")
            mem_file = _MemoryAudioFile(audio_name, audio_bytes)
            file_link = upload_audio_to_drive(mem_file, doc_name, parent_folder_id)

            if not file_link:
                err_detail = st.session_state.get("last_audio_error", "")
                prog.progress(0.35, text="❌ فشل رفع الصوت")
                live_info.empty()
                status_box.update(label="❌ فشل تحويل أو رفع الملف الصوتي", state="error", expanded=False)
                return {
                    "ok": False,
                    "level": "error",
                    "headline": f"❌ فشل تحويل أو رفع الملف الصوتي إلى Google Drive. {err_detail}",
                    "details": ["يمكنك إغلاق النافذة والمحاولة مجدداً دون فقدان التسجيل."],
                }

            st.write("✅ تم تحويل ورفع الملف الصوتي إلى Google Drive.")
            prog.progress(0.60, text="2/3 🔗 تحديث رابط الصوت وحالة المهمة معاً...")

            live_info.info("🔗 **الخطوة 2 من 3:** حفظ رابط الملف الصوتي وتحديث حالة المقالة في عملية واحدة...")
            st.write("2️⃣ تحديث رابط الصوت والحالة في Google Sheets (دفعة ذرّية واحدة)...")
            sheet_ok, sheet_err = complete_recorder_assignment(file_id, file_link, STATUS_REC_COMPLETED)
            if not sheet_ok:
                prog.progress(0.75, text="❌ تعذّر تحديث حالة المهمة في الجدول")
                live_info.empty()
                status_box.update(label="❌ تعذّر تحديث حالة المهمة في Google Sheets", state="error", expanded=False)
                return {
                    "ok": False,
                    "level": "error",
                    "headline": f"❌ تم رفع الملف الصوتي إلى Drive، لكن تعذّر تحديث حالة المهمة في Google Sheets: {sheet_err}",
                    "details": [
                        f"🎙️ **المقالة:** {doc_name}",
                        f"🔗 **رابط الملف المرفوع على Drive:** [الاستماع على Google Drive]({file_link})",
                        "يرجى إبلاغ المنسّق أو إعادة المحاولة لتسجيل المهمة كمكتملة.",
                    ],
                }

            st.write("✅ تم تحديث رابط الصوت وحالة المهمة بنجاح.")
            prog.progress(0.85, text="3/3 📧 إرسال إيميل إشعار للإدارة...")

            live_info.info("📧 **الخطوة 3 من 3:** إرسال إشعار للإدارة بجاهزية التسجيل الصوتي...")
            st.write("3️⃣ إرسال إيميل للإدارة...")
            mail_ok, mail_err = send_system_email(
                st.secrets.get("ADMIN_EMAIL", ""),
                f"🎙️ Audio Ready: {doc_name}",
                f"Hello,\n\n{user_name} has uploaded the MP3 audio for '{doc_name}'. Ready for deployment.",
            )
            if mail_ok:
                st.write("✅ تم إرسال إشعار للإدارة.")
            else:
                st.write(f"⚠️ تعذّر إرسال إيميل الإدارة: {mail_err}")

            elapsed = int(time.time() - t0)
            prog.progress(1.0, text=f"✅ اكتمل الرفع ({format_elapsed_ar(elapsed)})")
            live_info.empty()
            status_box.update(label="✅ تم رفع التسجيل الصوتي وإكمال المهمة بنجاح!", state="complete", expanded=False)
    finally:
        payload["audio_bytes"] = b""
        gc.collect()

    details = [
        f"🎙️ **المقالة:** {doc_name}",
        f"🔗 **رابط الملف الصوتي:** [الاستماع على Google Drive]({file_link})",
        f"📌 **الحالة الجديدة:** `{STATUS_REC_COMPLETED}`",
        f"⏱️ **الزمن المستغرق:** {format_elapsed_ar(elapsed)}",
    ]
    if not mail_ok and mail_err:
        details.append(f"⚠️ **تنبيه البريد:** `{mail_err}`")

    return {
        "ok": True,
        "level": "warning" if (not mail_ok and mail_err) else "success",
        "headline": f"🎉 تم رفع التسجيل الصوتي لـ '{doc_name}' وإكمال مهمتك بنجاح!",
        "details": details,
    }


def _dispatch_live_executor(op: dict) -> dict:
    op_type = op.get("op_type")
    payload = op.get("payload") or {}
    if op_type == "ai_batch_pretranslate":
        return _execute_ai_batch_pretranslate(payload)
    if op_type == "ai_single_pretranslate":
        return _execute_ai_single_pretranslate(payload)
    if op_type == "ai_single_retry":
        return _execute_ai_single_retry(payload)
    if op_type == "ai_prewarm_review":
        return _execute_ai_prewarm_review(payload)
    if op_type == "workspace_initial_ai":
        return _execute_workspace_initial_ai(payload)
    if op_type == "workspace_ai_retry":
        return _execute_workspace_ai_retry(payload)
    if op_type == "matrix_save":
        return _execute_matrix_save(payload)
    if op_type == "workspace_push":
        return _execute_workspace_push(payload)
    if op_type == "recorder_upload":
        return _execute_recorder_upload(payload)
    return {
        "ok": False,
        "level": "error",
        "headline": f"❌ عملية غير معروفة: {op_type}",
        "details": [],
    }


# ==========================================
# 4. DIALOG RENDERERS (MANDATORY CLOSE + RUN-ONCE GUARD)
# ==========================================
def _render_result_banner(level: str, text: str):
    if level == "success":
        st.success(text)
    elif level == "warning":
        st.warning(text)
    elif level == "error":
        st.error(text)
    else:
        st.info(text)


@safe_dialog("⚡ متابعة التنفيذ المباشر", width="large", dismissible=False)
def _live_op_dialog():
    op = st.session_state.get("active_live_op")
    if not op:
        return

    st.subheader(op.get("title", "⚡ جاري التنفيذ..."))

    # Run-Once Guard: execute ONLY if this run_id has not finished yet
    if not op.get("done"):
        result = _dispatch_live_executor(op)
        op["result"] = result
        op["done"] = True
        op["payload"] = {}
        st.session_state["active_live_op"] = op

    res = op.get("result") or {}
    level = res.get("level", "info")
    headline = res.get("headline", "اكتملت العملية.")
    details = res.get("details") or []

    st.divider()
    _render_result_banner(level, headline)
    if details:
        for line in details:
            st.markdown(f"- {line}")

    on_close_action = op.get("on_close_action")
    if on_close_action == "return_to_inbox":
        btn_label = op.get("close_label", "✅ العودة لقائمة المهام") if res.get("ok") else "إغلاق والعودة للمحاولة"
    else:
        btn_label = op.get("close_label", "✅ إغلاق وتحديث الواجهة")

    st.write("")
    if st.button(btn_label, type="primary", use_container_width=True, key=f"live_close_{op['run_id']}"):
        keep_open = op.get("keep_dispatch_open")
        if keep_open is not None:
            st.session_state["auto_dispatch_open"] = bool(keep_open)

        if on_close_action == "return_to_inbox" and res.get("ok"):
            st.session_state.update({
                "active_task": None,
                "source_file_id": None,
                "processed_data": None,
                "session_row_index": None,
                "review_unlocked": False,
                "app_mode": "Volunteer Dashboard",
            })

        st.session_state["active_live_op"] = None
        st.rerun()


@safe_dialog("📋 تقرير العملية", width="large", dismissible=False)
def _result_modal_dialog():
    modal = st.session_state.get("pending_result_modal")
    if not modal:
        return

    st.subheader(modal.get("title", "📋 نتيجة العملية"))
    _render_result_banner(modal.get("level", "info"), modal.get("summary", ""))

    details = modal.get("details") or []
    if details:
        st.divider()
        for line in details:
            st.markdown(f"- {line}")

    st.write("")
    if st.button(
        modal.get("button_label", "✅ إغلاق"),
        type="primary",
        use_container_width=True,
        key=f"res_close_{modal.get('id', 'default')}",
    ):
        keep_open = modal.get("keep_dispatch_open")
        if keep_open is not None:
            st.session_state["auto_dispatch_open"] = bool(keep_open)
        st.session_state["pending_result_modal"] = None
        st.rerun()


def render_pending_modal():
    """Central modal router called once per run in app.py. Opens at most ONE dialog per cycle."""
    if st.session_state.get("active_live_op"):
        _live_op_dialog()
        return
    if st.session_state.get("pending_result_modal"):
        _result_modal_dialog()
