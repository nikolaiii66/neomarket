from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base, get_db
from app.main import app
from app.models import seed_blocking_reasons


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(bind=engine)
    session = TestingSession()
    seed_blocking_reasons(session)
    try:
        yield session
    finally:
        session.close()


class B2BRecipient:
    """Stands in for B2B's POST /api/v1/moderation/events: records calls, can be told to fail."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.status_code = 200
        self.response_json: dict | None = None
        self.error: Exception | None = None

    def post(self, url, json=None, headers=None, timeout=None, **_kwargs):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        if self.error is not None:
            raise self.error

        body = self.response_json
        status = self.status_code

        class Response:
            status_code = status
            request = None
            content = b"{}" if body is not None else b""

            def json(self):
                return body if body is not None else {}

        return Response()


@pytest.fixture()
def b2b_recipient(monkeypatch):
    recipient = B2BRecipient()
    monkeypatch.setattr("app.services.httpx.post", recipient.post)
    return recipient


@pytest.fixture()
def client(db_session, b2b_recipient):
    def _override():
        yield db_session

    app.dependency_overrides[get_db] = _override
    original_b2b_url = settings.b2b_base_url
    original_service_key = settings.service_key
    original_b2b_key = settings.b2b_service_key
    settings.b2b_base_url = "http://b2b.test"
    settings.service_key = "dev-service-key"
    settings.b2b_service_key = "dev-mod-to-b2b-key"
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    settings.b2b_base_url = original_b2b_url
    settings.service_key = original_service_key
    settings.b2b_service_key = original_b2b_key


@pytest.fixture()
def concurrent_env(tmp_path, b2b_recipient):
    """File-backed DB with one session per request, so parallel requests really contend like in production."""
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path}/mod.db",
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(bind=engine)
    with Session() as seed:
        seed_blocking_reasons(seed)

    def _override():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override
    original = settings.b2b_base_url
    settings.b2b_base_url = "http://b2b.test"
    with TestClient(app) as c:
        yield c, Session, b2b_recipient
    app.dependency_overrides.clear()
    settings.b2b_base_url = original
