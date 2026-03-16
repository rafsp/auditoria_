# docflow/pipeline/extraction_validator.py
"""
DocFlow - Validação pós-extração.
Verifica se o JSON extraído pela LLM tem os campos mínimos esperados.
Não usa Pydantic (evita dependência extra) — validação leve com dicts.
"""
import logging

logger = logging.getLogger(__name__)

# Campos obrigatórios por tipo de documento (campo → tipo esperado)
REQUIRED_FIELDS = {
    "arrecadacao_de_receitas_federais": {
        "cnpj": str,
        "razao_social": str,
        "periodo_de_apuracao": str,
        "numero_do_documento": str,
        "valor_total_do_documento": (int, float, str),
    },
    "comprovante_de_pagamento": {
        "numero_do_documento": str,
        "valor_total": (int, float, str),
    },
    "relatorio_de_declaracao_completa": {
        "cnpj": str,
        "periodo_de_apuracao": str,
    },
    "recibo_de_entrega": {
        "reciboDCTFWeb": dict,
    },
    "requerimento_parcelamento": {
        "cnpj": str,
        "nome_empresarial": str,
        "modalidade": str,
    },
    "recibo_perdcomp": {
        "cnpj": str,
    },
    "relatorio_perdcomp": {
        "cnpj": str,
    },
    "guia_fgts": {
        "razao_social": str,
        "cnpj": str,
        "identificador": str,
        "valor_total": (int, float, str),
    },
    "detalhe_guia_emitida": {
        "nome_empregador": str,
        "numero_da_guia": str,
    },
}


def validate_extraction(doc_type: str, data: dict) -> tuple[bool, list[str]]:
    """
    Valida se os dados extraídos contêm os campos mínimos esperados.

    Args:
        doc_type: Tipo do documento.
        data: Dict com dados extraídos pela LLM.

    Returns:
        (is_valid, list_of_warnings)
    """
    if not isinstance(data, dict):
        return False, [f"Esperado dict, recebeu {type(data).__name__}"]

    required = REQUIRED_FIELDS.get(doc_type, {})
    if not required:
        # Tipo desconhecido — aceita sem validar
        return True, []

    warnings = []
    for field, expected_type in required.items():
        value = data.get(field)

        if value is None:
            warnings.append(f"Campo '{field}' ausente.")
            continue

        if value == "NÃO IDENTIFICADO":
            warnings.append(f"Campo '{field}' não identificado pela LLM.")
            continue

        if not isinstance(value, expected_type):
            # Se esperava número mas veio string numérica, aceita
            if expected_type in ((int, float, str), str):
                continue
            warnings.append(
                f"Campo '{field}': esperado {expected_type.__name__ if isinstance(expected_type, type) else expected_type}, "
                f"recebeu {type(value).__name__}."
            )

    is_valid = not any("ausente" in w for w in warnings)

    if warnings:
        logger.warning(f"Validação '{doc_type}': {len(warnings)} avisos — {'; '.join(warnings)}")
    else:
        logger.info(f"Validação '{doc_type}': OK")

    return is_valid, warnings
