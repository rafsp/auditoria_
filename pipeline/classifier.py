# docflow/pipeline/classifier.py
"""
DocFlow - Classificação de documentos via Peers Brain API.
Lê prompts do YAML, sanitiza texto, retry com observação de docs faltantes.
"""
import json
import logging
import time
import uuid
import yaml
import httpx
from pathlib import Path
from config import settings
from pipeline.sanitize import sanitize_text

logger = logging.getLogger(__name__)

PROMPTS_PATH = Path(__file__).parent.parent / "prompts" / "prompts.yaml"

MAX_RETRIES = 3
RETRY_DELAY = 5
LLM_TIMEOUT = 120


def _load_prompts() -> dict:
    """Carrega prompts do YAML."""
    with open(PROMPTS_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _call_llm(prompt: str) -> str:
    """
    Chama Peers Brain API via HTTP direto com retry.
    Payload alinhado com o que funciona no Postman.
    """
    if not settings.llm.token:
        raise RuntimeError("BRAIN_TOKEN não configurado no .env")

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {settings.llm.token}",
    }

    payload = {
        "chat_id": str(uuid.uuid4()),
        "stream": "false",
        "messages": [{"role": "user", "content": prompt}],
    }

    if settings.llm.database_ids:
        payload["database_ids"] = settings.llm.database_ids

    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with httpx.Client(timeout=LLM_TIMEOUT) as client:
                response = client.post(settings.llm.api_url, json=payload, headers=headers)
                response.raise_for_status()

            data = response.json()

            if isinstance(data, dict):
                choices = data.get("choices", [])
                if choices:
                    text = choices[0].get("message", {}).get("content", "")
                    if text:
                        return text
                if "response" in data:
                    return data["response"]
                if "message" in data:
                    msg = data["message"]
                    return msg.get("content", str(msg)) if isinstance(msg, dict) else str(msg)
                if "content" in data:
                    return data["content"]
                logger.warning(f"Formato não reconhecido: {list(data.keys())}")
                return json.dumps(data, ensure_ascii=False)

            if isinstance(data, str):
                return data

            raise ValueError(f"Resposta inesperada: {type(data).__name__}")

        except httpx.HTTPStatusError as e:
            last_error = f"HTTP {e.response.status_code}: {e.response.text[:300]}"
            logger.warning(f"Brain API attempt {attempt}: {last_error}")
        except httpx.TimeoutException:
            last_error = f"Timeout após {LLM_TIMEOUT}s"
            logger.warning(f"Brain API attempt {attempt}: {last_error}")
        except Exception as e:
            last_error = str(e)
            logger.warning(f"Brain API attempt {attempt}: {last_error}")

        if attempt < MAX_RETRIES:
            logger.info(f"Retry em {RETRY_DELAY}s...")
            time.sleep(RETRY_DELAY)

    raise RuntimeError(f"Brain API falhou após {MAX_RETRIES} tentativas. Último erro: {last_error}")


def _parse_llm_json(raw: str) -> list[dict]:
    """Limpa e parseia JSON da resposta da LLM."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1]
    if cleaned.endswith("```"):
        cleaned = cleaned.rsplit("```", 1)[0]
    cleaned = cleaned.strip()

    result = json.loads(cleaned)
    if not isinstance(result, list):
        raise ValueError(f"Esperado lista, recebeu {type(result).__name__}")
    for item in result:
        if "type" not in item or "text" not in item:
            raise ValueError(f"Item sem 'type' ou 'text': {list(item.keys())}")
    return result


MAX_CLASSIFY_CHARS = 8000  # Total de chars para classificação (amostrado)
SAMPLE_SIZE = 2500         # Chars por amostra (início, meio, fim)


def _sample_text_for_classify(text: str, max_chars: int = MAX_CLASSIFY_CHARS) -> str:
    """
    Amostra inteligente do texto para classificação.
    Pega início + meio + fim para capturar títulos de todos os documentos
    num PDF multi-documento (ex: Guia FGTS + Comprovante + Detalhe num único arquivo).
    """
    if len(text) <= max_chars:
        return text

    part_size = max_chars // 3
    start = text[:part_size]
    mid_point = len(text) // 2
    middle = text[mid_point - part_size // 2 : mid_point + part_size // 2]
    end = text[-part_size:]

    sampled = (
        start
        + "\n\n[... seção intermediária do documento ...]\n\n"
        + middle
        + "\n\n[... seção final do documento ...]\n\n"
        + end
    )
    return sampled


def classify_document(ocr_text: str, required_docs: list[str] | None = None) -> list[dict]:
    """
    Classifica documento(s) a partir do texto OCR.
    Usa amostragem inteligente (início+meio+fim) para PDFs multi-documento.
    Se required_docs for passado e houver tipos faltantes, faz 2ª tentativa.
    """
    prompts = _load_prompts()
    sanitized = sanitize_text(ocr_text)

    # Amostragem inteligente para classificação
    text_for_classify = sanitized
    truncated = False
    if len(sanitized) > MAX_CLASSIFY_CHARS:
        text_for_classify = _sample_text_for_classify(sanitized)
        truncated = True
        logger.info(f"Texto amostrado para classificação: {len(sanitized)} → {len(text_for_classify)} chars (início+meio+fim)")

    prompt = prompts["doc_classification"].format(documento=text_for_classify)

    try:
        raw = _call_llm(prompt)
        result = _parse_llm_json(raw)
        logger.info(f"Classificação OK: {len(result)} documento(s).")

        # Re-tentativa inteligente: se faltam docs obrigatórios
        if required_docs:
            found_types = {item["type"] for item in result}
            missing = [d for d in required_docs if d not in found_types]

            if missing:
                logger.info(f"Docs faltantes: {missing}. Tentando 2ª classificação...")
                obs = prompts.get("observacao", "").format(documentos_faltantes=", ".join(missing))
                prompt_retry = prompt + "\n\n" + obs
                try:
                    raw2 = _call_llm(prompt_retry)
                    result2 = _parse_llm_json(raw2)
                    for item in result2:
                        if item["type"] not in found_types:
                            result.append(item)
                            found_types.add(item["type"])
                    logger.info(f"2ª classificação: total {len(result)} documento(s).")
                except Exception as e:
                    logger.warning(f"2ª classificação falhou: {e}")

        # Restaura texto completo nos resultados (extrator usa doc.ocr_text, mas por segurança)
        if truncated and len(result) == 1:
            result[0]["text"] = sanitized

        return result

    except json.JSONDecodeError as e:
        raise RuntimeError(f"JSON inválido na classificação: {e}") from e
    except Exception as e:
        raise RuntimeError(f"Classificação falhou: {e}") from e


def classify_document_outro(doc_text: str, schemas: list[dict]) -> str | None:
    """
    Classifica um documento contra os schemas definidos pelo usuário (fluxo 'outro').

    Em vez do prompt genérico de classificação, constrói um prompt dinâmico que
    lista os schemas disponíveis (nome + campos esperados) e pede ao LLM que
    identifique qual deles melhor descreve o documento.

    Reutiliza os mesmos utilitários de amostragem e chamada LLM do classify_document().

    Args:
        doc_text: Texto OCR do documento.
        schemas:  Lista de schemas: [{"name": str, "schema": {campo: descricao}}, ...]

    Returns:
        O nome exato do schema que melhor corresponde, ou None se o LLM não
        reconhecer nenhum com confiança suficiente.
    """
    if not schemas:
        return None

    sanitized = sanitize_text(doc_text)
    if len(sanitized) > MAX_CLASSIFY_CHARS:
        sanitized = _sample_text_for_classify(sanitized)
        logger.info(
            f"Texto amostrado para classificação 'outro': "
            f"{len(sanitize_text(doc_text))} → {len(sanitized)} chars"
        )

    # Monta descrição legível dos schemas disponíveis
    schema_lines = []
    for s in schemas:
        name   = s.get("name", "")
        fields = list(s.get("schema", {}).keys())
        field_str = ", ".join(fields) if fields else "(sem campos definidos)"
        schema_lines.append(f'- "{name}": campos esperados → {field_str}')

    schemas_block     = "\n".join(schema_lines)
    schema_names_list = ", ".join(f'"{s["name"]}"' for s in schemas)

    prompt = (
        f"Você é um classificador de documentos. Os tipos de documento disponíveis são:\n\n"
        f"{schemas_block}\n\n"
        f"Com base no conteúdo abaixo, identifique qual tipo melhor descreve este documento.\n"
        f"Responda APENAS com o nome exato de um dos tipos listados: {schema_names_list}\n"
        f"Se o documento não corresponder a nenhum tipo com confiança, responda: DESCONHECIDO\n\n"
        f"=== DOCUMENTO ===\n{sanitized}\n=== FIM ===\n\n"
        f"Resposta (apenas o nome do tipo):"
    )

    try:
        raw    = _call_llm(prompt)
        answer = raw.strip().strip('"').strip("'")

        # Validação exata
        known = {s["name"] for s in schemas}
        if answer in known:
            logger.info(f"Classificação 'outro' OK: '{answer}'")
            return answer

        # Fallback case-insensitive
        lower_map = {s["name"].lower(): s["name"] for s in schemas}
        if answer.lower() in lower_map:
            matched = lower_map[answer.lower()]
            logger.info(f"Classificação 'outro' OK (normalizado): '{matched}'")
            return matched

        logger.warning(f"Classificação 'outro': resposta não reconhecida — '{answer}'")
        return None

    except Exception as e:
        raise RuntimeError(f"Classificação 'outro' falhou: {e}") from e