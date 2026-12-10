import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import OutboxEvent
from tests.helpers import create_product, create_sku, moderate_product


EVENTS = "/api/v1/moderation/events"
B2C_URL = "http://b2c.test"


def _product_blocked_events(db_session, product_id: str) -> list[dict]:
    events = []
    for row in db_session.scalars(select(OutboxEvent)).all():
        payload = json.loads(row.payload_json)
        if payload.get("event_type") == "PRODUCT_BLOCKED" and payload["payload"]["product_id"] == product_id:
            events.append(payload)
    return events


def _event_body(product_id, event_type="BLOCKED", **extra):
    body = {
        "idempotency_key": str(uuid4()),
        "product_id": product_id,
        "event_type": event_type,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "hard_block": False,
        **extra,
    }
    if event_type == "BLOCKED":
        body.setdefault("blocking_reason_id", str(uuid4()))
        body.setdefault("moderator_comment", "Blurry product photos")
    return body


def _b2c_posts(moderation_calls):
    return [c["json"] for c in moderation_calls if c["url"].startswith(B2C_URL)]


def test_moderated_event_clears_blocking_data(
    client, auth_headers, category_id, moderation_headers
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=False)
    moderate_product(client, moderation_headers, product["id"], "MODERATED")
    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "MODERATED"
    assert data["blocking_reason_id"] is None
    assert data["field_reports"] == []


def test_approve_refused_while_product_edited_pending_delivery(
    client, auth_headers, category_id, moderation_headers, db_session, monkeypatch
):
    """Seller edit saved + PRODUCT_EDITED still in outbox → prior MODERATED must not publish."""
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "MODERATED")

    # Keep the edit notification undelivered (Moderation still thinks the old card is IN_REVIEW).
    monkeypatch.setattr(settings, "moderation_base_url", "")
    edited = client.put(
        f"/api/v1/products/{product['id']}",
        headers=auth_headers,
        json={"title": "Changed during review", "description": "Desc"},
    )
    assert edited.status_code == 200
    db_session.expire_all()
    pending = [
        json.loads(row.payload_json)
        for row in db_session.scalars(select(OutboxEvent)).all()
        if row.delivered_at is None
    ]
    assert any(p.get("event_type") == "PRODUCT_EDITED" for p in pending)

    refused = client.post(EVENTS, headers=moderation_headers, json=_event_body(product["id"], "MODERATED"))
    assert refused.status_code == 409
    assert refused.json()["code"] == "product_edited_pending"
    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "ON_MODERATION"
    assert data["title"] == "Changed during review"


def test_approve_refused_when_updated_after_claim_even_if_outbox_cleared(
    client, auth_headers, category_id, moderation_headers, db_session, monkeypatch
):
    """expected_updated_at from pre-edit snapshot → 409 after seller edit even if outbox drained."""
    from app.models import Product

    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    db_session.expire_all()
    reviewed_at = db_session.get(Product, product["id"]).updated_at
    if reviewed_at.tzinfo is None:
        reviewed_iso = reviewed_at.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    else:
        reviewed_iso = reviewed_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    monkeypatch.setattr(settings, "moderation_base_url", "")
    edited = client.put(
        f"/api/v1/products/{product['id']}",
        headers=auth_headers,
        json={"title": "Unseen after claim", "description": "Desc"},
    )
    assert edited.status_code == 200
    # Simulate Moderation already ingesting PRODUCT_EDITED (outbox empty) while an old approve flies.
    db_session.expire_all()
    for row in db_session.scalars(select(OutboxEvent)).all():
        if row.delivered_at is None:
            row.delivered_at = datetime.now(timezone.utc)
    db_session.commit()

    stale = _event_body(product["id"], "MODERATED")
    stale["expected_updated_at"] = reviewed_iso
    refused = client.post(EVENTS, headers=moderation_headers, json=stale)
    assert refused.status_code == 409
    assert refused.json()["code"] == "product_edited_pending"
    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "ON_MODERATION"
    assert data["title"] == "Unseen after claim"


def test_blocked_soft_saves_field_reports(
    client, auth_headers, category_id, moderation_headers, db_session
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    before = len(_product_blocked_events(db_session, product["id"]))
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=False)
    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "BLOCKED"
    assert len(data["field_reports"]) == 1
    assert data["field_reports"][0]["field_name"] == "images"
    assert data["blocking_reason_id"] is not None
    db_session.expire_all()
    cascade = _product_blocked_events(db_session, product["id"])
    assert len(cascade) == before + 1


def test_blocked_hard_sets_terminal_status(
    client, auth_headers, category_id, moderation_headers, db_session
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    before = len(_product_blocked_events(db_session, product["id"]))
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=True)
    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "HARD_BLOCKED"
    db_session.expire_all()
    cascade = _product_blocked_events(db_session, product["id"])
    assert len(cascade) == before + 1


def test_hard_blocked_product_rejects_seller_edits(
    client, auth_headers, category_id, moderation_headers
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=True)

    put_resp = client.put(
        f"/api/v1/products/{product['id']}",
        headers=auth_headers,
        json={"title": "Hacked title", "description": "Should fail"},
    )
    assert put_resp.status_code == 403

    del_resp = client.delete(f"/api/v1/products/{product['id']}", headers=auth_headers)
    assert del_resp.status_code == 403

    sku_resp = client.post(
        "/api/v1/skus",
        headers=auth_headers,
        json={
            "product_id": product["id"],
            "name": "Another",
            "price": 1,
            "images": [{"url": "/s3/x.jpg", "ordering": 0}],
        },
    )
    assert sku_resp.status_code == 403


def test_duplicate_event_same_idempotency_key_no_side_effects(
    client, auth_headers, category_id, moderation_headers, db_session
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    key = str(uuid4())
    reason = str(uuid4())
    body = {
        "idempotency_key": key,
        "product_id": product["id"],
        "event_type": "BLOCKED",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "hard_block": False,
        "blocking_reason_id": reason,
        "moderator_comment": "Blurry product photos",
        "field_reports": [{"field_name": "images", "comment": "Blurry", "reason_id": reason}],
    }
    first = client.post("/api/v1/moderation/events", headers=moderation_headers, json=body)
    assert first.status_code == 204 and first.content == b""
    db_session.expire_all()
    after_first = len(_product_blocked_events(db_session, product["id"]))
    assert after_first >= 1

    replay = client.post("/api/v1/moderation/events", headers=moderation_headers, json=body)
    assert replay.status_code == 204 and replay.content == b""
    db_session.expire_all()
    assert len(_product_blocked_events(db_session, product["id"])) == after_first

    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "BLOCKED"


def test_missing_service_key_returns_401(client, auth_headers, category_id):
    product = create_product(client, auth_headers, category_id)
    response = client.post(
        "/api/v1/moderation/events",
        json={
            "idempotency_key": str(uuid4()),
            "product_id": product["id"],
            "event_type": "MODERATED",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    assert response.status_code == 401


def test_blocked_without_reason_returns_flat_400(
    client, auth_headers, category_id, moderation_headers
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    response = client.post(
        "/api/v1/moderation/events",
        headers=moderation_headers,
        json={
            "idempotency_key": str(uuid4()),
            "product_id": product["id"],
            "event_type": "BLOCKED",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "hard_block": False,
        },
    )
    assert response.status_code == 400


def test_b2c_service_key_cannot_apply_moderation(client, auth_headers, category_id, b2c_headers):
    product = create_product(client, auth_headers, category_id)
    response = client.post(
        "/api/v1/moderation/events",
        headers=b2c_headers,
        json={
            "idempotency_key": str(uuid4()),
            "product_id": product["id"],
            "event_type": "MODERATED",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    assert response.status_code == 403


@pytest.fixture()
def b2c_enabled(monkeypatch):
    monkeypatch.setattr(settings, "b2c_base_url", B2C_URL)
    monkeypatch.setattr(settings, "b2c_service_key", "test-b2c-key")


@pytest.mark.parametrize("hard_block", [False, True])
def test_product_blocked_is_delivered_to_b2c_with_stock(
    client, auth_headers, category_id, moderation_headers, moderation_calls, b2c_enabled, hard_block
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"], stock=10)
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=hard_block)

    posts = [p for p in _b2c_posts(moderation_calls) if p["event_type"] == "PRODUCT_BLOCKED"]
    assert len(posts) == 1
    event = posts[0]
    UUID(event["idempotency_key"])
    assert datetime.fromisoformat(event["occurred_at"]).tzinfo is not None
    assert event["payload"]["product_id"] == product["id"]
    call = next(c for c in moderation_calls if c["url"].startswith(B2C_URL))
    assert call["url"] == f"{B2C_URL}/api/v1/b2b/events"
    assert call["headers"]["X-Service-Key"] == "test-b2c-key"


def test_replayed_block_event_is_not_redelivered_to_b2c(
    client, auth_headers, category_id, moderation_headers, moderation_calls, b2c_enabled
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    body = _event_body(product["id"])
    assert client.post(EVENTS, headers=moderation_headers, json=body).status_code == 204
    assert client.post(EVENTS, headers=moderation_headers, json=body).status_code == 204
    assert len(_b2c_posts(moderation_calls)) == 1


def test_soft_block_after_hard_block_keeps_hard_blocked(
    client, auth_headers, category_id, moderation_headers, db_session
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=True)
    db_session.expire_all()
    delivered_before = len(_product_blocked_events(db_session, product["id"]))

    soft = client.post(EVENTS, headers=moderation_headers, json=_event_body(product["id"], hard_block=False))
    approve = client.post(EVENTS, headers=moderation_headers, json=_event_body(product["id"], "MODERATED"))
    assert soft.status_code == 204 and approve.status_code == 204

    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "HARD_BLOCKED"
    assert client.delete(f"/api/v1/products/{product['id']}", headers=auth_headers).status_code == 403
    db_session.expire_all()
    assert len(_product_blocked_events(db_session, product["id"])) == delivered_before


def test_soft_block_can_be_upgraded_to_hard_block(
    client, auth_headers, category_id, moderation_headers
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=False)
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=True)
    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "HARD_BLOCKED"


def test_remark_sku_id_reaches_seller_card(client, auth_headers, category_id, moderation_headers):
    product = create_product(client, auth_headers, category_id)
    sku = create_sku(client, auth_headers, product["id"])
    body = _event_body(
        product["id"],
        field_reports=[
            {"field_name": "name", "comment": "Bad SKU name", "sku_id": sku["id"]},
            {"field_name": "title", "comment": "Bad title"},
        ],
    )
    assert client.post(EVENTS, headers=moderation_headers, json=body).status_code == 204
    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    reports = {r["field_name"]: r for r in data["field_reports"]}
    assert reports["name"]["sku_id"] == sku["id"]
    assert reports["name"]["comment"] == "Bad SKU name"
    assert reports["title"]["sku_id"] is None


def test_shared_blocking_reason_does_not_leak_between_cards(
    client, auth_headers, category_id, moderation_headers
):
    reason = str(uuid4())
    first = create_product(client, auth_headers, category_id, title="A")
    second = create_product(client, auth_headers, category_id, title="B")
    for product, comment in ((first, "First: blurry"), (second, "Second: wrong angle")):
        create_sku(client, auth_headers, product["id"])
        body = _event_body(product["id"], blocking_reason_id=reason, moderator_comment=comment)
        assert client.post(EVENTS, headers=moderation_headers, json=body).status_code == 204

    card_a = client.get(f"/api/v1/products/{first['id']}", headers=auth_headers).json()
    card_b = client.get(f"/api/v1/products/{second['id']}", headers=auth_headers).json()
    # Shared catalog reason id/title; decision comment is per product (seller-card canon).
    assert card_a["blocking_reason"]["id"] == card_b["blocking_reason"]["id"] == reason
    assert card_a["blocking_reason"]["title"] == card_b["blocking_reason"]["title"]
    assert card_a["blocking_reason"]["comment"] == "First: blurry"
    assert card_b["blocking_reason"]["comment"] == "Second: wrong angle"
    assert card_a["moderator_comment"] == "First: blurry"
    assert card_b["moderator_comment"] == "Second: wrong angle"


@pytest.mark.parametrize("path", ["/api/v1/moderation/events", "/api/v1/events/moderation"])
def test_invalid_event_body_returns_400_and_changes_nothing(
    client, auth_headers, category_id, moderation_headers, path
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])

    no_time = _event_body(product["id"])
    del no_time["occurred_at"]
    bad_key = _event_body(product["id"])
    bad_key["idempotency_key"] = "not-a-uuid"
    bad_type = _event_body(product["id"], event_type="UNKNOWN")
    no_comment = _event_body(product["id"], field_reports=[{"field_name": "title"}])
    legacy_message_only = _event_body(
        product["id"], field_reports=[{"field_name": "title", "message": "no comment key"}]
    )

    for body in (no_time, bad_key, bad_type, no_comment, legacy_message_only):
        response = client.post(path, headers=moderation_headers, json=body)
        assert response.status_code == 400, body
        assert response.json()["code"] == "VALIDATION_ERROR"

    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] != "BLOCKED"
    assert data["field_reports"] == []


def test_empty_remark_comment_is_accepted(client, auth_headers, category_id, moderation_headers):
    """OpenAPI FieldReport.comment is a required string with no minLength — "" is valid."""
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    body = _event_body(product["id"], field_reports=[{"field_name": "title", "comment": ""}])
    assert client.post(EVENTS, headers=moderation_headers, json=body).status_code == 204
    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "BLOCKED"
    assert len(data["field_reports"]) == 1
    assert data["field_reports"][0]["field_name"] == "title"
    assert data["field_reports"][0]["comment"] == ""
    assert data["field_reports"][0]["message"] == ""


def test_incomplete_decision_on_hard_blocked_returns_400(
    client, auth_headers, category_id, moderation_headers
):
    """HARD_BLOCKED is immutable, but an incomplete BLOCKED body must still fail validation."""
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=True)

    incomplete = {
        "idempotency_key": str(uuid4()),
        "product_id": product["id"],
        "event_type": "BLOCKED",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "hard_block": False,
        # missing blocking_reason_id
        "moderator_comment": "should not apply",
    }
    response = client.post(EVENTS, headers=moderation_headers, json=incomplete)
    assert response.status_code == 400

    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "HARD_BLOCKED"
    assert data["moderator_comment"] == "Blurry product photos"


def test_wrong_types_on_moderation_event_return_400_unchanged(
    client, auth_headers, category_id, moderation_headers
):
    """Wrong types/formats → 400; no silent coercion; product unchanged (arbiter B2B-09)."""
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    before = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()

    coerced_hard = _event_body(product["id"])
    coerced_hard["hard_block"] = 1  # must not coerce to True
    coerced_comment = _event_body(
        product["id"], field_reports=[{"field_name": "title", "comment": 123}]
    )
    coerced_mod_comment = _event_body(product["id"])
    coerced_mod_comment["moderator_comment"] = ["not", "a", "string"]
    epoch_time = _event_body(product["id"])
    epoch_time["occurred_at"] = 1700000000  # numeric epoch must not parse
    date_only = _event_body(product["id"])
    date_only["occurred_at"] = "2024-01-01"  # date without time
    naive_time = _event_body(product["id"])
    naive_time["occurred_at"] = "2024-01-01T12:00:00"  # no timezone

    for body in (
        coerced_hard,
        coerced_comment,
        coerced_mod_comment,
        epoch_time,
        date_only,
        naive_time,
    ):
        response = client.post(EVENTS, headers=moderation_headers, json=body)
        assert response.status_code == 400, body
        assert response.json()["code"] == "VALIDATION_ERROR"

    after = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert after["status"] == before["status"]
    assert after["field_reports"] == []
    assert after["moderator_comment"] == before.get("moderator_comment")


def test_seller_edit_cas_keeps_hard_blocked_when_orm_stale(
    client, auth_headers, category_id, moderation_headers, db_session
):
    """If the seller session still sees MODERATED but DB is HARD_BLOCKED, CAS must refuse."""
    from app import services
    from app.models import Product

    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=True)

    # Stale ORM view: pretend we loaded the card before the hard block.
    row = db_session.get(Product, product["id"])
    assert row.status == "HARD_BLOCKED"
    row.status = "MODERATED"
    seller_id = row.seller_id

    with pytest.raises(Exception) as excinfo:
        services.update_product_for_seller(
            db_session, seller_id, product["id"], title="Should not stick"
        )
    assert excinfo.value.status_code == 403

    db_session.expire_all()
    fresh = db_session.get(Product, product["id"])
    assert fresh.status == "HARD_BLOCKED"
    assert fresh.title != "Should not stick"


def test_field_report_empty_field_name_is_accepted(
    client, auth_headers, category_id, moderation_headers
):
    """Empty field_name "" is valid; missing / null / non-string → 400."""
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])

    ok = client.post(
        EVENTS,
        headers=moderation_headers,
        json=_event_body(
            product["id"],
            event_type="BLOCKED",
            hard_block=False,
            field_reports=[{"field_name": "", "comment": "empty path ok"}],
        ),
    )
    assert ok.status_code == 204, ok.text
    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "BLOCKED"
    assert data["field_reports"][0]["field_name"] == ""
    assert data["field_reports"][0]["comment"] == "empty path ok"

    product2 = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product2["id"])
    for bad in (
        [{"comment": "no name"}],
        [{"field_name": None, "comment": "null"}],
        [{"field_name": 5, "comment": "int"}],
    ):
        body = _event_body(product2["id"], event_type="BLOCKED", hard_block=False, field_reports=bad)
        response = client.post(EVENTS, headers=moderation_headers, json=body)
        assert response.status_code == 400, bad


@pytest.mark.parametrize(
    "occurred_at",
    [
        "2024-01-01T12:00Z",  # no seconds
        "2024-01-01T12:00+00:00",
        "2024-01-01 12:00:00Z",
        "2024-01-01T12:00:00",  # no tz
        "2024-01-01",
        1700000000,
    ],
)
def test_occurred_at_without_seconds_returns_400(
    client, auth_headers, category_id, moderation_headers, occurred_at
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    body = _event_body(product["id"])
    body["occurred_at"] = occurred_at
    response = client.post(EVENTS, headers=moderation_headers, json=body)
    assert response.status_code == 400
    assert response.json()["code"] == "VALIDATION_ERROR"
    after = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    # SKU create already moved CREATED → ON_MODERATION; bad event must not moderate.
    assert after["status"] == "ON_MODERATION"


def test_moderation_event_idempotency_ttl_window(
    client, auth_headers, category_id, moderation_headers, db_session, monkeypatch
):
    """Same key within TTL replays; after TTL the key can apply again."""
    from datetime import timedelta

    from app.models import IdempotencyRecord

    monkeypatch.setattr(settings, "moderation_event_idempotency_ttl_seconds", 3600)
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    body = _event_body(product["id"], event_type="MODERATED")
    key = body["idempotency_key"]
    assert client.post(EVENTS, headers=moderation_headers, json=body).status_code == 204
    assert client.post(EVENTS, headers=moderation_headers, json=body).status_code == 204
    data = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert data["status"] == "MODERATED"

    row = db_session.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.scope == "moderation_event",
            IdempotencyRecord.key == str(key),
        )
    )
    assert row is not None
    row.created_at = datetime.now(timezone.utc) - timedelta(seconds=7200)
    db_session.commit()

    # Soft-block after TTL with same key must apply (new window).
    body2 = _event_body(product["id"], event_type="BLOCKED", hard_block=False)
    body2["idempotency_key"] = key
    assert client.post(EVENTS, headers=moderation_headers, json=body2).status_code == 204
    after = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    assert after["status"] == "BLOCKED"


def test_seller_delete_cas_keeps_hard_blocked(
    client, auth_headers, category_id, moderation_headers, db_session
):
    """Atomic DELETE WHERE status != HARD_BLOCKED: race with hard block → 403, not deleted."""
    from app import services
    from app.models import Product

    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=True)

    row = db_session.get(Product, product["id"])
    assert row.status == "HARD_BLOCKED"
    seller_id = row.seller_id
    # Stale view as MODERATED before delete CAS.
    row.status = "MODERATED"

    with pytest.raises(Exception) as excinfo:
        services.delete_product_for_seller(db_session, seller_id, product["id"])
    assert excinfo.value.status_code == 403

    db_session.expire_all()
    fresh = db_session.get(Product, product["id"])
    assert fresh.status == "HARD_BLOCKED"
    assert fresh.deleted is False


import pytest as _pytest


@_pytest.mark.parametrize(
    "occurred_at",
    [
        "2024-01-01T12:00:60Z",  # leap second only exists at 23:59:60 UTC
        "2024-06-30T23:59:60+03:00",  # 20:59:60 UTC — not a leap-second instant
        "2024-01-01T12:00:61Z",
        "2024-01-01T24:00:00Z",
        "2024-01-01T12:00:00+24:00",
        "2024-01-01T12:00:00+05:60",
        "٢٠٢٤-01-01T12:00:00Z",  # non-ASCII (Arabic-Indic) digits
        "2024-01-01T12:00:00.５Z",  # fullwidth digit in the fraction
        "2024-01-01 12:00:00Z",  # space instead of T
        "2024-01-01T12:00:00Z\n",  # trailing newline: the whole string must be a date-time
        "2024-01-01T12:00:00Z ",  # trailing space
        "2026-03-15T23:59:60Z",  # 23:59:60 UTC, but not at the end of a month
        "2024-12-31T23:59:60Z",  # month end, but IERS announced no leap second there
        "2026-12-07T23:59:60Z",  # not a month end
        "1970-12-31T23:59:60Z",  # before leap seconds existed (UTC leap seconds start 1972)
    ],
)
def test_occurred_at_outside_rfc3339_returns_400_and_product_unchanged(
    client, auth_headers, category_id, moderation_headers, occurred_at
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    before = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()
    body = _event_body(product["id"], event_type="MODERATED", moderator_comment="ok")
    body["occurred_at"] = occurred_at
    response = client.post(EVENTS, headers=moderation_headers, json=body)
    assert response.status_code == 400, (occurred_at, response.text)
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()["status"] == before["status"]


@_pytest.mark.parametrize(
    "occurred_at",
    [
        "2016-12-31T23:59:60Z",  # real leap second
        "2017-01-01T02:59:60+03:00",  # same instant written with an offset
        "1972-06-30T23:59:60Z",  # first leap second
        "2015-06-30T23:59:60.5Z",  # leap second with a fraction
        "2024-01-01T12:00:00-00:00",  # unknown local offset (RFC 3339 §4.3)
        "2024-01-01t12:00:00.123456789z",  # lowercase t/z and >6 fraction digits are valid RFC 3339
    ],
)
def test_valid_rfc3339_occurred_at_including_leap_second_is_accepted(
    client, auth_headers, category_id, moderation_headers, occurred_at
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    body = _event_body(product["id"])  # soft BLOCKED: not subject to the approve freshness check
    body["occurred_at"] = occurred_at
    response = client.post(EVENTS, headers=moderation_headers, json=body)
    assert response.status_code == 204, (occurred_at, response.text)
    assert client.get(f"/api/v1/products/{product['id']}", headers=auth_headers).json()["status"] == "BLOCKED"
