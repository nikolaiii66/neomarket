from __future__ import annotations

import base64
import json
import uuid

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.models import BlockingReason, ModerationCard, OutgoingModerationEvent
from tests.helpers import make_card, moderator_headers


def test_approve_transitions_to_moderated_and_emits_event(client, db_session, monkeypatch) -> None:
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    sent: dict = {}
    settings.b2b_base_url = "https://b2b.example.test"

    class Response:
        status_code = 200

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        sent["url"] = url
        sent["json"] = json
        sent["headers"] = headers
        sent["timeout"] = timeout
        return Response()

    monkeypatch.setattr("app.services.httpx.post", fake_post)

    response = client.post(
        f"/api/v1/products/{card.product_id}/approve",
        json={"moderator_comment": "ok"},
        headers=moderator_headers(moderator_id),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "MODERATED"
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.MODERATED
    assert card.decision_comment == "ok"
    assert sent["url"] == "https://b2b.example.test/api/v1/moderation/events"
    assert sent["headers"]["X-Service-Key"] == settings.b2b_service_key
    assert sent["json"]["product_id"] == card.product_id
    assert sent["json"]["event_type"] == "MODERATED"
    assert sent["json"]["moderator_id"] == moderator_id
    assert sent["json"]["moderator_comment"] == "ok"
    assert "idempotency_key" in sent["json"]
    assert "occurred_at" in sent["json"]
    assert sent["json"]["expected_updated_at"] == card.json_after["updated_at"]
    event = db_session.scalar(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.event_type == "MODERATED",
            OutgoingModerationEvent.delivered.is_(True),
        )
    )
    assert event is not None


def test_protocol_approve_returns_ticket_response_shape(client, db_session) -> None:
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)

    response = client.post(
        f"/api/v1/tickets/{card.id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )

    assert response.status_code == 200
    payload = response.json()
    assert {"id", "product_id", "seller_id", "kind", "status", "queue_priority", "created_at"} <= set(payload)
    assert payload["id"] == card.id
    assert payload["status"] == "APPROVED"


def test_approve_others_card_returns_403(client, db_session) -> None:
    card = make_card(db_session, moderator_id=str(uuid.uuid4()))

    response = client.post(
        f"/api/v1/products/{card.product_id}/approve",
        json={},
        headers=moderator_headers(str(uuid.uuid4())),
    )

    assert response.status_code == 403
    assert response.json()["code"] == "PRODUCT_NOT_ASSIGNED"


def test_approve_after_edited_returns_409(client, db_session) -> None:
    """Seller EDITED during review → card back to PENDING → approve must 409."""
    from tests.helpers import service_headers

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id, status=ModerationCard.Status.IN_REVIEW)
    edited = client.post(
        "/api/v1/events/product",
        headers=service_headers(),
        json={
            "event_type": "EDITED",
            "idempotency_key": str(uuid.uuid4()),
            "product_id": card.product_id,
            "payload": {
                "product_id": card.product_id,
                "json_after": {"skus": [{"id": str(uuid.uuid4())}], "title": "Edited"},
            },
        },
    )
    assert edited.status_code == 202
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.PENDING
    assert card.assigned_moderator_id is None

    response = client.post(
        f"/api/v1/products/{card.product_id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "PRODUCT_WRONG_STATUS"


def test_approve_without_sku_returns_409(client, db_session) -> None:
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id, skus=[])

    response = client.post(
        f"/api/v1/products/{card.product_id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "NO_SKUS"


def test_missing_moderator_identity_returns_401(client, db_session) -> None:
    card = make_card(db_session)

    response = client.post(
        f"/api/v1/products/{card.product_id}/approve",
        json={},
    )

    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"


def _decision_state(db_session, card):
    db_session.expire_all()
    db_session.refresh(card)
    events = db_session.scalars(select(OutgoingModerationEvent).where(OutgoingModerationEvent.card_id == card.id)).all()
    return card.status, [e for e in events if e.delivered]


def test_approve_refused_when_b2b_edit_pending_delivery(client, db_session, b2b_recipient) -> None:
    """Edit saved in B2B but PRODUCT_EDITED not delivered yet → approve must refuse (not publish)."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id, status=ModerationCard.Status.IN_REVIEW)
    b2b_recipient.status_code = 409
    b2b_recipient.response_json = {
        "code": "product_edited_pending",
        "message": "Seller edit is pending delivery to moderation; approve would publish an unreviewed card",
    }

    response = client.post(
        f"/api/v1/products/{card.product_id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "PRODUCT_CHANGED"
    status, delivered = _decision_state(db_session, card)
    assert status == ModerationCard.Status.IN_REVIEW
    assert delivered == []
    assert card.assigned_moderator_id == moderator_id


@pytest.mark.parametrize("route", ["product", "ticket"])
def test_approve_without_configured_b2b_keeps_ticket_in_review(client, db_session, b2b_recipient, route) -> None:
    """Canon: B2B error → 500, ticket stays IN_REVIEW; undelivered outbox kept for retry."""
    settings.b2b_base_url = ""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    path = f"/api/v1/products/{card.product_id}/approve" if route == "product" else f"/api/v1/tickets/{card.id}/approve"

    response = client.post(path, json={}, headers=moderator_headers(moderator_id))

    assert response.status_code == 500
    assert response.json()["code"] == "B2B_EVENT_FAILED"
    status, delivered = _decision_state(db_session, card)
    assert status == ModerationCard.Status.IN_REVIEW
    assert delivered == []
    assert card.decision_at is None and card.assigned_moderator_id == moderator_id
    undelivered = db_session.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.delivered.is_(False),
        )
    ).all()
    assert len(undelivered) == 1
    assert b2b_recipient.calls == []


@pytest.mark.parametrize("failure", ["connect_error", "timeout", "server_error", "rejected"])
def test_failed_delivery_keeps_ticket_in_review_and_retry_succeeds(client, db_session, b2b_recipient, failure) -> None:
    """Ambiguous delivery failure: IN_REVIEW + undelivered; retry reuses exact body/key/occurred_at."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    if failure == "connect_error":
        b2b_recipient.error = httpx.ConnectError("b2b down")
    elif failure == "timeout":
        b2b_recipient.error = httpx.ReadTimeout("b2b slow")
    else:
        b2b_recipient.status_code = 500 if failure == "server_error" else 409

    response = client.post(
        f"/api/v1/products/{card.product_id}/approve", json={}, headers=moderator_headers(moderator_id)
    )
    assert response.status_code == 500
    assert response.json()["code"] == "B2B_EVENT_FAILED"
    status, delivered = _decision_state(db_session, card)
    assert status == ModerationCard.Status.IN_REVIEW and delivered == []
    assert card.decision_at is None and card.assigned_moderator_id == moderator_id
    first_body = {k: v for k, v in b2b_recipient.calls[0]["json"].items() if not str(k).startswith("_")}

    b2b_recipient.error = None
    b2b_recipient.status_code = 204
    retry = client.post(
        f"/api/v1/products/{card.product_id}/approve", json={}, headers=moderator_headers(moderator_id)
    )
    assert retry.status_code == 200 and retry.json()["status"] == "MODERATED"
    status, delivered = _decision_state(db_session, card)
    assert status == ModerationCard.Status.MODERATED and len(delivered) == 1
    second = {k: v for k, v in b2b_recipient.calls[1]["json"].items() if not str(k).startswith("_")}
    assert second == first_body


def test_failed_block_delivery_keeps_ticket_in_review(client, db_session, b2b_recipient) -> None:
    from app.models import BlockingReason

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = db_session.scalar(select(BlockingReason).where(BlockingReason.hard_block.is_(False)))
    b2b_recipient.error = httpx.ConnectError("b2b down")

    response = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(moderator_id),
    )

    assert response.status_code == 500
    assert response.json()["code"] == "B2B_EVENT_FAILED"
    assert _decision_state(db_session, card) == (ModerationCard.Status.IN_REVIEW, [])
    assert card.decision_at is None


def test_approve_retry_after_lost_response_completes_without_reapply(client, db_session, b2b_recipient) -> None:
    """Lost response: first attempt leaves IN_REVIEW; retry posts same body/key/occurred_at; 204 finalizes."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    b2b_recipient.error = httpx.ReadTimeout("response lost after B2B applied")

    first = client.post(
        f"/api/v1/products/{card.product_id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    assert first.status_code == 500
    assert first.json()["code"] == "B2B_EVENT_FAILED"
    assert len(b2b_recipient.calls) == 1
    original = {k: v for k, v in b2b_recipient.calls[0]["json"].items() if not str(k).startswith("_")}
    status, delivered = _decision_state(db_session, card)
    assert status == ModerationCard.Status.IN_REVIEW and delivered == []
    assert card.decision_at is None

    b2b_recipient.error = None
    b2b_recipient.status_code = 204
    retry = client.post(
        f"/api/v1/products/{card.product_id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    assert retry.status_code == 200
    assert retry.json()["status"] == "MODERATED"
    assert len(b2b_recipient.calls) == 2
    second = {k: v for k, v in b2b_recipient.calls[1]["json"].items() if not str(k).startswith("_")}
    assert second == original
    assert second["idempotency_key"] == original["idempotency_key"]
    assert second["occurred_at"] == original["occurred_at"]
    status, delivered = _decision_state(db_session, card)
    assert status == ModerationCard.Status.MODERATED and len(delivered) == 1
    assert delivered[0].idempotency_key == original["idempotency_key"]


def test_approve_retry_after_real_edit_still_rejected(client, db_session, b2b_recipient) -> None:
    """After lost response (still IN_REVIEW), real seller edit on B2B → retry 409 PRODUCT_CHANGED."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    b2b_recipient.error = httpx.ReadTimeout("lost")

    first = client.post(
        f"/api/v1/tickets/{card.id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    assert first.status_code == 500
    assert first.json()["code"] == "B2B_EVENT_FAILED"
    status, delivered = _decision_state(db_session, card)
    assert status == ModerationCard.Status.IN_REVIEW and delivered == []

    b2b_recipient.error = None
    b2b_recipient.status_code = 409
    b2b_recipient.response_json = {
        "code": "product_edited_pending",
        "message": "Product changed after the moderation decision",
    }
    retry = client.post(
        f"/api/v1/tickets/{card.id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    assert retry.status_code == 409
    assert retry.json()["code"] == "PRODUCT_CHANGED"
    status, delivered = _decision_state(db_session, card)
    assert status == ModerationCard.Status.IN_REVIEW and delivered == []
    assert card.decision_at is None
    leftover = db_session.scalars(
        select(OutgoingModerationEvent).where(OutgoingModerationEvent.card_id == card.id)
    ).all()
    assert leftover == []


def test_block_retry_after_lost_response_completes_without_reapply(client, db_session, b2b_recipient) -> None:
    """Block lost-response: IN_REVIEW after fail; same BLOCKED body/key on retry; 204 finalizes."""
    from app.models import BlockingReason

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = db_session.scalar(select(BlockingReason).where(BlockingReason.hard_block.is_(False)))
    assert reason is not None
    b2b_recipient.error = httpx.ReadTimeout("lost block ack")

    first = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(moderator_id),
    )
    assert first.status_code == 500
    assert first.json()["code"] == "B2B_EVENT_FAILED"
    original = {k: v for k, v in b2b_recipient.calls[0]["json"].items() if not str(k).startswith("_")}
    status, delivered = _decision_state(db_session, card)
    assert status == ModerationCard.Status.IN_REVIEW and delivered == []

    b2b_recipient.error = None
    b2b_recipient.status_code = 204
    retry = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(moderator_id),
    )
    assert retry.status_code == 200
    assert retry.json()["status"] == "BLOCKED"
    second = {k: v for k, v in b2b_recipient.calls[1]["json"].items() if not str(k).startswith("_")}
    assert second == original
    status, delivered = _decision_state(db_session, card)
    assert status == ModerationCard.Status.BLOCKED and len(delivered) == 1


def test_retry_with_different_decision_supersedes_undelivered(client, db_session, b2b_recipient) -> None:
    """Failed approve leaves undelivered; different block decision supersedes and uses a new key."""
    from app.models import BlockingReason

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = db_session.scalar(select(BlockingReason).where(BlockingReason.hard_block.is_(False)))
    assert reason is not None
    b2b_recipient.error = httpx.ConnectError("b2b down")

    failed = client.post(
        f"/api/v1/tickets/{card.id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    assert failed.status_code == 500
    assert failed.json()["code"] == "B2B_EVENT_FAILED"
    undelivered = db_session.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.delivered.is_(False),
        )
    ).all()
    assert len(undelivered) == 1 and undelivered[0].event_type == "MODERATED"
    old_key = undelivered[0].idempotency_key

    b2b_recipient.error = None
    b2b_recipient.status_code = 204
    blocked = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(moderator_id),
    )
    assert blocked.status_code == 200
    assert blocked.json()["status"] == "BLOCKED"
    assert b2b_recipient.calls[-1]["json"]["event_type"] == "BLOCKED"
    assert b2b_recipient.calls[-1]["json"]["idempotency_key"] != old_key
    status, delivered = _decision_state(db_session, card)
    assert status == ModerationCard.Status.BLOCKED and len(delivered) == 1
    assert delivered[0].event_type == "BLOCKED"

@pytest.mark.parametrize("route", ["product", "ticket"])
@pytest.mark.parametrize(
    ("status", "own_card", "product_status", "ticket_status", "product_code", "ticket_code"),
    [
        # Ticket foreign → 409 (protocols moderation/openapi.yaml:344–348); product foreign → 403.
        (ModerationCard.Status.IN_REVIEW, False, 403, 409, "PRODUCT_NOT_ASSIGNED", "TICKET_NOT_ASSIGNED"),
        (ModerationCard.Status.HARD_BLOCKED, True, 409, 409, "HARD_BLOCKED", "HARD_BLOCKED"),
        (ModerationCard.Status.HARD_BLOCKED, False, 409, 409, "HARD_BLOCKED", "HARD_BLOCKED"),
        (ModerationCard.Status.PENDING, True, 409, 409, "PRODUCT_WRONG_STATUS", "TICKET_WRONG_STATUS"),
        (ModerationCard.Status.MODERATED, True, 409, 409, "PRODUCT_WRONG_STATUS", "TICKET_WRONG_STATUS"),
    ],
    ids=["foreign-moderator", "hard-blocked", "hard-blocked-foreign", "pending", "already-moderated"],
)
def test_approve_status_codes_per_openapi_ticket_vs_product_route(
    client, db_session, route, status, own_card, product_status, ticket_status, product_code, ticket_code
) -> None:
    """OpenAPI: ticket approve refusal is 409; product route keeps 403 for foreign assignment."""
    owner = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=owner, status=status)
    caller = owner if own_card else str(uuid.uuid4())
    path = f"/api/v1/products/{card.product_id}/approve" if route == "product" else f"/api/v1/tickets/{card.id}/approve"

    response = client.post(path, json={}, headers=moderator_headers(caller))

    expected_status = ticket_status if route == "ticket" else product_status
    assert response.status_code == expected_status
    assert response.json()["code"] == (ticket_code if route == "ticket" else product_code)

def test_verified_jwt_is_the_only_identity_when_insecure_auth_is_off(client, db_session, monkeypatch) -> None:
    from app.auth import create_access_token

    monkeypatch.setattr(settings, "insecure_moderator_auth", False)
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    path = f"/api/v1/products/{card.product_id}/approve"

    assert client.post(path, json={}, headers=moderator_headers(moderator_id)).status_code == 401
    forged = "x." + base64.urlsafe_b64encode(json.dumps({"sub": moderator_id}).encode()).decode().rstrip("=") + ".y"
    assert client.post(path, json={}, headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    signed = {"Authorization": f"Bearer {create_access_token(moderator_id)}"}
    assert client.post(path, json={}, headers=signed).status_code == 200


def test_concurrent_seller_edit_and_approve_on_sqlite_does_not_publish_edited_card(
    concurrent_env, monkeypatch
) -> None:
    """Parallel EDITED ingest + approve on file SQLite: never MODERATED with unseen json_after."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from tests.helpers import service_headers

    client, Session, recipient = concurrent_env
    moderator_id = str(uuid.uuid4())
    edited_title = "Seller changed while approve raced"
    with Session() as db:
        card = make_card(
            db,
            moderator_id=moderator_id,
            status=ModerationCard.Status.IN_REVIEW,
            json_after={"title": "Reviewed snapshot", "skus": [{"id": str(uuid.uuid4())}]},
        )
        card_id = card.id
        product_id = card.product_id

    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    barrier = Barrier(2)

    def approve():
        barrier.wait()
        return client.post(
            f"/api/v1/tickets/{card_id}/approve",
            json={},
            headers=moderator_headers(moderator_id),
        )

    def edited_event():
        barrier.wait()
        return client.post(
            "/api/v1/events/product",
            headers=service_headers(settings.service_key),
            json={
                "event_type": "PRODUCT_EDITED",
                "idempotency_key": str(uuid.uuid4()),
                "occurred_at": "2026-01-01T00:00:00Z",
                "payload": {
                    "product_id": product_id,
                    "json_after": {"title": edited_title, "skus": [{"id": str(uuid.uuid4())}]},
                },
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        approve_r = pool.submit(approve)
        edit_r = pool.submit(edited_event)
        approve_resp, edit_resp = approve_r.result(), edit_r.result()

    assert edit_resp.status_code in {200, 202}, edit_resp.text
    # B2B must not be told MODERATED for the post-edit payload the moderator never reviewed.
    moderated_payloads = [
        c["json"]
        for c in recipient.calls
        if (c.get("json") or {}).get("event_type") == "MODERATED"
    ]
    for payload in moderated_payloads:
        # Outgoing MODERATED carries the snapshot from the card at send time; reject edited title.
        assert edited_title not in json.dumps(payload)

    with Session() as db:
        final = db.get(ModerationCard, card_id)
        assert final is not None
        # Must not end as MODERATED while carrying the unseen edit.
        if final.status == ModerationCard.Status.MODERATED:
            assert (final.json_after or {}).get("title") != edited_title
        else:
            # Edit won / approve rolled back: card awaits (re)review; no delivered MODERATED for edit.
            delivered = db.scalars(
                select(OutgoingModerationEvent).where(
                    OutgoingModerationEvent.card_id == card_id,
                    OutgoingModerationEvent.delivered.is_(True),
                    OutgoingModerationEvent.event_type == "MODERATED",
                )
            ).all()
            for row in delivered:
                assert edited_title not in (row.payload_text or "")
        assert approve_resp.status_code in {200, 409}


def test_ticket_block_foreign_returns_409(client, db_session) -> None:
    """protocols moderation/openapi.yaml:373–374 — ticket block foreign → 409."""
    owner = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=owner)
    reason = db_session.scalars(select(BlockingReason)).first()
    assert reason is not None
    response = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(str(uuid.uuid4())),
    )
    assert response.status_code == 409
    assert response.json()["code"] == "TICKET_NOT_ASSIGNED"


def test_ticket_approve_wrong_types_returns_400_validation_error(client, db_session) -> None:
    """RequestValidationError → 400 VALIDATION_ERROR flat; ticket unchanged."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    response = client.post(
        f"/api/v1/tickets/{card.id}/approve",
        json={"comment": 5},
        headers=moderator_headers(moderator_id),
    )
    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert "input_value" not in body["message"]
    assert "ctx" not in body["message"]
    assert "{" not in body["message"]  # no pydantic error-list dump
    assert "comment" in body["message"].casefold()
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.IN_REVIEW


def test_approve_empty_comment_preserved_and_absent_is_null(client, db_session, monkeypatch) -> None:
    """comment="" → B2B moderator_comment ""; omit comment → null."""
    settings.b2b_base_url = "https://b2b.example.test"
    sent: dict = {}

    class Response:
        status_code = 200

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        sent.setdefault("calls", []).append(json)
        return Response()

    monkeypatch.setattr("app.services.httpx.post", fake_post)

    empty_mod = str(uuid.uuid4())
    empty_card = make_card(db_session, moderator_id=empty_mod)
    ok = client.post(
        f"/api/v1/tickets/{empty_card.id}/approve",
        json={"comment": ""},
        headers=moderator_headers(empty_mod),
    )
    assert ok.status_code == 200, ok.text
    db_session.refresh(empty_card)
    assert empty_card.decision_comment == ""
    assert sent["calls"][0]["moderator_comment"] == ""

    absent_mod = str(uuid.uuid4())
    absent_card = make_card(db_session, moderator_id=absent_mod)
    ok2 = client.post(
        f"/api/v1/tickets/{absent_card.id}/approve",
        json={},
        headers=moderator_headers(absent_mod),
    )
    assert ok2.status_code == 200, ok2.text
    assert sent["calls"][1]["moderator_comment"] is None



def test_stale_decision_lease_token_is_taken_over(client, db_session, b2b_recipient) -> None:
    """Expired lease + stale token UUID: new decision takes over and finalizes."""
    from datetime import datetime, timedelta, timezone

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    card.decision_lease = str(uuid.uuid4())
    card.decision_lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()

    ok = client.post(
        f"/api/v1/products/{card.product_id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    assert ok.status_code == 200, ok.text
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.MODERATED
    assert card.decision_lease is None
    assert card.decision_lease_expires_at is None


def test_stale_inflight_resends_same_undelivered_body(client, db_session, b2b_recipient) -> None:
    """Expired lease with undelivered+inflight row: retry reuses exact body/key (takeover clears inflight)."""
    from datetime import datetime, timedelta, timezone

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    b2b_recipient.error = httpx.ReadTimeout("lost")
    first = client.post(
        f"/api/v1/tickets/{card.id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    assert first.status_code == 500
    original = {k: v for k, v in b2b_recipient.calls[0]["json"].items() if not str(k).startswith("_")}
    db_session.expire_all()
    db_session.refresh(card)
    undelivered = db_session.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.delivered.is_(False),
        )
    ).all()
    assert len(undelivered) == 1
    undelivered[0].inflight = True
    card.decision_lease = undelivered[0].id
    card.decision_lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    db_session.commit()

    b2b_recipient.error = None
    b2b_recipient.status_code = 204
    retry = client.post(
        f"/api/v1/tickets/{card.id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    assert retry.status_code == 200, retry.text
    second = {k: v for k, v in b2b_recipient.calls[-1]["json"].items() if not str(k).startswith("_")}
    assert second == original


def test_fresh_decision_lease_returns_409_immediately(client, db_session, b2b_recipient) -> None:
    """Fresh (unexpired) lease → immediate 409 DECISION_IN_PROGRESS, no sleep/503."""
    import time
    from datetime import datetime, timedelta, timezone

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    card.decision_lease = str(uuid.uuid4())
    card.decision_lease_expires_at = datetime.now(timezone.utc) + timedelta(seconds=60)
    db_session.commit()

    started = time.monotonic()
    response = client.post(
        f"/api/v1/tickets/{card.id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, elapsed
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "TICKET_WRONG_STATUS"
    assert body["details"]["reason"] == "DECISION_IN_PROGRESS"
    assert b2b_recipient.calls == []


def test_product_edited_during_delivery_returns_409_and_card_pending(
    client, db_session, b2b_recipient, monkeypatch
) -> None:
    """PRODUCT_EDITED mid-HTTP: finalize CAS fails cleanly → 409; card PENDING; no StaleDataError 500."""
    from sqlalchemy.orm import sessionmaker

    from app.services import handle_product_event

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    product_id = card.product_id
    card_id = card.id
    real_post = b2b_recipient.post
    SideSession = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False)

    def post_then_edit(url, json=None, headers=None, timeout=None, **kwargs):
        with SideSession() as side:
            handle_product_event(
                side,
                {
                    "event_type": "PRODUCT_EDITED",
                    "idempotency_key": str(uuid.uuid4()),
                    "occurred_at": "2026-01-01T00:00:00Z",
                    "payload": {
                        "product_id": product_id,
                        "json_after": {"title": "edited-mid-flight", "skus": [{"id": str(uuid.uuid4())}]},
                    },
                },
            )
        return real_post(url, json=json, headers=headers, timeout=timeout, **kwargs)

    monkeypatch.setattr("app.services.httpx.post", post_then_edit)

    response = client.post(
        f"/api/v1/products/{product_id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "PRODUCT_WRONG_STATUS"
    db_session.expire_all()
    fresh = db_session.get(ModerationCard, card_id)
    assert fresh is not None
    assert fresh.status == ModerationCard.Status.PENDING
    assert fresh.decision_lease is None


def test_unhandled_exception_returns_flat_internal_error(db_session, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from app import services
    from app.db import get_db
    from app.main import app

    def boom(*_a, **_k):
        raise RuntimeError("unexpected boom")

    monkeypatch.setattr(services, "approve_card", boom)

    def _override():
        yield db_session

    app.dependency_overrides[get_db] = _override
    try:
        with TestClient(app, raise_server_exceptions=False) as c:
            response = c.post(
                f"/api/v1/products/{uuid.uuid4()}/approve",
                json={},
                headers=moderator_headers(str(uuid.uuid4())),
            )
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 500
    assert response.json() == {"code": "INTERNAL_ERROR", "message": "Internal server error"}


@pytest.mark.parametrize("route", ["product", "ticket"])
def test_product_deleted_during_delivery_returns_404(
    client, db_session, b2b_recipient, monkeypatch, route
) -> None:
    """DELETED mid-HTTP: finalize finds no card → 404 TICKET/PRODUCT_NOT_FOUND."""
    from sqlalchemy.orm import sessionmaker

    from app.services import handle_product_event

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    product_id = card.product_id
    card_id = card.id
    real_post = b2b_recipient.post
    SideSession = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False)

    def post_then_delete(url, json=None, headers=None, timeout=None, **kwargs):
        with SideSession() as side:
            handle_product_event(
                side,
                {
                    "event_type": "DELETED",
                    "idempotency_key": str(uuid.uuid4()),
                    "occurred_at": "2026-01-01T00:00:00Z",
                    "payload": {"product_id": product_id},
                },
            )
        return real_post(url, json=json, headers=headers, timeout=timeout, **kwargs)

    monkeypatch.setattr("app.services.httpx.post", post_then_delete)
    path = (
        f"/api/v1/products/{product_id}/approve"
        if route == "product"
        else f"/api/v1/tickets/{card_id}/approve"
    )
    response = client.post(path, json={}, headers=moderator_headers(moderator_id))
    assert response.status_code == 404, response.text
    expected = "PRODUCT_NOT_FOUND" if route == "product" else "TICKET_NOT_FOUND"
    assert response.json()["code"] == expected
    db_session.expire_all()
    assert db_session.get(ModerationCard, card_id) is None


def test_original_request_after_takeover_returns_200_same_result(concurrent_env, monkeypatch) -> None:
    """Lease expires mid-HTTP; retry finalizes; original 2xx then CAS-miss → still 200 same result."""
    import threading
    from datetime import datetime, timedelta, timezone

    client, Session, recipient = concurrent_env
    moderator_id = str(uuid.uuid4())
    with Session() as db:
        card = make_card(db, moderator_id=moderator_id)
        product_id = card.product_id
        card_id = card.id

    entered = threading.Barrier(2)
    release_original = threading.Event()
    real_post = recipient.post
    stall_once = {"armed": True}

    def stall_then_ok(url, json=None, headers=None, timeout=None, **kwargs):
        if stall_once["armed"]:
            stall_once["armed"] = False
            entered.wait(timeout=10)
            assert release_original.wait(timeout=20)
        return real_post(url, json=json, headers=headers, timeout=timeout, **kwargs)

    monkeypatch.setattr("app.services.httpx.post", stall_then_ok)
    outcomes: dict = {}

    def original():
        outcomes["orig"] = client.post(
            f"/api/v1/products/{product_id}/approve",
            json={},
            headers=moderator_headers(moderator_id),
        )

    t = threading.Thread(target=original)
    t.start()
    entered.wait(timeout=10)

    # Expire lease so retry can take over while original is mid-HTTP.
    with Session() as side:
        row = side.get(ModerationCard, card_id)
        assert row is not None and row.decision_lease is not None
        row.decision_lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        side.commit()

    monkeypatch.setattr("app.services.httpx.post", real_post)
    retry = client.post(
        f"/api/v1/products/{product_id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["status"] == "MODERATED"
    release_original.set()
    t.join(timeout=30)

    orig = outcomes["orig"]
    assert orig.status_code == 200, orig.text
    assert orig.json()["status"] == "MODERATED"
    with Session() as db:
        final = db.get(ModerationCard, card_id)
        assert final is not None and final.status == ModerationCard.Status.MODERATED


def test_old_undelivered_approve_is_not_resent_for_reissued_card_with_new_version(
    client, db_session, b2b_recipient
) -> None:
    """Edit + re-issue: an approve saved for the previous version/claim is never resent for the new one.

    First approve of version v1 is not delivered (lost). The card is then issued again for version v2
    (seller edit + new claim) while the old row is still there. The next approve must go to B2B with
    v2 as ``expected_updated_at`` and a new idempotency key — never the stored v1 decision.
    """
    from datetime import datetime, timedelta, timezone

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    b2b_recipient.error = httpx.ReadTimeout("lost")
    first = client.post(f"/api/v1/tickets/{card.id}/approve", json={}, headers=moderator_headers(moderator_id))
    assert first.status_code == 500
    old = b2b_recipient.calls[0]["json"]

    # Re-issue for the new version: new snapshot (v2, two SKUs) and a new claim by the same moderator.
    db_session.refresh(card)
    v2 = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
    card.json_after = {**(card.json_after or {}), "updated_at": v2, "skus": [{"id": "a"}, {"id": "b"}]}
    card.claimed_at = datetime.now(timezone.utc) + timedelta(seconds=5)
    db_session.commit()

    b2b_recipient.error = None
    b2b_recipient.status_code = 204
    retry = client.post(f"/api/v1/tickets/{card.id}/approve", json={}, headers=moderator_headers(moderator_id))
    assert retry.status_code == 200, retry.text
    sent = b2b_recipient.calls[-1]["json"]
    assert sent["expected_updated_at"] == v2
    assert sent["idempotency_key"] != old["idempotency_key"]
    leftover = db_session.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.idempotency_key == old["idempotency_key"],
        )
    ).all()
    assert leftover == []


@pytest.mark.parametrize("route", ["ticket", "product"])
def test_started_approve_is_refused_after_edit_and_reissue_to_same_moderator(
    client, db_session, b2b_recipient, monkeypatch, route
) -> None:
    """Approve already read the card; meanwhile the seller edits and the card is issued AGAIN to the
    same moderator (new version, new claim). The started approve belongs to the interrupted review:
    canon «Товар изменился (EDITED) во время review» → 409, and nothing is sent to B2B.
    """
    import app.services as services
    from datetime import datetime, timedelta, timezone

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    product_id = card.product_id
    real_execute = services._execute_decision
    interleaved = {"done": False}

    def edit_and_reissue_then_continue(db, card_obj, **kwargs):
        if not interleaved["done"]:
            interleaved["done"] = True
            v2 = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
            services.handle_product_event(
                db,
                {
                    "event_type": "EDITED",
                    "idempotency_key": str(uuid.uuid4()),
                    "product_id": product_id,
                    "payload": {
                        "product_id": product_id,
                        "json_after": {"skus": [{"id": str(uuid.uuid4())}], "title": "Edited", "updated_at": v2},
                    },
                },
            )
            reissued = services.claim_next(db, moderator_id=moderator_id)
            assert reissued is not None and reissued.id == card_obj.id
            assert reissued.status == ModerationCard.Status.IN_REVIEW
            assert reissued.assigned_moderator_id == moderator_id
        return real_execute(db, card_obj, **kwargs)

    monkeypatch.setattr(services, "_execute_decision", edit_and_reissue_then_continue)
    url = f"/api/v1/tickets/{card.id}/approve" if route == "ticket" else f"/api/v1/products/{product_id}/approve"
    response = client.post(url, json={}, headers=moderator_headers(moderator_id))

    assert response.status_code == 409, response.text
    assert b2b_recipient.calls == []
    db_session.expire_all()
    fresh = db_session.get(ModerationCard, card.id)
    assert fresh.status == ModerationCard.Status.IN_REVIEW  # the new review is untouched
    assert fresh.decision_lease is None

    # A NEW approve in the new review (after the moderator looked at v2) goes through as usual.
    b2b_recipient.status_code = 204
    again = client.post(url, json={}, headers=moderator_headers(moderator_id))
    assert again.status_code == 200, again.text
    assert b2b_recipient.calls[-1]["json"]["expected_updated_at"] == fresh.json_after["updated_at"]


@pytest.mark.parametrize("route", ["ticket", "product"])
@pytest.mark.parametrize("seller_event", ["EDITED", "DELETED"])
def test_edit_between_saving_decision_and_its_reread_returns_409_and_sends_nothing(
    client, db_session, b2b_recipient, route, seller_event
) -> None:
    """The decision row is committed; BEFORE the service re-reads it for sending, the seller edits the
    product (EDITED deletes the undelivered row and resets the review) — or deletes it.

    Canon «Товар изменился (EDITED) во время review»: the approve gets 409 (404 if the product is gone),
    never a 500, and the old decision is not sent to B2B.
    """
    from sqlalchemy import event as sa_event
    from sqlalchemy.orm import sessionmaker

    import app.services as services

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    card_id, product_id = card.id, card.product_id
    peer = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False)
    state = {"armed": False, "done": False}

    def after_flush(session, flush_context):
        if session is db_session and not state["done"]:
            if any(isinstance(obj, OutgoingModerationEvent) for obj in session.new):
                state["armed"] = True  # this transaction saves the decision row

    def after_commit(session):
        if session is db_session and state["armed"] and not state["done"]:
            state["done"] = True  # decision row is committed; the re-read has not happened yet
            with peer() as s:
                services.handle_product_event(
                    s,
                    {
                        "event_type": seller_event,
                        "idempotency_key": str(uuid.uuid4()),
                        "product_id": product_id,
                        "payload": {
                            "product_id": product_id,
                            "json_after": {"skus": [{"id": str(uuid.uuid4())}], "title": "Edited", "updated_at": "2030-01-01T00:00:00Z"},
                        },
                    },
                )

    sa_event.listen(db_session, "after_flush", after_flush)
    sa_event.listen(db_session, "after_commit", after_commit)
    try:
        url = f"/api/v1/tickets/{card_id}/approve" if route == "ticket" else f"/api/v1/products/{product_id}/approve"
        response = client.post(url, json={}, headers=moderator_headers(moderator_id))
    finally:
        sa_event.remove(db_session, "after_flush", after_flush)
        sa_event.remove(db_session, "after_commit", after_commit)

    assert state["done"], "the seller event must land between saving the decision and its re-read"
    assert b2b_recipient.calls == []  # the old decision never left Moderation
    db_session.expire_all()
    remaining = db_session.scalars(
        select(OutgoingModerationEvent).where(OutgoingModerationEvent.card_id == card_id)
    ).all()
    assert remaining == []
    if seller_event == "EDITED":
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "PRODUCT_CHANGED"
        fresh = db_session.get(ModerationCard, card_id)
        assert fresh.status == ModerationCard.Status.PENDING  # back in the queue for a new review
        assert fresh.decision_lease is None
    else:
        assert response.status_code == 404, response.text
        assert db_session.get(ModerationCard, card_id) is None
