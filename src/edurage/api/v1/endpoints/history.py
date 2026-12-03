"""Answered-question history endpoint."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from edurage.api.auth import get_session_identity
from edurage.api.deps import (
    QueryHistoryRepository,
    get_app_settings,
    get_query_history_repository,
)
from edurage.api.schemas import QueryHistoryItem
from edurage.core.config import Settings
from edurage.rag.timing import accepts_keyword_argument

router = APIRouter()


@router.get("/history", response_model=list[QueryHistoryItem])
def list_history(
    course_code: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    repository: Annotated[
        QueryHistoryRepository, Depends(get_query_history_repository)
    ] = None,
    settings: Annotated[Settings, Depends(get_app_settings)] = None,
    session_identity: Annotated[tuple[str | None, str | None], Depends(get_session_identity)] = (
        None,
        None,
    ),
) -> list[QueryHistoryItem]:
    """Return recent answered questions, newest first, isolated by session or user."""

    normalized_course_code = None
    if course_code is not None:
        normalized_course_code = course_code.strip().upper() or None
    client_session_id, user_id = session_identity
    kwargs: dict[str, object] = {
        "course_code": normalized_course_code,
        "limit": limit,
    }
    if accepts_keyword_argument(repository.list_recent, "client_session_id"):
        kwargs["client_session_id"] = client_session_id
    if accepts_keyword_argument(repository.list_recent, "user_id"):
        kwargs["user_id"] = user_id
    if accepts_keyword_argument(repository.list_recent, "isolate"):
        kwargs["isolate"] = bool(settings and settings.auth_required)
    items = repository.list_recent(**kwargs)  # type: ignore[arg-type]
    return [QueryHistoryItem.model_validate(item) for item in items]
