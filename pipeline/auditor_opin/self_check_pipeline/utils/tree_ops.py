# pipeline/evaluations_opin/utils/tree_ops.py
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator, Mapping

from pipeline.auditor_opin.self_check_pipeline.evaluation_contracts import ProcessDocument
from pipeline.auditor_opin.self_check_pipeline.utils.math_checks import coerce_float, safe_sum
from pipeline.auditor_opin.self_check_pipeline.utils.selectors import (
    get_list,
    resolve_payload,
)


# ---------------------------------------------------------------------------
# Estruturas auxiliares
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class TreeNode:
    """
    Representação normalizada de um nó da árvore orçamentária de Medição.
    """
    level: str
    name: str
    path: str
    parent_path: str | None
    raw: dict[str, Any] = field(default_factory=dict)
    children: list["TreeNode"] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "name": self.name,
            "path": self.path,
            "parent_path": self.parent_path,
            "raw": deepcopy(self.raw),
            "children": [child.to_dict() for child in self.children],
        }


# ---------------------------------------------------------------------------
# Helpers básicos
# ---------------------------------------------------------------------------

def normalize_level(value: Any) -> str | None:
    """
    Normaliza valores de nível como N1, N2, N3.
    """
    if value is None:
        return None

    text = str(value).strip().upper()
    if not text:
        return None

    if text.startswith("N") and text[1:].isdigit():
        return text

    return text


def normalize_name(value: Any) -> str | None:
    """
    Normaliza nome do nó.
    """
    if value is None:
        return None

    text = str(value).strip()
    return text or None


def build_node_path(parent_path: str | None, name: str | None) -> str:
    """
    Constrói path hierárquico estável para o nó.
    """
    safe_name = (name or "<sem_nome>").strip()
    return f"{parent_path}/{safe_name}" if parent_path else safe_name


def is_tree_node_like(value: Any) -> bool:
    """
    Heurística simples para identificar dict que parece nó da árvore de Medição.
    """
    return isinstance(value, Mapping) and (
        "nome" in value or "itens" in value or "subitens" in value
    )


# ---------------------------------------------------------------------------
# Raiz da árvore de Medição
# ---------------------------------------------------------------------------

def get_medicao_tree_roots(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> list[dict[str, Any]]:
    """
    Retorna a lista raiz de itens_orcamentarios da Medição.
    """
    payload = resolve_payload(doc_or_payload)
    return get_list(payload, "metadados.itens_orcamentarios")


# ---------------------------------------------------------------------------
# Iteração da árvore
# ---------------------------------------------------------------------------

def iter_tree_nodes(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> Iterator[TreeNode]:
    """
    Itera todos os nós da árvore orçamentária de Medição:
      - N1: itens_orcamentarios
      - N2: itens
      - N3: subitens
    """
    roots = get_medicao_tree_roots(doc_or_payload)

    for root in roots:
        if not isinstance(root, Mapping):
            continue
        yield from _iter_subtree(dict(root), parent_path=None)


def _iter_subtree(node: dict[str, Any], parent_path: str | None) -> Iterator[TreeNode]:
    name = normalize_name(node.get("nome"))
    level = normalize_level(node.get("nivel")) or infer_level_from_shape(node)
    path = build_node_path(parent_path, name)

    # Um nó bem-formado usa OU 'itens' (N1→N2) OU 'subitens' (N2→N3), nunca ambos.
    # Se vier mal-formado com os dois campos, priorizamos 'itens' para evitar duplicação.
    has_itens = bool(get_list(node, "itens"))
    has_subitens = bool(get_list(node, "subitens"))

    children: list[dict[str, Any]] = []
    if has_itens:
        for item in get_list(node, "itens"):
            if isinstance(item, Mapping):
                children.append(dict(item))
    elif has_subitens:
        for subitem in get_list(node, "subitens"):
            if isinstance(subitem, Mapping):
                children.append(dict(subitem))

    tree_node = TreeNode(
        level=level or "<sem_nivel>",
        name=name or "<sem_nome>",
        path=path,
        parent_path=parent_path,
        raw=deepcopy(node),
        children=[],
    )

    yield tree_node

    for child in children:
        yield from _iter_subtree(child, parent_path=path)


def infer_level_from_shape(node: Mapping[str, Any]) -> str | None:
    """
    Infere nível mínimo a partir da forma do nó quando 'nivel' vier ausente.
    """
    if "subitens" in node:
        return "N2"
    if "itens" in node:
        return "N1"
    return None


# ---------------------------------------------------------------------------
# Seleções por nível / path / nome
# ---------------------------------------------------------------------------

def get_nodes_by_level(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
    level: str,
) -> list[TreeNode]:
    wanted = normalize_level(level)
    if wanted is None:
        return []

    return [node for node in iter_tree_nodes(doc_or_payload) if node.level == wanted]


def get_first_node_by_path(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
    path: str,
) -> TreeNode | None:
    target = str(path).strip()
    if not target:
        return None

    for node in iter_tree_nodes(doc_or_payload):
        if node.path == target:
            return node
    return None


def get_nodes_by_name(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
    name: str,
    *,
    case_sensitive: bool = False,
) -> list[TreeNode]:
    target = (name or "").strip()
    if not target:
        return []

    if not case_sensitive:
        target = target.lower()

    matches: list[TreeNode] = []
    for node in iter_tree_nodes(doc_or_payload):
        current = node.name if case_sensitive else node.name.lower()
        if current == target:
            matches.append(node)

    return matches


def get_duplicate_names_by_level(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
    level: str | None = None,
) -> dict[str, list[str]]:
    """
    Retorna nomes repetidos por nível, no formato:
      { "N2": ["Item A", "Item B"], "N3": ["Subitem X"] }
    """
    buckets: dict[str, dict[str, int]] = {}

    for node in iter_tree_nodes(doc_or_payload):
        if level is not None and node.level != normalize_level(level):
            continue

        buckets.setdefault(node.level, {})
        buckets[node.level][node.name] = buckets[node.level].get(node.name, 0) + 1

    duplicates: dict[str, list[str]] = {}
    for node_level, counts in buckets.items():
        repeated = [name for name, count in counts.items() if count > 1]
        if repeated:
            duplicates[node_level] = sorted(repeated)

    return duplicates


# ---------------------------------------------------------------------------
# Relações pai-filho
# ---------------------------------------------------------------------------

def iter_children(node: TreeNode) -> Iterator[dict[str, Any]]:
    """
    Itera filhos crus do nó, respeitando 'itens' (N1→N2) e 'subitens' (N2→N3).
    Usa OU um OU outro — prioriza 'itens' se ambos existirem (nó mal-formado).
    """
    has_itens = bool(get_list(node.raw, "itens"))
    if has_itens:
        for item in get_list(node.raw, "itens"):
            if isinstance(item, Mapping):
                yield dict(item)
    else:
        for subitem in get_list(node.raw, "subitens"):
            if isinstance(subitem, Mapping):
                yield dict(subitem)


def get_child_count(node: TreeNode) -> int:
    count = 0
    for _ in iter_children(node):
        count += 1
    return count


def has_children(node: TreeNode) -> bool:
    return get_child_count(node) > 0


# ---------------------------------------------------------------------------
# Operações sobre ciclos
# ---------------------------------------------------------------------------

def get_node_cycles(node: TreeNode | Mapping[str, Any]) -> list[dict[str, Any]]:
    """
    Retorna os ciclos do nó.
    """
    raw = node.raw if isinstance(node, TreeNode) else node
    return [
        dict(cycle)
        for cycle in get_list(raw, "ciclos")
        if isinstance(cycle, Mapping)
    ]


def iter_node_cycles(node: TreeNode | Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    for cycle in get_node_cycles(node):
        yield cycle


def get_cycle_numbers(node: TreeNode | Mapping[str, Any]) -> list[Any]:
    return [cycle.get("numero") for cycle in get_node_cycles(node)]


def get_cycle_by_number(
    node: TreeNode | Mapping[str, Any],
    cycle_number: Any,
) -> dict[str, Any] | None:
    """
    Busca um ciclo pelo identificador 'numero'.
    """
    wanted = str(cycle_number).strip()

    for cycle in get_node_cycles(node):
        current = cycle.get("numero")
        if str(current).strip() == wanted:
            return cycle

    return None


# ---------------------------------------------------------------------------
# Operações numéricas por nó
# ---------------------------------------------------------------------------

def get_node_numeric(node: TreeNode | Mapping[str, Any], field_name: str) -> float | None:
    """
    Lê campo numérico simples do nó, como total_orcado.
    """
    raw = node.raw if isinstance(node, TreeNode) else node
    return coerce_float(raw.get(field_name))


def get_node_resumo_periodo_value(
    node: TreeNode | Mapping[str, Any],
    field_name: str,
) -> float | None:
    """
    Lê campo do resumo_periodo do nó.
    """
    raw = node.raw if isinstance(node, TreeNode) else node
    resumo = raw.get("resumo_periodo")
    if not isinstance(resumo, Mapping):
        return None
    return coerce_float(resumo.get(field_name))


def sum_cycle_field(node: TreeNode | Mapping[str, Any], field_name: str) -> float:
    """
    Soma um campo de todos os ciclos do nó.
    """
    values = [cycle.get(field_name) for cycle in get_node_cycles(node)]
    return safe_sum(values)


def _get_direct_children(raw: Mapping[str, Any]) -> list[Any]:
    """
    Retorna filhos diretos de um nó cru, priorizando 'itens' sobre 'subitens'
    (nunca os dois ao mesmo tempo para evitar dupla-contagem em nós mal-formados).
    """
    itens = get_list(raw, "itens")
    return itens if itens else get_list(raw, "subitens")


def sum_children_numeric(
    node: TreeNode | Mapping[str, Any],
    field_name: str,
) -> float:
    """
    Soma campo numérico simples nos filhos diretos.
    """
    raw = node.raw if isinstance(node, TreeNode) else node
    values = []
    for child in _get_direct_children(raw):
        if isinstance(child, Mapping):
            values.append(child.get(field_name))
    return safe_sum(values)


def sum_children_cycle_field(
    node: TreeNode | Mapping[str, Any],
    cycle_number: Any,
    field_name: str,
) -> float | None:
    """
    Soma um campo de ciclo nos filhos diretos para um número de ciclo específico.

    Retorna None se nenhum filho tiver o ciclo identificado (ciclo ausente na estrutura).
    Retorna a soma dos valores encontrados (ignorando filhos sem o ciclo ou com campo null).
    """
    raw = node.raw if isinstance(node, TreeNode) else node
    values: list[Any] = []
    found_cycle_in_any_child = False

    for child in _get_direct_children(raw):
        if not isinstance(child, Mapping):
            continue
        cycle = get_cycle_by_number(child, cycle_number)
        if cycle is not None:
            found_cycle_in_any_child = True
            values.append(cycle.get(field_name))

    return safe_sum(values) if found_cycle_in_any_child else None


def sum_children_resumo_periodo(
    node: TreeNode | Mapping[str, Any],
    field_name: str,
) -> float:
    """
    Soma campo do resumo_periodo nos filhos diretos.
    """
    raw = node.raw if isinstance(node, TreeNode) else node
    values = []
    for child in _get_direct_children(raw):
        if isinstance(child, Mapping):
            resumo = child.get("resumo_periodo")
            if isinstance(resumo, Mapping):
                values.append(resumo.get(field_name))
    return safe_sum(values)


# ---------------------------------------------------------------------------
# Flatten da árvore
# ---------------------------------------------------------------------------

def flatten_tree(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> list[dict[str, Any]]:
    """
    Flatten útil para notebook/debug:
      [
        {
          "path": "...",
          "level": "N2",
          "name": "...",
          "parent_path": "...",
          "total_orcado": ...,
          "resumo_orcado": ...,
          ...
        }
      ]
    """
    rows: list[dict[str, Any]] = []

    for node in iter_tree_nodes(doc_or_payload):
        rows.append(
            {
                "path": node.path,
                "parent_path": node.parent_path,
                "level": node.level,
                "name": node.name,
                "total_orcado": get_node_numeric(node, "total_orcado"),
                "resumo_orcado": get_node_resumo_periodo_value(node, "orcado"),
                "resumo_realizado": get_node_resumo_periodo_value(node, "realizado"),
                "resumo_delta": get_node_resumo_periodo_value(node, "delta"),
                "resumo_saldo_ano_seguinte": get_node_resumo_periodo_value(
                    node, "saldo_ano_seguinte"
                ),
                "child_count": get_child_count(node),
                "cycle_count": len(get_node_cycles(node)),
            }
        )

    return rows


# ---------------------------------------------------------------------------
# Agregações globais
# ---------------------------------------------------------------------------

def count_tree_nodes(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
    *,
    level: str | None = None,
) -> int:
    """
    Conta nós da árvore, opcionalmente filtrando por nível.
    """
    wanted = normalize_level(level) if level is not None else None
    count = 0

    for node in iter_tree_nodes(doc_or_payload):
        if wanted is not None and node.level != wanted:
            continue
        count += 1

    return count


def collect_tree_paths(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
    *,
    level: str | None = None,
) -> list[str]:
    """
    Coleta paths da árvore, opcionalmente filtrando por nível.
    """
    wanted = normalize_level(level) if level is not None else None
    paths: list[str] = []

    for node in iter_tree_nodes(doc_or_payload):
        if wanted is not None and node.level != wanted:
            continue
        paths.append(node.path)

    return paths