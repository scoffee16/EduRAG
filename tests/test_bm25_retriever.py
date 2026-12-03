from __future__ import annotations

from typing import Any

from edurage.core.config import Settings
from edurage.rag.bm25_retriever import Bm25KeywordRetriever, CourseBm25Cache, tokenize_for_bm25
from edurage.rag.hybrid_retriever import build_hybrid_retriever
from edurage.rag.reranker import DashScopeReranker, VectorFallbackReranker


class FakeChunkSource:
    def __init__(self, records_by_course: dict[str, list[dict[str, Any]]]) -> None:
        self.records_by_course = records_by_course
        self.calls: list[dict[str, Any]] = []
        self.truncated = False

    def retrieve(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(kwargs)
        course_code = kwargs.get("course_code")
        return list(self.records_by_course.get(str(course_code), []))


def _record(course: str, doc_id: str, page: int, chunk_idx: int, text: str) -> dict[str, Any]:
    return {
        "score": 0.0,
        "payload": {
            "course_code": course,
            "document_id": doc_id,
            "page": page,
            "chunk_index": chunk_idx,
            "text": text,
        },
    }


def test_tokenize_for_bm25_keeps_identifiers_and_chinese_terms() -> None:
    tokens = tokenize_for_bm25("ADD 指令的微地址序列和 qwen3-rerank 如何工作？")

    assert "add" in tokens
    assert "qwen3-rerank" in tokens
    assert "qwen3" in tokens
    assert "rerank" in tokens
    assert "指令" in tokens
    assert "地址" in tokens
    assert "什么" not in tokens


def test_bm25_retriever_caches_per_course_and_evicts_lru() -> None:
    source = FakeChunkSource(
        {
            "CS-A": [_record("CS-A", "doc-1", 1, 0, "ADD 指令的微地址序列")],
            "CS-B": [_record("CS-B", "doc-2", 1, 0, "动态规划 最优子结构")],
            "CS-C": [_record("CS-C", "doc-3", 1, 0, "循环神经网络 反向传播")],
        }
    )
    cache = CourseBm25Cache(max_courses=2)
    retriever = Bm25KeywordRetriever(source, cache=cache, default_top_k=10)

    hits_a = retriever.retrieve("ADD 微地址", course_code="CS-A")
    assert len(hits_a) == 1
    assert hits_a[0]["payload"]["document_id"] == "doc-1"
    assert len(source.calls) == 1

    # Second hit on CS-A uses LRU cache without re-scrolling source.
    retriever.retrieve("ADD 微地址", course_code="CS-A")
    assert len(source.calls) == 1

    retriever.retrieve("动态规划", course_code="CS-B")
    retriever.retrieve("反向传播", course_code="CS-C")
    assert len(cache) == 2
    assert cache.get("CS-A", course_version=None) is None


def test_bm25_retriever_rebuilds_when_course_version_changes() -> None:
    version = [1]
    source = FakeChunkSource(
        {"CS-A": [_record("CS-A", "doc-1", 1, 0, "旧版本微地址内容")]}
    )
    retriever = Bm25KeywordRetriever(
        source,
        version_provider=lambda code: version[0],
        max_cached_courses=4,
    )

    assert len(retriever.retrieve("旧版本", course_code="CS-A")) == 1
    assert len(source.calls) == 1

    version[0] = 2
    source.records_by_course["CS-A"].append(
        _record("CS-A", "doc-2", 2, 0, "新增指令流水线冲突")
    )
    hits = retriever.retrieve("流水线冲突", course_code="CS-A")
    assert len(source.calls) == 2
    assert [hit["payload"]["document_id"] for hit in hits] == ["doc-2"]


def test_bm25_retriever_filters_document_scope_on_cached_course_index() -> None:
    source = FakeChunkSource(
        {
            "CS-A": [
                _record("CS-A", "doc-1", 1, 0, "ADD 指令微地址序列"),
                _record("CS-A", "doc-2", 2, 0, "ADD 指令控制信号"),
            ]
        }
    )
    retriever = Bm25KeywordRetriever(source, max_cached_courses=4)

    hits = retriever.retrieve("ADD 指令", course_code="CS-A", document_ids=["doc-2"])

    assert [hit["payload"]["document_id"] for hit in hits] == ["doc-2"]
    assert len(source.calls) == 1


def test_build_hybrid_retriever_uses_bm25_union_and_configured_reranker() -> None:
    class FakeVector:
        client = FakeChunkSource({})

        def retrieve(self, question: str, **kwargs: Any) -> list[dict[str, Any]]:
            return []

    settings_off = Settings(_env_file=None, rerank_enabled=False, bm25_enabled=True)
    hybrid_off = build_hybrid_retriever(FakeVector(), settings_off)
    assert isinstance(hybrid_off.keyword_retriever, Bm25KeywordRetriever)
    assert isinstance(hybrid_off.reranker, VectorFallbackReranker)
    assert hybrid_off.fusion_mode == "union"
    assert hybrid_off.keyword_top_k == 10

    settings_on = Settings(_env_file=None, rerank_enabled=True, bm25_enabled=True)
    hybrid_on = build_hybrid_retriever(FakeVector(), settings_on)
    assert isinstance(hybrid_on.reranker, DashScopeReranker)
