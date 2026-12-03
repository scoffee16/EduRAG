"""Composable hybrid retrieval, rank fusion, and deterministic reranking."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any, Literal, Protocol

from qdrant_client.http import models as qdrant_models

from edurage.core.config import get_settings
from edurage.rag.bm25_retriever import Bm25KeywordRetriever
from edurage.rag.keyword_retriever import extract_terms, keyword_score, matched_terms
from edurage.rag.reranker import DashScopeReranker, VectorFallbackReranker
from edurage.rag.retriever import normalize_document_ids
from edurage.rag.timing import (
    Timings,
    accepts_keyword_argument,
    record_milliseconds,
)

logger = logging.getLogger(__name__)


class VectorRetriever(Protocol):
    def retrieve(
        self,
        question: str,
        course_code: str | None = None,
        top_k: int | None = None,
        document_id: str | None = None,
        *,
        document_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]: ...


class KeywordRetriever(Protocol):
    def retrieve(
        self,
        question: str,
        *,
        course_code: str | None = None,
        document_id: str | None = None,
        document_ids: Sequence[str] | None = None,
        candidates: Sequence[Mapping[str, Any]] | None = None,
        top_k: int | None = None,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]: ...


class KeywordCandidateSource(Protocol):
    def retrieve(
        self,
        *,
        course_code: str | None = None,
        document_id: str | None = None,
        document_ids: Sequence[str] | None = None,
        limit: int,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]: ...


class QdrantKeywordCandidateSource:
    """Bounded payload-only candidate source for independent keyword recall."""

    def __init__(
        self,
        client: Any,
        collection_name: str,
        scan_limit: int = 2000,
        *,
        async_client: Any | None = None,
    ) -> None:
        self.client = client
        self.async_client = async_client
        self.collection_name = collection_name
        self.scan_limit = scan_limit
        self.truncated = False

    def _build_filter(
        self,
        course_code: str | None,
        scope: Sequence[str],
    ) -> qdrant_models.Filter | None:
        conditions = []
        if course_code is not None:
            conditions.append(
                qdrant_models.FieldCondition(
                    key="course_code",
                    match=qdrant_models.MatchValue(value=course_code),
                )
            )
        if scope:
            conditions.append(
                qdrant_models.FieldCondition(
                    key="document_id",
                    match=qdrant_models.MatchAny(any=list(scope)),
                )
            )
        return qdrant_models.Filter(must=conditions) if conditions else None

    def retrieve(
        self,
        *,
        course_code: str | None = None,
        document_id: str | None = None,
        document_ids: Sequence[str] | None = None,
        limit: int | None = None,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]:
        scope = normalize_document_ids(document_ids, document_id)
        scan_limit = min(self.scan_limit, limit or self.scan_limit)
        self.truncated = False
        query_filter = self._build_filter(course_code, scope)
        points: list[Any] = []
        offset = None
        scan_started = time.perf_counter()
        while len(points) < scan_limit:
            batch_size = min(256, scan_limit - len(points))
            result = self.client.scroll(
                collection_name=self.collection_name,
                scroll_filter=query_filter,
                limit=batch_size,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            if isinstance(result, tuple):
                batch, next_offset = result
            else:
                batch = getattr(result, "points", result)
                next_offset = getattr(result, "next_page_offset", None)
            points.extend(batch or [])
            if not batch or next_offset is None:
                break
            offset = next_offset
        if len(points) >= scan_limit and offset is not None:
            self.truncated = True
            logger.warning(
                "keyword candidate scan truncated at limit=%d collection=%s",
                scan_limit,
                self.collection_name,
            )
        record_milliseconds(timings, "keyword_scan_ms", scan_started)
        if timings is not None:
            timings["keyword_scan_truncated"] = self.truncated
        return [
            {
                "payload": dict(
                    getattr(point, "payload", None)
                    if not isinstance(point, Mapping)
                    else point.get("payload", {})
                    or {}
                ),
                "score": 0.0,
            }
            for point in points[:scan_limit]
        ]

    async def aretrieve(
        self,
        *,
        course_code: str | None = None,
        document_id: str | None = None,
        document_ids: Sequence[str] | None = None,
        limit: int | None = None,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]:
        if self.async_client is None:
            import anyio

            return await anyio.to_thread.run_sync(
                lambda: self.retrieve(
                    course_code=course_code,
                    document_id=document_id,
                    document_ids=document_ids,
                    limit=limit,
                    timings=timings,
                )
            )
        scope = normalize_document_ids(document_ids, document_id)
        scan_limit = min(self.scan_limit, limit or self.scan_limit)
        self.truncated = False
        query_filter = self._build_filter(course_code, scope)
        points: list[Any] = []
        offset = None
        scan_started = time.perf_counter()
        while len(points) < scan_limit:
            batch_size = min(256, scan_limit - len(points))
            result = await self.async_client.scroll(
                collection_name=self.collection_name,
                scroll_filter=query_filter,
                limit=batch_size,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            if isinstance(result, tuple):
                batch, next_offset = result
            else:
                batch = getattr(result, "points", result)
                next_offset = getattr(result, "next_page_offset", None)
            points.extend(batch or [])
            if not batch or next_offset is None:
                break
            offset = next_offset
        if len(points) >= scan_limit and offset is not None:
            self.truncated = True
        record_milliseconds(timings, "keyword_scan_ms", scan_started)
        if timings is not None:
            timings["keyword_scan_truncated"] = self.truncated
        return [
            {
                "payload": dict(
                    getattr(point, "payload", None)
                    if not isinstance(point, Mapping)
                    else point.get("payload", {})
                    or {}
                ),
                "score": 0.0,
            }
            for point in points[:scan_limit]
        ]


class Reranker(Protocol):
    def rerank(
        self, question: str, hits: list[dict[str, Any]]
    ) -> list[dict[str, Any]]: ...


def _payload(hit: Mapping[str, Any]) -> Mapping[str, Any]:
    value = hit.get("payload", {})
    return value if isinstance(value, Mapping) else {}


def _identity(hit: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    payload = _payload(hit)
    return (
        payload.get("document_id"),
        payload.get("page"),
        payload.get("chunk_index"),
    )


def _number(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def fuse_results(
    vector_hits: Sequence[Mapping[str, Any]],
    keyword_hits: Sequence[Mapping[str, Any]],
    *,
    vector_weight: float = 0.6,
    keyword_weight: float = 0.4,
    rrf_k: int = 60,
) -> list[dict[str, Any]]:
    """Fuse ranked lists with weighted reciprocal rank and stable tie order."""
    merged: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
    first_seen = 0
    for source, hits, weight in (
        ("vector", vector_hits, vector_weight),
        ("keyword", keyword_hits, keyword_weight),
    ):
        for rank, original in enumerate(hits, start=1):
            key = _identity(original)
            hit = merged.get(key)
            if hit is None:
                hit = dict(original)
                hit["payload"] = dict(_payload(original))
                hit["vector_score"] = None
                hit["keyword_score"] = None
                hit["_fusion_score"] = 0.0
                hit["_order"] = first_seen
                first_seen += 1
                merged[key] = hit
            else:
                for field, value in _payload(original).items():
                    hit["payload"].setdefault(field, value)
            score_field = f"{source}_score"
            if hit[score_field] is None:
                hit[score_field] = (
                    _number(original.get("score"))
                    if source == "vector"
                    else _number(original.get("keyword_score", original.get("score")))
                )
            hit["_fusion_score"] += weight / (rrf_k + rank)
    results = list(merged.values())
    for hit in results:
        hit["vector_score"] = _number(hit["vector_score"])
        hit["keyword_score"] = _number(hit["keyword_score"])
        hit["final_score"] = hit["_fusion_score"]
        hit["score"] = hit["final_score"]
    results.sort(key=lambda item: (-item["final_score"], item["_order"]))
    for hit in results:
        hit.pop("_fusion_score", None)
        hit.pop("_order", None)
    return results


def merge_candidate_union(
    vector_hits: Sequence[Mapping[str, Any]],
    keyword_hits: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Build a deduplicated union of dense and sparse candidates without truncation."""

    merged: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
    for source, hits in (("vector", vector_hits), ("keyword", keyword_hits)):
        for original in hits:
            key = _identity(original)
            if key == (None, None, None):
                key = ("__anon__", id(original), len(merged))
            hit = merged.get(key)
            if hit is None:
                hit = dict(original)
                hit["payload"] = dict(_payload(original))
                hit["vector_score"] = None
                hit["keyword_score"] = None
                merged[key] = hit
            else:
                for field, value in _payload(original).items():
                    hit["payload"].setdefault(field, value)
            score_field = f"{source}_score"
            if hit[score_field] is None:
                hit[score_field] = (
                    _number(original.get("score"))
                    if source == "vector"
                    else _number(original.get("keyword_score", original.get("score")))
                )
    results = list(merged.values())
    for hit in results:
        hit["vector_score"] = _number(hit["vector_score"])
        hit["keyword_score"] = _number(hit["keyword_score"])
        hit["final_score"] = hit["vector_score"]
        hit["score"] = hit["vector_score"]
    return results


class LocalKeywordRetriever:
    """Score vector candidates and an optional independent payload candidate source."""

    def __init__(
        self,
        candidate_source: KeywordCandidateSource | None = None,
        *,
        scan_limit: int = 2000,
    ) -> None:
        self.candidate_source = candidate_source
        self.scan_limit = scan_limit
        self.last_scan_truncated = False

    def retrieve(
        self,
        question: str,
        *,
        course_code: str | None = None,
        document_id: str | None = None,
        document_ids: Sequence[str] | None = None,
        candidates: Sequence[Mapping[str, Any]] | None = None,
        top_k: int | None = None,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]:
        started = time.perf_counter()
        scope = normalize_document_ids(document_ids, document_id)
        terms = extract_terms(question)
        source_candidates: Sequence[Mapping[str, Any]] = []
        if self.candidate_source is not None:
            source_kwargs: dict[str, Any] = {
                "course_code": course_code,
                "document_ids": list(scope),
                "limit": self.scan_limit,
            }
            if timings is not None and accepts_keyword_argument(
                self.candidate_source.retrieve, "timings"
            ):
                source_kwargs["timings"] = timings
            source_candidates = self.candidate_source.retrieve(**source_kwargs)
            self.last_scan_truncated = bool(
                getattr(self.candidate_source, "truncated", False)
            )
        merged: dict[tuple[Any, Any, Any], tuple[int, Mapping[str, Any]]] = {}
        for index, original in enumerate([*(candidates or []), *source_candidates]):
            key = _identity(original)
            merged.setdefault(key, (index, original))
        scored: list[tuple[int, dict[str, Any]]] = []
        for index, original in merged.values():
            payload = _payload(original)
            if course_code is not None and payload.get("course_code") != course_code:
                continue
            if scope and payload.get("document_id") not in scope:
                continue
            hit = dict(original)
            hit["payload"] = dict(payload)
            hit["keyword_score"] = keyword_score(terms, payload)
            if hit["keyword_score"] > 0:
                scored.append((index, hit))
        scored.sort(key=lambda pair: (-pair[1]["keyword_score"], pair[0]))
        record_milliseconds(timings, "keyword_search_ms", started)
        if timings is not None:
            timings["keyword_hits"] = len(scored)
        return [hit for _, hit in scored[:top_k]]


class DeterministicReranker:
    """Boost exact identifier matches and passages covering multiple query terms."""

    def rerank(self, question: str, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        terms = extract_terms(question)
        for hit in hits:
            payload = _payload(hit)
            matched = matched_terms(terms, payload)
            exact_identifiers = [
                term for term in matched if re.fullmatch(r"[A-Z][A-Z0-9_-]*", term)
            ]
            bonus = 0.025 * len(exact_identifiers)
            if len(matched) > 1:
                bonus += 0.025 * (len(matched) - 1)
            hit["rerank_score"] = bonus
            hit["final_score"] = _number(hit.get("final_score", hit.get("score"))) + bonus
            hit["score"] = hit["final_score"]
        return sorted(hits, key=lambda hit: -_number(hit.get("final_score")))


class HybridRetriever:
    """Compose vector and keyword retrieval without changing either backend API."""

    def __init__(
        self,
        vector_retriever: VectorRetriever,
        keyword_retriever: KeywordRetriever | None = None,
        reranker: Reranker | None = None,
        *,
        vector_weight: float | None = None,
        keyword_weight: float | None = None,
        candidate_k: int | None = None,
        keyword_top_k: int | None = None,
        fusion_mode: Literal["rrf", "union"] = "rrf",
    ) -> None:
        settings = get_settings()
        self.vector_retriever = vector_retriever
        self.keyword_retriever = keyword_retriever or LocalKeywordRetriever()
        self.reranker = reranker or DeterministicReranker()
        self.vector_weight = vector_weight if vector_weight is not None else settings.vector_weight
        self.keyword_weight = (
            keyword_weight if keyword_weight is not None else settings.keyword_weight
        )
        self.candidate_k = candidate_k if candidate_k is not None else settings.candidate_k
        self.keyword_top_k = keyword_top_k
        self.fusion_mode = fusion_mode

    def retrieve(
        self,
        question: str,
        course_code: str | None = None,
        top_k: int | None = None,
        document_id: str | None = None,
        *,
        document_ids: Sequence[str] | None = None,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]:
        scope = normalize_document_ids(document_ids, document_id)
        if scope and course_code is None:
            raise ValueError("course_code is required when document_ids is provided")
        limit = top_k or get_settings().top_k
        candidate_k = max(self.candidate_k, limit)
        keyword_limit = self.keyword_top_k if self.keyword_top_k is not None else candidate_k
        vector_kwargs: dict[str, Any] = {
            "course_code": course_code,
            "top_k": candidate_k,
        }
        if scope:
            vector_kwargs["document_ids"] = list(scope)
        if timings is not None and accepts_keyword_argument(
            self.vector_retriever.retrieve, "timings"
        ):
            vector_kwargs["timings"] = timings
        vector_started = time.perf_counter()
        vector_hits = self.vector_retriever.retrieve(question, **vector_kwargs)
        record_milliseconds(timings, "vector_retrieve_ms", vector_started)
        keyword_kwargs: dict[str, Any] = {
            "course_code": course_code,
            "candidates": vector_hits,
            "top_k": keyword_limit,
        }
        if scope:
            keyword_kwargs["document_ids"] = list(scope)
        if timings is not None and accepts_keyword_argument(
            self.keyword_retriever.retrieve, "timings"
        ):
            keyword_kwargs["timings"] = timings
        keyword_hits = self.keyword_retriever.retrieve(question, **keyword_kwargs)
        if timings is not None:
            timings["vector_candidates"] = len(vector_hits)
            timings["keyword_candidates"] = len(keyword_hits)
        fusion_started = time.perf_counter()
        if self.fusion_mode == "union":
            hits = merge_candidate_union(vector_hits, keyword_hits)
        else:
            hits = fuse_results(
                vector_hits,
                keyword_hits,
                vector_weight=self.vector_weight,
                keyword_weight=self.keyword_weight,
            )
        record_milliseconds(timings, "fusion_ms", fusion_started)
        rerank_started = time.perf_counter()
        if timings is not None and accepts_keyword_argument(self.reranker.rerank, "timings"):
            ranked = self.reranker.rerank(question, hits, timings=timings)[:limit]
        else:
            ranked = self.reranker.rerank(question, hits)[:limit]
        record_milliseconds(timings, "rerank_ms", rerank_started)
        if timings is not None:
            timings["candidate_k"] = candidate_k
            timings["fused_hits"] = len(hits)
            timings["returned_hits"] = len(ranked)
        return ranked

    __call__ = retrieve

    async def aretrieve(
        self,
        question: str,
        course_code: str | None = None,
        top_k: int | None = None,
        document_id: str | None = None,
        *,
        document_ids: Sequence[str] | None = None,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]:
        """Async hybrid retrieval with parallel dense/BM25 recall and async rerank."""

        import asyncio

        import anyio

        scope = normalize_document_ids(document_ids, document_id)
        if scope and course_code is None:
            raise ValueError("course_code is required when document_ids is provided")
        limit = top_k or get_settings().top_k
        candidate_k = max(self.candidate_k, limit)
        keyword_limit = self.keyword_top_k if self.keyword_top_k is not None else candidate_k

        async def _run_vector() -> list[dict[str, Any]]:
            vector_kwargs: dict[str, Any] = {"course_code": course_code, "top_k": candidate_k}
            if scope:
                vector_kwargs["document_ids"] = list(scope)
            started = time.perf_counter()
            aret = getattr(self.vector_retriever, "aretrieve", None)
            if callable(aret):
                if timings is not None and accepts_keyword_argument(aret, "timings"):
                    vector_kwargs["timings"] = timings
                hits = await aret(question, **vector_kwargs)
            else:
                if timings is not None and accepts_keyword_argument(
                    self.vector_retriever.retrieve, "timings"
                ):
                    vector_kwargs["timings"] = timings
                hits = await anyio.to_thread.run_sync(
                    lambda: self.vector_retriever.retrieve(question, **vector_kwargs)
                )
            record_milliseconds(timings, "vector_retrieve_ms", started)
            return list(hits)

        async def _run_keyword(candidates: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
            keyword_kwargs: dict[str, Any] = {
                "course_code": course_code,
                "candidates": candidates,
                "top_k": keyword_limit,
            }
            if scope:
                keyword_kwargs["document_ids"] = list(scope)
            aret = getattr(self.keyword_retriever, "aretrieve", None)
            if callable(aret):
                if timings is not None and accepts_keyword_argument(aret, "timings"):
                    keyword_kwargs["timings"] = timings
                return list(await aret(question, **keyword_kwargs))
            if timings is not None and accepts_keyword_argument(
                self.keyword_retriever.retrieve, "timings"
            ):
                keyword_kwargs["timings"] = timings
            return list(
                await anyio.to_thread.run_sync(
                    lambda: self.keyword_retriever.retrieve(question, **keyword_kwargs)
                )
            )

        if self.fusion_mode == "union" and getattr(
            self.keyword_retriever, "candidate_source", None
        ) is not None:
            vector_hits, keyword_hits = await asyncio.gather(
                _run_vector(),
                _run_keyword(None),
            )
        else:
            vector_hits = await _run_vector()
            keyword_hits = await _run_keyword(vector_hits)

        if timings is not None:
            timings["vector_candidates"] = len(vector_hits)
            timings["keyword_candidates"] = len(keyword_hits)

        fusion_started = time.perf_counter()
        if self.fusion_mode == "union":
            hits = merge_candidate_union(vector_hits, keyword_hits)
        else:
            hits = fuse_results(
                vector_hits,
                keyword_hits,
                vector_weight=self.vector_weight,
                keyword_weight=self.keyword_weight,
            )
        record_milliseconds(timings, "fusion_ms", fusion_started)

        rerank_started = time.perf_counter()
        arerank = getattr(self.reranker, "arerank", None)
        if callable(arerank):
            if timings is not None and accepts_keyword_argument(arerank, "timings"):
                ranked = (await arerank(question, hits, timings=timings))[:limit]
            else:
                ranked = (await arerank(question, hits))[:limit]
        elif timings is not None and accepts_keyword_argument(self.reranker.rerank, "timings"):
            ranked = (
                await anyio.to_thread.run_sync(
                    lambda: self.reranker.rerank(question, hits, timings=timings)
                )
            )[:limit]
        else:
            ranked = (
                await anyio.to_thread.run_sync(lambda: self.reranker.rerank(question, hits))
            )[:limit]
        record_milliseconds(timings, "rerank_ms", rerank_started)
        if timings is not None:
            timings["candidate_k"] = candidate_k
            timings["fused_hits"] = len(hits)
            timings["returned_hits"] = len(ranked)
        return ranked


def _resolve_rerank_api_key(settings: Any) -> str:
    key = str(getattr(settings, "rerank_api_key", "") or "").strip()
    if key and not key.startswith("replace-with-"):
        return key
    fallback = str(getattr(settings, "embedding_api_key", "") or "").strip()
    return fallback if fallback and not fallback.startswith("replace-with-") else key


def build_hybrid_retriever(
    vector_retriever: VectorRetriever,
    settings: Any,
    *,
    version_provider: Any | None = None,
    use_reranker: bool | None = None,
) -> HybridRetriever:
    """Assemble production hybrid retrieval (Dense Top K + BM25 Top K -> Rerank)."""
    scan_limit = int(getattr(settings, "keyword_scan_limit", 2000))
    client = getattr(vector_retriever, "client", None)
    async_client = getattr(vector_retriever, "async_client", None)
    collection_name = getattr(settings, "qdrant_collection", "edurage_chunks")
    source = (
        QdrantKeywordCandidateSource(
            client, collection_name, scan_limit, async_client=async_client
        )
        if client is not None and hasattr(client, "scroll")
        else None
    )
    # Minimal mock settings in legacy unit tests omit bm25_enabled / rerank_enabled.
    if not hasattr(settings, "bm25_enabled") and not hasattr(settings, "rerank_enabled"):
        keyword = LocalKeywordRetriever(source, scan_limit=scan_limit)
        return HybridRetriever(
            vector_retriever,
            keyword,
            vector_weight=getattr(settings, "vector_weight", None),
            keyword_weight=getattr(settings, "keyword_weight", None),
            candidate_k=getattr(settings, "candidate_k", None),
        )

    bm25_enabled = bool(getattr(settings, "bm25_enabled", True))
    bm25_top_k = int(getattr(settings, "bm25_top_k", 10))
    max_cached = int(getattr(settings, "bm25_max_cached_courses", 16))
    keyword: KeywordRetriever = (
        Bm25KeywordRetriever(
            source,
            scan_limit=scan_limit,
            default_top_k=bm25_top_k,
            max_cached_courses=max_cached,
            version_provider=version_provider,
        )
        if bm25_enabled
        else LocalKeywordRetriever(source, scan_limit=scan_limit)
    )

    rerank_flag = (
        bool(use_reranker)
        if use_reranker is not None
        else bool(getattr(settings, "rerank_enabled", False))
    )
    reranker: Reranker = (
        DashScopeReranker(
            api_key=_resolve_rerank_api_key(settings),
            base_url=str(
                getattr(
                    settings,
                    "rerank_base_url",
                    "https://dashscope.aliyuncs.com/compatible-api/v1/reranks",
                )
            ),
            model=str(getattr(settings, "rerank_model", "qwen3-rerank")),
            top_n=int(getattr(settings, "rerank_top_n", 10)),
            timeout_s=float(getattr(settings, "rerank_timeout_s", 10.0)),
        )
        if rerank_flag
        else VectorFallbackReranker()
    )

    return HybridRetriever(
        vector_retriever,
        keyword,
        reranker=reranker,
        vector_weight=getattr(settings, "vector_weight", None),
        keyword_weight=getattr(settings, "keyword_weight", None),
        candidate_k=getattr(settings, "candidate_k", None),
        keyword_top_k=bm25_top_k if bm25_enabled else None,
        fusion_mode="union",
    )
