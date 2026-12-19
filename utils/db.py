import os
import streamlit as st
from supabase import create_client, Client


def get_secret(name: str, default=None):
    """Obtiene un secreto desde variables de entorno o st.secrets sin fallar si no existe secrets.toml."""
    env_value = os.getenv(name)
    if env_value:
        return env_value

    try:
        secret_value = st.secrets[name]
        if secret_value:
            return secret_value
    except Exception:
        pass

    return default


def get_supabase() -> Client | None:
    """Crea o recupera el cliente de Supabase aislado para la sesión actual en st.session_state."""
    if "supabase_client" in st.session_state and st.session_state["supabase_client"] is not None:
        return st.session_state["supabase_client"]

    url = get_secret("SUPABASE_URL")
    key = get_secret("SUPABASE_KEY")
    if not url or not key:
        st.error("Error al conectar con la base de datos. Revisa tus credenciales de Supabase (SUPABASE_URL y SUPABASE_KEY).")
        return None

    try:
        client = create_client(url, key)
    except Exception:
        st.error("Error al conectar con la base de datos. Revisa tus credenciales de Supabase.")
        return None

    if "sb_access_token" in st.session_state and "sb_refresh_token" in st.session_state:
        try:
            client.auth.set_session(
                st.session_state["sb_access_token"],
                st.session_state["sb_refresh_token"],
            )
        except Exception:
            pass

    st.session_state["supabase_client"] = client
    return client


class _SessionSupabaseProxy:
    """Proxy por sesión que delega cada acceso al cliente aislado en st.session_state."""

    def __getattr__(self, name):
        client = get_supabase()
        if client is None:
            raise RuntimeError("Cliente de Supabase no inicializado. Revisa tus credenciales.")
        return getattr(client, name)

    def __bool__(self):
        return get_supabase() is not None


supabase = _SessionSupabaseProxy()
