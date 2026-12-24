"""E2E ORD-01 on live B2B + B2C: a PAID order is backed by exactly its positions in the warehouse.

Every case starts the same way: B2B reserves, B2C never gets the answer, the buyer retries with the same
Idempotency-Key. Between the two attempts the background release runs over a faulty network, or the
warehouse forgets the reserve key (TTL). Each test checks the order status AND the warehouse hold.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import uuid

import httpx
import pytest

from conftest import ROOT
from test_cart_out_of_stock import _moderated_sku
from test_order_cancel_b2b import _b2b_reserved, _seed_buyer

UNRESERVE = "/api/v1/inventory/unreserve"
RESERVE = "/api/v1/inventory/reserve"
QTY = 2

_WORKER = """
from app.db import SessionLocal
from app.b2b_client import get_b2b_client
from app.services import process_pending_reserve_releases
with SessionLocal() as db:
    print(len(process_pending_reserve_releases(db, get_b2b_client())))
"""


def _run_release_worker(stack) -> int:
    with sqlite3.connect(stack["b2c_db"]) as conn:
        conn.execute("UPDATE pending_reserve_releases SET release_after = '2000-01-01 00:00:00.000000'")
    done = subprocess.run(
        [sys.executable, "-c", _WORKER],
        cwd=ROOT / "services" / "b2c",
        env={**os.environ, **stack["b2c_env"]},
        check=True,
        capture_output=True,
        text=True,
    )
    return int(done.stdout.strip().splitlines()[-1])


@pytest.fixture()
def attempt(stack):
    """A checkout whose reserve was applied by B2B but never answered: 503, hold = QTY, no order."""
    _, sku_id = _moderated_sku(stack, stock=9)
    buyer, address_id, method_id = _seed_buyer(stack)
    added = httpx.post(stack["b2c"] + "/api/v1/cart/items", headers=buyer, json={"sku_id": sku_id, "quantity": QTY})
    assert added.status_code == 200, added.text
    key = str(uuid.uuid4())

    def checkout() -> httpx.Response:
        return httpx.post(
            stack["b2c"] + "/api/v1/orders",
            headers={**buyer, "Idempotency-Key": key},
            json={"address_id": address_id, "payment_method_id": method_id},
            timeout=20,
        )

    stack["b2c_to_b2b"].lose_answer(RESERVE)
    assert checkout().status_code == 503
    assert _b2b_reserved(stack, sku_id) == QTY
    return sku_id, checkout


def _assert_paid_with_exact_hold(stack, sku_id: str, response: httpx.Response) -> None:
    assert response.status_code == 201, response.text
    order = response.json()
    with sqlite3.connect(stack["b2c_db"]) as conn:
        assert conn.execute("SELECT status FROM orders WHERE id = ?", (order["id"],)).fetchone() == ("PAID",)
    assert [(i["sku_id"], i["quantity"]) for i in order["items"]] == [(sku_id, QTY)]
    assert _b2b_reserved(stack, sku_id) == QTY


def test_late_release_does_not_touch_hold_of_paid_order(stack, attempt):
    sku_id, checkout = attempt
    link = stack["b2c_to_b2b"]
    link.hold_back(UNRESERVE)
    assert _run_release_worker(stack) == 0  # the release was sent, but B2B has not seen it yet
    assert len(link.held) == 1

    paid = checkout()
    _assert_paid_with_exact_hold(stack, sku_id, paid)
    link.deliver_held()  # only now does the old release arrive
    _assert_paid_with_exact_hold(stack, sku_id, paid)


def test_lost_answer_after_release_takes_new_hold_before_paid(stack, attempt):
    sku_id, checkout = attempt
    link = stack["b2c_to_b2b"]
    link.lose_answer(UNRESERVE)
    assert _run_release_worker(stack) == 0
    assert link.all_faults_happened()
    assert _b2b_reserved(stack, sku_id) == 0  # released in B2B, B2C does not know

    paid = checkout()
    _assert_paid_with_exact_hold(stack, sku_id, paid)
    _run_release_worker(stack)
    _assert_paid_with_exact_hold(stack, sku_id, paid)


def test_retry_after_warehouse_key_ttl_leaves_single_hold(stack, attempt):
    sku_id, checkout = attempt
    with sqlite3.connect(stack["b2b_db"]) as conn:
        aged = conn.execute(
            "UPDATE idempotency_records SET created_at = '2020-01-01 00:00:00.000000' WHERE scope = 'reserve'"
        )
        assert aged.rowcount >= 1
    _assert_paid_with_exact_hold(stack, sku_id, checkout())
