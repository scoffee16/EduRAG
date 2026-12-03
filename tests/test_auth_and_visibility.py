from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from edurage.api.auth import (
    create_access_token,
    get_auth_session_factory,
    get_auth_settings,
    validate_auth_settings,
)
from edurage.api.deps import (
    get_app_settings,
    get_daily_budget_repository,
    get_document_lifecycle_service,
    get_query_history_repository,
    get_rag_service,
)
from edurage.api.v1.endpoints import courses as courses_ep
from edurage.api.v1.endpoints import documents as documents_ep
from edurage.core.config import Settings
from edurage.db.budget import SqlAlchemyDailyBudgetRepository
from edurage.db.history import SqlAlchemyQueryHistoryRepository
from edurage.db.migrations import ensure_schema
from edurage.db.models import Base, CoursePack, Document
from edurage.db.repository import SqlAlchemyDocumentRepository
from edurage.main import create_app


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


def test_validate_auth_settings_fails_closed_when_secret_is_weak_or_placeholder() -> None:
    validate_auth_settings(Settings(auth_required=False, jwt_secret="replace-with-anything"))

    for bad_secret in ("", "replace-with-random-jwt-secret", "short-secret"):
        with pytest.raises(RuntimeError):
            validate_auth_settings(Settings(auth_required=True, jwt_secret=bad_secret))

    validate_auth_settings(
        Settings(auth_required=True, jwt_secret="a-strong-production-secret-32chars!")
    )

    with pytest.raises(RuntimeError):
        create_app(Settings(auth_required=True, jwt_secret="replace-with-random-jwt-secret"))


class _StubRAGService:
    def __init__(self) -> None:
        self.questions: list[str] = []

    def answer_question(self, question: str, **_kwargs):
        self.questions.append(question)
        return {
            "answer": f"回答：{question}",
            "citations": [],
            "knowledge_sources": ["course_materials"],
            "web_results": [],
            "model": "deepseek-chat",
            "latency_ms": 1.0,
            "timings": {"cache_hit": False},
        }


def test_admin_jwt_gating_visibility_and_session_isolated_history() -> None:
    session_factory = _sqlite_session_factory()
    with session_factory.begin() as session:
        pub = CoursePack(
            code="CS-PUB",
            name="公开课程",
            origin="config",
            visibility="public",
            config={},
        )
        priv = CoursePack(
            code="CS-PRIV",
            name="私有课程",
            origin="manual",
            visibility="private",
            config={},
        )
        session.add_all([pub, priv])
        session.flush()
        session.add_all(
            [
                Document(
                    id=uuid.uuid4(),
                    course_id=pub.id,
                    filename="public.pdf",
                    file_type="pdf",
                    storage_path="CS-PUB/public.pdf",
                    visibility="public",
                    document_metadata={"status": "indexed"},
                    status="indexed",
                ),
                Document(
                    id=uuid.uuid4(),
                    course_id=priv.id,
                    filename="secret.pdf",
                    file_type="pdf",
                    storage_path="CS-PRIV/secret.pdf",
                    visibility="private",
                    document_metadata={"status": "indexed"},
                    status="indexed",
                ),
            ]
        )

    settings = Settings(
        postgres_dsn="sqlite://",
        auth_required=True,
        jwt_secret="super-secret-jwt-key-for-tests-1234",
        admin_username="admin",
        admin_password="strong-admin-password",
    )
    history_repo = SqlAlchemyQueryHistoryRepository(session_factory)
    doc_repo = SqlAlchemyDocumentRepository(session_factory)
    lifecycle = type(
        "StubLifecycle",
        (),
        {
            "list_documents": lambda _self, course_code=None, *, public_only=False: doc_repo.list_documents(
                course_code=course_code, public_only=public_only
            )
        },
    )()

    app = create_app(settings)
    app.dependency_overrides[get_app_settings] = lambda: settings
    app.dependency_overrides[get_auth_settings] = lambda: settings
    app.dependency_overrides[get_auth_session_factory] = lambda: session_factory
    app.dependency_overrides[courses_ep.get_session_factory] = lambda: session_factory
    app.dependency_overrides[documents_ep.get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_document_lifecycle_service] = lambda: lifecycle
    app.dependency_overrides[get_query_history_repository] = lambda: history_repo
    app.dependency_overrides[get_daily_budget_repository] = (
        lambda: SqlAlchemyDailyBudgetRepository(session_factory)
    )
    app.dependency_overrides[get_rag_service] = lambda: _StubRAGService()

    with TestClient(app) as client:
        # Anonymous visitor sees only public course and public document
        assert client.get("/api/v1/auth/me").json() == {
            "authenticated": False,
            "auth_required": True,
            "user": None,
        }
        courses = client.get("/api/v1/courses").json()
        assert [c["code"] for c in courses] == ["CS-PUB"]

        docs = client.get("/api/v1/documents").json()
        assert [d["filename"] for d in docs] == ["public.pdf"]

        # Private course query is rejected with 403 for anonymous visitor
        forbidden = client.post(
            "/api/v1/query",
            json={"question": "秘密内容是什么", "course_code": "CS-PRIV"},
        )
        assert forbidden.status_code == 403

        # Write endpoints require admin JWT
        unauth_create = client.post(
            "/api/v1/courses",
            json={"code": "CS-NEW", "name": "New"},
        )
        assert unauth_create.status_code == 401

        # Non-admin JWT gets 403 on write endpoints
        member_token = create_access_token(
            user_id="00000000-0000-0000-0000-000000000099",
            username="student1",
            role="member",
            settings=settings,
        )
        member_create = client.post(
            "/api/v1/courses",
            json={"code": "CS-NEW", "name": "New"},
            headers={"Authorization": f"Bearer {member_token}"},
        )
        assert member_create.status_code == 403

        # Admin login succeeds and unlocks write endpoints + private courses
        login_res = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "strong-admin-password"},
        )
        assert login_res.status_code == 200
        admin_token = login_res.json()["access_token"]
        admin_headers = {"Authorization": f"Bearer {admin_token}"}

        assert client.get("/api/v1/auth/me", headers=admin_headers).json()["authenticated"] is True
        admin_courses = client.get("/api/v1/courses", headers=admin_headers).json()
        assert {c["code"] for c in admin_courses} == {"CS-PUB", "CS-PRIV"}

        created = client.post(
            "/api/v1/courses",
            json={"code": "CS-NEW", "name": "新课程"},
            headers=admin_headers,
        )
        assert created.status_code == 201

        # Visitor session isolation for /query and /history
        r_a = client.post(
            "/api/v1/query",
            json={"question": "会话A的问题", "course_code": "CS-PUB"},
            headers={"X-Session-ID": "session_alpha_001"},
        )
        r_b = client.post(
            "/api/v1/query",
            json={"question": "会话B的问题", "course_code": "CS-PUB"},
            headers={"X-Session-ID": "session_bravo_002"},
        )
        assert r_a.status_code == 200
        assert r_b.status_code == 200

        hist_a = client.get("/api/v1/history", headers={"X-Session-ID": "session_alpha_001"}).json()
        hist_b = client.get("/api/v1/history", headers={"X-Session-ID": "session_bravo_002"}).json()
        hist_anon = client.get("/api/v1/history").json()
        assert [item["question"] for item in hist_a] == ["会话A的问题"]
        assert [item["question"] for item in hist_b] == ["会话B的问题"]
        assert hist_anon == []


def test_login_brute_force_rate_limit_and_cors_allowlist() -> None:
    session_factory = _sqlite_session_factory()
    settings = Settings(
        postgres_dsn="sqlite://",
        auth_required=True,
        jwt_secret="super-secret-jwt-key-for-tests-1234",
        admin_username="admin",
        admin_password="strong-admin-password",
        auth_login_rate_limit_per_minute=2,
        trust_proxy_headers=True,
        cors_origins="https://demo.example.com",
    )
    app = create_app(settings)
    app.dependency_overrides[get_auth_settings] = lambda: settings
    app.dependency_overrides[get_auth_session_factory] = lambda: session_factory

    with TestClient(app) as client:
        headers = {"X-Forwarded-For": "198.51.100.77"}
        for _ in range(2):
            resp = client.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": "wrong-password"},
                headers=headers,
            )
            assert resp.status_code == 401
            assert resp.headers.get("access-control-allow-origin") is None

        blocked = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "strong-admin-password"},
            headers={**headers, "Origin": "https://demo.example.com"},
        )
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == "login_rate_limited"
        assert blocked.headers.get("retry-after") == "60"
        assert blocked.headers.get("access-control-allow-origin") == "https://demo.example.com"

        # Different IP still gets its own clean login budget
        other_ip = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "strong-admin-password"},
            headers={"X-Forwarded-For": "198.51.100.88"},
        )
        assert other_ip.status_code == 200
