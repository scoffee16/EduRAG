from __future__ import annotations

import json
from typing import Any

import httpx

from edurage.core.config import Settings
from edurage.rag.hybrid_retriever import HybridRetriever, merge_candidate_union
from edurage.rag.reranker import DashScopeReranker, VectorFallbackReranker
from edurage.vector.qdrant_client import ensure_collection, get_qdrant_client


def _hit(doc_id: str, page: int, chunk_idx: int, score: float, text: str) -> dict[str, Any]:
    return {
        "score": score,
        "payload": {
            "document_id": doc_id,
            "course_code": "CS-DEMO",
            "page": page,
            "chunk_index": chunk_idx,
            "text": text,
        },
    }


def test_merge_candidate_union_keeps_all_unique_dense_and_bm25_hits() -> None:
    dense = [_hit("doc-1", 1, 0, 0.9, "dense 1"), _hit("doc-2", 2, 0, 0.8, "shared")]
    sparse = [
        {**_hit("doc-2", 2, 0, 0.0, "shared"), "keyword_score": 3.2},
        {**_hit("doc-3", 5, 0, 0.0, "bm25 only"), "keyword_score": 4.1},
    ]

    union = merge_candidate_union(dense, sparse)

    assert len(union) == 3
    assert [hit["payload"]["document_id"] for hit in union] == ["doc-1", "doc-2", "doc-3"]
    assert union[1]["vector_score"] == 0.8
    assert union[1]["keyword_score"] == 3.2
    assert union[2]["vector_score"] == 0.0
    assert union[2]["keyword_score"] == 4.1


def test_dashscope_reranker_reorders_union_and_tracks_scores() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"url": str(request.url), "headers": dict(request.headers), "body": body})
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 2, "relevance_score": 0.96},
                    {"index": 0, "relevance_score": 0.72},
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    reranker = DashScopeReranker(
        api_key="test-dashscope-key",
        model="qwen3-rerank",
        top_n=2,
        client=client,
    )
    hits = [
        _hit("doc-1", 1, 0, 0.91, "第一段"),
        _hit("doc-2", 2, 0, 0.85, "第二段"),
        {**_hit("doc-3", 5, 0, 0.0, "精准命中的 BM25 片段"), "keyword_score": 5.2},
    ]
    timings: dict[str, Any] = {}

    ranked = reranker.rerank("精准问题", hits, timings=timings)

    assert captured[0]["url"] == "https://dashscope.aliyuncs.com/compatible-api/v1/reranks"
    assert captured[0]["body"]["model"] == "qwen3-rerank"
    assert captured[0]["body"]["top_n"] == 2
    assert [hit["payload"]["document_id"] for hit in ranked] == ["doc-3", "doc-1"]
    assert ranked[0]["rerank_score"] == 0.96
    assert ranked[0]["score"] == 0.96
    assert timings["rerank_degraded"] is False


def test_dashscope_reranker_degrades_to_pure_vector_order_on_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    reranker = DashScopeReranker(
        api_key="test-dashscope-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    class FakeVector:
        def retrieve(self, question: str, **kwargs: Any) -> list[dict[str, Any]]:
            return [
                _hit("doc-dense-top", 1, 0, 0.92, "dense top"),
                _hit("doc-dense-second", 2, 0, 0.75, "dense second"),
            ]

    class FakeSparse:
        def retrieve(self, question: str, **kwargs: Any) -> list[dict[str, Any]]:
            return [{**_hit("doc-bm25-only", 9, 0, 9.9, "bm25 high"), "keyword_score": 9.9}]

    hybrid = HybridRetriever(
        FakeVector(),
        FakeSparse(),
        reranker=reranker,
        candidate_k=20,
        keyword_top_k=10,
        fusion_mode="union",
    )
    timings: dict[str, Any] = {}

    hits = hybrid.retrieve("问题", course_code="CS-DEMO", top_k=3, timings=timings)

    assert timings["rerank_degraded"] is True
    assert [hit["payload"]["document_id"] for hit in hits] == [
        "doc-dense-top",
        "doc-dense-second",
        "doc-bm25-only",
    ]


def test_vector_fallback_reranker_orders_by_vector_score() -> None:
    hits = [
        _hit("bm25-only", 3, 0, 0.0, "bm25"),
        _hit("vec-high", 1, 0, 0.95, "high"),
        _hit("vec-low", 2, 0, 0.60, "low"),
    ]
    ranked = VectorFallbackReranker().rerank("q", hits)
    assert [hit["payload"]["document_id"] for hit in ranked] == [
        "vec-high",
        "vec-low",
        "bm25-only",
    ]


def test_qdrant_client_and_payload_indexes_support_qdrant_cloud() -> None:
    settings = Settings(
        _env_file=None,
        qdrant_url="https://example.cloud.qdrant.io:6333",
        qdrant_api_key="cloud-secret-key",
    )
    client = get_qdrant_client(settings)
    assert client._client._api_key == "cloud-secret-key"

    class FakeQdrant:
        def __init__(self) -> None:
            self.created: list[str] = []
            self.indexes: list[tuple[str, str]] = []

        def collection_exists(self, name: str) -> bool:
            return False

        def create_collection(self, **kwargs: Any) -> None:
            self.created.append(kwargs["collection_name"])

        def create_payload_index(self, **kwargs: Any) -> None:
            self.indexes.append((kwargs["collection_name"], kwargs["field_name"]))

    fake = FakeQdrant()
    ensure_collection("edurage_chunks", dim=1024, client=fake)  # type: ignore[arg-type]
    assert fake.created == ["edurage_chunks"]
    assert fake.indexes == [
        ("edurage_chunks", "course_code"),
        ("edurage_chunks", "document_id"),
    ]
