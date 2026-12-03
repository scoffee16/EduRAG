from __future__ import annotations

import httpx
import pytest

from scripts.keepalive_qdrant import main, ping_qdrant


def test_ping_qdrant_reads_collections_and_points_count() -> None:
    captured: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.method, str(request.url), request.headers.get("api-key")))
        if request.url.path == "/collections":
            return httpx.Response(
                200,
                json={"result": {"collections": [{"name": "edurage_chunks"}]}, "status": "ok"},
            )
        if request.url.path == "/collections/edurage_chunks/points/count":
            return httpx.Response(200, json={"result": {"count": 744}, "status": "ok"})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    summary = ping_qdrant(
        qdrant_url="https://example.ap-northeast-2-0.aws.cloud.qdrant.io",
        api_key="secret-qdrant-key",
        collection="edurage_chunks",
        client=client,
    )

    assert summary["collections"] == ["edurage_chunks"]
    assert summary["collection"] == "edurage_chunks"
    assert summary["points_count"] == 744
    assert captured[0][2] == "secret-qdrant-key"
    assert captured[1][0] == "POST"


def test_ping_qdrant_requires_url_and_main_handles_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError):
        ping_qdrant(qdrant_url="")

    monkeypatch.setenv("EDURAGE_QDRANT_URL", "")
    assert main([]) == 1
