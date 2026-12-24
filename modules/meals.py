import io

import docx
import google.generativeai as genai
import streamlit as st

from utils.db import get_secret, get_supabase
from utils.notifications import queue_notification
from utils.ui import render_page_header

dias_semana = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]


def generate_word_document(lista_texto):
    doc = docx.Document()
    doc.add_heading("Lista de la Compra Semanal", 0)
    doc.add_paragraph(lista_texto)

    bio = io.BytesIO()
    doc.save(bio)
    return bio.getvalue()


def render_ui():
    supabase = get_supabase()
    if supabase is None:
        return

    render_page_header(
        "Menú Semanal",
        "Organiza comidas y cenas de la semana y genera tu lista de la compra.",
        "meals",
    )

    # 1. Casilla de integración en el hogar
    if st.session_state.household_id and st.session_state.household_id != "personal":
        es_comun = st.checkbox("Menú compartido con el hogar", value=True, key="meals_is_common")
        target_id = str(st.session_state.household_id) if es_comun else str(st.session_state.user.id)
        scope_key = f"hogar_{target_id}" if es_comun else f"personal_{target_id}"
    else:
        es_comun = False
        target_id = str(st.session_state.user.id)
        scope_key = f"personal_{target_id}"
        st.caption("Menú personal (únete a un hogar para compartirlo)")

    # 2. Cargar datos existentes según la selección
    try:
        res = supabase.table("weekly_meals").select("*").eq("household_id", target_id).execute()
        menu_db = {f"{m['day_of_week']}_{m['meal_type']}": m["dish_name"] for m in (res.data or [])}
    except Exception:
        st.error("No se pudo cargar el menú semanal. Inténtalo de nuevo más tarde.")
        return

    # 3. Interfaz del Menú
    with st.container(border=True):
        with st.form(f"menu_form_{scope_key}"):
            col_comida, col_cena = st.columns(2, gap="medium")

            nuevos_platos = {}

            with col_comida:
                st.subheader("Comidas")
                for dia in dias_semana:
                    db_key = f"{dia}_Comida"
                    widget_key = f"meal_{scope_key}_{db_key}"
                    nuevos_platos[db_key] = st.text_input(dia, value=menu_db.get(db_key, ""), key=widget_key)

            with col_cena:
                st.subheader("Cenas")
                for dia in dias_semana:
                    db_key = f"{dia}_Cena"
                    widget_key = f"meal_{scope_key}_{db_key}"
                    nuevos_platos[db_key] = st.text_input(dia, value=menu_db.get(db_key, ""), key=widget_key)

            if st.form_submit_button("Guardar Menú", type="primary", icon=":material/save:", use_container_width=True):
                data_to_upsert = []
                for dia in dias_semana:
                    for tipo in ["Comida", "Cena"]:
                        data_to_upsert.append({
                            "household_id": target_id,
                            "day_of_week": dia,
                            "meal_type": tipo,
                            "dish_name": nuevos_platos[f"{dia}_{tipo}"],
                        })
                try:
                    supabase.table("weekly_meals").upsert(
                        data_to_upsert,
                        on_conflict="household_id, day_of_week, meal_type",
                    ).execute()
                    queue_notification("Menú actualizado.", level="success")
                    st.rerun()
                except Exception:
                    st.error("No se pudo guardar el menú. Revisa tu conexión e inténtalo de nuevo.")

    # 4. Generación de Lista con IA
    list_text_key = f"shopping_list_text_{scope_key}"
    list_docx_key = f"shopping_list_docx_{scope_key}"

    with st.container(border=True):
        st.subheader("Lista de la compra")
        st.caption("Extrae los ingredientes de tu menú actual agrupados por sección de supermercado.")

        if st.button(
            "Extraer Lista de la Compra con IA",
            type="primary",
            icon=":material/shopping_cart:",
            use_container_width=True,
        ):
            api_key = get_secret("GEMINI_API_KEY")
            if not api_key:
                st.error("Falta configurar GEMINI_API_KEY (en variables de entorno o en .streamlit/secrets.toml).")
                return

            platos_lista = [v for v in menu_db.values() if v and v.strip()]
            if not platos_lista:
                st.warning("El menú está vacío. Añade platos primero.")
                return

            texto_menu = "\n".join(platos_lista)
            model_name = get_secret("GEMINI_MODEL", "gemini-2.5-flash")

            with st.spinner("Analizando recetas y organizando pasillos..."):
                try:
                    genai.configure(api_key=api_key)
                    model = genai.GenerativeModel(model_name)

                    prompt = f"""
                    A partir de la siguiente lista de platos, extrae los ingredientes necesarios para hacer la compra.
                    Agrúpalos estrictamente por secciones de supermercado (Frutería, Carnicería, Pescadería, Lácteos, Despensa/Congelados, Limpieza).
                    Devuelve únicamente la lista con viñetas claras. No añadas introducciones ni conclusiones.
                    Platos:
                    {texto_menu}
                    """

                    response = model.generate_content(prompt)
                    lista_final = (getattr(response, "text", None) or "").strip()
                    if not lista_final:
                        st.warning("La IA no devolvió ningún ingrediente. Revisa los platos e inténtalo de nuevo.")
                        return

                    word_file = generate_word_document(lista_final)
                    st.session_state[list_text_key] = lista_final
                    st.session_state[list_docx_key] = word_file

                    st.success("Lista generada correctamente.")

                except Exception as e:
                    err_msg = str(e).lower()
                    if "429" in err_msg or "quota exceeded" in err_msg or "resource_exhausted" in err_msg:
                        st.warning("Límite de consultas gratuitas alcanzado. Espera un minuto y vuelve a darle al botón.")
                    elif "401" in err_msg or "403" in err_msg or "api_key" in err_msg or "api key" in err_msg:
                        st.error("La clave de IA no es válida o no tiene permisos. Revisa GEMINI_API_KEY.")
                    else:
                        st.error("No se pudo conectar con la IA en este momento. Inténtalo de nuevo más tarde.")

        if st.session_state.get(list_text_key) and st.session_state.get(list_docx_key):
            st.download_button(
                label="Descargar Lista en Word",
                data=st.session_state[list_docx_key],
                file_name="Lista_Compra.docx",
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                type="secondary",
                icon=":material/download:",
                use_container_width=True,
                key=f"download_list_{scope_key}",
            )

            with st.expander("Ver lista previa", expanded=True):
                st.write(st.session_state[list_text_key])
