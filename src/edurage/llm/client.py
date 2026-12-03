"""OpenAI sync/async client factories with pooled HTTP connections and retry helpers."""

from __future__ import annotations

import atexit
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import httpx
from openai import AsyncOpenAI, OpenAI
from tenacity import AsyncRetrying, retry, retry_if_exception, stop_after_attempt, wait_exponential

from edurage.core.config import Settings, get_settings

T = TypeVar("T")
_client_override: OpenAI | None = None
_embedding_client_override: OpenAI | None = None
_async_client_override: AsyncOpenAI | None = None
_async_embedding_client_override: AsyncOpenAI | None = None

_HTTP_LIMITS = httpx.Limits(max_keepalive_connections=20, max_connections=50)
_sync_http_clients: dict[float, httpx.Client] = {}
_async_http_clients: dict[float, httpx.AsyncClient] = {}
_sync_openai_clients: dict[tuple[str, str, float], OpenAI] = {}
_async_openai_clients: dict[tuple[str, str, float], AsyncOpenAI] = {}


def _shared_sync_http(timeout_s: float) -> httpx.Client:
    timeout = max(1.0, float(timeout_s))
    client = _sync_http_clients.get(timeout)
    if client is None or client.is_closed:
        client = httpx.Client(timeout=timeout, limits=_HTTP_LIMITS)
        _sync_http_clients[timeout] = client
    return client


def _shared_async_http(timeout_s: float) -> httpx.AsyncClient:
    timeout = max(1.0, float(timeout_s))
    client = _async_http_clients.get(timeout)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=timeout, limits=_HTTP_LIMITS)
        _async_http_clients[timeout] = client
    return client


@atexit.register
def _close_http_pools() -> None:
    for client in list(_sync_http_clients.values()):
        if not client.is_closed:
            client.close()
    _sync_http_clients.clear()
    _sync_openai_clients.clear()


async def close_async_llm_clients() -> None:
    """Close shared async HTTP connection pools during application shutdown."""

    for client in list(_async_http_clients.values()):
        if not client.is_closed:
            await client.aclose()
    _async_http_clients.clear()
    _async_openai_clients.clear()


def _retryable_error(error: BaseException) -> bool:
    if isinstance(error, (httpx.TimeoutException, TimeoutError)):
        return True
    status_code = getattr(error, "status_code", None)
    return status_code == 429 or (isinstance(status_code, int) and status_code >= 500)


def set_llm_client_for_testing(client: OpenAI | None) -> None:
    """Set or clear a client override for tests."""

    global _client_override
    _client_override = client


def set_embedding_client_for_testing(client: OpenAI | None) -> None:
    """Set or clear an embedding client override for tests."""

    global _embedding_client_override
    _embedding_client_override = client


def set_async_llm_client_for_testing(client: AsyncOpenAI | None) -> None:
    """Set or clear an async LLM client override for tests."""

    global _async_client_override
    _async_client_override = client


def set_async_embedding_client_for_testing(client: AsyncOpenAI | None) -> None:
    """Set or clear an async embedding client override for tests."""

    global _async_embedding_client_override
    _async_embedding_client_override = client


def get_llm_client(settings: Settings | None = None) -> OpenAI:
    """Return a pooled OpenAI client configured from application settings."""

    if _client_override is not None:
        return _client_override
    settings = settings or get_settings()
    key = (settings.llm_base_url, settings.llm_api_key, float(settings.llm_timeout_s))
    client = _sync_openai_clients.get(key)
    if client is None:
        client = OpenAI(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            timeout=settings.llm_timeout_s,
            max_retries=0,
            http_client=_shared_sync_http(settings.llm_timeout_s),
        )
        _sync_openai_clients[key] = client
    return client


def get_async_llm_client(settings: Settings | None = None) -> AsyncOpenAI:
    """Return a pooled AsyncOpenAI client configured from application settings."""

    if _async_client_override is not None:
        return _async_client_override
    settings = settings or get_settings()
    key = (settings.llm_base_url, settings.llm_api_key, float(settings.llm_timeout_s))
    client = _async_openai_clients.get(key)
    if client is None:
        client = AsyncOpenAI(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            timeout=settings.llm_timeout_s,
            max_retries=0,
            http_client=_shared_async_http(settings.llm_timeout_s),
        )
        _async_openai_clients[key] = client
    return client


def get_embedding_client(settings: Settings | None = None) -> OpenAI:
    """Return a pooled OpenAI-compatible client configured for embedding calls."""

    if _embedding_client_override is not None:
        return _embedding_client_override
    settings = settings or get_settings()
    key = (
        settings.embedding_base_url,
        settings.embedding_api_key,
        float(settings.llm_timeout_s),
    )
    client = _sync_openai_clients.get(key)
    if client is None:
        client = OpenAI(
            api_key=settings.embedding_api_key,
            base_url=settings.embedding_base_url,
            timeout=settings.llm_timeout_s,
            max_retries=0,
            http_client=_shared_sync_http(settings.llm_timeout_s),
        )
        _sync_openai_clients[key] = client
    return client


def get_async_embedding_client(settings: Settings | None = None) -> AsyncOpenAI:
    """Return a pooled AsyncOpenAI client configured for embedding calls."""

    if _async_embedding_client_override is not None:
        return _async_embedding_client_override
    settings = settings or get_settings()
    key = (
        settings.embedding_base_url,
        settings.embedding_api_key,
        float(settings.llm_timeout_s),
    )
    client = _async_openai_clients.get(key)
    if client is None:
        client = AsyncOpenAI(
            api_key=settings.embedding_api_key,
            base_url=settings.embedding_base_url,
            timeout=settings.llm_timeout_s,
            max_retries=0,
            http_client=_shared_async_http(settings.llm_timeout_s),
        )
        _async_openai_clients[key] = client
    return client


def with_llm_retry(operation: Callable[[], T]) -> T:
    """Run an LLM operation with retries for rate limits, server errors, and timeouts."""

    @retry(
        retry=retry_if_exception(_retryable_error),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=8),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    def _run() -> T:
        return operation()

    return _run()


async def with_async_llm_retry(operation: Callable[[], Awaitable[T]]) -> T:
    """Async equivalent of :func:`with_llm_retry`."""

    async for attempt in AsyncRetrying(
        retry=retry_if_exception(_retryable_error),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=8),
        stop=stop_after_attempt(3),
        reraise=True,
    ):
        with attempt:
            return await operation()
    raise RuntimeError("Unreachable retry termination")


def create_chat_completion(client: OpenAI, **kwargs: Any) -> Any:
    """Create a chat completion with the standard transient-error retry policy."""

    return with_llm_retry(lambda: client.chat.completions.create(**kwargs))


async def create_async_chat_completion(client: AsyncOpenAI, **kwargs: Any) -> Any:
    """Create an async chat completion with the standard transient-error retry policy."""

    return await with_async_llm_retry(lambda: client.chat.completions.create(**kwargs))
