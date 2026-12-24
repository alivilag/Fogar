import streamlit as st

from utils.db import get_supabase
from utils.notifications import queue_notification
from utils.ui import (
    esc_html,
    render_badge,
    render_empty_state,
    render_page_header,
)


def render_ui():
    supabase = get_supabase()
    if supabase is None:
        return

    render_page_header(
        "Descarga Mental",
        "Anota ideas, recados y temas pendientes para despejar la cabeza.",
        "lightbulb",
    )

    user_id = str(st.session_state.user.id)
    household_id = str(st.session_state.get("household_id", "personal"))
    has_household = household_id != "personal"

    # Formulario de nueva anotación
    with st.container(border=True):
        if has_household:
            tipo_nota = st.radio(
                "Ámbito de la anotación",
                ["Individual (Solo para mí)", "Común (Visible en el hogar)"],
                horizontal=True,
            )
            target_id = household_id if tipo_nota.startswith("Común") else user_id
            is_common = tipo_nota.startswith("Común")
        else:
            target_id = user_id
            is_common = False
            st.caption("Nota personal (únete a un hogar para habilitar notas comunes)")

        with st.form("new_brain_dump", clear_on_submit=True):
            content = st.text_area("¿Qué tienes en la cabeza?", placeholder="Escribe una idea, recado o tema pendiente...")
            if st.form_submit_button("Añadir anotación", type="primary", icon=":material/add:", use_container_width=True):
                cleaned = (content or "").strip()
                if cleaned:
                    try:
                        supabase.table("brain_dumps").insert({
                            "user_id": user_id,
                            "target_id": target_id,
                            "is_common": is_common,
                            "content": cleaned,
                        }).execute()
                        queue_notification("Anotación guardada.", level="success")
                        st.rerun()
                    except Exception:
                        st.error("No se pudo guardar la anotación. Revisa tu conexión e inténtalo de nuevo.")
                else:
                    st.warning("Escribe algo antes de guardar.")

    st.divider()

    # Cargar notas (personales del usuario + comunes del hogar)
    try:
        query = supabase.table("brain_dumps").select("id, user_id, content, is_common, target_id, users(name)")

        if has_household:
            res = query.or_(f"target_id.eq.{user_id},target_id.eq.{household_id}").order("created_at", desc=True).execute()
        else:
            res = query.eq("target_id", user_id).order("created_at", desc=True).execute()

        notes = res.data if res else []
    except Exception:
        st.error("No se pudieron cargar las anotaciones. Inténtalo de nuevo más tarde.")
        return

    if not notes:
        render_empty_state(
            "Cabeza despejada",
            "No hay anotaciones pendientes en este momento.",
            "lightbulb",
        )
        return

    st.subheader("Notas Actuales")

    for note in notes:
        note_id = note["id"]
        is_note_common = note["is_common"]
        author_obj = note.get("users")
        author_name = (
            (author_obj.get("name") if isinstance(author_obj, dict) else None)
            or st.session_state.get("user_name", "Usuario")
        )

        badge_html = render_badge("Hogar", "accent") if is_note_common else render_badge("Personal", "neutral")
        edit_key = f"edit_mode_{note_id}"
        confirm_key = f"confirm_delete_note_{note_id}"

        with st.container(border=True):
            col1, col2 = st.columns([4, 1])
            with col1:
                header_html = "".join([
                    '<div class="fg-note-header">',
                    badge_html,
                    f'<span class="fg-note-author">{esc_html(author_name)}</span>',
                    '</div>',
                ])
                st.markdown(header_html, unsafe_allow_html=True)

                if st.session_state.get(edit_key, False):
                    new_content = st.text_area("Editar nota", value=note["content"], key=f"text_{note_id}")
                    col_save, col_cancel = st.columns(2)
                    with col_save:
                        if st.button("Guardar", key=f"save_{note_id}", type="primary", icon=":material/save:", use_container_width=True):
                            cleaned_edit = (new_content or "").strip()
                            if not cleaned_edit:
                                st.warning("La anotación no puede quedar vacía.")
                            else:
                                try:
                                    supabase.table("brain_dumps").update({"content": cleaned_edit}).eq("id", note_id).execute()
                                    st.session_state[edit_key] = False
                                    queue_notification("Anotación actualizada.", level="success")
                                    st.rerun()
                                except Exception:
                                    st.error("No se pudo actualizar la anotación. Inténtalo de nuevo.")
                    with col_cancel:
                        if st.button("Cancelar", key=f"cancel_{note_id}", type="secondary", use_container_width=True):
                            st.session_state[edit_key] = False
                            st.rerun()
                else:
                    st.write(note["content"])

                if st.session_state.get(confirm_key, False):
                    st.warning("¿Seguro que quieres borrar esta nota?")
                    col_yes, col_no = st.columns(2)
                    with col_yes:
                        if st.button("Confirmar", key=f"confirm_del_yes_{note_id}", type="primary", use_container_width=True):
                            try:
                                supabase.table("brain_dumps").delete().eq("id", note_id).execute()
                                st.session_state.pop(confirm_key, None)
                                queue_notification("Anotación eliminada.", level="success")
                                st.rerun()
                            except Exception:
                                st.error("No se pudo eliminar la anotación. Inténtalo de nuevo.")
                    with col_no:
                        if st.button("Cancelar", key=f"confirm_del_no_{note_id}", type="secondary", use_container_width=True):
                            st.session_state.pop(confirm_key, None)
                            st.rerun()

            with col2:
                if note["user_id"] == user_id or is_note_common:
                    if st.button("Editar", key=f"btn_edit_{note_id}", icon=":material/edit:", type="secondary", use_container_width=True, help="Editar"):
                        st.session_state[edit_key] = True
                        st.session_state.pop(confirm_key, None)
                        st.rerun()
                    if st.button("Borrar", key=f"delete_{note_id}", icon=":material/delete:", type="secondary", use_container_width=True, help="Hablado / Borrar"):
                        st.session_state[confirm_key] = True
                        st.session_state[edit_key] = False
                        st.rerun()
