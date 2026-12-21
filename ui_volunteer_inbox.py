from datetime import datetime
import html as html_lib

import streamlit as st

from services import (
    STATUS_REC_ASSIGNED,
    STATUS_REC_PENDING,
    STATUS_REC_STARTED,
    STATUS_REV_ASSIGNED,
    STATUS_REV_STARTED,
    STATUS_TRANS_ASSIGNED,
    STATUS_TRANS_COMPLETED,
    STATUS_TRANS_STARTED,
    fetch_assignments,
    fetch_volunteers,
    parse_sheet_date,
    update_assignment_status,
)
from ui_shared import (
    build_countdown_pill_html,
    format_ar_task_count,
    get_role_due_str,
)


def render_volunteer_inbox(vols=None):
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
        elif task.get("reviewer") == usr_email and t_status in [
            STATUS_TRANS_COMPLETED,
            STATUS_REV_ASSIGNED,
            STATUS_REV_STARTED,
        ]:
            my_tasks.append({**task, "task_mode": "Reviewer Mode"})
        elif task.get("recorder") == usr_email and t_status in [
            STATUS_REC_PENDING,
            STATUS_REC_ASSIGNED,
            STATUS_REC_STARTED,
        ]:
            my_tasks.append({**task, "task_mode": "Recorder Mode"})

    if not my_tasks:
        st.success("🎉 You have no pending tasks in your queue. Great job!")
        return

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
                f"🚨 **مواعيد عاجلة:** لديك **{format_ar_task_count(overdue_count, 'overdue')}** "
                f"و**{format_ar_task_count(due_today_count, 'today')}** — تم ترتيبها في أعلى القائمة."
            )
        elif overdue_count > 0:
            st.error(
                f"🚨 **Urgent Deadlines:** You have **{en_overdue}** — sorted to the top of your queue.\n\n"
                f"🚨 **مواعيد عاجلة:** لديك **{format_ar_task_count(overdue_count, 'overdue')}** — تم ترتيبها في أعلى القائمة."
            )
        else:
            st.warning(
                f"⚠️ **Due Today:** You have **{en_today}** — sorted to the top of your queue.\n\n"
                f"⚠️ **التسليم اليوم:** لديك **{format_ar_task_count(due_today_count, 'today')}** — تم ترتيبها في أعلى القائمة."
            )

    vols_map = vols if vols is not None else fetch_volunteers()
    for task_idx, task in enumerate(my_tasks):
        with st.container(border=True):
            c1, c2 = st.columns([4, 1.2])
            cur_s = task.get("status", "")
            task_mode = task.get("task_mode")
            task_uid = f"{task.get('doc_id')}_{task.get('row_index', task_idx)}_{task_mode}_{task_idx}"

            t_name = vols_map.get(task.get("translator", ""), {}).get("name", "AI Bypass")
            r_name = vols_map.get(task.get("reviewer", ""), {}).get("name", "Pending")
            rec_name = vols_map.get(task.get("recorder", ""), {}).get("name", "Pending Match")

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
                st.markdown(
                    f"### 📄 **[{task.get('doc_name')}](https://docs.google.com/document/d/{task.get('doc_id')}/edit)**"
                )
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