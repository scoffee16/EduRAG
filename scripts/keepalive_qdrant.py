"""Lightweight Qdrant Cloud keepalive probe to prevent free-tier cluster hibernation."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

import httpx


def _load_dotenv_if_present(env_file: str | Path | None = None) -> None:
    candidate = Path(env_file) if env_file else Path(".env.prod")
    if not candidate.is_file():
        candidate = Path(".env")
    if not candidate.is_file():
        return
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(candidate, override=False)


def ping_qdrant(
    *,
    qdrant_url: str,
    api_key: str = "",
    collection: str | None = None,
    timeout_s: float = 10.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Perform a lightweight read-only probe against Qdrant collections."""

    base_url = qdrant_url.strip().rstrip("/")
    if not base_url:
        raise ValueError("EDURAGE_QDRANT_URL must not be empty")
    headers: dict[str, str] = {}
    if api_key.strip():
        headers["api-key"] = api_key.strip()

    owns_client = client is None
    http = client or httpx.Client(timeout=timeout_s)
    try:
        collections_resp = http.get(f"{base_url}/collections", headers=headers)
        collections_resp.raise_for_status()
        payload = collections_resp.json()
        names = [
            item.get("name")
            for item in (payload.get("result") or {}).get("collections", [])
            if isinstance(item, dict) and item.get("name")
        ]
        result: dict[str, Any] = {
            "url": base_url,
            "collections": names,
        }
        if collection and collection.strip():
            col_name = collection.strip()
            count_resp = http.post(
                f"{base_url}/collections/{col_name}/points/count",
                headers=headers,
                json={"exact": False},
            )
            count_resp.raise_for_status()
            count_payload = count_resp.json()
            result["collection"] = col_name
            result["points_count"] = (count_payload.get("result") or {}).get("count")
        return result
    finally:
        if owns_client:
            http.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ping Qdrant Cloud to prevent cluster sleep.")
    parser.add_argument("--env-file", default=None, help="Optional env file path (defaults to .env.prod then .env)")
    parser.add_argument("--timeout", type=float, default=10.0, help="HTTP timeout seconds")
    args = parser.parse_args(argv)

    _load_dotenv_if_present(args.env_file)
    url = os.getenv("EDURAGE_QDRANT_URL", "")
    api_key = os.getenv("EDURAGE_QDRANT_API_KEY", "")
    collection = os.getenv("EDURAGE_QDRANT_COLLECTION", "edurage_chunks")

    try:
        summary = ping_qdrant(
            qdrant_url=url,
            api_key=api_key,
            collection=collection,
            timeout_s=args.timeout,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[keepalive_qdrant] FAILED: {exc}", file=sys.stderr)
        return 1

    print(
        "[keepalive_qdrant] OK: "
        f"collections={summary.get('collections')} "
        f"collection={summary.get('collection')} "
        f"points={summary.get('points_count')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
