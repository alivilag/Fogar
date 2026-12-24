import streamlit as st
from utils.db import get_supabase
from utils.notifications import queue_notification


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

    st.title("Bienvenido a Fogar 🏠")

    tab_login, tab_signup = st.tabs(["Iniciar Sesión", "Registrarse"])

    with tab_login:
        with st.form("login_form"):
            email = st.text_input("Email")
            password = st.text_input("Contraseña", type="password")
            if st.form_submit_button("Entrar", use_container_width=True):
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
            name = st.text_input("Tu Nombre (Ej. Laura)")
            email = st.text_input("Email")
            password = st.text_input("Contraseña", type="password")
            if st.form_submit_button("Crear cuenta", use_container_width=True):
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
                            st.success("¡Cuenta creada! Vuelve a la pestaña de Iniciar Sesión para entrar.")
                    except Exception as e:
                        st.error(_friendly_auth_error(e, "signup"))


def household_ui():
    supabase = get_supabase()
    if supabase is None:
        return

    st.header("Gestión de Hogares 🏘️")

    # Si el usuario ya está en un hogar
    if st.session_state.household_id and st.session_state.household_id != "personal":
        st.success("Ya perteneces a un hogar.")

        # Obtener nombre actual del hogar para la edición
        try:
            hh_res = supabase.table("households").select("name").eq("id", st.session_state.household_id).execute()
            hh_name = hh_res.data[0].get('name') if hh_res.data else "Mi Hogar"
        except Exception:
            st.error("No se pudo cargar la información del hogar. Inténtalo de nuevo más tarde.")
            return

        # NUEVO: Editar Nombre del Hogar
        with st.expander("✏️ Editar nombre del hogar"):
            with st.form("edit_hh_name"):
                new_name = st.text_input("Nuevo nombre", value=hh_name or "")
                if st.form_submit_button("Actualizar Nombre"):
                    cleaned_name = (new_name or "").strip()
                    if not cleaned_name:
                        st.warning("El nombre del hogar no puede estar vacío.")
                    else:
                        try:
                            supabase.table("households").update({"name": cleaned_name}).eq("id", st.session_state.household_id).execute()
                            st.session_state.household_name = f"Hogar: {cleaned_name} 🏠"
                            queue_notification("Nombre del hogar actualizado.", level="success")
                            st.rerun()
                        except Exception:
                            st.error("No se pudo actualizar el nombre del hogar. Inténtalo de nuevo.")

        # ORIGINAL: Compartir código de invitación
        st.write("Comparte este **Código de Invitación** con tu pareja para que se una:")
        st.code(st.session_state.household_id)

        st.divider()

        # NUEVO: Ver usuarios que lo forman
        st.write("**Miembros actuales:**")
        try:
            members_res = supabase.table("household_members").select("user_id, users(name)").eq("household_id", st.session_state.household_id).execute()
            for member in (members_res.data or []):
                user_obj = member.get("users")
                nombre = (user_obj.get("name") if isinstance(user_obj, dict) else None) or "Miembro"
                is_me = " (Tú)" if member.get("user_id") == st.session_state.user.id else ""
                st.markdown(f"- 👤 **{nombre}**{is_me}")
        except Exception:
            st.error("No se pudieron cargar los miembros del hogar. Inténtalo de nuevo más tarde.")

        return  # Cortamos aquí para que no salgan las pestañas de crear/unirse

    # Si no tiene hogar, mostramos la lógica original de creación y unión
    st.write("Crea un espacio nuevo o únete al de tu pareja.")

    tab_create, tab_join = st.tabs(["Crear Hogar", "Unirse con Código"])

    with tab_create:
        with st.form("create_household"):
            hh_name = st.text_input("Nombre de vuestro hogar (Ej. El Nido)")
            if st.form_submit_button("Crear y generar código", use_container_width=True):
                cleaned_hh_name = (hh_name or "").strip()
                if not cleaned_hh_name:
                    st.warning("El nombre del hogar no puede estar vacío.")
                else:
                    try:
                        hh_res = supabase.table("households").insert({"name": cleaned_hh_name}).execute()
                        hh_id = hh_res.data[0]['id']

                        supabase.table("household_members").insert({
                            "household_id": hh_id,
                            "user_id": st.session_state.user.id
                        }).execute()

                        st.session_state.household_id = hh_id
                        st.session_state.household_name = f"Hogar: {cleaned_hh_name} 🏠"
                        queue_notification("¡Hogar creado correctamente!", level="success")
                        st.rerun()
                    except Exception:
                        st.error("No se pudo crear el hogar. Revisa tu conexión e inténtalo de nuevo.")

    with tab_join:
        with st.form("join_household"):
            join_code = st.text_input("Pega aquí el código de invitación")
            if st.form_submit_button("Unirse al hogar", use_container_width=True):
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
                            st.session_state.household_name = f"Hogar: {hh_res.data[0]['name']} 🏠"
                            queue_notification("¡Te has unido al hogar con éxito!", level="success")
                            st.rerun()
                        else:
                            st.error("No se ha encontrado ningún hogar con ese código.")
                    except Exception:
                        st.error("No se pudo unir al hogar. Comprueba que el código de invitación es exacto e inténtalo de nuevo.")
