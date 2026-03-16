# docflow/pipeline/validators/fgts.py
"""
DocFlow - Validador do fluxo FGTS.
Portado do repositorio_poc_oficial/script/fgts/regras.py
"""
import logging
from pipeline.validators import (
    CheckResult, ensure_list, documentos_obrigatorios,
    safe_float, normalize_name, levenshtein_distance, check_docs_recebidos,
)

logger = logging.getLogger(__name__)

REQUIRED_DOCS = ["guia_fgts", "detalhe_guia_emitida", "comprovante_de_pagamento"]


def check_valid_docs(docs: dict) -> CheckResult:
    check = documentos_obrigatorios(REQUIRED_DOCS, docs)
    if check is True:
        return CheckResult("Documentos obrigatórios", True, "Todos presentes.", check_docs_recebidos(docs))
    return CheckResult("Documentos obrigatórios", False, str(check))


def check_razao_social(docs: dict) -> list[CheckResult]:
    """Compara razão social entre Guia FGTS e Detalhe da Guia Emitida."""
    results = []
    check = documentos_obrigatorios(["guia_fgts", "detalhe_guia_emitida"], docs)
    if check is not True:
        return [CheckResult("Razão social", False, str(check))]

    guias = ensure_list(docs.get("guia_fgts"))
    detalhes = ensure_list(docs.get("detalhe_guia_emitida"))

    for guia in guias:
        razao_guia = normalize_name(guia, "razao_social")
        found = False

        for detalhe in detalhes:
            razao_emitida = normalize_name(detalhe, "nome_empregador")
            if razao_guia == razao_emitida or levenshtein_distance(razao_guia, razao_emitida) <= 5:
                found = True
                results.append(CheckResult(
                    "Razão social", True,
                    f"Guia '{guia.get('razao_social')}' = Detalhe '{detalhe.get('nome_empregador')}'"
                ))
                break

        if not found:
            results.append(CheckResult(
                "Razão social", False,
                f"Guia '{guia.get('razao_social')}' sem match nos detalhes."
            ))

    return results


def check_valor_total_guia_vs_comprovante(docs: dict) -> list[CheckResult]:
    """Compara valor total da Guia FGTS com Comprovante de Pagamento."""
    results = []
    check = documentos_obrigatorios(["guia_fgts", "comprovante_de_pagamento"], docs)
    if check is not True:
        return [CheckResult("Valor Guia vs Comprovante", False, str(check))]

    guias = ensure_list(docs.get("guia_fgts"))
    comprovantes = ensure_list(docs.get("comprovante_de_pagamento"))

    for guia in guias:
        v1 = safe_float(guia.get("valor_total"))
        if v1 is None:
            results.append(CheckResult("Valor Guia vs Comprovante", False, "Guia sem valor_total."))
            continue

        found = False
        for comp in comprovantes:
            v2 = safe_float(comp.get("valor_total"))
            if v2 is not None and abs(v1 - v2) < 0.01:
                found = True
                results.append(CheckResult(
                    "Valor Guia vs Comprovante", True,
                    f"Guia R$ {v1:,.2f} = Comprovante R$ {v2:,.2f}"
                ))
                break

        if not found:
            results.append(CheckResult(
                "Valor Guia vs Comprovante", False,
                f"Guia R$ {v1:,.2f} sem match nos comprovantes."
            ))

    return results


def check_identificador_guia_vs_detalhe(docs: dict) -> list[CheckResult]:
    """Compara identificador da Guia FGTS com número da guia no Detalhe."""
    results = []
    check = documentos_obrigatorios(["guia_fgts", "detalhe_guia_emitida"], docs)
    if check is not True:
        return [CheckResult("Identificador Guia vs Detalhe", False, str(check))]

    guias = ensure_list(docs.get("guia_fgts"))
    detalhes = ensure_list(docs.get("detalhe_guia_emitida"))

    for guia in guias:
        id_guia = guia.get("identificador", "")
        found = False

        for detalhe in detalhes:
            num_guia = detalhe.get("numero_da_guia", "")
            if id_guia and num_guia and id_guia.replace("-", "") == num_guia.replace("-", ""):
                found = True
                results.append(CheckResult(
                    "Identificador Guia vs Detalhe", True,
                    f"Guia '{id_guia}' = Detalhe '{num_guia}'"
                ))
                break

        if not found:
            results.append(CheckResult(
                "Identificador Guia vs Detalhe", False,
                f"Guia '{id_guia}' sem match nos detalhes."
            ))

    return results


def check_valor_total_guia_vs_detalhe(docs: dict) -> list[CheckResult]:
    """Compara valor total da Guia FGTS com total_guia do Detalhe."""
    results = []
    check = documentos_obrigatorios(["guia_fgts", "detalhe_guia_emitida"], docs)
    if check is not True:
        return [CheckResult("Valor Guia vs Detalhe", False, str(check))]

    guias = ensure_list(docs.get("guia_fgts"))
    detalhes = ensure_list(docs.get("detalhe_guia_emitida"))

    for guia in guias:
        v1 = safe_float(guia.get("valor_total"))
        if v1 is None:
            results.append(CheckResult("Valor Guia vs Detalhe", False, "Guia sem valor_total."))
            continue

        for detalhe in detalhes:
            v2 = safe_float(detalhe.get("total_guia"))
            if v2 is not None and abs(v1 - v2) < 0.01:
                results.append(CheckResult(
                    "Valor Guia vs Detalhe", True,
                    f"Guia R$ {v1:,.2f} = Detalhe R$ {v2:,.2f}"
                ))
            elif v2 is not None:
                results.append(CheckResult(
                    "Valor Guia vs Detalhe", False,
                    f"Guia R$ {v1:,.2f} ≠ Detalhe R$ {v2:,.2f}"
                ))

    return results


def check_competencia(docs: dict) -> list[CheckResult]:
    """Compara competência entre Guia FGTS e Detalhe da Guia Emitida."""
    results = []
    check = documentos_obrigatorios(["guia_fgts", "detalhe_guia_emitida"], docs)
    if check is not True:
        return [CheckResult("Competência", False, str(check))]

    guias = ensure_list(docs.get("guia_fgts"))
    detalhes = ensure_list(docs.get("detalhe_guia_emitida"))

    for guia in guias:
        comp_guia = guia.get("composicao_do_documento", {}).get("recolhimento_fgts", {}).get("competencia", "")
        found = False

        for detalhe in detalhes:
            comp_detalhe = ""
            try:
                categorias = detalhe.get("relacao_de_categorias", [])
                if categorias and len(categorias) > 0:
                    comp_detalhe = categorias[0].get("comp_apuracao", "")
            except (IndexError, KeyError, TypeError):
                pass

            if comp_guia and comp_detalhe and comp_guia == comp_detalhe:
                found = True
                results.append(CheckResult("Competência", True, f"Consistente: {comp_guia}"))
                break

        if not found:
            results.append(CheckResult("Competência", False, f"Guia '{comp_guia}' sem match nos detalhes."))

    return results


def check_qtd_trabalhadores(docs: dict) -> list[CheckResult]:
    """Compara quantidade de trabalhadores entre Guia FGTS e Detalhe."""
    results = []
    check = documentos_obrigatorios(["guia_fgts", "detalhe_guia_emitida"], docs)
    if check is not True:
        return [CheckResult("Qtd trabalhadores", False, str(check))]

    guias = ensure_list(docs.get("guia_fgts"))
    detalhes = ensure_list(docs.get("detalhe_guia_emitida"))

    for guia in guias:
        qtd_guia = guia.get("composicao_do_documento", {}).get("recolhimento_fgts", {}).get("quantidade_trabalhadores", 0)
        found = False

        for detalhe in detalhes:
            qtd_detalhe = detalhe.get("qtd_trabalhadores_fgts", 0)
            if qtd_guia == qtd_detalhe:
                found = True
                results.append(CheckResult("Qtd trabalhadores", True, f"Consistente: {qtd_guia}"))
                break

        if not found:
            results.append(CheckResult(
                "Qtd trabalhadores", False,
                f"Guia ({qtd_guia}) sem match nos detalhes."
            ))

    return results


def run_all_checks(docs: dict) -> list[CheckResult]:
    """Executa todas as validações do fluxo FGTS."""
    results = []

    results.append(check_valid_docs(docs))
    results.extend(check_razao_social(docs))
    results.extend(check_valor_total_guia_vs_comprovante(docs))
    results.extend(check_identificador_guia_vs_detalhe(docs))
    results.extend(check_valor_total_guia_vs_detalhe(docs))
    results.extend(check_competencia(docs))
    results.extend(check_qtd_trabalhadores(docs))

    return results
