"""Lightweight follow-up query rewriting for recent conversation turns."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from edurage.core.config import Settings, get_settings
from edurage.core.logging import get_logger
from edurage.llm.client import (
    create_async_chat_completion,
    create_chat_completion,
    get_async_llm_client,
    get_llm_client,
)
from edurage.rag.timing import Timings, record_milliseconds

logger = get_logger(__name__)

MAX_RECENT_TURNS = 2
_MAX_TURN_CHARS = 600

_REWRITE_SYSTEM_PROMPT = (
    "你是课程问答检索改写助手。请结合最近对话上下文，将用户的最新追问改写成一个"
    "语义完整、可直接用于课程资料检索的独立中文问题。"
    "要求：只输出改写后的问题文本，不要解释、不要作答、不要加引号或多余前后缀；"
    "保留所有英文缩写、指令名、符号和专有名词。"
)


def normalize_recent_turns(
    recent_turns: Sequence[Any] | None,
    *,
    max_turns: int = MAX_RECENT_TURNS,
) -> list[dict[str, str]]:
    """Normalize at most ``max_turns`` Q&A turns into chat role/content messages."""

    if not recent_turns or max_turns <= 0:
        return []
    messages: list[dict[str, str]] = []
    for item in recent_turns:
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        if not isinstance(item, Mapping):
            continue
        if "question" in item or "answer" in item:
            question = str(item.get("question") or "").strip()
            answer = str(item.get("answer") or "").strip()
            if question:
                messages.append({"role": "user", "content": question[:_MAX_TURN_CHARS]})
            if answer:
                messages.append({"role": "assistant", "content": answer[:_MAX_TURN_CHARS]})
            continue
        role = str(item.get("role") or "").strip().lower()
        content = str(item.get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            messages.append({"role": role, "content": content[:_MAX_TURN_CHARS]})
    max_messages = max_turns * 2
    return messages[-max_messages:]


def _build_rewrite_messages(
    question: str, turns: Sequence[Mapping[str, str]]
) -> list[dict[str, str]]:
    history_lines = []
    for turn in turns:
        label = "用户" if turn["role"] == "user" else "助手"
        history_lines.append(f"{label}：{turn['content']}")
    history_block = "\n".join(history_lines)
    user_prompt = f"最近对话：\n{history_block}\n\n最新追问：{question}\n\n独立检索问题："
    return [
        {"role": "system", "content": _REWRITE_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]


def _extract_rewritten_text(response: Any) -> str:
    choices = getattr(response, "choices", None)
    if choices is None and isinstance(response, Mapping):
        choices = response.get("choices")
    first = choices[0] if choices else None
    message = getattr(first, "message", None)
    if message is None and isinstance(first, Mapping):
        message = first.get("message", {})
    content = getattr(message, "content", None)
    if content is None and isinstance(message, Mapping):
        content = message.get("content", "")
    text = str(content or "").strip().strip('"').strip("'")
    return " ".join(text.split())


class QueryRewriter:
    """Rewrite follow-up questions into standalone retrieval queries."""

    def __init__(
        self,
        client: Any | None = None,
        settings: Settings | None = None,
        async_client: Any | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client
        self._async_client = async_client

    def _llm_client(self) -> Any:
        if self._client is not None:
            return self._client
        return get_llm_client(self.settings)

    def _async_llm_client(self) -> Any:
        if self._async_client is not None:
            return self._async_client
        return get_async_llm_client(self.settings)

    def rewrite(
        self,
        question: str,
        recent_turns: Sequence[Any] | None = None,
        *,
        timings: Timings | None = None,
    ) -> tuple[str, bool]:
        """Return ``(standalone_query, cache_safe)``."""

        turns = normalize_recent_turns(recent_turns)
        if not turns:
            return question, True
        if not self.settings.query_rewrite_enabled:
            return question, False
        if self._client is None and (
            not self.settings.llm_api_key
            or self.settings.llm_api_key.startswith("replace-with-")
        ):
            return question, False

        started = time.perf_counter()
        try:
            response = create_chat_completion(
                self._llm_client(),
                model=self.settings.llm_model,
                messages=_build_rewrite_messages(question, turns),
                temperature=0.0,
                max_tokens=160,
                timeout=self.settings.query_rewrite_timeout_s,
            )
            rewritten = _extract_rewritten_text(response)
            record_milliseconds(timings, "query_rewrite_ms", started)
            if not rewritten:
                return question, False
            return rewritten, True
        except Exception as exc:  # noqa: BLE001 - rewrite failure falls back cleanly
            record_milliseconds(timings, "query_rewrite_ms", started)
            logger.warning("query rewrite failed, using original question: %s", exc)
            return question, False

    async def arewrite(
        self,
        question: str,
        recent_turns: Sequence[Any] | None = None,
        *,
        timings: Timings | None = None,
    ) -> tuple[str, bool]:
        """Async version of :meth:`rewrite`."""

        turns = normalize_recent_turns(recent_turns)
        if not turns:
            return question, True
        if not self.settings.query_rewrite_enabled:
            return question, False
        if self._client is not None:
            import anyio

            return await anyio.to_thread.run_sync(
                lambda: self.rewrite(question, turns, timings=timings)
            )
        if self._async_client is None and (
            not self.settings.llm_api_key
            or self.settings.llm_api_key.startswith("replace-with-")
        ):
            return question, False

        started = time.perf_counter()
        try:
            response = await create_async_chat_completion(
                self._async_llm_client(),
                model=self.settings.llm_model,
                messages=_build_rewrite_messages(question, turns),
                temperature=0.0,
                max_tokens=160,
                timeout=self.settings.query_rewrite_timeout_s,
            )
            rewritten = _extract_rewritten_text(response)
            record_milliseconds(timings, "query_rewrite_ms", started)
            if not rewritten:
                return question, False
            return rewritten, True
        except Exception as exc:  # noqa: BLE001 - rewrite failure falls back cleanly
            record_milliseconds(timings, "query_rewrite_ms", started)
            logger.warning("async query rewrite failed, using original question: %s", exc)
            return question, False
