from __future__ import annotations

"""
Transposer especializado para o processo de Rateio.

Refatoração orientada a cobertura total de auditoria:
  - QUANTUM / OIDF / RESUMO continuam podendo usar LLM.
  - Abas mensais deixam de depender de extração LLM em bloco grande.
  - A tabela mensal principal é parseada deterministicamente a partir do Markdown.
  - A contagem oficial de participantes é feita EXCLUSIVAMENTE pela coluna
    'Participantes', entre o cabeçalho e a linha 'TOTAIS'.
  - O processo só retorna success=True quando:
      * metadados mínimos estiverem preenchidos; e
      * toda aba mensal tiver TODOS os participantes contabilizados; e
      * cada participante tiver os campos mínimos obrigatórios preenchidos.

O objetivo é eliminar lazy extraction no núcleo do rateio.
"""

import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any

from peersbrain.wrappers.openai import PeersBrainOpenAI

from .pipeline_contracts import TransposeResponse
from ._transposer_shared import (
    BASE_URL,
    CONTEXT_BUDGET,
    MAX_RETRIES,
    MODEL,
    SCHEMAS_DIR,
    ObservabilityContext,
    _EXTRACTION_SYSTEM,
    _build_extraction_prompt,
    _call_llm,
    _collect_extraction_notes,
    _finalize_payload_to_schema,
    _load_schema,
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
# Logging específico
# ---------------------------------------------------------------------------

_LOG_FILE = Path("logs/transposer_rateio.log")
_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
_rat_handler = logging.FileHandler(_LOG_FILE, encoding="utf-8")
_rat_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
)
logger.addHandler(_rat_handler)

# ---------------------------------------------------------------------------
# Constantes locais
# ---------------------------------------------------------------------------

RATEIO_DEFAULT_MODEL = MODEL

_MONTH_TOKEN_MAP = {
    "JAN": 1, "JANEIRO": 1, "JANUARY": 1,
    "FEV": 2, "FEVEREIRO": 2, "FEB": 2, "FEBRUARY": 2,
    "MAR": 3, "MARCO": 3, "MARÇO": 3, "MARCH": 3,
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

_MANDATORY_PARTICIPANT_PATHS = [
    "nome",
    "quantum",
    "nota_fiscal.valor_base",
    "nota_fiscal.ajustes",
    "nota_fiscal.valor_final",
    "nota_fiscal.numero_nf",
    "nota_fiscal.cod_cliente",
    "nota_fiscal.bruto_nfe",
    "nota_fiscal.irrf",
    "nota_fiscal.pcc",
    "nota_fiscal.liquido",
    "nota_debito.valor_base",
    "nota_debito.ajustes",
    "nota_debito.valor_final",
    "nota_debito.numero_nd",
    "nota_debito.cod_cliente",
    "nota_debito.devido_no_mes",
    "nota_debito.multa_juros_devidos",
    "nota_debito.valor_total",
]

# ---------------------------------------------------------------------------
# Helpers de resposta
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
# Normalização de texto / números
# ---------------------------------------------------------------------------


def _normalize_text_token(text: str) -> str:
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKD", str(text))
    normalized = normalized.encode("ascii", "ignore").decode("ascii")
    normalized = normalized.upper()
    normalized = re.sub(r"[^A-Z0-9/\- ]+", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized


def _normalize_year_token(token: str | None) -> int | None:
    if not token:
        return None
    try:
        year = int(str(token).strip())
    except ValueError:
        return None
    if year < 100:
        year = 2000 + year
    return year if 2000 <= year <= 2100 else None


def _extract_single_year_from_content(content: str) -> int | None:
    head = "\n".join((content or "").splitlines()[:40])
    years = sorted({int(y) for y in re.findall(r"\b20\d{2}\b", head)})
    return years[0] if len(years) == 1 else None


def _parse_number(value: Any, *, zero_if_blank: bool = False) -> float | None:
    if value is None:
        return 0.0 if zero_if_blank else None

    if isinstance(value, (int, float)):
        return float(value)

    text = str(value).strip()
    if not text or text in {"-", "—", "NULL", "null", "None"}:
        return 0.0 if zero_if_blank else None

    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()

    text = text.replace("R$", "").replace(" ", "")

    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        if text.count(",") == 1:
            text = text.replace(",", ".")
        else:
            text = text.replace(",", "")

    text = re.sub(r"[^0-9.\-]", "", text)
    if text in {"", "-", ".", "-."}:
        return 0.0 if zero_if_blank else None

    try:
        number = float(text)
    except ValueError:
        return 0.0 if zero_if_blank else None

    return -number if negative else number


def _string_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in {"-", "—", "NULL", "null", "None"}:
        return None
    return text


def _value_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


# ---------------------------------------------------------------------------
# Seções mensais e identidade temporal
# ---------------------------------------------------------------------------


def _parse_month_identity(name: str, content: str = "", fallback_order: int = 0) -> dict[str, Any] | None:
    raw = name or ""
    norm = _normalize_text_token(raw)

    month: int | None = None
    year: int | None = None
    matched_by: str | None = None

    m = re.match(r"^(\d{1,2})\s*([A-Z]+)(?:\s+(\d{2,4}))?$", norm)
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
                enriched.append(((0, ident["year"], ident["month"], idx), cloned))
            else:
                enriched.append(((1, ident["month"], idx), cloned))

    enriched.sort(key=lambda x: x[0])
    ordered = [item[1] for item in enriched]

    if obs is not None:
        _obs_attr(obs, "monthly_section_identities", [s.get("_month_identity") for s in ordered])
        _obs_event(obs, "rateio/monthly_sort", "Seções mensais ordenadas semanticamente.", ordered_names=[s.get("name") for s in ordered])

    return ordered


def _canonical_month_label(section_name: str, content: str = "") -> str:
    ident = _parse_month_identity(section_name, content)
    if not ident:
        return section_name
    inv = {v: k for k, v in _MONTH_TOKEN_MAP.items() if len(k) == 3}
    month_token = inv.get(ident["month"], f"{ident['month']:02d}")
    return f"{ident['month']:02d} {month_token}"


# ---------------------------------------------------------------------------
# Tabelas markdown
# ---------------------------------------------------------------------------


def _split_markdown_row(line: str) -> list[str]:
    if not line.strip().startswith("|"):
        return []
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _is_separator_row(line: str) -> bool:
    return bool(re.match(r"^\|[\s\-:|]+\|$", line.strip()))


def _normalize_header_text(text: str) -> str:
    norm = _normalize_text_token(text)
    norm = norm.replace(" NF E ", " NFE ").replace("NF E", "NFE")
    return norm


def _split_bullet_tokens(line: str) -> list[str]:
    raw = line.strip()
    if raw.startswith("-"):
        raw = raw[1:].strip()
    return [p.strip() for p in re.split(r"\s*[•]\s*", raw) if p.strip()]


def _find_context_bullet_header(lines: list[str], data_line_index: int) -> tuple[int | None, list[str] | None]:
    for k in range(max(0, data_line_index - 10), data_line_index):
        candidate = lines[k].strip()
        if "•" not in candidate:
            continue
        tokens = _split_bullet_tokens(candidate)
        if any("PARTICIPANTES" in _normalize_header_text(t) for t in tokens):
            return k, tokens
    return None, None


def _build_monthly_synthetic_header(bullet_tokens: list[str], first_row_len: int) -> list[str]:
    """
    Constrói um cabeçalho sintético para as abas mensais cujo header real veio
    linearizado em linha bullet/contexto.

    Importante: após `LÍQUIDO`, as linhas reais possuem uma coluna adicional com
    a referência/arquivo da NFE antes do bloco da ND. Depois de `VALOR POR EXTENSO`,
    costumam aparecer duas colunas adicionais de referência (`referencia_nfe` e
    `referencia_nd`). Se essas placeholders não forem inseridas, toda a cauda da
    linha fica deslocada em 1-2 posições.
    """
    if not bullet_tokens:
        return []

    start_idx = 0
    for idx, token in enumerate(bullet_tokens):
        if "PARTICIPANTES" in _normalize_header_text(token):
            start_idx = idx
            break

    header_tokens = list(bullet_tokens[start_idx:])
    normalized = [_normalize_header_text(t) for t in header_tokens]

    def insert_after(match_text: str, token_to_insert: str) -> None:
        for i, h in enumerate(normalized):
            if match_text in h:
                header_tokens.insert(i + 1, token_to_insert)
                normalized.insert(i + 1, _normalize_header_text(token_to_insert))
                return

    # Entre LIQUIDO e ND existe a referência do arquivo/NFE da NF.
    if "REFERENCIA ARQUIVO" not in normalized and "ARQUIVO NFE" not in normalized:
        insert_after("LIQUIDO", "REFERENCIA ARQUIVO")

    # Após VALOR POR EXTENSO, normalmente existem duas colunas de referência.
    if "REFERENCIA NFE" not in normalized:
        insert_after("VALOR POR EXTENSO", "REFERENCIA NFE")
    if "REFERENCIA ND" not in normalized:
        # recalcula normalized porque a lista pode ter mudado na chamada anterior
        normalized = [_normalize_header_text(t) for t in header_tokens]
        insert_after("REFERENCIA NFE", "REFERENCIA ND")

    synthetic = ["", ""] + header_tokens
    while len(synthetic) < first_row_len:
        synthetic.append("")
    return synthetic[:first_row_len]


def _looks_like_company_name(value: str | None) -> bool:
    if value is None:
        return False
    raw = str(value).strip()
    if not raw or raw in {'-', '—'}:
        return False
    norm = _normalize_text_token(raw)
    if not norm:
        return False
    # nomes empresariais costumam conter letras e não ser apenas códigos/valores.
    if re.fullmatch(r"[0-9.,\-]+", raw):
        return False
    if norm in {'TOTAL', 'TOTAIS', 'CHECK', 'PARTICIPANTES', 'QUANTUM', 'NOTA FISCAL', 'NOTA DE DEBITO'}:
        return False
    if _contains_operational_marker(raw):
        return False
    return bool(re.search(r'[A-Z]', norm))


def _looks_like_file_reference(value: str | None) -> bool:
    if value is None:
        return False
    raw = str(value).strip()
    if not raw:
        return False
    norm = _normalize_text_token(raw)
    return ('_NFE' in raw.upper() or '_ND_' in raw.upper() or ' OP_NF' in norm or ' OP_ND' in norm or re.search(r'\b\d{2}_\d{2}_', raw) is not None)


def _looks_like_nd_identifier(value: str | None) -> bool:
    if value is None:
        return False
    raw = str(value).strip()
    if not raw:
        return False
    return bool(re.match(r'^(ND\d+|\d{3,6})$', raw.strip(), flags=re.IGNORECASE))


def _looks_like_quantum_value(value: str | None) -> bool:
    num = _parse_number(value)
    return num is not None and 0 <= num <= 1


def _shift_month_tail_positions(refined: dict[str, int | None], delta: int) -> None:
    for key in ['numero_nd', 'cod_cliente_nd', 'cliente_nd', 'devido_no_mes', 'multa_juros_devidos', 'valor_total', 'valor_por_extenso', 'referencia_nfe', 'referencia_nd']:
        if refined.get(key) is not None:
            refined[key] = refined[key] + delta


_FOOTER_MARKERS = {'TOTAL', 'TOTAIS', 'TOTAL GERAL', 'CHECK', 'DT EMISSAO', 'VENCIMENTO', 'ANO', 'MES', 'MÊS', 'NOME', 'NF', 'NFF', 'ND', 'TRANSF PEERS JAN', 'TRANSF PEERS FEV', 'TRANSF PEERS'}

_OPERATIONAL_ROW_MARKERS = {
    'GOVERNANCA', 'SECRETARIADO', 'SUPORTE N2', 'CTO', 'PREF',
    'RECURSO DE INFRAESTRUTURA E SEGURANCA CLOUD',
    'RECURSO DATA ENGINEERING ETL E BI',
    'RECURSO DE INFRAESTRUTURA E SEGURANÇA CLOUD',
    'RECURSO DATA ENGINEERING ETL E BI',
}


def _contains_operational_marker(value: str | None) -> bool:
    norm = _normalize_text_token(value or '')
    if not norm:
        return False
    if norm in _OPERATIONAL_ROW_MARKERS:
        return True
    return any(marker in norm for marker in _OPERATIONAL_ROW_MARKERS)


def _row_contains_footer_marker(cells: list[str]) -> bool:
    norms = [_normalize_text_token(c) for c in cells[:12]]
    for norm in norms:
        if not norm:
            continue
        if norm in _FOOTER_MARKERS:
            return True
        if norm.startswith('TOTAL GERAL') or norm.startswith('CHECK') or norm.startswith('DT EMISSAO') or norm.startswith('VENCIMENTO'):
            return True
        if _contains_operational_marker(norm):
            return True
    return False


def _is_valid_month_participant_row(cells: list[str], positions: dict[str, int | None]) -> bool:
    part_idx = positions.get('participante')
    name = _get_cell(cells, part_idx)
    norm_name = _normalize_text_token(name or '')
    if not _looks_like_company_name(name):
        return False
    if norm_name in _FOOTER_MARKERS or norm_name.startswith('TOTAL GERAL'):
        return False
    if any('PARC' in _normalize_text_token(c) for c in cells[:4]):
        return False
    if any(_contains_operational_marker(c) for c in cells[:4]):
        return False
    if _row_contains_footer_marker(cells):
        return False
    nf_num = _string_or_none(_get_cell(cells, positions.get('numero_nf')))
    nd_num = _string_or_none(_get_cell(cells, positions.get('numero_nd')))
    nf_ok = bool(nf_num and (re.match(r'^NF\d+$', nf_num, flags=re.I) or re.match(r'^\d{3,6}$', nf_num)))
    nd_ok = bool(nd_num and _looks_like_nd_identifier(nd_num))
    quantum_ok = _looks_like_quantum_value(_get_cell(cells, positions.get('quantum')))
    nf_base = _parse_number(_get_cell(cells, positions.get('nf_base')))
    nd_base = _parse_number(_get_cell(cells, positions.get('nd_base')))
    has_amounts = (nf_base is not None and abs(nf_base) > 0) or (nd_base is not None and abs(nd_base) > 0)
    return has_amounts and (quantum_ok or nf_ok or nd_ok)


def _meaningful_month_header_index(headers: list[str]) -> int:
    normalized = [_normalize_header_text(h) for h in headers]
    important_markers = [
        'REFERENCIA ND', 'REFERENCIA NFE', 'VALOR POR EXTENSO', 'VALOR TOTAL',
        'MULTA', 'DEVIDO NO MES', 'COD CLIENTE', 'ND', 'LIQUIDO'
    ]
    last = len(headers) - 1
    for idx, h in enumerate(normalized):
        if h in {'', '—', '-'}:
            continue
        if any(m in h for m in important_markers):
            last = idx
    # elimina caudas operacionais clássicas de 2025, como 'TABELA DE DESCONTOS', NF/ND duplicados etc.
    for idx, h in enumerate(normalized):
        if 'TABELA DE DESCONTOS' in h:
            last = min(last, idx - 1)
            break
    # remove placeholders vazios finais.
    while last > 0 and _normalize_header_text(headers[last]) in {'', '—', '-'}:
        last -= 1
    return last



def _is_compact_month_profile(headers: list[str]) -> bool:
    normalized = [_normalize_header_text(h) for h in headers]
    return any(h == 'ND-NF' for h in normalized) and not any('DT EMISSAO' in h or 'CNPJ' in h or 'ENDERECO' in h for h in normalized)


def _is_minimal_month_profile(headers: list[str]) -> bool:
    normalized = [_normalize_header_text(h) for h in headers]
    has_core = (
        any('PARTICIPANTES' in h for h in normalized)
        and any('QUANTUM' in h for h in normalized)
        and any('NOTA FISCAL' in h and 'VALOR' not in h for h in normalized)
        and any('VALOR DA NOTA FISCAL' in h or 'VALOR NOTA FISCAL' in h for h in normalized)
        and any('NOTA DE DEBITO' in h and 'VALOR' not in h and 'DEVIDO' not in h for h in normalized)
        and any('VALOR DA NOTA DE DEBITO' in h or 'VALOR NOTA DE DEBITO' in h for h in normalized)
    )
    has_expanded = any(
        any(marker in h for marker in ['DT EMISSAO', 'VENC', 'CNPJ', 'ENDERECO', 'VALOR POR EXTENSO', 'BRUTO NFE', 'BRUTO NF-E'])
        for h in normalized
    )
    has_compact_tail = any(h == 'ND-NF' for h in normalized)
    has_doc_ids = any(h in {'NF', 'NFF', 'ND'} or 'COD CLIENTE' in h or h == 'CLIENTE' for h in normalized)
    return has_core and (not has_expanded) and (not has_compact_tail) and (not has_doc_ids)


def _compact_month_tail_positions(normalized: list[str], start: int = 0) -> dict[str, int | None]:
    def first_eq(value: str, from_idx: int = 0):
        for idx in range(from_idx, len(normalized)):
            if normalized[idx] == value:
                return idx
        return None

    idx_nd_nf = first_eq('ND-NF', start)
    idx_desc = first_eq('DESCONTO', (idx_nd_nf + 1) if idx_nd_nf is not None else start)
    idx_final_mes = first_eq('FINAL', (idx_desc + 1) if idx_desc is not None else ((idx_nd_nf + 1) if idx_nd_nf is not None else start))
    idx_nf_ac = first_eq('NF', (idx_final_mes + 1) if idx_final_mes is not None else start)
    idx_nd_ac = first_eq('ND', (idx_nf_ac + 1) if idx_nf_ac is not None else start)
    idx_final_ac = first_eq('FINAL', (idx_nd_ac + 1) if idx_nd_ac is not None else ((idx_nf_ac + 1) if idx_nf_ac is not None else start))
    return {
        'compact_nd_nf': idx_nd_nf,
        'compact_desconto': idx_desc,
        'compact_final_mes': idx_final_mes,
        'compact_nf_acumulado': idx_nf_ac,
        'compact_nd_acumulado': idx_nd_ac,
        'compact_final_acumulado': idx_final_ac,
    }


def _canonicalize_monthly_table(table: dict[str, Any]) -> dict[str, Any]:
    headers = list(table.get('header_cells', []) or [])
    if not headers:
        return table
    last_idx = _meaningful_month_header_index(headers)
    headers = headers[: last_idx + 1]

    data_lines = []
    for line in table.get('data_lines', []) or []:
        cells = _split_markdown_row(line)
        if not cells:
            continue
        # corta a cauda operacional quando ela existir.
        if len(cells) > len(headers):
            cells = cells[:len(headers)]
        data_lines.append('| ' + ' | '.join(cells) + ' |')

    new_table = dict(table)
    new_table['header_cells'] = headers
    new_table['data_lines'] = data_lines
    return new_table


def _realign_month_row(cells: list[str], participant_idx: int | None, target_len: int | None = None) -> list[str]:
    if participant_idx is None:
        return cells[:target_len] if target_len else cells
    work = list(cells)
    # identifica o primeiro candidato plausível a nome de participante nos primeiros campos.
    candidate_idx = None
    for i, cell in enumerate(work[:6]):
        if _looks_like_company_name(cell):
            candidate_idx = i
            break
    if candidate_idx is not None and candidate_idx != participant_idx:
        if candidate_idx < participant_idx:
            work = ([''] * (participant_idx - candidate_idx)) + work
        else:
            # remove colunas iniciais extras (ex.: contagem / placeholders) até alinhar o participante.
            work = work[candidate_idx - participant_idx:]
    if target_len is not None:
        if len(work) < target_len:
            work = work + ([''] * (target_len - len(work)))
        else:
            work = work[:target_len]
    return work


def _refine_header_positions(headers: list[str], positions: dict[str, int | None], sample_rows: list[list[str]]) -> dict[str, int | None]:
    refined = dict(positions)
    liq = refined.get('liquido')
    if liq is None:
        return refined

    post1 = [row[liq + 1] for row in sample_rows[:8] if liq + 1 < len(row)]
    has_file_ref_after_liq = any(_looks_like_file_reference(v) for v in post1)
    has_nd_after_liq = any(_looks_like_nd_identifier(v) for v in post1)
    nd_idx = refined.get('numero_nd')

    if has_nd_after_liq and not has_file_ref_after_liq:
        refined['referencia_arquivo'] = None
        if nd_idx is None:
            refined['numero_nd'] = liq + 1
            refined['cod_cliente_nd'] = liq + 2
            refined['cliente_nd'] = liq + 3
            refined['devido_no_mes'] = liq + 4
            refined['multa_juros_devidos'] = liq + 5
            refined['valor_total'] = liq + 6
            refined['valor_por_extenso'] = liq + 7
            refined['referencia_nfe'] = liq + 8
            refined['referencia_nd'] = liq + 9
        elif nd_idx != liq + 1:
            _shift_month_tail_positions(refined, (liq + 1) - nd_idx)
    elif refined.get('referencia_arquivo') is not None and not has_file_ref_after_liq:
        refined['referencia_arquivo'] = None

    nd_idx = refined.get('numero_nd')
    if nd_idx is not None:
        nd_samples = [row[nd_idx] for row in sample_rows[:8] if nd_idx < len(row)]
        if nd_samples and not any(_looks_like_nd_identifier(v) for v in nd_samples):
            for off in range(1, 6):
                cand = liq + off
                cand_samples = [row[cand] for row in sample_rows[:8] if cand < len(row)]
                if cand_samples and any(_looks_like_nd_identifier(v) for v in cand_samples):
                    _shift_month_tail_positions(refined, cand - nd_idx)
                    break

    return refined


def _find_markdown_tables(section_content: str) -> list[dict[str, Any]]:
    lines = section_content.splitlines()
    tables: list[dict[str, Any]] = []
    i = 0
    while i < len(lines) - 1:
        line = lines[i].strip()
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""

        if line.startswith("|") and not _is_separator_row(line):
            bullet_idx, bullet_tokens = _find_context_bullet_header(lines, i)
            if bullet_tokens:
                first_row_cells = _split_markdown_row(lines[i])
                header_cells = _build_monthly_synthetic_header(bullet_tokens, len(first_row_cells))
                data_lines: list[str] = []
                # algumas abas de 2025 trazem as primeiras linhas de participantes no contexto pré-tabela.
                for b in range((bullet_idx or i) + 1, i):
                    candidate = lines[b].strip()
                    if "•" not in candidate:
                        continue
                    tokens = _split_bullet_tokens(candidate)
                    if not tokens or any("PARTICIPANTES" in _normalize_header_text(t) for t in tokens):
                        continue
                    if _looks_like_company_name(tokens[0]) or (len(tokens) >= 3 and _looks_like_company_name(tokens[2])):
                        data_lines.append('| ' + ' | '.join(tokens) + ' |')
                j = i
                while j < len(lines):
                    candidate = lines[j].strip()
                    if not candidate.startswith("|"):
                        break
                    if _is_separator_row(candidate):
                        j += 1
                        continue
                    data_lines.append(lines[j])
                    j += 1
                tables.append({
                    "header_line": lines[bullet_idx] if bullet_idx is not None else "",
                    "header_cells": header_cells,
                    "data_lines": data_lines,
                    "start_line": bullet_idx if bullet_idx is not None else i,
                    "end_line": j,
                    "profile": "bullet_context_header",
                })
                i = j
                continue

        if line.startswith("|") and not _is_separator_row(line) and _is_separator_row(nxt):
            header_line = lines[i]
            header_cells = _split_markdown_row(header_line)
            data_lines: list[str] = []
            j = i + 2
            while j < len(lines):
                candidate = lines[j].strip()
                if not candidate.startswith("|"):
                    break
                if _is_separator_row(candidate):
                    j += 1
                    continue
                data_lines.append(lines[j])
                j += 1
            tables.append({
                "header_line": header_line,
                "header_cells": header_cells,
                "data_lines": data_lines,
                "start_line": i,
                "end_line": j,
                "profile": "markdown_header",
            })
            i = j
            continue
        i += 1
    return tables


def _score_monthly_table(header_cells: list[str]) -> int:
    headers = [_normalize_header_text(h) for h in header_cells]
    score = 0
    if any("PARTICIPANTES" in h for h in headers):
        score += 5
    if any("QUANTUM" in h for h in headers):
        score += 3
    if any("VALOR DA NOTA FISCAL" in h or "VALOR NOTA FISCAL" in h for h in headers):
        score += 3
    if any("VALOR DA NOTA DE DEBITO" in h or "VALOR NOTA DE DEBITO" in h for h in headers):
        score += 3
    if any("BRUTO NFE" in h or "BRUTO NF-E" in h for h in headers):
        score += 2
    if any("LIQUIDO" in h for h in headers):
        score += 2
    if any("DEVIDO NO MES" in h for h in headers):
        score += 2
    if any("VALOR POR EXTENSO" in h for h in headers):
        score += 1
    return score


def _select_main_monthly_table(section_content: str) -> dict[str, Any] | None:
    candidates = _find_markdown_tables(section_content)
    if not candidates:
        return None
    scored = sorted(candidates, key=lambda t: (_score_monthly_table(t["header_cells"]), len(t.get("data_lines", []))), reverse=True)
    best = scored[0]
    return best if _score_monthly_table(best["header_cells"]) >= 5 else None


def _find_header_positions(headers: list[str]) -> dict[str, int | None]:
    normalized = [_normalize_header_text(h) for h in headers]

    def first(predicate, start=0):
        for idx in range(start, len(normalized)):
            if predicate(normalized[idx]):
                return idx
        return None

    idx_part = first(lambda h: "PARTICIPANTES" in h)
    idx_quantum = first(lambda h: "QUANTUM" in h, (idx_part + 1) if idx_part is not None else 0)

    idx_nf_base = first(lambda h: "NOTA FISCAL" in h and "VALOR" not in h)
    idx_nf_final = first(lambda h: "VALOR DA NOTA FISCAL" in h or "VALOR NOTA FISCAL" in h)
    idx_nf_adj = first(lambda h: h.startswith("AJUST"), (idx_nf_base + 1) if idx_nf_base is not None else 0)
    if idx_nf_adj is not None and idx_nf_final is not None and idx_nf_adj > idx_nf_final:
        idx_nf_adj = None

    idx_nd_base = first(lambda h: "NOTA DE DEBITO" in h and "VALOR" not in h and "DEVIDO" not in h, (idx_nf_final + 1) if idx_nf_final is not None else 0)
    idx_nd_adj_entr = first(lambda h: "AJUSTES ENTRANTES" in h or ("ENTRANTES" in h and "AJUST" in h), (idx_nd_base + 1) if idx_nd_base is not None else 0)
    nd_adj_start = (idx_nd_adj_entr + 1) if idx_nd_adj_entr is not None else ((idx_nd_base + 1) if idx_nd_base is not None else 0)
    idx_nd_adj = first(lambda h: h.startswith("AJUST") and "ENTRANTE" not in h, nd_adj_start)
    idx_nd_final = first(lambda h: "VALOR DA NOTA DE DEBITO" in h or "VALOR NOTA DE DEBITO" in h, (idx_nd_adj + 1) if idx_nd_adj is not None else 0)

    idx_bruto = first(lambda h: "BRUTO NFE" in h or "BRUTO NF-E" in h)
    idx_irrf = first(lambda h: h == "IRRF" or " IRRF" in h)
    idx_pcc = first(lambda h: h == "PCC" or " PCC" in h)
    idx_liquido = first(lambda h: "LIQUIDO" in h)

    # Após LIQUIDO existe a referência/arquivo da NFE da NF.
    idx_ref_arquivo = first(lambda h: "REFERENCIA ARQUIVO" in h or "ARQUIVO NF" in h or "ARQUIVO NFE" in h or "REFERENCIA ARQUIVO NF" in h, (idx_liquido + 1) if idx_liquido is not None else 0)
    if idx_ref_arquivo is None and idx_liquido is not None:
        idx_ref_arquivo = idx_liquido + 1

    idx_nd_number = first(lambda h: h == "ND", (idx_ref_arquivo + 1) if idx_ref_arquivo is not None else ((idx_liquido + 1) if idx_liquido is not None else 0))
    idx_cod_nd = first(lambda h: "COD CLIENTE" in h, (idx_nd_number + 1) if idx_nd_number is not None else 0)
    idx_cliente_nd = first(lambda h: h == "CLIENTE", (idx_cod_nd + 1) if idx_cod_nd is not None else 0)
    idx_devido = first(lambda h: "DEVIDO NO MES" in h, (idx_cliente_nd + 1) if idx_cliente_nd is not None else 0)
    idx_multa = first(lambda h: "MULTA" in h or "JUROS DEVIDOS" in h, (idx_devido + 1) if idx_devido is not None else 0)
    idx_valor_total = first(lambda h: "VALOR TOTAL" in h, (idx_multa + 1) if idx_multa is not None else 0)
    idx_valor_extenso = first(lambda h: "VALOR POR EXTENSO" in h, (idx_valor_total + 1) if idx_valor_total is not None else 0)

    # O bloco NF (numero/codigo/cliente) aparece antes de BRUTO/IRRF/PCC/LIQUIDO.
    idx_nf_number = first(lambda h: h in {"NF", "NFF"} or h.startswith("NF ") or h.startswith("NFF"), (idx_nd_final + 1) if idx_nd_final is not None else 0)
    idx_cod_nf = first(lambda h: "COD CLIENTE" in h, (idx_nf_number + 1) if idx_nf_number is not None else 0)
    idx_cliente_nf = first(lambda h: h == "CLIENTE", (idx_cod_nf + 1) if idx_cod_nf is not None else 0)

    idx_ref_nfe = first(lambda h: "REFERENCIA NFE" in h or "ARQUIVO NFE" in h or "REF NFE" in h, (idx_valor_extenso + 1) if idx_valor_extenso is not None else 0)
    idx_ref_nd = first(lambda h: "REFERENCIA ND" in h or "ARQUIVO ND" in h or "REF ND" in h, (idx_ref_nfe + 1) if idx_ref_nfe is not None else ((idx_valor_extenso + 1) if idx_valor_extenso is not None else 0))
    if idx_valor_extenso is not None and idx_ref_nfe is None:
        idx_ref_nfe = idx_valor_extenso + 1
    if idx_valor_extenso is not None and idx_ref_nd is None:
        idx_ref_nd = idx_valor_extenso + 2

    compact_profile = _is_compact_month_profile(headers)
    minimal_profile = _is_minimal_month_profile(headers)
    compact_tail = _compact_month_tail_positions(normalized) if compact_profile else {}
    if compact_profile or minimal_profile:
        # Layouts compactos / mínimos de 2024: não há o bloco expandido de identificação documental.
        idx_nf_number = None
        idx_cod_nf = None
        idx_cliente_nf = None
        idx_bruto = None
        idx_irrf = None
        idx_pcc = None
        idx_liquido = None
        idx_ref_arquivo = None
        idx_nd_number = None
        idx_cod_nd = None
        idx_cliente_nd = None
        idx_devido = compact_tail.get('compact_nd_nf') if compact_profile else None
        idx_multa = compact_tail.get('compact_desconto') if compact_profile else None
        idx_valor_total = compact_tail.get('compact_final_mes') if compact_profile else None
        idx_valor_extenso = None
        idx_ref_nfe = None
        idx_ref_nd = None

    return {
        "participante": idx_part,
        "quantum": idx_quantum,
        "nf_base": idx_nf_base,
        "nf_ajustes": idx_nf_adj,
        "nf_final": idx_nf_final,
        "nd_base": idx_nd_base,
        "nd_ajustes_entrantes": idx_nd_adj_entr,
        "nd_ajustes": idx_nd_adj,
        "nd_final": idx_nd_final,
        "numero_nf": idx_nf_number,
        "cod_cliente_nf": idx_cod_nf,
        "cliente_nf": idx_cliente_nf,
        "bruto_nfe": idx_bruto,
        "irrf": idx_irrf,
        "pcc": idx_pcc,
        "liquido": idx_liquido,
        "referencia_arquivo": idx_ref_arquivo,
        "numero_nd": idx_nd_number,
        "cod_cliente_nd": idx_cod_nd,
        "cliente_nd": idx_cliente_nd,
        "devido_no_mes": idx_devido,
        "multa_juros_devidos": idx_multa,
        "valor_total": idx_valor_total,
        "valor_por_extenso": idx_valor_extenso,
        "referencia_nfe": idx_ref_nfe,
        "referencia_nd": idx_ref_nd,
        "compact_profile": compact_profile,
        "minimal_profile": minimal_profile,
        "compact_nd_nf": compact_tail.get('compact_nd_nf'),
        "compact_desconto": compact_tail.get('compact_desconto'),
        "compact_final_mes": compact_tail.get('compact_final_mes'),
        "compact_nf_acumulado": compact_tail.get('compact_nf_acumulado'),
        "compact_nd_acumulado": compact_tail.get('compact_nd_acumulado'),
        "compact_final_acumulado": compact_tail.get('compact_final_acumulado'),
    }


def _get_cell(cells: list[str], idx: int | None) -> str | None:
    if idx is None or idx < 0 or idx >= len(cells):
        return None
    return cells[idx].strip()


def _count_participants_from_section(section_content: str) -> int | None:
    """
    Contagem oficial de participantes do rateio.

    Regra: contar ÚNICA E EXCLUSIVAMENTE as strings concretas da coluna
    'Participantes', entre o rótulo da tabela e a linha 'TOTAIS'.
    """
    table = _select_main_monthly_table(section_content)
    if not table:
        return None
    table = _canonicalize_monthly_table(table)
    positions = _find_header_positions(table["header_cells"])
    part_idx = positions.get("participante")
    if part_idx is None:
        return None
    count = 0
    for line in table["data_lines"]:
        cells = _realign_month_row(_split_markdown_row(line), part_idx, len(table["header_cells"]))
        participant_cell = _get_cell(cells, part_idx)
        norm = _normalize_text_token(participant_cell or "")
        if norm in {"TOTAIS", "TOTAL", "TOTAL GERAL"} or _row_contains_footer_marker(cells):
            break
        if _is_valid_month_participant_row(cells, positions):
            count += 1
    if count > 0:
        logger.info("_count_participants_from_section: coluna 'Participantes' → %d participantes.", count)
        return count
    return None


# ---------------------------------------------------------------------------
# QUANTUM / metadados auxiliares
# ---------------------------------------------------------------------------


def _build_quantum_excerpt(section_content: str, max_lines: int = 24) -> str:
    lines = section_content.splitlines()
    if not lines:
        return ""
    excerpt = lines[:max_lines]
    return "\n".join(excerpt)


def _build_quantum_context(
    quantum_result: dict,
    quantum_section: dict | None,
    context_budget: int = CONTEXT_BUDGET,
    warning_sink: list[str] | None = None,
    obs: ObservabilityContext | None = None,
) -> str:
    blocks: list[str] = []
    structured_quantum = quantum_result.get("quantum") if isinstance(quantum_result, dict) else None
    if structured_quantum:
        compact = json.dumps({"quantum": structured_quantum}, ensure_ascii=False, separators=(",", ":"))
        blocks.append("[QUANTUM ESTRUTURADO]\n" + compact)
    if quantum_section:
        excerpt = _build_quantum_excerpt(quantum_section.get("content", ""))
        if excerpt.strip():
            blocks.append("[QUANTUM EXCERTO]\n" + excerpt)
    context = "\n\n".join(blocks).strip()
    if len(context) > context_budget:
        marker = "\n[... truncado ...]"
        context = context[: max(0, context_budget - len(marker))] + marker
    if obs is not None:
        _obs_attr(obs, "quantum_context_chars", len(context))
        _obs_event(obs, "rateio/quantum_context", "Contexto de QUANTUM construído.", chars=len(context))
    return context


def _extract_quantum(
    section: dict,
    schema: dict,
    client: PeersBrainOpenAI,
    model: str,
    max_retries: int = MAX_RETRIES,
    warning_sink: list[str] | None = None,
) -> dict:
    exemplo = schema.get("exemplo", {})
    field_schema = {"quantum": schema.get("quantum", {})}
    field_exemplo = {"quantum": exemplo.get("quantum") or {}}

    notes = _collect_extraction_notes(field_schema)
    special = "## Notas de extração\n" + "\n".join(f"- {n}" for n in notes) if notes else ""
    schema_clean = _strip_control_keys(field_schema)
    exemplo_clean = _strip_control_keys(field_exemplo)
    user_prompt = _build_extraction_prompt(
        text=section["content"],
        schema=schema_clean,
        exemplo=exemplo_clean,
        section_hint="rateio/quantum",
        special_instructions=special,
    )
    raw = _call_llm(client, model, _EXTRACTION_SYSTEM, user_prompt, label="rateio/quantum", max_retries=max_retries)
    validation = _parse_validate_and_conform_llm_response(
        raw=raw,
        expected_schema=schema_clean,
        label="rateio/quantum",
        required_top_level_keys=["quantum"],
    )
    for msg in validation.warnings:
        logger.warning("Validação estrutural | rateio/quantum | %s", msg)
        if warning_sink is not None:
            warning_sink.append(f"rateio/quantum: {msg}")
    return validation.payload


def _extract_rateio_oidf(
    section: dict,
    schema: dict,
    client: PeersBrainOpenAI,
    model: str,
    max_retries: int = MAX_RETRIES,
    warning_sink: list[str] | None = None,
) -> dict:
    exemplo = schema.get("exemplo", {})
    field_schema = {"rateio_oidf": schema.get("rateio_oidf", {})}
    field_exemplo = {"rateio_oidf": exemplo.get("rateio_oidf") or {}}
    notes = _collect_extraction_notes(field_schema)
    special = "## Notas de extração\n" + "\n".join(f"- {n}" for n in notes) if notes else ""
    schema_clean = _strip_control_keys(field_schema)
    exemplo_clean = _strip_control_keys(field_exemplo)
    user_prompt = _build_extraction_prompt(
        text=section["content"],
        schema=schema_clean,
        exemplo=exemplo_clean,
        section_hint="rateio/rateio_oidf",
        special_instructions=special,
    )
    raw = _call_llm(client, model, _EXTRACTION_SYSTEM, user_prompt, label="rateio/rateio_oidf", max_retries=max_retries)
    validation = _parse_validate_and_conform_llm_response(
        raw=raw,
        expected_schema=schema_clean,
        label="rateio/rateio_oidf",
        required_top_level_keys=["rateio_oidf"],
    )
    for msg in validation.warnings:
        logger.warning("Validação estrutural | rateio/rateio_oidf | %s", msg)
        if warning_sink is not None:
            warning_sink.append(f"rateio/rateio_oidf: {msg}")
    return validation.payload


def _extract_resumo(
    section: dict,
    schema: dict,
    client: PeersBrainOpenAI,
    model: str,
    max_retries: int = MAX_RETRIES,
    warning_sink: list[str] | None = None,
) -> dict:
    exemplo = schema.get("exemplo", {})
    field_schema = {"resumo": schema.get("resumo", {})}
    field_exemplo = {"resumo": exemplo.get("resumo") or {}}
    schema_clean = _strip_control_keys(field_schema)
    exemplo_clean = _strip_control_keys(field_exemplo)
    user_prompt = _build_extraction_prompt(
        text=section["content"],
        schema=schema_clean,
        exemplo=exemplo_clean,
        section_hint="rateio/resumo",
        special_instructions="",
    )
    raw = _call_llm(client, model, _EXTRACTION_SYSTEM, user_prompt, label="rateio/resumo", max_retries=max_retries)
    validation = _parse_validate_and_conform_llm_response(
        raw=raw,
        expected_schema=schema_clean,
        label="rateio/resumo",
        required_top_level_keys=["resumo"],
    )
    for msg in validation.warnings:
        logger.warning("Validação estrutural | rateio/resumo | %s", msg)
        if warning_sink is not None:
            warning_sink.append(f"rateio/resumo: {msg}")
    return validation.payload


def _extract_metadados_llm(
    section_content: str,
    schema: dict,
    client: PeersBrainOpenAI,
    model: str,
    max_retries: int = MAX_RETRIES,
    warning_sink: list[str] | None = None,
) -> dict:
    exemplo = schema.get("exemplo", {})
    field_schema = {"metadados": schema.get("metadados", {})}
    field_exemplo = {"metadados": exemplo.get("metadados") or {}}
    extra = (
        "## Instrução especial\n"
        "- `metadados.mes_vigente`: use o mês MAIS RECENTE presente no documento."
    )
    schema_clean = _strip_control_keys(field_schema)
    exemplo_clean = _strip_control_keys(field_exemplo)
    user_prompt = _build_extraction_prompt(
        text=section_content,
        schema=schema_clean,
        exemplo=exemplo_clean,
        section_hint="rateio/metadados",
        special_instructions=extra,
    )
    raw = _call_llm(client, model, _EXTRACTION_SYSTEM, user_prompt, label="rateio/metadados", max_retries=max_retries)
    validation = _parse_validate_and_conform_llm_response(
        raw=raw,
        expected_schema=schema_clean,
        label="rateio/metadados",
        required_top_level_keys=["metadados"],
    )
    for msg in validation.warnings:
        logger.warning("Validação estrutural | rateio/metadados | %s", msg)
        if warning_sink is not None:
            warning_sink.append(f"rateio/metadados: {msg}")
    return validation.payload


def _extract_with_model_fallback(extractor, *, model: str, fallback_model: str, **kwargs) -> dict:
    try:
        return extractor(model=model, **kwargs)
    except Exception as exc:
        if fallback_model and fallback_model != model:
            logger.warning("Falha com modelo '%s' (%s). Tentando fallback '%s'.", model, exc, fallback_model)
            return extractor(model=fallback_model, **kwargs)
        raise




def _clean_quantum_result(quantum_result: dict) -> dict:
    """Remove linhas não participantes, como TOTAL/TOTAIS, do payload de quantum."""
    if not isinstance(quantum_result, dict):
        return quantum_result
    quantum = quantum_result.get("quantum")
    if not isinstance(quantum, dict):
        return quantum_result
    participants = quantum.get("participantes")
    if not isinstance(participants, list):
        return quantum_result

    cleaned: list[dict] = []
    for item in participants:
        if not isinstance(item, dict):
            continue
        name_norm = _normalize_text_token(item.get("nome", ""))
        if name_norm in {"TOTAL", "TOTAIS"}:
            continue
        cleaned.append(item)

    quantum["participantes"] = cleaned
    quantum_result["quantum"] = quantum
    return quantum_result


def _build_quantum_lookup(quantum_result: dict) -> dict[str, float]:
    lookup: dict[str, float] = {}
    quantum = quantum_result.get("quantum", {}) if isinstance(quantum_result, dict) else {}
    participants = quantum.get("participantes", []) if isinstance(quantum, dict) else []
    for item in participants:
        if not isinstance(item, dict):
            continue
        name = _normalize_text_token(item.get("nome", ""))
        if not name:
            continue
        proportion = None
        scenario_keys = sorted([k for k in item.keys() if str(k).startswith("cenario_")])
        for sc in reversed(scenario_keys):
            sc_data = item.get(sc)
            if isinstance(sc_data, dict) and sc_data.get("proporcionalidade") is not None:
                proportion = _parse_number(sc_data.get("proporcionalidade"))
                if proportion is not None:
                    break
        if proportion is not None:
            lookup[name] = proportion
    return lookup


# ---------------------------------------------------------------------------
# Parsing determinístico das abas mensais
# ---------------------------------------------------------------------------


def _extract_context_lines_for_month_header(section_content: str, table: dict[str, Any] | None) -> list[str]:
    lines = section_content.splitlines()
    if not table:
        return lines[:20]
    start = 1
    end = table.get("start_line", len(lines))
    return [ln.strip() for ln in lines[start:end] if ln.strip()]


def _extract_taxas_from_preamble(lines: list[str]) -> dict[str, float | None]:
    irrf = None
    pcc = None
    for line in lines:
        tokens = re.findall(r"\(?-?\d[\d.,]*\)?%?", line)
        values: list[float] = []
        for tok in tokens:
            perc = tok.endswith('%')
            num = _parse_number(tok[:-1] if perc else tok)
            if num is None:
                continue
            if perc and num > 1:
                num = num / 100.0
            values.append(num)
        small = [n for n in values if 0 < n < 1]
        if len(small) >= 2:
            irrf, pcc = small[0], small[1]
            break
        if '%' in line:
            perc_like = [n / 100.0 for n in values if 1 <= n <= 100]
            if len(perc_like) >= 2:
                irrf, pcc = perc_like[0], perc_like[1]
                break
    return {"irrf": irrf, "pcc": pcc}


def _extract_cycle_from_lines(lines: list[str]) -> int | None:
    for line in lines:
        norm = _normalize_text_token(line)
        if "CICLO" not in norm:
            continue
        after = norm.split("CICLO", 1)[1]
        m = re.search(r"(\d{1,2})", after)
        if m:
            return int(m.group(1))
    return None


def _find_best_sum_triplet(values: list[float]) -> tuple[float, float, float] | None:
    from itertools import combinations
    positives = [abs(v) for v in values if v is not None and abs(v) > 1]
    best = None
    best_key = None
    for combo in combinations(positives, 3):
        a, b, c = sorted(combo)
        diff = abs((a + b) - c)
        tol = max(0.05, c * 0.01)
        if diff <= tol:
            key = (diff, -c)
            if best_key is None or key < best_key:
                best = (a, b, c)
                best_key = key
    return best


def _extract_totais_from_preamble(lines: list[str]) -> dict[str, Any]:
    candidate_lines: list[list[float]] = []
    all_numbers: list[float] = []
    for line in lines:
        norm = _normalize_text_token(line)
        if "PARTICIPANTES" in norm:
            continue
        nums = [_parse_number(x) for x in re.findall(r"\(?-?\d[\d.,]*\)?", line)]
        nums = [n for n in nums if n is not None and abs(n) > 1]
        if nums:
            candidate_lines.append(nums)
            all_numbers.extend(nums)
    triplet = None
    for nums in candidate_lines:
        triplet = _find_best_sum_triplet(nums)
        if triplet:
            break
    if triplet is None:
        triplet = _find_best_sum_triplet(all_numbers)
    if triplet is not None:
        total_nf, valor_nd_base, total_rateio = triplet
    else:
        ordered = sorted([abs(n) for n in all_numbers], reverse=True)
        total_rateio = ordered[0] if len(ordered) >= 1 else None
        valor_nd_base = ordered[1] if len(ordered) >= 2 else None
        total_nf = ordered[2] if len(ordered) >= 3 else None
    return {
        "total_nf": total_nf,
        "valor_nd_base": valor_nd_base,
        "total_rateio": total_rateio,
        "valor_nf_base": total_nf,
        "ciclo": _extract_cycle_from_lines(lines) or 0,
        "desconto_valor_caixa": None,
        "multa_juros": None,
    }


def _month_header_valid(month_payload: dict[str, Any]) -> bool:
    totais = month_payload.get("totais", {}) if isinstance(month_payload, dict) else {}
    taxas = month_payload.get("taxas", {}) if isinstance(month_payload, dict) else {}
    total_nf = _parse_number(totais.get("total_nf"))
    valor_nd_base = _parse_number(totais.get("valor_nd_base"))
    total_rateio = _parse_number(totais.get("total_rateio"))
    if total_nf is None or valor_nd_base is None or total_rateio is None:
        return False
    if abs((total_nf + valor_nd_base) - total_rateio) > max(0.05, total_rateio * 0.01):
        return False
    irrf = _parse_number(taxas.get("irrf"))
    pcc = _parse_number(taxas.get("pcc"))
    if irrf is None or pcc is None or irrf <= 0 or pcc <= 0:
        return False
    return True


def _build_month_header_excerpt(section: dict, table: dict[str, Any] | None) -> str:
    lines = section.get("content", "").splitlines()
    if not lines:
        return section.get("content", "")
    if table is None:
        return "\n".join(lines[:20])
    end = min(len(lines), table.get("start_line", 0) + 1)
    excerpt = lines[:end]
    if table.get("data_lines"):
        excerpt.extend(table["data_lines"][:1])
    return "\n".join(excerpt)


def _extract_month_header_llm(
    section: dict,
    table: dict[str, Any] | None,
    schema: dict,
    client: PeersBrainOpenAI,
    model: str,
    max_retries: int = MAX_RETRIES,
    warning_sink: list[str] | None = None,
) -> dict:
    meses_schema = schema.get("meses", {})
    item_schema = (meses_schema.get("items") if isinstance(meses_schema, dict) else None) or {}
    field_schema = {"meses": [{
        "mes": item_schema.get("mes", {}),
        "numero_mes": item_schema.get("numero_mes", {}),
        "totais": item_schema.get("totais", {}),
        "taxas": item_schema.get("taxas", {}),
    }]}
    exemplo_meses = schema.get("exemplo", {}).get("meses", [])
    field_exemplo = {"meses": [exemplo_meses[0]] if exemplo_meses else []}
    schema_clean = _strip_control_keys(field_schema)
    exemplo_clean = _strip_control_keys(field_exemplo)
    special = (
        "## Instrução especial\n"
        "- Extraia SOMENTE os campos do cabeçalho mensal: `mes`, `numero_mes`, `totais`, `taxas`.\n"
        "- NÃO extraia participantes.\n"
        "- Para `totais`, use a regra: `total_rateio = total_nf + valor_nd_base`; o maior valor é `total_rateio`.\n"
        "- Para `taxas`, procure alíquotas como 0.015 / 0.0465 ou 1,50% / 4,65%."
    )
    user_prompt = _build_extraction_prompt(
        text=_build_month_header_excerpt(section, table),
        schema=schema_clean,
        exemplo=exemplo_clean,
        section_hint=f"rateio/month_header/{section.get('name', '')}",
        special_instructions=special,
    )
    raw = _call_llm(client, model, _EXTRACTION_SYSTEM, user_prompt, label=f"rateio/month_header/{section.get('name', '')}", max_retries=max_retries)
    validation = _parse_validate_and_conform_llm_response(
        raw=raw,
        expected_schema=schema_clean,
        label=f"rateio/month_header/{section.get('name', '')}",
        required_top_level_keys=["meses"],
    )
    for msg in validation.warnings:
        logger.warning("Validação estrutural | rateio/month_header/%s | %s", section.get("name", ""), msg)
        if warning_sink is not None:
            warning_sink.append(f"rateio/month_header/{section.get('name', '')}: {msg}")
    payload = validation.payload
    meses = payload.get("meses") if isinstance(payload, dict) else None
    if isinstance(meses, list) and meses:
        return meses[0]
    return {}


def _merge_header_payload(det: dict, llm: dict | None) -> dict:
    merged = dict(det or {})
    llm = llm or {}
    if not merged.get("mes") and llm.get("mes"):
        merged["mes"] = llm.get("mes")
    if merged.get("numero_mes") is None and llm.get("numero_mes") is not None:
        merged["numero_mes"] = llm.get("numero_mes")
    det_totais = merged.get("totais", {}) if isinstance(merged.get("totais"), dict) else {}
    llm_totais = llm.get("totais", {}) if isinstance(llm.get("totais"), dict) else {}
    if not _month_header_valid({"totais": det_totais, "taxas": merged.get("taxas", {})}):
        det_totais = _merge_deep_prefer_first_non_null(llm_totais, det_totais)
    else:
        det_totais = _merge_deep_prefer_first_non_null(det_totais, llm_totais)
    merged["totais"] = det_totais
    det_taxas = merged.get("taxas", {}) if isinstance(merged.get("taxas"), dict) else {}
    llm_taxas = llm.get("taxas", {}) if isinstance(llm.get("taxas"), dict) else {}
    if _parse_number(det_taxas.get("irrf")) in {None, 0.0} or _parse_number(det_taxas.get("pcc")) in {None, 0.0}:
        det_taxas = _merge_deep_prefer_first_non_null(llm_taxas, det_taxas)
    else:
        det_taxas = _merge_deep_prefer_first_non_null(det_taxas, llm_taxas)
    merged["taxas"] = det_taxas
    return merged


def _build_participant_from_row(
    cells: list[str],
    positions: dict[str, int | None],
    quantum_lookup: dict[str, float],
    row_index: int = 0,
    month_label: str = '',
) -> dict:
    name = _string_or_none(_get_cell(cells, positions.get("participante")))
    normalized_name = _normalize_text_token(name or "")

    quantum = _parse_number(_get_cell(cells, positions.get("quantum")))
    if quantum is None and normalized_name:
        quantum = quantum_lookup.get(normalized_name)
    if quantum is None and normalized_name:
        quantum = 0.0

    nf_cod = _string_or_none(_get_cell(cells, positions.get("cod_cliente_nf")))
    nd_cod = _string_or_none(_get_cell(cells, positions.get("cod_cliente_nd")))
    ref_arquivo = _string_or_none(_get_cell(cells, positions.get("referencia_arquivo")))
    ref_nfe = _string_or_none(_get_cell(cells, positions.get("referencia_nfe")))
    ref_nd = _string_or_none(_get_cell(cells, positions.get("referencia_nd")))

    compact_profile = bool(positions.get("compact_profile"))
    minimal_profile = bool(positions.get("minimal_profile"))
    reduced_profile = compact_profile or minimal_profile
    compact_id = re.sub(r'[^A-Z0-9]', '', _normalize_text_token(month_label or 'MES'))[:12] or 'MES'
    synthetic_stub = f"{compact_id}-{row_index:03d}"

    nf_num = _string_or_none(_get_cell(cells, positions.get("numero_nf")))
    nd_num = _string_or_none(_get_cell(cells, positions.get("numero_nd")))
    if reduced_profile:
        nf_num = nf_num or "MISSING DATA"
        nd_num = nd_num or "MISSING DATA"
        nf_cod = nf_cod or nd_cod or "MISSING DATA"
        nd_cod = nd_cod or nf_cod or "MISSING DATA"
        ref_arquivo = ref_arquivo or "MISSING DATA"
        ref_nfe = ref_nfe or "MISSING DATA"
        ref_nd = ref_nd or "MISSING DATA"

    nf_final = _parse_number(_get_cell(cells, positions.get("nf_final")), zero_if_blank=True)
    nd_final = _parse_number(_get_cell(cells, positions.get("nd_final")), zero_if_blank=True)
    bruto_nfe = _parse_number(_get_cell(cells, positions.get("bruto_nfe")))
    irrf = _parse_number(_get_cell(cells, positions.get("irrf")))
    pcc = _parse_number(_get_cell(cells, positions.get("pcc")))
    liquido = _parse_number(_get_cell(cells, positions.get("liquido")))

    devido_no_mes = _parse_number(_get_cell(cells, positions.get("devido_no_mes")))
    multa_juros = _parse_number(_get_cell(cells, positions.get("multa_juros_devidos")))
    valor_total = _parse_number(_get_cell(cells, positions.get("valor_total")))

    # Em alguns layouts de 2025, quando a coluna `MULTA/JUROS DEVIDOS` está vazia,
    # o parser da cauda detalhada de ND pode "andar" uma coluna para a esquerda:
    #   devido_no_mes = valor correto
    #   multa_juros_devidos = valor_total
    #   valor_total = vazio/0
    # Ex.: ND4833 (ALLIANZ) no ciclo 04-2025.
    # Nesses casos, a semântica correta é multa_juros = 0 e valor_total = devido_no_mes.
    if not reduced_profile:
        nd_anchor = nd_final if nd_final not in {None, 0.0} else None
        if (valor_total in {None, 0.0}) and (multa_juros is not None):
            if devido_no_mes is not None and abs(multa_juros - devido_no_mes) <= 0.02:
                valor_total = devido_no_mes
                multa_juros = 0.0
            elif nd_anchor is not None and abs(multa_juros - nd_anchor) <= 0.02:
                if devido_no_mes is None or abs(devido_no_mes - nd_anchor) <= 0.02:
                    devido_no_mes = nd_anchor
                    valor_total = nd_anchor
                    multa_juros = 0.0
        # Se a multa vier vazia e o total também não vier populado, o total válido é o próprio devido.
        if (valor_total in {None, 0.0}) and (devido_no_mes is not None) and (multa_juros in {None, 0.0}):
            valor_total = devido_no_mes
        # Se o devido vier vazio, mas o valor final da ND estiver correto, use-o como âncora.
        if devido_no_mes is None and nd_anchor is not None:
            devido_no_mes = nd_anchor

    if reduced_profile:
        # Nos layouts compactos / mínimos de 2024, os campos documentais detalhados não existem na linha.
        # Derivamos os campos numéricos mínimos a partir do que a linha realmente carrega.
        if positions.get("bruto_nfe") is None or bruto_nfe is None:
            bruto_nfe = nf_final
        if positions.get("irrf") is None or irrf is None:
            irrf = 0.0
        if positions.get("pcc") is None or pcc is None:
            pcc = 0.0
        if positions.get("liquido") is None or liquido is None:
            liquido = nf_final
        if multa_juros is not None:
            multa_juros = abs(multa_juros)
        if devido_no_mes is None:
            devido_no_mes = nd_final
        if multa_juros is None:
            multa_juros = 0.0
        if valor_total is None:
            base_due = devido_no_mes if devido_no_mes is not None else nd_final
            valor_total = (base_due or 0.0) + (multa_juros or 0.0)

    bruto_nfe = 0.0 if bruto_nfe is None else bruto_nfe
    irrf = 0.0 if irrf is None else irrf
    pcc = 0.0 if pcc is None else pcc
    liquido = 0.0 if liquido is None else liquido
    devido_no_mes = 0.0 if devido_no_mes is None else devido_no_mes
    multa_juros = 0.0 if multa_juros is None else multa_juros
    valor_total = 0.0 if valor_total is None else valor_total

    participante = {
        "nome": name,
        "quantum": quantum,
        "nota_fiscal": {
            "valor_base": _parse_number(_get_cell(cells, positions.get("nf_base")), zero_if_blank=True),
            "ajustes": _parse_number(_get_cell(cells, positions.get("nf_ajustes")), zero_if_blank=True),
            "valor_final": nf_final,
            "numero_nf": nf_num,
            "cod_cliente": nf_cod or nd_cod,
            "bruto_nfe": bruto_nfe,
            "irrf": irrf,
            "pcc": pcc,
            "liquido": liquido,
            "referencia_arquivo": ref_arquivo,
        },
        "nota_debito": {
            "valor_base": _parse_number(_get_cell(cells, positions.get("nd_base")), zero_if_blank=True),
            "ajustes_entrantes": _parse_number(_get_cell(cells, positions.get("nd_ajustes_entrantes")), zero_if_blank=True),
            "ajustes": _parse_number(_get_cell(cells, positions.get("nd_ajustes")), zero_if_blank=True),
            "valor_final": nd_final,
            "numero_nd": nd_num,
            "cod_cliente": nd_cod or nf_cod,
            "devido_no_mes": devido_no_mes,
            "multa_juros_devidos": multa_juros,
            "valor_total": valor_total,
            "valor_por_extenso": (_string_or_none(_get_cell(cells, positions.get("valor_por_extenso"))) or ("MISSING DATA" if reduced_profile else None)),
            "referencia_nfe": ref_nfe,
            "referencia_nd": ref_nd,
        },
    }
    return participante


def _participant_missing_paths(participant: dict) -> list[str]:
    missing: list[str] = []
    for path in _MANDATORY_PARTICIPANT_PATHS:
        cursor: Any = participant
        for part in path.split("."):
            if not isinstance(cursor, dict) or part not in cursor:
                cursor = None
                break
            cursor = cursor.get(part)
        if _value_missing(cursor):
            missing.append(path)
    return missing


def _extract_monthly_section_deterministic(
    section: dict,
    quantum_lookup: dict[str, float],
    schema: dict,
    client: PeersBrainOpenAI,
    model: str,
    max_retries: int = MAX_RETRIES,
    warning_sink: list[str] | None = None,
    obs: ObservabilityContext | None = None,
) -> tuple[dict | None, dict[str, Any]]:
    content = section.get("content", "")
    name = section.get("name", "")
    table = _select_main_monthly_table(content)
    if not table:
        diag = {"section": name, "expected_participants": 0, "parsed_participants": 0, "complete_participants": 0, "missing_fields_total": 0, "failed": True, "reasons": ["Tabela mensal principal não encontrada."]}
        return None, diag

    table = _canonicalize_monthly_table(table)
    positions = _find_header_positions(table["header_cells"])
    participant_idx = positions.get("participante")
    if participant_idx is None:
        diag = {"section": name, "expected_participants": 0, "parsed_participants": 0, "complete_participants": 0, "missing_fields_total": 0, "failed": True, "reasons": ["Coluna 'Participantes' não encontrada na tabela mensal."]}
        return None, diag

    sample_rows = []
    for raw_line in table["data_lines"][:8]:
        row = _realign_month_row(_split_markdown_row(raw_line), participant_idx, len(table["header_cells"]))
        sample_rows.append(row)
    positions = _refine_header_positions(table["header_cells"], positions, sample_rows)
    participant_idx = positions.get("participante")

    expected_count = _count_participants_from_section(content) or 0
    preamble_lines = _extract_context_lines_for_month_header(content, table)

    participants: list[dict] = []
    participant_missing: dict[str, list[str]] = {}
    raw_row_count = 0
    for line in table["data_lines"]:
        cells = _realign_month_row(_split_markdown_row(line), participant_idx, len(table["header_cells"]))
        participant_cell = _get_cell(cells, participant_idx)
        norm = _normalize_text_token(participant_cell or "")
        if norm in {"TOTAIS", "TOTAL", "TOTAL GERAL"} or _row_contains_footer_marker(cells):
            break
        if not _is_valid_month_participant_row(cells, positions):
            continue
        raw_row_count += 1
        participant = _build_participant_from_row(cells, positions, quantum_lookup, row_index=raw_row_count, month_label=name)
        participants.append(participant)
        missing = _participant_missing_paths(participant)
        if missing:
            participant_missing[participant.get("nome") or f"row_{raw_row_count}"] = missing

    month_ident = _parse_month_identity(name, content) or {}
    header_det = {
        "mes": _canonical_month_label(name, content),
        "numero_mes": month_ident.get("month"),
        "totais": _extract_totais_from_preamble(preamble_lines),
        "taxas": _extract_taxas_from_preamble(preamble_lines),
    }
    header_payload = header_det
    if not _month_header_valid(header_det):
        try:
            header_llm = _extract_with_model_fallback(
                _extract_month_header_llm,
                section=section,
                table=table,
                schema=schema,
                client=client,
                model=model,
                fallback_model=MODEL,
                max_retries=max_retries,
                warning_sink=warning_sink,
            )
            header_payload = _merge_header_payload(header_det, header_llm)
        except Exception as exc:
            if warning_sink is not None:
                warning_sink.append(f"rateio/month_header/{name}: fallback LLM falhou: {exc}")
            logger.warning("rateio/month_header/%s: fallback LLM falhou: %s", name, exc)

    reduced_profile = bool(positions.get("compact_profile")) or bool(positions.get("minimal_profile"))
    if reduced_profile:
        totais_hdr = header_payload.get("totais", {}) if isinstance(header_payload.get("totais"), dict) else {}
        taxas_hdr = header_payload.get("taxas", {}) if isinstance(header_payload.get("taxas"), dict) else {}
        total_nf_hdr = _parse_number(totais_hdr.get("total_nf"))
        valor_nd_hdr = _parse_number(totais_hdr.get("valor_nd_base"))
        total_rateio_hdr = _parse_number(totais_hdr.get("total_rateio"))
        if total_nf_hdr is not None and valor_nd_hdr is not None:
            expected_total = total_nf_hdr + valor_nd_hdr
            if total_rateio_hdr is None or abs(expected_total - total_rateio_hdr) > max(0.05, expected_total * 0.01):
                totais_hdr["total_rateio"] = expected_total
            if _parse_number(totais_hdr.get("valor_nf_base")) is None:
                totais_hdr["valor_nf_base"] = total_nf_hdr
        if _parse_number(taxas_hdr.get("irrf")) in {None, 0.0}:
            taxas_hdr["irrf"] = 0.015
        if _parse_number(taxas_hdr.get("pcc")) in {None, 0.0}:
            taxas_hdr["pcc"] = 0.0465
        header_payload["totais"] = totais_hdr
        header_payload["taxas"] = taxas_hdr

    # Reconciliação conservadora do cabeçalho mensal quando os participantes foram
    # lidos integralmente, mas o topo veio inconsistente/incompleto (caso 02FEV/2024).
    if participants and expected_count > 0 and raw_row_count == expected_count and not participant_missing and not _month_header_valid(header_payload):
        totais_hdr = header_payload.get("totais", {}) if isinstance(header_payload.get("totais"), dict) else {}
        taxas_hdr = header_payload.get("taxas", {}) if isinstance(header_payload.get("taxas"), dict) else {}

        soma_nf_final = round(sum(_parse_number(((p.get("nota_fiscal") or {}).get("valor_final"))) or 0.0 for p in participants), 12)
        soma_nd_base = round(sum(_parse_number(((p.get("nota_debito") or {}).get("valor_base"))) or 0.0 for p in participants), 12)
        # fallback caso a base da ND não exista mas o valor final exista
        if not soma_nd_base:
            soma_nd_base = round(sum(_parse_number(((p.get("nota_debito") or {}).get("valor_final"))) or 0.0 for p in participants), 12)

        if soma_nf_final > 0:
            totais_hdr["total_nf"] = soma_nf_final
            totais_hdr["valor_nf_base"] = soma_nf_final
        if soma_nd_base > 0:
            totais_hdr["valor_nd_base"] = soma_nd_base
        if _parse_number(totais_hdr.get("total_nf")) is not None and _parse_number(totais_hdr.get("valor_nd_base")) is not None:
            totais_hdr["total_rateio"] = (_parse_number(totais_hdr.get("total_nf")) or 0.0) + (_parse_number(totais_hdr.get("valor_nd_base")) or 0.0)

        if _parse_number(taxas_hdr.get("irrf")) in {None, 0.0}:
            taxas_hdr["irrf"] = 0.015
        if _parse_number(taxas_hdr.get("pcc")) in {None, 0.0}:
            taxas_hdr["pcc"] = 0.0465

        header_payload["totais"] = totais_hdr
        header_payload["taxas"] = taxas_hdr

    month_payload = {
        "mes": header_payload.get("mes") or _canonical_month_label(name, content),
        "numero_mes": header_payload.get("numero_mes") or month_ident.get("month"),
        "totais": header_payload.get("totais", {}),
        "taxas": header_payload.get("taxas", {}),
        "participantes": participants,
    }

    reasons: list[str] = []
    if expected_count <= 0:
        reasons.append("Contagem oficial de participantes não pôde ser determinada.")
    if raw_row_count != expected_count:
        reasons.append(f"Contagem divergente na aba: extraídos {raw_row_count} participantes, esperado {expected_count}.")
    if participant_missing:
        reasons.append(f"Há {len(participant_missing)} participantes com campos obrigatórios faltantes.")
    if not _month_header_valid(month_payload):
        reasons.append("Cabeçalho mensal (totais/taxas) inconsistente ou incompleto.")

    diag = {
        "section": name,
        "expected_participants": expected_count,
        "parsed_participants": raw_row_count,
        "complete_participants": raw_row_count - len(participant_missing),
        "missing_fields_total": sum(len(v) for v in participant_missing.values()),
        "participants_with_missing_fields": participant_missing,
        "positions": positions,
        "header_profile": table.get("profile"),
        "failed": bool(reasons),
        "reasons": reasons,
        "header_preview": header_payload,
    }

    if obs is not None:
        _obs_event(obs, "rateio/month_parse", f"Aba mensal '{name}' parseada deterministicamente.", expected_participants=expected_count, parsed_participants=raw_row_count, complete_participants=diag["complete_participants"], failed=diag["failed"])

    return month_payload, diag


# ---------------------------------------------------------------------------
# Metadados determinísticos
# ---------------------------------------------------------------------------


def _extract_year_from_markdown(markdown: str, month_payloads: list[dict] | None = None) -> int | None:
    years_4 = [int(y) for y in re.findall(r"\b20\d{2}\b", markdown)]
    if years_4:
        freq: dict[int, int] = {}
        for y in years_4:
            freq[y] = freq.get(y, 0) + 1
        return sorted(freq.items(), key=lambda kv: (-kv[1], -kv[0]))[0][0]
    refs = re.findall(r"\b(\d{2})_\d{2}_[^\s|]+", markdown)
    if refs:
        years = [2000 + int(y) for y in refs]
        freq: dict[int, int] = {}
        for y in years:
            freq[y] = freq.get(y, 0) + 1
        return sorted(freq.items(), key=lambda kv: (-kv[1], -kv[0]))[0][0]
    if month_payloads:
        for month in month_payloads:
            for p in month.get("participantes", []):
                ref = ((p.get("nota_fiscal") or {}).get("referencia_arquivo") or "")
                m = re.match(r"(\d{2})_\d{2}_", ref)
                if m:
                    return 2000 + int(m.group(1))
    return None


def _extract_bank_metadata(markdown: str) -> dict[str, Any]:
    clean = markdown.replace("\\|", "|")
    banco = agencia = conta = descricao = None
    for raw_line in clean.splitlines():
        if "Depósito em conta" not in raw_line and "Deposito em conta" not in raw_line:
            continue
        tokens = _split_bullet_tokens(raw_line) if "•" in raw_line else [raw_line]
        for token in tokens:
            if "Depósito em conta" not in token and "Deposito em conta" not in token:
                continue
            parts = re.split(r"Dep[oó]sito em conta:\s*", token, flags=re.IGNORECASE)
            rest = token
            if len(parts) >= 2:
                descricao_candidate = parts[0].strip(" -•|")
                if descricao_candidate:
                    descricao = descricao_candidate
                rest = parts[1]
            m_banco = re.search(r"Banco\s+([^|•\n]+)", rest, flags=re.IGNORECASE)
            m_ag = re.search(r"Ag\.?\s*([0-9.\-]+)", rest, flags=re.IGNORECASE)
            m_cc = re.search(r"Conta\s+Corrente\s*([0-9.\-]+)", rest, flags=re.IGNORECASE)
            banco = ("Banco " + m_banco.group(1).strip()) if m_banco else banco
            agencia = m_ag.group(1).strip() if m_ag else agencia
            conta = m_cc.group(1).strip() if m_cc else conta
            break
        if banco or descricao:
            break
    return {"banco": banco, "agencia": agencia, "conta_corrente": conta, "descricao_deposito": descricao}


def _extract_anomalias(markdown: str) -> list[dict[str, Any]]:
    anomalies: list[dict[str, Any]] = []
    for idx, line in enumerate(markdown.splitlines(), start=1):
        if "#REF!" in line:
            anomalies.append({"tipo": "#REF!", "localizacao": f"linha {idx}", "descricao": line.strip()})
    return anomalies


def _build_metadados_deterministic(
    markdown: str,
    monthly_sections: list[dict],
    month_payloads: list[dict] | None = None,
) -> dict[str, Any]:
    month_num = None
    mes_vigente = None
    total_participantes = None
    if month_payloads:
        valid_payloads = [m for m in month_payloads if isinstance(m, dict)]
        if valid_payloads:
            last = sorted(valid_payloads, key=lambda m: ((m.get('numero_mes') or 0), str(m.get('mes') or '')))[-1]
            month_num = last.get('numero_mes')
            mes_vigente = last.get('mes')
            # Regra solicitada: total_participantes deve refletir sempre o último mês disponível.
            total_participantes = None
            for section in monthly_sections:
                ident = _parse_month_identity(section.get("name", ""), section.get("content", "")) or {}
                if ident.get('month') == month_num:
                    total_participantes = _count_participants_from_section(section.get('content', ''))
                    break
            if total_participantes is None:
                total_participantes = len(last.get('participantes') or [])
    if month_num is None and monthly_sections:
        last = max(monthly_sections, key=lambda s: (_parse_month_identity(s.get("name", ""), s.get("content", "")) or {}).get('month') or 0)
        ident = _parse_month_identity(last.get("name", ""), last.get("content", "")) or {}
        month_num = ident.get("month")
        mes_vigente = _canonical_month_label(last.get("name", ""), last.get("content", ""))
        total_participantes = _count_participants_from_section(last.get("content", ""))
    year = _extract_year_from_markdown(markdown, month_payloads=month_payloads)
    competencia = f"{month_num:02d}/{year}" if month_num is not None and year is not None else None
    return {
        "competencia": competencia,
        "ano": year,
        "mes_vigente": mes_vigente,
        "total_participantes": total_participantes,
        "dados_bancarios": _extract_bank_metadata(markdown),
        "anomalias": _extract_anomalias(markdown),
    }


def _merge_deep_prefer_first_non_null(existing: Any, incoming: Any) -> Any:
    if isinstance(existing, dict) and isinstance(incoming, dict):
        merged = dict(existing)
        for key, value in incoming.items():
            merged[key] = _merge_deep_prefer_first_non_null(merged.get(key), value)
        return merged
    if existing is None or existing == "" or existing == [] or existing == {}:
        return incoming
    return existing


def _metadados_minimally_complete(metadados: dict[str, Any]) -> tuple[bool, list[str]]:
    missing: list[str] = []
    for key in ["competencia", "ano", "mes_vigente", "total_participantes"]:
        if _value_missing(metadados.get(key)):
            missing.append(key)
    return len(missing) == 0, missing


# ---------------------------------------------------------------------------
# Ponto de entrada público
# ---------------------------------------------------------------------------


def transpose(
    markdown: str,
    schema_file: str | None = None,
    auth_token: str | None = None,
    base_url: str = BASE_URL,
    model: str = RATEIO_DEFAULT_MODEL,
    schemas_dir: str | Path = SCHEMAS_DIR,
    max_retries: int = MAX_RETRIES,
    allow_schema_fallback: bool = False,
) -> TransposeResponse:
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
    logger.info("Schema solicitado para rateio: %s", schema_file or "(não informado — fallback legado)")
    logger.info("Modelo configurado para rateio: %s", model)

    schema = _load_schema(
        process_key="rateio",
        schemas_dir=Path(schemas_dir),
        schema_file=schema_file,
        allow_legacy_fallback=allow_schema_fallback,
    )
    if schema is None:
        msg = "Falha ao carregar schema de rateio."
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
    effective_schema_file = schema_meta["effective_schema_file"] or requested_schema or "__unknown__"
    exemplo = schema.get("exemplo", {})

    top_control = {
        "_section_hints", "_section_threshold", "_section_field_map",
        "_field_hints", "exemplo",
    }
    extraction_schema = {k: v for k, v in schema.items() if k not in top_control}

    client = PeersBrainOpenAI(auth_token=auth_token or "", base_url=base_url)

    all_sections = _parse_sections(sanitized)
    logger.info("Seções totais: %s", [s["name"] for s in all_sections])

    quantum_section: dict | None = None
    oidf_section: dict | None = None
    resumo_section: dict | None = None
    monthly_sections: list[dict] = []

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

    monthly_sections = _sort_monthly_sections_semantically(monthly_sections, warning_sink=warnings, obs=obs)

    logger.info(
        "quantum=%s | oidf=%s | resumo=%s | mensais=%d",
        quantum_section["name"] if quantum_section else "—",
        oidf_section["name"] if oidf_section else "—",
        resumo_section["name"] if resumo_section else "—",
        len(monthly_sections),
    )

    if not monthly_sections:
        msg = "Nenhuma seção mensal detectada para rateio."
        warnings.append(msg)
        errors.append(msg)

    quantum_result: dict = {}
    quantum_lookup: dict[str, float] = {}
    if quantum_section:
        try:
            quantum_result = _extract_with_model_fallback(
                _extract_quantum,
                section=quantum_section,
                schema=extraction_schema,
                client=client,
                model=model,
                fallback_model=MODEL,
                max_retries=max_retries,
                warning_sink=warnings,
            )
            quantum_result = _clean_quantum_result(quantum_result)
            quantum_lookup = _build_quantum_lookup(quantum_result)
            logger.info("QUANTUM extraído com %d participantes mapeados.", len(quantum_lookup))
        except Exception as exc:
            msg = f"Extração de quantum falhou: {exc}"
            logger.warning(msg)
            warnings.append(msg)
            _obs_warn(obs, "rateio/quantum", msg, warning_sink=warnings)

    quantum_context = _build_quantum_context(quantum_result, quantum_section, obs=obs, warning_sink=warnings)

    month_payloads: list[dict] = []
    month_diagnostics: dict[str, Any] = {}

    for section in monthly_sections:
        expected = _count_participants_from_section(section.get("content", ""))
        if expected is not None:
            logger.info("Aba '%s': %d participantes detectados deterministicamente.", section["name"], expected)

        month_payload, diag = _extract_monthly_section_deterministic(
            section=section,
            quantum_lookup=quantum_lookup,
            schema=extraction_schema,
            client=client,
            model=model,
            max_retries=max_retries,
            warning_sink=warnings,
            obs=obs,
        )
        month_diagnostics[section["name"]] = diag

        if month_payload is not None:
            month_payloads.append(month_payload)
            logger.info(
                "Aba '%s': %d participantes parseados deterministicamente (%d completos).",
                section["name"],
                diag.get("parsed_participants", 0),
                diag.get("complete_participants", 0),
            )
        else:
            logger.warning("Aba '%s': falha determinística completa na leitura.", section["name"])

    # Metadados: determinístico + complementação opcional via LLM.
    metadados_result = {"metadados": _build_metadados_deterministic(sanitized, monthly_sections, month_payloads=month_payloads)}
    metadados_ok, metadados_missing = _metadados_minimally_complete(metadados_result["metadados"])
    bank_meta = (metadados_result.get("metadados", {}).get("dados_bancarios") or {}) if isinstance(metadados_result.get("metadados"), dict) else {}
    should_try_meta_llm = (not metadados_ok) or any(_value_missing(bank_meta.get(k)) for k in ["banco", "agencia", "conta_corrente", "descricao_deposito"])
    if should_try_meta_llm and monthly_sections:
        try:
            llm_meta = _extract_with_model_fallback(
                _extract_metadados_llm,
                section_content=monthly_sections[-1]["content"],
                schema=extraction_schema,
                client=client,
                model=model,
                fallback_model=MODEL,
                max_retries=max_retries,
                warning_sink=warnings,
            )
            metadados_result = {
                "metadados": _merge_deep_prefer_first_non_null(
                    metadados_result.get("metadados", {}),
                    llm_meta.get("metadados", {}),
                )
            }
            metadados_ok, metadados_missing = _metadados_minimally_complete(metadados_result["metadados"])
        except Exception as exc:
            warnings.append(f"Complementação de metadados via LLM falhou: {exc}")

    if isinstance(metadados_result.get("metadados"), dict):
        bank_meta = metadados_result["metadados"].get("dados_bancarios")
        if not isinstance(bank_meta, dict):
            bank_meta = {}
        for key in ["banco", "agencia", "conta_corrente", "descricao_deposito"]:
            if _value_missing(bank_meta.get(key)):
                bank_meta[key] = "MISSING DATA"
        metadados_result["metadados"]["dados_bancarios"] = bank_meta

    oidf_result: dict = {}
    if oidf_section:
        try:
            oidf_result = _extract_with_model_fallback(
                _extract_rateio_oidf,
                section=oidf_section,
                schema=extraction_schema,
                client=client,
                model=model,
                fallback_model=MODEL,
                max_retries=max_retries,
                warning_sink=warnings,
            )
        except Exception as exc:
            warnings.append(f"Extração de rateio_oidf falhou: {exc}")

    resumo_result: dict = {}
    if resumo_section:
        try:
            resumo_result = _extract_with_model_fallback(
                _extract_resumo,
                section=resumo_section,
                schema=extraction_schema,
                client=client,
                model=model,
                fallback_model=MODEL,
                max_retries=max_retries,
                warning_sink=warnings,
            )
        except Exception as exc:
            warnings.append(f"Extração de resumo falhou: {exc}")

    result: dict[str, Any] = {
        "metadados": metadados_result.get("metadados", {}),
        "quantum": quantum_result.get("quantum", {}),
        "meses": month_payloads,
        "rateio_oidf": oidf_result.get("rateio_oidf", {}),
        "resumo": resumo_result.get("resumo", {}),
    }

    conformed_result = _finalize_payload_to_schema(result, schema)

    # Critério de sucesso endurecido.
    success = True
    if not metadados_ok:
        success = False
        errors.append(
            "Metadados incompletos: " + ", ".join(metadados_missing)
        )

    for month_name, diag in month_diagnostics.items():
        if diag.get("failed"):
            success = False
            reasons = diag.get("reasons", [])
            errors.append(f"{month_name}: " + " | ".join(reasons))

    if len(month_payloads) != len(monthly_sections):
        success = False
        errors.append(
            f"Quantidade de meses extraídos ({len(month_payloads)}) difere da quantidade de seções mensais detectadas ({len(monthly_sections)})."
        )

    _obs_attr(obs, "meses_count", len(month_payloads))
    _obs_attr(obs, "monthly_coverage", month_diagnostics)
    _obs_attr(obs, "metadados_missing", metadados_missing)
    _obs_event(obs, "rateio/final", "Validação final de cobertura concluída.", success=success)

    metadata = _observability_metadata(
        obs,
        {
            **schema_meta,
            "monthly_sections": [s["name"] for s in monthly_sections],
            "quantum_section": quantum_section["name"] if quantum_section else None,
            "oidf_section": oidf_section["name"] if oidf_section else None,
            "resumo_section": resumo_section["name"] if resumo_section else None,
            "meses_count": len(month_payloads),
            "markdown_chars": len(sanitized),
            "raw_top_level_keys": list(result.keys()),
            "conformed_top_level_keys": list(conformed_result.keys()),
            "monthly_diagnostics": month_diagnostics,
            "success_criteria": {
                "metadados_minimos": ["competencia", "ano", "mes_vigente", "total_participantes"],
                "participant_required_paths": list(_MANDATORY_PARTICIPANT_PATHS),
            },
            "model_used": model,
            "model_fallback": MODEL,
            "quantum_context_chars": len(quantum_context),
        },
    )

    logger.info(
        "Transposição de rateio concluída. success=%s | Campos de topo após conformidade: %s",
        success,
        list(conformed_result.keys()),
    )

    return _build_response(
        success=success,
        schema_file=effective_schema_file,
        data=conformed_result,
        warnings=warnings,
        errors=errors,
        metadata=metadata,
    )
