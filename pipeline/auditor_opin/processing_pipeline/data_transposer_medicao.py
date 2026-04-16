# pipeline/auditor-opin/data_transposer_medicao.py
"""
Transposer especializado para o processo de Medição.

Estratégia:
  1. Seleciona a seção "Orçado X Realizado" por sinais de conteúdo.
  2. LLM extrai apenas `metadados` (titulo, resumo_periodo, ciclos) das
     primeiras linhas da seção.
  3. Extração determinística de `itens_orcamentarios` via parsing direto
     da tabela MD, usando a coluna de hierarquia genérica (__nivel__ ou
     qualquer nome) para montar grupos/itens/subitens sem depender da LLM
     para a estrutura de itens.
"""

from __future__ import annotations
from .pipeline_contracts import TransposeResponse

import logging
import re
from pathlib import Path
from typing import Any

from peersbrain.wrappers.openai import PeersBrainOpenAI

from ._transposer_shared import (
    BASE_URL,
    MAX_CHUNK_CHARS,
    MAX_RETRIES,
    MODEL,
    SCHEMAS_DIR,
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
# Log específico do transposer de medição
# ---------------------------------------------------------------------------

_LOG_FILE = Path("logs/transposer_medicao.log")
_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

_med_handler = logging.FileHandler(_LOG_FILE, encoding="utf-8")
_med_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
)
logger.addHandler(_med_handler)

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
        process_key="medicao",
        process_label="Medição",
        schema_file=schema_file,
        data=data,
        warnings=warnings or [],
        errors=errors or [],
        metadata=metadata or {},
    )
    

# ---------------------------------------------------------------------------
# Configuração do snippet adaptativo para metadados
# ---------------------------------------------------------------------------

METADADOS_MAX_SNIPPET_LINES = 120
METADADOS_HEAD_DATA_LINES   = 18
METADADOS_TAIL_DATA_LINES   = 12
METADADOS_CONTEXT_RADIUS    = 1

_METADADOS_SIGNAL_PATTERNS = [
    re.compile(r"CICLO", re.IGNORECASE),
    re.compile(r"RESUMO DO PER[IÍ]ODO", re.IGNORECASE),
    re.compile(r"PER[IÍ]ODO", re.IGNORECASE),
    re.compile(r"COMPET[EÊ]NCIA", re.IGNORECASE),
    re.compile(r"VIGENTE", re.IGNORECASE),
    re.compile(r"MEDI[CÇ][AÃ]O", re.IGNORECASE),
    re.compile(r"OR[CÇ]ADO", re.IGNORECASE),
    re.compile(r"REALIZADO", re.IGNORECASE),
    re.compile(r"DELTA", re.IGNORECASE),
    re.compile(r"SALDO", re.IGNORECASE),
]

# ---------------------------------------------------------------------------
# Sinais de conteúdo para seleção da seção principal
# ---------------------------------------------------------------------------

MEDICAO_SIGNALS: list[tuple[str, int]] = [
    ("CICLO",               5),
    ("RESUMO DO PERÍODO",   4),
    ("MEDIÇÃO",             4),
    ("Itens Orçamentários", 3),
    ("ORÇADO",              2),
    ("REALIZADO",           2),
    ("DELTA",               2),
]


def _score_section(content: str) -> int:
    return sum(w for term, w in MEDICAO_SIGNALS if term in content)


def _select_medicao_section(sections: list[dict]) -> dict | None:
    """Seleciona a seção com maior pontuação de sinais de medição."""
    scored = [
        (s, _score_section(s["content"]))
        for s in sections
        if s["name"] not in {"__prologo__", "Observações"}
    ]
    if not scored:
        logger.error("Nenhuma seção disponível para seleção.")
        return None

    best_section, best_score = max(scored, key=lambda x: x[1])

    logger.info("Section selector (medição):")
    for s, score in sorted(scored, key=lambda x: x[1], reverse=True):
        flag = "✓" if s is best_section else " "
        logger.info("  %s [%3d] %s", flag, score, s["name"])

    if best_score < 5:
        logger.warning(
            "Score da melhor seção é baixo (%d < 5). Seção selecionada: '%s'.",
            best_score, best_section["name"],
        )

    return best_section


# ---------------------------------------------------------------------------
# Parsing da tabela Markdown
# ---------------------------------------------------------------------------

def _parse_md_table(section_content: str) -> tuple[list[str], list[list[str]]]:
    """
    Extrai (headers, data_rows) da primeira tabela Markdown da seção.

    Ignora linhas separadoras |---|. Cada linha de dados é retornada
    como lista de strings (células), sem pipes externos.
    """
    lines = section_content.split("\n")
    headers: list[str] = []
    data_rows: list[list[str]] = []
    in_table = False

    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("|"):
            if in_table:
                break   # fim da tabela
            continue

        # Linha separadora |---|
        if re.match(r"^\|[\s\-\|:]+\|$", stripped):
            in_table = True
            continue

        cells = [c.strip() for c in stripped.strip("|").split("|")]

        if not headers:
            headers = cells
        else:
            data_rows.append(cells)

    return headers, data_rows

_HIER_ANCHOR_PAT  = re.compile(r"^hierarquia$",    re.IGNORECASE)
_LINHA_ANCHOR_PAT = re.compile(r"^linha$",         re.IGNORECASE)
_NIVEL_ANCHOR_PAT = re.compile(r"^N\d+$",          re.IGNORECASE)


def _detect_hier_linha_anchor(
    section_content: str,
    headers: list[str],
    data_rows: list[list[str]],
) -> tuple[int | None, int | None]:
    """
    Âncora determinística para planilhas padronizadas de Medição.

    As planilhas têm sempre colunas 'Hierarquia' (valores N0-N4) e 'Linha'
    (nome do item) como primeiras duas colunas do bloco de itens orçamentários.

    Estratégia (em ordem de prioridade):
      1. Bullet pré-tabela começa com "Hierarquia • Linha …"
         → posições 0 e 1 confirmadas sem ambiguidade.
      2. Linha de header da tabela contém as palavras "Hierarquia" e "Linha"
         → busca por índice exato no header.
      3. Primeiras 8 linhas de dados têm col[0] = N0..N4
         → hier_col=0 confirmado; verifica col[1] como textual para name_col.

    Retorna (hier_col, name_col) ou (None, None) se o padrão não for detectado.
    """
    # 1. Bullet pré-tabela
    for line in section_content.splitlines():
        stripped = line.strip()
        if not stripped.startswith("- "):
            continue
        parts = [p.strip() for p in stripped[2:].split("\u2022")]  # •
        if len(parts) >= 2 and _HIER_ANCHOR_PAT.match(parts[0]) and _LINHA_ANCHOR_PAT.match(parts[1]):
            logger.info("_detect_hier_linha_anchor: âncora via bullet pré-tabela → hier=0, name=1")
            return 0, 1

    # 2. Header da tabela
    hier_idx = next((i for i, h in enumerate(headers) if _HIER_ANCHOR_PAT.match(h.strip())), None)
    linha_idx = next((i for i, h in enumerate(headers) if _LINHA_ANCHOR_PAT.match(h.strip())), None)
    if hier_idx is not None and linha_idx is not None and linha_idx == hier_idx + 1:
        logger.info(
            "_detect_hier_linha_anchor: âncora via header da tabela → hier=%d, name=%d",
            hier_idx, linha_idx,
        )
        return hier_idx, linha_idx

    # 3. "Hierarquia" / "Linha" embutidos nas primeiras linhas de dados
    #    (planilhas com header multi-linha onde a linha de cabeçalho real fica
    #    dentro da tabela, e.g. ciclo 05/2025)
    if data_rows:
        for row in data_rows[:10]:
            hier_idx = next((i for i, c in enumerate(row) if _HIER_ANCHOR_PAT.match(c.strip())), None)
            linha_idx = next((i for i, c in enumerate(row) if _LINHA_ANCHOR_PAT.match(c.strip())), None)
            if hier_idx is not None and linha_idx is not None and linha_idx == hier_idx + 1:
                logger.info(
                    "_detect_hier_linha_anchor: âncora via linha embutida em data_rows → hier=%d, name=%d",
                    hier_idx, linha_idx,
                )
                return hier_idx, linha_idx

    # 4. Dados com N0-N4 na col[0]
    if data_rows:
        sample = data_rows[:8]
        nivel_hits = sum(
            1 for row in sample
            if row and _NIVEL_ANCHOR_PAT.match(row[0].strip())
        )
        if nivel_hits >= max(2, len(sample) // 2):
            # col[1] deve ser textual (não numérica, não hierarquia)
            name_candidate = 1
            col1_vals = [row[1].strip() for row in sample if len(row) > 1 and row[1].strip() not in ("—", "-", "")]
            if col1_vals and any(any(ch.isalpha() for ch in v) for v in col1_vals):
                logger.info(
                    "_detect_hier_linha_anchor: âncora via dados N0-N4 → hier=0, name=%d",
                    name_candidate,
                )
                return 0, name_candidate

    return None, None


def _detect_table_header(lines: list[str]) -> list[str]:
    """
    Detecta a primeira linha de cabeçalho de tabela Markdown seguida da
    linha separadora |---|, retornando ambas as linhas.
    """
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("|") and not stripped.startswith("|---"):
            if i + 1 < len(lines) and lines[i + 1].strip().startswith("|---"):
                return [lines[i], lines[i + 1]]
    return []


def _split_medicao_subblocks(section: dict, max_chars: int = MAX_CHUNK_CHARS) -> list[dict]:
    """
    Divide a seção principal de medição em sub-blocos com reinjeção de:
      - cabeçalho da seção (## ...)
      - cabeçalho da tabela Markdown

    Isso permite fallback LLM em tabelas grandes sem perder contexto de colunas.
    """
    lines = section["content"].split("\n")
    if not lines:
        return [section]

    section_header = lines[0]
    body_lines = lines[1:]

    table_header = _detect_table_header(body_lines)
    table_header_set = set(table_header)

    prefix_lines = [section_header] + table_header
    prefix_len = sum(len(l) + 1 for l in prefix_lines)

    sub_blocks: list[dict] = []
    current = list(prefix_lines)
    current_len = prefix_len

    for line in body_lines:
        if line in table_header_set:
            continue

        line_len = len(line) + 1
        if current_len + line_len > max_chars and len(current) > len(prefix_lines):
            sub_blocks.append({
                "name": section["name"],
                "content": "\n".join(current),
                "start": section.get("start", 0),
                "is_partial": True,
            })
            current = list(prefix_lines) + [line]
            current_len = prefix_len + line_len
        else:
            current.append(line)
            current_len += line_len

    if current:
        sub_blocks.append({
            "name": section["name"],
            "content": "\n".join(current),
            "start": section.get("start", 0),
            "is_partial": len(sub_blocks) > 0,
        })

    logger.info(
        "Seção de medição '%s' (%s chars) -> %d sub-bloco(s).",
        section["name"],
        f"{len(section['content']):,}",
        len(sub_blocks),
    )
    return sub_blocks

# ---------------------------------------------------------------------------
# Detecção da coluna de hierarquia
# ---------------------------------------------------------------------------

_HIERARCHY_HEADER_PATTERNS = [
    re.compile(r"N[IÍ]VEL|NIVEL", re.IGNORECASE),
    re.compile(r"HIERARQ", re.IGNORECASE),
    re.compile(r"ESTRUT", re.IGNORECASE),
    re.compile(r"CLASSIF", re.IGNORECASE),
    re.compile(r"ORDEM", re.IGNORECASE),
    re.compile(r"LEVEL", re.IGNORECASE),
    re.compile(r"__NIVEL__", re.IGNORECASE),
]


def _header_hierarchy_score(header: str) -> int:
    score = 0
    for pat in _HIERARCHY_HEADER_PATTERNS:
        if pat.search(header or ""):
            score += 12
    return score


def _hierarchy_sequence_score(values: list[str]) -> tuple[float, dict[str, int]]:
    """
    Mede quão coerente é a sequência de níveis ao longo das linhas.

    Ideia:
      - progressões iguais ou +1 são naturais
      - retornos para níveis acima também são naturais
      - saltos para profundidades muito maiores que +1 são suspeitos
    """
    if not values:
        return -10.0, {}

    depth_order = _infer_depth_order(values)
    depths = [depth_order[v] for v in values if v in depth_order]

    if len(depths) < 3:
        return -6.0, depth_order

    score = 0.0
    distinct_depths = len(set(depths))

    for prev, curr in zip(depths, depths[1:]):
        if curr == prev:
            score += 1.0
        elif curr == prev + 1:
            score += 3.0
        elif curr < prev:
            score += 2.0
        elif curr > prev + 1:
            score -= 4.0

    # bônus por variedade de profundidade real (hierarquias têm poucos níveis distintos)
    if distinct_depths >= 2:
        score += min(distinct_depths, 4) * 2.0
    else:
        score -= 6.0

    # penalidade quando há muitos níveis distintos: indica coluna numérica com
    # order-of-appearance como fallback, não uma hierarquia real (que tem ≤ 6 níveis)
    if distinct_depths > 8:
        score -= (distinct_depths - 8) * 3.0

    # bônus leve se a sequência começa no menor nível
    if depths and depths[0] == min(depths):
        score += 2.0

    # bônus leve se existir descida e subida ao longo da coluna
    has_descent = any(curr > prev for prev, curr in zip(depths, depths[1:]))
    has_ascent  = any(curr < prev for prev, curr in zip(depths, depths[1:]))
    if has_descent and has_ascent:
        score += 2.0

    return score, depth_order


def _detect_hierarchy_col(headers: list[str], data_rows: list[list[str]]) -> int | None:
    """
    Detecta a coluna de hierarquia com scoring mais robusto.

    Critérios:
      - boa cobertura
      - header semanticamente aderente ajuda bastante
      - alta razão de valores hierarchy-like
      - sequência de profundidade coerente ao longo das linhas
      - penalização para colunas que parecem descrição/nome ou medida numérica
    """
    if not data_rows or not headers:
        return None

    total_rows = len(data_rows)
    best_idx: int | None = None
    best_score = float("-inf")

    for col_idx in range(len(headers)):
        values = []
        for row in data_rows:
            if col_idx < len(row):
                val = row[col_idx].strip()
                if val and val not in ("—", "-", ""):
                    values.append(val)

        if not values:
            continue

        non_empty_ratio = len(values) / max(total_rows, 1)
        if non_empty_ratio < 0.40:
            continue

        distinct_values = set(values)
        distinct_count = len(distinct_values)
        if distinct_count < 2:
            continue

        numeric_ratio = sum(_is_numeric_like(v) for v in values) / len(values)
        hierarchy_like_ratio = sum(_is_hierarchy_like(v) for v in values) / len(values)
        alpha_ratio = sum(any(ch.isalpha() for ch in v) for v in values) / len(values)
        avg_len = sum(len(v) for v in values) / len(values)

        header = headers[col_idx] if col_idx < len(headers) else ""
        header_score = _header_hierarchy_score(header)

        # penaliza cabeçalhos que parecem coluna de nome/descrição
        name_like_penalty = _header_name_score(header) if "_header_name_score" in globals() else 0

        sequence_score, depth_order = _hierarchy_sequence_score(values)
        depth_count = len(set(depth_order.values())) if depth_order else 0

        score = 0.0

        # evidência semântica e estrutural
        score += header_score
        score += non_empty_ratio * 6.0
        score += hierarchy_like_ratio * 14.0
        score += sequence_score

        # profundidade útil
        if depth_count >= 2:
            score += min(depth_count, 4) * 2.0
        else:
            score -= 6.0

        # formatos típicos de token curto de hierarquia
        if 1 <= avg_len <= 8:
            score += 3.0
        elif avg_len > 16:
            score -= 7.0
        elif avg_len > 10:
            score -= 3.0

        # penalizações
        if hierarchy_like_ratio < 0.80:
            score -= numeric_ratio * 8.0
        else:
            score -= numeric_ratio * 2.0

        if distinct_count > max(20, int(total_rows * 0.35)):
            score -= 6.0

        score -= name_like_penalty * 0.8

        logger.info(
            "Candidato hier_col | idx=%d | header='%s' | score=%.2f | "
            "coverage=%.0f%% | hierarchy_like=%.0f%% | numeric=%.0f%% | "
            "alpha=%.0f%% | avg_len=%.1f | depths=%s",
            col_idx,
            header,
            score,
            non_empty_ratio * 100,
            hierarchy_like_ratio * 100,
            numeric_ratio * 100,
            alpha_ratio * 100,
            avg_len,
            depth_order,
        )

        if score > best_score:
            best_score = score
            best_idx = col_idx

    if best_idx is None:
        return None

    # threshold mínimo para evitar escolha oportunista
    if best_score < 10:
        logger.warning(
            "Nenhuma coluna de hierarquia detectada com confiança suficiente "
            "(melhor score=%.2f).",
            best_score,
        )
        return None

    logger.info(
        "Coluna de hierarquia detectada: índice %d ('%s') | score=%.2f",
        best_idx,
        headers[best_idx] if best_idx < len(headers) else "?",
        best_score,
    )
    return best_idx

_NAME_HEADER_PATTERNS = [
    re.compile(r"\bNOME\b", re.IGNORECASE),
    re.compile(r"\bITEM\b", re.IGNORECASE),
    re.compile(r"DESCRI[CÇ][AÃ]O|DESCRICAO", re.IGNORECASE),
    re.compile(r"RUBRICA", re.IGNORECASE),
    re.compile(r"CONTA", re.IGNORECASE),
    re.compile(r"GRUPO", re.IGNORECASE),
    re.compile(r"SUBITEM", re.IGNORECASE),
    re.compile(r"ELEMENTO", re.IGNORECASE),
]


def _normalize_number_str(raw: str) -> str:
    """
    Normaliza string numérica para formato Python (ponto = decimal).

    Casos:
      - Formato internacional já correto: "2973653.204"  → sem alteração
      - Formato brasileiro (vírgula decimal): "2.973.653,204" → "2973653.204"
      - Só vírgula (sem ponto): "2973653,204" → "2973653.204"
    """
    s = raw.strip().replace("%", "")
    if "," in s:
        # Formato brasileiro: remove pontos (milhar) e converte vírgula para ponto
        return s.replace(".", "").replace(",", ".")
    # Já em formato internacional — não remove o ponto decimal
    return s


def _is_numeric_like(val: str) -> bool:
    clean = _normalize_number_str(val.strip())
    if not clean:
        return False
    return bool(re.fullmatch(r"-?\d+(\.\d+)?", clean))


def _is_hierarchy_like(val: str) -> bool:
    """
    Detecta tokens típicos de coluna de nível/hierarquia:
      N0, N1, L2, 1.1, 2.3.4, G1 etc.
    """
    clean = val.strip().upper()
    if not clean:
        return False

    patterns = [
        r"^[A-Z]\d+$",              # N1, L2, G3
        r"^\d{1,3}(\.\d{1,3})+$",  # 1.1, 2.3.4  (segmentos curtos — exclui decimais financeiros)
        r"^\d+$",                   # 1, 2, 3
    ]
    return any(re.fullmatch(p, clean) for p in patterns)


def _header_name_score(header: str) -> int:
    score = 0
    for pat in _NAME_HEADER_PATTERNS:
        if pat.search(header or ""):
            score += 10
    return score


def _detect_name_col(
    headers: list[str],
    data_rows: list[list[str]],
    hier_col: int | None,
) -> int | None:
    """
    Detecta explicitamente a coluna de nome/descrição do item.

    Critérios:
      - exclui a coluna de hierarquia
      - prioriza headers semânticos ("Nome", "Item", "Descrição", etc.)
      - prioriza colunas textuais, com boa cobertura e baixa numericidade
      - penaliza colunas que parecem códigos curtos ou outra hierarquia
      - dá bônus leve para a coluna imediatamente à direita de hier_col,
        sem assumir que ela é a correta
    """
    if not data_rows or not headers:
        return None

    total_rows = len(data_rows)
    best_idx: int | None = None
    best_score = float("-inf")

    for col_idx in range(len(headers)):
        if hier_col is not None and col_idx == hier_col:
            continue

        values = []
        for row in data_rows:
            if col_idx < len(row):
                val = row[col_idx].strip()
                if val and val not in ("—", "-", ""):
                    values.append(val)

        if not values:
            continue

        non_empty_ratio = len(values) / max(total_rows, 1)
        if non_empty_ratio < 0.30:
            continue

        numeric_ratio = sum(_is_numeric_like(v) for v in values) / len(values)
        hierarchy_like_ratio = sum(_is_hierarchy_like(v) for v in values) / len(values)
        avg_len = sum(len(v) for v in values) / len(values)
        alpha_ratio = sum(any(ch.isalpha() for ch in v) for v in values) / len(values)
        distinct_ratio = len(set(values)) / len(values)

        score = 0.0

        # header semântico forte
        score += _header_name_score(headers[col_idx])

        # conteúdo textual
        score += non_empty_ratio * 8
        score += alpha_ratio * 8
        score += distinct_ratio * 4

        # comprimentos típicos de descrição/nome
        if 4 <= avg_len <= 80:
            score += 4
        elif avg_len < 3:
            score -= 5
        elif avg_len > 120:
            score -= 2

        # penalizações
        score -= numeric_ratio * 12
        score -= hierarchy_like_ratio * 10

        # bônus leve de proximidade, sem assumir
        if hier_col is not None and col_idx == hier_col + 1:
            score += 2

        logger.info(
            "Candidato name_col | idx=%d | header='%s' | score=%.2f | "
            "coverage=%.0f%% | alpha=%.0f%% | numeric=%.0f%% | hierarchy_like=%.0f%% | avg_len=%.1f",
            col_idx,
            headers[col_idx] if col_idx < len(headers) else "?",
            score,
            non_empty_ratio * 100,
            alpha_ratio * 100,
            numeric_ratio * 100,
            hierarchy_like_ratio * 100,
            avg_len,
        )

        if score > best_score:
            best_score = score
            best_idx = col_idx

    if best_idx is None:
        return None

    # threshold mínimo para evitar escolha oportunista
    if best_score < 8:
        logger.warning(
            "Nenhuma coluna de nome detectada com confiança suficiente "
            "(melhor score=%.2f).",
            best_score,
        )
        return None

    logger.info(
        "Coluna de nome detectada: índice %d ('%s') | score=%.2f",
        best_idx,
        headers[best_idx] if best_idx < len(headers) else "?",
        best_score,
    )
    return best_idx

# ---------------------------------------------------------------------------
# Inferência da ordem de profundidade dos níveis
# ---------------------------------------------------------------------------

def _infer_depth_order(nivel_values: list[str]) -> dict[str, int]:
    """
    Dado conjunto de valores de nível (ex: ["N0","N1","N2","N3"]),
    retorna mapeamento valor → profundidade numérica.

    Tenta extrair sufixo numérico (N0→0, L1→1, "2"→2).
    Fallback: ordem de primeira aparição na tabela.
    """
    unique = list(dict.fromkeys(nivel_values))   # mantém ordem de aparição

    # Tenta sufixo numérico
    result: dict[str, int] = {}
    all_numeric = True
    for v in unique:
        m = re.search(r"(\d+)$", v)
        if m:
            result[v] = int(m.group(1))
        else:
            all_numeric = False
            break

    if all_numeric and result:
        logger.info("Profundidade por sufixo numérico: %s", result)
        return result

    # Fallback: ordem de aparição
    result = {v: i for i, v in enumerate(unique)}
    logger.info("Profundidade por ordem de aparição: %s", result)
    return result


# ---------------------------------------------------------------------------
# Parsing de célula
# ---------------------------------------------------------------------------

def _parse_cell(val: str) -> float | str | None:
    """Tenta converter para float; retorna str se não numérico; None se vazio/—."""
    if not val or val.strip() in ("—", "-", "", "null", "NULL", "#REF!"):
        return None
    clean = _normalize_number_str(val.strip())
    try:
        return float(clean)
    except ValueError:
        return val.strip()


# ---------------------------------------------------------------------------
# Reconstrução de cabeçalhos a partir do contexto pré-tabela
# ---------------------------------------------------------------------------

_CICLO_INLINE_PAT = re.compile(r"CICLO\s*(\d+)", re.IGNORECASE)
_ORÇ_INLINE_PAT   = re.compile(r"OR[ÇC]ADO", re.IGNORECASE)
_MED_INLINE_PAT   = re.compile(r"REALIZADO|MEDI[ÇC][AÃ]O", re.IGNORECASE)
_DEL_INLINE_PAT   = re.compile(r"^DELTA$", re.IGNORECASE)


def _extract_embedded_table_headers(section_content: str, n_cols: int) -> list[str] | None:
    """
    Fallback para planilhas cujos cabeçalhos multi-linha estão embutidos nas
    primeiras linhas da tabela (sem bullets '•' no pré-tabela).

    Estratégia:
      1. Coleta as primeiras MAX_SCAN linhas de dados da tabela.
      2. Funde o conteúdo dessas linhas coluna a coluna, priorizando células
         não-vazias com informação semântica (CICLO, ORÇADO, YTD, etc.).
      3. Retorna lista de n_cols strings, ou None se nada útil for encontrado.
    """
    MAX_SCAN = 8
    _YTD_PAT = re.compile(r"YTD|ACUM|JAN-YTD", re.IGNORECASE)

    lines = section_content.split("\n")
    in_table = False
    header_done = False
    candidate_rows: list[list[str]] = []

    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("|"):
            if in_table:
                break
            continue
        if re.match(r"^\|[\s\-\|:]+\|$", stripped):
            in_table = True
            header_done = True
            continue
        if not header_done:
            continue  # linha de cabeçalho do MD — pula

        cells = [c.strip() for c in stripped.strip("|").split("|")]
        candidate_rows.append(cells)
        if len(candidate_rows) >= MAX_SCAN:
            break

    if not candidate_rows:
        return None

    # Verifica se alguma linha tem padrão CICLO N
    has_ciclo = any(
        any(_CICLO_INLINE_PAT.search(c) for c in row)
        for row in candidate_rows
    )
    if not has_ciclo:
        return None

    # Funde as linhas: para cada coluna, escolhe o valor mais informativo
    result: list[str] = [""] * n_cols

    def _informativeness(val: str) -> int:
        """Pontuação de quão útil é o valor para identificar a coluna."""
        if not val or val in ("—", "-"):
            return 0
        score = 1
        if _CICLO_INLINE_PAT.search(val):
            score += 10
        if _ORÇ_INLINE_PAT.search(val):
            score += 5
        if _MED_INLINE_PAT.search(val):
            score += 5
        if _DEL_INLINE_PAT.search(val):
            score += 5
        if _YTD_PAT.search(val):
            score += 3
        return score

    for row in candidate_rows:
        for col_idx, cell in enumerate(row):
            if col_idx >= n_cols:
                break
            current = result[col_idx]
            # Concatena labels CICLO com sub-labels (ex: "CICLO 01" + "ORÇADO")
            if _CICLO_INLINE_PAT.search(current) and (
                _ORÇ_INLINE_PAT.search(cell)
                or _MED_INLINE_PAT.search(cell)
                or _DEL_INLINE_PAT.search(cell)
            ):
                result[col_idx] = f"{current} {cell}"
            elif _informativeness(cell) > _informativeness(current):
                result[col_idx] = cell

    any_useful = any(
        _CICLO_INLINE_PAT.search(v) or _ORÇ_INLINE_PAT.search(v)
        for v in result
    )
    if not any_useful:
        return None

    logger.info(
        "_extract_embedded_table_headers: %d colunas | CICLO cols=%s",
        n_cols,
        [i for i, h in enumerate(result) if _CICLO_INLINE_PAT.search(h)][:6],
    )
    return result


def _extract_context_headers(section_content: str, n_cols: int) -> list[str] | None:
    """
    Reconstrói cabeçalhos informativos a partir dos bullets de contexto pré-tabela.

    A planilha de medição tem cabeçalhos multi-linha mesclados que o
    sheet_preprocessor renderiza como bullets "- col1 • col2 • col3 ..." antes
    da tabela MD. Como o pré-processador coloca a linha de dados N0 como
    "header" do MD, os headers reais ficam perdidos.

    Estratégia:
      1. Leaf row  : bullet que começa com "Hierarquia" → alinhamento direto
                     col_i = item_i (offset 0). Usado para colunas não-CICLO.
      2. Sub row   : bullet com mais padrões ORÇADO/MEDIÇÃO/DELTA (sem "Hierarquia").
                     Com offset 1, identifica onde começa o bloco CICLO: primeiro
                     índice i tal que sub[i:i+6] = [ORÇ, MED, DEL, ORÇ, MED, DEL].
      3. CICLO cols: a partir do início do bloco (col = ciclo_start + 1), atribui
                     papéis ORÇADO/MEDIÇÃO/DELTA e incrementa o número de CICLO
                     a cada 3 colunas.

    Retorna lista de n_cols strings, ou None se nenhum bullet for encontrado.
    """
    _CICLO_PAT = re.compile(r"CICLO\s*(\d+)", re.IGNORECASE)
    _HIER_PAT  = re.compile(r"^hierarquia$", re.IGNORECASE)
    _ORÇ_PAT   = re.compile(r"OR[ÇC]ADO", re.IGNORECASE)
    _MED_PAT   = re.compile(r"REALIZADO|MEDI[ÇC][AÃ]O", re.IGNORECASE)
    _DEL_PAT   = re.compile(r"^DELTA$", re.IGNORECASE)
    _ROLES     = ["OR\u00c7ADO", "MEDI\u00c7\u00c3O", "DELTA"]

    bullet_rows: list[list[str]] = []
    for line in section_content.splitlines():
        stripped = line.strip()
        if stripped.startswith("- ") and " \u2022 " in stripped:
            parts = [p.strip() for p in stripped[2:].split(" \u2022 ")]
            if len(parts) >= 4:
                bullet_rows.append(parts)

    if not bullet_rows:
        # Fallback: quando não há bullets com '•', as linhas de cabeçalho estão
        # embutidas na própria tabela (planilhas com multi-header sem pré-tabela).
        # Escaneia as primeiras linhas da tabela em busca de uma que contenha
        # padrões CICLO N e usa-a (+ linhas vizinhas) para reconstruir os headers.
        embedded = _extract_embedded_table_headers(section_content, n_cols)
        return embedded  # pode ser None se também não encontrar


    # Verifica se há algum bullet com padrão CICLO
    group_row = max(bullet_rows, key=lambda r: sum(1 for c in r if _CICLO_PAT.search(c)))
    if not any(_CICLO_PAT.search(c) for c in group_row):
        return None

    # Leaf row: começa com "Hierarquia", mais próxima de n_cols
    hier_rows = [r for r in bullet_rows if r and _HIER_PAT.match(r[0])]
    leaf_row  = min(hier_rows, key=lambda r: abs(len(r) - n_cols)) if hier_rows else None

    # Sub row: mais padrões ORÇADO/MEDIÇÃO/DELTA, sem "Hierarquia"
    def _count_roles(r: list[str]) -> int:
        return sum(1 for c in r if _ORÇ_PAT.search(c) or _MED_PAT.search(c) or _DEL_PAT.search(c))

    non_hier = [r for r in bullet_rows if not (r and _HIER_PAT.match(r[0]))]
    sub_row  = max(non_hier, key=_count_roles, default=None) if non_hier else None

    # Detecta onde o bloco CICLO começa no sub_row:
    # primeiro índice i onde sub[i:i+6] = [ORÇ, MED/REAL, DEL, ORÇ, MED/REAL, DEL]
    ciclo_start_in_sub: int | None = None
    if sub_row is not None:
        for i in range(len(sub_row) - 5):
            if (
                _ORÇ_PAT.search(sub_row[i])
                and _MED_PAT.search(sub_row[i + 1])
                and _DEL_PAT.search(sub_row[i + 2])
                and _ORÇ_PAT.search(sub_row[i + 3])
                and _MED_PAT.search(sub_row[i + 4])
                and _DEL_PAT.search(sub_row[i + 5])
            ):
                ciclo_start_in_sub = i
                break

    # Monta resultado
    result: list[str] = [""] * n_cols

    # 1. Preenche colunas não-CICLO a partir da leaf_row (offset 0)
    if leaf_row is not None:
        for i, val in enumerate(leaf_row):
            if i < n_cols:
                result[i] = val

    # 2. Se encontrou início do bloco CICLO via sub_row, sobrescreve colunas CICLO
    if ciclo_start_in_sub is not None and sub_row is not None:
        ciclo_start_col = ciclo_start_in_sub + 1  # sub_row tem offset 1
        ciclo_num  = 0
        triple_pos = 0
        for i in range(ciclo_start_in_sub, len(sub_row)):
            col = i + 1  # offset 1
            if col >= n_cols:
                break
            if triple_pos == 0:
                ciclo_num += 1
            result[col] = f"CICLO {ciclo_num:02d} {_ROLES[triple_pos]}"
            triple_pos = (triple_pos + 1) % 3
    else:
        # Fallback: usa group_row com offset 1 e atribuição posicional de papel
        group_offset = 0 if (group_row and _HIER_PAT.match(group_row[0])) else 1
        current_ciclo = 0
        pos_in_ciclo  = 0
        for i, val in enumerate(group_row):
            col = i + group_offset
            if col >= n_cols:
                break
            m = _CICLO_PAT.search(val)
            if m:
                num = int(m.group(1))
                if num != current_ciclo:
                    current_ciclo = num
                    pos_in_ciclo  = 0
                result[col] = f"CICLO {current_ciclo:02d} {_ROLES[pos_in_ciclo % 3]}"
                pos_in_ciclo += 1

    logger.info(
        "_extract_context_headers: %d colunas reconstruídas | "
        "CICLO range: cols %s",
        n_cols,
        [i for i, h in enumerate(result) if _CICLO_PAT.search(h)][:6],
    )
    return result


# ---------------------------------------------------------------------------
# Detecção de papéis das colunas
# ---------------------------------------------------------------------------

def _detect_column_roles(headers: list[str]) -> dict:
    """
    Analisa os headers da tabela e retorna dict com:
      name_col        : índice da coluna de nome do item (padrão: 1)
      total_orcado_col: índice da coluna de total orçado (por ano)
      resumo_cols     : {orcado, realizado, delta, saldo} → índices
      ciclo_groups    : lista de {numero, orcado_col, medicao_col, delta_col}
      detalhamento_col: índice da coluna de detalhamento
      saldo_col       : índice da coluna de saldo ano seguinte
    """
    roles: dict[str, Any] = {
        "name_col":         1,
        "total_orcado_col": None,
        "resumo_cols":      {},
        "ciclo_groups":     [],
        "detalhamento_col": None,
        "saldo_col":        None,
    }

    year_pat   = re.compile(r"\b20\d{2}\b")
    ytd_pat    = re.compile(r"YTD|ACUM", re.IGNORECASE)
    ciclo_pat  = re.compile(r"CICLO\s*(\d+)", re.IGNORECASE)
    orcado_pat = re.compile(r"ORC[AÀ]ADO|ORÇADO", re.IGNORECASE)
    med_pat    = re.compile(r"MEDI[CÇ][ÃA]O|REALIZADO", re.IGNORECASE)
    delta_pat  = re.compile(r"DELTA", re.IGNORECASE)
    saldo_pat  = re.compile(r"SALDO|PR[OÓ]XIMO", re.IGNORECASE)
    det_pat    = re.compile(r"DETALHAMENTO", re.IGNORECASE)

    # Mapeia cada coluna ao número de ciclo (se dentro de um grupo CICLO N)
    ciclo_col_map: dict[int, int] = {}
    current_ciclo = 0

    for idx, h in enumerate(headers):
        m = ciclo_pat.search(h)
        if m:
            current_ciclo = int(m.group(1))
        if current_ciclo > 0 and (orcado_pat.search(h) or med_pat.search(h) or delta_pat.search(h)):
            ciclo_col_map[idx] = current_ciclo

    # Agrupa colunas por número de ciclo
    ciclo_groups: dict[int, dict] = {}
    for idx, num_ciclo in ciclo_col_map.items():
        h = headers[idx]
        if num_ciclo not in ciclo_groups:
            ciclo_groups[num_ciclo] = {
                "numero":     num_ciclo,
                "orcado_col": None,
                "medicao_col": None,
                "delta_col":  None,
            }
        if orcado_pat.search(h) and not med_pat.search(h):
            ciclo_groups[num_ciclo]["orcado_col"] = idx
        elif med_pat.search(h):
            ciclo_groups[num_ciclo]["medicao_col"] = idx
        elif delta_pat.search(h):
            ciclo_groups[num_ciclo]["delta_col"] = idx

    roles["ciclo_groups"] = sorted(ciclo_groups.values(), key=lambda g: g["numero"])

    # Colunas de resumo (YTD / standalone fora de grupos de ciclo)
    ciclo_indices = set(ciclo_col_map.keys())
    resumo: dict[str, int] = {}

    for idx, h in enumerate(headers):
        if idx in ciclo_indices:
            continue
        is_ytd = bool(ytd_pat.search(h))

        if (is_ytd or (orcado_pat.search(h) and not year_pat.search(h) and not ciclo_pat.search(h))) \
                and "orcado" not in resumo:
            resumo["orcado"] = idx

        if is_ytd and med_pat.search(h):
            resumo["realizado"] = idx

        if is_ytd and delta_pat.search(h):
            resumo["delta"] = idx

        if saldo_pat.search(h):
            roles["saldo_col"] = idx
            resumo["saldo"] = idx

        if det_pat.search(h):
            roles["detalhamento_col"] = idx

    roles["resumo_cols"] = resumo

    # Coluna de total orçado do ano (ex: "2026")
    for idx, h in enumerate(headers):
        if idx in ciclo_indices:
            continue
        if year_pat.search(h):
            roles["total_orcado_col"] = idx
            break

    logger.info(
        "Papéis de colunas detectados: total_orcado=%s | resumo=%s | ciclos=%d",
        roles["total_orcado_col"],
        roles["resumo_cols"],
        len(roles["ciclo_groups"]),
    )
    return roles


# ---------------------------------------------------------------------------
# Construção de item a partir de uma linha
# ---------------------------------------------------------------------------

def _build_item_from_row(
    row:   list[str],
    roles: dict,
) -> dict:
    """Constrói dict de item a partir de uma linha de dados da tabela."""

    def get(idx: int | None) -> Any:
        if idx is None or idx >= len(row):
            return None
        return _parse_cell(row[idx])

    name_col = roles.get("name_col", 1)
    nome     = row[name_col].strip() if name_col < len(row) else None

    resumo_cols = roles.get("resumo_cols", {})
    resumo_periodo = {
        "orcado":             get(resumo_cols.get("orcado")),
        "realizado":          get(resumo_cols.get("realizado")),
        "delta":              get(resumo_cols.get("delta")),
        "saldo_ano_seguinte": get(resumo_cols.get("saldo")),
    }

    ciclos = []
    for grp in roles.get("ciclo_groups", []):
        ciclos.append({
            "numero":  grp["numero"],
            "orcado":  get(grp.get("orcado_col")),
            "medicao": get(grp.get("medicao_col")),
            "delta":   get(grp.get("delta_col")),
        })

    det_idx      = roles.get("detalhamento_col")
    detalhamento = get(det_idx) if det_idx is not None else None
    total_orcado = get(roles.get("total_orcado_col"))

    return {
        "nome":                    nome,
        "total_orcado":            total_orcado,
        "resumo_periodo":          resumo_periodo,
        "ciclos":                  ciclos,
        "detalhamento_diferencas": detalhamento,
    }


# ---------------------------------------------------------------------------
# Extração determinística de itens_orcamentarios
# ---------------------------------------------------------------------------

def _extract_itens_orcamentarios(
    data_rows: list[list[str]],
    hier_col:  int,
    roles:     dict,
) -> list[dict]:
    """
    Percorre as linhas da tabela e monta a hierarquia grupos/itens/subitens
    deterministicamente usando a coluna de hierarquia.

    Profundidade 0 = raiz (ignorado), 1 = grupo, 2 = item, ≥ 3 = subitem.
    """
    nivel_values = []
    for row in data_rows:
        if hier_col < len(row):
            v = row[hier_col].strip()
            # Ignora rótulos de cabeçalho que podem ter vazado como data_row
            # (e.g. "Hierarquia" em planilhas com header multi-linha embutido)
            if v and v not in ("—", "-") and not _HIER_ANCHOR_PAT.match(v):
                nivel_values.append(v)

    if not nivel_values:
        logger.warning("Coluna de hierarquia vazia — retornando lista vazia.")
        return []

    depth_order = _infer_depth_order(nivel_values)

    grupos: list[dict]       = []
    current_grupo: dict | None = None
    current_item:  dict | None = None

    for row in data_rows:
        nivel_val = row[hier_col].strip() if hier_col < len(row) else ""
        if not nivel_val or nivel_val in ("—", "-") or _HIER_ANCHOR_PAT.match(nivel_val):
            continue

        depth = depth_order.get(nivel_val)
        if depth is None:
            continue

        item_data = _build_item_from_row(row, roles)
        item_data["nivel"] = nivel_val

        if depth == 0:
            continue  # nível raiz — total geral, ignorado

        elif depth == 1:
            current_grupo = {**item_data, "itens": []}
            grupos.append(current_grupo)
            current_item = None

        elif depth == 2:
            current_item = {**item_data, "subitens": []}
            if current_grupo is not None:
                current_grupo["itens"].append(current_item)
            else:
                logger.warning(
                    "Item N2 sem grupo N1 pai: '%s' — criando grupo órfão.",
                    item_data.get("nome"),
                )
                orphan: dict = {"nome": None, "itens": [current_item], "subitens": []}
                grupos.append(orphan)
                current_grupo = orphan

        else:  # depth >= 3
            subitem = {k: v for k, v in item_data.items() if k != "subitens"}
            if current_item is not None:
                current_item["subitens"].append(subitem)
            else:
                logger.warning(
                    "Subitem N3+ sem item N2 pai: '%s' — ignorado.",
                    item_data.get("nome"),
                )

    logger.info(
        "Itens orçamentários extraídos deterministicamente: %d grupos.",
        len(grupos),
    )
    return grupos

# ---------------------------------------------------------------------------
# Helpers para construir o snippet adaptativo
# ---------------------------------------------------------------------------

def _find_first_table_bounds(lines: list[str]) -> tuple[int | None, int | None]:
    """
    Retorna (start_idx, end_idx) da primeira tabela Markdown detectada.
    O end_idx é exclusivo.
    """
    table_start = None

    for i in range(len(lines) - 1):
        curr = lines[i].strip()
        nxt  = lines[i + 1].strip()

        if curr.startswith("|") and nxt.startswith("|---"):
            table_start = i
            break

    if table_start is None:
        return None, None

    table_end = table_start
    while table_end < len(lines) and lines[table_end].strip().startswith("|"):
        table_end += 1

    return table_start, table_end


def _line_has_metadados_signal(line: str) -> bool:
    stripped = (line or "").strip()
    if not stripped:
        return False
    return any(p.search(stripped) for p in _METADADOS_SIGNAL_PATTERNS)


def _deduplicate_preserve_order(indices: list[int]) -> list[int]:
    seen = set()
    ordered = []
    for idx in indices:
        if idx not in seen:
            seen.add(idx)
            ordered.append(idx)
    return ordered


def _build_metadados_snippet(
    section_content: str,
    max_lines: int = METADADOS_MAX_SNIPPET_LINES,
    head_data_lines: int = METADADOS_HEAD_DATA_LINES,
    tail_data_lines: int = METADADOS_TAIL_DATA_LINES,
    context_radius: int = METADADOS_CONTEXT_RADIUS,
) -> tuple[str, dict]:
    """
    Monta um snippet adaptativo para extração de metadados.

    Estratégia:
      - inclui cabeçalho da seção e preâmbulo antes da tabela
      - inclui cabeçalho da tabela
      - inclui primeiras e últimas linhas de dados da tabela
      - inclui linhas com sinais de metadados em qualquer posição da seção
      - preserva ordem original e limita o total de linhas
    """
    lines = section_content.split("\n")
    if not lines:
        return "", {
            "strategy": "empty",
            "selected_line_count": 0,
        }

    table_start, table_end = _find_first_table_bounds(lines)
    selected_idxs: list[int] = []

    # Sempre inclui o cabeçalho da seção
    selected_idxs.append(0)

    if table_start is None:
        # Sem tabela: usa primeiras linhas e linhas-sinal
        selected_idxs.extend(range(1, min(len(lines), max_lines)))

        for i, line in enumerate(lines):
            if _line_has_metadados_signal(line):
                for j in range(max(0, i - context_radius), min(len(lines), i + context_radius + 1)):
                    selected_idxs.append(j)

        selected_idxs = sorted(_deduplicate_preserve_order(selected_idxs))[:max_lines]
        snippet = "\n".join(lines[i] for i in selected_idxs)

        return snippet, {
            "strategy": "no_table",
            "table_start": None,
            "table_end": None,
            "selected_line_count": len(selected_idxs),
            "total_line_count": len(lines),
        }

    # 1) preâmbulo completo antes da tabela
    selected_idxs.extend(range(1, table_start))

    # 2) cabeçalho da tabela (header + separador)
    selected_idxs.extend([table_start, table_start + 1] if table_start + 1 < len(lines) else [table_start])

    # 3) primeiras linhas de dados da tabela
    data_start = table_start + 2
    data_end = table_end
    head_end = min(data_end, data_start + head_data_lines)
    selected_idxs.extend(range(data_start, head_end))

    # 4) últimas linhas de dados da tabela
    tail_start = max(data_start, data_end - tail_data_lines)
    selected_idxs.extend(range(tail_start, data_end))

    # 5) linhas-sinal em qualquer lugar da seção, com contexto local
    for i, line in enumerate(lines):
        if _line_has_metadados_signal(line):
            for j in range(max(0, i - context_radius), min(len(lines), i + context_radius + 1)):
                selected_idxs.append(j)

    # Deduplica preservando ordem original
    selected_idxs = _deduplicate_preserve_order(selected_idxs)
    selected_idxs.sort()

    # Limita o total de linhas preservando prioridade implícita pela seleção
    if len(selected_idxs) > max_lines:
        selected_idxs = selected_idxs[:max_lines]

    snippet = "\n".join(lines[i] for i in selected_idxs)

    return snippet, {
        "strategy": "adaptive_table_window",
        "table_start": table_start,
        "table_end": table_end,
        "data_start": data_start,
        "data_end": data_end,
        "selected_line_count": len(selected_idxs),
        "total_line_count": len(lines),
        "head_data_lines": head_data_lines,
        "tail_data_lines": tail_data_lines,
    }

# ---------------------------------------------------------------------------
# Extração LLM de metadados
# ---------------------------------------------------------------------------

def _extract_metadados_llm(
    section_content: str,
    schema:          dict,
    exemplo:         dict,
    client:          PeersBrainOpenAI,
    model:           str,
    max_retries:     int = MAX_RETRIES,
    warning_sink:    list[str] | None = None,
    obs:             ObservabilityContext | None = None,
) -> dict:
    """
    Chama a LLM apenas para `metadados` (sem itens_orcamentarios),
    valida estruturalmente a resposta e a conforma ao sub-schema esperado.
    """
    snippet, snippet_meta = _build_metadados_snippet(section_content)

    _obs_attr(obs, "metadados_snippet_strategy", snippet_meta.get("strategy"))
    _obs_attr(obs, "metadados_snippet_selected_line_count", snippet_meta.get("selected_line_count"))
    _obs_attr(obs, "metadados_snippet_total_line_count", snippet_meta.get("total_line_count"))
    _obs_event(
        obs,
        "medicao/metadados.snippet",
        "Snippet adaptativo de metadados construído.",
        **snippet_meta,
    )

    if not snippet.strip():
        _obs_warn(
            obs,
            stage="medicao/metadados.snippet",
            message="Snippet adaptativo de metadados ficou vazio; usando seção completa como fallback.",
            warning_sink=warning_sink,
        )
        snippet = section_content

    elif snippet.count("\n") + 1 >= METADADOS_MAX_SNIPPET_LINES:
        _obs_warn(
            obs,
            stage="medicao/metadados.snippet",
            message=(
                f"Snippet de metadados atingiu o limite configurado "
                f"({METADADOS_MAX_SNIPPET_LINES} linhas)."
            ),
            warning_sink=warning_sink,
        )

    metadados_schema = schema.get("metadados", {})
    if isinstance(metadados_schema, dict):
        metadados_schema = {
            k: v for k, v in metadados_schema.items()
            if k != "itens_orcamentarios"
        }

    schema_for_llm = {"metadados": metadados_schema}
    exemplo_meta   = {
        "metadados": {
            k: v for k, v in (exemplo.get("metadados") or {}).items()
            if k != "itens_orcamentarios"
        }
    }

    notes = _collect_extraction_notes(schema_for_llm)
    special = ""
    if notes:
        special = "## Notas de extração\n" + "\n".join(f"- {n}" for n in notes)

    schema_clean  = _strip_control_keys(schema_for_llm)
    exemplo_clean = _strip_control_keys(exemplo_meta)

    user_prompt = _build_extraction_prompt(
        text=snippet,
        schema=schema_clean,
        exemplo=exemplo_clean,
        section_hint="Orçado X Realizado (metadados apenas)",
        special_instructions=special,
    )

    raw = _call_llm(
        client, model, _EXTRACTION_SYSTEM, user_prompt,
        label="medicao/metadados",
        max_retries=max_retries,
    )

    _obs_inc(obs, "llm_calls_total", 1)
    _obs_inc(obs, "llm_calls_medicao_metadados", 1)
    _obs_event(obs, "medicao/metadados", "Chamada LLM concluída com sucesso.")

    validation = _parse_validate_and_conform_llm_response(
        raw=raw,
        expected_schema=schema_clean,
        label="medicao/metadados",
        required_top_level_keys=["metadados"],
    )

    for msg in validation.warnings:
        _obs_warn(
            obs,
            stage="medicao/metadados.validation",
            message=msg,
            warning_sink=warning_sink,
        )

    return validation.payload

def _extract_itens_orcamentarios_llm(
    section:         dict,
    schema:          dict,
    exemplo:         dict,
    client:          PeersBrainOpenAI,
    model:           str,
    max_chunk_chars: int = MAX_CHUNK_CHARS,
    max_retries:     int = MAX_RETRIES,
    warning_sink:    list[str] | None = None,
    obs:             ObservabilityContext | None = None,
) -> list[dict]:
    """
    Fallback real para extrair `metadados.itens_orcamentarios` via LLM.

    Estratégia:
      - Extrai somente o subcampo `metadados.itens_orcamentarios`
      - Usa chunking com reinjeção do header da tabela quando necessário
      - Valida estruturalmente cada resposta
      - Mescla os pedaços com merge guiado pelo schema
    """
    metadados_schema = schema.get("metadados", {}) or {}
    itens_schema = metadados_schema.get("itens_orcamentarios", [])

    schema_for_llm = {
        "metadados": {
            "itens_orcamentarios": itens_schema
        }
    }
    exemplo_for_llm = {
        "metadados": {
            "itens_orcamentarios": (
                (exemplo.get("metadados") or {}).get("itens_orcamentarios") or []
            )
        }
    }

    notes = _collect_extraction_notes(schema_for_llm)
    special_parts = [
        "## Instrução especial\n"
        "- Extraia EXCLUSIVAMENTE `metadados.itens_orcamentarios`.\n"
        "- Reconstrua a hierarquia `grupos -> itens -> subitens` com base na estrutura visível da tabela.\n"
        "- Não preencha `titulo`, `resumo_periodo` ou outros campos de `metadados` nesta chamada.\n"
        "- Quando um trecho começar no meio da tabela, extraia apenas os registros visíveis no trecho."
    ]
    if notes:
        special_parts.append("## Notas de extração\n" + "\n".join(f"- {n}" for n in notes))
    special = "\n\n".join(special_parts)

    schema_clean = _strip_control_keys(schema_for_llm)
    exemplo_clean = _strip_control_keys(exemplo_for_llm)

    strategy = _infer_merge_strategy(schema_clean)

    def _call_chunk(content: str, label: str) -> dict:
        user_prompt = _build_extraction_prompt(
            text=content,
            schema=schema_clean,
            exemplo=exemplo_clean,
            section_hint=label,
            special_instructions=special,
        )

        raw = _call_llm(
            client,
            model,
            _EXTRACTION_SYSTEM,
            user_prompt,
            label=label,
            max_retries=max_retries,
        )

        _obs_inc(obs, "llm_calls_total", 1)
        _obs_inc(obs, "llm_calls_medicao_itens_fallback", 1)
        _obs_event(obs, label, "Chamada LLM de fallback concluída com sucesso.")

        validation = _parse_validate_and_conform_llm_response(
            raw=raw,
            expected_schema=schema_clean,
            label=label,
            required_top_level_keys=["metadados"],
        )

        for msg in validation.warnings:
            _obs_warn(
                obs,
                stage=f"{label}.validation",
                message=msg,
                warning_sink=warning_sink,
            )

        return validation.payload

    content = section["content"]

    if len(content) <= max_chunk_chars:
        payload = _call_chunk(content, "medicao/itens_orcamentarios")
        itens = ((payload.get("metadados") or {}).get("itens_orcamentarios")) or []
        return itens if isinstance(itens, list) else []

    sub_blocks = _split_medicao_subblocks(section, max_chunk_chars)
    _obs_inc(obs, "medicao_fallback_chunked_sections", 1)
    _obs_inc(obs, "medicao_fallback_subblocks_total", len(sub_blocks))
    _obs_event(
        obs,
        "medicao/itens_orcamentarios.chunking",
        "Fallback de itens dividido em sub-blocos.",
        subblocks=len(sub_blocks),
    )

    partial_payloads: list[dict] = []

    for i, sub in enumerate(sub_blocks, start=1):
        label = f"medicao/itens_orcamentarios/chunk-{i:02d}"
        try:
            payload = _call_chunk(sub["content"], label)
            partial_payloads.append(payload)
            _obs_inc(obs, "medicao_fallback_subblocks_success", 1)
        except LLMStructuralValidationError as exc:
            _obs_inc(obs, "medicao_fallback_subblocks_failed", 1)
            _obs_warn(
                obs,
                stage=label,
                message=f"Validação estrutural do chunk falhou: {exc}",
                warning_sink=warning_sink,
            )
        except Exception as exc:
            _obs_inc(obs, "medicao_fallback_subblocks_failed", 1)
            _obs_warn(
                obs,
                stage=label,
                message=f"Chunk de fallback falhou: {exc}",
                warning_sink=warning_sink,
            )

    if not partial_payloads:
        raise RuntimeError(
            "Fallback LLM de itens_orcamentarios falhou em todos os sub-blocos."
        )

    merged_payload = (
        _merge_results(partial_payloads, strategy)
        if len(partial_payloads) > 1
        else partial_payloads[0]
    )

    itens = ((merged_payload.get("metadados") or {}).get("itens_orcamentarios")) or []
    return itens if isinstance(itens, list) else []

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
    Transpõe o markdown de um processo de Medição para JSON estruturado.

    Regras de schema:
      - no fluxo oficial, schema_file deve vir explicitamente da classificação
      - fallback legado só é permitido quando allow_schema_fallback=True
    """
    warnings: list[str] = []
    errors: list[str] = []

    obs = _build_observability_context(
        process_key="medicao",
        process_label="Medição",
        requested_schema_file=schema_file,
    )

    requested_schema = schema_file or ""

    if not markdown or not markdown.strip():
        msg = "Markdown vazio — nada para extrair."
        _obs_error(obs, stage="medicao/transpose", message=msg, error_sink=errors)
        return _build_response(
            success=False,
            schema_file=requested_schema or "__unknown__",
            data=None,
            warnings=warnings,
            errors=errors,
            metadata=_observability_metadata(
                obs,
                base_metadata={
                    "requested_schema_file": requested_schema or None,
                    "allow_schema_fallback": allow_schema_fallback,
                },
            ),
        )

    sanitized = _sanitize(markdown)
    logger.info("─" * 60)
    logger.info("data_transposer_medicao | MD: %s chars", f"{len(sanitized):,}")
    logger.info(
        "Schema solicitado para medição: %s",
        schema_file or "(não informado)",
    )

    schema = _load_schema(
        process_key="medicao",
        schemas_dir=Path(schemas_dir),
        schema_file=schema_file,
        allow_legacy_fallback=allow_schema_fallback,
    )
    if schema is None:
        msg = (
            "Falha ao carregar schema de medição. "
            "Verifique se schema_file foi informado corretamente."
        )
        _obs_error(obs, stage="medicao/schema", message=msg, error_sink=errors)
        return _build_response(
            success=False,
            schema_file=requested_schema or "__unknown__",
            data=None,
            warnings=warnings,
            errors=errors,
            metadata=_observability_metadata(
                obs,
                base_metadata={
                    "requested_schema_file": requested_schema or None,
                    "allow_schema_fallback": allow_schema_fallback,
                    "schemas_dir": str(schemas_dir),
                },
            ),
        )

    schema_meta = _schema_load_metadata(schema)
    effective_schema_file = (
        schema_meta["effective_schema_file"] or requested_schema or "__unknown__"
    )
    obs.effective_schema_file = effective_schema_file

    _obs_attr(obs, "requested_schema_file", requested_schema or None)
    _obs_attr(obs, "effective_schema_file", effective_schema_file)
    _obs_attr(obs, "allow_schema_fallback", allow_schema_fallback)
    _obs_attr(obs, "used_legacy_fallback", schema_meta.get("used_legacy_fallback"))
    _obs_event(
        obs,
        "medicao/schema",
        "Schema carregado com sucesso.",
        requested_schema_file=requested_schema or None,
        effective_schema_file=effective_schema_file,
        allow_schema_fallback=allow_schema_fallback,
    )

    # ... restante da função segue igual
    exemplo  = schema.get("exemplo", {})
    sections = _parse_sections(sanitized)
    section  = _select_medicao_section(sections)

    if section is None:
        msg = "Nenhuma seção de medição encontrada."
        logger.error(msg)
        _obs_error(obs, stage="medicao/transpose", message=msg, error_sink=errors)
        return _build_response(
            success=False,
            schema_file=effective_schema_file,
            data=None,
            errors=errors,
            metadata={
                "requested_schema_file": requested_schema or None,
                "effective_schema_file": effective_schema_file,
                "sections_found": [s["name"] for s in sections],
            },
        )
    
    _obs_attr(obs, "selected_section", section["name"])
    _obs_event(obs, "medicao/section_selection", "Seção principal selecionada.", section=section["name"])

    logger.info(
        "Seção selecionada: '%s' (%s chars)",
        section["name"], f"{len(section['content']):,}",
    )

    client = PeersBrainOpenAI(auth_token=auth_token or "", base_url=base_url)

    headers, data_rows = _parse_md_table(section["content"])
    logger.info("Tabela: %d colunas | %d linhas de dados", len(headers), len(data_rows))

    # ── Âncora determinística: Hierarquia + Linha ──────────────────────────
    # As planilhas padronizadas garantem sempre essas duas colunas adjacentes.
    # Quando detectadas, evitamos todo o scoring heurístico.
    anchor_hier, anchor_name = _detect_hier_linha_anchor(
        section["content"], headers, data_rows
    )

    if anchor_hier is not None:
        hier_col = anchor_hier
        name_col = anchor_name
        _obs_event(
            obs,
            "medicao/hierarchy",
            "Âncora Hierarquia+Linha detectada deterministicamente.",
            hierarchy_col=hier_col,
            name_col=name_col,
            anchor_method="hier_linha_anchor",
        )
        logger.info(
            "Âncora Hierarquia+Linha: hier_col=%d, name_col=%d — heurística ignorada.",
            hier_col, name_col,
        )
    else:
        # Fallback: scoring heurístico original
        hier_col = _detect_hierarchy_col(headers, data_rows)
        name_col = _detect_name_col(headers, data_rows, hier_col)

        if hier_col is not None:
            _obs_event(
                obs,
                "medicao/hierarchy",
                "Coluna de hierarquia detectada com sucesso (heurística).",
                hierarchy_col=hier_col,
                hierarchy_header=headers[hier_col] if hier_col < len(headers) else None,
            )
        else:
            _obs_warn(
                obs,
                stage="medicao/hierarchy",
                message="Coluna de hierarquia não detectada com confiança suficiente.",
                warning_sink=warnings,
            )

    fallback_used = False

    _obs_attr(obs, "hierarchy_col", hier_col)
    _obs_attr(obs, "name_col", name_col)
    _obs_attr(
        obs,
        "name_col_header",
        headers[name_col] if name_col is not None and name_col < len(headers) else None,
    )

    if hier_col is not None and name_col is not None:
        ctx_headers = _extract_context_headers(section["content"], len(headers))
        effective_headers_for_roles = ctx_headers if ctx_headers else headers
        roles = _detect_column_roles(effective_headers_for_roles)
        roles["name_col"] = name_col
        itens = _extract_itens_orcamentarios(data_rows, hier_col, roles)

        _obs_event(
            obs,
            "medicao/deterministic_extraction",
            "Extração determinística de itens executada.",
            hierarchy_col=hier_col,
            name_col=name_col,
        )

        # fallback opcional quando a heurística funcionou estruturalmente,
        # mas a extração ainda assim veio vazia
        if not itens and data_rows:
            _obs_warn(
                obs,
                stage="medicao/itens_orcamentarios",
                message="Extração determinística retornou lista vazia; acionando fallback LLM.",
                warning_sink=warnings,
            )
            try:
                itens = _extract_itens_orcamentarios_llm(
                    section=section,
                    schema=schema,
                    exemplo=exemplo,
                    client=client,
                    model=model,
                    max_retries=max_retries,
                    warning_sink=warnings,
                    obs=obs,
                )
                fallback_used = True
            except Exception as exc:
                _obs_warn(
                    obs,
                    stage="medicao/itens_orcamentarios",
                    message=f"Fallback LLM após extração vazia falhou: {exc}",
                    warning_sink=warnings,
                )

    else:
        missing_parts = []
        if hier_col is None:
            missing_parts.append("coluna de hierarquia")
        if name_col is None:
            missing_parts.append("coluna de nome")

        _obs_warn(
            obs,
            stage="medicao/structure_detection",
            message=(
                f"Detecção estrutural insuficiente ({', '.join(missing_parts)}) — "
                "acionando fallback LLM para itens_orcamentarios."
            ),
            warning_sink=warnings,
        )

        try:
            itens = _extract_itens_orcamentarios_llm(
                section=section,
                schema=schema,
                exemplo=exemplo,
                client=client,
                model=model,
                max_retries=max_retries,
                warning_sink=warnings,
                obs=obs,
            )
            fallback_used = True
        except Exception as exc:
            msg = f"Fallback LLM de itens_orcamentarios falhou: {exc}"
            _obs_error(
                obs,
                stage="medicao/itens_orcamentarios",
                message=msg,
                error_sink=errors,
            )
            return _build_response(
                success=False,
                schema_file=effective_schema_file,
                data=None,
                warnings=warnings,
                errors=errors,
                metadata=_observability_metadata(
                    obs,
                    base_metadata={
                        **schema_meta,
                        "selected_section": section["name"],
                        "table_columns": len(headers),
                        "table_rows": len(data_rows),
                        "hierarchy_col": hier_col,
                        "name_col": name_col,
                    },
                ),
            )

    try:
        llm_result = _extract_metadados_llm(
            section_content=section["content"],
            schema=schema,
            exemplo=exemplo,
            client=client,
            model=model,
            max_retries=max_retries,
            warning_sink=warnings,
            obs=obs,
        )

    except LLMStructuralValidationError as exc:
        msg = f"Validação estrutural da resposta LLM falhou: {exc}"
        logger.error(msg)
        _obs_error(obs, stage="medicao/transpose", message=msg, error_sink=errors)
        return _build_response(
            success=False,
            schema_file=effective_schema_file,
            data=None,
            warnings=warnings,
            errors=errors,
            metadata={
                "selected_section": section["name"],
                "effective_schema_file": effective_schema_file,
            },
        )
    except Exception as exc:
        msg = f"Extração LLM de metadados falhou: {exc}"
        logger.error(msg)
        _obs_error(obs, stage="medicao/transpose", message=msg, error_sink=errors)
        return _build_response(
            success=False,
            schema_file=effective_schema_file,
            data=None,
            warnings=warnings,
            errors=errors,
            metadata={
                "selected_section": section["name"],
                "effective_schema_file": effective_schema_file,
            },
        )

    result = llm_result if isinstance(llm_result, dict) else {}

    if "metadados" not in result or not isinstance(result["metadados"], dict):
        result["metadados"] = {}

    result["metadados"]["itens_orcamentarios"] = itens if itens is not None else []

    _obs_attr(obs, "itens_orcamentarios_fallback_used", fallback_used)
    _obs_attr(
        obs,
        "itens_orcamentarios_count",
        len(itens) if isinstance(itens, list) else 0,
    )
    _obs_event(
        obs,
        "medicao/itens_orcamentarios",
        "Itens orçamentários incorporados ao payload final.",
        fallback_used=fallback_used,
        itens_count=len(itens) if isinstance(itens, list) else 0,
    )

    conformed_result = _finalize_payload_to_schema(result, schema)

    _obs_attr(obs, "markdown_chars", len(sanitized))
    _obs_attr(obs, "raw_top_level_keys", list(result.keys()) if isinstance(result, dict) else [])
    _obs_attr(obs, "conformed_top_level_keys", list(conformed_result.keys()))
    _obs_event(obs, "medicao/finalize", "Payload final conformado ao schema.")

    base_metadata = {
        **schema_meta,
        "selected_section": section["name"],
        "table_columns": len(headers),
        "table_rows": len(data_rows),
        "hierarchy_col": hier_col,
        "name_col": name_col,
        "name_col_header": headers[name_col] if name_col is not None and name_col < len(headers) else None,
    }
    metadata = _observability_metadata(obs, base_metadata=base_metadata)

    logger.info(
        "Transposição de medição concluída. Campos de topo após conformidade: %s",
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