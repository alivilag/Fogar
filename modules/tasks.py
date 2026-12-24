import calendar
from datetime import date, datetime, timedelta, timezone
import time

import streamlit as st

from utils.db import get_supabase
from utils.notifications import queue_notification
from utils.ui import (
    esc_html,
    render_badge,
    render_empty_state,
    render_kpi_card,
    render_page_header,
    svg_icon,
)

# ---------------------------------------------------------------------------
# Constantes de dominio
# ---------------------------------------------------------------------------

PRIORIDAD_ORDEN = {"alta": 0, "media": 1, "baja": 2}
PRIORIDAD_LABELS = {"alta": "Alta", "media": "Media", "baja": "Baja"}
PRIORIDAD_LABEL_TO_DB = {"Alta": "alta", "Media": "media", "Baja": "baja"}
PRIORIDAD_TONES = {"alta": "danger", "media": "warning", "baja": "positive"}
PRIORIDAD_OPCIONES = ["Alta", "Media", "Baja"]

RECURRENCIA_LABELS = {
    "ninguna": "Sin repetición",
    "diaria": "Diaria",
    "semanal": "Semanal",
    "mensual": "Mensual",
}
RECURRENCIA_LABEL_TO_DB = {v: k for k, v in RECURRENCIA_LABELS.items()}
RECURRENCIA_OPCIONES = ["Sin repetición", "Diaria", "Semanal", "Mensual"]
RECURRENCIAS_ACTIVAS = ("diaria", "semanal", "mensual")

VISTAS_TAREAS = [
    ":material/today: Hoy y próximas",
    ":material/checklist: Todas pendientes",
    ":material/task_alt: Completadas",
]

CACHE_TTL_MEMBERS_SECONDS = 120
_UNASSIGNED_VALUE = "__none__"


# ---------------------------------------------------------------------------
# Lógica pura (testeable sin Supabase ni sesión de Streamlit)
# ---------------------------------------------------------------------------

def parse_date_safe(value) -> date | None:
    """Convierte de forma segura un string ISO, date o datetime en date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        texto = value.strip()
        if not texto:
            return None
        if len(texto) >= 10:
            try:
                return date.fromisoformat(texto[:10])
            except ValueError:
                pass
        try:
            return datetime.fromisoformat(texto.replace("Z", "+00:00")).date()
        except ValueError:
            return None
    return None


def parse_datetime_safe(value) -> datetime | None:
    """Convierte un timestamp ISO (con o sin Z / offset) en datetime local naive."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        texto = value.strip()
        if not texto:
            return None
        try:
            dt = datetime.fromisoformat(texto.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None

    if dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


def calcular_siguiente_fecha_recurrente(
    due_date: date | str | None,
    recurrence: str,
    today: date | None = None,
) -> date | None:
    """Calcula la próxima fecha de una tarea recurrente respetando fin de mes."""
    rec = str(recurrence or "").strip().lower()
    if rec not in RECURRENCIAS_ACTIVAS:
        return None

    base = parse_date_safe(due_date) or (today or date.today())
    if rec == "diaria":
        return base + timedelta(days=1)
    if rec == "semanal":
        return base + timedelta(days=7)

    # Mensual respetando días reales del mes destino
    if base.month == 12:
        next_year = base.year + 1
        next_month = 1
    else:
        next_year = base.year
        next_month = base.month + 1
    max_day = calendar.monthrange(next_year, next_month)[1]
    return date(next_year, next_month, min(base.day, max_day))


def formatear_fecha_tarea_es(
    due_date: date | str | None,
    today: date | None = None,
) -> tuple[str, str]:
    """Devuelve (etiqueta_es, tono_badge) para la fecha límite de una tarea."""
    parsed = parse_date_safe(due_date)
    if parsed is None:
        return ("Sin fecha", "neutral")

    ref = today or date.today()
    if parsed < ref:
        return (f"Vencida · {parsed.strftime('%d/%m')}", "danger")
    if parsed == ref:
        return ("Hoy", "accent")
    if parsed == ref + timedelta(days=1):
        return ("Mañana", "warning")
    return (parsed.strftime("%d/%m/%Y"), "neutral")


def formatear_fecha_relativa_es(
    dt_value: datetime | str | None,
    now: datetime | None = None,
) -> str:
    """Formatea un timestamp en español: 'Hoy · HH:MM', 'Ayer · HH:MM' o 'DD/MM/YYYY · HH:MM'."""
    dt = parse_datetime_safe(dt_value)
    if dt is None:
        return ""

    ref = now or datetime.now()
    if ref.tzinfo is not None:
        ref = ref.astimezone().replace(tzinfo=None)

    hora = dt.strftime("%H:%M")
    if dt.date() == ref.date():
        return f"Hoy · {hora}"
    if dt.date() == ref.date() - timedelta(days=1):
        return f"Ayer · {hora}"
    return f"{dt.strftime('%d/%m/%Y')} · {hora}"


def ordenar_tareas_pendientes(tasks: list[dict]) -> list[dict]:
    """Ordena pendientes por fecha límite ascendente, prioridad Alta > Media > Baja y creación."""
    def _sort_key(item: dict):
        d = parse_date_safe(item.get("due_date"))
        prio = str(item.get("priority") or "media").strip().lower()
        return (
            0 if d is not None else 1,
            d if d is not None else date.max,
            PRIORIDAD_ORDEN.get(prio, 1),
            str(item.get("created_at") or ""),
        )

    return sorted(tasks or [], key=_sort_key)


def agrupar_tareas_pendientes(
    tasks: list[dict],
    today: date | None = None,
) -> dict[str, list[dict]]:
    """Agrupa tareas pendientes en vencidas, hoy, próximos 7 días y más adelante / sin fecha."""
    ref = today or date.today()
    limite_semana = ref + timedelta(days=7)

    grupos: dict[str, list[dict]] = {
        "vencidas": [],
        "hoy": [],
        "proximos_7": [],
        "mas_adelante": [],
    }
    for task in (tasks or []):
        d = parse_date_safe(task.get("due_date"))
        if d is None:
            grupos["mas_adelante"].append(task)
        elif d < ref:
            grupos["vencidas"].append(task)
        elif d == ref:
            grupos["hoy"].append(task)
        elif d <= limite_semana:
            grupos["proximos_7"].append(task)
        else:
            grupos["mas_adelante"].append(task)

    for clave in grupos:
        grupos[clave] = ordenar_tareas_pendientes(grupos[clave])
    return grupos


def calcular_kpis_tareas(
    pending_tasks: list[dict],
    completed_last_7_count: int,
    today: date | None = None,
) -> dict[str, int]:
    """Calcula las métricas compactas de la cabecera de Tareas."""
    ref = today or date.today()
    limite_semana = ref + timedelta(days=7)

    vencidas = 0
    hoy = 0
    esta_semana = 0
    del_hogar = 0

    for task in (pending_tasks or []):
        if task.get("is_common"):
            del_hogar += 1
        d = parse_date_safe(task.get("due_date"))
        if d is not None:
            if d < ref:
                vencidas += 1
            elif d == ref:
                hoy += 1
                esta_semana += 1
            elif d <= limite_semana:
                esta_semana += 1

    return {
        "vencidas": vencidas,
        "hoy": hoy,
        "hoy_y_vencidas": vencidas + hoy,
        "esta_semana": esta_semana,
        "del_hogar": del_hogar,
        "completadas_7d": max(0, int(completed_last_7_count or 0)),
    }


def _select_priority_chips(label: str, key: str, default_db: str = "media") -> str:
    """Selector de prioridad en chips clicables (st.pills) con fallback limpio."""
    default_label = PRIORIDAD_LABELS.get(str(default_db or "media").lower(), "Media")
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
        return PRIORIDAD_LABEL_TO_DB.get(selected, PRIORIDAD_LABEL_TO_DB.get(default_label, "media"))

    if hasattr(st, "segmented_control"):
        selected = st.segmented_control(
            label,
            PRIORIDAD_OPCIONES,
            default=default_label,
            key=key,
        )
        return PRIORIDAD_LABEL_TO_DB.get(selected, PRIORIDAD_LABEL_TO_DB.get(default_label, "media"))

    idx = PRIORIDAD_OPCIONES.index(default_label)
    selected = st.radio(label, PRIORIDAD_OPCIONES, index=idx, horizontal=True, key=key)
    return PRIORIDAD_LABEL_TO_DB.get(selected, "media")


def _has_household() -> tuple[bool, str | None]:
    hh_id = st.session_state.get("household_id")
    if hh_id and hh_id != "personal":
        return True, str(hh_id)
    return False, None


# ---------------------------------------------------------------------------
# Helpers de acceso a Supabase (reutilizables desde app.py y brain_dump.py)
# ---------------------------------------------------------------------------

def fetch_household_members(supabase, household_id: str | None) -> dict[str, str]:
    """Obtiene los miembros del hogar {user_id: nombre} con caché ligera en sesión."""
    if not household_id or household_id == "personal":
        return {}

    hh_key = str(household_id)
    cache = st.session_state.setdefault("_tasks_members_cache", {})
    cached = cache.get(hh_key)
    now_ts = time.monotonic()
    if isinstance(cached, tuple) and len(cached) == 2 and (now_ts - cached[0]) < CACHE_TTL_MEMBERS_SECONDS:
        return cached[1]

    try:
        res = (
            supabase.table("household_members")
            .select("user_id, users(name)")
            .eq("household_id", hh_key)
            .execute()
        )
        miembros: dict[str, str] = {}
        for row in (res.data or []):
            uid = row.get("user_id")
            if not uid:
                continue
            user_obj = row.get("users")
            nombre = ""
            if isinstance(user_obj, dict):
                nombre = str(user_obj.get("name") or "").strip()
            miembros[str(uid)] = nombre or "Miembro"
        cache[hh_key] = (now_ts, miembros)
        return miembros
    except Exception:
        return {}


def _apply_scope_filter(query, user_id: str, household_id: str | None):
    if household_id and household_id != "personal":
        return query.or_(f"user_id.eq.{user_id},and(is_common.eq.true,household_id.eq.{household_id})")
    return query.eq("user_id", user_id)


def _fetch_pending_tasks(supabase, user_id: str, household_id: str | None) -> list[dict] | None:
    try:
        q = (
            supabase.table("tasks")
            .select("*")
            .eq("is_completed", False)
        )
        res = _apply_scope_filter(q, user_id, household_id).execute()
        return ordenar_tareas_pendientes(res.data or [])
    except Exception:
        return None


def _fetch_completed_last_7_count(supabase, user_id: str, household_id: str | None) -> int:
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        q = (
            supabase.table("tasks")
            .select("id")
            .eq("is_completed", True)
            .gte("completed_at", cutoff)
        )
        res = _apply_scope_filter(q, user_id, household_id).execute()
        return len(res.data or [])
    except Exception:
        return 0


def _fetch_completed_tasks(supabase, user_id: str, household_id: str | None) -> list[dict] | None:
    try:
        q = (
            supabase.table("tasks")
            .select("*")
            .eq("is_completed", True)
        )
        res = _apply_scope_filter(q, user_id, household_id).order("completed_at", desc=True).execute()
        return res.data or []
    except Exception:
        return None


def completar_tarea(
    supabase,
    task: dict,
    today: date | None = None,
) -> tuple[bool, date | None]:
    """Marca una tarea como completada y crea la siguiente si es recurrente."""
    task_id = task.get("id")
    if not task_id:
        return False, None

    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        supabase.table("tasks").update({
            "is_completed": True,
            "completed_at": now_iso,
        }).eq("id", task_id).execute()
    except Exception:
        return False, None

    recurrence = str(task.get("recurrence") or "ninguna").strip().lower()
    next_due = calcular_siguiente_fecha_recurrente(
        task.get("due_date"),
        recurrence,
        today=today,
    )
    if next_due is None:
        return True, None

    is_common = bool(task.get("is_common"))
    payload = {
        "user_id": task.get("user_id"),
        "household_id": task.get("household_id") if is_common else None,
        "is_common": is_common,
        "title": str(task.get("title") or "").strip(),
        "notes": task.get("notes") or None,
        "priority": task.get("priority") or "media",
        "due_date": next_due.isoformat(),
        "assigned_to": task.get("assigned_to") if is_common else None,
        "recurrence": recurrence,
        "is_completed": False,
        "completed_at": None,
    }
    try:
        supabase.table("tasks").insert(payload).execute()
        return True, next_due
    except Exception:
        # La tarea actual ya quedó completada; devolvemos True sin fecha para no bloquear al usuario.
        return True, None


def restaurar_tarea(supabase, task_id: str) -> bool:
    """Devuelve una tarea completada al estado pendiente."""
    try:
        supabase.table("tasks").update({
            "is_completed": False,
            "completed_at": None,
        }).eq("id", task_id).execute()
        return True
    except Exception:
        return False


def borrar_tarea(supabase, task_id: str) -> bool:
    """Elimina permanentemente una tarea por su id."""
    try:
        supabase.table("tasks").delete().eq("id", task_id).execute()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Diálogos: Nueva tarea y Editar tarea
# ---------------------------------------------------------------------------

def _render_task_form_fields(
    prefix: str,
    has_hh: bool,
    members: dict[str, str],
    initial: dict | None = None,
) -> dict:
    init = initial or {}
    title = st.text_input(
        "Título",
        value=str(init.get("title") or ""),
        placeholder="Ej. Comprar filtros de café, llamar al pediatra...",
        key=f"{prefix}_title",
    )
    notes = st.text_area(
        "Notas (opcional)",
        value=str(init.get("notes") or ""),
        placeholder="Detalles, enlaces o pasos adicionales...",
        height=88,
        key=f"{prefix}_notes",
    )

    is_common = bool(init.get("is_common", False)) if has_hh else False
    if has_hh:
        ambito_opts = ["Personal", "Hogar"]
        ambito_idx = 1 if is_common else 0
        ambito = st.radio(
            "Ámbito",
            ambito_opts,
            index=ambito_idx,
            horizontal=True,
            key=f"{prefix}_scope",
        )
        is_common = ambito == "Hogar"

    priority_db = _select_priority_chips(
        "Prioridad",
        key=f"{prefix}_priority",
        default_db=str(init.get("priority") or "media"),
    )

    init_due = parse_date_safe(init.get("due_date"))
    col_has_due, col_due_val = st.columns([1, 1.3], vertical_alignment="bottom")
    with col_has_due:
        has_due = st.checkbox(
            "Añadir fecha límite",
            value=init_due is not None,
            key=f"{prefix}_has_due",
        )
    due_val = None
    with col_due_val:
        if has_due:
            due_val = st.date_input(
                "Fecha límite",
                value=init_due or date.today(),
                format="DD/MM/YYYY",
                key=f"{prefix}_due_date",
            )

    init_rec_db = str(init.get("recurrence") or "ninguna").lower()
    init_rec_label = RECURRENCIA_LABELS.get(init_rec_db, "Sin repetición")
    rec_label = st.selectbox(
        "Recurrencia",
        RECURRENCIA_OPCIONES,
        index=RECURRENCIA_OPCIONES.index(init_rec_label),
        key=f"{prefix}_recurrence",
    )
    recurrence_db = RECURRENCIA_LABEL_TO_DB.get(rec_label, "ninguna")

    assigned_to = None
    if is_common and has_hh:
        member_ids = [_UNASSIGNED_VALUE] + list(members.keys())
        member_labels = {_UNASSIGNED_VALUE: "Sin asignar"}
        for uid, uname in members.items():
            member_labels[uid] = uname

        init_assigned = str(init.get("assigned_to") or "")
        assigned_idx = member_ids.index(init_assigned) if init_assigned in member_ids else 0
        sel_assigned = st.selectbox(
            "Asignado a",
            member_ids,
            index=assigned_idx,
            format_func=lambda x: member_labels.get(x, "Sin asignar"),
            key=f"{prefix}_assigned",
        )
        assigned_to = None if sel_assigned == _UNASSIGNED_VALUE else sel_assigned

    return {
        "title": title,
        "notes": notes,
        "is_common": is_common,
        "priority": priority_db,
        "due_date": due_val.isoformat() if (has_due and due_val is not None) else None,
        "recurrence": recurrence_db,
        "assigned_to": assigned_to,
    }


@st.dialog("Nueva tarea")
def _dialog_nueva_tarea(user_id: str, household_id: str | None, has_hh: bool, members: dict[str, str]) -> None:
    supabase = get_supabase()
    if supabase is None:
        return

    fields = _render_task_form_fields("dlg_new_task", has_hh, members, initial={"priority": "media"})
    col_save, col_cancel = st.columns(2)
    with col_save:
        if st.button("Crear tarea", type="primary", icon=":material/add:", use_container_width=True, key="dlg_new_task_save"):
            clean_title = (fields["title"] or "").strip()
            if not clean_title:
                st.warning("El título de la tarea no puede estar vacío.")
                return

            clean_notes = (fields["notes"] or "").strip() or None
            is_common = bool(fields["is_common"]) and has_hh
            payload = {
                "user_id": user_id,
                "household_id": household_id if is_common else None,
                "is_common": is_common,
                "title": clean_title,
                "notes": clean_notes,
                "priority": fields["priority"],
                "due_date": fields["due_date"],
                "assigned_to": fields["assigned_to"] if is_common else None,
                "recurrence": fields["recurrence"],
                "is_completed": False,
                "completed_at": None,
            }
            try:
                supabase.table("tasks").insert(payload).execute()
                queue_notification("Tarea creada.", level="success")
                st.rerun()
            except Exception:
                st.error("No se pudo crear la tarea. Revisa tu conexión e inténtalo de nuevo.")
    with col_cancel:
        if st.button("Cancelar", type="secondary", use_container_width=True, key="dlg_new_task_cancel"):
            st.rerun()


@st.dialog("Editar tarea")
def _dialog_editar_tarea(task: dict, household_id: str | None, has_hh: bool, members: dict[str, str]) -> None:
    supabase = get_supabase()
    if supabase is None:
        return

    task_id = task["id"]
    fields = _render_task_form_fields(f"dlg_edit_task_{task_id}", has_hh, members, initial=task)
    col_save, col_cancel = st.columns(2)
    with col_save:
        if st.button("Guardar cambios", type="primary", icon=":material/save:", use_container_width=True, key=f"dlg_edit_save_{task_id}"):
            clean_title = (fields["title"] or "").strip()
            if not clean_title:
                st.warning("El título de la tarea no puede estar vacío.")
                return

            clean_notes = (fields["notes"] or "").strip() or None
            is_common = bool(fields["is_common"]) and has_hh
            payload = {
                "household_id": household_id if is_common else None,
                "is_common": is_common,
                "title": clean_title,
                "notes": clean_notes,
                "priority": fields["priority"],
                "due_date": fields["due_date"],
                "assigned_to": fields["assigned_to"] if is_common else None,
                "recurrence": fields["recurrence"],
            }
            try:
                supabase.table("tasks").update(payload).eq("id", task_id).execute()
                queue_notification("Tarea actualizada.", level="success")
                st.rerun()
            except Exception:
                st.error("No se pudo actualizar la tarea. Inténtalo de nuevo.")
    with col_cancel:
        if st.button("Cancelar", type="secondary", use_container_width=True, key=f"dlg_edit_cancel_{task_id}"):
            st.rerun()


# ---------------------------------------------------------------------------
# Renderizado de tarjetas de tarea
# ---------------------------------------------------------------------------

def _build_task_badges_html(
    task: dict,
    members: dict[str, str],
    today: date,
    is_completed: bool = False,
) -> str:
    badges: list[str] = []

    prio = str(task.get("priority") or "media").lower()
    badges.append(render_badge(PRIORIDAD_LABELS.get(prio, "Media"), PRIORIDAD_TONES.get(prio, "warning")))

    if task.get("is_common"):
        badges.append(render_badge("Hogar", "accent", icon_name="home"))
    else:
        badges.append(render_badge("Personal", "neutral"))

    if is_completed:
        comp_txt = formatear_fecha_relativa_es(task.get("completed_at"))
        if comp_txt:
            badges.append(render_badge(f"Completada · {comp_txt}", "positive", icon_name="check_circle"))
    else:
        due_label, due_tone = formatear_fecha_tarea_es(task.get("due_date"), today=today)
        if task.get("due_date") or due_label != "Sin fecha":
            badges.append(render_badge(due_label, due_tone, icon_name="calendar"))

    assigned_uid = task.get("assigned_to")
    if task.get("is_common") and assigned_uid:
        assigned_name = members.get(str(assigned_uid), "Miembro")
        badges.append(render_badge(assigned_name, "neutral", icon_name="user"))

    rec = str(task.get("recurrence") or "ninguna").lower()
    if rec in RECURRENCIAS_ACTIVAS:
        badges.append(render_badge(RECURRENCIA_LABELS.get(rec, rec.capitalize()), "accent", icon_name="repeat"))

    return "".join(badges)


def _render_pending_task_card(
    supabase,
    task: dict,
    members: dict[str, str],
    today: date,
    key_prefix: str,
) -> None:
    task_id = str(task["id"])
    confirm_key = f"_tasks_confirm_del_{task_id}"
    title = str(task.get("title") or "").strip() or "Sin título"
    notes = str(task.get("notes") or "").strip()
    badges_html = _build_task_badges_html(task, members, today=today, is_completed=False)

    with st.container(border=True):
        c_chk, c_body, c_act = st.columns([0.48, 4.3, 1.15], vertical_alignment="center")
        with c_chk:
            if st.button(
                "",
                icon=":material/radio_button_unchecked:",
                type="secondary",
                key=f"{key_prefix}_done_{task_id}",
                help="Marcar como completada",
                use_container_width=True,
            ):
                ok, next_due = completar_tarea(supabase, task, today=today)
                if ok:
                    if next_due is not None:
                        queue_notification(
                            f"Tarea completada. Próxima repetición programada para el {next_due.strftime('%d/%m/%Y')}.",
                            level="success",
                        )
                    else:
                        queue_notification("Tarea completada.", level="success")
                    st.rerun()
                else:
                    st.error("No se pudo completar la tarea. Inténtalo de nuevo.")

        with c_body:
            notes_html = f'<div class="fg-task-notes">{esc_html(notes)}</div>' if notes else ""
            card_html = "".join([
                f'<div class="fg-task-title">{esc_html(title)}</div>',
                notes_html,
                f'<div class="fg-task-badges">{badges_html}</div>',
            ])
            st.markdown(card_html, unsafe_allow_html=True)

        with c_act:
            b_edit, b_del = st.columns(2)
            with b_edit:
                if st.button(
                    "",
                    icon=":material/edit:",
                    type="secondary",
                    key=f"{key_prefix}_edit_{task_id}",
                    help="Editar tarea",
                    use_container_width=True,
                ):
                    st.session_state["_tasks_edit_id"] = task_id
                    st.session_state.pop(confirm_key, None)
                    st.rerun()
            with b_del:
                if st.button(
                    "",
                    icon=":material/delete:",
                    type="secondary",
                    key=f"{key_prefix}_del_{task_id}",
                    help="Borrar tarea",
                    use_container_width=True,
                ):
                    st.session_state[confirm_key] = True
                    st.rerun()

        if st.session_state.get(confirm_key, False):
            st.warning("¿Seguro que quieres borrar esta tarea?")
            y_col, n_col = st.columns(2)
            with y_col:
                if st.button(
                    "Confirmar",
                    type="primary",
                    icon=":material/delete:",
                    key=f"{key_prefix}_del_yes_{task_id}",
                    use_container_width=True,
                ):
                    if borrar_tarea(supabase, task_id):
                        st.session_state.pop(confirm_key, None)
                        queue_notification("Tarea eliminada.", level="success")
                        st.rerun()
                    else:
                        st.error("No se pudo eliminar la tarea. Inténtalo de nuevo.")
            with n_col:
                if st.button(
                    "Cancelar",
                    type="secondary",
                    key=f"{key_prefix}_del_no_{task_id}",
                    use_container_width=True,
                ):
                    st.session_state.pop(confirm_key, None)
                    st.rerun()


def _render_completed_task_card(
    supabase,
    task: dict,
    members: dict[str, str],
    today: date,
) -> None:
    task_id = str(task["id"])
    confirm_key = f"_tasks_confirm_del_done_{task_id}"
    title = str(task.get("title") or "").strip() or "Sin título"
    badges_html = _build_task_badges_html(task, members, today=today, is_completed=True)

    with st.container(border=True):
        c_body, c_act = st.columns([4.2, 1.55], vertical_alignment="center")
        with c_body:
            card_html = "".join([
                f'<div class="fg-task-title-done">{esc_html(title)}</div>',
                f'<div class="fg-task-badges">{badges_html}</div>',
            ])
            st.markdown(card_html, unsafe_allow_html=True)

        with c_act:
            b_rest, b_del = st.columns([1.4, 0.7])
            with b_rest:
                if st.button(
                    "Restaurar",
                    icon=":material/undo:",
                    type="secondary",
                    key=f"done_restore_{task_id}",
                    use_container_width=True,
                ):
                    if restaurar_tarea(supabase, task_id):
                        queue_notification("Tarea restaurada a pendientes.", level="success")
                        st.rerun()
                    else:
                        st.error("No se pudo restaurar la tarea. Inténtalo de nuevo.")
            with b_del:
                if st.button(
                    "",
                    icon=":material/delete:",
                    type="secondary",
                    key=f"done_del_{task_id}",
                    help="Borrar tarea",
                    use_container_width=True,
                ):
                    st.session_state[confirm_key] = True
                    st.rerun()

        if st.session_state.get(confirm_key, False):
            st.warning("¿Seguro que quieres borrar definitivamente esta tarea completada?")
            y_col, n_col = st.columns(2)
            with y_col:
                if st.button(
                    "Confirmar",
                    type="primary",
                    icon=":material/delete:",
                    key=f"done_del_yes_{task_id}",
                    use_container_width=True,
                ):
                    if borrar_tarea(supabase, task_id):
                        st.session_state.pop(confirm_key, None)
                        queue_notification("Tarea eliminada.", level="success")
                        st.rerun()
                    else:
                        st.error("No se pudo eliminar la tarea. Inténtalo de nuevo.")
            with n_col:
                if st.button(
                    "Cancelar",
                    type="secondary",
                    key=f"done_del_no_{task_id}",
                    use_container_width=True,
                ):
                    st.session_state.pop(confirm_key, None)
                    st.rerun()


def _render_section_heading(title: str, count: int, tone: str = "neutral") -> None:
    html_head = "".join([
        '<div class="fg-task-section-head">',
        f'<span>{esc_html(title)}</span>',
        render_badge(str(count), tone),
        '</div>',
    ])
    st.markdown(html_head, unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Subvistas bajo demanda
# ---------------------------------------------------------------------------

def _render_view_hoy_y_proximas(
    supabase,
    pending_tasks: list[dict],
    members: dict[str, str],
    today: date,
) -> None:
    if not pending_tasks:
        render_empty_state(
            "Todo al día",
            "No tienes tareas pendientes. Usa la barra rápida o el botón '+ Nueva tarea' para añadir una.",
            "check_circle",
        )
        return

    grupos = agrupar_tareas_pendientes(pending_tasks, today=today)
    secciones = [
        ("Vencidas", grupos["vencidas"], "danger", "sec_venc"),
        ("Hoy", grupos["hoy"], "accent", "sec_hoy"),
        ("Próximos 7 días", grupos["proximos_7"], "warning", "sec_prox"),
        ("Más adelante / Sin fecha", grupos["mas_adelante"], "neutral", "sec_fut"),
    ]

    for titulo, items, tone, prefix in secciones:
        if not items:
            continue
        _render_section_heading(titulo, len(items), tone=tone)
        for task in items:
            _render_pending_task_card(supabase, task, members, today, key_prefix=prefix)


def _render_view_todas_pendientes(
    supabase,
    pending_tasks: list[dict],
    has_hh: bool,
    members: dict[str, str],
    today: date,
) -> None:
    if not pending_tasks:
        render_empty_state(
            "Sin tareas pendientes",
            "Cuando añadas nuevas tareas, aparecerán aquí con filtros de búsqueda.",
            "check_circle",
        )
        return

    with st.container(border=True):
        if has_hh:
            f_txt, f_amb, f_prio, f_resp = st.columns([2.2, 1.1, 1.1, 1.3])
        else:
            f_txt, f_prio = st.columns([3, 1.3])
            f_amb = None
            f_resp = None

        with f_txt:
            search_q = st.text_input(
                "Buscar",
                placeholder="Buscar por título o notas...",
                label_visibility="collapsed",
                key="tasks_filter_search",
            )
        ambito_sel = "Todas"
        if f_amb is not None:
            with f_amb:
                ambito_sel = st.selectbox(
                    "Ámbito",
                    ["Todas", "Personal", "Hogar"],
                    label_visibility="collapsed",
                    key="tasks_filter_scope",
                )
        with f_prio:
            prio_sel = st.selectbox(
                "Prioridad",
                ["Todas", "Alta", "Media", "Baja"],
                label_visibility="collapsed",
                key="tasks_filter_priority",
            )
        resp_sel = "Todos"
        if f_resp is not None:
            with f_resp:
                resp_options = ["Todos", "Sin asignar"] + list(members.keys())
                resp_labels = {"Todos": "Responsable: Todos", "Sin asignar": "Sin asignar"}
                for uid, uname in members.items():
                    resp_labels[uid] = uname
                resp_sel = st.selectbox(
                    "Responsable",
                    resp_options,
                    format_func=lambda x: resp_labels.get(x, x),
                    label_visibility="collapsed",
                    key="tasks_filter_assigned",
                )

    needle = (search_q or "").strip().lower()
    filtradas: list[dict] = []
    for task in pending_tasks:
        if needle:
            haystack = f"{task.get('title') or ''} {task.get('notes') or ''}".lower()
            if needle not in haystack:
                continue
        if ambito_sel == "Personal" and task.get("is_common"):
            continue
        if ambito_sel == "Hogar" and not task.get("is_common"):
            continue
        if prio_sel != "Todas":
            if str(task.get("priority") or "media").lower() != PRIORIDAD_LABEL_TO_DB.get(prio_sel):
                continue
        if resp_sel == "Sin asignar" and task.get("assigned_to"):
            continue
        if resp_sel not in ("Todos", "Sin asignar") and str(task.get("assigned_to") or "") != resp_sel:
            continue
        filtradas.append(task)

    if not filtradas:
        render_empty_state(
            "Sin coincidencias",
            "Ninguna tarea pendiente coincide con los filtros actuales.",
            "check_circle",
        )
        return

    _render_section_heading("Tareas pendientes", len(filtradas), tone="neutral")
    for task in filtradas:
        _render_pending_task_card(supabase, task, members, today, key_prefix="all_pend")


def _render_view_completadas(
    supabase,
    user_id: str,
    household_id: str | None,
    members: dict[str, str],
    today: date,
) -> None:
    completed = _fetch_completed_tasks(supabase, user_id, household_id)
    if completed is None:
        st.error("No se pudieron cargar las tareas completadas. Inténtalo de nuevo más tarde.")
        return

    if not completed:
        render_empty_state(
            "Sin tareas completadas",
            "Aquí aparecerán las tareas que vayas marcando como hechas.",
            "check_circle",
        )
        return

    cutoff_30 = datetime.now() - timedelta(days=30)
    antiguas = [
        t for t in completed
        if (parse_datetime_safe(t.get("completed_at")) or datetime.now()) < cutoff_30
    ]
    targets_to_purge = antiguas if antiguas else completed
    purge_label = (
        f"Vaciar antiguas ({len(antiguas)})"
        if antiguas
        else "Vaciar completadas"
    )
    purge_warning = (
        f"¿Seguro que quieres eliminar {len(antiguas)} tareas completadas hace más de 30 días?"
        if antiguas
        else f"No hay completadas con más de 30 días. ¿Eliminar las {len(completed)} tareas completadas actuales?"
    )

    h_col, p_col = st.columns([3.4, 1.4], vertical_alignment="center")
    with h_col:
        _render_section_heading("Completadas", len(completed), tone="positive")
    with p_col:
        if st.button(
            purge_label,
            icon=":material/delete_sweep:",
            type="secondary",
            use_container_width=True,
            key="tasks_btn_purge_old",
        ):
            st.session_state["_tasks_confirm_purge"] = True
            st.rerun()

    if st.session_state.get("_tasks_confirm_purge", False):
        st.warning(purge_warning)
        py_col, pn_col = st.columns(2)
        with py_col:
            if st.button(
                "Confirmar borrado",
                type="primary",
                icon=":material/delete:",
                use_container_width=True,
                key="tasks_confirm_purge_yes",
            ):
                ids_to_del = [t["id"] for t in targets_to_purge if t.get("id")]
                try:
                    supabase.table("tasks").delete().in_("id", ids_to_del).execute()
                    st.session_state.pop("_tasks_confirm_purge", None)
                    queue_notification(f"Se eliminaron {len(ids_to_del)} tareas completadas.", level="success")
                    st.rerun()
                except Exception:
                    st.error("No se pudieron eliminar las tareas completadas. Inténtalo de nuevo.")
        with pn_col:
            if st.button(
                "Cancelar",
                type="secondary",
                use_container_width=True,
                key="tasks_confirm_purge_no",
            ):
                st.session_state.pop("_tasks_confirm_purge", None)
                st.rerun()

    for task in completed:
        _render_completed_task_card(supabase, task, members, today)


# ---------------------------------------------------------------------------
# Punto de entrada principal del módulo
# ---------------------------------------------------------------------------

def render_ui() -> None:
    supabase = get_supabase()
    if supabase is None:
        return

    user_id = str(st.session_state.user.id)
    has_hh, household_id = _has_household()
    members = fetch_household_members(supabase, household_id) if has_hh else {}
    today = date.today()

    # Cabecera + botón protagonista
    col_head, col_cta = st.columns([4, 1.45], vertical_alignment="center")
    with col_head:
        render_page_header(
            "Tareas",
            "Organiza pendientes personales y rutinas del hogar",
            "check_circle",
        )
    with col_cta:
        open_new = st.button(
            "Nueva tarea",
            icon=":material/add:",
            type="primary",
            use_container_width=True,
            key="tasks_btn_new",
        )

    # Captura rápida en 1 línea
    with st.container(border=True):
        with st.form("quick_add_task_form", clear_on_submit=True, border=False):
            if has_hh:
                q_title, q_scope, q_btn = st.columns([3.5, 1.35, 1.0], vertical_alignment="center")
            else:
                q_title, q_btn = st.columns([4.6, 1.1], vertical_alignment="center")
                q_scope = None

            with q_title:
                quick_title = st.text_input(
                    "Captura rápida",
                    placeholder="Captura rápida: añade una tarea y pulsa Añadir...",
                    label_visibility="collapsed",
                    key="quick_task_title",
                )
            quick_is_common = False
            if q_scope is not None:
                with q_scope:
                    quick_scope = st.radio(
                        "Ámbito",
                        ["Personal", "Hogar"],
                        horizontal=True,
                        label_visibility="collapsed",
                        key="quick_task_scope",
                    )
                    quick_is_common = quick_scope == "Hogar"
            with q_btn:
                submitted = st.form_submit_button(
                    "Añadir",
                    type="primary",
                    icon=":material/add:",
                    use_container_width=True,
                )

            if submitted:
                clean_qt = (quick_title or "").strip()
                if not clean_qt:
                    st.warning("Escribe un título antes de añadir la tarea.")
                else:
                    payload = {
                        "user_id": user_id,
                        "household_id": household_id if (quick_is_common and has_hh) else None,
                        "is_common": bool(quick_is_common and has_hh),
                        "title": clean_qt,
                        "notes": None,
                        "priority": "media",
                        "due_date": None,
                        "assigned_to": None,
                        "recurrence": "ninguna",
                        "is_completed": False,
                        "completed_at": None,
                    }
                    try:
                        supabase.table("tasks").insert(payload).execute()
                        queue_notification("Tarea añadida.", level="success")
                        st.rerun()
                    except Exception:
                        st.error("No se pudo añadir la tarea. Revisa tu conexión e inténtalo de nuevo.")

    # Cargar pendientes + conteo ligero de completadas últimos 7 días
    pending_tasks = _fetch_pending_tasks(supabase, user_id, household_id)
    if pending_tasks is None:
        st.error("No se pudieron cargar las tareas. Inténtalo de nuevo más tarde.")
        return
    completed_7d_count = _fetch_completed_last_7_count(supabase, user_id, household_id)

    # Abrir como máximo un diálogo por rerun
    edit_id = st.session_state.pop("_tasks_edit_id", None)
    if open_new:
        _dialog_nueva_tarea(user_id, household_id, has_hh, members)
    elif edit_id:
        target_task = next((t for t in pending_tasks if str(t.get("id")) == str(edit_id)), None)
        if target_task is not None:
            _dialog_editar_tarea(target_task, household_id, has_hh, members)

    # 4 KPIs compactos
    kpis = calcular_kpis_tareas(pending_tasks, completed_7d_count, today=today)
    if kpis["vencidas"] > 0:
        kpi_today_tone = "danger"
        kpi_today_sub = (
            "1 vencida" if kpis["vencidas"] == 1 else f"{kpis['vencidas']} vencidas"
        )
        if kpis["hoy"] > 0:
            kpi_today_sub = f"{kpi_today_sub} · {kpis['hoy']} hoy"
    elif kpis["hoy"] > 0:
        kpi_today_tone = "accent"
        kpi_today_sub = "Pendientes para hoy"
    else:
        kpi_today_tone = "neutral"
        kpi_today_sub = "Nada urgente hoy"

    k1, k2, k3, k4 = st.columns(4)
    with k1:
        render_kpi_card(
            label="Para hoy / vencidas",
            value=str(kpis["hoy_y_vencidas"]),
            subtitle=kpi_today_sub,
            icon_name="clock",
            tone=kpi_today_tone,
        )
    with k2:
        render_kpi_card(
            label="Esta semana",
            value=str(kpis["esta_semana"]),
            subtitle="Próximos 7 días",
            icon_name="calendar",
            tone="warning" if kpis["esta_semana"] > 0 else "neutral",
        )
    with k3:
        render_kpi_card(
            label="Del hogar",
            value=str(kpis["del_hogar"]),
            subtitle="Pendientes compartidas",
            icon_name="home",
            tone="accent" if kpis["del_hogar"] > 0 else "neutral",
        )
    with k4:
        render_kpi_card(
            label="Completadas",
            value=str(kpis["completadas_7d"]),
            subtitle="Últimos 7 días",
            icon_name="check_circle",
            tone="positive" if kpis["completadas_7d"] > 0 else "neutral",
        )

    st.markdown("<div style='height:0.45rem;'></div>", unsafe_allow_html=True)

    # Selector de vistas unificado (carga bajo demanda)
    if st.session_state.get("tasks_active_view") not in VISTAS_TAREAS:
        st.session_state["tasks_active_view"] = VISTAS_TAREAS[0]

    if hasattr(st, "segmented_control"):
        vista = st.segmented_control(
            "Vista",
            VISTAS_TAREAS,
            default=VISTAS_TAREAS[0],
            label_visibility="collapsed",
            key="tasks_active_view",
        )
    else:
        vista = st.radio(
            "Vista",
            VISTAS_TAREAS,
            horizontal=True,
            label_visibility="collapsed",
            key="tasks_active_view",
        )

    if not vista:
        vista = VISTAS_TAREAS[0]

    if vista == VISTAS_TAREAS[0]:
        _render_view_hoy_y_proximas(supabase, pending_tasks, members, today)
    elif vista == VISTAS_TAREAS[1]:
        _render_view_todas_pendientes(supabase, pending_tasks, has_hh, members, today)
    elif vista == VISTAS_TAREAS[2]:
        _render_view_completadas(supabase, user_id, household_id, members, today)
