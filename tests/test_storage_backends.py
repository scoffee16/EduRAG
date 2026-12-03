from __future__ import annotations

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from minio.error import S3Error

from edurage.core.config import Settings
from edurage.storage.factory import create_storage_backend
from edurage.storage.local_store import LocalStorageBackend
from edurage.storage.oss_store import OssStorageBackend


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._buf = BytesIO(payload)
        self.closed = False
        self.released = False

    def read(self) -> bytes:
        return self._buf.read()

    def close(self) -> None:
        self.closed = True

    def release_conn(self) -> None:
        self.released = True


class _FakeMinioClient:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.put_calls: list[tuple[str, str, int, str]] = []

    def put_object(self, bucket: str, key: str, data: BytesIO, *, length: int, content_type: str) -> None:
        raw = data.read(length)
        self.objects[(bucket, key)] = raw
        self.put_calls.append((bucket, key, length, content_type))

    def get_object(self, bucket: str, key: str) -> _FakeResponse:
        if (bucket, key) not in self.objects:
            raise S3Error(None, "NoSuchKey", "missing", key, "req", "host")
        return _FakeResponse(self.objects[(bucket, key)])

    def remove_object(self, bucket: str, key: str) -> None:
        if (bucket, key) not in self.objects:
            raise S3Error(None, "NoSuchKey", "missing", key, "req", "host")
        self.objects.pop((bucket, key), None)

    def stat_object(self, bucket: str, key: str) -> object:
        if (bucket, key) not in self.objects:
            raise S3Error(None, "NoSuchKey", "missing", key, "req", "host")
        return SimpleNamespace(size=len(self.objects[(bucket, key)]))


def test_local_storage_put_get_exists_delete_and_path_safety(tmp_path: Path) -> None:
    store = LocalStorageBackend(tmp_path)
    key = "CS101/doc-1/lecture.pdf"
    assert store.exists(key) is False

    store.put(key, b"%PDF-1.7 hello", "application/pdf")
    assert store.exists(key) is True
    assert store.get(key) == b"%PDF-1.7 hello"

    store.delete(key)
    assert store.exists(key) is False
    with pytest.raises(FileNotFoundError):
        store.get(key)

    for unsafe in ("", "../escape.pdf", "CS101/../../secret.txt"):
        with pytest.raises(ValueError):
            store.put(unsafe, b"bad")


def test_oss_storage_virtual_hosted_style_and_crud() -> None:
    store = OssStorageBackend(
        endpoint="https://oss-ap-northeast-1.aliyuncs.com",
        bucket="edurage-prod-jp",
        access_key="ak-test",
        secret_key="sk-test",
        region="oss-ap-northeast-1",
        prefix="raw",
        virtual_host=True,
    )
    assert store.client._base_url._virtual_style_flag is True

    fake_client = _FakeMinioClient()
    wired = OssStorageBackend(
        endpoint="https://oss-ap-northeast-1.aliyuncs.com",
        bucket="edurage-prod-jp",
        access_key="ak-test",
        secret_key="sk-test",
        prefix="raw",
        client=fake_client,
    )
    wired.put("CS101/d1/slides.pdf", b"pdf-bytes", "application/pdf")
    assert fake_client.put_calls == [("edurage-prod-jp", "raw/CS101/d1/slides.pdf", 9, "application/pdf")]
    assert wired.exists("CS101/d1/slides.pdf") is True
    assert wired.get("CS101/d1/slides.pdf") == b"pdf-bytes"

    wired.delete("CS101/d1/slides.pdf")
    assert wired.exists("CS101/d1/slides.pdf") is False
    wired.delete("CS101/d1/slides.pdf")  # idempotent NoSuchKey handling


def test_create_storage_backend_selects_configured_implementation(tmp_path: Path) -> None:
    local_settings = Settings(storage_backend="local", local_storage_dir=str(tmp_path))
    assert isinstance(create_storage_backend(local_settings), LocalStorageBackend)

    oss_settings = Settings(
        storage_backend="oss",
        oss_endpoint="https://oss-ap-northeast-1.aliyuncs.com",
        oss_bucket="edurage-prod-jp",
        oss_access_key_id="ak",
        oss_access_key_secret="sk",
    )
    assert isinstance(create_storage_backend(oss_settings), OssStorageBackend)

    with pytest.raises(ValueError):
        create_storage_backend(Settings(storage_backend="unknown"))
