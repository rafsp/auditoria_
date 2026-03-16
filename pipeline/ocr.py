# docflow/pipeline/ocr.py
"""
DocFlow - OCR via Mistral Document AI (Azure).
Converte PDF → Markdown estruturado.
Inclui retry com backoff exponencial.
"""
import base64
import logging
import time
import httpx
from config import settings

logger = logging.getLogger(__name__)

TIMEOUT = 120
MAX_RETRIES = 3
RETRY_DELAY = 5


def ocr_pdf(pdf_bytes: bytes) -> str:
    """
    Envia PDF para Mistral Document AI e retorna Markdown.
    Retry com backoff: 5s, 10s, 20s.
    """
    if not settings.ocr.api_key:
        raise RuntimeError("AZURE_API_KEY não configurada para OCR.")

    b64_content = base64.b64encode(pdf_bytes).decode("utf-8")

    payload = {
        "model": settings.ocr.model,
        "document": {
            "type": "document_url",
            "document_url": f"data:application/pdf;base64,{b64_content}"
        },
        "include_image_base64": False
    }

    headers = {
        "Content-Type": "application/json",
        "api-key": settings.ocr.api_key,
        "Authorization": f"Bearer {settings.ocr.api_key}",
    }

    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with httpx.Client(timeout=TIMEOUT) as client:
                response = client.post(
                    settings.ocr.endpoint,
                    json=payload,
                    headers=headers,
                )
                response.raise_for_status()

            data = response.json()

            # Mistral Document AI retorna em data.pages[].markdown
            pages = data.get("pages", [])
            if pages:
                text = "\n\n".join(p.get("markdown", "") for p in pages)
            else:
                # Fallback: formato chat-completion
                text = data.get("choices", [{}])[0].get("message", {}).get("content", "")

            if not text.strip():
                raise RuntimeError("OCR retornou texto vazio.")

            logger.info(f"OCR OK: {len(text)} caracteres extraídos.")
            return text

        except httpx.HTTPStatusError as e:
            last_error = f"HTTP {e.response.status_code}: {e.response.text[:300]}"
            # Não faz retry em 401/403 (auth) ou 422 (payload errado)
            if e.response.status_code in (401, 403, 422):
                raise RuntimeError(f"OCR erro permanente: {last_error}") from e
            logger.warning(f"OCR attempt {attempt}: {last_error}")
        except httpx.TimeoutException:
            last_error = f"Timeout após {TIMEOUT}s"
            logger.warning(f"OCR attempt {attempt}: {last_error}")
        except RuntimeError:
            raise
        except Exception as e:
            last_error = str(e)
            logger.warning(f"OCR attempt {attempt}: {last_error}")

        if attempt < MAX_RETRIES:
            delay = RETRY_DELAY * (2 ** (attempt - 1))  # 5s, 10s, 20s
            logger.info(f"OCR retry em {delay}s...")
            time.sleep(delay)

    raise RuntimeError(f"OCR falhou após {MAX_RETRIES} tentativas. Último erro: {last_error}")
