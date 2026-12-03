"""Question answering endpoints (JSON and streamed SSE)."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from edurage.api.auth import (
    AuthenticatedUser,
    get_current_user_optional,
    get_session_identity,
    is_course_visible,
)
from edurage.api.deps import (
    QueryHistoryRepository,
    RAGService,
    get_app_settings,
    get_daily_budget_repository,
    get_query_history_repository,
    get_rag_service,
)
from edurage.api.errors import APIError
from edurage.api.schemas import QueryRequest, QueryResponse
from edurage.api.v1.endpoints.courses import get_session_factory as get_db_session_factory
from edurage.core.config import Settings
from edurage.core.logging import get_logger
from edurage.db.budget import BudgetExceededError, SqlAlchemyDailyBudgetRepository
from edurage.db.models import CoursePack
from edurage.rag.timing import accepts_keyword_argument

router = APIRouter()
logger = get_logger(__name__)

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _query_kwargs(request: QueryRequest) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "course_code": request.course_code,
        "top_k": request.top_k,
    }
    if request.document_ids is not None:
        kwargs["document_ids"] = request.document_ids
    if request.recent_turns:
        kwargs["recent_turns"] = [
            turn.model_dump(exclude_none=True) for turn in request.recent_turns
        ]
    return kwargs


def _enforce_course_visibility(
    session_factory: sessionmaker[Session] | None,
    course_code: str | None,
    user: AuthenticatedUser | None,
    *,
    auth_required: bool,
) -> None:
    if not course_code or session_factory is None:
        return
    normalized_code = course_code.strip().upper()
    if not normalized_code:
        return
    try:
        with session_factory() as session:
            course = session.scalar(
                select(CoursePack).where(CoursePack.code == normalized_code)
            )
            if course is None:
                return
            visible = is_course_visible(
                visibility=getattr(course, "visibility", "public"),
                owner_id=getattr(course, "owner_id", None),
                user=user,
            )
    except SQLAlchemyError as exc:
        logger.warning("course visibility check skipped due to DB error: %s", exc)
        if auth_required:
            raise APIError(
                503,
                "upstream_unavailable",
                "课程权限校验服务暂不可用",
                headers={"Retry-After": "1"},
            ) from exc
        return
    if not visible:
        raise APIError(403, "forbidden", "无权访问该课程资料")


def _cache_visibility_callback(user: AuthenticatedUser | None) -> Callable[[Any], bool]:
    def _check(course_ctx: Any) -> bool:
        return is_course_visible(
            visibility=getattr(course_ctx, "visibility", "public"),
            owner_id=getattr(course_ctx, "owner_id", None),
            user=user,
        )

    return _check


def _check_request_limit_sync(
    budget_repo: SqlAlchemyDailyBudgetRepository | None,
    settings: Settings | None,
) -> None:
    if budget_repo is None or settings is None or settings.daily_request_limit <= 0:
        return
    try:
        budget_repo.check_request_limit(settings.daily_request_limit)
    except BudgetExceededError:
        raise
    except SQLAlchemyError as exc:
        logger.warning("daily request budget check skipped due to DB error: %s", exc)


def _check_token_budget_sync(
    budget_repo: SqlAlchemyDailyBudgetRepository | None,
    settings: Settings | None,
) -> None:
    if budget_repo is None or settings is None or settings.daily_token_budget <= 0:
        return
    try:
        budget_repo.check_token_budget(settings.daily_token_budget)
    except BudgetExceededError:
        raise
    except SQLAlchemyError as exc:
        logger.warning("daily token budget check skipped due to DB error: %s", exc)


def _record_budget_usage_sync(
    budget_repo: SqlAlchemyDailyBudgetRepository | None,
    *,
    requests: int = 1,
    tokens: int = 0,
) -> None:
    if budget_repo is None:
        return
    try:
        budget_repo.record_usage(requests=requests, tokens=tokens)
    except SQLAlchemyError as exc:
        logger.warning("daily budget usage recording skipped due to DB error: %s", exc)


def _estimate_usage_tokens(question: str, answer: str) -> int:
    chars = len(question or "") + len(answer or "")
    return max(1, chars // 2) if chars > 0 else 0


@router.post("/query", response_model=QueryResponse)
async def query(
    http_request: Request,
    request: QueryRequest,
    service: Annotated[RAGService, Depends(get_rag_service)] = None,
    history: Annotated[
        QueryHistoryRepository, Depends(get_query_history_repository)
    ] = None,
    settings: Annotated[Settings, Depends(get_app_settings)] = None,
    budget_repo: Annotated[
        SqlAlchemyDailyBudgetRepository, Depends(get_daily_budget_repository)
    ] = None,
    session_factory: Annotated[
        sessionmaker[Session], Depends(get_db_session_factory)
    ] = None,
    user: Annotated[
        AuthenticatedUser | None, Depends(get_current_user_optional)
    ] = None,
    session_identity: Annotated[
        tuple[str | None, str | None], Depends(get_session_identity)
    ] = (None, None),
) -> QueryResponse:
    started = time.perf_counter()
    await anyio.to_thread.run_sync(
        lambda: _enforce_course_visibility(
            session_factory,
            request.course_code,
            user,
            auth_required=bool(settings and settings.auth_required),
        )
    )
    try:
        await anyio.to_thread.run_sync(_check_request_limit_sync, budget_repo, settings)
    except BudgetExceededError as exc:
        raise APIError(
            429, exc.code, exc.message, headers={"Retry-After": "3600"}
        ) from exc

    kwargs = _query_kwargs(request)
    aanswer = getattr(service, "aanswer_question", None)
    try:
        if callable(aanswer):
            result = await aanswer(
                request.question,
                **kwargs,
                cache_visibility_check=_cache_visibility_callback(user),
                on_cache_miss=lambda: _check_token_budget_sync(budget_repo, settings),
            )
        else:
            await anyio.to_thread.run_sync(_check_token_budget_sync, budget_repo, settings)
            result = await anyio.to_thread.run_sync(
                lambda: service.answer_question(request.question, **kwargs)
            )
    except BudgetExceededError as exc:
        raise APIError(
            429, exc.code, exc.message, headers={"Retry-After": "3600"}
        ) from exc
    except ValueError as exc:
        raise APIError(400, "invalid_request", "The query parameters are invalid") from exc
    except (ConnectionError, TimeoutError, OSError) as exc:
        raise APIError(
            503,
            "upstream_unavailable",
            "A dependent service is unavailable",
            headers={"Retry-After": "1"},
        ) from exc

    timings_payload = result.get("timings")
    cache_hit = bool(
        isinstance(timings_payload, Mapping) and timings_payload.get("cache_hit")
    )
    if cache_hit:
        usage_tokens = 0
    else:
        raw_usage = result.get("usage_tokens")
        usage_tokens = (
            int(raw_usage)
            if isinstance(raw_usage, int) and raw_usage >= 0
            else _estimate_usage_tokens(request.question, str(result.get("answer") or ""))
        )
    await anyio.to_thread.run_sync(
        lambda: _record_budget_usage_sync(budget_repo, requests=1, tokens=usage_tokens)
    )

    response = QueryResponse(
        answer=str(result["answer"]),
        citations=result.get("citations", []),
        knowledge_sources=result.get("knowledge_sources", []),
        web_results=result.get("web_results", []),
        model=str(result["model"]),
        latency_ms=float(result.get("latency_ms", 0.0)),
        timings=timings_payload,
        request_id=http_request.state.request_id,
    )
    client_session_id, user_id = session_identity
    await anyio.to_thread.run_sync(
        lambda: _record_history(
            history,
            request,
            response,
            client_session_id=client_session_id,
            user_id=user_id,
        )
    )
    logger.info(
        "query completed",
        extra={
            "request_id": http_request.state.request_id,
            "endpoint": http_request.url.path,
            "stage": "query",
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
            "status": "success",
        },
    )
    return response


def _sse_frame(event: str, data: Mapping[str, Any]) -> bytes:
    """Encode one server-sent event frame."""

    payload = json.dumps(
        dict(data), ensure_ascii=False, separators=(",", ":"), default=str
    )
    return f"event: {event}\ndata: {payload}\n\n".encode()


@router.post("/query/stream")
async def query_stream(
    http_request: Request,
    request: QueryRequest,
    service: Annotated[RAGService, Depends(get_rag_service)] = None,
    history: Annotated[
        QueryHistoryRepository, Depends(get_query_history_repository)
    ] = None,
    settings: Annotated[Settings, Depends(get_app_settings)] = None,
    budget_repo: Annotated[
        SqlAlchemyDailyBudgetRepository, Depends(get_daily_budget_repository)
    ] = None,
    session_factory: Annotated[
        sessionmaker[Session], Depends(get_db_session_factory)
    ] = None,
    user: Annotated[
        AuthenticatedUser | None, Depends(get_current_user_optional)
    ] = None,
    session_identity: Annotated[
        tuple[str | None, str | None], Depends(get_session_identity)
    ] = (None, None),
) -> StreamingResponse:
    """Stream one answer as ``meta``/``token``/``done`` server-sent events."""

    request_id = http_request.state.request_id
    await anyio.to_thread.run_sync(
        lambda: _enforce_course_visibility(
            session_factory,
            request.course_code,
            user,
            auth_required=bool(settings and settings.auth_required),
        )
    )
    try:
        await anyio.to_thread.run_sync(_check_request_limit_sync, budget_repo, settings)
    except BudgetExceededError as exc:
        raise APIError(
            429, exc.code, exc.message, headers={"Retry-After": "3600"}
        ) from exc

    kwargs = _query_kwargs(request)
    client_session_id, user_id = session_identity
    astream = getattr(service, "astream_answer_question", None)

    async def events() -> AsyncIterator[bytes]:
        meta: dict[str, Any] = {}
        done: dict[str, Any] = {}
        disconnected_usage: int | None = None
        stream_gen: AsyncIterator[dict[str, Any]] | None = None
        try:
            if callable(astream):
                stream_gen = astream(
                    request.question,
                    **kwargs,
                    request_id=request_id,
                    cache_visibility_check=_cache_visibility_callback(user),
                    on_cache_miss=lambda: _check_token_budget_sync(budget_repo, settings),
                    is_disconnected=http_request.is_disconnected,
                )
                async for event in stream_gen:
                    name = str(event.get("event") or "message")
                    data = event.get("data") or {}
                    if name == "_disconnected":
                        raw = data.get("usage_tokens")
                        disconnected_usage = int(raw) if isinstance(raw, int) else 0
                        break
                    if name == "meta":
                        meta = dict(data)
                    elif name == "done":
                        done = dict(data)
                    yield _sse_frame(name, data)
            else:
                await anyio.to_thread.run_sync(
                    _check_token_budget_sync, budget_repo, settings
                )
                for event in service.stream_answer_question(
                    request.question, **kwargs, request_id=request_id
                ):
                    if await http_request.is_disconnected():
                        break
                    name = str(event.get("event") or "message")
                    data = event.get("data") or {}
                    if name == "meta":
                        meta = dict(data)
                    elif name == "done":
                        done = dict(data)
                    yield _sse_frame(name, data)
        except BudgetExceededError as exc:
            yield _sse_frame(
                "error",
                {
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                    },
                    "request_id": request_id,
                },
            )
            return
        except Exception:  # the stream must end with an error frame
            logger.exception("query stream failed for request %s", request_id)
            yield _sse_frame(
                "error",
                {
                    "error": {
                        "code": "stream_failed",
                        "message": "Answer generation failed",
                    },
                    "request_id": request_id,
                },
            )
            return
        finally:
            if stream_gen is not None:
                aclose = getattr(stream_gen, "aclose", None)
                if callable(aclose):
                    await aclose()

        if disconnected_usage is not None:
            await anyio.to_thread.run_sync(
                lambda: _record_budget_usage_sync(
                    budget_repo, requests=1, tokens=max(0, disconnected_usage)
                )
            )
            return

        if not done:
            return

        timings = done.get("timings") or meta.get("timings")
        cache_hit = bool(isinstance(timings, Mapping) and timings.get("cache_hit"))
        if cache_hit:
            usage_tokens = 0
        else:
            raw_usage = done.get("usage_tokens")
            usage_tokens = (
                int(raw_usage)
                if isinstance(raw_usage, int) and raw_usage >= 0
                else _estimate_usage_tokens(
                    request.question, str(done.get("answer") or "")
                )
            )
        await anyio.to_thread.run_sync(
            lambda: _record_budget_usage_sync(
                budget_repo, requests=1, tokens=usage_tokens
            )
        )

        response = QueryResponse(
            answer=str(done.get("answer") or ""),
            citations=meta.get("citations") or [],
            knowledge_sources=(
                done.get("knowledge_sources") or meta.get("knowledge_sources") or []
            ),
            web_results=meta.get("web_results") or [],
            model=str(meta.get("model") or ""),
            latency_ms=float(done.get("latency_ms") or 0.0),
            timings=timings,
            request_id=request_id,
        )
        await anyio.to_thread.run_sync(
            lambda: _record_history(
                history,
                request,
                response,
                client_session_id=client_session_id,
                user_id=user_id,
            )
        )
        logger.info(
            "query stream completed",
            extra={
                "request_id": request_id,
                "endpoint": http_request.url.path,
                "stage": "query",
                "elapsed_ms": response.latency_ms,
                "first_token_ms": done.get("first_token_ms"),
                "status": "success",
            },
        )

    headers = dict(_SSE_HEADERS)
    headers["X-Request-ID"] = request_id
    return StreamingResponse(events(), media_type="text/event-stream", headers=headers)


def _record_history(
    history: QueryHistoryRepository,
    request: QueryRequest,
    response: QueryResponse,
    *,
    client_session_id: str | None = None,
    user_id: str | None = None,
) -> None:
    """Persist the answered question; persistence failures never fail the query."""

    try:
        kwargs: dict[str, Any] = {
            "question": request.question,
            "answer": response.answer,
            "course_code": request.course_code,
            "document_ids": list(request.document_ids or []),
            "citations": [citation.model_dump() for citation in response.citations],
            "knowledge_sources": list(response.knowledge_sources),
            "web_results": [item.model_dump() for item in response.web_results],
            "model": response.model,
            "latency_ms": response.latency_ms,
            "timings": (
                response.timings.model_dump(exclude_none=True)
                if response.timings is not None
                else None
            ),
            "request_id": response.request_id,
        }
        if accepts_keyword_argument(history.record, "client_session_id"):
            kwargs["client_session_id"] = client_session_id
        if accepts_keyword_argument(history.record, "user_id"):
            kwargs["user_id"] = user_id
        history.record(**kwargs)
    except Exception as exc:  # noqa: BLE001 - history must never break answering
        logger.warning(
            "failed to record query history: %s",
            exc,
            extra={
                "request_id": response.request_id,
                "stage": "history",
                "status": "degraded",
            },
        )
