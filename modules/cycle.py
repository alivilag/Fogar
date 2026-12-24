from collections import Counter
from datetime import date, datetime, timedelta

import altair as alt
import pandas as pd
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

VISTAS_CICLO = [
    ":material/favorite: Resumen y Check-in",
    ":material/analytics: Análisis y Gráficas",
    ":material/history: Historial de ciclos",
]

MOOD_OPTIONS = ["Genial", "Normal", "Mal", "Irritable"]

PHASE_ORDER = [
    "Fase Menstrual",
    "Fase Folicular",
    "Fase Ovulatoria",
    "Fase Lútea",
]

_PHASE_VISUALS = {
    "Fase Menstrual": ("#FBF0EF", "#B84A42", "droplet", "danger"),
    "Fase Folicular": ("#EDF4F0", "#4E7A65", "leaf", "positive"),
    "Fase Ovulatoria": ("#FCF5E8", "#C98A3A", "sun", "warning"),
    "Fase Lútea": ("#F9EFEA", "#C66B4E", "flower", "accent"),
}

_PERIOD_FILTERS = {
    "Últimos 30 días": 30,
    "Últimos 90 días": 90,
    "Todo el historial": None,
}

_COLOR_SALVIA = "#4E7A65"
_COLOR_ROJO = "#B84A42"
_COLOR_ACENTO = "#C66B4E"
_COLOR_AMBAR = "#C98A3A"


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


def format_date_es(value) -> str:
    """Formatea una fecha como DD/MM/YYYY."""
    d = parse_date_safe(value)
    return d.strftime("%d/%m/%Y") if d is not None else "—"


def format_short_date_es(value) -> str:
    """Formatea una fecha como DD/MM."""
    d = parse_date_safe(value)
    return d.strftime("%d/%m") if d is not None else "—"


def normalize_mood_label(raw_mood) -> str:
    """Normaliza estados de ánimo nuevos o heredados con símbolos a etiquetas limpias."""
    text = str(raw_mood or "").strip()
    low = text.lower()
    if "genial" in low:
        return "Genial"
    if "normal" in low:
        return "Normal"
    if "irritable" in low:
        return "Irritable"
    if "mal" in low:
        return "Mal"
    return text if text in MOOD_OPTIONS else "Normal"


def _safe_int(value, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def calculate_average_cycle_length(
    cycles: list[dict],
    limit: int = 6,
    default: int = 28,
) -> int:
    """Calcula la media de los últimos ciclos cerrados válidos (mínimo 21 días)."""
    closed = []
    for c in cycles or []:
        if c.get("end_date") is None:
            continue
        length = c.get("cycle_length")
        if isinstance(length, (int, float)) and not isinstance(length, bool) and length > 0:
            sd = parse_date_safe(c.get("start_date")) or date.min
            closed.append((sd, float(length)))

    if not closed:
        return default

    closed.sort(key=lambda item: item[0], reverse=True)
    recent = [length for _, length in closed[: max(1, int(limit))]]
    if not recent:
        return default
    return max(21, int(sum(recent) / len(recent)))


def get_current_phase(day, avg_length):
    """Devuelve (nombre_fase, descripción, color_hex) según día y duración media."""
    safe_avg = max(21, _safe_int(avg_length, 28))
    safe_day = max(1, _safe_int(day, 1))
    ovulation_day = max(8, safe_avg - 14)

    if safe_day <= 5:
        return (
            "Fase Menstrual",
            "Baja energía. Priorizar descanso activo y alimentos ricos en hierro.",
            _COLOR_ROJO,
        )
    if safe_day < ovulation_day - 1:
        return (
            "Fase Folicular",
            "Pico de energía y tolerancia al esfuerzo. Ideal para alta intensidad.",
            _COLOR_SALVIA,
        )
    if safe_day <= ovulation_day + 1:
        return (
            "Fase Ovulatoria",
            "Pico de fuerza neuromuscular. Máximo rendimiento y sociabilidad.",
            _COLOR_AMBAR,
        )
    return (
        "Fase Lútea",
        "Aumento de fatiga y antojos (carbohidratos). Priorizar tareas ligeras y movilidad.",
        _COLOR_ACENTO,
    )


def build_phase_ranges(avg_length: int) -> list[dict]:
    """Devuelve los 4 tramos de fase en días para la barra visual del ciclo."""
    safe_avg = max(21, _safe_int(avg_length, 28))
    ovulation_day = max(8, safe_avg - 14)

    menstrual_end = 5
    folicular_start = menstrual_end + 1
    folicular_end = max(folicular_start, ovulation_day - 2)
    ovul_start = folicular_end + 1
    ovul_end = min(safe_avg, ovulation_day + 1)
    lutea_start = min(safe_avg, ovul_end + 1)

    segments = [
        ("Fase Menstrual", 1, menstrual_end, _COLOR_ROJO),
        ("Fase Folicular", folicular_start, folicular_end, _COLOR_SALVIA),
        ("Fase Ovulatoria", ovul_start, ovul_end, _COLOR_AMBAR),
        ("Fase Lútea", lutea_start, safe_avg, _COLOR_ACENTO),
    ]
    out = []
    for name, d_start, d_end, color in segments:
        days = max(1, (d_end - d_start) + 1)
        out.append({
            "name": name,
            "start": d_start,
            "end": d_end,
            "days": days,
            "pct": round((days / safe_avg) * 100.0, 2),
            "color": color,
        })
    return out


def calculate_cycle_predictions(
    start_date: date,
    avg_length: int,
    today: date | None = None,
) -> dict:
    """Calcula día actual, próximo periodo, retraso/días restantes y ventana fértil estimada."""
    ref = today or date.today()
    safe_avg = max(21, _safe_int(avg_length, 28))
    current_day = max(1, (ref - start_date).days + 1)

    next_period_date = start_date + timedelta(days=safe_avg)
    days_until_next = (next_period_date - ref).days

    if days_until_next > 1:
        next_period_sub = f"Faltan {days_until_next} días"
    elif days_until_next == 1:
        next_period_sub = "Estimado para mañana"
    elif days_until_next == 0:
        next_period_sub = "Estimado para hoy"
    else:
        delay = abs(days_until_next)
        next_period_sub = "1 día de retraso" if delay == 1 else f"{delay} días de retraso"

    ovulation_day = max(8, safe_avg - 14)
    ovulation_date = start_date + timedelta(days=ovulation_day - 1)
    fertile_start = max(start_date, ovulation_date - timedelta(days=4))
    fertile_end = ovulation_date + timedelta(days=1)

    marker_pct = max(2.0, min(98.0, ((current_day - 0.5) / safe_avg) * 100.0))

    return {
        "current_day": current_day,
        "avg_length": safe_avg,
        "next_period_date": next_period_date,
        "next_period_label": format_date_es(next_period_date),
        "days_until_next": days_until_next,
        "next_period_sub": next_period_sub,
        "ovulation_day": ovulation_day,
        "ovulation_date": ovulation_date,
        "fertile_start": fertile_start,
        "fertile_end": fertile_end,
        "fertile_window_label": f"{format_short_date_es(fertile_start)} – {format_short_date_es(fertile_end)}",
        "marker_pct": marker_pct,
        "phase_ranges": build_phase_ranges(safe_avg),
    }


def has_duplicate_start_date(
    cycles: list[dict],
    target_date: date,
    exclude_id: str | None = None,
) -> bool:
    """Indica si ya existe otro ciclo registrado con la misma fecha de inicio."""
    excl = str(exclude_id) if exclude_id is not None else None
    for c in cycles or []:
        cid = str(c.get("id")) if c.get("id") is not None else None
        if excl is not None and cid == excl:
            continue
        sd = parse_date_safe(c.get("start_date"))
        if sd == target_date:
            return True
    return False


def recalculate_cycles_chronology(cycles: list[dict]) -> list[dict]:
    """
    Ordena ciclos por start_date ascendente y recalcula end_date y cycle_length.
    Solo el ciclo más reciente (activo) queda con end_date=None y cycle_length=None.
    Nunca genera duraciones negativas.
    """
    parsed_items = []
    for c in cycles or []:
        sd = parse_date_safe(c.get("start_date"))
        if sd is None:
            continue
        parsed_items.append((sd, str(c.get("id") or ""), c))

    parsed_items.sort(key=lambda item: (item[0], item[1]))

    recalculated = []
    total = len(parsed_items)
    for idx, (curr_start, _, original) in enumerate(parsed_items):
        if idx < total - 1:
            next_start = parsed_items[idx + 1][0]
            diff = (next_start - curr_start).days
            if diff <= 0:
                end_iso = curr_start.isoformat()
                length = 1
            else:
                end_iso = (next_start - timedelta(days=1)).isoformat()
                length = diff
        else:
            end_iso = None
            length = None

        recalculated.append({
            "id": original.get("id"),
            "start_date": curr_start.isoformat(),
            "end_date": end_iso,
            "cycle_length": length,
        })

    return recalculated


def compute_cycle_updates(original_cycles: list[dict], recalculated: list[dict]) -> list[dict]:
    """Devuelve únicamente las filas cuya fecha de fin o duración haya cambiado."""
    orig_map = {str(c.get("id")): c for c in (original_cycles or []) if c.get("id") is not None}
    updates = []
    for row in recalculated or []:
        cid = row.get("id")
        if cid is None:
            continue
        orig = orig_map.get(str(cid))
        if orig is None:
            continue
        orig_end_raw = orig.get("end_date")
        orig_end = parse_date_safe(orig_end_raw)
        orig_end_iso = orig_end.isoformat() if orig_end is not None else None
        orig_len = orig.get("cycle_length")
        if orig_len is not None and not isinstance(orig_len, bool):
            orig_len = _safe_int(orig_len, 0)

        new_end = row.get("end_date")
        new_len = row.get("cycle_length")
        if orig_end_iso != new_end or orig_len != new_len:
            updates.append({
                "id": cid,
                "end_date": new_end,
                "cycle_length": new_len,
            })
    return updates


def find_cycle_for_date(log_date: date, cycles: list[dict]) -> dict | None:
    """Encuentra el ciclo cronológico que contiene una fecha determinada."""
    ordered = recalculate_cycles_chronology(cycles)
    for row in ordered:
        sd = parse_date_safe(row.get("start_date"))
        ed = parse_date_safe(row.get("end_date"))
        if sd is None:
            continue
        if sd <= log_date and (ed is None or log_date <= ed):
            return row
    return None


def assign_phase_to_log(
    log_date: date,
    cycles: list[dict],
    avg_length: int,
) -> tuple[str | None, int | None]:
    """Asigna (nombre_fase, día_del_ciclo) a un registro diario histórico."""
    cycle = find_cycle_for_date(log_date, cycles)
    if cycle is None:
        return (None, None)

    sd = parse_date_safe(cycle.get("start_date"))
    if sd is None:
        return (None, None)

    day_in_cycle = max(1, (log_date - sd).days + 1)
    c_len = cycle.get("cycle_length")
    if isinstance(c_len, (int, float)) and not isinstance(c_len, bool) and c_len > 0:
        ref_len = max(21, int(round(c_len)))
    else:
        ref_len = max(21, _safe_int(avg_length, 28))

    phase_name, _, _ = get_current_phase(day_in_cycle, ref_len)
    return (phase_name, day_in_cycle)


def summarize_logs_by_phase(
    logs: list[dict],
    cycles: list[dict],
    avg_length: int,
) -> list[dict]:
    """Agrupa los registros diarios por fase y calcula medias y ánimo predominante."""
    buckets = {
        phase: {"energies": [], "pains": [], "moods": []}
        for phase in PHASE_ORDER
    }

    for entry in logs or []:
        ld = parse_date_safe(entry.get("log_date"))
        if ld is None:
            continue
        phase, _ = assign_phase_to_log(ld, cycles, avg_length)
        if phase not in buckets:
            continue

        energy = entry.get("energy_level")
        if isinstance(energy, (int, float)) and not isinstance(energy, bool):
            buckets[phase]["energies"].append(float(energy))

        pain = entry.get("pain_level")
        if isinstance(pain, (int, float)) and not isinstance(pain, bool):
            buckets[phase]["pains"].append(float(pain))

        mood_raw = entry.get("mood")
        if mood_raw is not None and str(mood_raw).strip():
            buckets[phase]["moods"].append(normalize_mood_label(mood_raw))

    summary = []
    for phase in PHASE_ORDER:
        b = buckets[phase]
        count = max(len(b["energies"]), len(b["pains"]), len(b["moods"]))
        avg_e = round(sum(b["energies"]) / len(b["energies"]), 1) if b["energies"] else None
        avg_p = round(sum(b["pains"]) / len(b["pains"]), 1) if b["pains"] else None
        top_mood = Counter(b["moods"]).most_common(1)[0][0] if b["moods"] else None
        summary.append({
            "phase": phase,
            "count": count,
            "avg_energy": avg_e,
            "avg_pain": avg_p,
            "top_mood": top_mood,
        })
    return summary


# ---------------------------------------------------------------------------
# Consultas y persistencia segura en Supabase
# ---------------------------------------------------------------------------

def _fetch_all_cycles(supabase, user_id: str) -> list[dict]:
    res = (
        supabase.table("cycles")
        .select("*")
        .eq("user_id", user_id)
        .order("start_date", desc=True)
        .execute()
    )
    return res.data or []


def _fetch_daily_logs(supabase, user_id: str, since_date: date | None = None) -> list[dict]:
    query = supabase.table("daily_logs").select("*").eq("user_id", user_id)
    if since_date is not None:
        query = query.gte("log_date", since_date.isoformat())
    res = query.order("log_date", desc=True).execute()
    return res.data or []


def _fetch_log_for_date(supabase, user_id: str, target_date: date) -> dict | None:
    res = (
        supabase.table("daily_logs")
        .select("*")
        .eq("user_id", user_id)
        .eq("log_date", target_date.isoformat())
        .limit(1)
        .execute()
    )
    return res.data[0] if res.data else None


def get_cycle_stats(supabase, user_id):
    """Compatibilidad con app.py: calcula la media de los últimos 6 ciclos cerrados."""
    try:
        res = (
            supabase.table("cycles")
            .select("start_date, end_date, cycle_length")
            .eq("user_id", user_id)
            .not_.is_("end_date", "null")
            .order("start_date", desc=True)
            .limit(6)
            .execute()
        )
        ciclos = res.data or []
    except Exception:
        return 28

    return calculate_average_cycle_length(ciclos, limit=6, default=28)


def reconcile_cycles_in_db(supabase, user_id: str) -> list[dict]:
    """Recalcula y persiste end_date y cycle_length solo para las filas modificadas."""
    all_cycles = _fetch_all_cycles(supabase, user_id)
    recalculated = recalculate_cycles_chronology(all_cycles)
    updates = compute_cycle_updates(all_cycles, recalculated)
    for upd in updates:
        supabase.table("cycles").update({
            "end_date": upd["end_date"],
            "cycle_length": upd["cycle_length"],
        }).eq("id", upd["id"]).eq("user_id", user_id).execute()
    return recalculated


def register_period_start(supabase, user_id: str, target_date: date) -> tuple[bool, str]:
    """Registra un inicio de periodo (hoy o fecha pasada) con recálculo cronológico seguro."""
    hoy = date.today()
    if target_date > hoy:
        return (False, "No puedes registrar un inicio de periodo en una fecha futura.")

    try:
        all_cycles = _fetch_all_cycles(supabase, user_id)
        if has_duplicate_start_date(all_cycles, target_date):
            return (
                False,
                f"Ya tienes un inicio de periodo registrado el {format_date_es(target_date)}.",
            )

        supabase.table("cycles").insert({
            "user_id": user_id,
            "start_date": target_date.isoformat(),
        }).execute()
        reconcile_cycles_in_db(supabase, user_id)
        return (True, f"Inicio de periodo registrado ({format_date_es(target_date)}).")
    except Exception:
        return (False, "No se pudo registrar el inicio del periodo. Revisa tu conexión e inténtalo de nuevo.")


def update_cycle_start_date(
    supabase,
    user_id: str,
    cycle_id,
    new_date: date,
) -> tuple[bool, str]:
    """Edita la fecha de inicio de un ciclo existente y recalcula toda la cronología."""
    hoy = date.today()
    if new_date > hoy:
        return (False, "La fecha de inicio no puede ser posterior a hoy.")

    try:
        all_cycles = _fetch_all_cycles(supabase, user_id)
        if has_duplicate_start_date(all_cycles, new_date, exclude_id=str(cycle_id)):
            return (
                False,
                f"Ya existe otro ciclo registrado con inicio el {format_date_es(new_date)}.",
            )

        supabase.table("cycles").update({
            "start_date": new_date.isoformat(),
        }).eq("id", cycle_id).eq("user_id", user_id).execute()
        reconcile_cycles_in_db(supabase, user_id)
        return (True, "Fecha del ciclo actualizada y cronología recalculada.")
    except Exception:
        return (False, "No se pudo actualizar la fecha del ciclo. Inténtalo de nuevo.")


def _find_closest_remaining_cycle(log_date: date | None, remaining_recalc: list[dict]) -> dict | None:
    if not remaining_recalc:
        return None
    if log_date is not None:
        matched = find_cycle_for_date(log_date, remaining_recalc)
        if matched is not None:
            return matched
        candidates = []
        for row in remaining_recalc:
            sd = parse_date_safe(row.get("start_date"))
            if sd is not None:
                candidates.append((abs((log_date - sd).days), row))
        if candidates:
            candidates.sort(key=lambda item: item[0])
            return candidates[0][1]
    return remaining_recalc[-1]


def delete_cycle_safe(supabase, user_id: str, cycle_id) -> tuple[bool, str]:
    """Elimina un ciclo reasignando registros diarios huérfanos y recalculando la cronología."""
    try:
        all_cycles = _fetch_all_cycles(supabase, user_id)
        remaining = [c for c in all_cycles if str(c.get("id")) != str(cycle_id)]

        if remaining:
            remaining_recalc = recalculate_cycles_chronology(remaining)
            res_logs = (
                supabase.table("daily_logs")
                .select("id, log_date")
                .eq("user_id", user_id)
                .eq("cycle_id", cycle_id)
                .execute()
            )
            for log_row in (res_logs.data or []):
                log_dt = parse_date_safe(log_row.get("log_date"))
                target_cycle = _find_closest_remaining_cycle(log_dt, remaining_recalc)
                if target_cycle and target_cycle.get("id") is not None:
                    supabase.table("daily_logs").update({
                        "cycle_id": target_cycle["id"],
                    }).eq("id", log_row["id"]).eq("user_id", user_id).execute()

        supabase.table("cycles").delete().eq("id", cycle_id).eq("user_id", user_id).execute()
        if remaining:
            reconcile_cycles_in_db(supabase, user_id)
        return (True, "Ciclo eliminado correctamente.")
    except Exception:
        return (
            False,
            "No se pudo borrar este ciclo porque tiene registros diarios asociados. Borra antes esos registros en Análisis y Gráficas.",
        )


def _format_num_es(val: float | None) -> str:
    if val is None:
        return "—"
    return f"{val:.1f}".replace(".", ",")


# ---------------------------------------------------------------------------
# Componentes visuales reutilizables del módulo
# ---------------------------------------------------------------------------

def _render_mood_selector(key: str, default_value: str) -> str:
    """Selector de ánimo en chips clicables (st.pills) con fallback limpio."""
    safe_default = default_value if default_value in MOOD_OPTIONS else MOOD_OPTIONS[1]
    if key in st.session_state and st.session_state[key] not in MOOD_OPTIONS:
        st.session_state[key] = safe_default

    if hasattr(st, "pills"):
        selected = st.pills(
            "Estado de ánimo",
            MOOD_OPTIONS,
            default=safe_default,
            selection_mode="single",
            label_visibility="collapsed",
            key=key,
        )
        return selected if selected in MOOD_OPTIONS else safe_default

    if hasattr(st, "segmented_control"):
        selected = st.segmented_control(
            "Estado de ánimo",
            MOOD_OPTIONS,
            default=safe_default,
            label_visibility="collapsed",
            key=key,
        )
        return selected if selected in MOOD_OPTIONS else safe_default

    idx = MOOD_OPTIONS.index(safe_default)
    return st.radio(
        "Estado de ánimo",
        MOOD_OPTIONS,
        index=idx,
        horizontal=True,
        label_visibility="collapsed",
        key=key,
    )


def _render_phase_card_with_timeline(
    fase_nombre: str,
    fase_desc: str,
    accent_color: str,
    pred: dict,
) -> None:
    soft_bg, _, phase_icon, badge_tone = _PHASE_VISUALS.get(
        fase_nombre,
        ("#F9EFEA", _COLOR_ACENTO, "heart", "accent"),
    )
    current_day = pred["current_day"]
    avg_length = pred["avg_length"]
    marker_pct = pred["marker_pct"]

    segments_html = "".join(
        f'<div class="fg-cycle-seg" style="width:{seg["pct"]}%;background-color:{seg["color"]};" '
        f'title="{esc_html(seg["name"])}: días {seg["start"]}-{seg["end"]}"></div>'
        for seg in pred["phase_ranges"]
    )
    legend_html = "".join(
        f'<span class="fg-cycle-legend-item">'
        f'<span class="fg-cycle-dot" style="background-color:{seg["color"]};"></span>'
        f'{esc_html(seg["name"].replace("Fase ", ""))} (d.{seg["start"]}–{seg["end"]})'
        f'</span>'
        for seg in pred["phase_ranges"]
    )

    if current_day > avg_length:
        scale_right = f"Día {current_day} (media {avg_length} d.)"
    else:
        scale_right = f"Día {avg_length}"

    phase_html = "".join([
        f'<div class="fg-phase-card" style="background-color:{soft_bg};border-left:4px solid {accent_color};">',
        '<div class="fg-phase-top">',
        '<div class="fg-phase-title-row">',
        svg_icon(phase_icon, size=20, color=accent_color),
        f'<h2 class="fg-phase-title">{esc_html(fase_nombre)}</h2>',
        '</div>',
        render_badge(f"Día {current_day} · Media {avg_length} días", badge_tone),
        '</div>',
        f'<p class="fg-phase-desc">{esc_html(fase_desc)}</p>',
        '<div class="fg-cycle-timeline">',
        '<div class="fg-cycle-bar-wrap">',
        f'<div class="fg-cycle-bar">{segments_html}</div>',
        f'<div class="fg-cycle-marker" style="left:{marker_pct:.2f}%;border-color:{accent_color};" title="Día {current_day}"></div>',
        '</div>',
        '<div class="fg-cycle-scale">',
        '<span>Día 1</span>',
        f'<span>Hoy · Día {current_day}</span>',
        f'<span>{esc_html(scale_right)}</span>',
        '</div>',
        f'<div class="fg-cycle-legend">{legend_html}</div>',
        '<p class="fg-cycle-disclaimer">Nota: las fases, la fecha prevista y la ventana fértil son estimaciones orientativas basadas en tu historial y no sustituyen el criterio médico ni métodos anticonceptivos.</p>',
        '</div>',
        '</div>',
    ])
    st.markdown(phase_html, unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Diálogos modales (@st.dialog)
# ---------------------------------------------------------------------------

@st.dialog("Registrar inicio de periodo")
def _dialog_registrar_periodo(supabase, user_id: str) -> None:
    hoy = date.today()
    st.caption("Selecciona hoy o una fecha pasada. Los ciclos anteriores y sus duraciones se recalcularán automáticamente.")
    target_date = st.date_input(
        "Fecha de inicio",
        value=hoy,
        max_value=hoy,
        format="DD/MM/YYYY",
        key="dlg_new_period_date",
    )
    c_save, c_cancel = st.columns(2)
    with c_save:
        if st.button("Guardar periodo", type="primary", icon=":material/check:", use_container_width=True, key="dlg_new_period_save"):
            ok, msg = register_period_start(supabase, user_id, target_date)
            if ok:
                queue_notification(msg, level="success")
                st.rerun()
            else:
                st.warning(msg)
    with c_cancel:
        if st.button("Cancelar", type="secondary", use_container_width=True, key="dlg_new_period_cancel"):
            st.rerun()


@st.dialog("Editar fecha de inicio")
def _dialog_editar_ciclo(supabase, user_id: str, cycle_row: dict) -> None:
    hoy = date.today()
    current_start = parse_date_safe(cycle_row.get("start_date")) or hoy
    st.caption("Al cambiar la fecha se recalcularán las fechas de fin y la duración de todos tus ciclos de forma cronológica.")
    new_date = st.date_input(
        "Nueva fecha de inicio",
        value=min(current_start, hoy),
        max_value=hoy,
        format="DD/MM/YYYY",
        key=f"dlg_edit_cycle_date_{cycle_row.get('id')}",
    )
    c_save, c_cancel = st.columns(2)
    with c_save:
        if st.button("Guardar cambios", type="primary", icon=":material/save:", use_container_width=True, key="dlg_edit_cycle_save"):
            ok, msg = update_cycle_start_date(supabase, user_id, cycle_row["id"], new_date)
            if ok:
                st.session_state.pop("_cycle_edit_id", None)
                queue_notification(msg, level="success")
                st.rerun()
            else:
                st.warning(msg)
    with c_cancel:
        if st.button("Cancelar", type="secondary", use_container_width=True, key="dlg_edit_cycle_cancel"):
            st.session_state.pop("_cycle_edit_id", None)
            st.rerun()


# ---------------------------------------------------------------------------
# Vistas de Ciclo Pro
# ---------------------------------------------------------------------------

def _render_view_resumen_checkin(
    supabase,
    user_id: str,
    cycles_recalc: list[dict],
    avg_length: int,
    hoy: date,
) -> None:
    ciclo_actual = cycles_recalc[-1] if cycles_recalc else None
    start_date = parse_date_safe(ciclo_actual.get("start_date")) if ciclo_actual else None

    if ciclo_actual and start_date is not None:
        pred = calculate_cycle_predictions(start_date, avg_length, today=hoy)
        fase_nombre, fase_desc, accent_color = get_current_phase(pred["current_day"], avg_length)

        k1, k2, k3, k4 = st.columns(4)
        with k1:
            render_kpi_card(
                label="Día del ciclo",
                value=f"Día {pred['current_day']}",
                subtitle=f"Inicio: {format_date_es(start_date)}",
                icon_name="activity",
                tone=_PHASE_VISUALS.get(fase_nombre, ("", "", "", "accent"))[3],
            )
        with k2:
            closed_count = sum(1 for c in cycles_recalc if c.get("end_date") is not None)
            dur_sub = (
                f"Media últimos {min(6, closed_count)} ciclos"
                if closed_count > 0
                else "Referencia estándar (sin ciclos cerrados)"
            )
            render_kpi_card(
                label="Duración media",
                value=f"{avg_length} días",
                subtitle=dur_sub,
                icon_name="calendar",
                tone="neutral",
            )
        with k3:
            next_tone = "danger" if pred["days_until_next"] < 0 else ("warning" if pred["days_until_next"] <= 3 else "positive")
            render_kpi_card(
                label="Próximo periodo",
                value=pred["next_period_label"],
                subtitle=pred["next_period_sub"],
                icon_name="droplet",
                tone=next_tone,
            )
        with k4:
            render_kpi_card(
                label="Ventana fértil estimada",
                value=pred["fertile_window_label"],
                subtitle="Orientativa · no sustituye criterio médico",
                icon_name="spark",
                tone="warning",
            )

        st.markdown("<div style='height:0.35rem;'></div>", unsafe_allow_html=True)

        col_phase, col_checkin = st.columns([1.15, 1], gap="medium")
        with col_phase:
            _render_phase_card_with_timeline(fase_nombre, fase_desc, accent_color, pred)
            if st.button(
                "Empezó mi periodo hoy",
                type="secondary",
                icon=":material/water_drop:",
                use_container_width=True,
                key="cycle_quick_today_btn",
            ):
                if start_date == hoy:
                    st.warning("Ya has registrado un inicio de periodo hoy. No hace falta volver a pulsarlo.")
                else:
                    ok, msg = register_period_start(supabase, user_id, hoy)
                    if ok:
                        queue_notification(msg, level="success")
                        st.rerun()
                    else:
                        st.warning(msg)
    else:
        col_phase, col_checkin = st.columns([1.15, 1], gap="medium")
        with col_phase:
            render_empty_state(
                "Sin ciclo activo",
                "Registra el inicio de tu último periodo para activar fases, predicciones y el registro diario.",
                "droplet",
            )
            if st.button(
                "Empezó mi periodo hoy",
                type="primary",
                icon=":material/water_drop:",
                use_container_width=True,
                key="cycle_quick_today_empty_btn",
            ):
                ok, msg = register_period_start(supabase, user_id, hoy)
                if ok:
                    queue_notification(msg, level="success")
                    st.rerun()
                else:
                    st.warning(msg)

    # Check-in diario mejorado (crear o actualizar cualquier fecha <= hoy)
    with col_checkin:
        with st.container(border=True):
            st.markdown(
                "".join([
                    '<div class="fg-card-header" style="margin-bottom:0.45rem;">',
                    f'<div class="fg-card-title">{svg_icon("heart", size=18, color="#C66B4E")}<span>Check-in diario</span></div>',
                    '</div>',
                ]),
                unsafe_allow_html=True,
            )

            if not cycles_recalc:
                st.info("Registra primero el inicio de tu último periodo (hoy o con fecha pasada desde Registrar periodo) para poder guardar check-ins diarios.")
                return

            selected_date = st.date_input(
                "Fecha del check-in",
                value=hoy,
                max_value=hoy,
                format="DD/MM/YYYY",
                key="cycle_checkin_date",
            )

            try:
                existing_log = _fetch_log_for_date(supabase, user_id, selected_date)
            except Exception:
                st.error("No se pudo comprobar tu check-in para esa fecha. Inténtalo de nuevo.")
                return

            date_key = selected_date.isoformat()
            if existing_log:
                st.markdown(
                    render_badge(f"Editando registro del {format_date_es(selected_date)}", "accent", icon_name="calendar"),
                    unsafe_allow_html=True,
                )
                def_mood = normalize_mood_label(existing_log.get("mood"))
                def_energy = max(1, min(10, _safe_int(existing_log.get("energy_level"), 5)))
                def_pain = max(1, min(10, _safe_int(existing_log.get("pain_level"), 1)))
                submit_label = "Actualizar check-in"
            else:
                def_mood = "Normal"
                def_energy = 5
                def_pain = 1
                submit_label = "Guardar check-in"

            matched_cycle = find_cycle_for_date(selected_date, cycles_recalc)
            if matched_cycle is None:
                st.caption("Esta fecha es anterior a tu primer ciclo registrado. Se asociará al ciclo más cercano hasta que registres ese periodo.")

            st.write("**Estado de ánimo**")
            mood = _render_mood_selector(f"cycle_mood_{date_key}", def_mood)

            c_energy, c_pain = st.columns(2)
            with c_energy:
                energy = st.slider(
                    "Energía (1 - 10)",
                    1,
                    10,
                    def_energy,
                    key=f"cycle_energy_{date_key}",
                )
            with c_pain:
                pain = st.slider(
                    "Dolor / molestias (1 - 10)",
                    1,
                    10,
                    def_pain,
                    key=f"cycle_pain_{date_key}",
                )

            if st.button(
                submit_label,
                type="primary",
                icon=":material/check:",
                use_container_width=True,
                key=f"cycle_save_checkin_{date_key}",
            ):
                target_cycle = matched_cycle or _find_closest_remaining_cycle(selected_date, cycles_recalc)
                if not target_cycle or target_cycle.get("id") is None:
                    st.warning("Registra primero el inicio de tu periodo.")
                    return

                try:
                    if existing_log:
                        supabase.table("daily_logs").update({
                            "cycle_id": target_cycle["id"],
                            "mood": mood,
                            "energy_level": int(energy),
                            "pain_level": int(pain),
                        }).eq("id", existing_log["id"]).eq("user_id", user_id).execute()
                        queue_notification(f"Check-in del {format_date_es(selected_date)} actualizado.", level="success")
                    else:
                        supabase.table("daily_logs").insert({
                            "user_id": user_id,
                            "cycle_id": target_cycle["id"],
                            "log_date": date_key,
                            "mood": mood,
                            "energy_level": int(energy),
                            "pain_level": int(pain),
                        }).execute()
                        queue_notification(f"Check-in del {format_date_es(selected_date)} guardado.", level="success")
                    st.rerun()
                except Exception:
                    st.error("No se pudo guardar el check-in diario. Revisa tu conexión e inténtalo de nuevo.")


def _render_view_analisis(
    supabase,
    user_id: str,
    cycles_recalc: list[dict],
    avg_length: int,
    hoy: date,
) -> None:
    filtro_label = st.radio(
        "Periodo",
        list(_PERIOD_FILTERS.keys()),
        horizontal=True,
        label_visibility="collapsed",
        key="cycle_analysis_period",
    )
    days_back = _PERIOD_FILTERS.get(filtro_label)
    since_date = (hoy - timedelta(days=days_back - 1)) if days_back is not None else None

    try:
        logs = _fetch_daily_logs(supabase, user_id, since_date=since_date)
    except Exception:
        st.error("No se pudieron cargar tus registros diarios. Inténtalo de nuevo más tarde.")
        return

    if not logs:
        render_empty_state(
            "Sin registros en este periodo",
            "Completa check-ins diarios desde Resumen y Check-in para ver gráficas y medias por fase.",
            "activity",
        )
        return

    # 1. Gráfico Altair de evolución temporal de Energía y Dolor
    logs_asc = sorted(logs, key=lambda r: parse_date_safe(r.get("log_date")) or date.min)
    use_year = (days_back is None and len(logs_asc) > 15) or (
        len(logs_asc) >= 2
        and (
            (parse_date_safe(logs_asc[-1].get("log_date")) or hoy)
            - (parse_date_safe(logs_asc[0].get("log_date")) or hoy)
        ).days
        > 90
    )

    chart_rows = []
    order_labels = []
    seen_labels = set()
    for row in logs_asc:
        ld = parse_date_safe(row.get("log_date"))
        if ld is None:
            continue
        axis_lbl = ld.strftime("%d/%m/%y") if use_year else ld.strftime("%d/%m")
        if axis_lbl not in seen_labels:
            seen_labels.add(axis_lbl)
            order_labels.append(axis_lbl)
        phase_name, day_in = assign_phase_to_log(ld, cycles_recalc, avg_length)
        mood_clean = normalize_mood_label(row.get("mood"))
        full_date = format_date_es(ld)
        phase_txt = f"{phase_name} (día {day_in})" if phase_name else "Sin ciclo"

        e_val = row.get("energy_level")
        if isinstance(e_val, (int, float)) and not isinstance(e_val, bool):
            chart_rows.append({
                "Fecha": axis_lbl,
                "FechaCompleta": full_date,
                "Métrica": "Energía",
                "Valor": float(e_val),
                "Ánimo": mood_clean,
                "Fase": phase_txt,
            })

        p_val = row.get("pain_level")
        if isinstance(p_val, (int, float)) and not isinstance(p_val, bool):
            chart_rows.append({
                "Fecha": axis_lbl,
                "FechaCompleta": full_date,
                "Métrica": "Dolor",
                "Valor": float(p_val),
                "Ánimo": mood_clean,
                "Fase": phase_txt,
            })

    with st.container(border=True):
        st.markdown(
            "".join([
                '<div class="fg-card-header" style="margin-bottom:0.4rem;">',
                f'<div class="fg-card-title">{svg_icon("activity", size=18, color="#C66B4E")}<span>Evolución de Energía y Dolor</span></div>',
                render_badge(f"{len(logs)} registros", "neutral"),
                '</div>',
            ]),
            unsafe_allow_html=True,
        )
        if chart_rows:
            df_chart = pd.DataFrame(chart_rows)
            chart = (
                alt.Chart(df_chart)
                .mark_line(point=True, strokeWidth=2.5)
                .encode(
                    x=alt.X(
                        "Fecha:N",
                        sort=order_labels,
                        title="Fecha",
                        axis=alt.Axis(
                            labelColor="#6F685F",
                            titleColor="#26231F",
                            domainColor="#E8E2D9",
                            tickColor="#E8E2D9",
                            labelAngle=-35 if len(order_labels) > 10 else 0,
                        ),
                    ),
                    y=alt.Y(
                        "Valor:Q",
                        title="Nivel (1 - 10)",
                        scale=alt.Scale(domain=[0, 10]),
                        axis=alt.Axis(
                            labelColor="#6F685F",
                            titleColor="#26231F",
                            gridColor="#EFECE6",
                            domainColor="transparent",
                        ),
                    ),
                    color=alt.Color(
                        "Métrica:N",
                        scale=alt.Scale(
                            domain=["Energía", "Dolor"],
                            range=[_COLOR_SALVIA, _COLOR_ROJO],
                        ),
                        legend=alt.Legend(
                            title=None,
                            orient="top",
                            labelColor="#26231F",
                            symbolType="circle",
                        ),
                    ),
                    tooltip=["FechaCompleta:N", "Métrica:N", "Valor:Q", "Ánimo:N", "Fase:N"],
                )
                .properties(height=280)
                .configure(background="transparent")
                .configure_view(strokeWidth=0)
            )
            st.altair_chart(chart, use_container_width=True)
        else:
            st.info("No hay valores numéricos suficientes para dibujar el gráfico.")

    # 2. Resumen por fase del ciclo
    st.markdown("<div style='height:0.35rem;'></div>", unsafe_allow_html=True)
    st.markdown("#### Resumen por fase del ciclo")
    phase_stats = summarize_logs_by_phase(logs, cycles_recalc, avg_length)
    cols = st.columns(4)
    for idx, stat in enumerate(phase_stats):
        p_name = stat["phase"]
        _, accent_hex, p_icon, _ = _PHASE_VISUALS.get(p_name, ("#F9EFEA", _COLOR_ACENTO, "heart", "accent"))
        short_name = p_name.replace("Fase ", "")
        with cols[idx]:
            if stat["count"] > 0:
                card_html = "".join([
                    f'<div class="fg-phase-stat-card" style="border-top:3px solid {accent_hex};">',
                    f'<div class="fg-phase-stat-title">{svg_icon(p_icon, size=16, color=accent_hex)}<span>{esc_html(short_name)}</span></div>',
                    f'<div class="fg-phase-stat-row"><span>Energía media</span><span class="fg-phase-stat-val" style="color:{_COLOR_SALVIA};">{_format_num_es(stat["avg_energy"])}</span></div>',
                    f'<div class="fg-phase-stat-row"><span>Dolor medio</span><span class="fg-phase-stat-val" style="color:{_COLOR_ROJO};">{_format_num_es(stat["avg_pain"])}</span></div>',
                    f'<div class="fg-phase-stat-row"><span>Ánimo frecuente</span><span class="fg-phase-stat-val">{esc_html(stat["top_mood"] or "—")}</span></div>',
                    f'<div class="fg-phase-stat-row"><span>Registros</span><span class="fg-phase-stat-val">{stat["count"]}</span></div>',
                    '</div>',
                ])
            else:
                card_html = "".join([
                    f'<div class="fg-phase-stat-card" style="border-top:3px solid #E8E2D9;">',
                    f'<div class="fg-phase-stat-title">{svg_icon(p_icon, size=16, color="#6F685F")}<span>{esc_html(short_name)}</span></div>',
                    '<p class="fg-cycle-disclaimer" style="margin-top:0.25rem;">Sin registros aún en esta fase.</p>',
                    '</div>',
                ])
            st.markdown(card_html, unsafe_allow_html=True)

    # 3. Listado compacto de registros diarios recientes con borrado en 2 pasos
    st.markdown("<div style='height:0.5rem;'></div>", unsafe_allow_html=True)
    with st.container(border=True):
        st.markdown(
            "".join([
                '<div class="fg-card-header" style="margin-bottom:0.45rem;">',
                f'<div class="fg-card-title">{svg_icon("note", size=18, color="#C66B4E")}<span>Registros diarios recientes</span></div>',
                '</div>',
            ]),
            unsafe_allow_html=True,
        )
        for log in logs[:25]:
            log_id = str(log.get("id"))
            ld = parse_date_safe(log.get("log_date"))
            phase_name, day_in = assign_phase_to_log(ld, cycles_recalc, avg_length) if ld else (None, None)
            mood_clean = normalize_mood_label(log.get("mood"))
            energy_v = _safe_int(log.get("energy_level"), 0)
            pain_v = _safe_int(log.get("pain_level"), 0)
            badge_tone = _PHASE_VISUALS.get(phase_name, ("", "", "", "neutral"))[3] if phase_name else "neutral"
            phase_badge = render_badge(f"{phase_name.replace('Fase ', '')} · d.{day_in}", badge_tone) if phase_name else render_badge("Sin ciclo", "neutral")

            confirm_key = f"_cycle_del_log_confirm_{log_id}"
            c_info, c_act = st.columns([4.2, 1.8], vertical_alignment="center")
            with c_info:
                st.markdown(
                    "".join([
                        '<div style="padding:0.25rem 0;">',
                        f'<div class="fg-tx-desc">{esc_html(format_date_es(ld))} &nbsp;{phase_badge}</div>',
                        f'<div class="fg-tx-meta">Ánimo: <strong>{esc_html(mood_clean)}</strong> · Energía: <strong>{energy_v}/10</strong> · Dolor: <strong>{pain_v}/10</strong></div>',
                        '</div>',
                    ]),
                    unsafe_allow_html=True,
                )
            with c_act:
                if st.session_state.get(confirm_key):
                    b_yes, b_no = st.columns(2)
                    with b_yes:
                        if st.button("Confirmar", type="primary", key=f"cycle_log_del_yes_{log_id}", use_container_width=True):
                            try:
                                supabase.table("daily_logs").delete().eq("id", log["id"]).eq("user_id", user_id).execute()
                                st.session_state.pop(confirm_key, None)
                                queue_notification("Registro diario borrado.", level="info")
                                st.rerun()
                            except Exception:
                                st.error("No se pudo borrar el registro diario.")
                    with b_no:
                        if st.button("Cancelar", type="secondary", key=f"cycle_log_del_no_{log_id}", use_container_width=True):
                            st.session_state.pop(confirm_key, None)
                            st.rerun()
                else:
                    if st.button("Borrar", icon=":material/delete:", type="secondary", key=f"cycle_log_del_{log_id}", use_container_width=True):
                        st.session_state[confirm_key] = True
                        st.rerun()


def _render_view_historial(
    supabase,
    user_id: str,
    cycles_recalc: list[dict],
    avg_length: int,
    hoy: date,
) -> None:
    if not cycles_recalc:
        render_empty_state(
            "Todavía no hay ciclos registrados",
            "Pulsa Registrar periodo para empezar a construir tu historial.",
            "calendar",
        )
        return

    # 1. Gráfico de barras de los últimos ciclos cerrados + media personal
    closed_cycles = [
        c for c in cycles_recalc
        if c.get("end_date") is not None
        and isinstance(c.get("cycle_length"), (int, float))
        and c["cycle_length"] > 0
    ]
    if closed_cycles:
        recent_closed = closed_cycles[-12:]
        bar_rows = []
        order_x = []
        for c in recent_closed:
            sd = parse_date_safe(c.get("start_date"))
            lbl = sd.strftime("%d/%m/%y") if sd else str(c.get("start_date"))
            if lbl in order_x:
                lbl = f"{lbl} ({c.get('id')})"
            order_x.append(lbl)
            bar_rows.append({
                "Inicio": lbl,
                "InicioCompleto": format_date_es(sd),
                "Duración": int(round(c["cycle_length"])),
            })

        df_bars = pd.DataFrame(bar_rows)
        df_avg = pd.DataFrame([{"Media": float(avg_length), "Etiqueta": f"Media: {avg_length} días"}])

        bars = (
            alt.Chart(df_bars)
            .mark_bar(color=_COLOR_ACENTO, cornerRadiusTopLeft=6, cornerRadiusTopRight=6)
            .encode(
                x=alt.X(
                    "Inicio:N",
                    sort=order_x,
                    title="Inicio del ciclo",
                    axis=alt.Axis(
                        labelColor="#6F685F",
                        titleColor="#26231F",
                        domainColor="#E8E2D9",
                        tickColor="#E8E2D9",
                        labelAngle=-25 if len(order_x) > 6 else 0,
                    ),
                ),
                y=alt.Y(
                    "Duración:Q",
                    title="Duración (días)",
                    axis=alt.Axis(
                        labelColor="#6F685F",
                        titleColor="#26231F",
                        gridColor="#EFECE6",
                        domainColor="transparent",
                    ),
                ),
                tooltip=[
                    alt.Tooltip("InicioCompleto:N", title="Inicio"),
                    alt.Tooltip("Duración:Q", title="Días"),
                ],
            )
        )
        avg_rule = (
            alt.Chart(df_avg)
            .mark_rule(color=_COLOR_SALVIA, strokeWidth=2, strokeDash=[6, 4])
            .encode(
                y="Media:Q",
                tooltip=[alt.Tooltip("Etiqueta:N", title="Referencia")],
            )
        )
        combined = (
            alt.layer(bars, avg_rule)
            .properties(height=260)
            .configure(background="transparent")
            .configure_view(strokeWidth=0)
        )

        with st.container(border=True):
            st.markdown(
                "".join([
                    '<div class="fg-card-header" style="margin-bottom:0.4rem;">',
                    f'<div class="fg-card-title">{svg_icon("calendar", size=18, color="#C66B4E")}<span>Duración de ciclos cerrados</span></div>',
                    render_badge(f"Media: {avg_length} días", "positive"),
                    '</div>',
                ]),
                unsafe_allow_html=True,
            )
            st.altair_chart(combined, use_container_width=True)
    else:
        st.info("El gráfico de barras se activará en cuanto registres tu segundo periodo y se cierre el primer ciclo.")

    # 2. Listado completo de ciclos (más reciente primero)
    st.markdown("<div style='height:0.35rem;'></div>", unsafe_allow_html=True)
    edit_id = st.session_state.get("_cycle_edit_id")
    if edit_id is not None:
        target = next((c for c in cycles_recalc if str(c.get("id")) == str(edit_id)), None)
        if target is not None:
            _dialog_editar_ciclo(supabase, user_id, target)
        else:
            st.session_state.pop("_cycle_edit_id", None)

    with st.container(border=True):
        st.markdown(
            "".join([
                '<div class="fg-card-header" style="margin-bottom:0.5rem;">',
                f'<div class="fg-card-title">{svg_icon("droplet", size=18, color="#C66B4E")}<span>Todos los ciclos</span></div>',
                render_badge(str(len(cycles_recalc)), "neutral"),
                '</div>',
            ]),
            unsafe_allow_html=True,
        )

        for row in reversed(cycles_recalc):
            cid = str(row.get("id"))
            sd = parse_date_safe(row.get("start_date"))
            ed = parse_date_safe(row.get("end_date"))
            is_active = ed is None
            if is_active:
                day_now = max(1, (hoy - sd).days + 1) if sd else 1
                end_html = render_badge("En curso", "accent")
                dur_txt = f"Día {day_now} (en curso)"
            else:
                end_html = esc_html(format_date_es(ed))
                dur_txt = f"{_safe_int(row.get('cycle_length'), 0)} días"

            confirm_key = f"_cycle_del_confirm_{cid}"
            c_info, c_edit, c_del = st.columns([3.5, 1.25, 1.35], vertical_alignment="center")
            with c_info:
                st.markdown(
                    "".join([
                        '<div style="padding:0.25rem 0;">',
                        f'<div class="fg-tx-desc">{esc_html(format_date_es(sd))} &nbsp;→&nbsp; {end_html}</div>',
                        f'<div class="fg-tx-meta">Duración: <strong>{esc_html(dur_txt)}</strong></div>',
                        '</div>',
                    ]),
                    unsafe_allow_html=True,
                )
            with c_edit:
                if st.button(
                    "Editar fecha",
                    icon=":material/edit:",
                    type="secondary",
                    key=f"cycle_edit_btn_{cid}",
                    use_container_width=True,
                ):
                    st.session_state["_cycle_edit_id"] = cid
                    st.rerun()
            with c_del:
                if st.session_state.get(confirm_key):
                    b_yes, b_no = st.columns(2)
                    with b_yes:
                        if st.button("Confirmar", type="primary", key=f"cycle_del_yes_{cid}", use_container_width=True):
                            ok, msg = delete_cycle_safe(supabase, user_id, row["id"])
                            st.session_state.pop(confirm_key, None)
                            if ok:
                                queue_notification(msg, level="success")
                                st.rerun()
                            else:
                                st.error(msg)
                    with b_no:
                        if st.button("No", type="secondary", key=f"cycle_del_no_{cid}", use_container_width=True):
                            st.session_state.pop(confirm_key, None)
                            st.rerun()
                else:
                    if st.button(
                        "Borrar",
                        icon=":material/delete:",
                        type="secondary",
                        key=f"cycle_del_btn_{cid}",
                        use_container_width=True,
                    ):
                        st.session_state[confirm_key] = True
                        st.rerun()


# ---------------------------------------------------------------------------
# Punto de entrada principal del módulo
# ---------------------------------------------------------------------------

def render_ui():
    supabase = get_supabase()
    if supabase is None:
        return

    user_id = str(st.session_state.user.id)
    hoy = date.today()

    # Cabecera unificada con botón protagonista "+ Registrar periodo"
    h_left, h_right = st.columns([3.7, 1.4], vertical_alignment="center")
    with h_left:
        render_page_header(
            "Ciclo",
            "Seguimiento de fases, predicciones y registro diario de bienestar",
            "heart",
        )
    with h_right:
        if st.button(
            "Registrar periodo",
            type="primary",
            icon=":material/add:",
            use_container_width=True,
            key="cycle_open_new_period_btn",
        ):
            _dialog_registrar_periodo(supabase, user_id)

    try:
        all_cycles_raw = _fetch_all_cycles(supabase, user_id)
    except Exception:
        st.error("No se pudieron cargar los datos de tu ciclo. Inténtalo de nuevo más tarde.")
        return

    cycles_recalc = recalculate_cycles_chronology(all_cycles_raw)
    avg_length = calculate_average_cycle_length(cycles_recalc, limit=6, default=28)

    # Selector de 3 vistas unificado (carga bajo demanda)
    if st.session_state.get("cycle_active_view") not in VISTAS_CICLO:
        st.session_state["cycle_active_view"] = VISTAS_CICLO[0]

    if hasattr(st, "segmented_control"):
        vista = st.segmented_control(
            "Vista",
            VISTAS_CICLO,
            default=VISTAS_CICLO[0],
            label_visibility="collapsed",
            key="cycle_active_view",
        )
    else:
        vista = st.radio(
            "Vista",
            VISTAS_CICLO,
            horizontal=True,
            label_visibility="collapsed",
            key="cycle_active_view",
        )

    if not vista:
        vista = VISTAS_CICLO[0]

    st.markdown("<div style='height:0.4rem;'></div>", unsafe_allow_html=True)

    if vista == VISTAS_CICLO[0]:
        _render_view_resumen_checkin(supabase, user_id, cycles_recalc, avg_length, hoy)
    elif vista == VISTAS_CICLO[1]:
        _render_view_analisis(supabase, user_id, cycles_recalc, avg_length, hoy)
    elif vista == VISTAS_CICLO[2]:
        _render_view_historial(supabase, user_id, cycles_recalc, avg_length, hoy)
