# docflow/pipeline/report_generator.py
"""
DocFlow - Gerador de PDF de relatório de auditoria.
Brand PEERS aplicada: cores Neue Blue, Neue Lime, Serene Blue.
Usa reportlab (Platypus) para layout profissional.
"""
import io
import logging
import tempfile
from datetime import datetime
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm, mm
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
    PageBreak, HRFlowable,
)

logger = logging.getLogger(__name__)

LOGO_URL = "https://d3fh32tca5cd7q.cloudfront.net/wp-content/uploads/2025/03/logo.svg"
_logo_drawing = None


def _get_logo_drawing(width=5*cm, height=1.2*cm):
    """Baixa o logo SVG e converte para ReportLab Drawing. Cacheia resultado."""
    global _logo_drawing
    if _logo_drawing is not None:
        return _logo_drawing

    try:
        from svglib.svglib import svg2rlg
        from reportlab.graphics import renderPDF
        import httpx

        resp = httpx.get(LOGO_URL, timeout=10)
        resp.raise_for_status()

        with tempfile.NamedTemporaryFile(suffix=".svg", delete=False) as f:
            f.write(resp.content)
            f.flush()
            drawing = svg2rlg(f.name)

        if drawing:
            # Escala pro tamanho desejado
            scale_x = width / drawing.width
            scale_y = height / drawing.height
            scale = min(scale_x, scale_y)
            drawing.width = drawing.width * scale
            drawing.height = drawing.height * scale
            drawing.scale(scale, scale)
            _logo_drawing = drawing
            return drawing
    except Exception as e:
        logger.warning(f"Não foi possível carregar logo SVG: {e}")

    return None

# --- PEERS Colors ---
NEUE_BLUE = colors.HexColor("#011334")
NEUE_LIME = colors.HexColor("#E1FF00")
SERENE_BLUE = colors.HexColor("#D8E8EE")
NEUE_BLUE_02 = colors.HexColor("#677185")
NEUE_BLUE_04 = colors.HexColor("#CCD0D6")
WHITE = colors.white
SUCCESS_GREEN = colors.HexColor("#166534")
SUCCESS_BG = colors.HexColor("#F0FDF4")
FAIL_RED = colors.HexColor("#991B1B")
FAIL_BG = colors.HexColor("#FEF2F2")


def _get_styles():
    """Cria estilos customizados com brand PEERS."""
    base = getSampleStyleSheet()

    styles = {
        "title": ParagraphStyle(
            "PeersTitle", parent=base["Title"],
            fontName="Helvetica-Bold", fontSize=22, textColor=WHITE,
            spaceAfter=4, alignment=TA_LEFT,
        ),
        "subtitle": ParagraphStyle(
            "PeersSubtitle", parent=base["Normal"],
            fontName="Helvetica", fontSize=11, textColor=colors.HexColor("#E1FF00"),
            spaceAfter=2, alignment=TA_LEFT,
        ),
        "heading": ParagraphStyle(
            "PeersHeading", parent=base["Heading2"],
            fontName="Helvetica-Bold", fontSize=14, textColor=NEUE_BLUE,
            spaceBefore=16, spaceAfter=8,
        ),
        "subheading": ParagraphStyle(
            "PeersSubheading", parent=base["Heading3"],
            fontName="Helvetica-Bold", fontSize=11, textColor=NEUE_BLUE_02,
            spaceBefore=8, spaceAfter=4,
        ),
        "body": ParagraphStyle(
            "PeersBody", parent=base["Normal"],
            fontName="Helvetica", fontSize=9, textColor=NEUE_BLUE,
            spaceAfter=4, leading=13,
        ),
        "small": ParagraphStyle(
            "PeersSmall", parent=base["Normal"],
            fontName="Helvetica", fontSize=8, textColor=NEUE_BLUE_02,
            spaceAfter=2,
        ),
        "check_pass": ParagraphStyle(
            "CheckPass", parent=base["Normal"],
            fontName="Helvetica", fontSize=9, textColor=SUCCESS_GREEN,
            leftIndent=8, spaceAfter=2,
        ),
        "check_fail": ParagraphStyle(
            "CheckFail", parent=base["Normal"],
            fontName="Helvetica", fontSize=9, textColor=FAIL_RED,
            leftIndent=8, spaceAfter=2,
        ),
    }
    return styles


def _build_header(story, styles, company_name, cnpj, periodo, flow_type):
    """Página 1 - Capa com brand."""
    # Tenta usar logo SVG
    logo = _get_logo_drawing()
    if logo:
        logo_element = logo
    else:
        logo_element = Paragraph("PEERS", ParagraphStyle(
            "Logo", fontName="Helvetica-Bold", fontSize=28, textColor=WHITE
        ))

    header_data = [[
        logo_element,
    ], [
        Paragraph("Relatório de Auditoria Documental", ParagraphStyle(
            "CoverTitle", fontName="Helvetica-Bold", fontSize=18, textColor=WHITE, leading=22,
        )),
    ], [
        Paragraph("GESTÃO INTELIGENTE DE DOCUMENTOS FISCAIS", styles["subtitle"]),
    ]]

    header_table = Table(header_data, colWidths=[17*cm])
    header_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), NEUE_BLUE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 24),
        ("RIGHTPADDING", (0, 0), (-1, -1), 24),
        ("TOPPADDING", (0, 0), (0, 0), 20),
        ("BOTTOMPADDING", (0, 0), (0, 0), 4),
        ("TOPPADDING", (1, 0), (1, 0), 4),
        ("BOTTOMPADDING", (1, 0), (1, 0), 4),
        ("TOPPADDING", (2, 0), (2, 0), 2),
        ("BOTTOMPADDING", (2, 0), (2, 0), 20),
    ]))
    story.append(header_table)
    story.append(Spacer(1, 24))

    # Info da empresa
    info_data = [
        ["Empresa:", company_name or "—"],
        ["CNPJ:", cnpj or "—"],
        ["Período de Apuração:", periodo or "—"],
        ["Fluxo:", flow_type.title() if flow_type else "—"],
        ["Data do Relatório:", datetime.now().strftime("%d/%m/%Y %H:%M")],
    ]

    info_table = Table(info_data, colWidths=[5*cm, 12*cm])
    info_table.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("TEXTCOLOR", (0, 0), (-1, -1), NEUE_BLUE),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LINEBELOW", (0, -1), (-1, -1), 1, SERENE_BLUE),
    ]))
    story.append(info_table)


def _build_summary(story, styles, checks, total_docs):
    """Página 2 - Resumo executivo."""
    story.append(Spacer(1, 16))
    story.append(Paragraph("Resumo Executivo", styles["heading"]))

    passed = sum(1 for c in checks if c.get("passed"))
    failed = sum(1 for c in checks if not c.get("passed"))
    total = len(checks)
    pct = round(passed / total * 100) if total else 0

    # Métricas em tabela
    metrics = [
        ["Documentos processados", str(total_docs)],
        ["Verificações realizadas", str(total)],
        ["Aprovadas", str(passed)],
        ["Reprovadas", str(failed)],
        ["Taxa de aprovação", f"{pct}%"],
    ]

    status_text = "APROVADO" if failed == 0 else "REPROVADO"
    status_color = SUCCESS_GREEN if failed == 0 else FAIL_RED
    metrics.append(["Status geral", status_text])

    mt = Table(metrics, colWidths=[8*cm, 9*cm])
    mt.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("TEXTCOLOR", (0, 0), (0, -1), NEUE_BLUE),
        ("TEXTCOLOR", (1, 0), (1, -2), NEUE_BLUE_02),
        ("TEXTCOLOR", (1, -1), (1, -1), status_color),
        ("FONTNAME", (1, -1), (1, -1), "Helvetica-Bold"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("LINEBELOW", (0, 0), (-1, -2), 0.5, NEUE_BLUE_04),
        ("LINEBELOW", (0, -1), (-1, -1), 1.5, status_color),
    ]))
    story.append(mt)

    # Resumo dos checks que falharam
    failed_checks = [c for c in checks if not c.get("passed")]
    if failed_checks:
        story.append(Spacer(1, 16))
        story.append(Paragraph("Verificações reprovadas", styles["subheading"]))
        for c in failed_checks:
            story.append(Paragraph(f"✗ {c['name']}: {c['message']}", styles["check_fail"]))


def _build_checks_detail(story, styles, checks):
    """Páginas 3+ - Detalhamento de cada check."""
    story.append(PageBreak())
    story.append(Paragraph("Detalhamento das Verificações", styles["heading"]))
    story.append(HRFlowable(width="100%", thickness=1, color=SERENE_BLUE, spaceAfter=12))

    for i, check in enumerate(checks):
        is_pass = check.get("passed", False)
        icon = "✓" if is_pass else "✗"
        bg = SUCCESS_BG if is_pass else FAIL_BG
        text_color = SUCCESS_GREEN if is_pass else FAIL_RED

        # Box do check
        check_data = [[
            Paragraph(f"{icon} {check['name']}", ParagraphStyle(
                f"chk_{i}", fontName="Helvetica-Bold", fontSize=10, textColor=text_color
            )),
        ], [
            Paragraph(check.get("message", "—"), ParagraphStyle(
                f"msg_{i}", fontName="Helvetica", fontSize=9, textColor=NEUE_BLUE_02
            )),
        ]]

        ct = Table(check_data, colWidths=[16.5*cm])
        ct.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), bg),
            ("LEFTPADDING", (0, 0), (-1, -1), 12),
            ("RIGHTPADDING", (0, 0), (-1, -1), 12),
            ("TOPPADDING", (0, 0), (0, 0), 8),
            ("BOTTOMPADDING", (-1, -1), (-1, -1), 8),
            ("ROUNDEDCORNERS", [4, 4, 4, 4]),
        ]))
        story.append(ct)
        story.append(Spacer(1, 6))

        # Detalhes expandidos
        if check.get("details"):
            details = check["details"]
            if isinstance(details, dict):
                for k, v in details.items():
                    story.append(Paragraph(f"    {k}: {v}", styles["small"]))
            story.append(Spacer(1, 4))


def _build_footer(canvas_obj, doc_obj):
    """Rodapé com branding."""
    canvas_obj.saveState()
    canvas_obj.setFont("Helvetica", 7)
    canvas_obj.setFillColor(NEUE_BLUE_02)
    canvas_obj.drawString(2*cm, 1.2*cm, f"DocFlow — PEERS Consulting + Technology")
    canvas_obj.drawRightString(A4[0] - 2*cm, 1.2*cm, f"Página {doc_obj.page}")
    canvas_obj.setStrokeColor(SERENE_BLUE)
    canvas_obj.line(2*cm, 1.5*cm, A4[0] - 2*cm, 1.5*cm)
    canvas_obj.restoreState()


def generate_report_pdf(
    company_name: str,
    cnpj: str,
    periodo: str,
    flow_type: str,
    checks: list[dict],
    total_docs: int,
) -> bytes:
    """
    Gera PDF de relatório de auditoria com brand PEERS.

    Returns:
        Bytes do PDF gerado.
    """
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        topMargin=2*cm, bottomMargin=2.5*cm,
        leftMargin=2*cm, rightMargin=2*cm,
    )

    styles = _get_styles()
    story = []

    _build_header(story, styles, company_name, cnpj, periodo, flow_type)
    _build_summary(story, styles, checks, total_docs)
    _build_checks_detail(story, styles, checks)

    doc.build(story, onFirstPage=_build_footer, onLaterPages=_build_footer)
    pdf_bytes = buffer.getvalue()
    buffer.close()

    logger.info(f"PDF gerado: {len(pdf_bytes)} bytes")
    return pdf_bytes