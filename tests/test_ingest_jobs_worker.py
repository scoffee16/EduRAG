from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from edurage.api.deps import (
    get_app_settings,
    get_indexer,
    get_ingest_job_repository,
    get_storage_backend,
)
from edurage.core.config import Settings
from edurage.db.jobs import DEFAULT_MAX_ATTEMPTS, SqlAlchemyIngestJobRepository
from edurage.db.migrations import ensure_schema
from edurage.db.models import Base, CoursePack, Document, IngestJob
from edurage.ingest.pdf_parser import parse_pdf
from edurage.main import create_app
from edurage.storage.local_store import LocalStorageBackend
from edurage.worker import process_one_job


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


class _RecordingPrepareIndexer:
    def __init__(self) -> None:
        self.prepared: list[tuple[str, str]] = []
        self.ingested: list[dict[str, Any]] = []

    def prepare_document(
        self,
        file_path: Path,
        course_code: str,
        *,
        original_filename: str | None = None,
        file_type: str | None = None,
    ) -> str:
        doc_id = str(uuid.uuid4())
        self.prepared.append((doc_id, original_filename or file_path.name))
        return doc_id

    def ingest_document(
        self,
        file_path: Path,
        course_code: str,
        *,
        original_filename: str | None = None,
        document_id: str | None = None,
        skip_object_put: bool = False,
    ) -> dict[str, Any]:
        payload = file_path.read_bytes()
        self.ingested.append(
            {
                "document_id": document_id,
                "course_code": course_code,
                "original_filename": original_filename,
                "skip_object_put": skip_object_put,
                "size": len(payload),
            }
        )
        return {"pages": 2, "chunks": 4}


def test_upload_enqueues_ingest_job_and_worker_processes_with_skip_object_put(
    tmp_path: Path,
) -> None:
    session_factory = _sqlite_session_factory()
    job_repo = SqlAlchemyIngestJobRepository(session_factory)
    storage = LocalStorageBackend(tmp_path / "storage")
    indexer = _RecordingPrepareIndexer()
    settings = Settings(
        postgres_dsn="sqlite://",
        allow_cloud_upload=True,
        ingest_queue_enabled=True,
        storage_backend="local",
        local_storage_dir=str(tmp_path / "storage"),
        upload_max_mb=50,
    )

    app = create_app(settings)
    app.dependency_overrides[get_app_settings] = lambda: settings
    app.dependency_overrides[get_indexer] = lambda: indexer
    app.dependency_overrides[get_storage_backend] = lambda: storage
    app.dependency_overrides[get_ingest_job_repository] = lambda: job_repo

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/upload",
            data={"course_code": "cs101"},
            files={"file": ("notes.pdf", b"%PDF-1.7 test-body", "application/pdf")},
        )
        assert response.status_code == 202
        accepted = response.json()
        doc_id = accepted["document_id"]

    # API enqueued instead of indexing synchronously in background task.
    assert indexer.ingested == []
    expected_key = f"CS101/{doc_id}/notes.pdf"
    assert storage.get(expected_key) == b"%PDF-1.7 test-body"

    ran = process_one_job(
        job_repo=job_repo,
        storage=storage,
        indexer=indexer,  # type: ignore[arg-type]
        worker_id="worker-1",
    )
    assert ran is True
    assert len(indexer.ingested) == 1
    assert indexer.ingested[0]["document_id"] == doc_id
    assert indexer.ingested[0]["skip_object_put"] is True

    # Empty queue returns False without looping.
    assert (
        process_one_job(
            job_repo=job_repo,
            storage=storage,
            indexer=indexer,  # type: ignore[arg-type]
            worker_id="worker-1",
        )
        is False
    )


def test_upload_enforces_hard_20mb_cap_even_when_setting_is_higher(tmp_path: Path) -> None:
    settings = Settings(
        postgres_dsn="sqlite://",
        allow_cloud_upload=True,
        upload_max_mb=100,
        storage_backend="local",
        local_storage_dir=str(tmp_path),
    )
    app = create_app(settings)
    app.dependency_overrides[get_app_settings] = lambda: settings
    app.dependency_overrides[get_indexer] = lambda: _RecordingPrepareIndexer()

    oversize = b"%PDF-1.7" + b"0" * (20 * 1024 * 1024 + 1)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/upload",
            data={"course_code": "CS101"},
            files={"file": ("huge.pdf", oversize, "application/pdf")},
        )
        assert response.status_code == 413
        assert response.json()["error"]["code"] == "upload_too_large"


def test_ingest_job_recovery_requeues_or_fails_exhausted_jobs() -> None:
    session_factory = _sqlite_session_factory()
    repo = SqlAlchemyIngestJobRepository(session_factory)
    stale_at = datetime.now(UTC) - timedelta(minutes=20)

    with session_factory.begin() as session:
        course = CoursePack(code="CS101", name="CS101", config={})
        session.add(course)
        session.flush()
        doc1 = Document(
            id=uuid.uuid4(),
            course_id=course.id,
            filename="a.pdf",
            file_type="pdf",
            storage_path="CS101/a.pdf",
            document_metadata={},
            status="processing",
        )
        doc2 = Document(
            id=uuid.uuid4(),
            course_id=course.id,
            filename="b.pdf",
            file_type="pdf",
            storage_path="CS101/b.pdf",
            document_metadata={},
            status="processing",
        )
        session.add_all([doc1, doc2])
        session.flush()
        session.add_all(
            [
                IngestJob(
                    document_id=doc1.id,
                    course_code="CS101",
                    filename="a.pdf",
                    file_type="pdf",
                    storage_path="CS101/a.pdf",
                    status="running",
                    attempts=1,
                    locked_at=stale_at,
                    worker_id="dead-worker",
                ),
                IngestJob(
                    document_id=doc2.id,
                    course_code="CS101",
                    filename="b.pdf",
                    file_type="pdf",
                    storage_path="CS101/b.pdf",
                    status="running",
                    attempts=DEFAULT_MAX_ATTEMPTS,
                    locked_at=stale_at,
                    worker_id="dead-worker",
                ),
            ]
        )

    counts = repo.recover_stale_jobs(stale_seconds=600)
    assert counts == {"requeued": 1, "failed": 1}


def test_parse_pdf_caps_ocr_pages_to_ocr_max_pages(tmp_path: Path) -> None:
    pdf_path = tmp_path / "three_pages.pdf"
    doc = pymupdf.open()
    for _ in range(3):
        doc.new_page(width=200, height=200)
    doc.save(pdf_path)
    doc.close()

    ocr_pages: list[int] = []

    class _FakeOCR:
        def recognize(
            self, image_bytes: bytes, *, page: int = 1, language: str = "chi_sim+eng"
        ):
            del image_bytes, page, language
            ocr_pages.append(1)
            return type("OcrRes", (), {"text": "OCR text", "confidence": 0.9, "error": None})()

    monkeypatch_ratio = pytest.MonkeyPatch()
    monkeypatch_ratio.setattr("edurage.ingest.pdf_parser.should_ocr_page", lambda *a, **kw: True)
    try:
        pages = parse_pdf(
            pdf_path,
            ocr_provider=_FakeOCR(),
            ocr_enabled=True,
            ocr_max_pages=2,
        )
    finally:
        monkeypatch_ratio.undo()

    assert len(pages) == 3
    assert len(ocr_pages) == 2


def test_worker_respects_stop_event_for_clean_shutdown(monkeypatch: Any, tmp_path: Path) -> None:
    from edurage import worker as worker_mod

    session_factory = _sqlite_session_factory()
    settings = Settings(
        storage_backend="local",
        local_storage_dir=str(tmp_path),
        worker_poll_interval_s=0.2,
    )
    monkeypatch.setattr(worker_mod, "configure_logging", lambda _lvl: None)
    monkeypatch.setattr(worker_mod, "bootstrap_database", lambda _s: None)
    monkeypatch.setattr(worker_mod, "get_session_factory", lambda _s: session_factory)
    monkeypatch.setattr(worker_mod, "create_default_indexer", lambda _s: _RecordingPrepareIndexer())

    stop = threading.Event()
    stop.set()
    worker_mod.run_worker(settings, stop_event=stop, worker_id="test-worker")
