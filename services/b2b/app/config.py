from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "sqlite+pysqlite:////tmp/neomarket_b2b.db"
    jwt_secret: str = "dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    service_keys: dict[str, str] = {
        "moderation": "moderation-service-key",
        "b2c": "b2c-service-key",
    }
    # Empty base URL disables outbound delivery: events stay pending in the outbox.
    moderation_base_url: str = ""
    moderation_service_key: str = "dev-service-key"
    moderation_timeout_seconds: float = 3.0
    # Empty base URL disables delivery to B2C: events stay pending in the outbox.
    b2c_base_url: str = ""
    b2c_service_key: str = "dev-service-key"
    b2c_timeout_seconds: float = 3.0
    reserve_idempotency_ttl_seconds: int = 3600
    # Idempotency window for moderation_event keys (arbiter: 86400s).
    moderation_event_idempotency_ttl_seconds: int = 86400
    # Background outbox relay: redelivers pending events after Moderation/B2C recover
    # without requiring another seller action. <=0 disables the thread (tests can call relay_once).
    outbox_relay_interval_seconds: float = 2.0


settings = Settings()
