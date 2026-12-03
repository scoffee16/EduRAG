"""Aliyun OSS / S3-compatible Virtual-Hosted Style storage backend."""

from __future__ import annotations

from io import BytesIO
from typing import Any

from minio import Minio
from minio.error import S3Error


def _strip_scheme(endpoint: str) -> tuple[str, bool]:
    cleaned = str(endpoint or "").strip().rstrip("/")
    if cleaned.startswith("https://"):
        return cleaned.removeprefix("https://"), True
    if cleaned.startswith("http://"):
        return cleaned.removeprefix("http://"), False
    return cleaned, True


class OssStorageBackend:
    """Lightweight S3-compatible storage backend configured for Aliyun OSS.

    Uses the existing ``minio`` S3v4 client with Virtual-Hosted Style addressing
    enabled (``<bucket>.<endpoint>/<key>``) so Aliyun OSS requests succeed
    without pulling in heavy dependencies such as ``boto3``.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        region: str = "oss-ap-northeast-1",
        prefix: str = "",
        virtual_host: bool = True,
        client: Any | None = None,
    ) -> None:
        host, secure = _strip_scheme(endpoint)
        if not host and client is None:
            raise ValueError("OSS endpoint must not be empty")
        self.bucket = bucket.strip()
        self.prefix = prefix.strip("/")
        if client is not None:
            self.client = client
        else:
            self.client = Minio(
                host,
                access_key=access_key,
                secret_key=secret_key,
                secure=secure,
                region=region or None,
            )
            if virtual_host and hasattr(self.client, "_base_url"):
                self.client._base_url._virtual_style_flag = True

    def _object_key(self, key: str) -> str:
        cleaned = str(key or "").lstrip("/")
        if not cleaned:
            raise ValueError("Storage key must not be empty")
        if self.prefix and not cleaned.startswith(f"{self.prefix}/"):
            return f"{self.prefix}/{cleaned}"
        return cleaned

    def put(
        self, key: str, body: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        object_key = self._object_key(key)
        self.client.put_object(
            self.bucket,
            object_key,
            BytesIO(body),
            length=len(body),
            content_type=content_type,
        )

    def get(self, key: str) -> bytes:
        object_key = self._object_key(key)
        response = self.client.get_object(self.bucket, object_key)
        try:
            return bytes(response.read())
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
            release = getattr(response, "release_conn", None)
            if callable(release):
                release()

    def delete(self, key: str) -> None:
        object_key = self._object_key(key)
        try:
            self.client.remove_object(self.bucket, object_key)
        except S3Error as exc:
            if exc.code not in {"NoSuchKey", "NotFound"}:
                raise

    def delete_object(self, storage_path: str) -> None:
        self.delete(storage_path)

    def exists(self, key: str) -> bool:
        object_key = self._object_key(key)
        try:
            self.client.stat_object(self.bucket, object_key)
            return True
        except S3Error as exc:
            if exc.code in {"NoSuchKey", "NotFound", "404"}:
                return False
            raise
