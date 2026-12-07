"""E2E CART-03: B2B SKU_OUT_OF_STOCK outbox → B2C cart line stays → PATCH qty 409."""

from __future__ import annotations

import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from jose import jwt

JWT_SECRET = "dev-secret-change-me"


def _seller_headers(seller_id: str) -> dict[str, str]:
    token = jwt.encode(
        {"sub": seller_id, "role": "seller", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        JWT_SECRET,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


def _claim(stack, moderator: str) -> dict:
    response = httpx.post(
        stack["moderation"] + "/api/v1/queue/claim",
        headers={"X-Moderator-Id": moderator},
        json={},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _moderated_sku(stack, *, stock: int = 1) -> tuple[str, str]:
    """Create + approve a product; return (product_id, sku_id)."""
    seller, moderator = str(uuid.uuid4()), str(uuid.uuid4())
    headers = _seller_headers(seller)
    category_id = str(uuid.uuid4())
    with sqlite3.connect(stack["b2b_db"]) as conn:
        conn.execute("INSERT INTO categories (id, name) VALUES (?, ?)", (category_id, "E2E cart"))
    product = httpx.post(
        stack["b2b"] + "/api/v1/products",
        headers=headers,
        json={
            "title": f"Cart OOS {uuid.uuid4().hex[:6]}",
            "description": "Desc",
            "category_id": category_id,
            "images": [{"url": "/s3/p.jpg", "ordering": 0}],
        },
    )
    assert product.status_code == 201, product.text
    product_id = product.json()["id"]
    sku = httpx.post(
        stack["b2b"] + "/api/v1/skus",
        headers=headers,
        json={
            "product_id": product_id,
            "name": "Std",
            "price": 5000,
            "cost_price": 3000,
            "stock_quantity": stock,
            "images": [{"url": "/s3/s.jpg", "ordering": 0}],
        },
    )
    assert sku.status_code == 201, sku.text
    sku_id = sku.json()["id"]
    ticket = _claim(stack, moderator)
    assert ticket["product_id"] == product_id
    approved = httpx.post(
        stack["moderation"] + f"/api/v1/tickets/{ticket['id']}/approve",
        headers={"X-Moderator-Id": moderator},
        json={"comment": "ok"},
    )
    assert approved.status_code == 200, approved.text
    return product_id, sku_id


def test_b2b_out_of_stock_event_reaches_cart_and_patch_qty_409(stack):
    """Cart line → B2B reserve exhausts stock → outbox SKU_OUT_OF_STOCK → GET cart → PATCH 409."""
    product_id, sku_id = _moderated_sku(stack, stock=1)
    session = str(uuid.uuid4())
    session_headers = {"X-Session-Id": session}

    added = httpx.post(
        stack["b2c"] + "/api/v1/cart/items",
        headers=session_headers,
        json={"sku_id": sku_id, "quantity": 1},
    )
    assert added.status_code == 200, added.text

    before = httpx.get(stack["b2c"] + "/api/v1/cart", headers=session_headers)
    assert before.status_code == 200
    assert before.json()["items"][0]["is_available"] is True

    # Another order reserves the last unit — B2B emits SKU_OUT_OF_STOCK via outbox to B2C.
    reserved = httpx.post(
        stack["b2b"] + "/api/v1/inventory/reserve",
        headers={"X-Service-Key": "b2c-service-key"},
        json={
            "idempotency_key": str(uuid.uuid4()),
            "order_id": str(uuid.uuid4()),
            "items": [{"sku_id": sku_id, "quantity": 1}],
        },
    )
    assert reserved.status_code == 200, reserved.text
    assert reserved.json().get("status") == "RESERVED"

    # Prove the outbox event landed in B2C (not just live B2B stock on GET cart).
    deadline = time.time() + 20
    event_seen = False
    while time.time() < deadline:
        with sqlite3.connect(stack["b2c_db"]) as conn:
            row = conn.execute(
                "SELECT event_type, sku_id FROM incoming_b2b_events WHERE sku_id = ? AND event_type = ?",
                (sku_id, "SKU_OUT_OF_STOCK"),
            ).fetchone()
            local_qty = conn.execute(
                "SELECT active_quantity FROM skus WHERE id = ?", (sku_id,)
            ).fetchone()
        if row is not None and local_qty is not None and int(local_qty[0]) == 0:
            event_seen = True
            break
        time.sleep(0.3)
    assert event_seen, "B2C must accept SKU_OUT_OF_STOCK via outbox before cart assertions"

    cart = httpx.get(stack["b2c"] + "/api/v1/cart", headers=session_headers)
    assert cart.status_code == 200, cart.text
    items = cart.json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["sku_id"] == sku_id
    assert item["is_available"] is False
    assert item["unavailable_reason"] == "OUT_OF_STOCK"
    assert item["unavailable_message"] == "Нет в наличии"
    assert item["available_quantity"] == 0

    patch = httpx.patch(
        stack["b2c"] + f"/api/v1/cart/items/{sku_id}",
        headers=session_headers,
        json={"quantity": 1},
    )
    assert patch.status_code == 409, patch.text
    body = patch.json()
    assert body["code"] == "INSUFFICIENT_STOCK"
    assert "message" in body
    assert "detail" not in body

    # Line still present after the failed PATCH.
    again = httpx.get(stack["b2c"] + "/api/v1/cart", headers=session_headers).json()
    assert len(again["items"]) == 1
    assert again["items"][0]["sku_id"] == sku_id
    assert product_id  # used above; keep for clarity that card was approved
