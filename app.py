import streamlit as st
import streamlit.components.v1 as components

# ==========================================
# 1. PAGE CONFIG (MUST BE FIRST STREAMLIT COMMAND)
# ==========================================
st.set_page_config(
    page_title="Arabic Essay Service Coordinator Hub",
    layout="wide",
    initial_sidebar_state="collapsed",
)

from services import (
    fetch_glossary_pairs,
    fetch_sessions_map,
    fetch_volunteers,
    get_google_services,
)
from ui_admin_ops import (
    render_ai_lab_tab,
    render_system_tools_tab,
    render_team_operations_tab,
)
from ui_admin_pipeline import render_pipeline_tab
from ui_admin_translator import render_admin_best_translator_tab
from ui_modals import render_pending_modal
from ui_shared import apply_custom_css
from ui_volunteer_inbox import render_volunteer_inbox
from ui_workspace import render_active_workspace


# ==========================================
# 2. CSS, BEFOREUNLOAD GUARD & SERVICES
# ==========================================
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
# 3. LOGIN & SESSION STATE INITIALIZATION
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
    ("admin_tr_result", None),
    ("review_unlocked", False),
    ("active_live_op", None),
    ("pending_result_modal", None),
]:
    if k not in st.session_state:
        st.session_state[k] = default_val


# ==========================================
# 4. CENTRAL MODAL ROUTER (AT MOST ONE DIALOG)
# ==========================================
render_pending_modal()


# ==========================================
# 5. APPLICATION VIEW ROUTING
# ==========================================
app_mode = st.session_state.get("app_mode")
source_file_id = st.session_state.get("source_file_id")

# --- COORDINATOR HUB (ADMIN DASHBOARD) ---
if app_mode == "Coordinator Hub" and not source_file_id:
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

    with tab_pipe:
        render_pipeline_tab(
            docs_service=docs_service,
            drive_service=drive_service,
            vols=vols,
            sessions_map=sessions_map,
            glossary_pairs_admin=glossary_pairs_admin,
        )

    with tab_team:
        render_team_operations_tab(
            sheets_service=sheets_service,
            vols=vols,
        )

    with tab_sys:
        render_system_tools_tab(sheets_service=sheets_service)

    with tab_ai:
        render_ai_lab_tab(glossary_pairs=glossary_pairs_admin)

    with tab_admin_tr:
        render_admin_best_translator_tab(
            glossary_pairs=glossary_pairs_admin,
            is_admin=(st.session_state.get("user_role") == "admin"),
        )

    st.stop()

# --- VOLUNTEER INBOX ---
if not source_file_id and app_mode != "Coordinator Hub":
    render_volunteer_inbox(vols=fetch_volunteers())
    st.stop()

# --- ACTIVE WORKSPACE (RECORDER / TRANSLATOR / REVIEWER) ---
task = st.session_state.get("active_task")
if not task:
    st.session_state["source_file_id"] = None
    st.rerun()

file_id = task.get("doc_id")
render_active_workspace(app_mode=app_mode, task=task, file_id=file_id)
