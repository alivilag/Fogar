import streamlit as st

_QUEUE_KEY = "_pending_notifications"
_ICONS = {
    "success": "✅",
    "warning": "⚠️",
    "info": "ℹ️",
    "error": "❌",
}


def queue_notification(message: str, level: str = "info", prominent: bool = False) -> None:
    """Encola una notificación en la sesión para mostrarla tras el próximo st.rerun()."""
    if _QUEUE_KEY not in st.session_state or not isinstance(st.session_state[_QUEUE_KEY], list):
        st.session_state[_QUEUE_KEY] = []
    safe_level = level if level in _ICONS else "info"
    st.session_state[_QUEUE_KEY].append({
        "message": str(message),
        "level": safe_level,
        "prominent": bool(prominent),
    })


def flush_notifications() -> None:
    """Muestra y limpia las notificaciones pendientes al inicio del render."""
    pending = st.session_state.pop(_QUEUE_KEY, None)
    if not isinstance(pending, list):
        return

    for item in pending:
        if not isinstance(item, dict):
            continue
        msg = item.get("message")
        if not msg:
            continue
        level = item.get("level", "info")
        if level not in _ICONS:
            level = "info"

        st.toast(msg, icon=_ICONS[level])

        if item.get("prominent"):
            if level == "warning":
                st.warning(msg)
            elif level == "error":
                st.error(msg)
            elif level == "success":
                st.success(msg)
            else:
                st.info(msg)
