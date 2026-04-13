# pipeline/evaluations_opin/process_evaluators/base_validador.py
from __future__ import annotations

from typing import Any, Iterable, Mapping

from pipeline.auditor_opin.self_check_pipeline.evaluation_pipeline.evaluation_contracts import (
    CheckResult,
    SeverityLevel,
)


class BaseValidador:
    """
    Classe base com helpers de construção de CheckResult compartilhados
    entre todos os validadores de processo.
    """

    # ------------------------------------------------------------------
    # Helper: presença de campo
    # ------------------------------------------------------------------

    def _presence_check(
        self,
        *,
        process_key: str,
        check_id: str,
        title: str,
        description_ok: str,
        description_fail: str,
        exists: bool,
        severity_fail: SeverityLevel,
        path: str | None = None,
        evidence: Mapping[str, Any] | None = None,
    ) -> CheckResult:
        return self._build_check(
            process_key=process_key,
            check_id=check_id,
            title=title,
            passed=exists,
            severity_fail=severity_fail,
            description_ok=description_ok,
            description_fail=description_fail,
            path=path,
            evidence=dict(evidence or {}),
        )

    # ------------------------------------------------------------------
    # Helper: check genérico passed/fail
    # ------------------------------------------------------------------

    def _build_check(
        self,
        *,
        process_key: str,
        check_id: str,
        title: str,
        passed: bool,
        severity_fail: SeverityLevel,
        description_ok: str,
        description_fail: str,
        path: str | None = None,
        evidence: Mapping[str, Any] | None = None,
        metrics: Mapping[str, Any] | None = None,
        tags: Iterable[str] | None = None,
        recommendation: str | None = None,
    ) -> CheckResult:
        if passed:
            return CheckResult.ok(
                check_id=check_id,
                process_key=process_key,
                severity=SeverityLevel.BAIXO,
                title=title,
                description=description_ok,
                evidence=dict(evidence or {}),
                metrics=dict(metrics or {}),
                tags=list(tags or []),
                path=path,
                recommendation=recommendation,
            )

        return CheckResult.fail(
            check_id=check_id,
            process_key=process_key,
            severity=severity_fail,
            title=title,
            description=description_fail,
            evidence=dict(evidence or {}),
            metrics=dict(metrics or {}),
            tags=list(tags or []),
            path=path,
            recommendation=recommendation,
        )
