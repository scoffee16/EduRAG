"""Cloud reranking (DashScope qwen3-rerank) with vector-order fallback."""

from __future__ import annotations

import atexit
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from edurage.core.logging import get_logger
from edurage.rag.timing import Timings

logger = get_logger(__name__)

_HTTP_LIMITS = httpx.Limits(max_keepalive_connections=10, max_connections=20)
_shared_rerank_clients: dict[float, httpx.Client] = {}
_shared_async_rerank_clients: dict[float, httpx.AsyncClient] = {}


def _get_shared_http_client(timeout_s: float) -> httpx.Client:
    timeout = max(0.5, float(timeout_s))
    client = _shared_rerank_clients.get(timeout)
    if client is None or client.is_closed:
        client = httpx.Client(timeout=timeout, limits=_HTTP_LIMITS)
        _shared_rerank_clients[timeout] = client
    return client


def _get_shared_async_http_client(timeout_s: float) -> httpx.AsyncClient:
    timeout = max(0.5, float(timeout_s))
    client = _shared_async_rerank_clients.get(timeout)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=timeout, limits=_HTTP_LIMITS)
        _shared_async_rerank_clients[timeout] = client
    return client


@atexit.register
def _close_shared_clients() -> None:
    for client in list(_shared_rerank_clients.values()):
        if not client.is_closed:
            client.close()
    _shared_rerank_clients.clear()


async def close_async_rerank_clients() -> None:
    for client in list(_shared_async_rerank_clients.values()):
        if not client.is_closed:
            await client.aclose()
    _shared_async_rerank_clients.clear()


def _is_placeholder_key(api_key: str | None) -> bool:
    cleaned = (api_key or "").strip()
    return not cleaned or cleaned.startswith("replace-with-")


def _number(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _hit_text(hit: Mapping[str, Any]) -> str:
    payload = hit.get("payload", {})
    if not isinstance(payload, Mapping):
        return ""
    return str(
        payload.get("text") or payload.get("snippet") or payload.get("content") or ""
    ).strip()


class VectorFallbackReranker:
    """Sort candidates purely by their vector similarity score."""

    def rerank(
        self,
        question: str,
        hits: list[dict[str, Any]],
        *,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]:
        del question
        ordered = [dict(hit) for hit in hits]
        for hit in ordered:
            vector_score = _number(hit.get("vector_score", hit.get("score")))
            hit["vector_score"] = vector_score
            hit["final_score"] = vector_score
            hit["score"] = vector_score
        ordered.sort(key=lambda item: -_number(item.get("vector_score")))
        if timings is not None:
            timings.setdefault("rerank_degraded", False)
        return ordered

    async def arerank(
        self,
        question: str,
        hits: list[dict[str, Any]],
        *,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]:
        return self.rerank(question, hits, timings=timings)


class DashScopeReranker:
    """Rerank candidates via DashScope's OpenAI-compatible reranks endpoint."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://dashscope.aliyuncs.com/compatible-api/v1/reranks",
        model: str = "qwen3-rerank",
        top_n: int = 10,
        timeout_s: float = 10.0,
        client: httpx.Client | None = None,
        async_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.base_url = base_url.strip()
        self.model = model.strip() or "qwen3-rerank"
        self.top_n = max(1, int(top_n))
        self.timeout_s = max(0.5, float(timeout_s))
        self._client = client
        self._async_client = async_client
        self._fallback = VectorFallbackReranker()
        self.last_degraded = False

    def _http_client(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        return _get_shared_http_client(self.timeout_s)

    def _async_http_client(self) -> httpx.AsyncClient:
        if self._async_client is not None:
            return self._async_client
        return _get_shared_async_http_client(self.timeout_s)

    def _build_request(
        self, question: str, hits: Sequence[Mapping[str, Any]]
    ) -> tuple[dict[str, Any], dict[str, str]] | None:
        documents = [_hit_text(hit) for hit in hits]
        if not any(documents):
            return None
        payload = {
            "model": self.model,
            "query": question,
            "documents": documents,
            "top_n": min(len(hits), self.top_n),
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        return payload, headers

    def rerank(
        self,
        question: str,
        hits: list[dict[str, Any]],
        *,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]:
        self.last_degraded = False
        if not hits:
            if timings is not None:
                timings["rerank_degraded"] = False
            return []
        if _is_placeholder_key(self.api_key) or not self.base_url:
            return self._degrade(question, hits, timings, reason="rerank_api_key_missing")

        request_spec = self._build_request(question, hits)
        if request_spec is None:
            return self._degrade(question, hits, timings, reason="empty_candidate_texts")
        payload, headers = request_spec
        try:
            response = self._http_client().post(self.base_url, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
            results = _extract_rerank_results(data)
            if not results:
                raise ValueError("DashScope rerank returned empty results")
            ranked = _apply_rerank_scores(hits, results)
            if timings is not None:
                timings["rerank_degraded"] = False
            return ranked
        except Exception as exc:  # noqa: BLE001 - rerank failures gracefully degrade
            logger.warning("DashScope rerank failed, degrading to vector order: %s", exc)
            return self._degrade(question, hits, timings, reason=type(exc).__name__)

    async def arerank(
        self,
        question: str,
        hits: list[dict[str, Any]],
        *,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]:
        self.last_degraded = False
        if not hits:
            if timings is not None:
                timings["rerank_degraded"] = False
            return []
        if _is_placeholder_key(self.api_key) or not self.base_url:
            return self._degrade(question, hits, timings, reason="rerank_api_key_missing")

        request_spec = self._build_request(question, hits)
        if request_spec is None:
            return self._degrade(question, hits, timings, reason="empty_candidate_texts")
        payload, headers = request_spec
        try:
            response = await self._async_http_client().post(
                self.base_url, json=payload, headers=headers
            )
            response.raise_for_status()
            data = response.json()
            results = _extract_rerank_results(data)
            if not results:
                raise ValueError("DashScope rerank returned empty results")
            ranked = _apply_rerank_scores(hits, results)
            if timings is not None:
                timings["rerank_degraded"] = False
            return ranked
        except Exception as exc:  # noqa: BLE001 - rerank failures gracefully degrade
            logger.warning("DashScope async rerank failed, degrading to vector order: %s", exc)
            return self._degrade(question, hits, timings, reason=type(exc).__name__)

    def _degrade(
        self,
        question: str,
        hits: list[dict[str, Any]],
        timings: Timings | None,
        *,
        reason: str,
    ) -> list[dict[str, Any]]:
        self.last_degraded = True
        if timings is not None:
            timings["rerank_degraded"] = True
            timings["rerank_fallback_reason"] = reason
        return self._fallback.rerank(question, hits, timings=timings)


def _extract_rerank_results(data: Any) -> list[Mapping[str, Any]]:
    if not isinstance(data, Mapping):
        return []
    raw_results = data.get("results")
    if raw_results is None and isinstance(data.get("output"), Mapping):
        raw_results = data["output"].get("results")
    if not isinstance(raw_results, Sequence) or isinstance(raw_results, (str, bytes)):
        return []
    return [item for item in raw_results if isinstance(item, Mapping)]


def _apply_rerank_scores(
    hits: Sequence[Mapping[str, Any]],
    results: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    ranked: list[dict[str, Any]] = []
    seen_indices: set[int] = set()
    for item in results:
        raw_index = item.get("index")
        if not isinstance(raw_index, int) or raw_index < 0 or raw_index >= len(hits):
            continue
        if raw_index in seen_indices:
            continue
        seen_indices.add(raw_index)
        score = _number(item.get("relevance_score", item.get("score")))
        hit = dict(hits[raw_index])
        hit["rerank_score"] = score
        hit["final_score"] = score
        hit["score"] = score
        ranked.append(hit)
    if not ranked:
        raise ValueError("DashScope rerank produced no valid result indices")
    ranked.sort(key=lambda item: -_number(item.get("rerank_score")))
    return ranked
