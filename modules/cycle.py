from datetime import date

import streamlit as st

from utils.db import get_supabase
from utils.notifications import queue_notification
from utils.ui import (
    esc_html,
    render_badge,
    render_empty_state,
    render_page_header,
    svg_icon,
)

_PHASE_VISUALS = {
    "Fase Menstrual": ("#FBF0EF", "droplet", "danger"),
    "Fase Folicular": ("#EDF4F0", "leaf", "positive"),
    "Fase Ovulatoria": ("#FCF5E8", "sun", "warning"),
    "Fase Lútea": ("#F9EFEA", "flower", "accent"),
}

_MOOD_OPTIONS = ["😊 Genial", "😐 Normal", "😫 Mal", "🤬 Irritable"]
_MOOD_LABELS = {
    "😊 Genial": "Genial",
    "😐 Normal": "Normal",
    "😫 Mal": "Mal",
    "🤬 Irritable": "Irritable",
}


def get_cycle_stats(supabase, user_id):
    # Calcula la media de los últimos 6 ciclos finalizados
    try:
        res = (
            supabase.table("cycles")
            .select("cycle_length")
            .eq("user_id", user_id)
            .not_.is_("end_date", "null")
            .order("start_date", desc=True)
            .limit(6)
            .execute()
        )
        ciclos = res.data or []
    except Exception:
        return 28  # Media estándar por defecto si falla la consulta

    longitudes = [
        c["cycle_length"]
        for c in ciclos
        if isinstance(c.get("cycle_length"), (int, float)) and c["cycle_length"] > 0
    ]
    if not longitudes:
        return 28  # Media estándar por defecto si no hay historial válido

    total_days = sum(longitudes)
    return max(21, int(total_days / len(longitudes)))  # Retorna la media (mínimo 21 días)


def get_current_phase(day, avg_length):
    # Proyección adaptada matemáticamente a la longitud del ciclo
    ovulation_day = int(avg_length / 2)

    if day <= 5:
        return "Fase Menstrual", "Baja energía. Priorizar descanso activo y alimentos ricos en hierro.", "#B84A42"
    elif day < ovulation_day - 1:
        return "Fase Folicular", "Pico de energía y tolerancia al esfuerzo. Ideal para alta intensidad.", "#4E7A65"
    elif day <= ovulation_day + 1:
        return "Fase Ovulatoria", "Pico de fuerza neuromuscular. Máximo rendimiento y sociabilidad.", "#C98A3A"
    else:
        return "Fase Lútea", "Aumento de fatiga y antojos (carbohidratos). Priorizar tareas ligeras y movilidad.", "#C66B4E"


def render_ui():
    supabase = get_supabase()
    if supabase is None:
        return

    render_page_header(
        "Ciclo",
        "Seguimiento de fases y registro diario de energía y bienestar.",
        "heart",
    )

    user_id = st.session_state.user.id
    hoy = date.today()
    hoy_iso = hoy.isoformat()

    # 1. Recuperar el ciclo activo (aquel sin fecha de fin)
    try:
        res_active = supabase.table("cycles").select("*").eq("user_id", user_id).is_("end_date", "null").execute()
        ciclo_actual = res_active.data[0] if res_active.data else None
    except Exception:
        st.error("No se pudieron cargar los datos de tu ciclo. Inténtalo de nuevo más tarde.")
        return

    avg_length = get_cycle_stats(supabase, user_id)

    # 2. Visualización de Fase Actual
    start_date = None
    if ciclo_actual:
        try:
            start_date = date.fromisoformat(str(ciclo_actual.get("start_date"))[:10])
        except (TypeError, ValueError):
            start_date = None

    col_phase, col_checkin = st.columns([1, 1], gap="medium")

    with col_phase:
        if ciclo_actual and start_date is not None:
            current_day = (hoy - start_date).days + 1
            fase_nombre, fase_desc, accent_color = get_current_phase(current_day, avg_length)
            soft_bg, phase_icon, badge_tone = _PHASE_VISUALS.get(
                fase_nombre,
                ("#F9EFEA", "heart", "accent"),
            )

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
                '</div>',
            ])
            st.markdown(phase_html, unsafe_allow_html=True)
        else:
            render_empty_state(
                "Sin ciclo activo",
                "Pulsa el botón inferior cuando empiece tu periodo para iniciar el seguimiento.",
                "droplet",
            )

        # Botón principal de un clic para registrar nuevo periodo
        if st.button(
            "Empezó mi periodo hoy",
            type="primary",
            icon=":material/water_drop:",
            use_container_width=True,
        ):
            if start_date == hoy:
                st.warning("Ya has registrado un inicio de periodo hoy. No hace falta volver a pulsarlo.")
            elif start_date is not None and start_date > hoy:
                st.warning("Ya existe un inicio de periodo registrado con una fecha posterior a hoy.")
            else:
                try:
                    res_today = (
                        supabase.table("cycles")
                        .select("id")
                        .eq("user_id", user_id)
                        .eq("start_date", hoy_iso)
                        .execute()
                    )
                    if res_today.data:
                        st.warning("Ya has registrado un inicio de periodo hoy. No hace falta volver a pulsarlo.")
                    else:
                        if ciclo_actual and start_date is not None:
                            dias_ciclo = (hoy - start_date).days
                            supabase.table("cycles").update({
                                "end_date": hoy_iso,
                                "cycle_length": dias_ciclo,
                            }).eq("id", ciclo_actual["id"]).execute()

                        supabase.table("cycles").insert({
                            "user_id": user_id,
                            "start_date": hoy_iso,
                        }).execute()
                        queue_notification("Ciclo registrado.", level="success")
                        st.rerun()
                except Exception:
                    st.error("No se pudo registrar el inicio del periodo. Revisa tu conexión e inténtalo de nuevo.")

    # 3. Check-in Diario (Alta velocidad, baja fricción)
    with col_checkin:
        st.subheader("Check-in Diario")

        try:
            res_log = supabase.table("daily_logs").select("id").eq("user_id", user_id).eq("log_date", hoy_iso).execute()
        except Exception:
            st.error("No se pudo comprobar tu check-in de hoy. Inténtalo de nuevo más tarde.")
            return

        if res_log.data:
            done_html = "".join([
                '<div class="fg-card" style="background-color:#EDF4F0;border-color:#CDE0D6;">',
                '<div class="fg-card-title" style="color:#4E7A65;margin-bottom:0.25rem;">',
                svg_icon("check_circle", size=19, color="#4E7A65"),
                '<span>Check-in completado por hoy</span>',
                '</div>',
                '<p class="fg-phase-desc">Gracias por registrar cómo te sientes hoy. Vuelve mañana para continuar el seguimiento.</p>',
                '</div>',
            ])
            st.markdown(done_html, unsafe_allow_html=True)
        else:
            with st.container(border=True):
                with st.form("daily_log_form"):
                    st.write("**Estado de ánimo**")
                    mood = st.radio(
                        "Estado de ánimo",
                        _MOOD_OPTIONS,
                        format_func=lambda m: _MOOD_LABELS.get(m, m),
                        horizontal=True,
                        label_visibility="collapsed",
                    )

                    st.write("**Niveles físicos (1 - 10)**")
                    c_energy, c_pain = st.columns(2)
                    with c_energy:
                        energy = st.slider("Energía", 1, 10, 5)
                    with c_pain:
                        pain = st.slider("Molestias / Dolor", 1, 10, 1)

                    if st.form_submit_button("Guardar Check-in", type="primary", icon=":material/check:", use_container_width=True):
                        if not ciclo_actual:
                            st.error("Registra primero el inicio de tu periodo.")
                        else:
                            try:
                                supabase.table("daily_logs").insert({
                                    "user_id": user_id,
                                    "cycle_id": ciclo_actual["id"],
                                    "log_date": hoy_iso,
                                    "mood": mood,
                                    "energy_level": energy,
                                    "pain_level": pain,
                                }).execute()
                                queue_notification("Check-in diario guardado.", level="success")
                                st.rerun()
                            except Exception:
                                st.error("No se pudo guardar el check-in diario. Revisa tu conexión e inténtalo de nuevo.")
