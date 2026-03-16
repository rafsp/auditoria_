# docflow/pipeline/validators/compensacao.py
"""
DocFlow - Validador do fluxo de Compensação (PerdComp).
Portado do repositorio_poc_oficial/script/compensacao/regras.py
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
    "recibo_perdcomp",
    "relatorio_perdcomp",
]


def check_valid_docs(docs: dict) -> CheckResult:
    check = documentos_obrigatorios(REQUIRED_DOCS, docs)
    if check is True:
        return CheckResult("Documentos obrigatórios", True, "Todos presentes.", check_docs_recebidos(docs))
    return CheckResult("Documentos obrigatórios", False, str(check))


def check_saldo_recibo_entrega(docs: dict) -> list[CheckResult]:
    """Verifica se recibo de entrega tem saldo zero."""
    results = []
    recibos = ensure_list(docs.get("recibo_de_entrega"))
    if not recibos:
        return [CheckResult("Saldo recibo entrega", False, "Recibo de entrega ausente.")]

    for rec in recibos:
        doc_inner = rec.get("reciboDCTFWeb", rec) if isinstance(rec, dict) else {}
        tributos = doc_inner.get("totalizacao_tributos", [])
        entry = tributos[0] if isinstance(tributos, list) and tributos else {}
        saldo = safe_float(entry.get("total", {}).get("saldo_a_pagar", 0))

        if saldo is not None and abs(saldo) < 0.01:
            results.append(CheckResult("Saldo recibo entrega", True, "Saldo a pagar é zero."))
        else:
            results.append(CheckResult(
                "Saldo recibo entrega", False,
                f"Saldo a pagar: R$ {saldo:,.2f}" if saldo else "Saldo não identificado."
            ))

    return results


def check_somatorio_perdcomp(docs: dict) -> list[CheckResult]:
    """Verifica se valor total DARF = crédito utilizado no PerdComp."""
    results = []
    check = documentos_obrigatorios(["arrecadacao_de_receitas_federais", "relatorio_perdcomp"], docs)
    if check is not True:
        return [CheckResult("Somatório PerdComp", False, str(check))]

    for darf in ensure_list(docs.get("arrecadacao_de_receitas_federais")):
        v_darf = safe_float(darf.get("valor_total_do_documento"))
        for rp in ensure_list(docs.get("relatorio_perdcomp")):
            v_credito = safe_float(rp.get("total_do_credito_utilizado_neste_documento"))
            if v_darf is not None and v_credito is not None and abs(v_darf - v_credito) < 0.01:
                results.append(CheckResult(
                    "Somatório PerdComp", True,
                    f"DARF R$ {v_darf:,.2f} = Crédito PerdComp R$ {v_credito:,.2f}"
                ))
            else:
                results.append(CheckResult(
                    "Somatório PerdComp", False,
                    f"DARF R$ {v_darf or 'N/A'} ≠ Crédito R$ {v_credito or 'N/A'}"
                ))

    return results if results else [CheckResult("Somatório PerdComp", False, "Sem dados.")]


def check_cnpj(docs: dict) -> CheckResult:
    """Verifica CNPJ consistente entre todos os documentos."""
    cnpj_map = {}
    for doc_key in REQUIRED_DOCS:
        for doc in ensure_list(docs.get(doc_key)):
            if isinstance(doc, dict):
                cnpj = doc.get("cnpj")
                if cnpj:
                    cnpj_map[doc_key] = cnpj
                    break

    vals = list(cnpj_map.values())
    if not vals:
        return CheckResult("CNPJ consistência", False, "Nenhum CNPJ encontrado.")

    if len(set(vals)) == 1:
        return CheckResult("CNPJ consistência", True, f"Todos iguais: {vals[0]}", cnpj_map)
    return CheckResult("CNPJ consistência", False, "CNPJs divergentes.", cnpj_map)


def run_all_checks(docs: dict) -> list[CheckResult]:
    results = []
    results.append(check_valid_docs(docs))
    results.extend(check_saldo_recibo_entrega(docs))
    results.extend(check_somatorio_perdcomp(docs))
    results.append(check_cnpj(docs))
    return results
