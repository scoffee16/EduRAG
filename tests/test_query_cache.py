from __future__ import annotations

from typing import Any
from uuid import uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from edurage.db.models import Base, CoursePack
from edurage.db.query_cache import SqlAlchemyQueryCacheRepository
from edurage.db.repository import create_pending_document, delete_document, set_document_status
from edurage.rag.service import answer_question, stream_answer_question


def _sqlite_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


class CountingRetriever:
    def __init__(self, hits: list[dict[str, Any]], *, rerank_degraded: bool = False) -> None:
        self.hits = hits
        self.rerank_degraded = rerank_degraded
        self.calls: list[str] = []

    def retrieve(
        self,
        question: str,
        *,
        course_code: str | None = None,
        top_k: int | None = None,
        timings: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        self.calls.append(question)
        if timings is not None:
            timings["rerank_degraded"] = self.rerank_degraded
        return list(self.hits)


class CountingLLM:
    settings = type("Settings", (), {"llm_model": "deepseek-chat", "context_max_chars": 4000})()

    def __init__(self, reply: str = "缓存的课程答案") -> None:
        self.reply = reply
        self.calls = 0

    def answer(self, question: str, hits: list[dict[str, Any]]) -> str:
        self.calls += 1
        return self.reply

    def stream_answer(self, question: str, hits: list[dict[str, Any]]):
        self.calls += 1
        yield self.reply

    def answer_from_general(self, question: str) -> str:
        self.calls += 1
        return "通用回答"


def _seed_course(factory, code: str = "CS-DEMO", visibility: str = "public") -> None:
    with factory.begin() as session:
        session.add(CoursePack(code=code, name="示例课程", config={}))


def _hits() -> list[dict[str, Any]]:
    return [
        {
            "score": 0.9,
            "payload": {
                "document_id": "doc-1",
                "filename": "slides.pdf",
                "page": 3,
                "snippet": "微地址序列",
                "modality": "text",
                "file_type": "pdf",
            },
        }
    ]


def test_query_cache_hits_and_invalidates_on_course_version_bump() -> None:
    factory = _sqlite_factory()
    _seed_course(factory, "CS-DEMO")
    cache = SqlAlchemyQueryCacheRepository(factory)
    retriever = CountingRetriever(_hits())
    llm = CountingLLM()

    first = answer_question(
        "ADD  指令是什么？",
        course_code="CS-DEMO",
        top_k=5,
        retriever=retriever,
        llm=llm,
        query_cache=cache,
    )
    assert first["timings"]["cache_hit"] is False
    assert llm.calls == 1
    assert len(retriever.calls) == 1

    # Normalized whitespace hits cache without calling retriever or LLM.
    second = answer_question(
        "add 指令是什么？",
        course_code="CS-DEMO",
        top_k=5,
        retriever=retriever,
        llm=llm,
        query_cache=cache,
    )
    assert second["timings"]["cache_hit"] is True
    assert second["answer"] == "缓存的课程答案"
    assert llm.calls == 1
    assert len(retriever.calls) == 1

    # Indexing a document bumps course_version and invalidates the old cache entry.
    doc_id = uuid4()
    with factory.begin() as session:
        create_pending_document(
            session,
            document_id=doc_id,
            course_code="CS-DEMO",
            filename="new.pdf",
            file_type="pdf",
            storage_path="CS-DEMO/new.pdf",
        )
        set_document_status(session, doc_id, "indexed")

    with factory() as session:
        version_after_index = session.scalar(
            select(CoursePack.course_version).where(CoursePack.code == "CS-DEMO")
        )
    assert version_after_index == 2

    third = answer_question(
        "add 指令是什么？",
        course_code="CS-DEMO",
        top_k=5,
        retriever=retriever,
        llm=llm,
        query_cache=cache,
    )
    assert third["timings"]["cache_hit"] is False
    assert llm.calls == 2

    # Deleting a document bumps course_version again.
    with factory.begin() as session:
        assert delete_document(session, doc_id) is True
    with factory() as session:
        version_after_delete = session.scalar(
            select(CoursePack.course_version).where(CoursePack.code == "CS-DEMO")
        )
    assert version_after_delete == 3


def test_query_cache_skips_degraded_non_course_and_visibility_denied() -> None:
    factory = _sqlite_factory()
    _seed_course(factory, "CS-DEMO")
    cache = SqlAlchemyQueryCacheRepository(factory)

    # 1. Rerank degraded answers must never be cached.
    degraded_retriever = CountingRetriever(_hits(), rerank_degraded=True)
    llm = CountingLLM()
    answer_question(
        "问题1",
        course_code="CS-DEMO",
        retriever=degraded_retriever,
        llm=llm,
        query_cache=cache,
    )
    answer_question(
        "问题1",
        course_code="CS-DEMO",
        retriever=degraded_retriever,
        llm=llm,
        query_cache=cache,
    )
    assert llm.calls == 2

    # 2. General-knowledge fallback answers must never be cached.
    empty_retriever = CountingRetriever([])
    answer_question(
        "问题2",
        course_code="CS-DEMO",
        retriever=empty_retriever,
        llm=llm,
        query_cache=cache,
    )
    assert cache.lookup(course_code="CS-DEMO", query="问题2", top_k=5) is None

    # 3. Visibility hook runs before cache lookup and blocks private courses.
    normal_retriever = CountingRetriever(_hits(), rerank_degraded=False)
    answer_question(
        "可见性问题",
        course_code="CS-DEMO",
        retriever=normal_retriever,
        llm=llm,
        query_cache=cache,
    )
    denied = answer_question(
        "可见性问题",
        course_code="CS-DEMO",
        retriever=normal_retriever,
        llm=llm,
        query_cache=cache,
        cache_visibility_check=lambda ctx: False,
    )
    assert denied["timings"]["cache_hit"] is False


def test_stream_query_uses_cache_and_emits_sse_events() -> None:
    factory = _sqlite_factory()
    _seed_course(factory, "CS-DEMO")
    cache = SqlAlchemyQueryCacheRepository(factory)
    retriever = CountingRetriever(_hits())
    llm = CountingLLM("流式缓存内容")

    first_events = list(
        stream_answer_question(
            "流水线冒险",
            course_code="CS-DEMO",
            retriever=retriever,
            llm=llm,
            query_cache=cache,
            request_id="req-1",
        )
    )
    assert first_events[-1]["data"]["answer"] == "流式缓存内容"
    assert llm.calls == 1

    second_events = list(
        stream_answer_question(
            "流水线冒险",
            course_code="CS-DEMO",
            retriever=retriever,
            llm=llm,
            query_cache=cache,
            request_id="req-2",
        )
    )
    assert [event["event"] for event in second_events] == ["meta", "token", "done"]
    assert second_events[0]["data"]["timings"]["cache_hit"] is True
    assert second_events[-1]["data"]["answer"] == "流式缓存内容"
    assert llm.calls == 1
