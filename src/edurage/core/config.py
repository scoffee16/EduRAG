from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from ``EDURAGE_*`` environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="EDURAGE_",
        env_file=".env",
        case_sensitive=False,
        env_nested_delimiter="__",
        extra="ignore",
    )

    env: str = "dev"
    log_level: str = "INFO"
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    llm_provider: str = "deepseek"
    llm_api_key: str = "replace-with-your-deepseek-api-key"
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-chat"
    embedding_provider: str = "dashscope"
    embedding_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    embedding_api_key: str = "replace-with-your-dashscope-api-key"
    embedding_model: str = "text-embedding-v3"
    vector_store: str = "qdrant"
    qdrant_url: str = "http://qdrant:6333"
    qdrant_api_key: str = ""
    postgres_dsn: str = "postgresql+psycopg://edurage:edurage@postgres:5432/edurage"
    minio_endpoint: str = "minio:9000"
    minio_bucket: str = "edurage-docs"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    allow_cloud_upload: bool = False
    embedding_dim: int = 1024
    embedding_batch_size: int = 10
    qdrant_collection: str = "edurage_chunks"
    chunk_size: int = 500
    chunk_overlap: int = 80
    upload_max_mb: int = 20
    api_rate_limit_per_minute: int = 60
    api_max_concurrency: int = 2
    keyword_scan_limit: int = 2000
    top_k: int = 5
    vector_weight: float = 0.6
    keyword_weight: float = 0.4
    candidate_k: int = 20
    context_max_chars: int = 4000
    llm_temperature: float = 0.1
    llm_timeout_s: int = 60
    ocr_enabled: bool = False
    ocr_engine: str = "tesseract"
    ocr_tesseract_cmd: str = "tesseract"
    ocr_dpi: int = 180
    ocr_min_text_chars: int = 80
    ocr_min_image_ratio: float = 0.35
    ocr_language: str = "chi_sim+eng"

    # Multimodal figure understanding (VLM) for image-heavy pages.
    vlm_enabled: bool = False
    vlm_api_key: str = "replace-with-your-vlm-api-key"
    vlm_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    vlm_model: str = "qwen-vl-max"
    vlm_timeout_s: int = 60
    vlm_cache_dir: str = ".cache/edurage/vlm"
    vlm_figure_min_image_ratio: float = 0.35
    vlm_figure_max_text_chars: int = 600
    vlm_max_images_per_page: int = 2

    # BM25 sparse recall (bm25s + jieba) with bounded per-course LRU cache.
    bm25_enabled: bool = True
    bm25_top_k: int = 10
    bm25_max_cached_courses: int = 16

    # Cloud reranking via DashScope compatible reranks API (qwen3-rerank).
    rerank_enabled: bool = False
    rerank_api_key: str = "replace-with-your-dashscope-api-key"
    rerank_base_url: str = "https://dashscope.aliyuncs.com/compatible-api/v1/reranks"
    rerank_model: str = "qwen3-rerank"
    rerank_top_n: int = 10
    rerank_timeout_s: float = 10.0

    # PostgreSQL-backed query cache and lightweight follow-up query rewriting.
    query_cache_enabled: bool = True
    query_rewrite_enabled: bool = True
    query_rewrite_timeout_s: float = 8.0

    # Storage decoupling (local | oss | minio).
    storage_backend: str = "minio"
    local_storage_dir: str = ".data/storage"
    oss_endpoint: str = "oss-ap-northeast-1.aliyuncs.com"
    oss_bucket: str = "edurage-docs"
    oss_access_key_id: str = ""
    oss_access_key_secret: str = ""
    oss_region: str = "oss-ap-northeast-1"
    oss_prefix: str = "edurage/"
    oss_virtual_host: bool = True

    # Async ingest job queue and OCR page limit.
    ingest_queue_enabled: bool = False
    ocr_max_pages: int = 30
    worker_poll_interval_s: float = 2.0
    worker_stale_seconds: int = 600

    # Auth, proxy-aware IP rate limiting, and persistent daily budget guardrails.
    auth_required: bool = False
    jwt_secret: str = "replace-with-random-jwt-secret"
    jwt_expire_minutes: int = 720
    admin_username: str = "admin"
    admin_password: str = "replace-with-admin-password"
    auth_login_rate_limit_per_minute: int = 10
    trust_proxy_headers: bool = False
    rate_limit_max_ips: int = 10000
    daily_request_limit: int = 500
    daily_token_budget: int = 500000
    cors_origins: str = ""
    showcase_prompts_json: str = ""


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide immutable settings instance."""

    return Settings()
