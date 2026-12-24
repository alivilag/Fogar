import streamlit as st

from utils.db import get_secret, get_supabase
from utils.notifications import queue_notification
from utils.ui import (
    esc_html,
    render_badge,
    render_empty_state,
    render_page_header,
    svg_icon,
)

VISTAS_HOGAR_PERFIL = [
    ":material/home: Mi Hogar",
    ":material/person: Mi Perfil",
]

_MEAL_CACHE_PREFIXES = (
    "_meals_pending_values_",
    "_meals_ai_items_",
    "_meals_open_ai_dialog_",
    "_meals_ai_matched_",
    "_shop_confirm_",
    "_rec_add_menu_id_",
    "_rec_edit_id_",
    "_rec_confirm_del_",
)


# ---------------------------------------------------------------------------
# Lógica pura (testeable sin Supabase ni sesión de Streamlit)
# ---------------------------------------------------------------------------

def clean_household_name(raw_name) -> str:
    """Limpia prefijos o símbolos heredados del nombre de un hogar."""
    text = str(raw_name or "").strip()
    if text.startswith("Hogar:"):
        text = text[len("Hogar:"):].strip()
    for ch in ("🏠", "👤", "🏘️"):
        text = text.replace(ch, "")
    return text.strip()


def parse_user_households(rows: list[dict]) -> list[dict]:
    """Convierte filas de household_members en lista deduplicada [{'id', 'name'}]."""
    seen: set[str] = set()
    households: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        hh_id_raw = row.get("household_id")
        if not hh_id_raw:
            continue
        hh_id = str(hh_id_raw).strip()
        if not hh_id or hh_id == "personal" or hh_id in seen:
            continue
        seen.add(hh_id)

        hh_obj = row.get("households")
        raw_name = hh_obj.get("name") if isinstance(hh_obj, dict) else row.get("name")
        name = clean_household_name(raw_name) or "Mi Hogar"
        households.append({"id": hh_id, "name": name})
    return households


def resolve_active_household(
    households: list[dict],
    preferred_id: str | None = None,
) -> dict | None:
    """Elige el hogar activo respetando preferred_id o cayendo al primero disponible."""
    if not households:
        return None
    pref = str(preferred_id).strip() if preferred_id else ""
    if pref and pref != "personal":
        for hh in households:
            if str(hh.get("id")) == pref:
                return hh
    return households[0]


def is_already_member(households: list[dict], target_household_id: str) -> bool:
    """Indica si el usuario ya pertenece al hogar indicado por código/ID."""
    target = str(target_household_id or "").strip().lower()
    if not target:
        return False
    return any(str(hh.get("id") or "").strip().lower() == target for hh in (households or []))


def _param_first(query_params, key: str) -> str:
    if not query_params:
        return ""
    val = query_params.get(key)
    if val is None:
        return ""
    if isinstance(val, (list, tuple)):
        return str(val[0]).strip() if val else ""
    return str(val).strip()


def detect_recovery_params(query_params) -> dict | None:
    """
    Detecta parámetros de retorno de recuperación de contraseña de Supabase.
    Soporta PKCE (code), token_hash + type=recovery, implicit (access_token + refresh_token)
    y respuestas de error (enlace caducado o inválido).
    """
    if not query_params:
        return None

    err = _param_first(query_params, "error")
    err_code = _param_first(query_params, "error_code")
    err_desc = _param_first(query_params, "error_description")
    if err or err_code or err_desc:
        return {
            "mode": "error",
            "message": "El enlace de recuperación ha caducado o no es válido. Solicita uno nuevo.",
        }

    qp_type = _param_first(query_params, "type").lower()
    token_hash = _param_first(query_params, "token_hash")
    if token_hash and qp_type == "recovery":
        return {
            "mode": "token_hash",
            "token_hash": token_hash,
            "type": "recovery",
        }

    access_token = _param_first(query_params, "access_token")
    refresh_token = _param_first(query_params, "refresh_token")
    if qp_type == "recovery" and access_token and refresh_token:
        return {
            "mode": "tokens",
            "access_token": access_token,
            "refresh_token": refresh_token,
        }

    code = _param_first(query_params, "code")
    if code and (not qp_type or qp_type == "recovery"):
        return {
            "mode": "pkce",
            "code": code,
        }

    return None


def _friendly_auth_error(err: Exception, action: str) -> str:
    """Devuelve un mensaje limpio en español sin exponer detalles técnicos ni tablas."""
    msg = str(err).lower()
    if (
        "429" in msg
        or "rate limit" in msg
        or "too many requests" in msg
        or "for security purposes" in msg
    ):
        return "Demasiados intentos seguidos. Espera un minuto antes de volver a intentarlo."
    if "invalid login credentials" in msg:
        return "El correo o la contraseña no son correctos."
    if "email not confirmed" in msg:
        return "Tu correo aún no está confirmado. Revisa tu bandeja de entrada."
    if "already registered" in msg or "user_already_exists" in msg:
        return "Ya existe una cuenta registrada con ese correo."
    if "same password" in msg or "should be different" in msg:
        return "La nueva contraseña debe ser diferente de la actual."
    if "expired" in msg or "invalid" in msg and action == "recovery":
        return "El enlace de recuperación ha caducado o no es válido. Solicita uno nuevo."
    if "password" in msg or "weak" in msg:
        return "La contraseña no cumple los requisitos mínimos de seguridad (mínimo 6 caracteres)."
    if "invalid email" in msg or "unable to validate email" in msg:
        return "Introduce una dirección de correo válida."
    if action == "signup":
        return "No se pudo crear la cuenta en este momento. Revisa los datos e inténtalo de nuevo."
    if action == "recovery":
        return "No se pudo enviar el correo de recuperación en este momento. Inténtalo de nuevo más tarde."
    if action == "password_change":
        return "No se pudo actualizar tu contraseña en este momento. Inténtalo de nuevo."
    return "No se pudo iniciar sesión en este momento. Revisa tu conexión e inténtalo de nuevo."


# ---------------------------------------------------------------------------
# Gestión de sesión, cachés y hogares
# ---------------------------------------------------------------------------

def clear_household_caches() -> None:
    """Limpia cachés y estados temporales ligados al hogar activo al cambiar o salir."""
    for key in (
        "_finance_cache",
        "_tasks_members_cache",
        "_hh_del_ticket_key",
        "_hh_confirm_leave_id",
        "sidebar_hh_select",
        "hh_view_active_select",
    ):
        st.session_state.pop(key, None)

    for key in list(st.session_state.keys()):
        if any(str(key).startswith(prefix) for prefix in _MEAL_CACHE_PREFIXES):
            st.session_state.pop(key, None)


def set_active_household(
    hh_id: str | None,
    hh_name: str = "",
    clear_caches: bool = True,
) -> None:
    """Sincroniza el hogar activo en st.session_state para toda la aplicación."""
    cleaned_id = str(hh_id).strip() if hh_id else ""
    if cleaned_id and cleaned_id != "personal":
        st.session_state["active_household_id"] = cleaned_id
        st.session_state.household_id = cleaned_id
        st.session_state.household_name = clean_household_name(hh_name) or "Mi Hogar"
    else:
        st.session_state["active_household_id"] = None
        st.session_state.household_id = "personal"
        st.session_state.household_name = ""

    if clear_caches:
        clear_household_caches()


def fetch_user_households(supabase, user_id: str) -> list[dict]:
    """Carga TODOS los hogares a los que pertenece el usuario desde household_members."""
    res = (
        supabase.table("household_members")
        .select("household_id, households(name)")
        .eq("user_id", user_id)
        .execute()
    )
    households = parse_user_households(res.data or [])
    st.session_state["user_households"] = households
    return households


def _load_existing_user_name(supabase, user_id: str, fallback: str = "Usuario") -> str:
    """Consulta el nombre real en users sin sobrescribirlo nunca si ya existe."""
    try:
        user_res = supabase.table("users").select("name").eq("id", user_id).execute()
        if user_res.data:
            existing_name = (user_res.data[0].get("name") or "").strip()
            if existing_name:
                return existing_name
    except Exception:
        pass
    return fallback


def _persist_session_from_auth_response(supabase, res, fallback_email: str = "") -> None:
    user = getattr(res, "user", None)
    session = getattr(res, "session", None)
    if user is not None:
        st.session_state.user = user
    if session is not None:
        st.session_state["sb_access_token"] = session.access_token
        st.session_state["sb_refresh_token"] = session.refresh_token

    if user is not None:
        email = fallback_email or getattr(user, "email", "") or ""
        fallback = email.split("@")[0] if "@" in email else (email or "Usuario")
        st.session_state.user_name = _load_existing_user_name(supabase, str(user.id), fallback=fallback)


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


# ---------------------------------------------------------------------------
# Recuperación de contraseña (callback y pantalla de nueva contraseña)
# ---------------------------------------------------------------------------

def process_recovery_callback(supabase) -> bool:
    """Procesa los query params de retorno desde el enlace de recuperación de Supabase."""
    info = detect_recovery_params(st.query_params)
    if not info:
        return False

    try:
        if info["mode"] == "error":
            st.query_params.clear()
            queue_notification(info["message"], level="warning", prominent=True)
            return False

        if info["mode"] == "pkce":
            res = supabase.auth.exchange_code_for_session({"auth_code": info["code"]})
        elif info["mode"] == "token_hash":
            res = supabase.auth.verify_otp({
                "token_hash": info["token_hash"],
                "type": "recovery",
            })
        elif info["mode"] == "tokens":
            res = supabase.auth.set_session(info["access_token"], info["refresh_token"])
        else:
            st.query_params.clear()
            return False

        _persist_session_from_auth_response(supabase, res)
        st.session_state["_password_recovery_mode"] = True
        st.query_params.clear()
        return True
    except Exception:
        st.query_params.clear()
        queue_notification(
            "No se pudo validar el enlace de recuperación. Es posible que haya caducado; solicita uno nuevo.",
            level="warning",
            prominent=True,
        )
        return False


def render_password_recovery_ui() -> None:
    """Pantalla dedicada para establecer una nueva contraseña tras volver desde el correo."""
    supabase = get_supabase()
    if supabase is None:
        return

    with st.container(border=True):
        header_html = "".join([
            '<div class="fg-auth-card-marker"></div>',
            '<div class="fg-auth-header">',
            f'<div class="fg-auth-logo">{svg_icon("lock", size=24, color="#FFFFFF")}</div>',
            '<h1 class="fg-auth-title">Nueva contraseña</h1>',
            '<p class="fg-auth-subtitle">Elige una contraseña segura para recuperar el acceso a Fogar.</p>',
            '</div>',
        ])
        st.markdown(header_html, unsafe_allow_html=True)

        with st.form("reset_password_form"):
            new_pw = st.text_input("Nueva contraseña", type="password", placeholder="Mínimo 6 caracteres")
            confirm_pw = st.text_input("Repite la nueva contraseña", type="password", placeholder="Confirma tu contraseña")
            if st.form_submit_button(
                "Establecer nueva contraseña",
                type="primary",
                icon=":material/check:",
                use_container_width=True,
            ):
                if not new_pw or len(new_pw) < 6:
                    st.warning("La nueva contraseña debe tener al menos 6 caracteres.")
                elif new_pw != confirm_pw:
                    st.warning("Las contraseñas no coinciden.")
                else:
                    try:
                        supabase.auth.update_user({"password": new_pw})
                        st.session_state.pop("_password_recovery_mode", None)
                        st.query_params.clear()
                        queue_notification("Contraseña actualizada correctamente.", level="success")
                        st.rerun()
                    except Exception as e:
                        st.error(_friendly_auth_error(e, "password_change"))

        if st.button(
            "Cancelar y volver al inicio",
            type="secondary",
            icon=":material/arrow_back:",
            use_container_width=True,
            key="cancel_recovery_btn",
        ):
            logout()
            st.query_params.clear()
            st.rerun()


# ---------------------------------------------------------------------------
# Pantalla de Login y Registro
# ---------------------------------------------------------------------------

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
                                    "name": fallback_name,
                                }).execute()
                                st.session_state.user_name = fallback_name

                            st.rerun()
                        except Exception as e:
                            st.error(_friendly_auth_error(e, "login"))

            with st.expander("¿Has olvidado tu contraseña?", icon=":material/lock_reset:"):
                st.caption("Introduce tu correo y te enviaremos un enlace para restablecer tu contraseña.")
                with st.form("recovery_request_form"):
                    rec_email = st.text_input(
                        "Correo electrónico",
                        placeholder="tu@correo.com",
                        key="recovery_email_input",
                    )
                    if st.form_submit_button(
                        "Enviar enlace de recuperación",
                        type="primary",
                        icon=":material/mail:",
                        use_container_width=True,
                    ):
                        rec_clean = (rec_email or "").strip()
                        if not rec_clean or "@" not in rec_clean:
                            st.warning("Introduce una dirección de correo válida.")
                        else:
                            try:
                                app_url = get_secret("APP_URL")
                                if app_url and str(app_url).strip():
                                    supabase.auth.reset_password_for_email(
                                        rec_clean,
                                        {"redirect_to": str(app_url).strip()},
                                    )
                                else:
                                    supabase.auth.reset_password_for_email(rec_clean)
                                st.info(
                                    "Si existe una cuenta asociada a ese correo, recibirás en breve un enlace para restablecer tu contraseña. Revisa también la carpeta de spam."
                                )
                            except Exception as e:
                                st.error(_friendly_auth_error(e, "recovery"))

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
                                fallback_name = email_clean.split("@")[0] if "@" in email_clean else email_clean
                                supabase.table("users").upsert({
                                    "id": res.user.id,
                                    "name": (name or "").strip() or fallback_name,
                                }).execute()
                                st.success("Cuenta creada. Vuelve a la pestaña Entrar para acceder.")
                        except Exception as e:
                            st.error(_friendly_auth_error(e, "signup"))


# ---------------------------------------------------------------------------
# Gestión de Hogar y Perfil Pro
# ---------------------------------------------------------------------------

def _render_create_join_forms(
    supabase,
    user_id: str,
    user_households: list[dict],
    key_prefix: str = "hh",
) -> None:
    tab_create, tab_join = st.tabs(["Crear Hogar", "Unirse con Código"])

    with tab_create:
        with st.container(border=True):
            with st.form(f"{key_prefix}_create_household"):
                hh_name = st.text_input("Nombre del hogar (Ej. El Nido)", key=f"{key_prefix}_create_name")
                if st.form_submit_button(
                    "Crear hogar",
                    type="primary",
                    icon=":material/group_add:",
                    use_container_width=True,
                ):
                    cleaned_hh_name = clean_household_name(hh_name)
                    if not cleaned_hh_name:
                        st.warning("El nombre del hogar no puede estar vacío.")
                    else:
                        try:
                            hh_res = supabase.table("households").insert({"name": cleaned_hh_name}).execute()
                            hh_id = hh_res.data[0]["id"]
                            supabase.table("household_members").insert({
                                "household_id": hh_id,
                                "user_id": user_id,
                            }).execute()

                            fetch_user_households(supabase, user_id)
                            set_active_household(hh_id, cleaned_hh_name, clear_caches=True)
                            queue_notification(f"Hogar '{cleaned_hh_name}' creado y activado.", level="success")
                            st.rerun()
                        except Exception:
                            st.error("No se pudo crear el hogar. Revisa tu conexión e inténtalo de nuevo.")

    with tab_join:
        with st.container(border=True):
            with st.form(f"{key_prefix}_join_household"):
                join_code = st.text_input("Código de invitación del hogar", key=f"{key_prefix}_join_code")
                if st.form_submit_button(
                    "Unirse al hogar",
                    type="primary",
                    icon=":material/key:",
                    use_container_width=True,
                ):
                    cleaned_code = (join_code or "").strip()
                    if not cleaned_code:
                        st.warning("Introduce un código de invitación.")
                    elif is_already_member(user_households, cleaned_code):
                        st.warning("Ya formas parte de este hogar. Puedes seleccionarlo como hogar activo en la parte superior.")
                    else:
                        try:
                            hh_res = supabase.table("households").select("id, name").eq("id", cleaned_code).execute()
                            if not hh_res.data:
                                st.error("No se ha encontrado ningún hogar con ese código.")
                            else:
                                existing_mem = (
                                    supabase.table("household_members")
                                    .select("household_id")
                                    .eq("household_id", cleaned_code)
                                    .eq("user_id", user_id)
                                    .execute()
                                )
                                if existing_mem.data:
                                    fetch_user_households(supabase, user_id)
                                    st.warning("Ya formas parte de este hogar.")
                                else:
                                    supabase.table("household_members").insert({
                                        "household_id": cleaned_code,
                                        "user_id": user_id,
                                    }).execute()
                                    joined_name = clean_household_name(hh_res.data[0].get("name")) or "Mi Hogar"
                                    fetch_user_households(supabase, user_id)
                                    set_active_household(cleaned_code, joined_name, clear_caches=True)
                                    queue_notification(f"Te has unido a '{joined_name}'.", level="success")
                                    st.rerun()
                        except Exception:
                            st.error("No se pudo unir al hogar. Comprueba que el código de invitación es exacto e inténtalo de nuevo.")


def _render_view_mi_hogar(supabase, user_id: str) -> None:
    try:
        user_households = fetch_user_households(supabase, user_id)
    except Exception:
        st.error("No se pudieron cargar tus hogares. Inténtalo de nuevo más tarde.")
        return

    active_hh = resolve_active_household(user_households, st.session_state.get("active_household_id"))

    if active_hh is None:
        set_active_household(None, "", clear_caches=False)
        render_empty_state(
            "Todavía no perteneces a ningún hogar",
            "Crea un espacio nuevo o únete a uno existente con su código de invitación.",
            "home",
        )
        _render_create_join_forms(supabase, user_id, user_households, key_prefix="first_hh")
        return

    # Mantener coherencia en sesión sin limpiar cachés innecesariamente si no cambió
    if str(st.session_state.get("household_id") or "") != active_hh["id"]:
        set_active_household(active_hh["id"], active_hh["name"], clear_caches=True)
    else:
        st.session_state["active_household_id"] = active_hh["id"]
        st.session_state.household_name = active_hh["name"]

    active_id = active_hh["id"]
    active_name = active_hh["name"]

    # Selector de hogar activo si pertenece a 2 o más hogares
    if len(user_households) >= 2:
        hh_map = {h["id"]: h["name"] for h in user_households}
        hh_ids = list(hh_map.keys())
        if st.session_state.get("hh_view_active_select") not in hh_ids:
            st.session_state["hh_view_active_select"] = active_id

        with st.container(border=True):
            sw_label, sw_ctrl = st.columns([2.2, 3], vertical_alignment="center")
            with sw_label:
                st.markdown(
                    "".join([
                        f'<div class="fg-card-title">{svg_icon("home", size=17, color="#C66B4E")}<span>Hogar activo</span></div>',
                        f'<div class="fg-tx-meta">Perteneces a {len(user_households)} hogares</div>',
                    ]),
                    unsafe_allow_html=True,
                )
            with sw_ctrl:
                chosen_id = st.selectbox(
                    "Cambiar hogar activo",
                    hh_ids,
                    format_func=lambda hid: hh_map.get(hid, hid),
                    label_visibility="collapsed",
                    key="hh_view_active_select",
                )
                if chosen_id and chosen_id != active_id:
                    chosen_name = hh_map.get(chosen_id, "Mi Hogar")
                    set_active_household(chosen_id, chosen_name, clear_caches=True)
                    queue_notification(f"Hogar activo cambiado a '{chosen_name}'.", level="info")
                    st.rerun()

        st.markdown("<div style='height:0.35rem;'></div>", unsafe_allow_html=True)

    # Información del hogar activo y miembros
    col_info, col_members = st.columns([3, 2], gap="medium")
    members_count = 0

    with col_info:
        with st.container(border=True):
            hh_card_top = "".join([
                '<div class="fg-card-header" style="margin-bottom:0.65rem;">',
                f'<div class="fg-card-title">{svg_icon("home", size=18, color="#C66B4E")}<span>{esc_html(active_name)}</span></div>',
                render_badge("Hogar activo", "positive"),
                '</div>',
            ])
            st.markdown(hh_card_top, unsafe_allow_html=True)
            st.write("Comparte este **código de invitación** con quien quieras sumar a este hogar:")
            st.code(active_id)

        with st.expander("Renombrar este hogar", icon=":material/edit:"):
            with st.form(f"edit_hh_name_{active_id}"):
                new_name = st.text_input("Nuevo nombre", value=active_name)
                if st.form_submit_button(
                    "Guardar nombre",
                    type="primary",
                    icon=":material/save:",
                    use_container_width=True,
                ):
                    cleaned_name = clean_household_name(new_name)
                    if not cleaned_name:
                        st.warning("El nombre del hogar no puede estar vacío.")
                    else:
                        try:
                            supabase.table("households").update({"name": cleaned_name}).eq("id", active_id).execute()
                            fetch_user_households(supabase, user_id)
                            set_active_household(active_id, cleaned_name, clear_caches=True)
                            queue_notification("Nombre del hogar actualizado.", level="success")
                            st.rerun()
                        except Exception:
                            st.error("No se pudo actualizar el nombre del hogar. Inténtalo de nuevo.")

    with col_members:
        try:
            members_res = (
                supabase.table("household_members")
                .select("user_id, users(name)")
                .eq("household_id", active_id)
                .execute()
            )
            members_data = members_res.data or []
            members_count = len(members_data)
            member_rows: list[str] = []
            for member in members_data:
                user_obj = member.get("users")
                nombre = (user_obj.get("name") if isinstance(user_obj, dict) else None) or "Miembro"
                initial = nombre.strip()[0].upper() if nombre.strip() else "M"
                badge_me = render_badge("Tú", "accent") if str(member.get("user_id")) == user_id else ""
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
                render_badge(str(members_count), "neutral"),
                '</div>',
                "".join(member_rows) if member_rows else '<p class="fg-phase-desc">Sin miembros visibles.</p>',
                '</div>',
            ])
            st.markdown(members_html, unsafe_allow_html=True)
        except Exception:
            st.error("No se pudieron cargar los miembros del hogar. Inténtalo de nuevo más tarde.")

    # Crear otro hogar o unirse a uno existente
    st.markdown("<div style='height:0.35rem;'></div>", unsafe_allow_html=True)
    with st.expander("Crear otro hogar o unirse con código", icon=":material/group_add:"):
        _render_create_join_forms(supabase, user_id, user_households, key_prefix="extra_hh")

    # Salir del hogar activo (confirmación en 2 pasos)
    st.markdown("<div style='height:0.35rem;'></div>", unsafe_allow_html=True)
    confirm_leave_id = st.session_state.get("_hh_confirm_leave_id")
    if confirm_leave_id == active_id:
        with st.container(border=True):
            if members_count <= 1:
                st.warning(
                    f"Eres el único miembro restante en '{active_name}'. Si sales, el hogar quedará vacío y dejarás de ver sus datos compartidos."
                )
            else:
                st.warning(
                    f"¿Seguro que quieres salir de '{active_name}'? Dejarás de ver los gastos, tareas y menús compartidos de este hogar."
                )
            c_yes, c_no = st.columns(2)
            with c_yes:
                if st.button(
                    "Confirmar salida",
                    type="primary",
                    icon=":material/logout:",
                    use_container_width=True,
                    key="hh_leave_confirm_yes",
                ):
                    try:
                        supabase.table("household_members").delete().eq("household_id", active_id).eq("user_id", user_id).execute()
                        remaining = fetch_user_households(supabase, user_id)
                        next_hh = resolve_active_household(remaining, None)
                        st.session_state.pop("_hh_confirm_leave_id", None)
                        if next_hh:
                            set_active_household(next_hh["id"], next_hh["name"], clear_caches=True)
                            queue_notification(
                                f"Has salido de '{active_name}'. Ahora estás en '{next_hh['name']}'.",
                                level="info",
                            )
                        else:
                            set_active_household(None, "", clear_caches=True)
                            queue_notification(f"Has salido de '{active_name}'.", level="info")
                        st.rerun()
                    except Exception:
                        st.error("No se pudo procesar tu salida del hogar. Inténtalo de nuevo.")
            with c_no:
                if st.button(
                    "Cancelar",
                    type="secondary",
                    use_container_width=True,
                    key="hh_leave_confirm_no",
                ):
                    st.session_state.pop("_hh_confirm_leave_id", None)
                    st.rerun()
    else:
        if st.button(
            "Salir de este hogar",
            type="secondary",
            icon=":material/logout:",
            key="hh_leave_request_btn",
        ):
            st.session_state["_hh_confirm_leave_id"] = active_id
            st.rerun()


def _render_view_mi_perfil(supabase, user_id: str) -> None:
    user_obj = st.session_state.get("user")
    email = str(getattr(user_obj, "email", "") or "No disponible")
    current_name = str(st.session_state.get("user_name") or "Usuario").strip() or "Usuario"
    households = st.session_state.get("user_households") or []

    if households:
        hh_summary = f"{len(households)} · " + ", ".join(h["name"] for h in households)
    else:
        hh_summary = "Ninguno (espacio personal)"

    col_account, col_sec = st.columns([1.1, 1], gap="medium")

    with col_account:
        account_html = "".join([
            '<div class="fg-card">',
            '<div class="fg-card-header" style="margin-bottom:0.5rem;">',
            f'<div class="fg-card-title">{svg_icon("user", size=18, color="#C66B4E")}<span>Datos de la cuenta</span></div>',
            render_badge("Activa", "positive"),
            '</div>',
            '<div class="fg-account-meta-row">',
            '<span class="fg-account-meta-label">Correo electrónico</span>',
            f'<span class="fg-account-meta-value">{esc_html(email)}</span>',
            '</div>',
            '<div class="fg-account-meta-row">',
            '<span class="fg-account-meta-label">Nombre visible</span>',
            f'<span class="fg-account-meta-value">{esc_html(current_name)}</span>',
            '</div>',
            '<div class="fg-account-meta-row">',
            '<span class="fg-account-meta-label">Hogares</span>',
            f'<span class="fg-account-meta-value">{esc_html(hh_summary)}</span>',
            '</div>',
            '</div>',
        ])
        st.markdown(account_html, unsafe_allow_html=True)

        with st.container(border=True):
            st.markdown(
                f'<div class="fg-card-title" style="margin-bottom:0.65rem;">{svg_icon("user", size=17, color="#C66B4E")}<span>Editar nombre visible</span></div>',
                unsafe_allow_html=True,
            )
            with st.form("profile_edit_name_form"):
                new_name = st.text_input("Tu nombre en Fogar", value=current_name)
                if st.form_submit_button(
                    "Guardar nombre",
                    type="primary",
                    icon=":material/save:",
                    use_container_width=True,
                ):
                    cleaned = (new_name or "").strip()
                    if not cleaned:
                        st.warning("El nombre visible no puede estar vacío.")
                    else:
                        try:
                            upd = supabase.table("users").update({"name": cleaned}).eq("id", user_id).execute()
                            if not upd.data:
                                supabase.table("users").upsert({"id": user_id, "name": cleaned}).execute()
                            st.session_state.user_name = cleaned
                            st.session_state.pop("_finance_cache", None)
                            st.session_state.pop("_tasks_members_cache", None)
                            queue_notification("Nombre visible actualizado.", level="success")
                            st.rerun()
                        except Exception:
                            st.error("No se pudo actualizar tu nombre. Inténtalo de nuevo.")

    with col_sec:
        with st.container(border=True):
            st.markdown(
                f'<div class="fg-card-title" style="margin-bottom:0.65rem;">{svg_icon("shield", size=17, color="#C66B4E")}<span>Cambiar contraseña</span></div>',
                unsafe_allow_html=True,
            )
            st.caption("Usa una contraseña de al menos 6 caracteres para mantener tu cuenta protegida.")
            with st.form("profile_change_password_form"):
                pw1 = st.text_input("Nueva contraseña", type="password", placeholder="Mínimo 6 caracteres")
                pw2 = st.text_input("Repite la nueva contraseña", type="password", placeholder="Confirma tu contraseña")
                if st.form_submit_button(
                    "Actualizar contraseña",
                    type="primary",
                    icon=":material/lock:",
                    use_container_width=True,
                ):
                    if not pw1 or len(pw1) < 6:
                        st.warning("La contraseña debe tener al menos 6 caracteres.")
                    elif pw1 != pw2:
                        st.warning("Las contraseñas no coinciden.")
                    else:
                        try:
                            supabase.auth.update_user({"password": pw1})
                            queue_notification("Contraseña actualizada correctamente.", level="success")
                            st.rerun()
                        except Exception as e:
                            st.error(_friendly_auth_error(e, "password_change"))


def household_ui():
    supabase = get_supabase()
    if supabase is None:
        return

    user_id = str(st.session_state.user.id)

    render_page_header(
        "Hogar y Perfil",
        "Gestiona tus hogares compartidos, tu perfil y la seguridad de tu cuenta.",
        "home",
    )

    if st.session_state.get("auth_active_view") not in VISTAS_HOGAR_PERFIL:
        st.session_state["auth_active_view"] = VISTAS_HOGAR_PERFIL[0]

    if hasattr(st, "segmented_control"):
        vista = st.segmented_control(
            "Vista",
            VISTAS_HOGAR_PERFIL,
            default=VISTAS_HOGAR_PERFIL[0],
            label_visibility="collapsed",
            key="auth_active_view",
        )
    else:
        vista = st.radio(
            "Vista",
            VISTAS_HOGAR_PERFIL,
            horizontal=True,
            label_visibility="collapsed",
            key="auth_active_view",
        )

    if not vista:
        vista = VISTAS_HOGAR_PERFIL[0]

    st.markdown("<div style='height:0.4rem;'></div>", unsafe_allow_html=True)

    if vista == VISTAS_HOGAR_PERFIL[0]:
        _render_view_mi_hogar(supabase, user_id)
    else:
        _render_view_mi_perfil(supabase, user_id)
