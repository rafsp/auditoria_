# docflow/pipeline/json_builder.py
"""
JSON Builder — extração estruturada de planilhas financeiras.

Posição no pipeline
───────────────────
    sheet_preprocessor  →  process_classifier  →  json_builder
         (.xlsx → .md)       (.md → processo)      (.md + processo → JSON)

Responsabilidade
────────────────
Recebe o markdown gerado pelo sheet_preprocessor e a classificação
produzida pelo process_classifier e devolve o JSON estruturado
preenchido com os dados da planilha, usando o schema correto para
o processo identificado.

Problema de extravasamento (data leakage)
──────────────────────────────────────────
Planilhas financeiras têm múltiplas abas (Resumo, Orçado X Realizado,
Participantes, Descrição, Fornecedores, Peça Orçamentária…). O MD gerado
pelo sheet_preprocessor concatena todas as abas numa única string.

Sem filtragem, a LLM lê TODAS as seções e tenta preencher o schema
com dados de abas irrelevantes — gerando grupos como "S1", "PARTICIPANTES",
"FORNECEDORES", "MOTOR DE CONFORMIDADE" dentro de `itens_orcamentarios`
quando o schema de Medição esperava apenas COMPONENTES, SERVIÇOS e CONTINGÊNCIA.

Solução: Section Selector
──────────────────────────
Antes de enviar o texto à LLM, o builder executa `_select_relevant_sections`:

  1. Divide o MD em seções (fronteiras ##).
  2. Pontua cada seção com sinais estruturais derivados do schema
     (nomes de campos, termos do domínio financeiro).
  3. Calcula o threshold = max_score × SECTION_SCORE_THRESHOLD (padrão 50%).
  4. Retém apenas seções com score ≥ threshold.
  5. Adiciona ao contexto fixo as seções excluídas que sejam marcadas
     como auxiliares (ex: QUANTUM no Rateio).

Resultado para Medição:
  "Orçado X Realizado"      → score 29 → ✓ selecionada
  "Revisão Orçamentária…"   → score 10 → ✗ descartada (< 14.5)
  "Participantes"           → score  1 → ✗ descartada
  "Peça Orçamentária 2026"  → score  1 → ✗ descartada

O seletor é 100% determinístico — sem chamadas LLM adicionais.

Uso básico
──────────
    from process_classifier import ProcessClassifier
    from json_builder import build_json, diagnose_md

    classifier = ProcessClassifier(auth_token=TOKEN, base_url=URL)
    result     = classifier.classify_from_file("planilha_normalizado.md")

    json_data  = build_json(
        markdown=markdown_text,
        classification=result,
        auth_token=TOKEN,
        base_url=URL,
    )
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from peersbrain.wrappers.openai import PeersBrainOpenAI

if TYPE_CHECKING:
    from process_classifier import ClassificationResult


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOG_FILE = Path("logs/json_builder.log")
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)

logger = logging.getLogger("json_builder")


# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------

BASE_URL    = "https://azu-fd-ep-peershub-dev-fvgfatb6c6dufkhk.z01.azurefd.net/api/"
MODEL       = "gpt-4.1"
SCHEMAS_DIR = Path("schemas")

MAX_EXTRACT_CHARS = 55_000   # threshold: MDs menores que isso vão direto para extração sem chunking
MAX_CHUNK_CHARS   = 30_000   # budget de dados por chamada LLM em seções grandes (controla tamanho do output)
CONTEXT_BUDGET    = 10_000   # chars máximos do bloco de contexto fixo injetado/chunk
MAX_RETRIES       = 3
RETRY_BACKOFF     = 2.0

# Chaves do schema que são controle/metadados internos — nunca enviadas à LLM
# como campos a preencher (mas podem ser extraídas antes do strip para instruções).
_SCHEMA_CONTROL_KEYS: set[str] = {
    "exemplo",
    "_section_hints",
    "_section_threshold",
    "_section_field_map",
    "_field_hints",           # instruções por campo — extraídas antes do strip
}

# Seções cujo conteúdo é injetado como contexto fixo em todos os chunks
# mesmo que não sejam a seção principal de dados.
CONTEXT_SECTION_PATTERNS: list[str] = [
    r"quantum",
    r"razão\s+da\s+proporcionalidade",
    r"resumo\s+proporcionalidade",
]

# Seções ignoradas completamente (nem dados nem contexto)
IGNORED_SECTION_NAMES: set[str] = {"__prologo__", "Observações"}

# Threshold do seletor de seções:
# seções com score < max_score × threshold são descartadas.
# 0.5 = qualquer seção com menos de 50% do score máximo é ignorada.
SECTION_SCORE_THRESHOLD: float = 0.50

# Sinais estruturais base usados para pontuar seções.
# Cada entrada: (padrão regex ou substring, peso).
# Peso maior = sinal mais discriminante para o schema de Medição/financeiro.
_BASE_SIGNALS: list[tuple[str, int]] = [
    # Fortíssimos — aparecem exclusivamente na aba de dados financeiros
    ("CICLO",                5),
    ("RESUMO DO PERÍODO",    4),
    ("MEDIÇÃO",              4),
    # Fortes
    ("Itens Orçamentários",  3),
    ("Detalhamento",         2),
    ("fixo",                 2),   # marcador de subitem na col. 1
    ("DELTA",                2),
    ("ORÇADO",               2),
    ("REALIZADO",            2),
    # Fracos — presentes em muitas abas
    ("COMPONENTES",          1),
    ("SERVIÇOS",             1),
    ("TOTAL",                1),
]


# ---------------------------------------------------------------------------
# Schema I/O
# ---------------------------------------------------------------------------

def _load_schema_for_process(
    process_key: str,
    schema_file: str | None = None,
    schemas_dir: Path = SCHEMAS_DIR,
) -> dict | None:
    process_dir = schemas_dir / process_key
    if not process_dir.is_dir():
        logger.error("Pasta de schema não encontrada: %s", process_dir.resolve())
        return None

    if schema_file:
        target = process_dir / schema_file
        if not target.exists():
            target = process_dir / f"{schema_file}.json"
        if target.exists():
            return _parse_schema_file(target)
        logger.warning("Schema '%s' não encontrado. Usando o primeiro disponível.", schema_file)

    candidates = sorted(process_dir.glob("*.json"))
    if not candidates:
        logger.error("Nenhum .json em: %s", process_dir)
        return None

    schema = _parse_schema_file(candidates[0])
    logger.info("Schema carregado: %s/%s", process_key, candidates[0].name)
    return schema


def _parse_schema_file(path: Path) -> dict:
    raw   = path.read_text(encoding="utf-8")
    lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("//")]
    return json.loads("\n".join(lines))


# ---------------------------------------------------------------------------
# Resolução da classificação → (process_key, schema_file)
# ---------------------------------------------------------------------------

def _resolve_classification(
    classification: "ClassificationResult | str",
) -> tuple[str, str | None]:
    if isinstance(classification, str):
        return classification, None

    process_key  = classification.process
    schema_file: str | None = None
    try:
        variants = [
            r for ps in classification.process_scores
            if ps.process_key == process_key
            for r in ps.schema_results
        ]
        if variants:
            schema_file = max(variants, key=lambda r: r.coverage_score).schema_file
    except Exception as exc:
        logger.warning("Não foi possível extrair schema_file: %s", exc)

    return process_key, schema_file


# ---------------------------------------------------------------------------
# Sanitização
# ---------------------------------------------------------------------------

def _sanitize(text: str) -> str:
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


def _is_context_section(name: str) -> bool:
    low = name.lower()
    return any(re.search(p, low) for p in CONTEXT_SECTION_PATTERNS)


# ---------------------------------------------------------------------------
# Section Selector — coração da solução para data leakage
# ---------------------------------------------------------------------------

def _score_section(content: str, extra_signals: list[tuple[str, int]] | None = None) -> int:
    """
    Pontua uma seção com base em sinais estruturais.
    Sinais extras podem ser adicionados pelo schema via `_section_hints`.
    """
    signals = _BASE_SIGNALS + (extra_signals or [])
    return sum(w for term, w in signals if term in content)


def _select_relevant_sections(
    all_sections: list[dict],
    schema: dict,
    threshold: float = SECTION_SCORE_THRESHOLD,
) -> tuple[list[dict], list[dict]]:
    """
    Separa as seções do MD em:
      - `data_sections`    → seções selecionadas para extração (score >= threshold)
      - `context_sections` → seções auxiliares (QUANTUM etc.) injetadas como contexto

    Seções com score abaixo do threshold E que não são auxiliares são descartadas.

    O schema pode controlar o comportamento com duas chaves opcionais:

    `_section_hints` — sinais extras para pontuar seções:
        "_section_hints": [["MINHA COLUNA ESPECIAL", 3], ["OUTRO TERMO", 2]]

    `_section_threshold` — threshold de corte (sobrescreve o padrão):
        "_section_threshold": 0.0   → seleciona TODAS as seções (ex: Rateio, onde
                                       todos as abas contêm dados relevantes)
        "_section_threshold": 0.5   → padrão (ex: Medição, uma aba dominante)
        "_section_threshold": 0.3   → intermediário (futuro)

    Retorna (data_sections, context_sections).
    """
    # Threshold pode ser sobrescrito pelo schema
    threshold = float(schema.get("_section_threshold", threshold))

    extra_signals: list[tuple[str, int]] = [
        (term, w)
        for term, w in schema.get("_section_hints", [])
        if isinstance(term, str) and isinstance(w, (int, float))
    ]

    # Seções explicitamente mapeadas no schema nunca são tratadas
    # como puro contexto — sempre entram no pool de dados para extração.
    # (Uma seção pode aparecer no mapa E também ser injetada como contexto,
    #  se declarado em CONTEXT_SECTION_PATTERNS, mas nunca só como contexto.)
    mapped_sections: set[str] = set()
    for pattern in schema.get("_section_field_map", {}):
        mapped_sections.add(pattern.lower())

    def _is_mapped(name: str) -> bool:
        low = name.lower()
        return any(p in low or low in p for p in mapped_sections)

    context_sections: list[dict] = []
    candidate_sections: list[dict] = []

    for s in all_sections:
        name = s["name"]

        if name in IGNORED_SECTION_NAMES:
            continue

        # Seção está explicitamente mapeada → sempre é dado de extração.
        # Mas se também é contexto (ex: QUANTUM), injeta como contexto adicional
        # para que as seções mensais vejam a proporcionalidade como referência.
        if _is_context_section(name):
            if _is_mapped(name):
                # Dual role: dados + contexto
                context_sections.append(s)
                # cai através para candidate_sections abaixo
            else:
                context_sections.append(s)
                continue

        score        = _score_section(s["content"], extra_signals)
        s["score"]   = score
        candidate_sections.append(s)

    if not candidate_sections:
        return all_sections, context_sections   # fallback: usa tudo

    max_score = max(s["score"] for s in candidate_sections)
    cutoff    = max_score * threshold

    selected   = [s for s in candidate_sections if s["score"] >= cutoff]
    discarded  = [s for s in candidate_sections if s["score"] <  cutoff]

    logger.info(
        "Section selector | max_score=%d | cutoff=%.1f | "
        "selecionadas=%d | descartadas=%d",
        max_score, cutoff, len(selected), len(discarded),
    )
    for s in sorted(candidate_sections, key=lambda x: x["score"], reverse=True):
        flag = "✓" if s["score"] >= cutoff else "✗"
        logger.info(
            "  %s [%3d] %s (%s chars)",
            flag, s["score"], s["name"], f"{len(s['content']):,}",
        )

    return selected, context_sections


# ---------------------------------------------------------------------------
# Chunking de seções
# ---------------------------------------------------------------------------

def _detect_table_header(lines: list[str]) -> list[str]:
    """
    Detecta o cabeçalho de uma tabela Markdown dentro de uma seção.

    Retorna as linhas do cabeçalho (linha de colunas + linha separadora
    `|---|---`). Se não houver tabela, retorna lista vazia.

    Necessário para que sub-blocos gerados por `_split_section_by_lines`
    carreguem o contexto de colunas — sem isso a LLM de chunks intermediários
    não sabe que está dentro de uma tabela de participantes e retorna [].
    """
    for i, line in enumerate(lines):
        stripped = line.strip()
        # Linha de cabeçalho: começa e termina com | mas não é separador
        if stripped.startswith("|") and not stripped.startswith("|---"):
            # Verifica se a próxima linha é o separador |---|---|
            if i + 1 < len(lines) and lines[i + 1].strip().startswith("|---"):
                return [lines[i], lines[i + 1]]
    return []


def _split_section_by_lines(section: dict, max_chars: int) -> list[dict]:
    """
    Divide uma seção grande em sub-blocos respeitando `max_chars`.

    Cada sub-bloco recebe:
      - O cabeçalho da seção (linha ##)
      - O cabeçalho da tabela Markdown detectado na seção (colunas + separador)
      - Um subconjunto das linhas de dados

    Injetar o cabeçalho da tabela em cada sub-bloco garante que a LLM
    entenda a estrutura de colunas mesmo em chunks intermediários, resolvendo
    o problema de participantes ausentes nas abas mensais do Rateio.
    """
    lines            = section["content"].split("\n")
    section_header   = lines[0]          # ex: ## 01 JAN
    body_lines       = lines[1:]

    # Detecta cabeçalho de tabela Markdown (colunas + separador)
    table_header = _detect_table_header(body_lines)
    table_header_set = set(table_header)   # para deduplicação no loop

    # Tamanho fixo do prefixo injetado em cada sub-bloco
    prefix_lines = [section_header] + table_header
    prefix_len   = sum(len(l) + 1 for l in prefix_lines)

    if table_header:
        logger.info(
            "Seção '%s': cabeçalho de tabela detectado (%d linhas → %d chars injetados/bloco)",
            section["name"], len(table_header), prefix_len,
        )

    sub_blocks: list[dict] = []
    current     = list(prefix_lines)
    current_len = prefix_len

    for line in body_lines:
        # Não duplica linhas do cabeçalho de tabela já injetadas
        if line in table_header_set:
            continue

        if current_len + len(line) + 1 > max_chars and len(current) > len(prefix_lines):
            sub_blocks.append({
                "name":       section["name"],
                "content":    "\n".join(current),
                "start":      section.get("start", 0),
                "is_partial": True,
            })
            current     = list(prefix_lines) + [line]
            current_len = prefix_len + len(line) + 1
        else:
            current.append(line)
            current_len += len(line) + 1

    if current:
        sub_blocks.append({
            "name":       section["name"],
            "content":    "\n".join(current),
            "start":      section.get("start", 0),
            "is_partial": len(sub_blocks) > 0,
        })

    logger.info(
        "Seção '%s' (%s chars) subdividida em %d sub-blocos%s.",
        section["name"], f"{len(section['content']):,}", len(sub_blocks),
        " (com header de tabela injetado)" if table_header else "",
    )
    return sub_blocks


def _group_into_chunks(data_sections: list[dict], max_chars: int) -> list[dict]:
    chunks: list[dict]          = []
    current_sections: list[dict] = []
    current_chars                = 0

    for section in data_sections:
        sec_len = len(section["content"])

        if sec_len > max_chars:
            if current_sections:
                chunks.append({
                    "sections": current_sections,
                    "content":  "\n\n".join(s["content"] for s in current_sections),
                })
                current_sections = []
                current_chars    = 0
            for sub in _split_section_by_lines(section, max_chars):
                chunks.append({"sections": [sub], "content": sub["content"]})

        elif current_chars + sec_len > max_chars and current_sections:
            chunks.append({
                "sections": current_sections,
                "content":  "\n\n".join(s["content"] for s in current_sections),
            })
            current_sections = [section]
            current_chars    = sec_len
        else:
            current_sections.append(section)
            current_chars += sec_len

    if current_sections:
        chunks.append({
            "sections": current_sections,
            "content":  "\n\n".join(s["content"] for s in current_sections),
        })

    return chunks


# ---------------------------------------------------------------------------
# Merge guiado pelo schema
# ---------------------------------------------------------------------------

def _infer_merge_strategy(schema_node: dict | list) -> dict:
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
            # "type": "object" indica um sub-objeto estruturado — tratar como
            # object (merge campo a campo) em vez de scalar. Isso corrige nós
            # como `rateio_oidf`, `quantum`, `resumo` e `dados_bancarios` que
            # têm "type": "object" mas contêm campos relevantes a mesclar.
            fields = {}
            for key, val in schema_node.items():
                if key in _INTERNAL_CONTROL_KEYS or key in ("type", "descricao"):
                    continue
                fields[key] = _infer_merge_strategy(val)
            return {"strategy": "object", "fields": fields}
        # Todos os demais tipos primitivos (string, number, boolean) → scalar
        return {"strategy": "scalar"}

    fields = {}
    for key, val in schema_node.items():
        if key in _INTERNAL_CONTROL_KEYS or key == "descricao":
            continue
        fields[key] = _infer_merge_strategy(val)

    return {"strategy": "object", "fields": fields}


def _guess_dedup_key(item_def: dict) -> str | None:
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


def _merge_results(results: list[dict], strategy: dict) -> dict:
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
            # Passa item_strategy para que _merge_arrays possa fazer deep merge
            # em colisões de dedup_key (ex: mesmo mês vindo de vários chunks)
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


def _deep_merge_into(existing: dict, incoming: dict, item_strategy: dict | None) -> None:
    """
    Merge recursivo de `incoming` em `existing`, guiado por `item_strategy`.

    Regras por tipo de campo:
      scalar → primeiro não-null vence (nunca sobrescreve valor já preenchido)
      array  → listas são concatenadas e deduplicadas pela dedup_key do item,
               permitindo que arrays aninhados cresçam entre chunks
      object → merge recursivo campo a campo

    Esta função é chamada por `_merge_arrays` quando dois itens têm o mesmo
    dedup_key (ex: mes="01 JAN" aparece em múltiplos chunks). Sem ela, apenas
    o primeiro chunk contribuiria para o array `participantes` daquele mês.
    """
    if not item_strategy:
        # Fallback sem estratégia: fill-null simples
        for k, v in incoming.items():
            if existing.get(k) is None and v is not None:
                existing[k] = v
        return

    fields = item_strategy.get("fields", {})

    for k, v in incoming.items():
        field_strat = fields.get(k, {"strategy": "scalar"})
        s = field_strat.get("strategy", "scalar")

        if s == "scalar":
            # Primeiro não-null vence
            if existing.get(k) is None and v is not None:
                existing[k] = v

        elif s == "array":
            ex_v = existing.get(k)
            if isinstance(v, list) and v:
                if isinstance(ex_v, list):
                    # Concatena e deduplicar recursivamente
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
    lists: list[list],
    dedup_key: str | None,
    item_strategy: dict | None = None,
) -> list:
    """
    Concatena listas de múltiplos chunks e deduplica por `dedup_key`.

    Quando dois itens têm o mesmo dedup_key, em vez de apenas preencher campos
    nulos (comportamento anterior), chama `_deep_merge_into` para propagar
    arrays aninhados recursivamente — permitindo que participantes de chunks
    diferentes do mesmo mês sejam consolidados corretamente.
    """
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
            seen[key_val] = dict(item)   # cópia para evitar mutação do original
        else:
            # Deep merge: propaga arrays aninhados além de apenas fill-null
            _deep_merge_into(seen[key_val], item, item_strategy)

    return list(seen.values())


# ---------------------------------------------------------------------------
# Chamada à LLM
# ---------------------------------------------------------------------------

def _call_llm(
    client:        PeersBrainOpenAI,
    model:         str,
    system:        str,
    user:          str,
    label:         str,
    max_retries:   int   = MAX_RETRIES,
    retry_backoff: float = RETRY_BACKOFF,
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
            )
            finish  = response.choices[0].finish_reason
            in_tok  = response.usage.prompt_tokens
            out_tok = response.usage.completion_tokens

            logger.info(
                "LLM | '%s' | entrada: %d | saída: %d | stop: %s",
                label, in_tok, out_tok, finish,
            )
            if finish == "length":
                logger.warning("⚠ '%s' truncado — resposta pode ser incompleta.", label)

            return response.choices[0].message.content

        except openai.RateLimitError as exc:
            logger.warning("Rate limit | '%s' | tentativa %d/%d | %.1fs", label, attempt, max_retries, backoff)
            time.sleep(backoff); backoff *= 2; last_exc = exc

        except openai.APIStatusError as exc:
            if exc.status_code >= 500:
                logger.warning("Erro servidor %d | '%s' | tentativa %d/%d", exc.status_code, label, attempt, max_retries)
                time.sleep(backoff); backoff *= 2; last_exc = exc
            else:
                raise

        except openai.APIConnectionError as exc:
            logger.warning("Falha de conexão | '%s' | tentativa %d/%d", label, attempt, max_retries)
            time.sleep(backoff); backoff *= 2; last_exc = exc

    raise RuntimeError(f"'{label}' — falha após {max_retries} tentativas | {last_exc}")


def _parse_llm_response(raw: str) -> dict:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1]
    if cleaned.endswith("```"):
        cleaned = cleaned.rsplit("```", 1)[0]
    return json.loads(cleaned.strip())


# ---------------------------------------------------------------------------
# System prompt de extração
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


def _build_extraction_prompt(
    text: str,
    metadados: dict,
    exemplo: dict,
    section_hint: str = "",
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
        f"## Schema esperado\n\n```json\n{json.dumps(metadados, ensure_ascii=False, indent=2)}\n```\n\n"
        f"## Exemplo de saída\n\n```json\n{json.dumps(exemplo, ensure_ascii=False, indent=2)}\n```\n\n"
        f"Preencha o JSON com os dados do documento acima."
    )


# ---------------------------------------------------------------------------
# Limpeza recursiva de chaves de controle internas (Fix 1)
# ---------------------------------------------------------------------------

# Chaves de controle que podem aparecer em qualquer nível do schema ou exemplo.
# Nunca devem ser enviadas à LLM como campos a preencher.
# ATENÇÃO: _instrucoes_hierarquia, _extraction_notes e _nota são extraídas
# ANTES do strip e injetadas como bloco de instruções explícito no prompt.
_INTERNAL_CONTROL_KEYS: frozenset[str] = frozenset({
    "_extraction_notes",
    "_nota",
    "_instrucoes_hierarquia",
    "_section_hints",
    "_section_threshold",
    "_section_field_map",
    "_field_hints",
    "exemplo",
    "descricao",    # chave descritiva do schema, não dado a extrair
})


def _strip_control_keys(obj: Any) -> Any:
    """
    Remove recursivamente todas as chaves de _INTERNAL_CONTROL_KEYS de dicts
    em qualquer nível de profundidade.

    Necessário porque _SCHEMA_CONTROL_KEYS só filtra o topo do schema.
    Chaves como `_extraction_notes` dentro de `rateio_oidf` ou `_nota` dentro
    de itens do `exemplo` chegam à LLM como campos a preencher, quebrando a
    extração.
    """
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
# Extração de instruções especiais do exemplo/schema (antes do strip)
# ---------------------------------------------------------------------------

def _extract_special_instructions(
    exemplo:     dict,
    schema:      dict,
    field_hints: dict | None = None,
) -> str:
    """
    Coleta instruções de extração do exemplo e do schema ANTES de _strip_control_keys.

    Fontes (em ordem de aparição no bloco gerado):
    1. exemplo._instrucoes_hierarquia → regras de hierarquia dos itens
    2. field_hints                    → instruções por campo (do schema raiz,
                                        passadas explicitamente pois já foram
                                        removidas de extraction_schema)
    3. _extraction_notes em nós do schema → dicas de formato/estrutura

    Retorna bloco de texto formatado para injetar no prompt antes do conteúdo
    da planilha, ou "" se não houver nenhuma instrução.

    Como adicionar instruções no schema:
      "_instrucoes_hierarquia" (em exemplo):
        ["Grupos de 1º nível: MAIÚSCULAS. Itens de 2º nível: Title Case."]

      "_field_hints" (no topo do schema):
        {"metadados.mes_vigente": "Use a ÚLTIMA aba mensal do documento."}

      "_extraction_notes" (em qualquer nó do schema):
        "A tabela tem formato esparso — col 1 = nome, col 2 = adesão..."
    """
    blocks: list[str] = []

    # 1. Instruções de hierarquia no topo do exemplo
    hier = exemplo.get("_instrucoes_hierarquia") if isinstance(exemplo, dict) else None
    if isinstance(hier, list) and hier:
        blocks.append("## Instruções de hierarquia (obrigatórias)")
        for rule in hier:
            blocks.append(f"- {rule}")

    # 2. _field_hints — instruções específicas por campo
    effective_hints = field_hints or (
        schema.get("_field_hints", {}) if isinstance(schema, dict) else {}
    )
    if isinstance(effective_hints, dict) and effective_hints:
        if blocks:
            blocks.append("")
        blocks.append("## Instruções por campo")
        for field_path, hint in effective_hints.items():
            blocks.append(f"- `{field_path}`: {hint}")

    # 3. _extraction_notes em qualquer nível do schema
    notes = _collect_extraction_notes(schema)
    if notes:
        if blocks:
            blocks.append("")
        blocks.append("## Notas de extração")
        for note in notes:
            blocks.append(f"- {note}")

    return "\n".join(blocks)


def _collect_extraction_notes(node: Any) -> list[str]:
    """Coleta todos os valores de _extraction_notes recursivamente no schema."""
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
# Filtragem de schema por seção (Fix B — section routing)
# ---------------------------------------------------------------------------

def _filter_schema_for_sections(
    extraction_schema: dict,
    section_names: list[str],
    section_field_map: dict[str, list[str]],
) -> dict:
    """
    Filtra `extraction_schema` para incluir apenas os campos relevantes às
    seções presentes em `section_names`, de acordo com `_section_field_map`.

    Reduz o schema enviado à LLM em chunks de seções especializadas (ex:
    "Rateio OIDF" → só `rateio_oidf`), evitando que a LLM tente preencher
    estruturas gigantes (ex: `meses`) com dados de uma seção diferente.

    `metadados` é sempre incluído como âncora de contexto, independente
    do mapeamento. Seções sem entrada no mapa recebem o schema completo.

    Exemplo de _section_field_map no schema:
        {
            "QUANTUM":     ["quantum"],
            "Rateio OIDF": ["rateio_oidf"],
            "Resumo":      ["resumo"]
        }
    """
    if not section_field_map or not section_names:
        return extraction_schema

    # Coleta os campos declarados para as seções presentes no chunk
    relevant: set[str] = set()
    for sec_name in section_names:
        for pattern, fields in section_field_map.items():
            # Comparação case-insensitive por substring
            if pattern.lower() in sec_name.lower() or sec_name.lower() in pattern.lower():
                relevant.update(fields)

    # Se nenhuma seção casou com o mapa, usa schema completo
    if not relevant:
        return extraction_schema

    # "metadados" é incluído apenas quando explicitamente declarado no _section_field_map
    # para a seção em questão. Seções como QUANTUM que só precisam extrair "quantum"
    # não devem receber "metadados" como âncora, pois não têm informação temporal
    # (mes_vigente, competencia) e causam hallucination no merge first-value-wins.
    # Para incluir metadados em uma seção, declare-o explicitamente:
    #   "JAN": ["meses", "metadados"]
    filtered = {k: v for k, v in extraction_schema.items() if k in relevant}
    return filtered


# ---------------------------------------------------------------------------
# Chamada unitária
# ---------------------------------------------------------------------------

def _extract_chunk(
    client:        PeersBrainOpenAI,
    model:         str,
    text:          str,
    metadados:     dict,
    exemplo:       dict,
    process_key:   str,
    chunk_label:   str,
    field_hints:   dict | None = None,   # _field_hints do schema raiz, já extraídos
) -> dict:
    # 1. Filtra o exemplo para ter os mesmos campos de topo do schema enviado.
    schema_keys   = set(metadados.keys())
    exemplo_chunk = {k: v for k, v in exemplo.items() if k in schema_keys} if exemplo else {}

    # 2. Extrai instruções especiais ANTES do strip.
    #    Usa o `exemplo` completo (não o filtrado) porque _instrucoes_hierarquia
    #    fica no topo do exemplo e não passa pelo filtro de schema_keys.
    #    `field_hints` vem do schema raiz (stripped antes de chegar aqui, então
    #    deve ser passado explicitamente pelo chamador).
    special_instructions = _extract_special_instructions(
        exemplo or {}, metadados, field_hints=field_hints or {},
    )
    if special_instructions:
        logger.info("Chunk '%s': instruções especiais injetadas (%d chars).", chunk_label, len(special_instructions))

    # 3. Remove chaves de controle internas de todos os níveis do schema e
    #    do exemplo antes de enviar à LLM. Sem isso, _extraction_notes dentro
    #    de rateio_oidf e _nota dentro dos itens do exemplo chegam à LLM como
    #    campos a preencher, quebrando a extração.
    schema_clean  = _strip_control_keys(metadados)
    exemplo_clean = _strip_control_keys(exemplo_chunk)

    user_prompt = _build_extraction_prompt(
        text=text,
        metadados=schema_clean,
        exemplo=exemplo_clean,
        section_hint=chunk_label,
        special_instructions=special_instructions,
    )
    try:
        raw    = _call_llm(client, model, _EXTRACTION_SYSTEM, user_prompt, chunk_label)
        result = _parse_llm_response(raw)
        return result
    except json.JSONDecodeError as e:
        raise RuntimeError(f"JSON inválido '{process_key}' [{chunk_label}]: {e}") from e


# ---------------------------------------------------------------------------
# Ponto de entrada público
# ---------------------------------------------------------------------------

def build_json(
    markdown:       str,
    classification: "ClassificationResult | str",
    auth_token:     str | None = None,
    base_url:       str        = BASE_URL,
    model:          str        = MODEL,
    schemas_dir:    str | Path = SCHEMAS_DIR,
    max_retries:    int        = MAX_RETRIES,
) -> dict | None:
    """
    Extrai e retorna o JSON estruturado de uma planilha financeira.

    Parâmetros
    ----------
    markdown       : conteúdo .md gerado pelo sheet_preprocessor
    classification : ClassificationResult do process_classifier,
                     ou string com o process_key (ex: "medicao", "rateio")
    auth_token     : Peers Brain auth token (None → az cli)
    base_url       : Peers Brain base URL
    model          : modelo LLM a usar
    schemas_dir    : pasta raiz dos schemas
    max_retries    : tentativas em falhas transitórias
    """
    if not markdown or not markdown.strip():
        logger.error("Markdown vazio — nada para extrair.")
        return None

    process_key, schema_file = _resolve_classification(classification)

    logger.info("─" * 60)
    logger.info(
        "json_builder | processo: '%s' | schema: %s | MD: %s chars",
        process_key, schema_file or "(primeiro disponível)", f"{len(markdown):,}",
    )

    schema = _load_schema_for_process(
        process_key=process_key,
        schema_file=schema_file,
        schemas_dir=Path(schemas_dir),
    )
    if schema is None:
        logger.error("Schema não encontrado para '%s'. Abortado.", process_key)
        return None

    # Usa o schema completo como template de extração (exclui chaves de controle).
    # Isso garante que processos com campos fora de "metadados" (ex: Rateio com
    # quantum, meses, rateio_oidf, resumo) sejam extraídos corretamente.
    extraction_schema  = {k: v for k, v in schema.items() if k not in _SCHEMA_CONTROL_KEYS}
    exemplo            = schema.get("exemplo", {})
    section_field_map  = schema.get("_section_field_map", {})
    field_hints        = schema.get("_field_hints", {})   # extraído antes do strip
    client            = PeersBrainOpenAI(auth_token=auth_token, base_url=base_url)
    sanitized         = _sanitize(markdown)

    # ── Caminho rápido: MD pequeno ───────────────────────────────────────
    if len(sanitized) <= MAX_EXTRACT_CHARS:
        logger.info("MD pequeno (%s chars) — extração direta.", f"{len(sanitized):,}")
        try:
            return _extract_chunk(
                client, model, sanitized, extraction_schema, exemplo, process_key,
                chunk_label=f"{process_key}/direto",
                field_hints=field_hints,
            )
        except Exception as exc:
            logger.error("Extração direta falhou: %s", exc)
            return None

    # ── MD grande: section-aware + section selector ──────────────────────
    logger.info("MD grande (%s chars) — section selector + chunking.", f"{len(sanitized):,}")

    all_sections = _parse_sections(sanitized)
    logger.info("Seções totais: %s", [s["name"] for s in all_sections])

    # 1. Selecionar seções relevantes (elimina data leakage)
    data_sections, context_sections = _select_relevant_sections(
        all_sections, schema
    )

    if not data_sections:
        logger.error("Section selector não encontrou seções relevantes. Abortado.")
        return None

    # 2. Monta contexto fixo (seções auxiliares como QUANTUM)
    context_text = "\n\n".join(s["content"] for s in context_sections)
    if len(context_text) > CONTEXT_BUDGET:
        context_text = context_text[:CONTEXT_BUDGET] + "\n[... contexto truncado ...]"
        logger.warning("Contexto fixo truncado em %s chars.", f"{CONTEXT_BUDGET:,}")

    # Injeta lista de seções do documento para que a LLM identifique
    # o mês mais recente (es: "03 MAR" é o último de "01 JAN, 02 FEV, 03 MAR").
    all_section_names = ", ".join(s["name"] for s in data_sections)
    doc_sections_line = f"[SEÇÕES DO DOCUMENTO: {all_section_names}]\n\n"

    context_header = (
        doc_sections_line
        + (
            "[CONTEXTO FIXO — presente em todos os trechos]\n"
            f"{context_text}\n"
            "[FIM DO CONTEXTO FIXO]\n\n"
            if context_text else ""
        )
    )

    # 3. Chunking das seções selecionadas
    data_budget = max(MAX_CHUNK_CHARS - len(context_header), 2_000)
    chunks      = _group_into_chunks(data_sections, max_chars=data_budget)

    logger.info(
        "Seções selecionadas: %s | Chunks: %d | budget/chunk: %s chars",
        [s["name"] for s in data_sections], len(chunks), f"{data_budget:,}",
    )

    # 4. Chamadas LLM
    partial_results: list[dict] = []
    for i, chunk in enumerate(chunks, start=1):
        section_names = [s["name"] for s in chunk["sections"]]
        section_hint  = ", ".join(section_names)
        full_text     = context_header + chunk["content"]
        chunk_label   = f"{process_key}/chunk-{i:02d} ({section_hint})"

        # Fix B: filtra o schema para as seções presentes neste chunk.
        # Chunks de seções especializadas (ex: "Rateio OIDF") recebem apenas
        # os campos relevantes, evitando que a LLM preencha estruturas
        # de outras seções (ex: meses[]) com dados errados ou vazios.
        chunk_schema = _filter_schema_for_sections(
            extraction_schema, section_names, section_field_map
        )

        if chunk_schema is not extraction_schema:
            logger.info(
                "Chunk %d: schema filtrado para seções %s → campos %s",
                i, section_names, list(chunk_schema.keys()),
            )

        logger.info(
            "Chunk %d/%d — %s chars | %s",
            i, len(chunks), f"{len(full_text):,}", section_hint,
        )

        try:
            result = _extract_chunk(
                client, model, full_text, chunk_schema, exemplo,
                process_key, chunk_label,
                field_hints=field_hints,
            )
            if result:
                partial_results.append(result)
                logger.info("Chunk %d: OK — %d campos.", i, len(result))
                # Log de arrays para diagnóstico de merge (ex: participantes por mês)
                for key, val in result.items():
                    if isinstance(val, list):
                        logger.info(
                            "  Chunk %d | %s: %d item(s)",
                            i, key, len(val),
                        )
                        for item in val:
                            if isinstance(item, dict):
                                sub_counts = {
                                    k: len(v)
                                    for k, v in item.items()
                                    if isinstance(v, list)
                                }
                                id_keys = [
                                    f"{k}={item[k]!r}"
                                    for k in ("mes", "numero", "nome")
                                    if k in item
                                ]
                                logger.info(
                                    "    %s | arrays: %s",
                                    ", ".join(id_keys) or "(sem chave id)",
                                    sub_counts or "—",
                                )
        except Exception as exc:
            logger.warning("Chunk %d falhou: %s — continuando.", i, exc)

    if not partial_results:
        logger.error("Nenhum chunk retornou resultado válido.")
        return None

    # 5. Merge guiado pelo schema
    merge_strategy = _infer_merge_strategy(extraction_schema)
    merged = _merge_results(partial_results, merge_strategy)

    logger.info(
        "Merge: %d chunks → %d campos de topo. Seções usadas: %s",
        len(partial_results), len(merged),
        [s["name"] for s in data_sections],
    )
    return merged


# ---------------------------------------------------------------------------
# Diagnóstico (sem custo de API)
# ---------------------------------------------------------------------------

def diagnose_md(doc_text: str, schema: dict | None = None) -> None:
    """
    Imprime o plano completo — section selector + chunking — sem chamar a LLM.

    Parâmetros
    ----------
    doc_text : conteúdo do .md
    schema   : dict do schema JSON (opcional, para aplicar _section_hints)

    Uso:
        from json_builder import diagnose_md
        schema = json.loads(Path("schemas/medicao/SCHEMA_medicao_v4.json").read_text())
        diagnose_md(markdown_text, schema=schema)
    """
    sanitized = _sanitize(doc_text)
    print(f"Total chars : {len(sanitized):,}")

    if len(sanitized) <= MAX_EXTRACT_CHARS:
        print("→ MD pequeno: 1 chamada direta, sem chunking.")
        return

    all_sections = _parse_sections(sanitized)
    _schema           = schema or {}
    _threshold        = float(_schema.get("_section_threshold", SECTION_SCORE_THRESHOLD))
    _thresh_src       = "schema (_section_threshold)" if "_section_threshold" in _schema else "padrão"
    extraction_schema = {k: v for k, v in _schema.items() if k not in _SCHEMA_CONTROL_KEYS}

    data_sections, context_sections = _select_relevant_sections(all_sections, _schema)

    raw_ctx_len  = sum(len(s["content"]) for s in context_sections)
    ctx_injected = min(raw_ctx_len, CONTEXT_BUDGET)
    data_budget  = max(MAX_CHUNK_CHARS - ctx_injected - 80, 2_000)

    print(f"\nSeções totais    : {len(all_sections)}")
    print(f"Seções contexto  : {[s['name'] for s in context_sections]}")
    print(f"Contexto injetado: {ctx_injected:,} chars / chunk  "
          + ("(truncado ⚠)" if raw_ctx_len > CONTEXT_BUDGET else "(completo ✓)"))
    print(f"Budget dados     : {data_budget:,} chars / chunk")

    print(f"\n── Section Selector (threshold={_threshold:.0%}  [{_thresh_src}]) ──")
    all_scored = [s for s in all_sections if s["name"] not in IGNORED_SECTION_NAMES
                  and not _is_context_section(s["name"])]
    for s in all_scored:
        score = s.get("score", _score_section(s["content"]))
        flag  = "✓ SELECIONADA" if s in data_sections else "✗ descartada "
        print(f"  {flag}  [{score:>3}]  {s['name']:<40} {len(s['content']):>8,} chars")

    print(f"\nSeções de dados selecionadas ({len(data_sections)}):")
    for s in data_sections:
        flag = "  ⚠ será subdividida" if len(s["content"]) > data_budget else ""
        print(f"  {s['name']:<45} {len(s['content']):>8,} chars{flag}")

    chunks = _group_into_chunks(data_sections, max_chars=data_budget)
    print(f"\nChunks planejados: {len(chunks)} chamadas LLM")
    for i, c in enumerate(chunks, 1):
        names = [s["name"] for s in c["sections"]]
        total = len(c["content"]) + ctx_injected
        print(f"  Chunk {i:>2}: {total:>7,} chars enviados | {names}")
