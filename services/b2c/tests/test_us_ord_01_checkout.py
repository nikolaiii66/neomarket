"""US-ORD-01: checkout — fixed prices, all-or-nothing reserve, idempotency."""

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import httpx
import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import selectinload, sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_access_token
from app.b2b_client import B2BClient, set_b2b_client
from app.config import settings
from app.db import Base, ensure_columns
from app.models import Address, Buyer, CartItem, Order, OrderItem, PendingReserveRelease
from app.schemas import AddressResponse
from app.services import _b2b_idempotency_key, _request_hash


@pytest.fixture()
def db_session(tmp_path):
    """File SQLite — concurrency/lock bugs are invisible on StaticPool in-memory DBs."""
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path}/ord01.db",
        connect_args={"check_same_thread": False},
    )
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(bind=engine)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def checkout(client, headers, address, payment_method, key=None, **extra):
    body = {"address_id": address.id, "payment_method_id": payment_method.id, **extra}
    return client.post(
        "/api/v1/orders",
        headers={**headers, "Idempotency-Key": key or str(uuid.uuid4())},
        json=body,
    )


def snapshot_of(cart_with_item, **overrides):
    line = {
        "sku_id": cart_with_item["sku"].id,
        "quantity": cart_with_item["item"].quantity,
        "unit_price": cart_with_item["sku"].price,
    }
    return [{**line, **overrides}]


def test_checkout_creates_paid_order_with_fixed_prices(
    client, auth_headers, cart_with_item, address, payment_method, db_session
):
    sku = cart_with_item["sku"]
    product = cart_with_item["product"]
    qty = cart_with_item["item"].quantity
    price_at_checkout = sku.price

    response = client.post(
        "/api/v1/orders",
        headers={**auth_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "address_id": address.id,
            "payment_method_id": payment_method.id,
            "comment": "Test comment",
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "PAID"
    expected_total = qty * price_at_checkout
    assert body["subtotal"] == expected_total
    assert body["delivery_cost"] == 0
    assert body["total"] == expected_total
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["sku_id"] == sku.id
    assert item["unit_price"] == price_at_checkout
    assert item["line_total"] == expected_total
    assert item["product_title"] == product.title
    assert item["sku_name"] == sku.name

    # Price snapshot stays fixed even if seller changes SKU price afterwards.
    sku.price = price_at_checkout + 9999
    db_session.commit()
    from sqlalchemy.orm import selectinload
    from sqlalchemy import select
    from app.models import Order

    order = db_session.scalar(
        select(Order).where(Order.id == body["id"]).options(selectinload(Order.items))
    )
    assert order is not None
    assert order.items[0].unit_price == price_at_checkout
    assert order.items[0].product_title == product.title

    cart = client.get("/api/v1/cart", headers=auth_headers)
    assert cart.json()["items"] == []


def test_partial_reserve_failure_returns_409(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    sku = cart_with_item["sku"]
    # B2B stock is taken by someone else between cart validation and the reserve call.
    b2b_catalog.before_reserve = lambda: b2b_catalog.stock.update({sku.id: 1})
    response = checkout(client, auth_headers, address, payment_method)
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "RESERVE_FAILED"
    assert isinstance(body["details"], dict)  # published Error.details is an object
    failed = body["details"]["failed_items"]
    assert failed == [{"sku_id": sku.id, "reason": "INSUFFICIENT_STOCK", "requested": 2, "available": 1}]
    # Cart must remain (all-or-nothing — no order, no clear).
    cart = client.get("/api/v1/cart", headers=auth_headers)
    assert len(cart.json()["items"]) == 1
    assert db_session.scalars(select(Order)).all() == []


def test_multi_item_reserve_failure_changes_no_stock_and_creates_no_order(
    client, auth_headers, buyer_id, seeded_catalog, address, payment_method, b2b_catalog, db_session
):
    sku1, sku2 = seeded_catalog["skus"]
    db_session.add_all(
        [
            CartItem(user_id=buyer_id, sku_id=sku1.id, quantity=2, unit_price_at_add=sku1.price),
            CartItem(user_id=buyer_id, sku_id=sku2.id, quantity=3, unit_price_at_add=sku2.price),
        ]
    )
    db_session.commit()
    stock_before = (sku1.active_quantity, sku2.active_quantity)
    b2b_catalog.before_reserve = lambda: b2b_catalog.statuses.update({sku2.product_id: "BLOCKED"})

    response = checkout(client, auth_headers, address, payment_method)
    assert response.status_code == 409
    failed = response.json()["details"]["failed_items"]
    assert [f["sku_id"] for f in failed] == [sku2.id]
    assert failed[0]["reason"] == "PRODUCT_BLOCKED"

    db_session.expire_all()
    assert (sku1.active_quantity, sku2.active_quantity) == stock_before
    assert sku1.reserved_quantity == 0 and sku2.reserved_quantity == 0
    assert db_session.scalars(select(Order)).all() == []
    assert len(client.get("/api/v1/cart", headers=auth_headers).json()["items"]) == 2


def test_checkout_reserves_stock_in_b2b_with_order_id_and_key(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    sku = cart_with_item["sku"]
    before = sku.active_quantity
    key = str(uuid.uuid4())
    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert response.status_code == 201
    assert len(b2b_catalog.reserve_calls) == 1  # checking the hold before PAID is a read, not a second reserve
    call = b2b_catalog.reserve_calls[0]
    order_id = response.json()["id"]
    assert call["order_id"] == order_id
    assert call["idempotency_key"] == _b2b_idempotency_key(key, order_id, 0)
    assert call["items"] == [{"sku_id": sku.id, "quantity": 2}]
    db_session.refresh(sku)
    assert sku.active_quantity == before - 2  # B2B stock changed
    assert sku.reserved_quantity == 2


def _http_b2b(monkeypatch, b2b_catalog, reserve):
    """Default B2BClient (real HTTP adapter) whose httpx calls land on the fake B2B or fail like the network."""
    sent = []
    holds: dict[str, list[dict]] = {}

    def fake_get(url, headers=None, timeout=None, params=None):
        assert url.startswith("http://b2b.test/api/v1/inventory/orders/") and url.endswith("/holds"), url
        order_id = url.split("/")[-2]
        return httpx.Response(200, json={"order_id": order_id, "holds": holds.get(order_id, [])})

    monkeypatch.setattr(httpx, "get", fake_get)

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.append({"url": url, "json": json, "headers": headers})
        if url.endswith("/api/v1/public/products/cart-batch") or url.endswith(
            "/api/v1/public/products/batch"
        ):
            return httpx.Response(200, json=b2b_catalog.cart_batch_products(json["product_ids"]))
        if url.endswith("/api/v1/inventory/reserve"):
            response = reserve(json)
            if response.status_code == 200:
                holds[json["order_id"]] = [
                    {"reserve_idempotency_key": json["idempotency_key"], "items": json["items"]}
                ]
            return response
        raise AssertionError(url)

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    monkeypatch.setattr(settings, "b2b_service_key", "svc-key")
    set_b2b_client(B2BClient())
    return sent


def test_reserve_call_hits_b2b_inventory_endpoint(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, monkeypatch
):
    sent = _http_b2b(monkeypatch, b2b_catalog, lambda body: httpx.Response(
        200, json={"order_id": body["order_id"], "status": "RESERVED", "reserved_at": "2026-01-01T00:00:00Z"}
    ))
    key = str(uuid.uuid4())
    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert response.status_code == 201
    reserve = next(c for c in sent if c["url"].endswith("/inventory/reserve"))
    assert reserve["url"] == "http://b2b.test/api/v1/inventory/reserve"
    assert reserve["headers"] == {"X-Service-Key": "svc-key"}
    order_id = response.json()["id"]
    assert reserve["json"] == {
        "idempotency_key": _b2b_idempotency_key(key, order_id, 0),
        "order_id": order_id,
        "items": [{"sku_id": cart_with_item["sku"].id, "quantity": 2}],
    }


def test_http_b2b_conflict_body_becomes_reserve_failed(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, monkeypatch
):
    sku = cart_with_item["sku"]
    conflict = {
        "code": "INSUFFICIENT_STOCK",
        "message": "Not enough stock for one or more SKUs",
        "details": {"skus": [{"sku_id": sku.id, "reason": "INSUFFICIENT_STOCK", "requested": 2, "available": 1}]},
    }
    _http_b2b(monkeypatch, b2b_catalog, lambda body: httpx.Response(409, json=conflict))
    response = checkout(client, auth_headers, address, payment_method)
    assert response.status_code == 409
    assert response.json()["code"] == "RESERVE_FAILED"
    assert response.json()["details"]["failed_items"] == conflict["details"]["skus"]


def test_idempotency_returns_existing_order(
    client, auth_headers, cart_with_item, address, payment_method, db_session, buyer_id
):
    key = str(uuid.uuid4())
    payload = {
        "address_id": address.id,
        "payment_method_id": payment_method.id,
        "comment": None,
        "items_snapshot": None,
    }
    first = client.post(
        "/api/v1/orders",
        headers={**auth_headers, "Idempotency-Key": key},
        json=payload,
    )
    assert first.status_code == 201
    order_id = first.json()["id"]

    db_session.add(
        CartItem(
            user_id=buyer_id,
            sku_id=cart_with_item["sku"].id,
            quantity=1,
            unit_price_at_add=cart_with_item["sku"].price,
        )
    )
    db_session.commit()

    second = client.post(
        "/api/v1/orders",
        headers={**auth_headers, "Idempotency-Key": key},
        json=payload,
    )
    assert second.status_code == 201
    assert second.json()["id"] == order_id


@pytest.mark.parametrize("failure", ["connect_error", "timeout", "server_error", "unauthorized"])
def test_b2b_unavailable_returns_503(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, monkeypatch, db_session, failure
):
    """B2B itself fails during reserve (network, timeout, 5xx, bad service key): 503, nothing is created."""

    def reserve(_body):
        if failure == "connect_error":
            raise httpx.ConnectError("b2b is down")
        if failure == "timeout":
            raise httpx.ReadTimeout("b2b is slow")
        return httpx.Response(500 if failure == "server_error" else 401)

    _http_b2b(monkeypatch, b2b_catalog, reserve)
    response = checkout(client, auth_headers, address, payment_method)
    assert response.status_code == 503
    assert response.json()["code"] == "B2B_UNAVAILABLE"
    assert db_session.scalars(select(Order)).all() == []
    assert len(client.get("/api/v1/cart", headers=auth_headers).json()["items"]) == 1


def test_b2b_down_before_reserve_returns_503(client, auth_headers, cart_with_item, address, payment_method, b2b_catalog):
    b2b_catalog.reserve_outage = True
    response = checkout(client, auth_headers, address, payment_method)
    assert response.status_code == 503
    assert response.json()["code"] == "B2B_UNAVAILABLE"


def test_cart_validation_error_returns_422(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """Non-shortage cart problems (e.g. blocked product) stay 422; shortage alone is RESERVE_FAILED."""
    b2b_catalog.statuses[cart_with_item["product"].id] = "BLOCKED"
    response = client.post(
        "/api/v1/orders",
        headers={**auth_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"address_id": address.id, "payment_method_id": payment_method.id},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "CART_INVALID"
    assert body["message"]
    assert "is_valid" in body and "cart" in body and "issues" in body


def test_order_not_authorized_returns_401(client, address, payment_method):
    response = client.post(
        "/api/v1/orders",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={"address_id": address.id, "payment_method_id": payment_method.id},
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: snapshot_of(c, quantity=3),
        lambda c: snapshot_of(c, unit_price=c["sku"].price + 1),
        lambda c: [*snapshot_of(c), {"sku_id": str(uuid.uuid4()), "quantity": 1, "unit_price": 10}],
        lambda c: [{"sku_id": str(uuid.uuid4()), "quantity": 2, "unit_price": c["sku"].price}],
        lambda c: [],
    ],
    ids=["quantity", "price", "extra-line", "different-sku", "empty"],
)
def test_items_snapshot_mismatch_returns_422_before_reserve(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, mutate
):
    response = checkout(
        client, auth_headers, address, payment_method, items_snapshot=mutate(cart_with_item)
    )
    assert response.status_code == 422
    body = response.json()
    assert body["is_valid"] is False
    assert body["code"] == "CART_SNAPSHOT_MISMATCH"
    assert body["cart"]["items"][0]["sku_id"] == cart_with_item["sku"].id
    assert body["details"]["mismatches"]
    assert b2b_catalog.reserve_calls == []  # nothing reserved
    assert db_session.scalars(select(Order)).all() == []
    assert len(client.get("/api/v1/cart", headers=auth_headers).json()["items"]) == 1


def test_items_snapshot_with_stale_price_reports_price_changed(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog
):
    sku = cart_with_item["sku"]
    stale = snapshot_of(cart_with_item)  # the client saw the old price
    b2b_catalog.prices[sku.id] = sku.price + 500  # B2B price moved since
    response = checkout(client, auth_headers, address, payment_method, items_snapshot=stale)
    assert response.status_code == 422
    issue = next(i for i in response.json()["issues"] if i["type"] == "PRICE_CHANGED")
    assert issue["old_value"] == sku.price + 500 or issue["new_value"] == sku.price + 500


def test_matching_items_snapshot_creates_the_order(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog
):
    response = checkout(
        client, auth_headers, address, payment_method, items_snapshot=snapshot_of(cart_with_item)
    )
    assert response.status_code == 201
    assert len(b2b_catalog.reserve_calls) == 1


@pytest.mark.parametrize("status", ["CREATED", "ON_MODERATION", "BLOCKED", "HARD_BLOCKED"])
def test_checkout_requires_moderated_products(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, status
):
    product = cart_with_item["product"]
    b2b_catalog.expose_hidden = True  # B2B even returns the card, with enough stock
    b2b_catalog.statuses[product.id] = status
    response = checkout(client, auth_headers, address, payment_method)
    assert response.status_code == 422
    body = response.json()
    assert body["is_valid"] is False and body["issues"]
    assert b2b_catalog.reserve_calls == []
    assert db_session.scalars(select(Order)).all() == []


def test_checkout_rejects_product_that_went_back_to_moderation_and_is_hidden_by_b2b(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    cart_with_item["product"].status = "ON_MODERATION"  # B2B hides it, local mirror hint says why
    db_session.commit()
    response = checkout(client, auth_headers, address, payment_method)
    assert response.status_code == 422
    assert b2b_catalog.reserve_calls == []


def test_replay_by_another_buyer_does_not_return_the_order(
    client, auth_headers, cart_with_item, address, payment_method, db_session
):
    key = str(uuid.uuid4())
    first = checkout(client, auth_headers, address, payment_method, key=key)
    assert first.status_code == 201

    other_id = str(uuid.uuid4())
    db_session.add(Buyer(id=other_id, email=f"{other_id[:8]}@example.com", first_name="Other"))
    db_session.commit()
    other_headers = {"Authorization": f"Bearer {create_access_token(other_id)}"}
    stolen = checkout(client, other_headers, address, payment_method, key=key)
    assert stolen.status_code == 409
    body = stolen.json()
    assert body["code"] == "IDEMPOTENCY_CONFLICT"
    assert first.json()["id"] not in str(body) and "items" not in body

    again = checkout(client, auth_headers, address, payment_method, key=key)
    assert again.status_code == 201 and again.json()["id"] == first.json()["id"]


def test_replay_with_different_body_is_idempotency_conflict(
    client, auth_headers, cart_with_item, address, payment_method
):
    key = str(uuid.uuid4())
    assert checkout(client, auth_headers, address, payment_method, key=key).status_code == 201
    other = checkout(client, auth_headers, address, payment_method, key=key, comment="changed")
    assert other.status_code == 409
    assert other.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_concurrent_replay_returns_the_order_created_by_the_winner(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, buyer_id
):
    """The unique key rejects our insert because a parallel request committed first: return its order."""
    key = str(uuid.uuid4())
    body = {"address_id": address.id, "payment_method_id": payment_method.id, "comment": None, "items_snapshot": None}
    winner_id = str(uuid.uuid4())

    def parallel_request_commits_first():
        b2b_catalog.before_reserve = None  # the parallel commit happens once
        db_session.add(
            Order(
                id=winner_id,
                buyer_id=buyer_id,
                status="PAID",
                number="NM-WINNER",
                address_id=address.id,
                payment_method_id=payment_method.id,
                idempotency_key=key,
                idempotency_request_hash=_request_hash(body),
                subtotal=1,
                total=1,
            )
        )
        db_session.commit()

    b2b_catalog.before_reserve = parallel_request_commits_first
    response = client.post(
        "/api/v1/orders", headers={**auth_headers, "Idempotency-Key": key}, json=body
    )
    assert response.status_code == 201
    assert response.json()["id"] == winner_id
    assert len(db_session.scalars(select(Order)).all()) == 1
    assert b2b_catalog.unreserve_calls == []  # the reservation belongs to the winner, do not release it


def test_checkout_order_id_is_stable_for_the_same_buyer_and_key(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog
):
    key = str(uuid.uuid4())
    b2b_catalog.reserve_outage = True
    assert checkout(client, auth_headers, address, payment_method, key=key).status_code == 503
    b2b_catalog.reserve_outage = False
    assert checkout(client, auth_headers, address, payment_method, key=key).status_code == 201
    first, second = b2b_catalog.reserve_calls[0], b2b_catalog.reserve_calls[1]
    assert first["order_id"] == second["order_id"]
    assert first["idempotency_key"] == second["idempotency_key"]


def test_order_address_with_blank_optional_lines_matches_response_schema(
    client, auth_headers, cart_with_item, buyer_id, payment_method, db_session
):
    blank = Address(
        id=str(uuid.uuid4()),
        buyer_id=buyer_id,
        country="RU",
        city="Moscow",
        street="Tverskaya",
        building="1",
        apartment="",
        region=None,
        postal_code="",
        recipient_name=None,
        recipient_phone="",
        comment="",
    )
    db_session.add(blank)
    db_session.commit()
    response = checkout(client, auth_headers, blank, payment_method)
    assert response.status_code == 201
    address = AddressResponse.model_validate(response.json()["address"])
    assert address.apartment == "" and address.region is None
    again = client.get(f"/api/v1/orders/{response.json()['id']}", headers=auth_headers)
    AddressResponse.model_validate(again.json()["address"])


def test_startup_upgrades_existing_db_with_orders_missing_new_columns():
    engine = create_engine("sqlite+pysqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    new_columns = ["product_title", "sku_name", "sku_code", "image_url"]
    order_cancel_columns = ["cancel_attempts", "cancel_next_retry_at"]
    with engine.begin() as conn:
        for name in new_columns:
            conn.execute(text(f"ALTER TABLE order_items DROP COLUMN {name}"))
        conn.execute(text("ALTER TABLE orders DROP COLUMN idempotency_request_hash"))
        for name in order_cancel_columns:
            conn.execute(text(f"ALTER TABLE orders DROP COLUMN {name}"))
        conn.execute(text("ALTER TABLE buyers DROP COLUMN password_hash"))
        conn.execute(text("INSERT INTO buyers (id, email, first_name, created_at) VALUES ('b1', 'old@example.com', 'Old', '2026-01-01 00:00:00')"))
        conn.execute(
            text(
                "INSERT INTO orders (id, buyer_id, status, number, subtotal, delivery_cost, total, status_history_json,"
                " created_at, updated_at) VALUES ('o1', 'b1', 'PAID', 'NM-OLD', 10, 0, 10, '[]',"
                " '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO order_items (id, order_id, sku_id, product_id, name, quantity, unit_price, line_total)"
                " VALUES ('i1', 'o1', 's1', 'p1', 'Old item', 1, 10, 10)"
            )
        )
    present = {c["name"] for c in inspect(engine).get_columns("order_items")}
    assert not set(new_columns) & present

    added = ensure_columns(engine)
    assert {f"order_items.{n}" for n in new_columns} <= set(added)
    assert "orders.idempotency_request_hash" in added and "buyers.password_hash" in added
    assert "orders.cancel_attempts" in added and "orders.cancel_next_retry_at" in added
    assert ensure_columns(engine) == []  # idempotent

    with sessionmaker(bind=engine)() as session:
        order = session.scalar(select(Order).where(Order.id == "o1").options(selectinload(Order.items)))
        assert order.items[0].name == "Old item"
        assert order.items[0].product_title == "" and order.items[0].sku_code is None


@pytest.mark.parametrize("with_snapshot", [True, False], ids=["with-snapshot", "without-snapshot"])
def test_shortage_returns_reserve_failed_independent_of_snapshot(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, with_snapshot
):
    """Shortage → RESERVE_FAILED whether or not items_snapshot is present (not cart 422 / snapshot mismatch)."""
    sku = cart_with_item["sku"]
    cart_with_item["item"].quantity = 5
    db_session.commit()
    b2b_catalog.stock[sku.id] = 2
    snap = snapshot_of(cart_with_item, quantity=5) if with_snapshot else None
    response = checkout(client, auth_headers, address, payment_method, items_snapshot=snap)
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "RESERVE_FAILED"
    assert body["code"] != "CART_SNAPSHOT_MISMATCH"
    assert body["details"]["failed_items"] == [
        {"sku_id": sku.id, "reason": "INSUFFICIENT_STOCK", "requested": 5, "available": 2}
    ]
    assert len(b2b_catalog.reserve_calls) == 1
    assert len(client.get("/api/v1/cart", headers=auth_headers).json()["items"]) == 1


def test_snapshot_at_current_price_confirms_stale_add_price(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """items_snapshot with the live B2B price confirms checkout; stale unit_price_at_add must not block."""
    sku = cart_with_item["sku"]
    old = sku.price
    new = old + 700
    cart_with_item["item"].unit_price_at_add = old
    db_session.commit()
    b2b_catalog.prices[sku.id] = new
    snap = snapshot_of(cart_with_item, unit_price=new)
    response = checkout(client, auth_headers, address, payment_method, items_snapshot=snap)
    assert response.status_code == 201, response.text
    assert response.json()["items"][0]["unit_price"] == new


def test_invalid_order_body_returns_400_invalid_request(client, auth_headers):
    response = client.post(
        "/api/v1/orders",
        headers={**auth_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"address_id": "not-a-uuid", "payment_method_id": str(uuid.uuid4())},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_REQUEST"


def test_empty_cart_with_nonempty_snapshot_is_cart_changed(
    client, auth_headers, address, payment_method, cart_with_item
):
    """Empty cart + client snapshot means the cart changed — not a bare empty-cart 400."""
    snap = snapshot_of(cart_with_item)
    # Clear the cart while keeping a snapshot the client still holds.
    assert client.delete(f"/api/v1/cart/items/{cart_with_item['sku'].id}", headers=auth_headers).status_code == 200
    assert client.get("/api/v1/cart", headers=auth_headers).json()["items"] == []
    response = checkout(client, auth_headers, address, payment_method, items_snapshot=snap)
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "CART_SNAPSHOT_MISMATCH"
    assert body["details"]["mismatches"]


def test_loser_rereads_winner_when_first_lookup_misses_and_cart_empty(
    client, auth_headers, cart_with_item, address, payment_method, db_session, buyer_id, monkeypatch
):
    """Concurrent loser must return the winner's order even if the cart was already cleared."""
    from app import services

    key = str(uuid.uuid4())
    body = {
        "address_id": address.id,
        "payment_method_id": payment_method.id,
        "comment": None,
        "items_snapshot": None,
    }
    winner_id = str(uuid.uuid4())
    db_session.add(
        Order(
            id=winner_id,
            buyer_id=buyer_id,
            status="PAID",
            number="NM-WINNER2",
            address_id=address.id,
            payment_method_id=payment_method.id,
            idempotency_key=key,
            idempotency_request_hash=_request_hash(body),
            subtotal=1,
            total=1,
        )
    )
    for item in list(db_session.scalars(select(CartItem).where(CartItem.user_id == buyer_id)).all()):
        db_session.delete(item)
    db_session.commit()

    calls = {"n": 0}
    real = services._order_by_idempotency_key

    def flaky(db, idem_key):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return real(db, idem_key)

    monkeypatch.setattr(services, "_order_by_idempotency_key", flaky)
    response = client.post(
        "/api/v1/orders", headers={**auth_headers, "Idempotency-Key": key}, json=body
    )
    assert response.status_code == 201
    assert response.json()["id"] == winner_id


def test_released_reserve_is_requeryed_live_on_replay(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """If the order write fails and the reserve is released, replay must take a fresh live hold."""
    from sqlalchemy.orm import Session

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    real_commit = Session.commit
    blow_once = {"armed": True}

    def flaky_commit(self):
        if blow_once["armed"] and any(isinstance(obj, Order) for obj in self.new):
            blow_once["armed"] = False
            raise RuntimeError("order write failed")
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", flaky_commit)
    with pytest.raises(RuntimeError, match="order write failed"):
        checkout(client, auth_headers, address, payment_method, key=key)
    assert b2b_catalog.unreserve_calls, "failed write must release the reservation"
    db_session.refresh(sku)
    assert sku.reserved_quantity == 0

    second = checkout(client, auth_headers, address, payment_method, key=key)
    assert second.status_code == 201, second.text
    assert len(b2b_catalog.reserve_calls) >= 2
    # Distinct B2B keys: epoch bumped after release so the stale confirmation cannot be reused.
    keys = [c["idempotency_key"] for c in b2b_catalog.reserve_calls if c["order_id"] == second.json()["id"]]
    assert len(set(keys)) >= 2
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty


def test_add_and_order_b2b_only_sku_without_preloaded_catalog(
    client, auth_headers, address, payment_method, b2b_catalog, db_session
):
    """B2B-published catalog SKU: add + order with no prior B2C Product/SKU rows."""
    from app.models import Product, SKU

    _card, sku = b2b_catalog.register_remote_variant(stock=3, price=3333, title="Remote Only Phone")
    assert db_session.get(SKU, sku["id"]) is None
    assert db_session.get(Product, sku["product_id"]) is None
    added = client.post(
        "/api/v1/cart/items",
        json={"sku_id": sku["id"], "quantity": 1},
        headers=auth_headers,
    )
    assert added.status_code == 200, added.text
    order = checkout(client, auth_headers, address, payment_method)
    assert order.status_code == 201, order.text
    assert order.json()["items"][0]["sku_id"] == sku["id"]
    assert order.json()["items"][0]["unit_price"] == 3333


def test_cancel_after_failed_write_replay_releases_live_reserve(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """Order write fails → unreserve → replay re-reserves → cancel must free the live hold."""
    from sqlalchemy.orm import Session

    from app.models import Order

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    before = sku.active_quantity
    real_commit = Session.commit
    blow_once = {"armed": True}

    def flaky_commit(self):
        if blow_once["armed"] and any(isinstance(obj, Order) for obj in self.new):
            blow_once["armed"] = False
            raise RuntimeError("order write failed")
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", flaky_commit)
    with pytest.raises(RuntimeError, match="order write failed"):
        checkout(client, auth_headers, address, payment_method, key=key)

    # Re-add cart line (failed write may have left cart depending on timing; ensure present).
    from app.models import CartItem

    if db_session.scalar(select(CartItem).where(CartItem.sku_id == sku.id)) is None:
        db_session.add(
            CartItem(
                user_id=cart_with_item["item"].user_id,
                sku_id=sku.id,
                quantity=qty,
                unit_price_at_add=sku.price,
            )
        )
        db_session.commit()

    second = checkout(client, auth_headers, address, payment_method, key=key)
    assert second.status_code == 201, second.text
    order_id = second.json()["id"]
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty

    cancelled = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "CANCELLED"
    db_session.refresh(sku)
    assert sku.reserved_quantity == 0
    assert sku.active_quantity == before


def test_reserve_released_bumps_epoch_and_retries_once(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """B2B RESERVE_RELEASED → bump epoch + one retry with a new key succeeds."""
    sku = cart_with_item["sku"]
    # Pre-tombstone the first epoch key by simulating reserve+unreserve under that order id.
    from app.services import _b2b_idempotency_key, _order_id_for, _bump_reserve_epoch, _reserve_epoch

    buyer = cart_with_item["item"].user_id
    key = str(uuid.uuid4())
    order_id = _order_id_for(buyer, key)
    first_key = _b2b_idempotency_key(key, order_id, 0)
    b2b_catalog._released_keys.add(first_key)

    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert response.status_code == 201, response.text
    assert len(b2b_catalog.reserve_calls) >= 2
    keys = [c["idempotency_key"] for c in b2b_catalog.reserve_calls if c["order_id"] == response.json()["id"]]
    assert first_key in keys
    assert any(k != first_key for k in keys)
    db_session.refresh(sku)
    assert sku.reserved_quantity == cart_with_item["item"].quantity


def test_failed_commit_and_unreserve_leaves_pending_then_worker_clears(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """commit fails + unreserve fails ⇒ pending ledger; worker recovers hold when B2B is up."""
    from sqlalchemy.orm import Session

    from app.services import _order_id_for, process_pending_reserve_releases

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    real_commit = Session.commit
    blow_once = {"armed": True}

    def flaky_commit(self):
        # Only blow up the final order commit (pending-reserve commits must succeed).
        if blow_once["armed"] and any(isinstance(obj, Order) for obj in self.new):
            blow_once["armed"] = False
            raise RuntimeError("order write failed")
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", flaky_commit)
    b2b_catalog.fail_unreserve = True
    with pytest.raises(RuntimeError, match="order write failed"):
        checkout(client, auth_headers, address, payment_method, key=key)

    db_session.expire_all()
    pending = db_session.get(PendingReserveRelease, order_id)
    assert pending is not None, "dangling-reserve outbox must survive failed unreserve"
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty

    b2b_catalog.fail_unreserve = False
    released = process_pending_reserve_releases(db_session, b2b_catalog)
    assert order_id in released
    assert db_session.get(PendingReserveRelease, order_id) is None
    db_session.refresh(sku)
    assert sku.reserved_quantity == 0


def test_checkout_with_divergent_b2b_stock_does_not_lock_file_sqlite(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """Repro #56 regression: file SQLite + ensure_local_sku flush must not deadlock on pending write."""
    sku = cart_with_item["sku"]
    b2b_catalog.stock[sku.id] = sku.active_quantity + 7
    started = time.monotonic()
    response = checkout(client, auth_headers, address, payment_method)
    elapsed = time.monotonic() - started
    assert response.status_code == 201, response.text
    assert elapsed < 1.0, f"checkout locked/hung for {elapsed:.2f}s"


def test_uncertain_reserve_timeout_keeps_pending_then_worker_releases(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """503/timeout during reserve leaves pending due; worker frees the hold when B2B recovers."""
    from fastapi import HTTPException

    from app.services import _order_id_for, process_pending_reserve_releases

    key = str(uuid.uuid4())
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    sku = cart_with_item["sku"]
    original = b2b_catalog.reserve

    def boom(*, order_id, idempotency_key, items):
        # Simulate "maybe reserved" uncertainty after a live hold was taken.
        result = original(order_id=order_id, idempotency_key=idempotency_key, items=items)
        raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "timeout after reserve"})

    b2b_catalog.reserve = boom  # type: ignore[method-assign]
    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert response.status_code == 503
    db_session.expire_all()
    pending = db_session.get(PendingReserveRelease, order_id)
    assert pending is not None
    assert sku.reserved_quantity == cart_with_item["item"].quantity

    b2b_catalog.reserve = original  # type: ignore[method-assign]
    released = process_pending_reserve_releases(db_session, b2b_catalog)
    assert order_id in released
    db_session.refresh(sku)
    assert sku.reserved_quantity == 0
    assert db_session.get(Order, order_id) is None


def test_worker_checkout_race_never_leaves_order_without_reserve(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """Barrier race: either PAID+hold or neither — never an order after worker released the hold."""
    from app.services import _order_id_for, process_pending_reserve_releases

    key = str(uuid.uuid4())
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    sku = cart_with_item["sku"]
    barrier = Barrier(2)
    original_record = None

    import app.services as services

    real_record = services._record_pending_reserve

    def record_and_sync(db, oid, items):
        real_record(db, oid, items)
        # Make the row immediately due so the worker can claim it in the race window.
        row = db.get(PendingReserveRelease, oid)
        row.release_after = row.created_at
        db.commit()
        barrier.wait(timeout=5)

    monkeypatch.setattr(services, "_record_pending_reserve", record_and_sync)

    outcomes: dict[str, object] = {}

    def do_checkout():
        try:
            outcomes["checkout"] = checkout(client, auth_headers, address, payment_method, key=key)
        except Exception as exc:  # noqa: BLE001
            outcomes["checkout_exc"] = exc

    def do_worker():
        barrier.wait(timeout=5)
        # Separate session on the same file DB (true multi-connection race).
        Session = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False)
        with Session() as worker_db:
            outcomes["released"] = process_pending_reserve_releases(worker_db, b2b_catalog)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_checkout)
        f2 = pool.submit(do_worker)
        f1.result(timeout=10)
        f2.result(timeout=10)

    try:
        db_session.rollback()
    except Exception:
        pass
    db_session.expire_all()
    order = db_session.get(Order, order_id)
    db_session.refresh(sku)
    if order is not None:
        assert order.status == "PAID"
        assert sku.reserved_quantity == cart_with_item["item"].quantity
        resp = outcomes.get("checkout")
        assert resp is not None and resp.status_code == 201
    else:
        assert sku.reserved_quantity == 0
        # Checkout lost the claim race or got RESERVE_FAILED / error — must not be 201 with no hold.
        resp = outcomes.get("checkout")
        if resp is not None:
            assert resp.status_code != 201


def test_worker_releases_hold_when_pending_epoch_lags_live_reserve(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """Repro #65 leak: pending.epoch=0 while ReserveKeyEpoch=1 and B2B holds qty → worker must free hold."""
    from app.models import ReserveKeyEpoch
    from app.services import _order_id_for, process_pending_reserve_releases

    key = str(uuid.uuid4())
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    items = [{"sku_id": sku.id, "quantity": qty}]

    # Live hold at epoch 1 with a lagging pending row (RESERVE_RELEASED bump + 503 left epoch=0).
    b2b_catalog.reserve(order_id=order_id, idempotency_key=str(uuid.uuid4()), items=items)
    db_session.merge(ReserveKeyEpoch(order_id=order_id, epoch=1))
    db_session.add(
        PendingReserveRelease(
            order_id=order_id,
            items_json=json.dumps(items),
            epoch=0,
            attempts=0,
            release_after=datetime.now(timezone.utc),
            created_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty
    assert db_session.get(Order, order_id) is None

    released = process_pending_reserve_releases(db_session, b2b_catalog)
    assert order_id in released
    db_session.refresh(sku)
    assert sku.reserved_quantity == 0
    assert db_session.get(PendingReserveRelease, order_id) is None


def test_worker_stale_epoch_pending_does_not_unreserve_paid_order(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """Unreserve applied + 503, then checkout re-reserves+commits → worker must leave PAID hold alive."""
    from fastapi import HTTPException

    from app.services import _order_id_for, process_pending_reserve_releases

    key = str(uuid.uuid4())
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    items = [{"sku_id": sku.id, "quantity": qty}]

    # First attempt: reserve ok, order write fails, unreserve applies on B2B then 503 to client.
    real_commit = __import__("sqlalchemy.orm", fromlist=["Session"]).Session.commit
    blow_once = {"armed": True}

    def flaky_commit(self):
        if blow_once["armed"] and any(isinstance(obj, Order) for obj in self.new):
            blow_once["armed"] = False
            raise RuntimeError("order write failed")
        return real_commit(self)

    real_unreserve = b2b_catalog.unreserve

    def apply_then_503(*, order_id, items, **kwargs):
        real_unreserve(order_id=order_id, items=items, **kwargs)
        raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "ack lost"})

    monkeypatch.setattr(__import__("sqlalchemy.orm", fromlist=["Session"]).Session, "commit", flaky_commit)
    b2b_catalog.unreserve = apply_then_503  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="order write failed"):
        checkout(client, auth_headers, address, payment_method, key=key)

    db_session.expire_all()
    assert db_session.get(Order, order_id) is None
    # Hold was freed by apply-then-503; the epoch moves once B2B confirms it.
    db_session.refresh(sku)
    assert sku.reserved_quantity == 0

    # Restore healthy unreserve; checkout retries under bumped epoch and pays.
    b2b_catalog.unreserve = real_unreserve  # type: ignore[method-assign]
    monkeypatch.setattr(__import__("sqlalchemy.orm", fromlist=["Session"]).Session, "commit", real_commit)
    # Ensure cart still has the line after failed checkout.
    if db_session.get(CartItem, cart_with_item["item"].id) is None:
        db_session.add(
            CartItem(
                id=cart_with_item["item"].id,
                user_id=cart_with_item["item"].user_id,
                sku_id=sku.id,
                quantity=qty,
            )
        )
        db_session.commit()

    paid = checkout(client, auth_headers, address, payment_method, key=key)
    assert paid.status_code == 201, paid.text
    db_session.expire_all()
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty
    unreserve_before = len(b2b_catalog.unreserve_calls)

    # Stale worker row for the pre-bump epoch (lost-ack restore) must not free the PAID hold.
    db_session.add(
        PendingReserveRelease(
            order_id=order_id,
            items_json=json.dumps(items),
            epoch=0,
            attempts=1,
            release_after=datetime.now(timezone.utc),
            created_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()
    released = process_pending_reserve_releases(db_session, b2b_catalog)
    assert order_id not in released
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty
    # Only the stale epoch's own reserve may be addressed; the order's hold is backed by epoch 1.
    assert db_session.get(Order, order_id).reserve_epoch == 1
    for call in b2b_catalog.unreserve_calls[unreserve_before:]:
        assert call["reserve_key"] == _b2b_idempotency_key(key, order_id, 0)
    assert db_session.get(PendingReserveRelease, order_id) is None


def test_retry_after_unknown_unreserve_does_not_double_reserve(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """Fail-before-unreserve: epoch must NOT bump; retry must not stack a second live hold."""
    from sqlalchemy.orm import Session

    from app.services import _order_id_for, _reserve_epoch, process_pending_reserve_releases

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    before_active = sku.active_quantity

    real_commit = Session.commit
    blow_once = {"armed": True}

    def flaky_commit(self):
        if blow_once["armed"] and any(isinstance(obj, Order) for obj in self.new):
            blow_once["armed"] = False
            raise RuntimeError("order write failed")
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", flaky_commit)
    b2b_catalog.fail_unreserve = True
    with pytest.raises(RuntimeError, match="order write failed"):
        checkout(client, auth_headers, address, payment_method, key=key)

    db_session.expire_all()
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty
    assert _reserve_epoch(db_session, order_id) == 0
    assert db_session.get(PendingReserveRelease, order_id) is not None

    # Worker recovers the single hold (pass after fail-before-unreserve).
    b2b_catalog.fail_unreserve = False
    monkeypatch.setattr(Session, "commit", real_commit)
    released = process_pending_reserve_releases(db_session, b2b_catalog)
    assert order_id in released
    db_session.refresh(sku)
    assert sku.reserved_quantity == 0
    assert sku.active_quantity == before_active

    # Ensure cart line for retry.
    if db_session.scalar(select(CartItem).where(CartItem.sku_id == sku.id)) is None:
        db_session.add(
            CartItem(
                user_id=cart_with_item["item"].user_id,
                sku_id=sku.id,
                quantity=qty,
                unit_price_at_add=sku.price,
            )
        )
        db_session.commit()

    paid = checkout(client, auth_headers, address, payment_method, key=key)
    assert paid.status_code == 201, paid.text
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty
    assert sku.active_quantity == before_active - qty


def test_retry_after_lost_unreserve_response_uses_reserve_released(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """Lost-unreserve-response: B2B applied but ack 503 — no epoch bump; RESERVE_RELEASED drives bump."""
    from fastapi import HTTPException
    from sqlalchemy.orm import Session

    from app.services import _order_id_for, _reserve_epoch, process_pending_reserve_releases

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    before_active = sku.active_quantity

    real_commit = Session.commit
    blow_once = {"armed": True}

    def flaky_commit(self):
        if blow_once["armed"] and any(isinstance(obj, Order) for obj in self.new):
            blow_once["armed"] = False
            raise RuntimeError("order write failed")
        return real_commit(self)

    real_unreserve = b2b_catalog.unreserve

    def apply_then_503(*, order_id, items, **kwargs):
        real_unreserve(order_id=order_id, items=items, **kwargs)
        raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "ack lost"})

    monkeypatch.setattr(Session, "commit", flaky_commit)
    b2b_catalog.unreserve = apply_then_503  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="order write failed"):
        checkout(client, auth_headers, address, payment_method, key=key)

    db_session.expire_all()
    db_session.refresh(sku)
    assert sku.reserved_quantity == 0
    assert _reserve_epoch(db_session, order_id) == 0  # unconfirmed — no bump
    assert db_session.get(PendingReserveRelease, order_id) is not None

    # Worker pass: idempotent unreserve confirms → bump.
    b2b_catalog.unreserve = real_unreserve  # type: ignore[method-assign]
    monkeypatch.setattr(Session, "commit", real_commit)
    released = process_pending_reserve_releases(db_session, b2b_catalog)
    assert order_id in released
    assert _reserve_epoch(db_session, order_id) >= 1
    db_session.refresh(sku)
    assert sku.reserved_quantity == 0
    assert sku.active_quantity == before_active


def test_concurrent_checkout_after_winner_committed_returns_same_order(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """Loser after winner committed must replay the same order (exact B2B stock once)."""
    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    before_active = sku.active_quantity

    first = checkout(client, auth_headers, address, payment_method, key=key)
    assert first.status_code == 201, first.text
    order_id = first.json()["id"]
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty

    second = checkout(client, auth_headers, address, payment_method, key=key)
    assert second.status_code == 201
    assert second.json()["id"] == order_id
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty
    assert sku.active_quantity == before_active - qty
    assert len(b2b_catalog.reserve_calls) >= 1


def test_worker_and_checkout_cannot_both_own_reserve(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """HELD→RELEASING claim: checkout cannot DELETE while worker owns RELEASING."""
    import app.services as services
    from app.services import _order_id_for, process_pending_reserve_releases

    key = str(uuid.uuid4())
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    barrier = Barrier(2)
    synced = {"once": False}

    real_record = services._record_pending_reserve

    def record_and_sync(db, oid, items):
        status = real_record(db, oid, items)
        row = db.get(PendingReserveRelease, oid)
        if row is not None:
            row.release_after = row.created_at
            db.commit()
        if not synced["once"]:
            synced["once"] = True
            barrier.wait(timeout=10)
        return status

    monkeypatch.setattr(services, "_record_pending_reserve", record_and_sync)
    outcomes: dict[str, object] = {}

    def do_checkout():
        outcomes["checkout"] = checkout(client, auth_headers, address, payment_method, key=key)

    def do_worker():
        barrier.wait(timeout=10)
        Session = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False)
        with Session() as worker_db:
            outcomes["released"] = process_pending_reserve_releases(worker_db, b2b_catalog)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_checkout)
        f2 = pool.submit(do_worker)
        f1.result(timeout=20)
        f2.result(timeout=20)

    try:
        db_session.rollback()
    except Exception:
        pass
    db_session.expire_all()
    order = db_session.get(Order, order_id)
    db_session.refresh(sku)
    # Mutual exclusion: never PAID order without a live hold, and never two owners.
    if order is not None:
        assert order.status == "PAID"
        assert sku.reserved_quantity == qty
        assert outcomes.get("checkout") is not None and outcomes["checkout"].status_code == 201
    else:
        assert sku.reserved_quantity == 0
        resp = outcomes.get("checkout")
        if resp is not None:
            assert resp.status_code != 201

def test_concurrent_first_insert_same_key_no_integrity_error(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """Two first inserts for the same order_id: ON CONFLICT path — no IntegrityError to the caller."""
    from app.services import _order_id_for, _record_pending_reserve

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    snap = [
        {
            "sku_id": sku.id,
            "quantity": qty,
            "product_id": sku.product_id,
            "product_title": "t",
            "sku_name": sku.name,
            "sku_code": sku.sku_code,
            "unit_price": sku.price,
            "image_url": None,
        }
    ]
    barrier = Barrier(2)
    Session = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False)
    outcomes: list[tuple[str, str]] = []

    def insert_one():
        with Session() as s:
            barrier.wait(timeout=5)
            try:
                status = _record_pending_reserve(s, order_id, snap)
                outcomes.append(("ok", status))
            except Exception as exc:  # noqa: BLE001
                outcomes.append(("err", type(exc).__name__))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(insert_one)
        f2 = pool.submit(insert_one)
        f1.result(timeout=10)
        f2.result(timeout=10)

    assert len(outcomes) == 2
    assert all(kind == "ok" for kind, _ in outcomes), outcomes
    statuses = {status for _, status in outcomes}
    assert statuses <= {"OK", "CONFLICT", "RELEASING", "NEWER", "IN_FLIGHT"}
    assert "OK" in statuses or "CONFLICT" in statuses or "IN_FLIGHT" in statuses
    db_session.expire_all()
    row = db_session.get(PendingReserveRelease, order_id)
    assert row is not None
    assert row.state == PendingReserveRelease.STATE_HELD

    # Cleanup pending then a normal checkout still reserves exact qty once.
    db_session.delete(row)
    db_session.commit()
    paid = checkout(client, auth_headers, address, payment_method, key=key)
    assert paid.status_code == 201, paid.text
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty


def test_loser_after_winner_commit_mid_flight_no_extra_reserve(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """Loser mid-_perform_reserve after winner commit must replay — no epoch bump / second reserve."""
    import threading

    import app.services as services
    from app.services import _order_id_for, _reserve_epoch

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    buyer = cart_with_item["item"].user_id
    order_id = _order_id_for(buyer, key)
    before_active = sku.active_quantity

    entered = threading.Barrier(2)
    release_loser = threading.Event()
    real_perform = services._perform_reserve
    stall_once = {"armed": True}

    def mid_flight_perform(db, b2b, idempotency_key, oid, reserve_items, *rest):
        if stall_once["armed"]:
            stall_once["armed"] = False
            entered.wait(timeout=10)
            assert release_loser.wait(timeout=20), "winner never released loser"
        return real_perform(db, b2b, idempotency_key, oid, reserve_items, *rest)

    monkeypatch.setattr(services, "_perform_reserve", mid_flight_perform)
    outcomes: dict[str, object] = {}

    def loser_checkout():
        outcomes["loser"] = checkout(client, auth_headers, address, payment_method, key=key)

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(loser_checkout)
        entered.wait(timeout=10)
        # Winner completes while loser is paused inside _perform_reserve.
        winner = checkout(client, auth_headers, address, payment_method, key=key)
        outcomes["winner"] = winner
        release_loser.set()
        fut.result(timeout=30)

    winner_resp = outcomes["winner"]
    loser_resp = outcomes["loser"]
    assert winner_resp.status_code == 201, getattr(winner_resp, "text", winner_resp)
    assert loser_resp.status_code == 201, getattr(loser_resp, "text", loser_resp)
    assert loser_resp.json()["id"] == winner_resp.json()["id"] == order_id

    db_session.expire_all()
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty
    assert sku.active_quantity == before_active - qty
    assert _reserve_epoch(db_session, order_id) == 0
    # Same B2B idempotency key only — never a bumped-epoch second reserve.
    keys = [c["idempotency_key"] for c in b2b_catalog.reserve_calls if c["order_id"] == order_id]
    assert len(set(keys)) == 1, keys


def test_concurrent_same_key_does_not_overwrite_held_snapshot(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """Second _record_pending_reserve for same epoch must return IN_FLIGHT and keep winner snapshot."""
    from app.services import _order_id_for, _record_pending_reserve

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    winner_snap = [
        {
            "sku_id": sku.id,
            "quantity": qty,
            "product_id": sku.product_id,
            "product_title": "winner-title",
            "sku_name": sku.name,
            "sku_code": sku.sku_code,
            "unit_price": max(int(sku.price) - int(getattr(sku, "discount", 0) or 0), 0),
            "image_url": None,
        }
    ]
    loser_snap = [{**winner_snap[0], "product_title": "loser-clobber", "unit_price": 1}]

    assert _record_pending_reserve(db_session, order_id, winner_snap) == "OK"
    assert _record_pending_reserve(db_session, order_id, loser_snap) == "IN_FLIGHT"
    db_session.expire_all()
    row = db_session.get(PendingReserveRelease, order_id)
    assert row is not None
    saved = json.loads(row.items_json)
    assert saved[0]["product_title"] == "winner-title"
    assert saved[0]["unit_price"] == winner_snap[0]["unit_price"]

    paid = checkout(client, auth_headers, address, payment_method, key=key)
    assert paid.status_code == 201, paid.text
    # Same quantities as the held snapshot → the hold is reused; the order carries what THIS request
    # confirmed (current B2B title/price), never data copied from another attempt's snapshot.
    line = paid.json()["items"][0]
    assert line["quantity"] == qty
    assert line["product_title"] != "winner-title"
    assert line["unit_price"] == winner_snap[0]["unit_price"]


def test_cart_changed_between_attempts_order_matches_reserve(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """Order lines come from pre-reserve snapshot; cart mutation after reserve must not alter them."""
    from sqlalchemy.orm import Session

    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    buyer = cart_with_item["item"].user_id
    before_active = sku.active_quantity
    key = str(uuid.uuid4())
    unit = max(int(sku.price) - int(getattr(sku, "discount", 0) or 0), 0)

    real_commit = Session.commit
    mutated = {"done": False}

    def mutate_cart_after_pending(self):
        # After pending-reserve commit (no Order yet), change cart qty — must not affect order lines.
        if not mutated["done"] and not any(isinstance(obj, Order) for obj in self.new):
            pending_objs = [obj for obj in self.new if isinstance(obj, PendingReserveRelease)]
            if pending_objs or any(isinstance(obj, PendingReserveRelease) for obj in self.dirty):
                mutated["done"] = True
                result = real_commit(self)
                line = self.scalar(select(CartItem).where(CartItem.sku_id == sku.id))
                if line is not None:
                    line.quantity = qty + 5
                    real_commit(self)
                return result
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", mutate_cart_after_pending)
    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert response.status_code == 201, response.text
    body = response.json()
    assert len(body["items"]) == 1
    assert body["items"][0]["quantity"] == qty
    assert body["items"][0]["unit_price"] == unit
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty
    assert sku.active_quantity == before_active - qty



def test_retry_after_failure_with_changed_cart_reserves_and_orders_the_same_lines(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """Write fails, B2B releases but the ack is lost, buyer changes the cart, same key is retried.

    The retry must reserve exactly the lines it writes into the order (the recorded snapshot), so the
    warehouse hold equals the order quantities — never the changed cart against an old order.
    """
    from fastapi import HTTPException
    from sqlalchemy.orm import Session

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    before_active = sku.active_quantity
    real_commit = Session.commit
    blow_once = {"armed": True}

    def flaky_commit(self):
        if blow_once["armed"] and any(isinstance(obj, Order) for obj in self.new):
            blow_once["armed"] = False
            raise RuntimeError("order write failed")
        return real_commit(self)

    real_unreserve = b2b_catalog.unreserve

    def apply_then_503(*, order_id, items, **kwargs):
        real_unreserve(order_id=order_id, items=items, **kwargs)
        raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "ack lost"})

    monkeypatch.setattr(Session, "commit", flaky_commit)
    b2b_catalog.unreserve = apply_then_503  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="order write failed"):
        checkout(client, auth_headers, address, payment_method, key=key)
    b2b_catalog.unreserve = real_unreserve  # type: ignore[method-assign]

    # Buyer changes the cart before retrying with the same key.
    db_session.expire_all()
    line = db_session.scalar(select(CartItem).where(CartItem.sku_id == sku.id))
    line.quantity = qty + 2
    real_commit(db_session)

    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert response.status_code == 201, response.text
    ordered = sum(i["quantity"] for i in response.json()["items"] if i["sku_id"] == sku.id)
    db_session.expire_all()
    db_session.refresh(sku)
    assert sku.reserved_quantity == ordered
    assert sku.active_quantity == before_active - ordered


def test_compensation_after_uncertain_commit_never_releases_paid_order_hold(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """The order write commits, but the attempt sees an error (e.g. connection dropped after COMMIT).

    Compensation must see that a PAID order owns the hold and must not unreserve it.
    """
    from sqlalchemy.orm import Session

    from app.services import _order_id_for

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    real_commit = Session.commit
    armed = {"on": True}

    def commit_then_fail(self):
        if armed["on"] and any(isinstance(obj, Order) for obj in self.new):
            armed["on"] = False
            real_commit(self)
            raise RuntimeError("connection lost after commit")
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", commit_then_fail)
    with pytest.raises(RuntimeError, match="connection lost after commit"):
        checkout(client, auth_headers, address, payment_method, key=key)
    monkeypatch.setattr(Session, "commit", real_commit)

    db_session.expire_all()
    order = db_session.get(Order, order_id)
    assert order is not None and order.status == "PAID"
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty, "compensation released the hold of a paid order"
    assert b2b_catalog.unreserve_calls == []
    replay = checkout(client, auth_headers, address, payment_method, key=key)
    assert replay.status_code in (200, 201) and replay.json()["id"] == order_id


# --- Pass 16: arbiter remarks of 10 Dec -------------------------------------------------------------


def _leave_live_hold_after_failed_write(client, auth_headers, address, payment_method, b2b_catalog, monkeypatch, key, **extra):
    """First attempt reserves, the order write fails and the release is not confirmed → hold stays tracked."""
    from fastapi import HTTPException
    from sqlalchemy.orm import Session

    real_commit = Session.commit
    blow_once = {"armed": True}

    def flaky_commit(self):
        if blow_once["armed"] and any(isinstance(obj, Order) for obj in self.new):
            blow_once["armed"] = False
            raise RuntimeError("order write failed")
        return real_commit(self)

    real_unreserve = b2b_catalog.unreserve

    def down(*, order_id, items, **kwargs):
        raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "down"})

    monkeypatch.setattr(Session, "commit", flaky_commit)
    b2b_catalog.unreserve = down  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="order write failed"):
        checkout(client, auth_headers, address, payment_method, key=key, **extra)
    b2b_catalog.unreserve = real_unreserve  # type: ignore[method-assign]
    monkeypatch.setattr(Session, "commit", real_commit)


def test_reserve_completed_late_by_b2b_is_still_released(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """B2C times out on reserve, releases, and only THEN B2B applies the queued request: no orphan hold."""
    from fastapi import HTTPException

    from app.services import _order_id_for, process_pending_reserve_releases

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    real_reserve = b2b_catalog.reserve
    queued: list[dict] = []

    def timeout_but_queued(*, order_id, idempotency_key, items):
        if not queued:
            queued.append({"order_id": order_id, "idempotency_key": idempotency_key, "items": items})
            raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "timeout"})
        return real_reserve(order_id=order_id, idempotency_key=idempotency_key, items=items)

    b2b_catalog.reserve = timeout_but_queued  # type: ignore[method-assign]
    assert checkout(client, auth_headers, address, payment_method, key=key).status_code == 503

    # Worker releases before B2B has processed the queued reserve.
    released = process_pending_reserve_releases(db_session, b2b_catalog)
    assert order_id in released
    assert db_session.get(PendingReserveRelease, order_id) is None

    # The queued request now reaches B2B (late completion).
    late = real_reserve(**queued[0])
    assert not late.get("reserved"), late
    db_session.expire_all()
    db_session.refresh(sku)
    assert sku.reserved_quantity == 0
    assert db_session.get(Order, order_id) is None


def test_parallel_retries_after_release_reserve_once(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """Two same-key attempts both learn the previous hold was released: ONE new hold, ONE order.

    Deterministic interleaving: our attempt gets RESERVE_RELEASED for epoch 0; at that moment the
    parallel attempt (which saw the same tombstone) has already moved to the next epoch and reserved.
    """
    from app.models import ReserveKeyEpoch
    from app.services import _order_id_for

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    stale_key = _b2b_idempotency_key(key, order_id, 0)
    b2b_catalog._released_keys.add(stale_key)  # hold of epoch 0 was released in B2B

    real_reserve = b2b_catalog.reserve
    peer_session = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False)
    peer_done = {"done": False}

    def reserve(*, order_id, idempotency_key, items):
        result = real_reserve(order_id=order_id, idempotency_key=idempotency_key, items=items)
        if idempotency_key == stale_key and not peer_done["done"]:
            peer_done["done"] = True
            with peer_session() as s:  # the parallel attempt: epoch 0 → 1, reserve under epoch 1
                s.merge(ReserveKeyEpoch(order_id=order_id, epoch=1))
                s.commit()
            real_reserve(order_id=order_id, idempotency_key=_b2b_idempotency_key(key, order_id, 1), items=items)
        return result

    b2b_catalog.reserve = reserve  # type: ignore[method-assign]
    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert response.status_code == 201, response.text
    assert response.json()["id"] == order_id
    db_session.expire_all()
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty  # one hold: our attempt joined the peer's epoch-1 key
    keys = {c["idempotency_key"] for c in b2b_catalog.reserve_calls if c["order_id"] == order_id}
    assert _b2b_idempotency_key(key, order_id, 2) not in keys


def test_retry_after_failure_orders_newly_confirmed_quantities(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """Retry with a changed, re-confirmed cart: hold AND order follow the new confirmation, not the old attempt."""
    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    before_active = sku.active_quantity
    _leave_live_hold_after_failed_write(client, auth_headers, address, payment_method, b2b_catalog, monkeypatch, key)
    db_session.expire_all()
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty  # old attempt's hold is still live

    line = db_session.scalar(select(CartItem).where(CartItem.sku_id == sku.id))
    line.quantity = qty + 1
    db_session.commit()
    confirmed = snapshot_of(cart_with_item, quantity=qty + 1)
    response = checkout(client, auth_headers, address, payment_method, key=key, items_snapshot=confirmed)
    assert response.status_code == 201, response.text
    ordered = sum(i["quantity"] for i in response.json()["items"] if i["sku_id"] == sku.id)
    assert ordered == qty + 1
    db_session.expire_all()
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty + 1
    assert sku.active_quantity == before_active - (qty + 1)


def test_retry_after_failure_orders_newly_confirmed_price(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """Same quantities, new price confirmed in the retry's snapshot: the order uses the confirmed price."""
    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    _leave_live_hold_after_failed_write(client, auth_headers, address, payment_method, b2b_catalog, monkeypatch, key)

    db_session.expire_all()
    db_session.refresh(sku)
    new_price = int(sku.price) + 100
    sku.price = new_price
    db_session.commit()
    confirmed = snapshot_of(cart_with_item, unit_price=new_price)
    response = checkout(client, auth_headers, address, payment_method, key=key, items_snapshot=confirmed)
    assert response.status_code == 201, response.text
    item = response.json()["items"][0]
    assert item["unit_price"] == new_price
    assert item["quantity"] == qty
    db_session.expire_all()
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty


def test_parallel_retry_with_changed_cart_returns_created_order(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """Unchanged request, cart changed meanwhile, the peer created the order first → same order, not 409."""
    import threading

    import app.services as services
    from app.services import _order_id_for

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)

    # Like real B2B: the same reserve key with a different item set is refused (idempotency conflict).
    real_reserve = b2b_catalog.reserve
    seen: dict[str, list] = {}

    def strict_reserve(*, order_id, idempotency_key, items):
        canon = sorted((i["sku_id"], int(i["quantity"])) for i in items)
        if seen.setdefault(idempotency_key, canon) != canon:
            return {"reserved": False, "failed_items": [{"sku_id": canon[0][0], "reason": "IDEMPOTENCY_CONFLICT"}]}
        return real_reserve(order_id=order_id, idempotency_key=idempotency_key, items=items)

    b2b_catalog.reserve = strict_reserve  # type: ignore[method-assign]

    # The buyer changed the cart: the in-flight retry already read quantity qty+1.
    line = db_session.scalar(select(CartItem).where(CartItem.sku_id == sku.id))
    line.quantity = qty + 1
    db_session.commit()

    real_record = services._record_pending_reserve
    paused = {"armed": True}
    Session2 = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False)

    def record(db, oid, items):
        if paused["armed"]:
            paused["armed"] = False
            # Meanwhile the first attempt (which saw the cart before the change) creates the order.
            with Session2() as s:
                s.scalar(select(CartItem).where(CartItem.sku_id == sku.id)).quantity = qty
                s.commit()
            winner: dict = {}
            t = threading.Thread(
                target=lambda: winner.setdefault(
                    "r", checkout(client, auth_headers, address, payment_method, key=key)
                )
            )
            t.start()
            t.join(timeout=30)
            assert winner["r"].status_code == 201, winner["r"].text
        return real_record(db, oid, items)

    monkeypatch.setattr(services, "_record_pending_reserve", record)
    loser = checkout(client, auth_headers, address, payment_method, key=key)
    assert loser.status_code == 201, loser.text
    assert loser.json()["id"] == order_id
    db_session.expire_all()
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty


@pytest.mark.parametrize("stock_after_release", ["available", "sold_out"])
def test_late_reserve_success_for_released_hold_never_pays_without_live_hold(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, stock_after_release
):
    """Late SUCCESS answer to a reserve whose hold was released in the meantime.

    Order of events: B2B creates the hold for our reserve (epoch 0) → the background worker releases it
    (fenced, epoch → 1) → a retry with the same key starts a new reservation (HELD row of epoch 1, its
    reserve not sent yet) → only now does our first attempt receive its "reserved" answer. That answer
    belongs to the released hold; it must not turn the order PAID unless a live hold backs exactly its
    lines. With stock still available the attempt takes ONE new hold; if the stock was sold meanwhile it
    must fail without an order.
    """
    from app.services import _order_id_for, process_pending_reserve_releases

    key = str(uuid.uuid4())
    sku = cart_with_item["sku"]
    qty = cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    first_key = _b2b_idempotency_key(key, order_id, 0)
    real_reserve = b2b_catalog.reserve
    peer_session = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False)
    interleaved = {"done": False}

    def reserve(*, order_id, idempotency_key, items):
        result = real_reserve(order_id=order_id, idempotency_key=idempotency_key, items=items)
        if idempotency_key == first_key and result.get("reserved") and not interleaved["done"]:
            interleaved["done"] = True
            with peer_session() as s:
                row = s.get(PendingReserveRelease, order_id)
                assert row is not None and row.state == PendingReserveRelease.STATE_HELD and row.epoch == 0
                saved_items = row.items_json
                row.release_after = datetime(2000, 1, 1)  # due: the worker releases this hold now
                s.commit()
                assert order_id in process_pending_reserve_releases(s, b2b_catalog)
                assert s.get(PendingReserveRelease, order_id) is None
                # A same-key retry starts a NEW reservation: it records its HELD row for epoch 1 ...
                s.add(
                    PendingReserveRelease(
                        order_id=order_id,
                        items_json=saved_items,
                        epoch=1,
                        state=PendingReserveRelease.STATE_HELD,
                        attempts=0,
                        release_after=datetime(2100, 1, 1),
                        created_at=datetime(2026, 1, 1),
                    )
                )
                s.commit()
            if stock_after_release == "sold_out":
                b2b_catalog.stock[sku.id] = 0  # another buyer took the released units
            # ... and only now does the first attempt get B2B's answer to its original request.
        return result

    b2b_catalog.reserve = reserve  # type: ignore[method-assign]
    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert interleaved["done"]
    db_session.expire_all()
    db_session.refresh(sku)
    hold = sum((b2b_catalog._order_holds.get(order_id) or {}).values())
    order = db_session.get(Order, order_id)

    if stock_after_release == "available":
        assert response.status_code == 201, response.text
        assert order is not None and order.status == "PAID"
        assert hold == qty  # PAID is backed by ONE live hold with the order's quantity
        assert sku.reserved_quantity == qty
        assert sum(i.quantity for i in order.items) == qty
        epochs = [c["idempotency_key"] for c in b2b_catalog.reserve_calls if c["order_id"] == order_id]
        assert _b2b_idempotency_key(key, order_id, 1) in epochs
        assert _b2b_idempotency_key(key, order_id, 2) not in epochs
    else:
        assert response.status_code in {409, 503}, response.text
        assert order is None  # the late answer did not make anything PAID
        assert hold == 0
        assert sku.reserved_quantity == 0


# --- A PAID order is backed by exactly its positions and quantities in the warehouse -----------------


def _held(b2b_catalog, order_id):
    return {s: q for s, q in (b2b_catalog._order_holds.get(order_id) or {}).items() if q}


def _assert_paid_with_exact_hold(db_session, b2b_catalog, order_id, sku, qty):
    db_session.expire_all()
    order = db_session.get(Order, order_id)
    assert order is not None and order.status == "PAID"
    assert {i.sku_id: i.quantity for i in order.items} == {sku.id: qty}
    assert _held(b2b_catalog, order_id) == {sku.id: qty}
    db_session.refresh(sku)
    assert sku.reserved_quantity == qty
    assert db_session.get(PendingReserveRelease, order_id) is None


def _unanswered_checkout(client, auth_headers, address, payment_method, b2b_catalog, key):
    """B2B reserves, the answer is lost: 503 to the buyer, a live hold and no order."""
    from fastapi import HTTPException

    real_reserve = b2b_catalog.reserve

    def answer_lost(**kwargs):
        real_reserve(**kwargs)
        raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "timeout"})

    b2b_catalog.reserve = answer_lost  # type: ignore[method-assign]
    assert checkout(client, auth_headers, address, payment_method, key=key).status_code == 503
    b2b_catalog.reserve = real_reserve  # type: ignore[method-assign]


@pytest.mark.parametrize("copies", [1, 3])
def test_late_release_of_previous_attempt_keeps_hold_of_paid_order(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, copies
):
    """The background release of an earlier attempt reaches B2B only after a retry was paid.

    B2C got no answer to that release, so the hold must be treated as lost. When the delayed request (and
    its copies) finally arrives, it must not take a single unit of the paid order's hold.
    """
    from fastapi import HTTPException

    from app.services import _order_id_for, process_pending_reserve_releases

    key = str(uuid.uuid4())
    sku, qty = cart_with_item["sku"], cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    _unanswered_checkout(client, auth_headers, address, payment_method, b2b_catalog, key)
    assert _held(b2b_catalog, order_id) == {sku.id: qty}

    real_unreserve, delayed = b2b_catalog.unreserve, []

    def stuck_on_the_way(**kwargs):
        delayed.append(kwargs)
        raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "timeout"})

    b2b_catalog.unreserve = stuck_on_the_way  # type: ignore[method-assign]
    assert process_pending_reserve_releases(db_session, b2b_catalog) == []
    assert delayed
    b2b_catalog.unreserve = real_unreserve  # type: ignore[method-assign]

    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert response.status_code == 201, response.text
    _assert_paid_with_exact_hold(db_session, b2b_catalog, order_id, sku, qty)

    for _ in range(copies):
        for request in delayed:
            real_unreserve(**request)
    _assert_paid_with_exact_hold(db_session, b2b_catalog, order_id, sku, qty)


def test_release_applied_with_lost_answer_during_checkout_never_leaves_paid_order_without_hold(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """B2B released the hold, the answer was lost — right between our check of the hold and PAID.

    B2C cannot know the release was applied, but it knows one was sent: this hold may not back an order
    any more. The attempt either pays with a new exact hold or creates no order at all.
    """
    from fastapi import HTTPException

    from app import services as b2c_services
    from app.services import _order_id_for, process_pending_reserve_releases

    key = str(uuid.uuid4())
    sku, qty = cart_with_item["sku"], cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    peer_session = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False)
    real_unreserve = b2b_catalog.unreserve
    real_history = b2c_services.append_status_history
    fired = {"done": False}

    def applied_but_answer_lost(**kwargs):
        real_unreserve(**kwargs)
        raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "answer lost"})

    def worker_runs_before_the_order_is_written(order, status):
        if not fired["done"]:
            fired["done"] = True
            with peer_session() as s:
                row = s.get(PendingReserveRelease, order_id)
                assert row is not None and row.state == PendingReserveRelease.STATE_HELD
                row.release_after = datetime(2000, 1, 1)
                s.commit()
                b2b_catalog.unreserve = applied_but_answer_lost
                try:
                    assert process_pending_reserve_releases(s, b2b_catalog) == []
                finally:
                    b2b_catalog.unreserve = real_unreserve
            assert _held(b2b_catalog, order_id) == {}
        return real_history(order, status)

    monkeypatch.setattr(b2c_services, "append_status_history", worker_runs_before_the_order_is_written)
    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert fired["done"]
    db_session.expire_all()
    if response.status_code == 201:
        _assert_paid_with_exact_hold(db_session, b2b_catalog, order_id, sku, qty)
    else:
        assert response.status_code == 503, response.text
        assert db_session.get(Order, order_id) is None
        assert _held(b2b_catalog, order_id) == {}

    # The same request again always ends in ONE paid order with its exact hold.
    again = checkout(client, auth_headers, address, payment_method, key=key)
    assert again.status_code == 201, again.text
    _assert_paid_with_exact_hold(db_session, b2b_catalog, order_id, sku, qty)
    process_pending_reserve_releases(db_session, b2b_catalog)
    _assert_paid_with_exact_hold(db_session, b2b_catalog, order_id, sku, qty)


def test_retry_after_warehouse_key_expired_leaves_single_hold(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """B2B forgot the reserve key (TTL) while its units are still held. Even a warehouse that then takes
    the same reserve a second time must not leave the order with a double hold."""
    from app.services import _order_id_for

    key = str(uuid.uuid4())
    sku, qty = cart_with_item["sku"], cart_with_item["item"].quantity
    before = sku.active_quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    _unanswered_checkout(client, auth_headers, address, payment_method, b2b_catalog, key)
    b2b_catalog.expire_reserve_key(_b2b_idempotency_key(key, order_id, 0))

    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert response.status_code == 201, response.text
    _assert_paid_with_exact_hold(db_session, b2b_catalog, order_id, sku, qty)
    assert sku.active_quantity == before - qty


@pytest.mark.parametrize("foreign", ["extra_units_of_ordered_sku", "sku_not_in_order"])
def test_checkout_releases_leftover_holds_of_the_order_before_paid(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, seeded_catalog, foreign
):
    """Units another reserve of this order id left in B2B are returned, not carried into PAID."""
    from app.services import _order_id_for

    key = str(uuid.uuid4())
    sku, qty = cart_with_item["sku"], cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    other = sku if foreign == "extra_units_of_ordered_sku" else next(
        s for s in seeded_catalog["skus"] if s.id != sku.id
    )
    b2b_catalog.reserve(
        order_id=order_id, idempotency_key=str(uuid.uuid4()), items=[{"sku_id": other.id, "quantity": 1}]
    )
    response = checkout(client, auth_headers, address, payment_method, key=key)
    assert response.status_code == 201, response.text
    _assert_paid_with_exact_hold(db_session, b2b_catalog, order_id, sku, qty)


def test_checkout_without_confirmed_hold_state_creates_no_order(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session, monkeypatch
):
    """B2B confirmed the reserve but cannot say what it holds → no PAID; the retry finishes the order."""
    from fastapi import HTTPException

    from app.services import _order_id_for

    key = str(uuid.uuid4())
    sku, qty = cart_with_item["sku"], cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)

    def down(order_id):
        raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "down"})

    with monkeypatch.context() as m:
        m.setattr(b2b_catalog, "order_holds", down)
        assert checkout(client, auth_headers, address, payment_method, key=key).status_code == 503
    db_session.expire_all()
    assert db_session.get(Order, order_id) is None

    assert checkout(client, auth_headers, address, payment_method, key=key).status_code == 201
    _assert_paid_with_exact_hold(db_session, b2b_catalog, order_id, sku, qty)


def test_repeat_that_reserved_after_order_was_cancelled_is_released_by_worker(
    client, auth_headers, cart_with_item, address, payment_method, b2b_catalog, db_session
):
    """A reserve that belongs to a retry, not to the existing order, is returned; the order's own is kept."""
    from app.services import _order_id_for, process_pending_reserve_releases

    key = str(uuid.uuid4())
    sku, qty = cart_with_item["sku"], cart_with_item["item"].quantity
    order_id = _order_id_for(cart_with_item["item"].user_id, key)
    assert checkout(client, auth_headers, address, payment_method, key=key).status_code == 201
    items = [{"sku_id": sku.id, "quantity": 1}]
    b2b_catalog.reserve(order_id=order_id, idempotency_key=_b2b_idempotency_key(key, order_id, 1), items=items)
    db_session.add(
        PendingReserveRelease(
            order_id=order_id,
            items_json=json.dumps(items),
            epoch=1,
            state=PendingReserveRelease.STATE_HELD,
            attempts=0,
            release_after=datetime(2000, 1, 1),
            created_at=datetime(2000, 1, 1),
        )
    )
    db_session.commit()
    process_pending_reserve_releases(db_session, b2b_catalog)
    _assert_paid_with_exact_hold(db_session, b2b_catalog, order_id, sku, qty)
