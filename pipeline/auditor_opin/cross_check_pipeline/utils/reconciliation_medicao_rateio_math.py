# pipeline/evaluations_opin/utils/reconciliation_math.py
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from pipeline.auditor_opin.self_check_pipeline.evaluation_contracts import (
    NumericTolerance,
    ReconciliationStatus,
)
from pipeline.auditor_opin.self_check_pipeline.utils.math_checks import (
    coerce_float,
    compare_numbers,
    resolve_tolerance,
)


# ---------------------------------------------------------------------------
# Estruturas auxiliares
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class ReconciliationComputation:
    """
    Resultado estruturado de uma reconciliação numérica entre dois lados.

    Convenção:
      source_value ~= target_value + explained_sum
    """
    source_value: float | None
    target_value: float | None

    direct_gap: float | None
    direct_abs_gap: float | None
    direct_relative_gap: float | None
    direct_match: bool

    explained_components: dict[str, float]
    explained_sum: float

    residual_gap: float | None
    residual_abs_gap: float | None
    residual_relative_gap: float | None
    residual_match: bool

    status: ReconciliationStatus
    abs_tol: float
    rel_tol: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_value": self.source_value,
            "target_value": self.target_value,
            "direct_gap": self.direct_gap,
            "direct_abs_gap": self.direct_abs_gap,
            "direct_relative_gap": self.direct_relative_gap,
            "direct_match": self.direct_match,
            "explained_components": dict(self.explained_components),
            "explained_sum": self.explained_sum,
            "residual_gap": self.residual_gap,
            "residual_abs_gap": self.residual_abs_gap,
            "residual_relative_gap": self.residual_relative_gap,
            "residual_match": self.residual_match,
            "status": self.status.value,
            "abs_tol": self.abs_tol,
            "rel_tol": self.rel_tol,
        }


# ---------------------------------------------------------------------------
# Helpers básicos
# ---------------------------------------------------------------------------

def normalize_component_value(value: Any) -> float:
    """
    Normaliza um componente explicativo para float.
    Valores nulos/inválidos viram 0.0.
    """
    coerced = coerce_float(value)
    return 0.0 if coerced is None else coerced


def normalize_explained_components(
    components: Mapping[str, Any] | None,
) -> dict[str, float]:
    """
    Normaliza os componentes explicativos em um dict[str, float].
    """
    if not components:
        return {}

    normalized: dict[str, float] = {}
    for key, value in components.items():
        normalized[str(key)] = normalize_component_value(value)
    return normalized


def sum_explained_components(
    components: Mapping[str, Any] | None,
) -> float:
    """
    Soma os componentes explicativos, tratando nulos como zero.
    """
    normalized = normalize_explained_components(components)
    return sum(normalized.values())


# ---------------------------------------------------------------------------
# Gaps e comparações
# ---------------------------------------------------------------------------

def compute_direct_gap(
    source_value: Any,
    target_value: Any,
) -> float | None:
    """
    Calcula o gap direto:
      source - target
    """
    source_f = coerce_float(source_value)
    target_f = coerce_float(target_value)

    if source_f is None or target_f is None:
        return None

    return source_f - target_f


def compute_expected_target(
    source_value: Any,
    explained_components: Mapping[str, Any] | None = None,
) -> float | None:
    """
    Calcula o target implícito esperado:
      expected_target = source - explained_sum
    """
    source_f = coerce_float(source_value)
    if source_f is None:
        return None

    explained_sum = sum_explained_components(explained_components)
    return source_f - explained_sum


def compute_residual_gap(
    source_value: Any,
    target_value: Any,
    explained_components: Mapping[str, Any] | None = None,
) -> float | None:
    """
    Calcula o gap residual:
      residual = source - (target + explained_sum)

    Interpretação:
      - residual ~= 0  => gap explicado
      - residual != 0 => sobra diferença não explicada
    """
    source_f = coerce_float(source_value)
    target_f = coerce_float(target_value)

    if source_f is None or target_f is None:
        return None

    explained_sum = sum_explained_components(explained_components)
    return source_f - (target_f + explained_sum)


def compare_direct_values(
    source_value: Any,
    target_value: Any,
    tolerance: NumericTolerance | None = None,
) -> dict[str, Any]:
    """
    Compara source_value vs target_value diretamente.
    """
    tol = resolve_tolerance(tolerance)
    comparison = compare_numbers(
        expected=source_value,
        observed=target_value,
        tolerance=tol,
    )

    return {
        "source_value": comparison.expected,
        "target_value": comparison.observed,
        "difference": comparison.difference,
        "abs_difference": comparison.abs_difference,
        "relative_difference": comparison.relative_difference,
        "passed": comparison.passed,
        "abs_tol": comparison.abs_tol,
        "rel_tol": comparison.rel_tol,
    }


def compare_residual_gap(
    source_value: Any,
    target_value: Any,
    explained_components: Mapping[str, Any] | None = None,
    tolerance: NumericTolerance | None = None,
) -> dict[str, Any]:
    """
    Compara o gap residual contra zero.
    """
    tol = resolve_tolerance(tolerance)
    residual_gap = compute_residual_gap(
        source_value=source_value,
        target_value=target_value,
        explained_components=explained_components,
    )

    comparison = compare_numbers(
        expected=0.0,
        observed=residual_gap,
        tolerance=tol,
    )

    return {
        "residual_gap": residual_gap,
        "abs_residual_gap": comparison.abs_difference,
        "relative_residual_gap": comparison.relative_difference,
        "passed": comparison.passed,
        "abs_tol": comparison.abs_tol,
        "rel_tol": comparison.rel_tol,
    }


# ---------------------------------------------------------------------------
# Classificação da reconciliação
# ---------------------------------------------------------------------------

def classify_reconciliation_status(
    *,
    direct_match: bool,
    residual_match: bool,
) -> ReconciliationStatus:
    """
    Classifica o status da reconciliação.

    Regras:
      - matched: source ~= target
      - explained_gap: source != target, mas source ~= target + explained_sum
      - unexplained_gap: sobra gap residual
    """
    if direct_match:
        return ReconciliationStatus.MATCHED
    if residual_match:
        return ReconciliationStatus.EXPLAINED_GAP
    return ReconciliationStatus.UNEXPLAINED_GAP


# ---------------------------------------------------------------------------
# Computação consolidada
# ---------------------------------------------------------------------------

def compute_reconciliation(
    *,
    source_value: Any,
    target_value: Any,
    explained_components: Mapping[str, Any] | None = None,
    tolerance: NumericTolerance | None = None,
) -> ReconciliationComputation:
    """
    Computa a reconciliação completa entre dois lados.

    Convenção:
      source ~= target + explained_sum
    """
    tol = resolve_tolerance(tolerance)

    source_f = coerce_float(source_value)
    target_f = coerce_float(target_value)
    normalized_components = normalize_explained_components(explained_components)
    explained_sum = sum(normalized_components.values())

    direct = compare_numbers(
        expected=source_f,
        observed=target_f,
        tolerance=tol,
    )

    residual_gap = compute_residual_gap(
        source_value=source_f,
        target_value=target_f,
        explained_components=normalized_components,
    )

    residual = compare_numbers(
        expected=0.0,
        observed=residual_gap,
        tolerance=tol,
    )

    status = classify_reconciliation_status(
        direct_match=direct.passed,
        residual_match=residual.passed,
    )

    return ReconciliationComputation(
        source_value=source_f,
        target_value=target_f,

        direct_gap=direct.difference,
        direct_abs_gap=direct.abs_difference,
        direct_relative_gap=direct.relative_difference,
        direct_match=direct.passed,

        explained_components=normalized_components,
        explained_sum=explained_sum,

        residual_gap=residual_gap,
        residual_abs_gap=residual.abs_difference,
        residual_relative_gap=residual.relative_difference,
        residual_match=residual.passed,

        status=status,
        abs_tol=tol.abs_tol,
        rel_tol=tol.rel_tol,
    )


# ---------------------------------------------------------------------------
# Helpers para métricas e evidência
# ---------------------------------------------------------------------------

def build_reconciliation_metrics(
    *,
    source_value: Any,
    target_value: Any,
    explained_components: Mapping[str, Any] | None = None,
    tolerance: NumericTolerance | None = None,
) -> dict[str, Any]:
    """
    Constrói dict pronto para ReconciliationResult.metrics.
    """
    computation = compute_reconciliation(
        source_value=source_value,
        target_value=target_value,
        explained_components=explained_components,
        tolerance=tolerance,
    )
    return computation.to_dict()


def build_reconciliation_evidence(
    *,
    source_label: str,
    source_value: Any,
    target_label: str,
    target_value: Any,
    explained_components: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Constrói evidência semântica simples para o reconciliador.
    """
    normalized_components = normalize_explained_components(explained_components)

    return {
        "source": {
            "label": source_label,
            "value": coerce_float(source_value),
        },
        "target": {
            "label": target_label,
            "value": coerce_float(target_value),
        },
        "explained_components": normalized_components,
        "explained_sum": sum(normalized_components.values()),
    }


# ---------------------------------------------------------------------------
# Helper de debug / notebook
# ---------------------------------------------------------------------------

def summarize_reconciliation_for_notebook(
    *,
    source_value: Any,
    target_value: Any,
    explained_components: Mapping[str, Any] | None = None,
    tolerance: NumericTolerance | None = None,
) -> dict[str, Any]:
    """
    Resumo curto e amigável da reconciliação para notebook.
    """
    computation = compute_reconciliation(
        source_value=source_value,
        target_value=target_value,
        explained_components=explained_components,
        tolerance=tolerance,
    )

    return {
        "source_value": computation.source_value,
        "target_value": computation.target_value,
        "explained_sum": computation.explained_sum,
        "direct_gap": computation.direct_gap,
        "residual_gap": computation.residual_gap,
        "direct_match": computation.direct_match,
        "residual_match": computation.residual_match,
        "status": computation.status.value,
    }