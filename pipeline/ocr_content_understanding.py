# docflow/pipeline/ocr_content_understanding.py
"""
DocFlow - OCR via Content Understanding (Azure).
Converte PDF/DOCX → Markdown estruturado.
"""
import os
import logging

from azure.ai.contentunderstanding import ContentUnderstandingClient
from azure.ai.contentunderstanding.models import AnalysisInput, AnalysisResult
from azure.core.credentials import AzureKeyCredential
from azure.core.exceptions import AzureError
from azure.identity import DefaultAzureCredential

logger = logging.getLogger(__name__)


def ocr_pdf(pdf_bytes: bytes) -> str:
    # Insert the following configurations.
    # 1) AZURE_CONTENT_UNDERSTANDING_ENDPOINT - the endpoint to your Content Understanding resource.
    endpoint = os.getenv("CONTENT_UNDERSTANDING_ENDPOINT", "")

    # 2) CONTENT_UNDERSTANDING_KEY - your Content Understanding API key (optional if using DefaultAzureCredential).
    key = os.getenv("CONTENT_UNDERSTANDING_KEY", "")

    # ANALYZER_ID - the ID of the analyzer to use.
    analyzer_id = "prebuilt-layout"

    # API_VERSION - the API version to use.
    api_version = "2025-11-01"

    # Set up Content Understanding client.
    credential = AzureKeyCredential(key) if key else DefaultAzureCredential()
    client = ContentUnderstandingClient(endpoint=endpoint, credential=credential, api_version=api_version)

    # [START analyze]
    logger.info(f"Content Understanding: Analyzing with {analyzer_id} analyzer...")

    poller = client.begin_analyze_binary(
        analyzer_id=analyzer_id,
        binary_input=pdf_bytes,
    )
    result: AnalysisResult = poller.result()

    return result.contents[0].markdown
