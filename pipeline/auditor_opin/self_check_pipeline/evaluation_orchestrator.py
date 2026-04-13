# pipeline/evaluations_opin/orquestrador_eval.py
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from pipeline.auditor_opin.self_check_pipeline.evaluation_contracts import (
    CheckResult,
    NumericTolerance,
    ProcessDocument,
    ProcessEvaluationResult,
    SeverityLevel,
    build_process_document,
    build_process_evaluation_result,
)
from pipeline.auditor_opin.self_check_pipeline.process_evaluators.validator_medicao import ValidadorMedicao
from pipeline.auditor_opin.self_check_pipeline.process_evaluators.validator_rateio import ValidadorRateio


# ---------------------------------------------------------------------------
# Orquestrador
# ---------------------------------------------------------------------------

class OrquestradorEval:
    """
    Orquestrador da camada de avaliação (onda 1).

    Responsabilidades:
      - receber ProcessDocument ou payload bruto
      - resolver o processo
      - delegar ao validador apropriado
      - devolver ProcessEvaluationResult consolidado

    Modos de uso:
      1) evaluate_document(doc)
      2) evaluate_payload(process_key=..., payload_or_output=...)
      3) evaluate_json_file(path=..., process_key=...)
    """

    def __init__(
        self,
        *,
        tolerance: NumericTolerance | None = None,
        validador_medicao: ValidadorMedicao | None = None,
        validador_rateio: ValidadorRateio | None = None,
        reject_unsuccessful_transposer_output: bool = True,
    ) -> None:
        self.tolerance = tolerance or NumericTolerance()
        self.reject_unsuccessful_transposer_output = reject_unsuccessful_transposer_output

        self.validador_medicao = validador_medicao or ValidadorMedicao(
            tolerance=self.tolerance
        )
        self.validador_rateio = validador_rateio or ValidadorRateio(
            tolerance=self.tolerance
        )

        self._registry = {
            "medicao": self.validador_medicao,
            "rateio": self.validador_rateio,
        }

    # ---------------------------------------------------------------------
    # API principal
    # ---------------------------------------------------------------------

    def evaluate_document(self, doc: ProcessDocument) -> ProcessEvaluationResult:
        """
        Avalia um ProcessDocument já resolvido.
        """
        self._validate_document(doc)

        evaluator = self._get_evaluator(doc.process_key)
        return evaluator.evaluate(doc)

    def evaluate_payload(
        self,
        *,
        process_key: str,
        payload_or_output: Mapping[str, Any],
        schema_file: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        assume_transposer_wrapper: bool = True,
    ) -> ProcessEvaluationResult:
        """
        Avalia um payload puro ou uma saída encapsulada do transposer.

        Uso típico em notebook:
            orch.evaluate_payload(
                process_key="medicao",
                payload_or_output=payload_json,
                assume_transposer_wrapper=False,
            )
        """
        doc = build_process_document(
            process_key=process_key,
            payload_or_output=payload_or_output,
            schema_file=schema_file,
            metadata=metadata,
            assume_transposer_wrapper=assume_transposer_wrapper,
        )
        return self.evaluate_document(doc)

    def evaluate_json_file(
        self,
        *,
        path: str | Path,
        process_key: str,
        schema_file: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        assume_transposer_wrapper: bool = True,
        encoding: str = "utf-8",
    ) -> ProcessEvaluationResult:
        """
        Lê um arquivo JSON e avalia seu conteúdo.

        Ideal para testes em notebook e scripts separados.
        """
        file_path = Path(path)
        if not file_path.exists():
            raise FileNotFoundError(f"Arquivo não encontrado: {file_path}")

        with file_path.open("r", encoding=encoding) as f:
            content = json.load(f)

        merged_metadata = dict(metadata or {})
        merged_metadata.setdefault("source_file", str(file_path))

        return self.evaluate_payload(
            process_key=process_key,
            payload_or_output=content,
            schema_file=schema_file,
            metadata=merged_metadata,
            assume_transposer_wrapper=assume_transposer_wrapper,
        )

    def evaluate_many(
        self,
        docs: list[ProcessDocument],
    ) -> list[ProcessEvaluationResult]:
        """
        Avalia vários documentos em sequência.
        """
        return [self.evaluate_document(doc) for doc in docs]

    # ---------------------------------------------------------------------
    # Helpers de notebook / integração
    # ---------------------------------------------------------------------

    def available_processes(self) -> list[str]:
        """
        Retorna a lista de processos suportados pelo orquestrador.
        """
        return sorted(self._registry.keys())

    def supports_process(self, process_key: str) -> bool:
        """
        Indica se o processo possui validador registrado.
        """
        return str(process_key).strip().lower() in self._registry

    def evaluate_and_serialize(
        self,
        *,
        process_key: str,
        payload_or_output: Mapping[str, Any],
        schema_file: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        assume_transposer_wrapper: bool = True,
    ) -> dict[str, Any]:
        """
        Atalho para notebook/API: devolve o resultado já serializado em dict.
        """
        result = self.evaluate_payload(
            process_key=process_key,
            payload_or_output=payload_or_output,
            schema_file=schema_file,
            metadata=metadata,
            assume_transposer_wrapper=assume_transposer_wrapper,
        )
        return result.to_dict()

    def evaluate_json_file_and_serialize(
        self,
        *,
        path: str | Path,
        process_key: str,
        schema_file: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        assume_transposer_wrapper: bool = True,
        encoding: str = "utf-8",
    ) -> dict[str, Any]:
        """
        Atalho para notebook/API: lê JSON de arquivo e devolve resultado serializado.
        """
        result = self.evaluate_json_file(
            path=path,
            process_key=process_key,
            schema_file=schema_file,
            metadata=metadata,
            assume_transposer_wrapper=assume_transposer_wrapper,
            encoding=encoding,
        )
        return result.to_dict()

    # ---------------------------------------------------------------------
    # Internals
    # ---------------------------------------------------------------------

    def _get_evaluator(self, process_key: str):
        normalized = str(process_key).strip().lower()
        if normalized not in self._registry:
            raise ValueError(
                f"Processo não suportado para avaliação: {process_key!r}. "
                f"Processos disponíveis: {self.available_processes()}"
            )
        return self._registry[normalized]

    def _validate_document(self, doc: ProcessDocument) -> None:
        """
        Valida pré-condições mínimas antes de chamar o validador.
        """
        # Duck-type check: robusto a reloads de módulo no notebook
        if not (hasattr(doc, "payload") and hasattr(doc, "process_key")):
            raise TypeError("doc deve ser uma instância de ProcessDocument.")

        if not self.supports_process(doc.process_key):
            raise ValueError(
                f"Processo não suportado: {doc.process_key!r}. "
                f"Disponíveis: {self.available_processes()}"
            )

        if self.reject_unsuccessful_transposer_output:
            success = doc.source_metadata.get("success")
            if success is False:
                raise ValueError(
                    "O documento veio de uma saída do transposer marcada com success=False. "
                    "A avaliação foi bloqueada porque o payload upstream indica falha."
                )


# ---------------------------------------------------------------------------
# Helpers de alto nível para uso rápido
# ---------------------------------------------------------------------------

def create_default_orchestrator(
    *,
    abs_tol: float | None = None,
    rel_tol: float | None = None,
    reject_unsuccessful_transposer_output: bool = True,
) -> OrquestradorEval:
    """
    Factory simples para notebook/script.
    """
    tolerance = NumericTolerance(
        abs_tol=NumericTolerance().abs_tol if abs_tol is None else abs_tol,
        rel_tol=NumericTolerance().rel_tol if rel_tol is None else rel_tol,
    )
    return OrquestradorEval(
        tolerance=tolerance,
        reject_unsuccessful_transposer_output=reject_unsuccessful_transposer_output,
    )


def evaluate_payload(
    *,
    process_key: str,
    payload_or_output: Mapping[str, Any],
    schema_file: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    assume_transposer_wrapper: bool = True,
    abs_tol: float | None = None,
    rel_tol: float | None = None,
) -> ProcessEvaluationResult:
    """
    Helper funcional para uso direto em notebook.
    """
    orch = create_default_orchestrator(
        abs_tol=abs_tol,
        rel_tol=rel_tol,
    )
    return orch.evaluate_payload(
        process_key=process_key,
        payload_or_output=payload_or_output,
        schema_file=schema_file,
        metadata=metadata,
        assume_transposer_wrapper=assume_transposer_wrapper,
    )


def evaluate_json_file(
    *,
    path: str | Path,
    process_key: str,
    schema_file: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    assume_transposer_wrapper: bool = True,
    abs_tol: float | None = None,
    rel_tol: float | None = None,
    encoding: str = "utf-8",
) -> ProcessEvaluationResult:
    """
    Helper funcional para avaliação a partir de arquivo JSON.
    """
    orch = create_default_orchestrator(
        abs_tol=abs_tol,
        rel_tol=rel_tol,
    )
    return orch.evaluate_json_file(
        path=path,
        process_key=process_key,
        schema_file=schema_file,
        metadata=metadata,
        assume_transposer_wrapper=assume_transposer_wrapper,
        encoding=encoding,
    )


# ---------------------------------------------------------------------------
# Preview opcional para notebook
# ---------------------------------------------------------------------------

def summarize_result(result: ProcessEvaluationResult) -> dict[str, Any]:
    """
    Gera um resumo curto e amigável para inspeção rápida em notebook.
    """
    payload = result.to_dict()
    summary = payload.get("summary", {})

    return {
        "process_key": payload.get("process_key"),
        "schema_file": payload.get("schema_file"),
        "passed": payload.get("passed"),
        "total_checks": summary.get("total_checks"),
        "passed_checks": summary.get("passed_checks"),
        "failed_checks": summary.get("failed_checks"),
        "success_rate": summary.get("success_rate"),
        "max_severity": summary.get("max_severity"),
    }