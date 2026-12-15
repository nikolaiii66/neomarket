"""E2E ORD-03 on live B2B + B2C: cancel finishes only when B2B holds nothing for the order.

B2B journals every applied unreserve by its body and answers an identical body with the saved 200
(idempotency by order_id). Here part of the hold is released before the cancel, and the remaining part
equals that earlier release — the case where a re-sent body would only get the old confirmation back.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from jose import jwt

from conftest import JWT_SECRET, ROOT
from test_cart_out_of_stock import _moderated_sku

B2B_SERVICE = {"X-Service-Key": "b2c-service-key"}

_SEED_BUYER = """
import sys
from app.db import SessionLocal
from app.models import Address, Buyer, PaymentMethod
buyer_id, address_id, method_id = sys.argv[1:4]
with SessionLocal() as db:
    db.add(Buyer(id=buyer_id, email=f"e2e-{buyer_id[:8]}@example.com", first_name="E2E"))
    db.add(Address(id=address_id, buyer_id=buyer_id, country="RU", city="Ekaterinburg", street="Mira", building="19"))
    db.add(PaymentMethod(id=method_id, buyer_id=buyer_id, type="CARD", card_last4="4242", card_brand="VISA", is_default=True))
    db.commit()
"""


def _seed_buyer(stack) -> tuple[dict[str, str], str, str]:
    buyer_id, address_id, method_id = (str(uuid.uuid4()) for _ in range(3))
    subprocess.run(
        [sys.executable, "-c", _SEED_BUYER, buyer_id, address_id, method_id],
        cwd=ROOT / "services" / "b2c",
        env={"DATABASE_URL": f"sqlite+pysqlite:///{stack['b2c_db']}", "PATH": ""},
        check=True,
    )
    token = jwt.encode(
        {"sub": buyer_id, "role": "buyer", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        JWT_SECRET,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}, address_id, method_id


def _b2b_reserved(stack, sku_id: str) -> int:
    with sqlite3.connect(stack["b2b_db"]) as conn:
        return int(conn.execute("SELECT reserved_quantity FROM skus WHERE id = ?", (sku_id,)).fetchone()[0])


def _unreserve(stack, order_id: str, items: list[tuple[str, int]]) -> httpx.Response:
    return httpx.post(
        stack["b2b"] + "/api/v1/inventory/unreserve",
        headers=B2B_SERVICE,
        json={"order_id": order_id, "items": [{"sku_id": s, "quantity": q} for s, q in items]},
    )


def test_cancel_releases_remainder_equal_to_earlier_release_saved_by_b2b(stack):
    _, sku_a = _moderated_sku(stack, stock=5)
    _, sku_b = _moderated_sku(stack, stock=5)
    buyer, address_id, method_id = _seed_buyer(stack)
    for sku_id, qty in ((sku_a, 1), (sku_b, 2)):
        added = httpx.post(stack["b2c"] + "/api/v1/cart/items", headers=buyer, json={"sku_id": sku_id, "quantity": qty})
        assert added.status_code == 200, added.text
    created = httpx.post(
        stack["b2c"] + "/api/v1/orders",
        headers={**buyer, "Idempotency-Key": str(uuid.uuid4())},
        json={"address_id": address_id, "payment_method_id": method_id},
    )
    assert created.status_code == 201, created.text
    order = created.json()
    assert order["status"] == "PAID"
    assert (_b2b_reserved(stack, sku_a), _b2b_reserved(stack, sku_b)) == (1, 2)

    # Part of the hold is released before the cancel: A fully, B by one unit. B2B saves both results.
    assert _unreserve(stack, order["id"], [(sku_a, 1)]).status_code == 200
    earlier_b = _unreserve(stack, order["id"], [(sku_b, 1)])
    assert earlier_b.status_code == 200
    assert (_b2b_reserved(stack, sku_a), _b2b_reserved(stack, sku_b)) == (0, 1)
    # Released == still held for B: the same body is a replay for B2B and frees nothing.
    replay = _unreserve(stack, order["id"], [(sku_b, 1)])
    assert replay.status_code == 200 and replay.json() == earlier_b.json()
    assert _b2b_reserved(stack, sku_b) == 1

    cancelled = httpx.post(stack["b2c"] + f"/api/v1/orders/{order['id']}/cancel", headers=buyer)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "CANCELLED"
    # CANCELLED is written only after B2B holds nothing for the order.
    assert (_b2b_reserved(stack, sku_a), _b2b_reserved(stack, sku_b)) == (0, 0)

    # A repeated cancel neither re-releases nor changes the outcome.
    again = httpx.post(stack["b2c"] + f"/api/v1/orders/{order['id']}/cancel", headers=buyer)
    assert again.status_code == 409
    assert (_b2b_reserved(stack, sku_a), _b2b_reserved(stack, sku_b)) == (0, 0)
