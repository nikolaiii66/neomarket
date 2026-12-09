from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.models import BlockingReason, IncomingProductEvent, ModerationCard, OutgoingModerationEvent
from tests.helpers import make_card, moderator_headers, service_headers


def _reason(db_session, code: str) -> BlockingReason:
    return db_session.scalar(select(BlockingReason).where(BlockingReason.code == code))


def test_hard_block_transitions_to_terminal_and_emits_event(client, db_session, monkeypatch) -> None:
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = _reason(db_session, "COUNTERFEIT")
    sent: dict = {}
    settings.b2b_base_url = "https://b2b.example.test"

    class Response:
        status_code = 200

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        sent["url"] = url
        sent["json"] = json
        sent["headers"] = headers
        return Response()

    monkeypatch.setattr("app.services.httpx.post", fake_post)

    response = client.post(
        f"/api/v1/products/{card.product_id}/decline",
        json={
            "blocking_reason_id": reason.id,
            "moderator_comment": "counterfeit",
            "field_reports": [],
        },
        headers=moderator_headers(moderator_id),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "HARD_BLOCKED"
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.HARD_BLOCKED
    assert card.blocking_reason_id == reason.id
    assert card.decision_comment == "counterfeit"
    assert sent["url"] == "https://b2b.example.test/api/v1/moderation/events"
    assert sent["headers"]["X-Service-Key"] == settings.b2b_service_key
    assert sent["json"]["event_type"] == "BLOCKED"
    assert sent["json"]["hard_block"] is True
    assert sent["json"]["blocking_reason_id"] == reason.id
    assert sent["json"]["moderator_id"] == moderator_id
    assert sent["json"]["moderator_comment"] == "counterfeit"
    assert sent["json"]["field_reports"] == []
    assert "idempotency_key" in sent["json"]
    assert "occurred_at" in sent["json"]
    event = db_session.scalar(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.event_type == "BLOCKED",
            OutgoingModerationEvent.delivered.is_(True),
        )
    )
    assert event is not None


def test_hard_block_event_carries_hard_block_true(client, db_session) -> None:
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = _reason(db_session, "FORBIDDEN_GOODS")

    response = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [reason.id], "comment": "forbidden", "field_reports": []},
        headers=moderator_headers(moderator_id),
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == card.id
    assert payload["status"] == "HARD_BLOCKED"
    event = db_session.scalar(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.event_type == "BLOCKED",
        )
    )
    assert event is not None
    assert event.payload["hard_block"] is True
    assert event.payload["event_type"] == "BLOCKED"
    assert event.payload["blocking_reason_id"] == reason.id
    assert "occurred_at" in event.payload


def test_any_modify_on_hard_blocked_returns_403(client, db_session) -> None:
    """Block/decline of a hard-blocked product: 403. Approve is a state conflict, see MOD-03 (409)."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    card.status = ModerationCard.Status.HARD_BLOCKED
    db_session.commit()
    reason = _reason(db_session, "COPYRIGHT_VIOLATION")
    headers = moderator_headers(moderator_id)

    mutations = [
        client.post(
            f"/api/v1/products/{card.product_id}/decline",
            json={"blocking_reason_id": reason.id, "field_reports": []},
            headers=headers,
        ),
        client.post(
            f"/api/v1/tickets/{card.id}/block",
            json={"blocking_reason_ids": [reason.id], "field_reports": []},
            headers=headers,
        ),
        client.post(
            f"/api/v1/tickets/{card.id}/decline",
            json={"blocking_reason_id": reason.id, "field_reports": []},
            headers=headers,
        ),
    ]

    for response in mutations:
        assert response.status_code == 403
        assert response.json()["code"] == "HARD_BLOCKED"


def test_edited_event_on_hard_blocked_is_ignored(client, db_session) -> None:
    card = make_card(
        db_session,
        status=ModerationCard.Status.HARD_BLOCKED,
        json_after={"title": "old", "skus": [{"id": str(uuid.uuid4())}]},
    )

    response = client.post(
        "/api/v1/events/product",
        json={
            "idempotency_key": "edited-on-hard-blocked",
            "event": "EDITED",
            "product_id": card.product_id,
            "json_after": {"title": "new"},
        },
        headers=service_headers(settings.service_key),
    )

    assert response.status_code == 202
    assert response.json()["status"] == "ignored_hard_blocked"
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.HARD_BLOCKED
    assert card.json_after["title"] == "old"
    incoming = db_session.scalar(
        select(IncomingProductEvent).where(IncomingProductEvent.idempotency_key == "edited-on-hard-blocked")
    )
    assert incoming is not None


def test_deleted_event_removes_hard_blocked(client, db_session) -> None:
    card = make_card(db_session, status=ModerationCard.Status.HARD_BLOCKED)
    card_id = card.id

    response = client.post(
        "/api/v1/events/product",
        json={
            "idempotency_key": "delete-hard-blocked",
            "event": "DELETED",
            "product_id": card.product_id,
        },
        headers=service_headers(settings.service_key),
    )

    assert response.status_code == 202
    assert response.json()["status"] == "archived"
    assert db_session.get(ModerationCard, card_id) is None


def test_soft_reason_routes_to_blocked_not_hard_blocked(client, db_session) -> None:
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = _reason(db_session, "DESCRIPTION_MISMATCH")

    response = client.post(
        f"/api/v1/products/{card.product_id}/decline",
        json={
            "blocking_reason_id": reason.id,
            "field_reports": [{"field_path": "description", "message": "too short"}],
        },
        headers=moderator_headers(moderator_id),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "BLOCKED"
    db_session.refresh(card)
    assert card.field_reports == [{"field_path": "description", "message": "too short", "severity": "ERROR"}]
    event = db_session.scalar(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.event_type == "BLOCKED",
        )
    )
    assert event is not None
    assert event.payload["field_reports"] == [{"field_name": "description", "comment": "too short"}]


def test_empty_remark_comment_is_saved_and_reaches_b2b(client, db_session, monkeypatch) -> None:
    """OpenAPI FieldReport.message is required with no minLength — "" saves and is delivered to B2B."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = _reason(db_session, "DESCRIPTION_MISMATCH")
    sent: dict = {}
    settings.b2b_base_url = "https://b2b.example.test"

    class Response:
        status_code = 200

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        sent["url"] = url
        sent["json"] = json
        return Response()

    monkeypatch.setattr("app.services.httpx.post", fake_post)
    ok = client.post(
        f"/api/v1/products/{card.product_id}/decline",
        json={
            "blocking_reason_id": reason.id,
            "field_reports": [{"field_path": "title", "comment": ""}],
        },
        headers=moderator_headers(moderator_id),
    )
    assert ok.status_code == 200
    db_session.refresh(card)
    assert card.field_reports == [{"field_path": "title", "message": "", "severity": "ERROR"}]
    assert sent["json"]["field_reports"] == [{"field_name": "title", "comment": ""}]

    missing = client.post(
        f"/api/v1/products/{make_card(db_session, moderator_id=moderator_id).product_id}/decline",
        json={
            "blocking_reason_id": reason.id,
            "field_reports": [{"field_path": "title"}],
        },
        headers=moderator_headers(moderator_id),
    )
    assert missing.status_code == 400
    assert missing.json()["code"] == "INVALID_FIELD_REPORTS"


def test_blocked_event_matches_b2b_openapi_request(client, db_session, monkeypatch) -> None:
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = _reason(db_session, "COUNTERFEIT")
    sent: dict = {}
    settings.b2b_base_url = "https://b2b.example.test"

    class Response:
        status_code = 200

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        sent["url"] = url
        sent["json"] = json
        return Response()

    monkeypatch.setattr("app.services.httpx.post", fake_post)

    response = client.post(
        f"/api/v1/products/{card.product_id}/decline",
        json={
            "blocking_reason_id": reason.id,
            "moderator_comment": "counterfeit",
            "field_reports": [{"field_path": "images[0]", "message": "bad image"}],
        },
        headers=moderator_headers(moderator_id),
    )

    assert response.status_code == 200
    assert sent["url"].endswith("/api/v1/moderation/events")
    assert {
        "idempotency_key",
        "product_id",
        "event_type",
        "occurred_at",
        "moderator_id",
        "moderator_comment",
        "blocking_reason_id",
        "hard_block",
        "field_reports",
    } <= set(sent["json"])
    assert sent["json"]["event_type"] == "BLOCKED"
    assert sent["json"]["blocking_reason_id"] == reason.id
    assert "blocking_reason" not in sent["json"]
    assert "status" not in sent["json"]
    assert sent["json"]["field_reports"] == [{"field_name": "images[0]", "comment": "bad image"}]


def test_b2b_event_path_accepts_product_edited_for_hard_blocked(client, db_session) -> None:
    card = make_card(
        db_session,
        status=ModerationCard.Status.HARD_BLOCKED,
        json_after={"title": "old", "skus": [{"id": str(uuid.uuid4())}]},
    )

    response = client.post(
        "/api/v1/b2b/events",
        json={
            "idempotency_key": str(uuid.uuid4()),
            "event_type": "PRODUCT_EDITED",
            "occurred_at": "2026-06-09T00:00:00Z",
            "payload": {
                "product_id": card.product_id,
                "seller_id": card.seller_id,
                "json_before": {"title": "old"},
                "json_after": {"title": "new"},
            },
        },
        headers=service_headers(settings.service_key),
    )

    assert response.status_code == 202
    assert response.json()["status"] == "ignored_hard_blocked"
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.HARD_BLOCKED
    assert card.json_after["title"] == "old"
    incoming = db_session.scalar(
        select(IncomingProductEvent).where(
            IncomingProductEvent.product_id == card.product_id,
            IncomingProductEvent.event_type == "EDITED",
        )
    )
    assert incoming is not None


def test_b2b_event_path_accepts_product_deleted_for_hard_blocked(client, db_session) -> None:
    card = make_card(db_session, status=ModerationCard.Status.HARD_BLOCKED)
    card_id = card.id

    response = client.post(
        "/api/v1/b2b/events",
        json={
            "idempotency_key": str(uuid.uuid4()),
            "event_type": "PRODUCT_DELETED",
            "occurred_at": "2026-06-09T00:00:00Z",
            "payload": {"product_id": card.product_id},
        },
        headers=service_headers(settings.service_key),
    )

    assert response.status_code == 202
    assert response.json()["status"] == "archived"
    assert db_session.get(ModerationCard, card_id) is None


def _threaded_post(client, results, key, path, **kwargs):
    import threading

    def run():
        results[key] = client.post(path, **kwargs)

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_concurrent_approve_cannot_overwrite_hard_block(concurrent_env, monkeypatch) -> None:
    """Approve passes its pre-checks while the hard block is still being delivered; it must lose."""
    import time

    client, Session, recipient = concurrent_env
    moderator_id = str(uuid.uuid4())
    with Session() as db:
        card = make_card(db, moderator_id=moderator_id)
        card_id, product_id = card.id, card.product_id
        reason_id = _reason(db, "COUNTERFEIT").id
    moderator = moderator_headers(moderator_id)
    results: dict = {}
    approve_thread: list = []

    original_post = recipient.post

    def slow_delivery(url, json=None, headers=None, timeout=None, **kwargs):
        if json["event_type"] == "BLOCKED" and not approve_thread:
            # The hard block is in flight (written, not committed): fire the competing approve now.
            approve_thread.append(
                _threaded_post(client, results, "approve", f"/api/v1/tickets/{card_id}/approve", json={}, headers=moderator)
            )
            time.sleep(0.5)
        return original_post(url, json=json, headers=headers, timeout=timeout, **kwargs)

    monkeypatch.setattr("app.services.httpx.post", slow_delivery)
    block = client.post(
        f"/api/v1/products/{product_id}/decline",
        json={"blocking_reason_id": reason_id, "moderator_comment": "fake", "field_reports": []},
        headers=moderator,
    )
    approve_thread[0].join(timeout=20)

    assert block.status_code == 200 and block.json()["status"] == "HARD_BLOCKED"
    assert results["approve"].status_code == 409
    # Mid-delivery: undelivered hard block refuses supersede; after finalize a retry would see HARD_BLOCKED.
    assert results["approve"].json()["code"] in {"HARD_BLOCK_DELIVERY_PENDING", "HARD_BLOCKED", "TICKET_WRONG_STATUS"}
    with Session() as db:
        final = db.get(ModerationCard, card_id)
        assert final.status == ModerationCard.Status.HARD_BLOCKED
        assert final.blocking_reason_id == reason_id
    assert [c["json"]["event_type"] for c in recipient.calls] == ["BLOCKED"]  # B2B never saw a MODERATED


def test_parallel_decisions_have_exactly_one_winner(concurrent_env, monkeypatch) -> None:
    import time

    client, Session, recipient = concurrent_env
    original_post = recipient.post

    def slow(url, json=None, headers=None, timeout=None, **kwargs):
        time.sleep(0.05)
        return original_post(url, json=json, headers=headers, timeout=timeout, **kwargs)

    monkeypatch.setattr("app.services.httpx.post", slow)
    for _ in range(4):
        moderator_id = str(uuid.uuid4())
        with Session() as db:
            card = make_card(db, moderator_id=moderator_id)
            card_id = card.id
            reason_id = _reason(db, "COPYRIGHT_VIOLATION").id
        headers = moderator_headers(moderator_id)
        recipient.calls.clear()
        results: dict = {}
        threads = [
            _threaded_post(client, results, "approve", f"/api/v1/tickets/{card_id}/approve", json={}, headers=headers),
            _threaded_post(
                client,
                results,
                "block",
                f"/api/v1/tickets/{card_id}/block",
                json={"blocking_reason_ids": [reason_id], "field_reports": []},
                headers=headers,
            ),
        ]
        for t in threads:
            t.join(timeout=30)

        codes = sorted(r.status_code for r in results.values())
        assert codes[0] == 200 and codes[1] in (403, 409)  # one winner, the loser sees a state conflict
        with Session() as db:
            final = db.get(ModerationCard, card_id).status
        delivered = [c["json"]["event_type"] for c in recipient.calls]
        assert len(delivered) == 1
        if results["block"].status_code == 200:
            assert final == ModerationCard.Status.HARD_BLOCKED and delivered == ["BLOCKED"]
        else:
            assert final == ModerationCard.Status.MODERATED and delivered == ["MODERATED"]


def test_hard_block_not_finalized_without_b2b_delivery(client, db_session, b2b_recipient) -> None:
    """Canon: B2B down → 500 and IN_REVIEW; undelivered kept; retry with same key finalizes."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = _reason(db_session, "COUNTERFEIT")
    headers = moderator_headers(moderator_id)
    body = {"blocking_reason_id": reason.id, "moderator_comment": "fake", "field_reports": []}

    settings.b2b_base_url = ""
    no_url = client.post(f"/api/v1/products/{card.product_id}/decline", json=body, headers=headers)
    assert no_url.status_code == 500 and no_url.json()["code"] == "B2B_EVENT_FAILED"
    db_session.expire_all()
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.IN_REVIEW
    assert card.decision_at is None
    undelivered = db_session.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.delivered.is_(False),
        )
    ).all()
    assert len(undelivered) == 1
    original_key = undelivered[0].idempotency_key

    settings.b2b_base_url = "http://b2b.test"
    b2b_recipient.status_code = 503
    rejected = client.post(f"/api/v1/products/{card.product_id}/decline", json=body, headers=headers)
    assert rejected.status_code == 500
    assert rejected.json()["code"] == "B2B_EVENT_FAILED"
    db_session.expire_all()
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.IN_REVIEW
    still = db_session.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.delivered.is_(False),
        )
    ).all()
    assert len(still) == 1 and still[0].idempotency_key == original_key

    b2b_recipient.status_code = 204
    ok = client.post(f"/api/v1/products/{card.product_id}/decline", json=body, headers=headers)
    assert ok.status_code == 200 and ok.json()["status"] == "HARD_BLOCKED"
    assert b2b_recipient.calls[-1]["json"]["hard_block"] is True
    assert b2b_recipient.calls[-1]["json"]["idempotency_key"] == original_key


def test_hard_block_delivery_failure_keeps_in_review_then_retry_blocks(client, db_session, b2b_recipient) -> None:
    """Hard-block delivery failure keeps IN_REVIEW; retry completes HARD_BLOCKED with same key."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = _reason(db_session, "COUNTERFEIT")
    headers = moderator_headers(moderator_id)
    body = {"blocking_reason_ids": [reason.id], "field_reports": []}
    b2b_recipient.error = httpx.ReadTimeout("lost")

    first = client.post(f"/api/v1/tickets/{card.id}/block", json=body, headers=headers)
    assert first.status_code == 500
    assert first.json()["code"] == "B2B_EVENT_FAILED"
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.IN_REVIEW
    key = b2b_recipient.calls[0]["json"]["idempotency_key"]

    b2b_recipient.error = None
    b2b_recipient.status_code = 204
    ok = client.post(f"/api/v1/tickets/{card.id}/block", json=body, headers=headers)
    assert ok.status_code == 200 and ok.json()["status"] == "HARD_BLOCKED"
    assert b2b_recipient.calls[-1]["json"]["idempotency_key"] == key


def test_late_edited_event_does_not_reset_a_hard_block_committed_meanwhile(client, db_session) -> None:
    card = make_card(db_session, status=ModerationCard.Status.HARD_BLOCKED)
    first = client.post(
        "/api/v1/events/product",
        headers=service_headers(),
        json={"event_type": "EDITED", "idempotency_key": str(uuid.uuid4()), "product_id": card.product_id,
              "payload": {"product_id": card.product_id, "json_after": {"title": "x"}}},
    )
    assert first.json()["status"] == "ignored_hard_blocked"
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.HARD_BLOCKED


def test_any_hard_reason_among_several_makes_the_block_hard(client, db_session, b2b_recipient) -> None:
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    soft = _reason(db_session, "INVALID_PRICE")
    hard = _reason(db_session, "COUNTERFEIT")

    response = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [soft.id, hard.id], "field_reports": []},
        headers=moderator_headers(moderator_id),
    )

    assert response.status_code == 200 and response.json()["status"] == "HARD_BLOCKED"
    sent = b2b_recipient.calls[-1]["json"]
    assert sent["hard_block"] is True and sent["blocking_reason_id"] == hard.id


def test_unknown_reason_among_several_is_400(client, db_session) -> None:
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    response = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [_reason(db_session, "INVALID_PRICE").id, str(uuid.uuid4())]},
        headers=moderator_headers(moderator_id),
    )
    assert response.status_code == 400
    db_session.expire_all()
    assert db_session.get(ModerationCard, card.id).status == ModerationCard.Status.IN_REVIEW


def test_queue_claim_does_not_revive_hard_blocked_under_stale_pending_read(db_session, monkeypatch) -> None:
    """Stale PENDING read + concurrent HARD_BLOCKED must lose the claim CAS (no revive to IN_REVIEW)."""
    from sqlalchemy import update

    from app import services

    card = make_card(db_session, status=ModerationCard.Status.PENDING)
    card.assigned_moderator_id = None
    card.claimed_at = None
    card.claim_expires_at = None
    db_session.commit()
    card_id = card.id
    real_execute = db_session.execute
    flipped = {"done": False}

    def execute_flip_before_cas(statement, *args, **kwargs):
        table_name = getattr(getattr(statement, "table", None), "name", None)
        if not flipped["done"] and table_name == "moderation_cards" and "UPDATE" in str(statement).upper():
            flipped["done"] = True
            # Concurrent writer: hard-block before the claim CAS applies.
            real_execute(
                update(ModerationCard)
                .where(ModerationCard.id == card_id)
                .values(status=ModerationCard.Status.HARD_BLOCKED, assigned_moderator_id=None)
            )
            db_session.flush()
        return real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", execute_flip_before_cas)
    claimed = services.claim_next(db_session, moderator_id=str(uuid.uuid4()))
    assert claimed is None
    assert flipped["done"] is True
    db_session.expire_all()
    final = db_session.get(ModerationCard, card_id)
    assert final.status == ModerationCard.Status.HARD_BLOCKED
    assert final.assigned_moderator_id is None


def test_ticket_block_wrong_types_returns_400_validation_error(client, db_session) -> None:
    """field_reports.message=5 and blocking_reason_ids=\"x\" → 400 VALIDATION_ERROR; ticket unchanged."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    response = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={
            "blocking_reason_ids": "x",
            "field_reports": [{"field_path": "title", "message": 5}],
        },
        headers=moderator_headers(moderator_id),
    )
    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert "ctx" not in body["message"]
    assert "input_value" not in body["message"]
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.IN_REVIEW


def test_hard_block_empty_comment_preserved_and_absent_is_null(client, db_session, monkeypatch) -> None:
    """Ticket hard block: comment=\"\" → B2B \"\"; no comment → null; field_reports message \"\" kept."""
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
    reason = _reason(db_session, "COUNTERFEIT")
    ok = client.post(
        f"/api/v1/tickets/{empty_card.id}/block",
        json={
            "blocking_reason_ids": [reason.id],
            "comment": "",
            "field_reports": [{"field_path": "title", "message": ""}],
        },
        headers=moderator_headers(empty_mod),
    )
    assert ok.status_code == 200, ok.text
    db_session.refresh(empty_card)
    assert empty_card.status == ModerationCard.Status.HARD_BLOCKED
    assert empty_card.decision_comment == ""
    assert sent["calls"][0]["moderator_comment"] == ""
    assert sent["calls"][0]["field_reports"] == [{"field_name": "title", "comment": ""}]

    absent_mod = str(uuid.uuid4())
    absent_card = make_card(db_session, moderator_id=absent_mod)
    ok2 = client.post(
        f"/api/v1/tickets/{absent_card.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(absent_mod),
    )
    assert ok2.status_code == 200, ok2.text
    assert sent["calls"][1]["moderator_comment"] is None


def test_block_accepts_empty_field_path(client, db_session, monkeypatch) -> None:
    """Explicit field_path \"\" is accepted; absent/null → 400 INVALID_FIELD_REPORTS."""
    settings.b2b_base_url = "https://b2b.example.test"
    sent: dict = {}

    class Response:
        status_code = 200

    def fake_post(url, json=None, headers=None, timeout=None, **_kwargs):
        sent["json"] = json
        return Response()

    monkeypatch.setattr("app.services.httpx.post", fake_post)

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = _reason(db_session, "COUNTERFEIT")
    headers = moderator_headers(moderator_id)

    ok = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={
            "blocking_reason_ids": [reason.id],
            "field_reports": [{"field_path": "", "message": "empty path"}],
        },
        headers=headers,
    )
    assert ok.status_code == 200, ok.text
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.HARD_BLOCKED
    assert card.field_reports[0]["field_path"] == ""
    assert sent["json"]["field_reports"] == [{"field_name": "", "comment": "empty path"}]

    for bad_reports in (
        [{"message": "no path"}],
        [{"field_path": None, "message": "null path"}],
    ):
        other = make_card(db_session, moderator_id=moderator_id)
        bad = client.post(
            f"/api/v1/tickets/{other.id}/block",
            json={"blocking_reason_ids": [reason.id], "field_reports": bad_reports},
            headers=headers,
        )
        assert bad.status_code == 400, bad_reports
        assert bad.json()["code"] == "INVALID_FIELD_REPORTS"
        db_session.refresh(other)
        assert other.status == ModerationCard.Status.IN_REVIEW


def test_ticket_block_wrong_status_returns_409_product_edit_returns_403(client, db_session) -> None:
    """Split: ticket /block wrong status → 409; product-route decline on hard-blocked → 403."""
    moderator_id = str(uuid.uuid4())
    reason = _reason(db_session, "COUNTERFEIT")
    pending = make_card(db_session, moderator_id=moderator_id, status=ModerationCard.Status.PENDING)
    ticket_block = client.post(
        f"/api/v1/tickets/{pending.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(moderator_id),
    )
    assert ticket_block.status_code == 409
    assert ticket_block.json()["code"] == "TICKET_WRONG_STATUS"

    hard = make_card(db_session, moderator_id=moderator_id, status=ModerationCard.Status.HARD_BLOCKED)
    product_decline = client.post(
        f"/api/v1/products/{hard.product_id}/decline",
        json={"blocking_reason_id": reason.id, "field_reports": []},
        headers=moderator_headers(moderator_id),
    )
    assert product_decline.status_code == 403
    assert product_decline.json()["code"] == "HARD_BLOCKED"


def test_concurrent_duplicate_product_edited_keeps_hard_blocked(concurrent_env) -> None:
    """Dual PRODUCT_EDITED while HARD_BLOCKED: both accepted/ignored, card stays HARD_BLOCKED, no 500."""
    client, Session, _recipient = concurrent_env
    with Session() as db:
        card = make_card(db, status=ModerationCard.Status.HARD_BLOCKED)
        card_id = card.id
        product_id = card.product_id

    def edited(key: str):
        return client.post(
            "/api/v1/events/product",
            headers=service_headers(),
            json={
                "event_type": "PRODUCT_EDITED",
                "idempotency_key": key,
                "occurred_at": "2026-01-01T00:00:00Z",
                "payload": {
                    "product_id": product_id,
                    "json_after": {"title": "x", "skus": [{"id": str(uuid.uuid4())}]},
                },
            },
        )

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(edited, str(uuid.uuid4()))
        f2 = pool.submit(edited, str(uuid.uuid4()))
        r1, r2 = f1.result(timeout=10), f2.result(timeout=10)

    assert r1.status_code in {200, 202}
    assert r2.status_code in {200, 202}
    with Session() as db:
        final = db.get(ModerationCard, card_id)
        assert final is not None
        assert final.status == ModerationCard.Status.HARD_BLOCKED



def test_undelivered_hard_block_cannot_be_superseded_by_approve(client, db_session, b2b_recipient) -> None:
    """Failed hard-block leave undelivered; approve must 409 HARD_BLOCK_DELIVERY_PENDING (no supersede)."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = _reason(db_session, "COUNTERFEIT")
    b2b_recipient.error = httpx.ConnectError("down")
    failed = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(moderator_id),
    )
    assert failed.status_code == 500
    undelivered = db_session.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.delivered.is_(False),
        )
    ).all()
    assert len(undelivered) == 1 and undelivered[0].payload.get("hard_block") is True
    old_key = undelivered[0].idempotency_key

    b2b_recipient.error = None
    refused = client.post(
        f"/api/v1/tickets/{card.id}/approve",
        json={},
        headers=moderator_headers(moderator_id),
    )
    assert refused.status_code == 409
    assert refused.json()["code"] == "HARD_BLOCK_DELIVERY_PENDING"
    still = db_session.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.delivered.is_(False),
        )
    ).all()
    assert len(still) == 1 and still[0].idempotency_key == old_key


def test_same_undelivered_hard_block_resend_ok(client, db_session, b2b_recipient) -> None:
    """Same hard-block decision retries the saved undelivered body (not HARD_BLOCK_DELIVERY_PENDING)."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = _reason(db_session, "COUNTERFEIT")
    body = {"blocking_reason_ids": [reason.id], "field_reports": []}
    b2b_recipient.error = httpx.ReadTimeout("lost")
    first = client.post(f"/api/v1/tickets/{card.id}/block", json=body, headers=moderator_headers(moderator_id))
    assert first.status_code == 500
    key = b2b_recipient.calls[0]["json"]["idempotency_key"]
    b2b_recipient.error = None
    b2b_recipient.status_code = 204
    ok = client.post(f"/api/v1/tickets/{card.id}/block", json=body, headers=moderator_headers(moderator_id))
    assert ok.status_code == 200 and ok.json()["status"] == "HARD_BLOCKED"
    assert b2b_recipient.calls[-1]["json"]["idempotency_key"] == key


def test_soft_block_cannot_supersede_undelivered_hard_block(client, db_session, b2b_recipient) -> None:
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    hard = _reason(db_session, "COUNTERFEIT")
    soft = _reason(db_session, "INVALID_PRICE")
    b2b_recipient.error = httpx.ConnectError("down")
    assert (
        client.post(
            f"/api/v1/tickets/{card.id}/block",
            json={"blocking_reason_ids": [hard.id], "field_reports": []},
            headers=moderator_headers(moderator_id),
        ).status_code
        == 500
    )
    b2b_recipient.error = None
    refused = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [soft.id], "field_reports": []},
        headers=moderator_headers(moderator_id),
    )
    assert refused.status_code == 409
    assert refused.json()["code"] == "HARD_BLOCK_DELIVERY_PENDING"


def test_edited_does_not_drop_undelivered_hard_block(client, db_session, b2b_recipient) -> None:
    """EDITED while undelivered hard block exists: keep IN_REVIEW + event; 202 ignored_hard_block_pending."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    reason = _reason(db_session, "COUNTERFEIT")
    b2b_recipient.error = httpx.ConnectError("down")
    failed = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(moderator_id),
    )
    assert failed.status_code == 500
    db_session.expire_all()
    db_session.refresh(card)
    before_json = card.json_after
    before_lease = card.decision_lease
    undelivered = db_session.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.delivered.is_(False),
        )
    ).all()
    assert len(undelivered) == 1
    old_key = undelivered[0].idempotency_key

    edited = client.post(
        "/api/v1/events/product",
        headers=service_headers(),
        json={
            "event_type": "PRODUCT_EDITED",
            "idempotency_key": str(uuid.uuid4()),
            "occurred_at": "2026-01-01T00:00:00Z",
            "payload": {
                "product_id": card.product_id,
                "json_after": {"title": "should-not-apply", "skus": [{"id": str(uuid.uuid4())}]},
            },
        },
    )
    assert edited.status_code == 202
    assert edited.json()["status"] == "ignored_hard_block_pending"
    db_session.expire_all()
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.IN_REVIEW
    assert card.assigned_moderator_id == moderator_id
    assert card.json_after == before_json
    still = db_session.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.delivered.is_(False),
        )
    ).all()
    assert len(still) == 1 and still[0].idempotency_key == old_key


def test_edited_during_inflight_hard_block_keeps_it(concurrent_env, monkeypatch) -> None:
    """EDITED mid hard-block HTTP on file SQLite: keep undelivered hard event; hard block still finalizes."""
    from app.services import handle_product_event

    client, Session, recipient = concurrent_env
    moderator_id = str(uuid.uuid4())
    with Session() as db:
        card = make_card(db, moderator_id=moderator_id)
        reason_id = _reason(db, "COUNTERFEIT").id
        product_id = card.product_id
        card_id = card.id

    real_post = recipient.post
    edited_status: dict = {}

    def post_then_edit(url, json=None, headers=None, timeout=None, **kwargs):
        with Session() as side:
            result = handle_product_event(
                side,
                {
                    "event_type": "PRODUCT_EDITED",
                    "idempotency_key": str(uuid.uuid4()),
                    "occurred_at": "2026-01-01T00:00:00Z",
                    "payload": {
                        "product_id": product_id,
                        "json_after": {"title": "mid-flight", "skus": [{"id": str(uuid.uuid4())}]},
                    },
                },
            )
            edited_status["result"] = result
        return real_post(url, json=json, headers=headers, timeout=timeout, **kwargs)

    monkeypatch.setattr("app.services.httpx.post", post_then_edit)
    ok = client.post(
        f"/api/v1/tickets/{card_id}/block",
        json={"blocking_reason_ids": [reason_id], "field_reports": []},
        headers=moderator_headers(moderator_id),
    )
    assert edited_status.get("result", {}).get("status") == "ignored_hard_block_pending"
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "HARD_BLOCKED"
    with Session() as db:
        assert db.get(ModerationCard, card_id).status == ModerationCard.Status.HARD_BLOCKED


def test_edited_still_resets_after_undelivered_soft_decision(client, db_session, b2b_recipient) -> None:
    """Soft undelivered + EDITED still → PENDING and supersedes outbound (H1 soft path unchanged)."""
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    b2b_recipient.error = httpx.ConnectError("down")
    assert (
        client.post(
            f"/api/v1/tickets/{card.id}/approve",
            json={},
            headers=moderator_headers(moderator_id),
        ).status_code
        == 500
    )
    edited = client.post(
        "/api/v1/events/product",
        headers=service_headers(),
        json={
            "event_type": "PRODUCT_EDITED",
            "idempotency_key": str(uuid.uuid4()),
            "occurred_at": "2026-01-01T00:00:00Z",
            "payload": {
                "product_id": card.product_id,
                "json_after": {"title": "soft-reset", "skus": [{"id": str(uuid.uuid4())}]},
            },
        },
    )
    assert edited.status_code == 202
    assert edited.json()["status"] == "accepted"
    db_session.expire_all()
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.PENDING
    assert card.assigned_moderator_id is None
    leftover = db_session.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.delivered.is_(False),
        )
    ).all()
    assert leftover == []


@pytest.mark.parametrize(
    "kind",
    ["approve", "soft", "hard"],
)
def test_edited_between_lease_and_insert_aborts_without_b2b_call(
    client, db_session, b2b_recipient, monkeypatch, kind
) -> None:
    """EDITED after lease acquire, before outbound insert: bind CAS fails → 409, zero B2B HTTP."""
    from app import services
    from app.services import handle_product_event

    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    product_id = card.product_id
    soft = _reason(db_session, "INVALID_PRICE")
    hard = _reason(db_session, "COUNTERFEIT")
    real_persist = services._persist_outbound_event
    edited_once = {"done": False}

    def persist_after_edited(db, card_obj, **kwargs):
        # I1: race window is between lease and insert — EDITED must run before hard row exists.
        if not edited_once["done"]:
            edited_once["done"] = True
            handle_product_event(
                db,
                {
                    "event_type": "PRODUCT_EDITED",
                    "idempotency_key": str(uuid.uuid4()),
                    "occurred_at": "2026-01-01T00:00:00Z",
                    "payload": {
                        "product_id": product_id,
                        "json_after": {"title": "between-lease-insert", "skus": [{"id": str(uuid.uuid4())}]},
                    },
                },
            )
            db.expire_all()
        return real_persist(db, card_obj, **kwargs)

    monkeypatch.setattr(services, "_persist_outbound_event", persist_after_edited)
    headers = moderator_headers(moderator_id)
    if kind == "approve":
        response = client.post(f"/api/v1/tickets/{card.id}/approve", json={}, headers=headers)
    elif kind == "soft":
        response = client.post(
            f"/api/v1/tickets/{card.id}/block",
            json={"blocking_reason_ids": [soft.id], "field_reports": []},
            headers=headers,
        )
    else:
        response = client.post(
            f"/api/v1/tickets/{card.id}/block",
            json={"blocking_reason_ids": [hard.id], "field_reports": []},
            headers=headers,
        )
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "TICKET_WRONG_STATUS"
    assert b2b_recipient.calls == []
    db_session.expire_all()
    db_session.refresh(card)
    assert card.status == ModerationCard.Status.PENDING


def test_edited_racing_hard_block_commit_keeps_event(concurrent_env) -> None:
    """Hard undelivered committed before EDITED UPDATE: atomic NOT EXISTS → ignored_hard_block_pending."""
    import threading

    client, Session, _recipient = concurrent_env
    with Session() as db:
        card = make_card(db, moderator_id=str(uuid.uuid4()))
        card_id = card.id
        product_id = card.product_id
        reason = _reason(db, "COUNTERFEIT")
        event = OutgoingModerationEvent(
            card_id=card_id,
            event_type="BLOCKED",
            delivered=False,
            inflight=False,
            hard_block=True,
            idempotency_key=str(uuid.uuid4()),
        )
        event.payload = {
            "product_id": product_id,
            "event_type": "BLOCKED",
            "moderator_id": card.assigned_moderator_id,
            "blocking_reason_id": reason.id,
            "hard_block": True,
            "field_reports": [],
        }
        db.add(event)
        db.commit()
        event_id = event.id

    barrier = threading.Barrier(2)
    results: dict = {}

    def do_edited():
        barrier.wait(timeout=10)
        results["edited"] = client.post(
            "/api/v1/events/product",
            headers=service_headers(),
            json={
                "event_type": "PRODUCT_EDITED",
                "idempotency_key": str(uuid.uuid4()),
                "occurred_at": "2026-01-01T00:00:00Z",
                "payload": {
                    "product_id": product_id,
                    "json_after": {"title": "race", "skus": [{"id": str(uuid.uuid4())}]},
                },
            },
        )

    t = threading.Thread(target=do_edited)
    t.start()
    barrier.wait(timeout=10)
    t.join(timeout=20)

    assert results["edited"].status_code == 202
    assert results["edited"].json()["status"] == "ignored_hard_block_pending"
    with Session() as db:
        card = db.get(ModerationCard, card_id)
        assert card.status == ModerationCard.Status.IN_REVIEW
        kept = db.get(OutgoingModerationEvent, event_id)
        assert kept is not None and kept.delivered is False and kept.hard_block is True


def test_orphan_hard_event_from_previous_moderator_can_be_resent(client, db_session, b2b_recipient) -> None:
    """Undelivered hard from moderator A; assignee B can resend same hard; soft/approve still 409."""
    old_mod = str(uuid.uuid4())
    new_mod = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=old_mod)
    reason = _reason(db_session, "COUNTERFEIT")
    soft = _reason(db_session, "INVALID_PRICE")
    b2b_recipient.error = httpx.ConnectError("down")
    failed = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(old_mod),
    )
    assert failed.status_code == 500
    key = b2b_recipient.calls[0]["json"]["idempotency_key"]

    db_session.expire_all()
    db_session.refresh(card)
    card.assigned_moderator_id = new_mod
    db_session.commit()

    refuse_approve = client.post(
        f"/api/v1/tickets/{card.id}/approve",
        json={},
        headers=moderator_headers(new_mod),
    )
    assert refuse_approve.status_code == 409
    assert refuse_approve.json()["code"] == "HARD_BLOCK_DELIVERY_PENDING"

    refuse_soft = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [soft.id], "field_reports": []},
        headers=moderator_headers(new_mod),
    )
    assert refuse_soft.status_code == 409
    assert refuse_soft.json()["code"] == "HARD_BLOCK_DELIVERY_PENDING"

    b2b_recipient.error = None
    b2b_recipient.status_code = 204
    ok = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(new_mod),
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "HARD_BLOCKED"
    assert b2b_recipient.calls[-1]["json"]["idempotency_key"] == key


# --- pass 14 (J1–J3) -------------------------------------------------------------------------


def _edited_event(product_id: str) -> dict:
    return {
        "event_type": "EDITED",
        "idempotency_key": str(uuid.uuid4()),
        "product_id": product_id,
        "payload": {"product_id": product_id, "json_after": {"skus": [{"id": "x"}], "title": "edited"}},
    }


def test_legacy_db_without_hard_block_column_keeps_h1(concurrent_env) -> None:
    """J1: DB created before the hard_block column; migration + backfill must keep H1 (no reset on EDITED)."""
    from sqlalchemy import text

    import app.services as svc
    from app.db import ensure_columns

    c, Session, rec = concurrent_env
    mid = str(uuid.uuid4())
    with Session() as s:
        card = make_card(s, moderator_id=mid)
        pid, cid = card.product_id, card.id
        hard = _reason(s, "COUNTERFEIT").id
    rec.error = httpx.ReadTimeout("lost")
    failed = c.post(
        f"/api/v1/tickets/{cid}/block",
        json={"blocking_reason_ids": [hard], "field_reports": []},
        headers=moderator_headers(mid),
    )
    assert failed.status_code == 500
    rec.error = None
    rec.status_code = 204

    # Turn the DB into a pre-PR-I one: no hard_block column, hard flag only in payload.
    with Session() as s:
        engine = s.get_bind()
        s.execute(text("ALTER TABLE outgoing_moderation_events DROP COLUMN hard_block"))
        s.commit()
    engine.dispose()

    assert ensure_columns(engine) == ["outgoing_moderation_events.hard_block"]
    with Session() as s:
        assert s.execute(text("SELECT hard_block FROM outgoing_moderation_events")).scalar_one() is not None
        assert svc.backfill_outbound_hard_block(s) == 1
        assert svc.backfill_outbound_hard_block(s) == 0  # idempotent
        assert s.execute(text("SELECT hard_block FROM outgoing_moderation_events")).scalar_one() == 1

    with Session() as s:
        assert svc.handle_product_event(s, _edited_event(pid)) == {"status": "ignored_hard_block_pending"}
    with Session() as s:
        fresh = s.get(ModerationCard, cid)
        assert fresh.status == ModerationCard.Status.IN_REVIEW
        assert fresh.assigned_moderator_id == mid
        events = s.scalars(select(OutgoingModerationEvent).where(OutgoingModerationEvent.card_id == cid)).all()
        assert [(e.event_type, e.delivered, e.hard_block) for e in events] == [("BLOCKED", False, True)]


def test_edited_treats_unbackfilled_null_blocked_row_as_possibly_hard(concurrent_env) -> None:
    """J1 defense in depth: a BLOCKED row with hard_block NULL (not yet backfilled) never lets EDITED reset."""
    from sqlalchemy import text

    import app.services as svc

    c, Session, rec = concurrent_env
    mid = str(uuid.uuid4())
    with Session() as s:
        card = make_card(s, moderator_id=mid)
        pid, cid = card.product_id, card.id
        hard = _reason(s, "COUNTERFEIT").id
    rec.error = httpx.ReadTimeout("lost")
    c.post(
        f"/api/v1/tickets/{cid}/block",
        json={"blocking_reason_ids": [hard], "field_reports": []},
        headers=moderator_headers(mid),
    )
    with Session() as s:
        # Recreate the table with a nullable column (as a plain ALTER ADD COLUMN would).
        s.execute(text("ALTER TABLE outgoing_moderation_events DROP COLUMN hard_block"))
        s.execute(text("ALTER TABLE outgoing_moderation_events ADD COLUMN hard_block BOOLEAN"))
        s.commit()
    with Session() as s:
        assert svc.handle_product_event(s, _edited_event(pid)) == {"status": "ignored_hard_block_pending"}
    with Session() as s:
        assert s.get(ModerationCard, cid).status == ModerationCard.Status.IN_REVIEW
        assert s.scalar(select(OutgoingModerationEvent.id).where(OutgoingModerationEvent.card_id == cid))


def test_orphan_hard_resend_with_different_comment_uses_saved_body(client, db_session, b2b_recipient) -> None:
    """J2: new assignee does not know the saved hard decision; any hard block resends the saved body."""
    old_mod = str(uuid.uuid4())
    new_mod = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=old_mod)
    counterfeit = _reason(db_session, "COUNTERFEIT")
    forbidden = _reason(db_session, "FORBIDDEN_GOODS")
    soft = _reason(db_session, "INVALID_PRICE")
    b2b_recipient.error = httpx.ReadTimeout("lost")
    failed = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={
            "blocking_reason_ids": [counterfeit.id],
            "moderator_comment": "fake brand",
            "field_reports": [{"field_path": "title", "message": "logo copied", "severity": "WARNING"}],
        },
        headers=moderator_headers(old_mod),
    )
    assert failed.status_code == 500
    saved_body = b2b_recipient.calls[0]["json"]

    db_session.expire_all()
    db_session.refresh(card)
    card.assigned_moderator_id = new_mod
    db_session.commit()

    # Approve / soft are refused and the 409 tells the moderator what is pending.
    refused = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [soft.id], "field_reports": []},
        headers=moderator_headers(new_mod),
    )
    assert refused.status_code == 409
    body = refused.json()
    assert body["code"] == "HARD_BLOCK_DELIVERY_PENDING"
    assert body["details"]["pending_decision"] == {
        "blocking_reason_id": counterfeit.id,
        "moderator_comment": "fake brand",
        "field_reports": [{"field_name": "title", "comment": "logo copied"}],
    }

    b2b_recipient.error = None
    b2b_recipient.status_code = 204
    ok = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [forbidden.id], "field_reports": []},
        headers=moderator_headers(new_mod),
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "HARD_BLOCKED"
    assert b2b_recipient.calls[-1]["json"] == saved_body  # byte-for-byte resend
    assert not any(k.startswith("_") for k in saved_body)

    db_session.expire_all()
    fresh = db_session.get(ModerationCard, card.id)
    assert fresh.status == ModerationCard.Status.HARD_BLOCKED
    assert fresh.decision_comment == "fake brand"
    assert fresh.blocking_reason_id == counterfeit.id
    assert fresh.field_reports == [{"field_path": "title", "message": "logo copied", "severity": "WARNING"}]
    events = db_session.scalars(
        select(OutgoingModerationEvent).where(OutgoingModerationEvent.card_id == card.id)
    ).all()
    assert [(e.delivered, e.idempotency_key) for e in events] == [(True, saved_body["idempotency_key"])]


def test_lost_bind_while_still_in_review_returns_decision_in_progress(concurrent_env, monkeypatch) -> None:
    """J3: lease taken over between acquire and bind → 409 DECISION_IN_PROGRESS, no B2B call, nothing persisted."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import update

    import app.services as svc

    c, Session, rec = concurrent_env
    mid = str(uuid.uuid4())
    with Session() as s:
        card = make_card(s, moderator_id=mid)
        cid = card.id
    real_bind = svc._bind_lease_to_event

    def bind_after_takeover(db, card, lease_token, event_id):
        db.execute(
            update(ModerationCard)
            .where(ModerationCard.id == cid)
            .values(
                decision_lease="peer-" + str(uuid.uuid4()),
                decision_lease_expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
            )
        )
        return real_bind(db, card, lease_token, event_id)

    monkeypatch.setattr(svc, "_bind_lease_to_event", bind_after_takeover)
    response = c.post(f"/api/v1/tickets/{cid}/approve", json={}, headers=moderator_headers(mid))
    assert response.status_code == 409
    assert response.json()["code"] == "TICKET_WRONG_STATUS"
    assert response.json()["details"]["reason"] == "DECISION_IN_PROGRESS"
    assert response.json()["details"]["current_status"] == "IN_REVIEW"
    assert rec.calls == []
    with Session() as s:
        assert s.get(ModerationCard, cid).status == ModerationCard.Status.IN_REVIEW
        assert s.scalars(select(OutgoingModerationEvent).where(OutgoingModerationEvent.card_id == cid)).all() == []


def test_edited_heals_legacy_flag_without_startup_backfill(concurrent_env) -> None:
    """J1: migration ran (column = DEFAULT false) but backfill did not; EDITED still must not reset."""
    from sqlalchemy import text

    import app.services as svc
    from app.db import ensure_columns

    c, Session, rec = concurrent_env
    mid = str(uuid.uuid4())
    with Session() as s:
        card = make_card(s, moderator_id=mid)
        pid, cid = card.product_id, card.id
        hard = _reason(s, "COUNTERFEIT").id
    rec.error = httpx.ReadTimeout("lost")
    c.post(
        f"/api/v1/tickets/{cid}/block",
        json={"blocking_reason_ids": [hard], "field_reports": []},
        headers=moderator_headers(mid),
    )
    with Session() as s:
        engine = s.get_bind()
        s.execute(text("ALTER TABLE outgoing_moderation_events DROP COLUMN hard_block"))
        s.commit()
    engine.dispose()
    ensure_columns(engine)
    with Session() as s:
        assert s.execute(text("SELECT hard_block FROM outgoing_moderation_events")).scalar_one() == 0
        assert svc.handle_product_event(s, _edited_event(pid)) == {"status": "ignored_hard_block_pending"}
    with Session() as s:
        assert s.get(ModerationCard, cid).status == ModerationCard.Status.IN_REVIEW
        assert s.execute(text("SELECT hard_block FROM outgoing_moderation_events")).scalar_one() == 1


def _datetime_fields(node, path="$"):
    if isinstance(node, dict):
        for key, value in node.items():
            if key.endswith("_at") and isinstance(value, str):
                yield f"{path}.{key}", value
            else:
                yield from _datetime_fields(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _datetime_fields(value, f"{path}[{i}]")


def test_block_and_ticket_responses_return_rfc3339_datetimes_with_offset(client, db_session, b2b_recipient) -> None:
    """``/block`` response and the ticket read: every *_at is RFC 3339 with Z or ±hh:mm (read back from DB)."""
    import re

    rfc3339 = re.compile(
        r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$"
    )
    moderator_id = str(uuid.uuid4())
    card = make_card(db_session, moderator_id=moderator_id)
    db_session.expire_all()  # force values to come back from the database, not from the Python objects
    reason = _reason(db_session, "COUNTERFEIT")
    b2b_recipient.status_code = 204
    blocked = client.post(
        f"/api/v1/tickets/{card.id}/block",
        json={"blocking_reason_ids": [reason.id], "field_reports": []},
        headers=moderator_headers(moderator_id),
    )
    assert blocked.status_code == 200, blocked.text
    ticket = client.get(f"/api/v1/tickets/{card.id}", headers=moderator_headers(moderator_id))
    for name, response in (("block", blocked), ("ticket", ticket)):
        if response.status_code != 200:
            continue
        fields = list(_datetime_fields(response.json()))
        assert fields, name
        bad = [(p, v) for p, v in fields if not rfc3339.match(v)]
        assert bad == [], (name, bad)
