from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from edurage.core.config import Settings
from edurage.rag.answerer import Answerer
from edurage.rag.service import astream_answer_question


class _FakeAsyncChatStream:
    def __init__(self, chunks: list[Any]) -> None:
        self._iter = iter(chunks)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration as exc:
            raise StopAsyncIteration from exc

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_answerer_astream_requests_include_usage_and_records_total_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: dict[str, Any] = {}
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="你好"))],
            usage=None,
        ),
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="世界"))],
            usage=SimpleNamespace(total_tokens=42),
        ),
    ]
    fake_stream = _FakeAsyncChatStream(chunks)

    async def _fake_create_async(_client: Any, **kwargs: Any):
        captured_kwargs.update(kwargs)
        return fake_stream

    monkeypatch.setattr("edurage.rag.answerer.create_async_chat_completion", _fake_create_async)
    answerer = Answerer(
        settings=Settings(llm_api_key="test-key"),
        client=object(),
        async_client=object(),
    )

    deltas = [chunk async for chunk in answerer.astream_answer("测试", [{"text": "证据"}])]
    assert deltas == ["你好", "世界"]
    assert captured_kwargs["stream"] is True
    assert captured_kwargs["stream_options"] == {"include_usage": True}
    assert answerer.last_usage_tokens == 42
    assert fake_stream.closed is True


@pytest.mark.anyio
async def test_astream_answer_question_stops_and_closes_upstream_on_disconnect() -> None:
    upstream_closed = False

    class _HitRetriever:
        async def aretrieve(self, _question: str, **_kwargs):
            return [
                {
                    "document_id": "d1",
                    "filename": "notes.pdf",
                    "page": 1,
                    "snippet": "课程资料片段",
                    "text": "课程资料片段",
                    "score": 0.9,
                }
            ]

    class _SlowStreamingLLM:
        last_usage_tokens: int | None = None

        async def astream_answer(self, _question: str, _evidence):
            nonlocal upstream_closed
            try:
                for token in ("第一段", "第二段", "第三段"):
                    yield token
            finally:
                upstream_closed = True

    class _NoWriteCache:
        def __init__(self) -> None:
            self.stored = False

        def lookup(self, **_kwargs):
            return None

        def store(self, **_kwargs):
            self.stored = True

    checks = 0

    async def _is_disconnected() -> bool:
        nonlocal checks
        checks += 1
        # Check 1 is post-retrieval, check 2 is before token 1 ("第一段"), check 3 is before token 2.
        return checks >= 3

    cache = _NoWriteCache()
    events = [
        event
        async for event in astream_answer_question(
            "解释一下流水线",
            "CS101",
            retriever=_HitRetriever(),
            llm=_SlowStreamingLLM(),
            model="deepseek-chat",
            query_cache=cache,
            is_disconnected=_is_disconnected,
        )
    ]

    names = [e["event"] for e in events]
    assert names[0] == "meta"
    assert "token" in names
    assert "_disconnected" in names
    assert "done" not in names
    assert upstream_closed is True
    assert cache.stored is False
    disconnected_event = next(e for e in events if e["event"] == "_disconnected")
    assert disconnected_event["data"]["usage_tokens"] >= 1
