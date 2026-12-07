"""US-CART-03: buyer cart — guest (X-Session-Id) + JWT, B2B enrich, merge MAX."""

import uuid

import httpx
import pytest

from app.auth import hash_password
from app.b2b_client import B2BClient, HttpB2BCatalogApi, set_b2b_client
from app.models import Buyer, CartItem
from app.config import settings


@pytest.fixture()
def login_password(db_session, buyer_id):
    buyer = db_session.get(Buyer, buyer_id)
    buyer.password_hash = hash_password("correct-horse")
    db_session.commit()
    return {"email": buyer.email, "password": "correct-horse"}


def test_add_sku_increments_quantity_if_already_in_cart(client, auth_headers, cart_with_item):
    sku = cart_with_item["sku"]
    before = int(cart_with_item["item"].quantity)
    response = client.post(
        "/api/v1/cart/items",
        json={"sku_id": sku.id, "quantity": 1},
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["items"][0]["quantity"] == before + 1
    assert body["items_count"] == before + 1


def test_get_cart_enriched_with_b2b_data(client, auth_headers, cart_with_item):
    response = client.get("/api/v1/cart", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["quantity"] == cart_with_item["item"].quantity
    assert item["product_id"] == cart_with_item["product"].id
    assert item["name"] == f"{cart_with_item['product'].title} — {cart_with_item['sku'].name}"
    assert item["sku_code"] == cart_with_item["sku"].sku_code
    assert item["unit_price"] == cart_with_item["sku"].price
    assert item["unit_price_at_add"] == cart_with_item["item"].unit_price_at_add
    assert item["line_total"] == cart_with_item["sku"].price * cart_with_item["item"].quantity
    assert item["available_quantity"] == cart_with_item["sku"].active_quantity
    assert item["is_available"] is True
    assert item["unavailable_reason"] is None
    assert item["image"]["url"] == cart_with_item["sku"].images[0].url
    assert body["subtotal"] == item["line_total"]
    assert body["total_amount"] == body["subtotal"]
    assert body["is_valid"] is True


def test_get_cart_enriched_with_b2b_data_session(client, guest_cart_item):
    response = client.get(
        "/api/v1/cart",
        headers={"X-Session-Id": guest_cart_item["session_id"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == 1
    assert body["items"][0]["product_id"] == guest_cart_item["product"].id
    assert body["items"][0]["unit_price"] == guest_cart_item["sku"].price


def test_unavailable_sku_shown_with_reason(client, auth_headers, cart_with_item, db_session):
    sku = cart_with_item["sku"]
    sku.active_quantity = 0
    db_session.commit()

    response = client.get("/api/v1/cart", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["is_available"] is False
    assert item["unavailable_reason"] == "OUT_OF_STOCK"
    assert item["available_quantity"] == 0
    assert item["line_total"] == 0
    assert body["subtotal"] == 0
    assert body["total_amount"] == 0
    assert body["is_valid"] is False


def _seed_merge_carts(db_session, buyer_id, session_id, seeded_catalog):
    sku1, sku2 = seeded_catalog["skus"]
    db_session.add_all(
        [
            CartItem(user_id=buyer_id, sku_id=sku1.id, quantity=1, unit_price_at_add=sku1.price),
            CartItem(session_id=session_id, sku_id=sku1.id, quantity=3, unit_price_at_add=sku1.price),
            CartItem(session_id=session_id, sku_id=sku2.id, quantity=2, unit_price_at_add=sku2.price),
        ]
    )
    db_session.commit()
    return sku1, sku2


def test_guest_cart_merged_on_login(client, buyer_id, db_session, seeded_catalog, session_id, login_password):
    sku1, sku2 = _seed_merge_carts(db_session, buyer_id, session_id, seeded_catalog)
    login = client.post(
        "/api/v1/auth/login",
        json={"email": login_password["email"], "password": login_password["password"]},
        headers={"X-Session-Id": session_id},
    )
    assert login.status_code == 200
    tokens = login.json()
    assert tokens["user_id"] == buyer_id
    assert tokens["token_type"] == "Bearer" and tokens["expires_in"] > 0
    assert tokens["refresh_token"]

    cart = client.get("/api/v1/cart", headers={"Authorization": f"Bearer {tokens['access_token']}"}).json()
    quantities = {i["sku_id"]: i["quantity"] for i in cart["items"]}
    assert quantities == {sku1.id: 3, sku2.id: 2}  # MAX(1, 3) for the shared SKU; guest-only line moved
    # the guest cart is gone
    guest = client.get("/api/v1/cart", headers={"X-Session-Id": session_id}).json()
    assert guest["items"] == []


def test_login_without_session_does_not_touch_guest_carts(
    client, buyer_id, db_session, seeded_catalog, session_id, login_password
):
    _seed_merge_carts(db_session, buyer_id, session_id, seeded_catalog)
    login = client.post(
        "/api/v1/auth/login",
        json={"email": login_password["email"], "password": login_password["password"]},
    )
    assert login.status_code == 200
    guest = client.get("/api/v1/cart", headers={"X-Session-Id": session_id}).json()
    assert len(guest["items"]) == 2


def test_login_rejects_bad_credentials_and_invalid_body(client, login_password, session_id, db_session):
    wrong = client.post(
        "/api/v1/auth/login",
        json={"email": login_password["email"], "password": "wrong-password"},
        headers={"X-Session-Id": session_id},
    )
    assert wrong.status_code == 401
    unknown = client.post(
        "/api/v1/auth/login", json={"email": "nobody@example.com", "password": "whatever123"}
    )
    assert unknown.status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": login_password["email"]}).status_code == 400


def test_explicit_merge_endpoint_keeps_max_quantity(
    client, auth_headers, buyer_id, db_session, seeded_catalog, session_id
):
    sku1, sku2 = _seed_merge_carts(db_session, buyer_id, session_id, seeded_catalog)
    response = client.post("/api/v1/cart/merge", headers={**auth_headers, "X-Session-Id": session_id})
    assert response.status_code == 200
    quantities = {i["sku_id"]: i["quantity"] for i in response.json()["items"]}
    assert quantities == {sku1.id: 3, sku2.id: 2}


def test_success_cart_validation(client, auth_headers, cart_with_item):
    response = client.post("/api/v1/cart/validate", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["is_valid"]
    assert body["issues"] == []


def test_validate_reports_price_changed(client, auth_headers, cart_with_item, db_session):
    sku = cart_with_item["sku"]
    old = cart_with_item["item"].unit_price_at_add
    sku.price = old + 500
    db_session.commit()
    response = client.post("/api/v1/cart/validate", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert not body["is_valid"]
    assert body["issues"][0]["type"] == "PRICE_CHANGED"
    assert body["issues"][0]["old_value"] == old
    assert body["issues"][0]["new_value"] == sku.price


def test_clear_cart_returns_204(client, auth_headers, cart_with_item):
    response = client.delete("/api/v1/cart", headers=auth_headers)
    assert response.status_code == 204
    response = client.get("/api/v1/cart", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_delete_cart_item_returns_updated_cart(client, auth_headers, cart_with_item):
    sku = cart_with_item["sku"]
    response = client.delete(f"/api/v1/cart/items/{sku.id}", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_update_cart_item_quantity_returns_updated_cart(client, auth_headers, cart_with_item):
    sku = cart_with_item["sku"]
    new_quantity = sku.active_quantity - 1
    response = client.patch(
        f"/api/v1/cart/items/{sku.id}",
        json={"quantity": new_quantity},
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert response.json()["items"][0]["quantity"] == new_quantity


def test_merge_without_auth_returns_401(client, guest_cart_item):
    response = client.post(
        "/api/v1/cart/merge",
        headers={"X-Session-Id": guest_cart_item["session_id"]},
    )
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"


def test_missing_identity_returns_400(client):
    response = client.get("/api/v1/cart")
    assert response.status_code == 400
    assert response.json()["code"] == "MISSING_CART_IDENTITY"


def test_blocked_product_unavailable_reason(client, auth_headers, cart_with_item, db_session):
    product = cart_with_item["product"]
    product.status = "HARD_BLOCKED"
    db_session.commit()
    response = client.get("/api/v1/cart", headers=auth_headers)
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["is_available"] is False
    assert item["unavailable_reason"] == "PRODUCT_BLOCKED"
    assert response.json()["total_amount"] == 0


def test_cart_reads_live_b2b_price_without_touching_b2c_tables(
    client, auth_headers, cart_with_item, b2b_catalog, db_session
):
    sku = cart_with_item["sku"]
    local_price = sku.price
    b2b_catalog.prices[sku.id] = local_price + 777  # B2B price change only

    item = client.get("/api/v1/cart", headers=auth_headers).json()["items"][0]
    assert item["unit_price"] == local_price + 777
    assert item["unit_price_at_add"] == local_price
    assert item["line_total"] == (local_price + 777) * item["quantity"]
    db_session.refresh(sku)
    assert sku.price == local_price  # B2C DB was never edited

    validation = client.post("/api/v1/cart/validate", headers=auth_headers).json()
    assert validation["issues"][0]["type"] == "PRICE_CHANGED"
    assert validation["issues"][0]["new_value"] == local_price + 777


def test_cart_reads_live_b2b_stock(client, auth_headers, cart_with_item, b2b_catalog, db_session):
    sku = cart_with_item["sku"]
    b2b_catalog.stock[sku.id] = 0
    item = client.get("/api/v1/cart", headers=auth_headers).json()["items"][0]
    assert item["is_available"] is False
    assert item["unavailable_reason"] == "OUT_OF_STOCK"
    db_session.refresh(sku)
    assert sku.active_quantity > 0

    b2b_catalog.stock[sku.id] = 1  # less than the 2 in the cart but > 0
    other_sku_stock = client.get("/api/v1/cart", headers=auth_headers).json()["items"][0]
    assert other_sku_stock["available_quantity"] == 1
    assert other_sku_stock["is_available"] is False
    issue = client.post("/api/v1/cart/validate", headers=auth_headers).json()["issues"][0]
    assert issue["type"] == "QUANTITY_REDUCED"


def test_cart_requests_b2b_in_one_batch_for_all_lines(
    client, auth_headers, buyer_id, db_session, seeded_catalog, b2b_catalog
):
    sku1, sku2 = seeded_catalog["skus"]
    db_session.add_all(
        [
            CartItem(user_id=buyer_id, sku_id=sku1.id, quantity=1, unit_price_at_add=sku1.price),
            CartItem(user_id=buyer_id, sku_id=sku2.id, quantity=1, unit_price_at_add=sku2.price),
        ]
    )
    db_session.commit()
    client.get("/api/v1/cart", headers=auth_headers)
    assert len(b2b_catalog.calls) == 1
    assert sorted(b2b_catalog.calls[0]) == sorted(seeded_catalog["products"][i].id for i in (0, 1))


def test_http_catalog_client_calls_b2b_batch_endpoint(
    client, auth_headers, cart_with_item, b2b_catalog, monkeypatch
):
    sent = []

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.append({"url": url, "json": json, "headers": headers})
        return httpx.Response(200, json=b2b_catalog.cart_batch_products(json["product_ids"]))

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    monkeypatch.setattr(settings, "b2b_service_key", "svc-key")
    set_b2b_client(B2BClient())  # default client: real HTTP adapter

    response = client.get("/api/v1/cart", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["items"][0]["is_available"] is True
    assert len(sent) == 1
    assert sent[0]["url"] == "http://b2b.test/api/v1/public/products/cart-batch"
    assert sent[0]["json"] == {"product_ids": [cart_with_item["product"].id]}
    assert sent[0]["headers"] == {"X-Service-Key": "svc-key"}


@pytest.mark.parametrize("failure", ["status", "network"])
def test_http_catalog_client_maps_b2b_failure_to_503(failure, monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        if failure == "network":
            raise httpx.ConnectError("down")
        return httpx.Response(500)

    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(Exception) as excinfo:
        HttpB2BCatalogApi().cart_batch_products([str(uuid.uuid4())])
    assert excinfo.value.status_code == 503
    assert excinfo.value.detail["code"] == "B2B_UNAVAILABLE"


def test_add_requires_moderated_product(client, auth_headers, seeded_catalog, b2b_catalog, db_session):
    product, other = seeded_catalog["products"]
    sku, other_sku = seeded_catalog["skus"]
    b2b_catalog.expose_hidden = True  # even if B2B returns the card, a non-MODERATED status is rejected
    for status in ("ON_MODERATION", "CREATED", "BLOCKED", "HARD_BLOCKED"):
        b2b_catalog.statuses[product.id] = status
        response = client.post("/api/v1/cart/items", json={"sku_id": sku.id, "quantity": 1}, headers=auth_headers)
        assert response.status_code == 404, status
    assert client.get("/api/v1/cart", headers=auth_headers).json()["items"] == []

    b2b_catalog.statuses.clear()
    assert client.post("/api/v1/cart/items", json={"sku_id": sku.id, "quantity": 1}, headers=auth_headers).status_code == 200


@pytest.mark.parametrize("b2b_returns_card", [True, False])
def test_re_moderation_line_stays_unavailable_and_out_of_total(
    client, auth_headers, buyer_id, cart_with_item, seeded_catalog, db_session, b2b_catalog, b2b_returns_card
):
    product, other = seeded_catalog["products"]
    other_sku = seeded_catalog["skus"][1]
    db_session.add(CartItem(user_id=buyer_id, sku_id=other_sku.id, quantity=1, unit_price_at_add=other_sku.price))
    db_session.commit()
    sku = cart_with_item["sku"]
    assert sku.active_quantity >= cart_with_item["item"].quantity  # stock is fine

    if b2b_returns_card:
        b2b_catalog.expose_hidden = True
        b2b_catalog.statuses[product.id] = "ON_MODERATION"
    else:
        product.status = "ON_MODERATION"  # B2B hides the product; last-known mirror labels the line
        db_session.commit()

    body = client.get("/api/v1/cart", headers=auth_headers).json()
    lines = {i["sku_id"]: i for i in body["items"]}
    assert len(lines) == 2  # the line is kept
    line = lines[sku.id]
    assert line["is_available"] is False
    assert line["unavailable_reason"] == "PRODUCT_ON_MODERATION"
    assert line["line_total"] == 0
    assert body["subtotal"] == lines[other_sku.id]["line_total"] == other_sku.price
    assert body["total_amount"] == body["subtotal"]
    assert body["is_valid"] is False
    issues = client.post("/api/v1/cart/validate", headers=auth_headers).json()["issues"]
    assert [i["sku_id"] for i in issues] == [sku.id]
    assert issues[0]["type"] == "PRODUCT_BLOCKED"


@pytest.mark.parametrize(
    "request_builder",
    [
        lambda sku_id: ("post", "/api/v1/cart/items", {"sku_id": sku_id}),
        lambda sku_id: ("post", "/api/v1/cart/items", {"sku_id": sku_id, "quantity": 0}),
        lambda sku_id: ("post", "/api/v1/cart/items", {"sku_id": sku_id, "quantity": "many"}),
        lambda sku_id: ("post", "/api/v1/cart/items", {"sku_id": "not-a-uuid", "quantity": 1}),
        lambda sku_id: ("post", "/api/v1/cart/items", {"quantity": 1}),
        lambda sku_id: ("patch", f"/api/v1/cart/items/{sku_id}", {}),
        lambda sku_id: ("patch", f"/api/v1/cart/items/{sku_id}", {"quantity": 0}),
    ],
)
def test_invalid_cart_item_body_returns_400(client, auth_headers, cart_with_item, request_builder):
    method, url, body = request_builder(cart_with_item["sku"].id)
    response = getattr(client, method)(url, json=body, headers=auth_headers)
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_REQUEST"


def test_re_add_is_capped_by_available_stock(client, auth_headers, cart_with_item):
    sku = cart_with_item["sku"]  # 2 in cart, 5 in stock
    too_many = client.post("/api/v1/cart/items", json={"sku_id": sku.id, "quantity": 4}, headers=auth_headers)
    assert too_many.status_code == 409
    assert too_many.json()["code"] == "INSUFFICIENT_STOCK"
    assert client.get("/api/v1/cart", headers=auth_headers).json()["items"][0]["quantity"] == 2

    exact = client.post("/api/v1/cart/items", json={"sku_id": sku.id, "quantity": 3}, headers=auth_headers)
    assert exact.status_code == 200
    assert exact.json()["items"][0]["quantity"] == 5


def test_empty_cart_omits_updated_at(client, auth_headers):
    body = client.get("/api/v1/cart", headers=auth_headers).json()
    assert body["items"] == []
    assert "updated_at" not in body


def test_line_without_images_omits_image(client, auth_headers, cart_with_item, db_session):
    sku, product = cart_with_item["sku"], cart_with_item["product"]
    for image in list(sku.images):
        db_session.delete(image)
    for image in list(product.images):
        db_session.delete(image)
    db_session.commit()
    body = client.get("/api/v1/cart", headers=auth_headers).json()
    assert "image" not in body["items"][0]
    assert "updated_at" in body


def test_vanished_sku_keeps_line_with_product_uuid(
    client, auth_headers, cart_with_item, b2b_catalog
):
    sku, product = cart_with_item["sku"], cart_with_item["product"]
    b2b_catalog.removed_skus.add(sku.id)
    b2b_catalog.expose_hidden = True  # the product card is still returned, but without this SKU

    body = client.get("/api/v1/cart", headers=auth_headers).json()
    item = body["items"][0]
    assert item["sku_id"] == sku.id
    assert str(uuid.UUID(item["product_id"])) == product.id
    assert item["is_available"] is False
    assert item["unavailable_reason"] == "PRODUCT_DELETED"
    assert body["subtotal"] == 0

    # also when B2B stops returning the product entirely
    b2b_catalog.expose_hidden = False
    item = client.get("/api/v1/cart", headers=auth_headers).json()["items"][0]
    assert item["product_id"] == product.id
    assert item["is_available"] is False


def test_add_and_order_b2b_only_sku(
    client, auth_headers, address, payment_method, b2b_catalog, db_session
):
    """Card → cart → order for a SKU that exists only in B2B (no prior B2C mirror)."""
    from app.models import Product, SKU

    _card, sku = b2b_catalog.register_remote_variant(stock=4, price=2500, title="B2B-only Phone")
    assert db_session.get(SKU, sku["id"]) is None
    assert db_session.get(Product, sku["product_id"]) is None

    added = client.post(
        "/api/v1/cart/items",
        json={"sku_id": sku["id"], "quantity": 2},
        headers=auth_headers,
    )
    assert added.status_code == 200, added.text
    line = added.json()["items"][0]
    assert line["sku_id"] == sku["id"]
    assert line["product_id"] == sku["product_id"]
    assert line["quantity"] == 2
    assert line["unit_price"] == 2500
    assert line["is_available"] is True
    # Shared dependency: local mirror now exists for order/FK.
    assert db_session.get(SKU, sku["id"]) is not None

    order = client.post(
        "/api/v1/orders",
        headers={**auth_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "address_id": address.id,
            "payment_method_id": payment_method.id,
        },
    )
    assert order.status_code == 201, order.text
    body = order.json()
    assert body["status"] == "PAID"
    assert body["items"][0]["sku_id"] == sku["id"]
    assert body["items"][0]["quantity"] == 2
    assert client.get("/api/v1/cart", headers=auth_headers).json()["items"] == []


@pytest.mark.parametrize(
    "status,reason",
    [
        ("BLOCKED", "PRODUCT_BLOCKED"),
        ("HARD_BLOCKED", "PRODUCT_BLOCKED"),
        ("ON_MODERATION", "PRODUCT_ON_MODERATION"),
    ],
)
def test_b2b_status_change_is_not_out_of_stock(
    client, auth_headers, cart_with_item, b2b_catalog, status, reason
):
    """Disappearance-from-listing via block/moderation must not be labeled OUT_OF_STOCK."""
    product = cart_with_item["product"]
    b2b_catalog.statuses[product.id] = status  # B2B status only; local mirror may still say MODERATED
    item = client.get("/api/v1/cart", headers=auth_headers).json()["items"][0]
    assert item["is_available"] is False
    assert item["unavailable_reason"] == reason
    assert item["unavailable_reason"] != "OUT_OF_STOCK"
    assert item["line_total"] == 0


def test_qty_change_zero_stock_returns_409_not_404(
    client, auth_headers, cart_with_item, b2b_catalog
):
    sku = cart_with_item["sku"]
    b2b_catalog.stock[sku.id] = 0
    response = client.patch(
        f"/api/v1/cart/items/{sku.id}",
        json={"quantity": 1},
        headers=auth_headers,
    )
    assert response.status_code == 409
    assert response.json()["code"] == "INSUFFICIENT_STOCK"

    missing = client.patch(
        f"/api/v1/cart/items/{uuid.uuid4()}",
        json={"quantity": 1},
        headers=auth_headers,
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "NOT_FOUND"


def test_sku_out_of_stock_event_keeps_line_get_cart_patch_qty_409(
    client, auth_headers, cart_with_item, db_session, b2b_catalog
):
    """Arbiter e2e: SKU_OUT_OF_STOCK → GET cart keeps «Нет в наличии» line → PATCH qty is 409 not 404."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.config import settings

    sku = cart_with_item["sku"]
    assert sku.active_quantity > 0
    headers = {"X-Service-Key": settings.service_key or "dev-service-key"}
    # Align live B2B mirror with the event (B2B emits after stock hits zero).
    b2b_catalog.stock[sku.id] = 0
    event = client.post(
        "/api/v1/b2b/events",
        headers=headers,
        json={
            "event_type": "SKU_OUT_OF_STOCK",
            "idempotency_key": str(uuid4()),
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "payload": {
                "sku_id": sku.id,
                "product_id": sku.product_id,
                "available_quantity": 0,
            },
        },
    )
    assert event.status_code == 202

    cart = client.get("/api/v1/cart", headers=auth_headers)
    assert cart.status_code == 200
    items = cart.json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["sku_id"] == sku.id
    assert item["is_available"] is False
    assert item["unavailable_reason"] == "OUT_OF_STOCK"
    assert item["unavailable_message"] == "Нет в наличии"
    assert item["available_quantity"] == 0
    assert item["line_total"] == 0

    patch = client.patch(
        f"/api/v1/cart/items/{sku.id}",
        json={"quantity": 1},
        headers=auth_headers,
    )
    assert patch.status_code == 409
    assert patch.json()["code"] == "INSUFFICIENT_STOCK"
    body = patch.json()
    assert "code" in body and "message" in body
    assert "detail" not in body

    db_session.expire_all()
    from sqlalchemy import select

    from app.models import CartItem

    assert db_session.scalar(select(CartItem).where(CartItem.sku_id == sku.id)) is not None


def test_cart_unit_price_uses_current_price_after_discount(
    client, auth_headers, cart_with_item, b2b_catalog, db_session
):
    """Cart line unit_price/line_total follow card current price max(price−discount,0)."""
    sku = cart_with_item["sku"]
    b2b_catalog.prices[sku.id] = 10000
    sku.price = 10000
    sku.old_price = 14000  # FakeB2B discount = 4000
    db_session.commit()

    item = client.get("/api/v1/cart", headers=auth_headers).json()["items"][0]
    assert item["unit_price"] == 6000
    assert item["line_total"] == 6000 * item["quantity"]
