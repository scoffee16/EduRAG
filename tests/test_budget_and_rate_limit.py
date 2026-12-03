from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from edurage.api.deps import (
    get_app_settings,
    get_daily_budget_repository,
    get_query_history_repository,
    get_rag_service,
)
from edurage.api.middleware import IPRateLimiter, extract_client_ip
from edurage.api.v1.endpoints import courses as courses_ep
from edurage.core.config import Settings
from edurage.db.budget import SqlAlchemyDailyBudgetRepository
from edurage.db.history import SqlAlchemyQueryHistoryRepository
from edurage.db.migrations import ensure_schema
from edurage.db.models import Base, CoursePack
from edurage.db.query_cache import SqlAlchemyQueryCacheRepository
from edurage.main import create_app
from edurage.rag.service import aanswer_question


def _sqlite_session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    ensure_schema(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def test_ip_rate_limiter_lru_eviction_and_expired_cleanup() -> None:
    now = 100.0
    limiter = IPRateLimiter(limit=2, max_ips=3, window_seconds=60.0, clock=lambda: now)

    assert limiter.allow("1.1.1.1") is True
    assert limiter.allow("2.2.2.2") is True
    assert limiter.allow("3.3.3.3") is True
    assert len(limiter) == 3

    # Touch 1.1.1.1 so 2.2.2.2 becomes the least-recently-used bucket
    assert limiter.allow("1.1.1.1") is True
    assert limiter.allow("1.1.1.1") is False  # limit=2 reached

    # Adding a 4th IP must evict the LRU active IP (2.2.2.2), bounding size at max_ips=3
    assert limiter.allow("4.4.4.4") is True
    assert len(limiter) == 3
    assert "2.2.2.2" not in limiter.buckets

    # Advance past window so old buckets expire on cleanup
    now = 200.0
    limiter._ops = 255
    assert limiter.allow("5.5.5.5") is True
    assert list(limiter.buckets.keys()) == ["5.5.5.5"]


def test_extract_client_ip_respects_trust_proxy_headers_flag() -> None:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/query",
        "headers": [(b"x-forwarded-for", b"203.0.113.9, 10.0.0.1")],
        "client": ("127.0.0.1", 12345),
        "app": FastAPI(),
    }
    req = Request(scope)
    assert extract_client_ip(req, trust_proxy_headers=False) == "127.0.0.1"
    assert extract_client_ip(req, trust_proxy_headers=True) == "203.0.113.9"


class _FakeHitRetriever:
    def __init__(self) -> None:
        self.calls = 0

    async def aretrieve(self, question: str, **_kwargs):
        self.calls += 1
        return [
            {
                "document_id": "doc-1",
                "filename": "notes.pdf",
                "page": 1,
                "snippet": f"资料说明：{question}",
                "text": f"资料说明：{question}",
                "score": 0.9,
                "modality": "text",
            }
        ]


class _FakeUsageLLM:
    def __init__(self, tokens: int = 120) -> None:
        self.tokens = tokens
        self.last_usage_tokens: int | None = None
        self.calls = 0

    async def aanswer(self, question: str, evidence):
        del evidence
        self.calls += 1
        self.last_usage_tokens = self.tokens
        return f"来自课程资料的解答：{question}"


class _CacheWiredService:
    def __init__(self, session_factory) -> None:
        self.cache = SqlAlchemyQueryCacheRepository(session_factory)
        self.retriever = _FakeHitRetriever()
        self.llm = _FakeUsageLLM(tokens=150)

    async def aanswer_question(
        self,
        question: str,
        course_code: str | None = None,
        top_k: int | None = None,
        *,
        cache_visibility_check=None,
        on_cache_miss=None,
        **_kwargs,
    ):
        return await aanswer_question(
            question,
            course_code,
            top_k,
            retriever=self.retriever,
            llm=self.llm,
            model="deepseek-chat",
            query_cache=self.cache,
            cache_visibility_check=cache_visibility_check,
            on_cache_miss=on_cache_miss,
        )


def test_budget_circuit_breaker_allows_cache_hits_but_blocks_new_llm_calls() -> None:
    session_factory = _sqlite_session_factory()
    with session_factory.begin() as session:
        session.add(CoursePack(code="CS101", name="计组", visibility="public", config={}))

    settings = Settings(
        postgres_dsn="sqlite://",
        query_cache_enabled=True,
        daily_request_limit=10,
        daily_token_budget=150,
    )
    budget_repo = SqlAlchemyDailyBudgetRepository(session_factory)
    service = _CacheWiredService(session_factory)

    app = create_app(settings)
    app.dependency_overrides[get_app_settings] = lambda: settings
    app.dependency_overrides[courses_ep.get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_daily_budget_repository] = lambda: budget_repo
    app.dependency_overrides[get_query_history_repository] = (
        lambda: SqlAlchemyQueryHistoryRepository(session_factory)
    )
    app.dependency_overrides[get_rag_service] = lambda: service

    with TestClient(app) as client:
        # 1. First uncached question populates cache & consumes 150 tokens (hitting 150 budget)
        r1 = client.post("/api/v1/query", json={"question": "什么是总线", "course_code": "CS101"})
        assert r1.status_code == 200
        assert r1.json()["timings"]["cache_hit"] is False
        assert budget_repo.get_today_usage() == (1, 150)

        # 2. Same question hits query_cache -> succeeds even though token budget is at 150, and adds 0 tokens
        r2 = client.post("/api/v1/query", json={"question": "什么是总线", "course_code": "CS101"})
        assert r2.status_code == 200
        assert r2.json()["timings"]["cache_hit"] is True
        assert service.llm.calls == 1
        assert budget_repo.get_today_usage() == (2, 150)

        # 3. A new uncached question must be blocked by daily_token_budget
        r3 = client.post("/api/v1/query", json={"question": "什么是Cache", "course_code": "CS101"})
        assert r3.status_code == 429
        assert r3.json()["error"]["code"] == "daily_token_budget_exceeded"
        assert service.llm.calls == 1

    # 4. Daily request limit blocks all requests when reached
    tight_settings = Settings(daily_request_limit=2, daily_token_budget=999999)
    app.dependency_overrides[get_app_settings] = lambda: tight_settings
    with TestClient(app) as client:
        r4 = client.post("/api/v1/query", json={"question": "什么是总线", "course_code": "CS101"})
        assert r4.status_code == 429
        assert r4.json()["error"]["code"] == "daily_request_limit_exceeded"
