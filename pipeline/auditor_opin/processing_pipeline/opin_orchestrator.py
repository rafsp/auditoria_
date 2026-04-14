"""
Orchestrator — roteia o MD para o transposer correto com base na classificação.

Uso:
    from opin_orchestrator import transpose

    result = transpose(
        markdown=markdown_text,
        classification=classifier_result,   # ClassificationResult ou str
        auth_token=TOKEN,
        base_url=URL,
    )
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .data_transposer_medicao import transpose as _medicao
from .data_transposer_rateio  import transpose as _rateio
from .pipeline_contracts import TransposeResponse

from ._transposer_shared import (
    BASE_URL,
    MAX_RETRIES,
    MODEL,
    SCHEMAS_DIR,
    logger,
)

if TYPE_CHECKING:
    from pipeline.auditor_opin.processing_pipeline.process_classifier import ClassificationResult


TRANSPOSERS: dict[str, Callable] = {
    "medicao": _medicao,
    "rateio":  _rateio,
}


def _resolve_classification(
    classification: "ClassificationResult | str",
) -> tuple[str, str | None]:
    """
    Extrai (process_key, schema_file) de um ClassificationResult ou string.
    """
    if isinstance(classification, str):
        return classification.strip().lower(), None

    process_key = classification.process
    schema_file = None

    # Prioriza o campo explícito, caso já exista no ClassificationResult refatorado
    if hasattr(classification, "selected_schema_file"):
        schema_file = getattr(classification, "selected_schema_file", None)

    # Fallback: recomputa pela melhor variante do processo vencedor
    if not schema_file:
        try:
            variants = [
                r
                for ps in classification.process_scores
                if ps.process_key == process_key
                for r in ps.schema_results
            ]
            if variants:
                schema_file = max(variants, key=lambda r: r.coverage_score).schema_file
        except Exception as exc:
            logger.warning("Não foi possível extrair schema_file: %s", exc)

    return process_key, schema_file


def transpose(
    markdown:       str,
    classification: "ClassificationResult | str",
    auth_token:     str | None = None,
    base_url:       str        = BASE_URL,
    model:          str        = MODEL,
    schemas_dir:    str | Path = SCHEMAS_DIR,
    max_retries:    int        = MAX_RETRIES,
) -> TransposeResponse:
    """
    Roteia o markdown ao transposer especializado pelo process_key e
    propaga o schema_file selecionado na classificação.
    """
    process_key, schema_file = _resolve_classification(classification)

    logger.info("─" * 60)
    logger.info(
        "opin_orchestrator | processo: '%s' | schema: %s",
        process_key,
        schema_file or "—",
    )

    transposer = TRANSPOSERS.get(process_key)
    if transposer is None:
        msg = (
            f"Nenhum transposer registrado para process_key='{process_key}'. "
            f"Processos disponíveis: {list(TRANSPOSERS.keys())}"
        )
        logger.warning(msg)
        return TransposeResponse(
            success=False,
            process_key=process_key if process_key in TRANSPOSERS else "medicao",
            process_label=process_key,
            schema_file=schema_file or "__unknown__",
            data=None,
            warnings=[],
            errors=[msg],
            metadata={
                "requested_process_key": process_key,
                "requested_schema_file": schema_file,
            },
        )

    return transposer(
        markdown=markdown,
        schema_file=schema_file,
        auth_token=auth_token,
        base_url=base_url,
        model=model,
        schemas_dir=schemas_dir,
        max_retries=max_retries,
        allow_schema_fallback=False,
    )