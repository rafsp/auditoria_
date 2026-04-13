# pipeline/evaluations_opin/utils/rateio_extractors.py
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from pipeline.auditor_opin.self_check_pipeline.evaluation_contracts import ProcessDocument
from pipeline.auditor_opin.self_check_pipeline.utils.math_checks import coerce_float, safe_sum
from pipeline.auditor_opin.self_check_pipeline.utils.selectors import (
    get_dict,
    get_list,
    get_metadados,
    get_number,
    get_rateio_meses,
    get_rateio_oidf,
    get_rateio_quantum,
    get_rateio_resumo,
    get_str,
)


# ---------------------------------------------------------------------------
# Constantes / helpers locais
# ---------------------------------------------------------------------------

_MONTH_NUMBER_RE = re.compile(r"(\d{1,2})")

_MONTH_NAME_MAP: dict[str, int] = {
    "JAN": 1, "FEV": 2, "MAR": 3, "ABR": 4,
    "MAI": 5, "JUN": 6, "JUL": 7, "AGO": 8,
    "SET": 9, "OUT": 10, "NOV": 11, "DEZ": 12,
}


def _normalize_month_label(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().upper()
    return text or None


def _normalize_month_number(value: Any) -> int | None:
    if value is None:
        return None

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = int(value)
        return number if 1 <= number <= 12 else None

    text = str(value).strip().upper()
    if not text:
        return None

    # Tenta abreviação de mês antes de regex de dígitos
    for abbr, num in _MONTH_NAME_MAP.items():
        if abbr in text:
            return num

    match = _MONTH_NUMBER_RE.search(text)
    if not match:
        return None

    number = int(match.group(1))
    return number if 1 <= number <= 12 else None


def _participant_name(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ---------------------------------------------------------------------------
# Estruturas auxiliares
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class RateioMonthSnapshot:
    mes_label: str | None
    mes_numero: int | None
    ciclo: float | None

    total_nf: float | None
    total_nd: float | None
    total_rateio: float | None

    valor_nf_base: float | None
    valor_nd_base: float | None
    desconto_valor_caixa: float | None
    multa_juros_header: float | None

    taxa_irrf: float | None
    taxa_pcc: float | None

    participant_count: int
    unique_participant_count: int

    sum_quantum: float
    sum_nf_valor_final: float
    sum_nf_valor_base: float
    sum_nf_ajustes: float
    sum_nf_bruto_nfe: float
    sum_nf_irrf: float
    sum_nf_pcc: float
    sum_nf_liquido: float

    sum_nd_valor_base: float
    sum_nd_ajustes_entrantes: float
    sum_nd_ajustes: float
    sum_nd_valor_final: float
    sum_nd_devido_no_mes: float
    sum_nd_multa_juros_devidos: float
    sum_nd_valor_total: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "mes_label": self.mes_label,
            "mes_numero": self.mes_numero,
            "ciclo": self.ciclo,
            "total_nf": self.total_nf,
            "total_nd": self.total_nd,
            "total_rateio": self.total_rateio,
            "valor_nf_base": self.valor_nf_base,
            "valor_nd_base": self.valor_nd_base,
            "desconto_valor_caixa": self.desconto_valor_caixa,
            "multa_juros_header": self.multa_juros_header,
            "taxa_irrf": self.taxa_irrf,
            "taxa_pcc": self.taxa_pcc,
            "participant_count": self.participant_count,
            "unique_participant_count": self.unique_participant_count,
            "sum_quantum": self.sum_quantum,
            "sum_nf_valor_final": self.sum_nf_valor_final,
            "sum_nf_valor_base": self.sum_nf_valor_base,
            "sum_nf_ajustes": self.sum_nf_ajustes,
            "sum_nf_bruto_nfe": self.sum_nf_bruto_nfe,
            "sum_nf_irrf": self.sum_nf_irrf,
            "sum_nf_pcc": self.sum_nf_pcc,
            "sum_nf_liquido": self.sum_nf_liquido,
            "sum_nd_valor_base": self.sum_nd_valor_base,
            "sum_nd_ajustes_entrantes": self.sum_nd_ajustes_entrantes,
            "sum_nd_ajustes": self.sum_nd_ajustes,
            "sum_nd_valor_final": self.sum_nd_valor_final,
            "sum_nd_devido_no_mes": self.sum_nd_devido_no_mes,
            "sum_nd_multa_juros_devidos": self.sum_nd_multa_juros_devidos,
            "sum_nd_valor_total": self.sum_nd_valor_total,
        }


@dataclass(slots=True)
class QuantumSnapshot:
    scenario_count: int
    participant_count: int
    total_proporcionalidade_values: list[float]
    sum_cenario_1_proporcionalidade: float
    sum_cenario_2_proporcionalidade: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_count": self.scenario_count,
            "participant_count": self.participant_count,
            "total_proporcionalidade_values": list(self.total_proporcionalidade_values),
            "sum_cenario_1_proporcionalidade": self.sum_cenario_1_proporcionalidade,
            "sum_cenario_2_proporcionalidade": self.sum_cenario_2_proporcionalidade,
        }


@dataclass(slots=True)
class OIDFSnapshot:
    valor_estimado: float | None
    total_cotas: float | None
    valor_por_cota: float | None
    valor_final: float | None
    participant_count: int
    sum_cotas: float
    sum_valor_inicial: float
    sum_valor_final: float
    sum_ajuste: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "valor_estimado": self.valor_estimado,
            "total_cotas": self.total_cotas,
            "valor_por_cota": self.valor_por_cota,
            "valor_final": self.valor_final,
            "participant_count": self.participant_count,
            "sum_cotas": self.sum_cotas,
            "sum_valor_inicial": self.sum_valor_inicial,
            "sum_valor_final": self.sum_valor_final,
            "sum_ajuste": self.sum_ajuste,
        }


@dataclass(slots=True)
class RateioReconciliationBase:
    competencia: str | None
    ano: float | None
    mes_vigente: str | None
    total_participantes: float | None

    latest_month: RateioMonthSnapshot | None
    all_months: list[RateioMonthSnapshot]
    quantum: QuantumSnapshot
    oidf: OIDFSnapshot

    resumo_cycle_count: int
    month_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "competencia": self.competencia,
            "ano": self.ano,
            "mes_vigente": self.mes_vigente,
            "total_participantes": self.total_participantes,
            "latest_month": self.latest_month.to_dict() if self.latest_month else None,
            "all_months": [m.to_dict() for m in self.all_months],
            "quantum": self.quantum.to_dict(),
            "oidf": self.oidf.to_dict(),
            "resumo_cycle_count": self.resumo_cycle_count,
            "month_count": self.month_count,
        }


# ---------------------------------------------------------------------------
# Extratores de metadados
# ---------------------------------------------------------------------------

def get_rateio_competencia(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> str | None:
    return get_str(get_metadados(doc_or_payload), "competencia")


def get_rateio_ano(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> float | None:
    return get_number(get_metadados(doc_or_payload), "ano")


def get_rateio_mes_vigente(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> str | None:
    return get_str(get_metadados(doc_or_payload), "mes_vigente")


def get_rateio_total_participantes(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> float | None:
    return get_number(get_metadados(doc_or_payload), "total_participantes")


# ---------------------------------------------------------------------------
# Extratores de QUANTUM
# ---------------------------------------------------------------------------

def get_rateio_quantum_cenarios(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> list[dict[str, Any]]:
    return get_list(get_rateio_quantum(doc_or_payload), "cenarios")


def get_rateio_quantum_participantes(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> list[dict[str, Any]]:
    return get_list(get_rateio_quantum(doc_or_payload), "participantes")


def extract_rateio_quantum_snapshot(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> QuantumSnapshot:
    cenarios = [
        dict(c) for c in get_rateio_quantum_cenarios(doc_or_payload)
        if isinstance(c, Mapping)
    ]
    participantes = [
        dict(p) for p in get_rateio_quantum_participantes(doc_or_payload)
        if isinstance(p, Mapping)
    ]

    total_proporcionalidade_values = [
        value
        for value in (
            coerce_float(cenario.get("total_proporcionalidade"))
            for cenario in cenarios
        )
        if value is not None
    ]

    sum_cenario_1_proporcionalidade = safe_sum(
        get_number(participante, "cenario_1.proporcionalidade")
        for participante in participantes
    )
    sum_cenario_2_proporcionalidade = safe_sum(
        get_number(participante, "cenario_2.proporcionalidade")
        for participante in participantes
    )

    return QuantumSnapshot(
        scenario_count=len(cenarios),
        participant_count=len(participantes),
        total_proporcionalidade_values=total_proporcionalidade_values,
        sum_cenario_1_proporcionalidade=sum_cenario_1_proporcionalidade,
        sum_cenario_2_proporcionalidade=sum_cenario_2_proporcionalidade,
    )


# ---------------------------------------------------------------------------
# Extratores mensais
# ---------------------------------------------------------------------------

def get_rateio_months(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> list[dict[str, Any]]:
    return get_rateio_meses(doc_or_payload)


def get_rateio_month_by_identifier(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
    month_identifier: Any,
) -> dict[str, Any] | None:
    wanted_label = _normalize_month_label(month_identifier)
    wanted_number = _normalize_month_number(month_identifier)

    for month in get_rateio_months(doc_or_payload):
        if not isinstance(month, Mapping):
            continue

        current_label = _normalize_month_label(month.get("mes"))
        current_number = _normalize_month_number(month.get("numero_mes"))
        if current_label is not None and wanted_label is not None and current_label == wanted_label:
            return dict(month)
        if current_number is not None and wanted_number is not None and current_number == wanted_number:
            return dict(month)

    return None


def get_rateio_latest_month(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> dict[str, Any] | None:
    """
    Retorna o último mês do Rateio.

    Regra:
      - usa maior numero_mes quando disponível
      - fallback: última entrada na ordem do payload
    """
    months = [
        dict(month)
        for month in get_rateio_months(doc_or_payload)
        if isinstance(month, Mapping)
    ]
    if not months:
        return None

    months_with_number = [
        month for month in months
        if _normalize_month_number(month.get("numero_mes")) is not None
    ]
    if months_with_number:
        return max(
            months_with_number,
            key=lambda month: _normalize_month_number(month.get("numero_mes")) or -1,
        )

    return months[-1]


def extract_rateio_month_snapshot(month: Mapping[str, Any]) -> RateioMonthSnapshot:
    participantes = [
        dict(p)
        for p in get_list(month, "participantes")
        if isinstance(p, Mapping)
    ]

    participant_names = [
        name
        for name in (_participant_name(participante.get("nome")) for participante in participantes)
        if name
    ]

    total_nf = get_number(month, "totais.total_nf")
    total_nd = get_number(month, "totais.total_nd")

    # total_rateio: lê do schema primeiro (campo canônico = total_rateio = NF + ND).
    # Fallback: soma total_nf + valor_nd_base (campos corretos do schema v2).
    total_rateio = get_number(month, "totais.total_rateio")
    if total_rateio is None:
        valor_nd_base = get_number(month, "totais.valor_nd_base")
        _nf = total_nf if total_nf is not None else 0.0
        _nd = valor_nd_base if valor_nd_base is not None else 0.0
        if total_nf is not None or valor_nd_base is not None:
            total_rateio = _nf + _nd

    return RateioMonthSnapshot(
        mes_label=_normalize_month_label(month.get("mes")),
        mes_numero=_normalize_month_number(month.get("numero_mes")),
        ciclo=get_number(month, "totais.ciclo"),

        total_nf=total_nf,
        total_nd=total_nd,
        total_rateio=total_rateio,

        valor_nf_base=get_number(month, "totais.valor_nf_base"),
        valor_nd_base=get_number(month, "totais.valor_nd_base"),
        desconto_valor_caixa=get_number(month, "totais.desconto_valor_caixa"),
        multa_juros_header=get_number(month, "totais.multa_juros"),

        taxa_irrf=get_number(month, "taxas.irrf"),
        taxa_pcc=get_number(month, "taxas.pcc"),

        participant_count=len(participantes),
        unique_participant_count=len(set(participant_names)),

        sum_quantum=safe_sum(get_number(p, "quantum") for p in participantes),

        sum_nf_valor_final=safe_sum(get_number(p, "nota_fiscal.valor_final") for p in participantes),
        sum_nf_valor_base=safe_sum(get_number(p, "nota_fiscal.valor_base") for p in participantes),
        sum_nf_ajustes=safe_sum(get_number(p, "nota_fiscal.ajustes") for p in participantes),
        sum_nf_bruto_nfe=safe_sum(get_number(p, "nota_fiscal.bruto_nfe") for p in participantes),
        sum_nf_irrf=safe_sum(get_number(p, "nota_fiscal.irrf") for p in participantes),
        sum_nf_pcc=safe_sum(get_number(p, "nota_fiscal.pcc") for p in participantes),
        sum_nf_liquido=safe_sum(get_number(p, "nota_fiscal.liquido") for p in participantes),

        sum_nd_valor_base=safe_sum(get_number(p, "nota_debito.valor_base") for p in participantes),
        sum_nd_ajustes_entrantes=safe_sum(get_number(p, "nota_debito.ajustes_entrantes") for p in participantes),
        sum_nd_ajustes=safe_sum(get_number(p, "nota_debito.ajustes") for p in participantes),
        sum_nd_valor_final=safe_sum(get_number(p, "nota_debito.valor_final") for p in participantes),
        sum_nd_devido_no_mes=safe_sum(get_number(p, "nota_debito.devido_no_mes") for p in participantes),
        sum_nd_multa_juros_devidos=safe_sum(get_number(p, "nota_debito.multa_juros_devidos") for p in participantes),
        sum_nd_valor_total=safe_sum(get_number(p, "nota_debito.valor_total") for p in participantes),
    )


def extract_latest_rateio_month_snapshot(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> RateioMonthSnapshot | None:
    latest = get_rateio_latest_month(doc_or_payload)
    if latest is None:
        return None
    return extract_rateio_month_snapshot(latest)


# ---------------------------------------------------------------------------
# Extratores de OIDF
# ---------------------------------------------------------------------------

def extract_rateio_oidf_snapshot(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> OIDFSnapshot:
    oidf = get_rateio_oidf(doc_or_payload)
    participantes = [
        dict(p)
        for p in get_list(oidf, "participantes")
        if isinstance(p, Mapping)
    ]

    return OIDFSnapshot(
        valor_estimado=get_number(oidf, "valor_estimado"),
        total_cotas=get_number(oidf, "total_cotas"),
        valor_por_cota=get_number(oidf, "valor_por_cota"),
        valor_final=get_number(oidf, "valor_final"),
        participant_count=len(participantes),
        sum_cotas=safe_sum(get_number(p, "cotas") for p in participantes),
        sum_valor_inicial=safe_sum(get_number(p, "valor_inicial") for p in participantes),
        sum_valor_final=safe_sum(get_number(p, "valor_final") for p in participantes),
        sum_ajuste=safe_sum(get_number(p, "ajuste") for p in participantes),
    )


# ---------------------------------------------------------------------------
# Extratores de Resumo
# ---------------------------------------------------------------------------

def get_rateio_resumo_cycles(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> list[dict[str, Any]]:
    return get_list(get_rateio_resumo(doc_or_payload), "ciclos")


def get_rateio_resumo_cycle_count(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> int:
    return len(get_rateio_resumo_cycles(doc_or_payload))


# ---------------------------------------------------------------------------
# Extratores reconciliáveis de alto nível
# ---------------------------------------------------------------------------

def extract_all_rateio_month_snapshots(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> list[RateioMonthSnapshot]:
    """
    Retorna snapshots de todos os meses do Rateio, ordenados por numero_mes crescente.
    Meses sem numero_mes identificável ficam no final.
    """
    snapshots = [
        extract_rateio_month_snapshot(month)
        for month in get_rateio_months(doc_or_payload)
        if isinstance(month, Mapping)
    ]
    return sorted(
        snapshots,
        key=lambda s: (s.mes_numero is None, s.mes_numero or 0),
    )


def extract_rateio_reconciliation_base(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> RateioReconciliationBase:
    latest_month = extract_latest_rateio_month_snapshot(doc_or_payload)
    all_months = extract_all_rateio_month_snapshots(doc_or_payload)

    return RateioReconciliationBase(
        competencia=get_rateio_competencia(doc_or_payload),
        ano=get_rateio_ano(doc_or_payload),
        mes_vigente=get_rateio_mes_vigente(doc_or_payload),
        total_participantes=get_rateio_total_participantes(doc_or_payload),

        latest_month=latest_month,
        all_months=all_months,
        quantum=extract_rateio_quantum_snapshot(doc_or_payload),
        oidf=extract_rateio_oidf_snapshot(doc_or_payload),

        resumo_cycle_count=get_rateio_resumo_cycle_count(doc_or_payload),
        month_count=len(all_months),
    )


# ---------------------------------------------------------------------------
# Helpers de notebook / debug
# ---------------------------------------------------------------------------

def summarize_rateio_for_notebook(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> dict[str, Any]:
    base = extract_rateio_reconciliation_base(doc_or_payload)

    return {
        "competencia": base.competencia,
        "ano": base.ano,
        "mes_vigente": base.mes_vigente,
        "total_participantes": base.total_participantes,
        "month_count": base.month_count,
        "resumo_cycle_count": base.resumo_cycle_count,
        "quantum": base.quantum.to_dict(),
        "oidf": base.oidf.to_dict(),
        "latest_month": base.latest_month.to_dict() if base.latest_month else None,
    }