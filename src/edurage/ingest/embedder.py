"""Embedding providers used by the ingestion pipeline."""

from __future__ import annotations

import hashlib
import math
import struct
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from edurage.core.config import Settings, get_settings
from edurage.llm.client import get_async_embedding_client, get_embedding_client

MAX_EMBEDDING_BATCH_SIZE = 10
EMBEDDING_DIMENSIONS = 1024


@runtime_checkable
class Embedder(Protocol):
    """Convert text strings to fixed-width embedding vectors."""

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Return one embedding vector per input string, in input order."""


class EmbeddingClient(Protocol):
    """Subset of the shared OpenAI-compatible LLM client used by embeddings."""

    embeddings: Any


class OpenAIEmbedder:
    """OpenAI-compatible embedder using the project's injected LLM API client."""

    def __init__(
        self,
        client: EmbeddingClient | None = None,
        model: str | None = None,
        *,
        settings: Settings | None = None,
        dimensions: int | None = None,
        batch_size: int | None = None,
        async_client: EmbeddingClient | None = None,
    ) -> None:
        settings = settings or get_settings()
        self._custom_client = client is not None
        self.client = client or get_embedding_client(settings)
        self.async_client = async_client or (
            None if self._custom_client else get_async_embedding_client(settings)
        )
        self.model = model or settings.embedding_model
        self.dimensions = dimensions or settings.embedding_dim
        self.batch_size = min(
            batch_size or settings.embedding_batch_size,
            MAX_EMBEDDING_BATCH_SIZE,
        )
        if self.batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if self.dimensions < 1:
            raise ValueError("dimensions must be at least 1")

    def _parse_batch_response(self, response: Any, batch_len: int) -> list[list[float]]:
        data = list(response.data)
        if len(data) != batch_len:
            raise ValueError("Embedding API returned a different number of vectors than inputs")
        if all(hasattr(item, "index") for item in data):
            data.sort(key=lambda item: item.index)
        vectors: list[list[float]] = []
        for item in data:
            vector = list(item.embedding)
            if len(vector) != self.dimensions:
                raise ValueError(
                    f"Expected {self.dimensions} embedding dimensions, received {len(vector)}"
                )
            vectors.append([float(value) for value in vector])
        return vectors

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed inputs in API calls of at most ten strings."""

        results: list[list[float]] = []
        for offset in range(0, len(texts), self.batch_size):
            batch = list(texts[offset : offset + self.batch_size])
            response = self.client.embeddings.create(
                model=self.model,
                input=batch,
                dimensions=self.dimensions,
            )
            results.extend(self._parse_batch_response(response, len(batch)))
        return results

    def embed_query(self, text: str) -> list[float]:
        """Embed one query string as a single vector."""

        return self.embed([text])[0]

    async def aembed(self, texts: Sequence[str]) -> list[list[float]]:
        """Async version of :meth:`embed` using the pooled AsyncOpenAI client."""

        if self.async_client is None:
            import anyio

            return await anyio.to_thread.run_sync(self.embed, texts)
        results: list[list[float]] = []
        for offset in range(0, len(texts), self.batch_size):
            batch = list(texts[offset : offset + self.batch_size])
            response = await self.async_client.embeddings.create(
                model=self.model,
                input=batch,
                dimensions=self.dimensions,
            )
            results.extend(self._parse_batch_response(response, len(batch)))
        return results

    async def aembed_query(self, text: str) -> list[float]:
        """Async version of :meth:`embed_query`."""

        return (await self.aembed([text]))[0]


class HashingEmbedder:
    """Deterministic, dependency-free embedder for offline development and tests."""

    def __init__(self, dimensions: int = EMBEDDING_DIMENSIONS) -> None:
        if dimensions < 1:
            raise ValueError("dimensions must be at least 1")
        self.dimensions = dimensions

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            raw = hashlib.shake_256(text.encode("utf-8")).digest(
                self.dimensions * struct.calcsize("I")
            )
            integers = struct.unpack(f"<{self.dimensions}I", raw)
            vector = [(value / 0xFFFFFFFF) * 2.0 - 1.0 for value in integers]
            norm = math.sqrt(sum(value * value for value in vector))
            vectors.append([value / norm for value in vector])
        return vectors

    def embed_query(self, text: str) -> list[float]:
        """Embed one query string as a single vector."""

        return self.embed([text])[0]

    async def aembed(self, texts: Sequence[str]) -> list[list[float]]:
        return self.embed(texts)

    async def aembed_query(self, text: str) -> list[float]:
        return self.embed_query(text)
