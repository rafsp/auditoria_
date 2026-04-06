# docflow/pipeline/validators/auditoria-opin.py
"""
DocFlow - Validador do fluxo OPIN.
"""
import logging
from pipeline.validators import (
    CheckResult, ensure_list, documentos_obrigatorios,
    safe_float, normalize_str, check_docs_recebidos,
)
from database import Document

logger = logging.getLogger(__name__)

REQUIRED_DOCS = {
    "medicao",
    "rateio"
}


def check_valid_docs(docs: Document) -> CheckResult:
    received_docs = set()
    
    for doc in docs:
        received_docs.add(doc.doc_type)

    check = received_docs.issuperset(REQUIRED_DOCS)
    if check is True:
        return CheckResult("Documentos obrigatórios", True, "Todos presentes.")
    return CheckResult("Documentos obrigatórios", False, str(check))

def run_all_checks(docs: dict) -> list[CheckResult]:
    results = []
    results.append(check_valid_docs(docs))
    # TODO: ou a gente cria mais métodos que retornam um CheckResult
    # TODO: ou a gente chama um agente que retorne algo no formato do CheckResult
    return results
