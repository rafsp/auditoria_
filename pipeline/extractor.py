# docflow/pipeline/extractor.py
"""
DocFlow - Extração estruturada via Peers Brain API.
Lê prompts do YAML, sanitiza texto, usa schemas JSON por tipo de documento.
Suporta extração em chunks para documentos grandes (ex: 55 trabalhadores FGTS).
"""
import json
import logging
import yaml
from pathlib import Path
from pipeline.classifier import _call_llm
from pipeline.sanitize import sanitize_text

logger = logging.getLogger(__name__)

SCHEMAS_DIR = Path(__file__).parent.parent / "schemas"
PROMPTS_PATH = Path(__file__).parent.parent / "prompts" / "prompts.yaml"

MAX_EXTRACT_CHARS = 10000   # Limite por chamada LLM
CHUNK_OVERLAP = 500         # Sobreposição entre chunks pra não cortar registros


def _load_prompt_template() -> str:
    """Carrega template de extração do YAML."""
    with open(PROMPTS_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    return cfg["extraction"]


def _load_schema(doc_type: str, flow: str = "recebimento") -> dict | None:
    """Carrega schema JSON para o tipo de documento. Fallback para recebimento."""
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
    """Limpa e parseia resposta JSON da LLM."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1]
    if cleaned.endswith("```"):
        cleaned = cleaned.rsplit("```", 1)[0]
    cleaned = cleaned.strip().replace("'", '"')
    return json.loads(cleaned)


def _split_text_chunks(text: str, max_chars: int = MAX_EXTRACT_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """
    Divide texto em chunks respeitando quebras de linha.
    Cada chunk tem no máximo max_chars, com overlap entre eles.
    """
    if len(text) <= max_chars:
        return [text]

    chunks = []
    start = 0
    while start < len(text):
        end = start + max_chars

        # Tenta cortar na última quebra de linha antes do limite
        if end < len(text):
            last_newline = text.rfind("\n", start, end)
            if last_newline > start + (max_chars // 2):
                end = last_newline

        chunks.append(text[start:end])

        # Próximo chunk começa com overlap pra não perder registros na fronteira
        start = end - overlap
        if start >= len(text):
            break

    logger.info(f"Texto dividido em {len(chunks)} chunks ({len(text)} chars total)")
    return chunks


def extract_data(doc_type: str, doc_text: str, flow: str = "recebimento") -> dict | None:
    """
    Extrai dados estruturados de um documento classificado.
    Trunca texto se necessário para não estourar limite do Brain API.
    """
    if doc_type == "outro_documento":
        logger.info("Tipo 'outro_documento' ignorado na extração.")
        return None

    schema = _load_schema(doc_type, flow)
    if schema is None:
        return None

    metadados = schema.get("metadados", {})
    exemplo = schema.get("exemplo", {})
    template = _load_prompt_template()
    sanitized = sanitize_text(doc_text)

    # Trunca se necessário (docs simples como guia, comprovante)
    if len(sanitized) > MAX_EXTRACT_CHARS:
        logger.warning(f"Texto truncado para extração de '{doc_type}': {len(sanitized)} → {MAX_EXTRACT_CHARS} chars")
        sanitized = sanitized[:MAX_EXTRACT_CHARS] + "\n\n[... texto truncado ...]"

    prompt = template.format(
        documento=sanitized,
        template=json.dumps(metadados, ensure_ascii=False),
        exemplo=json.dumps(exemplo, ensure_ascii=False),
    )

    try:
        raw = _call_llm(prompt)
        result = _parse_llm_response(raw)
        logger.info(f"Extração OK para '{doc_type}': {len(result)} campos.")
        return result

    except json.JSONDecodeError as e:
        raise RuntimeError(f"JSON inválido na extração de '{doc_type}': {e}") from e
    except Exception as e:
        raise RuntimeError(f"Extração falhou para '{doc_type}': {e}") from e


def extract_data_chunked(doc_type: str, doc_text: str, flow: str = "recebimento") -> dict | None:
    """
    Extração em chunks para documentos grandes com listas (ex: relacao_de_trabalhadores).
    Divide o texto em pedaços, extrai cada um via LLM, e merge os resultados.
    Deduplicação por nome do trabalhador.
    """
    if doc_type == "outro_documento":
        return None

    schema = _load_schema(doc_type, flow)
    if schema is None:
        return None

    metadados = schema.get("metadados", {})
    exemplo = schema.get("exemplo", {})
    template = _load_prompt_template()
    sanitized = sanitize_text(doc_text)

    # Se cabe em uma chamada, faz normal
    if len(sanitized) <= MAX_EXTRACT_CHARS:
        return extract_data(doc_type, doc_text, flow)

    # Divide em chunks
    chunks = _split_text_chunks(sanitized)
    all_workers = []
    seen_names = set()

    for i, chunk in enumerate(chunks):
        logger.info(f"Extração chunk {i+1}/{len(chunks)} ({len(chunk)} chars)...")

        prompt = template.format(
            documento=chunk,
            template=json.dumps(metadados, ensure_ascii=False),
            exemplo=json.dumps(exemplo, ensure_ascii=False),
        )

        try:
            raw = _call_llm(prompt)
            result = _parse_llm_response(raw)

            # Extrai trabalhadores do resultado
            workers = result.get("relacao_de_trabalhadores", [])
            if not isinstance(workers, list):
                workers = []

            for w in workers:
                if not isinstance(w, dict):
                    continue
                nome = w.get("nome_trabalhador", "").strip()
                if nome and nome != "NÃO IDENTIFICADO" and nome not in seen_names:
                    all_workers.append(w)
                    seen_names.add(nome)

            logger.info(f"Chunk {i+1}: {len(workers)} trabalhadores extraídos ({len(seen_names)} únicos total)")

        except Exception as e:
            logger.warning(f"Chunk {i+1} falhou: {e}")
            continue

    if all_workers:
        logger.info(f"Extração chunked concluída: {len(all_workers)} trabalhadores únicos de {len(chunks)} chunks")
        return {"relacao_de_trabalhadores": all_workers}

    logger.warning(f"Extração chunked: nenhum trabalhador encontrado em {len(chunks)} chunks")
    return None


def extract_data_with_schema(doc_text: str, schema: dict) -> dict | None:
    """
    Extrai dados estruturados usando um schema fornecido inline (não do disco).

    Usado pelo fluxo 'outro', onde o usuário fornece schemas customizados.
    Reutiliza todo o plumbing de LLM existente (_call_llm, _parse_llm_response, etc.).

    Args:
        doc_text: Texto OCR do documento.
        schema:   Schema dict com chaves 'metadados' e opcionalmente 'exemplo'.
                  Pode também ser um JSON Schema genérico — nesse caso é usado
                  diretamente como 'metadados'.

    Returns:
        Dict com os dados extraídos, ou None em caso de falha.
    """
    template = _load_prompt_template()
    sanitized = sanitize_text(doc_text)

    if len(sanitized) > MAX_EXTRACT_CHARS:
        logger.warning(
            f"Texto truncado para extração customizada: {len(sanitized)} → {MAX_EXTRACT_CHARS} chars"
        )
        sanitized = sanitized[:MAX_EXTRACT_CHARS] + "\n\n[... texto truncado ...]"

    # Suporta schemas com envelope {metadados, exemplo} OU schemas JSON puros
    metadados = schema.get("metadados", schema)
    exemplo   = schema.get("exemplo", {})

    prompt = template.format(
        documento=sanitized,
        template=json.dumps(metadados, ensure_ascii=False),
        exemplo=json.dumps(exemplo, ensure_ascii=False),
    )

    try:
        raw    = _call_llm(prompt)
        result = _parse_llm_response(raw)
        logger.info(f"Extração customizada OK: {len(result)} campo(s).")
        return result
    except json.JSONDecodeError as e:
        raise RuntimeError(f"JSON inválido na extração customizada: {e}") from e
    except Exception as e:
        raise RuntimeError(f"Extração customizada falhou: {e}") from e
