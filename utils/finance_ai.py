from datetime import date, datetime
import json
import logging
import math
import re
import unicodedata

from google import genai

from utils.db import get_secret


_DIAS_SEMANA_ES = {
    0: "lunes",
    1: "martes",
    2: "miércoles",
    3: "jueves",
    4: "viernes",
    5: "sábado",
    6: "domingo",
}

_TIPO_GASTO_ALIASES = {
    "gasto",
    "expense",
    "pago",
    "compra",
    "cargo",
    "salida",
    "out",
    "debit",
}
_TIPO_INGRESO_ALIASES = {
    "ingreso",
    "income",
    "cobro",
    "nomina",
    "salario",
    "sueldo",
    "entrada",
    "abono",
    "devolucion",
    "reembolso",
    "in",
    "credit",
}

_CATEGORIA_SINONIMOS_GASTO = {
    "supermercado": "Comida",
    "super": "Comida",
    "mercadona": "Comida",
    "lidl": "Comida",
    "carrefour": "Comida",
    "aldi": "Comida",
    "dia": "Comida",
    "eroski": "Comida",
    "alcampo": "Comida",
    "restaurante": "Comida",
    "comida": "Comida",
    "cena": "Comida",
    "desayuno": "Comida",
    "cafe": "Comida",
    "cafeteria": "Comida",
    "panaderia": "Comida",
    "fruteria": "Comida",
    "carniceria": "Comida",
    "alimentacion": "Comida",
    "bar": "Comida",
    "alquiler": "Casa",
    "hipoteca": "Casa",
    "luz": "Casa",
    "electricidad": "Casa",
    "agua": "Casa",
    "gas": "Casa",
    "internet": "Casa",
    "wifi": "Casa",
    "fibra": "Casa",
    "telefono": "Casa",
    "hogar": "Casa",
    "vivienda": "Casa",
    "casa": "Casa",
    "limpieza": "Casa",
    "comunidad": "Casa",
    "muebles": "Casa",
    "ikea": "Casa",
    "ferreteria": "Casa",
    "gasolina": "Transporte",
    "diesel": "Transporte",
    "gasoil": "Transporte",
    "combustible": "Transporte",
    "metro": "Transporte",
    "bus": "Transporte",
    "autobus": "Transporte",
    "taxi": "Transporte",
    "uber": "Transporte",
    "cabify": "Transporte",
    "tren": "Transporte",
    "renfe": "Transporte",
    "ave": "Transporte",
    "parking": "Transporte",
    "aparcamiento": "Transporte",
    "peaje": "Transporte",
    "coche": "Transporte",
    "taller": "Transporte",
    "transporte": "Transporte",
    "farmacia": "Salud",
    "medico": "Salud",
    "dentista": "Salud",
    "fisio": "Salud",
    "fisioterapeuta": "Salud",
    "psicologo": "Salud",
    "salud": "Salud",
    "hospital": "Salud",
    "optica": "Salud",
    "gimnasio": "Salud",
    "gym": "Salud",
    "cine": "Ocio",
    "teatro": "Ocio",
    "concierto": "Ocio",
    "ocio": "Ocio",
    "viaje": "Ocio",
    "hotel": "Ocio",
    "netflix": "Ocio",
    "spotify": "Ocio",
    "suscripcion": "Ocio",
    "videojuego": "Ocio",
    "juego": "Ocio",
    "copa": "Ocio",
    "copas": "Ocio",
    "cerveza": "Ocio",
    "deporte": "Ocio",
}

_CATEGORIA_SINONIMOS_INGRESO = {
    "nomina": "Sueldo",
    "salario": "Sueldo",
    "sueldo": "Sueldo",
    "paga": "Sueldo",
    "mensualidad": "Sueldo",
    "reembolso": "Reembolso",
    "devolucion": "Reembolso",
    "bizum": "Reembolso",
    "regalo": "Regalo",
    "cumple": "Regalo",
    "cumpleanos": "Regalo",
    "inversion": "Inversiones",
    "inversiones": "Inversiones",
    "dividendo": "Inversiones",
    "dividendos": "Inversiones",
    "intereses": "Inversiones",
    "bolsa": "Inversiones",
    "fondo": "Inversiones",
    "extra": "Extra",
    "bonus": "Extra",
    "freelance": "Extra",
    "venta": "Extra",
    "wallapop": "Extra",
    "propina": "Extra",
}

_TRUTHY_STRINGS = {"true", "1", "si", "yes", "comun", "compartido", "hogar"}


def _normalize_text(value) -> str:
    text = "" if value is None else str(value).strip().lower()
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _parse_amount(raw) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if math.isnan(val) or math.isinf(val):
            return None
        return round(abs(val), 2) if val > 0 else None

    text = str(raw).strip()
    if not text:
        return None
    cleaned = re.sub(r"[^\d,.\-]", "", text)
    if not cleaned:
        return None

    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2:
            cleaned = f"{parts[0]}.{parts[1]}"
        else:
            cleaned = cleaned.replace(",", "")

    try:
        val = float(cleaned)
    except ValueError:
        return None
    if math.isnan(val) or math.isinf(val) or val <= 0:
        return None
    return round(val, 2)


def _parse_type(raw_type, raw_cat="", raw_desc="") -> str:
    norm = _normalize_text(raw_type)
    if norm in _TIPO_INGRESO_ALIASES:
        return "ingreso"
    if norm in _TIPO_GASTO_ALIASES:
        return "gasto"
    if "ingreso" in norm or "income" in norm or "nomina" in norm or "sueldo" in norm:
        return "ingreso"
    if "gasto" in norm or "expense" in norm:
        return "gasto"

    # Pista secundaria por categoría/descripción si el campo type vino vacío
    if not norm:
        hint = f"{_normalize_text(raw_cat)} {_normalize_text(raw_desc)}"
        if any(w in hint for w in ("nomina", "sueldo", "salario")):
            return "ingreso"
    return "gasto"


def _match_category(raw_cat, raw_desc: str, tx_type: str, allowed: list[str]) -> str:
    if not allowed:
        return "Otros"
    allowed_map = {_normalize_text(c): c for c in allowed}
    fallback = "Otros" if "Otros" in allowed else allowed[-1]
    sinonimos = (
        _CATEGORIA_SINONIMOS_INGRESO
        if tx_type == "ingreso"
        else _CATEGORIA_SINONIMOS_GASTO
    )

    cat_norm = _normalize_text(raw_cat)
    if cat_norm in allowed_map:
        return allowed_map[cat_norm]
    if cat_norm in sinonimos and sinonimos[cat_norm] in allowed:
        return sinonimos[cat_norm]
    for key, target in sinonimos.items():
        if key and key in cat_norm and target in allowed:
            return target

    desc_norm = _normalize_text(raw_desc)
    for norm_allowed, orig in allowed_map.items():
        if norm_allowed and norm_allowed != "otros" and norm_allowed in desc_norm:
            return orig
    for key, target in sinonimos.items():
        if key and re.search(rf"\b{re.escape(key)}\b", desc_norm) and target in allowed:
            return target

    return fallback


def _parse_iso_date(raw_date, default_date: date) -> str:
    if isinstance(raw_date, datetime):
        return raw_date.date().isoformat()
    if isinstance(raw_date, date):
        return raw_date.isoformat()
    if raw_date is None:
        return default_date.isoformat()

    text = str(raw_date).strip()
    if not text:
        return default_date.isoformat()

    # ISO YYYY-MM-DD (o con hora)
    iso_match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if iso_match:
        try:
            return date(
                int(iso_match.group(1)),
                int(iso_match.group(2)),
                int(iso_match.group(3)),
            ).isoformat()
        except ValueError:
            pass

    # Español DD/MM/YYYY o DD-MM-YYYY
    es_match = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})", text)
    if es_match:
        try:
            return date(
                int(es_match.group(3)),
                int(es_match.group(2)),
                int(es_match.group(1)),
            ).isoformat()
        except ValueError:
            pass

    return default_date.isoformat()


def _parse_is_common(raw_val, tx_type: str, allow_common: bool) -> bool:
    if tx_type != "gasto" or not allow_common:
        return False
    if isinstance(raw_val, bool):
        return raw_val
    if isinstance(raw_val, (int, float)):
        return raw_val != 0
    return _normalize_text(raw_val) in _TRUTHY_STRINGS


def _extract_json_payload(raw_text: str) -> str:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("La IA devolvió una respuesta vacía.")

    # Eliminar bloques markdown ```json ... ``` o ``` ... ```
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

    # Si ya empieza por [ o {, intentar extraer hasta su cierre correspondiente
    start_arr = text.find("[")
    start_obj = text.find("{")
    if start_arr == -1 and start_obj == -1:
        raise ValueError("No se encontró JSON válido en la respuesta de la IA.")

    if start_arr != -1 and (start_obj == -1 or start_arr < start_obj):
        end_arr = text.rfind("]")
        if end_arr > start_arr:
            return text[start_arr : end_arr + 1]
    if start_obj != -1:
        end_obj = text.rfind("}")
        if end_obj > start_obj:
            return text[start_obj : end_obj + 1]

    return text


def parse_ai_transactions_json(
    raw_text: str,
    gasto_categories: list[str],
    ingreso_categories: list[str],
    today: date | None = None,
    allow_common: bool = True,
) -> list[dict]:
    """Parsea y normaliza la respuesta JSON estructurada de Gemini a una lista segura de movimientos."""
    ref_today = today or date.today()
    payload = _extract_json_payload(raw_text)

    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ValueError("No se pudo interpretar el formato JSON devuelto por la IA.") from exc

    if isinstance(parsed, dict):
        items = None
        for key in ("transactions", "movimientos", "items"):
            if isinstance(parsed.get(key), list):
                items = parsed[key]
                break
        if items is None:
            items = [parsed]
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise ValueError("La respuesta de la IA no contiene una lista de movimientos válida.")

    resultados: list[dict] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue

        amount = _parse_amount(entry.get("amount"))
        if amount is None or amount <= 0:
            continue

        raw_cat = entry.get("category", "")
        raw_desc = entry.get("description", "")
        tx_type = _parse_type(entry.get("type"), raw_cat, raw_desc)
        allowed = ingreso_categories if tx_type == "ingreso" else gasto_categories
        category = _match_category(raw_cat, str(raw_desc or ""), tx_type, allowed)
        description = str(raw_desc or "").strip() or category
        iso_date = _parse_iso_date(entry.get("date"), ref_today)
        is_common = _parse_is_common(entry.get("is_common"), tx_type, allow_common)

        resultados.append({
            "type": tx_type,
            "amount": amount,
            "category": category,
            "description": description,
            "date": iso_date,
            "is_common": is_common,
        })

    if not resultados:
        raise ValueError("No se detectó ningún movimiento con un importe válido.")

    return resultados


def analyze_text_with_gemini(
    text: str,
    gasto_categories: list[str],
    ingreso_categories: list[str],
    allow_common: bool = True,
    today: date | None = None,
) -> tuple[list[dict] | None, str | None]:
    """Analiza texto libre en español con Gemini y devuelve (movimientos, error)."""
    user_text = (text or "").strip()
    if not user_text:
        return None, "Escribe al menos un movimiento para analizar."

    api_key = get_secret("GEMINI_API_KEY")
    if not api_key:
        return (
            None,
            "Falta configurar GEMINI_API_KEY (en variables de entorno o en .streamlit/secrets.toml).",
        )

    ref_today = today or date.today()
    dia_semana = _DIAS_SEMANA_ES.get(ref_today.weekday(), "")
    model_name = get_secret("GEMINI_MODEL", "gemini-3.5-flash-lite")

    gasto_cats_str = ", ".join(gasto_categories)
    ingreso_cats_str = ", ".join(ingreso_categories)
    common_rule = (
        'Si menciona "común", "compartido", "del piso", "entre los dos", "a medias" o "hogar" en un gasto, pon "is_common": true.'
        if allow_common
        else 'El usuario no tiene hogar activo, así que pon siempre "is_common": false.'
    )

    prompt = f"""
Convierte el siguiente texto en español en una lista JSON estructurada de movimientos financieros.
Fecha de referencia (hoy): {ref_today.isoformat()} ({dia_semana}).
Resuelve fechas relativas como "hoy", "ayer", "anteayer" o días de la semana respecto a {ref_today.isoformat()}.

Reglas estrictas:
- Devuelve EXCLUSIVAMENTE un array JSON válido, sin explicaciones ni texto extra.
- Cada objeto debe tener exactamente estas claves:
  - "type": "gasto" o "ingreso"
  - "amount": número decimal positivo con punto (ej: 38.5)
  - "category": si type es "gasto" elige una de [{gasto_cats_str}]; si type es "ingreso" elige una de [{ingreso_cats_str}].
  - "description": concepto corto y limpio en español (ej: "Mercadona", "Nómina", "Metro").
  - "date": fecha en formato YYYY-MM-DD (si no se indica fecha, usa {ref_today.isoformat()}).
  - "is_common": booleano. {common_rule} En ingresos siempre false.
- Si el texto tiene varias líneas o varios movimientos separados, devuelve un objeto por cada uno.

Texto del usuario:
{user_text}
""".strip()

    try:
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
        )
        raw = (getattr(response, "text", None) or "").strip()
        items = parse_ai_transactions_json(
            raw,
            gasto_categories=gasto_categories,
            ingreso_categories=ingreso_categories,
            today=ref_today,
            allow_common=allow_common,
        )
        return items, None
    except ValueError as exc:
        logging.exception(
            "Error interpretando la respuesta de Gemini en Finanzas (modelo=%s)",
            model_name,
        )
        return None, str(exc)
    except Exception as exc:
        logging.exception(
            "Error llamando a Gemini en entrada rápida de Finanzas (modelo=%s)",
            model_name,
        )
        err_msg = str(exc).lower()
        if "429" in err_msg or "quota exceeded" in err_msg or "resource_exhausted" in err_msg:
            return (
                None,
                "Límite de consultas gratuitas alcanzado. Espera un minuto y vuelve a intentarlo.",
            )
        if "401" in err_msg or "403" in err_msg or "api_key" in err_msg or "api key" in err_msg:
            return None, "La clave de IA no es válida o no tiene permisos. Revisa GEMINI_API_KEY."
        if "404" in err_msg or "not_found" in err_msg or "not found" in err_msg:
            return None, "El modelo de IA configurado no está disponible. Revisa GEMINI_MODEL."
        return None, "No se pudo conectar con la IA en este momento. Inténtalo de nuevo más tarde."
