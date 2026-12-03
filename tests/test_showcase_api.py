from __future__ import annotations

import json

from fastapi.testclient import TestClient

from edurage.api.deps import get_app_settings
from edurage.core.config import Settings
from edurage.main import create_app


def test_showcase_returns_builtin_defaults_and_parses_custom_json() -> None:
    default_settings = Settings(postgres_dsn="sqlite://", showcase_prompts_json="")
    app = create_app(default_settings)
    app.dependency_overrides[get_app_settings] = lambda: default_settings

    with TestClient(app) as client:
        resp = client.get("/api/v1/showcase")
        assert resp.status_code == 200
        prompts = resp.json()["prompts"]
        assert len(prompts) == 3
        assert any("LaTeX" in p["tag"] or "LaTeX" in p["question"] for p in prompts)
        assert any("figure" in p["question"].lower() for p in prompts)

    custom_payload = {
        "CS-OS": [
            {"tag": "概念", "title": "进程状态", "question": "进程三态转换条件是什么？"}
        ],
        "default": [
            {"tag": "通用", "title": "默认示例", "question": "请总结本章重点。"}
        ],
    }
    custom_settings = Settings(
        postgres_dsn="sqlite://",
        showcase_prompts_json=json.dumps(custom_payload, ensure_ascii=False),
    )
    app.dependency_overrides[get_app_settings] = lambda: custom_settings
    with TestClient(app) as client:
        os_resp = client.get("/api/v1/showcase?course_code=cs-os").json()["prompts"]
        assert len(os_resp) == 1
        assert os_resp[0]["title"] == "进程状态"

        other_resp = client.get("/api/v1/showcase?course_code=CS-NET").json()["prompts"]
        assert other_resp[0]["title"] == "默认示例"

    bad_settings = Settings(postgres_dsn="sqlite://", showcase_prompts_json="{broken-json")
    app.dependency_overrides[get_app_settings] = lambda: bad_settings
    with TestClient(app) as client:
        fallback = client.get("/api/v1/showcase").json()["prompts"]
        assert len(fallback) == 3
