# docflow/pipeline/validators/recebimento.py
"""
DocFlow - Validador do fluxo de Recebimento (INSS).
Portado do rules.py do repositorio_poc_oficial com suporte a N documentos por tipo.
"""
import logging
from pipeline.validators import (
    CheckResult, ensure_list, documentos_obrigatorios,
    safe_float, normalize_str, normalize_name,
    levenshtein_distance, check_docs_recebidos,
)

logger = logging.getLogger(__name__)

REQUIRED_DOCS = [
    "arrecadacao_de_receitas_federais",
    "comprovante_de_pagamento",
    "relatorio_de_declaracao_completa",
    "recibo_de_entrega",
]


def check_valid_docs(docs: dict) -> CheckResult:
    """Verifica se todos os documentos obrigatórios estão presentes."""
    check = documentos_obrigatorios(REQUIRED_DOCS, docs)
    if check is True:
        counts = check_docs_recebidos(docs)
        detail_str = ", ".join(f"{k}: {v}" for k, v in counts.items())
        return CheckResult("Documentos obrigatórios", True, f"Todos presentes. {detail_str}", counts)
    return CheckResult("Documentos obrigatórios", False, str(check))


def check_document_number(docs: dict) -> list[CheckResult]:
    """Compara nº documento entre DARFs e Comprovantes (N×N)."""
    results = []
    check = documentos_obrigatorios(["arrecadacao_de_receitas_federais", "comprovante_de_pagamento"], docs)
    if check is not True:
        return [CheckResult("Nº documento", False, str(check))]

    arrecadacoes = ensure_list(docs.get("arrecadacao_de_receitas_federais"))
    comprovantes = ensure_list(docs.get("comprovante_de_pagamento"))

    for arrec in arrecadacoes:
        doc1_num = arrec.get("numero_do_documento", "")
        if not doc1_num:
            results.append(CheckResult("Nº documento", False, "DARF sem campo 'numero_do_documento'."))
            continue

        d1 = normalize_str(doc1_num)
        found = False

        for comp in comprovantes:
            d2 = normalize_str(comp.get("numero_do_documento", ""))
            cod = normalize_str(comp.get("codigo_produto", ""))

            if d1 == d2 or d1 in cod:
                found = True
                results.append(CheckResult(
                    "Nº documento", True,
                    f"DARF '{doc1_num}' encontrado no comprovante."
                ))
                break

        if not found:
            results.append(CheckResult(
                "Nº documento", False,
                f"DARF '{doc1_num}' NÃO encontrado em nenhum comprovante."
            ))

    return results


def check_total_value(docs: dict) -> list[CheckResult]:
    """Compara valor total entre DARFs e Comprovantes (N×N)."""
    results = []
    check = documentos_obrigatorios(["arrecadacao_de_receitas_federais", "comprovante_de_pagamento"], docs)
    if check is not True:
        return [CheckResult("Valor total", False, str(check))]

    arrecadacoes = ensure_list(docs.get("arrecadacao_de_receitas_federais"))
    comprovantes = ensure_list(docs.get("comprovante_de_pagamento"))

    for arrec in arrecadacoes:
        v1 = safe_float(arrec.get("valor_total_do_documento"))
        if v1 is None:
            results.append(CheckResult("Valor total", False, "DARF sem valor total."))
            continue

        found = False
        for comp in comprovantes:
            v2 = safe_float(comp.get("valor_total"))
            if v2 is not None and abs(v1 - v2) < 0.01:
                found = True
                results.append(CheckResult(
                    "Valor total", True,
                    f"DARF R$ {v1:,.2f} = Comprovante R$ {v2:,.2f}"
                ))
                break

        if not found:
            results.append(CheckResult(
                "Valor total", False,
                f"DARF R$ {v1:,.2f} sem comprovante com valor igual."
            ))

    return results


def check_company_name(docs: dict) -> list[CheckResult]:
    """Compara razão social entre DARFs e Comprovantes (Levenshtein ≤ 5)."""
    results = []
    check = documentos_obrigatorios(["arrecadacao_de_receitas_federais", "comprovante_de_pagamento"], docs)
    if check is not True:
        return [CheckResult("Razão social (DARF×Comp)", False, str(check))]

    arrecadacoes = ensure_list(docs.get("arrecadacao_de_receitas_federais"))
    comprovantes = ensure_list(docs.get("comprovante_de_pagamento"))

    for arrec in arrecadacoes:
        name1 = normalize_name(arrec, "razao_social")
        if name1 == "não identificado":
            results.append(CheckResult("Razão social (DARF×Comp)", False, "DARF sem razão social."))
            continue

        found = False
        for comp in comprovantes:
            name2 = normalize_name(comp, "cliente")
            if name2 == "não identificado":
                continue
            if name1 == name2 or levenshtein_distance(name1, name2) <= 5:
                found = True
                results.append(CheckResult(
                    "Razão social (DARF×Comp)", True,
                    f"Compatível: '{arrec.get('razao_social')}'"
                ))
                break

        if not found:
            results.append(CheckResult(
                "Razão social (DARF×Comp)", False,
                f"DARF '{arrec.get('razao_social')}' sem match nos comprovantes."
            ))

    return results


def check_bank_authentication(docs: dict) -> list[CheckResult]:
    """Verifica autenticação bancária em todos os comprovantes."""
    results = []
    comprovantes = ensure_list(docs.get("comprovante_de_pagamento"))

    if not comprovantes:
        return [CheckResult("Autenticação bancária", False, "Nenhum comprovante encontrado.")]

    for comp in comprovantes:
        auth = comp.get("autenticacao_bancaria") if isinstance(comp, dict) else None
        if auth and isinstance(auth, str) and len(auth.strip()) > 0:
            results.append(CheckResult("Autenticação bancária", True, f"Presente: '{auth}'"))
        else:
            results.append(CheckResult("Autenticação bancária", False, f"Ausente ou ilegível: '{auth}'"))

    return results


def check_cnpj_consistency(docs: dict) -> list[CheckResult]:
    """Verifica consistência do CNPJ entre DARF, Relatório e Recibo (N×N×N)."""
    results = []
    check = documentos_obrigatorios(
        ["arrecadacao_de_receitas_federais", "relatorio_de_declaracao_completa", "recibo_de_entrega"], docs
    )
    if check is not True:
        return [CheckResult("CNPJ consistência", False, str(check))]

    arrecadacoes = ensure_list(docs.get("arrecadacao_de_receitas_federais"))
    relatorios = ensure_list(docs.get("relatorio_de_declaracao_completa"))
    recibos = ensure_list(docs.get("recibo_de_entrega"))

    for arrec in arrecadacoes:
        cnpj_a = arrec.get("cnpj") if isinstance(arrec, dict) else None
        for rel in relatorios:
            cnpj_r = rel.get("cnpj") if isinstance(rel, dict) else None
            for rec in recibos:
                cnpj_rec = rec.get("reciboDCTFWeb", {}).get("cnpj") if isinstance(rec, dict) else None

                if all([cnpj_a, cnpj_r, cnpj_rec]) and cnpj_a == cnpj_r == cnpj_rec:
                    results.append(CheckResult(
                        "CNPJ consistência", True,
                        f"Todos iguais: {cnpj_a}"
                    ))
                else:
                    results.append(CheckResult(
                        "CNPJ consistência", False,
                        f"Divergente: DARF={cnpj_a}, Relatório={cnpj_r}, Recibo={cnpj_rec}",
                        details={"DARF": cnpj_a, "Relatório": cnpj_r, "Recibo": cnpj_rec},
                    ))

    return results


def check_principal_vs_saldo(docs: dict) -> list[CheckResult]:
    """Compara principal total dos DARFs com saldo a pagar total do Recibo."""
    results = []
    check = documentos_obrigatorios(["arrecadacao_de_receitas_federais", "recibo_de_entrega"], docs)
    if check is not True:
        return [CheckResult("Principal vs Saldo", False, str(check))]

    arrecadacoes = ensure_list(docs.get("arrecadacao_de_receitas_federais"))
    recibos = ensure_list(docs.get("recibo_de_entrega"))

    # Soma principal de todos os DARFs
    principal_total = 0.0
    for arrec in arrecadacoes:
        val = safe_float(arrec.get("totais", {}).get("principal_total"))
        if val is not None:
            principal_total += val

    for rec in recibos:
        saldo = None
        if isinstance(rec, dict):
            tributos = rec.get("reciboDCTFWeb", {}).get("totalizacao_tributos", [])
            if tributos and isinstance(tributos, list) and len(tributos) > 0:
                saldo = safe_float(tributos[0].get("total", {}).get("saldo_a_pagar"))
            elif isinstance(tributos, dict):
                saldo = safe_float(tributos.get("total", {}).get("saldo_a_pagar"))

        if saldo is not None and abs(principal_total - saldo) < 0.01:
            results.append(CheckResult(
                "Principal vs Saldo", True,
                f"DARF R$ {principal_total:,.2f} = Recibo R$ {saldo:,.2f}"
            ))
        else:
            results.append(CheckResult(
                "Principal vs Saldo", False,
                f"DARF R$ {principal_total:,.2f} ≠ Recibo R$ {saldo if saldo else 'N/A'}",
            ))

    return results


def check_saldo_a_pagar_attributes(docs: dict) -> list[CheckResult]:
    """Verifica atributos de saldo a pagar nos Recibos."""
    results = []
    recibos = ensure_list(docs.get("recibo_de_entrega"))

    if not recibos:
        return [CheckResult("Saldo a pagar (atributos)", False, "Nenhum recibo encontrado.")]

    attrs = [
        "contribuicao_previdenciaria_segurados",
        "contribuicao_previdenciaria_patronal",
        "contribuicao_outras_entidades_e_fundos",
        "contribuicoes_diversas",
        "irrf",
    ]

    for rec in recibos:
        doc_inner = rec.get("reciboDCTFWeb", rec) if isinstance(rec, dict) else {}
        tributos = doc_inner.get("totalizacao_tributos", [])
        entry = tributos[0] if isinstance(tributos, list) and tributos else (tributos if isinstance(tributos, dict) else {})

        details = {}
        total_saldo = 0.0
        for attr in attrs:
            data = entry.get(attr, {})
            val = safe_float(data.get("saldo_a_pagar", 0))
            val = val if val is not None else 0.0
            details[attr] = val
            total_saldo += val

        if abs(total_saldo) < 0.01:
            results.append(CheckResult(
                "Saldo a pagar (atributos)", True,
                "Todos os atributos com saldo zero.",
                details=details,
            ))
        else:
            results.append(CheckResult(
                "Saldo a pagar (atributos)", False,
                f"Saldo pendente: R$ {total_saldo:,.2f}",
                details=details,
            ))

    return results


def check_periodo_apuracao(docs: dict) -> list[CheckResult]:
    """Verifica consistência do período de apuração (N×N×N)."""
    results = []
    check = documentos_obrigatorios(
        ["arrecadacao_de_receitas_federais", "relatorio_de_declaracao_completa", "recibo_de_entrega"], docs
    )
    if check is not True:
        return [CheckResult("Período apuração", False, str(check))]

    arrecadacoes = ensure_list(docs.get("arrecadacao_de_receitas_federais"))
    relatorios = ensure_list(docs.get("relatorio_de_declaracao_completa"))
    recibos = ensure_list(docs.get("recibo_de_entrega"))

    for arrec in arrecadacoes:
        p1 = arrec.get("periodo_de_apuracao") if isinstance(arrec, dict) else None
        for rel in relatorios:
            p2 = rel.get("periodo_de_apuracao") if isinstance(rel, dict) else None
            for rec in recibos:
                p3 = None
                if isinstance(rec, dict):
                    p3 = rec.get("reciboDCTFWeb", {}).get("periodo_de_apuracao")

                periodos = {"DARF": p1, "Relatório": p2, "Recibo": p3}
                vals = set(v for v in periodos.values() if v)

                if len(vals) == 1:
                    results.append(CheckResult("Período apuração", True, f"Consistente: {vals.pop()}"))
                else:
                    results.append(CheckResult(
                        "Período apuração", False,
                        f"Divergente: {periodos}",
                        details=periodos,
                    ))

    return results


def check_razao_social(docs: dict) -> CheckResult:
    """Verifica consistência da razão social entre todos os documentos (Levenshtein ≤ 5)."""
    check = documentos_obrigatorios(REQUIRED_DOCS, docs)
    if check is not True:
        return CheckResult("Razão social (todos)", False, str(check))

    nomes = {
        "DARF": [normalize_name(d, "razao_social") for d in ensure_list(docs.get("arrecadacao_de_receitas_federais"))],
        "Comprovante": [normalize_name(d, "cliente") for d in ensure_list(docs.get("comprovante_de_pagamento"))],
        "Relatório": [normalize_name(d, "nome_do_contribuinte") for d in ensure_list(docs.get("relatorio_de_declaracao_completa"))],
        "Recibo": [normalize_name(d.get("reciboDCTFWeb", {}), "razao_social") for d in ensure_list(docs.get("recibo_de_entrega"))],
    }

    nomes_unicos = {tipo: list(set(vals)) for tipo, vals in nomes.items()}

    if any("não identificado" in vals for vals in nomes_unicos.values()):
        detail = {tipo: vals for tipo, vals in nomes_unicos.items()}
        return CheckResult("Razão social (todos)", False, "Razão social ausente em um ou mais documentos.", details=detail)

    todos = [v for vals in nomes_unicos.values() for v in vals]
    base = todos[0]
    ok = all(base == v or levenshtein_distance(base, v) <= 5 for v in todos[1:])

    detail = {tipo: vals for tipo, vals in nomes_unicos.items()}
    if ok:
        return CheckResult("Razão social (todos)", True, "Consistente entre documentos.", details=detail)
    return CheckResult("Razão social (todos)", False, "Divergência entre documentos.", details=detail)


def run_all_checks(docs: dict) -> list[CheckResult]:
    """Executa todas as validações do fluxo de recebimento."""
    results = []

    results.append(check_valid_docs(docs))
    results.extend(check_document_number(docs))
    results.extend(check_total_value(docs))
    results.extend(check_company_name(docs))
    results.extend(check_bank_authentication(docs))
    results.extend(check_cnpj_consistency(docs))
    results.extend(check_principal_vs_saldo(docs))
    results.extend(check_saldo_a_pagar_attributes(docs))
    results.extend(check_periodo_apuracao(docs))
    results.append(check_razao_social(docs))

    return results
