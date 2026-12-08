from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "sqlite+pysqlite:////tmp/neomarket_b2c.db"
    jwt_secret: str = "dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    # Inbound X-Service-Key for B2B → B2C events (POST /api/v1/b2b/events).
    service_key: str = "dev-service-key"
    b2b_base_url: str = "http://localhost:8001"
    b2b_service_key: str = "b2c-service-key"
    b2b_timeout_seconds: float = 3.0
    # Prefix for relative B2B media paths (/s3/…) on the storefront card.
    b2b_public_media_base_url: str = ""
    # CANCEL_PENDING unreserve worker (disable in tests via CANCEL_WORKER_ENABLED=false).
    cancel_worker_enabled: bool = True
    cancel_worker_interval_seconds: float = 2.0
    cancel_retry_base_seconds: float = 2.0
    cancel_retry_max_seconds: float = 60.0
    # Grace before worker releases a pending reserve (crashed checkout).
    # Must exceed worst-case checkout wall time: several B2B round-trips
    # (enrich + ensure + reserve [+ RESERVE_RELEASED retry]) each up to b2b_timeout_seconds.
    # Default 60s ≫ 3s × ~6 calls; override via PENDING_RESERVE_GRACE_SECONDS.
    pending_reserve_grace_seconds: float = 60.0


settings = Settings()
