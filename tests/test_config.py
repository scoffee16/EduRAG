import os

import pytest

from edurage.core.config import Settings

DEFAULT_SETTINGS = {
    "env": "dev",
    "log_level": "INFO",
    "api_host": "0.0.0.0",
    "api_port": 8000,
    "llm_provider": "deepseek",
    "llm_api_key": "replace-with-your-deepseek-api-key",
    "llm_base_url": "https://api.deepseek.com",
    "llm_model": "deepseek-chat",
    "embedding_provider": "dashscope",
    "embedding_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "embedding_api_key": "replace-with-your-dashscope-api-key",
    "embedding_model": "text-embedding-v3",
    "vector_store": "qdrant",
    "qdrant_url": "http://qdrant:6333",
    "qdrant_api_key": "",
    "postgres_dsn": "postgresql+psycopg://edurage:edurage@postgres:5432/edurage",
    "minio_endpoint": "minio:9000",
    "minio_bucket": "edurage-docs",
    "minio_access_key": "minioadmin",
    "minio_secret_key": "minioadmin",
    "allow_cloud_upload": False,
    "embedding_dim": 1024,
    "embedding_batch_size": 10,
    "qdrant_collection": "edurage_chunks",
    "chunk_size": 500,
    "chunk_overlap": 80,
    "upload_max_mb": 20,
    "api_rate_limit_per_minute": 60,
    "api_max_concurrency": 2,
    "keyword_scan_limit": 2000,
    "top_k": 5,
    "vector_weight": 0.6,
    "keyword_weight": 0.4,
    "candidate_k": 20,
    "context_max_chars": 4000,
    "llm_temperature": 0.1,
    "llm_timeout_s": 60,
    "ocr_enabled": False,
    "ocr_engine": "tesseract",
    "ocr_tesseract_cmd": "tesseract",
    "ocr_dpi": 180,
    "ocr_min_text_chars": 80,
    "ocr_min_image_ratio": 0.35,
    "ocr_language": "chi_sim+eng",
    "vlm_enabled": False,
    "vlm_api_key": "replace-with-your-vlm-api-key",
    "vlm_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "vlm_model": "qwen-vl-max",
    "vlm_timeout_s": 60,
    "vlm_cache_dir": ".cache/edurage/vlm",
    "vlm_figure_min_image_ratio": 0.35,
    "vlm_figure_max_text_chars": 600,
    "vlm_max_images_per_page": 2,
    "bm25_enabled": True,
    "bm25_top_k": 10,
    "bm25_max_cached_courses": 16,
    "rerank_enabled": False,
    "rerank_api_key": "replace-with-your-dashscope-api-key",
    "rerank_base_url": "https://dashscope.aliyuncs.com/compatible-api/v1/reranks",
    "rerank_model": "qwen3-rerank",
    "rerank_top_n": 10,
    "rerank_timeout_s": 10.0,
    "query_cache_enabled": True,
    "query_rewrite_enabled": True,
    "query_rewrite_timeout_s": 8.0,
    "storage_backend": "minio",
    "local_storage_dir": ".data/storage",
    "oss_endpoint": "oss-ap-northeast-1.aliyuncs.com",
    "oss_bucket": "edurage-docs",
    "oss_access_key_id": "",
    "oss_access_key_secret": "",
    "oss_region": "oss-ap-northeast-1",
    "oss_prefix": "edurage/",
    "oss_virtual_host": True,
    "ingest_queue_enabled": False,
    "ocr_max_pages": 30,
    "worker_poll_interval_s": 2.0,
    "worker_stale_seconds": 600,
    "auth_required": False,
    "jwt_secret": "replace-with-random-jwt-secret",
    "jwt_expire_minutes": 720,
    "admin_username": "admin",
    "admin_password": "replace-with-admin-password",
    "auth_login_rate_limit_per_minute": 10,
    "trust_proxy_headers": False,
    "rate_limit_max_ips": 10000,
    "daily_request_limit": 500,
    "daily_token_budget": 500000,
    "cors_origins": "",
    "showcase_prompts_json": "",
}


def _clear_edurage_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in tuple(os.environ):
        if key.startswith("EDURAGE_"):
            monkeypatch.delenv(key, raising=False)


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_edurage_environment(monkeypatch)

    settings = Settings(_env_file=None)

    assert settings.model_dump() == DEFAULT_SETTINGS


def test_settings_environment_overrides_are_coerced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_edurage_environment(monkeypatch)
    monkeypatch.setenv("EDURAGE_API_PORT", "9123")
    monkeypatch.setenv("EDURAGE_ALLOW_CLOUD_UPLOAD", "true")
    monkeypatch.setenv("EDURAGE_LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("EDURAGE_EMBEDDING_PROVIDER", "dashscope")
    monkeypatch.setenv("EDURAGE_EMBEDDING_DIM", "1536")

    settings = Settings(_env_file=None)

    assert settings.api_port == 9123
    assert isinstance(settings.api_port, int)
    assert settings.allow_cloud_upload is True
    assert isinstance(settings.allow_cloud_upload, bool)
    assert settings.llm_provider == "deepseek"
    assert settings.embedding_provider == "dashscope"
    assert settings.embedding_dim == 1536
    assert isinstance(settings.embedding_dim, int)


def test_ed01_settings_defaults() -> None:
    settings = Settings(_env_file=None)

    assert settings.embedding_dim == 1024
    assert settings.embedding_batch_size == 10
    assert settings.qdrant_collection == "edurage_chunks"
    assert settings.chunk_size == 500
    assert settings.chunk_overlap == 80
    assert settings.upload_max_mb == 20
    assert settings.api_rate_limit_per_minute == 60
    assert settings.api_max_concurrency == 2
    assert settings.keyword_scan_limit == 2000
    assert settings.top_k == 5
    assert settings.vector_weight == 0.6
    assert settings.keyword_weight == 0.4
    assert settings.candidate_k == 20
    assert settings.context_max_chars == 4000
    assert settings.llm_temperature == 0.1
    assert settings.llm_timeout_s == 60


def test_vlm_settings_defaults() -> None:
    settings = Settings(_env_file=None)

    assert settings.vlm_enabled is False
    assert settings.vlm_model == "qwen-vl-max"
    assert settings.vlm_cache_dir == ".cache/edurage/vlm"
    assert settings.vlm_figure_min_image_ratio == 0.35
    assert settings.vlm_figure_max_text_chars == 600
    assert settings.vlm_max_images_per_page == 2
