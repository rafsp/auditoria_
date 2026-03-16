# docflow/generate_test_docs.py
"""
Gera 4 PDFs de teste para o fluxo de recebimento.
Baseado nos dados reais da empresa PRISME do projeto MigracaoPocFirst.
"""
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors
from pathlib import Path

OUTPUT_DIR = Path("test_documents")
OUTPUT_DIR.mkdir(exist_ok=True)

styles = getSampleStyleSheet()
title_style = ParagraphStyle('CustomTitle', parent=styles['Title'], fontSize=14, spaceAfter=12)
subtitle_style = ParagraphStyle('Subtitle', parent=styles['Normal'], fontSize=10, spaceAfter=6)
normal_style = ParagraphStyle('CustomNormal', parent=styles['Normal'], fontSize=9, spaceAfter=4)
small_style = ParagraphStyle('Small', parent=styles['Normal'], fontSize=8, spaceAfter=3)


def create_darf():
    """DOC 1 - Documento de Arrecadação de Receitas Federais"""
    doc = SimpleDocTemplate(str(OUTPUT_DIR / "01_DARF_PRISME_06_2025.pdf"), pagesize=A4,
                            topMargin=1.5*cm, bottomMargin=1.5*cm)
    story = []

    story.append(Paragraph("Receita Federal", subtitle_style))
    story.append(Paragraph("Documento de Arrecadação de Receitas Federais", title_style))
    story.append(Spacer(1, 12))

    # Dados principais
    data = [
        ["CNPJ:", "43.294.207/0001-29"],
        ["Razão Social:", "PRISME SOLUCOES AMBIENTAIS E ARQUITETONICAS LTDA."],
        ["Período de Apuração:", "Junho/2025"],
        ["Data de Vencimento:", "18/07/2025"],
        ["Número do Documento:", "07.16.25182.1454091-5"],
        ["Pagar este documento até:", "18/07/2025"],
        ["Observações:", "Nº Recibo Declaração: 50000358238881"],
        ["Valor Total do Documento:", "331,10"],
    ]

    t = Table(data, colWidths=[5*cm, 12*cm])
    t.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.append(t)
    story.append(Spacer(1, 20))

    # Composição
    story.append(Paragraph("Composição do Documento de Arrecadação", subtitle_style))
    comp_data = [
        ["Código", "Denominação", "Principal", "Multa", "Juros", "Total"],
        ["1099", "CP SEGURADOS - CONTRIBUINTES INDIVIDUAIS - 11\n01 CP SEGURADOS - CONTRIBUINTES INDIVIDUAIS - 11%\nPA: 06/2025 Vencimento: 18/07/2025",
         "331,10", "", "", "331,10"],
    ]
    comp_data.append(["", "Totais", "331,10", "", "", "331,10"])

    ct = Table(comp_data, colWidths=[1.5*cm, 8*cm, 2*cm, 2*cm, 2*cm, 2*cm])
    ct.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
    ]))
    story.append(ct)

    doc.build(story)
    print("OK: 01_DARF_PRISME_06_2025.pdf")


def create_comprovante():
    """DOC 2 - Comprovante de Pagamento"""
    doc = SimpleDocTemplate(str(OUTPUT_DIR / "02_COMPROVANTE_PRISME_06_2025.pdf"), pagesize=A4,
                            topMargin=1.5*cm, bottomMargin=1.5*cm)
    story = []

    story.append(Paragraph(
        "COMPROVANTE DE PAGAMENTO DE DARF/DARF SIMPLES AGENTE ARRECADADOR CNC: 748 - BANCO COOPERATIVO SICREDI S.A.",
        title_style
    ))
    story.append(Spacer(1, 12))

    data = [
        ["Código de Barras:", "858900000034311003852517990716251828145409157380"],
        ["Data de Pagamento:", "18/07/2025"],
        ["Número do Documento:", "07162518214540915"],
        ["Valor Total (R$):", "331,10"],
    ]

    t = Table(data, colWidths=[4*cm, 13*cm])
    t.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.append(t)
    story.append(Spacer(1, 20))

    story.append(Paragraph(
        "MODELO APROVADO PELA SRF - ADE CONJUNTO CORAT/COTEC Nro. 01/2006", small_style
    ))
    story.append(Paragraph(
        "Autenticação Eletrônica: Essa transação foi agendada.", normal_style
    ))
    story.append(Spacer(1, 12))
    story.append(Paragraph(
        "* Os dados digitados são de responsabilidade do usuário.", small_style
    ))
    story.append(Paragraph(
        "* Em caso de agendamento, a efetivação da transação ocorrerá mediante disponibilidade de limite, "
        "saldo e demais requisitos do serviço.", small_style
    ))

    doc.build(story)
    print("OK: 02_COMPROVANTE_PRISME_06_2025.pdf")


def create_relatorio_declaracao():
    """DOC 3 - Relatório da Declaração Completa - DCTFWeb"""
    doc = SimpleDocTemplate(str(OUTPUT_DIR / "03_RELATORIO_DCTFWEB_PRISME_06_2025.pdf"), pagesize=A4,
                            topMargin=1.5*cm, bottomMargin=1.5*cm)
    story = []

    story.append(Paragraph("RELATÓRIO DA DECLARAÇÃO COMPLETA - DCTFWeb", title_style))
    story.append(Spacer(1, 12))

    # Dados do contribuinte
    info_data = [
        ["Nome do Contribuinte:", "PRISME SOLUCOES AMBIENTAIS E ARQUITETONICAS LTDA."],
        ["CNPJ:", "43.294.207/0001-29"],
        ["Período de Apuração:", "2025-06"],
        ["Número do Recibo:", "50000358238881"],
        ["Data e Hora da Transmissão:", "01/07/2025 10:46:23"],
        ["Classificação Tributária:", "1-Empresa enquadrada no regime de tributação Simples com tributação previdenciária substituída"],
    ]

    t = Table(info_data, colWidths=[5*cm, 12*cm])
    t.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.append(t)
    story.append(Spacer(1, 20))

    # Débitos
    story.append(Paragraph("Débitos Apurados", subtitle_style))
    deb_data = [
        ["Código Receita", "Descrição", "Débito Apurado", "Saldo a Pagar"],
        ["1099-01", "CP SEGURADOS - CONTRIBUINTES INDIVIDUAIS - 11%", "331,10", "331,10"],
    ]

    dt = Table(deb_data, colWidths=[3*cm, 8*cm, 3*cm, 3*cm])
    dt.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
        ('ALIGN', (2, 0), (-1, -1), 'RIGHT'),
    ]))
    story.append(dt)

    doc.build(story)
    print("OK: 03_RELATORIO_DCTFWEB_PRISME_06_2025.pdf")


def create_recibo_entrega():
    """DOC 4 - Recibo de Entrega da DCTFWeb"""
    doc = SimpleDocTemplate(str(OUTPUT_DIR / "04_RECIBO_ENTREGA_PRISME_06_2025.pdf"), pagesize=A4,
                            topMargin=1.5*cm, bottomMargin=1.5*cm)
    story = []

    story.append(Paragraph(
        "Recibo de Entrega da Declaração de Débitos e Créditos Tributários Federais - DCTFWeb",
        title_style
    ))
    story.append(Spacer(1, 12))

    # Dados
    info_data = [
        ["CNPJ:", "43.294.207/0001-29"],
        ["Razão Social:", "PRISME SOLUCOES AMBIENTAIS E ARQUITETONICAS LTDA."],
        ["Período de Apuração:", "06/2025"],
        ["Declaração Retificadora:", "N"],
        ["Identificação Apuração Débitos:", "33222995932 / eSocial"],
    ]

    t = Table(info_data, colWidths=[5.5*cm, 11.5*cm])
    t.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.append(t)
    story.append(Spacer(1, 20))

    # Totalização de Tributos
    story.append(Paragraph("Totalização de Tributos", subtitle_style))
    trib_data = [
        ["Tributo", "Débito Apurado", "Saldo a Pagar"],
        ["Contribuição Previdenciária Segurados", "331,10", "331,10"],
        ["Contribuição Previdenciária Patronal", "0,00", "0,00"],
        ["Contribuição para Outras Entidades e Fundos", "0,00", "0,00"],
        ["Contribuições Diversas", "0,00", "0,00"],
        ["COFINS", "0,00", "0,00"],
        ["COSIRF", "0,00", "0,00"],
        ["CPSS", "0,00", "0,00"],
        ["CSLL", "0,00", "0,00"],
        ["CSRF", "0,00", "0,00"],
        ["IOF", "0,00", "0,00"],
        ["IPI", "0,00", "0,00"],
        ["IRPJ", "0,00", "0,00"],
        ["IRRF", "0,00", "0,00"],
        ["PIS", "0,00", "0,00"],
        ["RET Pagamento Unificado", "0,00", "0,00"],
        ["TOTAL", "331,10", "331,10"],
    ]

    tt = Table(trib_data, colWidths=[8*cm, 4.5*cm, 4.5*cm])
    tt.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
        ('BACKGROUND', (0, -1), (-1, -1), colors.lightgrey),
        ('ALIGN', (1, 0), (-1, -1), 'RIGHT'),
    ]))
    story.append(tt)
    story.append(Spacer(1, 20))

    # Dados do representante
    story.append(Paragraph("Dados do Representante", subtitle_style))
    rep_data = [
        ["Nome:", "SANDERLEY NUNES RODRIGUES"],
        ["CPF:", "037.858.411-16"],
    ]
    rt = Table(rep_data, colWidths=[3*cm, 14*cm])
    rt.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
    ]))
    story.append(rt)
    story.append(Spacer(1, 12))

    # Dados do recebimento
    story.append(Paragraph("Dados do Recebimento", subtitle_style))
    rec_data = [
        ["Agente Receptor:", "SERPRO"],
        ["Data e Hora do Recebimento:", "01/07/2025 10:46:23"],
        ["Número do Recibo de Entrega:", "0000050000358238881"],
    ]
    rct = Table(rec_data, colWidths=[5*cm, 12*cm])
    rct.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
    ]))
    story.append(rct)

    story.append(Spacer(1, 20))
    story.append(Paragraph(
        "O presente Recibo de Entrega da DCTFWeb contém a transcrição da Ficha Resumo da referida declaração, "
        "que constitui confissão de dívida, de forma irretratável, dos tributos declarados.",
        small_style
    ))

    doc.build(story)
    print("OK: 04_RECIBO_ENTREGA_PRISME_06_2025.pdf")


if __name__ == "__main__":
    print("Gerando PDFs de teste (empresa PRISME - período 06/2025)...")
    print()
    create_darf()
    create_comprovante()
    create_relatorio_declaracao()
    create_recibo_entrega()
    print()
    print(f"4 PDFs gerados em: {OUTPUT_DIR.absolute()}")
    print()
    print("Para testar no DocFlow:")
    print("1. Cadastre a empresa 'PRISME SOLUCOES AMBIENTAIS' na aba Empresas")
    print("2. Faça upload dos 4 PDFs na aba Upload")
    print("3. Execute o pipeline na aba Processamento")
    print("4. Verifique o relatório na aba Relatórios")
