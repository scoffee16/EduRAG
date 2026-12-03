"""Course-scoped BM25 sparse retrieval using ``bm25s`` and ``jieba``."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import bm25s
import jieba

from edurage.rag.keyword_retriever import normalize_match_text
from edurage.rag.retriever import normalize_document_ids
from edurage.rag.timing import Timings, accepts_keyword_argument, record_milliseconds

jieba.setLogLevel(logging.WARNING)

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_+.-]*")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_STOPWORDS = frozenset(
    {
        "的",
        "是",
        "了",
        "在",
        "和",
        "与",
        "及",
        "为",
        "对",
        "中",
        "有",
        "什么",
        "如何",
        "怎么",
        "哪些",
        "哪个",
        "为什么",
        "是否",
        "请问",
        "请",
        "吗",
        "呢",
        "啊",
        "一个",
        "一种",
        "介绍",
        "说明",
        "the",
        "a",
        "an",
        "is",
        "are",
        "of",
        "in",
        "to",
        "for",
        "and",
        "or",
        "what",
        "how",
        "why",
    }
)


def tokenize_for_bm25(text: str) -> list[str]:
    """Tokenize mixed Chinese/English technical text for BM25 indexing and search."""

    normalized = normalize_match_text(text)
    if not normalized:
        return []
    tokens: list[str] = []
    for ascii_token in _ASCII_TOKEN_RE.findall(normalized):
        if ascii_token in _STOPWORDS:
            continue
        tokens.append(ascii_token)
        # Also split compound identifiers like ``course_code`` or ``qwen3-rerank``.
        if "_" in ascii_token or "-" in ascii_token:
            for part in re.split(r"[_-]+", ascii_token):
                if part and part not in _STOPWORDS and part != ascii_token:
                    tokens.append(part)
    for cjk_span in _CJK_RE.findall(normalized):
        for piece in jieba.cut_for_search(cjk_span):
            token = piece.strip()
            if not token or token in _STOPWORDS:
                continue
            tokens.append(token)
    return tokens


def _payload(hit: Mapping[str, Any]) -> Mapping[str, Any]:
    value = hit.get("payload", {})
    return value if isinstance(value, Mapping) else {}


def _hit_text(payload: Mapping[str, Any]) -> str:
    return " ".join(
        str(payload.get(field, "")) for field in ("text", "snippet", "content", "section", "title")
    ).strip()


def _identity(hit: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    payload = _payload(hit)
    return (
        payload.get("document_id"),
        payload.get("page"),
        payload.get("chunk_index"),
    )


@dataclass
class _CourseBm25Entry:
    course_version: int | None
    payloads: list[dict[str, Any]]
    retriever: bm25s.BM25 | None


class CourseBm25Cache:
    """Thread-safe bounded LRU cache of per-course ``bm25s`` indices."""

    def __init__(self, max_courses: int = 16) -> None:
        self.max_courses = max(1, int(max_courses))
        self._entries: OrderedDict[str, _CourseBm25Entry] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, course_code: str, *, course_version: int | None) -> _CourseBm25Entry | None:
        with self._lock:
            entry = self._entries.get(course_code)
            if entry is None:
                return None
            if course_version is not None and entry.course_version != course_version:
                self._entries.pop(course_code, None)
                return None
            self._entries.move_to_end(course_code)
            return entry

    def put(self, course_code: str, entry: _CourseBm25Entry) -> None:
        with self._lock:
            self._entries[course_code] = entry
            self._entries.move_to_end(course_code)
            while len(self._entries) > self.max_courses:
                self._entries.popitem(last=False)

    def invalidate(self, course_code: str | None = None) -> None:
        with self._lock:
            if course_code is None:
                self._entries.clear()
            else:
                self._entries.pop(course_code.strip().upper(), None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def _build_entry(
    records: Sequence[Mapping[str, Any]],
    *,
    course_version: int | None = None,
) -> _CourseBm25Entry:
    payloads = [dict(_payload(item)) for item in records]
    if not payloads:
        return _CourseBm25Entry(course_version=course_version, payloads=[], retriever=None)
    corpus_tokens = [tokenize_for_bm25(_hit_text(payload)) or ["_empty_"] for payload in payloads]
    retriever = bm25s.BM25()
    retriever.index(corpus_tokens, show_progress=False)
    return _CourseBm25Entry(
        course_version=course_version,
        payloads=payloads,
        retriever=retriever,
    )


class Bm25KeywordRetriever:
    """Course-isolated BM25 sparse retriever backed by ``bm25s`` + ``jieba``."""

    def __init__(
        self,
        candidate_source: Any | None = None,
        *,
        scan_limit: int = 2000,
        default_top_k: int = 10,
        max_cached_courses: int = 16,
        version_provider: Callable[[str], int | None] | None = None,
        cache: CourseBm25Cache | None = None,
    ) -> None:
        self.candidate_source = candidate_source
        self.scan_limit = max(1, int(scan_limit))
        self.default_top_k = max(1, int(default_top_k))
        self.version_provider = version_provider
        self.cache = cache if cache is not None else CourseBm25Cache(max_courses=max_cached_courses)
        self.last_scan_truncated = False

    def invalidate_course(self, course_code: str | None = None) -> None:
        self.cache.invalidate(course_code)

    def _resolve_version(self, course_code: str | None) -> int | None:
        if course_code is None or self.version_provider is None:
            return None
        try:
            return self.version_provider(course_code)
        except Exception:  # noqa: BLE001 - DB unavailability must not break BM25
            return None

    def _load_course_records(
        self,
        course_code: str | None,
        scope: Sequence[str],
        timings: Timings | None,
    ) -> list[dict[str, Any]]:
        if self.candidate_source is None:
            return []
        source_kwargs: dict[str, Any] = {
            "course_code": course_code,
            "limit": self.scan_limit,
        }
        # Only filter by document_ids when unscoped by course (course indices are cached whole).
        if course_code is None and scope:
            source_kwargs["document_ids"] = list(scope)
        if timings is not None and accepts_keyword_argument(
            self.candidate_source.retrieve, "timings"
        ):
            source_kwargs["timings"] = timings
        records = list(self.candidate_source.retrieve(**source_kwargs) or [])
        self.last_scan_truncated = bool(getattr(self.candidate_source, "truncated", False))
        return records

    def _get_entry(
        self,
        *,
        course_code: str | None,
        scope: Sequence[str],
        candidates: Sequence[Mapping[str, Any]] | None,
        timings: Timings | None,
    ) -> _CourseBm25Entry:
        if course_code is not None and self.candidate_source is not None:
            normalized_code = course_code.strip().upper()
            course_version = self._resolve_version(normalized_code)
            cached = self.cache.get(normalized_code, course_version=course_version)
            if cached is not None:
                return cached
            records = self._load_course_records(normalized_code, scope, timings)
            if records:
                entry = _build_entry(records, course_version=course_version)
                self.cache.put(normalized_code, entry)
                return entry
            if not candidates:
                return _CourseBm25Entry(
                    course_version=course_version, payloads=[], retriever=None
                )

        merged: dict[tuple[Any, Any, Any], Mapping[str, Any]] = {}
        source_records = (
            self._load_course_records(course_code, scope, timings)
            if self.candidate_source is not None and course_code is None
            else []
        )
        for index, item in enumerate([*(candidates or []), *source_records]):
            key = _identity(item)
            if key == (None, None, None):
                key = ("__idx__", index, id(item))
            merged.setdefault(key, item)
        return _build_entry(list(merged.values()))

    def retrieve(
        self,
        question: str,
        *,
        course_code: str | None = None,
        document_id: str | None = None,
        document_ids: Sequence[str] | None = None,
        candidates: Sequence[Mapping[str, Any]] | None = None,
        top_k: int | None = None,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]:
        started = time.perf_counter()
        scope = normalize_document_ids(document_ids, document_id)
        limit = max(1, int(top_k if top_k is not None else self.default_top_k))
        query_tokens = tokenize_for_bm25(question)
        if not query_tokens:
            record_milliseconds(timings, "bm25_search_ms", started)
            record_milliseconds(timings, "keyword_search_ms", started)
            if timings is not None:
                timings["bm25_candidates"] = 0
                timings["keyword_hits"] = 0
            return []

        entry = self._get_entry(
            course_code=course_code,
            scope=scope,
            candidates=candidates,
            timings=timings,
        )
        if entry.retriever is None or not entry.payloads:
            record_milliseconds(timings, "bm25_search_ms", started)
            record_milliseconds(timings, "keyword_search_ms", started)
            if timings is not None:
                timings["bm25_candidates"] = 0
                timings["keyword_hits"] = 0
            return []

        scores = entry.retriever.get_scores(query_tokens)
        scope_set = set(scope)
        scored: list[tuple[float, int, dict[str, Any]]] = []
        for idx, raw_score in enumerate(scores):
            score = float(raw_score)
            if score <= 0.0:
                continue
            payload = entry.payloads[idx]
            if course_code is not None and payload.get("course_code") != course_code:
                continue
            if scope_set and payload.get("document_id") not in scope_set:
                continue
            scored.append(
                (
                    score,
                    idx,
                    {
                        "payload": dict(payload),
                        "score": round(score, 6),
                        "keyword_score": round(score, 6),
                    },
                )
            )
        scored.sort(key=lambda item: (-item[0], item[1]))
        hits = [item[2] for item in scored[:limit]]

        elapsed = record_milliseconds(timings, "bm25_search_ms", started)
        if timings is not None:
            timings["keyword_search_ms"] = elapsed
            timings["bm25_candidates"] = len(hits)
            timings["keyword_hits"] = len(scored)
        return hits

    async def aretrieve(
        self,
        question: str,
        *,
        course_code: str | None = None,
        document_id: str | None = None,
        document_ids: Sequence[str] | None = None,
        candidates: Sequence[Mapping[str, Any]] | None = None,
        top_k: int | None = None,
        timings: Timings | None = None,
    ) -> list[dict[str, Any]]:
        """Async BM25 retrieval; uses async candidate source when available."""

        import anyio

        if course_code is not None and self.candidate_source is not None:
            normalized_code = course_code.strip().upper()
            course_version = await anyio.to_thread.run_sync(
                self._resolve_version, normalized_code
            )
            cached = self.cache.get(normalized_code, course_version=course_version)
            if cached is None and hasattr(self.candidate_source, "aretrieve"):
                records = await self.candidate_source.aretrieve(
                    course_code=normalized_code,
                    limit=self.scan_limit,
                    timings=timings,
                )
                self.last_scan_truncated = bool(
                    getattr(self.candidate_source, "truncated", False)
                )
                if records:
                    entry = await anyio.to_thread.run_sync(
                        lambda: _build_entry(records, course_version=course_version)
                    )
                    self.cache.put(normalized_code, entry)
        return await anyio.to_thread.run_sync(
            lambda: self.retrieve(
                question,
                course_code=course_code,
                document_id=document_id,
                document_ids=document_ids,
                candidates=candidates,
                top_k=top_k,
                timings=timings,
            )
        )
