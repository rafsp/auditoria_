# pipeline/evaluations_opin/utils/math_checks.py
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from pipeline.auditor_opin.self_check_pipeline.evaluation_pipeline.evaluation_contracts import (
    DEFAULT_ABS_TOL,
    DEFAULT_REL_TOL,
    NumericTolerance,
)


# ---------------------------------------------------------------------------
# Constantes auxiliares
# ---------------------------------------------------------------------------

NULL_LIKE_STRINGS = {
    "",
    "-",
    "—",
    "null",
    "none",
    "nan",
    "#ref!",
    "#n/a",
    "n/a",
}


# ---------------------------------------------------------------------------
# Estruturas auxiliares
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class NumericComparison:
    """
    Resultado estruturado de comparação numérica entre expected e observed.
    """
    expected: float | None
    observed: float | None
    difference: float | None
    abs_difference: float | None
    relative_difference: float | None
    passed: bool
    abs_tol: float
    rel_tol: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "expected": self.expected,
            "observed": self.observed,
            "difference": self.difference,
            "abs_difference": self.abs_difference,
            "relative_difference": self.relative_difference,
            "passed": self.passed,
            "abs_tol": self.abs_tol,
            "rel_tol": self.rel_tol,
        }


# ---------------------------------------------------------------------------
# Helpers básicos
# ---------------------------------------------------------------------------

def is_null_like(value: Any) -> bool:
    """
    Identifica valores que devem ser tratados como ausentes.
    """
    if value is None:
        return True

    if isinstance(value, str):
        return value.strip().lower() in NULL_LIKE_STRINGS

    return False


def is_numeric_value(value: Any) -> bool:
    """
    Retorna True se o valor for numericamente interpretável.
    """
    return coerce_float(value) is not None


def coerce_float(value: Any) -> float | None:
    """
    Converte um valor arbitrário em float quando possível.

    Regras:
      - None / strings nulas -> None
      - bool -> None (evita True/False como 1/0)
      - int/float/Decimal -> float
      - strings numéricas com vírgula/ponto -> float
      - strings com moeda, espaço, % -> tenta limpar
    """
    if is_null_like(value):
        return None

    if isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return None
        return float(value)

    if isinstance(value, Decimal):
        return float(value)

    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    # remove símbolos comuns
    text = text.replace("R$", "").replace("%", "").strip()

    # remove espaços internos
    text = re.sub(r"\s+", "", text)

    # caso tenha ponto e vírgula, tenta inferir o separador decimal
    if "," in text and "." in text:
        last_comma = text.rfind(",")
        last_dot = text.rfind(".")
        if last_comma > last_dot:
            # padrão BR: 1.234,56
            text = text.replace(".", "")
            text = text.replace(",", ".")
        else:
            # padrão EN: 1,234.56
            text = text.replace(",", "")
    elif "," in text:
        # assume vírgula decimal
        text = text.replace(".", "")
        text = text.replace(",", ".")
    else:
        # mantém ponto decimal
        pass

    try:
        parsed = Decimal(text)
    except InvalidOperation:
        return None

    if parsed.is_nan():
        return None

    return float(parsed)


def safe_sum(values: Iterable[Any]) -> float:
    """
    Soma valores numericamente coercíveis, ignorando nulos e inválidos.
    """
    total = 0.0
    for value in values:
        coerced = coerce_float(value)
        if coerced is not None:
            total += coerced
    return total


def safe_mean(values: Iterable[Any]) -> float | None:
    """
    Média segura ignorando valores nulos/inválidos.
    """
    coerced_values: list[float] = []
    for value in values:
        coerced = coerce_float(value)
        if coerced is not None:
            coerced_values.append(coerced)

    if not coerced_values:
        return None

    return sum(coerced_values) / len(coerced_values)


# ---------------------------------------------------------------------------
# Tolerância e comparação numérica
# ---------------------------------------------------------------------------

def resolve_tolerance(
    tolerance: NumericTolerance | None = None,
    *,
    abs_tol: float | None = None,
    rel_tol: float | None = None,
) -> NumericTolerance:
    """
    Resolve a tolerância efetiva da comparação.
    """
    if tolerance is not None:
        return NumericTolerance(abs_tol=tolerance.abs_tol, rel_tol=tolerance.rel_tol)

    return NumericTolerance(
        abs_tol=DEFAULT_ABS_TOL if abs_tol is None else abs_tol,
        rel_tol=DEFAULT_REL_TOL if rel_tol is None else rel_tol,
    )


def numeric_difference(expected: Any, observed: Any) -> float | None:
    """
    Retorna observed - expected.
    """
    expected_f = coerce_float(expected)
    observed_f = coerce_float(observed)

    if expected_f is None or observed_f is None:
        return None

    return observed_f - expected_f


def absolute_difference(expected: Any, observed: Any) -> float | None:
    """
    Retorna |observed - expected|.
    """
    diff = numeric_difference(expected, observed)
    if diff is None:
        return None
    return abs(diff)


def relative_difference(expected: Any, observed: Any) -> float | None:
    """
    Retorna a diferença relativa |observed - expected| / |expected|.

    Convenções:
      - se expected é 0 e observed também é 0 -> 0
      - se expected é 0 e observed != 0 -> None
    """
    expected_f = coerce_float(expected)
    observed_f = coerce_float(observed)

    if expected_f is None or observed_f is None:
        return None

    diff = abs(observed_f - expected_f)

    if expected_f == 0:
        return 0.0 if observed_f == 0 else None

    return diff / abs(expected_f)


def approx_equal(
    expected: Any,
    observed: Any,
    tolerance: NumericTolerance | None = None,
    *,
    abs_tol: float | None = None,
    rel_tol: float | None = None,
) -> bool:
    """
    Compara expected e observed com tolerância absoluta e relativa.

    Convenção:
      - ambos nulos -> True
      - um nulo e outro não -> False
    """
    expected_f = coerce_float(expected)
    observed_f = coerce_float(observed)

    if expected_f is None and observed_f is None:
        return True

    if expected_f is None or observed_f is None:
        return False

    tol = resolve_tolerance(tolerance, abs_tol=abs_tol, rel_tol=rel_tol)

    return math.isclose(
        expected_f,
        observed_f,
        rel_tol=tol.rel_tol,
        abs_tol=tol.abs_tol,
    )


def compare_numbers(
    expected: Any,
    observed: Any,
    tolerance: NumericTolerance | None = None,
    *,
    abs_tol: float | None = None,
    rel_tol: float | None = None,
) -> NumericComparison:
    """
    Faz comparação completa entre dois valores e devolve métricas estruturadas.
    """
    tol = resolve_tolerance(tolerance, abs_tol=abs_tol, rel_tol=rel_tol)

    expected_f = coerce_float(expected)
    observed_f = coerce_float(observed)

    diff = numeric_difference(expected_f, observed_f)
    abs_diff = absolute_difference(expected_f, observed_f)
    rel_diff = relative_difference(expected_f, observed_f)

    passed = approx_equal(
        expected_f,
        observed_f,
        tolerance=tol,
    )

    return NumericComparison(
        expected=expected_f,
        observed=observed_f,
        difference=diff,
        abs_difference=abs_diff,
        relative_difference=rel_diff,
        passed=passed,
        abs_tol=tol.abs_tol,
        rel_tol=tol.rel_tol,
    )


# ---------------------------------------------------------------------------
# Helpers voltados a checks
# ---------------------------------------------------------------------------

def build_numeric_metrics(
    expected: Any,
    observed: Any,
    tolerance: NumericTolerance | None = None,
    *,
    abs_tol: float | None = None,
    rel_tol: float | None = None,
) -> dict[str, Any]:
    """
    Constrói um dict pronto para ser usado em CheckResult.metrics.
    """
    return compare_numbers(
        expected=expected,
        observed=observed,
        tolerance=tolerance,
        abs_tol=abs_tol,
        rel_tol=rel_tol,
    ).to_dict()


def within_tolerance(
    expected: Any,
    observed: Any,
    tolerance: NumericTolerance | None = None,
    *,
    abs_tol: float | None = None,
    rel_tol: float | None = None,
) -> tuple[bool, dict[str, Any]]:
    """
    Helper conveniente:
      -> retorna (passed, metrics)
    """
    comparison = compare_numbers(
        expected=expected,
        observed=observed,
        tolerance=tolerance,
        abs_tol=abs_tol,
        rel_tol=rel_tol,
    )
    return comparison.passed, comparison.to_dict()


def all_approx_equal(
    pairs: Iterable[tuple[Any, Any]],
    tolerance: NumericTolerance | None = None,
    *,
    abs_tol: float | None = None,
    rel_tol: float | None = None,
) -> bool:
    """
    Retorna True se todos os pares (expected, observed) estiverem dentro da tolerância.
    """
    tol = resolve_tolerance(tolerance, abs_tol=abs_tol, rel_tol=rel_tol)

    for expected, observed in pairs:
        if not approx_equal(expected, observed, tolerance=tol):
            return False
    return True