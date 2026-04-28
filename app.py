# docflow/app.py
"""
DocFlow - PEERS Consulting + Technology
Webapp para auditoria inteligente de documentos fiscais.
v3: Dashboard com score, tabela de auditorias, detalhes, upload melhorado.
"""
import json
import logging
from datetime import datetime, timezone, timedelta
from calendar import monthrange
import os

import streamlit as st
import plotly.express as px
import plotly.graph_objects as go

from config import settings
from database import (
    init_db, SessionLocal, Company, DocumentBatch, Document,
    ValidationReport, ProcessingStatus, Worker
)
from storage import get_storage, generate_blob_name
from pipeline.report_generator import generate_report_pdf
from theme import (
    PAGE_CONFIG, CUSTOM_CSS, render_header, render_metric_card,
    render_status_badge, render_check_result, render_pipeline_steps,
)
from login_ui import login_ui

# --- Setup ---
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("docflow")

st.set_page_config(**PAGE_CONFIG)
st.markdown(CUSTOM_CSS, unsafe_allow_html=True)
init_db()

LOGO_URL = "https://d3fh32tca5cd7q.cloudfront.net/wp-content/uploads/2025/03/logo.svg"

# --- Custom CSS adicional para v3 ---
st.markdown("""
<style>
    /* Sidebar nav buttons */
    [data-testid="stSidebar"] button {
        text-align: left !important;
        justify-content: flex-start !important;
        padding: 0.4rem 0.8rem !important;
        font-size: 0.85rem !important;
        border-radius: 8px !important;
    }
    [data-testid="stSidebar"] button[kind="secondary"] {
        background: transparent !important;
        border: none !important;
        color: #CCD0D6 !important;
    }
    [data-testid="stSidebar"] button[kind="secondary"]:hover {
        background: rgba(255,255,255,0.08) !important;
        color: #E1FF00 !important;
    }
    [data-testid="stSidebar"] button[kind="primary"] {
        background: rgba(225,255,0,0.12) !important;
        border: none !important;
        color: #E1FF00 !important;
    }

    /* Score circle */
    .score-circle {
        width: 120px; height: 120px; border-radius: 50%;
        display: flex; align-items: center; justify-content: center;
        flex-direction: column; margin: 0 auto;
    }
    .score-circle .score-value {
        font-size: 2rem; font-weight: 700; line-height: 1;
    }
    .score-circle .score-label {
        font-size: 0.65rem; text-transform: uppercase; letter-spacing: 0.05em; margin-top: 2px;
    }
    .score-green { border: 4px solid #22C55E; color: #166534; }
    .score-yellow { border: 4px solid #F59E0B; color: #92400E; }
    .score-red { border: 4px solid #EF4444; color: #991B1B; }

    /* Audit row */
    .audit-row {
        padding: 0.8rem 1rem; border-bottom: 1px solid #EFF6F8;
        display: flex; align-items: center; gap: 1rem;
    }
    .audit-row:hover { background: #F8FAFB; }

    /* Status pills */
    .pill-conforme {
        background: #F0FDF4; color: #166534; padding: 4px 12px;
        border-radius: 20px; font-size: 0.75rem; font-weight: 500; display: inline-block;
    }
    .pill-nao-conforme {
        background: #FEF2F2; color: #991B1B; padding: 4px 12px;
        border-radius: 20px; font-size: 0.75rem; font-weight: 500; display: inline-block;
    }
    .pill-pendente {
        background: #FFFBEB; color: #92400E; padding: 4px 12px;
        border-radius: 20px; font-size: 0.75rem; font-weight: 500; display: inline-block;
    }
    .pill-processando {
        background: #EFF6FF; color: #1E40AF; padding: 4px 12px;
        border-radius: 20px; font-size: 0.75rem; font-weight: 500; display: inline-block;
    }

    /* Check severity */
    .check-warning {
        background: #FFFBEB; border-left: 4px solid #F59E0B;
        padding: 0.8rem 1rem; border-radius: 0 8px 8px 0; margin-bottom: 8px;
    }
    .check-error {
        background: #FEF2F2; border-left: 4px solid #EF4444;
        padding: 0.8rem 1rem; border-radius: 0 8px 8px 0; margin-bottom: 8px;
    }
    .check-success {
        background: #F0FDF4; border-left: 4px solid #22C55E;
        padding: 0.8rem 1rem; border-radius: 0 8px 8px 0; margin-bottom: 8px;
    }

    /* Info card */
    .info-card {
        background: #EFF6FF; border: 1px solid #BFDBFE; border-radius: 8px;
        padding: 1rem; margin-bottom: 1rem;
    }
    .info-card .info-title { font-weight: 600; color: #1E40AF; margin-bottom: 4px; font-size: 0.85rem; }
    .info-card .info-text { color: #3B82F6; font-size: 0.8rem; }

    /* Metric card v3 */
    .metric-v3 {
        background: white; border: 1px solid #D8E8EE; border-radius: 12px;
        padding: 1.2rem; position: relative;
    }
    .metric-v3 .metric-label { font-size: 0.7rem; color: #677185; text-transform: uppercase;
        letter-spacing: 0.04em; margin-bottom: 8px; }
    .metric-v3 .metric-value { font-size: 1.8rem; font-weight: 700; color: #011334; line-height: 1; }
    .metric-v3 .metric-trend { font-size: 0.7rem; margin-top: 6px; }
    .metric-v3 .trend-up { color: #16A34A; }
    .metric-v3 .trend-down { color: #DC2626; }
    .metric-v3 .trend-neutral { color: #677185; }

    /* Doc checklist */
    .doc-check { display: flex; align-items: center; gap: 8px; padding: 6px 0;
        border-bottom: 1px solid #F1F5F9; font-size: 0.85rem; }
    .doc-check-ok { color: #16A34A; }
    .doc-check-fail { color: #DC2626; }
    .doc-check-pending { color: #9CA3AF; }
</style>
""", unsafe_allow_html=True)


# --- Helpers ---
def _score_class(pct):
    if pct >= 80: return "score-green"
    if pct >= 50: return "score-yellow"
    return "score-red"

def _status_pill(status):
    if status == ProcessingStatus.COMPLETED:
        return '<span class="pill-conforme">● Conforme</span>'
    elif status == ProcessingStatus.FAILED:
        return '<span class="pill-nao-conforme">● Não Conforme</span>'
    elif status == ProcessingStatus.PENDING:
        return '<span class="pill-pendente">● Pendente</span>'
    return '<span class="pill-processando">● Processando</span>'

def _batch_score(batch):
    """Calcula score de conformidade do batch."""
    if not batch.report:
        return None
    if batch.report.total == 0:
        return 0
    return round(batch.report.passed / batch.report.total * 100)

def _extract_field(batch, field, default="—"):
    """Extrai campo dos dados de extração do batch."""
    for doc in batch.documents:
        if doc.extracted_data and isinstance(doc.extracted_data, dict):
            val = doc.extracted_data.get(field)
            if val and val != "NÃO IDENTIFICADO":
                return val
            # Tenta dentro de reciboDCTFWeb
            inner = doc.extracted_data.get("reciboDCTFWeb", {})
            if isinstance(inner, dict):
                val = inner.get(field)
                if val and val != "NÃO IDENTIFICADO":
                    return val
    return default

def render_metric_v3(label, value, trend=None, trend_dir="neutral", icon="📊"):
    """Metric card estilo v3."""
    trend_html = ""
    if trend:
        cls = f"trend-{trend_dir}"
        arrow = "↗" if trend_dir == "up" else ("↘" if trend_dir == "down" else "→")
        trend_html = f'<div class="metric-trend {cls}">{arrow} {trend}</div>'
    return f"""
    <div class="metric-v3">
        <div class="metric-label">{icon} {label}</div>
        <div class="metric-value">{value}</div>
        {trend_html}
    </div>
    """

def render_filters(session, show_flow=False):
    """Filtros de empresa, período e fluxo."""
    
    num_cols = 3 if show_flow else 2
    cols = st.columns(num_cols)

    with cols[0]:
        now = datetime.now()
        months = ["Todos os períodos"] + [
            (now - timedelta(days=30 * i)).strftime("%m/%Y") for i in range(61)
        ]
        period = st.selectbox("📅 Período", months, key="f_period")

    flow = None
    if show_flow:
        with cols[1]:
            flow = st.selectbox("📁 Fluxo", ["Todos", "auditoria-opin", "recebimento", "parcelamento", "compensacao", "fgts"], key="f_flow")
            flow = None if flow == "Todos" else flow

    status_col = cols[2 if show_flow else 1]
    with status_col:
        status_filter = st.selectbox("📋 Status", ["Todos", "Conforme", "Não Conforme", "Pendente"], key="f_status")

    period_return = None
    if period != "Todos os períodos":
        period_return = period

    return period_return, flow, status_filter

def query_batches(session, period=None, flow=None, status=None, limit=50):
    q = session.query(DocumentBatch)
    if period:
        q = q.filter(DocumentBatch.periodo == period)
    if flow:
        q = q.filter(DocumentBatch.flow_type == flow)
    if status == "Conforme":
        q = q.filter(DocumentBatch.status == ProcessingStatus.COMPLETED)
    elif status == "Não Conforme":
        q = q.filter(DocumentBatch.status == ProcessingStatus.FAILED)
    elif status == "Pendente":
        q = q.filter(DocumentBatch.status == ProcessingStatus.PENDING)

    return q.order_by(DocumentBatch.created_at.desc()).limit(limit).all()

def detect_ext(filename: str) -> str:
    return os.path.splitext(filename.lower())[1]


def page_login():
    """Tela de login com brand PEERS — fundo escuro, card centralizado."""
    st.markdown("""
    <style>
        [data-testid="stSidebar"] { display: none; }
        [data-testid="stSidebarCollapsedControl"] { display: none; }
        [data-testid="stAppViewContainer"] {
            background: linear-gradient(135deg, #011334 0%, #0a2a5c 50%, #011334 100%);
        }
        [data-testid="stMain"] {
            display: flex; align-items: center; justify-content: center; min-height: 100vh;
        }
        .login-card {
            background: white; border-radius: 20px; padding: 3rem 2.5rem;
            max-width: 400px; width: 100%; margin: 0 auto;
            box-shadow: 0 20px 60px rgba(0,0,0,0.3);
        }
        .login-logo {
            text-align: center; margin-bottom: 2rem;
        }
        .login-title {
            text-align: center; color: #011334; font-size: 1.5rem;
            font-weight: 700; margin-bottom: 4px;
        }
        .login-subtitle {
            text-align: center; color: #677185; font-size: 0.85rem;
            margin-bottom: 2rem;
        }
        .login-footer {
            text-align: center; margin-top: 2rem;
            font-size: 0.7rem; color: rgba(255,255,255,0.4);
        }
        /* Fix form styling inside card */
        .login-card .stTextInput > div > div { border-radius: 10px; }
        .login-card .stFormSubmitButton > button {
            border-radius: 10px; font-weight: 600; padding: 0.6rem;
            background: #011334 !important; border: none !important;
        }
        .login-card .stFormSubmitButton > button:hover {
            background: #0a2a5c !important;
        }
    </style>
    """, unsafe_allow_html=True)

    _, col_center, _ = st.columns([1.2, 2, 1.2])

    with col_center:
        st.markdown(
            f'<div class="login-logo">'
            f'<img src="{LOGO_URL}" alt="PEERS" style="height:44px;"></div>',
            unsafe_allow_html=True
        )

        st.markdown('<div class="login-title">DocFlow</div>', unsafe_allow_html=True)
        st.markdown('<div class="login-subtitle">Gestão Inteligente de Documentos Fiscais</div>', unsafe_allow_html=True)

        login_ui()            

    st.markdown(
        '<div class="login-footer">PEERS Consulting + Technology © 2026</div>',
        unsafe_allow_html=True
    )


# --- Auth guard ---
if not st.session_state.get("authenticated"):
    page_login()
    st.stop()


# --- Sidebar ---
if "current_page" not in st.session_state:
    st.session_state["current_page"] = "Dashboard"

with st.sidebar:
    st.markdown(
        f'<div style="text-align:center;padding:1rem 0 1.5rem;">'
        f'<img src="{LOGO_URL}" alt="PEERS" style="height:36px;">'
        f'<div style="font-size:0.65rem;color:#99A1AE;letter-spacing:0.06em;margin-top:4px;">'
        f'CONSULTING + TECHNOLOGY</div></div>',
        unsafe_allow_html=True
    )

    st.markdown("**PRINCIPAL**")
    for p in ["Dashboard", "Auditorias", "Colaboradores", "Relatórios", "Empresas"]:
        is_active = st.session_state["current_page"] == p
        btn_type = "primary" if is_active else "secondary"
        if st.button(p, key=f"nav_{p}", use_container_width=True, type=btn_type):
            st.session_state["current_page"] = p
            st.session_state.pop("nav_override", None)
            st.rerun()

    st.divider()
    st.markdown("**GESTÃO**")
    for p in ["Upload", "Processamento"]:
        is_active = st.session_state["current_page"] == p
        btn_type = "primary" if is_active else "secondary"
        if st.button(p, key=f"nav_{p}", use_container_width=True, type=btn_type):
            st.session_state["current_page"] = p
            st.session_state.pop("nav_override", None)
            st.rerun()

    st.divider()
    st.caption(f"DocFlow v{settings.app_version}")

    # User info + logout
    st.divider()
    user_name = st.session_state.get("user_name", "")
    user_email = st.session_state.get("user_email", "")
    initials = "".join([n[0] for n in user_name.split()[:2]]).upper() if user_name else "?"

    st.markdown(
        f'<div style="display:flex;align-items:center;gap:8px;padding:4px 0;">'
        f'<div style="width:32px;height:32px;border-radius:50%;background:#E1FF00;color:#011334;'
        f'display:flex;align-items:center;justify-content:center;font-size:0.75rem;font-weight:700;">'
        f'{initials}</div>'
        f'<div><div style="font-size:0.8rem;color:white;font-weight:500;">{user_name}</div>'
        f'<div style="font-size:0.65rem;color:#99A1AE;">{user_email}</div></div></div>',
        unsafe_allow_html=True
    )

    if st.button("Sair", key="logout", use_container_width=True):
        for key in ["authenticated", "user_email", "user_name", "user_role", "current_page"]:
            st.session_state.pop(key, None)
        st.rerun()

final_page = st.session_state["current_page"]


# ============================================
# DASHBOARD
# ============================================
def page_dashboard():
    session = SessionLocal()
    try:
        # Header
        st.markdown(
            f'<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:1.5rem;">'
            f'<div><h2 style="margin:0;color:#011334;">Dashboard</h2>'
            f'<p style="color:#677185;font-size:0.85rem;margin:0;">Visão geral das auditorias e métricas de conformidade</p></div>'
            f'</div>', unsafe_allow_html=True
        )

        # Filtros
        period, flow, status = render_filters(session, show_flow=True)
        batches = query_batches(session, period, flow, status, limit=500)

        st.markdown("<br>", unsafe_allow_html=True)

        # === MÉTRICAS ===
        total_batches = len(batches)
        completed = [b for b in batches if b.status == ProcessingStatus.COMPLETED]
        failed = [b for b in batches if b.status == ProcessingStatus.FAILED]
        total_docs = sum(len(b.documents) for b in batches)

        # Score geral
        total_checks = sum(b.report.total for b in completed if b.report)
        total_passed = sum(b.report.passed for b in completed if b.report)
        overall_score = round(total_passed / total_checks * 100) if total_checks else 0

        # Violações
        violations = sum(b.report.failed for b in completed if b.report)

        cols = st.columns(4)
        with cols[0]:
            st.markdown(render_metric_v3("Total Auditado", str(total_batches), icon="📋"), unsafe_allow_html=True)
        with cols[1]:
            st.markdown(render_metric_v3("Violações", str(violations), icon="⚠️"), unsafe_allow_html=True)
        with cols[2]:
            pending = sum(1 for b in batches if b.status == ProcessingStatus.PENDING)
            st.markdown(render_metric_v3("Pendente Revisão", str(pending), icon="🔍"), unsafe_allow_html=True)
        with cols[3]:
            st.markdown(render_metric_v3("Taxa de Conformidade", f"{overall_score}%", icon="✅"), unsafe_allow_html=True)

        st.markdown("<br>", unsafe_allow_html=True)

        if not batches:
            st.info("Nenhum processamento encontrado para os filtros selecionados.")
            return

        # === GRÁFICOS ===
        g1, g2 = st.columns([3, 2])

        with g1:
            # Volume de auditoria por dia
            timeline = {}
            for b in batches:
                if b.created_at:
                    day = b.created_at.strftime("%d/%m")
                    timeline[day] = timeline.get(day, 0) + len(b.documents)

            if timeline:
                days = list(reversed(list(timeline.keys())))
                vals = [timeline[d] for d in days]
                fig = go.Figure(data=[go.Bar(
                    x=days, y=vals,
                    marker_color=["#011334" if v == max(vals) else "#D8E8EE" for v in vals],
                    text=vals, textposition="outside", textfont_size=10,
                )])
                fig.update_layout(
                    title="Volume de Auditoria", title_font_size=14,
                    font=dict(family="Outfit, sans-serif", color="#011334"),
                    paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                    margin=dict(l=20, r=20, t=40, b=20), height=300,
                    yaxis=dict(showgrid=True, gridcolor="#EFF6F8"),
                    showlegend=False,
                )
                st.plotly_chart(fig, use_container_width=True)

        with g2:
            # Motivos de não conformidade
            st.markdown("**Motivos de Não Conformidade**")
            st.caption("Principais razões para rejeição")

            fail_reasons = {}
            for b in completed:
                if b.report and b.report.checks:
                    for c in b.report.checks:
                        if not c.get("passed"):
                            name = c.get("title") if "title" in c else c.get("name")
                            fail_reasons[name] = fail_reasons.get(name, 0) + 1

            if fail_reasons:
                sorted_reasons = sorted(fail_reasons.items(), key=lambda x: -x[1])[:5]
                for name, count in sorted_reasons:
                    pct = min(count / max(1, len(completed)) * 100, 100)
                    color = "#EF4444" if pct > 30 else "#F59E0B" if pct > 15 else "#22C55E"
                    st.markdown(
                        f'<div style="display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid #F1F5F9;">'
                        f'<span style="font-size:0.85rem;color:#011334;">{name}</span>'
                        f'<span style="font-size:0.8rem;color:#677185;">{count} docs</span></div>',
                        unsafe_allow_html=True
                    )
                    st.progress(pct / 100)
            else:
                st.success("Nenhuma violação encontrada!")

        # === ÚLTIMAS AUDITORIAS ===
        st.markdown("<br>", unsafe_allow_html=True)
        st.markdown("**Últimas Auditorias**")
        st.caption("Resultados dos processamentos recentes")

        # Cabeçalho da tabela
        hcols = st.columns([0.8, 2.5, 2, 2, 1.5, 1.5, 1])
        with hcols[0]: st.caption("STATUS")
        with hcols[1]: st.caption("EMPRESA")
        with hcols[2]: st.caption("FLUXO")
        with hcols[3]: st.caption("PERÍODO")
        with hcols[4]: st.caption("CONFIANÇA IA")
        with hcols[5]: st.caption("DATA")
        with hcols[6]: st.caption("AÇÃO")

        for b in batches[:10]:
            company_name = b.company.name if b.company else "—"
            score = _batch_score(b)
            periodo = _extract_field(b, "periodo_de_apuracao")
            if periodo == "—" and b.periodo:
                periodo = b.periodo

            rcols = st.columns([0.8, 2.5, 2, 2, 1.5, 1.5, 1])
            with rcols[0]:
                st.markdown(_status_pill(b.status), unsafe_allow_html=True)
            with rcols[1]:
                st.markdown(f"**{company_name[:30]}**")
            with rcols[2]:
                st.caption(b.flow_type or "—")
            with rcols[3]:
                st.caption(periodo)
            with rcols[4]:
                if score is not None:
                    color = "#16A34A" if score >= 80 else "#F59E0B" if score >= 50 else "#DC2626"
                    st.markdown(f'<span style="color:{color};font-weight:600;">{score}%</span>', unsafe_allow_html=True)
                else:
                    st.caption("—")
            with rcols[5]:
                st.caption(b.created_at.strftime("%d/%m/%Y") if b.created_at else "—")
            with rcols[6]:
                if st.button("👁", key=f"view_{b.id}", help="Ver detalhes"):
                    st.session_state["detail_batch_id"] = b.id
                    st.session_state["nav_override"] = "Detalhes"
                    st.rerun()

    finally:
        session.close()


# ============================================
# AUDITORIAS (tabela com filtros)
# ============================================
def page_auditorias():
    session = SessionLocal()
    try:
        st.markdown(
            '<h2 style="color:#011334;margin-bottom:4px;">Análise de Documentos</h2>'
            '<p style="color:#677185;font-size:0.85rem;">Pesquise e filtre documentos auditados por IA</p>',
            unsafe_allow_html=True
        )

        period, flow, status = render_filters(session, show_flow=True)
        batches = query_batches(session, period, flow, status, limit=500)

        st.markdown("<br>", unsafe_allow_html=True)

        if not batches:
            st.info("Nenhuma auditoria encontrada.")
            return

        # Tabela
        for b in batches:
            company_name = b.company.name if b.company else "—"
            score = _batch_score(b)
            periodo = _extract_field(b, "periodo_de_apuracao")
            cnpj = _extract_field(b, "cnpj")
            n_docs = len(b.documents)

            # Violações
            violations_list = []
            if b.report and b.report.checks:
                violations_list = [c.get("title") if "title" in c else c.get("name") for c in b.report.checks if not c.get("passed")]

            with st.container():
                c1, c2, c3, c4, c5 = st.columns([1, 3, 2, 2, 1.5])
                with c1:
                    st.markdown(_status_pill(b.status), unsafe_allow_html=True)
                with c2:
                    st.markdown(f"**{company_name}**")
                    st.caption(f"CNPJ: {cnpj} · {n_docs} doc(s)")
                with c3:
                    st.caption(f"🔄 {b.flow_type} · {periodo}")
                    if violations_list:
                        st.markdown(
                            f'<span style="color:#DC2626;font-size:0.75rem;">⚠ {violations_list[0]}</span>',
                            unsafe_allow_html=True
                        )
                with c4:
                    if score is not None:
                        color = "#16A34A" if score >= 80 else "#F59E0B" if score >= 50 else "#DC2626"
                        st.markdown(
                            f'<div style="text-align:center;">'
                            f'<span style="font-size:1.2rem;font-weight:700;color:{color};">{score}%</span>'
                            f'<br><span style="font-size:0.65rem;color:#677185;">Confiança IA</span></div>',
                            unsafe_allow_html=True
                        )
                with c5:
                    if st.button("Ver detalhes", key=f"aud_{b.id}"):
                        st.session_state["detail_batch_id"] = b.id
                        st.session_state["nav_override"] = "Detalhes"
                        st.rerun()
                st.divider()

    finally:
        session.close()


# ============================================
# DETALHES DA AUDITORIA
# ============================================
def page_detalhes():
    batch_id = st.session_state.get("detail_batch_id")
    if not batch_id:
        st.warning("Nenhuma auditoria selecionada. Volte ao Dashboard.")
        if st.button("← Voltar"):
            st.session_state.pop("nav_override", None)
            st.rerun()
        return

    session = SessionLocal()
    try:
        batch = session.query(DocumentBatch).get(batch_id)
        if not batch:
            st.error("Batch não encontrado.")
            return

        periodo = batch.periodo if batch.periodo else "—"
        score = _batch_score(batch)

        # Breadcrumb
        col_back, col_title = st.columns([1, 10])
        with col_back:
            if st.button("← Voltar"):
                st.session_state.pop("nav_override", None)
                st.rerun()
        with col_title:
            st.markdown(
                f'<span style="color:#677185;font-size:0.8rem;">Dashboard > Auditorias > </span>'
                f'<span style="font-weight:600;font-size:0.8rem;">Auditoria #{batch_id}</span>',
                unsafe_allow_html=True
            )

        st.markdown(f'<h2 style="color:#011334;">Detalhes da Análise #{batch_id}</h2>', unsafe_allow_html=True)

        # === LAYOUT: 3 colunas ===
        left, center, right = st.columns([2, 4, 2.5])

        # --- COLUNA ESQUERDA: Info + Score ---
        with left:
            # Info da empresa
            st.markdown(
                f'<div style="background:#F8FAFB;border-radius:12px;padding:1.2rem;margin-bottom:1rem;">'
                f'<div style="font-weight:700;color:#011334;font-size:1rem;margin-bottom:8px;">Dados da Auditoria</div>'
                f'<div style="font-size:0.8rem;color:#677185;margin-bottom:4px;">Período</div>'
                f'<div style="font-size:0.85rem;color:#011334;margin-bottom:8px;">{periodo}</div>'
                f'<div style="font-size:0.8rem;color:#677185;margin-bottom:4px;">Fluxo</div>'
                f'<div style="font-size:0.85rem;color:#011334;">{batch.flow_type}</div>'
                f'</div>',
                unsafe_allow_html=True
            )

            # Score circular
            if score is not None:
                cls = _score_class(score)
                st.markdown(
                    f'<div style="background:#F8FAFB;border-radius:12px;padding:1.2rem;text-align:center;">'
                    f'<div style="font-weight:700;color:#011334;font-size:0.9rem;margin-bottom:12px;">Saúde da Conformidade</div>'
                    f'<div class="score-circle {cls}">'
                    f'<div class="score-value">{score}%</div>'
                    f'<div class="score-label">SCORE</div></div>'
                    f'<div style="font-size:0.75rem;color:#677185;margin-top:8px;">'
                    f'Baseado em {batch.report.total if batch.report else 0} verificações</div>'
                    f'</div>',
                    unsafe_allow_html=True
                )

        # --- COLUNA CENTRAL: Checks detalhados ---
        with center:
            checks = batch.report.checks if batch.report else []

            # Tabs
            all_checks = len(checks)
            violated = sum(1 for c in checks if not c.get("passed"))
            validated = sum(1 for c in checks if c.get("passed"))
            doc_types = set([c["process_key"] for c in checks])

            tab1, tab2, tab3 = st.tabs([
                f"Todas ({all_checks})",
                f"Violações ({violated})",
                f"Validados ({validated})"
            ])

            def render_check_card(check):
                is_pass = check.get("passed", False)
                css_class = "check-success" if is_pass else "check-error"
                icon = "✅" if is_pass else "❌"
                st.markdown(
                    f'<div class="{css_class}">'
                    f'<div style="font-weight:600;font-size:0.9rem;color:#011334;">{icon} {check["title"]}</div>'
                    f'<div style="font-size:0.8rem;color:#677185;margin-top:4px;">{check.get("description", "")}</div>'
                    f'</div>',
                    unsafe_allow_html=True
                )
                if check.get("details"):
                    with st.expander("Ver dados comparados"):
                        st.json(check["details"])

            with tab1:
                for type in doc_types:
                    with st.expander(f"{type}:"):
                        _ = [render_check_card(c) for c in checks if c["process_key"] == type]
                        
            with tab2:
                for type in doc_types:
                    with st.expander(f"{type}:"):
                        failed = [c for c in checks if (not c.get("passed")) and (c["process_key"] == type)]
                        if failed:
                            for c in failed:
                                render_check_card(c)
                        else:
                            st.success("Nenhuma violação encontrada!")

            with tab3:
                for type in doc_types:
                    with st.expander(f"{type}:"):
                        passed = [c for c in checks if c.get("passed") and c["process_key"] == type]
                        for c in passed:
                            render_check_card(c)

        # --- COLUNA DIREITA: Checklist de documentos ---
        with right:
            st.markdown(
                '<div style="font-weight:700;color:#011334;font-size:0.9rem;margin-bottom:12px;">'
                'Checklist de Documentos</div>',
                unsafe_allow_html=True
            )

            for doc in batch.documents:
                icon = "✅" if doc.status == ProcessingStatus.COMPLETED else (
                    "❌" if doc.status == ProcessingStatus.FAILED else "⏳"
                )
                doc_type_label = (doc.doc_type or "não classificado").replace("_", " ").title()
                st.markdown(
                    f'<div class="doc-check">'
                    f'<span>{icon}</span>'
                    f'<span style="color:#011334;">{doc_type_label}</span>'
                    f'</div>',
                    unsafe_allow_html=True
                )

                # Dados extraídos expandíveis
                if doc.extracted_data:
                    with st.expander(f"📄 {doc.original_filename}"):
                        st.json(doc.extracted_data)

            # Downloads
            st.markdown("<br>", unsafe_allow_html=True)
            if batch.report:
                try:
                    pdf_bytes = generate_report_pdf(
                        periodo=periodo,
                        flow_type=batch.flow_type, checks=checks,
                        total_docs=len(batch.documents),
                    )
                    st.download_button("📥 Gerar Relatório PDF", data=pdf_bytes,
                        file_name=f"relatorio_{batch_id}.pdf", mime="application/pdf",
                        type="primary", use_container_width=True, key=f"pdf_det_{batch_id}")
                except Exception as e:
                    st.warning(f"Erro PDF: {e}")

                report_json = json.dumps(checks, ensure_ascii=False, indent=2)
                st.download_button("📥 Download JSON", data=report_json,
                    file_name=f"relatorio_{batch_id}.json", mime="application/json",
                    use_container_width=True, key=f"json_det_{batch_id}")

    finally:
        session.close()


# ============================================
# UPLOAD
# ============================================
def page_upload():
    SUPPORTED_EXTS = [".pdf", ".docx", ".xlsx", ".xlsm", ".png", ".jpg", ".jpeg"]
    session = SessionLocal()
    try:
        st.markdown(
            '<h2 style="color:#011334;margin-bottom:4px;">Upload de Arquivos</h2>'
            '<p style="color:#677185;font-size:0.85rem;">'
            'Faça o upload de documentos fiscais de terceiros. '
            'Nossa IA cruzará automaticamente os dados para auditoria de conformidade.</p>',
            unsafe_allow_html=True
        )

        # Layout: Parâmetros | Upload area
        param_col, upload_col = st.columns([1, 2])

        with param_col:
            st.markdown(
                '<div style="font-weight:600;color:#011334;font-size:0.9rem;margin-bottom:12px;">'
                '⚩️ Parâmetros da Auditoria</div>',
                unsafe_allow_html=True
            )
            now = datetime.now()

            # Período (3 meses futuro + atual + 5 anos passado)
            y, m = now.year, now.month
            if m > 12:
                y += 1
                m -= 12

            months = []
            for _ in range(61):
                months.append(f"{m:02d}/{y}")
                m -= 1
                if m == 0:
                    m = 12
                    y -= 1

            selected_period = st.selectbox("📅 Período", months)
            flow_type = st.selectbox(
                "📁 Fluxo",
                ["auditoria-opin", "recebimento", "parcelamento", "compensacao", "fgts", "outro"],
            )

            # ----------------------------------------------------------------
            # Campos extras quando flow_type == "outro"
            # ----------------------------------------------------------------
            if flow_type == "outro":
                st.markdown(
                    '<div style="font-weight:600;color:#011334;font-size:0.85rem;'
                    'margin:12px 0 6px;">'
                    '🗂️ Schemas de Extração</div>',
                    unsafe_allow_html=True
                )
                st.markdown(
                    '<div style="font-size:0.78rem;color:#677185;margin-bottom:10px;">'
                    'Cada schema define os campos que a IA deve extrair dos documentos. '
                    'Adicione um schema por tipo de documento esperado no lote.</div>',
                    unsafe_allow_html=True
                )

                # Inicializa lista de schemas na session_state
                if "outro_schemas" not in st.session_state:
                    st.session_state["outro_schemas"] = [
                        {"name": "", "schema_text": ""}
                    ]

                schemas_to_remove = []
                for idx, schema_entry in enumerate(st.session_state["outro_schemas"]):
                    with st.container():
                        st.markdown(
                            f'<div style="background:#F0F4FF;border-radius:8px;'
                            f'padding:10px 12px;margin-bottom:8px;">'
                            f'<span style="font-size:0.78rem;font-weight:600;color:#011334;">'
                            f'Schema #{idx + 1}</span></div>',
                            unsafe_allow_html=True
                        )
                        name_col, rm_col = st.columns([4, 1])
                        with name_col:
                            schema_entry["name"] = st.text_input(
                                "Nome do schema",
                                value=schema_entry["name"],
                                placeholder="Ex: Nota Fiscal, Contrato, Relatório...",
                                key=f"outro_schema_name_{idx}",
                                label_visibility="collapsed",
                            )
                        with rm_col:
                            if len(st.session_state["outro_schemas"]) > 1:
                                if st.button("✕", key=f"rm_schema_{idx}",
                                             use_container_width=True,
                                             help="Remover schema"):
                                    schemas_to_remove.append(idx)

                        SCHEMA_PLACEHOLDER = (
                            '{\n'
                            '  "numero": "Número do documento",\n'
                            '  "data": "Data de emissão",\n'
                            '  "valor_total": "Valor total em reais"\n'
                            '}'
                        )
                        schema_entry["schema_text"] = st.text_area(
                            "JSON do schema",
                            value=schema_entry["schema_text"],
                            placeholder=SCHEMA_PLACEHOLDER,
                            height=130,
                            key=f"outro_schema_body_{idx}",
                            label_visibility="collapsed",
                            help="Cole aqui o JSON com os campos a extrair.",
                        )

                # Remove schemas marcados (sem alterar índices durante o loop)
                for idx in reversed(schemas_to_remove):
                    st.session_state["outro_schemas"].pop(idx)
                    st.rerun()

                if st.button("➕ Adicionar Schema", use_container_width=True):
                    st.session_state["outro_schemas"].append({"name": "", "schema_text": ""})
                    st.rerun()

                st.divider()

                # Prompt de validação
                st.markdown(
                    '<div style="font-weight:600;color:#011334;font-size:0.85rem;margin-bottom:6px;">'
                    '🔍 Prompt de Validação</div>',
                    unsafe_allow_html=True
                )
                outro_prompt = st.text_area(
                    "Prompt",
                    value=st.session_state.get("outro_prompt", ""),
                    placeholder=(
                        "Descreva as verificações que devem ser realizadas.\n"
                        "Ex: Verifique se o valor total da nota fiscal coincide com a soma "
                        "dos itens. Verifique se a data de emissão está dentro do período "
                        "selecionado. Sinalize qualquer campo obrigatório ausente."
                    ),
                    height=150,
                    label_visibility="collapsed",
                    key="outro_prompt_input",
                )
                st.session_state["outro_prompt"] = outro_prompt

                st.markdown(
                    '<div class="info-card">'
                    '<div class="info-title">ℹ️ Como funciona</div>'
                    '<div class="info-text">'
                    'Os <b>schemas</b> definem os campos a extrair de cada documento. '
                    'O <b>prompt</b> instrui um agente de IA a inspecionar os dados '
                    'extraídos e registrar verificações estruturadas — do mesmo '
                    'formato das auditorias padrão.</div></div>',
                    unsafe_allow_html=True
                )

            else:
                # Aviso padrão para fluxos mapeados
                st.markdown(
                    f'<div class="info-card">'
                    f'<div class="info-title">ℹ️ Aviso de Validação</div>'
                    f'<div class="info-text">Os arquivos enviados devem corresponder ao fluxo selecionado. '
                    f'Divergências serão sinalizadas automaticamente.</div></div>',
                    unsafe_allow_html=True
                )

        with upload_col:
            # Exibe arquivos que já estão neste lote, caso ele exista
            existing_batch = session.query(DocumentBatch).filter(
                DocumentBatch.periodo == selected_period,
                DocumentBatch.flow_type == flow_type
            ).first()

            if existing_batch and existing_batch.documents:
                st.markdown(f"**Arquivos já anexados neste lote (#{existing_batch.id})**")
                for doc in list(existing_batch.documents):
                    dc1, dc2 = st.columns([5, 1])
                    with dc1:
                        st.caption(f"📄 {doc.original_filename}")
                    with dc2:
                        if st.button("Excluir", key=f"del_upd_{doc.id}", use_container_width=True):
                            session.delete(doc)
                            session.commit()
                            st.rerun()
                st.divider()

            uploaded_files = st.file_uploader(
                "Arraste os novos arquivos aqui ou selecione",
                type=["pdf", "docx", "xlsx", "xlsm", "jpg", "jpeg", "png"],
                accept_multiple_files=True,
                help="Suporte: PDF, DOCX, XLSX e XLSM. Tamanho máximo: 50MB.",
            )

            if uploaded_files:
                st.markdown(f"**Fila de Upload** · {len(uploaded_files)} Arquivo(s)")

                for f in uploaded_files:
                    size_mb = len(f.getvalue()) / (1024 * 1024)
                    valid = detect_ext(f.name) in SUPPORTED_EXTS
                    icon = "✅" if valid else "❌"
                    status_text = f"{size_mb:.1f} MB" if valid else "Tipo inválido"

                    st.markdown(
                        f'<div style="display:flex;justify-content:space-between;align-items:center;'
                        f'padding:8px 12px;background:#F8FAFB;border-radius:8px;margin-bottom:4px;">'
                        f'<span style="font-size:0.85rem;">📄 {f.name}</span>'
                        f'<span style="font-size:0.75rem;color:#677185;">{icon} {status_text}</span></div>',
                        unsafe_allow_html=True
                    )

                if st.button("🚀 Iniciar Upload", type="primary", use_container_width=True):
                    # --------------------------------------------------------
                    # Validação dos campos 'outro' antes do upload
                    # --------------------------------------------------------
                    outro_errors = []
                    parsed_schemas = []

                    if flow_type == "outro":
                        schemas_list = st.session_state.get("outro_schemas", [])
                        if not schemas_list:
                            outro_errors.append("❌ Adicione ao menos um schema de extração.")
                        else:
                            for i_s, s in enumerate(schemas_list):
                                if not s["name"].strip():
                                    outro_errors.append(
                                        f"❌ Schema #{i_s+1}: o nome não pode estar vazio."
                                    )
                                try:
                                    parsed = json.loads(s["schema_text"])
                                    parsed_schemas.append({"name": s["name"].strip(), "schema": parsed})
                                except (json.JSONDecodeError, ValueError):
                                    outro_errors.append(
                                        f"❌ Schema #{i_s+1} \u201c{s['name'] or 'sem nome'}\u201d: JSON inválido."
                                    )

                        raw_prompt = st.session_state.get("outro_prompt", "").strip()
                        if not raw_prompt:
                            outro_errors.append("❌ O prompt de validação não pode estar vazio.")

                    if outro_errors:
                        for err in outro_errors:
                            st.error(err)
                        st.stop()

                    storage = get_storage()

                    # Verifica se já existe um batch para este período e fluxo
                    batch = session.query(DocumentBatch).filter(
                        DocumentBatch.periodo == selected_period,
                        DocumentBatch.flow_type == flow_type
                    ).first()

                    if batch:
                        batch.status = ProcessingStatus.PENDING
                        batch.error_message = None
                        if flow_type == "outro":
                            batch.custom_schemas = parsed_schemas
                            batch.custom_prompt  = st.session_state.get("outro_prompt", "").strip()
                    else:
                        batch_kwargs = dict(
                            periodo=selected_period,
                            flow_type=flow_type,
                            status=ProcessingStatus.PENDING,
                        )
                        if flow_type == "outro":
                            batch_kwargs["custom_schemas"] = parsed_schemas
                            batch_kwargs["custom_prompt"]  = st.session_state.get("outro_prompt", "").strip()
                        batch = DocumentBatch(**batch_kwargs)
                        session.add(batch)

                    session.flush()

                    progress = st.progress(0, text="Fazendo upload...")
                    total = len(uploaded_files)

                    for i, file in enumerate(uploaded_files):
                        if detect_ext(file.name) not in SUPPORTED_EXTS:
                            continue
                        blob_name = generate_blob_name(selected_period.replace("/", "-"), file.name)
                        file_bytes = file.read()
                        blob_path = storage.upload(file_bytes, blob_name)
                        doc = Document(
                            batch_id=batch.id,
                            original_filename=file.name,
                            file_extension=detect_ext(file.name),
                            blob_path=blob_path,
                            status=ProcessingStatus.PENDING,
                        )
                        session.add(doc)
                        progress.progress((i + 1) / total, text=f"Upload: {file.name}")

                    session.commit()
                    st.success(
                        f"✅ Upload concluído! Batch #{batch.id} criado com {len(uploaded_files)} documento(s). "
                        f"Acesse 'Processamento' para executar a auditoria."
                    )

    finally:
        session.close()


# ============================================
# PROCESSAMENTO
# ============================================
def page_processamento():
    session = SessionLocal()
    try:
        st.markdown('<h2 style="color:#011334;">Pipeline de Processamento</h2>', unsafe_allow_html=True)

        period, flow, status = render_filters(session, show_flow=True)
        batches = query_batches(session, period, flow, status, limit=20)

        if not batches:
            st.info("Nenhum batch encontrado.")
            return

        for batch in batches:
            periodo = batch.periodo if batch.periodo else "—"

            with st.expander(
                f"Batch #{batch.id} — {periodo} ({batch.flow_type})",
                expanded=(batch.status != ProcessingStatus.COMPLETED)
            ):
                st.markdown(render_pipeline_steps(batch.status.value), unsafe_allow_html=True)

                if batch.error_message:
                    st.error(f"Erro: {batch.error_message}")

                for doc in batch.documents:
                    c1, c2, c3 = st.columns([3, 2, 2])
                    with c1: st.caption(f"📄 {doc.original_filename}")
                    with c2: st.caption(f"Tipo: {doc.doc_type or '—'}")
                    with c3: st.markdown(render_status_badge(doc.status.value), unsafe_allow_html=True)

                b1, b2 = st.columns(2)
                with b1:
                    if batch.status in (ProcessingStatus.PENDING, ProcessingStatus.FAILED, ProcessingStatus.COMPLETED) and batch.documents:
                        if st.button("▶ Executar pipeline", key=f"run_{batch.id}", type="primary"):
                            status_container = st.status("Iniciando pipeline...", expanded=True)
                            try:
                                from pipeline.orchestrator import process_batch

                                def _update(status, msg=""):
                                    labels = {
                                        ProcessingStatus.OCR: "🔍 OCR — Lendo documentos...",
                                        ProcessingStatus.CLASSIFYING: "🏷️ Classificação — Identificando tipos...",
                                        ProcessingStatus.EXTRACTING: "📋 Extração — Extraindo dados...",
                                        ProcessingStatus.VALIDATING: "✅ Validação — Cruzando informações...",
                                        ProcessingStatus.COMPLETED: "🎉 Concluído!",
                                        ProcessingStatus.FAILED: "❌ Falha no processamento",
                                    }
                                    label = labels.get(status, str(status))
                                    if msg:
                                        label = f"{label} {msg}"
                                    status_container.update(label=label)

                                process_batch(batch.id, callback=_update)
                                status_container.update(label="✅ Pipeline concluído!", state="complete")
                                st.rerun()
                            except Exception as e:
                                status_container.update(label=f"❌ Erro: {e}", state="error")
                with b2:
                    if batch.status == ProcessingStatus.COMPLETED:
                        if st.button("👁 Ver detalhes", key=f"det_{batch.id}"):
                            st.session_state["detail_batch_id"] = batch.id
                            st.session_state["nav_override"] = "Detalhes"
                            st.rerun()

    finally:
        session.close()


# ============================================
# RELATÓRIOS
# ============================================
def page_relatorios():
    session = SessionLocal()
    try:
        st.markdown('<h2 style="color:#011334;">Relatórios</h2>', unsafe_allow_html=True)

        period, flow, status = render_filters(session, show_flow=True)

        q = session.query(ValidationReport).join(DocumentBatch)
        if period: q = q.filter(DocumentBatch.periodo == period)
        if flow: q = q.filter(DocumentBatch.flow_type == flow)

        reports = q.order_by(ValidationReport.created_at.desc()).limit(20).all()

        if not reports:
            st.info("Nenhum relatório encontrado.")
            return

        for report in reports:
            batch = report.batch
            periodo = batch.periodo if batch and batch.periodo else "—"
            score = round(report.passed / report.total * 100) if report.total else 0

            with st.expander(f"Batch #{report.batch_id} — {periodo} — {score}% aprovação"):
                cols = st.columns(3)
                with cols[0]:
                    st.markdown(render_metric_v3("Aprovados", str(report.passed), icon="✅"), unsafe_allow_html=True)
                with cols[1]:
                    st.markdown(render_metric_v3("Reprovados", str(report.failed), icon="❌"), unsafe_allow_html=True)
                with cols[2]:
                    st.markdown(render_metric_v3("Taxa", f"{score}%", icon="📊"), unsafe_allow_html=True)

                if report.checks:
                    for c in report.checks:
                        st.markdown(render_check_result(c.get("title") if "title" in c else c.get("name"), c["passed"], c.get("message") if "message" in c else c.get("description"), c["process_key"] if "process_key" in c else "-"), unsafe_allow_html=True)

                dl1, dl2 = st.columns(2)
                with dl1:
                    rj = json.dumps(report.checks, ensure_ascii=False, indent=2)
                    st.download_button("📥 JSON", data=rj, file_name=f"rel_{report.batch_id}.json",
                        mime="application/json", key=f"rpt_{report.id}")
                with dl2:
                    try:
                        pdf = generate_report_pdf(
                            periodo=periodo,
                            flow_type=batch.flow_type if batch else "",
                            checks=report.checks or [], total_docs=len(batch.documents) if batch else 0)
                        st.download_button("📥 PDF", data=pdf, file_name=f"rel_{report.batch_id}.pdf",
                            mime="application/pdf", key=f"pdf_{report.id}", type="primary")
                    except Exception as e:
                        st.warning(f"Erro PDF: {e}")

    finally:
        session.close()


# ============================================
# COLABORADORES
# ============================================
def page_colaboradores():
    session = SessionLocal()
    try:
        st.markdown(
            '<h2 style="color:#011334;margin-bottom:4px;">Colaboradores</h2>'
            '<p style="color:#677185;font-size:0.85rem;">'
            'Funcionários e terceirizados identificados nas auditorias de documentos</p>',
            unsafe_allow_html=True
        )

        # --- Filtros ---
        companies = session.query(Company).filter(Company.is_active == True).order_by(Company.name).all()
        company_map = {"Todas as Empresas": None, **{c.name: c.id for c in companies}}

        f1, f2, f3 = st.columns(3)
        with f1:
            search = st.text_input("🔍 Pesquisar funcionário", placeholder="Nome, CPF ou matrícula")
        with f2:
            sel_co = st.selectbox("🏢 Empresa", list(company_map.keys()), key="wk_company")
            co_id = company_map[sel_co]
        with f3:
            status_f = st.selectbox("📋 Status", ["Todos", "identificado", "conforme", "divergente"], key="wk_status")

        st.markdown("<br>", unsafe_allow_html=True)

        # --- Query ---
        q = session.query(Worker)
        if co_id:
            q = q.filter(Worker.company_id == co_id)
        if search:
            q = q.filter(
                (Worker.nome.ilike(f"%{search}%")) |
                (Worker.cpf.ilike(f"%{search}%")) |
                (Worker.matricula.ilike(f"%{search}%"))
            )
        if status_f != "Todos":
            q = q.filter(Worker.status == status_f)

        workers = q.order_by(Worker.nome).limit(100).all()

        # --- Métricas ---
        total_workers = q.count()
        unique_cpfs = len(set(w.cpf for w in workers if w.cpf))
        total_fgts = sum(w.valor_fgts or 0 for w in workers)

        mc1, mc2, mc3, mc4 = st.columns(4)
        with mc1:
            st.markdown(render_metric_v3("Total Funcionários", str(total_workers), icon="👥"), unsafe_allow_html=True)
        with mc2:
            st.markdown(render_metric_v3("CPFs Únicos", str(unique_cpfs), icon="🪪"), unsafe_allow_html=True)
        with mc3:
            companies_count = len(set(w.company_id for w in workers))
            st.markdown(render_metric_v3("Empresas", str(companies_count), icon="🏢"), unsafe_allow_html=True)
        with mc4:
            st.markdown(render_metric_v3("FGTS Total", f"R$ {total_fgts:,.2f}", icon="💰"), unsafe_allow_html=True)

        st.markdown("<br>", unsafe_allow_html=True)

        if not workers:
            st.info("Nenhum colaborador encontrado. Processe um batch de FGTS para identificar trabalhadores.")
            return

        # --- Cabeçalho da tabela ---
        hcols = st.columns([0.5, 3, 2, 2, 1.5, 1.5, 1.5, 1])
        with hcols[0]: st.caption("#")
        with hcols[1]: st.caption("FUNCIONÁRIO")
        with hcols[2]: st.caption("EMPRESA")
        with hcols[3]: st.caption("CPF")
        with hcols[4]: st.caption("COMPETÊNCIA")
        with hcols[5]: st.caption("FGTS")
        with hcols[6]: st.caption("BASE REMUNER.")
        with hcols[7]: st.caption("AÇÃO")

        # --- Linhas ---
        for i, w in enumerate(workers):
            company_name = w.company.name[:25] if w.company else "—"
            cpf_masked = w.cpf if w.cpf else "—"
            # Máscara parcial do CPF: XXX.***.**X-XX
            if len(cpf_masked) >= 11 and cpf_masked != "—":
                parts = cpf_masked.replace(".", "").replace("-", "")
                if len(parts) >= 11:
                    cpf_masked = f"{parts[:3]}.***.**{parts[8]}-{parts[9:11]}"

            rcols = st.columns([0.5, 3, 2, 2, 1.5, 1.5, 1.5, 1])
            with rcols[0]:
                st.caption(str(i + 1))
            with rcols[1]:
                st.markdown(f"**{w.nome}**")
                if w.matricula:
                    st.caption(f"Matrícula: {w.matricula}")
            with rcols[2]:
                st.caption(company_name)
            with rcols[3]:
                st.caption(cpf_masked)
            with rcols[4]:
                st.caption(w.competencia or "—")
            with rcols[5]:
                if w.valor_fgts:
                    st.caption(f"R$ {w.valor_fgts:,.2f}")
                else:
                    st.caption("—")
            with rcols[6]:
                if w.base_remuneracao:
                    st.caption(f"R$ {w.base_remuneracao:,.2f}")
                else:
                    st.caption("—")
            with rcols[7]:
                if st.button("👁", key=f"wk_{w.id}", help="Ver detalhes"):
                    st.session_state["detail_worker_id"] = w.id
                    st.session_state["nav_override"] = "DetalheColaborador"
                    st.rerun()
            st.divider()

    finally:
        session.close()


# ============================================
# DETALHE DO COLABORADOR
# ============================================
def page_detalhe_colaborador():
    worker_id = st.session_state.get("detail_worker_id")
    if not worker_id:
        st.warning("Nenhum colaborador selecionado.")
        if st.button("← Voltar"):
            st.session_state.pop("nav_override", None)
            st.rerun()
        return

    session = SessionLocal()
    try:
        worker = session.query(Worker).get(worker_id)
        if not worker:
            st.error("Colaborador não encontrado.")
            return

        # Breadcrumb + Voltar
        c_back, c_bread = st.columns([1, 10])
        with c_back:
            if st.button("← Voltar"):
                st.session_state.pop("nav_override", None)
                st.rerun()
        with c_bread:
            st.markdown(
                f'<span style="color:#677185;font-size:0.8rem;">Colaboradores > </span>'
                f'<span style="font-weight:600;font-size:0.8rem;">{worker.nome}</span>',
                unsafe_allow_html=True
            )

        st.markdown(f'<h2 style="color:#011334;">Detalhes do Colaborador</h2>', unsafe_allow_html=True)

        # Layout 2 colunas
        left, right = st.columns([2, 3])

        with left:
            # Perfil
            initials = "".join([n[0] for n in worker.nome.split()[:2]]).upper() if worker.nome else "?"
            company_name = worker.company.name if worker.company else "—"

            st.markdown(
                f'<div style="background:#F8FAFB;border-radius:12px;padding:1.5rem;text-align:center;">'
                f'<div style="width:64px;height:64px;border-radius:50%;background:#011334;color:#E1FF00;'
                f'display:flex;align-items:center;justify-content:center;font-size:1.4rem;font-weight:700;'
                f'margin:0 auto 12px;">{initials}</div>'
                f'<div style="font-weight:700;color:#011334;font-size:1.1rem;">{worker.nome}</div>'
                f'<div style="color:#677185;font-size:0.8rem;margin-top:4px;">{worker.categoria or "—"}</div>'
                f'</div>',
                unsafe_allow_html=True
            )

            st.markdown("<br>", unsafe_allow_html=True)

            # Dados pessoais
            info_items = [
                ("CPF", worker.cpf or "—"),
                ("Matrícula", worker.matricula or "—"),
                ("Empresa", company_name),
                ("Competência", worker.competencia or "—"),
                ("Batch", f"#{worker.batch_id}" if worker.batch_id else "—"),
            ]

            st.markdown(
                '<div style="background:#F8FAFB;border-radius:12px;padding:1.2rem;">',
                unsafe_allow_html=True
            )
            for label, value in info_items:
                st.markdown(
                    f'<div style="display:flex;justify-content:space-between;padding:6px 0;'
                    f'border-bottom:1px solid #EFF6F8;">'
                    f'<span style="font-size:0.8rem;color:#677185;">{label}</span>'
                    f'<span style="font-size:0.85rem;color:#011334;font-weight:500;">{value}</span></div>',
                    unsafe_allow_html=True
                )
            st.markdown('</div>', unsafe_allow_html=True)

        with right:
            # Dados financeiros
            st.markdown("**Dados Financeiros**")

            fc1, fc2 = st.columns(2)
            with fc1:
                val = f"R$ {worker.valor_fgts:,.2f}" if worker.valor_fgts else "—"
                st.markdown(render_metric_v3("Valor FGTS", val, icon="💰"), unsafe_allow_html=True)
            with fc2:
                val = f"R$ {worker.base_remuneracao:,.2f}" if worker.base_remuneracao else "—"
                st.markdown(render_metric_v3("Base Remuneração", val, icon="💼"), unsafe_allow_html=True)

            st.markdown("<br>", unsafe_allow_html=True)

            # Todos os dados extraídos
            st.markdown("**Dados Completos da Extração**")
            if worker.dados_completos:
                # Mostra como tabela legível
                for key, value in worker.dados_completos.items():
                    label = key.replace("_", " ").title()
                    st.markdown(
                        f'<div style="display:flex;justify-content:space-between;padding:6px 0;'
                        f'border-bottom:1px solid #F1F5F9;">'
                        f'<span style="font-size:0.8rem;color:#677185;">{label}</span>'
                        f'<span style="font-size:0.85rem;color:#011334;">{value}</span></div>',
                        unsafe_allow_html=True
                    )

                st.markdown("<br>", unsafe_allow_html=True)
                with st.expander("Ver JSON completo"):
                    st.json(worker.dados_completos)
            else:
                st.info("Dados completos não disponíveis.")

            # Histórico de auditorias deste trabalhador
            st.markdown("<br>", unsafe_allow_html=True)
            st.markdown("**Histórico de Auditorias**")
            all_batches = session.query(Worker).filter(
                Worker.nome == worker.nome,
                Worker.company_id == worker.company_id,
            ).order_by(Worker.created_at.desc()).all()

            if len(all_batches) > 1:
                for wb in all_batches:
                    batch_date = wb.created_at.strftime("%d/%m/%Y") if wb.created_at else "—"
                    st.markdown(
                        f'<div style="display:flex;justify-content:space-between;padding:8px 0;'
                        f'border-bottom:1px solid #F1F5F9;">'
                        f'<span>Batch #{wb.batch_id} · {wb.competencia or "—"}</span>'
                        f'<span style="color:#677185;">{batch_date}</span></div>',
                        unsafe_allow_html=True
                    )
            else:
                st.caption("Primeira auditoria deste colaborador.")

    finally:
        session.close()


# ============================================
# EMPRESAS
# ============================================
def page_empresas():
    session = SessionLocal()
    try:
        st.markdown('<h2 style="color:#011334;">Empresas</h2>', unsafe_allow_html=True)

        with st.form("new_company", clear_on_submit=True):
            c1, c2, c3 = st.columns([3, 3, 1])
            with c1: name = st.text_input("Nome da empresa")
            with c2: cnpj = st.text_input("CNPJ", placeholder="XX.XXX.XXX/XXXX-XX")
            with c3:
                st.markdown("<br>", unsafe_allow_html=True)
                submitted = st.form_submit_button("Cadastrar", type="primary")

            if submitted and name.strip():
                existing = session.query(Company).filter(Company.name == name.strip()).first()
                if existing:
                    st.warning("Empresa já cadastrada.")
                else:
                    session.add(Company(name=name.strip(), cnpj=cnpj.strip() if cnpj else None))
                    session.commit()
                    st.success(f"'{name}' cadastrada!")
                    st.rerun()

        search = st.text_input("🔍 Buscar empresa", key="search_co")

        query = session.query(Company).order_by(Company.name)
        if search: query = query.filter(Company.name.ilike(f"%{search}%"))

        for co in query.all():
            n_batches = session.query(DocumentBatch).filter(DocumentBatch.company_id == co.id).count()
            n_done = session.query(DocumentBatch).filter(
                DocumentBatch.company_id == co.id, DocumentBatch.status == ProcessingStatus.COMPLETED
            ).count()

            with st.container():
                c1, c2, c3, c4 = st.columns([4, 1.5, 1.5, 0.5])
                with c1:
                    st.markdown(f"**{co.name}**")
                    st.caption(co.cnpj or "CNPJ não informado")
                with c2:
                    st.markdown(render_metric_card(str(n_batches), "Batches"), unsafe_allow_html=True)
                with c3:
                    st.markdown(render_metric_card(str(n_done), "Concluídos"), unsafe_allow_html=True)
                with c4:
                    st.markdown("🟢" if co.is_active else "🔴")
                st.divider()

    finally:
        session.close()


# ============================================
# ROUTER
# ============================================
nav = st.session_state.get("nav_override", final_page)

pages = {
    "Dashboard": page_dashboard,
    "Auditorias": page_auditorias,
    "Detalhes": page_detalhes,
    "DetalheColaborador": page_detalhe_colaborador,
    "Relatórios": page_relatorios,
    "Upload": page_upload,
    "Processamento": page_processamento,
    "Empresas": page_empresas,
}

pages.get(nav, page_dashboard)()