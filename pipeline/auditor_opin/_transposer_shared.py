# pipeline/auditor-opin/_transposer_shared.py
"""
Utilitários compartilhados pelos transposers especializados.

Contém constantes, logging, parsing de seções, carregamento de schema,
chamada à LLM com retry, parsing da resposta e lógica de merge.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any

from dataclasses import dataclass, field
from collections import defaultdict
from peersbrain.wrappers.openai import PeersBrainOpenAI


# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------

BASE_URL    = "https://azu-fd-ep-peershub-dev-fvgfatb6c6dufkhk.z01.azurefd.net/api/"
MODEL       = "gpt-4.1"
SCHEMAS_DIR = Path("schemas")

MAX_CHUNK_CHARS  = 25_000
MAX_OUTPUT_TOKENS = 16_384
CONTEXT_BUDGET   = 10_000
MAX_RETRIES      = 3
RETRY_BACKOFF    = 2.0

# ---------------------------------------------------------------------------
# Classes auxiliares
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SchemaLoadResult:
    """
    Resultado da resolução/carregamento de um schema.
    """
    process_key: str
    requested_schema_file: str | None
    effective_schema_file: str
    effective_schema_path: str
    used_legacy_fallback: bool

class SchemaLoadError(RuntimeError):
    """Erro controlado de resolução/carregamento de schema."""

class LLMStructuralValidationError(RuntimeError):
    """Erro de validação estrutural da resposta da LLM."""

class LLMOutputTruncatedError(RuntimeError):
    """Levantado quando a LLM encerra a resposta por limite de tokens (finish_reason='length')."""


@dataclass(frozen=True)
class LLMValidationResult:
    """
    Resultado da validação estrutural de uma resposta da LLM.
    """
    payload: dict
    warnings: list[str]

# ---------------------------------------------------------------------------
# Observabilidade compartilhada
# ---------------------------------------------------------------------------

@dataclass
class ObservabilityContext:
    """
    Contexto compartilhado de observabilidade para uma execução de transposição.
    """
    process_key: str
    process_label: str
    requested_schema_file: str | None = None
    effective_schema_file: str | None = None

    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    counters: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    attributes: dict[str, Any] = field(default_factory=dict)

    def inc(self, key: str, amount: int = 1) -> None:
        self.counters[key] += amount

    def set_attr(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def add_event(self, stage: str, message: str, **extra: Any) -> None:
        event = {"stage": stage, "message": message}
        if extra:
            event.update(extra)
        self.events.append(event)

    def warn(self, stage: str, message: str, log: bool = True, **extra: Any) -> None:
        full = f"{stage}: {message}"
        self.warnings.append(full)
        self.add_event(stage=stage, message=message, level="warning", **extra)
        self.inc("warnings_total")
        if log:
            logger.warning("%s | %s", stage, message)

    def error(self, stage: str, message: str, log: bool = True, **extra: Any) -> None:
        full = f"{stage}: {message}"
        self.errors.append(full)
        self.add_event(stage=stage, message=message, level="error", **extra)
        self.inc("errors_total")
        if log:
            logger.error("%s | %s", stage, message)

    def info_event(self, stage: str, message: str, log: bool = False, **extra: Any) -> None:
        self.add_event(stage=stage, message=message, level="info", **extra)
        if log:
            logger.info("%s | %s", stage, message)


def _build_observability_context(
    process_key: str,
    process_label: str,
    requested_schema_file: str | None = None,
) -> ObservabilityContext:
    return ObservabilityContext(
        process_key=process_key,
        process_label=process_label,
        requested_schema_file=requested_schema_file,
    )


def _obs_warn(
    obs: ObservabilityContext | None,
    stage: str,
    message: str,
    warning_sink: list[str] | None = None,
    **extra: Any,
) -> None:
    """
    Registra warning no contexto de observabilidade e opcionalmente replica
    no sink legado de warnings.
    """
    if obs is not None:
        obs.warn(stage=stage, message=message, **extra)
    elif warning_sink is not None:
        warning_sink.append(f"{stage}: {message}")
        logger.warning("%s | %s", stage, message)
    else:
        logger.warning("%s | %s", stage, message)


def _obs_error(
    obs: ObservabilityContext | None,
    stage: str,
    message: str,
    error_sink: list[str] | None = None,
    **extra: Any,
) -> None:
    """
    Registra erro no contexto de observabilidade e opcionalmente replica
    no sink legado de errors.
    """
    if obs is not None:
        obs.error(stage=stage, message=message, **extra)
    elif error_sink is not None:
        error_sink.append(f"{stage}: {message}")
        logger.error("%s | %s", stage, message)
    else:
        logger.error("%s | %s", stage, message)


def _obs_inc(
    obs: ObservabilityContext | None,
    key: str,
    amount: int = 1,
) -> None:
    if obs is not None:
        obs.inc(key, amount)


def _obs_attr(
    obs: ObservabilityContext | None,
    key: str,
    value: Any,
) -> None:
    if obs is not None:
        obs.set_attr(key, value)


def _obs_event(
    obs: ObservabilityContext | None,
    stage: str,
    message: str,
    **extra: Any,
) -> None:
    if obs is not None:
        obs.info_event(stage=stage, message=message, **extra)


def _observability_metadata(
    obs: ObservabilityContext | None,
    base_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Consolida metadados finais de observabilidade para o response.
    """
    metadata = dict(base_metadata or {})

    if obs is None:
        return metadata

    metadata.update({
        "observability": {
            "process_key": obs.process_key,
            "process_label": obs.process_label,
            "requested_schema_file": obs.requested_schema_file,
            "effective_schema_file": obs.effective_schema_file,
            "counters": dict(obs.counters),
            "events": list(obs.events),
        }
    })

    # espelha alguns atributos no topo por praticidade operacional
    metadata.update(obs.attributes)

    return metadata

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

_LOG_FILE = Path("logs/transposer.log")
_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.FileHandler(_LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)

logger = logging.getLogger("transposer")


# ---------------------------------------------------------------------------
# Chaves de controle internas
# ---------------------------------------------------------------------------

_INTERNAL_CONTROL_KEYS: frozenset[str] = frozenset({
    "_extraction_notes",
    "_nota",
    "_instrucoes_hierarquia",
    "_section_hints",
    "_section_threshold",
    "_section_field_map",
    "_field_hints",
    "exemplo",
    "descricao",
})


# ---------------------------------------------------------------------------
# Sanitização
# ---------------------------------------------------------------------------

def _sanitize(text: str) -> str:
    """Normaliza quebras de linha e remove caracteres nulos."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\x00", "")
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Parsing de seções
# ---------------------------------------------------------------------------

def _parse_sections(text: str) -> list[dict]:
    """Divide o MD em seções usando ## como fronteiras."""
    pattern = re.compile(r"^(#{1,3} .+)$", re.MULTILINE)
    matches = list(pattern.finditer(text))

    if not matches:
        return [{"name": "__body__", "content": text.strip(), "start": 0}]

    sections: list[dict] = []
    if matches[0].start() > 0:
        sections.append({
            "name":    "__prologo__",
            "content": text[: matches[0].start()].strip(),
            "start":   0,
        })

    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        sections.append({
            "name":    m.group(1).lstrip("#").strip(),
            "content": text[m.start(): end].strip(),
            "start":   m.start(),
        })

    return sections


# ---------------------------------------------------------------------------
# Schema I/O
# ---------------------------------------------------------------------------

def _parse_schema_file(path: Path) -> dict:
    """Lê arquivo JSON/JSONC de schema, ignorando linhas com comentários //."""
    raw = path.read_text(encoding="utf-8")
    lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("//")]
    return json.loads("\n".join(lines))


def _normalize_schema_file_name(schema_file: str | None) -> str | None:
    """
    Normaliza o nome do arquivo de schema.

    Regras:
      - None ou string vazia -> None
      - aceita apenas o NOME do arquivo, sem diretórios
      - aceita extensões .json e .jsonc
    """
    if schema_file is None:
        return None

    cleaned = schema_file.strip()
    if not cleaned:
        return None

    p = Path(cleaned)
    if p.name != cleaned:
        raise SchemaLoadError(
            f"schema_file inválido: '{schema_file}'. "
            "Informe apenas o nome do arquivo, sem path."
        )

    if p.suffix.lower() not in {".json", ".jsonc"}:
        raise SchemaLoadError(
            f"Extensão inválida para schema_file='{schema_file}'. "
            "Extensões aceitas: .json, .jsonc"
        )

    return cleaned


def _list_schema_candidates(process_dir: Path) -> list[Path]:
    """
    Lista candidatos de schema de forma determinística.
    """
    candidates = [
        *process_dir.glob("*.json"),
        *process_dir.glob("*.jsonc"),
    ]
    return sorted(candidates, key=lambda p: p.name.lower())


def _resolve_schema_path(
    process_key: str,
    schemas_dir: Path = SCHEMAS_DIR,
    schema_file: str | None = None,
    allow_legacy_fallback: bool = True,
) -> tuple[Path, SchemaLoadResult]:
    """
    Resolve o caminho do schema a ser carregado.

    Regras:
      - Se `schema_file` vier informado, ele é obrigatório e deve existir
      - Se `schema_file` não vier:
          * com allow_legacy_fallback=True -> usa o primeiro candidato disponível
          * com allow_legacy_fallback=False -> erro
    """
    process_dir = schemas_dir / process_key
    if not process_dir.is_dir():
        raise SchemaLoadError(
            f"Pasta de schema não encontrada para processo '{process_key}': "
            f"{process_dir.resolve()}"
        )

    normalized_schema_file = _normalize_schema_file_name(schema_file)

    if normalized_schema_file:
        candidate = process_dir / normalized_schema_file
        if not candidate.is_file():
            raise SchemaLoadError(
                f"Schema explícito não encontrado para processo '{process_key}': "
                f"{candidate.resolve()}"
            )

        load_result = SchemaLoadResult(
            process_key=process_key,
            requested_schema_file=normalized_schema_file,
            effective_schema_file=candidate.name,
            effective_schema_path=str(candidate.resolve()),
            used_legacy_fallback=False,
        )
        return candidate, load_result

    if not allow_legacy_fallback:
        raise SchemaLoadError(
            f"Nenhum schema_file informado para o processo '{process_key}', "
            "e o fallback legado está desabilitado."
        )

    candidates = _list_schema_candidates(process_dir)
    if not candidates:
        raise SchemaLoadError(
            f"Nenhum arquivo de schema (.json/.jsonc) encontrado em: {process_dir.resolve()}"
        )

    selected = candidates[0]
    logger.warning(
        "schema_file não informado para processo '%s' — usando fallback legado: %s",
        process_key,
        selected.name,
    )

    load_result = SchemaLoadResult(
        process_key=process_key,
        requested_schema_file=None,
        effective_schema_file=selected.name,
        effective_schema_path=str(selected.resolve()),
        used_legacy_fallback=True,
    )
    return selected, load_result


def _schema_load_metadata(schema: dict | None) -> dict[str, Any]:
    """
    Extrai metadados padronizados do schema carregado.
    """
    if not isinstance(schema, dict):
        return {
            "process_key": None,
            "requested_schema_file": None,
            "effective_schema_file": None,
            "effective_schema_path": None,
            "used_legacy_fallback": None,
        }

    return {
        "process_key": schema.get("_process_key"),
        "requested_schema_file": schema.get("_requested_schema_file"),
        "effective_schema_file": schema.get("_source_file"),
        "effective_schema_path": schema.get("_source_path"),
        "used_legacy_fallback": schema.get("_used_legacy_fallback"),
    }


def _load_schema(
    process_key: str,
    schemas_dir: Path = SCHEMAS_DIR,
    schema_file: str | None = None,
    allow_legacy_fallback: bool = True,
) -> dict | None:
    """
    Carrega um schema de `schemas/{process_key}/` com resolução robusta.

    Metadados adicionais injetados no dict retornado:
      - _source_file
      - _source_path
      - _requested_schema_file
      - _used_legacy_fallback
      - _process_key
    """
    try:
        selected_path, load_result = _resolve_schema_path(
            process_key=process_key,
            schemas_dir=schemas_dir,
            schema_file=schema_file,
            allow_legacy_fallback=allow_legacy_fallback,
        )

        schema = _parse_schema_file(selected_path)
        schema["_source_file"] = load_result.effective_schema_file
        schema["_source_path"] = load_result.effective_schema_path
        schema["_requested_schema_file"] = load_result.requested_schema_file
        schema["_used_legacy_fallback"] = load_result.used_legacy_fallback
        schema["_process_key"] = load_result.process_key

        logger.info(
            "Schema carregado | processo='%s' | arquivo='%s' | fallback=%s",
            load_result.process_key,
            load_result.effective_schema_file,
            "sim" if load_result.used_legacy_fallback else "não",
        )
        return schema

    except SchemaLoadError as exc:
        logger.error("Erro de schema | processo='%s' | %s", process_key, exc)
        return None

    except Exception as exc:
        logger.error(
            "Falha inesperada ao carregar schema | processo='%s' | %s",
            process_key,
            exc,
        )
        return None


# ---------------------------------------------------------------------------
# Limpeza de chaves de controle
# ---------------------------------------------------------------------------

def _strip_control_keys(obj: Any) -> Any:
    """Remove recursivamente todas as _INTERNAL_CONTROL_KEYS de dicts/lists."""
    if isinstance(obj, dict):
        return {
            k: _strip_control_keys(v)
            for k, v in obj.items()
            if k not in _INTERNAL_CONTROL_KEYS
        }
    if isinstance(obj, list):
        return [_strip_control_keys(item) for item in obj]
    return obj

# ---------------------------------------------------------------------------
# Conformidade final ao schema
# ---------------------------------------------------------------------------

_NON_OUTPUT_SCHEMA_KEYS: frozenset[str] = frozenset({
    "type",
    "properties",
    "items",
    "required",
    "title",
    "description",
    "descricao",
    "definitions",
    "$schema",
    "$id",
    "additionalProperties",
    "nullable",
    "default",
    "examples",
    "example",
    "exemplo",
})


def _is_output_field_name(key: str) -> bool:
    """
    Retorna True se a chave do schema representa um campo de saída.
    """
    return (
        isinstance(key, str)
        and not key.startswith("_")
        and key not in _NON_OUTPUT_SCHEMA_KEYS
        and key not in _INTERNAL_CONTROL_KEYS
    )


def _schema_output_fields(schema_node: Any) -> dict[str, Any]:
    """
    Extrai os campos de saída de um nó de schema.

    Suporta dois estilos:
      1. estilo customizado do projeto:
         {
           "metadados": {...},
           "meses": [...]
         }

      2. estilo JSON Schema simplificado:
         {
           "type": "object",
           "properties": {...}
         }
    """
    if not isinstance(schema_node, dict):
        return {}

    if schema_node.get("type") == "object":
        props = schema_node.get("properties")
        if isinstance(props, dict):
            return {
                k: v for k, v in props.items()
                if _is_output_field_name(k)
            }

        return {
            k: v for k, v in schema_node.items()
            if _is_output_field_name(k)
        }

    return {
        k: v for k, v in schema_node.items()
        if _is_output_field_name(k)
    }


def _conform_scalar_value(value: Any) -> Any:
    """
    Mantém valor escalar se presente; caso contrário retorna None.
    """
    return value if value is not None else None


def _conform_to_schema(value: Any, schema_node: Any) -> Any:
    """
    Conforma recursivamente `value` ao `schema_node`.

    Regras:
      - escalares ausentes -> None
      - arrays ausentes    -> []
      - objetos ausentes   -> objeto com todos os campos previstos no schema
      - campos desconhecidos no value são descartados
    """
    # 1. schema em forma de lista: ex. [{"nome": ..., "valor": ...}]
    if isinstance(schema_node, list):
        item_schema = schema_node[0] if schema_node else None
        if not isinstance(value, list):
            return []
        if item_schema is None:
            return value
        return [_conform_to_schema(item, item_schema) for item in value]

    # 2. schema em forma de dict
    if isinstance(schema_node, dict):
        # 2a. estilo JSON Schema com type explícito
        if "type" in schema_node:
            schema_type = schema_node.get("type")

            if schema_type == "array":
                items_schema = schema_node.get("items")
                if not isinstance(value, list):
                    return []
                if items_schema is None:
                    return value
                return [_conform_to_schema(item, items_schema) for item in value]

            if schema_type == "object":
                fields = _schema_output_fields(schema_node)
                value_dict = value if isinstance(value, dict) else {}
                return {
                    field_name: _conform_to_schema(value_dict.get(field_name), field_schema)
                    for field_name, field_schema in fields.items()
                }

            # tipo escalar explícito
            return _conform_scalar_value(value)

        # 2b. estilo customizado do projeto: dict de campos
        fields = _schema_output_fields(schema_node)
        if fields:
            value_dict = value if isinstance(value, dict) else {}
            return {
                field_name: _conform_to_schema(value_dict.get(field_name), field_schema)
                for field_name, field_schema in fields.items()
            }

        # dict sem estrutura reconhecível -> trata como escalar
        return _conform_scalar_value(value)

    # 3. schema não estruturado -> fallback escalar
    return _conform_scalar_value(value)


def _prepare_output_schema(schema: dict | None) -> dict:
    """
    Remove metadados e chaves de controle do schema antes da conformidade final.
    """
    if not isinstance(schema, dict):
        return {}

    cleaned = _strip_control_keys(schema)

    if not isinstance(cleaned, dict):
        return {}

    return {
        k: v
        for k, v in cleaned.items()
        if _is_output_field_name(k)
    }


def _finalize_payload_to_schema(
    payload: dict | None,
    schema: dict | None,
) -> dict:
    """
    Garante que o payload final obedeça estruturalmente ao schema:
      - inclui chaves ausentes
      - normaliza arrays/objetos/escalares
      - remove campos fora do schema
    """
    safe_payload = payload if isinstance(payload, dict) else {}
    output_schema = _prepare_output_schema(schema)
    return _conform_to_schema(safe_payload, output_schema)

# ---------------------------------------------------------------------------
# Validação estrutural pós-LLM
# ---------------------------------------------------------------------------

def _schema_node_kind(schema_node: Any) -> str:
    """
    Classifica o tipo estrutural esperado do schema_node:
      - object
      - array
      - scalar
    """
    if isinstance(schema_node, list):
        return "array"

    if isinstance(schema_node, dict):
        if schema_node.get("type") == "array":
            return "array"
        if schema_node.get("type") == "object":
            return "object"

        fields = _schema_output_fields(schema_node)
        if fields:
            return "object"

    return "scalar"


def _validate_against_schema_node(
    value: Any,
    schema_node: Any,
    path: str = "$",
) -> tuple[list[str], list[str]]:
    """
    Valida estruturalmente um valor contra um nó de schema.

    Retorna (warnings, errors).

    Política:
      - ausência/missing não é erro aqui (a conformidade final resolve)
      - incompatibilidade estrutural forte é erro
      - normalizações recuperáveis geram warning
    """
    warnings: list[str] = []
    errors: list[str] = []

    expected_kind = _schema_node_kind(schema_node)

    if expected_kind == "array":
        # schema em lista
        if isinstance(schema_node, list):
            item_schema = schema_node[0] if schema_node else None
        else:
            item_schema = schema_node.get("items") if isinstance(schema_node, dict) else None

        if value is None:
            warnings.append(f"{path}: array ausente/null; será normalizado para [].")
            return warnings, errors

        if not isinstance(value, list):
            errors.append(
                f"{path}: esperado array, recebido {type(value).__name__}."
            )
            return warnings, errors

        if item_schema is not None:
            for idx, item in enumerate(value):
                w, e = _validate_against_schema_node(item, item_schema, f"{path}[{idx}]")
                warnings.extend(w)
                errors.extend(e)

        return warnings, errors

    if expected_kind == "object":
        fields = _schema_output_fields(schema_node) if isinstance(schema_node, dict) else {}

        if value is None:
            warnings.append(f"{path}: objeto ausente/null; será normalizado.")
            return warnings, errors

        if not isinstance(value, dict):
            errors.append(
                f"{path}: esperado objeto, recebido {type(value).__name__}."
            )
            return warnings, errors

        expected_fields = set(fields.keys())
        received_fields = set(value.keys())

        unexpected = sorted(received_fields - expected_fields)
        if unexpected:
            warnings.append(
                f"{path}: campos inesperados serão descartados: {unexpected}"
            )

        for field_name, field_schema in fields.items():
            if field_name in value:
                w, e = _validate_against_schema_node(
                    value[field_name],
                    field_schema,
                    f"{path}.{field_name}",
                )
                warnings.extend(w)
                errors.extend(e)

        return warnings, errors

    # scalar
    if isinstance(value, (dict, list)):
        errors.append(
            f"{path}: esperado valor escalar, recebido {type(value).__name__}."
        )
    return warnings, errors

def _parse_validate_and_conform_llm_response(
    raw: str,
    expected_schema: dict,
    label: str,
    required_top_level_keys: list[str] | None = None,
) -> LLMValidationResult:
    """
    Executa a cadeia:
      1. parse do JSON bruto retornado pela LLM
      2. validação estrutural contra o schema esperado
      3. conformidade local ao schema (preenche ausências, remove extras)

    Regras:
      - Se faltar uma chave top-level explicitamente exigida -> erro
      - Se houver incompatibilidade estrutural forte -> erro
      - Campos extras e nulls recuperáveis -> warning
    """
    parsed = _parse_llm_response(raw)

    if not isinstance(parsed, dict):
        raise LLMStructuralValidationError(
            f"{label}: resposta da LLM não é objeto JSON no topo."
        )

    expected_output_schema = _prepare_output_schema(expected_schema)
    expected_top_level_keys = set(expected_output_schema.keys())
    received_top_level_keys = set(parsed.keys())

    warnings: list[str] = []
    errors: list[str] = []

    if required_top_level_keys:
        missing_required_top = [
            key for key in required_top_level_keys
            if key not in received_top_level_keys
        ]
        if missing_required_top:
            errors.append(
                f"{label}: chave(s) top-level obrigatória(s) ausente(s): {missing_required_top}"
            )

    unexpected_top = sorted(received_top_level_keys - expected_top_level_keys)
    if unexpected_top:
        warnings.append(
            f"{label}: chave(s) top-level inesperada(s) serão descartadas: {unexpected_top}"
        )

    for key, field_schema in expected_output_schema.items():
        if key in parsed:
            w, e = _validate_against_schema_node(
                parsed[key],
                field_schema,
                path=f"$.{key}",
            )
            warnings.extend(w)
            errors.extend(e)

    if errors:
        raise LLMStructuralValidationError(" | ".join(errors))

    conformed = _finalize_payload_to_schema(parsed, expected_schema)

    return LLMValidationResult(
        payload=conformed,
        warnings=warnings,
    )

def _collect_extraction_notes(node: Any) -> list[str]:
    """Coleta recursivamente todos os valores de _extraction_notes no schema."""
    notes: list[str] = []
    if isinstance(node, dict):
        if "_extraction_notes" in node and isinstance(node["_extraction_notes"], str):
            notes.append(node["_extraction_notes"])
        for v in node.values():
            notes.extend(_collect_extraction_notes(v))
    elif isinstance(node, list):
        for item in node:
            notes.extend(_collect_extraction_notes(item))
    return notes


# ---------------------------------------------------------------------------
# System prompt de extração (preservado do json_builder.py original)
# ---------------------------------------------------------------------------

_EXTRACTION_SYSTEM = """\
Você é um extrator de dados financeiros. Sua única função é ler o conteúdo \
de uma planilha (fornecida em Markdown) e preencher um JSON seguindo \
exatamente o schema e o exemplo fornecidos.

REGRAS GERAIS:
- Retorne EXCLUSIVAMENTE um JSON válido — sem markdown, sem texto fora do JSON
- Preencha APENAS com dados da seção indicada em [SEÇÕES NESTE TRECHO]
- Ignore completamente dados de outras seções que possam aparecer no contexto
- Campos ausentes no documento devem receber null (nunca omita a chave)
- Arrays vazios são permitidos quando não há itens para extrair no trecho atual
- Valores #REF! devem ser registrados como null
- Preserve todos os valores numéricos com precisão (não arredonde)
- Strings por extenso (ex: valores monetários escritos) devem ser copiadas literalmente

REGRAS PARA TRECHOS PARCIAIS (quando o conteúdo é parte de uma seção maior):
- Cada chamada é INDEPENDENTE. Extraia TODOS os participantes/registros \
visíveis nas linhas da tabela DESTE trecho, mesmo que o trecho comece no \
meio de uma tabela (com cabeçalho injetado). Nunca omita registros com a \
suposição de que já foram capturados em outro trecho — você não tem acesso \
a outros trechos e deve extrair 100% do que está visível aqui.
- Se o trecho começa com "## Nome da Seção" + cabeçalho de tabela + linhas \
de dados, o array deve conter EXATAMENTE os registros dessas linhas.

REGRAS DE NULIDADE (importantes para ciclos/períodos futuros):
- Ciclos ou períodos futuros sem dados preenchidos na planilha (valores zerados \
ou células vazias que representam o que ainda não ocorreu) devem receber null, \
nunca 0. Use 0 apenas quando o valor real registrado na planilha for zero \
(ex: contingência zerada intencionalmente no período).
- Quando o schema indicar instrução específica de nulidade, ela prevalece.

REGRAS TEMPORAIS (para campos de competência/período vigente):
- Campos como "mes_vigente", "competencia" ou similares devem refletir o \
período MAIS RECENTE presente no documento — não o primeiro. Se o documento \
acumula abas de JAN a MAR, o mês vigente é MAR e a competência é o mês/ano \
de MAR. Siga as instruções do schema se elas diferirem desta regra geral.
"""


# ---------------------------------------------------------------------------
# Prompt de extração
# ---------------------------------------------------------------------------

def _build_extraction_prompt(
    text:                 str,
    schema:               dict,
    exemplo:              dict,
    section_hint:         str = "",
    special_instructions: str = "",
) -> str:
    hint_block = (
        f"[SEÇÕES NESTE TRECHO: {section_hint}]\n\n" if section_hint else ""
    )
    instructions_block = (
        f"{special_instructions}\n\n" if special_instructions else ""
    )
    return (
        f"{hint_block}"
        f"{instructions_block}"
        f"## Conteúdo da planilha (Markdown)\n\n{text}\n\n"
        f"---\n\n"
        f"## Schema esperado\n\n```json\n{json.dumps(schema, ensure_ascii=False, indent=2)}\n```\n\n"
        f"## Exemplo de saída\n\n```json\n{json.dumps(exemplo, ensure_ascii=False, indent=2)}\n```\n\n"
        f"Preencha o JSON com os dados do documento acima."
    )


# ---------------------------------------------------------------------------
# Chamada à LLM com retry
# ---------------------------------------------------------------------------

def _call_llm(
    client:        PeersBrainOpenAI,
    model:         str,
    system:        str,
    user:          str,
    label:         str,
    max_retries:   int        = MAX_RETRIES,
    retry_backoff: float      = RETRY_BACKOFF,
    max_tokens:    int | None = MAX_OUTPUT_TOKENS,
) -> str:
    import openai

    messages = [
        {"role": "system", "content": system},
        {"role": "user",   "content": user},
    ]

    last_exc: Exception | None = None
    backoff = retry_backoff

    for attempt in range(1, max_retries + 1):
        try:
            response = client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
            )
            finish  = response.choices[0].finish_reason
            in_tok  = response.usage.prompt_tokens  if response.usage else 0
            out_tok = response.usage.completion_tokens if response.usage else 0

            logger.info(
                "LLM | '%s' | entrada: %d | saída: %d | stop: %s",
                label, in_tok, out_tok, finish,
            )
            if finish == "length":
                raise LLMOutputTruncatedError(
                    f"'{label}' — resposta truncada pelo modelo "
                    f"(saída: {out_tok} tokens, max_tokens={max_tokens}). "
                    "Reduza o tamanho do chunk ou aumente max_tokens."
                )

            return response.choices[0].message.content or ""

        except openai.RateLimitError as exc:
            logger.warning(
                "Rate limit | '%s' | tentativa %d/%d | %.1fs",
                label, attempt, max_retries, backoff,
            )
            time.sleep(backoff)
            backoff *= 2
            last_exc = exc

        except openai.APIStatusError as exc:
            if exc.status_code >= 500:
                logger.warning(
                    "Erro servidor %d | '%s' | tentativa %d/%d",
                    exc.status_code, label, attempt, max_retries,
                )
                time.sleep(backoff)
                backoff *= 2
                last_exc = exc
            else:
                raise

        except openai.APIConnectionError as exc:
            logger.warning(
                "Falha de conexão | '%s' | tentativa %d/%d",
                label, attempt, max_retries,
            )
            time.sleep(backoff)
            backoff *= 2
            last_exc = exc

    raise RuntimeError(
        f"'{label}' — falha após {max_retries} tentativas | {last_exc}"
    )


def _parse_llm_response(raw: str) -> dict:
    """Remove cercas de markdown e faz parse do JSON da resposta da LLM."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1]
    if cleaned.endswith("```"):
        cleaned = cleaned.rsplit("```", 1)[0]
    return json.loads(cleaned.strip())


# ---------------------------------------------------------------------------
# Merge guiado pelo schema
# ---------------------------------------------------------------------------

def _guess_dedup_key(item_def: dict) -> str | None:
    """Infere a chave de deduplicação mais provável para itens de um array."""
    if not isinstance(item_def, dict):
        return None
    candidates = ["mes", "numero", "nome", "id", "codigo", "identificador"]
    for c in candidates:
        if c in item_def:
            return c
    for key, val in item_def.items():
        if isinstance(val, dict) and val.get("type") == "string":
            return key
    return None


def _infer_merge_strategy(schema_node: dict | list) -> dict:
    """Infere estratégia de merge (array/object/scalar) a partir do schema."""
    if isinstance(schema_node, list):
        item_def = schema_node[0] if schema_node else {}
        return {
            "strategy":      "array",
            "dedup_key":     _guess_dedup_key(item_def),
            "item_strategy": _infer_merge_strategy(item_def),
        }

    if not isinstance(schema_node, dict):
        return {"strategy": "scalar"}

    if "type" in schema_node:
        t = schema_node["type"]
        if t == "array":
            items_def = schema_node.get("items", {})
            return {
                "strategy":      "array",
                "dedup_key":     _guess_dedup_key(items_def),
                "item_strategy": _infer_merge_strategy(items_def),
            }
        if t == "object":
            fields = {}
            for key, val in schema_node.items():
                if key in _INTERNAL_CONTROL_KEYS or key in ("type", "descricao"):
                    continue
                fields[key] = _infer_merge_strategy(val)
            return {"strategy": "object", "fields": fields}
        return {"strategy": "scalar"}

    fields = {}
    for key, val in schema_node.items():
        if key in _INTERNAL_CONTROL_KEYS or key == "descricao":
            continue
        fields[key] = _infer_merge_strategy(val)

    return {"strategy": "object", "fields": fields}


def _deep_merge_into(existing: dict, incoming: dict, item_strategy: dict | None) -> None:
    """Merge recursivo de `incoming` em `existing` guiado por `item_strategy`."""
    if not item_strategy:
        for k, v in incoming.items():
            if existing.get(k) is None and v is not None:
                existing[k] = v
        return

    fields = item_strategy.get("fields", {})

    for k, v in incoming.items():
        field_strat = fields.get(k, {"strategy": "scalar"})
        s = field_strat.get("strategy", "scalar")

        if s == "scalar":
            if existing.get(k) is None and v is not None:
                existing[k] = v

        elif s == "array":
            ex_v = existing.get(k)
            if isinstance(v, list) and v:
                if isinstance(ex_v, list):
                    existing[k] = _merge_arrays(
                        [ex_v, v],
                        dedup_key=field_strat.get("dedup_key"),
                        item_strategy=field_strat.get("item_strategy"),
                    )
                else:
                    existing[k] = v

        elif s == "object":
            ex_v = existing.get(k)
            if isinstance(v, dict) and v:
                if isinstance(ex_v, dict):
                    _deep_merge_into(ex_v, v, field_strat)
                else:
                    existing[k] = v


def _merge_arrays(
    lists:         list[list],
    dedup_key:     str | None,
    item_strategy: dict | None = None,
) -> list:
    """Concatena e deduplica listas de múltiplos chunks pelo dedup_key."""
    combined: list = []
    for lst in lists:
        combined.extend(lst)

    if not dedup_key:
        return combined

    seen: dict = {}
    for item in combined:
        if not isinstance(item, dict):
            continue
        key_val = item.get(dedup_key)
        if key_val is None:
            seen[f"__no_key_{len(seen)}"] = item
        elif key_val not in seen:
            seen[key_val] = dict(item)
        else:
            _deep_merge_into(seen[key_val], item, item_strategy)

    return list(seen.values())


def _merge_results(results: list[dict], strategy: dict) -> dict:
    """Mescla lista de resultados parciais usando a estratégia inferida do schema."""
    if not results:
        return {}

    merged: dict = {}
    fields = strategy.get("fields", {})

    for field, field_strategy in fields.items():
        values = [r.get(field) for r in results]
        s = field_strategy.get("strategy", "scalar")

        if s == "scalar":
            merged[field] = next((v for v in values if v is not None), None)

        elif s == "array":
            merged[field] = _merge_arrays(
                lists=[v for v in values if isinstance(v, list)],
                dedup_key=field_strategy.get("dedup_key"),
                item_strategy=field_strategy.get("item_strategy"),
            )

        elif s == "object":
            sub_results = [v for v in values if isinstance(v, dict)]
            merged[field] = (
                _merge_results(sub_results, field_strategy) if sub_results else None
            )

    return merged
