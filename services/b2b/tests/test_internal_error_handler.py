"""Flat INTERNAL_ERROR 500 for unexpected exceptions."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import services
from app.db import get_db
from app.main import app


def test_unhandled_exception_returns_flat_internal_error(db_session, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("unexpected boom")

    monkeypatch.setattr(services, "list_public_products", boom)

    def _override():
        yield db_session

    app.dependency_overrides[get_db] = _override
    try:
        with TestClient(app, raise_server_exceptions=False) as c:
            response = c.get("/api/v1/public/products", headers={"X-Service-Key": "b2c-service-key"})
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 500
    assert response.json() == {"code": "INTERNAL_ERROR", "message": "Internal server error"}
