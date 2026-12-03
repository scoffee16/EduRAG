"""Unified object/file storage abstraction for raw course documents."""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class StorageBackend(Protocol):
    """Minimal raw-object persistence boundary shared by API, Worker, and lifecycle."""

    def put(
        self, key: str, body: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        """Persist raw bytes under ``key``."""

    def get(self, key: str) -> bytes:
        """Read raw bytes stored under ``key``."""

    def delete(self, key: str) -> None:
        """Delete ``key`` idempotently (no error if absent)."""

    def exists(self, key: str) -> bool:
        """Return whether ``key`` currently exists in storage."""
