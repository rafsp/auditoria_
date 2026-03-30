# docflow/pipeline/extractor_smart.py
"""
Extração genérica para MDs de qualquer tamanho — v2 com chunking por seções.

Problema do chunking cego (v1)
───────────────────────────────
O split por caracteres cortava MDs estruturados (## QUANTUM, ## 01 JAN …) no meio
de uma aba, fazendo a LLM receber dados parciais sem cabeçalho de coluna.
No Rateio, o QUANTUM (8.5k chars) era truncado a 1.9k e chunks posteriores chegavam
sem a lista completa de participantes.

Solução (v2)
────────────
1. _parse_sections        — divide o MD em {nome: conteúdo} usando ## como fronteiras.
2. Separação de contexto  — seções auxiliares (QUANTUM, cabeçalhos fixos) são injetadas
                            em TODOS os chunks como bloco de contexto fixo.
3. _group_into_chunks     — agrupa seções de dados em unidades que cabem em
                            MAX_EXTRACT_CHARS. Seções maiores que o limite são
                            subdivididas por linha (fallback interno).
4. _call_single           — chama a LLM com hint das seções presentes no trecho.
5. _merge_results         — merge guiado pelo schema (scalar / array / object).
                            Dedup key é inferida automaticamente: mes → numero → nome.

Compatibilidade
───────────────
A assinatura pública extract_data_smart() é idêntica à v1.
"""

import json
import logging
import re
import yaml
from pathlib import Path
from pipeline.classifier import _call_llm
from pipeline.sanitize import sanitize_text

logger = logging.getLogger(__name__)

SCHEMAS_DIR  = Path(__file__).parent.parent / "schemas"
PROMPTS_PATH = Path(__file__).parent.parent / "prompts" / "prompts.yaml"

MAX_EXTRACT_CHARS = 10_000   # chars por chamada LLM (dados + contexto)
CONTEXT_BUDGET    = 6_000    # chars máximos de contexto fixo por chunk

# Padrões de nomes de seção que devem ser tratados como contexto fixo global
CONTEXT_SECTION_PATTERNS = [
    r"quantum",
    r"razão\s+da\s+proporcionalidade",
    r"resumo\s+proporcionalidade",
]


# ---------------------------------------------------------------------------
# I/O de schema e prompt
# ---------------------------------------------------------------------------

def _load_prompt_template() -> str:
    with open(PROMPTS_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)["extraction"]


def _load_schema(doc_type: str, flow: str = "recebimento") -> dict | None:
    schema_path = SCHEMAS_DIR / flow / f"{doc_type}.json"
    if not schema_path.exists():
        fallback = SCHEMAS_DIR / "recebimento" / f"{doc_type}.json"
        if fallback.exists():
            logger.info(f"Schema fallback recebimento para '{doc_type}' no fluxo '{flow}'")
            schema_path = fallback
        else:
            logger.warning(f"Schema não encontrado: {schema_path} (nem fallback)")
            return None
    with open(schema_path, "r", encoding="utf-8") as f:
        return json.load(f)


def _parse_llm_response(raw: str) -> dict:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1]
    if cleaned.endswith("```"):
        cleaned = cleaned.rsplit("```", 1)[0]
    return json.loads(cleaned.strip())


# ---------------------------------------------------------------------------
# Parsing de seções
# ---------------------------------------------------------------------------

def _parse_sections(text: str) -> list[dict]:
    """
    Divide o MD em seções usando ## como fronteiras.
    Retorna: [{"name": str, "content": str, "start": int}, ...]
    Texto antes do primeiro ## vira seção "__prologo__".
    """
    pattern = re.compile(r"^(#{1,3} .+)$", re.MULTILINE)
    matches = list(pattern.finditer(text))

    if not matches:
        return [{"name": "__body__", "content": text.strip(), "start": 0}]

    sections = []
    if matches[0].start() > 0:
        sections.append({
            "name": "__prologo__",
            "content": text[: matches[0].start()].strip(),
            "start": 0,
        })

    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        sections.append({
            "name": m.group(1).lstrip("#").strip(),
            "content": text[m.start(): end].strip(),
            "start": m.start(),
        })

    return sections


def _is_context_section(name: str) -> bool:
    """True se a seção deve ser injetada como contexto fixo em todos os chunks."""
    low = name.lower()
    return any(re.search(p, low) for p in CONTEXT_SECTION_PATTERNS)


# ---------------------------------------------------------------------------
# Agrupamento de seções em chunks
# ---------------------------------------------------------------------------

def _split_section_by_lines(section: dict, max_chars: int) -> list[dict]:
    """
    Fallback para seções maiores que max_chars.
    Divide por linha preservando o cabeçalho ## em cada sub-bloco.
    """
    lines = section["content"].split("\n")
    header_line = lines[0]
    body_lines  = lines[1:]

    sub_blocks = []
    current     = [header_line]
    current_len = len(header_line)

    for line in body_lines:
        if current_len + len(line) + 1 > max_chars and len(current) > 1:
            sub_blocks.append({
                "name": section["name"],
                "content": "\n".join(current),
                "start": section["start"],
                "is_partial": True,
            })
            current     = [header_line, line]
            current_len = len(header_line) + len(line) + 1
        else:
            current.append(line)
            current_len += len(line) + 1

    if current:
        sub_blocks.append({
            "name": section["name"],
            "content": "\n".join(current),
            "start": section["start"],
            "is_partial": len(sub_blocks) > 0,
        })

    logger.info(
        f"Seção '{section['name']}' ({len(section['content']):,} chars) "
        f"subdividida em {len(sub_blocks)} sub-blocos."
    )
    return sub_blocks


def _group_into_chunks(
    data_sections: list[dict],
    max_chars: int,
) -> list[dict]:
    """
    Agrupa seções de dados em chunks que caibam em max_chars.
    Seções maiores que o limite são subdivididas internamente.
    """
    chunks: list[dict] = []
    current_sections: list[dict] = []
    current_chars = 0

    for section in data_sections:
        sec_len = len(section["content"])

        if sec_len > max_chars:
            # Flush do grupo atual antes de subdividir
            if current_sections:
                chunks.append({
                    "sections": current_sections,
                    "content": "\n\n".join(s["content"] for s in current_sections),
                })
                current_sections = []
                current_chars    = 0
            for sub in _split_section_by_lines(section, max_chars):
                chunks.append({"sections": [sub], "content": sub["content"]})

        elif current_chars + sec_len > max_chars and current_sections:
            # Não cabe no chunk atual → flush e recomeça
            chunks.append({
                "sections": current_sections,
                "content": "\n\n".join(s["content"] for s in current_sections),
            })
            current_sections = [section]
            current_chars    = sec_len
        else:
            current_sections.append(section)
            current_chars += sec_len

    if current_sections:
        chunks.append({
            "sections": current_sections,
            "content": "\n\n".join(s["content"] for s in current_sections),
        })

    return chunks


# ---------------------------------------------------------------------------
# Estratégia de merge guiada pelo schema
# ---------------------------------------------------------------------------

def _infer_merge_strategy(schema_node: dict | list) -> dict:
    if isinstance(schema_node, list):
        item_def = schema_node[0] if schema_node else {}
        return {
            "strategy": "array",
            "dedup_key": _guess_dedup_key(item_def),
            "item_strategy": _infer_merge_strategy(item_def),
        }

    if not isinstance(schema_node, dict):
        return {"strategy": "scalar"}

    if "type" in schema_node:
        t = schema_node["type"]
        if t == "array":
            items_def = schema_node.get("items", {})
            return {
                "strategy": "array",
                "dedup_key": _guess_dedup_key(items_def),
                "item_strategy": _infer_merge_strategy(items_def),
            }
        return {"strategy": "scalar"}

    fields = {}
    for key, val in schema_node.items():
        if key in ("descricao", "exemplo"):
            continue
        fields[key] = _infer_merge_strategy(val)

    return {"strategy": "object", "fields": fields}


def _guess_dedup_key(item_def: dict) -> str | None:
    if not isinstance(item_def, dict):
        return None
    # Ordem de preferência reflete os schemas existentes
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

    merged = {}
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


def _merge_arrays(
    lists: list[list],
    dedup_key: str | None,
    item_strategy: dict | None,
) -> list:
    combined = []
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
            seen[key_val] = item
        else:
            # Complementa campos nulos com dados de chunks posteriores
            existing = seen[key_val]
            for k, v in item.items():
                if existing.get(k) is None and v is not None:
                    existing[k] = v

    return list(seen.values())


# ---------------------------------------------------------------------------
# Chamada unitária à LLM
# ---------------------------------------------------------------------------

def _call_single(
    text: str,
    template: str,
    metadados: dict,
    exemplo: dict,
    doc_type: str,
    section_hint: str = "",
) -> dict:
    hint_block = (
        f"[SEÇÕES NESTE TRECHO: {section_hint}]\n\n" if section_hint else ""
    )
    prompt = template.format(
        documento=hint_block + text,
        template=json.dumps(metadados, ensure_ascii=False),
        exemplo=json.dumps(exemplo, ensure_ascii=False),
    )
    try:
        raw    = _call_llm(prompt)
        result = _parse_llm_response(raw)
        return result
    except json.JSONDecodeError as e:
        raise RuntimeError(f"JSON inválido na extração de '{doc_type}': {e}") from e
    except Exception as e:
        raise RuntimeError(f"Extração falhou para '{doc_type}': {e}") from e


# ---------------------------------------------------------------------------
# Ponto de entrada público
# ---------------------------------------------------------------------------

def extract_data_smart(
    doc_type: str,
    doc_text: str,
    flow: str = "recebimento",
) -> dict | None:
    """
    Extrai dados estruturados de um MD de qualquer tamanho.

    Parâmetros
    ----------
    doc_type : nome do arquivo de schema sem extensão (ex: "SCHEMA_rateio_v1")
    doc_text : conteúdo do .md gerado pelo sheet_preprocessor
    flow     : subpasta dentro de schemas/ (padrão: "recebimento")
    """
    if doc_type == "outro_documento":
        logger.info("Tipo 'outro_documento' ignorado na extração.")
        return None

    schema = _load_schema(doc_type, flow)
    if schema is None:
        return None

    metadados = schema.get("metadados", {})
    exemplo   = schema.get("exemplo", {})
    template  = _load_prompt_template()
    sanitized = sanitize_text(doc_text)

    # --- Caminho rápido ---
    if len(sanitized) <= MAX_EXTRACT_CHARS:
        logger.info(f"MD pequeno ({len(sanitized):,} chars) — extração direta.")
        return _call_single(sanitized, template, metadados, exemplo, doc_type)

    # --- Caminho section-aware ---
    logger.info(f"MD grande ({len(sanitized):,} chars) — chunking por seções.")

    all_sections = _parse_sections(sanitized)
    logger.info(f"Seções: {[s['name'] for s in all_sections]}")

    context_sections = [s for s in all_sections if _is_context_section(s["name"])]
    data_sections    = [
        s for s in all_sections
        if not _is_context_section(s["name"])
        and s["name"] not in ("__prologo__", "Observações")
    ]

    # Monta bloco de contexto fixo
    context_text = "\n\n".join(s["content"] for s in context_sections)
    if len(context_text) > CONTEXT_BUDGET:
        context_text = context_text[:CONTEXT_BUDGET] + "\n[... contexto truncado ...]"
        logger.warning(
            f"Contexto fixo truncado: {CONTEXT_BUDGET:,} chars usados de "
            f"{sum(len(s['content']) for s in context_sections):,} disponíveis."
        )

    context_header = (
        "[CONTEXTO FIXO — presente em todos os trechos]\n"
        f"{context_text}\n"
        "[FIM DO CONTEXTO FIXO]\n\n"
    ) if context_text else ""

    # Budget de dados = limite total menos overhead do contexto
    data_budget = max(MAX_EXTRACT_CHARS - len(context_header), 2_000)
    chunks = _group_into_chunks(data_sections, max_chars=data_budget)

    logger.info(f"Chunks gerados: {len(chunks)} | budget dados/chunk: {data_budget:,} chars")
    for i, c in enumerate(chunks, 1):
        names = [s["name"] for s in c["sections"]]
        total = len(c["content"]) + len(context_header)
        logger.info(f"  Chunk {i:>2}: {total:>7,} chars enviados | seções: {names}")

    # Chamadas LLM
    partial_results = []
    for i, chunk in enumerate(chunks, start=1):
        section_names = [s["name"] for s in chunk["sections"]]
        section_hint  = ", ".join(section_names)
        full_text     = context_header + chunk["content"]

        logger.info(f"Chunk {i}/{len(chunks)} — {len(full_text):,} chars | {section_hint}")

        try:
            result = _call_single(
                full_text, template, metadados, exemplo,
                doc_type, section_hint=section_hint,
            )
            if result:
                partial_results.append(result)
                logger.info(f"Chunk {i}: OK — {len(result)} campos.")
        except Exception as e:
            logger.warning(f"Chunk {i} falhou: {e} — continuando.")

    if not partial_results:
        logger.error("Nenhum chunk retornou resultado válido.")
        return None

    # Merge
    merge_strategy = _infer_merge_strategy(metadados)
    merged = _merge_results(partial_results, merge_strategy)

    logger.info(f"Merge: {len(partial_results)} chunks → {len(merged)} campos de topo.")
    return merged


# ---------------------------------------------------------------------------
# Diagnóstico (sem chamar a LLM) — use no notebook antes de rodar
# ---------------------------------------------------------------------------

def diagnose_md(doc_text: str) -> None:
    """
    Imprime o plano de chunking sem chamar a LLM.

    Uso:
        from pipeline.extractor_smart import diagnose_md
        diagnose_md(markdown_text)
    """
    sanitized = sanitize_text(doc_text)
    print(f"Total chars : {len(sanitized):,}")

    if len(sanitized) <= MAX_EXTRACT_CHARS:
        print("→ MD pequeno: 1 chamada direta, sem chunking.")
        return

    all_sections     = _parse_sections(sanitized)
    context_sections = [s for s in all_sections if _is_context_section(s["name"])]
    data_sections    = [
        s for s in all_sections
        if not _is_context_section(s["name"])
        and s["name"] not in ("__prologo__", "Observações")
    ]

    raw_ctx_len  = sum(len(s["content"]) for s in context_sections)
    ctx_injected = min(raw_ctx_len, CONTEXT_BUDGET)
    data_budget  = max(MAX_EXTRACT_CHARS - ctx_injected - 80, 2_000)

    print(f"\nSeções totais    : {len(all_sections)}")
    print(f"Seções contexto  : {[s['name'] for s in context_sections]}")
    print(f"Contexto total   : {raw_ctx_len:,} chars")
    print(f"Contexto injetado: {ctx_injected:,} chars / chunk  "
          + ("(truncado ⚠)" if raw_ctx_len > CONTEXT_BUDGET else "(completo ✓)"))
    print(f"Budget dados     : {data_budget:,} chars / chunk")

    print(f"\nSeções de dados ({len(data_sections)}):")
    for s in data_sections:
        flag = "  ⚠ será subdividida" if len(s["content"]) > data_budget else ""
        print(f"  {s['name']:<30} {len(s['content']):>8,} chars{flag}")

    chunks = _group_into_chunks(data_sections, max_chars=data_budget)
    print(f"\nChunks planejados: {len(chunks)} chamadas LLM")
    for i, c in enumerate(chunks, 1):
        names = [s["name"] for s in c["sections"]]
        total = len(c["content"]) + ctx_injected
        print(f"  Chunk {i:>2}: {total:>7,} chars enviados | {names}")