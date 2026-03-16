# docflow/pipeline/extractor.py
"""
DocFlow - Extração estruturada via Peers Brain API.
Lê prompts do YAML, sanitiza texto, usa schemas JSON por tipo de documento.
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


def _load_prompt_template() -> str:
    """Carrega template de extração do YAML."""
    with open(PROMPTS_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    return cfg["extraction"]


def _load_schema(doc_type: str, flow: str = "recebimento") -> dict | None:
    """Carrega schema JSON para o tipo de documento. Fallback para recebimento."""
    schema_path = SCHEMAS_DIR / flow / f"{doc_type}.json"
    if not schema_path.exists():
        # Fallback: tenta schema de recebimento (comprovante é igual em todos os fluxos)
        fallback = SCHEMAS_DIR / "recebimento" / f"{doc_type}.json"
        if fallback.exists():
            logger.info(f"Schema fallback recebimento para '{doc_type}' no fluxo '{flow}'")
            schema_path = fallback
        else:
            logger.warning(f"Schema não encontrado: {schema_path} (nem fallback)")
            return None
    with open(schema_path, "r", encoding="utf-8") as f:
        return json.load(f)


MAX_EXTRACT_CHARS = 12000  # Limite para extração — maior que classificação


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

    # Trunca se necessário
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

        # Limpa wrappers
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[-1]
        if cleaned.endswith("```"):
            cleaned = cleaned.rsplit("```", 1)[0]
        cleaned = cleaned.strip().replace("'", '"')

        result = json.loads(cleaned)
        logger.info(f"Extração OK para '{doc_type}': {len(result)} campos.")
        return result

    except json.JSONDecodeError as e:
        raise RuntimeError(f"JSON inválido na extração de '{doc_type}': {e}") from e
    except Exception as e:
        raise RuntimeError(f"Extração falhou para '{doc_type}': {e}") from e