# pipeline/auditor-opin/data_transposer_rateio.py
"""
Transposer especializado para o processo de Rateio.

Estratégia de chunking por tipo de seção:
  - QUANTUM      : 1 chamada LLM → schema `quantum`
  - Rateio OIDF  : 1 chamada LLM → schema `rateio_oidf`
  - Abas mensais : N chamadas LLM (sub-blocos de ~25k chars com cabeçalho
                   re-injetado) → schema `meses`.
                   O contexto QUANTUM é injetado como header em cada chamada.
  - Metadados    : 1 chamada LLM na última aba mensal → schema `metadados`
  - Resumo       : 1 chamada LLM se presente → schema `resumo`

Merge final: arrays de `meses` deduplicados por `mes`, participantes por `nome`.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from peersbrain.wrappers.openai import PeersBrainOpenAI
from .pipeline_contracts import TransposeResponse
import json
import unicodedata
from typing import Any

from ._transposer_shared import (
    BASE_URL,
    CONTEXT_BUDGET,
    MAX_CHUNK_CHARS,
    MAX_OUTPUT_TOKENS,
    MAX_RETRIES,
    MODEL,
    SCHEMAS_DIR,
    LLMOutputTruncatedError,
    LLMStructuralValidationError,
    ObservabilityContext,
    _EXTRACTION_SYSTEM,
    _build_extraction_prompt,
    _call_llm,
    _collect_extraction_notes,
    _finalize_payload_to_schema,
    _infer_merge_strategy,
    _load_schema,
    _merge_results,
    _obs_attr,
    _obs_error,
    _obs_event,
    _obs_inc,
    _obs_warn,
    _observability_metadata,
    _build_observability_context,
    _parse_sections,
    _parse_validate_and_conform_llm_response,
    _sanitize,
    _schema_load_metadata,
    _strip_control_keys,
    logger,
)

# ---------------------------------------------------------------------------
# Log específico do transposer de rateio
# ---------------------------------------------------------------------------

_LOG_FILE = Path("logs/transposer_rateio.log")
_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

_rat_handler = logging.FileHandler(_LOG_FILE, encoding="utf-8")
_rat_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
)
logger.addHandler(_rat_handler)

# ---------------------------------------------------------------------------
# Helper interno para resposta padronizada
# ---------------------------------------------------------------------------

def _build_response(
    *,
    success: bool,
    schema_file: str,
    data: dict | None,
    warnings: list[str] | None = None,
    errors: list[str] | None = None,
    metadata: dict | None = None,
) -> TransposeResponse:
    return TransposeResponse(
        success=success,
        process_key="rateio",
        process_label="Rateio",
        schema_file=schema_file,
        data=data,
        warnings=warnings or [],
        errors=errors or [],
        metadata=metadata or {},
    )

# ---------------------------------------------------------------------------
# Detecção de seções mensais
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Detecção e ordenação semântica de seções mensais
# ---------------------------------------------------------------------------

_MONTH_TOKEN_MAP = {
    "JAN": 1, "JANEIRO": 1, "JANUARY": 1,
    "FEV": 2, "FEVEREIRO": 2, "FEB": 2, "FEBRUARY": 2,
    "MAR": 3, "MARCO": 3, "MARCOO": 3, "MARCH": 3,
    "ABR": 4, "ABRIL": 4, "APR": 4, "APRIL": 4,
    "MAI": 5, "MAIO": 5, "MAY": 5,
    "JUN": 6, "JUNHO": 6, "JUNE": 6,
    "JUL": 7, "JULHO": 7, "JULY": 7,
    "AGO": 8, "AGOSTO": 8, "AUG": 8, "AUGUST": 8,
    "SET": 9, "SETEMBRO": 9, "SEP": 9, "SEPTEMBER": 9,
    "OUT": 10, "OUTUBRO": 10, "OCT": 10, "OCTOBER": 10,
    "NOV": 11, "NOVEMBRO": 11, "NOVEMBER": 11,
    "DEZ": 12, "DEZEMBRO": 12, "DEC": 12, "DECEMBER": 12,
}


def _normalize_text_token(text: str) -> str:
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKD", text)
    normalized = normalized.encode("ascii", "ignore").decode("ascii")
    normalized = normalized.upper()
    normalized = re.sub(r"[^A-Z0-9/\- ]+", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized


def _normalize_year_token(token: str | None) -> int | None:
    if not token:
        return None
    try:
        year = int(token)
    except ValueError:
        return None

    if year < 100:
        year = 2000 + year

    return year if 2000 <= year <= 2100 else None


def _extract_single_year_from_content(content: str) -> int | None:
    """
    Só usa ano do conteúdo quando houver exatamente um ano distinto
    nas primeiras linhas, para evitar inferência ambígua.
    """
    head = "\n".join((content or "").splitlines()[:20])
    years = sorted({int(y) for y in re.findall(r"\b20\d{2}\b", head)})
    return years[0] if len(years) == 1 else None


def _parse_month_identity(
    name: str,
    content: str = "",
    fallback_order: int = 0,
) -> dict[str, Any] | None:
    """
    Tenta interpretar a identidade temporal de uma seção mensal.

    Formatos aceitos, por exemplo:
      - 01 JAN
      - 1 JAN
      - JAN
      - JAN 2026
      - JAN/26
      - 01/2026
      - 2026-01
      - JANEIRO 2026
    """
    raw = name or ""
    norm = _normalize_text_token(raw)

    month: int | None = None
    year: int | None = None
    matched_by: str | None = None

    m = re.match(r"^(\d{1,2})\s+([A-Z]+)(?:\s+(\d{2,4}))?$", norm)
    if m and m.group(2) in _MONTH_TOKEN_MAP:
        month = _MONTH_TOKEN_MAP[m.group(2)]
        year = _normalize_year_token(m.group(3))
        matched_by = "index_month"

    if month is None:
        m = re.match(r"^([A-Z]+)(?:\s+|/)?(\d{2,4})?$", norm)
        if m and m.group(1) in _MONTH_TOKEN_MAP:
            month = _MONTH_TOKEN_MAP[m.group(1)]
            year = _normalize_year_token(m.group(2))
            matched_by = "month_name"

    if month is None:
        m = re.match(r"^(\d{1,2})/(\d{2,4})$", norm)
        if m:
            mo = int(m.group(1))
            if 1 <= mo <= 12:
                month = mo
                year = _normalize_year_token(m.group(2))
                matched_by = "month_slash_year"

    if month is None:
        m = re.match(r"^(\d{4})[-/](\d{1,2})$", norm)
        if m:
            yr = int(m.group(1))
            mo = int(m.group(2))
            if 2000 <= yr <= 2100 and 1 <= mo <= 12:
                year = yr
                month = mo
                matched_by = "year_month"

    if month is None:
        return None

    if year is None:
        year = _extract_single_year_from_content(content)

    return {
        "raw_name": raw,
        "normalized_name": norm,
        "month": month,
        "year": year,
        "matched_by": matched_by,
        "fallback_order": fallback_order,
    }


def _is_monthly_section(name: str, content: str = "") -> bool:
    return _parse_month_identity(name, content) is not None


def _sort_monthly_sections_semantically(
    sections: list[dict],
    warning_sink: list[str] | None = None,
    obs: ObservabilityContext | None = None,
) -> list[dict]:
    """
    Ordena seções mensais por ano/mês quando possível.
    Fallback:
      - se só o mês for conhecido, ordena por mês
      - se não houver ano, preserva desempate por ordem original
    """
    enriched: list[tuple[tuple, dict]] = []

    for idx, section in enumerate(sections):
        ident = _parse_month_identity(
            section.get("name", ""),
            section.get("content", ""),
            fallback_order=idx,
        )

        cloned = dict(section)
        cloned["_month_identity"] = ident

        if ident is None:
            enriched.append(((2, idx), cloned))
            if warning_sink is not None:
                warning_sink.append(
                    f"rateio/monthly_sort: seção não interpretável como mês: '{section.get('name')}'"
                )
        else:
            if ident["year"] is not None:
                sort_key = (0, ident["year"], ident["month"], idx)
            else:
                sort_key = (1, ident["month"], idx)

            enriched.append((sort_key, cloned))

    enriched.sort(key=lambda x: x[0])
    sorted_sections = [item[1] for item in enriched]

    if obs is not None:
        _obs_attr(
            obs,
            "monthly_section_identities",
            [s.get("_month_identity") for s in sorted_sections],
        )
        _obs_event(
            obs,
            "rateio/monthly_sort",
            "Seções mensais ordenadas semanticamente.",
            ordered_names=[s.get("name") for s in sorted_sections],
        )

    return sorted_sections


# ---------------------------------------------------------------------------
# Detecção do cabeçalho de tabela Markdown
# ---------------------------------------------------------------------------

def _detect_table_header(lines: list[str]) -> list[str]:
    """
    Encontra a primeira linha `|col1|col2|` seguida de `|---|`, retornando
    ambas as linhas. Necessário para re-injetar contexto de colunas em sub-blocos.
    """
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("|") and not stripped.startswith("|---"):
            if i + 1 < len(lines) and lines[i + 1].strip().startswith("|---"):
                return [lines[i], lines[i + 1]]
    return []

# ---------------------------------------------------------------------------
# Construção de contexto de QUANTUM
# ---------------------------------------------------------------------------

def _truncate_with_marker(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    marker = "\n[... truncado ...]"
    keep = max(0, budget - len(marker))
    return text[:keep] + marker


def _build_quantum_excerpt(section_content: str, max_lines: int = 24) -> str:
    """
    Monta um excerto curto da seção QUANTUM, preservando:
      - cabeçalho da seção
      - cabeçalho da tabela (se existir)
      - primeiras linhas relevantes
    """
    lines = section_content.splitlines()
    if not lines:
        return ""

    excerpt: list[str] = [lines[0]]

    table_header = _detect_table_header(lines[1:])
    if table_header:
        excerpt.extend(table_header)

    body_lines = []
    for line in lines[1:]:
        if table_header and line in table_header:
            continue
        body_lines.append(line)

    excerpt.extend(body_lines[: max(0, max_lines - len(excerpt))])
    return "\n".join(excerpt)


def _build_quantum_context(
    quantum_result: dict,
    quantum_section: dict | None,
    context_budget: int = CONTEXT_BUDGET,
    warning_sink: list[str] | None = None,
    obs: ObservabilityContext | None = None,
) -> str:
    """
    Constrói um contexto de QUANTUM mais útil do que o raw content truncado.

    Prioridade:
      1. representação estruturada de `quantum_result`
      2. excerto curto da seção original
    """
    blocks: list[str] = []

    structured_quantum = quantum_result.get("quantum") if isinstance(quantum_result, dict) else None
    if structured_quantum:
        compact_json = json.dumps(
            {"quantum": structured_quantum},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        blocks.append("[QUANTUM ESTRUTURADO]\n" + compact_json)

    if quantum_section:
        excerpt = _build_quantum_excerpt(quantum_section.get("content", ""))
        if excerpt.strip():
            blocks.append("[QUANTUM EXCERTO]\n" + excerpt)

    context = "\n\n".join(blocks).strip()

    if not context and quantum_section:
        context = _truncate_with_marker(quantum_section.get("content", ""), context_budget)
        if warning_sink is not None:
            warning_sink.append(
                "rateio/quantum_context: contexto estruturado indisponível; usando raw content truncado."
            )

    truncated = len(context) > context_budget
    context = _truncate_with_marker(context, context_budget)

    if obs is not None:
        _obs_attr(obs, "quantum_context_chars", len(context))
        _obs_attr(obs, "quantum_context_truncated", truncated)
        _obs_attr(
            obs,
            "quantum_context_strategy",
            "structured_plus_excerpt" if structured_quantum else "raw_excerpt",
        )
        _obs_event(
            obs,
            "rateio/quantum_context",
            "Contexto de QUANTUM construído.",
            truncated=truncated,
            chars=len(context),
        )

    return context


# ---------------------------------------------------------------------------
# Divisão de seção grande em sub-blocos
# ---------------------------------------------------------------------------

def _split_into_subblocks(section: dict, max_chars: int) -> list[dict]:
    """
    Divide uma seção grande em sub-blocos respeitando `max_chars`.

    Cada sub-bloco recebe:
      - O cabeçalho da seção (linha ##)
      - O cabeçalho de tabela Markdown (colunas + separador), se detectado
      - Um subconjunto das linhas de dados
    """
    lines          = section["content"].split("\n")
    section_header = lines[0]
    body_lines     = lines[1:]

    table_header     = _detect_table_header(body_lines)
    table_header_set = set(table_header)

    prefix_lines = [section_header] + table_header
    prefix_len   = sum(len(l) + 1 for l in prefix_lines)

    if table_header:
        logger.info(
            "Seção '%s': cabeçalho de tabela detectado (%d linhas, %d chars/bloco)",
            section["name"], len(table_header), prefix_len,
        )

    sub_blocks: list[dict] = []
    current     = list(prefix_lines)
    current_len = prefix_len

    for line in body_lines:
        if line in table_header_set:
            continue
        line_len = len(line) + 1
        if current_len + line_len > max_chars and len(current) > len(prefix_lines):
            sub_blocks.append({
                "name":       section["name"],
                "content":    "\n".join(current),
                "start":      section.get("start", 0),
                "is_partial": True,
            })
            current     = list(prefix_lines) + [line]
            current_len = prefix_len + line_len
        else:
            current.append(line)
            current_len += line_len

    if current:
        sub_blocks.append({
            "name":       section["name"],
            "content":    "\n".join(current),
            "start":      section.get("start", 0),
            "is_partial": len(sub_blocks) > 0,
        })

    logger.info(
        "Seção '%s' (%s chars) → %d sub-blocos%s.",
        section["name"], f"{len(section['content']):,}", len(sub_blocks),
        " (com header de tabela injetado)" if table_header else "",
    )
    return sub_blocks


# ---------------------------------------------------------------------------
# Helpers internos de chamada LLM por campo
# ---------------------------------------------------------------------------

def _llm_extract_field(
    content:     str,
    field_key:   str,
    schema:      dict,
    exemplo:     dict,
    client:      PeersBrainOpenAI,
    model:       str,
    label:       str,
    max_retries: int = MAX_RETRIES,
    extra_instructions: str = "",
    warning_sink: list[str] | None = None,
) -> dict:
    """
    Faz uma chamada LLM para extrair apenas `field_key` do schema.
    Faz parse + validação estrutural + conformidade local ao sub-schema esperado.
    """
    field_schema  = {field_key: schema.get(field_key, {})}
    field_exemplo = {field_key: (exemplo.get(field_key) or {})}

    notes = _collect_extraction_notes(field_schema)
    special_parts = []
    if extra_instructions:
        special_parts.append(extra_instructions)
    if notes:
        special_parts.append("## Notas de extração\n" + "\n".join(f"- {n}" for n in notes))
    special = "\n\n".join(special_parts)

    schema_clean  = _strip_control_keys(field_schema)
    exemplo_clean = _strip_control_keys(field_exemplo)

    user_prompt = _build_extraction_prompt(
        text=content,
        schema=schema_clean,
        exemplo=exemplo_clean,
        section_hint=label,
        special_instructions=special,
    )

    raw = _call_llm(
        client, model, _EXTRACTION_SYSTEM, user_prompt,
        label=label, max_retries=max_retries,
    )

    validation = _parse_validate_and_conform_llm_response(
        raw=raw,
        expected_schema=schema_clean,
        label=label,
        required_top_level_keys=[field_key],
    )

    for msg in validation.warnings:
        logger.warning("Validação estrutural | %s | %s", label, msg)
        if warning_sink is not None:
            warning_sink.append(f"{label}: {msg}")

    return validation.payload


# ---------------------------------------------------------------------------
# Extração de QUANTUM
# ---------------------------------------------------------------------------

def _extract_quantum(
    section:     dict,
    schema:      dict,
    client:      PeersBrainOpenAI,
    model:       str,
    max_retries: int = MAX_RETRIES,
    warning_sink: list[str] | None = None,
) -> dict:
    exemplo = schema.get("exemplo", {})
    return _llm_extract_field(
        content=section["content"],
        field_key="quantum",
        schema=schema,
        exemplo=exemplo,
        client=client,
        model=model,
        label="rateio/quantum",
        max_retries=max_retries,
        warning_sink=warning_sink,
    )

# ---------------------------------------------------------------------------
# Extração de Rateio OIDF
# ---------------------------------------------------------------------------

def _extract_rateio_oidf(
    section:     dict,
    schema:      dict,
    client:      PeersBrainOpenAI,
    model:       str,
    max_retries: int = MAX_RETRIES,
    warning_sink: list[str] | None = None,
) -> dict:
    exemplo = schema.get("exemplo", {})
    return _llm_extract_field(
        content=section["content"],
        field_key="rateio_oidf",
        schema=schema,
        exemplo=exemplo,
        client=client,
        model=model,
        label="rateio/rateio_oidf",
        max_retries=max_retries,
        warning_sink=warning_sink,
    )


# ---------------------------------------------------------------------------
# Extração de Resumo
# ---------------------------------------------------------------------------

def _extract_resumo(
    section:     dict,
    schema:      dict,
    client:      PeersBrainOpenAI,
    model:       str,
    max_retries: int = MAX_RETRIES,
    warning_sink: list[str] | None = None,
) -> dict:
    exemplo = schema.get("exemplo", {})
    return _llm_extract_field(
        content=section["content"],
        field_key="resumo",
        schema=schema,
        exemplo=exemplo,
        client=client,
        model=model,
        label="rateio/resumo",
        max_retries=max_retries,
        warning_sink=warning_sink,
    )


# ---------------------------------------------------------------------------
# Extração de metadados (da última aba mensal)
# ---------------------------------------------------------------------------

def _extract_metadados(
    section_content: str,
    schema:          dict,
    client:          PeersBrainOpenAI,
    model:           str,
    max_retries:     int = MAX_RETRIES,
    warning_sink:    list[str] | None = None,
) -> dict:
    """
    Extrai `metadados` da última seção mensal.
    """
    exemplo = schema.get("exemplo", {})
    extra = (
        "## Instrução especial\n"
        "- `metadados.mes_vigente`: use o MÊS MAIS RECENTE (último) presente "
        "no documento, não o primeiro."
    )
    return _llm_extract_field(
        content=section_content,
        field_key="metadados",
        schema=schema,
        exemplo=exemplo,
        client=client,
        model=model,
        label="rateio/metadados",
        max_retries=max_retries,
        extra_instructions=extra,
        warning_sink=warning_sink,
    )


# ---------------------------------------------------------------------------
# Extração de aba mensal (com chunking e contexto QUANTUM)
# ---------------------------------------------------------------------------

def _extract_monthly_section(
    section:             dict,
    quantum_context:     str,
    meses_schema:        dict,
    exemplo_meses:       list,
    field_hints:         dict,
    client:              PeersBrainOpenAI,
    model:               str,
    max_chunk_chars:     int = MAX_CHUNK_CHARS,
    max_retries:         int = MAX_RETRIES,
    warning_sink:        list[str] | None = None,
    obs:                 ObservabilityContext | None = None,
    quantum_n_participants: int | None = None,
) -> list[dict]:
    """
    Extrai os dados de uma aba mensal para o array `meses`.

    Se o conteúdo couber em um único chunk → 1 chamada.
    Caso contrário → divide em sub-blocos, injeta quantum_context como
    cabeçalho em cada sub-bloco, e mescla os resultados.

    Retorna lista de entradas de mês (normalmente 1, com participantes[]).
    """
    schema_for_llm  = {"meses": meses_schema}
    exemplo_for_llm = {"meses": exemplo_meses}
    notes           = _collect_extraction_notes(schema_for_llm)

    schema_clean  = _strip_control_keys(schema_for_llm)
    exemplo_clean = _strip_control_keys(exemplo_for_llm)

    def _build_special(chunk_index: int | None = None, total_chunks: int | None = None) -> str:
        parts = []
        if quantum_context:
            parts.append(
                "[CONTEXTO QUANTUM — referência de proporcionalidade]\n"
                + quantum_context
                + "\n[FIM DO CONTEXTO QUANTUM]"
            )

        # Instrução de completude: informa o total esperado e o índice do sub-bloco
        completude_lines = [
            "## Instrução de completude",
            "- Extraia TODOS os participantes presentes nos dados deste bloco. "
            "Não truncue nem resuma a lista de participantes.",
        ]
        if quantum_n_participants is not None:
            completude_lines.append(
                f"- O QUANTUM lista {quantum_n_participants} participantes no total. "
                "Este bloco contém um subconjunto desses participantes — extraia todos que aparecerem aqui."
            )
        if chunk_index is not None and total_chunks is not None and total_chunks > 1:
            completude_lines.append(
                f"- Este é o sub-bloco {chunk_index} de {total_chunks}. "
                "Extraia apenas os participantes VISÍVEIS NESTE sub-bloco."
            )
        parts.append("\n".join(completude_lines))

        if field_hints:
            hint_lines = "\n".join(f"- `{k}`: {v}" for k, v in field_hints.items())
            parts.append("## Instruções por campo\n" + hint_lines)
        if notes:
            parts.append("## Notas de extração\n" + "\n".join(f"- {n}" for n in notes))
        return "\n\n".join(parts)

    def _call_chunk(content: str, label: str, chunk_index: int | None = None, total_chunks: int | None = None) -> dict:
        user_prompt = _build_extraction_prompt(
            text=content,
            schema=schema_clean,
            exemplo=exemplo_clean,
            section_hint=label,
            special_instructions=_build_special(chunk_index, total_chunks),
        )
        raw = _call_llm(
            client, model, _EXTRACTION_SYSTEM, user_prompt,
            label=label, max_retries=max_retries,
            max_tokens=MAX_OUTPUT_TOKENS,
        )

        validation = _parse_validate_and_conform_llm_response(
            raw=raw,
            expected_schema=schema_clean,
            label=label,
            required_top_level_keys=["meses"],
        )

        for msg in validation.warnings:
            logger.warning("Validação estrutural | %s | %s", label, msg)
            if warning_sink is not None:
                warning_sink.append(f"{label}: {msg}")

        return validation.payload

    # Threshold de lazy detection: se o chunk retorna menos participantes que
    # este valor, consideramos que o modelo foi preguiçoso e retentamos.
    # quantum_n_participants / 4 garante tolerância para chunks com poucos dados.
    _lazy_min = (quantum_n_participants // 4) if quantum_n_participants else 0

    def _process_sub(sub: dict, label: str, chars: int, depth: int = 0,
                     chunk_index: int | None = None, total_chunks: int | None = None) -> list[dict]:
        """Tenta extrair um sub-bloco; se truncado, divide pela metade e reprocessa.
        Detecta lazy extraction (output válido mas incompleto) e retenta uma vez."""
        try:
            result  = _call_chunk(sub["content"], label, chunk_index=chunk_index, total_chunks=total_chunks)
            entries = result.get("meses", [])
            if not isinstance(entries, list):
                entries = []

            # Detecta lazy extraction: output válido mas com poucos participantes
            if _lazy_min > 0 and depth == 0:
                n_parts = sum(
                    len(e.get("participantes", [])) for e in entries if isinstance(e, dict)
                )
                if n_parts < _lazy_min:
                    logger.warning(
                        "Sub-bloco '%s': lazy extraction detectada (%d participantes < mín %d). Retentando.",
                        label, n_parts, _lazy_min,
                    )
                    if warning_sink is not None:
                        warning_sink.append(f"{label}: lazy extraction detectada — retentando")
                    result2 = _call_chunk(sub["content"], label + "/retry",
                                          chunk_index=chunk_index, total_chunks=total_chunks)
                    entries2 = result2.get("meses", [])
                    if isinstance(entries2, list):
                        n_parts2 = sum(
                            len(e.get("participantes", [])) for e in entries2 if isinstance(e, dict)
                        )
                        if n_parts2 > n_parts:
                            logger.info(
                                "Sub-bloco '%s'/retry: melhorou de %d → %d participantes.",
                                label, n_parts, n_parts2,
                            )
                            entries = entries2

            return entries
        except LLMOutputTruncatedError:
            if depth >= 3 or len(sub["content"]) <= 5_000:
                logger.warning(
                    "Sub-bloco '%s' truncado e não pode ser subdividido (depth=%d) — ignorando.",
                    label, depth,
                )
                if warning_sink is not None:
                    warning_sink.append(f"{label}: truncado após {depth} halvings — ignorado")
                return []
            half = max(chars // 2, 5_000)
            logger.info("Sub-bloco '%s' truncado — subdividindo em ~%d chars (depth=%d).", label, half, depth)
            smaller = _split_into_subblocks(sub, half)
            all_e: list[dict] = []
            for j, s in enumerate(smaller, start=1):
                all_e.extend(_process_sub(s, f"{label}/h{depth+1}-{j:02d}", half, depth + 1))
            return all_e

    content = section["content"]
    name    = section["name"]

    if len(content) <= max_chunk_chars:
        try:
            return _process_sub(section, f"rateio/mes/{name}", max_chunk_chars,
                                chunk_index=1, total_chunks=1)
        except Exception as exc:
            logger.warning("Aba '%s' falhou: %s — retornando vazio.", name, exc)
            return []

    # Divide em sub-blocos
    sub_blocks = _split_into_subblocks(section, max_chunk_chars)
    n_subs = len(sub_blocks)
    logger.info("Aba '%s': %d sub-blocos.", name, n_subs)

    all_entries: list[dict] = []
    for i, sub in enumerate(sub_blocks, start=1):
        lbl = f"rateio/mes/{name}/chunk-{i:02d}"
        try:
            all_entries.extend(_process_sub(sub, lbl, max_chunk_chars,
                                            chunk_index=i, total_chunks=n_subs))
        except Exception as exc:
            logger.warning("Sub-bloco '%s' falhou: %s — continuando.", lbl, exc)

    # Todos os sub-blocos vêm da mesma aba mensal → sempre consolidar em 1 entry.
    # Não dependemos do _merge_meses para unir por chave `mes` porque o LLM pode
    # retornar representações distintas (ex: "01", "Janeiro", "02/2026") em
    # sub-blocos diferentes, impedindo a união por chave. Aqui coletamos os
    # participantes de TODAS as entradas retornadas e os fundimos diretamente.
    all_participant_lists: list[list[dict]] = []
    consolidated: dict = {}
    for e in all_entries:
        if not isinstance(e, dict):
            continue
        parts = e.get("participantes", [])
        if isinstance(parts, list):
            all_participant_lists.append(parts)
        for k, v in e.items():
            if k == "participantes":
                continue
            consolidated[k] = _merge_scalar_prefer_informative(consolidated.get(k), v)

    consolidated["participantes"] = _merge_participantes(all_participant_lists)

    n_raw = sum(len(pl) for pl in all_participant_lists)
    n_merged = len(consolidated["participantes"])
    logger.info(
        "Aba '%s': %d sub-blocos → %d entries brutas → %d participantes únicos (de %d brutos).",
        name, len(sub_blocks), len(all_entries), n_merged, n_raw,
    )

    return [consolidated] if consolidated else []

# ---------------------------------------------------------------------------
# Merge mais robusto de participantes
# ---------------------------------------------------------------------------

_PARTICIPANT_ID_FIELDS_PRIORITY: list[tuple[str, ...]] = [
    ("cnpj",),
    ("participante_id",),
    ("id",),
    ("identificador",),
    ("codigo",),
    ("sigla", "nome"),
    ("nome",),
]


def _is_empty_like(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _normalize_identity_value(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in {"—", "-", "NULL", "null"}:
        return None
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"\s+", " ", text).strip().upper()
    return text or None


def _participant_identity_key(item: dict) -> str | None:
    if not isinstance(item, dict):
        return None

    for fields in _PARTICIPANT_ID_FIELDS_PRIORITY:
        parts: list[str] = []
        ok = True
        for field_name in fields:
            value = _normalize_identity_value(item.get(field_name))
            if value is None:
                ok = False
                break
            parts.append(f"{field_name}:{value}")
        if ok:
            return "|".join(parts)

    return None


def _value_information_score(value: Any) -> float:
    if _is_empty_like(value):
        return 0.0

    if isinstance(value, str):
        return 1.0 + min(len(value.strip()), 50) / 50.0

    if isinstance(value, (int, float, bool)):
        return 2.0

    if isinstance(value, dict):
        non_empty = sum(1 for v in value.values() if not _is_empty_like(v))
        return 2.0 + non_empty

    if isinstance(value, list):
        non_empty = sum(1 for v in value if not _is_empty_like(v))
        return 2.0 + non_empty

    return 1.0


def _merge_scalar_prefer_informative(existing: Any, incoming: Any) -> Any:
    if _is_empty_like(existing):
        return incoming
    if _is_empty_like(incoming):
        return existing

    return incoming if _value_information_score(incoming) > _value_information_score(existing) else existing


def _merge_generic_dict_prefer_informative(existing: dict, incoming: dict) -> dict:
    merged = dict(existing)

    for key, incoming_value in incoming.items():
        if key not in merged:
            merged[key] = incoming_value
            continue

        existing_value = merged[key]

        if isinstance(existing_value, dict) and isinstance(incoming_value, dict):
            merged[key] = _merge_generic_dict_prefer_informative(existing_value, incoming_value)

        elif isinstance(existing_value, list) and isinstance(incoming_value, list):
            # listas escalares -> união preservando ordem
            if all(not isinstance(x, dict) for x in existing_value + incoming_value):
                merged[key] = list(dict.fromkeys([*existing_value, *incoming_value]))
            else:
                merged[key] = (
                    incoming_value
                    if _value_information_score(incoming_value) > _value_information_score(existing_value)
                    else existing_value
                )

        else:
            merged[key] = _merge_scalar_prefer_informative(existing_value, incoming_value)

    return merged


def _merge_participantes(participant_lists: list[list[dict]]) -> list[dict]:
    """
    Deduplica participantes por chave de identidade composta, não apenas por nome.
    """
    seen: dict[str, dict] = {}
    ordered_keys: list[str] = []

    for participant_list in participant_lists:
        for item in participant_list:
            if not isinstance(item, dict):
                continue

            identity = _participant_identity_key(item)
            if identity is None:
                identity = f"__nokey_{len(ordered_keys)}"

            if identity not in seen:
                seen[identity] = dict(item)
                ordered_keys.append(identity)
            else:
                seen[identity] = _merge_generic_dict_prefer_informative(
                    seen[identity],
                    item,
                )

    return [seen[k] for k in ordered_keys]

# ---------------------------------------------------------------------------
# Merge de entradas mensais
# ---------------------------------------------------------------------------

def _merge_meses(all_mes_entries: list[dict]) -> list[dict]:
    """
    Deduplica entradas de mês por `mes`.
    Dentro de cada mês:
      - `participantes` são mesclados por chave de identidade composta
      - demais campos usam merge preferindo a informação mais rica
    """
    seen: dict[str, dict] = {}
    ordered_month_keys: list[str] = []

    for entry in all_mes_entries:
        if not isinstance(entry, dict):
            continue

        mes_raw = entry.get("mes")
        mes_key = _normalize_identity_value(mes_raw) or f"__nokey_{len(ordered_month_keys)}"

        if mes_key not in seen:
            seen[mes_key] = dict(entry)
            ordered_month_keys.append(mes_key)
            continue

        existing = seen[mes_key]

        for key, incoming_value in entry.items():
            if key == "mes":
                continue

            existing_value = existing.get(key)

            if key == "participantes":
                existing_participants = existing_value if isinstance(existing_value, list) else []
                incoming_participants = incoming_value if isinstance(incoming_value, list) else []
                existing["participantes"] = _merge_participantes(
                    [existing_participants, incoming_participants]
                )
                continue

            if isinstance(existing_value, dict) and isinstance(incoming_value, dict):
                existing[key] = _merge_generic_dict_prefer_informative(
                    existing_value,
                    incoming_value,
                )
            elif isinstance(existing_value, list) and isinstance(incoming_value, list):
                if all(not isinstance(x, dict) for x in existing_value + incoming_value):
                    existing[key] = list(dict.fromkeys([*existing_value, *incoming_value]))
                else:
                    existing[key] = (
                        incoming_value
                        if _value_information_score(incoming_value) > _value_information_score(existing_value)
                        else existing_value
                    )
            else:
                existing[key] = _merge_scalar_prefer_informative(
                    existing_value,
                    incoming_value,
                )

    return [seen[k] for k in ordered_month_keys]


# ---------------------------------------------------------------------------
# Ponto de entrada público
# ---------------------------------------------------------------------------

def transpose(
    markdown:    str,
    schema_file: str | None = None,
    auth_token:  str | None = None,
    base_url:    str        = BASE_URL,
    model:       str        = MODEL,
    schemas_dir: str | Path = SCHEMAS_DIR,
    max_retries: int        = MAX_RETRIES,
    allow_schema_fallback: bool = False,
) -> TransposeResponse:
    """
    Transpõe o markdown de um processo de Rateio para JSON estruturado.
    Retorna TransposeResponse padronizado.
    """
    warnings: list[str] = []
    errors: list[str] = []

    obs = _build_observability_context(
        process_key="rateio",
        process_label="Rateio",
        requested_schema_file=schema_file,
    )

    requested_schema = schema_file or ""

    if not markdown or not markdown.strip():
        msg = "Markdown vazio — nada para extrair."
        logger.error(msg)
        errors.append(msg)
        return _build_response(
            success=False,
            schema_file=requested_schema or "__unknown__",
            data=None,
            errors=errors,
            metadata={"requested_schema_file": requested_schema or None},
        )

    sanitized = _sanitize(markdown)
    logger.info("─" * 60)
    logger.info("data_transposer_rateio | MD: %s chars", f"{len(sanitized):,}")
    logger.info(
        "Schema solicitado para rateio: %s",
        schema_file or "(não informado — fallback legado)",
    )

    schema = _load_schema(
        process_key="rateio",
        schemas_dir=Path(schemas_dir),
        schema_file=schema_file,
        allow_legacy_fallback=allow_schema_fallback,
    )
    if schema is None:
        msg = "Falha ao carregar schema de rateio."
        logger.error(msg)
        errors.append(msg)
        return _build_response(
            success=False,
            schema_file=requested_schema or "__unknown__",
            data=None,
            errors=errors,
            metadata={
                "requested_schema_file": requested_schema or None,
                "schemas_dir": str(schemas_dir),
            },
        )
    
    schema_meta = _schema_load_metadata(schema)
    effective_schema_file = (
        schema_meta["effective_schema_file"] or requested_schema or "__unknown__"
    )

    effective_schema_file = schema.get("_source_file") or requested_schema or "__unknown__"
    exemplo     = schema.get("exemplo", {})
    field_hints = schema.get("_field_hints", {})

    top_control = {
        "_section_hints", "_section_threshold", "_section_field_map",
        "_field_hints", "exemplo",
    }
    extraction_schema = {k: v for k, v in schema.items() if k not in top_control}

    client = PeersBrainOpenAI(auth_token=auth_token or "", base_url=base_url)

    all_sections = _parse_sections(sanitized)
    logger.info("Seções totais: %s", [s["name"] for s in all_sections])

    quantum_section:  dict | None = None
    oidf_section:     dict | None = None
    resumo_section:   dict | None = None
    monthly_sections: list[dict]  = []

    ignored = {"__prologo__", "__body__", "Observações"}

    for s in all_sections:
        name = s["name"]
        if name in ignored:
            continue
        low = name.lower()
        if "quantum" in low:
            quantum_section = s
        elif "oidf" in low or "rateio oidf" in low:
            oidf_section = s
        elif "resumo" in low:
            resumo_section = s
        elif _is_monthly_section(name, s.get("content", "")):
            monthly_sections.append(s)

    monthly_sections = _sort_monthly_sections_semantically(
        monthly_sections,
        warning_sink=warnings,
        obs=obs,
    )

    logger.info(
        "quantum=%s | oidf=%s | resumo=%s | mensais=%d",
        quantum_section["name"] if quantum_section else "—",
        oidf_section["name"]    if oidf_section    else "—",
        resumo_section["name"]  if resumo_section   else "—",
        len(monthly_sections),
    )

    if not monthly_sections:
        msg = "Nenhuma seção mensal detectada para rateio."
        logger.warning(msg)
        warnings.append(msg)

    quantum_result: dict = {}
    quantum_context = ""
    if quantum_section:
        try:
            quantum_result = _extract_quantum(
                quantum_section,
                extraction_schema,
                client,
                model,
                max_retries,
                warning_sink=warnings,
            )
            quantum_context = quantum_section["content"]
            if len(quantum_context) > CONTEXT_BUDGET:
                quantum_context = quantum_context[:CONTEXT_BUDGET] + "\n[... truncado ...]"
                warnings.append("Contexto de QUANTUM truncado para respeitar CONTEXT_BUDGET.")
        except Exception as exc:
            msg = f"Extração de quantum falhou: {exc}"
            logger.warning(msg)
            warnings.append(msg)

    meses_schema  = extraction_schema.get("meses", [])
    exemplo_meses = exemplo.get("meses", [])

    # Conta participantes do quantum para usar como referência nas instruções de completude
    quantum_participants = (
        quantum_result.get("quantum", {}).get("participantes")
        if isinstance(quantum_result.get("quantum"), dict)
        else quantum_result.get("participantes")
    )
    quantum_n_participants: int | None = len(quantum_participants) if isinstance(quantum_participants, list) else None
    if quantum_n_participants is not None:
        logger.info("Referência de completude: %d participantes no QUANTUM.", quantum_n_participants)

    all_mes_entries: list[dict] = []
    failed_monthly_sections: list[str] = []

    for section in monthly_sections:
        try:
            entries = _extract_monthly_section(
                section=section,
                quantum_context=quantum_context,
                meses_schema=meses_schema,
                exemplo_meses=exemplo_meses,
                field_hints=field_hints,
                client=client,
                model=model,
                max_retries=max_retries,
                warning_sink=warnings,
                obs=obs,
                quantum_n_participants=quantum_n_participants,
            )
            all_mes_entries.extend(entries)
            logger.info("Aba '%s': %d entradas extraídas.", section["name"], len(entries))
        except Exception as exc:
            msg = f"Aba '{section['name']}' falhou: {exc}"
            logger.warning("%s — continuando.", msg)
            warnings.append(msg)
            failed_monthly_sections.append(section["name"])

    merged_meses = _merge_meses(all_mes_entries)
    logger.info("meses após merge: %d entradas.", len(merged_meses))

    _obs_attr(obs, "meses_count", len(merged_meses))
    _obs_event(
        obs,
        "rateio/merge",
        "Merge final de meses concluído.",
        meses_count=len(merged_meses),
    )

    oidf_result: dict = {}
    if oidf_section:
        try:
            oidf_result = _extract_rateio_oidf(
                oidf_section,
                extraction_schema,
                client,
                model,
                max_retries,
                warning_sink=warnings,
            )
        except Exception as exc:
            msg = f"Extração de rateio_oidf falhou: {exc}"
            logger.warning(msg)
            warnings.append(msg)

    metadados_result: dict = {}
    if monthly_sections:
        last_section = monthly_sections[-1]
        try:
            metadados_result = _extract_metadados(
                section_content=last_section["content"],
                schema=extraction_schema,
                client=client,
                model=model,
                max_retries=max_retries,
                warning_sink=warnings,
            )
        except Exception as exc:
            msg = f"Extração de metadados falhou: {exc}"
            logger.warning(msg)
            warnings.append(msg)

    resumo_result: dict = {}
    if resumo_section:
        try:
            resumo_result = _extract_resumo(
                resumo_section,
                extraction_schema,
                client,
                model,
                max_retries,
                warning_sink=warnings,
            )
        except Exception as exc:
            msg = f"Extração de resumo falhou: {exc}"
            logger.warning(msg)
            warnings.append(msg)

    result: dict = {}

    if metadados_result.get("metadados"):
        result["metadados"] = metadados_result["metadados"]

    if quantum_result.get("quantum"):
        result["quantum"] = quantum_result["quantum"]

    result["meses"] = merged_meses

    if oidf_result.get("rateio_oidf"):
        result["rateio_oidf"] = oidf_result["rateio_oidf"]

    if resumo_result.get("resumo"):
        result["resumo"] = resumo_result["resumo"]

    conformed_result = _finalize_payload_to_schema(result, schema)

    metadata = {
        **schema_meta,
        "monthly_sections": [s["name"] for s in monthly_sections],
        "failed_monthly_sections": failed_monthly_sections,
        "quantum_section": quantum_section["name"] if quantum_section else None,
        "oidf_section": oidf_section["name"] if oidf_section else None,
        "resumo_section": resumo_section["name"] if resumo_section else None,
        "meses_count": len(merged_meses),
        "markdown_chars": len(sanitized),
        "raw_top_level_keys": list(result.keys()) if isinstance(result, dict) else [],
        "conformed_top_level_keys": list(conformed_result.keys()),
    }

    logger.info(
        "Transposição de rateio concluída. Campos de topo após conformidade: %s",
        list(conformed_result.keys()),
    )

    return _build_response(
        success=True,
        schema_file=effective_schema_file,
        data=conformed_result,
        warnings=warnings,
        errors=errors,
        metadata=metadata,
    )