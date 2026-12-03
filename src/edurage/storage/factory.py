"""Storage backend factory selecting ``local``, ``oss``/``s3``, or ``minio``."""

from __future__ import annotations

from edurage.core.config import Settings, get_settings
from edurage.storage.base import StorageBackend
from edurage.storage.local_store import LocalStorageBackend
from edurage.storage.minio_client import MinioObjectStore, get_minio_client
from edurage.storage.oss_store import OssStorageBackend


def create_storage_backend(settings: Settings | None = None) -> StorageBackend:
    """Instantiate the configured storage backend."""

    settings = settings or get_settings()
    backend = (settings.storage_backend or "minio").strip().lower()
    if backend == "local":
        return LocalStorageBackend(settings.local_storage_dir)
    if backend in {"oss", "s3"}:
        return OssStorageBackend(
            endpoint=settings.oss_endpoint,
            bucket=settings.oss_bucket,
            access_key=settings.oss_access_key_id,
            secret_key=settings.oss_access_key_secret,
            region=settings.oss_region,
            prefix=settings.oss_prefix,
            virtual_host=settings.oss_virtual_host,
        )
    if backend == "minio":
        return MinioObjectStore(get_minio_client(settings), settings)
    raise ValueError(f"Unsupported storage backend: {settings.storage_backend!r}")
