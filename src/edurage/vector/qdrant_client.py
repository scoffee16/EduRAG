"""Qdrant client factory and collection initialization."""

from __future__ import annotations

import logging

from qdrant_client import AsyncQdrantClient, QdrantClient
from qdrant_client.http import models

from edurage.core.config import Settings, get_settings

logger = logging.getLogger(__name__)
_PAYLOAD_INDEX_FIELDS = ("course_code", "document_id")
_sync_qdrant_clients: dict[tuple[str, str | None], QdrantClient] = {}
_async_qdrant_clients: dict[tuple[str, str | None], AsyncQdrantClient] = {}


def get_qdrant_client(settings: Settings | None = None) -> QdrantClient:
    """Return a pooled Qdrant client configured for local or Qdrant Cloud endpoints."""

    settings = settings or get_settings()
    api_key = (settings.qdrant_api_key or "").strip() or None
    cache_key = (settings.qdrant_url, api_key)
    client = _sync_qdrant_clients.get(cache_key)
    if client is None:
        client = QdrantClient(
            url=settings.qdrant_url,
            api_key=api_key,
            timeout=30,
            check_compatibility=False,
        )
        _sync_qdrant_clients[cache_key] = client
    return client


def get_async_qdrant_client(settings: Settings | None = None) -> AsyncQdrantClient:
    """Return a pooled AsyncQdrantClient configured for local or Qdrant Cloud."""

    settings = settings or get_settings()
    api_key = (settings.qdrant_api_key or "").strip() or None
    cache_key = (settings.qdrant_url, api_key)
    client = _async_qdrant_clients.get(cache_key)
    if client is None:
        client = AsyncQdrantClient(
            url=settings.qdrant_url,
            api_key=api_key,
            timeout=30,
            check_compatibility=False,
        )
        _async_qdrant_clients[cache_key] = client
    return client


async def close_async_qdrant_clients() -> None:
    for client in list(_async_qdrant_clients.values()):
        await client.close()
    _async_qdrant_clients.clear()


def ensure_payload_indexes(client: QdrantClient, collection_name: str) -> None:
    """Ensure keyword payload indexes exist for filtered fields (required by Qdrant Cloud)."""

    create_index = getattr(client, "create_payload_index", None)
    if not callable(create_index):
        return
    for field_name in _PAYLOAD_INDEX_FIELDS:
        try:
            create_index(
                collection_name=collection_name,
                field_name=field_name,
                field_schema=models.PayloadSchemaType.KEYWORD,
            )
        except Exception as exc:  # noqa: BLE001 - idempotent across existing/fake clients
            logger.debug("payload index creation skipped for %s.%s: %s", collection_name, field_name, exc)


def ensure_collection(
    name: str,
    dim: int = 1024,
    distance: models.Distance = models.Distance.COSINE,
    client: QdrantClient | None = None,
) -> None:
    """Create a collection if it does not exist and ensure payload indexes."""

    client = client or get_qdrant_client()
    if not client.collection_exists(name):
        client.create_collection(
            collection_name=name,
            vectors_config=models.VectorParams(size=dim, distance=distance),
        )
    ensure_payload_indexes(client, name)


def delete_by_document_id(
    client: QdrantClient,
    collection_name: str,
    document_id: str,
) -> None:
    """Delete only points whose payload has the requested document ID."""

    client.delete(
        collection_name=collection_name,
        points_selector=models.FilterSelector(
            filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="document_id",
                        match=models.MatchValue(value=document_id),
                    )
                ]
            )
        ),
    )


def count_by_document_id(
    client: QdrantClient,
    collection_name: str,
    document_id: str,
) -> int:
    """Count points for one document using the same payload filter."""

    result = client.count(
        collection_name=collection_name,
        count_filter=models.Filter(
            must=[
                models.FieldCondition(
                    key="document_id",
                    match=models.MatchValue(value=document_id),
                )
            ]
        ),
        exact=True,
    )
    return int(result.count)


class QdrantDocumentStore:
    """Document-scoped deletion adapter over the real Qdrant client."""

    def __init__(self, client: QdrantClient) -> None:
        self.client = client

    def delete_by_document_id(self, collection_name: str, document_id: str) -> None:
        delete_by_document_id(self.client, collection_name, document_id)

    def count_by_document_id(self, collection_name: str, document_id: str) -> int:
        return count_by_document_id(self.client, collection_name, document_id)
