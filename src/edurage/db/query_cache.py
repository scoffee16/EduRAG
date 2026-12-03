"""PostgreSQL-backed query answer cache keyed by course version."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from edurage.core.logging import get_logger
from edurage.db.models import CoursePack, QueryCache

logger = get_logger(__name__)

_WHITESPACE_RE = re.compile(r"\s+")


def normalize_query_text(query: str) -> str:
    """Normalize whitespace and casing for consistent cache keys."""

    return _WHITESPACE_RE.sub(" ", (query or "").strip()).casefold()


def hash_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hash_document_scope(document_ids: Sequence[str] | None) -> str:
    if not document_ids:
        return ""
    canonical = ",".join(sorted({str(doc_id).strip() for doc_id in document_ids if str(doc_id).strip()}))
    return hash_text(canonical) if canonical else ""


@dataclass(frozen=True)
class CourseCacheContext:
    course_id: UUID
    course_code: str
    course_version: int
    visibility: str = "public"
    owner_id: UUID | None = None


class SqlAlchemyQueryCacheRepository:
    """Read/write cached grounded answers with automatic course-version invalidation."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.session_factory = session_factory

    def get_course_context(
        self,
        course_code: str | None,
        *,
        visibility_check: Callable[[CourseCacheContext], bool] | None = None,
    ) -> CourseCacheContext | None:
        """Resolve course id, version, and check visibility before reading cache."""

        if not course_code:
            return None
        normalized_code = course_code.strip().upper()
        if not normalized_code:
            return None
        with self.session_factory() as session:
            course = session.scalar(
                select(CoursePack).where(CoursePack.code == normalized_code)
            )
            if course is None:
                return None
            context = CourseCacheContext(
                course_id=course.id,
                course_code=course.code,
                course_version=int(course.course_version or 1),
                visibility=str(getattr(course, "visibility", "public") or "public"),
                owner_id=getattr(course, "owner_id", None),
            )
        if visibility_check is not None and not visibility_check(context):
            return None
        return context

    def get_course_version(self, course_code: str) -> int | None:
        context = self.get_course_context(course_code)
        return context.course_version if context is not None else None

    def lookup(
        self,
        *,
        course_code: str | None,
        query: str,
        top_k: int,
        document_ids: Sequence[str] | None = None,
        visibility_check: Callable[[CourseCacheContext], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Return cached response payload when course version and key match."""

        context = self.get_course_context(course_code, visibility_check=visibility_check)
        if context is None:
            return None
        normalized = normalize_query_text(query)
        if not normalized:
            return None
        query_hash = hash_text(normalized)
        scope_hash = hash_document_scope(document_ids)
        with self.session_factory() as session:
            entry = session.scalar(
                select(QueryCache).where(
                    QueryCache.course_id == context.course_id,
                    QueryCache.course_version == context.course_version,
                    QueryCache.query_hash == query_hash,
                    QueryCache.scope_hash == scope_hash,
                    QueryCache.top_k == int(top_k),
                )
            )
            if entry is None or entry.normalized_query != normalized:
                return None
            return {
                "answer": entry.answer,
                "citations": list(entry.citations or []),
                "knowledge_sources": list(entry.knowledge_sources or []),
                "web_results": list(entry.web_results or []),
                "model": entry.model or "",
            }

    def store(
        self,
        *,
        course_code: str | None,
        query: str,
        top_k: int,
        document_ids: Sequence[str] | None = None,
        answer: str,
        citations: Sequence[Mapping[str, Any]],
        knowledge_sources: Sequence[str],
        web_results: Sequence[Mapping[str, Any]] = (),
        model: str | None = None,
        visibility_check: Callable[[CourseCacheContext], bool] | None = None,
    ) -> bool:
        """Persist one cacheable course-grounded answer."""

        if not answer or not answer.strip():
            return False
        context = self.get_course_context(course_code, visibility_check=visibility_check)
        if context is None:
            return False
        normalized = normalize_query_text(query)
        if not normalized:
            return False
        query_hash = hash_text(normalized)
        scope_hash = hash_document_scope(document_ids)
        try:
            with self.session_factory.begin() as session:
                existing = session.scalar(
                    select(QueryCache).where(
                        QueryCache.course_id == context.course_id,
                        QueryCache.course_version == context.course_version,
                        QueryCache.query_hash == query_hash,
                        QueryCache.scope_hash == scope_hash,
                        QueryCache.top_k == int(top_k),
                    )
                )
                if existing is not None:
                    return True
                session.add(
                    QueryCache(
                        course_id=context.course_id,
                        course_version=context.course_version,
                        normalized_query=normalized,
                        query_hash=query_hash,
                        scope_hash=scope_hash,
                        top_k=int(top_k),
                        answer=str(answer),
                        citations=[dict(item) for item in citations],
                        knowledge_sources=[str(item) for item in knowledge_sources],
                        web_results=[dict(item) for item in web_results],
                        model=model,
                    )
                )
            return True
        except IntegrityError:
            # Concurrent identical write already populated this cache key.
            return True
        except Exception as exc:  # noqa: BLE001 - cache errors never break answering
            logger.warning("failed to store query cache entry: %s", exc)
            return False
