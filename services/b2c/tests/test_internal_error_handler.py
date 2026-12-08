"""Flat INTERNAL_ERROR 500 for unexpected exceptions."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import catalog
from app.db import get_db
from app.main import app


def test_unhandled_exception_returns_flat_internal_error(db_session, b2b_client, monkeypatch):
    from app.cancel_worker import stop_cancel_worker
    from app.config import settings

    monkeypatch.setattr(settings, "cancel_worker_enabled", False)
    stop_cancel_worker()

    def boom(*_a, **_k):
        raise RuntimeError("unexpected boom")

    monkeypatch.setattr(catalog, "list_catalog_products", boom)

    def _override():
        yield db_session

    app.dependency_overrides[get_db] = _override
    try:
        with TestClient(app, raise_server_exceptions=False) as c:
            response = c.get("/api/v1/products")
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 500
    assert response.json() == {"code": "INTERNAL_ERROR", "message": "Internal server error"}
