# docflow/storage.py
"""
DocFlow - Storage layer.
Azure Blob Storage com fallback para disco local.
"""
import os
import logging
from pathlib import Path
from datetime import datetime, timezone
from config import settings

logger = logging.getLogger(__name__)

LOCAL_STORAGE_DIR = Path("./data/uploads")


class StorageBackend:
    """Interface abstrata para storage."""

    def upload(self, file_bytes: bytes, blob_name: str) -> str:
        raise NotImplementedError

    def download(self, blob_name: str) -> bytes:
        raise NotImplementedError

    def list_blobs(self, prefix: str = "") -> list[str]:
        raise NotImplementedError


class AzureBlobStorage(StorageBackend):
    """Azure Blob Storage client."""

    def __init__(self):
        try:
            from azure.storage.blob import BlobServiceClient
            self.client = BlobServiceClient.from_connection_string(
                settings.storage.connection_string
            )
            self.container = self.client.get_container_client(
                settings.storage.container_name
            )
            # Cria container se não existir
            try:
                self.container.get_container_properties()
            except Exception:
                self.container.create_container()
                logger.info(f"Container '{settings.storage.container_name}' criado.")
        except ImportError:
            raise RuntimeError(
                "azure-storage-blob não instalado. "
                "Execute: pip install azure-storage-blob"
            )

    def upload(self, file_bytes: bytes, blob_name: str) -> str:
        blob_client = self.container.get_blob_client(blob_name)
        blob_client.upload_blob(file_bytes, overwrite=True)
        logger.info(f"Upload: {blob_name} ({len(file_bytes)} bytes)")
        return blob_name

    def download(self, blob_name: str) -> bytes:
        blob_client = self.container.get_blob_client(blob_name)
        return blob_client.download_blob().readall()

    def list_blobs(self, prefix: str = "") -> list[str]:
        return [b.name for b in self.container.list_blobs(name_starts_with=prefix)]


class LocalStorage(StorageBackend):
    """Fallback: salva em disco local."""

    def __init__(self):
        LOCAL_STORAGE_DIR.mkdir(parents=True, exist_ok=True)

    def upload(self, file_bytes: bytes, blob_name: str) -> str:
        path = LOCAL_STORAGE_DIR / blob_name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(file_bytes)
        logger.info(f"Upload local: {path} ({len(file_bytes)} bytes)")
        return blob_name  # retorna só o nome relativo, igual Azure Blob

    def download(self, blob_name: str) -> bytes:
        path = LOCAL_STORAGE_DIR / blob_name
        return path.read_bytes()

    def list_blobs(self, prefix: str = "") -> list[str]:
        return [
            str(p.relative_to(LOCAL_STORAGE_DIR))
            for p in LOCAL_STORAGE_DIR.rglob("*")
            if p.is_file() and str(p.relative_to(LOCAL_STORAGE_DIR)).startswith(prefix)
        ]


def get_storage() -> StorageBackend:
    """Factory: retorna Azure Blob se configurado, senão local."""
    if settings.storage.is_azure:
        try:
            return AzureBlobStorage()
        except Exception as e:
            logger.warning(f"Azure Blob indisponível ({e}), usando storage local.")
            return LocalStorage()
    return LocalStorage()


def generate_blob_name(company_name: str, filename: str) -> str:
    """Gera path único no blob: {empresa}/{timestamp}_{filename}"""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    safe_company = company_name.replace(" ", "_").lower()
    return f"{safe_company}/{ts}_{filename}"
