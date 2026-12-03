from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from edurage.api.deps import get_daily_budget_repository
from edurage.api.v1.endpoints import courses as courses_endpoints
from edurage.db.budget import SqlAlchemyDailyBudgetRepository
from edurage.db.migrations import ensure_schema
from edurage.db.models import Base
from edurage.main import create_app


@pytest.fixture
def client() -> Iterator[TestClient]:
    """Provide a TestClient for a freshly created EduRAG application."""

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    ensure_schema(engine)
    sqlite_sf = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)

    app = create_app()
    app.dependency_overrides[courses_endpoints.get_session_factory] = lambda: sqlite_sf
    app.dependency_overrides[get_daily_budget_repository] = (
        lambda: SqlAlchemyDailyBudgetRepository(sqlite_sf)
    )
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def project_root() -> Path:
    """Return the repository root."""

    return Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def configs_dir(project_root: Path) -> Path:
    """Return the repository's configuration directory."""

    return project_root / "configs"


@pytest.fixture
def tmp_path(project_root: Path) -> Iterator[Path]:
    """Provide a workspace-local temporary directory on restricted hosts."""

    path = project_root / ".tmp" / f"pytest-{uuid4().hex}"
    path.mkdir(parents=True, exist_ok=False)
    try:
        yield path
    finally:
        for child in sorted(path.rglob("*"), reverse=True):
            if child.is_file() or child.is_symlink():
                child.unlink(missing_ok=True)
            elif child.is_dir():
                child.rmdir()
        path.rmdir()


@pytest.fixture
def sample_pdf_path(tmp_path: Path) -> Path:
    """Create and return the deterministic sample PDF path."""

    from tests.fixtures.sample_pdf import make_sample_pdf

    return make_sample_pdf(tmp_path / "sample.pdf")
