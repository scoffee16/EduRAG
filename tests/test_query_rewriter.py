from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from edurage.api.deps import get_query_history_repository, get_rag_service
from edurage.core.config import Settings
from edurage.db.models import Base, CoursePack
from edurage.db.query_cache import SqlAlchemyQueryCacheRepository
from edurage.rag.query_rewriter import QueryRewriter, normalize_recent_turns
from edurage.rag.service import answer_question
from tests.test_query_api import FakeQueryHistoryRepository


class _FakeLLMClient:
    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []
        self.chat = self
        self.completions = self

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if isinstance(self.reply, Exception):
            raise self.reply
        return {"choices": [{"message": {"content": self.reply}}]}


def test_normalize_recent_turns_supports_both_shapes_and_caps_two_turns() -> None:
    turns = normalize_recent_turns(
        [
            {"question": "第一问", "answer": "第一答"},
            {"question": "第二问", "answer": "第二答"},
            {"question": "第三问", "answer": "第三答"},
        ],
        max_turns=2,
    )
    assert turns == [
        {"role": "user", "content": "第二问"},
        {"role": "assistant", "content": "第二答"},
        {"role": "user", "content": "第三问"},
        {"role": "assistant", "content": "第三答"},
    ]


def test_query_rewriter_rewrites_followup_and_caches_only_standalone_query() -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        session.add(CoursePack(code="CS-DEMO", name="示例课程", config={}))
    cache = SqlAlchemyQueryCacheRepository(factory)

    rewriter = QueryRewriter(
        client=_FakeLLMClient("ADD 指令的微地址序列是什么？"),
        settings=Settings(_env_file=None, query_rewrite_enabled=True),
    )

    class RecordingRetriever:
        def __init__(self) -> None:
            self.questions: list[str] = []

        def retrieve(self, question: str, **kwargs: Any) -> list[dict[str, Any]]:
            self.questions.append(question)
            return [
                {
                    "score": 0.9,
                    "payload": {
                        "document_id": "doc-1",
                        "filename": "cpu.pdf",
                        "page": 2,
                        "snippet": "微地址序列",
                    },
                }
            ]

    class StubLLM:
        settings = type("Settings", (), {"llm_model": "deepseek-chat", "context_max_chars": 4000})()

        def __init__(self) -> None:
            self.questions: list[str] = []

        def answer(self, question: str, hits: list[dict[str, Any]]) -> str:
            self.questions.append(question)
            return "取指、译码、执行。"

    retriever = RecordingRetriever()
    llm = StubLLM()
    turns = [{"role": "user", "content": "什么是 ADD 指令？"}, {"role": "assistant", "content": "加法指令。"}]

    answer_question(
        "它的微地址序列是什么？",
        course_code="CS-DEMO",
        recent_turns=turns,
        retriever=retriever,
        llm=llm,
        query_rewriter=rewriter,
        query_cache=cache,
    )

    assert retriever.questions == ["ADD 指令的微地址序列是什么？"]
    # Raw follow-up text must NOT be cached.
    assert cache.lookup(course_code="CS-DEMO", query="它的微地址序列是什么？", top_k=5) is None
    # Standalone rewritten query IS cached.
    assert cache.lookup(course_code="CS-DEMO", query="ADD 指令的微地址序列是什么？", top_k=5) is not None


def test_failed_rewrite_skips_cache_when_recent_turns_present() -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        session.add(CoursePack(code="CS-DEMO", name="示例课程", config={}))
    cache = SqlAlchemyQueryCacheRepository(factory)

    failing_rewriter = QueryRewriter(
        client=_FakeLLMClient(RuntimeError("llm down")),
        settings=Settings(_env_file=None, query_rewrite_enabled=True),
    )

    class StubRetriever:
        def retrieve(self, question: str, **kwargs: Any) -> list[dict[str, Any]]:
            return [{"score": 0.9, "payload": {"document_id": "d1", "page": 1, "snippet": "s"}}]

    class StubLLM:
        settings = type("Settings", (), {"llm_model": "deepseek-chat", "context_max_chars": 4000})()

        def answer(self, question: str, hits: list[dict[str, Any]]) -> str:
            return "回答。"

    answer_question(
        "它怎么工作？",
        course_code="CS-DEMO",
        recent_turns=[{"role": "user", "content": "讲下 ADD"}],
        retriever=StubRetriever(),
        llm=StubLLM(),
        query_rewriter=failing_rewriter,
        query_cache=cache,
    )
    assert cache.lookup(course_code="CS-DEMO", query="它怎么工作？", top_k=5) is None


def test_query_endpoint_forwards_recent_turns(client: TestClient) -> None:
    calls: list[dict[str, Any]] = []

    class RecordingService:
        def answer_question(self, question: str, **kwargs: Any) -> dict[str, Any]:
            calls.append({"question": question, **kwargs})
            return {
                "answer": "ok",
                "citations": [],
                "knowledge_sources": ["course_materials"],
                "web_results": [],
                "model": "deepseek-chat",
                "latency_ms": 1.0,
            }

    client.app.dependency_overrides[get_rag_service] = lambda: RecordingService()
    client.app.dependency_overrides[get_query_history_repository] = (
        lambda: FakeQueryHistoryRepository()
    )

    response = client.post(
        "/api/v1/query",
        json={
            "question": "它的时间复杂度是多少？",
            "course_code": "CS-DEMO",
            "recent_turns": [
                {"role": "user", "content": "讲一下矩阵连乘动态规划"},
                {"role": "assistant", "content": "通过填表求解最优划分。"},
            ],
        },
    )

    assert response.status_code == 200
    assert len(calls) == 1
    assert len(calls[0]["recent_turns"]) == 2
