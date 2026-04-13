# pipeline/evaluations_opin/contracts.py
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping


# ---------------------------------------------------------------------------
# Constantes padrão
# ---------------------------------------------------------------------------

DEFAULT_ABS_TOL: float = 0.01
DEFAULT_REL_TOL: float = 1e-6


# ---------------------------------------------------------------------------
# Enum de severidade
# ---------------------------------------------------------------------------

class SeverityLevel(str, Enum):
    """
    Severidade padronizada para checks e reconciliações.
    """
    BAIXO = "baixo"
    MEDIO = "medio"
    ALTO = "alto"

    @classmethod
    def coerce(cls, value: str | "SeverityLevel") -> "SeverityLevel":
        if isinstance(value, cls):
            return value

        normalized = str(value).strip().lower()
        aliases = {
            "baixo": cls.BAIXO,
            "low": cls.BAIXO,
            "med": cls.MEDIO,
            "medio": cls.MEDIO,
            "médio": cls.MEDIO,
            "medium": cls.MEDIO,
            "alto": cls.ALTO,
            "high": cls.ALTO,
            "critico": cls.ALTO,
            "crítico": cls.ALTO,
            "critical": cls.ALTO,
        }

        if normalized not in aliases:
            raise ValueError(
                f"Severidade inválida: {value!r}. "
                f"Valores aceitos: {[e.value for e in cls]}"
            )

        return aliases[normalized]


# ---------------------------------------------------------------------------
# Enum de status de reconciliação
# ---------------------------------------------------------------------------

class ReconciliationStatus(str, Enum):
    """
    Status padronizado para resultados de reconciliação cruzada.
    """
    MATCHED = "matched"
    EXPLAINED_GAP = "explained_gap"
    UNEXPLAINED_GAP = "unexplained_gap"

    @classmethod
    def coerce(cls, value: str | "ReconciliationStatus") -> "ReconciliationStatus":
        if isinstance(value, cls):
            return value

        normalized = str(value).strip().lower()
        aliases = {
            "matched": cls.MATCHED,
            "ok": cls.MATCHED,
            "match": cls.MATCHED,
            "explained_gap": cls.EXPLAINED_GAP,
            "explained": cls.EXPLAINED_GAP,
            "gap_explicado": cls.EXPLAINED_GAP,
            "unexplained_gap": cls.UNEXPLAINED_GAP,
            "unexplained": cls.UNEXPLAINED_GAP,
            "gap_nao_explicado": cls.UNEXPLAINED_GAP,
            "gap_não_explicado": cls.UNEXPLAINED_GAP,
        }

        if normalized not in aliases:
            raise ValueError(
                f"Status de reconciliação inválido: {value!r}. "
                f"Valores aceitos: {[e.value for e in cls]}"
            )

        return aliases[normalized]


# ---------------------------------------------------------------------------
# Tolerância numérica
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class NumericTolerance:
    """
    Dupla tolerância numérica:
      - abs_tol: tolerância absoluta
      - rel_tol: tolerância relativa
    """
    abs_tol: float = DEFAULT_ABS_TOL
    rel_tol: float = DEFAULT_REL_TOL

    def __post_init__(self) -> None:
        if self.abs_tol < 0:
            raise ValueError("abs_tol deve ser >= 0.")
        if self.rel_tol < 0:
            raise ValueError("rel_tol deve ser >= 0.")

    def to_dict(self) -> dict[str, float]:
        return {
            "abs_tol": self.abs_tol,
            "rel_tol": self.rel_tol,
        }


# ---------------------------------------------------------------------------
# Documento normalizado da camada de avaliação
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class ProcessDocument:
    """
    Documento já normalizado e pronto para avaliação/reconciliação.
    """
    process_key: str
    payload: dict[str, Any]
    schema_file: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    source_metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.process_key = str(self.process_key).strip().lower()
        if not self.process_key:
            raise ValueError("process_key não pode ser vazio.")

        if not isinstance(self.payload, dict):
            raise TypeError("payload deve ser um dict.")

        if not isinstance(self.metadata, dict):
            raise TypeError("metadata deve ser um dict.")

        if not isinstance(self.source_metadata, dict):
            raise TypeError("source_metadata deve ser um dict.")

    @classmethod
    def from_payload(
        cls,
        process_key: str,
        payload: Mapping[str, Any],
        schema_file: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        source_metadata: Mapping[str, Any] | None = None,
    ) -> "ProcessDocument":
        if not isinstance(payload, Mapping):
            raise TypeError("payload deve ser Mapping/dict.")

        return cls(
            process_key=process_key,
            payload=dict(deepcopy(dict(payload))),
            schema_file=schema_file,
            metadata=dict(deepcopy(dict(metadata or {}))),
            source_metadata=dict(deepcopy(dict(source_metadata or {}))),
        )

    @classmethod
    def from_transposer_output(
        cls,
        process_key: str,
        output: Mapping[str, Any],
        schema_file: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> "ProcessDocument":
        if not isinstance(output, Mapping):
            raise TypeError("output deve ser Mapping/dict.")

        output_dict = dict(output)

        if "data" not in output_dict:
            return cls.from_payload(
                process_key=process_key,
                payload=output_dict,
                schema_file=schema_file,
                metadata=metadata,
                source_metadata={},
            )

        raw_data = output_dict.get("data")
        if raw_data is None:
            raw_data = {}

        if not isinstance(raw_data, Mapping):
            raise TypeError("output['data'] deve ser Mapping/dict.")

        resolved_schema_file = (
            schema_file
            or output_dict.get("schema_file")
            or (output_dict.get("metadata") or {}).get("effective_schema_file")
            or (output_dict.get("metadata") or {}).get("requested_schema_file")
        )

        merged_metadata: dict[str, Any] = {}
        if isinstance(output_dict.get("metadata"), Mapping):
            merged_metadata.update(deepcopy(dict(output_dict["metadata"])))
        if metadata:
            merged_metadata.update(deepcopy(dict(metadata)))

        source_metadata = {
            k: deepcopy(v)
            for k, v in output_dict.items()
            if k != "data"
        }

        return cls(
            process_key=process_key,
            payload=dict(deepcopy(dict(raw_data))),
            schema_file=resolved_schema_file,
            metadata=merged_metadata,
            source_metadata=source_metadata,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "process_key": self.process_key,
            "schema_file": self.schema_file,
            "payload": deepcopy(self.payload),
            "metadata": deepcopy(self.metadata),
            "source_metadata": deepcopy(self.source_metadata),
        }


# ---------------------------------------------------------------------------
# Resultado unitário de check (onda 1)
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class CheckResult:
    """
    Resultado unitário de um check determinístico.
    """
    check_id: str
    process_key: str
    severity: SeverityLevel
    passed: bool
    title: str
    description: str

    evidence: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    path: str | None = None
    recommendation: str | None = None

    def __post_init__(self) -> None:
        self.process_key = str(self.process_key).strip().lower()
        if not self.process_key:
            raise ValueError("process_key não pode ser vazio.")

        self.check_id = str(self.check_id).strip()
        if not self.check_id:
            raise ValueError("check_id não pode ser vazio.")

        self.title = str(self.title).strip()
        if not self.title:
            raise ValueError("title não pode ser vazio.")

        self.description = str(self.description).strip()
        if not self.description:
            raise ValueError("description não pode ser vazio.")

        self.severity = SeverityLevel.coerce(self.severity)

        if not isinstance(self.evidence, dict):
            raise TypeError("evidence deve ser dict.")

        if not isinstance(self.metrics, dict):
            raise TypeError("metrics deve ser dict.")

        if not isinstance(self.tags, list):
            raise TypeError("tags deve ser list.")

    @classmethod
    def ok(
        cls,
        *,
        check_id: str,
        process_key: str,
        title: str,
        description: str,
        severity: SeverityLevel | str = SeverityLevel.BAIXO,
        evidence: Mapping[str, Any] | None = None,
        metrics: Mapping[str, Any] | None = None,
        tags: Iterable[str] | None = None,
        path: str | None = None,
        recommendation: str | None = None,
    ) -> "CheckResult":
        return cls(
            check_id=check_id,
            process_key=process_key,
            severity=SeverityLevel.coerce(severity),
            passed=True,
            title=title,
            description=description,
            evidence=dict(deepcopy(dict(evidence or {}))),
            metrics=dict(deepcopy(dict(metrics or {}))),
            tags=list(tags or []),
            path=path,
            recommendation=recommendation,
        )

    @classmethod
    def fail(
        cls,
        *,
        check_id: str,
        process_key: str,
        title: str,
        description: str,
        severity: SeverityLevel | str,
        evidence: Mapping[str, Any] | None = None,
        metrics: Mapping[str, Any] | None = None,
        tags: Iterable[str] | None = None,
        path: str | None = None,
        recommendation: str | None = None,
    ) -> "CheckResult":
        return cls(
            check_id=check_id,
            process_key=process_key,
            severity=SeverityLevel.coerce(severity),
            passed=False,
            title=title,
            description=description,
            evidence=dict(deepcopy(dict(evidence or {}))),
            metrics=dict(deepcopy(dict(metrics or {}))),
            tags=list(tags or []),
            path=path,
            recommendation=recommendation,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "process_key": self.process_key,
            "severity": self.severity.value,
            "passed": self.passed,
            "title": self.title,
            "description": self.description,
            "evidence": deepcopy(self.evidence),
            "metrics": deepcopy(self.metrics),
            "tags": list(self.tags),
            "path": self.path,
            "recommendation": self.recommendation,
        }


# ---------------------------------------------------------------------------
# Resumo consolidado da avaliação por processo (onda 1)
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class EvaluationSummary:
    total_checks: int
    passed_checks: int
    failed_checks: int
    success_rate: float
    max_severity: SeverityLevel | None
    counts_by_severity: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_checks": self.total_checks,
            "passed_checks": self.passed_checks,
            "failed_checks": self.failed_checks,
            "success_rate": self.success_rate,
            "max_severity": self.max_severity.value if self.max_severity else None,
            "counts_by_severity": deepcopy(self.counts_by_severity),
        }


# ---------------------------------------------------------------------------
# Resultado consolidado por processo (onda 1)
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class ProcessEvaluationResult:
    """
    Saída consolidada da onda 1 por processo.
    """
    process_key: str
    schema_file: str | None = None
    checks: list[CheckResult] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    tolerance: NumericTolerance = field(default_factory=NumericTolerance)

    def __post_init__(self) -> None:
        self.process_key = str(self.process_key).strip().lower()
        if not self.process_key:
            raise ValueError("process_key não pode ser vazio.")

        if not isinstance(self.checks, list):
            raise TypeError("checks deve ser list.")

        if not isinstance(self.metadata, dict):
            raise TypeError("metadata deve ser dict.")

        for check in self.checks:
            if check.process_key != self.process_key:
                raise ValueError(
                    f"Check {check.check_id!r} pertence ao processo "
                    f"{check.process_key!r}, mas o resultado consolidado é "
                    f"{self.process_key!r}."
                )

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)

    @property
    def failed(self) -> bool:
        return not self.passed

    def add_check(self, check: CheckResult) -> None:
        if check.process_key != self.process_key:
            raise ValueError(
                f"Não é possível adicionar check do processo "
                f"{check.process_key!r} em resultado de {self.process_key!r}."
            )
        self.checks.append(check)

    def extend_checks(self, checks: Iterable[CheckResult]) -> None:
        for check in checks:
            self.add_check(check)

    def build_summary(self) -> EvaluationSummary:
        total = len(self.checks)
        passed = sum(1 for c in self.checks if c.passed)
        failed = total - passed

        counts_by_severity = {
            SeverityLevel.BAIXO.value: 0,
            SeverityLevel.MEDIO.value: 0,
            SeverityLevel.ALTO.value: 0,
        }

        max_severity: SeverityLevel | None = None
        severity_rank = {
            SeverityLevel.BAIXO: 1,
            SeverityLevel.MEDIO: 2,
            SeverityLevel.ALTO: 3,
        }

        for check in self.checks:
            counts_by_severity[check.severity.value] += 1
            if not check.passed:
                if max_severity is None:
                    max_severity = check.severity
                elif severity_rank[check.severity] > severity_rank[max_severity]:
                    max_severity = check.severity

        success_rate = (passed / total) if total else 1.0

        return EvaluationSummary(
            total_checks=total,
            passed_checks=passed,
            failed_checks=failed,
            success_rate=success_rate,
            max_severity=max_severity,
            counts_by_severity=counts_by_severity,
        )

    def to_dict(self) -> dict[str, Any]:
        summary = self.build_summary()
        return {
            "process_key": self.process_key,
            "schema_file": self.schema_file,
            "passed": self.passed,
            "summary": summary.to_dict(),
            "checks": [check.to_dict() for check in self.checks],
            "metadata": deepcopy(self.metadata),
            "tolerance": self.tolerance.to_dict(),
        }


# ---------------------------------------------------------------------------
# Resultado unitário de reconciliação (onda 2)
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class ReconciliationResult:
    """
    Resultado unitário de reconciliação cruzada entre dois processos.
    """
    reconciliation_id: str
    source_process: str
    target_process: str
    severity: SeverityLevel
    status: ReconciliationStatus
    title: str
    description: str

    source_value: float | None = None
    target_value: float | None = None
    difference: float | None = None

    explained_components: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    path: str | None = None
    recommendation: str | None = None

    def __post_init__(self) -> None:
        self.reconciliation_id = str(self.reconciliation_id).strip()
        if not self.reconciliation_id:
            raise ValueError("reconciliation_id não pode ser vazio.")

        self.source_process = str(self.source_process).strip().lower()
        self.target_process = str(self.target_process).strip().lower()

        if not self.source_process:
            raise ValueError("source_process não pode ser vazio.")
        if not self.target_process:
            raise ValueError("target_process não pode ser vazio.")

        self.title = str(self.title).strip()
        if not self.title:
            raise ValueError("title não pode ser vazio.")

        self.description = str(self.description).strip()
        if not self.description:
            raise ValueError("description não pode ser vazio.")

        self.severity = SeverityLevel.coerce(self.severity)
        self.status = ReconciliationStatus.coerce(self.status)

        if not isinstance(self.explained_components, dict):
            raise TypeError("explained_components deve ser dict.")
        if not isinstance(self.evidence, dict):
            raise TypeError("evidence deve ser dict.")
        if not isinstance(self.metrics, dict):
            raise TypeError("metrics deve ser dict.")
        if not isinstance(self.tags, list):
            raise TypeError("tags deve ser list.")

    @property
    def passed(self) -> bool:
        return self.status in {
            ReconciliationStatus.MATCHED,
            ReconciliationStatus.EXPLAINED_GAP,
        }

    @classmethod
    def build(
        cls,
        *,
        reconciliation_id: str,
        source_process: str,
        target_process: str,
        severity: SeverityLevel | str,
        status: ReconciliationStatus | str,
        title: str,
        description: str,
        source_value: float | None = None,
        target_value: float | None = None,
        difference: float | None = None,
        explained_components: Mapping[str, Any] | None = None,
        evidence: Mapping[str, Any] | None = None,
        metrics: Mapping[str, Any] | None = None,
        tags: Iterable[str] | None = None,
        path: str | None = None,
        recommendation: str | None = None,
    ) -> "ReconciliationResult":
        return cls(
            reconciliation_id=reconciliation_id,
            source_process=source_process,
            target_process=target_process,
            severity=SeverityLevel.coerce(severity),
            status=ReconciliationStatus.coerce(status),
            title=title,
            description=description,
            source_value=source_value,
            target_value=target_value,
            difference=difference,
            explained_components=dict(deepcopy(dict(explained_components or {}))),
            evidence=dict(deepcopy(dict(evidence or {}))),
            metrics=dict(deepcopy(dict(metrics or {}))),
            tags=list(tags or []),
            path=path,
            recommendation=recommendation,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "reconciliation_id": self.reconciliation_id,
            "source_process": self.source_process,
            "target_process": self.target_process,
            "severity": self.severity.value,
            "status": self.status.value,
            "passed": self.passed,
            "title": self.title,
            "description": self.description,
            "source_value": self.source_value,
            "target_value": self.target_value,
            "difference": self.difference,
            "explained_components": deepcopy(self.explained_components),
            "evidence": deepcopy(self.evidence),
            "metrics": deepcopy(self.metrics),
            "tags": list(self.tags),
            "path": self.path,
            "recommendation": self.recommendation,
        }


# ---------------------------------------------------------------------------
# Resumo consolidado da reconciliação cruzada (onda 2)
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class CrossProcessSummary:
    total_reconciliations: int
    passed_reconciliations: int
    failed_reconciliations: int
    matched_count: int
    explained_gap_count: int
    unexplained_gap_count: int
    success_rate: float
    max_severity: SeverityLevel | None
    counts_by_severity: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_reconciliations": self.total_reconciliations,
            "passed_reconciliations": self.passed_reconciliations,
            "failed_reconciliations": self.failed_reconciliations,
            "matched_count": self.matched_count,
            "explained_gap_count": self.explained_gap_count,
            "unexplained_gap_count": self.unexplained_gap_count,
            "success_rate": self.success_rate,
            "max_severity": self.max_severity.value if self.max_severity else None,
            "counts_by_severity": deepcopy(self.counts_by_severity),
        }


# ---------------------------------------------------------------------------
# Resultado consolidado entre processos (onda 2)
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class CrossProcessEvaluationResult:
    """
    Saída consolidada da onda 2 entre dois processos.
    """
    source_process: str
    target_process: str
    reconciliations: list[ReconciliationResult] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    tolerance: NumericTolerance = field(default_factory=NumericTolerance)

    def __post_init__(self) -> None:
        self.source_process = str(self.source_process).strip().lower()
        self.target_process = str(self.target_process).strip().lower()

        if not self.source_process:
            raise ValueError("source_process não pode ser vazio.")
        if not self.target_process:
            raise ValueError("target_process não pode ser vazio.")

        if not isinstance(self.reconciliations, list):
            raise TypeError("reconciliations deve ser list.")
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata deve ser dict.")

        for reconciliation in self.reconciliations:
            if reconciliation.source_process != self.source_process:
                raise ValueError(
                    f"Reconciliação {reconciliation.reconciliation_id!r} pertence ao "
                    f"source_process {reconciliation.source_process!r}, mas o resultado "
                    f"consolidado usa {self.source_process!r}."
                )
            if reconciliation.target_process != self.target_process:
                raise ValueError(
                    f"Reconciliação {reconciliation.reconciliation_id!r} pertence ao "
                    f"target_process {reconciliation.target_process!r}, mas o resultado "
                    f"consolidado usa {self.target_process!r}."
                )

    @property
    def passed(self) -> bool:
        return all(rec.passed for rec in self.reconciliations)

    @property
    def failed(self) -> bool:
        return not self.passed

    def add_reconciliation(self, reconciliation: ReconciliationResult) -> None:
        if reconciliation.source_process != self.source_process:
            raise ValueError(
                f"Não é possível adicionar reconciliação com source_process "
                f"{reconciliation.source_process!r} em consolidado de "
                f"{self.source_process!r}."
            )
        if reconciliation.target_process != self.target_process:
            raise ValueError(
                f"Não é possível adicionar reconciliação com target_process "
                f"{reconciliation.target_process!r} em consolidado de "
                f"{self.target_process!r}."
            )
        self.reconciliations.append(reconciliation)

    def extend_reconciliations(
        self,
        reconciliations: Iterable[ReconciliationResult],
    ) -> None:
        for reconciliation in reconciliations:
            self.add_reconciliation(reconciliation)

    def build_summary(self) -> CrossProcessSummary:
        total = len(self.reconciliations)
        passed = sum(1 for r in self.reconciliations if r.passed)
        failed = total - passed

        matched_count = sum(
            1 for r in self.reconciliations if r.status == ReconciliationStatus.MATCHED
        )
        explained_gap_count = sum(
            1
            for r in self.reconciliations
            if r.status == ReconciliationStatus.EXPLAINED_GAP
        )
        unexplained_gap_count = sum(
            1
            for r in self.reconciliations
            if r.status == ReconciliationStatus.UNEXPLAINED_GAP
        )

        counts_by_severity = {
            SeverityLevel.BAIXO.value: 0,
            SeverityLevel.MEDIO.value: 0,
            SeverityLevel.ALTO.value: 0,
        }

        max_severity: SeverityLevel | None = None
        severity_rank = {
            SeverityLevel.BAIXO: 1,
            SeverityLevel.MEDIO: 2,
            SeverityLevel.ALTO: 3,
        }

        for reconciliation in self.reconciliations:
            counts_by_severity[reconciliation.severity.value] += 1
            if not reconciliation.passed:
                if max_severity is None:
                    max_severity = reconciliation.severity
                elif severity_rank[reconciliation.severity] > severity_rank[max_severity]:
                    max_severity = reconciliation.severity

        success_rate = (passed / total) if total else 1.0

        return CrossProcessSummary(
            total_reconciliations=total,
            passed_reconciliations=passed,
            failed_reconciliations=failed,
            matched_count=matched_count,
            explained_gap_count=explained_gap_count,
            unexplained_gap_count=unexplained_gap_count,
            success_rate=success_rate,
            max_severity=max_severity,
            counts_by_severity=counts_by_severity,
        )

    def to_dict(self) -> dict[str, Any]:
        summary = self.build_summary()
        return {
            "source_process": self.source_process,
            "target_process": self.target_process,
            "passed": self.passed,
            "summary": summary.to_dict(),
            "reconciliations": [rec.to_dict() for rec in self.reconciliations],
            "metadata": deepcopy(self.metadata),
            "tolerance": self.tolerance.to_dict(),
        }


# ---------------------------------------------------------------------------
# Helpers de construção - onda 1
# ---------------------------------------------------------------------------

def build_process_document(
    *,
    process_key: str,
    payload_or_output: Mapping[str, Any],
    schema_file: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    assume_transposer_wrapper: bool = True,
) -> ProcessDocument:
    """
    Helper conveniente para uso em notebook.
    """
    if assume_transposer_wrapper:
        return ProcessDocument.from_transposer_output(
            process_key=process_key,
            output=payload_or_output,
            schema_file=schema_file,
            metadata=metadata,
        )

    return ProcessDocument.from_payload(
        process_key=process_key,
        payload=payload_or_output,
        schema_file=schema_file,
        metadata=metadata,
    )


def build_process_evaluation_result(
    *,
    process_key: str,
    schema_file: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    tolerance: NumericTolerance | None = None,
) -> ProcessEvaluationResult:
    return ProcessEvaluationResult(
        process_key=process_key,
        schema_file=schema_file,
        metadata=dict(deepcopy(dict(metadata or {}))),
        tolerance=tolerance or NumericTolerance(),
    )


# ---------------------------------------------------------------------------
# Helpers de construção - onda 2
# ---------------------------------------------------------------------------

def build_cross_process_evaluation_result(
    *,
    source_process: str,
    target_process: str,
    metadata: Mapping[str, Any] | None = None,
    tolerance: NumericTolerance | None = None,
) -> CrossProcessEvaluationResult:
    return CrossProcessEvaluationResult(
        source_process=source_process,
        target_process=target_process,
        metadata=dict(deepcopy(dict(metadata or {}))),
        tolerance=tolerance or NumericTolerance(),
    )


# ---------------------------------------------------------------------------
# Contratos do processing_pipeline (classificação e transposição)
# ---------------------------------------------------------------------------

@dataclass
class ClassificationDecision:
    """
    Decisão canônica de classificação — saída operacional do ProcessClassifier.
    Gerada via ClassificationResult.to_decision().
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "process_key": self.process_key,
            "process_label": self.process_label,
            "schema_file": self.schema_file,
            "classification_score": self.classification_score,
            "required_coverage": self.required_coverage,
            "optional_coverage": self.optional_coverage,
            "is_ambiguous": self.is_ambiguous,
            "reasoning": self.reasoning,
            "source_meta": deepcopy(self.source_meta),
            "metadata": deepcopy(self.metadata),
        }


@dataclass
class TransposeResponse:
    """
    Resposta padronizada do transposer — saída de data_transposer_*.
    """
    success: bool
    process_key: str
    process_label: str
    schema_file: str | None
    data: dict[str, Any] | None
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "process_key": self.process_key,
            "process_label": self.process_label,
            "schema_file": self.schema_file,
            "data": deepcopy(self.data) if self.data else None,
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "metadata": deepcopy(self.metadata),
        }