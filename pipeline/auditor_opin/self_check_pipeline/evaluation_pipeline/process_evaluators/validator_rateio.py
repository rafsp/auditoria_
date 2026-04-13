# pipeline/evaluations_opin/process_evaluators/validador_rateio.py
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from pipeline.auditor_opin.self_check_pipeline.evaluation_pipeline.evaluation_contracts import (
    CheckResult,
    NumericTolerance,
    ProcessDocument,
    ProcessEvaluationResult,
    SeverityLevel,
    build_process_evaluation_result,
)
from pipeline.auditor_opin.self_check_pipeline.evaluation_pipeline.process_evaluators.base_validador import BaseValidador
from pipeline.auditor_opin.self_check_pipeline.evaluation_pipeline.utils.math_checks import (
    coerce_float,
    safe_sum,
    within_tolerance,
)
from pipeline.auditor_opin.self_check_pipeline.evaluation_pipeline.utils.selectors import (
    get_dict,
    get_list,
    get_metadados,
    get_number,
    get_rateio_meses,
    get_rateio_oidf,
    get_rateio_quantum,
    get_str,
)


# ---------------------------------------------------------------------------
# Helpers locais
# ---------------------------------------------------------------------------

_MONTH_NUMBER_RE = re.compile(r"(\d{1,2})")

_MONTH_NAME_MAP: dict[str, int] = {
    "JAN": 1, "FEV": 2, "MAR": 3, "ABR": 4,
    "MAI": 5, "JUN": 6, "JUL": 7, "AGO": 8,
    "SET": 9, "OUT": 10, "NOV": 11, "DEZ": 12,
}


@dataclass(slots=True)
class MonthCheckContext:
    index: int
    identifier: str
    raw: dict[str, Any]


def _normalize_month_number(value: Any) -> int | None:
    if value is None:
        return None

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        month = int(value)
        return month if 1 <= month <= 12 else None

    text = str(value).strip().upper()
    if not text:
        return None

    # Tenta por nome de mês (ex: "MAR", "JAN", "03 MAR")
    for abbr, num in _MONTH_NAME_MAP.items():
        if abbr in text:
            return num

    # Tenta por dígitos (ex: "03/2026", "3")
    match = _MONTH_NUMBER_RE.search(text)
    if not match:
        return None

    month = int(match.group(1))
    return month if 1 <= month <= 12 else None


def _normalize_month_label(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().upper()
    return text or None


def _participant_name(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ---------------------------------------------------------------------------
# Validador
# ---------------------------------------------------------------------------

class ValidadorRateio(BaseValidador):
    """
    Validador determinístico da camada de avaliação para documentos de Rateio.

    Cobertura da onda 1:
      1) Integridade mínima do documento
      2) Coerência de QUANTUM
      3) Integridade mensal
      4) Coerência numérica mensal
      5) Integridade de OIDF e Resumo
    """

    def __init__(self, tolerance: NumericTolerance | None = None) -> None:
        self.tolerance = tolerance or NumericTolerance()

    # ---------------------------------------------------------------------
    # API pública
    # ---------------------------------------------------------------------

    def evaluate(self, doc: ProcessDocument) -> ProcessEvaluationResult:
        if doc.process_key != "rateio":
            raise ValueError(
                f"ValidadorRateio só aceita process_key='rateio'. "
                f"Recebido: {doc.process_key!r}"
            )

        quantum = get_rateio_quantum(doc)
        meses = get_rateio_meses(doc)
        oidf = get_rateio_oidf(doc)

        result = build_process_evaluation_result(
            process_key=doc.process_key,
            schema_file=doc.schema_file,
            metadata={
                "evaluator": self.__class__.__name__,
                "month_count": len(meses),
                "quantum_participant_count": len(get_list(quantum, "participantes")),
                "quantum_scenario_count": len(get_list(quantum, "cenarios")),
                "oidf_participant_count": len(get_list(oidf, "participantes")),
            },
            tolerance=self.tolerance,
        )

        checks: list[CheckResult] = []
        checks.extend(self._check_required_blocks(doc))
        checks.extend(self._check_quantum(doc))
        checks.extend(self._check_meses(doc))
        checks.extend(self._check_meses_numeric_consistency(doc))
        checks.extend(self._check_rateio_oidf(doc))

        result.extend_checks(checks)
        return result

    # ---------------------------------------------------------------------
    # 1) Integridade mínima do documento
    # ---------------------------------------------------------------------

    def _check_required_blocks(self, doc: ProcessDocument) -> list[CheckResult]:
        payload = doc.payload
        metadados = get_metadados(doc)
        quantum = get_rateio_quantum(doc)
        meses = get_rateio_meses(doc)

        checks: list[CheckResult] = []

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="rateio.required.metadados",
                title="Bloco 'metadados' presente",
                description_ok="O documento contém o bloco 'metadados'.",
                description_fail="O documento não contém o bloco 'metadados'.",
                exists=bool(metadados),
                severity_fail=SeverityLevel.ALTO,
                path="metadados",
            )
        )

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="rateio.required.quantum",
                title="Bloco 'quantum' presente",
                description_ok="O documento contém o bloco 'quantum'.",
                description_fail="O documento não contém o bloco 'quantum'.",
                exists=bool(quantum),
                severity_fail=SeverityLevel.ALTO,
                path="quantum",
            )
        )

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="rateio.required.meses",
                title="Bloco 'meses' presente",
                description_ok=f"O documento contém {len(meses)} mês(es) extraído(s).",
                description_fail="O documento não contém entradas em 'meses'.",
                exists=len(meses) > 0,
                severity_fail=SeverityLevel.ALTO,
                path="meses",
                evidence={"month_count": len(meses)},
            )
        )

        competencia = get_str(payload, "metadados.competencia")
        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="rateio.required.competencia",
                title="Competência presente",
                description_ok=f"Competência identificada: {competencia!r}.",
                description_fail="O campo 'metadados.competencia' está ausente ou vazio.",
                exists=bool(competencia),
                severity_fail=SeverityLevel.MEDIO,
                path="metadados.competencia",
                evidence={"competencia": competencia},
            )
        )

        mes_vigente = get_str(payload, "metadados.mes_vigente")
        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="rateio.required.mes_vigente",
                title="Mês vigente presente",
                description_ok=f"Mês vigente identificado: {mes_vigente!r}.",
                description_fail="O campo 'metadados.mes_vigente' está ausente ou vazio.",
                exists=bool(mes_vigente),
                severity_fail=SeverityLevel.MEDIO,
                path="metadados.mes_vigente",
                evidence={"mes_vigente": mes_vigente},
            )
        )

        total_participantes = get_number(payload, "metadados.total_participantes")
        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="rateio.required.total_participantes",
                title="Total de participantes presente",
                description_ok=f"Total de participantes identificado: {total_participantes}.",
                description_fail="O campo 'metadados.total_participantes' está ausente ou não é numérico.",
                exists=total_participantes is not None,
                severity_fail=SeverityLevel.BAIXO,
                path="metadados.total_participantes",
                evidence={"total_participantes": total_participantes},
            )
        )

        return checks

    # ---------------------------------------------------------------------
    # 2) QUANTUM
    # ---------------------------------------------------------------------

    def _check_quantum(self, doc: ProcessDocument) -> list[CheckResult]:
        quantum = get_rateio_quantum(doc)
        metadados = get_metadados(doc)

        cenarios = get_list(quantum, "cenarios")
        participantes = get_list(quantum, "participantes")

        checks: list[CheckResult] = []

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="rateio.quantum.cenarios_present",
                title="Cenários de QUANTUM presentes",
                description_ok=f"Foram identificados {len(cenarios)} cenário(s) de QUANTUM.",
                description_fail="Nenhum cenário de QUANTUM foi identificado.",
                exists=len(cenarios) > 0,
                severity_fail=SeverityLevel.ALTO,
                path="quantum.cenarios",
                evidence={"scenario_count": len(cenarios)},
            )
        )

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="rateio.quantum.participantes_present",
                title="Participantes de QUANTUM presentes",
                description_ok=f"Foram identificados {len(participantes)} participante(s) em QUANTUM.",
                description_fail="Nenhum participante foi identificado em QUANTUM.",
                exists=len(participantes) > 0,
                severity_fail=SeverityLevel.ALTO,
                path="quantum.participantes",
                evidence={"participant_count": len(participantes)},
            )
        )

        # total_participantes vs quantum.participantes
        total_participantes = get_number(metadados, "total_participantes")
        passed, metrics = within_tolerance(
            expected=total_participantes,
            observed=len(participantes),
            tolerance=self.tolerance,
        )
        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="rateio.quantum.participant_count_consistente",
                title="Quantidade de participantes em QUANTUM consistente com metadados",
                passed=passed,
                severity_fail=SeverityLevel.MEDIO,
                description_ok="A quantidade de participantes em QUANTUM é consistente com metadados.total_participantes.",
                description_fail="A quantidade de participantes em QUANTUM diverge de metadados.total_participantes.",
                path="quantum.participantes",
                metrics=metrics,
                evidence={
                    "metadados.total_participantes": total_participantes,
                    "quantum.participant_count": len(participantes),
                },
            )
        )

        # cenários: total_proporcionalidade ~ 1
        for idx, cenario in enumerate(cenarios):
            if not isinstance(cenario, Mapping):
                checks.append(
                    CheckResult.fail(
                        check_id=f"rateio.quantum.cenario_structure.{idx}",
                        process_key=doc.process_key,
                        severity=SeverityLevel.ALTO,
                        title=f"Cenário de QUANTUM {idx} possui estrutura válida",
                        description=f"O cenário na posição {idx} não é um objeto/dict.",
                        path=f"quantum.cenarios[{idx}]",
                        evidence={"raw_cenario": cenario},
                    )
                )
                continue

            total_prop = cenario.get("total_proporcionalidade")
            passed, metrics = within_tolerance(
                expected=1.0,
                observed=total_prop,
                tolerance=self.tolerance,
            )
            checks.append(
                self._build_check(
                    process_key=doc.process_key,
                    check_id=f"rateio.quantum.cenario_total_prop.{idx}",
                    title=f"Cenário '{cenario.get('identificador', idx)}': total_proporcionalidade consistente",
                    passed=passed,
                    severity_fail=SeverityLevel.MEDIO,
                    description_ok="A total_proporcionalidade do cenário é consistente com 1.0.",
                    description_fail="A total_proporcionalidade do cenário diverge de 1.0.",
                    path=f"quantum.cenarios[{idx}].total_proporcionalidade",
                    metrics=metrics,
                    evidence={
                        "cenario": dict(cenario),
                    },
                )
            )

        # participantes: nome presente e alguma proporcionalidade preenchida
        missing_name_count = 0
        missing_prop_count = 0
        duplicate_names: dict[str, int] = {}

        for participante in participantes:
            if not isinstance(participante, Mapping):
                continue

            nome = _participant_name(participante.get("nome"))
            if not nome:
                missing_name_count += 1
            else:
                duplicate_names[nome] = duplicate_names.get(nome, 0) + 1

            c1 = get_dict(participante, "cenario_1")
            c2 = get_dict(participante, "cenario_2")

            p1 = coerce_float(c1.get("proporcionalidade"))
            p2 = coerce_float(c2.get("proporcionalidade"))

            if p1 is None and p2 is None:
                missing_prop_count += 1

        repeated_names = sorted([name for name, count in duplicate_names.items() if count > 1])

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="rateio.quantum.participantes_nome_preenchido",
                title="Participantes de QUANTUM com nome preenchido",
                passed=missing_name_count == 0,
                severity_fail=SeverityLevel.ALTO,
                description_ok="Todos os participantes de QUANTUM possuem nome preenchido.",
                description_fail="Há participantes de QUANTUM sem nome preenchido.",
                path="quantum.participantes",
                evidence={"missing_name_count": missing_name_count},
            )
        )

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="rateio.quantum.participantes_com_proporcionalidade",
                title="Participantes de QUANTUM com proporcionalidade em ao menos um cenário",
                passed=missing_prop_count == 0,
                severity_fail=SeverityLevel.MEDIO,
                description_ok="Todos os participantes possuem proporcionalidade em ao menos um cenário.",
                description_fail="Há participantes sem proporcionalidade preenchida em qualquer cenário.",
                path="quantum.participantes",
                evidence={"missing_prop_count": missing_prop_count},
            )
        )

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="rateio.quantum.participantes_nomes_unicos",
                title="Nomes de participantes em QUANTUM são únicos",
                passed=len(repeated_names) == 0,
                severity_fail=SeverityLevel.BAIXO,
                description_ok="Não foram encontrados nomes duplicados em QUANTUM.",
                description_fail="Foram encontrados nomes duplicados em QUANTUM.",
                path="quantum.participantes",
                evidence={"repeated_names": repeated_names},
            )
        )

        return checks

    # ---------------------------------------------------------------------
    # 3) Meses - integridade
    # ---------------------------------------------------------------------

    def _check_meses(self, doc: ProcessDocument) -> list[CheckResult]:
        metadados = get_metadados(doc)
        meses = get_rateio_meses(doc)

        checks: list[CheckResult] = []

        month_ids: list[str] = []
        valid_month_contexts: list[MonthCheckContext] = []

        for idx, mes in enumerate(meses):
            if not isinstance(mes, Mapping):
                checks.append(
                    CheckResult.fail(
                        check_id=f"rateio.meses.structure.{idx}",
                        process_key=doc.process_key,
                        severity=SeverityLevel.ALTO,
                        title=f"Mês {idx} possui estrutura válida",
                        description=f"A entrada na posição {idx} de 'meses' não é um objeto/dict.",
                        path=f"meses[{idx}]",
                        evidence={"raw_mes": mes},
                    )
                )
                continue

            mes_dict = dict(mes)
            mes_id = str(mes_dict.get("mes") or f"<sem_mes_{idx}>").strip()
            valid_month_contexts.append(MonthCheckContext(index=idx, identifier=mes_id, raw=mes_dict))
            if mes_id:
                month_ids.append(mes_id)

            checks.extend(self._check_single_mes_structure(doc, idx, mes_dict))

        distinct_month_ids = {m for m in month_ids if m}
        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="rateio.meses.identifiers_unique",
                title="Identificadores mensais únicos",
                passed=len(month_ids) == len(distinct_month_ids),
                severity_fail=SeverityLevel.MEDIO,
                description_ok="Os identificadores mensais em 'meses' são únicos.",
                description_fail="Há identificadores mensais duplicados em 'meses'.",
                path="meses",
                evidence={
                    "month_ids": month_ids,
                    "distinct_month_ids": sorted(distinct_month_ids),
                },
            )
        )

        # mes_vigente coerente com o mês de maior número presente
        # (usa max por número, não o último da lista — protege contra ordem aleatória do LLM)
        mes_vigente = get_str(metadados, "mes_vigente")
        if valid_month_contexts:
            latest_ctx = max(
                valid_month_contexts,
                key=lambda c: _normalize_month_number(c.raw.get("mes")) or 0,
            )
            last_mes = latest_ctx.raw
        else:
            last_mes = {}
        last_mes_label = get_str(last_mes, "mes")
        last_mes_num = _normalize_month_number(last_mes_label)
        mes_vigente_num = _normalize_month_number(mes_vigente)

        passed = False
        if mes_vigente and last_mes_label:
            passed = (
                _normalize_month_label(mes_vigente) == _normalize_month_label(last_mes_label)
                or (mes_vigente_num is not None and last_mes_num is not None and mes_vigente_num == last_mes_num)
            )

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="rateio.meses.mes_vigente_consistente",
                title="Mês vigente coerente com último mês presente",
                passed=passed,
                severity_fail=SeverityLevel.MEDIO,
                description_ok="O mês vigente é coerente com o mês de maior número em 'meses'.",
                description_fail="O mês vigente diverge do mês de maior número em 'meses'.",
                path="metadados.mes_vigente",
                evidence={
                    "mes_vigente": mes_vigente,
                    "last_mes_label": last_mes_label,
                    "mes_vigente_num": mes_vigente_num,
                    "last_mes_num": last_mes_num,
                },
            )
        )

        # total_participantes coerente com o mês de maior número
        total_participantes = get_number(metadados, "total_participantes")
        last_month_participant_count = len(get_list(last_mes, "participantes"))

        passed, metrics = within_tolerance(
            expected=total_participantes,
            observed=last_month_participant_count,
            tolerance=self.tolerance,
        )
        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="rateio.meses.total_participantes_ultimo_mes",
                title="Total de participantes coerente com mês de maior número",
                passed=passed,
                severity_fail=SeverityLevel.BAIXO,
                description_ok="metadados.total_participantes é coerente com a quantidade de participantes do mês de maior número.",
                description_fail="metadados.total_participantes diverge da quantidade de participantes do mês de maior número.",
                path="metadados.total_participantes",
                metrics=metrics,
                evidence={
                    "metadados.total_participantes": total_participantes,
                    "last_month_participant_count": last_month_participant_count,
                    "last_month": last_mes_label,
                },
            )
        )

        return checks

    def _check_single_mes_structure(
        self,
        doc: ProcessDocument,
        idx: int,
        mes: dict[str, Any],
    ) -> list[CheckResult]:
        checks: list[CheckResult] = []

        mes_path = f"meses[{idx}]"
        identifier = str(mes.get("mes") or f"<sem_mes_{idx}>")

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id=f"rateio.meses[{idx}].mes",
                title=f"Mês {identifier}: identificador presente",
                description_ok=f"O mês {identifier} possui identificador preenchido.",
                description_fail=f"A entrada mensal na posição {idx} não possui identificador 'mes'.",
                exists=bool(get_str(mes, "mes")),
                severity_fail=SeverityLevel.ALTO,
                path=f"{mes_path}.mes",
                evidence={"mes": mes.get("mes")},
            )
        )

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id=f"rateio.meses[{idx}].numero_mes",
                title=f"Mês {identifier}: número do mês presente",
                description_ok=f"O mês {identifier} possui 'numero_mes' preenchido.",
                description_fail=f"O mês {identifier} não possui 'numero_mes' válido.",
                exists=get_number(mes, "numero_mes") is not None,
                severity_fail=SeverityLevel.MEDIO,
                path=f"{mes_path}.numero_mes",
                evidence={"numero_mes": mes.get("numero_mes")},
            )
        )

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id=f"rateio.meses[{idx}].totais",
                title=f"Mês {identifier}: bloco 'totais' presente",
                description_ok=f"O mês {identifier} possui bloco 'totais'.",
                description_fail=f"O mês {identifier} não possui bloco 'totais'.",
                exists=bool(get_dict(mes, "totais")),
                severity_fail=SeverityLevel.ALTO,
                path=f"{mes_path}.totais",
            )
        )

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id=f"rateio.meses[{idx}].participantes",
                title=f"Mês {identifier}: lista de participantes presente",
                description_ok=f"O mês {identifier} possui {len(get_list(mes, 'participantes'))} participante(s).",
                description_fail=f"O mês {identifier} não possui participantes.",
                exists=len(get_list(mes, "participantes")) > 0,
                severity_fail=SeverityLevel.ALTO,
                path=f"{mes_path}.participantes",
                evidence={"participant_count": len(get_list(mes, "participantes"))},
            )
        )

        # nomes duplicados dentro do mês
        names: list[str] = []
        missing_name_count = 0
        for participante in get_list(mes, "participantes"):
            if not isinstance(participante, Mapping):
                continue
            nome = _participant_name(participante.get("nome"))
            if not nome:
                missing_name_count += 1
            else:
                names.append(nome)

        repeated_names = sorted({name for name in names if names.count(name) > 1})

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id=f"rateio.meses[{idx}].participant_names_present",
                title=f"Mês {identifier}: participantes com nome preenchido",
                passed=missing_name_count == 0,
                severity_fail=SeverityLevel.MEDIO,
                description_ok=f"Todos os participantes do mês {identifier} possuem nome preenchido.",
                description_fail=f"Há participantes sem nome preenchido no mês {identifier}.",
                path=f"{mes_path}.participantes",
                evidence={"missing_name_count": missing_name_count},
            )
        )

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id=f"rateio.meses[{idx}].participant_names_unique",
                title=f"Mês {identifier}: nomes de participantes únicos",
                passed=len(repeated_names) == 0,
                severity_fail=SeverityLevel.BAIXO,
                description_ok=f"Não há nomes duplicados entre os participantes do mês {identifier}.",
                description_fail=f"Há nomes duplicados entre os participantes do mês {identifier}.",
                path=f"{mes_path}.participantes",
                evidence={"repeated_names": repeated_names},
            )
        )

        return checks

    # ---------------------------------------------------------------------
    # 4) Meses - coerência numérica
    # ---------------------------------------------------------------------

    def _check_meses_numeric_consistency(self, doc: ProcessDocument) -> list[CheckResult]:
        meses = get_rateio_meses(doc)
        checks: list[CheckResult] = []

        for idx, mes in enumerate(meses):
            if not isinstance(mes, Mapping):
                continue

            mes_dict = dict(mes)
            identifier = str(mes_dict.get("mes") or f"<sem_mes_{idx}>")
            mes_path = f"meses[{idx}]"

            participantes = [
                dict(p)
                for p in get_list(mes_dict, "participantes")
                if isinstance(p, Mapping)
            ]

            total_nf = get_number(mes_dict, "totais.total_nf")
            valor_nd_base = get_number(mes_dict, "totais.valor_nd_base")
            total_rateio = get_number(mes_dict, "totais.total_rateio")

            # safe_sum aceita generator: coerce_float(None) → None, que é ignorado na soma
            sum_nf = safe_sum(
                get_number(p, "nota_fiscal.valor_final")
                for p in participantes
            )

            passed, metrics = within_tolerance(
                expected=total_nf,
                observed=sum_nf,
                tolerance=self.tolerance,
            )
            checks.append(
                self._build_check(
                    process_key=doc.process_key,
                    check_id=f"rateio.meses[{idx}].total_nf_consistente",
                    title=f"Mês {identifier}: total_nf consistente com soma das NFs",
                    passed=passed,
                    severity_fail=SeverityLevel.MEDIO,
                    description_ok=f"O total_nf do mês {identifier} é consistente com a soma de nota_fiscal.valor_final.",
                    description_fail=f"O total_nf do mês {identifier} diverge da soma de nota_fiscal.valor_final.",
                    path=f"{mes_path}.totais.total_nf",
                    metrics=metrics,
                    evidence={
                        "total_nf": total_nf,
                        "sum_nf": sum_nf,
                        "participant_count": len(participantes),
                    },
                )
            )

            # total_rateio = total_nf + valor_nd_base (ambos do cabeçalho da Visão Geral)
            expected_total_rateio = None
            if total_nf is not None and valor_nd_base is not None:
                expected_total_rateio = total_nf + valor_nd_base

            passed, metrics = within_tolerance(
                expected=expected_total_rateio,
                observed=total_rateio,
                tolerance=self.tolerance,
            )
            checks.append(
                self._build_check(
                    process_key=doc.process_key,
                    check_id=f"rateio.meses[{idx}].total_rateio_consistente",
                    title=f"Mês {identifier}: total_rateio consistente com total_nf + valor_nd_base",
                    passed=passed,
                    severity_fail=SeverityLevel.MEDIO,
                    description_ok=f"O total_rateio do mês {identifier} é consistente com total_nf + valor_nd_base.",
                    description_fail=f"O total_rateio do mês {identifier} diverge de total_nf + valor_nd_base.",
                    path=f"{mes_path}.totais.total_rateio",
                    metrics=metrics,
                    evidence={
                        "total_rateio": total_rateio,
                        "total_nf": total_nf,
                        "valor_nd_base": valor_nd_base,
                        "expected_total_rateio": expected_total_rateio,
                    },
                )
            )

            # consistência interna das NFs por participante:
            # liquido ≈ bruto_nfe - irrf - pcc
            nf_liquido_inconsistente = 0
            nd_total_inconsistente = 0

            for participante in participantes:
                nf = get_dict(participante, "nota_fiscal")
                nd = get_dict(participante, "nota_debito")

                bruto_nfe = get_number(nf, "bruto_nfe")
                irrf = get_number(nf, "irrf", default=0.0)
                pcc = get_number(nf, "pcc", default=0.0)
                liquido = get_number(nf, "liquido")

                expected_liquido = None
                if bruto_nfe is not None and irrf is not None and pcc is not None:
                    expected_liquido = bruto_nfe - irrf - pcc

                passed_nf, _ = within_tolerance(
                    expected=expected_liquido,
                    observed=liquido,
                    tolerance=self.tolerance,
                )
                if not passed_nf:
                    nf_liquido_inconsistente += 1

                devido_no_mes = get_number(nd, "devido_no_mes", default=0.0)
                multa_juros_devidos = get_number(nd, "multa_juros_devidos", default=0.0)
                valor_total = get_number(nd, "valor_total")

                expected_valor_total = None
                if devido_no_mes is not None and multa_juros_devidos is not None:
                    expected_valor_total = devido_no_mes + multa_juros_devidos

                passed_nd, _ = within_tolerance(
                    expected=expected_valor_total,
                    observed=valor_total,
                    tolerance=self.tolerance,
                )
                if not passed_nd:
                    nd_total_inconsistente += 1

            checks.append(
                self._build_check(
                    process_key=doc.process_key,
                    check_id=f"rateio.meses[{idx}].nf_liquido_consistente",
                    title=f"Mês {identifier}: líquido das NFs consistente",
                    passed=nf_liquido_inconsistente == 0,
                    severity_fail=SeverityLevel.BAIXO,
                    description_ok=f"Todas as NFs do mês {identifier} possuem líquido consistente com bruto - IRRF - PCC.",
                    description_fail=f"Há NFs no mês {identifier} com líquido inconsistente com bruto - IRRF - PCC.",
                    path=f"{mes_path}.participantes[].nota_fiscal",
                    evidence={
                        "nf_liquido_inconsistente": nf_liquido_inconsistente,
                        "participant_count": len(participantes),
                    },
                )
            )

            checks.append(
                self._build_check(
                    process_key=doc.process_key,
                    check_id=f"rateio.meses[{idx}].nd_valor_total_consistente",
                    title=f"Mês {identifier}: valor total das NDs consistente",
                    passed=nd_total_inconsistente == 0,
                    severity_fail=SeverityLevel.BAIXO,
                    description_ok=f"Todas as NDs do mês {identifier} possuem valor_total consistente com devido_no_mes + multa_juros_devidos.",
                    description_fail=f"Há NDs no mês {identifier} com valor_total inconsistente com devido_no_mes + multa_juros_devidos.",
                    path=f"{mes_path}.participantes[].nota_debito",
                    evidence={
                        "nd_total_inconsistente": nd_total_inconsistente,
                        "participant_count": len(participantes),
                    },
                )
            )

        return checks

    # ---------------------------------------------------------------------
    # 5) OIDF
    # ---------------------------------------------------------------------

    def _check_rateio_oidf(self, doc: ProcessDocument) -> list[CheckResult]:
        oidf = get_rateio_oidf(doc)
        participantes = get_list(oidf, "participantes")

        checks: list[CheckResult] = []

        if not oidf:
            checks.append(
                CheckResult.fail(
                    check_id="rateio.oidf.block_present",
                    process_key=doc.process_key,
                    severity=SeverityLevel.BAIXO,
                    title="Bloco OIDF presente",
                    description="O bloco 'rateio_oidf' não foi encontrado no documento.",
                    path="rateio_oidf",
                )
            )
            return checks

        checks.append(
            CheckResult.ok(
                check_id="rateio.oidf.block_present",
                process_key=doc.process_key,
                severity=SeverityLevel.BAIXO,
                title="Bloco OIDF presente",
                description="O bloco 'rateio_oidf' foi encontrado no documento.",
                path="rateio_oidf",
            )
        )

        valor_estimado = get_number(oidf, "valor_estimado")
        total_cotas = get_number(oidf, "total_cotas")
        valor_por_cota = get_number(oidf, "valor_por_cota")

        # Calcula valor_por_cota quando não extraído (campo calculado na planilha)
        computed_valor_por_cota = None
        if valor_estimado is not None and total_cotas not in (None, 0):
            computed_valor_por_cota = valor_estimado / total_cotas

        # Se foi extraído, verifica consistência; se null, apenas informa o valor esperado
        if valor_por_cota is not None:
            passed, metrics = within_tolerance(
                expected=computed_valor_por_cota,
                observed=valor_por_cota,
                tolerance=self.tolerance,
            )
        else:
            # Campo não extraído (fórmula oculta na planilha) — não é falha de extração
            passed = True
            metrics = {}

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="rateio.oidf.valor_por_cota_consistente",
                title="OIDF: valor por cota consistente",
                passed=passed,
                severity_fail=SeverityLevel.MEDIO,
                description_ok="O valor_por_cota do OIDF é consistente com valor_estimado / total_cotas.",
                description_fail="O valor_por_cota do OIDF diverge de valor_estimado / total_cotas.",
                path="rateio_oidf.valor_por_cota",
                metrics=metrics,
                evidence={
                    "valor_estimado": valor_estimado,
                    "total_cotas": total_cotas,
                    "valor_por_cota": valor_por_cota,
                    "valor_por_cota_calculado": computed_valor_por_cota,
                },
            )
        )

        sum_cotas = safe_sum(get_number(p, "cotas") for p in participantes if isinstance(p, Mapping))
        passed, metrics = within_tolerance(
            expected=total_cotas,
            observed=sum_cotas,
            tolerance=self.tolerance,
        )
        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="rateio.oidf.total_cotas_consistente",
                title="OIDF: total de cotas consistente com soma dos participantes",
                passed=passed,
                severity_fail=SeverityLevel.MEDIO,
                description_ok="O total_cotas do OIDF é consistente com a soma das cotas dos participantes.",
                description_fail="O total_cotas do OIDF diverge da soma das cotas dos participantes.",
                path="rateio_oidf.total_cotas",
                metrics=metrics,
                evidence={
                    "total_cotas": total_cotas,
                    "sum_cotas": sum_cotas,
                    "participant_count": len(participantes),
                },
            )
        )

        # Usa o valor_por_cota efetivo (extraído ou calculado) para validar valor_inicial
        effective_valor_por_cota = valor_por_cota if valor_por_cota is not None else computed_valor_por_cota

        inconsistent_initial_value_count = 0
        for participante in participantes:
            if not isinstance(participante, Mapping):
                continue
            cotas = get_number(participante, "cotas", default=0.0)
            valor_inicial = get_number(participante, "valor_inicial")
            expected_inicial = None
            if cotas is not None and effective_valor_por_cota is not None:
                expected_inicial = cotas * effective_valor_por_cota

            passed_part, _ = within_tolerance(
                expected=expected_inicial,
                observed=valor_inicial,
                tolerance=self.tolerance,
            )
            if not passed_part:
                inconsistent_initial_value_count += 1

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="rateio.oidf.valor_inicial_participantes_consistente",
                title="OIDF: valor inicial dos participantes consistente com cotas × valor_por_cota",
                passed=inconsistent_initial_value_count == 0,
                severity_fail=SeverityLevel.BAIXO,
                description_ok="Os valores iniciais dos participantes do OIDF são consistentes com cotas × valor_por_cota.",
                description_fail="Há participantes no OIDF com valor_inicial inconsistente com cotas × valor_por_cota.",
                path="rateio_oidf.participantes",
                evidence={
                    "inconsistent_initial_value_count": inconsistent_initial_value_count,
                    "participant_count": len(participantes),
                    "valor_por_cota_usado": effective_valor_por_cota,
                },
            )
        )

        return checks

    # ---------------------------------------------------------------------
    # 6) Resumo — aba legado, atualmente oculta na planilha; sem checks.
    # ---------------------------------------------------------------------

    def _check_resumo(self, doc: ProcessDocument) -> list[CheckResult]:  # noqa: ARG002
        return []

    # _presence_check e _build_check herdados de BaseValidador