from datetime import date, datetime
import re

import streamlit as st

from modules.tasks import (
    PRIORIDAD_LABEL_TO_DB,
    PRIORIDAD_LABELS,
    PRIORIDAD_OPCIONES,
    RECURRENCIA_LABEL_TO_DB,
    RECURRENCIA_OPCIONES,
    fetch_household_members,
    formatear_fecha_relativa_es,
)
from utils.db import get_supabase
from utils.notifications import queue_notification
from utils.ui import (
    esc_html,
    render_badge,
    render_empty_state,
    render_page_header,
    svg_icon,
)

_HASHTAG_RE = re.compile(r"(?<!\w)#([\wáéíóúñÁÉÍÓÚÑ-]+)")
_UNASSIGNED_VALUE = "__none__"


# ---------------------------------------------------------------------------
# Lógica pura (testeable sin Supabase ni sesión de Streamlit)
# ---------------------------------------------------------------------------

def extraer_etiquetas(texto: str) -> list[str]:
    """Extrae etiquetas #hashtag en minúsculas sin duplicados preservando el orden."""
    if not texto:
        return []
    seen: set[str] = set()
    tags: list[str] = []
    for match in _HASHTAG_RE.findall(str(texto)):
        tag = match.strip().lower()
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return tags


def formatear_fecha_nota_es(created_at, now: datetime | None = None) -> str:
    """Devuelve 'Hoy · HH:MM', 'Ayer · HH:MM' o 'DD/MM/YYYY · HH:MM'."""
    return formatear_fecha_relativa_es(created_at, now=now)


def preparar_borrador_tarea_desde_nota(content: str, max_title_len: int = 80) -> tuple[str, str]:
    """Divide el texto de una nota en (titulo, notas) para convertirla en tarea."""
    texto = str(content or "").strip()
    if not texto:
        return ("", "")

    lineas = [ln.strip() for ln in texto.splitlines() if ln.strip()]
    primera = lineas[0] if lineas else texto
    resto_lineas = "\n".join(lineas[1:]).strip() if len(lineas) > 1 else ""

    if len(primera) <= max_title_len:
        return (primera, resto_lineas)

    recorte = primera[:max_title_len].rstrip()
    ultimo_espacio = recorte.rfind(" ")
    if ultimo_espacio > max_title_len // 2:
        recorte = recorte[:ultimo_espacio].rstrip(" ,;:-")
    titulo = f"{recorte}..."
    return (titulo, texto)


def _select_priority_chips(label: str, key: str, default_db: str = "media") -> str:
    default_label = PRIORIDAD_LABELS.get(default_db, "Media")
    if key in st.session_state and st.session_state[key] not in PRIORIDAD_OPCIONES:
        st.session_state[key] = default_label

    if hasattr(st, "pills"):
        selected = st.pills(
            label,
            PRIORIDAD_OPCIONES,
            selection_mode="single",
            default=default_label,
            key=key,
        )
        return PRIORIDAD_LABEL_TO_DB.get(selected, default_db)

    if hasattr(st, "segmented_control"):
        selected = st.segmented_control(
            label,
            PRIORIDAD_OPCIONES,
            default=default_label,
            key=key,
        )
        return PRIORIDAD_LABEL_TO_DB.get(selected, default_db)

    idx = PRIORIDAD_OPCIONES.index(default_label)
    selected = st.radio(label, PRIORIDAD_OPCIONES, index=idx, horizontal=True, key=key)
    return PRIORIDAD_LABEL_TO_DB.get(selected, default_db)


# ---------------------------------------------------------------------------
# Diálogo de conversión rápida a tarea
# ---------------------------------------------------------------------------

@st.dialog("Convertir nota en tarea")
def _dialog_convertir_nota_en_tarea(
    note: dict,
    user_id: str,
    household_id: str,
    has_household: bool,
    members: dict[str, str],
) -> None:
    supabase = get_supabase()
    if supabase is None:
        return

    note_id = note["id"]
    is_common = bool(note.get("is_common")) and has_household
    draft_title, draft_notes = preparar_borrador_tarea_desde_nota(note.get("content", ""))

    scope_badge = render_badge("Hogar", "accent", icon_name="home") if is_common else render_badge("Personal", "neutral")
    st.markdown(
        f'<div class="fg-note-meta"><span>Ámbito heredado:</span>{scope_badge}</div>',
        unsafe_allow_html=True,
    )

    title = st.text_input("Título", value=draft_title, key=f"conv_title_{note_id}")
    notes_txt = st.text_area("Notas (opcional)", value=draft_notes, height=84, key=f"conv_notes_{note_id}")

    priority_db = _select_priority_chips("Prioridad", key=f"conv_prio_{note_id}", default_db="media")

    col_has_due, col_due_val = st.columns([1, 1.3], vertical_alignment="bottom")
    with col_has_due:
        has_due = st.checkbox("Añadir fecha límite", value=False, key=f"conv_has_due_{note_id}")
    due_val = None
    with col_due_val:
        if has_due:
            due_val = st.date_input(
                "Fecha límite",
                value=date.today(),
                format="DD/MM/YYYY",
                key=f"conv_due_{note_id}",
            )

    rec_label = st.selectbox("Recurrencia", RECURRENCIA_OPCIONES, index=0, key=f"conv_rec_{note_id}")
    recurrence_db = RECURRENCIA_LABEL_TO_DB.get(rec_label, "ninguna")

    assigned_to = None
    if is_common and has_household:
        member_ids = [_UNASSIGNED_VALUE] + list(members.keys())
        member_labels = {_UNASSIGNED_VALUE: "Sin asignar"}
        for uid, uname in members.items():
            member_labels[uid] = uname
        sel_assigned = st.selectbox(
            "Asignado a",
            member_ids,
            index=0,
            format_func=lambda x: member_labels.get(x, "Sin asignar"),
            key=f"conv_assigned_{note_id}",
        )
        assigned_to = None if sel_assigned == _UNASSIGNED_VALUE else sel_assigned

    delete_after = st.checkbox(
        "Eliminar esta nota tras crear la tarea",
        value=True,
        key=f"conv_del_after_{note_id}",
    )

    c_save, c_cancel = st.columns(2)
    with c_save:
        if st.button(
            "Crear tarea",
            type="primary",
            icon=":material/add_task:",
            use_container_width=True,
            key=f"conv_submit_{note_id}",
        ):
            clean_title = (title or "").strip()
            if not clean_title:
                st.warning("El título de la tarea no puede estar vacío.")
                return

            payload = {
                "user_id": user_id,
                "household_id": household_id if is_common else None,
                "is_common": is_common,
                "title": clean_title,
                "notes": (notes_txt or "").strip() or None,
                "priority": priority_db,
                "due_date": due_val.isoformat() if (has_due and due_val is not None) else None,
                "assigned_to": assigned_to if is_common else None,
                "recurrence": recurrence_db,
                "is_completed": False,
                "completed_at": None,
            }
            try:
                supabase.table("tasks").insert(payload).execute()
            except Exception:
                st.error("No se pudo crear la tarea. Inténtalo de nuevo.")
                return

            if delete_after:
                try:
                    supabase.table("brain_dumps").delete().eq("id", note_id).execute()
                    queue_notification("Nota convertida en tarea y eliminada de Descarga Mental.", level="success")
                except Exception:
                    queue_notification("Tarea creada, pero no se pudo eliminar la nota original.", level="warning")
            else:
                queue_notification("Tarea creada desde la nota.", level="success")
            st.rerun()

    with c_cancel:
        if st.button("Cancelar", type="secondary", use_container_width=True, key=f"conv_cancel_{note_id}"):
            st.rerun()


# ---------------------------------------------------------------------------
# Interfaz principal
# ---------------------------------------------------------------------------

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
            content = st.text_area(
                "¿Qué tienes en la cabeza?",
                placeholder="Escribe una idea, recado o tema pendiente... Puedes añadir #etiquetas.",
            )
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
        query = supabase.table("brain_dumps").select("id, user_id, content, is_common, target_id, created_at, users(name)")

        if has_household:
            res = query.or_(f"target_id.eq.{user_id},target_id.eq.{household_id}").order("created_at", desc=True).execute()
        else:
            res = query.eq("target_id", user_id).order("created_at", desc=True).execute()

        notes = res.data if res else []
    except Exception:
        st.error("No se pudieron cargar las anotaciones. Inténtalo de nuevo más tarde.")
        return

    # Diálogo de conversión (un único diálogo por rerun)
    convert_note_id = st.session_state.pop("_bd_convert_note_id", None)
    if convert_note_id:
        target_note = next((n for n in notes if str(n.get("id")) == str(convert_note_id)), None)
        if target_note is not None:
            members = fetch_household_members(supabase, household_id) if has_household else {}
            _dialog_convertir_nota_en_tarea(target_note, user_id, household_id, has_household, members)

    if not notes:
        render_empty_state(
            "Cabeza despejada",
            "No hay anotaciones pendientes en este momento.",
            "lightbulb",
        )
        return

    # Extraer todas las etiquetas disponibles
    all_tags: list[str] = []
    seen_tags: set[str] = set()
    note_tags_map: dict[str, list[str]] = {}
    for n in notes:
        nid = str(n["id"])
        tags = extraer_etiquetas(n.get("content", ""))
        note_tags_map[nid] = tags
        for tg in tags:
            if tg not in seen_tags:
                seen_tags.add(tg)
                all_tags.append(tg)

    st.subheader("Notas Actuales")

    # Barra compacta de buscador y filtros
    with st.container(border=True):
        if has_household:
            col_search, col_scope = st.columns([3, 1.3])
        else:
            col_search = st.container()
            col_scope = None

        with col_search:
            search_text = st.text_input(
                "Buscar notas",
                placeholder="Buscar por texto o #etiqueta...",
                label_visibility="collapsed",
                key="bd_filter_search",
            )

        scope_filter = "Todas"
        if col_scope is not None:
            with col_scope:
                scope_filter = st.selectbox(
                    "Ámbito",
                    ["Todas", "Personal", "Hogar"],
                    label_visibility="collapsed",
                    key="bd_filter_scope",
                )

        selected_tag = None
        if all_tags:
            tag_options = [f"#{t}" for t in all_tags]
            if st.session_state.get("bd_filter_tag") not in tag_options:
                st.session_state.pop("bd_filter_tag", None)
            if hasattr(st, "pills"):
                selected_tag = st.pills(
                    "Filtrar por etiqueta",
                    tag_options,
                    selection_mode="single",
                    key="bd_filter_tag",
                )
            elif hasattr(st, "segmented_control"):
                selected_tag = st.segmented_control(
                    "Filtrar por etiqueta",
                    tag_options,
                    key="bd_filter_tag",
                )

    needle = (search_text or "").strip().lower()
    selected_tag_clean = selected_tag.lstrip("#").lower() if isinstance(selected_tag, str) and selected_tag else None

    filtered_notes: list[dict] = []
    for note in notes:
        content_str = str(note.get("content") or "")
        tags = note_tags_map.get(str(note["id"]), [])
        if scope_filter == "Personal" and note.get("is_common"):
            continue
        if scope_filter == "Hogar" and not note.get("is_common"):
            continue
        if selected_tag_clean and selected_tag_clean not in tags:
            continue
        if needle and needle not in content_str.lower():
            continue
        filtered_notes.append(note)

    if not filtered_notes:
        render_empty_state(
            "Sin coincidencias",
            "Ninguna nota coincide con los filtros de búsqueda actuales.",
            "lightbulb",
        )
        return

    now_ref = datetime.now()
    for note in filtered_notes:
        note_id = note["id"]
        is_note_common = note["is_common"]
        author_obj = note.get("users")
        author_name = (
            (author_obj.get("name") if isinstance(author_obj, dict) else None)
            or st.session_state.get("user_name", "Usuario")
        )
        fecha_legible = formatear_fecha_nota_es(note.get("created_at"), now=now_ref)
        tags = note_tags_map.get(str(note_id), [])

        badge_html = render_badge("Hogar", "accent") if is_note_common else render_badge("Personal", "neutral")
        time_html = f'<span class="fg-note-time">{esc_html(fecha_legible)}</span>' if fecha_legible else ""
        edit_key = f"edit_mode_{note_id}"
        confirm_key = f"confirm_delete_note_{note_id}"

        with st.container(border=True):
            col1, col2 = st.columns([3.85, 1.35])
            with col1:
                header_html = "".join([
                    '<div class="fg-note-header">',
                    badge_html,
                    f'<span class="fg-note-author">{esc_html(author_name)}</span>',
                    time_html,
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
                    if tags:
                        tag_chips = "".join([
                            f'<span class="fg-tag-chip">{svg_icon("tag", size=11)}#{esc_html(tg)}</span>'
                            for tg in tags
                        ])
                        st.markdown(f'<div class="fg-note-tags">{tag_chips}</div>', unsafe_allow_html=True)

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
                if st.button(
                    "Convertir en tarea",
                    key=f"btn_convert_{note_id}",
                    icon=":material/add_task:",
                    type="secondary",
                    use_container_width=True,
                    help="Crear una tarea a partir de esta nota",
                ):
                    st.session_state["_bd_convert_note_id"] = str(note_id)
                    st.session_state.pop(confirm_key, None)
                    st.rerun()

                if note["user_id"] == user_id or is_note_common:
                    if st.button("Editar", key=f"btn_edit_{note_id}", icon=":material/edit:", type="secondary", use_container_width=True, help="Editar"):
                        st.session_state[edit_key] = True
                        st.session_state.pop(confirm_key, None)
                        st.rerun()
                    if st.button("Borrar", key=f"delete_{note_id}", icon=":material/delete:", type="secondary", use_container_width=True, help="Borrar"):
                        st.session_state[confirm_key] = True
                        st.session_state[edit_key] = False
                        st.rerun()
