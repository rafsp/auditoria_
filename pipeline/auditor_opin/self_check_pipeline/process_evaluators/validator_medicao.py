# pipeline/evaluations_opin/process_evaluators/validador_medicao.py
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from pipeline.auditor_opin.self_check_pipeline.evaluation_contracts import (
    CheckResult,
    NumericTolerance,
    ProcessDocument,
    ProcessEvaluationResult,
    SeverityLevel,
    build_process_evaluation_result,
)
from pipeline.auditor_opin.self_check_pipeline.process_evaluators.base_validador import BaseValidador
from pipeline.auditor_opin.self_check_pipeline.utils.math_checks import (
    build_numeric_metrics,
    coerce_float,
    safe_sum,
    within_tolerance,
)
from pipeline.auditor_opin.self_check_pipeline.utils.selectors import (
    get_dict,
    get_list,
    get_medicao_ciclos,
    get_medicao_itens_orcamentarios,
    get_metadados,
    get_number,
    get_str,
)
from pipeline.auditor_opin.self_check_pipeline.utils.tree_ops import (
    TreeNode,
    count_tree_nodes,
    get_child_count,
    get_duplicate_names_by_level,
    get_node_cycles,
    get_node_numeric,
    get_node_resumo_periodo_value,
    get_nodes_by_level,
    iter_tree_nodes,
    sum_children_cycle_field,
    sum_children_numeric,
    sum_children_resumo_periodo,
)


# ---------------------------------------------------------------------------
# Configuração
# ---------------------------------------------------------------------------

DEFAULT_EXPECTED_CYCLE_COUNT = 12


# ---------------------------------------------------------------------------
# Resultado auxiliar por ciclo
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class CycleCheckContext:
    index: int
    identifier: str
    raw: dict[str, Any]


# ---------------------------------------------------------------------------
# Validador
# ---------------------------------------------------------------------------

class ValidadorMedicao(BaseValidador):
    """
    Validador determinístico da camada de avaliação para documentos de Medição.

    Cobertura da onda 1:
      1) Integridade mínima do documento
      2) Coerência do resumo do período
      3) Integridade e coerência dos ciclos
      4) Integridade e coerência da árvore orçamentária
    """

    def __init__(
        self,
        tolerance: NumericTolerance | None = None,
        *,
        expected_cycle_count: int = DEFAULT_EXPECTED_CYCLE_COUNT,
    ) -> None:
        self.tolerance = tolerance or NumericTolerance()
        self.expected_cycle_count = expected_cycle_count

    # ---------------------------------------------------------------------
    # API pública
    # ---------------------------------------------------------------------

    def evaluate(self, doc: ProcessDocument) -> ProcessEvaluationResult:
        if doc.process_key != "medicao":
            raise ValueError(
                f"ValidadorMedicao só aceita process_key='medicao'. "
                f"Recebido: {doc.process_key!r}"
            )

        result = build_process_evaluation_result(
            process_key=doc.process_key,
            schema_file=doc.schema_file,
            metadata={
                "evaluator": self.__class__.__name__,
                "expected_cycle_count": self.expected_cycle_count,
            },
            tolerance=self.tolerance,
        )

        checks: list[CheckResult] = []
        checks.extend(self._check_required_blocks(doc))
        checks.extend(self._check_resumo_periodo(doc))
        checks.extend(self._check_ciclos(doc))
        checks.extend(self._check_tree_integrity(doc))
        checks.extend(self._check_tree_numeric_consistency(doc))
        checks.extend(self._check_tree_cycle_children_consistency(doc))
        checks.extend(self._check_tree_ytd_consistency(doc))

        result.extend_checks(checks)

        result.metadata.update(
            {
                "node_counts": {
                    "total": count_tree_nodes(doc),
                    "n1": count_tree_nodes(doc, level="N1"),
                    "n2": count_tree_nodes(doc, level="N2"),
                    "n3": count_tree_nodes(doc, level="N3"),
                },
                "duplicate_names_by_level": get_duplicate_names_by_level(doc),
                "top_level_cycle_count": len(get_medicao_ciclos(doc)),
                "root_count": len(get_medicao_itens_orcamentarios(doc)),
            }
        )

        return result

    # ---------------------------------------------------------------------
    # 1) Integridade mínima do documento
    # ---------------------------------------------------------------------

    def _check_required_blocks(self, doc: ProcessDocument) -> list[CheckResult]:
        payload = doc.payload
        metadados = get_metadados(doc)
        resumo = get_dict(payload, "metadados.resumo_periodo")
        ciclos = get_medicao_ciclos(doc)
        itens = get_medicao_itens_orcamentarios(doc)

        checks: list[CheckResult] = []

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="medicao.required.metadados",
                title="Bloco 'metadados' presente",
                description_ok="O documento contém o bloco raiz 'metadados'.",
                description_fail="O documento não contém o bloco raiz 'metadados'.",
                exists=bool(metadados),
                severity_fail=SeverityLevel.ALTO,
                path="metadados",
            )
        )

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="medicao.required.resumo_periodo",
                title="Bloco 'resumo_periodo' presente",
                description_ok="O documento contém 'metadados.resumo_periodo'.",
                description_fail="O documento não contém 'metadados.resumo_periodo'.",
                exists=bool(resumo),
                severity_fail=SeverityLevel.ALTO,
                path="metadados.resumo_periodo",
            )
        )

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="medicao.required.ciclos",
                title="Lista de ciclos presente",
                description_ok=f"O documento contém {len(ciclos)} ciclo(s) no nível raiz.",
                description_fail="O documento não contém ciclos no nível raiz.",
                exists=len(ciclos) > 0,
                severity_fail=SeverityLevel.ALTO,
                path="metadados.ciclos",
                evidence={"cycle_count": len(ciclos)},
            )
        )

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="medicao.required.itens_orcamentarios",
                title="Árvore orçamentária presente",
                description_ok=f"O documento contém {len(itens)} grupo(s) raiz em 'itens_orcamentarios'.",
                description_fail="O documento não contém grupos em 'itens_orcamentarios'.",
                exists=len(itens) > 0,
                severity_fail=SeverityLevel.ALTO,
                path="metadados.itens_orcamentarios",
                evidence={"root_count": len(itens)},
            )
        )

        titulo = get_str(payload, "metadados.titulo")
        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="medicao.required.titulo",
                title="Título do documento presente",
                description_ok=f"Título identificado: {titulo!r}.",
                description_fail="O título do documento está ausente ou vazio.",
                exists=bool(titulo),
                severity_fail=SeverityLevel.BAIXO,
                path="metadados.titulo",
                evidence={"titulo": titulo},
            )
        )

        total_geral_orcado = get_number(payload, "metadados.total_geral_orcado")
        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id="medicao.required.total_geral_orcado",
                title="Total geral orçado presente",
                description_ok=f"Total geral orçado identificado: {total_geral_orcado}.",
                description_fail="O campo 'metadados.total_geral_orcado' está ausente ou não é numérico.",
                exists=total_geral_orcado is not None,
                severity_fail=SeverityLevel.MEDIO,
                path="metadados.total_geral_orcado",
                evidence={"total_geral_orcado": total_geral_orcado},
            )
        )

        return checks

    # ---------------------------------------------------------------------
    # 2) Resumo do período
    # ---------------------------------------------------------------------

    def _check_resumo_periodo(self, doc: ProcessDocument) -> list[CheckResult]:
        payload = doc.payload
        resumo = get_dict(payload, "metadados.resumo_periodo")

        checks: list[CheckResult] = []

        required_numeric_fields = [
            "orcado",
            "realizado",
            "delta",
            "saldo_ano_seguinte",
        ]

        for field_name in required_numeric_fields:
            value = coerce_float(resumo.get(field_name))
            checks.append(
                self._presence_check(
                    process_key=doc.process_key,
                    check_id=f"medicao.resumo_periodo.required.{field_name}",
                    title=f"Campo resumo_periodo.{field_name} presente",
                    description_ok=f"O campo resumo_periodo.{field_name!r} está preenchido com valor numérico.",
                    description_fail=f"O campo resumo_periodo.{field_name!r} está ausente ou não é numérico.",
                    exists=value is not None,
                    severity_fail=SeverityLevel.MEDIO,
                    path=f"metadados.resumo_periodo.{field_name}",
                    evidence={field_name: resumo.get(field_name)},
                )
            )

        orcado = resumo.get("orcado")
        realizado = resumo.get("realizado")
        delta = resumo.get("delta")

        expected_delta = None
        if coerce_float(orcado) is not None and coerce_float(realizado) is not None:
            expected_delta = coerce_float(realizado) - coerce_float(orcado)

        passed, metrics = within_tolerance(
            expected=expected_delta,
            observed=delta,
            tolerance=self.tolerance,
        )
        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="medicao.resumo_periodo.delta_consistente",
                title="Delta do resumo do período consistente",
                passed=passed,
                severity_fail=SeverityLevel.MEDIO,
                description_ok="O delta do resumo do período é consistente com realizado - orçado.",
                description_fail="O delta do resumo do período não é consistente com realizado - orçado.",
                path="metadados.resumo_periodo.delta",
                metrics=metrics,
                evidence={
                    "orcado": orcado,
                    "realizado": realizado,
                    "delta_observado": delta,
                    "delta_esperado": expected_delta,
                },
            )
        )

        # total_geral_orcado vs soma dos grupos raiz
        total_geral_orcado = get_number(payload, "metadados.total_geral_orcado")
        root_total_sum = safe_sum(
            get_node_numeric(node, "total_orcado")
            for node in get_nodes_by_level(doc, "N1")
        )

        passed, metrics = within_tolerance(
            expected=total_geral_orcado,
            observed=root_total_sum,
            tolerance=self.tolerance,
        )
        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="medicao.resumo_periodo.total_geral_vs_raiz",
                title="Total geral orçado consistente com soma dos grupos raiz",
                passed=passed,
                severity_fail=SeverityLevel.MEDIO,
                description_ok="O total geral orçado é consistente com a soma dos grupos raiz.",
                description_fail="O total geral orçado diverge da soma dos grupos raiz.",
                path="metadados.total_geral_orcado",
                metrics=metrics,
                evidence={
                    "total_geral_orcado": total_geral_orcado,
                    "soma_grupos_raiz": root_total_sum,
                    "root_count": len(get_nodes_by_level(doc, "N1")),
                },
            )
        )

        return checks

    # ---------------------------------------------------------------------
    # 3) Ciclos
    # ---------------------------------------------------------------------

    def _check_ciclos(self, doc: ProcessDocument) -> list[CheckResult]:
        ciclos = get_medicao_ciclos(doc)
        checks: list[CheckResult] = []

        cycle_ids = [str(c.get("numero")).strip() for c in ciclos if isinstance(c, Mapping)]
        distinct_cycle_ids = {cid for cid in cycle_ids if cid}

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="medicao.ciclos.count_expected",
                title="Quantidade de ciclos no nível raiz",
                passed=len(ciclos) == self.expected_cycle_count,
                severity_fail=SeverityLevel.MEDIO,
                description_ok=(
                    f"O documento contém {len(ciclos)} ciclos no nível raiz, "
                    f"em linha com o esperado ({self.expected_cycle_count})."
                ),
                description_fail=(
                    f"O documento contém {len(ciclos)} ciclos no nível raiz; "
                    f"o esperado era {self.expected_cycle_count}."
                ),
                path="metadados.ciclos",
                evidence={
                    "cycle_count": len(ciclos),
                    "expected_cycle_count": self.expected_cycle_count,
                },
            )
        )

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="medicao.ciclos.identifiers_unique",
                title="Identificadores de ciclo únicos",
                passed=len(cycle_ids) == len(distinct_cycle_ids),
                severity_fail=SeverityLevel.MEDIO,
                description_ok="Os identificadores dos ciclos são únicos no nível raiz.",
                description_fail="Há identificadores de ciclo duplicados no nível raiz.",
                path="metadados.ciclos",
                evidence={
                    "cycle_ids": cycle_ids,
                    "distinct_cycle_ids": sorted(distinct_cycle_ids),
                },
            )
        )

        for idx, ciclo in enumerate(ciclos):
            if not isinstance(ciclo, Mapping):
                checks.append(
                    CheckResult.fail(
                        check_id=f"medicao.ciclos.structure.{idx}",
                        process_key=doc.process_key,
                        severity=SeverityLevel.ALTO,
                        title=f"Estrutura do ciclo {idx} válida",
                        description=f"O ciclo na posição {idx} não é um objeto/dict.",
                        path=f"metadados.ciclos[{idx}]",
                        evidence={"raw_cycle": ciclo},
                    )
                )
                continue

            ctx = CycleCheckContext(
                index=idx,
                identifier=str(ciclo.get("numero") or f"<sem_numero_{idx}>"),
                raw=dict(ciclo),
            )

            checks.extend(self._check_single_cycle(doc, ctx))

        return checks

    def _check_single_cycle(self, doc: ProcessDocument, ctx: CycleCheckContext) -> list[CheckResult]:
        ciclo = ctx.raw
        checks: list[CheckResult] = []

        numero = str(ciclo.get("numero") or "").strip()
        orcado = ciclo.get("orcado")
        medicao = ciclo.get("medicao")
        delta = ciclo.get("delta")

        cycle_path = f"metadados.ciclos[{ctx.index}]"

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id=f"medicao.ciclos[{ctx.index}].numero",
                title=f"Ciclo {ctx.identifier}: identificador presente",
                description_ok=f"O ciclo {ctx.identifier} possui identificador preenchido.",
                description_fail=f"O ciclo na posição {ctx.index} não possui identificador preenchido.",
                exists=bool(numero),
                severity_fail=SeverityLevel.MEDIO,
                path=f"{cycle_path}.numero",
                evidence={"numero": ciclo.get("numero")},
            )
        )

        null_triplet = [
            coerce_float(orcado) is None,
            coerce_float(medicao) is None,
            coerce_float(delta) is None,
        ]
        all_null = all(null_triplet)
        none_null = not any(null_triplet)

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id=f"medicao.ciclos[{ctx.index}].null_triplet_consistente",
                title=f"Ciclo {ctx.identifier}: consistência de nulos",
                passed=all_null or none_null,
                severity_fail=SeverityLevel.BAIXO,
                description_ok=(
                    f"O ciclo {ctx.identifier} está consistente: "
                    f"ou todos os campos numéricos estão preenchidos, "
                    f"ou todos estão nulos."
                ),
                description_fail=(
                    f"O ciclo {ctx.identifier} possui combinação parcial de nulos "
                    f"entre orçado, medição e delta."
                ),
                path=cycle_path,
                evidence={
                    "orcado": orcado,
                    "medicao": medicao,
                    "delta": delta,
                },
            )
        )

        expected_delta = None
        if coerce_float(orcado) is not None and coerce_float(medicao) is not None:
            expected_delta = coerce_float(medicao) - coerce_float(orcado)

        passed, metrics = within_tolerance(
            expected=expected_delta,
            observed=delta,
            tolerance=self.tolerance,
        )
        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id=f"medicao.ciclos[{ctx.index}].delta_consistente",
                title=f"Ciclo {ctx.identifier}: delta consistente",
                passed=passed,
                severity_fail=SeverityLevel.MEDIO,
                description_ok=f"O delta do ciclo {ctx.identifier} é consistente com medição - orçado.",
                description_fail=f"O delta do ciclo {ctx.identifier} não é consistente com medição - orçado.",
                path=f"{cycle_path}.delta",
                metrics=metrics,
                evidence={
                    "numero": numero,
                    "orcado": orcado,
                    "medicao": medicao,
                    "delta_observado": delta,
                    "delta_esperado": expected_delta,
                },
            )
        )

        return checks

    # ---------------------------------------------------------------------
    # 4) Integridade da árvore
    # ---------------------------------------------------------------------

    def _check_tree_integrity(self, doc: ProcessDocument) -> list[CheckResult]:
        checks: list[CheckResult] = []

        n1_count = count_tree_nodes(doc, level="N1")
        n2_count = count_tree_nodes(doc, level="N2")
        n3_count = count_tree_nodes(doc, level="N3")

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="medicao.tree.has_n1",
                title="Árvore contém grupos N1",
                passed=n1_count > 0,
                severity_fail=SeverityLevel.ALTO,
                description_ok=f"Foram identificados {n1_count} grupo(s) N1.",
                description_fail="Nenhum grupo N1 foi identificado na árvore orçamentária.",
                path="metadados.itens_orcamentarios",
                evidence={"n1_count": n1_count},
            )
        )

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="medicao.tree.has_n2",
                title="Árvore contém itens N2",
                passed=n2_count > 0,
                severity_fail=SeverityLevel.ALTO,
                description_ok=f"Foram identificados {n2_count} item(ns) N2.",
                description_fail="Nenhum item N2 foi identificado na árvore orçamentária.",
                path="metadados.itens_orcamentarios",
                evidence={"n2_count": n2_count},
            )
        )

        # N3 pode não existir em alguns documentos; tratamos como sinal fraco
        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="medicao.tree.has_n3",
                title="Árvore contém subitens N3",
                passed=n3_count > 0,
                severity_fail=SeverityLevel.BAIXO,
                description_ok=f"Foram identificados {n3_count} subitem(ns) N3.",
                description_fail="Nenhum subitem N3 foi identificado na árvore orçamentária.",
                path="metadados.itens_orcamentarios",
                evidence={"n3_count": n3_count},
            )
        )

        for node in iter_tree_nodes(doc):
            checks.extend(self._check_single_tree_node(doc, node))

        duplicates = get_duplicate_names_by_level(doc)
        has_duplicates = any(bool(names) for names in duplicates.values())

        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id="medicao.tree.duplicate_names_by_level",
                title="Nomes duplicados por nível",
                passed=not has_duplicates,
                severity_fail=SeverityLevel.BAIXO,
                description_ok="Não foram encontrados nomes duplicados por nível na árvore.",
                description_fail="Foram encontrados nomes duplicados por nível na árvore.",
                path="metadados.itens_orcamentarios",
                evidence={"duplicates": duplicates},
            )
        )

        return checks

    def _check_single_tree_node(self, doc: ProcessDocument, node: TreeNode) -> list[CheckResult]:
        checks: list[CheckResult] = []

        checks.append(
            self._presence_check(
                process_key=doc.process_key,
                check_id=f"medicao.tree.node_name.{node.path}",
                title=f"Nó '{node.path}' possui nome",
                description_ok=f"O nó '{node.path}' possui nome preenchido.",
                description_fail=f"O nó '{node.path}' não possui nome preenchido.",
                exists=bool(node.name and node.name != "<sem_nome>"),
                severity_fail=SeverityLevel.MEDIO,
                path=node.path,
                evidence={"level": node.level, "name": node.name},
            )
        )

        cycle_count = len(get_node_cycles(node))
        checks.append(
            self._build_check(
                process_key=doc.process_key,
                check_id=f"medicao.tree.node_cycles_present.{node.path}",
                title=f"Nó '{node.path}' possui ciclos",
                passed=cycle_count > 0,
                severity_fail=SeverityLevel.MEDIO,
                description_ok=f"O nó '{node.path}' possui {cycle_count} ciclo(s).",
                description_fail=f"O nó '{node.path}' não possui ciclos.",
                path=f"{node.path}.ciclos",
                evidence={"level": node.level, "cycle_count": cycle_count},
            )
        )

        # N1 deve ter filhos
        if node.level == "N1":
            child_count = get_child_count(node)
            checks.append(
                self._build_check(
                    process_key=doc.process_key,
                    check_id=f"medicao.tree.n1_children.{node.path}",
                    title=f"Grupo N1 '{node.path}' possui itens filhos",
                    passed=child_count > 0,
                    severity_fail=SeverityLevel.ALTO,
                    description_ok=f"O grupo N1 '{node.path}' possui {child_count} filho(s).",
                    description_fail=f"O grupo N1 '{node.path}' não possui itens filhos.",
                    path=node.path,
                    evidence={"child_count": child_count},
                )
            )

        return checks

    # ---------------------------------------------------------------------
    # 5) Coerência numérica da árvore
    # ---------------------------------------------------------------------

    def _check_tree_numeric_consistency(self, doc: ProcessDocument) -> list[CheckResult]:
        checks: list[CheckResult] = []

        for node in iter_tree_nodes(doc):
            child_count = get_child_count(node)
            if child_count == 0:
                continue

            parent_total = get_node_numeric(node, "total_orcado")
            children_total = sum_children_numeric(node, "total_orcado")

            passed, metrics = within_tolerance(
                expected=parent_total,
                observed=children_total,
                tolerance=self.tolerance,
            )
            checks.append(
                self._build_check(
                    process_key=doc.process_key,
                    check_id=f"medicao.tree.total_orcado_consistente.{node.path}",
                    title=f"Nó '{node.path}': total_orcado consistente com filhos",
                    passed=passed,
                    severity_fail=SeverityLevel.MEDIO,
                    description_ok=f"O total_orcado do nó '{node.path}' é consistente com a soma dos filhos.",
                    description_fail=f"O total_orcado do nó '{node.path}' diverge da soma dos filhos.",
                    path=node.path,
                    metrics=metrics,
                    evidence={
                        "level": node.level,
                        "parent_total_orcado": parent_total,
                        "children_total_orcado": children_total,
                        "child_count": child_count,
                    },
                )
            )

            parent_resumo_orcado = get_node_resumo_periodo_value(node, "orcado")
            children_resumo_orcado = sum_children_resumo_periodo(node, "orcado")

            passed, metrics = within_tolerance(
                expected=parent_resumo_orcado,
                observed=children_resumo_orcado,
                tolerance=self.tolerance,
            )
            checks.append(
                self._build_check(
                    process_key=doc.process_key,
                    check_id=f"medicao.tree.resumo_orcado_consistente.{node.path}",
                    title=f"Nó '{node.path}': resumo_periodo.orcado consistente com filhos",
                    passed=passed,
                    severity_fail=SeverityLevel.MEDIO,
                    description_ok=f"O resumo_periodo.orcado do nó '{node.path}' é consistente com a soma dos filhos.",
                    description_fail=f"O resumo_periodo.orcado do nó '{node.path}' diverge da soma dos filhos.",
                    path=f"{node.path}.resumo_periodo.orcado",
                    metrics=metrics,
                    evidence={
                        "level": node.level,
                        "parent_resumo_orcado": parent_resumo_orcado,
                        "children_resumo_orcado": children_resumo_orcado,
                        "child_count": child_count,
                    },
                )
            )

            # Coerência do delta no resumo do próprio nó
            node_resumo_orcado = get_node_resumo_periodo_value(node, "orcado")
            node_resumo_realizado = get_node_resumo_periodo_value(node, "realizado")
            node_resumo_delta = get_node_resumo_periodo_value(node, "delta")

            expected_delta = None
            if node_resumo_orcado is not None and node_resumo_realizado is not None:
                expected_delta = node_resumo_realizado - node_resumo_orcado

            passed, metrics = within_tolerance(
                expected=expected_delta,
                observed=node_resumo_delta,
                tolerance=self.tolerance,
            )
            checks.append(
                self._build_check(
                    process_key=doc.process_key,
                    check_id=f"medicao.tree.resumo_delta_consistente.{node.path}",
                    title=f"Nó '{node.path}': resumo_periodo.delta consistente",
                    passed=passed,
                    severity_fail=SeverityLevel.BAIXO,
                    description_ok=f"O resumo_periodo.delta do nó '{node.path}' é consistente com realizado - orçado.",
                    description_fail=f"O resumo_periodo.delta do nó '{node.path}' não é consistente com realizado - orçado.",
                    path=f"{node.path}.resumo_periodo.delta",
                    metrics=metrics,
                    evidence={
                        "level": node.level,
                        "resumo_orcado": node_resumo_orcado,
                        "resumo_realizado": node_resumo_realizado,
                        "resumo_delta_observado": node_resumo_delta,
                        "resumo_delta_esperado": expected_delta,
                    },
                )
            )

        return checks

    # ---------------------------------------------------------------------
    # 6) Coerência por ciclo entre pai e filhos
    # ---------------------------------------------------------------------

    def _check_tree_cycle_children_consistency(self, doc: ProcessDocument) -> list[CheckResult]:
        """
        Para cada nó com filhos, verifica que cada ciclo do nó pai ≈ soma do mesmo
        ciclo nos filhos diretos. Cobre os campos: orcado, medicao, delta.
        """
        checks: list[CheckResult] = []

        for node in iter_tree_nodes(doc):
            if get_child_count(node) == 0:
                continue

            for cycle in get_node_cycles(node):
                cycle_num = cycle.get("numero")
                if cycle_num is None:
                    continue

                cycle_label = str(cycle_num).strip()

                for field_name, severity in [
                    ("orcado", SeverityLevel.MEDIO),
                    ("medicao", SeverityLevel.MEDIO),
                    ("delta", SeverityLevel.BAIXO),
                ]:
                    parent_value = coerce_float(cycle.get(field_name))
                    children_sum = sum_children_cycle_field(node, cycle_num, field_name)

                    # Sem dado no pai → ciclo ainda não preenchido, nada a comparar
                    if parent_value is None:
                        continue

                    passed, metrics = within_tolerance(
                        expected=parent_value,
                        observed=children_sum,
                        tolerance=self.tolerance,
                    )
                    checks.append(
                        self._build_check(
                            process_key=doc.process_key,
                            check_id=f"medicao.tree.ciclo_{field_name}_consistente.{node.path}.ciclo_{cycle_label}",
                            title=f"Nó '{node.path}' ciclo {cycle_label}: {field_name} consistente com filhos",
                            passed=passed,
                            severity_fail=severity,
                            description_ok=(
                                f"O {field_name} do ciclo {cycle_label} no nó '{node.path}' "
                                f"é consistente com a soma dos filhos."
                            ),
                            description_fail=(
                                f"O {field_name} do ciclo {cycle_label} no nó '{node.path}' "
                                f"diverge da soma dos filhos."
                            ),
                            path=f"{node.path}.ciclos[{cycle_label}].{field_name}",
                            metrics=metrics,
                            evidence={
                                "level": node.level,
                                "cycle_number": cycle_num,
                                f"parent_{field_name}": parent_value,
                                f"children_sum_{field_name}": children_sum,
                                "child_count": get_child_count(node),
                            },
                        )
                    )

        return checks

    # ---------------------------------------------------------------------
    # 7) Coerência YTD: resumo_periodo ≈ soma dos ciclos (por nó)
    # ---------------------------------------------------------------------

    def _check_tree_ytd_consistency(self, doc: ProcessDocument) -> list[CheckResult]:
        """
        Para cada nó, verifica que o resumo do período (JAN-YTD) é coerente com a
        soma acumulada dos ciclos preenchidos:
          - resumo_periodo.orcado   ≈ Σ ciclos[N].orcado
          - resumo_periodo.realizado ≈ Σ ciclos[N].medicao
          - resumo_periodo.delta    ≈ Σ ciclos[N].delta
        """
        checks: list[CheckResult] = []

        # (resumo_field, cycle_field, severidade)
        ytd_checks = [
            ("orcado",    "orcado",   SeverityLevel.MEDIO),
            ("realizado", "medicao",  SeverityLevel.MEDIO),
            ("delta",     "delta",    SeverityLevel.BAIXO),
        ]

        for node in iter_tree_nodes(doc):
            cycles = get_node_cycles(node)
            if not cycles:
                continue

            for resumo_field, cycle_field, severity in ytd_checks:
                resumo_value = get_node_resumo_periodo_value(node, resumo_field)
                if resumo_value is None:
                    continue

                cycle_sum = safe_sum(
                    coerce_float(c.get(cycle_field))
                    for c in cycles
                )
                non_null_count = sum(
                    1 for c in cycles if coerce_float(c.get(cycle_field)) is not None
                )

                passed, metrics = within_tolerance(
                    expected=resumo_value,
                    observed=cycle_sum,
                    tolerance=self.tolerance,
                )
                checks.append(
                    self._build_check(
                        process_key=doc.process_key,
                        check_id=f"medicao.tree.ytd_{resumo_field}_consistente.{node.path}",
                        title=f"Nó '{node.path}': resumo_periodo.{resumo_field} (YTD) ≈ Σ ciclos.{cycle_field}",
                        passed=passed,
                        severity_fail=severity,
                        description_ok=(
                            f"O resumo_periodo.{resumo_field} do nó '{node.path}' "
                            f"é consistente com a soma acumulada dos ciclos ({non_null_count} preenchido(s))."
                        ),
                        description_fail=(
                            f"O resumo_periodo.{resumo_field} do nó '{node.path}' "
                            f"diverge da soma acumulada dos ciclos ({non_null_count} preenchido(s))."
                        ),
                        path=f"{node.path}.resumo_periodo.{resumo_field}",
                        metrics=metrics,
                        evidence={
                            "level": node.level,
                            f"resumo_{resumo_field}": resumo_value,
                            f"sum_ciclos_{cycle_field}": cycle_sum,
                            "cycle_count": len(cycles),
                            "non_null_cycle_count": non_null_count,
                        },
                    )
                )

        return checks

    # _presence_check e _build_check herdados de BaseValidador