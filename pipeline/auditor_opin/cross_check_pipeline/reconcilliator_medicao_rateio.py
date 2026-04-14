# pipeline/evaluations_opin/reconciliators/reconciliador_medicao_rateio.py
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from pipeline.auditor_opin.self_check_pipeline.evaluation_contracts import (
    CrossProcessEvaluationResult,
    NumericTolerance,
    ProcessDocument,
    ReconciliationResult,
    ReconciliationStatus,
    SeverityLevel,
    build_cross_process_evaluation_result,
)
from pipeline.auditor_opin.cross_check_pipeline.utils.medicao_extractor import (
    MedicaoCycleSnapshot,
    MedicaoReconciliationBase,
    extract_medicao_reconciliation_base,
)
from pipeline.auditor_opin.cross_check_pipeline.utils.rateio_extractor import (
    OIDFSnapshot,
    RateioMonthSnapshot,
    RateioReconciliationBase,
    extract_rateio_reconciliation_base,
)
from pipeline.auditor_opin.cross_check_pipeline.utils.reconciliation_medicao_rateio_math import (
    build_reconciliation_evidence,
    build_reconciliation_metrics,
    compute_reconciliation,
)


# ---------------------------------------------------------------------------
# Estratégia de componentes explicativos
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class ComponentStrategy:
    """
    Estratégia de sinais dos componentes explicativos na reconciliação.

    Convenção da matemática usada:
      source ~= target + explained_sum

    Logo:
      - componente que REDUZ o target em relação à source: sinal positivo
        (ex.: desconto_valor_caixa -> soma de volta para reconciliar com a origem)
      - componente que AUMENTA o target em relação à source: sinal negativo
        (ex.: multa/juros, OIDF, ajustes de entrantes)
    """
    include_desconto_valor_caixa: bool = True
    include_multa_juros: bool = True
    include_oidf: bool = True
    include_ajustes_entrantes: bool = True
    include_misc_nd_ajustes: bool = True


# ---------------------------------------------------------------------------
# Reconciliador
# ---------------------------------------------------------------------------

class ReconciliadorMedicaoRateio:
    """
    Reconciliador cruzado da onda 2 entre Medição e Rateio.

    Entregas principais:
      1) Reconciliação macro: resumo_realizado vs total do último mês de Rateio
      2) Reconciliação macro com componentes explicativos
      3) Reconciliação do último ciclo preenchido vs total do último mês
      4) Reconciliação do último ciclo preenchido com componentes explicativos
      5) Alinhamento temporal entre último ciclo de Medição e último mês de Rateio
    """

    def __init__(
        self,
        tolerance: NumericTolerance | None = None,
        component_strategy: ComponentStrategy | None = None,
    ) -> None:
        self.tolerance = tolerance or NumericTolerance()
        self.component_strategy = component_strategy or ComponentStrategy()

    # ---------------------------------------------------------------------
    # API pública
    # ---------------------------------------------------------------------

    def reconcile(
        self,
        medicao_doc: ProcessDocument,
        rateio_doc: ProcessDocument,
    ) -> CrossProcessEvaluationResult:
        self._validate_inputs(medicao_doc, rateio_doc)

        medicao_base = extract_medicao_reconciliation_base(medicao_doc)
        rateio_base = extract_rateio_reconciliation_base(rateio_doc)

        # Índice de ciclos de medição por ordinal para lookup O(1)
        cycle_by_ordinal: dict[int, MedicaoCycleSnapshot] = {
            c.ordinal: c
            for c in medicao_base.all_populated_cycles
            if c.ordinal is not None
        }

        result = build_cross_process_evaluation_result(
            source_process="medicao",
            target_process="rateio",
            metadata={
                "reconciliador": self.__class__.__name__,
                "component_strategy": {
                    "include_desconto_valor_caixa": self.component_strategy.include_desconto_valor_caixa,
                    "include_multa_juros": self.component_strategy.include_multa_juros,
                    "include_oidf": self.component_strategy.include_oidf,
                    "include_ajustes_entrantes": self.component_strategy.include_ajustes_entrantes,
                    "include_misc_nd_ajustes": self.component_strategy.include_misc_nd_ajustes,
                },
                "medicao_schema_file": medicao_doc.schema_file,
                "rateio_schema_file": rateio_doc.schema_file,
                "medicao_base": medicao_base.to_dict(),
                "rateio_base": rateio_base.to_dict(),
            },
            tolerance=self.tolerance,
        )

        reconciliations: list[ReconciliationResult] = []

        # 1. Alinhamento temporal agregado
        reconciliations.append(
            self._reconcile_temporal_alignment(medicao_base, rateio_base)
        )

        # 2. Reconciliações por mês — cada mês do Rateio vs ciclo correspondente da Medição
        for rateio_month in rateio_base.all_months:
            cycle = cycle_by_ordinal.get(rateio_month.mes_numero) if rateio_month.mes_numero is not None else None

            reconciliations.append(
                self._reconcile_month_direct(
                    rateio_month=rateio_month,
                    cycle=cycle,
                )
            )
            reconciliations.append(
                self._reconcile_month_explained(
                    rateio_month=rateio_month,
                    cycle=cycle,
                    oidf=rateio_base.oidf,
                    month_count=rateio_base.month_count,
                )
            )

        result.extend_reconciliations(reconciliations)
        return result

    # ---------------------------------------------------------------------
    # Validação de inputs
    # ---------------------------------------------------------------------

    def _validate_inputs(
        self,
        medicao_doc: ProcessDocument,
        rateio_doc: ProcessDocument,
    ) -> None:
        if medicao_doc.process_key != "medicao":
            raise ValueError(
                f"medicao_doc deve ter process_key='medicao'. "
                f"Recebido: {medicao_doc.process_key!r}"
            )

        if rateio_doc.process_key != "rateio":
            raise ValueError(
                f"rateio_doc deve ter process_key='rateio'. "
                f"Recebido: {rateio_doc.process_key!r}"
            )

    # ---------------------------------------------------------------------
    # Reconciliações
    # ---------------------------------------------------------------------

    def _reconcile_temporal_alignment(
        self,
        medicao_base: MedicaoReconciliationBase,
        rateio_base: RateioReconciliationBase,
    ) -> ReconciliationResult:
        """
        Alinhamento temporal agregado: verifica se os meses do Rateio têm ciclos
        correspondentes na Medição e se o mês vigente coincide entre os dois documentos.
        """
        medicao_ordinals = {
            c.ordinal for c in medicao_base.all_populated_cycles if c.ordinal is not None
        }
        rateio_month_numbers = {
            m.mes_numero for m in rateio_base.all_months if m.mes_numero is not None
        }

        matched = medicao_ordinals & rateio_month_numbers
        unmatched_rateio = rateio_month_numbers - medicao_ordinals
        unmatched_medicao = medicao_ordinals - rateio_month_numbers

        latest_medicao_ord = medicao_base.latest_cycle.ordinal if medicao_base.latest_cycle else None
        latest_rateio_num = rateio_base.latest_month.mes_numero if rateio_base.latest_month else None

        latest_aligned = (
            latest_medicao_ord is not None
            and latest_rateio_num is not None
            and latest_medicao_ord == latest_rateio_num
        )
        all_rateio_months_matched = len(unmatched_rateio) == 0 and len(rateio_month_numbers) > 0

        if latest_aligned and all_rateio_months_matched:
            status = ReconciliationStatus.MATCHED
            description = (
                f"Todos os {len(rateio_month_numbers)} meses do Rateio têm ciclo correspondente "
                f"na Medição e o mês vigente está alinhado (ciclo {latest_medicao_ord})."
            )
        elif unmatched_rateio:
            status = ReconciliationStatus.UNEXPLAINED_GAP
            description = (
                f"Meses do Rateio sem ciclo correspondente na Medição: {sorted(unmatched_rateio)}. "
                f"As reconciliações por mês desses meses terão status MISSING_DATA."
            )
        else:
            status = ReconciliationStatus.UNEXPLAINED_GAP
            description = (
                f"O último ciclo preenchido de Medição (ordinal {latest_medicao_ord}) "
                f"não coincide com o último mês do Rateio (mês {latest_rateio_num})."
            )

        return ReconciliationResult.build(
            reconciliation_id="medicao_rateio.temporal_alignment.ciclos_vs_meses",
            source_process="medicao",
            target_process="rateio",
            severity=SeverityLevel.MEDIO,
            status=status,
            title="Alinhamento temporal entre ciclos de Medição e meses de Rateio",
            description=description,
            source_value=float(len(medicao_ordinals)),
            target_value=float(len(rateio_month_numbers)),
            difference=float(len(matched)),
            evidence={
                "medicao_populated_ordinals": sorted(medicao_ordinals),
                "rateio_month_numbers": sorted(rateio_month_numbers),
                "matched_months": sorted(matched),
                "unmatched_rateio_months": sorted(unmatched_rateio),
                "unmatched_medicao_cycles": sorted(unmatched_medicao),
                "latest_medicao_ordinal": latest_medicao_ord,
                "latest_rateio_month_number": latest_rateio_num,
            },
            metrics={
                "medicao_populated_cycle_count": len(medicao_ordinals),
                "rateio_month_count": len(rateio_month_numbers),
                "matched_count": len(matched),
                "unmatched_rateio_count": len(unmatched_rateio),
            },
            tags=["temporal_alignment"],
        )

    def _reconcile_month_direct(
        self,
        *,
        rateio_month: RateioMonthSnapshot,
        cycle: MedicaoCycleSnapshot | None,
    ) -> ReconciliationResult:
        """
        Compara ciclo[N].medicao vs meses[N].total_rateio, sem componentes explicativos.
        """
        month_label = rateio_month.mes_label or str(rateio_month.mes_numero)
        source_value = cycle.medicao if cycle is not None else None
        target_value = rateio_month.total_rateio

        if source_value is None or target_value is None:
            status = ReconciliationStatus.MISSING_DATA
            severity = SeverityLevel.MEDIO
        else:
            computation = compute_reconciliation(
                source_value=source_value,
                target_value=target_value,
                explained_components={},
                tolerance=self.tolerance,
            )
            status = computation.status
            source_value = computation.source_value
            target_value = computation.target_value

        severity = (
            SeverityLevel.BAIXO
            if status == ReconciliationStatus.MATCHED
            else SeverityLevel.MEDIO
            if status == ReconciliationStatus.MISSING_DATA
            else SeverityLevel.ALTO
        )

        direct_gap = (
            (target_value - source_value)
            if source_value is not None and target_value is not None
            else None
        )

        return ReconciliationResult.build(
            reconciliation_id=f"medicao_rateio.ciclo_{rateio_month.mes_numero}.medicao_vs_total_rateio.direct",
            source_process="medicao",
            target_process="rateio",
            severity=severity,
            status=status,
            title=f"Mês {month_label}: medição do ciclo vs total do Rateio (direto)",
            description=(
                f"Compara diretamente ciclos[{rateio_month.mes_numero}].medicao "
                f"com meses[{month_label}].totais.total_rateio, sem componentes explicativos."
            ),
            source_value=source_value,
            target_value=target_value,
            difference=direct_gap,
            explained_components={},
            evidence=build_reconciliation_evidence(
                source_label=f"medicao.ciclo_{rateio_month.mes_numero}.medicao",
                source_value=source_value,
                target_label=f"rateio.mes_{month_label}.total_rateio",
                target_value=target_value,
                explained_components={},
            ),
            metrics=build_reconciliation_metrics(
                source_value=source_value,
                target_value=target_value,
                explained_components={},
                tolerance=self.tolerance,
            ),
            tags=["per_month", "direct", f"ciclo_{rateio_month.mes_numero}"],
        )

    def _reconcile_month_explained(
        self,
        *,
        rateio_month: RateioMonthSnapshot,
        cycle: MedicaoCycleSnapshot | None,
        oidf: OIDFSnapshot,
        month_count: int,
    ) -> ReconciliationResult:
        """
        Compara ciclo[N].medicao vs meses[N].total_rateio aplicando componentes explicativos.

        OIDF é prorateado por número de meses, pois é um valor total do documento.
        """
        month_label = rateio_month.mes_label or str(rateio_month.mes_numero)
        source_value = cycle.medicao if cycle is not None else None
        target_value = rateio_month.total_rateio

        if source_value is None or target_value is None:
            return ReconciliationResult.build(
                reconciliation_id=f"medicao_rateio.ciclo_{rateio_month.mes_numero}.medicao_vs_total_rateio.explained",
                source_process="medicao",
                target_process="rateio",
                severity=SeverityLevel.MEDIO,
                status=ReconciliationStatus.MISSING_DATA,
                title=f"Mês {month_label}: medição do ciclo vs total do Rateio (com componentes)",
                description=(
                    f"Dados insuficientes para reconciliação do mês {month_label}: "
                    f"ciclo de medição {'ausente' if cycle is None else 'sem valor'} "
                    f"ou total_rateio não extraído."
                ),
                source_value=source_value,
                target_value=target_value,
                difference=None,
                explained_components={},
                evidence={
                    "cycle_found": cycle is not None,
                    "mes_numero": rateio_month.mes_numero,
                    "mes_label": rateio_month.mes_label,
                },
                metrics={},
                tags=["per_month", "explained", f"ciclo_{rateio_month.mes_numero}"],
            )

        explained_components = self._build_per_month_explained_components(
            rateio_month=rateio_month,
            oidf=oidf,
            month_count=month_count,
        )

        computation = compute_reconciliation(
            source_value=source_value,
            target_value=target_value,
            explained_components=explained_components,
            tolerance=self.tolerance,
        )

        severity = (
            SeverityLevel.BAIXO
            if computation.status == ReconciliationStatus.MATCHED
            else SeverityLevel.MEDIO
            if computation.status == ReconciliationStatus.EXPLAINED_GAP
            else SeverityLevel.ALTO
        )

        return ReconciliationResult.build(
            reconciliation_id=f"medicao_rateio.ciclo_{rateio_month.mes_numero}.medicao_vs_total_rateio.explained",
            source_process="medicao",
            target_process="rateio",
            severity=severity,
            status=computation.status,
            title=f"Mês {month_label}: medição do ciclo vs total do Rateio (com componentes)",
            description=(
                f"Compara ciclos[{rateio_month.mes_numero}].medicao com "
                f"meses[{month_label}].totais.total_rateio aplicando componentes "
                f"explicativos (desconto de caixa, multa/juros, OIDF prorateado, ajustes)."
            ),
            source_value=computation.source_value,
            target_value=computation.target_value,
            difference=computation.residual_gap,
            explained_components=explained_components,
            evidence=build_reconciliation_evidence(
                source_label=f"medicao.ciclo_{rateio_month.mes_numero}.medicao",
                source_value=source_value,
                target_label=f"rateio.mes_{month_label}.total_rateio",
                target_value=target_value,
                explained_components=explained_components,
            ),
            metrics=build_reconciliation_metrics(
                source_value=source_value,
                target_value=target_value,
                explained_components=explained_components,
                tolerance=self.tolerance,
            ),
            tags=["per_month", "explained", f"ciclo_{rateio_month.mes_numero}"],
        )

    # ---------------------------------------------------------------------
    # Componentes explicativos por mês
    # ---------------------------------------------------------------------

    def _build_per_month_explained_components(
        self,
        rateio_month: RateioMonthSnapshot,
        oidf: OIDFSnapshot,
        month_count: int,
    ) -> dict[str, float]:
        components: dict[str, float] = {}

        # Desconto de caixa: reduz o total rateado vs base operacional → somamos de volta.
        if self.component_strategy.include_desconto_valor_caixa:
            components["desconto_valor_caixa_reintegrado"] = (
                rateio_month.desconto_valor_caixa or 0.0
            )

        # Multa/juros: aumenta o valor cobrado no Rateio → subtraímos.
        if self.component_strategy.include_multa_juros:
            multa_component = (
                rateio_month.multa_juros_header
                if rateio_month.multa_juros_header is not None
                else rateio_month.sum_nd_multa_juros_devidos
            )
            components["multa_juros_subtraida"] = -(multa_component or 0.0)

        # OIDF: valor total do documento, prorateado por número de meses.
        if self.component_strategy.include_oidf:
            oidf_total = (
                oidf.valor_estimado
                if oidf.valor_estimado is not None
                else oidf.sum_valor_inicial
            ) or 0.0
            n = max(month_count, 1)
            components["oidf_prorateado_subtraido"] = -(oidf_total / n)

        # Ajustes de entrantes: aumentam a ND do mês → subtraímos.
        if self.component_strategy.include_ajustes_entrantes:
            components["ajustes_entrantes_subtraidos"] = -(
                rateio_month.sum_nd_ajustes_entrantes or 0.0
            )

        # Ajustes residuais de ND (sem dupla contagem com OIDF e entrantes).
        if self.component_strategy.include_misc_nd_ajustes:
            oidf_already = (
                abs(components.get("oidf_prorateado_subtraido", 0.0))
                if self.component_strategy.include_oidf
                else 0.0
            )
            entrantes_already = (
                rateio_month.sum_nd_ajustes_entrantes or 0.0
                if self.component_strategy.include_ajustes_entrantes
                else 0.0
            )
            misc = (rateio_month.sum_nd_ajustes or 0.0) - oidf_already - entrantes_already
            components["ajustes_nd_residuais_subtraidos"] = -misc

        # Remove zeros para deixar a evidência mais limpa
        return {k: v for k, v in components.items() if abs(v) > 0}