from datetime import date
import io
import json
import logging
import random
import re
import unicodedata

import docx
from google import genai
import streamlit as st

from utils.db import get_secret, get_supabase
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

DIAS_SEMANA = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
dias_semana = DIAS_SEMANA
MEAL_TYPES = ["Comida", "Cena"]

RECIPE_CATEGORIES = ("comida", "cena", "ambas")
RECIPE_CATEGORY_LABELS = {
    "comida": "Comida",
    "cena": "Cena",
    "ambas": "Ambas",
}
RECIPE_CATEGORY_LABEL_TO_DB = {
    "Comida": "comida",
    "Cena": "cena",
    "Ambas": "ambas",
}
RECIPE_CATEGORY_TONES = {
    "comida": "accent",
    "cena": "warning",
    "ambas": "positive",
}

SUPERMARKET_SECTIONS = [
    "Frutas y Verduras",
    "Carnicería y Pescadería",
    "Lácteos y Huevos",
    "Panadería",
    "Despensa",
    "Congelados",
    "Bebidas",
    "Limpieza y Hogar",
    "Otros",
]

VISTAS_COMIDAS = [
    ":material/calendar_month: Menú semanal",
    ":material/shopping_cart: Lista de la compra",
    ":material/menu_book: Recetario",
]

SCOPE_OPTIONS = [
    ":material/home: Hogar",
    ":material/person: Personal",
]

_EMPTY_QTY_VALUES = {"null", "none", "n/a", "na", "-", "—", ""}


# ---------------------------------------------------------------------------
# Lógica pura (testeable sin Supabase ni sesión de Streamlit)
# ---------------------------------------------------------------------------

def normalize_text(value) -> str:
    """Normaliza texto: minúsculas, sin tildes y con espacios colapsados."""
    text = "" if value is None else str(value).strip().lower()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", text).strip()


def normalize_supermarket_section(raw_section) -> str:
    """Mapea cualquier nombre o alias de sección a una de las 9 secciones canónicas."""
    norm = normalize_text(raw_section)
    if not norm:
        return "Otros"

    for canonical in SUPERMARKET_SECTIONS:
        if norm == normalize_text(canonical):
            return canonical

    # Comprobar Congelados antes que Despensa para no confundir "Despensa/Congelados"
    if any(k in norm for k in ("congel", "helad")):
        return "Congelados"
    if any(k in norm for k in ("fruta", "verdur", "fruteria", "hortaliz", "ensalad")):
        return "Frutas y Verduras"
    if any(k in norm for k in ("carn", "pescad", "marisc", "charcut", "embutid", "pollo", "ave")):
        return "Carnicería y Pescadería"
    if any(k in norm for k in ("lacte", "huevo", "leche", "queso", "yogur")):
        return "Lácteos y Huevos"
    if any(k in norm for k in ("panad", "boller", "pastel")) or re.search(r"\bpan\b", norm):
        return "Panadería"
    if any(k in norm for k in ("bebid", "zumo", "refresc", "cervez", "vino", "agua", "cafe", "infusion")):
        return "Bebidas"
    if any(k in norm for k in ("limpiez", "hogar", "droguer", "higiene", "deterg", "papel higien")):
        return "Limpieza y Hogar"
    if any(
        k in norm
        for k in (
            "despens",
            "arroz",
            "pasta",
            "legumbr",
            "conserv",
            "especi",
            "aceit",
            "salsa",
            "harin",
            "azucar",
            "cereal",
            "seco",
        )
    ):
        return "Despensa"

    return "Otros"


def _clean_quantity(raw_qty) -> str | None:
    if raw_qty is None or isinstance(raw_qty, bool):
        return None
    text = re.sub(r"\s+", " ", str(raw_qty).strip())
    if text.lower() in _EMPTY_QTY_VALUES:
        return None
    return text


def extract_json_payload(raw_text: str) -> str:
    """Extrae el bloque JSON (array u objeto) de una respuesta de texto o markdown."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("La IA devolvió una respuesta vacía.")

    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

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


def parse_shopping_list_json(raw_text: str) -> list[dict]:
    """Parsea, sanea y deduplica la lista JSON estructurada devuelta por Gemini."""
    payload = extract_json_payload(raw_text)
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ValueError("No se pudo interpretar el formato JSON devuelto por la IA.") from exc

    if isinstance(parsed, dict):
        items = None
        for key in ("items", "shopping_list", "lista", "productos", "ingredients"):
            if isinstance(parsed.get(key), list):
                items = parsed[key]
                break
        if items is None:
            items = [parsed]
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise ValueError("La respuesta de la IA no contiene una lista de productos válida.")

    results: list[dict] = []
    seen_index: dict[str, int] = {}

    for entry in items:
        if not isinstance(entry, dict):
            continue

        raw_name = (
            entry.get("item_name")
            if entry.get("item_name") is not None
            else entry.get("name")
            if entry.get("name") is not None
            else entry.get("item")
            if entry.get("item") is not None
            else entry.get("producto")
        )
        item_name = re.sub(r"\s+", " ", str(raw_name or "").strip())
        if not item_name:
            continue

        raw_qty = (
            entry.get("quantity")
            if "quantity" in entry
            else entry.get("cantidad")
            if "cantidad" in entry
            else entry.get("qty")
        )
        quantity = _clean_quantity(raw_qty)

        raw_section = (
            entry.get("section")
            if "section" in entry
            else entry.get("seccion")
            if "seccion" in entry
            else entry.get("categoria")
            if "categoria" in entry
            else entry.get("pasillo")
        )
        section = normalize_supermarket_section(raw_section)

        norm_name = normalize_text(item_name)
        if norm_name in seen_index:
            existing_idx = seen_index[norm_name]
            if not results[existing_idx]["quantity"] and quantity:
                results[existing_idx]["quantity"] = quantity
            if results[existing_idx]["section"] == "Otros" and section != "Otros":
                results[existing_idx]["section"] = section
            continue

        seen_index[norm_name] = len(results)
        results.append({
            "item_name": item_name,
            "quantity": quantity,
            "section": section,
        })

    if not results:
        raise ValueError("La IA no devolvió ningún producto válido para la lista.")

    return results


def deduplicate_items_against_existing(
    new_items: list[dict],
    existing_items: list[dict],
) -> tuple[list[dict], int]:
    """Filtra artículos nuevos que ya existan en la lista actual (ignorando tildes/mayúsculas)."""
    seen = {
        normalize_text(row.get("item_name"))
        for row in (existing_items or [])
        if normalize_text(row.get("item_name"))
    }
    to_insert: list[dict] = []
    skipped = 0

    for item in (new_items or []):
        name_norm = normalize_text(item.get("item_name"))
        if not name_norm:
            continue
        if name_norm in seen:
            skipped += 1
            continue
        seen.add(name_norm)
        to_insert.append({
            "item_name": str(item.get("item_name") or "").strip(),
            "quantity": _clean_quantity(item.get("quantity")),
            "section": normalize_supermarket_section(item.get("section")),
        })

    return to_insert, skipped


def match_menu_with_recipes(
    menu_map: dict[str, str],
    recipes: list[dict],
) -> list[dict]:
    """Recoge platos únicos del menú y los cruza con ingredientes del recetario."""
    recipe_entries: list[tuple[str, dict]] = []
    for recipe in (recipes or []):
        r_name_norm = normalize_text(recipe.get("name"))
        if r_name_norm:
            recipe_entries.append((r_name_norm, recipe))

    exact_map = {r_norm: rec for r_norm, rec in recipe_entries}
    matched_list: list[dict] = []
    seen_dishes: set[str] = set()

    for dia in DIAS_SEMANA:
        for tipo in MEAL_TYPES:
            dish_raw = re.sub(r"\s+", " ", str((menu_map or {}).get(f"{dia}_{tipo}") or "").strip())
            if not dish_raw:
                continue
            dish_norm = normalize_text(dish_raw)
            if not dish_norm or dish_norm in seen_dishes:
                continue
            seen_dishes.add(dish_norm)

            best_recipe = exact_map.get(dish_norm)
            if best_recipe is None:
                best_len = 0
                for r_norm, rec in recipe_entries:
                    if len(r_norm) < 4:
                        continue
                    if re.search(rf"\b{re.escape(r_norm)}\b", dish_norm) and len(r_norm) > best_len:
                        best_recipe = rec
                        best_len = len(r_norm)

            ingredients = None
            matched_name = None
            if best_recipe is not None:
                matched_name = str(best_recipe.get("name") or "").strip() or None
                raw_ing = str(best_recipe.get("ingredients") or "").strip()
                if raw_ing:
                    ingredients = raw_ing

            matched_list.append({
                "dish": dish_raw,
                "matched_recipe": matched_name,
                "ingredients": ingredients,
            })

    return matched_list


def build_shopping_list_prompt(matched_dishes: list[dict]) -> str:
    """Construye el prompt estructurado para Gemini combinando menú e ingredientes del recetario."""
    sections_list = ", ".join(f'"{s}"' for s in SUPERMARKET_SECTIONS)
    lines: list[str] = []
    for entry in matched_dishes:
        dish = str(entry.get("dish") or "").strip()
        if not dish:
            continue
        ingredients = str(entry.get("ingredients") or "").strip()
        if ingredients:
            clean_ing = "; ".join(
                part.strip(" -•*\t")
                for part in re.split(r"[\r\n]+", ingredients)
                if part.strip(" -•*\t")
            )
            lines.append(f"- {dish} (ingredientes guardados: {clean_ing})")
        else:
            lines.append(f"- {dish}")

    menu_block = "\n".join(lines)
    return f"""
A partir del siguiente menú semanal, genera la lista de la compra unificada en español.
Si un plato incluye ingredientes guardados del recetario, utilízalos prioritariamente y suma cantidades si se repiten ingredientes entre varios platos.
Para los platos sin ingredientes guardados, deduce los ingredientes habituales en cocina casera española.

Reglas estrictas de salida:
- Devuelve EXCLUSIVAMENTE un array JSON válido, sin markdown ni explicaciones extra.
- Cada objeto debe tener exactamente estas 3 claves:
  - "item_name": nombre limpio del producto en español (sin duplicados).
  - "quantity": cantidad aproximada legible (ej. "1 kg", "4 uds", "500 ml") o null si no aplica.
  - "section": una EXACTAMENTE de las siguientes secciones: [{sections_list}].
- No incluyas sal, agua del grifo ni básicos obvios salvo que aparezcan expresamente en ingredientes guardados.

Platos del menú:
{menu_block}
""".strip()


def suggest_empty_menu_slots(
    menu_map: dict[str, str],
    recipes: list[dict],
    rng: random.Random | None = None,
) -> tuple[dict[str, str], int]:
    """Rellena solo las casillas vacías con recetas compatibles sin pisar platos existentes."""
    result = dict(menu_map or {})
    generator = rng or random.Random()

    valid_recipes = [
        r for r in (recipes or []) if str(r.get("name") or "").strip()
    ]
    if not valid_recipes:
        return result, 0

    used_names: set[str] = set()
    for dia in DIAS_SEMANA:
        for tipo in MEAL_TYPES:
            key = f"{dia}_{tipo}"
            existing = str(result.get(key) or "").strip()
            if existing:
                used_names.add(normalize_text(existing))

    eligible_by_type: dict[str, list[dict]] = {}
    for tipo in MEAL_TYPES:
        allowed_cats = ("comida", "ambas") if tipo == "Comida" else ("cena", "ambas")
        favs = [
            r for r in valid_recipes
            if str(r.get("meal_category") or "ambas").lower() in allowed_cats
            and bool(r.get("is_favorite"))
        ]
        others = [
            r for r in valid_recipes
            if str(r.get("meal_category") or "ambas").lower() in allowed_cats
            and not bool(r.get("is_favorite"))
        ]
        generator.shuffle(favs)
        generator.shuffle(others)
        eligible_by_type[tipo] = favs + others

    filled = 0
    cycle_index = {"Comida": 0, "Cena": 0}

    for dia in DIAS_SEMANA:
        for tipo in MEAL_TYPES:
            key = f"{dia}_{tipo}"
            if str(result.get(key) or "").strip():
                continue

            pool = eligible_by_type[tipo]
            if not pool:
                continue

            chosen_name = None
            for rec in pool:
                cand_name = str(rec.get("name") or "").strip()
                if normalize_text(cand_name) not in used_names:
                    chosen_name = cand_name
                    break

            if chosen_name is None:
                rec = pool[cycle_index[tipo] % len(pool)]
                cycle_index[tipo] += 1
                chosen_name = str(rec.get("name") or "").strip()

            result[key] = chosen_name
            used_names.add(normalize_text(chosen_name))
            filled += 1

    return result, filled


def group_shopping_items_by_section(items: list[dict]) -> list[tuple[str, list[dict]]]:
    """Agrupa artículos por sección canónica del súper y los ordena alfabéticamente."""
    buckets: dict[str, list[dict]] = {sec: [] for sec in SUPERMARKET_SECTIONS}
    for item in (items or []):
        sec = normalize_supermarket_section(item.get("section"))
        buckets[sec].append(item)

    grouped: list[tuple[str, list[dict]]] = []
    for sec in SUPERMARKET_SECTIONS:
        rows = buckets[sec]
        if not rows:
            continue
        rows_sorted = sorted(rows, key=lambda r: normalize_text(r.get("item_name")))
        grouped.append((sec, rows_sorted))
    return grouped


def generate_shopping_word_document(
    pending_items: list[dict],
    scope_label: str = "Hogar",
) -> bytes:
    """Genera un archivo Word (.docx) en memoria ordenado por secciones del supermercado."""
    doc = docx.Document()
    doc.add_heading("Lista de la Compra", level=0)

    total = len(pending_items or [])
    today_str = date.today().strftime("%d/%m/%Y")
    producto_txt = "1 producto pendiente" if total == 1 else f"{total} productos pendientes"
    doc.add_paragraph(f"Ámbito: {scope_label}  ·  Fecha: {today_str}  ·  {producto_txt}")

    grouped = group_shopping_items_by_section(pending_items)
    if not grouped:
        doc.add_paragraph("No hay productos pendientes en la lista.")
    else:
        for section_name, section_items in grouped:
            doc.add_heading(section_name, level=2)
            for item in section_items:
                name = str(item.get("item_name") or "").strip()
                qty = _clean_quantity(item.get("quantity"))
                line = f"{name} — {qty}" if qty else name
                doc.add_paragraph(line, style="List Bullet")

    bio = io.BytesIO()
    doc.save(bio)
    return bio.getvalue()


# ---------------------------------------------------------------------------
# Integración con Gemini (SDK moderno google-genai)
# ---------------------------------------------------------------------------

def generate_shopping_list_with_gemini(
    menu_map: dict[str, str],
    recipes: list[dict],
) -> tuple[list[dict] | None, int, str | None]:
    """Genera la lista estructurada con Gemini. Devuelve (items, recetas_cruzadas, error)."""
    api_key = get_secret("GEMINI_API_KEY")
    if not api_key:
        return (
            None,
            0,
            "Falta configurar GEMINI_API_KEY (en variables de entorno o en .streamlit/secrets.toml).",
        )

    matched_dishes = match_menu_with_recipes(menu_map, recipes)
    if not matched_dishes:
        return None, 0, "El menú está vacío. Añade al menos un plato antes de generar la lista."

    matched_count = sum(1 for entry in matched_dishes if entry.get("ingredients"))
    model_name = get_secret("GEMINI_MODEL", "gemini-3.5-flash-lite")
    prompt = build_shopping_list_prompt(matched_dishes)

    try:
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
        )
        raw_text = (getattr(response, "text", None) or "").strip()
        items = parse_shopping_list_json(raw_text)
        return items, matched_count, None
    except ValueError as exc:
        logging.exception(
            "Error interpretando la respuesta de Gemini en lista de la compra (modelo=%s)",
            model_name,
        )
        return None, matched_count, str(exc)
    except Exception as exc:
        logging.exception(
            "Error llamando a Gemini al generar la lista de la compra (modelo=%s)",
            model_name,
        )
        err_msg = str(exc).lower()
        if "429" in err_msg or "quota" in err_msg or "resource_exhausted" in err_msg:
            return (
                None,
                matched_count,
                "Límite de consultas gratuitas alcanzado. Espera un minuto y vuelve a intentarlo.",
            )
        if "401" in err_msg or "403" in err_msg or "api_key" in err_msg or "api key" in err_msg:
            return (
                None,
                matched_count,
                "La clave de IA no es válida o no tiene permisos. Revisa GEMINI_API_KEY.",
            )
        if "404" in err_msg or "not_found" in err_msg or "not found" in err_msg:
            return (
                None,
                matched_count,
                "El modelo de IA configurado no está disponible. Revisa GEMINI_MODEL.",
            )
        return (
            None,
            matched_count,
            "No se pudo conectar con la IA en este momento. Inténtalo de nuevo más tarde.",
        )


# ---------------------------------------------------------------------------
# Helpers de ámbito y acceso a datos en Supabase
# ---------------------------------------------------------------------------

def _has_household() -> tuple[bool, str | None]:
    hh_id = st.session_state.get("household_id")
    if hh_id and hh_id != "personal":
        return True, str(hh_id)
    return False, None


def _apply_scope_filter(query, user_id: str, household_id: str | None, is_common: bool):
    if is_common and household_id:
        return query.eq("household_id", household_id).eq("is_common", True)
    return query.eq("user_id", user_id).eq("is_common", False)


def _fetch_weekly_menu(supabase, target_id: str) -> dict[str, str] | None:
    try:
        res = (
            supabase.table("weekly_meals")
            .select("day_of_week, meal_type, dish_name")
            .eq("household_id", target_id)
            .execute()
        )
        return {
            f"{m['day_of_week']}_{m['meal_type']}": str(m.get("dish_name") or "")
            for m in (res.data or [])
        }
    except Exception:
        return None


def _fetch_recipes(
    supabase,
    user_id: str,
    household_id: str | None,
    is_common: bool,
) -> list[dict] | None:
    try:
        query = supabase.table("recipes").select("*")
        query = _apply_scope_filter(query, user_id, household_id, is_common)
        res = query.order("is_favorite", desc=True).order("name", desc=False).execute()
        return res.data or []
    except Exception:
        return None


def _fetch_shopping_items(
    supabase,
    user_id: str,
    household_id: str | None,
    is_common: bool,
) -> list[dict] | None:
    try:
        query = supabase.table("shopping_list_items").select("*")
        query = _apply_scope_filter(query, user_id, household_id, is_common)
        res = query.order("created_at", desc=False).execute()
        return res.data or []
    except Exception:
        return None


def _preview_ingredients(raw_ingredients: str | None, max_lines: int = 3, max_chars: int = 140) -> str:
    if not raw_ingredients:
        return ""
    lines = [ln.strip(" -•*\t") for ln in str(raw_ingredients).splitlines() if ln.strip(" -•*\t")]
    if not lines:
        return ""
    summary = " · ".join(lines[:max_lines])
    if len(lines) > max_lines:
        summary = f"{summary} (+{len(lines) - max_lines})"
    if len(summary) > max_chars:
        summary = f"{summary[: max_chars - 3]}..."
    return summary


# ---------------------------------------------------------------------------
# Diálogos modales (@st.dialog)
# ---------------------------------------------------------------------------

@st.dialog("Lista de la compra generada")
def _dialog_ai_shopping_preview(
    supabase,
    user_id: str,
    household_id: str | None,
    is_common: bool,
    scope_key: str,
    scope_label: str,
) -> None:
    items = st.session_state.get(f"_meals_ai_items_{scope_key}") or []
    matched_count = int(st.session_state.get(f"_meals_ai_matched_{scope_key}") or 0)

    if not items:
        st.info("No hay artículos pendientes de revisar.")
        return

    recetas_txt = (
        f" · {matched_count} receta cruzada con tus ingredientes"
        if matched_count == 1
        else f" · {matched_count} recetas cruzadas con tus ingredientes"
        if matched_count > 1
        else ""
    )
    st.caption(
        f"{len(items)} productos detectados para {scope_label}{recetas_txt}."
    )

    grouped = group_shopping_items_by_section(items)
    with st.container(height=320, border=True):
        for sec_name, sec_items in grouped:
            rows_html = []
            for row in sec_items:
                qty = _clean_quantity(row.get("quantity"))
                qty_html = (
                    f' <span style="color:#6F685F;font-weight:400;">— {esc_html(qty)}</span>'
                    if qty
                    else ""
                )
                rows_html.append(
                    f'<div style="padding:0.2rem 0;font-size:0.9rem;color:#26231F;">'
                    f'{esc_html(row.get("item_name"))}{qty_html}'
                    f'</div>'
                )
            st.markdown(
                "".join([
                    '<div class="fg-task-section-head" style="margin-top:0.45rem;">',
                    f'<span>{esc_html(sec_name)}</span>',
                    render_badge(str(len(sec_items)), "neutral"),
                    '</div>',
                    "".join(rows_html),
                ]),
                unsafe_allow_html=True,
            )

    col_add, col_rep = st.columns(2)
    with col_add:
        if st.button(
            "Añadir a la lista actual",
            type="primary",
            icon=":material/add_shopping_cart:",
            use_container_width=True,
            key=f"ai_prev_add_{scope_key}",
        ):
            existing = _fetch_shopping_items(supabase, user_id, household_id, is_common)
            if existing is None:
                st.error("No se pudo consultar la lista actual. Inténtalo de nuevo.")
                return
            to_insert, skipped = deduplicate_items_against_existing(items, existing)
            if not to_insert:
                st.session_state.pop(f"_meals_ai_items_{scope_key}", None)
                st.session_state.pop(f"_meals_ai_matched_{scope_key}", None)
                queue_notification("Todos los productos ya estaban en tu lista.", level="info")
                st.rerun()
            payload = [
                {
                    "user_id": user_id,
                    "household_id": household_id if (is_common and household_id) else None,
                    "is_common": bool(is_common and household_id),
                    "item_name": row["item_name"],
                    "quantity": row["quantity"],
                    "section": row["section"],
                    "is_checked": False,
                }
                for row in to_insert
            ]
            try:
                supabase.table("shopping_list_items").insert(payload).execute()
                st.session_state.pop(f"_meals_ai_items_{scope_key}", None)
                st.session_state.pop(f"_meals_ai_matched_{scope_key}", None)
                msg = f"Se añadieron {len(to_insert)} productos a la lista."
                if skipped:
                    msg += f" ({skipped} duplicados omitidos)"
                queue_notification(msg, level="success")
                st.rerun()
            except Exception:
                st.error("No se pudieron guardar los productos en la lista. Inténtalo de nuevo.")

    with col_rep:
        if st.button(
            "Reemplazar lista actual",
            type="secondary",
            icon=":material/sync:",
            use_container_width=True,
            key=f"ai_prev_rep_{scope_key}",
        ):
            try:
                del_q = supabase.table("shopping_list_items").delete()
                del_q = _apply_scope_filter(del_q, user_id, household_id, is_common)
                del_q.execute()
                payload = [
                    {
                        "user_id": user_id,
                        "household_id": household_id if (is_common and household_id) else None,
                        "is_common": bool(is_common and household_id),
                        "item_name": row["item_name"],
                        "quantity": row["quantity"],
                        "section": row["section"],
                        "is_checked": False,
                    }
                    for row in items
                ]
                supabase.table("shopping_list_items").insert(payload).execute()
                st.session_state.pop(f"_meals_ai_items_{scope_key}", None)
                st.session_state.pop(f"_meals_ai_matched_{scope_key}", None)
                queue_notification(
                    f"Lista reemplazada con {len(payload)} productos.",
                    level="success",
                )
                st.rerun()
            except Exception:
                st.error("No se pudo reemplazar la lista. Inténtalo de nuevo.")

    if st.button(
        "Descartar sugerencia",
        type="secondary",
        use_container_width=True,
        key=f"ai_prev_discard_{scope_key}",
    ):
        st.session_state.pop(f"_meals_ai_items_{scope_key}", None)
        st.session_state.pop(f"_meals_ai_matched_{scope_key}", None)
        st.rerun()


def _category_picker(label: str, default_label: str, key: str) -> str:
    options = ["Comida", "Cena", "Ambas"]
    if hasattr(st, "pills"):
        sel = st.pills(
            label,
            options,
            selection_mode="single",
            default=default_label,
            key=key,
        )
        return sel if sel in options else default_label
    idx = options.index(default_label) if default_label in options else 2
    return st.radio(label, options, index=idx, horizontal=True, key=key)


@st.dialog("Nueva receta")
def _dialog_new_recipe(
    supabase,
    user_id: str,
    household_id: str | None,
    has_hh: bool,
    default_is_common: bool,
) -> None:
    with st.form("dlg_new_recipe_form", border=False):
        name = st.text_input("Nombre de la receta", placeholder="Ej. Lentejas estofadas")
        cat_label = _category_picker("Categoría", "Ambas", key="dlg_new_rec_cat")

        c_time, c_fav = st.columns(2, vertical_alignment="center")
        with c_time:
            prep_time = st.number_input(
                "Tiempo de preparación (min)",
                min_value=0,
                max_value=1440,
                value=0,
                step=5,
                help="Deja 0 si no quieres indicar duración.",
            )
        with c_fav:
            is_fav = st.toggle("Marcar como favorita", value=False)

        rec_is_common = False
        if has_hh:
            scope_choice = st.radio(
                "Ámbito",
                ["Hogar", "Personal"],
                index=0 if default_is_common else 1,
                horizontal=True,
                key="dlg_new_rec_scope",
            )
            rec_is_common = scope_choice == "Hogar"

        ingredients = st.text_area(
            "Ingredientes (uno por línea)",
            placeholder="300 g lentejas pardinas\n2 zanahorias\n1 cebolla\n1 patata",
            height=110,
        )
        notes = st.text_area(
            "Notas o preparación",
            placeholder="Opcional: pasos clave, trucos o acompañamiento...",
            height=90,
        )

        if st.form_submit_button(
            "Guardar receta",
            type="primary",
            icon=":material/save:",
            use_container_width=True,
        ):
            clean_name = (name or "").strip()
            if not clean_name:
                st.warning("Escribe un nombre para la receta.")
                return
            payload = {
                "user_id": user_id,
                "household_id": household_id if (rec_is_common and has_hh) else None,
                "is_common": bool(rec_is_common and has_hh),
                "name": clean_name,
                "meal_category": RECIPE_CATEGORY_LABEL_TO_DB.get(cat_label, "ambas"),
                "prep_time_min": int(prep_time) if prep_time and prep_time > 0 else None,
                "ingredients": (ingredients or "").strip() or None,
                "notes": (notes or "").strip() or None,
                "is_favorite": bool(is_fav),
            }
            try:
                supabase.table("recipes").insert(payload).execute()
                queue_notification(f"Receta «{clean_name}» guardada.", level="success")
                st.rerun()
            except Exception:
                st.error("No se pudo guardar la receta. Revisa tu conexión e inténtalo de nuevo.")


@st.dialog("Editar receta")
def _dialog_edit_recipe(
    supabase,
    recipe: dict,
    household_id: str | None,
    has_hh: bool,
) -> None:
    rec_id = recipe.get("id")
    cur_cat_db = str(recipe.get("meal_category") or "ambas").lower()
    cur_cat_label = RECIPE_CATEGORY_LABELS.get(cur_cat_db, "Ambas")
    cur_time = int(recipe.get("prep_time_min") or 0)

    with st.form(f"dlg_edit_recipe_form_{rec_id}", border=False):
        name = st.text_input("Nombre de la receta", value=str(recipe.get("name") or ""))
        cat_label = _category_picker(
            "Categoría",
            cur_cat_label,
            key=f"dlg_edit_rec_cat_{rec_id}",
        )

        c_time, c_fav = st.columns(2, vertical_alignment="center")
        with c_time:
            prep_time = st.number_input(
                "Tiempo de preparación (min)",
                min_value=0,
                max_value=1440,
                value=max(0, cur_time),
                step=5,
                help="Deja 0 si no quieres indicar duración.",
            )
        with c_fav:
            is_fav = st.toggle("Marcar como favorita", value=bool(recipe.get("is_favorite")))

        rec_is_common = bool(recipe.get("is_common"))
        if has_hh:
            scope_choice = st.radio(
                "Ámbito",
                ["Hogar", "Personal"],
                index=0 if rec_is_common else 1,
                horizontal=True,
                key=f"dlg_edit_rec_scope_{rec_id}",
            )
            rec_is_common = scope_choice == "Hogar"

        ingredients = st.text_area(
            "Ingredientes (uno por línea)",
            value=str(recipe.get("ingredients") or ""),
            height=110,
        )
        notes = st.text_area(
            "Notas o preparación",
            value=str(recipe.get("notes") or ""),
            height=90,
        )

        if st.form_submit_button(
            "Guardar cambios",
            type="primary",
            icon=":material/save:",
            use_container_width=True,
        ):
            clean_name = (name or "").strip()
            if not clean_name:
                st.warning("El nombre de la receta no puede estar vacío.")
                return
            payload = {
                "household_id": household_id if (rec_is_common and has_hh) else None,
                "is_common": bool(rec_is_common and has_hh),
                "name": clean_name,
                "meal_category": RECIPE_CATEGORY_LABEL_TO_DB.get(cat_label, "ambas"),
                "prep_time_min": int(prep_time) if prep_time and prep_time > 0 else None,
                "ingredients": (ingredients or "").strip() or None,
                "notes": (notes or "").strip() or None,
                "is_favorite": bool(is_fav),
            }
            try:
                supabase.table("recipes").update(payload).eq("id", rec_id).execute()
                queue_notification("Receta actualizada.", level="success")
                st.rerun()
            except Exception:
                st.error("No se pudo actualizar la receta. Inténtalo de nuevo.")


@st.dialog("Añadir al menú semanal")
def _dialog_add_recipe_to_menu(
    supabase,
    recipe: dict,
    target_id: str,
    scope_key: str,
    scope_label: str,
    menu_db: dict[str, str],
) -> None:
    rec_name = str(recipe.get("name") or "").strip()
    rec_cat = str(recipe.get("meal_category") or "ambas").lower()
    default_type_idx = 1 if rec_cat == "cena" else 0
    today_idx = date.today().weekday()

    st.markdown(
        f'<div style="font-size:0.95rem;color:#26231F;margin-bottom:0.5rem;">'
        f'Asignar <strong>{esc_html(rec_name)}</strong> al menú de <strong>{esc_html(scope_label)}</strong>.'
        f'</div>',
        unsafe_allow_html=True,
    )

    c_day, c_type = st.columns(2)
    with c_day:
        dia = st.selectbox(
            "Día",
            DIAS_SEMANA,
            index=today_idx if 0 <= today_idx < len(DIAS_SEMANA) else 0,
            key=f"dlg_add_menu_day_{recipe.get('id')}",
        )
    with c_type:
        tipo = st.selectbox(
            "Turno",
            MEAL_TYPES,
            index=default_type_idx,
            key=f"dlg_add_menu_type_{recipe.get('id')}",
        )

    existing_dish = str((menu_db or {}).get(f"{dia}_{tipo}") or "").strip()
    if existing_dish:
        st.caption(f"Actualmente tienes: «{existing_dish}». Se sustituirá por esta receta.")

    if st.button(
        "Añadir al menú",
        type="primary",
        icon=":material/calendar_add_on:",
        use_container_width=True,
        key=f"dlg_add_menu_confirm_{recipe.get('id')}",
    ):
        try:
            supabase.table("weekly_meals").upsert(
                {
                    "household_id": target_id,
                    "day_of_week": dia,
                    "meal_type": tipo,
                    "dish_name": rec_name,
                },
                on_conflict="household_id, day_of_week, meal_type",
            ).execute()
            st.session_state.pop(f"meal_{scope_key}_{dia}_{tipo}", None)
            queue_notification(
                f"«{rec_name}» añadida a {dia} ({tipo}).",
                level="success",
            )
            st.rerun()
        except Exception:
            st.error("No se pudo actualizar el menú. Inténtalo de nuevo.")


# ---------------------------------------------------------------------------
# Vista 1: Menú semanal
# ---------------------------------------------------------------------------

def _render_view_menu(
    supabase,
    user_id: str,
    household_id: str | None,
    is_common: bool,
    target_id: str,
    scope_key: str,
    scope_label: str,
) -> None:
    menu_db = _fetch_weekly_menu(supabase, target_id)
    if menu_db is None:
        st.error("No se pudo cargar el menú semanal. Inténtalo de nuevo más tarde.")
        return

    recipes = _fetch_recipes(supabase, user_id, household_id, is_common)
    if recipes is None:
        recipes = []

    # Aplicar overrides pendientes (p. ej. "Sugerir semana vacía" o "Insertar receta")
    pending_overrides = st.session_state.pop(f"_meals_pending_values_{scope_key}", None)
    if isinstance(pending_overrides, dict):
        for db_key, val in pending_overrides.items():
            st.session_state[f"meal_{scope_key}_{db_key}"] = str(val or "")

    # Mapa actual visible (prioriza ediciones sin guardar en session_state)
    current_menu_map = {
        f"{dia}_{tipo}": str(
            st.session_state.get(
                f"meal_{scope_key}_{dia}_{tipo}",
                menu_db.get(f"{dia}_{tipo}", ""),
            )
            or ""
        )
        for dia in DIAS_SEMANA
        for tipo in MEAL_TYPES
    }

    # Barra compacta de acciones sobre el menú
    with st.container(border=True):
        if recipes:
            col_ins, col_sug, col_ai = st.columns([1.2, 1.35, 1.45], vertical_alignment="center")
        else:
            col_ins = None
            col_sug = None
            col_ai = st.container()

        if col_ins is not None:
            with col_ins:
                with st.popover(
                    "Insertar receta",
                    icon=":material/menu_book:",
                    use_container_width=True,
                ):
                    recipe_names = [str(r.get("name") or "").strip() for r in recipes if str(r.get("name") or "").strip()]
                    sel_rec = st.selectbox(
                        "Receta",
                        recipe_names,
                        key=f"ins_rec_name_{scope_key}",
                    )
                    p_day, p_type = st.columns(2)
                    with p_day:
                        sel_day = st.selectbox("Día", DIAS_SEMANA, key=f"ins_rec_day_{scope_key}")
                    with p_type:
                        sel_type = st.selectbox("Turno", MEAL_TYPES, key=f"ins_rec_type_{scope_key}")
                    if st.button(
                        "Aplicar al menú",
                        type="primary",
                        icon=":material/check:",
                        use_container_width=True,
                        key=f"ins_rec_apply_{scope_key}",
                    ):
                        st.session_state[f"_meals_pending_values_{scope_key}"] = {
                            f"{sel_day}_{sel_type}": sel_rec
                        }
                        queue_notification(
                            f"«{sel_rec}» colocada en {sel_day} ({sel_type}). Pulsa Guardar menú para confirmar.",
                            level="info",
                        )
                        st.rerun()

        if col_sug is not None:
            with col_sug:
                if st.button(
                    "Sugerir semana vacía",
                    type="secondary",
                    icon=":material/auto_fix_high:",
                    use_container_width=True,
                    key=f"btn_suggest_menu_{scope_key}",
                ):
                    suggested_map, filled_count = suggest_empty_menu_slots(current_menu_map, recipes)
                    if filled_count == 0:
                        empty_exists = any(not v.strip() for v in current_menu_map.values())
                        if not empty_exists:
                            st.info("Tu menú ya tiene las 14 comidas completas.")
                        else:
                            st.warning("No hay recetas compatibles con los huecos vacíos.")
                    else:
                        overrides = {
                            k: v
                            for k, v in suggested_map.items()
                            if (current_menu_map.get(k) or "").strip() == "" and v.strip()
                        }
                        st.session_state[f"_meals_pending_values_{scope_key}"] = overrides
                        queue_notification(
                            f"Se sugirieron {filled_count} huecos vacíos. Revisa y pulsa Guardar menú.",
                            level="info",
                        )
                        st.rerun()

        with col_ai:
            if st.button(
                "Generar lista de la compra con IA",
                type="secondary",
                icon=":material/auto_awesome:",
                use_container_width=True,
                key=f"btn_gen_ai_list_{scope_key}",
            ):
                with st.spinner("Analizando platos e ingredientes del recetario..."):
                    items, matched_count, err = generate_shopping_list_with_gemini(
                        current_menu_map,
                        recipes,
                    )
                if err:
                    if "límite" in err.lower():
                        st.warning(err)
                    elif "vacío" in err.lower():
                        st.warning(err)
                    else:
                        st.error(err)
                elif items:
                    st.session_state[f"_meals_ai_items_{scope_key}"] = items
                    st.session_state[f"_meals_ai_matched_{scope_key}"] = matched_count
                    st.session_state[f"_meals_open_ai_dialog_{scope_key}"] = True
                    st.rerun()

        if st.session_state.get(f"_meals_ai_items_{scope_key}"):
            if st.button(
                "Revisar lista sugerida por IA",
                type="secondary",
                icon=":material/visibility:",
                use_container_width=True,
                key=f"btn_reopen_ai_prev_{scope_key}",
            ):
                st.session_state[f"_meals_open_ai_dialog_{scope_key}"] = True
                st.rerun()

    # Abrir diálogo de vista previa IA si procede (máx. 1 diálogo por rerun)
    if st.session_state.pop(f"_meals_open_ai_dialog_{scope_key}", False):
        _dialog_ai_shopping_preview(
            supabase,
            user_id,
            household_id,
            is_common,
            scope_key,
            scope_label,
        )

    # Rejilla de 7 días (2 columnas en escritorio, apilada en móvil)
    today_idx = date.today().weekday()
    with st.form(f"menu_form_{scope_key}", border=False):
        nuevos_platos: dict[str, str] = {}

        for row_start in range(0, len(DIAS_SEMANA), 2):
            cols = st.columns(2, gap="medium")
            for offset in range(2):
                dia_idx = row_start + offset
                if dia_idx >= len(DIAS_SEMANA):
                    continue
                dia = DIAS_SEMANA[dia_idx]
                with cols[offset]:
                    with st.container(border=True):
                        badge_hoy = render_badge("Hoy", "accent") if dia_idx == today_idx else ""
                        st.markdown(
                            "".join([
                                '<div class="fg-card-header" style="margin-bottom:0.45rem;">',
                                f'<div class="fg-card-title">{svg_icon("calendar", size=16, color="#C66B4E")}<span>{esc_html(dia)}</span></div>',
                                badge_hoy,
                                '</div>',
                            ]),
                            unsafe_allow_html=True,
                        )
                        for tipo in MEAL_TYPES:
                            db_key = f"{dia}_{tipo}"
                            widget_key = f"meal_{scope_key}_{db_key}"
                            nuevos_platos[db_key] = st.text_input(
                                tipo,
                                value=menu_db.get(db_key, ""),
                                placeholder=f"Añadir {tipo.lower()}...",
                                key=widget_key,
                            )

        if st.form_submit_button(
            "Guardar menú",
            type="primary",
            icon=":material/save:",
            use_container_width=True,
        ):
            data_to_upsert = [
                {
                    "household_id": target_id,
                    "day_of_week": dia,
                    "meal_type": tipo,
                    "dish_name": str(nuevos_platos.get(f"{dia}_{tipo}") or "").strip(),
                }
                for dia in DIAS_SEMANA
                for tipo in MEAL_TYPES
            ]
            try:
                supabase.table("weekly_meals").upsert(
                    data_to_upsert,
                    on_conflict="household_id, day_of_week, meal_type",
                ).execute()
                queue_notification("Menú semanal guardado.", level="success")
                st.rerun()
            except Exception:
                st.error("No se pudo guardar el menú. Revisa tu conexión e inténtalo de nuevo.")


# ---------------------------------------------------------------------------
# Vista 2: Lista de la compra
# ---------------------------------------------------------------------------

def _render_view_shopping_list(
    supabase,
    user_id: str,
    household_id: str | None,
    is_common: bool,
    scope_key: str,
    scope_label: str,
) -> None:
    items = _fetch_shopping_items(supabase, user_id, household_id, is_common)
    if items is None:
        st.error("No se pudo cargar la lista de la compra. Inténtalo de nuevo más tarde.")
        return

    pending_items = [row for row in items if not bool(row.get("is_checked"))]
    checked_items = [row for row in items if bool(row.get("is_checked"))]
    total_items = len(items)
    pct = int(round((len(checked_items) / total_items) * 100)) if total_items > 0 else 0
    bar_color = "#4E7A65" if (total_items > 0 and len(pending_items) == 0) else "#C66B4E"

    # Resumen superior de progreso
    k1, k2 = st.columns(2)
    with k1:
        render_kpi_card(
            label="Pendientes",
            value=str(len(pending_items)),
            subtitle="Por añadir al carrito",
            icon_name="inbox",
            tone="accent" if pending_items else "neutral",
        )
    with k2:
        render_kpi_card(
            label="En el carrito",
            value=str(len(checked_items)),
            subtitle=f"{pct}% completado" if total_items > 0 else "Sin productos",
            icon_name="check_circle",
            tone="positive" if checked_items else "neutral",
        )

    if total_items > 0:
        st.markdown(
            "".join([
                '<div class="fg-budget-item">',
                '<div class="fg-budget-head">',
                '<span class="fg-budget-name">Progreso de compra</span>',
                f'<span class="fg-budget-nums">{len(checked_items)} / {total_items}</span>',
                '</div>',
                '<div class="fg-budget-track">',
                f'<div class="fg-budget-fill" style="width:{pct}%;background-color:{bar_color};"></div>',
                '</div>',
                '<div class="fg-budget-foot">',
                f'<span>{esc_html(scope_label)}</span>',
                f'<span>{pct}%</span>',
                '</div>',
                '</div>',
            ]),
            unsafe_allow_html=True,
        )

    # Barra de alta rápida en 1 línea
    with st.container(border=True):
        with st.form(f"shop_quick_add_{scope_key}", clear_on_submit=True, border=False):
            q_prod, q_qty, q_sec, q_btn = st.columns(
                [2.3, 1.1, 1.5, 0.95],
                vertical_alignment="bottom",
            )
            with q_prod:
                new_prod = st.text_input(
                    "Producto",
                    placeholder="Ej. Tomates pera",
                    key=f"shop_in_prod_{scope_key}",
                )
            with q_qty:
                new_qty = st.text_input(
                    "Cantidad",
                    placeholder="Ej. 1 kg",
                    key=f"shop_in_qty_{scope_key}",
                )
            with q_sec:
                new_sec = st.selectbox(
                    "Sección",
                    SUPERMARKET_SECTIONS,
                    key=f"shop_in_sec_{scope_key}",
                )
            with q_btn:
                submitted = st.form_submit_button(
                    "Añadir",
                    type="primary",
                    icon=":material/add:",
                    use_container_width=True,
                )

            if submitted:
                clean_prod = (new_prod or "").strip()
                if not clean_prod:
                    st.warning("Escribe el nombre del producto antes de añadirlo.")
                else:
                    payload = {
                        "user_id": user_id,
                        "household_id": household_id if (is_common and household_id) else None,
                        "is_common": bool(is_common and household_id),
                        "item_name": clean_prod,
                        "quantity": _clean_quantity(new_qty),
                        "section": normalize_supermarket_section(new_sec),
                        "is_checked": False,
                    }
                    try:
                        supabase.table("shopping_list_items").insert(payload).execute()
                        queue_notification(f"«{clean_prod}» añadido a la lista.", level="success")
                        st.rerun()
                    except Exception:
                        st.error("No se pudo añadir el producto. Inténtalo de nuevo.")

    # Barra de utilidades
    u_docx, u_chk, u_all = st.columns(3)
    with u_docx:
        docx_bytes = generate_shopping_word_document(pending_items, scope_label)
        safe_scope_slug = "hogar" if is_common else "personal"
        st.download_button(
            label="Descargar en Word (.docx)",
            data=docx_bytes,
            file_name=f"Lista_Compra_{safe_scope_slug}.docx",
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            type="secondary",
            icon=":material/download:",
            use_container_width=True,
            disabled=len(pending_items) == 0,
            key=f"shop_dl_docx_{scope_key}",
        )
    with u_chk:
        if st.button(
            "Limpiar comprados",
            type="secondary",
            icon=":material/remove_shopping_cart:",
            use_container_width=True,
            disabled=len(checked_items) == 0,
            key=f"shop_btn_clear_checked_{scope_key}",
        ):
            st.session_state[f"_shop_confirm_{scope_key}"] = "checked"
            st.rerun()
    with u_all:
        if st.button(
            "Vaciar lista",
            type="secondary",
            icon=":material/delete_sweep:",
            use_container_width=True,
            disabled=total_items == 0,
            key=f"shop_btn_clear_all_{scope_key}",
        ):
            st.session_state[f"_shop_confirm_{scope_key}"] = "all"
            st.rerun()

    # Confirmación en 2 pasos para Limpiar comprados / Vaciar lista
    confirm_mode = st.session_state.get(f"_shop_confirm_{scope_key}")
    if confirm_mode in ("checked", "all"):
        if confirm_mode == "checked":
            msg_warn = f"¿Seguro que quieres borrar los {len(checked_items)} productos ya comprados?"
            target_rows = checked_items
        else:
            msg_warn = f"¿Seguro que quieres vaciar por completo los {total_items} productos de la lista?"
            target_rows = items

        st.warning(msg_warn)
        c_yes, c_no = st.columns(2)
        with c_yes:
            if st.button(
                "Confirmar borrado",
                type="primary",
                icon=":material/delete:",
                use_container_width=True,
                key=f"shop_confirm_yes_{scope_key}",
            ):
                ids_to_del = [r["id"] for r in target_rows if r.get("id")]
                try:
                    if ids_to_del:
                        supabase.table("shopping_list_items").delete().in_("id", ids_to_del).execute()
                    st.session_state.pop(f"_shop_confirm_{scope_key}", None)
                    queue_notification(
                        "Productos comprados eliminados."
                        if confirm_mode == "checked"
                        else "Lista de la compra vaciada.",
                        level="success",
                    )
                    st.rerun()
                except Exception:
                    st.error("No se pudieron eliminar los productos. Inténtalo de nuevo.")
        with c_no:
            if st.button(
                "Cancelar",
                type="secondary",
                use_container_width=True,
                key=f"shop_confirm_no_{scope_key}",
            ):
                st.session_state.pop(f"_shop_confirm_{scope_key}", None)
                st.rerun()

    # Listado de pendientes agrupado por sección
    if not items:
        render_empty_state(
            "Tu lista está vacía",
            "Añade productos arriba o genera la lista con IA desde el Menú semanal.",
            "inbox",
        )
        return

    if pending_items:
        for sec_name, sec_items in group_shopping_items_by_section(pending_items):
            st.markdown(
                "".join([
                    '<div class="fg-task-section-head">',
                    f'<span>{esc_html(sec_name)}</span>',
                    render_badge(str(len(sec_items)), "neutral"),
                    '</div>',
                ]),
                unsafe_allow_html=True,
            )
            with st.container(border=True):
                for row in sec_items:
                    item_id = str(row.get("id"))
                    name = str(row.get("item_name") or "").strip()
                    qty = _clean_quantity(row.get("quantity"))
                    label = f"{name} — {qty}" if qty else name

                    c_chk, c_del = st.columns([5.2, 0.6], vertical_alignment="center")
                    with c_chk:
                        new_val = st.checkbox(
                            label,
                            value=False,
                            key=f"shop_chk_{scope_key}_{item_id}",
                        )
                        if new_val:
                            try:
                                supabase.table("shopping_list_items").update(
                                    {"is_checked": True}
                                ).eq("id", item_id).execute()
                                st.rerun()
                            except Exception:
                                st.error("No se pudo actualizar el estado del producto.")
                    with c_del:
                        if st.button(
                            "",
                            icon=":material/delete:",
                            type="secondary",
                            help="Eliminar producto",
                            use_container_width=True,
                            key=f"shop_del_{scope_key}_{item_id}",
                        ):
                            try:
                                supabase.table("shopping_list_items").delete().eq("id", item_id).execute()
                                queue_notification(f"«{name}» eliminado.", level="info")
                                st.rerun()
                            except Exception:
                                st.error("No se pudo eliminar el producto.")
    else:
        render_empty_state(
            "Compra completada",
            "Todos los productos están en el carrito. Puedes limpiar los comprados cuando quieras.",
            "check_circle",
        )

    # Artículos ya marcados aparte al final
    if checked_items:
        st.markdown("<div style='height:0.5rem;'></div>", unsafe_allow_html=True)
        with st.expander(
            f"En el carrito ({len(checked_items)})",
            expanded=(len(pending_items) == 0),
        ):
            sorted_checked = sorted(
                checked_items,
                key=lambda r: normalize_text(r.get("item_name")),
            )
            for row in sorted_checked:
                item_id = str(row.get("id"))
                name = str(row.get("item_name") or "").strip()
                qty = _clean_quantity(row.get("quantity"))
                sec = normalize_supermarket_section(row.get("section"))
                txt = f"{name} — {qty}" if qty else name

                c_chk, c_body, c_del = st.columns([0.55, 4.65, 0.6], vertical_alignment="center")
                with c_chk:
                    still_checked = st.checkbox(
                        f"Desmarcar {name}",
                        value=True,
                        label_visibility="collapsed",
                        key=f"shop_unchk_{scope_key}_{item_id}",
                    )
                    if not still_checked:
                        try:
                            supabase.table("shopping_list_items").update(
                                {"is_checked": False}
                            ).eq("id", item_id).execute()
                            st.rerun()
                        except Exception:
                            st.error("No se pudo devolver el producto a pendientes.")
                with c_body:
                    st.markdown(
                        "".join([
                            f'<div class="fg-task-title-done">{esc_html(txt)}</div>',
                            f'<div class="fg-task-badges">{render_badge(sec, "neutral")}</div>',
                        ]),
                        unsafe_allow_html=True,
                    )
                with c_del:
                    if st.button(
                        "",
                        icon=":material/delete:",
                        type="secondary",
                        help="Eliminar producto",
                        use_container_width=True,
                        key=f"shop_del_done_{scope_key}_{item_id}",
                    ):
                        try:
                            supabase.table("shopping_list_items").delete().eq("id", item_id).execute()
                            st.rerun()
                        except Exception:
                            st.error("No se pudo eliminar el producto.")


# ---------------------------------------------------------------------------
# Vista 3: Recetario
# ---------------------------------------------------------------------------

def _render_view_recipes(
    supabase,
    user_id: str,
    household_id: str | None,
    has_hh: bool,
    is_common: bool,
    target_id: str,
    scope_key: str,
    scope_label: str,
) -> None:
    recipes = _fetch_recipes(supabase, user_id, household_id, is_common)
    if recipes is None:
        st.error("No se pudo cargar el recetario. Inténtalo de nuevo más tarde.")
        return

    # Cabecera del recetario + botón protagonista
    col_info, col_cta = st.columns([3.7, 1.5], vertical_alignment="center")
    with col_info:
        n_total = len(recipes)
        n_fav = sum(1 for r in recipes if bool(r.get("is_favorite")))
        resumen = (
            f"{n_total} receta en {scope_label}" if n_total == 1 else f"{n_total} recetas en {scope_label}"
        )
        if n_fav:
            resumen += f" · {n_fav} favorita" if n_fav == 1 else f" · {n_fav} favoritas"
        st.caption(resumen)
    with col_cta:
        open_new = st.button(
            "Nueva receta",
            type="primary",
            icon=":material/add:",
            use_container_width=True,
            key=f"rec_btn_new_{scope_key}",
        )

    # Abrir como máximo un diálogo por rerun
    edit_id = st.session_state.pop(f"_rec_edit_id_{scope_key}", None)
    add_menu_id = st.session_state.pop(f"_rec_add_menu_id_{scope_key}", None)
    if open_new:
        _dialog_new_recipe(supabase, user_id, household_id, has_hh, is_common)
    elif edit_id:
        target_rec = next((r for r in recipes if str(r.get("id")) == str(edit_id)), None)
        if target_rec is not None:
            _dialog_edit_recipe(supabase, target_rec, household_id, has_hh)
    elif add_menu_id:
        target_rec = next((r for r in recipes if str(r.get("id")) == str(add_menu_id)), None)
        if target_rec is not None:
            menu_db = _fetch_weekly_menu(supabase, target_id) or {}
            _dialog_add_recipe_to_menu(
                supabase,
                target_rec,
                target_id,
                scope_key,
                scope_label,
                menu_db,
            )

    # Barra compacta de filtros
    with st.container(border=True):
        f_search, f_cat, f_fav = st.columns([2.5, 1.3, 1.1], vertical_alignment="center")
        with f_search:
            search_q = st.text_input(
                "Buscar receta",
                placeholder="Buscar por nombre o ingrediente...",
                label_visibility="collapsed",
                key=f"rec_filter_search_{scope_key}",
            )
        with f_cat:
            cat_filter = st.selectbox(
                "Categoría",
                ["Todas", "Comida", "Cena", "Ambas"],
                label_visibility="collapsed",
                key=f"rec_filter_cat_{scope_key}",
            )
        with f_fav:
            only_fav = st.toggle(
                "Solo favoritas",
                value=False,
                key=f"rec_filter_fav_{scope_key}",
            )

    if not recipes:
        render_empty_state(
            "Sin recetas guardadas",
            "Crea tu primera receta para rellenar el menú en segundos y afinar la lista de la compra.",
            "meals",
        )
        return

    needle = normalize_text(search_q)
    filtered: list[dict] = []
    for rec in recipes:
        if only_fav and not bool(rec.get("is_favorite")):
            continue
        if cat_filter != "Todas":
            if str(rec.get("meal_category") or "ambas").lower() != RECIPE_CATEGORY_LABEL_TO_DB.get(cat_filter):
                continue
        if needle:
            haystack = normalize_text(f"{rec.get('name') or ''} {rec.get('ingredients') or ''} {rec.get('notes') or ''}")
            if needle not in haystack:
                continue
        filtered.append(rec)

    if not filtered:
        render_empty_state(
            "Sin coincidencias",
            "Ninguna receta coincide con los filtros actuales.",
            "meals",
        )
        return

    confirm_del_id = st.session_state.get(f"_rec_confirm_del_{scope_key}")

    # Cuadrícula de tarjetas (2 columnas en escritorio, 1 en móvil)
    for row_start in range(0, len(filtered), 2):
        cols = st.columns(2, gap="medium")
        for offset in range(2):
            idx = row_start + offset
            if idx >= len(filtered):
                continue
            rec = filtered[idx]
            rec_id = str(rec.get("id"))
            rec_name = str(rec.get("name") or "").strip() or "Sin nombre"
            rec_cat = str(rec.get("meal_category") or "ambas").lower()
            is_fav = bool(rec.get("is_favorite"))
            prep_min = rec.get("prep_time_min")
            ing_preview = _preview_ingredients(rec.get("ingredients"))
            notes_raw = str(rec.get("notes") or "").strip()
            notes_preview = notes_raw if len(notes_raw) <= 120 else f"{notes_raw[:117]}..."

            badges = [
                render_badge(
                    RECIPE_CATEGORY_LABELS.get(rec_cat, "Ambas"),
                    RECIPE_CATEGORY_TONES.get(rec_cat, "positive"),
                )
            ]
            if prep_min:
                badges.append(render_badge(f"{int(prep_min)} min", "neutral", icon_name="clock"))
            if is_fav:
                badges.append(render_badge("Favorita", "warning", icon_name="spark"))

            with cols[offset]:
                with st.container(border=True):
                    h_title, h_star = st.columns([4.4, 0.9], vertical_alignment="center")
                    with h_title:
                        st.markdown(
                            f'<div class="fg-task-title" style="font-size:1.02rem;">{esc_html(rec_name)}</div>',
                            unsafe_allow_html=True,
                        )
                    with h_star:
                        if st.button(
                            "",
                            icon=":material/star:" if is_fav else ":material/star_border:",
                            type="secondary",
                            help="Quitar de favoritas" if is_fav else "Marcar como favorita",
                            use_container_width=True,
                            key=f"rec_fav_{scope_key}_{rec_id}",
                        ):
                            try:
                                supabase.table("recipes").update(
                                    {"is_favorite": not is_fav}
                                ).eq("id", rec_id).execute()
                                st.rerun()
                            except Exception:
                                st.error("No se pudo actualizar el estado de favorita.")

                    st.markdown(
                        f'<div class="fg-task-badges" style="margin-bottom:0.45rem;">{"".join(badges)}</div>',
                        unsafe_allow_html=True,
                    )

                    if ing_preview:
                        st.markdown(
                            f'<div class="fg-task-notes"><strong>Ingredientes:</strong> {esc_html(ing_preview)}</div>',
                            unsafe_allow_html=True,
                        )
                    if notes_preview:
                        st.markdown(
                            f'<div class="fg-task-notes">{esc_html(notes_preview)}</div>',
                            unsafe_allow_html=True,
                        )

                    st.markdown("<div style='height:0.55rem;'></div>", unsafe_allow_html=True)

                    b_menu, b_edit, b_del = st.columns(3)
                    with b_menu:
                        if st.button(
                            "Al menú",
                            type="secondary",
                            icon=":material/calendar_add_on:",
                            use_container_width=True,
                            key=f"rec_to_menu_{scope_key}_{rec_id}",
                        ):
                            st.session_state[f"_rec_add_menu_id_{scope_key}"] = rec_id
                            st.rerun()
                    with b_edit:
                        if st.button(
                            "Editar",
                            type="secondary",
                            icon=":material/edit:",
                            use_container_width=True,
                            key=f"rec_edit_{scope_key}_{rec_id}",
                        ):
                            st.session_state[f"_rec_edit_id_{scope_key}"] = rec_id
                            st.rerun()
                    with b_del:
                        if st.button(
                            "Borrar",
                            type="secondary",
                            icon=":material/delete:",
                            use_container_width=True,
                            key=f"rec_del_{scope_key}_{rec_id}",
                        ):
                            st.session_state[f"_rec_confirm_del_{scope_key}"] = rec_id
                            st.rerun()

                    if confirm_del_id == rec_id:
                        st.warning(f"¿Eliminar la receta «{rec_name}»?")
                        dy, dn = st.columns(2)
                        with dy:
                            if st.button(
                                "Confirmar",
                                type="primary",
                                icon=":material/delete:",
                                use_container_width=True,
                                key=f"rec_del_yes_{scope_key}_{rec_id}",
                            ):
                                try:
                                    supabase.table("recipes").delete().eq("id", rec_id).execute()
                                    st.session_state.pop(f"_rec_confirm_del_{scope_key}", None)
                                    queue_notification(f"Receta «{rec_name}» eliminada.", level="success")
                                    st.rerun()
                                except Exception:
                                    st.error("No se pudo eliminar la receta.")
                        with dn:
                            if st.button(
                                "Cancelar",
                                type="secondary",
                                use_container_width=True,
                                key=f"rec_del_no_{scope_key}_{rec_id}",
                            ):
                                st.session_state.pop(f"_rec_confirm_del_{scope_key}", None)
                                st.rerun()


# ---------------------------------------------------------------------------
# Punto de entrada principal del módulo
# ---------------------------------------------------------------------------

def render_ui() -> None:
    supabase = get_supabase()
    if supabase is None:
        return

    user_id = str(st.session_state.user.id)
    has_hh, household_id = _has_household()

    render_page_header(
        "Comidas",
        "Planifica tu menú semanal, guarda recetas y lleva la lista al súper",
        "meals",
    )

    # Selector limpio de ámbito (solo si el usuario pertenece a un hogar)
    if has_hh:
        if st.session_state.get("meals_scope_selector") not in SCOPE_OPTIONS:
            st.session_state["meals_scope_selector"] = SCOPE_OPTIONS[0]
        if hasattr(st, "segmented_control"):
            scope_sel = st.segmented_control(
                "Ámbito",
                SCOPE_OPTIONS,
                default=SCOPE_OPTIONS[0],
                label_visibility="collapsed",
                key="meals_scope_selector",
            )
        else:
            scope_sel = st.radio(
                "Ámbito",
                SCOPE_OPTIONS,
                horizontal=True,
                label_visibility="collapsed",
                key="meals_scope_selector",
            )
        is_common = (scope_sel or SCOPE_OPTIONS[0]) == SCOPE_OPTIONS[0]
        target_id = str(household_id) if is_common else user_id
        scope_key = f"hogar_{target_id}" if is_common else f"personal_{target_id}"
        scope_label = "Hogar" if is_common else "Personal"
    else:
        is_common = False
        target_id = user_id
        scope_key = f"personal_{target_id}"
        scope_label = "Personal"
        st.caption("Espacio personal (únete a un hogar para compartir menú, lista y recetario)")

    st.markdown("<div style='height:0.35rem;'></div>", unsafe_allow_html=True)

    # Selector de 3 vistas unificado (carga bajo demanda)
    if st.session_state.get("meals_active_view") not in VISTAS_COMIDAS:
        st.session_state["meals_active_view"] = VISTAS_COMIDAS[0]

    if hasattr(st, "segmented_control"):
        vista = st.segmented_control(
            "Vista",
            VISTAS_COMIDAS,
            default=VISTAS_COMIDAS[0],
            label_visibility="collapsed",
            key="meals_active_view",
        )
    else:
        vista = st.radio(
            "Vista",
            VISTAS_COMIDAS,
            horizontal=True,
            label_visibility="collapsed",
            key="meals_active_view",
        )

    if not vista:
        vista = VISTAS_COMIDAS[0]

    st.markdown("<div style='height:0.45rem;'></div>", unsafe_allow_html=True)

    if vista == VISTAS_COMIDAS[0]:
        _render_view_menu(
            supabase,
            user_id,
            household_id,
            is_common,
            target_id,
            scope_key,
            scope_label,
        )
    elif vista == VISTAS_COMIDAS[1]:
        _render_view_shopping_list(
            supabase,
            user_id,
            household_id,
            is_common,
            scope_key,
            scope_label,
        )
    elif vista == VISTAS_COMIDAS[2]:
        _render_view_recipes(
            supabase,
            user_id,
            household_id,
            has_hh,
            is_common,
            target_id,
            scope_key,
            scope_label,
        )
