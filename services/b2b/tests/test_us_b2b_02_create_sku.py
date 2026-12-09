import json
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select

from app.models import OutboxEvent, SKUCharacteristic
from tests.helpers import create_sku, moderate_product


def _create_product(client, auth_headers, category_id):
    response = client.post(
        "/api/v1/products",
        headers=auth_headers,
        json={
            "title": "Phone",
            "description": "Desc",
            "category_id": category_id,
            "images": [{"url": "/s3/p.jpg", "ordering": 0}],
        },
    )
    assert response.status_code == 201
    return response.json()


def _add_sku(client, auth_headers, product_id, title="128GB Black", **extra):
    return client.post(
        "/api/v1/skus",
        headers=auth_headers,
        json={
            "product_id": product_id,
            "name": title,
            "price": 99900,
            "cost_price": 70000,
            "stock_quantity": 5,
            "images": [{"url": "/s3/sku.jpg", "ordering": 0}],
            **extra,
        },
    )


def _status(client, auth_headers, product_id):
    return client.get(f"/api/v1/products/{product_id}", headers=auth_headers).json()["status"]


def _outbox(db_session):
    db_session.expire_all()
    return db_session.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at)).all()


def test_first_sku_transitions_product_to_on_moderation(client, auth_headers, category_id):
    product = _create_product(client, auth_headers, category_id)
    response = _add_sku(client, auth_headers, product["id"])
    assert response.status_code == 201
    got = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers)
    assert got.status_code == 200
    assert got.json()["status"] == "ON_MODERATION"


def test_first_sku_emits_created_event_to_moderation(
    client, auth_headers, category_id, db_session, moderation_calls
):
    product = _create_product(client, auth_headers, category_id)
    before = len(_outbox(db_session))
    response = _add_sku(client, auth_headers, product["id"], title="128GB")
    assert response.status_code == 201

    events = _outbox(db_session)
    assert len(events) == before + 1
    body = json.loads(events[-1].payload_json)
    assert body["event_type"] == "PRODUCT_CREATED"
    assert str(UUID(body["idempotency_key"])) == body["idempotency_key"]
    assert body["payload"]["product_id"] == product["id"]
    assert body["payload"]["seller_id"] == product["seller_id"]
    assert body["payload"]["category_id"] == category_id
    assert events[-1].delivered_at is not None
    assert len(moderation_calls) == 1


def test_first_sku_delivers_product_created_to_moderation_service(
    client, auth_headers, category_id, moderation_calls
):
    product = _create_product(client, auth_headers, category_id)
    assert _add_sku(client, auth_headers, product["id"], title="128GB", article="ART-1").status_code == 201

    assert len(moderation_calls) == 1
    call = moderation_calls[0]
    assert call["url"] == "http://moderation.test/api/v1/b2b/events"
    assert call["headers"] == {"X-Service-Key": "test-moderation-key"}
    body = call["json"]
    assert set(body) == {"event_type", "idempotency_key", "occurred_at", "payload"}
    assert body["event_type"] == "PRODUCT_CREATED"
    payload = body["payload"]
    assert payload["product_id"] == product["id"]
    assert payload["seller_id"] == product["seller_id"]
    assert 1 <= payload["queue_priority"] <= 4
    after = payload["json_after"]
    assert after["title"] == "Phone"
    assert len(after["skus"]) == 1
    assert after["skus"][0]["name"] == "128GB"
    assert after["skus"][0]["article"] == "ART-1"
    assert "cost_price" not in after["skus"][0]


def test_failed_delivery_stays_pending_and_is_retried_with_same_key(
    client, auth_headers, category_id, db_session, moderation_calls, monkeypatch
):
    responses = iter([httpx.Response(503), httpx.Response(202)])

    def flaky_post(url, json=None, headers=None, timeout=None):
        moderation_calls.append({"url": url, "json": json, "headers": headers})
        return next(responses)

    monkeypatch.setattr(httpx, "post", flaky_post)
    product = _create_product(client, auth_headers, category_id)
    assert _add_sku(client, auth_headers, product["id"]).status_code == 201  # Moderation down: SKU still saved

    events = _outbox(db_session)
    assert len(events) == 1 and events[0].delivered_at is None and events[0].attempts == 1

    from app.outbox import dispatch_pending_moderation_events

    assert dispatch_pending_moderation_events(db_session) == 1
    db_session.expire_all()
    assert _outbox(db_session)[0].delivered_at is not None
    assert len(moderation_calls) == 2
    assert moderation_calls[0]["json"]["idempotency_key"] == moderation_calls[1]["json"]["idempotency_key"]


def test_pending_event_delivers_after_moderation_recovers_without_seller_action(
    client, auth_headers, category_id, db_session, moderation_calls, monkeypatch
):
    """Temporary Moderation outage: relay delivers PRODUCT_CREATED without another seller write."""
    from app.outbox import outbox_relay_running, relay_pending_outbox

    assert outbox_relay_running()  # lifespan starts the background relay

    down = True

    def flaky_post(url, json=None, headers=None, timeout=None):
        if down:
            return httpx.Response(503)
        moderation_calls.append({"url": url, "json": json, "headers": headers})
        return httpx.Response(202, json={"status": "accepted"})

    monkeypatch.setattr(httpx, "post", flaky_post)
    product = _create_product(client, auth_headers, category_id)
    assert _add_sku(client, auth_headers, product["id"]).status_code == 201

    events = _outbox(db_session)
    assert len(events) == 1 and events[0].delivered_at is None
    assert moderation_calls == []  # never reached Moderation while down

    down = False  # Moderation is back — no seller retry, only the outbox relay tick
    assert relay_pending_outbox(db_session) == 1
    db_session.expire_all()
    assert _outbox(db_session)[0].delivered_at is not None
    assert len(moderation_calls) == 1
    assert moderation_calls[0]["json"]["event_type"] == "PRODUCT_CREATED"
    assert moderation_calls[0]["json"]["payload"]["product_id"] == product["id"]


def test_second_sku_keeps_on_moderation_and_restarts_review(client, auth_headers, category_id, db_session, moderation_calls):
    """2nd SKU while ON_MODERATION: status stays, but the reviewed card changed → PRODUCT_EDITED + new version."""
    product = _create_product(client, auth_headers, category_id)
    first = _add_sku(client, auth_headers, product["id"], title="128GB")
    assert first.status_code == 201
    version_before = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()["updated_at"]

    second = _add_sku(client, auth_headers, product["id"], title="256GB")
    assert second.status_code == 201

    got = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert got["status"] == "ON_MODERATION"
    assert got["updated_at"] != version_before
    assert [c["json"]["event_type"] for c in moderation_calls] == ["PRODUCT_CREATED", "PRODUCT_EDITED"]
    edited = moderation_calls[1]["json"]["payload"]
    assert len(edited["json_before"]["skus"]) == 1
    assert len(edited["json_after"]["skus"]) == 2


def test_sku_on_moderated_product_returns_to_moderation_and_emits_edited(
    client, auth_headers, category_id, moderation_headers, moderation_calls
):
    product = _create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "MODERATED")
    assert _status(client, auth_headers, product["id"]) == "MODERATED"
    assert len(moderation_calls) == 1

    response = _add_sku(client, auth_headers, product["id"], title="256GB")
    assert response.status_code == 201
    assert _status(client, auth_headers, product["id"]) == "ON_MODERATION"

    assert len(moderation_calls) == 2
    body = moderation_calls[1]["json"]
    assert body["event_type"] == "PRODUCT_EDITED"
    assert body["payload"]["product_id"] == product["id"]
    assert len(body["payload"]["json_before"]["skus"]) == 1
    assert len(body["payload"]["json_after"]["skus"]) == 2
    assert moderation_calls[1]["headers"] == {"X-Service-Key": "test-moderation-key"}


def test_sku_on_blocked_product_returns_to_moderation_and_emits_edited(
    client, auth_headers, category_id, moderation_headers, moderation_calls
):
    product = _create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=False)
    assert _status(client, auth_headers, product["id"]) == "BLOCKED"

    response = _add_sku(client, auth_headers, product["id"], title="256GB")
    assert response.status_code == 201

    got = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert got["status"] == "ON_MODERATION"
    assert got["blocked"] is False
    assert got["blocking_reason"] is None
    assert got["field_reports"] == []
    assert [c["json"]["event_type"] for c in moderation_calls] == ["PRODUCT_CREATED", "PRODUCT_EDITED"]


def test_stale_approve_after_sku_added_during_review_is_refused(
    client, auth_headers, category_id, moderation_headers, moderation_calls
):
    """Approve carrying the version the moderator saw (1 SKU) must not publish the card with an unseen SKU."""
    from datetime import datetime, timezone

    product = _create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    reviewed = moderation_calls[0]["json"]["payload"]["json_after"]["updated_at"]

    assert _add_sku(client, auth_headers, product["id"], title="256GB").status_code == 201
    stale = client.post(
        "/api/v1/moderation/events",
        headers=moderation_headers,
        json={
            "idempotency_key": str(uuid4()),
            "product_id": product["id"],
            "event_type": "MODERATED",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "moderator_comment": "ok",
            "expected_updated_at": reviewed,
        },
    )
    assert stale.status_code == 409, stale.text
    assert _status(client, auth_headers, product["id"]) == "ON_MODERATION"


def test_add_sku_to_hard_blocked_returns_403(client, auth_headers, category_id, moderation_headers):
    product = _create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=True)

    response = _add_sku(client, auth_headers, product["id"], title="new")
    assert response.status_code == 403
    assert response.json()["code"] == "hard_blocked"


def test_missing_images_returns_201(client, auth_headers, category_id):
    """OpenAPI SKUCreate: images default []; not required."""
    product = _create_product(client, auth_headers, category_id)
    response = client.post(
        "/api/v1/skus",
        headers=auth_headers,
        json={"product_id": product["id"], "name": "128GB", "price": 1000},
    )
    assert response.status_code == 201
    assert response.json()["images"] == []
    assert _status(client, auth_headers, product["id"]) == "ON_MODERATION"


def test_empty_images_returns_201(client, auth_headers, category_id):
    product = _create_product(client, auth_headers, category_id)
    response = client.post(
        "/api/v1/skus",
        headers=auth_headers,
        json={"product_id": product["id"], "name": "128GB", "price": 1000, "images": []},
    )
    assert response.status_code == 201
    assert response.json()["images"] == []


def test_invalid_image_body_returns_422(client, auth_headers, category_id):
    """OpenAPI createSku errors: only 422 for invalid body (not 400)."""
    product = _create_product(client, auth_headers, category_id)
    cases = [
        [{"ordering": 0}],  # missing url
        [{"url": 123, "ordering": 0}],
        "not-a-list",
        [{"url": "/s3/x.jpg", "ordering": "first"}],
    ]
    for images in cases:
        response = client.post(
            "/api/v1/skus",
            headers=auth_headers,
            json={"product_id": product["id"], "name": "128GB", "price": 1000, "images": images},
        )
        assert response.status_code == 422, (images, response.status_code, response.text)


def test_article_longer_than_255_is_accepted_and_persisted(client, auth_headers, category_id):
    """OpenAPI article is string|null with no maxLength."""
    product = _create_product(client, auth_headers, category_id)
    article = "A" * 300
    response = client.post(
        "/api/v1/skus",
        headers=auth_headers,
        json={
            "product_id": product["id"],
            "name": "128GB",
            "price": 1000,
            "article": article,
            "images": [{"url": "/s3/sku.jpg"}],
        },
    )
    assert response.status_code == 201, response.text
    assert response.json()["article"] == article
    got = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert got["skus"][0]["article"] == article


def test_create_sku_returns_201_per_openapi_sku_response(client, auth_headers, category_id, db_session):
    product = _create_product(client, auth_headers, category_id)
    response = client.post(
        "/api/v1/skus",
        headers=auth_headers,
        json={
            "product_id": product["id"],
            "name": "128GB Black",
            "price": 99900,
            "discount": 5000,
            "cost_price": None,
            "article": "IP15-128-BLK",
            "stock_quantity": 7,
            "images": [{"url": "/s3/sku.jpg", "ordering": 0}],
            "characteristics": [{"name": "Color", "value": "Black"}],
        },
    )
    assert response.status_code == 201
    data = response.json()

    required = {
        "id", "product_id", "name", "price", "discount", "cost_price", "stock_quantity",
        "active_quantity", "reserved_quantity", "article", "images", "characteristics",
        "created_at", "updated_at",
    }
    assert required <= set(data)
    assert "title" not in data
    assert data["product_id"] == product["id"]
    assert data["name"] == "128GB Black"
    assert data["price"] == 99900
    assert data["discount"] == 5000
    assert data["cost_price"] is None
    assert data["article"] == "IP15-128-BLK"
    assert data["stock_quantity"] == 7
    assert data["active_quantity"] == 7
    assert data["reserved_quantity"] == 0
    assert data["created_at"] and data["updated_at"]
    assert len(data["images"]) == 1 and data["images"][0]["url"] == "/s3/sku.jpg"
    UUID(data["images"][0]["id"])

    assert len(data["characteristics"]) == 1
    char = data["characteristics"][0]
    assert (char["name"], char["value"]) == ("Color", "Black")
    saved = db_session.scalars(select(SKUCharacteristic).where(SKUCharacteristic.sku_id == data["id"])).all()
    assert [c.id for c in saved] == [char["id"]]


def test_sku_defaults_when_optional_fields_omitted(client, auth_headers, category_id):
    product = _create_product(client, auth_headers, category_id)
    response = client.post(
        "/api/v1/skus",
        headers=auth_headers,
        json={
            "product_id": product["id"],
            "name": "Base",
            "price": 1000,
            "images": [{"url": "/s3/sku.jpg"}],
        },
    )
    assert response.status_code == 201
    data = response.json()
    assert data["discount"] == 0
    assert data["article"] is None
    assert data["cost_price"] is None
    assert data["characteristics"] == []


def test_seller_card_uses_same_sku_serializer(client, auth_headers, category_id):
    product = _create_product(client, auth_headers, category_id)
    created = _add_sku(
        client, auth_headers, product["id"], discount=100, article="A-1",
        characteristics=[{"name": "Color", "value": "Red"}],
    ).json()
    card = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert card["skus"] == [created]


def test_title_instead_of_name_returns_422(client, auth_headers, category_id):
    product = _create_product(client, auth_headers, category_id)
    response = client.post(
        "/api/v1/skus",
        headers=auth_headers,
        json={
            "product_id": product["id"],
            "title": "128GB",
            "price": 1000,
            "images": [{"url": "/s3/sku.jpg"}],
        },
    )
    assert response.status_code == 422


def test_sku_of_other_seller_returns_403(client, category_id, auth_headers):
    from app.auth import create_access_token

    product = _create_product(client, auth_headers, category_id)
    other = {"Authorization": f"Bearer {create_access_token(str(uuid4()))}"}
    assert _add_sku(client, other, product["id"]).status_code == 403


def _edit(client, auth_headers, product_id, **body):
    return client.put(f"/api/v1/products/{product_id}", headers=auth_headers, json=body)


def test_seller_edit_during_review_emits_edited_with_before_and_after(
    client, auth_headers, category_id, moderation_calls
):
    product = _create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    assert _status(client, auth_headers, product["id"]) == "ON_MODERATION"

    response = _edit(client, auth_headers, product["id"], title="New title", description="New desc")
    assert response.status_code == 200

    assert _status(client, auth_headers, product["id"]) == "ON_MODERATION"
    assert [c["json"]["event_type"] for c in moderation_calls] == ["PRODUCT_CREATED", "PRODUCT_EDITED"]
    payload = moderation_calls[1]["json"]["payload"]
    assert payload["product_id"] == product["id"]
    assert payload["json_before"]["title"] == "Phone"
    assert payload["json_after"]["title"] == "New title"
    assert payload["json_after"]["description"] == "New desc"
    assert moderation_calls[1]["headers"] == {"X-Service-Key": "test-moderation-key"}


def test_seller_edit_of_moderated_product_returns_it_to_moderation(
    client, auth_headers, category_id, moderation_headers, moderation_calls
):
    product = _create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "MODERATED")

    assert _edit(client, auth_headers, product["id"], description="Changed").status_code == 200
    assert _status(client, auth_headers, product["id"]) == "ON_MODERATION"
    assert [c["json"]["event_type"] for c in moderation_calls] == ["PRODUCT_CREATED", "PRODUCT_EDITED"]


def test_seller_edit_without_change_or_before_first_sku_emits_nothing(
    client, auth_headers, category_id, moderation_calls
):
    product = _create_product(client, auth_headers, category_id)
    assert _edit(client, auth_headers, product["id"], title="Early edit").status_code == 200
    assert moderation_calls == []  # CREATED: Moderation has no ticket yet

    create_sku(client, auth_headers, product["id"])
    assert _edit(client, auth_headers, product["id"], title="Early edit").status_code == 200  # unchanged
    assert [c["json"]["event_type"] for c in moderation_calls] == ["PRODUCT_CREATED"]
