"""Public showcase quick-start prompts for 3-second visitor onboarding."""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from edurage.api.deps import get_app_settings
from edurage.core.config import Settings

router = APIRouter(tags=["showcase"])
logger = logging.getLogger(__name__)

_DEFAULT_PROMPTS: tuple[dict[str, str], ...] = (
    {
        "tag": "概念与排错",
        "title": "微地址与控制信号",
        "question": "ADD 指令的微地址序列是什么？各步微操作如何协同工作？",
    },
    {
        "tag": "LaTeX 公式",
        "title": "Cache 平均访存时间",
        "question": "请用 LaTeX 写出 Cache 平均访存时间 AMAT 的公式，并说明命中率与缺失代价的影响。",
    },
    {
        "tag": "流程图 Figure 引用",
        "title": "流程图页码定位",
        "question": "课件里的核心流程图分哪几个阶段执行？请结合对应页码的 figure 引用说明。",
    },
)


class ShowcasePromptItem(BaseModel):
    tag: str
    title: str
    question: str
    course_code: str | None = None


class ShowcasePromptsResponse(BaseModel):
    prompts: list[ShowcasePromptItem]


def _normalize_items(
    raw_items: Any, *, course_code: str | None
) -> list[ShowcasePromptItem]:
    if not isinstance(raw_items, list):
        return []
    result: list[ShowcasePromptItem] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        question = str(entry.get("question") or "").strip()
        title = str(entry.get("title") or question[:24]).strip()
        tag = str(entry.get("tag") or "示例提问").strip()
        item_course = str(entry.get("course_code") or "").strip().upper() or None
        if not question:
            continue
        if course_code and item_course and item_course != course_code:
            continue
        result.append(
            ShowcasePromptItem(
                tag=tag,
                title=title,
                question=question,
                course_code=item_course,
            )
        )
    return result


def resolve_showcase_prompts(
    settings: Settings, *, course_code: str | None = None
) -> list[ShowcasePromptItem]:
    normalized_course = (course_code or "").strip().upper() or None
    raw = (settings.showcase_prompts_json or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            logger.warning("invalid EDURAGE_SHOWCASE_PROMPTS_JSON, using defaults: %s", exc)
        else:
            if isinstance(parsed, list):
                items = _normalize_items(parsed, course_code=normalized_course)
                if items:
                    return items
            elif isinstance(parsed, dict):
                candidate = None
                if normalized_course and normalized_course in parsed:
                    candidate = parsed[normalized_course]
                elif "default" in parsed:
                    candidate = parsed["default"]
                elif "*" in parsed:
                    candidate = parsed["*"]
                items = _normalize_items(candidate, course_code=normalized_course)
                if items:
                    return items
    return [ShowcasePromptItem(**item) for item in _DEFAULT_PROMPTS]


@router.get("/showcase", response_model=ShowcasePromptsResponse)
def get_showcase_prompts(
    course_code: Annotated[str | None, Query()] = None,
    settings: Annotated[Settings, Depends(get_app_settings)] = None,
) -> ShowcasePromptsResponse:
    """Return curated one-click sample questions for first-time visitors."""

    resolved = settings or get_app_settings()
    return ShowcasePromptsResponse(
        prompts=resolve_showcase_prompts(resolved, course_code=course_code)
    )
