"""Durable PostgreSQL job queue for asynchronous document ingestion."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from edurage.db.models import Document, IngestJob

DEFAULT_MAX_ATTEMPTS = 3


def _job_payload(job: IngestJob) -> dict[str, Any]:
    return {
        "job_id": str(job.id),
        "document_id": str(job.document_id),
        "course_code": job.course_code,
        "filename": job.filename,
        "file_type": job.file_type,
        "storage_path": job.storage_path,
        "status": job.status,
        "attempts": int(job.attempts or 0),
    }


class SqlAlchemyIngestJobRepository:
    """Enqueue, claim (``SKIP LOCKED``), and recover document ingest jobs."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.session_factory = session_factory

    def enqueue(
        self,
        *,
        document_id: str | UUID,
        course_code: str,
        filename: str,
        file_type: str,
        storage_path: str,
    ) -> str:
        now = datetime.now(UTC)
        with self.session_factory.begin() as session:
            job = IngestJob(
                document_id=UUID(str(document_id)),
                course_code=str(course_code).strip().upper(),
                filename=str(filename),
                file_type=str(file_type),
                storage_path=str(storage_path),
                status="queued",
                attempts=0,
                created_at=now,
                updated_at=now,
            )
            session.add(job)
            session.flush()
            return str(job.id)

    def claim_next_job(self, worker_id: str) -> dict[str, Any] | None:
        now = datetime.now(UTC)
        with self.session_factory.begin() as session:
            statement = (
                select(IngestJob)
                .where(IngestJob.status == "queued")
                .order_by(IngestJob.created_at.asc(), IngestJob.id.asc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            job = session.scalars(statement).first()
            if job is None:
                return None
            job.status = "running"
            job.worker_id = worker_id
            job.locked_at = now
            job.attempts = int(job.attempts or 0) + 1
            job.updated_at = now
            session.flush()
            return _job_payload(job)

    def complete_job(self, job_id: str | UUID) -> None:
        now = datetime.now(UTC)
        with self.session_factory.begin() as session:
            job = session.get(IngestJob, UUID(str(job_id)))
            if job is None:
                return
            job.status = "completed"
            job.locked_at = None
            job.error_code = None
            job.error_message = None
            job.updated_at = now

    def fail_job(
        self,
        job_id: str | UUID,
        *,
        error_code: str,
        error_message: str,
    ) -> None:
        now = datetime.now(UTC)
        with self.session_factory.begin() as session:
            job = session.get(IngestJob, UUID(str(job_id)))
            if job is None:
                return
            job.status = "failed"
            job.locked_at = None
            job.error_code = str(error_code)[:64]
            job.error_message = str(error_message)[:1000]
            job.updated_at = now

    def recover_stale_jobs(
        self,
        *,
        stale_seconds: int = 600,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> dict[str, int]:
        """Re-queue or fail jobs left ``running`` past ``stale_seconds``."""

        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=max(1, int(stale_seconds)))
        requeued = 0
        failed = 0
        with self.session_factory.begin() as session:
            statement = select(IngestJob).where(
                IngestJob.status == "running",
                or_(IngestJob.locked_at.is_(None), IngestJob.locked_at < cutoff),
            )
            stale_jobs = session.scalars(statement).all()
            for job in stale_jobs:
                job.worker_id = None
                job.locked_at = None
                job.updated_at = now
                if int(job.attempts or 0) >= max_attempts:
                    job.status = "failed"
                    job.error_code = "worker_stale_timeout"
                    job.error_message = "Job exceeded stale lock threshold after max attempts"
                    document = session.get(Document, job.document_id)
                    if document is not None and document.status == "processing":
                        metadata = dict(document.document_metadata or {})
                        metadata["status"] = "failed"
                        metadata["error_code"] = "worker_stale_timeout"
                        document.status = "failed"
                        document.document_metadata = metadata
                    failed += 1
                else:
                    job.status = "queued"
                    requeued += 1
        return {"requeued": requeued, "failed": failed}
