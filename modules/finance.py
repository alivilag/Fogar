import calendar
from datetime import date, datetime, timedelta
import math
import time

import altair as alt
import pandas as pd
import streamlit as st

from utils.db import supabase
from utils.notifications import queue_notification
from utils.ui import (
    esc_html,
    render_badge,
    render_empty_state,
    render_kpi_card,
    render_page_header,
    svg_icon,
)


CATEGORIAS_TECNICAS = ("Cuentas por cobrar", "Cuentas por pagar", "Liquidación")
CATEGORIAS_GASTO = ["Comida", "Casa", "Ocio", "Transporte", "Salud", "Otros"]
CATEGORIAS_INGRESO = ["Sueldo", "Extra", "Regalo", "Reembolso", "Inversiones", "Otros"]
VISTAS_FINANZAS = [
    ":material/add: Nuevo",
    ":material/person: Mis Finanzas",
    ":material/savings: Ahorros",
    ":material/home: Cuentas del Hogar",
]

MESES_CORTOS_ES = {
    1: "Ene",
    2: "Feb",
    3: "Mar",
    4: "Abr",
    5: "May",
    6: "Jun",
    7: "Jul",
    8: "Ago",
    9: "Sep",
    10: "Oct",
    11: "Nov",
    12: "Dic",
}
MESES_LARGOS_ES = {
    1: "Enero",
    2: "Febrero",
    3: "Marzo",
    4: "Abril",
    5: "Mayo",
    6: "Junio",
    7: "Julio",
    8: "Agosto",
    9: "Septiembre",
    10: "Octubre",
    11: "Noviembre",
    12: "Diciembre",
}

PREFIJO_PRESTAMO = "Préstamo a la casa por "
SUFIJO_ADELANTADO = " (Adelantado por compañer@)"
COLORES_EDITORIALES = [
    "#C66B4E",
    "#4E7A65",
    "#C98A3A",
    "#5B7387",
    "#A88363",
    "#8C6A7B",
    "#D89578",
    "#7B9A89",
]
COLORES_PASTEL = COLORES_EDITORIALES
CACHE_TTL_SHARED_SECONDS = 120


# ---------------------------------------------------------------------------
# Helpers defensivos y de formato en español
# ---------------------------------------------------------------------------

def _safe_float(value, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(num) or math.isinf(num):
        return default
    return num


def _safe_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _safe_str(value, default: str = "") -> str:
    return default if value is None else str(value)


def _has_household() -> bool:
    hh_id = st.session_state.get("household_id")
    return bool(hh_id and hh_id != "personal")


def _parse_date(value) -> date | None:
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


def format_eur(amount) -> str:
    """Formatea un importe en euros al estilo español (1.250,50 €)."""
    val = _safe_float(amount, 0.0)
    if abs(val) < 0.005:
        val = 0.0
    formateado = f"{val:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"{formateado} €"


def format_date_es(value) -> str:
    """Formatea una fecha al estilo español (DD/MM/YYYY)."""
    parsed = _parse_date(value)
    return parsed.strftime("%d/%m/%Y") if parsed else ""


def format_month_es(value, month: int | None = None) -> str:
    """Formatea un mes/año en español corto (Ene 2026 .. Dic 2026)."""
    if month is not None:
        m = int(month)
        return f"{MESES_CORTOS_ES.get(m, str(m))} {int(value)}"
    parsed = _parse_date(value)
    if parsed is None:
        return _safe_str(value)
    return f"{MESES_CORTOS_ES[parsed.month]} {parsed.year}"


# ---------------------------------------------------------------------------
# Lógica pura de dominio (reparto, deudas y reconstrucción de tickets)
# ---------------------------------------------------------------------------

def calcular_reparto_gasto(
    amount,
    my_id,
    miembros,
    split_mode,
    split_pcts,
    prev_transactions=None,
) -> tuple[float, dict[str, float]]:
    """Calcula el reparto exacto al céntimo para N >= 2 miembros sin drift ni duplicados."""
    miembros_unicos = list(dict.fromkeys(m for m in (miembros or []) if m is not None))
    if my_id is not None and my_id not in miembros_unicos:
        miembros_unicos.insert(0, my_id)

    other_ids = [u for u in miembros_unicos if u != my_id]
    amt = _safe_float(amount, 0.0)
    if not other_ids or amt <= 0:
        return (round(max(0.0, amt), 2), {})

    pct_igual = 100.0 / len(miembros_unicos)
    mode = split_mode or "50/50"
    split_pcts_safe = _safe_dict(split_pcts)
    prev_rows = prev_transactions or []

    if mode == "Manual":
        raw = {
            u: max(
                0.0,
                _safe_float(split_pcts_safe.get(str(u), split_pcts_safe.get(u)), 0.0),
            )
            for u in miembros_unicos
        }
        total_manual = sum(raw.values())
        if total_manual > 0:
            pcts = {u: (raw[u] / total_manual) * 100.0 for u in miembros_unicos}
        else:
            pcts = {u: pct_igual for u in miembros_unicos}
    elif mode == "Proporcional a ingresos del mes anterior":
        ingresos = {u: 0.0 for u in miembros_unicos}
        for t in prev_rows:
            u = t.get("user_id")
            if u in ingresos and t.get("type") == "ingreso" and t.get("category") not in CATEGORIAS_TECNICAS:
                ingresos[u] += max(0.0, _safe_float(t.get("amount"), 0.0))
        total_ing = sum(ingresos.values())
        if total_ing > 0:
            pcts = {u: (ingresos[u] / total_ing) * 100.0 for u in miembros_unicos}
        else:
            pcts = {u: pct_igual for u in miembros_unicos}
    elif mode == "Proporcional a balance del mes anterior":
        balances = {u: 0.0 for u in miembros_unicos}
        for t in prev_rows:
            u = t.get("user_id")
            if u in balances and t.get("category") not in CATEGORIAS_TECNICAS:
                val = _safe_float(t.get("amount"), 0.0)
                if t.get("type") == "ingreso":
                    balances[u] += val
                elif t.get("type") == "gasto":
                    balances[u] -= val
        positivos = {u: max(0.0, balances[u]) for u in miembros_unicos}
        total_bal = sum(positivos.values())
        if total_bal > 0:
            pcts = {u: (positivos[u] / total_bal) * 100.0 for u in miembros_unicos}
        else:
            pcts = {u: pct_igual for u in miembros_unicos}
    else:
        pcts = {u: pct_igual for u in miembros_unicos}

    # Método de mayores restos (Hamilton) para cuadrar exactamente al céntimo
    total_cents = round(amt * 100)
    exact = {u: total_cents * pcts[u] / 100.0 for u in miembros_unicos}
    cents = {u: math.floor(exact[u]) for u in miembros_unicos}
    rem = total_cents - sum(cents.values())
    orden = sorted(
        enumerate(miembros_unicos),
        key=lambda pair: (-(exact[pair[1]] - cents[pair[1]]), pair[0]),
    )
    for idx in range(max(0, rem)):
        cents[orden[idx % len(orden)][1]] += 1

    my_amount = round(cents[my_id] / 100.0, 2)
    other_amounts = {u: round(cents[u] / 100.0, 2) for u in other_ids}
    return my_amount, other_amounts


def construir_asientos_gasto_comun(
    amount,
    my_id,
    miembros,
    category,
    description,
    household_id,
    created_at,
    split_mode,
    split_pcts,
    prev_transactions=None,
) -> list[dict]:
    """Genera los asientos contables de un gasto común manteniendo el esquema actual."""
    my_amount, other_amounts = calcular_reparto_gasto(
        amount=amount,
        my_id=my_id,
        miembros=miembros,
        split_mode=split_mode,
        split_pcts=split_pcts,
        prev_transactions=prev_transactions,
    )
    total_other = round(sum(other_amounts.values()), 2)
    desc_clean = _safe_str(description).strip()

    data_list: list[dict] = []
    # 1. Gasto real del pagador
    if my_amount > 0:
        data_list.append({
            "user_id": my_id,
            "type": "gasto",
            "amount": my_amount,
            "category": category,
            "description": desc_clean,
            "is_common": True,
            "household_id": household_id,
            "created_at": created_at,
        })

    # 2. Préstamo total del pagador y cuotas individuales de cada compañero
    if total_other > 0:
        data_list.append({
            "user_id": my_id,
            "type": "gasto",
            "amount": total_other,
            "category": "Cuentas por cobrar",
            "description": f"{PREFIJO_PRESTAMO}{desc_clean}",
            "is_common": True,
            "household_id": household_id,
            "created_at": created_at,
        })

        for o_id, o_amt in other_amounts.items():
            if o_amt > 0:
                # 3. Gasto real del no-pagador (su consumo real)
                data_list.append({
                    "user_id": o_id,
                    "type": "gasto",
                    "amount": o_amt,
                    "category": category,
                    "description": f"{desc_clean}{SUFIJO_ADELANTADO}",
                    "is_common": True,
                    "household_id": household_id,
                    "created_at": created_at,
                })
                # 4. Deuda del no-pagador (ingreso técnico que compensa liquidez)
                data_list.append({
                    "user_id": o_id,
                    "type": "ingreso",
                    "amount": o_amt,
                    "category": "Cuentas por pagar",
                    "description": f"Deuda con la casa por {desc_clean}",
                    "is_common": True,
                    "household_id": household_id,
                    "created_at": created_at,
                })

    return data_list


def calcular_deudas_netas(transacciones, user_ids=None) -> dict[str, float]:
    """Calcula el saldo neto de deudas por usuario sin provocar KeyError."""
    filtrar = user_ids is not None
    deudas: dict[str, float] = {u: 0.0 for u in (user_ids or [])}

    for t in (transacciones or []):
        u = t.get("user_id")
        if u is None:
            continue
        if filtrar and u not in deudas:
            continue
        if u not in deudas:
            deudas[u] = 0.0

        cat = t.get("category")
        amt = _safe_float(t.get("amount"), 0.0)
        tx_type = t.get("type")

        if cat == "Cuentas por cobrar":
            deudas[u] += amt
        elif cat == "Cuentas por pagar":
            deudas[u] -= amt
        elif cat == "Liquidación":
            if tx_type == "gasto":
                deudas[u] += amt
            elif tx_type == "ingreso":
                deudas[u] -= amt

    return {u: round(v, 2) for u, v in deudas.items()}


def formatear_aviso_deuda_personal(
    deuda_mia,
    my_id,
    nombres_miembros,
) -> tuple[str, str] | None:
    """Genera un aviso seguro de deuda pendiente aunque el usuario esté solo o haya 3+ miembros."""
    deuda = _safe_float(deuda_mia, 0.0)
    if deuda > 0.01:
        return ("credit", f"Te deben {format_eur(deuda)} en el hogar.")
    if deuda < -0.01:
        otros = [n for u, n in _safe_dict(nombres_miembros).items() if u != my_id and n]
        if len(otros) == 1:
            return ("debt", f"Debes {format_eur(abs(deuda))} a {otros[0]}.")
        return ("debt", f"Debes {format_eur(abs(deuda))} en el hogar.")
    return None


def reconstruir_tickets_comunes(transacciones) -> list[dict]:
    """Reconstruye tickets comunes emparejando solo patas del mismo gasto (1-a-1)."""
    rows = transacciones or []
    cat_por_adelantado: dict[tuple[str, str], str] = {}

    # Pasada 1: recuperar categoría real a partir de los asientos de compañeros
    for t in rows:
        if t.get("type") != "gasto":
            continue
        cat = _safe_str(t.get("category"))
        desc = _safe_str(t.get("description"))
        if SUFIJO_ADELANTADO in desc and cat and cat not in CATEGORIAS_TECNICAS:
            created_at = _safe_str(t.get("created_at"))
            desc_base = desc.replace(SUFIJO_ADELANTADO, "").strip()
            cat_por_adelantado.setdefault((created_at, desc_base), cat)

    # Pasada 2: emparejar pata real + pata préstamo del pagador 1-a-1
    tickets: list[dict] = []
    for t in rows:
        if t.get("type") != "gasto":
            continue
        cat = _safe_str(t.get("category"))
        if cat == "Liquidación":
            continue
        desc = _safe_str(t.get("description"))
        if SUFIJO_ADELANTADO in desc:
            continue

        created_at = _safe_str(t.get("created_at"))
        pagador = t.get("user_id")
        amt = _safe_float(t.get("amount"), 0.0)
        es_prestamo = cat == "Cuentas por cobrar"

        if es_prestamo and desc.startswith(PREFIJO_PRESTAMO):
            desc_base = desc[len(PREFIJO_PRESTAMO):].strip()
        else:
            desc_base = desc.strip()

        leg_flag = "_has_loan" if es_prestamo else "_has_real"
        emparejado = None
        for ticket in tickets:
            if (
                ticket["created_at"] == created_at
                and ticket["pagador"] == pagador
                and ticket["desc"] == desc_base
                and not ticket[leg_flag]
            ):
                emparejado = ticket
                break

        if emparejado is None:
            emparejado = {
                "created_at": created_at,
                "pagador": pagador,
                "total": 0.0,
                "desc": desc_base,
                "cat": "",
                "_has_real": False,
                "_has_loan": False,
            }
            tickets.append(emparejado)

        emparejado[leg_flag] = True
        emparejado["total"] += amt
        if not es_prestamo and cat:
            emparejado["cat"] = cat

    # Pasada 3: limpiar metadatos internos y ordenar por fecha descendente
    resultado: list[dict] = []
    for ticket in tickets:
        cat_final = ticket["cat"] or cat_por_adelantado.get(
            (ticket["created_at"], ticket["desc"]),
            "Otros",
        )
        resultado.append({
            "created_at": ticket["created_at"],
            "pagador": ticket["pagador"],
            "total": round(ticket["total"], 2),
            "desc": ticket["desc"] or "Sin descripción",
            "cat": cat_final,
        })

    resultado.sort(key=lambda x: x["created_at"], reverse=True)
    return resultado


# ---------------------------------------------------------------------------
# Caché aislada por sesión y acceso seguro a Supabase
# ---------------------------------------------------------------------------

def _get_cache_store() -> dict:
    if "_finance_cache" not in st.session_state or not isinstance(st.session_state["_finance_cache"], dict):
        st.session_state["_finance_cache"] = {}
    return st.session_state["_finance_cache"]


def _cache_get(key, ttl: int | None = None):
    store = _get_cache_store()
    entry = store.get(key)
    if entry is None:
        return False, None
    ts, value = entry
    if ttl is not None and (time.monotonic() - ts) > ttl:
        store.pop(key, None)
        return False, None
    return True, value


def _cache_set(key, value) -> None:
    store = _get_cache_store()
    store[key] = (time.monotonic(), value)


def _invalidate_cache(*kinds: str) -> None:
    store = _get_cache_store()
    if not kinds:
        store.clear()
        return
    for key in list(store.keys()):
        if isinstance(key, tuple) and key and key[0] in kinds:
            store.pop(key, None)


def _get_savings(user_id) -> list[dict] | None:
    key = ("savings", user_id)
    hit, val = _cache_get(key)
    if hit:
        return val
    try:
        res = supabase.table("savings").select("*").eq("user_id", user_id).execute()
        data = res.data or []
        _cache_set(key, data)
        return data
    except Exception:
        st.error("No se pudieron cargar tus cuentas de ahorro. Inténtalo de nuevo más tarde.")
        return None


def _get_savings_history(user_id) -> list[dict] | None:
    key = ("savings_history", user_id)
    hit, val = _cache_get(key)
    if hit:
        return val
    try:
        res = (
            supabase.table("savings_history")
            .select("*")
            .eq("user_id", user_id)
            .order("date")
            .execute()
        )
        data = res.data or []
        _cache_set(key, data)
        return data
    except Exception:
        st.error("No se pudo cargar la evolución del ahorro. Inténtalo de nuevo más tarde.")
        return None


def _get_monthly_goal(user_id) -> float:
    key = ("goal", user_id)
    hit, val = _cache_get(key, ttl=CACHE_TTL_SHARED_SECONDS)
    if hit:
        return _safe_float(val, 0.0)
    try:
        res = supabase.table("users").select("monthly_savings_goal").eq("id", user_id).execute()
        raw = res.data[0].get("monthly_savings_goal") if res.data else 0.0
        goal = max(0.0, _safe_float(raw, 0.0))
        _cache_set(key, goal)
        return goal
    except Exception:
        return 0.0


def _get_household(household_id) -> dict | None:
    key = ("household", household_id)
    hit, val = _cache_get(key, ttl=CACHE_TTL_SHARED_SECONDS)
    if hit:
        return val
    try:
        res = supabase.table("households").select("*").eq("id", household_id).execute()
        data = res.data[0] if res.data else None
        if data is None:
            st.error("No se pudo cargar la configuración del hogar.")
            return None
        _cache_set(key, data)
        return data
    except Exception:
        st.error("No se pudo cargar la configuración del hogar. Inténtalo de nuevo más tarde.")
        return None


def _get_household_members(household_id) -> dict[str, str] | None:
    key = ("members", household_id)
    hit, val = _cache_get(key, ttl=CACHE_TTL_SHARED_SECONDS)
    if hit:
        return val
    try:
        res = (
            supabase.table("household_members")
            .select("user_id, users(name)")
            .eq("household_id", household_id)
            .execute()
        )
        miembros: dict[str, str] = {}
        for m in (res.data or []):
            uid = m.get("user_id")
            if uid is None:
                continue
            user_obj = m.get("users")
            nombre = ""
            if isinstance(user_obj, dict):
                nombre = _safe_str(user_obj.get("name")).strip()
            miembros[uid] = nombre or "Miembro"
        _cache_set(key, miembros)
        return miembros
    except Exception:
        st.error("No se pudieron cargar los miembros del hogar. Inténtalo de nuevo más tarde.")
        return None


def check_monthly_savings_history(user_id) -> None:
    hoy = date.today()
    clave_sesion = (user_id, hoy.strftime("%Y-%m"))
    if st.session_state.get("_finance_savings_hist_checked") == clave_sesion:
        return

    primer_dia_este_mes = hoy.replace(day=1)
    ultimo_dia_mes_pasado = primer_dia_este_mes - timedelta(days=1)

    try:
        res = (
            supabase.table("savings_history")
            .select("id")
            .eq("user_id", user_id)
            .eq("date", ultimo_dia_mes_pasado.isoformat())
            .execute()
        )
        if not res.data:
            hit, ahorros = _cache_get(("savings", user_id))
            if not hit:
                res_savings = supabase.table("savings").select("*").eq("user_id", user_id).execute()
                ahorros = res_savings.data or []
                _cache_set(("savings", user_id), ahorros)
            total = sum(_safe_float(s.get("amount"), 0.0) for s in ahorros)

            supabase.table("savings_history").insert({
                "user_id": user_id,
                "date": ultimo_dia_mes_pasado.isoformat(),
                "total_amount": round(total, 2),
            }).execute()
            _invalidate_cache("savings_history")

        st.session_state["_finance_savings_hist_checked"] = clave_sesion
    except Exception:
        # Comprobación silenciosa: no bloqueamos la vista si hay un fallo temporal
        pass


# ---------------------------------------------------------------------------
# Selectores de periodo y gráficos en español
# ---------------------------------------------------------------------------

def get_period_selectors(key_prefix: str) -> tuple[int, int]:
    col_mes, col_anio = st.columns(2)
    hoy = datetime.now()
    with col_mes:
        meses = {0: "Resumen Anual", **MESES_LARGOS_ES}
        mes_sel = st.selectbox(
            "Período",
            list(meses.keys()),
            index=hoy.month,
            format_func=lambda x: meses[x],
            key=f"{key_prefix}_mes",
        )
    with col_anio:
        anios = sorted(set(range(2026, 2031)) | {hoy.year})
        idx_anio = anios.index(hoy.year) if hoy.year in anios else 0
        anio_sel = st.selectbox("Año", anios, index=idx_anio, key=f"{key_prefix}_anio")
    return mes_sel, anio_sel


def get_date_range(mes: int, anio: int) -> tuple[str, str, str]:
    if mes == 0:
        inicio = f"{anio}-01-01T00:00:00"
        fin = f"{anio}-12-31T23:59:59.999999"
        titulo = f"Resumen Anual ({anio})"
    else:
        _, ultimo_dia = calendar.monthrange(anio, mes)
        inicio = f"{anio}-{mes:02d}-01T00:00:00"
        fin = f"{anio}-{mes:02d}-{ultimo_dia:02d}T23:59:59.999999"
        titulo = f"Balance Mensual ({format_month_es(anio, mes)})"
    return inicio, fin, titulo


def plot_pie_chart(data_dict: dict, name_col: str, val_col: str) -> None:
    datos_validos = [
        {name_col: _safe_str(k).strip() or "Sin especificar", val_col: round(_safe_float(v, 0.0), 2)}
        for k, v in (data_dict or {}).items()
        if _safe_float(v, 0.0) > 0
    ]
    if not datos_validos:
        st.info("No hay datos suficientes para el gráfico.")
        return

    df = pd.DataFrame(datos_validos)
    df["Importe"] = df[val_col].apply(format_eur)

    chart = (
        alt.Chart(df)
        .mark_arc(innerRadius=52, stroke="#FFFFFF", strokeWidth=2)
        .encode(
            theta=alt.Theta(field=val_col, type="quantitative"),
            color=alt.Color(
                field=name_col,
                type="nominal",
                scale=alt.Scale(range=COLORES_EDITORIALES),
                legend=alt.Legend(labelColor="#6F685F", titleColor="#26231F", symbolType="circle"),
            ),
            tooltip=[name_col, "Importe"],
        )
        .configure(background="transparent")
        .configure_view(strokeWidth=0)
    )
    st.altair_chart(chart, use_container_width=True)


def plot_bar_chart_es(rows: list[dict], x_col: str, y_col: str, color: str, order_x: list[str]) -> None:
    if not rows:
        st.info("No hay datos suficientes para el gráfico.")
        return

    df = pd.DataFrame(rows)
    df["Importe"] = df[y_col].apply(format_eur)

    chart = (
        alt.Chart(df)
        .mark_bar(color=color, cornerRadiusTopLeft=6, cornerRadiusTopRight=6)
        .encode(
            x=alt.X(
                f"{x_col}:N",
                sort=order_x,
                title="Mes",
                axis=alt.Axis(labelColor="#6F685F", titleColor="#26231F", domainColor="#E8E2D9", tickColor="#E8E2D9"),
            ),
            y=alt.Y(
                f"{y_col}:Q",
                title=y_col,
                axis=alt.Axis(labelColor="#6F685F", titleColor="#26231F", gridColor="#EFECE6", domainColor="transparent"),
            ),
            tooltip=[x_col, "Importe"],
        )
        .configure(background="transparent")
        .configure_view(strokeWidth=0)
    )
    st.altair_chart(chart, use_container_width=True)


def actualizar_ahorros(user_id, diff, account_id=None, defer_notifications: bool = False) -> None:
    delta = _safe_float(diff, 0.0)
    try:
        if account_id:
            res = supabase.table("savings").select("amount, account_name").eq("id", account_id).execute()
            if res.data:
                new_amount = round(_safe_float(res.data[0].get("amount"), 0.0) + delta, 2)
                supabase.table("savings").update({"amount": new_amount}).eq("id", account_id).execute()
                if user_id == st.session_state.user.id:
                    _invalidate_cache("savings")
                nombre_cta = _safe_str(res.data[0].get("account_name")).strip() or "Cuenta"
                msg = f"Cuenta '{nombre_cta}' actualizada: {format_eur(new_amount)}"
                if defer_notifications:
                    queue_notification(msg, level="info")
                else:
                    st.info(msg)
        else:
            res_savings = supabase.table("savings").select("id, amount").eq("user_id", user_id).execute()
            ahorros = res_savings.data or []
            if len(ahorros) == 1:
                new_amount = round(_safe_float(ahorros[0].get("amount"), 0.0) + delta, 2)
                supabase.table("savings").update({"amount": new_amount}).eq("id", ahorros[0]["id"]).execute()
                if user_id == st.session_state.user.id:
                    _invalidate_cache("savings")
                    msg = f"Ahorros actualizados automáticamente: {format_eur(new_amount)}"
                    if defer_notifications:
                        queue_notification(msg, level="info")
                    else:
                        st.info(msg)
            elif len(ahorros) > 1 and user_id == st.session_state.user.id:
                if defer_notifications:
                    queue_notification(
                        "Tienes varias cuentas de ahorro. Ajusta manualmente el saldo correspondiente a esta liquidación.",
                        level="warning",
                        prominent=True,
                    )
                else:
                    st.warning("Tienes varias cuentas. Ajusta el saldo manualmente para los movimientos de terceros.")
    except Exception:
        if defer_notifications:
            queue_notification(
                "La liquidación se guardó, pero no se pudo actualizar el saldo de ahorros automáticamente. Revísalo en Ahorros.",
                level="warning",
                prominent=True,
            )
        else:
            st.warning("El movimiento se guardó, pero no se pudo actualizar el saldo de ahorros automáticamente.")


# ---------------------------------------------------------------------------
# Entrada principal y vistas
# ---------------------------------------------------------------------------

def render_ui() -> None:
    render_page_header(
        "Finanzas",
        "Control de movimientos, ahorros y cuentas compartidas del hogar.",
        "wallet",
    )

    check_monthly_savings_history(st.session_state.user.id)

    if hasattr(st, "segmented_control"):
        vista = st.segmented_control(
            "Sección",
            VISTAS_FINANZAS,
            default=VISTAS_FINANZAS[0],
            label_visibility="collapsed",
            key="finance_active_view",
        )
    else:
        vista = st.radio(
            "Sección",
            VISTAS_FINANZAS,
            horizontal=True,
            label_visibility="collapsed",
            key="finance_active_view",
        )

    if not vista:
        vista = VISTAS_FINANZAS[0]

    if vista == VISTAS_FINANZAS[0]:
        add_transaction_form()
    elif vista == VISTAS_FINANZAS[1]:
        render_personal_finances()
    elif vista == VISTAS_FINANZAS[2]:
        render_savings()
    elif vista == VISTAS_FINANZAS[3]:
        if _has_household():
            render_household_finances()
        else:
            st.info("No tienes un hogar configurado. Ve a 'Mis Hogares' para unirte a uno.")


def add_transaction_form() -> None:
    my_id = st.session_state.user.id
    with st.container(border=True):
        # Fuera del form para que la UI reaccione al instante entre Gasto e Ingreso
        tipo = st.radio(
            "Tipo de movimiento",
            ["gasto", "ingreso"],
            format_func=lambda x: "Gasto" if x == "gasto" else "Ingreso",
            horizontal=True,
            key="finance_tx_tipo",
        )

        ahorros = _get_savings(my_id) or []

        with st.form("transaction_form", clear_on_submit=True):
            col1, col2 = st.columns(2)
            with col1:
                amount = st.number_input("Cantidad (€)", min_value=0.01, format="%0.2f")
            with col2:
                categorias = CATEGORIAS_GASTO if tipo == "gasto" else CATEGORIAS_INGRESO
                category = st.selectbox("Categoría", categorias, key=f"finance_tx_cat_{tipo}")

            placeholder_desc = (
                "Descripción (Ej. Compra súper)" if tipo == "gasto" else "Descripción (Ej. Nómina)"
            )
            description = st.text_input(placeholder_desc)

            selected_account_id = None
            if ahorros:
                opciones = {a["id"]: _safe_str(a.get("account_name")).strip() or "Cuenta" for a in ahorros}
                selected_account_id = st.selectbox(
                    "Cuenta afectada",
                    list(opciones.keys()),
                    format_func=lambda x: opciones[x],
                )

            fecha_input = st.date_input(
                "Fecha del movimiento",
                value=date.today(),
                format="DD/MM/YYYY",
            )

            is_common = False
            if tipo == "gasto" and _has_household():
                is_common = st.checkbox("Es un gasto común (pagado por mí, pero a dividir)")

            if st.form_submit_button("Guardar Movimiento", type="primary", icon=":material/save:", use_container_width=True):
                created_at = datetime.combine(fecha_input, datetime.now().time()).isoformat()
                desc_clean = _safe_str(description).strip()

                if is_common:
                    hh_id = st.session_state.household_id
                    hh_data = _get_household(hh_id)
                    miembros_dict = _get_household_members(hh_id)
                    if hh_data is None or miembros_dict is None:
                        return

                    miembros = list(miembros_dict.keys())
                    if len(miembros) < 2:
                        st.warning("Necesitas que otra persona esté en el hogar para registrar un gasto común.")
                        return

                    split_mode = _safe_str(hh_data.get("split_mode"), "50/50") or "50/50"
                    split_pcts = _safe_dict(hh_data.get("split_percentages"))
                    prev_transactions = []

                    if split_mode in (
                        "Proporcional a ingresos del mes anterior",
                        "Proporcional a balance del mes anterior",
                    ):
                        hoy = date.today()
                        ultimo_dia_mes_pasado = hoy.replace(day=1) - timedelta(days=1)
                        primer_dia_mes_pasado = ultimo_dia_mes_pasado.replace(day=1)
                        inicio_prev = f"{primer_dia_mes_pasado}T00:00:00"
                        fin_prev = f"{ultimo_dia_mes_pasado}T23:59:59.999999"
                        try:
                            res_prev = (
                                supabase.table("transactions")
                                .select("user_id, amount, type, category")
                                .in_("user_id", miembros)
                                .gte("created_at", inicio_prev)
                                .lte("created_at", fin_prev)
                                .execute()
                            )
                            prev_transactions = res_prev.data or []
                        except Exception:
                            st.error("No se pudieron consultar los datos del mes anterior para calcular el reparto.")
                            return

                    data_list = construir_asientos_gasto_comun(
                        amount=amount,
                        my_id=my_id,
                        miembros=miembros,
                        category=category,
                        description=desc_clean,
                        household_id=hh_id,
                        created_at=created_at,
                        split_mode=split_mode,
                        split_pcts=split_pcts,
                        prev_transactions=prev_transactions,
                    )

                    try:
                        supabase.table("transactions").insert(data_list).execute()
                        st.success("Gasto común dividido y registrado en todas las cuentas.")
                        actualizar_ahorros(my_id, -amount, selected_account_id)
                        _invalidate_cache("savings")
                    except Exception:
                        st.error("No se pudo guardar el gasto común. Revisa tu conexión e inténtalo de nuevo.")
                else:
                    data = {
                        "user_id": my_id,
                        "type": tipo,
                        "amount": round(_safe_float(amount, 0.0), 2),
                        "category": category,
                        "description": desc_clean,
                        "is_common": False,
                        "household_id": None,
                        "created_at": created_at,
                    }
                    try:
                        supabase.table("transactions").insert(data).execute()
                        st.success("Movimiento registrado.")
                        diff = amount if tipo == "ingreso" else -amount
                        actualizar_ahorros(my_id, diff, selected_account_id)
                        _invalidate_cache("savings")
                    except Exception:
                        st.error("No se pudo guardar el movimiento. Revisa tu conexión e inténtalo de nuevo.")


def render_personal_finances() -> None:
    my_id = st.session_state.user.id
    mes, anio = get_period_selectors("pers")
    fecha_inicio, fecha_fin, titulo = get_date_range(mes, anio)

    st.subheader(titulo)

    try:
        res = (
            supabase.table("transactions")
            .select("*")
            .eq("user_id", my_id)
            .gte("created_at", fecha_inicio)
            .lte("created_at", fecha_fin)
            .execute()
        )
        movs = res.data or []
    except Exception:
        st.error("No se pudieron cargar tus movimientos. Revisa tu conexión e inténtalo de nuevo.")
        return

    movs_reales = [m for m in movs if m.get("category") not in CATEGORIAS_TECNICAS]

    ingresos_reales = sum(_safe_float(m.get("amount"), 0.0) for m in movs_reales if m.get("type") == "ingreso")
    gastos_reales = sum(_safe_float(m.get("amount"), 0.0) for m in movs_reales if m.get("type") == "gasto")
    balance_real = ingresos_reales - gastos_reales

    col1, col2, col3 = st.columns(3)
    with col1:
        render_kpi_card("Ingresos Reales", format_eur(ingresos_reales), icon_name="trending_up", tone="neutral")
    with col2:
        render_kpi_card("Gastos Reales", format_eur(gastos_reales), icon_name="trending_down", tone="neutral")
    with col3:
        render_kpi_card(
            "Balance Real",
            format_eur(balance_real),
            icon_name="wallet",
            tone="positive" if balance_real >= 0 else "danger",
        )

    # Recordatorio de deudas pendientes en el hogar
    if _has_household():
        hh_id = st.session_state.household_id
        nombres = _get_household_members(hh_id) or {}
        try:
            res_deudas = (
                supabase.table("transactions")
                .select("user_id, type, amount, category")
                .eq("household_id", hh_id)
                .in_("category", list(CATEGORIAS_TECNICAS))
                .execute()
            )
            deudas_dict = calcular_deudas_netas(res_deudas.data or [], user_ids=[my_id])
            aviso = formatear_aviso_deuda_personal(deudas_dict.get(my_id, 0.0), my_id, nombres)
            if aviso is not None:
                badge_tone = "positive" if aviso[0] == "credit" else "danger"
                aviso_html = f'<div style="margin:0.5rem 0 0.25rem;">{render_badge(aviso[1], badge_tone)}</div>'
                st.markdown(aviso_html, unsafe_allow_html=True)
        except Exception:
            pass

    if movs_reales:
        st.divider()
        goal = _get_monthly_goal(my_id) if mes != 0 else 0.0
        col_chart, col_side = st.columns([3, 2], gap="medium") if (mes != 0 and goal > 0) else (st.container(), None)

        with col_chart:
            if mes != 0:
                st.write("**Gráficos de Consumo Real**")
                tipo_grafico = st.radio(
                    "Selecciona:",
                    ["Gastos", "Ingresos"],
                    horizontal=True,
                    key="pers_chart_type",
                    label_visibility="collapsed",
                )

                if tipo_grafico == "Gastos":
                    cat_gastos: dict[str, float] = {}
                    for m in movs_reales:
                        if m.get("type") == "gasto":
                            cat = _safe_str(m.get("category")).strip() or "Otros"
                            cat_gastos[cat] = cat_gastos.get(cat, 0.0) + _safe_float(m.get("amount"), 0.0)
                    plot_pie_chart(cat_gastos, "Categoría", "Consumo (€)")
                else:
                    desc_ingresos: dict[str, float] = {}
                    for m in movs_reales:
                        if m.get("type") == "ingreso":
                            desc = _safe_str(m.get("description")).strip() or "Sin descripción"
                            desc_ingresos[desc] = desc_ingresos.get(desc, 0.0) + _safe_float(m.get("amount"), 0.0)
                    plot_pie_chart(desc_ingresos, "Descripción", "Ingreso (€)")
            else:
                st.write("**Evolución de Balance Neto Anual**")
                data_anual = {m: 0.0 for m in range(1, 13)}
                for m in movs_reales:
                    parsed = _parse_date(m.get("created_at"))
                    if parsed is None:
                        continue
                    val = _safe_float(m.get("amount"), 0.0)
                    if m.get("type") == "ingreso":
                        data_anual[parsed.month] += val
                    elif m.get("type") == "gasto":
                        data_anual[parsed.month] -= val

                etiquetas_orden = [format_month_es(anio, m) for m in range(1, 13)]
                filas_anual = [
                    {"Mes": format_month_es(anio, m), "Neto (€)": round(data_anual[m], 2)}
                    for m in range(1, 13)
                ]
                plot_bar_chart_es(filas_anual, "Mes", "Neto (€)", "#5B7387", etiquetas_orden)

        # Objetivo mensual (protegido frente a NULL / 0)
        if col_side is not None and goal > 0:
            with col_side:
                with st.container(border=True):
                    st.write("**Objetivo de Neto Mensual**")
                    st.caption(f"{format_eur(balance_real)} / {format_eur(goal)}")
                    progreso = max(0.0, min(balance_real / goal, 1.0))
                    if balance_real >= goal:
                        st.success("Objetivo mensual superado.")
                    st.progress(progreso)
    elif mes != 0:
        goal = _get_monthly_goal(my_id)
        if goal > 0:
            st.divider()
            with st.container(border=True):
                st.write(f"**Progreso del Objetivo (Neto Mensual):** {format_eur(balance_real)} / {format_eur(goal)}")
                progreso = max(0.0, min(balance_real / goal, 1.0))
                if balance_real >= goal:
                    st.success("Objetivo mensual superado.")
                st.progress(progreso)

    with st.expander("Ver lista de movimientos"):
        if not movs_reales:
            render_empty_state("Sin movimientos", "No hay movimientos registrados en este período.", "wallet")
        else:
            tx_rows: list[str] = []
            for m in sorted(movs_reales, key=lambda x: _safe_str(x.get("created_at")), reverse=True):
                es_gasto = m.get("type") == "gasto"
                fecha_corta = format_date_es(m.get("created_at"))
                cantidad = format_eur(m.get("amount"))
                signo = "-" if es_gasto else "+"
                cls_amt = "fg-tx-amount-out" if es_gasto else "fg-tx-amount-in"
                desc = _safe_str(m.get("description")).strip() or "Sin descripción"
                cat = _safe_str(m.get("category")).strip() or "Otros"
                tx_rows.append(
                    "".join([
                        '<div class="fg-tx-row">',
                        '<div class="fg-tx-main">',
                        f'<div class="fg-tx-desc">{esc_html(desc)}</div>',
                        f'<div class="fg-tx-meta">{esc_html(fecha_corta)} · {esc_html(cat)}</div>',
                        '</div>',
                        f'<div class="fg-tx-amount {cls_amt}">{signo}{esc_html(cantidad)}</div>',
                        '</div>',
                    ])
                )
            st.markdown("".join(tx_rows), unsafe_allow_html=True)


def render_savings() -> None:
    my_id = st.session_state.user.id
    st.subheader("Mis Cuentas de Ahorro")

    ahorros = _get_savings(my_id)
    if ahorros is None:
        return

    total_ahorrado = sum(_safe_float(a.get("amount"), 0.0) for a in ahorros)

    col_left, col_right = st.columns([1, 1], gap="medium")

    with col_left:
        n_cta = len(ahorros)
        cta_sub = f"{n_cta} cuenta activa" if n_cta == 1 else f"{n_cta} cuentas activas"
        render_kpi_card("Total Ahorrado", format_eur(total_ahorrado), subtitle=cta_sub, icon_name="piggy_bank", tone="accent")

        if ahorros:
            st.markdown("<div style='height:0.5rem;'></div>", unsafe_allow_html=True)
            for a in ahorros:
                col_name, col_amt, col_del = st.columns([3, 2, 1])
                nombre = _safe_str(a.get("account_name")).strip() or "Cuenta"
                confirm_key = f"confirm_del_sav_{a['id']}"
                col_name.write(f"**{nombre}**")
                col_amt.write(format_eur(a.get("amount")))
                if col_del.button("", key=f"del_sav_{a['id']}", icon=":material/delete:", type="secondary", help=f"Borrar {nombre}"):
                    st.session_state[confirm_key] = True
                    st.rerun()

                if st.session_state.get(confirm_key, False):
                    st.warning(f"¿Seguro que quieres borrar la cuenta **{nombre}**?")
                    col_yes, col_no = st.columns(2)
                    with col_yes:
                        if st.button("Confirmar", key=f"confirm_del_sav_yes_{a['id']}", type="primary", use_container_width=True):
                            try:
                                supabase.table("savings").delete().eq("id", a["id"]).execute()
                                _invalidate_cache("savings")
                                st.session_state.pop(confirm_key, None)
                                queue_notification(f"Cuenta '{nombre}' eliminada.", level="success")
                                st.rerun()
                            except Exception:
                                st.error("No se pudo eliminar la cuenta de ahorro. Inténtalo de nuevo.")
                    with col_no:
                        if st.button("Cancelar", key=f"confirm_del_sav_no_{a['id']}", type="secondary", use_container_width=True):
                            st.session_state.pop(confirm_key, None)
                            st.rerun()

    with col_right:
        if ahorros:
            with st.container(border=True):
                st.write("**Distribución del Ahorro**")
                ahorros_dict = {
                    _safe_str(a.get("account_name")).strip() or "Cuenta": _safe_float(a.get("amount"), 0.0)
                    for a in ahorros
                }
                plot_pie_chart(ahorros_dict, "Cuenta", "Total (€)")
        else:
            render_empty_state("Sin cuentas de ahorro", "Añade tu primera cuenta debajo para seguir tu evolución.", "piggy_bank")

    st.divider()

    with st.expander("Añadir / Actualizar cuenta de ahorro", icon=":material/add:"):
        with st.form("savings_form", clear_on_submit=True):
            acc_name = st.text_input("Nombre (Ej. Banco, Efectivo)")
            acc_amount = st.number_input("Cantidad actual (€)", min_value=0.00, format="%0.2f")
            if st.form_submit_button("Guardar", type="primary", icon=":material/save:", use_container_width=True):
                nombre_limpio = _safe_str(acc_name).strip()
                if not nombre_limpio:
                    st.warning("Introduce un nombre válido para la cuenta de ahorro.")
                else:
                    existente = next(
                        (
                            x
                            for x in ahorros
                            if _safe_str(x.get("account_name")).strip().lower() == nombre_limpio.lower()
                        ),
                        None,
                    )
                    try:
                        if existente:
                            supabase.table("savings").update(
                                {"amount": round(_safe_float(acc_amount, 0.0), 2)}
                            ).eq("id", existente["id"]).execute()
                        else:
                            supabase.table("savings").insert({
                                "user_id": my_id,
                                "account_name": nombre_limpio,
                                "amount": round(_safe_float(acc_amount, 0.0), 2),
                            }).execute()
                        _invalidate_cache("savings")
                        queue_notification(
                            "Cuenta de ahorro actualizada." if existente else "Cuenta de ahorro añadida.",
                            level="success",
                        )
                        st.rerun()
                    except Exception:
                        st.error("No se pudo guardar la cuenta de ahorro. Inténtalo de nuevo.")

    st.divider()

    st.write("**Evolución del Ahorro Total**")
    hist_data = _get_savings_history(my_id)
    if hist_data:
        hist_ordenado = sorted(hist_data, key=lambda x: _safe_str(x.get("date")))
        etiquetas_orden: list[str] = []
        filas_hist: list[dict] = []
        for row in hist_ordenado:
            etiqueta = format_month_es(row.get("date"))
            if etiqueta not in etiquetas_orden:
                etiquetas_orden.append(etiqueta)
            filas_hist.append({
                "Mes": etiqueta,
                "Total (€)": round(_safe_float(row.get("total_amount"), 0.0), 2),
            })
        plot_bar_chart_es(filas_hist, "Mes", "Total (€)", "#4E7A65", etiquetas_orden)
    elif hist_data is not None:
        st.info("El historial gráfico aparecerá aquí automáticamente al finalizar este mes.")

    st.divider()

    with st.expander("Configurar Objetivo de Ahorro Mensual", icon=":material/flag:"):
        current_goal = _get_monthly_goal(my_id)
        with st.form("goal_form"):
            new_goal = st.number_input(
                "Objetivo de Neto Mensual (€)",
                min_value=0.0,
                value=float(current_goal),
                step=50.0,
            )
            if st.form_submit_button("Guardar Objetivo", type="primary", icon=":material/save:", use_container_width=True):
                try:
                    supabase.table("users").update(
                        {"monthly_savings_goal": round(_safe_float(new_goal, 0.0), 2)}
                    ).eq("id", my_id).execute()
                    _invalidate_cache("goal")
                    queue_notification("Objetivo de ahorro actualizado.", level="success")
                    st.rerun()
                except Exception:
                    st.error("No se pudo actualizar el objetivo de ahorro. Inténtalo de nuevo.")


def render_household_finances() -> None:
    my_id = st.session_state.user.id
    hh_id = st.session_state.household_id
    mes, anio = get_period_selectors("house")

    hh_data = _get_household(hh_id)
    miembros = _get_household_members(hh_id)
    if hh_data is None or miembros is None:
        return

    split_mode = _safe_str(hh_data.get("split_mode"), "50/50") or "50/50"
    split_pcts = _safe_dict(hh_data.get("split_percentages"))

    if len(miembros) < 2:
        st.warning("Necesitas que otra persona se una al hogar para dividir gastos.")
        try:
            res_deudas_solo = (
                supabase.table("transactions")
                .select("user_id, type, amount, category")
                .eq("household_id", hh_id)
                .in_("category", list(CATEGORIAS_TECNICAS))
                .execute()
            )
            deudas_solo = calcular_deudas_netas(res_deudas_solo.data or [], user_ids=[my_id])
            aviso = formatear_aviso_deuda_personal(deudas_solo.get(my_id, 0.0), my_id, miembros)
            if aviso is not None:
                if aviso[0] == "credit":
                    st.info(aviso[1])
                else:
                    st.warning(aviso[1])
        except Exception:
            pass
        return

    u_ids = list(miembros.keys())

    with st.expander("Configuración de Reparto de Gastos", icon=":material/settings:"):
        modos = [
            "50/50",
            "Manual",
            "Proporcional a ingresos del mes anterior",
            "Proporcional a balance del mes anterior",
        ]
        nuevo_modo = st.selectbox(
            "Modo de reparto",
            modos,
            index=modos.index(split_mode) if split_mode in modos else 0,
        )

        nuevos_pcts = dict(split_pcts)
        manual_valido = True
        if nuevo_modo == "Manual":
            st.write("Ajusta los porcentajes (deben sumar 100):")
            if len(u_ids) == 2:
                col1, col2 = st.columns(2)
                def_p1 = int(
                    round(
                        _safe_float(
                            split_pcts.get(str(u_ids[0]), split_pcts.get(u_ids[0])),
                            50.0,
                        )
                    )
                )
                def_p1 = max(0, min(100, def_p1))
                p1 = col1.number_input(
                    f"% de {miembros[u_ids[0]]}",
                    min_value=0,
                    max_value=100,
                    value=def_p1,
                )
                col2.number_input(
                    f"% de {miembros[u_ids[1]]}",
                    min_value=0,
                    max_value=100,
                    value=100 - p1,
                    disabled=True,
                )
                nuevos_pcts = {str(u_ids[0]): p1, str(u_ids[1]): 100 - p1}
            else:
                cols = st.columns(min(len(u_ids), 3))
                base_pct = 100 // len(u_ids)
                resto = 100 - base_pct * len(u_ids)
                valores: dict[str, int] = {}
                for idx, uid in enumerate(u_ids):
                    por_defecto = base_pct + (1 if idx < resto else 0)
                    guardado = _safe_float(
                        split_pcts.get(str(uid), split_pcts.get(uid)),
                        float(por_defecto),
                    )
                    val_int = max(0, min(100, int(round(guardado))))
                    valores[str(uid)] = cols[idx % len(cols)].number_input(
                        f"% de {miembros[uid]}",
                        min_value=0,
                        max_value=100,
                        value=val_int,
                        key=f"hh_pct_{uid}",
                    )
                suma_pcts = sum(valores.values())
                if suma_pcts != 100:
                    st.warning(f"Los porcentajes suman {suma_pcts} %. Ajusta los valores para que sumen 100 %.")
                    manual_valido = False
                nuevos_pcts = valores

        if st.button("Guardar Configuración", type="primary", icon=":material/save:", use_container_width=True):
            if nuevo_modo == "Manual" and not manual_valido:
                st.error("No se puede guardar: los porcentajes deben sumar exactamente 100 %.")
            else:
                try:
                    supabase.table("households").update(
                        {"split_mode": nuevo_modo, "split_percentages": nuevos_pcts}
                    ).eq("id", hh_id).execute()
                    _invalidate_cache("household")
                    queue_notification("Configuración de reparto actualizada.", level="success")
                    st.rerun()
                except Exception:
                    st.error("No se pudo guardar la configuración del hogar. Inténtalo de nuevo.")

    # Cálculo de deudas (historial completo del hogar)
    try:
        res_deudas = (
            supabase.table("transactions")
            .select("user_id, type, amount, category")
            .eq("household_id", hh_id)
            .in_("category", list(CATEGORIAS_TECNICAS))
            .execute()
        )
        deudas_netas = calcular_deudas_netas(res_deudas.data or [], user_ids=u_ids)
    except Exception:
        st.error("No se pudo calcular el balance de deudas. Inténtalo de nuevo.")
        return

    st.subheader("Balance de Deudas")
    debt_cols = st.columns(min(len(u_ids), 3))
    for idx, u in enumerate(u_ids):
        neto = deudas_netas.get(u, 0.0)
        with debt_cols[idx % len(debt_cols)]:
            if neto > 0.01:
                render_kpi_card(miembros[u], f"+{format_eur(neto)}", subtitle="Le deben en el hogar", icon_name="trending_up", tone="positive")
            elif neto < -0.01:
                render_kpi_card(miembros[u], f"-{format_eur(abs(neto))}", subtitle="Debe en el hogar", icon_name="trending_down", tone="danger")
            else:
                render_kpi_card(miembros[u], format_eur(0), subtitle="En paz", icon_name="check_circle", tone="neutral")

    # Formulario de liquidación
    deudores = [u for u in u_ids if deudas_netas.get(u, 0.0) < -0.01]
    acreedores = [u for u in u_ids if deudas_netas.get(u, 0.0) > 0.01]

    if deudores and acreedores:
        with st.expander("Saldar Deuda", icon=":material/payments:"):
            with st.form("settle_debt_form"):
                col1, col2 = st.columns(2)
                from_u = col1.selectbox(
                    "Quién paga",
                    deudores,
                    format_func=lambda x: miembros.get(x, "Miembro"),
                )
                to_u = col2.selectbox(
                    "A quién",
                    acreedores,
                    format_func=lambda x: miembros.get(x, "Miembro"),
                )

                max_debt = round(min(abs(deudas_netas[from_u]), deudas_netas[to_u]), 2)
                if max_debt >= 0.01:
                    settle_amount = st.number_input(
                        "Cantidad a saldar (€)",
                        min_value=0.01,
                        max_value=float(max_debt),
                        value=float(max_debt),
                        step=10.0,
                        format="%0.2f",
                    )

                    if st.form_submit_button("Saldar Deuda", type="primary", icon=":material/check:", use_container_width=True):
                        timestamp = datetime.now().isoformat()
                        asientos_liq = [
                            {
                                "user_id": from_u,
                                "type": "gasto",
                                "amount": round(_safe_float(settle_amount, 0.0), 2),
                                "category": "Liquidación",
                                "description": f"Liquidación a {miembros.get(to_u, 'Miembro')}",
                                "is_common": True,
                                "household_id": hh_id,
                                "created_at": timestamp,
                            },
                            {
                                "user_id": to_u,
                                "type": "ingreso",
                                "amount": round(_safe_float(settle_amount, 0.0), 2),
                                "category": "Liquidación",
                                "description": f"Liquidación de {miembros.get(from_u, 'Miembro')}",
                                "is_common": True,
                                "household_id": hh_id,
                                "created_at": timestamp,
                            },
                        ]
                        try:
                            supabase.table("transactions").insert(asientos_liq).execute()
                            actualizar_ahorros(from_u, -settle_amount, defer_notifications=True)
                            actualizar_ahorros(to_u, settle_amount, defer_notifications=True)
                            _invalidate_cache("savings")
                            queue_notification("Deuda saldada correctamente.", level="success")
                            st.rerun()
                        except Exception:
                            st.error("No se pudo registrar la liquidación. Inténtalo de nuevo.")
                else:
                    st.info("No hay saldo pendiente suficiente para liquidar.")

    st.divider()

    # Consumo compartido del período
    fecha_inicio, fecha_fin, titulo = get_date_range(mes, anio)
    try:
        res_trans = (
            supabase.table("transactions")
            .select("*")
            .eq("household_id", hh_id)
            .eq("is_common", True)
            .gte("created_at", fecha_inicio)
            .lte("created_at", fecha_fin)
            .execute()
        )
        tickets = reconstruir_tickets_comunes(res_trans.data or [])
    except Exception:
        st.error("No se pudieron cargar los gastos comunes del período. Inténtalo de nuevo.")
        return

    total_comun = sum(_safe_float(t.get("total"), 0.0) for t in tickets)

    st.subheader(f"Consumo Común: {titulo}")
    render_kpi_card("Gasto Total Compartido Generado", format_eur(total_comun), icon_name="users", tone="accent")

    if tickets:
        if mes != 0:
            cat_comunes: dict[str, float] = {}
            for t in tickets:
                cat = _safe_str(t.get("cat")).strip() or "Otros"
                cat_comunes[cat] = cat_comunes.get(cat, 0.0) + _safe_float(t.get("total"), 0.0)
            plot_pie_chart(cat_comunes, "Categoría", "Total (€)")
        else:
            data_comunes_anual = {m: 0.0 for m in range(1, 13)}
            for t in tickets:
                parsed = _parse_date(t.get("created_at"))
                if parsed is not None:
                    data_comunes_anual[parsed.month] += _safe_float(t.get("total"), 0.0)
            etiquetas_orden = [format_month_es(anio, m) for m in range(1, 13)]
            filas_comunes = [
                {"Mes": format_month_es(anio, m), "Gasto (€)": round(data_comunes_anual[m], 2)}
                for m in range(1, 13)
            ]
            plot_bar_chart_es(filas_comunes, "Mes", "Gasto (€)", "#C66B4E", etiquetas_orden)

        with st.expander("Ver lista de gastos comunes"):
            rows_html: list[str] = []
            for data in tickets:
                pagador_nombre = miembros.get(data["pagador"], "Antiguo miembro")
                fecha_corta = format_date_es(data["created_at"])
                cantidad = format_eur(data["total"])
                desc_txt = _safe_str(data.get("desc")).strip() or "Sin descripción"
                rows_html.append(
                    "".join([
                        '<div class="fg-tx-row">',
                        '<div class="fg-tx-main">',
                        f'<div class="fg-tx-desc">{esc_html(desc_txt)}</div>',
                        f'<div class="fg-tx-meta">{esc_html(fecha_corta)} · Pagó {esc_html(pagador_nombre)}</div>',
                        '</div>',
                        f'<div class="fg-tx-amount">{esc_html(cantidad)}</div>',
                        '</div>',
                    ])
                )
            st.markdown("".join(rows_html), unsafe_allow_html=True)
