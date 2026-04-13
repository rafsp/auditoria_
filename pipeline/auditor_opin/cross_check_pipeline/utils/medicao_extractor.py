# pipeline/evaluations_opin/utils/medicao_extractors.py
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from pipeline.auditor_opin.self_check_pipeline.evaluation_contracts import ProcessDocument
from pipeline.auditor_opin.self_check_pipeline.utils.math_checks import coerce_float, safe_sum
from pipeline.auditor_opin.self_check_pipeline.utils.selectors import (
    get_dict,
    get_list,
    get_medicao_ciclos,
    get_medicao_itens_orcamentarios,
    get_metadados,
    get_number,
    get_str,
    resolve_payload,
)
from pipeline.auditor_opin.self_check_pipeline.utils.tree_ops import (
    count_tree_nodes,
    get_node_numeric,
    get_node_resumo_periodo_value,
    get_nodes_by_level,
)


# ---------------------------------------------------------------------------
# Estruturas auxiliares
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class MedicaoCycleSnapshot:
    """
    Recorte padronizado de um ciclo de Medição.
    """
    numero_raw: Any
    numero_norm: str | None
    ordinal: int | None
    orcado: float | None
    medicao: float | None
    delta: float | None
    populated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "numero_raw": self.numero_raw,
            "numero_norm": self.numero_norm,
            "ordinal": self.ordinal,
            "orcado": self.orcado,
            "medicao": self.medicao,
            "delta": self.delta,
            "populated": self.populated,
        }


@dataclass(slots=True)
class MedicaoReconciliationBase:
    """
    Base consolidada de Medição para uso em reconciliadores.
    """
    titulo: str | None
    total_geral_orcado: float | None

    resumo_orcado: float | None
    resumo_realizado: float | None
    resumo_delta: float | None
    saldo_ano_seguinte: float | None

    latest_cycle: MedicaoCycleSnapshot | None
    all_populated_cycles: list[MedicaoCycleSnapshot]
    populated_cycle_count: int
    total_cycle_count: int

    root_group_count: int
    root_total_orcado_sum: float
    root_resumo_orcado_sum: float
    root_resumo_realizado_sum: float
    root_resumo_delta_sum: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "titulo": self.titulo,
            "total_geral_orcado": self.total_geral_orcado,
            "resumo_orcado": self.resumo_orcado,
            "resumo_realizado": self.resumo_realizado,
            "resumo_delta": self.resumo_delta,
            "saldo_ano_seguinte": self.saldo_ano_seguinte,
            "latest_cycle": self.latest_cycle.to_dict() if self.latest_cycle else None,
            "all_populated_cycles": [c.to_dict() for c in self.all_populated_cycles],
            "populated_cycle_count": self.populated_cycle_count,
            "total_cycle_count": self.total_cycle_count,
            "root_group_count": self.root_group_count,
            "root_total_orcado_sum": self.root_total_orcado_sum,
            "root_resumo_orcado_sum": self.root_resumo_orcado_sum,
            "root_resumo_realizado_sum": self.root_resumo_realizado_sum,
            "root_resumo_delta_sum": self.root_resumo_delta_sum,
        }


# ---------------------------------------------------------------------------
# Helpers básicos
# ---------------------------------------------------------------------------

def _normalize_cycle_identifier(value: Any) -> str | None:
    """
    Normaliza o identificador de ciclo como string estável.
    Ex.: "CICLO 03 - MAR", "3", 3
    """
    if value is None:
        return None

    text = str(value).strip().upper()
    return text or None


def _extract_cycle_ordinal(value: Any) -> int | None:
    """
    Extrai o ordinal do ciclo a partir do campo 'numero'.

    Exemplos suportados:
      - "CICLO 03 - MAR" -> 3
      - "03" -> 3
      - 3 -> 3
    """
    if value is None:
        return None

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ordinal = int(value)
        return ordinal if ordinal >= 0 else None

    text = str(value).strip().upper()
    if not text:
        return None

    digits = "".join(ch for ch in text if ch.isdigit())
    if not digits:
        return None

    try:
        ordinal = int(digits[:2] if len(digits) >= 2 else digits)
    except ValueError:
        return None

    return ordinal if ordinal >= 0 else None


def _cycle_is_populated(cycle: Mapping[str, Any]) -> bool:
    """
    Considera o ciclo 'preenchido' quando pelo menos um dos campos
    orcado / medicao / delta é numérico.
    """
    return any(
        coerce_float(cycle.get(field_name)) is not None
        for field_name in ("orcado", "medicao", "delta")
    )


def _build_cycle_snapshot(cycle: Mapping[str, Any]) -> MedicaoCycleSnapshot:
    return MedicaoCycleSnapshot(
        numero_raw=cycle.get("numero"),
        numero_norm=_normalize_cycle_identifier(cycle.get("numero")),
        ordinal=_extract_cycle_ordinal(cycle.get("numero")),
        orcado=coerce_float(cycle.get("orcado")),
        medicao=coerce_float(cycle.get("medicao")),
        delta=coerce_float(cycle.get("delta")),
        populated=_cycle_is_populated(cycle),
    )


# ---------------------------------------------------------------------------
# Extratores diretos de metadados
# ---------------------------------------------------------------------------

def get_medicao_titulo(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> str | None:
    return get_str(resolve_payload(doc_or_payload), "metadados.titulo")


def get_medicao_total_geral_orcado(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> float | None:
    return get_number(resolve_payload(doc_or_payload), "metadados.total_geral_orcado")


def get_medicao_resumo_periodo(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> dict[str, Any]:
    return get_dict(resolve_payload(doc_or_payload), "metadados.resumo_periodo")


def get_medicao_resumo_orcado(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> float | None:
    return get_number(resolve_payload(doc_or_payload), "metadados.resumo_periodo.orcado")


def get_medicao_resumo_realizado(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> float | None:
    return get_number(resolve_payload(doc_or_payload), "metadados.resumo_periodo.realizado")


def get_medicao_resumo_delta(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> float | None:
    return get_number(resolve_payload(doc_or_payload), "metadados.resumo_periodo.delta")


def get_medicao_saldo_ano_seguinte(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> float | None:
    return get_number(resolve_payload(doc_or_payload), "metadados.resumo_periodo.saldo_ano_seguinte")


# ---------------------------------------------------------------------------
# Extratores de ciclos
# ---------------------------------------------------------------------------

def get_medicao_top_level_cycles(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> list[dict[str, Any]]:
    return get_medicao_ciclos(doc_or_payload)


def get_medicao_top_level_cycle_snapshots(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> list[MedicaoCycleSnapshot]:
    snapshots: list[MedicaoCycleSnapshot] = []
    for cycle in get_medicao_top_level_cycles(doc_or_payload):
        if isinstance(cycle, Mapping):
            snapshots.append(_build_cycle_snapshot(cycle))
    return snapshots


def get_medicao_populated_cycle_snapshots(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> list[MedicaoCycleSnapshot]:
    return [
        snapshot
        for snapshot in get_medicao_top_level_cycle_snapshots(doc_or_payload)
        if snapshot.populated
    ]


def get_medicao_latest_populated_cycle(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> MedicaoCycleSnapshot | None:
    """
    Retorna o último ciclo preenchido do topo da Medição.

    Regra:
      - usa o maior ordinal de ciclo com ao menos um campo numérico preenchido
      - fallback: último ciclo preenchido na ordem do payload
    """
    populated = get_medicao_populated_cycle_snapshots(doc_or_payload)
    if not populated:
        return None

    with_ordinal = [snapshot for snapshot in populated if snapshot.ordinal is not None]
    if with_ordinal:
        return max(with_ordinal, key=lambda snapshot: snapshot.ordinal or -1)

    return populated[-1]


def get_medicao_latest_populated_cycle_medicao(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> float | None:
    latest = get_medicao_latest_populated_cycle(doc_or_payload)
    return latest.medicao if latest else None


def get_medicao_cycle_by_identifier(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
    cycle_identifier: Any,
) -> MedicaoCycleSnapshot | None:
    """
    Busca um ciclo do topo por identificador textual ou ordinal.
    """
    wanted_norm = _normalize_cycle_identifier(cycle_identifier)
    wanted_ord = _extract_cycle_ordinal(cycle_identifier)

    for snapshot in get_medicao_top_level_cycle_snapshots(doc_or_payload):
        if wanted_norm is not None and snapshot.numero_norm == wanted_norm:
            return snapshot
        if wanted_ord is not None and snapshot.ordinal == wanted_ord:
            return snapshot

    return None


# ---------------------------------------------------------------------------
# Extratores agregados da árvore orçamentária
# ---------------------------------------------------------------------------

def get_medicao_root_groups(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> list[dict[str, Any]]:
    return get_medicao_itens_orcamentarios(doc_or_payload)


def get_medicao_root_group_count(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> int:
    return len(get_nodes_by_level(doc_or_payload, "N1"))


def sum_medicao_root_total_orcado(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> float:
    return safe_sum(
        get_node_numeric(node, "total_orcado")
        for node in get_nodes_by_level(doc_or_payload, "N1")
    )


def sum_medicao_root_resumo_field(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
    field_name: str,
) -> float:
    return safe_sum(
        get_node_resumo_periodo_value(node, field_name)
        for node in get_nodes_by_level(doc_or_payload, "N1")
    )


def sum_medicao_root_resumo_orcado(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> float:
    return sum_medicao_root_resumo_field(doc_or_payload, "orcado")


def sum_medicao_root_resumo_realizado(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> float:
    return sum_medicao_root_resumo_field(doc_or_payload, "realizado")


def sum_medicao_root_resumo_delta(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> float:
    return sum_medicao_root_resumo_field(doc_or_payload, "delta")


# ---------------------------------------------------------------------------
# Extratores reconciliáveis de alto nível
# ---------------------------------------------------------------------------

def extract_medicao_reconciliation_base(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> MedicaoReconciliationBase:
    """
    Extrai a visão principal de Medição para reconciliadores da onda 2.

    Esta função concentra:
      - resumo do período
      - todos os ciclos preenchidos (ordenados por ordinal)
      - último ciclo preenchido
      - agregações dos grupos raiz
    """
    all_populated = get_medicao_populated_cycle_snapshots(doc_or_payload)
    all_populated_sorted = sorted(
        all_populated,
        key=lambda s: (s.ordinal is None, s.ordinal or 0),
    )
    latest_cycle = (
        max(all_populated_sorted, key=lambda s: s.ordinal or -1)
        if all_populated_sorted
        else None
    )

    return MedicaoReconciliationBase(
        titulo=get_medicao_titulo(doc_or_payload),
        total_geral_orcado=get_medicao_total_geral_orcado(doc_or_payload),

        resumo_orcado=get_medicao_resumo_orcado(doc_or_payload),
        resumo_realizado=get_medicao_resumo_realizado(doc_or_payload),
        resumo_delta=get_medicao_resumo_delta(doc_or_payload),
        saldo_ano_seguinte=get_medicao_saldo_ano_seguinte(doc_or_payload),

        latest_cycle=latest_cycle,
        all_populated_cycles=all_populated_sorted,
        populated_cycle_count=len(all_populated_sorted),
        total_cycle_count=len(get_medicao_top_level_cycle_snapshots(doc_or_payload)),

        root_group_count=get_medicao_root_group_count(doc_or_payload),
        root_total_orcado_sum=sum_medicao_root_total_orcado(doc_or_payload),
        root_resumo_orcado_sum=sum_medicao_root_resumo_orcado(doc_or_payload),
        root_resumo_realizado_sum=sum_medicao_root_resumo_realizado(doc_or_payload),
        root_resumo_delta_sum=sum_medicao_root_resumo_delta(doc_or_payload),
    )


# ---------------------------------------------------------------------------
# Helpers de notebook / debug
# ---------------------------------------------------------------------------

def summarize_medicao_for_notebook(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> dict[str, Any]:
    """
    Resumo curto e amigável para inspeção rápida em notebook.
    """
    base = extract_medicao_reconciliation_base(doc_or_payload)

    return {
        "titulo": base.titulo,
        "total_geral_orcado": base.total_geral_orcado,
        "resumo_orcado": base.resumo_orcado,
        "resumo_realizado": base.resumo_realizado,
        "resumo_delta": base.resumo_delta,
        "saldo_ano_seguinte": base.saldo_ano_seguinte,
        "latest_cycle": base.latest_cycle.to_dict() if base.latest_cycle else None,
        "populated_cycle_count": base.populated_cycle_count,
        "total_cycle_count": base.total_cycle_count,
        "root_group_count": base.root_group_count,
        "root_total_orcado_sum": base.root_total_orcado_sum,
        "root_resumo_orcado_sum": base.root_resumo_orcado_sum,
        "root_resumo_realizado_sum": base.root_resumo_realizado_sum,
        "root_resumo_delta_sum": base.root_resumo_delta_sum,
        "tree_node_count": count_tree_nodes(doc_or_payload),
    }