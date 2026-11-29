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


settings = Settings()
