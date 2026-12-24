import calendar
from datetime import date, datetime
import os
import streamlit as st

from utils.db import get_supabase
from utils.notifications import flush_notifications, queue_notification
from utils.ui import (
    esc_html,
    load_design_system,
    render_badge,
    render_kpi_card,
    svg_icon,
)
from modules import auth

_ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon-192.png")
_PAGE_ICON = _ICON_PATH if os.path.isfile(_ICON_PATH) else None
st.set_page_config(
    page_title="Fogar",
    page_icon=_PAGE_ICON,
    layout="wide",
    initial_sidebar_state="auto",
)

_CATEGORIAS_TECNICAS = ("Cuentas por cobrar", "Cuentas por pagar", "Liquidación")

_DIAS_SEMANA_ES = {
    0: "Lunes",
    1: "Martes",
    2: "Miércoles",
    3: "Jueves",
    4: "Viernes",
    5: "Sábado",
    6: "Domingo",
}

_MESES_ES = {
    1: "enero",
    2: "febrero",
    3: "marzo",
    4: "abril",
    5: "mayo",
    6: "junio",
    7: "julio",
    8: "agosto",
    9: "septiembre",
    10: "octubre",
    11: "noviembre",
    12: "diciembre",
}

_NAV_ITEMS = [
    ("home", "Inicio", ":material/dashboard:", "dashboard"),
    ("finance", "Finanzas", ":material/account_balance_wallet:", "wallet"),
    ("tasks", "Tareas", ":material/check_circle:", "check_circle"),
    ("meals", "Comidas", ":material/restaurant_menu:", "meals"),
    ("brain_dump", "Descarga Mental", ":material/lightbulb:", "lightbulb"),
    ("cycle", "Ciclo", ":material/favorite:", "heart"),
]

_PHASE_TONE_MAP = {
    "Fase Menstrual": "danger",
    "Fase Folicular": "positive",
    "Fase Ovulatoria": "warning",
    "Fase Lútea": "accent",
}


def _safe_float(value, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
        if num != num or num in (float("inf"), float("-inf")):
            return default
        return num
    except (TypeError, ValueError):
        return default


def _format_eur(amount: float) -> str:
    val = _safe_float(amount, 0.0)
    if abs(val) < 0.005:
        val = 0.0
    formateado = f"{val:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"{formateado} €"


def _has_household() -> bool:
    hh_id = st.session_state.get("household_id")
    return bool(hh_id and hh_id != "personal")


def _clean_household_name(raw_name) -> str:
    text = str(raw_name or "").strip()
    if text.startswith("Hogar:"):
        text = text[len("Hogar:"):].strip()
    for ch in ("🏠", "👤", "🏘️"):
        text = text.replace(ch, "")
    return text.strip()


def _display_household_label() -> str:
    if not _has_household():
        return "Sin hogar asignado"
    cleaned = _clean_household_name(st.session_state.get("household_name"))
    if not cleaned or cleaned.lower() in ("espacio personal", "sin hogar asignado"):
        return "Mi Hogar"
    return cleaned


def _greeting_for_hour(hour: int) -> str:
    if hour < 12:
        return "Buenos días"
    if hour < 20:
        return "Buenas tardes"
    return "Buenas noches"


def _format_today_es(today: date) -> str:
    dia_sem = _DIAS_SEMANA_ES.get(today.weekday(), "")
    mes = _MESES_ES.get(today.month, "")
    return f"{dia_sem}, {today.day} de {mes} de {today.year}"


def _render_nav_entry(page_key: str, label: str, mat_icon: str, svg_name: str, current_page: str) -> None:
    if current_page == page_key:
        active_html = "".join([
            '<div class="fg-nav-active">',
            svg_icon(svg_name, size=18),
            f'<span>{esc_html(label)}</span>',
            '</div>',
        ])
        st.markdown(active_html, unsafe_allow_html=True)
    else:
        if st.button(label, icon=mat_icon, type="secondary", use_container_width=True, key=f"nav_{page_key}"):
            st.session_state.current_page = page_key
            st.rerun()


def render_sidebar() -> None:
    current_page = st.session_state.get("current_page", "home")
    user_name = str(st.session_state.get("user_name") or "Usuario").strip() or "Usuario"
    initial = user_name[0].upper() if user_name else "U"
    hh_label = _display_household_label()
    hh_icon = "home" if _has_household() else "users"
    user_households = st.session_state.get("user_households") or []

    with st.sidebar:
        brand_html = "".join([
            '<div class="fg-sidebar-brand">',
            f'<span class="fg-brand-mark">{svg_icon("home", size=19, color="#FFFFFF")}</span>',
            '<span class="fg-brand-name">Fogar</span>',
            '</div>',
        ])
        st.markdown(brand_html, unsafe_allow_html=True)

        if len(user_households) >= 2:
            hh_map = {h["id"]: h["name"] for h in user_households if h.get("id")}
            hh_ids = list(hh_map.keys())
            active_id = str(st.session_state.get("active_household_id") or st.session_state.get("household_id") or "")
            if active_id not in hh_ids:
                active_id = hh_ids[0]
            if st.session_state.get("sidebar_hh_select") not in hh_ids:
                st.session_state["sidebar_hh_select"] = active_id

            st.markdown('<div class="fg-sidebar-hh-select">', unsafe_allow_html=True)
            selected_hh_id = st.selectbox(
                "Hogar activo",
                hh_ids,
                format_func=lambda hid: hh_map.get(hid, hid),
                label_visibility="collapsed",
                key="sidebar_hh_select",
            )
            st.markdown('</div>', unsafe_allow_html=True)

            if selected_hh_id and selected_hh_id != active_id:
                selected_name = hh_map.get(selected_hh_id, "Mi Hogar")
                auth.set_active_household(selected_hh_id, selected_name, clear_caches=True)
                queue_notification(f"Hogar activo cambiado a '{selected_name}'.", level="info")
                st.rerun()
        else:
            st.markdown(
                "".join([
                    '<div class="fg-hh-pill">',
                    svg_icon(hh_icon, size=13),
                    f'<span>{esc_html(hh_label)}</span>',
                    '</div>',
                ]),
                unsafe_allow_html=True,
            )

        st.markdown('<div class="fg-sidebar-section-label">Navegación</div>', unsafe_allow_html=True)

        for page_key, label, mat_icon, svg_name in _NAV_ITEMS:
            _render_nav_entry(page_key, label, mat_icon, svg_name, current_page)

        _render_nav_entry("households", "Hogar y Perfil", ":material/home:", "home", current_page)

        st.divider()

        user_html = "".join([
            '<div class="fg-user-chip">',
            f'<span class="fg-user-avatar">{esc_html(initial)}</span>',
            '<div class="fg-user-meta">',
            f'<div class="fg-user-name">{esc_html(user_name)}</div>',
            f'<div class="fg-user-role">{esc_html(hh_label)}</div>',
            '</div>',
            '</div>',
        ])
        st.markdown(user_html, unsafe_allow_html=True)

        if st.button("Cerrar sesión", icon=":material/logout:", type="secondary", use_container_width=True, key="sidebar_logout"):
            auth.logout()
            queue_notification("Sesión cerrada.", level="info")
            st.rerun()


def _fetch_dashboard_data(supabase, user_id: str, household_id: str | None) -> dict:
    hoy = date.today()
    has_hh = bool(household_id and household_id != "personal")
    dia_hoy = _DIAS_SEMANA_ES.get(hoy.weekday(), "Lunes")

    data = {
        "ingresos_mes": 0.0,
        "gastos_mes": 0.0,
        "balance_mes": 0.0,
        "total_ahorrado": 0.0,
        "num_cuentas": 0,
        "monthly_goal": 0.0,
        "cycle_active": False,
        "cycle_phase": "",
        "cycle_day": 0,
        "cycle_avg": 28,
        "cycle_tone": "accent",
        "dia_hoy": dia_hoy,
        "menu_comida": "",
        "menu_cena": "",
        "total_notes": 0,
        "recent_notes": [],
        "today_tasks": [],
        "today_tasks_total": 0,
        "overdue_tasks_count": 0,
    }

    # 1. Movimientos reales del mes actual
    try:
        _, ultimo_dia = calendar.monthrange(hoy.year, hoy.month)
        inicio_mes = f"{hoy.year}-{hoy.month:02d}-01T00:00:00"
        fin_mes = f"{hoy.year}-{hoy.month:02d}-{ultimo_dia:02d}T23:59:59.999999"
        res_tx = (
            supabase.table("transactions")
            .select("type, amount, category")
            .eq("user_id", user_id)
            .gte("created_at", inicio_mes)
            .lte("created_at", fin_mes)
            .execute()
        )
        ingresos = 0.0
        gastos = 0.0
        for row in (res_tx.data or []):
            if row.get("category") in _CATEGORIAS_TECNICAS:
                continue
            amt = _safe_float(row.get("amount"), 0.0)
            if row.get("type") == "ingreso":
                ingresos += amt
            elif row.get("type") == "gasto":
                gastos += amt
        data["ingresos_mes"] = round(ingresos, 2)
        data["gastos_mes"] = round(gastos, 2)
        data["balance_mes"] = round(ingresos - gastos, 2)
    except Exception:
        pass

    # 2. Ahorros y objetivo mensual
    try:
        res_sav = supabase.table("savings").select("amount").eq("user_id", user_id).execute()
        ahorros = res_sav.data or []
        data["num_cuentas"] = len(ahorros)
        data["total_ahorrado"] = round(sum(_safe_float(s.get("amount"), 0.0) for s in ahorros), 2)
    except Exception:
        pass

    try:
        res_goal = supabase.table("users").select("monthly_savings_goal").eq("id", user_id).execute()
        if res_goal.data:
            data["monthly_goal"] = max(0.0, _safe_float(res_goal.data[0].get("monthly_savings_goal"), 0.0))
    except Exception:
        pass

    # 3. Estado del ciclo (si existe un ciclo activo)
    try:
        res_cycle = (
            supabase.table("cycles")
            .select("start_date")
            .eq("user_id", user_id)
            .is_("end_date", "null")
            .limit(1)
            .execute()
        )
        if res_cycle.data:
            raw_start = res_cycle.data[0].get("start_date")
            start_dt = date.fromisoformat(str(raw_start)[:10])
            from modules.cycle import get_current_phase, get_cycle_stats

            avg_len = get_cycle_stats(supabase, user_id)
            current_day = max(1, (hoy - start_dt).days + 1)
            fase_nombre, _, _ = get_current_phase(current_day, avg_len)
            data["cycle_active"] = True
            data["cycle_phase"] = fase_nombre
            data["cycle_day"] = current_day
            data["cycle_avg"] = avg_len
            data["cycle_tone"] = _PHASE_TONE_MAP.get(fase_nombre, "accent")
    except Exception:
        pass

    # 4. Menú de hoy (del hogar si tiene hogar, si no personal)
    try:
        target_meals = str(household_id) if has_hh else str(user_id)
        res_meals = (
            supabase.table("weekly_meals")
            .select("meal_type, dish_name")
            .eq("household_id", target_meals)
            .eq("day_of_week", dia_hoy)
            .execute()
        )
        for m in (res_meals.data or []):
            m_type = m.get("meal_type")
            dish = str(m.get("dish_name") or "").strip()
            if m_type == "Comida":
                data["menu_comida"] = dish
            elif m_type == "Cena":
                data["menu_cena"] = dish
    except Exception:
        pass

    # 5. Últimas notas de Descarga Mental
    try:
        query_notes = supabase.table("brain_dumps").select("id, content, is_common, users(name), created_at")
        if has_hh:
            res_notes = (
                query_notes.or_(f"target_id.eq.{user_id},target_id.eq.{household_id}")
                .order("created_at", desc=True)
                .execute()
            )
        else:
            res_notes = (
                query_notes.eq("target_id", user_id)
                .order("created_at", desc=True)
                .execute()
            )
        all_notes = res_notes.data or []
        data["total_notes"] = len(all_notes)
        data["recent_notes"] = all_notes[:4]
    except Exception:
        pass

    # 6. Tareas pendientes de hoy o vencidas
    try:
        from modules.tasks import ordenar_tareas_pendientes, parse_date_safe

        q_tasks = (
            supabase.table("tasks")
            .select("*")
            .eq("is_completed", False)
            .lte("due_date", hoy.isoformat())
        )
        if has_hh:
            res_tasks = q_tasks.or_(
                f"user_id.eq.{user_id},and(is_common.eq.true,household_id.eq.{household_id})"
            ).execute()
        else:
            res_tasks = q_tasks.eq("user_id", user_id).execute()

        due_tasks = ordenar_tareas_pendientes(res_tasks.data or [])
        overdue_count = sum(
            1 for t in due_tasks
            if (parse_date_safe(t.get("due_date")) or hoy) < hoy
        )
        data["today_tasks_total"] = len(due_tasks)
        data["overdue_tasks_count"] = overdue_count
        data["today_tasks"] = due_tasks[:5]
    except Exception:
        pass

    return data


def show_home_dashboard(supabase) -> None:
    user_id = str(st.session_state.user.id)
    hh_id = st.session_state.get("household_id")
    user_name = str(st.session_state.get("user_name") or "Usuario").strip() or "Usuario"
    hh_label = _display_household_label()
    ahora = datetime.now()
    saludo = _greeting_for_hour(ahora.hour)
    fecha_es = _format_today_es(ahora.date())
    mes_actual_label = f"{_MESES_ES.get(ahora.month, '').capitalize()} {ahora.year}"

    sub_hogar = (
        f"Resumen vivo de {hh_label}"
        if _has_household()
        else "Resumen de tu espacio personal"
    )

    welcome_html = "".join([
        '<div class="fg-welcome-header">',
        '<div>',
        f'<div class="fg-welcome-date">{esc_html(fecha_es)}</div>',
        f'<h1 class="fg-welcome-title">{esc_html(saludo)}, {esc_html(user_name)}</h1>',
        f'<p class="fg-welcome-sub">{esc_html(sub_hogar)}</p>',
        '</div>',
        '</div>',
    ])
    st.markdown(welcome_html, unsafe_allow_html=True)

    # Fila compacta de 4 accesos rápidos
    q0, q1, q2, q3 = st.columns(4)
    with q0:
        if st.button("Nuevo movimiento", icon=":material/add:", type="primary", use_container_width=True, key="qa_new_tx"):
            st.session_state.current_page = "finance"
            st.session_state["_open_new_tx_dialog"] = True
            st.rerun()
    with q1:
        if st.button("Tareas", icon=":material/check_circle:", type="secondary", use_container_width=True, key="qa_tasks"):
            st.session_state.current_page = "tasks"
            st.rerun()
    with q2:
        if st.button("Menú Semanal", icon=":material/restaurant_menu:", type="secondary", use_container_width=True, key="qa_meals"):
            st.session_state.current_page = "meals"
            st.rerun()
    with q3:
        if st.button("Descarga Mental", icon=":material/lightbulb:", type="secondary", use_container_width=True, key="qa_notes"):
            st.session_state.current_page = "brain_dump"
            st.rerun()

    st.markdown("<div style='height:0.65rem;'></div>", unsafe_allow_html=True)

    dash = _fetch_dashboard_data(supabase, user_id, hh_id)

    # Fila de 4 KPIs
    k1, k2, k3, k4 = st.columns(4)
    with k1:
        bal = dash["balance_mes"]
        render_kpi_card(
            label="Balance del mes",
            value=_format_eur(bal),
            subtitle=f"Ingresos: {_format_eur(dash['ingresos_mes'])}",
            icon_name="trending_up" if bal >= 0 else "trending_down",
            tone="positive" if bal >= 0 else "danger",
        )
    with k2:
        render_kpi_card(
            label="Gastos del mes",
            value=_format_eur(dash["gastos_mes"]),
            subtitle=mes_actual_label,
            icon_name="wallet",
            tone="neutral",
        )
    with k3:
        goal = dash["monthly_goal"]
        if goal > 0:
            pct = max(0, min(100, int(round((dash["balance_mes"] / goal) * 100))))
            ahorro_sub = f"Objetivo mes: {pct}% de {_format_eur(goal)}"
        else:
            n_cta = dash["num_cuentas"]
            ahorro_sub = f"{n_cta} cuenta activa" if n_cta == 1 else f"{n_cta} cuentas activas"
        render_kpi_card(
            label="Total ahorrado",
            value=_format_eur(dash["total_ahorrado"]),
            subtitle=ahorro_sub,
            icon_name="piggy_bank",
            tone="accent",
        )
    with k4:
        if dash["cycle_active"]:
            render_kpi_card(
                label="Ciclo actual",
                value=dash["cycle_phase"],
                subtitle=f"Día {dash['cycle_day']} · Media {dash['cycle_avg']} días",
                icon_name="heart",
                tone=dash["cycle_tone"],
            )
        else:
            n_notes = dash["total_notes"]
            notes_sub = (
                "Cabeza despejada"
                if n_notes == 0
                else ("1 nota pendiente" if n_notes == 1 else f"{n_notes} notas pendientes")
            )
            render_kpi_card(
                label="Descarga Mental",
                value=str(n_notes),
                subtitle=notes_sub,
                icon_name="lightbulb",
                tone="neutral",
            )

    st.markdown("<div style='height:0.65rem;'></div>", unsafe_allow_html=True)

    # Bloque "Tareas para hoy" (pendientes de hoy o vencidas, hasta 5)
    hoy_ref = ahora.date()
    today_tasks = dash["today_tasks"]
    total_today = dash["today_tasks_total"]
    overdue_count = dash["overdue_tasks_count"]

    with st.container(border=True):
        th_title, th_cta = st.columns([3.8, 1.4], vertical_alignment="center")
        with th_title:
            if overdue_count > 0:
                badge_tasks = render_badge(
                    f"{overdue_count} vencida" if overdue_count == 1 else f"{overdue_count} vencidas",
                    "danger",
                )
            elif total_today > 0:
                badge_tasks = render_badge(f"{total_today} para hoy", "accent")
            else:
                badge_tasks = render_badge("Al día", "positive")
            st.markdown(
                "".join([
                    '<div class="fg-card-header" style="margin-bottom:0.2rem;">',
                    f'<div class="fg-card-title">{svg_icon("check_circle", size=18, color="#C66B4E")}<span>Tareas para hoy</span></div>',
                    badge_tasks,
                    '</div>',
                ]),
                unsafe_allow_html=True,
            )
        with th_cta:
            if st.button(
                "Ver todas las tareas",
                icon=":material/arrow_forward:",
                type="secondary",
                use_container_width=True,
                key="home_go_tasks",
            ):
                st.session_state.current_page = "tasks"
                st.rerun()

        if today_tasks:
            from modules.tasks import (
                PRIORIDAD_LABELS,
                PRIORIDAD_TONES,
                RECURRENCIAS_ACTIVAS,
                completar_tarea,
                formatear_fecha_tarea_es,
            )

            for task in today_tasks:
                t_id = str(task.get("id"))
                t_title = str(task.get("title") or "").strip() or "Sin título"
                t_prio = str(task.get("priority") or "media").lower()
                due_lbl, due_tone = formatear_fecha_tarea_es(task.get("due_date"), today=hoy_ref)
                t_badges = [
                    render_badge(PRIORIDAD_LABELS.get(t_prio, "Media"), PRIORIDAD_TONES.get(t_prio, "warning")),
                    render_badge(due_lbl, due_tone, icon_name="calendar"),
                    render_badge("Hogar", "accent", icon_name="home") if task.get("is_common") else render_badge("Personal", "neutral"),
                ]
                if str(task.get("recurrence") or "ninguna").lower() in RECURRENCIAS_ACTIVAS:
                    t_badges.append(render_badge("Recurrente", "accent", icon_name="repeat"))

                row_chk, row_body = st.columns([0.45, 5.2], vertical_alignment="center")
                with row_chk:
                    if st.button(
                        "",
                        icon=":material/radio_button_unchecked:",
                        type="secondary",
                        key=f"home_task_done_{t_id}",
                        help="Completar tarea",
                        use_container_width=True,
                    ):
                        ok, next_due = completar_tarea(supabase, task, today=hoy_ref)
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
                with row_body:
                    st.markdown(
                        "".join([
                            f'<div class="fg-task-title">{esc_html(t_title)}</div>',
                            f'<div class="fg-task-badges">{"".join(t_badges)}</div>',
                        ]),
                        unsafe_allow_html=True,
                    )
            if total_today > len(today_tasks):
                restantes = total_today - len(today_tasks)
                st.caption(
                    f"Y {restantes} tarea más para hoy o vencida."
                    if restantes == 1
                    else f"Y {restantes} tareas más para hoy o vencidas."
                )
        else:
            st.markdown(
                "".join([
                    '<div class="fg-empty-state" style="margin:0.35rem 0 0;padding:1.1rem 1rem;">',
                    '<p class="fg-empty-title">Sin tareas urgentes para hoy</p>',
                    '<p class="fg-empty-desc">Disfruta del día o añade un pendiente desde Tareas.</p>',
                    '</div>',
                ]),
                unsafe_allow_html=True,
            )

    st.markdown("<div style='height:0.65rem;'></div>", unsafe_allow_html=True)

    # Fila principal de 2 columnas en escritorio (apilada en móvil)
    col_meals, col_notes = st.columns(2, gap="medium")

    with col_meals:
        comida_txt = dash["menu_comida"]
        cena_txt = dash["menu_cena"]
        comida_html = (
            f'<div class="fg-meal-dish">{esc_html(comida_txt)}</div>'
            if comida_txt
            else '<div class="fg-meal-dish fg-meal-dish-empty">Sin planificar</div>'
        )
        cena_html = (
            f'<div class="fg-meal-dish">{esc_html(cena_txt)}</div>'
            if cena_txt
            else '<div class="fg-meal-dish fg-meal-dish-empty">Sin planificar</div>'
        )
        meals_scope = "Hogar" if _has_household() else "Personal"
        meals_card_html = "".join([
            '<div class="fg-card">',
            '<div class="fg-card-header">',
            f'<div class="fg-card-title">{svg_icon("meals", size=18, color="#C66B4E")}<span>Menú de hoy</span></div>',
            render_badge(f"{dash['dia_hoy']} · {meals_scope}", "accent"),
            '</div>',
            '<div class="fg-meal-row">',
            f'<div class="fg-meal-icon">{svg_icon("sun", size=17)}</div>',
            '<div>',
            '<div class="fg-meal-type">Comida</div>',
            comida_html,
            '</div>',
            '</div>',
            '<div class="fg-meal-row">',
            f'<div class="fg-meal-icon">{svg_icon("moon", size=17)}</div>',
            '<div>',
            '<div class="fg-meal-type">Cena</div>',
            cena_html,
            '</div>',
            '</div>',
            '</div>',
        ])
        st.markdown(meals_card_html, unsafe_allow_html=True)
        if st.button("Editar menú en Comidas", icon=":material/arrow_forward:", type="secondary", use_container_width=True, key="home_go_meals"):
            st.session_state.current_page = "meals"
            st.rerun()

    with col_notes:
        notes_rows: list[str] = []
        if dash["recent_notes"]:
            for note in dash["recent_notes"]:
                is_common = bool(note.get("is_common"))
                badge_html = render_badge("Hogar", "accent") if is_common else render_badge("Personal", "neutral")
                author_obj = note.get("users")
                author = (
                    (author_obj.get("name") if isinstance(author_obj, dict) else None)
                    or user_name
                )
                raw_content = str(note.get("content") or "").strip()
                snippet = raw_content if len(raw_content) <= 130 else f"{raw_content[:127]}..."
                notes_rows.append(
                    "".join([
                        '<div class="fg-note-item">',
                        '<div class="fg-note-meta">',
                        badge_html,
                        f'<span class="fg-note-author">{esc_html(author)}</span>',
                        '</div>',
                        f'<div class="fg-note-content">{esc_html(snippet)}</div>',
                        '</div>',
                    ])
                )
        else:
            notes_rows.append(
                "".join([
                    '<div class="fg-empty-state" style="margin:0;padding:1.4rem 1rem;">',
                    f'<div class="fg-empty-icon">{svg_icon("lightbulb", size=20)}</div>',
                    '<p class="fg-empty-title">Sin notas pendientes</p>',
                    '<p class="fg-empty-desc">Cuando surja una idea o recado, apúntalo en Descarga Mental.</p>',
                    '</div>',
                ])
            )

        count_badge = render_badge(f"{dash['total_notes']} en total", "neutral")
        notes_card_html = "".join([
            '<div class="fg-card">',
            '<div class="fg-card-header">',
            f'<div class="fg-card-title">{svg_icon("lightbulb", size=18, color="#C66B4E")}<span>Últimas notas</span></div>',
            count_badge,
            '</div>',
            "".join(notes_rows),
            '</div>',
        ])
        st.markdown(notes_card_html, unsafe_allow_html=True)
        if st.button("Abrir Descarga Mental", icon=":material/arrow_forward:", type="secondary", use_container_width=True, key="home_go_notes"):
            st.session_state.current_page = "brain_dump"
            st.rerun()


def show_module(page: str) -> None:
    if page == "brain_dump":
        from modules import brain_dump
        brain_dump.render_ui()
    elif page == "households":
        auth.household_ui()
    elif page == "finance":
        from modules import finance
        finance.render_ui()
    elif page == "tasks":
        from modules import tasks
        tasks.render_ui()
    elif page == "cycle":
        from modules import cycle
        cycle.render_ui()
    elif page == "meals":
        from modules import meals
        meals.render_ui()
    else:
        st.info("Módulo en construcción.")


def main() -> None:
    if "user" not in st.session_state:
        st.session_state.user = None
    if "current_page" not in st.session_state:
        st.session_state.current_page = "home"
    if "household_id" not in st.session_state:
        st.session_state.household_id = None
    if "household_name" not in st.session_state:
        st.session_state.household_name = ""
    if "active_household_id" not in st.session_state:
        st.session_state["active_household_id"] = None

    load_design_system()
    flush_notifications()

    # 0. Retorno desde enlace de recuperación de contraseña de Supabase
    if auth.detect_recovery_params(st.query_params):
        supabase_rec = get_supabase()
        if supabase_rec is not None:
            auth.process_recovery_callback(supabase_rec)
            st.rerun()

    if st.session_state.get("_password_recovery_mode"):
        auth.render_password_recovery_ui()
        return

    # 1. Pantalla de Login (sin barra lateral)
    if not st.session_state.user:
        auth.login_ui()
        return

    # 2. Cargar datos de usuario y hogares silenciosamente
    supabase = get_supabase()
    if supabase is None:
        return

    user_id = str(st.session_state.user.id)

    if "user_name" not in st.session_state:
        try:
            user_res = supabase.table("users").select("name").eq("id", user_id).execute()
            raw_name = (user_res.data[0].get("name") or "").strip() if user_res.data else ""
            st.session_state.user_name = raw_name or "Usuario"
        except Exception:
            st.session_state.user_name = "Usuario"

    if "user_households" not in st.session_state or st.session_state.household_id is None:
        try:
            households = auth.fetch_user_households(supabase, user_id)
            active_hh = auth.resolve_active_household(
                households,
                st.session_state.get("active_household_id") or st.session_state.get("household_id"),
            )
            if active_hh is not None:
                auth.set_active_household(active_hh["id"], active_hh["name"], clear_caches=False)
            else:
                auth.set_active_household(None, "", clear_caches=False)
        except Exception:
            pass

    # 3. Barra lateral persistente (solo con sesión iniciada)
    render_sidebar()

    # 4. Router Principal
    if st.session_state.current_page == "home":
        show_home_dashboard(supabase)
    else:
        show_module(st.session_state.current_page)


if __name__ == "__main__":
    main()
