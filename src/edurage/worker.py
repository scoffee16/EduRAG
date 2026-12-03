"""Standalone single-concurrency ingestion worker entrypoint."""

from __future__ import annotations

import os
import signal
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from edurage.core.config import Settings, get_settings
from edurage.core.logging import configure_logging, get_logger
from edurage.db.engine import get_session_factory
from edurage.db.jobs import SqlAlchemyIngestJobRepository
from edurage.ingest.indexer import IngestIndexer, create_default_indexer
from edurage.main import bootstrap_database
from edurage.storage.base import StorageBackend
from edurage.storage.factory import create_storage_backend

logger = get_logger(__name__)


def default_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


def process_one_job(
    *,
    job_repo: SqlAlchemyIngestJobRepository,
    storage: StorageBackend,
    indexer: IngestIndexer,
    worker_id: str,
) -> bool:
    """Claim and process at most one queued ingest job; return whether one ran."""

    job = job_repo.claim_next_job(worker_id)
    if job is None:
        return False

    job_id = job["job_id"]
    document_id = job["document_id"]
    suffix = f".{job['file_type']}" if job.get("file_type") else ""
    temp_path: Path | None = None
    started = time.perf_counter()
    try:
        raw_bytes = storage.get(job["storage_path"])
        with tempfile.NamedTemporaryFile(
            prefix="edurage-worker-", suffix=suffix, delete=False
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(raw_bytes)
        result = indexer.ingest_document(
            temp_path,
            job["course_code"],
            original_filename=job["filename"],
            document_id=document_id,
            skip_object_put=True,
        )
    except Exception as exc:  # noqa: BLE001 - worker must stay alive across bad jobs
        logger.warning(
            "worker ingest job failed",
            extra={
                "job_id": job_id,
                "document_id": document_id,
                "stage": "worker",
                "status": "failed",
                "error": str(exc)[:500],
            },
        )
        job_repo.fail_job(
            job_id,
            error_code="ingest_failed",
            error_message=str(exc)[:1000],
        )
    else:
        job_repo.complete_job(job_id)
        logger.info(
            "worker ingest job completed",
            extra={
                "job_id": job_id,
                "document_id": document_id,
                "stage": "worker",
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
                "status": "success",
                "pages": int(result.get("pages", 0)),
                "chunks": int(result.get("chunks", 0)),
            },
        )
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return True


def run_worker(
    settings: Settings | None = None,
    *,
    stop_event: threading.Event | None = None,
    worker_id: str | None = None,
) -> None:
    """Run the single-concurrency worker loop with graceful shutdown handling."""

    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)
    bootstrap_database(resolved_settings)

    session_factory = get_session_factory(resolved_settings)
    job_repo = SqlAlchemyIngestJobRepository(session_factory)
    storage = create_storage_backend(resolved_settings)
    indexer = create_default_indexer(resolved_settings)
    resolved_worker_id = worker_id or default_worker_id()
    shutdown = stop_event or threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("worker received signal %s, draining current job", signum)
        shutdown.set()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _handle_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_signal)

    recovered = job_repo.recover_stale_jobs(
        stale_seconds=resolved_settings.worker_stale_seconds
    )
    if recovered["requeued"] or recovered["failed"]:
        logger.info("recovered stale ingest jobs on startup: %s", recovered)

    poll_interval = max(0.2, float(resolved_settings.worker_poll_interval_s))
    logger.info("edurage worker started (worker_id=%s)", resolved_worker_id)
    while not shutdown.is_set():
        processed = process_one_job(
            job_repo=job_repo,
            storage=storage,
            indexer=indexer,
            worker_id=resolved_worker_id,
        )
        if not processed:
            shutdown.wait(timeout=poll_interval)
    logger.info("edurage worker stopped cleanly (worker_id=%s)", resolved_worker_id)


def main() -> None:
    run_worker()


if __name__ == "__main__":
    main()
