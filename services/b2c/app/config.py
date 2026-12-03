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


settings = Settings()
