# docflow/pipeline/validators/parcelamento.py
"""
DocFlow - Validador do fluxo de Parcelamento.
Portado do repositorio_poc_oficial/script/parcelamento/regras.py
"""
import logging
from pipeline.validators import (
    CheckResult, ensure_list, documentos_obrigatorios,
    safe_float, normalize_str, check_docs_recebidos,
)

logger = logging.getLogger(__name__)

REQUIRED_DOCS = [
    "arrecadacao_de_receitas_federais",
    "comprovante_de_pagamento",
    "recibo_de_entrega",
    "requerimento_parcelamento",
]


def check_valid_docs(docs: dict) -> CheckResult:
    check = documentos_obrigatorios(REQUIRED_DOCS, docs)
    if check is True:
        counts = check_docs_recebidos(docs)
        return CheckResult("Documentos obrigatórios", True, f"Todos presentes.", counts)
    return CheckResult("Documentos obrigatórios", False, str(check))


def check_total_value(docs: dict) -> list[CheckResult]:
    """Compara valor DARF com comprovante."""
    results = []
    check = documentos_obrigatorios(["arrecadacao_de_receitas_federais", "comprovante_de_pagamento"], docs)
    if check is not True:
        return [CheckResult("Valor total", False, str(check))]

    for arrec in ensure_list(docs.get("arrecadacao_de_receitas_federais")):
        v1 = safe_float(arrec.get("valor_total_do_documento"))
        if v1 is None:
            results.append(CheckResult("Valor total", False, "DARF sem valor total."))
            continue
        for comp in ensure_list(docs.get("comprovante_de_pagamento")):
            v2 = safe_float(comp.get("valor_total"))
            if v2 is not None and abs(v1 - v2) < 0.01:
                results.append(CheckResult("Valor total", True, f"R$ {v1:,.2f} consistente."))
            elif v2 is not None:
                results.append(CheckResult("Valor total", False, f"DARF R$ {v1:,.2f} ≠ Comp R$ {v2:,.2f}"))

    return results


def check_primeira_parcela(docs: dict) -> list[CheckResult]:
    """Verifica se valor do DARF corresponde ao valor da primeira parcela."""
    results = []
    check = documentos_obrigatorios(["arrecadacao_de_receitas_federais", "requerimento_parcelamento"], docs)
    if check is not True:
        return [CheckResult("Primeira parcela", False, str(check))]

    valores_parcela = []
    for r in ensure_list(docs.get("requerimento_parcelamento")):
        resumo = r.get("resumo_da_negociacao", {})
        val = safe_float(resumo.get("valor_das_parcelas_brl"))
        if val is not None:
            valores_parcela.append(val)

    if not valores_parcela:
        return [CheckResult("Primeira parcela", False, "Valor da parcela não encontrado.")]

    for arrec in ensure_list(docs.get("arrecadacao_de_receitas_federais")):
        v_darf = safe_float(arrec.get("valor_total_do_documento"))
        if v_darf is None:
            continue
        for v_parc in valores_parcela:
            if abs(v_darf - v_parc) < 0.01:
                results.append(CheckResult(
                    "Primeira parcela", True,
                    f"DARF R$ {v_darf:,.2f} = Parcela R$ {v_parc:,.2f}"
                ))
            else:
                results.append(CheckResult(
                    "Primeira parcela", False,
                    f"DARF R$ {v_darf:,.2f} ≠ Parcela R$ {v_parc:,.2f}"
                ))

    return results if results else [CheckResult("Primeira parcela", False, "Sem dados para comparar.")]


def run_all_checks(docs: dict) -> list[CheckResult]:
    results = []
    results.append(check_valid_docs(docs))
    results.extend(check_total_value(docs))
    results.extend(check_primeira_parcela(docs))
    return results
