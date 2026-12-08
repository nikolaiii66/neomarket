"""B2C ingest for B2B outbox events (SKU_OUT_OF_STOCK, PRODUCT_BLOCKED, …)."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import CartItem, IncomingB2BEvent, Product, SKU


SERVICE_HEADERS = {"X-Service-Key": "dev-service-key"}


def _event(event_type: str, payload: dict, *, key: str | None = None) -> dict:
    return {
        "event_type": event_type,
        "idempotency_key": key or str(uuid4()),
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "payload": payload,
    }


@pytest.fixture(autouse=True)
def _service_key(monkeypatch):
    monkeypatch.setattr(settings, "service_key", "dev-service-key")


def test_sku_out_of_stock_zeros_local_quantity_and_keeps_cart(
    client, db_session, cart_with_item, auth_headers
):
    """SKU_OUT_OF_STOCK zeros stock but keeps the cart line (shown as out of stock)."""
    sku = cart_with_item["sku"]
    assert sku.active_quantity > 0
    assert db_session.scalar(select(CartItem).where(CartItem.sku_id == sku.id)) is not None

    response = client.post(
        "/api/v1/b2b/events",
        headers=SERVICE_HEADERS,
        json=_event(
            "SKU_OUT_OF_STOCK",
            {"sku_id": sku.id, "product_id": sku.product_id, "available_quantity": 0},
        ),
    )
    assert response.status_code == 202
    assert response.json()["status"] == "accepted"
    db_session.expire_all()
    assert db_session.get(SKU, sku.id).active_quantity == 0
    assert db_session.scalar(select(CartItem).where(CartItem.sku_id == sku.id)) is not None


@pytest.mark.parametrize(
    "event_type,expected_status",
    [
        ("PRODUCT_BLOCKED", "BLOCKED"),
        ("PRODUCT_HARD_BLOCKED", "HARD_BLOCKED"),
    ],
)
def test_soft_and_hard_block_remove_in_stock_cart_lines(
    client, db_session, cart_with_item, event_type, expected_status
):
    """Real B2C ingest: soft/hard block clears in-stock cart lines (not a stub 200)."""
    product = cart_with_item["product"]
    sku = cart_with_item["sku"]
    assert sku.active_quantity > 0
    assert db_session.scalar(select(CartItem).where(CartItem.sku_id == sku.id)) is not None

    response = client.post(
        "/api/v1/b2b/events",
        headers=SERVICE_HEADERS,
        json=_event(event_type, {"product_id": product.id, "reason": "policy"}),
    )
    assert response.status_code == 202
    assert response.json()["status"] == "accepted"
    db_session.expire_all()
    assert db_session.get(Product, product.id).status == expected_status
    assert db_session.scalar(select(CartItem).where(CartItem.sku_id == sku.id)) is None


def test_product_hard_blocked_and_deleted(client, db_session, seeded_catalog):
    product = seeded_catalog["products"][0]

    hard = client.post(
        "/api/v1/b2b/events",
        headers=SERVICE_HEADERS,
        json=_event("PRODUCT_HARD_BLOCKED", {"product_id": product.id}),
    )
    assert hard.status_code == 202
    db_session.expire_all()
    assert db_session.get(Product, product.id).status == "HARD_BLOCKED"

    deleted = client.post(
        "/api/v1/b2b/events",
        headers=SERVICE_HEADERS,
        json=_event("PRODUCT_DELETED", {"product_id": product.id}),
    )
    assert deleted.status_code == 202
    db_session.expire_all()
    assert db_session.get(Product, product.id).deleted is True


def test_duplicate_idempotency_key_returns_409(client, seeded_catalog):
    sku = seeded_catalog["skus"][0]
    key = str(uuid4())
    body = _event(
        "SKU_OUT_OF_STOCK",
        {"sku_id": sku.id, "product_id": sku.product_id, "available_quantity": 0},
        key=key,
    )
    assert client.post("/api/v1/b2b/events", headers=SERVICE_HEADERS, json=body).status_code == 202
    again = client.post("/api/v1/b2b/events", headers=SERVICE_HEADERS, json=body)
    assert again.status_code == 409
    assert again.json()["code"] == "DUPLICATE_EVENT"


def test_missing_service_key_returns_401(client, seeded_catalog):
    sku = seeded_catalog["skus"][0]
    response = client.post(
        "/api/v1/b2b/events",
        json=_event(
            "SKU_OUT_OF_STOCK",
            {"sku_id": sku.id, "product_id": sku.product_id, "available_quantity": 0},
        ),
    )
    assert response.status_code == 401


def test_unknown_sku_still_accepted_for_delivery(client, db_session):
    """B2B may notify about a SKU B2C has not mirrored yet — accept so outbox can clear."""
    body = _event(
        "SKU_OUT_OF_STOCK",
        {"sku_id": str(uuid4()), "product_id": str(uuid4()), "available_quantity": 0},
    )
    response = client.post("/api/v1/b2b/events", headers=SERVICE_HEADERS, json=body)
    assert response.status_code == 202
    row = db_session.scalar(
        select(IncomingB2BEvent).where(IncomingB2BEvent.idempotency_key == body["idempotency_key"])
    )
    assert row is not None
    assert row.event_type == "SKU_OUT_OF_STOCK"


def test_concurrent_duplicate_event_returns_409_not_integrity_error(
    client, seeded_catalog, monkeypatch
):
    """Two deliveries with the same key: second must be 409 DUPLICATE_EVENT (arbiter B2B-08)."""
    from sqlalchemy.orm import Session

    sku = seeded_catalog["skus"][0]
    key = str(uuid4())
    body = _event(
        "SKU_OUT_OF_STOCK",
        {"sku_id": sku.id, "product_id": sku.product_id, "available_quantity": 0},
        key=key,
    )
    assert client.post("/api/v1/b2b/events", headers=SERVICE_HEADERS, json=body).status_code == 202

    real_scalar = Session.scalar
    calls = {"n": 0}

    def blind_first_lookup(self, statement, *args, **kwargs):
        # First lookup in handle_b2b_event is the idempotency pre-check — pretend we saw nothing.
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return real_scalar(self, statement, *args, **kwargs)

    monkeypatch.setattr(Session, "scalar", blind_first_lookup)
    again = client.post("/api/v1/b2b/events", headers=SERVICE_HEADERS, json=body)
    assert again.status_code == 409, again.text
    assert again.json()["code"] == "DUPLICATE_EVENT"
    assert "IntegrityError" not in again.text

@pytest.mark.parametrize(
    "occurred_at",
    [
        "2024-01-01T12:00Z",  # no seconds
        "2024-01-01T12:00:00",  # no tz
        "2024-13-01T12:00:00Z",  # month 13
        "2024-01-01T25:00:00Z",  # hour 25
        "2024-01-01",
        1700000000,
    ],
)
def test_occurred_at_invalid_rfc3339_returns_400(client, seeded_catalog, occurred_at):
    """Regex + fromisoformat + tz: month 13 / hour 25 / no seconds → 400."""
    sku = seeded_catalog["skus"][0]
    body = _event(
        "SKU_OUT_OF_STOCK",
        {"sku_id": sku.id, "product_id": sku.product_id, "available_quantity": 0},
    )
    body["occurred_at"] = occurred_at
    response = client.post("/api/v1/b2b/events", headers=SERVICE_HEADERS, json=body)
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_REQUEST"
