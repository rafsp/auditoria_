# docflow/theme.py
"""
DocFlow - PEERS Brand Theme.
Cores, tipografia e CSS customizado conforme Brand Guide 2024.
"""

# === PALETA PEERS ===
NEUE_BLUE = "#011334"        # Primária 60%
NEUE_LIME = "#E1FF00"        # Primária 30%
SERENE_BLUE = "#D8E8EE"      # Primária 10%
WHITE = "#FFFFFF"

# Secundárias
NEUE_BLUE_02 = "#677185"
NEUE_BLUE_03 = "#99A1AE"
NEUE_BLUE_04 = "#CCD0D6"
NEUE_LIME_02 = "#F3FF99"
NEUE_LIME_03 = "#F9FFCC"
SERENE_BLUE_02 = "#E8F1F5"
SERENE_BLUE_03 = "#EFF6F8"

# Status
SUCCESS = "#22C55E"
WARNING = "#F59E0B"
DANGER = "#EF4444"

# === STREAMLIT PAGE CONFIG ===
PAGE_CONFIG = {
    "page_title": "DocFlow | PEERS",
    "page_icon": "⚡",
    "layout": "wide",
    "initial_sidebar_state": "expanded",
}

# === CSS INJECTION ===
CUSTOM_CSS = f"""
<style>
    @import url('https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;500;600;700&display=swap');

    /* === GLOBAL === */
    .stApp {{
        font-family: 'Outfit', sans-serif;
    }}

    /* === SIDEBAR === */
    section[data-testid="stSidebar"] {{
        background-color: {NEUE_BLUE};
    }}
    section[data-testid="stSidebar"] * {{
        color: {WHITE} !important;
    }}
    section[data-testid="stSidebar"] .stRadio label p {{
        font-size: 0.95rem;
        font-weight: 400;
    }}
    section[data-testid="stSidebar"] .stRadio label[data-checked="true"] p {{
        color: {NEUE_LIME} !important;
        font-weight: 600;
    }}

    /* === HEADER === */
    .peers-header {{
        background: linear-gradient(135deg, {NEUE_BLUE} 0%, {NEUE_BLUE}ee 100%);
        padding: 1.5rem 2rem;
        border-radius: 12px;
        margin-bottom: 1.5rem;
        display: flex;
        align-items: center;
        justify-content: space-between;
    }}
    .peers-header h1 {{
        color: {WHITE};
        font-family: 'Outfit', sans-serif;
        font-weight: 300;
        font-size: 1.8rem;
        margin: 0;
        letter-spacing: -0.02em;
    }}
    .peers-header .tagline {{
        color: {NEUE_LIME};
        font-size: 0.85rem;
        font-weight: 500;
        letter-spacing: 0.08em;
        text-transform: uppercase;
    }}
    .peers-logo {{
        color: {WHITE};
        font-family: 'Outfit', sans-serif;
        font-weight: 700;
        font-size: 1.4rem;
        letter-spacing: 0.15em;
    }}
    .peers-logo span {{
        color: {NEUE_LIME};
    }}

    /* === CARDS === */
    .metric-card {{
        background: {WHITE};
        border: 1px solid {SERENE_BLUE};
        border-radius: 10px;
        padding: 1.2rem 1.5rem;
        text-align: center;
    }}
    .metric-card .value {{
        font-size: 2rem;
        font-weight: 600;
        color: {NEUE_BLUE};
        line-height: 1.2;
    }}
    .metric-card .label {{
        font-size: 0.7rem;
        color: {NEUE_BLUE_02};
        font-weight: 400;
        text-transform: uppercase;
        letter-spacing: 0.05em;
        margin-top: 4px;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }}

    /* === STATUS BADGES === */
    .status-badge {{
        display: inline-block;
        padding: 4px 12px;
        border-radius: 20px;
        font-size: 0.75rem;
        font-weight: 500;
        letter-spacing: 0.03em;
    }}
    .status-pending {{ background: {NEUE_BLUE_04}; color: {NEUE_BLUE}; }}
    .status-processing {{ background: {NEUE_LIME}; color: {NEUE_BLUE}; }}
    .status-completed {{ background: #DCFCE7; color: #166534; }}
    .status-failed {{ background: #FEE2E2; color: #991B1B; }}

    /* === CHECK RESULTS === */
    .check-pass {{
        background: #F0FDF4;
        border-left: 4px solid {SUCCESS};
        padding: 0.8rem 1rem;
        border-radius: 0 8px 8px 0;
        margin-bottom: 8px;
    }}
    .check-fail {{
        background: #FEF2F2;
        border-left: 4px solid {DANGER};
        padding: 0.8rem 1rem;
        border-radius: 0 8px 8px 0;
        margin-bottom: 8px;
    }}
    .check-name {{
        font-weight: 600;
        font-size: 0.9rem;
        color: {NEUE_BLUE};
    }}
    .check-msg {{
        font-size: 0.82rem;
        color: {NEUE_BLUE_02};
        margin-top: 2px;
    }}

    /* === PROGRESS PIPELINE === */
    .pipeline-step {{
        display: inline-flex;
        align-items: center;
        gap: 8px;
        padding: 8px 16px;
        border-radius: 8px;
        font-size: 0.82rem;
        font-weight: 500;
        margin-right: 4px;
    }}
    .step-active {{
        background: {NEUE_LIME};
        color: {NEUE_BLUE};
    }}
    .step-done {{
        background: #DCFCE7;
        color: #166534;
    }}
    .step-pending {{
        background: {SERENE_BLUE_02};
        color: {NEUE_BLUE_03};
    }}
    .step-failed {{
        background: #FEE2E2;
        color: #991B1B;
    }}

    /* === UPLOAD AREA === */
    .stFileUploader > div {{
        border: 2px dashed {NEUE_BLUE_04} !important;
        border-radius: 12px !important;
        background: {SERENE_BLUE_03} !important;
    }}

    /* === BUTTONS === */
    .stButton > button[kind="primary"] {{
        background-color: {NEUE_BLUE} !important;
        color: {WHITE} !important;
        border: none !important;
        border-radius: 8px !important;
        font-family: 'Outfit', sans-serif !important;
        font-weight: 500 !important;
        padding: 0.5rem 2rem !important;
        transition: all 0.2s !important;
    }}
    .stButton > button[kind="primary"]:hover {{
        background-color: {NEUE_BLUE}dd !important;
        box-shadow: 0 4px 12px {NEUE_BLUE}33 !important;
    }}

    /* === TABLES === */
    .stDataFrame th {{
        background-color: {NEUE_BLUE} !important;
        color: {WHITE} !important;
        font-weight: 500 !important;
    }}

    /* === HIDE STREAMLIT DEFAULTS === */
    #MainMenu, footer {{
        visibility: hidden;
    }}
</style>
"""


def render_header():
    """Renderiza o header com branding PEERS."""
    return f"""
    <div class="peers-header">
        <div>
            <img src="https://d3fh32tca5cd7q.cloudfront.net/wp-content/uploads/2025/03/logo.svg"
                 alt="PEERS" style="height:36px;margin-bottom:6px;">
            <h1>DocFlow</h1>
            <div class="tagline">Gestão Inteligente de Documentos Fiscais</div>
        </div>
    </div>
    """


def render_metric_card(value, label):
    """Renderiza card de métrica estilizado."""
    return f"""
    <div class="metric-card">
        <div class="value">{value}</div>
        <div class="label">{label}</div>
    </div>
    """


def render_status_badge(status: str) -> str:
    """Renderiza badge de status."""
    css_class = {
        "pending": "status-pending",
        "ocr": "status-processing",
        "classifying": "status-processing",
        "extracting": "status-processing",
        "validating": "status-processing",
        "completed": "status-completed",
        "failed": "status-failed",
    }.get(status, "status-pending")

    labels = {
        "pending": "Pendente",
        "ocr": "OCR em andamento",
        "classifying": "Classificando",
        "extracting": "Extraindo",
        "validating": "Validando",
        "completed": "Concluído",
        "failed": "Falhou",
    }

    return f'<span class="status-badge {css_class}">{labels.get(status, status)}</span>'


def render_check_result(name: str, passed: bool, message: str) -> str:
    """Renderiza resultado de check de validação."""
    css = "check-pass" if passed else "check-fail"
    icon = "✓" if passed else "✗"
    return f"""
    <div class="{css}">
        <div class="check-name">{icon} {name}</div>
        <div class="check-msg">{message}</div>
    </div>
    """


def render_pipeline_steps(current_status: str) -> str:
    """Renderiza steps do pipeline com status visual."""
    steps = [
        ("OCR", "ocr"),
        ("Classificação", "classifying"),
        ("Extração", "extracting"),
        ("Validação", "validating"),
        ("Concluído", "completed"),
    ]

    order = ["pending", "ocr", "classifying", "extracting", "validating", "completed"]
    current_idx = order.index(current_status) if current_status in order else -1

    html = '<div style="display:flex;gap:4px;flex-wrap:wrap;margin:1rem 0;">'
    for label, step_status in steps:
        step_idx = order.index(step_status) if step_status in order else 99

        if current_status == "failed":
            css = "step-failed"
        elif step_idx < current_idx:
            css = "step-done"
        elif step_idx == current_idx:
            css = "step-active"
        else:
            css = "step-pending"

        html += f'<div class="pipeline-step {css}">{label}</div>'
        if step_status != "completed":
            html += '<span style="color:#CCD0D6;">→</span>'

    html += "</div>"
    return html