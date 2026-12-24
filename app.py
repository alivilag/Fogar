import html
import os
import streamlit as st
from utils.db import get_supabase
from utils.notifications import flush_notifications, queue_notification
from modules import auth

_ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon-192.png")
_PAGE_ICON = _ICON_PATH if os.path.isfile(_ICON_PATH) else "🏠"
st.set_page_config(page_title="Fogar", page_icon=_PAGE_ICON, layout="centered", initial_sidebar_state="collapsed")

def main():
    if "user" not in st.session_state: st.session_state.user = None
    if "current_page" not in st.session_state: st.session_state.current_page = "home"
    if "household_id" not in st.session_state: st.session_state.household_id = None
    if "household_name" not in st.session_state: st.session_state.household_name = "Espacio Personal 👤"

    flush_notifications()

    # 1. Pantalla de Login
    if not st.session_state.user:
        auth.login_ui()
        return

    # 2. Cargar datos de usuario y hogar silenciosamente
    supabase = get_supabase()
    if supabase is None:
        return

    if "user_name" not in st.session_state:
        try:
            user_res = supabase.table("users").select("name").eq("id", st.session_state.user.id).execute()
            raw_name = (user_res.data[0].get("name") or "").strip() if user_res.data else ""
            st.session_state.user_name = raw_name or "Usuario"
        except Exception:
            st.session_state.user_name = "Usuario"

    if st.session_state.household_id is None:
        try:
            user_hhs = supabase.table("household_members").select("household_id, households(name)").eq("user_id", st.session_state.user.id).execute()
            if user_hhs.data:
                st.session_state.household_id = user_hhs.data[0]['household_id']
                hh_obj = user_hhs.data[0].get("households")
                hh_name = hh_obj.get("name") if isinstance(hh_obj, dict) else None
                st.session_state.household_name = f"Hogar: {hh_name} 🏠" if hh_name else "Hogar: Mi Hogar 🏠"
            else:
                st.session_state.household_id = "personal"
        except Exception:
            pass

    # 3. Router Principal
    if st.session_state.current_page == "home":
        show_home_dashboard()
    else:
        show_module(st.session_state.current_page)

def show_home_dashboard():
    safe_household_name = html.escape(str(st.session_state.household_name))
    safe_user_name = html.escape(str(st.session_state.user_name))

    # Título compacto
    st.markdown(f"<p style='text-align: center; color: #b3b3b3; margin-bottom: -15px; font-size: 0.9em;'>{safe_household_name}</p>", unsafe_allow_html=True)
    st.markdown(f"<h2 style='text-align: center; color: #FF9999; margin-bottom: 1.5rem; margin-top: 0px;'>Hola, {safe_user_name} ✨</h2>", unsafe_allow_html=True)

    # Cuadrícula 3x2 (módulos operativos primero, Tareas al final como Próximamente)
    col1, col2, col3 = st.columns(3)
    with col1:
        if st.button("💰\nFinanzas", use_container_width=True): st.session_state.current_page = "finance"; st.rerun()
        if st.button("🩸\nCiclo", use_container_width=True): st.session_state.current_page = "cycle"; st.rerun()
    with col2:
        if st.button("🍽️\nComidas", use_container_width=True): st.session_state.current_page = "meals"; st.rerun()
        if st.button("👥\nHogares", use_container_width=True): st.session_state.current_page = "households"; st.rerun()
    with col3:
        if st.button("📥\nDescarga", use_container_width=True): st.session_state.current_page = "brain_dump"; st.rerun()
        st.button("✅\nTareas (Próximamente)", use_container_width=True, disabled=True, help="Módulo disponible próximamente")

    st.divider()

    # Salida discreta centrada
    _, col_exit, _ = st.columns([1, 2, 1])
    with col_exit:
        if st.button("Cerrar Sesión", type="secondary", use_container_width=True):
            auth.logout()
            queue_notification("Sesión cerrada.", level="info")
            st.rerun()

def show_module(page):
    if st.button("⬅️ Volver al menú", type="secondary"):
        st.session_state.current_page = "home"
        st.rerun()

    st.divider()

    if page == "brain_dump":
        from modules import brain_dump
        brain_dump.render_ui()
    elif page == "households":
        auth.household_ui()
    elif page == "finance":
        from modules import finance
        finance.render_ui()
    elif page == "cycle":
        from modules import cycle
        cycle.render_ui()
    elif page == "meals":
        from modules import meals
        meals.render_ui()
    else:
        st.info("Módulo en construcción 🛠️")

if __name__ == "__main__":
    main()
