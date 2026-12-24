import calendar
import csv
from datetime import date, datetime, timedelta
import io
import math
import time
import uuid

import altair as alt
import pandas as pd
import streamlit as st

from utils.db import supabase
from utils.finance_ai import analyze_text_with_gemini
from utils.notifications import queue_notification
from utils.ui import (
    esc_html,
    render_badge,
    render_empty_state,
    render_kpi_card,
    render_page_header,
    svg_icon,
)

try:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    HAS_OPENPYXL = True
except ImportError:
    openpyxl = None
    HAS_OPENPYXL = False


CATEGORIAS_TECNICAS = ("Cuentas por cobrar", "Cuentas por pagar", "Liquidación")
CATEGORIAS_GASTO = ["Comida", "Casa", "Ocio", "Transporte", "Salud", "Otros"]
CATEGORIAS_INGRESO = ["Sueldo", "Extra", "Regalo", "Reembolso", "Inversiones", "Otros"]
VISTAS_FINANZAS = [
    ":material/analytics: Resumen",
    ":material/autorenew: Recurrentes",
    ":material/savings: Ahorros",
    ":material/home: Hogar",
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
PREFIJO_DEUDA_CASA = "Deuda con la casa por "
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
COLOR_SALVIA = "#4E7A65"
COLOR_AMBAR = "#C98A3A"
COLOR_ROJO = "#B84A42"
CACHE_TTL_SHARED_SECONDS = 120
_NO_ACCOUNT_VALUE = "__none__"

_PRESET_ATAJOS = [
    {"label": "Supermercado", "type": "gasto", "category": "Comida", "description": "Supermercado", "is_common": True},
    {"label": "Casa", "type": "gasto", "category": "Casa", "description": "Casa", "is_common": True},
    {"label": "Transporte", "type": "gasto", "category": "Transporte", "description": "Transporte", "is_common": False},
    {"label": "Ocio", "type": "gasto", "category": "Ocio", "description": "Ocio", "is_common": False},
    {"label": "Sueldo", "type": "ingreso", "category": "Sueldo", "description": "Nómina", "is_common": False},
]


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


def _safe_int(value, default: int = 1) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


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


def _current_month_str(ref_date: date | None = None) -> str:
    d = ref_date or date.today()
    return f"{d.year}-{d.month:02d}"


def format_eur(amount) -> str:
    """Formatea un importe en euros al estilo español (1.250,50 €)."""
    val = _safe_float(amount, 0.0)
    if abs(val) < 0.005:
        val = 0.0
    formateado = f"{val:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"{formateado} €"


def format_pct_es(value, decimals: int = 1) -> str:
    """Formatea un porcentaje con coma decimal española."""
    val = _safe_float(value, 0.0)
    return f"{val:.{decimals}f}".replace(".", ",") + " %"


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
# Lógica pura de dominio (Fase 2 + Fase 5, testeable sin Supabase)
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
                    "description": f"{PREFIJO_DEUDA_CASA}{desc_clean}",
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

    for t in rows:
        if t.get("type") != "gasto":
            continue
        cat = _safe_str(t.get("category"))
        desc = _safe_str(t.get("description"))
        if SUFIJO_ADELANTADO in desc and cat and cat not in CATEGORIAS_TECNICAS:
            created_at = _safe_str(t.get("created_at"))
            desc_base = desc.replace(SUFIJO_ADELANTADO, "").strip()
            cat_por_adelantado.setdefault((created_at, desc_base), cat)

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
                "household_id": t.get("household_id"),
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

    resultado: list[dict] = []
    for ticket in tickets:
        cat_final = ticket["cat"] or cat_por_adelantado.get(
            (ticket["created_at"], ticket["desc"]),
            "Otros",
        )
        resultado.append({
            "created_at": ticket["created_at"],
            "pagador": ticket["pagador"],
            "household_id": ticket.get("household_id"),
            "total": round(ticket["total"], 2),
            "desc": ticket["desc"] or "Sin descripción",
            "raw_desc": ticket["desc"],
            "cat": cat_final,
        })

    resultado.sort(key=lambda x: x["created_at"], reverse=True)
    return resultado


def obtener_mes_anterior(mes: int, anio: int) -> tuple[int, int]:
    """Devuelve (mes_anterior, anio_anterior) para un mes 1..12."""
    m = int(mes)
    y = int(anio)
    if m <= 1:
        return 12, y - 1
    return m - 1, y


def calcular_tasa_ahorro(ingresos, balance) -> float | None:
    """Calcula la tasa de ahorro en %; devuelve None si ingresos <= 0 (evita división por 0)."""
    ing = _safe_float(ingresos, 0.0)
    if ing <= 0:
        return None
    bal = _safe_float(balance, 0.0)
    return round((bal / ing) * 100.0, 1)


def calcular_delta_mensual(actual, anterior, modo: str = "eur") -> dict:
    """Calcula el texto y dirección de comparativa frente al mes anterior sin dividir por cero."""
    if modo == "pct_points":
        if actual is None or anterior is None:
            return {
                "diff": None,
                "pct": None,
                "text": "Sin referencia mes ant.",
                "direction": "flat",
            }
        diff = round(_safe_float(actual) - _safe_float(anterior), 1)
        signo = "+" if diff > 0 else ""
        direction = "up" if diff > 0 else ("down" if diff < 0 else "flat")
        return {
            "diff": diff,
            "pct": None,
            "text": f"{signo}{str(diff).replace('.', ',')} pts vs mes ant.",
            "direction": direction,
        }

    act = _safe_float(actual, 0.0)
    ant = _safe_float(anterior, 0.0)
    diff = round(act - ant, 2)
    signo = "+" if diff > 0 else ""
    direction = "up" if diff > 0 else ("down" if diff < 0 else "flat")

    if abs(ant) < 0.005:
        if abs(diff) < 0.005:
            return {"diff": 0.0, "pct": 0.0, "text": "Sin cambios vs mes ant.", "direction": "flat"}
        return {
            "diff": diff,
            "pct": None,
            "text": f"{signo}{format_eur(diff)} vs mes ant.",
            "direction": direction,
        }

    pct = round((diff / abs(ant)) * 100.0, 1)
    pct_txt = f"{signo}{format_pct_es(pct)}"
    return {
        "diff": diff,
        "pct": pct,
        "text": f"{signo}{format_eur(diff)} ({pct_txt}) vs mes ant.",
        "direction": direction,
    }


def calcular_estado_presupuesto(gastado, limite) -> dict:
    """Evalúa un presupuesto mensual y asigna color cálido según umbral (<80%, 80-100%, >100%)."""
    spent = max(0.0, round(_safe_float(gastado, 0.0), 2))
    limit_val = max(0.0, round(_safe_float(limite, 0.0), 2))
    if limit_val <= 0:
        return {
            "gastado": spent,
            "limite": 0.0,
            "pct": 0.0,
            "bar_pct": 0.0,
            "restante": 0.0,
            "exceso": spent,
            "tone": "neutral",
            "color": COLOR_SALVIA,
        }

    raw_pct = (spent / limit_val) * 100.0
    pct = round(raw_pct, 1)
    restante = round(max(0.0, limit_val - spent), 2)
    exceso = round(max(0.0, spent - limit_val), 2)

    if raw_pct > 100.0:
        tone, color = "danger", COLOR_ROJO
    elif raw_pct >= 80.0:
        tone, color = "warning", COLOR_AMBAR
    else:
        tone, color = "positive", COLOR_SALVIA

    return {
        "gastado": spent,
        "limite": limit_val,
        "pct": pct,
        "bar_pct": min(100.0, max(0.0, pct)),
        "restante": restante,
        "exceso": exceso,
        "tone": tone,
        "color": color,
    }


def calcular_ajuste_saldo_edicion(old_type: str, old_amount, new_type: str, new_amount) -> float:
    """Calcula el delta exacto a aplicar a una cuenta de ahorro al editar un movimiento."""
    old_amt = abs(_safe_float(old_amount, 0.0))
    new_amt = abs(_safe_float(new_amount, 0.0))
    old_signed = old_amt if old_type == "ingreso" else -old_amt
    new_signed = new_amt if new_type == "ingreso" else -new_amt
    return round(new_signed - old_signed, 2)


def esta_recurrente_aplicado(template: dict, mes_str: str) -> bool:
    """Indica si una plantilla recurrente ya fue aplicada en el mes indicado (YYYY-MM)."""
    return _safe_str(template.get("last_applied_month")).strip() == _safe_str(mes_str).strip()


def filtrar_recurrentes_pendientes(templates: list[dict], mes_str: str) -> list[dict]:
    """Devuelve solo plantillas activas aún no aplicadas en mes_str (evita duplicados)."""
    pendientes: list[dict] = []
    for tpl in (templates or []):
        if not bool(tpl.get("is_active", True)):
            continue
        if esta_recurrente_aplicado(tpl, mes_str):
            continue
        pendientes.append(tpl)
    return pendientes


def construir_fecha_recurrente(day_of_month: int, anio: int, mes: int) -> date:
    """Ajusta el día habitual (1..31) al último día válido del mes (p. ej. 28/29 en febrero)."""
    _, ultimo_dia = calendar.monthrange(int(anio), int(mes))
    dia = max(1, min(_safe_int(day_of_month, 1), ultimo_dia))
    return date(int(anio), int(mes), dia)


def filtrar_movimientos(
    movs: list[dict],
    query: str = "",
    tipo: str = "Todos",
    categoria: str = "Todas",
    ambito: str = "Todos",
) -> list[dict]:
    """Filtra movimientos por texto, tipo, categoría y ámbito (Personal/Común)."""
    q = _safe_str(query).strip().lower()
    resultado: list[dict] = []

    for m in (movs or []):
        tx_type = _safe_str(m.get("type")).lower()
        cat = _safe_str(m.get("category")).strip() or "Otros"
        desc = _safe_str(m.get("description")).strip()
        is_common = bool(m.get("is_common"))

        if tipo == "Gastos" and tx_type != "gasto":
            continue
        if tipo == "Ingresos" and tx_type != "ingreso":
            continue
        if categoria not in ("", "Todas", "Todos") and cat != categoria:
            continue
        if ambito == "Personal" and is_common:
            continue
        if ambito == "Común" and not is_common:
            continue
        if q and q not in desc.lower() and q not in cat.lower():
            continue

        resultado.append(m)

    resultado.sort(key=lambda x: _safe_str(x.get("created_at")), reverse=True)
    return resultado


def construir_csv_movimientos(movs: list[dict]) -> bytes:
    """Exporta movimientos a CSV UTF-8 con BOM y separador ';' compatible con Excel en español."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(["Fecha", "Tipo", "Categoría", "Concepto", "Ámbito", "Importe (€)"])

    for m in (movs or []):
        es_gasto = m.get("type") == "gasto"
        amt = round(_safe_float(m.get("amount"), 0.0), 2)
        amt_signed = -amt if es_gasto else amt
        amt_str = f"{amt_signed:.2f}".replace(".", ",")
        writer.writerow([
            format_date_es(m.get("created_at")),
            "Gasto" if es_gasto else "Ingreso",
            _safe_str(m.get("category")).strip() or "Otros",
            _safe_str(m.get("description")).strip() or "Sin descripción",
            "Común" if m.get("is_common") else "Personal",
            amt_str,
        ])

    return buf.getvalue().encode("utf-8-sig")


def construir_excel_movimientos(movs: list[dict]) -> bytes | None:
    """Exporta movimientos a un libro Excel (.xlsx) si openpyxl está disponible."""
    if not HAS_OPENPYXL or openpyxl is None:
        return None

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Movimientos"

    headers = ["Fecha", "Tipo", "Categoría", "Concepto", "Ámbito", "Importe (€)"]
    ws.append(headers)

    header_fill = PatternFill(start_color="F2EEE7", end_color="F2EEE7", fill_type="solid")
    header_font = Font(bold=True, color="26231F")
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="left" if col_idx < 6 else "right")

    for row_idx, m in enumerate(movs or [], start=2):
        es_gasto = m.get("type") == "gasto"
        amt = round(_safe_float(m.get("amount"), 0.0), 2)
        amt_signed = -amt if es_gasto else amt
        ws.append([
            format_date_es(m.get("created_at")),
            "Gasto" if es_gasto else "Ingreso",
            _safe_str(m.get("category")).strip() or "Otros",
            _safe_str(m.get("description")).strip() or "Sin descripción",
            "Común" if m.get("is_common") else "Personal",
            amt_signed,
        ])
        amt_cell = ws.cell(row=row_idx, column=6)
        amt_cell.number_format = '#,##0.00 "€"'

    widths = [13, 10, 16, 36, 12, 16]
    for col_idx, width in enumerate(widths, start=1):
        col_letter = openpyxl.utils.get_column_letter(col_idx)
        ws.column_dimensions[col_letter].width = width

    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def obtener_atajos_rapidos(
    movs_recientes: list[dict],
    has_household: bool,
    max_items: int = 5,
) -> list[dict]:
    """Genera los 4-5 atajos de 1 clic más frecuentes del usuario o presets por defecto."""
    conteo: dict[tuple, dict] = {}
    for m in (movs_recientes or []):
        cat = _safe_str(m.get("category")).strip()
        if not cat or cat in CATEGORIAS_TECNICAS:
            continue
        tx_type = "ingreso" if m.get("type") == "ingreso" else "gasto"
        desc = _safe_str(m.get("description")).strip()
        if SUFIJO_ADELANTADO in desc or desc.startswith(PREFIJO_PRESTAMO) or desc.startswith(PREFIJO_DEUDA_CASA):
            continue
        label = desc or cat
        is_common = bool(m.get("is_common")) and tx_type == "gasto" and has_household
        clave = (tx_type, cat.lower(), label.lower())
        if clave not in conteo:
            conteo[clave] = {
                "count": 0,
                "label": label if len(label) <= 20 else f"{label[:18]}...",
                "type": tx_type,
                "category": cat,
                "description": desc or cat,
                "is_common": is_common,
            }
        conteo[clave]["count"] += 1

    frecuentes = sorted(conteo.values(), key=lambda x: (-x["count"], x["label"].lower()))
    atajos: list[dict] = []
    vistos: set[tuple[str, str, str]] = set()

    for item in frecuentes:
        if len(atajos) >= max_items:
            break
        k = (item["type"], item["category"].lower(), item["description"].lower())
        if k in vistos:
            continue
        vistos.add(k)
        atajos.append({
            "label": item["label"],
            "type": item["type"],
            "category": item["category"],
            "description": item["description"],
            "is_common": item["is_common"],
        })

    for preset in _PRESET_ATAJOS:
        if len(atajos) >= max_items:
            break
        k = (preset["type"], preset["category"].lower(), preset["description"].lower())
        if k in vistos:
            continue
        vistos.add(k)
        atajos.append({
            "label": preset["label"],
            "type": preset["type"],
            "category": preset["category"],
            "description": preset["description"],
            "is_common": bool(preset["is_common"]) and preset["type"] == "gasto" and has_household,
        })

    return atajos


def identificar_filas_ticket_comun(rows: list[dict], ticket: dict) -> list:
    """Devuelve los IDs exactos de todas las filas asociadas a un ticket común completo."""
    target_created = _safe_str(ticket.get("created_at"))
    target_pagador = ticket.get("pagador")
    target_hh = ticket.get("household_id")
    raw_desc = ticket.get("raw_desc")
    if raw_desc is None:
        raw_desc = _safe_str(ticket.get("desc")).strip()
        if raw_desc == "Sin descripción":
            raw_desc = ""
    desc_base = _safe_str(raw_desc).strip()

    esperado_prestamo = f"{PREFIJO_PRESTAMO}{desc_base}"
    esperado_adelantado = f"{desc_base}{SUFIJO_ADELANTADO}"
    esperado_deuda = f"{PREFIJO_DEUDA_CASA}{desc_base}"

    ids_encontrados: list = []
    for r in (rows or []):
        row_id = r.get("id")
        if row_id is None:
            continue
        cat = _safe_str(r.get("category"))
        if cat == "Liquidación":
            continue
        if _safe_str(r.get("created_at")) != target_created:
            continue
        if target_hh is not None and r.get("household_id") != target_hh:
            continue

        uid = r.get("user_id")
        desc = _safe_str(r.get("description"))

        es_pata_pagador_real = (
            uid == target_pagador
            and r.get("type") == "gasto"
            and cat != "Cuentas por cobrar"
            and desc.strip() == desc_base
        )
        es_pata_prestamo = (
            uid == target_pagador
            and r.get("type") == "gasto"
            and cat == "Cuentas por cobrar"
            and desc == esperado_prestamo
        )
        es_pata_companero_real = (
            uid != target_pagador
            and r.get("type") == "gasto"
            and cat != "Cuentas por pagar"
            and desc == esperado_adelantado
        )
        es_pata_deuda = (
            uid != target_pagador
            and r.get("type") == "ingreso"
            and cat == "Cuentas por pagar"
            and desc == esperado_deuda
        )

        if es_pata_pagador_real or es_pata_prestamo or es_pata_companero_real or es_pata_deuda:
            ids_encontrados.append(row_id)

    return ids_encontrados


def reconstruir_historial_liquidaciones(rows: list[dict], miembros: dict[str, str]) -> list[dict]:
    """Agrupa las patas 'Liquidación' por fecha exacta para mostrar quién pagó a quién."""
    miembros_safe = _safe_dict(miembros)
    grupos: dict[tuple[str, float], dict] = {}

    for r in (rows or []):
        if _safe_str(r.get("category")) != "Liquidación":
            continue
        created_at = _safe_str(r.get("created_at"))
        amt = round(_safe_float(r.get("amount"), 0.0), 2)
        if amt <= 0:
            continue

        clave = (created_at, amt)
        grupo = grupos.setdefault(
            clave,
            {
                "created_at": created_at,
                "fecha": format_date_es(created_at),
                "from_name": "",
                "to_name": "",
                "amount": amt,
            },
        )
        uid = r.get("user_id")
        desc = _safe_str(r.get("description")).strip()
        if r.get("type") == "gasto":
            grupo["from_name"] = miembros_safe.get(uid) or grupo["from_name"] or "Miembro"
            if not grupo["to_name"] and desc.startswith("Liquidación a "):
                grupo["to_name"] = desc[len("Liquidación a "):].strip()
        elif r.get("type") == "ingreso":
            grupo["to_name"] = miembros_safe.get(uid) or grupo["to_name"] or "Miembro"
            if not grupo["from_name"] and desc.startswith("Liquidación de "):
                grupo["from_name"] = desc[len("Liquidación de "):].strip()

    historial: list[dict] = []
    for item in grupos.values():
        historial.append({
            "created_at": item["created_at"],
            "fecha": item["fecha"],
            "from_name": item["from_name"] or "Miembro",
            "to_name": item["to_name"] or "Miembro",
            "amount": item["amount"],
        })

    historial.sort(key=lambda x: x["created_at"], reverse=True)
    return historial


# ---------------------------------------------------------------------------
# Caché aislada por sesión y acceso seguro a Supabase (carga bajo demanda)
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


def _get_category_budgets(user_id) -> list[dict] | None:
    key = ("budgets", user_id)
    hit, val = _cache_get(key, ttl=CACHE_TTL_SHARED_SECONDS)
    if hit:
        return val
    try:
        res = supabase.table("category_budgets").select("*").eq("user_id", user_id).execute()
        data = res.data or []
        _cache_set(key, data)
        return data
    except Exception:
        st.error("No se pudieron cargar tus presupuestos por categoría.")
        return None


def _get_recurring_transactions(user_id) -> list[dict] | None:
    key = ("recurring", user_id)
    hit, val = _cache_get(key)
    if hit:
        return val
    try:
        res = (
            supabase.table("recurring_transactions")
            .select("*")
            .eq("user_id", user_id)
            .order("day_of_month")
            .execute()
        )
        data = res.data or []
        _cache_set(key, data)
        return data
    except Exception:
        st.error("No se pudieron cargar los movimientos recurrentes.")
        return None


def _get_recent_shortcuts(user_id) -> list[dict]:
    key = ("shortcuts", user_id)
    hit, val = _cache_get(key, ttl=CACHE_TTL_SHARED_SECONDS)
    if hit:
        return val
    try:
        res = (
            supabase.table("transactions")
            .select("type, category, description, is_common, created_at")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(120)
            .execute()
        )
        data = res.data or []
        _cache_set(key, data)
        return data
    except Exception:
        return []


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
        pass


# ---------------------------------------------------------------------------
# Helpers de UI reutilizables (chips, selectores, gráficos)
# ---------------------------------------------------------------------------

def _select_category_chips(label: str, categories: list[str], key: str, default: str | None = None) -> str:
    """Selector de categorías en chips clicables (st.pills) con fallback limpio."""
    safe_default = default if default in categories else categories[0]
    if key in st.session_state and st.session_state[key] not in categories:
        st.session_state[key] = safe_default

    if hasattr(st, "pills"):
        selected = st.pills(
            label,
            categories,
            selection_mode="single",
            default=safe_default,
            key=key,
        )
        return selected if selected in categories else safe_default

    if hasattr(st, "segmented_control"):
        selected = st.segmented_control(
            label,
            categories,
            default=safe_default,
            key=key,
        )
        return selected if selected in categories else safe_default

    idx = categories.index(safe_default)
    return st.radio(label, categories, index=idx, horizontal=True, key=key)


def _find_account_id_by_name(ahorros: list[dict], account_name: str) -> str | None:
    target = _safe_str(account_name).strip().lower()
    if not target:
        return None
    for a in ahorros:
        if _safe_str(a.get("account_name")).strip().lower() == target:
            return a.get("id")
    return None


def _account_selector_options(ahorros: list[dict]) -> tuple[list[str], dict[str, str]]:
    labels: dict[str, str] = {_NO_ACCOUNT_VALUE: "Sin ajustar saldo"}
    ids: list[str] = [_NO_ACCOUNT_VALUE]
    for a in ahorros:
        aid = a["id"]
        nombre = _safe_str(a.get("account_name")).strip() or "Cuenta"
        labels[aid] = f"{nombre} ({format_eur(a.get('amount'))})"
        ids.append(aid)
    return ids, labels


def _default_account_choice(ahorros: list[dict], include_none_first: bool = False) -> str:
    if not ahorros:
        return _NO_ACCOUNT_VALUE
    if include_none_first:
        return _NO_ACCOUNT_VALUE
    last_id = st.session_state.get("_finance_last_account_id")
    valid_ids = {a["id"] for a in ahorros}
    if last_id in valid_ids:
        return last_id
    return ahorros[0]["id"]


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
    if abs(delta) < 0.005:
        return
    try:
        if account_id and account_id != _NO_ACCOUNT_VALUE:
            res = supabase.table("savings").select("amount, account_name").eq("id", account_id).execute()
            if res.data:
                new_amount = round(_safe_float(res.data[0].get("amount"), 0.0) + delta, 2)
                supabase.table("savings").update({"amount": new_amount}).eq("id", account_id).execute()
                if user_id == st.session_state.user.id:
                    _invalidate_cache("savings")
                    st.session_state["_finance_last_account_id"] = account_id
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
                        "Tienes varias cuentas de ahorro. Ajusta manualmente el saldo si corresponde.",
                        level="warning",
                        prominent=True,
                    )
                else:
                    st.warning("Tienes varias cuentas. Ajusta el saldo manualmente si corresponde.")
    except Exception:
        if defer_notifications:
            queue_notification(
                "El movimiento se guardó, pero no se pudo actualizar el saldo de ahorros automáticamente.",
                level="warning",
                prominent=True,
            )
        else:
            st.warning("El movimiento se guardó, pero no se pudo actualizar el saldo de ahorros automáticamente.")


# ---------------------------------------------------------------------------
# Lógica unificada de registro de movimientos (reutilizada en diálogo y fijos)
# ---------------------------------------------------------------------------

def _registrar_movimiento(
    my_id,
    tipo: str,
    amount: float,
    category: str,
    description: str,
    fecha_mov: date,
    is_common: bool,
    account_id=None,
    adjust_savings: bool = True,
    defer_notifications: bool = True,
) -> tuple[bool, str]:
    """Inserta un movimiento individual o común reutilizando las reglas contables de Fase 2."""
    amt = round(_safe_float(amount, 0.0), 2)
    if amt <= 0:
        return False, "El importe debe ser mayor que cero."

    tx_type = "ingreso" if tipo == "ingreso" else "gasto"
    desc_clean = _safe_str(description).strip() or category
    created_at = datetime.combine(fecha_mov, datetime.now().time()).isoformat()
    real_account = account_id if (account_id and account_id != _NO_ACCOUNT_VALUE) else None

    if is_common and tx_type == "gasto" and _has_household():
        hh_id = st.session_state.household_id
        hh_data = _get_household(hh_id)
        miembros_dict = _get_household_members(hh_id)
        if hh_data is None or miembros_dict is None:
            return False, "No se pudo leer la configuración del hogar."

        miembros = list(miembros_dict.keys())
        if len(miembros) < 2:
            return False, "Necesitas que otra persona esté en el hogar para registrar un gasto común."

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
                return False, "No se pudieron consultar los datos del mes anterior para el reparto."

        data_list = construir_asientos_gasto_comun(
            amount=amt,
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
            if adjust_savings and real_account:
                actualizar_ahorros(my_id, -amt, real_account, defer_notifications=defer_notifications)
            _invalidate_cache("savings", "shortcuts")
            return True, "Gasto común dividido y registrado."
        except Exception:
            return False, "No se pudo guardar el gasto común. Revisa tu conexión e inténtalo de nuevo."

    data = {
        "user_id": my_id,
        "type": tx_type,
        "amount": amt,
        "category": category,
        "description": desc_clean,
        "is_common": False,
        "household_id": None,
        "created_at": created_at,
    }
    try:
        supabase.table("transactions").insert(data).execute()
        if adjust_savings and real_account:
            diff = amt if tx_type == "ingreso" else -amt
            actualizar_ahorros(my_id, diff, real_account, defer_notifications=defer_notifications)
        _invalidate_cache("savings", "shortcuts")
        return True, "Movimiento registrado."
    except Exception:
        return False, "No se pudo guardar el movimiento. Revisa tu conexión e inténtalo de nuevo."


# ---------------------------------------------------------------------------
# Entrada principal y diálogo modal "+ Nuevo movimiento"
# ---------------------------------------------------------------------------

def _apply_shortcut_to_dialog(shortcut: dict) -> None:
    tx_type = shortcut.get("type", "gasto")
    st.session_state["_dlg_tx_tipo"] = tx_type
    st.session_state["_dlg_tx_desc"] = _safe_str(shortcut.get("description"))
    st.session_state["_dlg_tx_common"] = bool(shortcut.get("is_common")) and tx_type == "gasto"
    if tx_type == "ingreso":
        st.session_state["_dlg_tx_cat_ingreso"] = (
            shortcut["category"] if shortcut.get("category") in CATEGORIAS_INGRESO else CATEGORIAS_INGRESO[0]
        )
    else:
        st.session_state["_dlg_tx_cat_gasto"] = (
            shortcut["category"] if shortcut.get("category") in CATEGORIAS_GASTO else CATEGORIAS_GASTO[0]
        )


def _remove_ai_preview_row(row_uid: str) -> None:
    items = st.session_state.get("_dlg_ai_preview") or []
    st.session_state["_dlg_ai_preview"] = [x for x in items if x.get("_uid") != row_uid]


@st.dialog("Nuevo movimiento", width="large")
def _dialog_nuevo_movimiento() -> None:
    my_id = st.session_state.user.id
    has_hh = _has_household()
    ahorros = _get_savings(my_id) or []

    modos = ["Rápido (manual)", "Texto rápido con IA"]
    if hasattr(st, "segmented_control"):
        modo = st.segmented_control(
            "Modo de entrada",
            modos,
            default=modos[0],
            label_visibility="collapsed",
            key="_dlg_tx_mode",
        )
    else:
        modo = st.radio(
            "Modo de entrada",
            modos,
            horizontal=True,
            label_visibility="collapsed",
            key="_dlg_tx_mode",
        )
    if not modo:
        modo = modos[0]

    st.markdown("<div style='height:0.3rem;'></div>", unsafe_allow_html=True)

    if modo == modos[0]:
        # Atajos rápidos de 1 clic basados en frecuencia o presets
        recientes = _get_recent_shortcuts(my_id)
        atajos = obtener_atajos_rapidos(recientes, has_household=has_hh, max_items=5)
        if atajos:
            st.caption("Atajos rápidos (pre-rellenan el formulario)")
            cols_sc = st.columns(len(atajos))
            for idx, sc in enumerate(atajos):
                icon_sc = ":material/arrow_downward:" if sc["type"] == "gasto" else ":material/arrow_upward:"
                cols_sc[idx].button(
                    sc["label"],
                    icon=icon_sc,
                    type="secondary",
                    use_container_width=True,
                    key=f"_dlg_sc_{idx}",
                    on_click=_apply_shortcut_to_dialog,
                    args=(sc,),
                )

        # Fila 1: Tipo reactivo + toggle Gasto común
        col_tipo, col_common = st.columns([2, 2])
        with col_tipo:
            if "_dlg_tx_tipo" not in st.session_state:
                st.session_state["_dlg_tx_tipo"] = "gasto"
            tipo = st.radio(
                "Tipo",
                ["gasto", "ingreso"],
                format_func=lambda x: "Gasto" if x == "gasto" else "Ingreso",
                horizontal=True,
                key="_dlg_tx_tipo",
                label_visibility="collapsed",
            )
        is_common = False
        with col_common:
            if tipo == "gasto" and has_hh:
                is_common = st.toggle(
                    "Gasto común (a dividir con el hogar)",
                    value=bool(st.session_state.get("_dlg_tx_common", False)),
                    key="_dlg_tx_common",
                )

        # Fila 2: Importe y Concepto
        col_amt, col_desc = st.columns([1.2, 2.2])
        with col_amt:
            amount = st.number_input(
                "Importe (€)",
                min_value=0.0,
                value=None,
                placeholder="0,00",
                format="%0.2f",
                key="_dlg_tx_amount",
            )
        with col_desc:
            placeholder_desc = "Ej. Mercadona, gasolina..." if tipo == "gasto" else "Ej. Nómina, reembolso..."
            description = st.text_input(
                "Concepto",
                placeholder=placeholder_desc,
                key="_dlg_tx_desc",
            )

        # Fila 3: Categorías como chips clicables
        categorias = CATEGORIAS_GASTO if tipo == "gasto" else CATEGORIAS_INGRESO
        cat_key = "_dlg_tx_cat_gasto" if tipo == "gasto" else "_dlg_tx_cat_ingreso"
        category = _select_category_chips("Categoría", categorias, key=cat_key, default=categorias[0])

        # Fila 4: Cuenta afectada y Fecha
        col_acc, col_date = st.columns(2)
        selected_account_id = _NO_ACCOUNT_VALUE
        with col_acc:
            if ahorros:
                acc_ids, acc_labels = _account_selector_options(ahorros)
                def_acc = _default_account_choice(ahorros, include_none_first=False)
                idx_acc = acc_ids.index(def_acc) if def_acc in acc_ids else 0
                selected_account_id = st.selectbox(
                    "Cuenta afectada",
                    acc_ids,
                    index=idx_acc,
                    format_func=lambda x: acc_labels.get(x, "Cuenta"),
                    key="_dlg_tx_account",
                )
            else:
                st.caption("Sin cuentas de ahorro configuradas")

        with col_date:
            fecha_input = st.date_input(
                "Fecha",
                value=date.today(),
                format="DD/MM/YYYY",
                key="_dlg_tx_date",
            )

        st.markdown("<div style='height:0.35rem;'></div>", unsafe_allow_html=True)
        if st.button(
            "Guardar movimiento",
            type="primary",
            icon=":material/save:",
            use_container_width=True,
            key="_dlg_tx_save",
        ):
            amt_val = _safe_float(amount, 0.0)
            if amt_val <= 0:
                st.warning("Introduce un importe mayor que 0,00 €.")
            else:
                ok, msg = _registrar_movimiento(
                    my_id=my_id,
                    tipo=tipo,
                    amount=amt_val,
                    category=category,
                    description=description,
                    fecha_mov=fecha_input,
                    is_common=is_common,
                    account_id=selected_account_id,
                    adjust_savings=(selected_account_id != _NO_ACCOUNT_VALUE),
                    defer_notifications=True,
                )
                if ok:
                    for k in ("_dlg_tx_amount", "_dlg_tx_desc", "_dlg_tx_common"):
                        st.session_state.pop(k, None)
                    queue_notification(msg, level="success")
                    st.rerun()
                else:
                    st.error(msg)
    else:
        st.caption(
            "Escribe uno o varios movimientos en lenguaje natural (una línea por movimiento). "
            "Nada se guardará hasta que revises y confirmes."
        )
        raw_text = st.text_area(
            "Texto rápido",
            placeholder="Ejemplo:\n38,50 Mercadona común ayer\n12,00 Metro\n1450 nómina",
            height=115,
            key="_dlg_ai_text",
        )
        col_analyze, col_clear = st.columns([2, 1])
        with col_analyze:
            if st.button(
                "Analizar con IA",
                type="secondary",
                icon=":material/auto_awesome:",
                use_container_width=True,
                key="_dlg_ai_analyze",
            ):
                with st.spinner("Analizando movimientos..."):
                    parsed_items, err = analyze_text_with_gemini(
                        raw_text,
                        gasto_categories=CATEGORIAS_GASTO,
                        ingreso_categories=CATEGORIAS_INGRESO,
                        allow_common=has_hh,
                        today=date.today(),
                    )
                if err:
                    st.error(err)
                elif parsed_items:
                    st.session_state["_dlg_ai_preview"] = [
                        {**item, "_uid": uuid.uuid4().hex[:8]} for item in parsed_items
                    ]
                    st.success(f"{len(parsed_items)} movimiento(s) detectado(s). Revisa antes de guardar.")
        with col_clear:
            if st.session_state.get("_dlg_ai_preview"):
                if st.button(
                    "Limpiar",
                    type="secondary",
                    icon=":material/close:",
                    use_container_width=True,
                    key="_dlg_ai_clear",
                ):
                    st.session_state.pop("_dlg_ai_preview", None)
                    st.session_state.pop("_dlg_ai_text", None)

        preview_items = st.session_state.get("_dlg_ai_preview") or []
        if preview_items:
            st.divider()
            st.write("**Vista previa editable**")
            edited_rows: list[dict] = []

            for idx, item in enumerate(preview_items):
                uid = item["_uid"]
                with st.container(border=True):
                    c1, c2, c3, c4, c5 = st.columns([1.2, 1.1, 1.4, 1.5, 0.5])
                    row_type = c1.selectbox(
                        "Tipo",
                        ["gasto", "ingreso"],
                        index=0 if item.get("type") == "gasto" else 1,
                        format_func=lambda x: "Gasto" if x == "gasto" else "Ingreso",
                        key=f"_ai_type_{uid}",
                    )
                    row_amount = c2.number_input(
                        "Importe (€)",
                        min_value=0.01,
                        value=max(0.01, _safe_float(item.get("amount"), 0.01)),
                        format="%0.2f",
                        key=f"_ai_amt_{uid}",
                    )
                    cats = CATEGORIAS_GASTO if row_type == "gasto" else CATEGORIAS_INGRESO
                    cur_cat = item.get("category")
                    idx_cat = cats.index(cur_cat) if cur_cat in cats else (len(cats) - 1)
                    row_cat = c3.selectbox(
                        "Categoría",
                        cats,
                        index=idx_cat,
                        key=f"_ai_cat_{uid}_{row_type}",
                    )
                    parsed_dt = _parse_date(item.get("date")) or date.today()
                    row_date = c4.date_input(
                        "Fecha",
                        value=parsed_dt,
                        format="DD/MM/YYYY",
                        key=f"_ai_date_{uid}",
                    )
                    c5.markdown("<div style='height:1.65rem;'></div>", unsafe_allow_html=True)
                    c5.button(
                        "",
                        icon=":material/delete:",
                        type="secondary",
                        key=f"_ai_del_{uid}",
                        help="Quitar este movimiento",
                        on_click=_remove_ai_preview_row,
                        args=(uid,),
                    )

                    cd, cc = st.columns([3, 1.4])
                    row_desc = cd.text_input(
                        "Concepto",
                        value=_safe_str(item.get("description")),
                        key=f"_ai_desc_{uid}",
                    )
                    row_common = False
                    if row_type == "gasto" and has_hh:
                        cc.markdown("<div style='height:1.75rem;'></div>", unsafe_allow_html=True)
                        row_common = cc.checkbox(
                            "Gasto común",
                            value=bool(item.get("is_common")),
                            key=f"_ai_com_{uid}",
                        )

                    edited_rows.append({
                        "type": row_type,
                        "amount": round(_safe_float(row_amount, 0.0), 2),
                        "category": row_cat,
                        "description": row_desc,
                        "date": row_date,
                        "is_common": row_common,
                    })

            batch_account_id = _NO_ACCOUNT_VALUE
            if ahorros:
                acc_ids, acc_labels = _account_selector_options(ahorros)
                def_acc = _default_account_choice(ahorros, include_none_first=False)
                idx_acc = acc_ids.index(def_acc) if def_acc in acc_ids else 0
                batch_account_id = st.selectbox(
                    "Cuenta afectada para todos",
                    acc_ids,
                    index=idx_acc,
                    format_func=lambda x: acc_labels.get(x, "Cuenta"),
                    key="_dlg_ai_account",
                )

            if st.button(
                f"Confirmar y guardar todos ({len(edited_rows)})",
                type="primary",
                icon=":material/check:",
                use_container_width=True,
                key="_dlg_ai_confirm",
            ):
                guardados = 0
                errores = 0
                for row in edited_rows:
                    ok, _ = _registrar_movimiento(
                        my_id=my_id,
                        tipo=row["type"],
                        amount=row["amount"],
                        category=row["category"],
                        description=row["description"],
                        fecha_mov=row["date"],
                        is_common=row["is_common"],
                        account_id=batch_account_id,
                        adjust_savings=(batch_account_id != _NO_ACCOUNT_VALUE),
                        defer_notifications=False,
                    )
                    if ok:
                        guardados += 1
                    else:
                        errores += 1

                if guardados:
                    st.session_state.pop("_dlg_ai_preview", None)
                    st.session_state.pop("_dlg_ai_text", None)
                    if errores:
                        queue_notification(
                            f"Se guardaron {guardados} movimientos ({errores} con error).",
                            level="warning",
                            prominent=True,
                        )
                    else:
                        queue_notification(
                            f"{guardados} movimiento(s) guardado(s) correctamente.",
                            level="success",
                        )
                    st.rerun()
                else:
                    st.error("No se pudo guardar ningún movimiento. Revisa tu conexión e inténtalo de nuevo.")


def render_ui() -> None:
    col_head, col_cta = st.columns([4, 1.5], vertical_alignment="center")
    with col_head:
        render_page_header(
            "Finanzas",
            "Resumen mensual, presupuestos, gastos fijos, ahorros y hogar.",
            "wallet",
        )
    with col_cta:
        open_clicked = st.button(
            "Nuevo movimiento",
            icon=":material/add:",
            type="primary",
            use_container_width=True,
            key="finance_btn_new_tx",
        )

    open_from_home = bool(st.session_state.pop("_open_new_tx_dialog", False))
    if open_clicked or open_from_home:
        _dialog_nuevo_movimiento()

    check_monthly_savings_history(st.session_state.user.id)

    # Limpieza segura si venía un valor antiguo de Fase 4 ("Nuevo", "Mis Finanzas", etc.)
    if st.session_state.get("finance_active_view") not in VISTAS_FINANZAS:
        st.session_state["finance_active_view"] = VISTAS_FINANZAS[0]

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

    # Carga bajo demanda: solo se ejecuta y consulta la subvista seleccionada
    if vista == VISTAS_FINANZAS[0]:
        render_personal_finances()
    elif vista == VISTAS_FINANZAS[1]:
        render_recurring_finances()
    elif vista == VISTAS_FINANZAS[2]:
        render_savings()
    elif vista == VISTAS_FINANZAS[3]:
        if _has_household():
            render_household_finances()
        else:
            st.info("No tienes un hogar configurado. Ve a 'Hogar y Perfil' para unirte a uno.")


# ---------------------------------------------------------------------------
# Vista 1: Resumen (KPIs + delta, presupuestos, filtros, export, edición)
# ---------------------------------------------------------------------------

def _render_budgets_section(my_id, mes: int, anio: int, movs_reales: list[dict]) -> None:
    if mes == 0:
        return

    budgets = _get_category_budgets(my_id)
    if budgets is None:
        return

    gastos_por_cat: dict[str, float] = {}
    for m in movs_reales:
        if m.get("type") == "gasto":
            cat = _safe_str(m.get("category")).strip() or "Otros"
            gastos_por_cat[cat] = gastos_por_cat.get(cat, 0.0) + _safe_float(m.get("amount"), 0.0)

    budget_map: dict[str, dict] = {
        _safe_str(b.get("category")).strip(): b
        for b in budgets
        if _safe_str(b.get("category")).strip() in CATEGORIAS_GASTO
        and _safe_float(b.get("monthly_limit"), 0.0) > 0
    }

    st.divider()
    with st.container(border=True):
        header_html = "".join([
            '<div class="fg-card-header" style="margin-bottom:0.6rem;">',
            f'<div class="fg-card-title">{svg_icon("trending_up", size=18, color="#C66B4E")}<span>Presupuestos por categoría</span></div>',
            render_badge(format_month_es(anio, mes), "neutral"),
            '</div>',
        ])
        st.markdown(header_html, unsafe_allow_html=True)

        if budget_map:
            items_html: list[str] = []
            for cat in CATEGORIAS_GASTO:
                if cat not in budget_map:
                    continue
                lim = _safe_float(budget_map[cat].get("monthly_limit"), 0.0)
                estado = calcular_estado_presupuesto(gastos_por_cat.get(cat, 0.0), lim)
                foot_left = f"{format_pct_es(estado['pct'])} consumido"
                if estado["exceso"] > 0:
                    foot_right = f"Exceso de {format_eur(estado['exceso'])}"
                else:
                    foot_right = f"Restan {format_eur(estado['restante'])}"
                items_html.append(
                    "".join([
                        '<div class="fg-budget-item">',
                        '<div class="fg-budget-head">',
                        f'<span class="fg-budget-name">{esc_html(cat)}</span>',
                        f'<span class="fg-budget-nums">{esc_html(format_eur(estado["gastado"]))} / {esc_html(format_eur(estado["limite"]))}</span>',
                        '</div>',
                        '<div class="fg-budget-track">',
                        f'<div class="fg-budget-fill" style="width:{estado["bar_pct"]:.1f}%;background-color:{estado["color"]};"></div>',
                        '</div>',
                        '<div class="fg-budget-foot">',
                        f'<span>{esc_html(foot_left)}</span>',
                        f'<span style="color:{estado["color"]};font-weight:600;">{esc_html(foot_right)}</span>',
                        '</div>',
                        '</div>',
                    ])
                )
            st.markdown("".join(items_html), unsafe_allow_html=True)
        else:
            st.caption("Aún no has fijado límites mensuales. Puedes configurar uno para cada categoría debajo.")

        with st.expander("Configurar presupuestos", icon=":material/tune:"):
            with st.form("budget_upsert_form"):
                cb1, cb2 = st.columns([2, 1.5])
                cat_sel = cb1.selectbox("Categoría de gasto", CATEGORIAS_GASTO, key="budget_cfg_cat")
                cur_val = _safe_float(budget_map.get(cat_sel, {}).get("monthly_limit"), 0.0)
                limit_val = cb2.number_input(
                    "Límite mensual (€)",
                    min_value=0.0,
                    value=float(cur_val),
                    step=25.0,
                    format="%0.2f",
                    key="budget_cfg_limit",
                )
                cs1, cs2 = st.columns([2, 1])
                save_budget = cs1.form_submit_button(
                    "Guardar presupuesto",
                    type="primary",
                    icon=":material/save:",
                    use_container_width=True,
                )
                remove_budget = cs2.form_submit_button(
                    "Eliminar límite",
                    type="secondary",
                    icon=":material/delete:",
                    use_container_width=True,
                )

                if save_budget:
                    if limit_val <= 0:
                        st.warning("Introduce un límite mayor que 0,00 € o usa 'Eliminar límite'.")
                    else:
                        try:
                            supabase.table("category_budgets").upsert(
                                {
                                    "user_id": my_id,
                                    "category": cat_sel,
                                    "monthly_limit": round(_safe_float(limit_val, 0.0), 2),
                                    "updated_at": datetime.now().isoformat(),
                                },
                                on_conflict="user_id,category",
                            ).execute()
                            _invalidate_cache("budgets")
                            queue_notification(f"Presupuesto de {cat_sel} actualizado.", level="success")
                            st.rerun()
                        except Exception:
                            st.error("No se pudo guardar el presupuesto. Inténtalo de nuevo.")

                if remove_budget:
                    if cat_sel not in budget_map:
                        st.info(f"{cat_sel} no tiene límite configurado.")
                    else:
                        try:
                            supabase.table("category_budgets").delete().eq("user_id", my_id).eq("category", cat_sel).execute()
                            _invalidate_cache("budgets")
                            queue_notification(f"Límite de {cat_sel} eliminado.", level="success")
                            st.rerun()
                        except Exception:
                            st.error("No se pudo eliminar el presupuesto. Inténtalo de nuevo.")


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
    tasa_ahorro = calcular_tasa_ahorro(ingresos_reales, balance_real)

    # Comparativa frente al mes anterior solo en vista mensual
    sub_ing = "Año seleccionado"
    sub_gas = "Año seleccionado"
    sub_bal = "Año seleccionado"
    sub_tasa = "Sin ingresos en el período" if tasa_ahorro is None else "Sobre ingresos totales"

    if mes != 0:
        prev_mes, prev_anio = obtener_mes_anterior(mes, anio)
        prev_ini, prev_fin, _ = get_date_range(prev_mes, prev_anio)
        ing_prev = 0.0
        gas_prev = 0.0
        try:
            res_prev = (
                supabase.table("transactions")
                .select("type, amount, category")
                .eq("user_id", my_id)
                .gte("created_at", prev_ini)
                .lte("created_at", prev_fin)
                .execute()
            )
            for row in (res_prev.data or []):
                if row.get("category") in CATEGORIAS_TECNICAS:
                    continue
                val = _safe_float(row.get("amount"), 0.0)
                if row.get("type") == "ingreso":
                    ing_prev += val
                elif row.get("type") == "gasto":
                    gas_prev += val
        except Exception:
            pass

        bal_prev = ing_prev - gas_prev
        tasa_prev = calcular_tasa_ahorro(ing_prev, bal_prev)
        sub_ing = calcular_delta_mensual(ingresos_reales, ing_prev, "eur")["text"]
        sub_gas = calcular_delta_mensual(gastos_reales, gas_prev, "eur")["text"]
        sub_bal = calcular_delta_mensual(balance_real, bal_prev, "eur")["text"]
        sub_tasa = calcular_delta_mensual(tasa_ahorro, tasa_prev, "pct_points")["text"]

    k1, k2, k3, k4 = st.columns(4)
    with k1:
        render_kpi_card("Ingresos", format_eur(ingresos_reales), subtitle=sub_ing, icon_name="trending_up", tone="positive" if ingresos_reales > 0 else "neutral")
    with k2:
        render_kpi_card("Gastos", format_eur(gastos_reales), subtitle=sub_gas, icon_name="trending_down", tone="neutral")
    with k3:
        render_kpi_card(
            "Balance neto",
            format_eur(balance_real),
            subtitle=sub_bal,
            icon_name="wallet",
            tone="positive" if balance_real >= 0 else "danger",
        )
    with k4:
        tasa_txt = "—" if tasa_ahorro is None else format_pct_es(tasa_ahorro)
        tasa_tone = "neutral" if tasa_ahorro is None else ("positive" if tasa_ahorro >= 20 else ("warning" if tasa_ahorro >= 0 else "danger"))
        render_kpi_card("Tasa de ahorro", tasa_txt, subtitle=sub_tasa, icon_name="piggy_bank", tone=tasa_tone)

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

    # Gráficos + objetivo mensual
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

    # Bloque de presupuestos por categoría (solo en vista mensual)
    _render_budgets_section(my_id, mes, anio, movs_reales)

    # Buscador, filtros, exportación y listado editable
    st.divider()
    st.write("**Movimientos**")

    cats_presentes = sorted({(_safe_str(m.get("category")).strip() or "Otros") for m in movs_reales})
    opciones_cat = ["Todas"] + cats_presentes

    cf1, cf2, cf3, cf4 = st.columns([2.2, 1.1, 1.3, 1.1])
    with cf1:
        search_q = st.text_input(
            "Buscar",
            placeholder="Buscar concepto o categoría...",
            label_visibility="collapsed",
            key="pers_filter_q",
        )
    with cf2:
        filter_tipo = st.selectbox(
            "Tipo",
            ["Todos", "Gastos", "Ingresos"],
            label_visibility="collapsed",
            key="pers_filter_tipo",
        )
    with cf3:
        filter_cat = st.selectbox(
            "Categoría",
            opciones_cat,
            label_visibility="collapsed",
            key="pers_filter_cat",
        )
    with cf4:
        filter_ambito = st.selectbox(
            "Ámbito",
            ["Todos", "Personal", "Común"],
            label_visibility="collapsed",
            key="pers_filter_ambito",
        )

    movs_filtrados = filtrar_movimientos(
        movs_reales,
        query=search_q,
        tipo=filter_tipo,
        categoria=filter_cat,
        ambito=filter_ambito,
    )

    col_info, col_csv, col_xlsx = st.columns([3, 1.1, 1.1], vertical_alignment="center")
    with col_info:
        n_fil = len(movs_filtrados)
        st.caption(f"{n_fil} movimiento" if n_fil == 1 else f"{n_fil} movimientos")

    file_suffix = f"{anio}" if mes == 0 else f"{anio}_{mes:02d}"
    with col_csv:
        csv_bytes = construir_csv_movimientos(movs_filtrados)
        st.download_button(
            "CSV",
            data=csv_bytes,
            file_name=f"fogar_movimientos_{file_suffix}.csv",
            mime="text/csv",
            icon=":material/download:",
            use_container_width=True,
            disabled=not movs_filtrados,
            key="pers_export_csv",
        )
    with col_xlsx:
        if HAS_OPENPYXL:
            xlsx_bytes = construir_excel_movimientos(movs_filtrados) or b""
            st.download_button(
                "Excel",
                data=xlsx_bytes,
                file_name=f"fogar_movimientos_{file_suffix}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                icon=":material/table_view:",
                use_container_width=True,
                disabled=not movs_filtrados,
                key="pers_export_xlsx",
            )

    if not movs_filtrados:
        render_empty_state(
            "Sin movimientos",
            "No hay movimientos que coincidan con los filtros en este período.",
            "wallet",
        )
        return

    editing_id = st.session_state.get("_finance_edit_tx_id")
    confirm_del_id = st.session_state.get("_finance_del_tx_id")
    ahorros_cache = None
    if editing_id is not None or confirm_del_id is not None:
        ahorros_cache = _get_savings(my_id) or []

    for m in movs_filtrados:
        tx_id = m.get("id")
        es_gasto = m.get("type") == "gasto"
        es_comun = bool(m.get("is_common"))
        fecha_corta = format_date_es(m.get("created_at"))
        cantidad = format_eur(m.get("amount"))
        signo = "-" if es_gasto else "+"
        cls_amt = "fg-tx-amount-out" if es_gasto else "fg-tx-amount-in"
        desc = _safe_str(m.get("description")).strip() or "Sin descripción"
        cat = _safe_str(m.get("category")).strip() or "Otros"
        ambito_badge = render_badge("Común", "accent") if es_comun else render_badge("Personal", "neutral")

        with st.container(border=True):
            c_main, c_amt, c_actions = st.columns([4, 1.4, 1.5], vertical_alignment="center")
            with c_main:
                row_html = "".join([
                    '<div class="fg-tx-inline-row">',
                    f'<div class="fg-tx-desc">{esc_html(desc)} {ambito_badge}</div>',
                    f'<div class="fg-tx-meta">{esc_html(fecha_corta)} · {esc_html(cat)}</div>',
                    '</div>',
                ])
                st.markdown(row_html, unsafe_allow_html=True)
            with c_amt:
                st.markdown(
                    f'<div class="fg-tx-amount {cls_amt}" style="text-align:right;">{signo}{esc_html(cantidad)}</div>',
                    unsafe_allow_html=True,
                )
            with c_actions:
                if es_comun:
                    st.markdown(
                        '<div class="fg-subtle-hint" style="text-align:right;">Gestionar en Hogar</div>',
                        unsafe_allow_html=True,
                    )
                else:
                    b_edit, b_del = st.columns(2)
                    if b_edit.button(
                        "",
                        icon=":material/edit:",
                        type="secondary",
                        key=f"tx_edit_btn_{tx_id}",
                        help="Editar movimiento",
                        use_container_width=True,
                    ):
                        st.session_state["_finance_edit_tx_id"] = tx_id
                        st.session_state.pop("_finance_del_tx_id", None)
                        st.rerun()
                    if b_del.button(
                        "",
                        icon=":material/delete:",
                        type="secondary",
                        key=f"tx_del_btn_{tx_id}",
                        help="Borrar movimiento",
                        use_container_width=True,
                    ):
                        st.session_state["_finance_del_tx_id"] = tx_id
                        st.session_state.pop("_finance_edit_tx_id", None)
                        st.rerun()

            # Panel inline de edición
            if not es_comun and editing_id == tx_id:
                st.divider()
                st.write("**Editar movimiento**")
                new_type = st.radio(
                    "Tipo",
                    ["gasto", "ingreso"],
                    index=0 if es_gasto else 1,
                    format_func=lambda x: "Gasto" if x == "gasto" else "Ingreso",
                    horizontal=True,
                    key=f"edit_type_{tx_id}",
                )
                ec1, ec2, ec3 = st.columns([1.2, 2.2, 1.3])
                new_amt = ec1.number_input(
                    "Importe (€)",
                    min_value=0.01,
                    value=max(0.01, _safe_float(m.get("amount"), 0.01)),
                    format="%0.2f",
                    key=f"edit_amt_{tx_id}",
                )
                new_desc = ec2.text_input(
                    "Concepto",
                    value=_safe_str(m.get("description")),
                    key=f"edit_desc_{tx_id}",
                )
                new_date = ec3.date_input(
                    "Fecha",
                    value=_parse_date(m.get("created_at")) or date.today(),
                    format="DD/MM/YYYY",
                    key=f"edit_date_{tx_id}",
                )
                cats_edit = CATEGORIAS_GASTO if new_type == "gasto" else CATEGORIAS_INGRESO
                cur_cat_edit = cat if cat in cats_edit else cats_edit[0]
                new_cat = _select_category_chips(
                    "Categoría",
                    cats_edit,
                    key=f"edit_cat_{tx_id}_{new_type}",
                    default=cur_cat_edit,
                )

                delta_saldo = calcular_ajuste_saldo_edicion(
                    m.get("type", "gasto"),
                    m.get("amount", 0.0),
                    new_type,
                    new_amt,
                )
                adj_acc_id = _NO_ACCOUNT_VALUE
                if abs(delta_saldo) >= 0.005 and ahorros_cache:
                    acc_ids, acc_labels = _account_selector_options(ahorros_cache)
                    acc_labels[_NO_ACCOUNT_VALUE] = "No ajustar saldo"
                    def_idx = 1 if len(ahorros_cache) == 1 else 0
                    adj_acc_id = st.selectbox(
                        f"Ajustar diferencia en cuenta ({'+' if delta_saldo > 0 else ''}{format_eur(delta_saldo)})",
                        acc_ids,
                        index=def_idx,
                        format_func=lambda x: acc_labels.get(x, "Cuenta"),
                        key=f"edit_acc_{tx_id}",
                    )

                bs1, bs2 = st.columns(2)
                if bs1.button(
                    "Guardar cambios",
                    type="primary",
                    icon=":material/save:",
                    use_container_width=True,
                    key=f"edit_save_{tx_id}",
                ):
                    orig_created = _safe_str(m.get("created_at"))
                    time_part = datetime.now().time()
                    if "T" in orig_created:
                        try:
                            time_part = datetime.fromisoformat(orig_created.replace("Z", "+00:00")).time()
                        except ValueError:
                            pass
                    new_created_at = datetime.combine(new_date, time_part).isoformat()
                    try:
                        supabase.table("transactions").update({
                            "type": new_type,
                            "amount": round(_safe_float(new_amt, 0.0), 2),
                            "category": new_cat,
                            "description": _safe_str(new_desc).strip() or new_cat,
                            "created_at": new_created_at,
                        }).eq("id", tx_id).eq("user_id", my_id).execute()
                        if adj_acc_id != _NO_ACCOUNT_VALUE and abs(delta_saldo) >= 0.005:
                            actualizar_ahorros(my_id, delta_saldo, adj_acc_id, defer_notifications=True)
                        _invalidate_cache("shortcuts")
                        st.session_state.pop("_finance_edit_tx_id", None)
                        queue_notification("Movimiento actualizado.", level="success")
                        st.rerun()
                    except Exception:
                        st.error("No se pudo actualizar el movimiento. Inténtalo de nuevo.")
                if bs2.button(
                    "Cancelar",
                    type="secondary",
                    use_container_width=True,
                    key=f"edit_cancel_{tx_id}",
                ):
                    st.session_state.pop("_finance_edit_tx_id", None)
                    st.rerun()

            # Confirmación en 2 pasos de borrado
            if not es_comun and confirm_del_id == tx_id:
                st.divider()
                st.warning(f"¿Seguro que quieres borrar **{desc}** ({signo}{cantidad})?")
                revert_delta = _safe_float(m.get("amount"), 0.0) if es_gasto else -_safe_float(m.get("amount"), 0.0)
                del_acc_id = _NO_ACCOUNT_VALUE
                if ahorros_cache:
                    acc_ids, acc_labels = _account_selector_options(ahorros_cache)
                    acc_labels[_NO_ACCOUNT_VALUE] = "No ajustar saldo"
                    signo_rev = "+" if revert_delta > 0 else ""
                    del_acc_id = st.selectbox(
                        f"Devolver/ajustar importe en cuenta ({signo_rev}{format_eur(revert_delta)})",
                        acc_ids,
                        index=0,
                        format_func=lambda x: acc_labels.get(x, "Cuenta"),
                        key=f"del_acc_{tx_id}",
                    )
                cd1, cd2 = st.columns(2)
                if cd1.button(
                    "Confirmar borrado",
                    type="primary",
                    icon=":material/delete:",
                    use_container_width=True,
                    key=f"del_confirm_{tx_id}",
                ):
                    try:
                        supabase.table("transactions").delete().eq("id", tx_id).eq("user_id", my_id).execute()
                        if del_acc_id != _NO_ACCOUNT_VALUE and abs(revert_delta) >= 0.005:
                            actualizar_ahorros(my_id, revert_delta, del_acc_id, defer_notifications=True)
                        _invalidate_cache("shortcuts")
                        st.session_state.pop("_finance_del_tx_id", None)
                        queue_notification("Movimiento eliminado.", level="success")
                        st.rerun()
                    except Exception:
                        st.error("No se pudo eliminar el movimiento. Inténtalo de nuevo.")
                if cd2.button(
                    "Cancelar",
                    type="secondary",
                    use_container_width=True,
                    key=f"del_cancel_{tx_id}",
                ):
                    st.session_state.pop("_finance_del_tx_id", None)
                    st.rerun()


# ---------------------------------------------------------------------------
# Vista 2: Recurrentes (gastos e ingresos fijos mensuales)
# ---------------------------------------------------------------------------

def _apply_recurring_template(my_id, tpl: dict, ahorros: list[dict], mes_str: str, anio: int, mes: int) -> tuple[bool, str]:
    if esta_recurrente_aplicado(tpl, mes_str):
        return False, "Esta plantilla ya fue aplicada este mes."

    tx_type = "ingreso" if tpl.get("type") == "ingreso" else "gasto"
    amount = round(_safe_float(tpl.get("amount"), 0.0), 2)
    category = _safe_str(tpl.get("category")).strip() or "Otros"
    description = _safe_str(tpl.get("description")).strip() or category
    is_common = bool(tpl.get("is_common")) and tx_type == "gasto" and _has_household()
    day_of_month = _safe_int(tpl.get("day_of_month"), 1)
    fecha_mov = construir_fecha_recurrente(day_of_month, anio, mes)
    acc_name = _safe_str(tpl.get("account_name")).strip()
    account_id = _find_account_id_by_name(ahorros, acc_name) if acc_name else None

    ok, msg = _registrar_movimiento(
        my_id=my_id,
        tipo=tx_type,
        amount=amount,
        category=category,
        description=description,
        fecha_mov=fecha_mov,
        is_common=is_common,
        account_id=account_id,
        adjust_savings=bool(account_id),
        defer_notifications=True,
    )
    if not ok:
        return False, msg

    try:
        supabase.table("recurring_transactions").update({
            "last_applied_month": mes_str,
        }).eq("id", tpl["id"]).eq("user_id", my_id).execute()
        _invalidate_cache("recurring")
        return True, f"'{description}' aplicado en {mes_str}."
    except Exception:
        return False, "Se creó el movimiento pero no se pudo marcar la plantilla como aplicada."


def render_recurring_finances() -> None:
    my_id = st.session_state.user.id
    has_hh = _has_household()
    hoy = date.today()
    mes_actual = _current_month_str(hoy)
    mes_label = f"{MESES_LARGOS_ES[hoy.month]} {hoy.year}"

    templates = _get_recurring_transactions(my_id)
    ahorros = _get_savings(my_id) or []
    if templates is None:
        return

    activas = [t for t in templates if bool(t.get("is_active", True))]
    ing_fijos = sum(_safe_float(t.get("amount"), 0.0) for t in activas if t.get("type") == "ingreso")
    gas_fijos = sum(_safe_float(t.get("amount"), 0.0) for t in activas if t.get("type") == "gasto")
    neto_fijo = ing_fijos - gas_fijos
    pendientes = filtrar_recurrentes_pendientes(templates, mes_actual)

    st.subheader(f"Gastos e ingresos fijos ({mes_label})")

    k1, k2, k3 = st.columns(3)
    with k1:
        render_kpi_card("Ingresos fijos", format_eur(ing_fijos), subtitle="Plantillas activas", icon_name="trending_up", tone="positive" if ing_fijos > 0 else "neutral")
    with k2:
        render_kpi_card("Gastos fijos", format_eur(gas_fijos), subtitle="Plantillas activas", icon_name="trending_down", tone="neutral")
    with k3:
        render_kpi_card(
            "Compromiso neto mensual",
            format_eur(neto_fijo),
            subtitle=f"{len(pendientes)} pendiente(s) este mes",
            icon_name="calendar",
            tone="positive" if neto_fijo >= 0 else "danger",
        )

    st.markdown("<div style='height:0.35rem;'></div>", unsafe_allow_html=True)
    btn_label = (
        f"Aplicar todos los pendientes de este mes ({len(pendientes)})"
        if pendientes
        else "Todo aplicado este mes"
    )
    if st.button(
        btn_label,
        type="primary",
        icon=":material/playlist_add_check:",
        disabled=not pendientes,
        use_container_width=True,
        key="rec_apply_all",
    ):
        aplicados = 0
        fallos = 0
        for tpl in pendientes:
            ok, _ = _apply_recurring_template(my_id, tpl, ahorros, mes_actual, hoy.year, hoy.month)
            if ok:
                aplicados += 1
            else:
                fallos += 1
        _invalidate_cache("recurring", "savings", "shortcuts")
        if fallos:
            queue_notification(
                f"Se aplicaron {aplicados} fijos ({fallos} no pudieron aplicarse).",
                level="warning",
                prominent=True,
            )
        else:
            queue_notification(f"{aplicados} fijo(s) aplicado(s) en {mes_label}.", level="success")
        st.rerun()

    st.markdown("<div style='height:0.35rem;'></div>", unsafe_allow_html=True)

    # Alta de nueva plantilla fija
    with st.expander("Añadir fijo mensual", icon=":material/add:"):
        rec_type = st.radio(
            "Tipo",
            ["gasto", "ingreso"],
            format_func=lambda x: "Gasto" if x == "gasto" else "Ingreso",
            horizontal=True,
            key="rec_new_type",
        )
        rc1, rc2, rc3 = st.columns([2.2, 1.2, 1])
        rec_desc = rc1.text_input("Concepto", placeholder="Ej. Alquiler, Gimnasio, Nómina", key="rec_new_desc")
        rec_amt = rc2.number_input("Importe (€)", min_value=0.01, value=None, placeholder="0,00", format="%0.2f", key="rec_new_amt")
        rec_day = rc3.number_input("Día del mes", min_value=1, max_value=31, value=1, step=1, key="rec_new_day")

        rec_cats = CATEGORIAS_GASTO if rec_type == "gasto" else CATEGORIAS_INGRESO
        rec_cat = _select_category_chips("Categoría", rec_cats, key=f"rec_new_cat_{rec_type}", default=rec_cats[0])

        ra1, ra2, ra3 = st.columns([2, 1.5, 1])
        acc_names = [""] + [
            _safe_str(a.get("account_name")).strip()
            for a in ahorros
            if _safe_str(a.get("account_name")).strip()
        ]
        rec_acc_name = ra1.selectbox(
            "Cuenta habitual",
            acc_names,
            format_func=lambda x: x if x else "Sin cuenta asociada",
            key="rec_new_acc",
        )
        rec_common = False
        if rec_type == "gasto" and has_hh:
            ra2.markdown("<div style='height:1.65rem;'></div>", unsafe_allow_html=True)
            rec_common = ra2.checkbox("Gasto común", key="rec_new_common")
        ra3.markdown("<div style='height:1.65rem;'></div>", unsafe_allow_html=True)
        rec_active = ra3.checkbox("Activo", value=True, key="rec_new_active")

        if st.button(
            "Guardar fijo mensual",
            type="primary",
            icon=":material/save:",
            use_container_width=True,
            key="rec_new_save",
        ):
            amt_val = _safe_float(rec_amt, 0.0)
            desc_clean = _safe_str(rec_desc).strip()
            if not desc_clean:
                st.warning("Introduce un concepto para el movimiento fijo.")
            elif amt_val <= 0:
                st.warning("Introduce un importe mayor que 0,00 €.")
            else:
                try:
                    supabase.table("recurring_transactions").insert({
                        "user_id": my_id,
                        "household_id": st.session_state.household_id if (rec_common and has_hh) else None,
                        "type": rec_type,
                        "amount": round(amt_val, 2),
                        "category": rec_cat,
                        "description": desc_clean,
                        "is_common": bool(rec_common and rec_type == "gasto" and has_hh),
                        "day_of_month": int(rec_day),
                        "account_name": rec_acc_name or None,
                        "is_active": bool(rec_active),
                        "last_applied_month": None,
                    }).execute()
                    _invalidate_cache("recurring")
                    for k in ("rec_new_desc", "rec_new_amt", "rec_new_common"):
                        st.session_state.pop(k, None)
                    queue_notification("Plantilla fija guardada.", level="success")
                    st.rerun()
                except Exception:
                    st.error("No se pudo guardar el gasto/ingreso fijo. Inténtalo de nuevo.")

    st.divider()

    if not templates:
        render_empty_state(
            "Sin movimientos fijos",
            "Añade alquiler, suscripciones o nómina para registrarlos cada mes en un solo clic.",
            "clock",
        )
        return

    editing_rec_id = st.session_state.get("_rec_edit_id")
    del_rec_id = st.session_state.get("_rec_del_id")

    for tpl in templates:
        rid = tpl["id"]
        es_gasto = tpl.get("type") == "gasto"
        es_activo = bool(tpl.get("is_active", True))
        aplicado = esta_recurrente_aplicado(tpl, mes_actual)
        desc = _safe_str(tpl.get("description")).strip() or "Sin concepto"
        cat = _safe_str(tpl.get("category")).strip() or "Otros"
        dia = _safe_int(tpl.get("day_of_month"), 1)
        amt_txt = format_eur(tpl.get("amount"))
        signo = "-" if es_gasto else "+"
        cls_amt = "fg-tx-amount-out" if es_gasto else "fg-tx-amount-in"
        acc_txt = _safe_str(tpl.get("account_name")).strip()

        badges = []
        if not es_activo:
            badges.append(render_badge("Pausado", "neutral"))
        elif aplicado:
            badges.append(render_badge("Aplicado este mes", "positive", "check_circle"))
        else:
            badges.append(render_badge("Pendiente este mes", "warning", "clock"))
        if tpl.get("is_common"):
            badges.append(render_badge("Común", "accent"))

        meta_parts = [f"Día {dia}", cat]
        if acc_txt:
            meta_parts.append(acc_txt)

        with st.container(border=True):
            c_info, c_amt, c_act = st.columns([3.8, 1.3, 2.3], vertical_alignment="center")
            with c_info:
                st.markdown(
                    "".join([
                        f'<div class="fg-tx-desc">{esc_html(desc)} {" ".join(badges)}</div>',
                        f'<div class="fg-rec-meta">{esc_html(" · ".join(meta_parts))}</div>',
                    ]),
                    unsafe_allow_html=True,
                )
            with c_amt:
                st.markdown(
                    f'<div class="fg-tx-amount {cls_amt}" style="text-align:right;">{signo}{esc_html(amt_txt)}</div>',
                    unsafe_allow_html=True,
                )
            with c_act:
                b1, b2, b3, b4 = st.columns(4)
                if b1.button(
                    "",
                    icon=":material/play_arrow:",
                    type="secondary",
                    disabled=(not es_activo or aplicado),
                    key=f"rec_apply_{rid}",
                    help="Aplicar ahora" if (es_activo and not aplicado) else "Ya aplicado o pausado",
                    use_container_width=True,
                ):
                    ok, msg = _apply_recurring_template(my_id, tpl, ahorros, mes_actual, hoy.year, hoy.month)
                    if ok:
                        queue_notification(msg, level="success")
                        st.rerun()
                    else:
                        st.error(msg)
                toggle_icon = ":material/pause:" if es_activo else ":material/play_circle:"
                toggle_help = "Pausar" if es_activo else "Reactivar"
                if b2.button(
                    "",
                    icon=toggle_icon,
                    type="secondary",
                    key=f"rec_toggle_{rid}",
                    help=toggle_help,
                    use_container_width=True,
                ):
                    try:
                        supabase.table("recurring_transactions").update({
                            "is_active": not es_activo,
                        }).eq("id", rid).eq("user_id", my_id).execute()
                        _invalidate_cache("recurring")
                        queue_notification(
                            "Plantilla pausada." if es_activo else "Plantilla reactivada.",
                            level="info",
                        )
                        st.rerun()
                    except Exception:
                        st.error("No se pudo actualizar el estado de la plantilla.")
                if b3.button(
                    "",
                    icon=":material/edit:",
                    type="secondary",
                    key=f"rec_edit_btn_{rid}",
                    help="Editar plantilla",
                    use_container_width=True,
                ):
                    st.session_state["_rec_edit_id"] = rid
                    st.session_state.pop("_rec_del_id", None)
                    st.rerun()
                if b4.button(
                    "",
                    icon=":material/delete:",
                    type="secondary",
                    key=f"rec_del_btn_{rid}",
                    help="Borrar plantilla",
                    use_container_width=True,
                ):
                    st.session_state["_rec_del_id"] = rid
                    st.session_state.pop("_rec_edit_id", None)
                    st.rerun()

            if editing_rec_id == rid:
                st.divider()
                st.write("**Editar fijo mensual**")
                e_type = st.radio(
                    "Tipo",
                    ["gasto", "ingreso"],
                    index=0 if es_gasto else 1,
                    format_func=lambda x: "Gasto" if x == "gasto" else "Ingreso",
                    horizontal=True,
                    key=f"rec_e_type_{rid}",
                )
                ec1, ec2, ec3 = st.columns([2.2, 1.2, 1])
                e_desc = ec1.text_input("Concepto", value=desc, key=f"rec_e_desc_{rid}")
                e_amt = ec2.number_input(
                    "Importe (€)",
                    min_value=0.01,
                    value=max(0.01, _safe_float(tpl.get("amount"), 0.01)),
                    format="%0.2f",
                    key=f"rec_e_amt_{rid}",
                )
                e_day = ec3.number_input(
                    "Día del mes",
                    min_value=1,
                    max_value=31,
                    value=max(1, min(31, dia)),
                    step=1,
                    key=f"rec_e_day_{rid}",
                )
                e_cats = CATEGORIAS_GASTO if e_type == "gasto" else CATEGORIAS_INGRESO
                e_cat = _select_category_chips(
                    "Categoría",
                    e_cats,
                    key=f"rec_e_cat_{rid}_{e_type}",
                    default=cat if cat in e_cats else e_cats[0],
                )
                ea1, ea2 = st.columns([2, 1.5])
                acc_names = [""] + [
                    _safe_str(a.get("account_name")).strip()
                    for a in ahorros
                    if _safe_str(a.get("account_name")).strip()
                ]
                cur_acc_idx = acc_names.index(acc_txt) if acc_txt in acc_names else 0
                e_acc = ea1.selectbox(
                    "Cuenta habitual",
                    acc_names,
                    index=cur_acc_idx,
                    format_func=lambda x: x if x else "Sin cuenta asociada",
                    key=f"rec_e_acc_{rid}",
                )
                e_common = False
                if e_type == "gasto" and has_hh:
                    ea2.markdown("<div style='height:1.65rem;'></div>", unsafe_allow_html=True)
                    e_common = ea2.checkbox("Gasto común", value=bool(tpl.get("is_common")), key=f"rec_e_com_{rid}")

                eb1, eb2 = st.columns(2)
                if eb1.button(
                    "Guardar cambios",
                    type="primary",
                    icon=":material/save:",
                    use_container_width=True,
                    key=f"rec_e_save_{rid}",
                ):
                    try:
                        supabase.table("recurring_transactions").update({
                            "type": e_type,
                            "amount": round(_safe_float(e_amt, 0.0), 2),
                            "category": e_cat,
                            "description": _safe_str(e_desc).strip() or e_cat,
                            "day_of_month": int(e_day),
                            "account_name": e_acc or None,
                            "is_common": bool(e_common and e_type == "gasto" and has_hh),
                            "household_id": st.session_state.household_id if (e_common and e_type == "gasto" and has_hh) else None,
                        }).eq("id", rid).eq("user_id", my_id).execute()
                        _invalidate_cache("recurring")
                        st.session_state.pop("_rec_edit_id", None)
                        queue_notification("Plantilla actualizada.", level="success")
                        st.rerun()
                    except Exception:
                        st.error("No se pudo actualizar la plantilla.")
                if eb2.button(
                    "Cancelar",
                    type="secondary",
                    use_container_width=True,
                    key=f"rec_e_cancel_{rid}",
                ):
                    st.session_state.pop("_rec_edit_id", None)
                    st.rerun()

            if del_rec_id == rid:
                st.divider()
                st.warning(f"¿Seguro que quieres borrar la plantilla **{desc}**?")
                dc1, dc2 = st.columns(2)
                if dc1.button(
                    "Confirmar borrado",
                    type="primary",
                    icon=":material/delete:",
                    use_container_width=True,
                    key=f"rec_d_yes_{rid}",
                ):
                    try:
                        supabase.table("recurring_transactions").delete().eq("id", rid).eq("user_id", my_id).execute()
                        _invalidate_cache("recurring")
                        st.session_state.pop("_rec_del_id", None)
                        queue_notification("Plantilla eliminada.", level="success")
                        st.rerun()
                    except Exception:
                        st.error("No se pudo eliminar la plantilla.")
                if dc2.button(
                    "Cancelar",
                    type="secondary",
                    use_container_width=True,
                    key=f"rec_d_no_{rid}",
                ):
                    st.session_state.pop("_rec_del_id", None)
                    st.rerun()


# ---------------------------------------------------------------------------
# Vista 3: Ahorros (preservando Fase 2 + Fase 4)
# ---------------------------------------------------------------------------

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
        plot_bar_chart_es(filas_hist, "Mes", "Total (€)", COLOR_SALVIA, etiquetas_orden)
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


# ---------------------------------------------------------------------------
# Vista 4: Cuentas del Hogar (borrado atómico de tickets + historial liquid.)
# ---------------------------------------------------------------------------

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

    # Cálculo de deudas e historial de liquidaciones (una sola consulta)
    try:
        res_deudas = (
            supabase.table("transactions")
            .select("user_id, type, amount, category, description, created_at")
            .eq("household_id", hh_id)
            .in_("category", list(CATEGORIAS_TECNICAS))
            .execute()
        )
        rows_tecnicas = res_deudas.data or []
        deudas_netas = calcular_deudas_netas(rows_tecnicas, user_ids=u_ids)
        historial_liq = reconstruir_historial_liquidaciones(rows_tecnicas, miembros)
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

    # Historial de liquidaciones
    with st.expander(f"Historial de liquidaciones ({len(historial_liq)})", icon=":material/history:"):
        if not historial_liq:
            st.caption("Aún no se han registrado liquidaciones en este hogar.")
        else:
            liq_rows_html: list[str] = []
            for liq in historial_liq:
                liq_rows_html.append(
                    "".join([
                        '<div class="fg-tx-row">',
                        '<div class="fg-tx-main">',
                        f'<div class="fg-tx-desc">{esc_html(liq["from_name"])} pagó a {esc_html(liq["to_name"])}</div>',
                        f'<div class="fg-tx-meta">{esc_html(liq["fecha"])}</div>',
                        '</div>',
                        f'<div class="fg-tx-amount fg-tx-amount-in">{esc_html(format_eur(liq["amount"]))}</div>',
                        '</div>',
                    ])
                )
            st.markdown("".join(liq_rows_html), unsafe_allow_html=True)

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
        raw_common_rows = res_trans.data or []
        tickets = reconstruir_tickets_comunes(raw_common_rows)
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

        with st.expander("Ver y gestionar gastos comunes", expanded=False):
            confirm_ticket_key = st.session_state.get("_hh_del_ticket_key")
            ahorros_hh = _get_savings(my_id) if confirm_ticket_key else None

            for idx, data in enumerate(tickets):
                pagador_id = data["pagador"]
                pagador_nombre = miembros.get(pagador_id, "Antiguo miembro")
                fecha_corta = format_date_es(data["created_at"])
                cantidad = format_eur(data["total"])
                desc_txt = _safe_str(data.get("desc")).strip() or "Sin descripción"
                cat_txt = _safe_str(data.get("cat")).strip() or "Otros"
                ticket_sig = f"{data['created_at']}|{pagador_id}|{data.get('raw_desc', '')}"

                with st.container(border=True):
                    hc_main, hc_amt, hc_del = st.columns([4, 1.4, 0.7], vertical_alignment="center")
                    with hc_main:
                        st.markdown(
                            "".join([
                                f'<div class="fg-tx-desc">{esc_html(desc_txt)}</div>',
                                f'<div class="fg-tx-meta">{esc_html(fecha_corta)} · {esc_html(cat_txt)} · Pagó {esc_html(pagador_nombre)}</div>',
                            ]),
                            unsafe_allow_html=True,
                        )
                    with hc_amt:
                        st.markdown(
                            f'<div class="fg-tx-amount" style="text-align:right;">{esc_html(cantidad)}</div>',
                            unsafe_allow_html=True,
                        )
                    with hc_del:
                        if hc_del.button(
                            "",
                            icon=":material/delete:",
                            type="secondary",
                            key=f"hh_del_btn_{idx}",
                            help="Borrar gasto común completo",
                            use_container_width=True,
                        ):
                            st.session_state["_hh_del_ticket_key"] = ticket_sig
                            st.rerun()

                    if confirm_ticket_key == ticket_sig:
                        st.warning(
                            f"¿Seguro que quieres borrar el gasto común **{desc_txt}** ({cantidad})? "
                            "Se eliminarán todas las cuotas y deudas asociadas para todos los miembros."
                        )
                        refund_acc_id = _NO_ACCOUNT_VALUE
                        if pagador_id == my_id and ahorros_hh:
                            acc_ids, acc_labels = _account_selector_options(ahorros_hh)
                            acc_labels[_NO_ACCOUNT_VALUE] = "No ajustar saldo"
                            refund_acc_id = st.selectbox(
                                f"Devolver importe pagado a tu cuenta (+{cantidad})",
                                acc_ids,
                                index=0,
                                format_func=lambda x: acc_labels.get(x, "Cuenta"),
                                key=f"hh_del_acc_{idx}",
                            )
                        d1, d2 = st.columns(2)
                        if d1.button(
                            "Confirmar borrado completo",
                            type="primary",
                            icon=":material/delete:",
                            use_container_width=True,
                            key=f"hh_del_confirm_{idx}",
                        ):
                            row_ids = identificar_filas_ticket_comun(raw_common_rows, data)
                            if not row_ids:
                                st.error("No se encontraron los asientos exactos de este gasto común.")
                            else:
                                try:
                                    (
                                        supabase.table("transactions")
                                        .delete()
                                        .eq("household_id", hh_id)
                                        .in_("id", row_ids)
                                        .execute()
                                    )
                                    if pagador_id == my_id and refund_acc_id != _NO_ACCOUNT_VALUE:
                                        actualizar_ahorros(
                                            my_id,
                                            _safe_float(data.get("total"), 0.0),
                                            refund_acc_id,
                                            defer_notifications=True,
                                        )
                                    _invalidate_cache("shortcuts")
                                    st.session_state.pop("_hh_del_ticket_key", None)
                                    queue_notification(
                                        "Gasto común eliminado y deudas recalculadas.",
                                        level="success",
                                    )
                                    st.rerun()
                                except Exception:
                                    st.error("No se pudo eliminar el gasto común. Inténtalo de nuevo.")
                        if d2.button(
                            "Cancelar",
                            type="secondary",
                            use_container_width=True,
                            key=f"hh_del_cancel_{idx}",
                        ):
                            st.session_state.pop("_hh_del_ticket_key", None)
                            st.rerun()
    else:
        render_empty_state(
            "Sin gastos comunes",
            "No hay gastos compartidos registrados en este período.",
            "users",
        )
