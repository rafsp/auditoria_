# pipeline/auditor-opin/pipeline_contracts.py
"""
Contratos canônicos do pipeline de auditoria OPIN.

Objetivo:
  - Formalizar o handoff entre classificação e transposição
  - Evitar acoplamento implícito por strings/kwargs soltos
  - Preparar o pipeline para usar schema_file de forma explícita

Escopo desta versão (Bloco 1, item 1.1):
  - Apenas definição do contrato
  - Sem ainda alterar o roteamento efetivo do schema_file nos transposers
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


SUPPORTED_PROCESS_KEYS: frozenset[str] = frozenset({
    "medicao",
    "rateio",
    "contas_abertas",
    "contas_pagar",
    "contas_receber",
    "prestacao",
})


_PROCESS_ALIASES: dict[str, str] = {
    "medicao": "medicao",
    "medição": "medicao",
    "rateio": "rateio",
    "contas_abertas": "contas_abertas",
    "contas abertas": "contas_abertas",
    "contas_pagar": "contas_pagar",
    "contas pagar": "contas_pagar",
    "contas a pagar": "contas_pagar",
    "contas_receber": "contas_receber",
    "contas receber": "contas_receber",
    "contas a receber": "contas_receber",
    "prestacao": "prestacao",
    "prestação": "prestacao",
    "prestacao de contas": "prestacao",
    "prestação de contas": "prestacao",
}


def normalize_process_key(process_key: str) -> str:
    """
    Normaliza aliases em português para a chave canônica do processo.
    """
    if not isinstance(process_key, str) or not process_key.strip():
        raise ValueError("process_key inválido: valor vazio ou não-string.")

    normalized = process_key.strip().lower()
    normalized = _PROCESS_ALIASES.get(normalized, normalized)

    if normalized not in SUPPORTED_PROCESS_KEYS:
        raise ValueError(
            f"process_key inválido: '{process_key}'. "
            f"Valores válidos: {sorted(SUPPORTED_PROCESS_KEYS)}"
        )
    return normalized


@dataclass
class ClassificationDecision:
    """
    Decisão operacional da classificação.

    Este é o contrato canônico que deve ser consumido pela orquestração
    e, posteriormente, pelos transposers.
    """
    process_key: str
    process_label: str
    schema_file: str
    classification_score: float
    required_coverage: float
    optional_coverage: float
    is_ambiguous: bool
    reasoning: str
    source_meta: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.process_key = normalize_process_key(self.process_key)

        if not isinstance(self.process_label, str) or not self.process_label.strip():
            raise ValueError("process_label é obrigatório.")

        if not isinstance(self.schema_file, str) or not self.schema_file.strip():
            raise ValueError("schema_file é obrigatório na ClassificationDecision.")

        self.classification_score = float(self.classification_score)
        self.required_coverage = float(self.required_coverage)
        self.optional_coverage = float(self.optional_coverage)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TransposeRequest:
    """
    Requisição formal de transposição.

    Ainda não substitui completamente a interface atual dos transposers,
    mas já define o contrato-alvo do pipeline.
    """
    markdown: str
    decision: ClassificationDecision
    runtime: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.markdown, str) or not self.markdown.strip():
            raise ValueError("markdown vazio na TransposeRequest.")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TransposeResponse:
    """
    Resposta padronizada de transposição.

    Será adotada pelos transposers na próxima etapa da refatoração.
    """
    success: bool
    process_key: str
    process_label: str
    schema_file: str
    data: dict[str, Any] | None
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.process_key = normalize_process_key(self.process_key)

        if not isinstance(self.process_label, str) or not self.process_label.strip():
            raise ValueError("process_label é obrigatório.")

        if not isinstance(self.schema_file, str) or not self.schema_file.strip():
            raise ValueError("schema_file é obrigatório na TransposeResponse.")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)