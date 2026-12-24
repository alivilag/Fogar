import streamlit as st
from utils.db import get_supabase
from utils.notifications import queue_notification
from utils.ui import esc_html, render_badge, render_page_header, svg_icon


def _friendly_auth_error(err: Exception, action: str) -> str:
    """Devuelve un mensaje limpio en español sin exponer detalles técnicos ni tablas."""
    msg = str(err).lower()
    if "429" in msg or "rate limit" in msg or "too many requests" in msg:
        return "Demasiados intentos seguidos. Espera un momento e inténtalo de nuevo."
    if "invalid login credentials" in msg:
        return "El correo o la contraseña no son correctos."
    if "email not confirmed" in msg:
        return "Tu correo aún no está confirmado. Revisa tu bandeja de entrada."
    if "already registered" in msg or "user_already_exists" in msg:
        return "Ya existe una cuenta registrada con ese correo."
    if "password" in msg or "weak" in msg:
        return "La contraseña no cumple los requisitos mínimos de seguridad."
    if "invalid email" in msg or "unable to validate email" in msg:
        return "Introduce una dirección de correo válida."
    if action == "signup":
        return "No se pudo crear la cuenta en este momento. Revisa los datos e inténtalo de nuevo."
    return "No se pudo iniciar sesión en este momento. Revisa tu conexión e inténtalo de nuevo."


def logout():
    """Cierra la sesión en Supabase para el cliente de esta sesión y limpia st.session_state."""
    client = st.session_state.get("supabase_client")
    if client is not None:
        try:
            client.auth.sign_out()
        except Exception:
            pass
    for key in list(st.session_state.keys()):
        del st.session_state[key]


def login_ui():
    supabase = get_supabase()
    if supabase is None:
        return

    with st.container(border=True):
        auth_header = "".join([
            '<div class="fg-auth-card-marker"></div>',
            '<div class="fg-auth-header">',
            f'<div class="fg-auth-logo">{svg_icon("home", size=24, color="#FFFFFF")}</div>',
            '<h1 class="fg-auth-title">Fogar</h1>',
            '<p class="fg-auth-subtitle">Tu espacio tranquilo para organizar el hogar.</p>',
            '</div>',
        ])
        st.markdown(auth_header, unsafe_allow_html=True)

        tab_login, tab_signup = st.tabs(["Entrar", "Crear cuenta"])

        with tab_login:
            with st.form("login_form"):
                email = st.text_input("Email", placeholder="tu@correo.com")
                password = st.text_input("Contraseña", type="password", placeholder="Tu contraseña")
                if st.form_submit_button("Entrar", type="primary", icon=":material/login:", use_container_width=True):
                    email_clean = (email or "").strip()
                    if not email_clean or not password:
                        st.warning("Introduce tu email y contraseña.")
                    else:
                        try:
                            res = supabase.auth.sign_in_with_password({"email": email_clean, "password": password})
                            st.session_state.user = res.user
                            if getattr(res, "session", None):
                                st.session_state["sb_access_token"] = res.session.access_token
                                st.session_state["sb_refresh_token"] = res.session.refresh_token

                            # Consultar primero el nombre real y usar el prefijo del email solo si no hay nombre guardado
                            fallback_name = email_clean.split("@")[0] if "@" in email_clean else email_clean
                            user_res = supabase.table("users").select("name").eq("id", res.user.id).execute()
                            existing_name = ""
                            if user_res.data:
                                existing_name = (user_res.data[0].get("name") or "").strip()

                            if existing_name:
                                st.session_state.user_name = existing_name
                            else:
                                supabase.table("users").upsert({
                                    "id": res.user.id,
                                    "name": fallback_name
                                }).execute()
                                st.session_state.user_name = fallback_name

                            st.rerun()
                        except Exception as e:
                            st.error(_friendly_auth_error(e, "login"))

        with tab_signup:
            with st.form("signup_form"):
                name = st.text_input("Tu Nombre (Ej. Laura)", placeholder="Laura")
                email = st.text_input("Email", placeholder="tu@correo.com")
                password = st.text_input("Contraseña", type="password", placeholder="Mínimo 6 caracteres")
                if st.form_submit_button("Crear cuenta", type="primary", icon=":material/person_add:", use_container_width=True):
                    email_clean = (email or "").strip()
                    if not email_clean or not password:
                        st.warning("Introduce tu email y contraseña para registrarte.")
                    else:
                        try:
                            res = supabase.auth.sign_up({"email": email_clean, "password": password})
                            if res.user:
                                # Usamos upsert original
                                fallback_name = email_clean.split("@")[0] if "@" in email_clean else email_clean
                                supabase.table("users").upsert({
                                    "id": res.user.id,
                                    "name": (name or "").strip() or fallback_name
                                }).execute()
                                st.success("Cuenta creada. Vuelve a la pestaña Entrar para acceder.")
                        except Exception as e:
                            st.error(_friendly_auth_error(e, "signup"))


def household_ui():
    supabase = get_supabase()
    if supabase is None:
        return

    render_page_header(
        "Hogar y Perfil",
        "Gestiona tu espacio compartido, el código de invitación y los miembros.",
        "home",
    )

    # Si el usuario ya está en un hogar
    if st.session_state.household_id and st.session_state.household_id != "personal":
        # Obtener nombre actual del hogar para la edición
        try:
            hh_res = supabase.table("households").select("name").eq("id", st.session_state.household_id).execute()
            hh_name = hh_res.data[0].get("name") if hh_res.data else "Mi Hogar"
        except Exception:
            st.error("No se pudo cargar la información del hogar. Inténtalo de nuevo más tarde.")
            return

        col_info, col_members = st.columns([3, 2], gap="medium")

        with col_info:
            with st.container(border=True):
                hh_card_top = "".join([
                    '<div class="fg-card-header" style="margin-bottom:0.65rem;">',
                    f'<div class="fg-card-title">{svg_icon("home", size=18, color="#C66B4E")}<span>{esc_html(hh_name or "Mi Hogar")}</span></div>',
                    render_badge("Hogar activo", "positive"),
                    '</div>',
                ])
                st.markdown(hh_card_top, unsafe_allow_html=True)
                st.write("Comparte este **código de invitación** con tu pareja para que se una:")
                st.code(st.session_state.household_id)

            with st.expander("Editar nombre del hogar", icon=":material/edit:"):
                with st.form("edit_hh_name"):
                    new_name = st.text_input("Nuevo nombre", value=hh_name or "")
                    if st.form_submit_button("Actualizar nombre", type="primary", icon=":material/save:", use_container_width=True):
                        cleaned_name = (new_name or "").strip()
                        if not cleaned_name:
                            st.warning("El nombre del hogar no puede estar vacío.")
                        else:
                            try:
                                supabase.table("households").update({"name": cleaned_name}).eq("id", st.session_state.household_id).execute()
                                st.session_state.household_name = cleaned_name
                                queue_notification("Nombre del hogar actualizado.", level="success")
                                st.rerun()
                            except Exception:
                                st.error("No se pudo actualizar el nombre del hogar. Inténtalo de nuevo.")

        with col_members:
            try:
                members_res = supabase.table("household_members").select("user_id, users(name)").eq("household_id", st.session_state.household_id).execute()
                member_rows: list[str] = []
                for member in (members_res.data or []):
                    user_obj = member.get("users")
                    nombre = (user_obj.get("name") if isinstance(user_obj, dict) else None) or "Miembro"
                    initial = nombre.strip()[0].upper() if nombre.strip() else "M"
                    badge_me = render_badge("Tú", "accent") if member.get("user_id") == st.session_state.user.id else ""
                    member_rows.append(
                        "".join([
                            '<div class="fg-member-row">',
                            f'<span class="fg-user-avatar">{esc_html(initial)}</span>',
                            f'<span style="font-weight:600;color:#26231F;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;">{esc_html(nombre)}</span>',
                            badge_me,
                            '</div>',
                        ])
                    )

                members_html = "".join([
                    '<div class="fg-card">',
                    '<div class="fg-card-header">',
                    f'<div class="fg-card-title">{svg_icon("users", size=18, color="#C66B4E")}<span>Miembros actuales</span></div>',
                    render_badge(str(len(member_rows)), "neutral"),
                    '</div>',
                    "".join(member_rows),
                    '</div>',
                ])
                st.markdown(members_html, unsafe_allow_html=True)
            except Exception:
                st.error("No se pudieron cargar los miembros del hogar. Inténtalo de nuevo más tarde.")

        return

    # Si no tiene hogar, mostramos la lógica original de creación y unión
    st.caption("Crea un espacio nuevo o únete al de tu pareja con su código de invitación.")

    tab_create, tab_join = st.tabs(["Crear Hogar", "Unirse con Código"])

    with tab_create:
        with st.container(border=True):
            with st.form("create_household"):
                hh_name = st.text_input("Nombre de vuestro hogar (Ej. El Nido)")
                if st.form_submit_button("Crear y generar código", type="primary", icon=":material/group_add:", use_container_width=True):
                    cleaned_hh_name = (hh_name or "").strip()
                    if not cleaned_hh_name:
                        st.warning("El nombre del hogar no puede estar vacío.")
                    else:
                        try:
                            hh_res = supabase.table("households").insert({"name": cleaned_hh_name}).execute()
                            hh_id = hh_res.data[0]["id"]

                            supabase.table("household_members").insert({
                                "household_id": hh_id,
                                "user_id": st.session_state.user.id
                            }).execute()

                            st.session_state.household_id = hh_id
                            st.session_state.household_name = cleaned_hh_name
                            queue_notification("Hogar creado correctamente.", level="success")
                            st.rerun()
                        except Exception:
                            st.error("No se pudo crear el hogar. Revisa tu conexión e inténtalo de nuevo.")

    with tab_join:
        with st.container(border=True):
            with st.form("join_household"):
                join_code = st.text_input("Pega aquí el código de invitación")
                if st.form_submit_button("Unirse al hogar", type="primary", icon=":material/key:", use_container_width=True):
                    cleaned_code = (join_code or "").strip()
                    if not cleaned_code:
                        st.warning("Introduce un código de invitación.")
                    else:
                        try:
                            # Comprobar que el hogar existe
                            hh_res = supabase.table("households").select("name").eq("id", cleaned_code).execute()

                            if hh_res.data:
                                # Vincular usuario al hogar existente
                                supabase.table("household_members").insert({
                                    "household_id": cleaned_code,
                                    "user_id": st.session_state.user.id
                                }).execute()

                                st.session_state.household_id = cleaned_code
                                st.session_state.household_name = hh_res.data[0]["name"]
                                queue_notification("Te has unido al hogar con éxito.", level="success")
                                st.rerun()
                            else:
                                st.error("No se ha encontrado ningún hogar con ese código.")
                        except Exception:
                            st.error("No se pudo unir al hogar. Comprueba que el código de invitación es exacto e inténtalo de nuevo.")
