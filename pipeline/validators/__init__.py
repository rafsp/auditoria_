# docflow/pipeline/validators/__init__.py
"""
DocFlow - Base compartilhada para validadores.
Funções utilitárias, tipos e helpers usados por todos os fluxos.
"""
import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class CheckResult:
    """Resultado de uma verificação."""
    name: str
    passed: bool
    message: str
    details: dict | None = None


def ensure_list(obj) -> list:
    """Garante que o objeto seja uma lista (None → lista vazia)."""
    if obj is None:
        return []
    return obj if isinstance(obj, list) else [obj]


def documentos_obrigatorios(docs_obrigatorios: list[str], docs: dict) -> bool | str:
    """
    Verifica se todos os documentos obrigatórios estão presentes.
    Retorna True se todos existirem, ou string de erro.
    """
    faltantes = [v for v in docs_obrigatorios if v not in docs]
    nulos = [
        k for k, v in docs.items()
        if k in docs_obrigatorios and (v is None or (isinstance(v, list) and len(v) == 0))
    ]

    if not faltantes and not nulos:
        return True
    missing = faltantes + nulos
    return f"Documentos obrigatórios ausentes: {', '.join(missing)}"


def safe_float(value) -> float | None:
    """Converte valor para float de forma segura (SEM eval)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(".", "").replace(",", ".")
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def normalize_str(value) -> str:
    """Normaliza string para comparação."""
    if not value or not isinstance(value, str):
        return ""
    return value.lower().strip().replace(".", "").replace("-", "").replace("/", "")


def normalize_name(doc: dict, key: str) -> str:
    """Extrai e normaliza um campo de nome de um documento."""
    if not isinstance(doc, dict) or not doc:
        return "não identificado"
    value = str(doc.get(key, "não identificado")).strip().lower()
    if value in ("none", "não identificado", ""):
        return "não identificado"
    return value


def levenshtein_distance(s1: str, s2: str) -> int:
    """Calcula distância de Levenshtein sem dependência externa."""
    if len(s1) < len(s2):
        return levenshtein_distance(s2, s1)
    if len(s2) == 0:
        return len(s1)

    prev_row = range(len(s2) + 1)
    for i, c1 in enumerate(s1):
        curr_row = [i + 1]
        for j, c2 in enumerate(s2):
            insertions = prev_row[j + 1] + 1
            deletions = curr_row[j] + 1
            substitutions = prev_row[j] + (c1 != c2)
            curr_row.append(min(insertions, deletions, substitutions))
        prev_row = curr_row

    return prev_row[-1]


def check_docs_recebidos(docs: dict) -> dict:
    """Retorna contagem de arquivos por tipo de documento."""
    counts = {}
    for tipo_doc, arquivos in docs.items():
        label = tipo_doc.replace("_", " ").title()
        if isinstance(arquivos, list):
            counts[label] = len(arquivos)
        elif arquivos:
            counts[label] = 1
        else:
            counts[label] = 0
    return counts
