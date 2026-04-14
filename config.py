# docflow/config.py
"""
DocFlow - Configuração centralizada.
Todas as settings vêm de variáveis de ambiente.
"""
import os
from dataclasses import dataclass, field
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class DatabaseConfig:
    url: str = field(default_factory=lambda: os.getenv(
        "DATABASE_URL", "sqlite:///docflow.db"
    ))


@dataclass(frozen=True)
class StorageConfig:
    connection_string: str = field(default_factory=lambda: os.getenv(
        "AZURE_STORAGE_CONNECTION_STRING", ""
    ))
    container_name: str = field(default_factory=lambda: os.getenv(
        "AZURE_STORAGE_CONTAINER", "docflow-documents"
    ))

    @property
    def is_azure(self) -> bool:
        return bool(self.connection_string)


@dataclass(frozen=True)
class OCRConfig:
    provider: str = field(default_factory=lambda: os.getenv(
        "OCR_PROVIDER", "mistral_azure"
    ))
    endpoint: str = field(default_factory=lambda: os.getenv(
        "MISTRAL_OCR_ENDPOINT", ""
    ))
    api_key: str = field(default_factory=lambda: os.getenv(
        "AZURE_API_KEY", ""
    ))
    model: str = field(default_factory=lambda: os.getenv(
        "MISTRAL_OCR_MODEL", "mistral-document-ai-2505"
    ))


@dataclass(frozen=True)
class LLMConfig:
    token: str = field(default_factory=lambda: os.getenv("BRAIN_TOKEN", ""))
    base_url: str = field(default_factory=lambda: os.getenv(
        "BRAIN_BASE_URL",
        "https://backend-cgdvfuabhqdkakd0.z03.azurefd.net/"
    ))
    api_url: str = field(default_factory=lambda: os.getenv(
        "BRAIN_API_URL",
        "https://backend-cgdvfuabhqdkakd0.z03.azurefd.net/api/chat"
    ))
    project_id: str = field(default_factory=lambda: os.getenv(
        "BRAIN_PROJECT_ID", "pocvtal"
    ))
    database_ids: list = field(default_factory=lambda: [
        x.strip() for x in os.getenv(
            "BRAIN_DATABASE_IDS", ""
        ).split(",") if x.strip()
    ])
    api_url: str = field(default_factory=lambda: os.getenv(
        "BRAIN_API_URL",
        "https://backend-cgdvfuabhqdkakd0.z03.azurefd.net/api/chat"
    ))
    project_id: str = field(default_factory=lambda: os.getenv(
        "BRAIN_PROJECT_ID", "pocvtal"
    ))
    database_ids: list = field(default_factory=lambda: [
        x.strip() for x in os.getenv(
            "BRAIN_DATABASE_IDS", ""
        ).split(",") if x.strip()
    ])

@dataclass(frozen=True)
class SSOConfig:
    client_id: str = field(default_factory=lambda: os.getenv(
        "AZURE_SSO_CLIENT_ID", ""
    ))
    tenant_id: str = field(default_factory=lambda: os.getenv(
        "AZURE_SSO_TENANT_ID", ""
    ))
    client_secret: str = field(default_factory=lambda: os.getenv(
        "AZURE_SSO_CLIENT_SECRET", ""
    ))
    redirect_uri: str = field(default_factory=lambda: os.getenv(
        "AZURE_SSO_REDIRECT_URI", "http://localhost:8501/"
    ))


@dataclass(frozen=True)
class AppConfig:
    db: DatabaseConfig = field(default_factory=DatabaseConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    ocr: OCRConfig = field(default_factory=OCRConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    app_name: str = "DocFlow"
    app_version: str = "0.1.0"
    sso_config: SSOConfig = field(default_factory=SSOConfig)


# Singleton
settings = AppConfig()
