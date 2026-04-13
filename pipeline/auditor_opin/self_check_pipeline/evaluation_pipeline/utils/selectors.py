# pipeline/evaluations_opin/utils/selectors.py
from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Iterable, Iterator, Mapping, Sequence

from pipeline.auditor_opin.self_check_pipeline.evaluation_pipeline.evaluation_contracts import ProcessDocument
from pipeline.auditor_opin.self_check_pipeline.evaluation_pipeline.utils.math_checks import coerce_float


# ---------------------------------------------------------------------------
# Regex de path
# ---------------------------------------------------------------------------

_PATH_INDEX_RE = re.compile(r"([^[\]]+)|\[(\d+)\]")


# ---------------------------------------------------------------------------
# Resolução de raiz
# ---------------------------------------------------------------------------

def resolve_payload(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> dict[str, Any]:
    """
    Resolve o payload raiz, aceitando:
      - ProcessDocument (ou qualquer objeto com .payload dict — robusto a reloads)
      - dict/mapping bruto
    """
    # Duck-type check first: handles post-reload instances where isinstance fails
    payload_attr = getattr(doc_or_payload, "payload", None)
    if payload_attr is not None and isinstance(payload_attr, dict):
        return payload_attr

    if isinstance(doc_or_payload, Mapping):
        return dict(doc_or_payload)

    raise TypeError("doc_or_payload deve ser ProcessDocument ou Mapping/dict.")


def resolve_process_key(doc_or_payload: ProcessDocument | Mapping[str, Any], default: str | None = None) -> str | None:
    """
    Resolve o process_key quando disponível.
    """
    # Duck-type check first: handles post-reload instances where isinstance fails
    pk_attr = getattr(doc_or_payload, "process_key", None)
    if pk_attr is not None:
        return str(pk_attr).strip().lower()

    if isinstance(doc_or_payload, Mapping):
        value = doc_or_payload.get("process_key", default)
        return str(value).strip().lower() if value is not None else None

    return default


# ---------------------------------------------------------------------------
# Normalização de path
# ---------------------------------------------------------------------------

def normalize_path(path: str | None) -> list[str | int]:
    """
    Normaliza um path do tipo:
      - "metadados.resumo_periodo.delta"
      - "meses[0].participantes[2].nota_fiscal.valor_final"

    Retorno:
      ["metadados", "resumo_periodo", "delta"]
      ["meses", 0, "participantes", 2, "nota_fiscal", "valor_final"]
    """
    if path is None:
        return []

    if not isinstance(path, str):
        raise TypeError("path deve ser string ou None.")

    path = path.strip()
    if not path:
        return []

    tokens: list[str | int] = []

    for segment in path.split("."):
        segment = segment.strip()
        if not segment:
            continue

        matches = _PATH_INDEX_RE.findall(segment)
        for key_token, index_token in matches:
            if key_token:
                tokens.append(key_token)
            elif index_token:
                tokens.append(int(index_token))

    return tokens


# ---------------------------------------------------------------------------
# Navegação genérica
# ---------------------------------------------------------------------------

def has_path(data: Any, path: str | None) -> bool:
    """
    Retorna True se o path existir navegavelmente.
    """
    marker = object()
    return get_nested(data, path, default=marker) is not marker


def get_nested(data: Any, path: str | None, default: Any = None) -> Any:
    """
    Navega em estruturas aninhadas usando path normalizado.

    Exemplos:
      get_nested(payload, "metadados.resumo_periodo.delta")
      get_nested(payload, "meses[0].participantes[3].nome")
    """
    if path is None or path == "":
        return data

    tokens = normalize_path(path)
    current = data

    for token in tokens:
        if isinstance(token, str):
            if isinstance(current, Mapping) and token in current:
                current = current[token]
            else:
                return default

        elif isinstance(token, int):
            if isinstance(current, Sequence) and not isinstance(current, (str, bytes)):
                if 0 <= token < len(current):
                    current = current[token]
                else:
                    return default
            else:
                return default

        else:
            return default

    return current


def require_nested(data: Any, path: str) -> Any:
    """
    Igual a get_nested, mas lança KeyError/IndexError lógico quando o path não existe.
    """
    marker = object()
    value = get_nested(data, path, default=marker)
    if value is marker:
        raise KeyError(f"Path obrigatório não encontrado: {path}")
    return value


# ---------------------------------------------------------------------------
# Seletores tipados
# ---------------------------------------------------------------------------

def get_dict(data: Any, path: str | None = None, default: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Retorna um dict no path informado. Se não for dict, devolve default.
    """
    value = get_nested(data, path) if path not in (None, "") else data
    if isinstance(value, Mapping):
        return dict(value)
    return {} if default is None else default


def get_list(data: Any, path: str | None = None, default: list[Any] | None = None) -> list[Any]:
    """
    Retorna uma list no path informado. Se não for list, devolve default.
    """
    value = get_nested(data, path) if path not in (None, "") else data
    if isinstance(value, list):
        return value
    return [] if default is None else default


def get_str(data: Any, path: str | None = None, default: str | None = None, strip: bool = True) -> str | None:
    """
    Retorna string no path informado. Se não existir ou vier inválido, devolve default.
    """
    value = get_nested(data, path) if path not in (None, "") else data

    if value is None:
        return default

    if not isinstance(value, str):
        value = str(value)

    return value.strip() if strip else value


def get_number(data: Any, path: str | None = None, default: float | None = None) -> float | None:
    """
    Retorna número coercível para float no path informado.
    """
    value = get_nested(data, path) if path not in (None, "") else data
    coerced = coerce_float(value)
    return default if coerced is None else coerced


def get_bool(data: Any, path: str | None = None, default: bool | None = None) -> bool | None:
    """
    Retorna booleano com coerção simples.
    """
    value = get_nested(data, path) if path not in (None, "") else data

    if isinstance(value, bool):
        return value

    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "sim", "yes"}:
            return True
        if normalized in {"false", "0", "nao", "não", "no"}:
            return False

    if isinstance(value, (int, float)):
        return bool(value)

    return default


# ---------------------------------------------------------------------------
# Iteradores seguros
# ---------------------------------------------------------------------------

def iter_list(data: Any, path: str | None = None) -> Iterator[Any]:
    """
    Itera sobre uma lista no path informado, sem quebrar se não existir.
    """
    for item in get_list(data, path):
        yield item


def enumerate_list(data: Any, path: str | None = None, start: int = 0) -> Iterator[tuple[int, Any]]:
    """
    Igual a iter_list, mas com índice.
    """
    for idx, item in enumerate(get_list(data, path), start=start):
        yield idx, item


def iter_dict_items(data: Any, path: str | None = None) -> Iterator[tuple[str, Any]]:
    """
    Itera itens de um dict no path informado, sem quebrar se não existir.
    """
    for key, value in get_dict(data, path).items():
        yield key, value


# ---------------------------------------------------------------------------
# Helpers de seleção de blocos específicos
# ---------------------------------------------------------------------------

def get_metadados(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> dict[str, Any]:
    return get_dict(resolve_payload(doc_or_payload), "metadados")


def get_medicao_ciclos(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> list[dict[str, Any]]:
    return get_list(resolve_payload(doc_or_payload), "metadados.ciclos")


def get_medicao_itens_orcamentarios(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> list[dict[str, Any]]:
    return get_list(resolve_payload(doc_or_payload), "metadados.itens_orcamentarios")


def get_rateio_quantum(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> dict[str, Any]:
    return get_dict(resolve_payload(doc_or_payload), "quantum")


def get_rateio_meses(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> list[dict[str, Any]]:
    return get_list(resolve_payload(doc_or_payload), "meses")


def get_rateio_oidf(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> dict[str, Any]:
    return get_dict(resolve_payload(doc_or_payload), "rateio_oidf")


def get_rateio_resumo(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> dict[str, Any]:
    return get_dict(resolve_payload(doc_or_payload), "resumo")


def iter_rateio_participantes(doc_or_payload: ProcessDocument | Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """
    Itera por todos os participantes de todos os meses do payload de rateio.
    """
    payload = resolve_payload(doc_or_payload)
    for mes in get_list(payload, "meses"):
        if not isinstance(mes, Mapping):
            continue
        for participante in get_list(mes, "participantes"):
            if isinstance(participante, Mapping):
                yield dict(participante)


def iter_rateio_mes_participantes(
    doc_or_payload: ProcessDocument | Mapping[str, Any],
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """
    Itera pares (mes, participante) para facilitar checks mensais.
    """
    payload = resolve_payload(doc_or_payload)
    for mes in get_list(payload, "meses"):
        if not isinstance(mes, Mapping):
            continue
        mes_dict = dict(mes)
        for participante in get_list(mes_dict, "participantes"):
            if isinstance(participante, Mapping):
                yield mes_dict, dict(participante)


# ---------------------------------------------------------------------------
# Helpers de inspeção / flatten leve
# ---------------------------------------------------------------------------

def flatten_paths(
    data: Any,
    prefix: str = "",
    max_depth: int | None = None,
) -> dict[str, Any]:
    """
    Gera um flatten leve de paths -> valor.

    Útil para debug em notebook.
    """
    result: dict[str, Any] = {}

    def _walk(current: Any, current_prefix: str, depth: int) -> None:
        if max_depth is not None and depth > max_depth:
            result[current_prefix] = current
            return

        if isinstance(current, Mapping):
            if not current and current_prefix:
                result[current_prefix] = {}
            for key, value in current.items():
                next_prefix = f"{current_prefix}.{key}" if current_prefix else str(key)
                _walk(value, next_prefix, depth + 1)
            return

        if isinstance(current, list):
            if not current and current_prefix:
                result[current_prefix] = []
            for idx, value in enumerate(current):
                next_prefix = f"{current_prefix}[{idx}]" if current_prefix else f"[{idx}]"
                _walk(value, next_prefix, depth + 1)
            return

        result[current_prefix] = current

    _walk(data, prefix, depth=0)
    return result


def clone_selected(data: Any, paths: Iterable[str]) -> dict[str, Any]:
    """
    Extrai um subconjunto de paths em formato achatado.

    Exemplo de uso em notebook:
      clone_selected(payload, [
          "metadados.titulo",
          "metadados.resumo_periodo.delta",
          "meses[0].totais.total_nf",
      ])
    """
    selected: dict[str, Any] = {}
    for path in paths:
        selected[path] = deepcopy(get_nested(data, path))
    return selected