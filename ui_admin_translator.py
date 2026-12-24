import html as html_lib

import streamlit as st

from ai_engine import (
    deep_polish_admin_segments,
    translate_admin_adhoc_text,
)
from ai_providers import (
    get_provider_telemetry_snapshot,
    refresh_provider_registry_from_secrets,
)


def _clear_admin_translator_state():
    st.session_state["admin_tr_result"] = None
    st.session_state["admin_tr_source_input"] = ""
    st.session_state["admin_tr_context_hint"] = ""


def _build_provider_selector_options() -> dict[str, str]:
    """Builds provider dropdown options from currently configured & enabled providers."""
    options = {"auto": "🤖 Auto — Two-Brain Best Quality (موصى به)"}
    telemetry = get_provider_telemetry_snapshot()
    for row in telemetry:
        if row.get("configured") and row.get("enabled", True):
            pid = row["provider_id"]
            label = row["provider_name"]
            badge = row.get("status_badge", "")
            options[pid] = f"🎯 {label} فقط ({badge})"
    return options


def render_admin_best_translator_tab(glossary_pairs, is_admin: bool = False):
    """Strictly Admin-only highest-accuracy paragraph & article translator with provider selection."""
    if not is_admin or st.session_state.get("user_role") != "admin":
        st.error("⛔ هذه الأداة مخصصة للإدارة فقط.")
        return

    refresh_provider_registry_from_secrets()
    glossary_pairs = glossary_pairs or []

    st.subheader("🌐 مترجم الإدارة الفوري (أعلى دقة)")
    st.caption(
        "ترجمة فورية لأي فقرة أو مقال كامل عبر مسار Two-Brain (أو تثبيت أي مزود نشط للمقارنة) "
        "+ المراجعة الآلية المزدوجة (2-Pass) + تنقيح Pass 3 الأدبي + فحص القاموس دون لمس Drive أو Sheets."
    )

    c1, c2, c3 = st.columns([1.2, 1.4, 1.4])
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
    provider_options = _build_provider_selector_options()
    provider_keys = list(provider_options.keys())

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
    with c3:
        saved_prov = st.session_state.get("admin_tr_provider", "auto")
        if saved_prov not in provider_keys:
            saved_prov = "auto"
        selected_provider = st.selectbox(
            "مزود الذكاء الاصطناعي",
            options=provider_keys,
            index=provider_keys.index(saved_prov),
            format_func=lambda k: provider_options[k],
            key="admin_tr_provider",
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
            "أولوية نماذج Gemini Pro (عند استخدام Gemini)",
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
                provider_choice=selected_provider,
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
            provider_choice=selected_provider,
        )
        prog_bar.empty()
        if isinstance(pol_res, dict) and pol_res.get("ok"):
            pol_res["deep_polished"] = True
            st.session_state["admin_tr_result"] = pol_res
            st.rerun()
        else:
            err_msg = (
                pol_res.get("error", "تعذر تعميق الصياغة.")
                if isinstance(pol_res, dict)
                else "تعذر تعميق الصياغة."
            )
            st.error(f"❌ {err_msg}")

    res = st.session_state.get("admin_tr_result")
    if isinstance(res, dict):
        if not res.get("ok"):
            st.error(f"❌ {res.get('error', 'حدث خطأ أثناء الترجمة.')}")
        else:
            st.divider()
            badge = " • ✨ Pass 3 (تنقيح أدبي)" if res.get("deep_polished") else ""
            st.markdown(
                f"**المزود والنموذج المستخدم:** `{res.get('model_used', 'unknown')}` | "
                f"**الزمن:** `{res.get('elapsed', 0)} ثانية`{badge}"
            )
            if res.get("failover_notes"):
                st.caption("🔀 " + " | ".join(res["failover_notes"]))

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
