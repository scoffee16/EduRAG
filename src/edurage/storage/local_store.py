"""Local filesystem storage backend for single-node or shared-volume deployments."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


class LocalStorageBackend:
    """Persist raw uploaded documents in a configured local directory."""

    def __init__(self, root_dir: str | Path) -> None:
        self.root_dir = Path(root_dir).resolve()

    def _resolve_key(self, key: str) -> Path:
        cleaned = str(key or "").replace("\\", "/").lstrip("/")
        if not cleaned:
            raise ValueError("Storage key must not be empty")
        parts = [part for part in cleaned.split("/") if part]
        if any(part in {".", ".."} for part in parts):
            raise ValueError(f"Unsafe storage key: {key!r}")
        target = (self.root_dir / Path(*parts)).resolve()
        if target != self.root_dir and self.root_dir not in target.parents:
            raise ValueError(f"Storage key escapes root directory: {key!r}")
        return target

    def put(
        self, key: str, body: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        del content_type
        target = self._resolve_key(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-", suffix=".upload")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
            os.replace(tmp_path, target)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def get(self, key: str) -> bytes:
        target = self._resolve_key(key)
        if not target.is_file():
            raise FileNotFoundError(f"Stored object not found: {key}")
        return target.read_bytes()

    def delete(self, key: str) -> None:
        target = self._resolve_key(key)
        target.unlink(missing_ok=True)

    def delete_object(self, storage_path: str) -> None:
        self.delete(storage_path)

    def exists(self, key: str) -> bool:
        return self._resolve_key(key).is_file()
