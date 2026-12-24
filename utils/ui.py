import html
import os

import streamlit as st

_GOOGLE_FONTS_HTML = (
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700'
    '&family=Plus+Jakarta+Sans:wght@600;700&display=swap" rel="stylesheet">'
)

_CSS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "style.css",
)

_VALID_TONES = {"neutral", "positive", "danger", "accent", "warning"}

_SVG_PATHS = {
    "home": '<path d="M3 10.5L12 3l9 7.5"/><path d="M5 9.5V20a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9.5"/><path d="M9 21v-6h6v6"/>',
    "dashboard": '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/>',
    "wallet": '<path d="M3 7a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7z"/><path d="M16 12h2"/><path d="M3 9h18"/>',
    "meals": '<path d="M4 3v7a2 2 0 0 0 4 0V3"/><path d="M6 3v18"/><path d="M16 3c0 4 2 5 2 9v9"/>',
    "lightbulb": '<path d="M9 18h6"/><path d="M10 21h4"/><path d="M12 3a6 6 0 0 0-3.5 10.9c.7.5 1.1 1.3 1.2 2.1h4.6c.1-.8.5-1.6 1.2-2.1A6 6 0 0 0 12 3z"/>',
    "heart": '<path d="M20.8 5.6a5.1 5.1 0 0 0-7.2 0L12 7.2l-1.6-1.6a5.1 5.1 0 0 0-7.2 7.2l1.6 1.6L12 21.5l7.2-7.1 1.6-1.6a5.1 5.1 0 0 0 0-7.2z"/>',
    "check_circle": '<circle cx="12" cy="12" r="9"/><path d="m8.5 12.5 2.5 2.5 4.5-5"/>',
    "users": '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
    "calendar": '<rect x="3" y="4" width="18" height="17" rx="2"/><path d="M16 2v4"/><path d="M8 2v4"/><path d="M3 10h18"/>',
    "trending_up": '<path d="m3 17 6-6 4 4 8-8"/><path d="M15 7h6v6"/>',
    "trending_down": '<path d="m3 7 6 6 4-4 8 8"/><path d="M15 17h6v-6"/>',
    "piggy_bank": '<path d="M19 10c0-3.3-3.1-6-7-6S5 6.7 5 10c0 1.8.9 3.4 2.4 4.5L7 19h3l.5-2h3l.5 2h3l-.4-4.5c.9-.7 1.6-1.5 2-2.5H21v-2h-2z"/><circle cx="15" cy="9" r="0.8"/>',
    "note": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M8 13h8"/><path d="M8 17h5"/>',
    "spark": '<path d="M12 3l1.9 5.6L19.5 10.5l-5.6 1.9L12 18l-1.9-5.6L4.5 10.5l5.6-1.9L12 3z"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.9 4.9 1.4 1.4"/><path d="m17.7 17.7 1.4 1.4"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m4.9 19.1 1.4-1.4"/><path d="m17.7 6.3 1.4-1.4"/>',
    "moon": '<path d="M21 12.8A9 9 0 1 1 11.2 3 7 7 0 0 0 21 12.8z"/>',
    "droplet": '<path d="M12 2.7S6 9.5 6 14a6 6 0 0 0 12 0c0-4.5-6-11.3-6-11.3z"/>',
    "leaf": '<path d="M11 20A7 7 0 0 1 9.8 6.1C15.5 5 17 4.5 19 2c1 2 2 4.2 2 8 0 5.5-4.8 10-10 10z"/><path d="M2 21c0-3 1.9-5.4 5.1-6C9.5 14.5 12 13 13 12"/>',
    "flower": '<circle cx="12" cy="12" r="3"/><path d="M12 2a3 3 0 0 1 0 6 3 3 0 0 1 0-6z"/><path d="M12 16a3 3 0 0 1 0 6 3 3 0 0 1 0-6z"/><path d="M2 12a3 3 0 0 1 6 0 3 3 0 0 1-6 0z"/><path d="M16 12a3 3 0 0 1 6 0 3 3 0 0 1-6 0z"/>',
    "inbox": '<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.9A2 2 0 0 0 16.7 4H7.3a2 2 0 0 0-1.8 1.1z"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    "utensils": '<path d="M4 3v7a2 2 0 0 0 4 0V3"/><path d="M6 3v18"/><path d="M16 3c0 4 2 5 2 9v9"/>',
    "repeat": '<path d="m17 2 4 4-4 4"/><path d="M3 11v-1a4 4 0 0 1 4-4h14"/><path d="m7 22-4-4 4-4"/><path d="M21 13v1a4 4 0 0 1-4 4H3"/>',
    "tag": '<path d="M12.586 2.586A2 2 0 0 0 11.172 2H4a2 2 0 0 0-2 2v7.172a2 2 0 0 0 .586 1.414l8.704 8.704a2.426 2.426 0 0 0 3.42 0l6.58-6.58a2.426 2.426 0 0 0 0-3.42z"/><circle cx="7.5" cy="7.5" r="1"/>',
    "user": '<path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
    "lock": '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
    "key": '<circle cx="7.5" cy="15.5" r="4.5"/><path d="m21 2-9.6 9.6"/><path d="m15.5 7.5 3 3L22 7l-3-3"/>',
    "activity": '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
}


def esc_html(value) -> str:
    """Escapa cualquier texto dinámico antes de insertarlo en HTML."""
    return html.escape("" if value is None else str(value), quote=True)


def _read_css() -> str:
    try:
        with open(_CSS_PATH, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def load_design_system() -> None:
    """Carga tipografías de Google Fonts y la hoja de estilos global en bloques separados."""
    st.markdown(_GOOGLE_FONTS_HTML, unsafe_allow_html=True)
    css_content = _read_css()
    if css_content:
        st.markdown(f"<style>\n{css_content}\n</style>", unsafe_allow_html=True)


def svg_icon(name: str, size: int = 18, color: str = "currentColor") -> str:
    """Devuelve un SVG inline limpio de estilo Lucide/Material para tarjetas HTML."""
    inner = _SVG_PATHS.get(name, _SVG_PATHS["spark"])
    try:
        safe_size = max(12, min(64, int(size)))
    except (TypeError, ValueError):
        safe_size = 18
    safe_color = esc_html(color or "currentColor")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{safe_size}" height="{safe_size}" '
        f'viewBox="0 0 24 24" fill="none" stroke="{safe_color}" stroke-width="1.8" '
        f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" '
        f'style="display:block;flex-shrink:0;">{inner}</svg>'
    )


def render_badge(text: str, tone: str = "neutral", icon_name: str = "") -> str:
    """Devuelve el HTML de una píldora (badge) segura con texto escapado."""
    safe_tone = tone if tone in _VALID_TONES else "neutral"
    icon_html = svg_icon(icon_name, size=13) if icon_name else ""
    return f'<span class="fg-badge fg-badge-{safe_tone}">{icon_html}{esc_html(text)}</span>'


def render_page_header(title: str, subtitle: str = "", icon_name: str = "home") -> None:
    """Renderiza una cabecera de página unificada con icono SVG y subtítulo opcional."""
    sub_html = f'<p class="fg-page-subtitle">{esc_html(subtitle)}</p>' if subtitle else ""
    markup = "".join([
        '<div class="fg-page-header">',
        f'<div class="fg-page-header-icon">{svg_icon(icon_name, size=22)}</div>',
        '<div class="fg-page-header-body">',
        f'<h1 class="fg-page-title">{esc_html(title)}</h1>',
        sub_html,
        '</div>',
        '</div>',
    ])
    st.markdown(markup, unsafe_allow_html=True)


def render_kpi_card(
    label: str,
    value: str,
    subtitle: str = "",
    icon_name: str = "",
    tone: str = "neutral",
) -> None:
    """Renderiza una tarjeta KPI cálida con tono semántico."""
    safe_tone = tone if tone in _VALID_TONES else "neutral"
    icon_html = (
        f'<span class="fg-kpi-icon">{svg_icon(icon_name, size=16)}</span>'
        if icon_name
        else ""
    )
    sub_html = f'<div class="fg-kpi-sub">{esc_html(subtitle)}</div>' if subtitle else ""
    markup = "".join([
        f'<div class="fg-kpi fg-kpi-{safe_tone}">',
        '<div class="fg-kpi-top">',
        f'<span class="fg-kpi-label">{esc_html(label)}</span>',
        icon_html,
        '</div>',
        f'<div class="fg-kpi-value">{esc_html(value)}</div>',
        sub_html,
        '</div>',
    ])
    st.markdown(markup, unsafe_allow_html=True)


def render_empty_state(title: str, description: str, icon_name: str = "inbox") -> None:
    """Renderiza un estado vacío elegante y coherente."""
    markup = "".join([
        '<div class="fg-empty-state">',
        f'<div class="fg-empty-icon">{svg_icon(icon_name, size=22)}</div>',
        f'<p class="fg-empty-title">{esc_html(title)}</p>',
        f'<p class="fg-empty-desc">{esc_html(description)}</p>',
        '</div>',
    ])
    st.markdown(markup, unsafe_allow_html=True)
