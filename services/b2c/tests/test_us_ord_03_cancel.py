"""US-ORD-03: cancel order — CANCELLED / CANCEL_PENDING / 409 / IDOR 404."""

import uuid

import httpx
import pytest

from app.auth import create_access_token
from app.b2b_client import B2BClient, set_b2b_client
from app.config import settings
from app.models import CartItem, Order, OrderItem
from app.serializers import append_status_history
from app.services import retry_cancel_unreserve


def _seed_order(db_session, buyer_id, address, payment_method, sku, product, status="PAID"):
    order = Order(
        id=str(uuid.uuid4()),
        buyer_id=buyer_id,
        status=status,
        address_id=address.id,
        payment_method_id=payment_method.id,
        subtotal=sku.price,
        total=sku.price,
        number="NM-TEST",
    )
    append_status_history(order, status)
    order.items.append(
        OrderItem(
            sku_id=sku.id,
            product_id=product.id,
            name=f"{product.title} — {sku.name}",
            product_title=product.title,
            sku_name=sku.name,
            sku_code=sku.sku_code,
            quantity=1,
            unit_price=sku.price,
            line_total=sku.price,
        )
    )
    db_session.add(order)
    db_session.commit()
    return order


def test_cancel_paid_order_transitions_to_cancelled(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog
):
    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product, status="PAID")
    sku.reserved_quantity = 1
    sku.active_quantity = max(0, sku.active_quantity - 1)
    db_session.commit()
    b2b_catalog.add_hold(order.id, sku.id, 1)

    response = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == order.id
    assert body["status"] == "CANCELLED"
    assert body["status_history"][0]["status"] == "PAID"
    assert body["status_history"][-1]["status"] == "CANCELLED"
    db_session.refresh(sku)
    assert sku.reserved_quantity == 0


def test_unreserve_failure_transitions_to_cancel_pending(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog
):
    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product, status="PAID")
    b2b_catalog.fail_unreserve = True

    response = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "CANCEL_PENDING"
    assert body["status_history"][-1]["status"] == "CANCEL_PENDING"


@pytest.mark.parametrize("status", ["CREATED", "PAID", "ASSEMBLING", "DELIVERING"])
def test_cancel_allowed_until_handover(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog, status
):
    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product, status=status)
    response = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "CANCELLED"
    assert [h["status"] for h in body["status_history"]] == [status, "CANCEL_PENDING", "CANCELLED"]
    assert b2b_catalog.unreserve_calls == [
        {"order_id": order.id, "items": [{"sku_id": sku.id, "quantity": 1}]}
    ]


def test_other_user_order_returns_404(
    client, db_session, buyer_id, address, payment_method, seeded_catalog
):
    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product)
    other = create_access_token(str(uuid.uuid4()))
    response = client.post(
        f"/api/v1/orders/{order.id}/cancel",
        headers={"Authorization": f"Bearer {other}"},
    )
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "NOT_FOUND"
    assert body["message"] == "Order not found"


@pytest.mark.parametrize("status", ["DELIVERED", "CANCELLED"])
def test_cancel_after_delivery_returns_409(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog, status
):
    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product, status=status)
    response = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers)
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "CANCEL_NOT_ALLOWED"
    assert body["details"]["current_status"] == status
    assert b2b_catalog.unreserve_calls == []


def test_cancel_order_not_authorized_returns_401(
    client, db_session, buyer_id, address, payment_method, seeded_catalog
):
    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product)
    response = client.post(f"/api/v1/orders/{order.id}/cancel", headers={})
    assert response.status_code == 401


def test_cancel_with_restore_cart(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog
):
    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product)
    sku.reserved_quantity = 1
    db_session.commit()
    response = client.post(
        f"/api/v1/orders/{order.id}/cancel",
        headers=auth_headers,
        json={"restore_cart": True},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "CANCELLED"
    cart = client.get("/api/v1/cart", headers=auth_headers)
    assert len(cart.json()["items"]) == 1
    assert cart.json()["items"][0]["sku_id"] == sku.id


def _checkout(client, auth_headers, buyer_id, address, payment_method, sku, db_session, quantity=2):
    db_session.add(CartItem(user_id=buyer_id, sku_id=sku.id, quantity=quantity, unit_price_at_add=sku.price))
    db_session.commit()
    response = client.post(
        "/api/v1/orders",
        headers={**auth_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"address_id": address.id, "payment_method_id": payment_method.id},
    )
    assert response.status_code == 201
    return response.json()["id"]


def test_cancel_releases_stock_reserved_in_b2b(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog
):
    sku = seeded_catalog["skus"][0]
    before = sku.active_quantity
    order_id = _checkout(client, auth_headers, buyer_id, address, payment_method, sku, db_session)
    db_session.refresh(sku)
    assert (sku.active_quantity, sku.reserved_quantity) == (before - 2, 2)  # reserved in B2B by checkout

    response = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers)
    assert response.status_code == 200 and response.json()["status"] == "CANCELLED"
    db_session.refresh(sku)
    assert (sku.active_quantity, sku.reserved_quantity) == (before, 0)  # B2B stock came back, once
    assert b2b_catalog.unreserve_calls[0]["order_id"] == order_id


def test_buyer_rerequest_while_cancel_pending_refuses_with_current_status(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog
):
    """Canon: buyer retry during in-progress cancel is refused; warehouse retry is a separate path."""
    sku = seeded_catalog["skus"][0]
    before = sku.active_quantity
    order_id = _checkout(client, auth_headers, buyer_id, address, payment_method, sku, db_session)

    b2b_catalog.fail_unreserve = True
    pending = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers)
    assert pending.status_code == 200 and pending.json()["status"] == "CANCEL_PENDING"
    db_session.refresh(sku)
    assert sku.active_quantity == before - 2  # nothing released while B2B is failing

    buyer_retry = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers)
    assert buyer_retry.status_code == 409
    body = buyer_retry.json()
    assert body["code"] == "CANCEL_NOT_ALLOWED"
    assert body["details"]["current_status"] == "CANCEL_PENDING"
    assert len(b2b_catalog.unreserve_calls) == 1  # buyer retry must not call warehouse again

    # Internal/worker path finishes the cancel (OpenAPI: worker retries unreserve).
    b2b_catalog.fail_unreserve = False
    finished = retry_cancel_unreserve(db_session, b2b_catalog, order_id)
    assert finished["status"] == "CANCELLED"
    assert [h["status"] for h in finished["status_history"]] == ["PAID", "CANCEL_PENDING", "CANCELLED"]

    again = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers)
    assert again.status_code == 409 and again.json()["details"]["current_status"] == "CANCELLED"
    items = [{"sku_id": sku.id, "quantity": 2}]
    b2b_catalog.unreserve(order_id=order_id, items=items)  # B2B-level idempotent replay
    db_session.refresh(sku)
    assert (sku.active_quantity, sku.reserved_quantity) == (before, 0)


def test_repeated_unreserve_for_same_order_does_not_increase_stock_twice(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog
):
    """Worker retry of unreserve is idempotent per order_id (stock returned once)."""
    from fastapi import HTTPException

    sku = seeded_catalog["skus"][0]
    before = sku.active_quantity
    order_id = _checkout(client, auth_headers, buyer_id, address, payment_method, sku, db_session)

    b2b_catalog.fail_unreserve = True
    assert client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers).json()["status"] == "CANCEL_PENDING"
    b2b_catalog.fail_unreserve = False
    assert retry_cancel_unreserve(db_session, b2b_catalog, order_id)["status"] == "CANCELLED"
    # Second worker call on already-CANCELLED order is refused; B2B unreserve alone stays idempotent.
    with pytest.raises(HTTPException) as excinfo:
        retry_cancel_unreserve(db_session, b2b_catalog, order_id)
    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["details"]["current_status"] == "CANCELLED"
    items = [{"sku_id": sku.id, "quantity": 2}]
    b2b_catalog.unreserve(order_id=order_id, items=items)
    db_session.refresh(sku)
    assert (sku.active_quantity, sku.reserved_quantity) == (before, 0)


def _holds_response(url, held):
    """B2B GET /inventory/orders/{id}/holds for ``{sku_id: quantity}`` held by one reserve."""
    assert url.startswith("http://b2b.test/api/v1/inventory/orders/") and url.endswith("/holds"), url
    items = [{"sku_id": s, "quantity": q} for s, q in held.items() if q > 0]
    holds = [{"reserve_idempotency_key": str(uuid.uuid5(uuid.NAMESPACE_URL, url)), "items": items}] if items else []
    return httpx.Response(200, json={"order_id": url.split("/")[-2], "holds": holds})


def test_cancel_unreserves_via_b2b_http_endpoint(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, monkeypatch
):
    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product, status="ASSEMBLING")
    sent = []

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.append({"url": url, "json": json, "headers": headers})
        return httpx.Response(
            200, json={"order_id": json["order_id"], "status": "UNRESERVED", "processed_at": "2026-01-01T00:00:00Z"}
        )

    reads = []

    def fake_get(url, headers=None, timeout=None):
        reads.append((url, headers))
        return _holds_response(url, {})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    monkeypatch.setattr(settings, "b2b_service_key", "svc-key")
    set_b2b_client(B2BClient())
    response = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers)
    assert response.status_code == 200 and response.json()["status"] == "CANCELLED"
    assert sent == [
        {
            "url": "http://b2b.test/api/v1/inventory/unreserve",
            "json": {"order_id": order.id, "items": [{"sku_id": sku.id, "quantity": 1}]},
            "headers": {"X-Service-Key": "svc-key"},
        }
    ]
    # CANCELLED only after B2B itself reported that it holds nothing for the order.
    assert reads == [
        (f"http://b2b.test/api/v1/inventory/orders/{order.id}/holds", {"X-Service-Key": "svc-key"})
    ]


@pytest.mark.parametrize("failure", ["connect_error", "server_error", "conflict"])
def test_b2b_http_unreserve_failure_keeps_cancel_pending(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, monkeypatch, failure
):
    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product, status="PAID")

    def fake_post(url, json=None, headers=None, timeout=None):
        if failure == "connect_error":
            raise httpx.ConnectError("down")
        return httpx.Response(500 if failure == "server_error" else 409, json={"code": "unreserve_conflict"})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", lambda url, **_: _holds_response(url, {sku.id: 1}))
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    set_b2b_client(B2BClient())
    response = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["status"] == "CANCEL_PENDING"
    assert response.json()["status_history"][-1]["status"] == "CANCEL_PENDING"


def test_cancel_pending_does_not_restore_cart_until_cancelled(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog
):
    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product, status="PAID")
    b2b_catalog.fail_unreserve = True
    pending = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers, json={"restore_cart": True})
    assert pending.json()["status"] == "CANCEL_PENDING"
    assert client.get("/api/v1/cart", headers=auth_headers).json()["items"] == []
    # Buyer cannot finish cancel while pending; cart restore only after worker completes to CANCELLED.
    refused = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers, json={"restore_cart": True})
    assert refused.status_code == 409 and refused.json()["details"]["current_status"] == "CANCEL_PENDING"
    assert client.get("/api/v1/cart", headers=auth_headers).json()["items"] == []
    b2b_catalog.fail_unreserve = False
    assert retry_cancel_unreserve(db_session, b2b_catalog, order.id)["status"] == "CANCELLED"
    assert client.get("/api/v1/cart", headers=auth_headers).json()["items"] == []


def test_cancelled_order_address_has_no_null_optional_fields(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog
):
    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    address.apartment = None
    address.comment = None
    db_session.commit()
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product, status="PAID")
    body = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers).json()
    assert None not in body["address"].values()
    assert "apartment" not in body["address"] and "comment" not in body["address"]


def test_async_unreserve_retry_completes_without_buyer_request(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog
):
    """When B2B recovers, internal/background retry finishes CANCEL_PENDING without a new buyer cancel."""
    from app.config import settings
    from app.models import Order

    sku = seeded_catalog["skus"][0]
    before = sku.active_quantity
    order_id = _checkout(client, auth_headers, buyer_id, address, payment_method, sku, db_session)

    b2b_catalog.fail_unreserve = True
    pending = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers)
    assert pending.status_code == 200 and pending.json()["status"] == "CANCEL_PENDING"

    # Buyer must not be involved; B2B comes back and the worker/internal path completes cancel.
    b2b_catalog.fail_unreserve = False
    worker = client.post(
        "/api/v1/internal/orders/retry-cancels",
        headers={"X-Service-Key": settings.service_key},
    )
    assert worker.status_code == 200
    body = worker.json()
    assert order_id in body["cancelled_order_ids"]
    assert body["count"] >= 1

    db_session.expire_all()
    assert db_session.get(Order, order_id).status == "CANCELLED"
    db_session.refresh(sku)
    assert (sku.active_quantity, sku.reserved_quantity) == (before, 0)
    # Still no successful buyer retry path — only the original failing cancel + worker unreserve.
    assert len(b2b_catalog.unreserve_calls) == 2


def test_pending_cancel_batch_continues_after_one_failure(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog
):
    """One CANCEL_PENDING failure must not stop the rest of process_pending_cancel_retries."""
    from fastapi import HTTPException

    from app.services import process_pending_cancel_retries

    sku = seeded_catalog["skus"][0]
    first = _checkout(client, auth_headers, buyer_id, address, payment_method, sku, db_session, quantity=1)
    second = _checkout(client, auth_headers, buyer_id, address, payment_method, sku, db_session, quantity=1)

    b2b_catalog.fail_unreserve = True
    assert client.post(f"/api/v1/orders/{first}/cancel", headers=auth_headers).json()["status"] == "CANCEL_PENDING"
    assert client.post(f"/api/v1/orders/{second}/cancel", headers=auth_headers).json()["status"] == "CANCEL_PENDING"

    b2b_catalog.fail_unreserve = False
    original = b2b_catalog.unreserve

    def wrapped(*, order_id, items):
        if order_id == first:
            raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "still down"})
        return original(order_id=order_id, items=items)

    b2b_catalog.unreserve = wrapped  # type: ignore[method-assign]
    cancelled = process_pending_cancel_retries(db_session, b2b_catalog)
    assert second in cancelled
    assert first not in cancelled
    assert client.get(f"/api/v1/orders/{second}", headers=auth_headers).json()["status"] == "CANCELLED"
    assert client.get(f"/api/v1/orders/{first}", headers=auth_headers).json()["status"] == "CANCEL_PENDING"


def test_cancel_stays_pending_when_b2b_still_holds_part(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog
):
    """If B2B still holds part of the reservation (MISMATCH), cancel stays CANCEL_PENDING."""
    from fastapi import HTTPException

    sku = seeded_catalog["skus"][0]
    order_id = _checkout(client, auth_headers, buyer_id, address, payment_method, sku, db_session, quantity=2)

    def partial_hold(*, order_id, items):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "unreserve_conflict",
                "message": "partial",
                "details": {
                    "skus": [
                        {
                            "sku_id": items[0]["sku_id"],
                            "reason": "RESERVATION_MISMATCH",
                            "requested": items[0]["quantity"],
                            "available": 1,
                        }
                    ]
                },
            },
        )

    b2b_catalog.unreserve = partial_hold  # type: ignore[method-assign]
    body = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers).json()
    assert body["status"] == "CANCEL_PENDING"
    assert client.get(f"/api/v1/orders/{order_id}", headers=auth_headers).json()["status"] == "CANCEL_PENDING"


def test_concurrent_cancel_one_wins_other_409(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog
):
    """Atomic CANCEL_PENDING claim: second cancel sees non-cancellable → 409; one history entry."""
    import json

    sku = seeded_catalog["skus"][0]
    order_id = _checkout(client, auth_headers, buyer_id, address, payment_method, sku, db_session, quantity=1)

    first = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers)
    assert first.status_code == 200
    assert first.json()["status"] in {"CANCELLED", "CANCEL_PENDING"}

    second = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers)
    assert second.status_code == 409
    assert second.json()["code"] == "CANCEL_NOT_ALLOWED"

    db_session.expire_all()
    order = db_session.get(Order, order_id)
    history = json.loads(order.status_history_json or "[]")
    pending_entries = [h for h in history if h.get("status") == "CANCEL_PENDING"]
    assert len(pending_entries) == 1


def test_cancel_retry_completes_after_long_outage(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog
):
    """attempts=10000 must not overflow backoff; worker still completes cancel when B2B recovers."""
    from datetime import datetime, timedelta, timezone

    from app.models import PendingReserveRelease
    from app.services import _cancel_backoff_seconds, process_pending_cancel_retries, process_pending_reserve_releases

    # Cap exponent so huge attempt counts stay finite.
    assert _cancel_backoff_seconds(10000) == _cancel_backoff_seconds(31)
    assert _cancel_backoff_seconds(10000) <= settings.cancel_retry_max_seconds

    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    order_id = _checkout(client, auth_headers, buyer_id, address, payment_method, sku, db_session, quantity=1)

    b2b_catalog.fail_unreserve = True
    assert client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers).json()["status"] == "CANCEL_PENDING"

    order = db_session.get(Order, order_id)
    order.cancel_attempts = 10000
    order.cancel_next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()

    b2b_catalog.fail_unreserve = False
    cancelled = process_pending_cancel_retries(db_session, b2b_catalog)
    assert order_id in cancelled
    assert client.get(f"/api/v1/orders/{order_id}", headers=auth_headers).json()["status"] == "CANCELLED"

    # Same backoff helper for PendingReserveRelease requeue after long outage.
    pending_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db_session.add(
        PendingReserveRelease(
            order_id=pending_id,
            items_json=__import__("json").dumps([{"sku_id": sku.id, "quantity": 1}]),
            epoch=0,
            attempts=10000,
            release_after=now - timedelta(seconds=1),
            created_at=now,
        )
    )
    db_session.commit()
    # No Order row → worker releases.
    released = process_pending_reserve_releases(db_session, b2b_catalog)
    assert pending_id in released


def test_worker_tick_during_buyer_cancel_single_unreserve_single_history(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, b2b_catalog, monkeypatch
):
    """Buyer cancel lease covers in-flight unreserve: worker must not double-unreserve or double-history."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from app.services import process_pending_cancel_retries

    sku = seeded_catalog["skus"][0]
    order_id = _checkout(client, auth_headers, buyer_id, address, payment_method, sku, db_session)
    entered = threading.Barrier(2)
    release_buyer = threading.Event()
    real_unreserve = b2b_catalog.unreserve

    def slow_unreserve(*, order_id, items):
        entered.wait(timeout=10)
        assert release_buyer.wait(timeout=20)
        return real_unreserve(order_id=order_id, items=items)

    b2b_catalog.unreserve = slow_unreserve  # type: ignore[method-assign]
    outcomes: dict[str, object] = {}

    def buyer_cancel():
        outcomes["cancel"] = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_headers)

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(buyer_cancel)
        entered.wait(timeout=10)
        # Worker tick while buyer holds the cancel lease — must skip (next_retry_at in future).
        outcomes["worker"] = process_pending_cancel_retries(db_session, b2b_catalog)
        release_buyer.set()
        fut.result(timeout=30)

    cancel_resp = outcomes["cancel"]
    assert cancel_resp.status_code == 200, cancel_resp.text
    assert cancel_resp.json()["status"] == "CANCELLED"
    assert outcomes["worker"] == []
    assert len(b2b_catalog.unreserve_calls) == 1
    history = cancel_resp.json()["status_history"]
    assert [h["status"] for h in history] == ["PAID", "CANCEL_PENDING", "CANCELLED"]
    assert sum(1 for h in history if h["status"] == "CANCELLED") == 1


def test_order_response_omits_optional_null_fields(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog
):
    """OrderResponse: optional unset fields are omitted, not serialized as null."""
    from app.schemas import OrderResponse

    sku = seeded_catalog["skus"][0]
    product = seeded_catalog["products"][0]
    address.apartment = None
    address.comment = None
    address.region = None
    db_session.commit()
    order = _seed_order(db_session, buyer_id, address, payment_method, sku, product, status="PAID")
    order.comment = None
    order.cancel_reason = None
    order.delivered_at = None
    db_session.commit()

    body = client.get(f"/api/v1/orders/{order.id}", headers=auth_headers).json()
    OrderResponse.model_validate(body)
    assert "comment" not in body
    assert "cancel_reason" not in body
    assert "delivered_at" not in body
    assert None not in body.values()
    assert "apartment" not in body["address"]
    assert "comment" not in body["address"]
    assert "region" not in body["address"]

    cancelled = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers).json()
    OrderResponse.model_validate(cancelled)
    assert cancelled["status"] == "CANCELLED"
    assert None not in cancelled.values()


def _seed_two_line_order(db_session, buyer_id, address, payment_method, seeded_catalog):
    sku_a, sku_b = seeded_catalog["skus"][0], seeded_catalog["skus"][1]
    product_a = next(p for p in seeded_catalog["products"] if p.id == sku_a.product_id)
    product_b = next(p for p in seeded_catalog["products"] if p.id == sku_b.product_id)
    order = _seed_order(db_session, buyer_id, address, payment_method, sku_a, product_a, status="PAID")
    order.items.append(
        OrderItem(
            sku_id=sku_b.id,
            product_id=product_b.id,
            name=f"{product_b.title} — {sku_b.name}",
            product_title=product_b.title,
            sku_name=sku_b.name,
            sku_code=sku_b.sku_code,
            quantity=2,
            unit_price=sku_b.price,
            line_total=sku_b.price * 2,
        )
    )
    db_session.commit()
    return order, sku_a, sku_b


def _not_found_for(sku_id, quantity):
    return httpx.Response(
        409,
        json={
            "code": "unreserve_conflict",
            "message": "Active reservation not found or smaller than requested",
            "details": {
                "skus": [
                    {"sku_id": sku_id, "reason": "RESERVATION_NOT_FOUND", "requested": quantity, "available": 0}
                ]
            },
        },
    )


def test_cancel_not_completed_while_b2b_409_lists_only_some_lines(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, monkeypatch
):
    """B2B 409 lists only the line without a hold; the other line is still held.

    The order must not become CANCELLED on that 409: B2C re-sends the still-held line, and only its
    200 completes the cancel. If that release fails, the order stays CANCEL_PENDING.
    """
    order, sku_a, sku_b = _seed_two_line_order(db_session, buyer_id, address, payment_method, seeded_catalog)
    sent = []
    second_answer = {"status": 503}
    b_released = {"done": False}

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.append(json["items"])
        skus = {i["sku_id"] for i in json["items"]}
        if sku_a.id in skus:
            return _not_found_for(sku_a.id, 1)  # line A: no live hold; line B still held
        if second_answer["status"] == 200:
            b_released["done"] = True
            return httpx.Response(200, json={"order_id": json["order_id"], "status": "UNRESERVED"})
        return httpx.Response(503, json={"code": "down"})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", lambda url, **_: _holds_response(url, {sku_b.id: 0 if b_released["done"] else 2}))
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    set_b2b_client(B2BClient())

    body = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers).json()
    assert body["status"] == "CANCEL_PENDING"
    assert sent[-1] == [{"sku_id": sku_b.id, "quantity": 2}]

    # B2B recovers: the background retry releases the held line and only then completes the cancel.
    second_answer["status"] = 200
    db_session.expire_all()
    stored = db_session.get(Order, order.id)
    stored.cancel_next_retry_at = None
    db_session.commit()
    retry_cancel_unreserve(db_session, B2BClient(), order.id)
    db_session.expire_all()
    assert db_session.get(Order, order.id).status == "CANCELLED"
    assert sent[-1] == [{"sku_id": sku_b.id, "quantity": 2}]  # exactly the line B2B still held


def test_cancel_completes_when_every_line_reports_reservation_not_found(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, monkeypatch
):
    """409 with RESERVATION_NOT_FOUND for every requested line = hold already released → CANCELLED."""
    order, sku_a, sku_b = _seed_two_line_order(db_session, buyer_id, address, payment_method, seeded_catalog)

    def fake_post(url, json=None, headers=None, timeout=None):
        return httpx.Response(
            409,
            json={
                "code": "unreserve_conflict",
                "message": "gone",
                "details": {
                    "skus": [
                        {"sku_id": i["sku_id"], "reason": "RESERVATION_NOT_FOUND", "requested": i["quantity"], "available": 0}
                        for i in json["items"]
                    ]
                },
            },
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", lambda url, **_: _holds_response(url, {}))
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    set_b2b_client(B2BClient())
    body = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers).json()
    assert body["status"] == "CANCELLED"


class _StatefulB2BInventory:
    """Mirrors B2B POST /inventory/unreserve, including its idempotency journal.

    All-or-nothing; 409 lists only problem lines with ``available``. Like B2B, an applied keyless request
    is journaled per line by its normalized body: repeating an identical body replays the saved 200 and
    releases nothing (no reserves happen here, so a line's hold never gets a new generation). A request
    with ``idempotency_key`` is journaled under that key instead.
    """

    def __init__(self, holds):
        self.holds = dict(holds)
        self.up = True
        self.sent = []
        self._applied_lines = {}
        self._applied_keys = {}

    def get(self, url, headers=None, timeout=None):
        """GET /inventory/orders/{id}/holds: what is really held, whatever was confirmed before."""
        return _holds_response(url, self.holds) if self.up else httpx.Response(503, json={"code": "down"})

    def post(self, url, json=None, headers=None, timeout=None):
        assert url.endswith("/api/v1/inventory/unreserve"), url
        self.sent.append(json["items"])
        if not self.up:
            return httpx.Response(503, json={"code": "down"})
        requested = {}
        for item in json["items"]:
            requested[item["sku_id"]] = requested.get(item["sku_id"], 0) + int(item["quantity"])
        body_key = tuple(sorted(requested.items()))
        key = json.get("idempotency_key")
        if key is not None:
            if key in self._applied_keys:
                return httpx.Response(200, json=self._applied_keys[key])
            lines = dict(requested)
        else:
            lines = {s: q for s, q in requested.items() if (s, body_key) not in self._applied_lines}
            if not lines:
                return httpx.Response(200, json=self._applied_lines[(min(requested), body_key)])
        problems = []
        for sku_id, qty in lines.items():
            held = self.holds.get(sku_id, 0)
            if held == 0:
                problems.append({"sku_id": sku_id, "reason": "RESERVATION_NOT_FOUND", "requested": qty, "available": 0})
            elif held < qty:
                problems.append({"sku_id": sku_id, "reason": "RESERVATION_MISMATCH", "requested": qty, "available": held})
        saved = {"order_id": json["order_id"], "status": "UNRESERVED", "processed_at": f"t{len(self.sent)}"}
        if not all(self.holds.get(s, 0) == 0 for s in lines):
            if problems:
                return httpx.Response(
                    409, json={"code": "unreserve_conflict", "message": "mismatch", "details": {"skus": problems}}
                )
            for sku_id, qty in lines.items():
                self.holds[sku_id] -= qty
        if key is not None:
            self._applied_keys[key] = saved
        else:
            for sku_id in lines:
                self._applied_lines[(sku_id, body_key)] = saved
        return httpx.Response(200, json=saved)


def test_background_cancel_retry_releases_remainder_of_partially_released_line(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, monkeypatch
):
    """Cancel fails (B2B down); meanwhile part of one line's hold was already released in B2B.

    The background retry must release exactly what is still held and finish the cancel — not resend the
    full quantities forever (B2B answers RESERVATION_MISMATCH to those) and leave the rest reserved.
    """
    from app.services import process_pending_cancel_retries

    order, sku_a, sku_b = _seed_two_line_order(db_session, buyer_id, address, payment_method, seeded_catalog)
    b2b = _StatefulB2BInventory({sku_a.id: 1, sku_b.id: 2})
    monkeypatch.setattr(httpx, "post", b2b.post)
    monkeypatch.setattr(httpx, "get", b2b.get)
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    set_b2b_client(B2BClient())

    b2b.up = False
    body = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers).json()
    assert body["status"] == "CANCEL_PENDING"

    # One unit of line B was already released in B2B; B2B is reachable again.
    b2b.holds[sku_b.id] = 1
    b2b.up = True
    db_session.expire_all()
    db_session.get(Order, order.id).cancel_next_retry_at = None
    db_session.commit()

    assert order.id in process_pending_cancel_retries(db_session, B2BClient())
    db_session.expire_all()
    assert db_session.get(Order, order.id).status == "CANCELLED"
    assert b2b.holds == {sku_a.id: 0, sku_b.id: 0}
    assert sorted((i["sku_id"], i["quantity"]) for i in b2b.sent[-1]) == sorted([(sku_a.id, 1), (sku_b.id, 1)])


def test_cancel_retry_with_unusable_mismatch_stays_pending(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, monkeypatch
):
    """B2B keeps refusing and still holds stock → stays CANCEL_PENDING."""
    order, sku_a, sku_b = _seed_two_line_order(db_session, buyer_id, address, payment_method, seeded_catalog)

    def fake_post(url, json=None, headers=None, timeout=None):
        return httpx.Response(
            409,
            json={
                "code": "unreserve_conflict",
                "message": "mismatch",
                "details": {"skus": [{"sku_id": sku_b.id, "reason": "RESERVATION_MISMATCH", "requested": 2}]},
            },
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", lambda url, **_: _holds_response(url, {sku_b.id: 1}))
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    set_b2b_client(B2BClient())
    body = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers).json()
    assert body["status"] == "CANCEL_PENDING"


def test_cancel_releases_remainder_equal_to_an_earlier_release_that_b2b_journaled(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, monkeypatch
):
    """B2B already released part of the hold and saved that 200; the remainder equals the released part.

    Order holds A:1, B:2. Earlier releases {A:1} and {B:1} were applied and journaled by B2B. The cancel's
    narrowed request "release the remaining B:1" has the same body as the earlier {B:1}: sent as is, B2B
    would answer with the saved confirmation and release nothing. The order may become CANCELLED only once
    B2B holds nothing for it.
    """
    order, sku_a, sku_b = _seed_two_line_order(db_session, buyer_id, address, payment_method, seeded_catalog)
    b2b = _StatefulB2BInventory({sku_a.id: 1, sku_b.id: 2})
    earlier_b = {"order_id": order.id, "items": [{"sku_id": sku_b.id, "quantity": 1}]}
    assert b2b.post("http://b2b.test/api/v1/inventory/unreserve", json={"order_id": order.id, "items": [{"sku_id": sku_a.id, "quantity": 1}]}).status_code == 200
    first_b = b2b.post("http://b2b.test/api/v1/inventory/unreserve", json=earlier_b)
    assert first_b.status_code == 200
    assert b2b.holds == {sku_a.id: 0, sku_b.id: 1}
    # The B2B journal really replays that body: the same keyless request releases nothing.
    assert b2b.post("http://b2b.test/api/v1/inventory/unreserve", json=earlier_b).json() == first_b.json()
    assert b2b.holds == {sku_a.id: 0, sku_b.id: 1}

    monkeypatch.setattr(httpx, "post", b2b.post)
    monkeypatch.setattr(httpx, "get", b2b.get)
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    set_b2b_client(B2BClient())
    body = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers).json()

    assert body["status"] == "CANCELLED"
    assert b2b.holds == {sku_a.id: 0, sku_b.id: 0}
    # Sent: full request (409) → the remainder B2B reports, B:1, as a new release.
    assert b2b.sent[-1] == [{"sku_id": sku_b.id, "quantity": 1}]
    db_session.expire_all()
    assert db_session.get(Order, order.id).status == "CANCELLED"


def test_cancel_stays_pending_while_b2b_answers_remainder_with_old_confirmation(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, monkeypatch
):
    """If the remainder request is still answered with a saved confirmation and B2B keeps holding stock,
    the next check sees the hold → the order must not be CANCELLED (stays CANCEL_PENDING)."""
    order, sku_a, sku_b = _seed_two_line_order(db_session, buyer_id, address, payment_method, seeded_catalog)
    b2b = _StatefulB2BInventory({sku_a.id: 0, sku_b.id: 1})
    original_post = b2b.post

    def stale_post(url, json=None, headers=None, timeout=None):
        if json.get("idempotency_key") is not None:  # B2B ignores the key and replays an old 200
            b2b.sent.append(json["items"])
            return httpx.Response(200, json={"order_id": json["order_id"], "status": "UNRESERVED"})
        return original_post(url, json=json, headers=headers, timeout=timeout)

    monkeypatch.setattr(httpx, "post", stale_post)
    monkeypatch.setattr(httpx, "get", b2b.get)
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    set_b2b_client(B2BClient())
    body = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers).json()
    assert body["status"] == "CANCEL_PENDING"
    assert b2b.holds[sku_b.id] == 1


@pytest.mark.parametrize("extra", ["more_units_of_ordered_sku", "sku_not_in_order"])
def test_cancel_releases_units_held_beyond_the_order(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, monkeypatch, extra
):
    """B2B holds MORE for the order than the order says. Releasing the order's own quantities is answered
    with 200 but leaves stock held: CANCELLED may only be written once B2B reports nothing for the order."""
    order, sku_a, sku_b = _seed_two_line_order(db_session, buyer_id, address, payment_method, seeded_catalog)
    other = str(uuid.uuid4())
    holds = {sku_a.id: 1, sku_b.id: 2}
    if extra == "more_units_of_ordered_sku":
        holds[sku_b.id] = 5
    else:
        holds[other] = 3
    b2b = _StatefulB2BInventory(holds)
    monkeypatch.setattr(httpx, "post", b2b.post)
    monkeypatch.setattr(httpx, "get", b2b.get)
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    set_b2b_client(B2BClient())

    body = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers).json()
    assert sum(b2b.holds.values()) == 0, "CANCELLED must mean that nothing is held"
    assert body["status"] == "CANCELLED"
    assert len(b2b.sent) == 2
    assert b2b.sent[1] == [
        {"sku_id": sku_b.id, "quantity": 3} if extra == "more_units_of_ordered_sku" else {"sku_id": other, "quantity": 3}
    ]


@pytest.mark.parametrize("obstacle", ["release_fails", "holds_unreadable"])
def test_cancel_with_extra_hold_stays_pending_until_nothing_is_held(
    client, auth_headers, db_session, buyer_id, address, payment_method, seeded_catalog, monkeypatch, obstacle
):
    """The extra units cannot be released (or B2B cannot say what it holds) → CANCEL_PENDING, never
    CANCELLED with stock still held. The background retry finishes the cancel when B2B recovers."""
    from app.services import process_pending_cancel_retries

    order, sku_a, sku_b = _seed_two_line_order(db_session, buyer_id, address, payment_method, seeded_catalog)
    b2b = _StatefulB2BInventory({sku_a.id: 1, sku_b.id: 4})
    broken = {"on": True}

    def post(url, json=None, headers=None, timeout=None):
        if broken["on"] and obstacle == "release_fails" and len(b2b.sent) >= 1:
            return httpx.Response(503, json={"code": "down"})
        return b2b.post(url, json=json, headers=headers, timeout=timeout)

    def get(url, headers=None, timeout=None):
        if broken["on"] and obstacle == "holds_unreadable":
            return httpx.Response(200, json={"unexpected": True})
        return b2b.get(url)

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    set_b2b_client(B2BClient())
    body = client.post(f"/api/v1/orders/{order.id}/cancel", headers=auth_headers).json()
    assert b2b.holds[sku_b.id] == 2  # the order's own 2 units went, 2 extra are still held
    assert body["status"] == "CANCEL_PENDING"

    broken["on"] = False
    db_session.expire_all()
    db_session.get(Order, order.id).cancel_next_retry_at = None
    db_session.commit()
    assert order.id in process_pending_cancel_retries(db_session, B2BClient())
    assert sum(b2b.holds.values()) == 0
    db_session.expire_all()
    assert db_session.get(Order, order.id).status == "CANCELLED"
