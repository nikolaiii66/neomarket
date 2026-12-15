from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy import and_, exists, or_, select, true, update
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    BlockingReason,
    IncomingProductEvent,
    ModerationCard,
    OutgoingModerationEvent,
)
from app.serializers import serialize_product_decision, serialize_ticket, serialize_ticket_detail


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _http_error(status: int, code: str, message: str, details: Any = None) -> HTTPException:
    body: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        body["details"] = details
    return HTTPException(status_code=status, detail=body)


def has_skus(snapshot: dict) -> bool:
    skus = snapshot.get("skus")
    if isinstance(skus, list):
        return len(skus) > 0
    product = snapshot.get("product")
    if isinstance(product, dict) and isinstance(product.get("skus"), list):
        return len(product["skus"]) > 0
    return False


def get_card_by_product(db: Session, product_id: str) -> ModerationCard | None:
    return db.scalar(select(ModerationCard).where(ModerationCard.product_id == product_id))


def get_card_by_id(db: Session, ticket_id: str) -> ModerationCard | None:
    return db.get(ModerationCard, ticket_id)


def _decision_codes(*, via_ticket: bool) -> dict[str, str]:
    """OpenAPI Error.example uses TICKET_WRONG_STATUS on the ticket surface; product route stays PRODUCT_*."""
    if via_ticket:
        return {
            "not_found": "TICKET_NOT_FOUND",
            "wrong_status": "TICKET_WRONG_STATUS",
            "not_assigned": "TICKET_NOT_ASSIGNED",
        }
    return {
        "not_found": "PRODUCT_NOT_FOUND",
        "wrong_status": "PRODUCT_WRONG_STATUS",
        "not_assigned": "PRODUCT_NOT_ASSIGNED",
    }


def _require_card(card: ModerationCard | None, *, via_ticket: bool = False) -> ModerationCard:
    if card is None:
        raise _http_error(
            404,
            _decision_codes(via_ticket=via_ticket)["not_found"],
            "Product not found in moderation queue",
        )
    return card


def _assert_decision_preconditions(
    card: ModerationCard, moderator_id: str, *, approve: bool = False, via_ticket: bool = False
) -> None:
    """Status codes: ticket-route foreign/wrong-state → 409; product-route foreign → 403.

    Protocols ``moderation/openapi.yaml:344–348`` / ``:373–374``: ticket approve/block
    refusal is only 409 («Неверный статус или чужой тикет»). Product approve keeps 403 for foreign
    (``flows/moderation-flows.md:550–605``). HARD_BLOCKED approve → 409; block/decline of hard → 403 (MOD-05).
    """
    codes = _decision_codes(via_ticket=via_ticket)
    if card.status == ModerationCard.Status.HARD_BLOCKED:
        raise _http_error(409 if approve else 403, "HARD_BLOCKED", "Product is permanently blocked")
    if card.status != ModerationCard.Status.IN_REVIEW:
        raise _http_error(409, codes["wrong_status"], "Product is not in review status")
    if card.assigned_moderator_id != moderator_id:
        # Ticket OpenAPI: foreign ticket is 409; product route: 403 Not assigned.
        raise _http_error(
            409 if via_ticket else 403,
            codes["not_assigned"],
            "This moderation card is not assigned to you",
        )

def _claim_decision(
    db: Session,
    card: ModerationCard,
    moderator_id: str,
    new_status: str,
    *,
    approve: bool = False,
    via_ticket: bool = False,
) -> None:
    """Atomically moves IN_REVIEW -> new_status for the assigned moderator (compare-and-set).

    The precondition checks above are only a fast path: between them and the write another request may have
    finished a decision (e.g. a hard block). The conditional UPDATE is what guarantees that exactly one decision
    wins and that a parallel approve can never overwrite HARD_BLOCKED. The write also takes the row/db lock,
    so a competing decision waits until this one is delivered and committed (or rolled back), then fails the
    WHERE clause and is answered with the 403/409 for the state it finds.
    """
    claimed = db.execute(
        update(ModerationCard)
        .where(
            ModerationCard.id == card.id,
            ModerationCard.status == ModerationCard.Status.IN_REVIEW,
            ModerationCard.assigned_moderator_id == moderator_id,
        )
        .values(status=new_status, updated_at=_now())
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        db.refresh(card)
        _assert_decision_preconditions(card, moderator_id, approve=approve, via_ticket=via_ticket)
        raise _http_error(
            409,
            _decision_codes(via_ticket=via_ticket)["wrong_status"],
            "Product is not in review status",
        )
    db.refresh(card)


def normalize_field_reports(raw: list[Any] | None) -> list[dict]:
    if raw is None:
        return []
    normalized: list[dict] = []
    for item in raw:
        if hasattr(item, "model_dump"):
            # exclude_unset so absent field_path ≠ null; explicit "" stays "".
            item = item.model_dump(exclude_unset=True)
        if not isinstance(item, dict):
            raise _http_error(400, "INVALID_FIELD_REPORTS", "field_reports must contain field_path and message")
        # Absent / null field_path → 400; explicit "" is accepted (do not use `or`).
        if "field_path" in item:
            field_path = item["field_path"]
        elif "field_name" in item:
            field_path = item["field_name"]
        else:
            raise _http_error(400, "INVALID_FIELD_REPORTS", "field_reports must contain field_path and message")
        if field_path is None or not isinstance(field_path, str):
            raise _http_error(400, "INVALID_FIELD_REPORTS", "field_reports must contain field_path and message")
        # Prefer explicit message; comment is an alias. Empty string "" is valid (OpenAPI no minLength).
        if "message" in item and item["message"] is not None:
            message = item["message"]
        elif "comment" in item and item["comment"] is not None:
            message = item["comment"]
        else:
            message = None
        if message is None or not isinstance(message, str):
            raise _http_error(400, "INVALID_FIELD_REPORTS", "field_reports must contain field_path and message")
        if len(message) > 1000:
            raise _http_error(400, "INVALID_FIELD_REPORTS", "field_reports message max length is 1000")
        severity = item.get("severity") or "ERROR"
        if severity not in {"INFO", "WARNING", "ERROR"}:
            raise _http_error(400, "INVALID_FIELD_REPORTS", "field_reports must contain field_path and message")
        entry = {"field_path": field_path, "message": message, "severity": severity}
        sku_id = item.get("sku_id")
        if sku_id:
            entry["sku_id"] = str(sku_id)
        normalized.append(entry)
    return normalized


def b2b_field_reports(field_reports: list[dict]) -> list[dict]:
    result = []
    for report in field_reports:
        entry = {
            "field_name": report["field_path"],
            "comment": report["message"],
        }
        if report.get("sku_id"):
            entry["sku_id"] = report["sku_id"]
        result.append(entry)
    return result


def deliver_moderation_event(event: OutgoingModerationEvent, payload: dict) -> None:
    """POST decision to B2B; used by tests via monkeypatch. Raises when B2B is not configured.

    B2B OpenAPI: 204 = accepted or duplicate idempotency replay (not 409 DUPLICATE_EVENT).
    """
    if not settings.b2b_base_url:
        raise RuntimeError("B2B_BASE_URL is not configured")
    url = f"{settings.b2b_base_url.rstrip('/')}/api/v1/moderation/events"
    response = httpx.post(
        url,
        json=payload,
        headers={"X-Service-Key": settings.b2b_service_key},
        timeout=settings.b2b_timeout_seconds,
    )
    # 2xx including 204 complete delivery; 4xx/5xx raise for the caller.
    if response.status_code >= 400:
        raise httpx.HTTPStatusError(
            f"B2B moderation event failed: {response.status_code}",
            request=response.request,
            response=response,
        )


def _find_undelivered_event(db: Session, card: ModerationCard) -> OutgoingModerationEvent | None:
    return db.scalar(
        select(OutgoingModerationEvent)
        .where(
            OutgoingModerationEvent.card_id == card.id,
            OutgoingModerationEvent.delivered.is_(False),
        )
        .order_by(OutgoingModerationEvent.created_at.desc())
    )


def _supersede_undelivered(db: Session, card: ModerationCard) -> None:
    """Drop undelivered outbound rows (decision change / PRODUCT_EDITED). Never deletes hard_block=true."""
    rows = list(
        db.scalars(
            select(OutgoingModerationEvent).where(
                OutgoingModerationEvent.card_id == card.id,
                OutgoingModerationEvent.delivered.is_(False),
            )
        ).all()
    )
    for row in rows:
        if _is_hard_block_event(row):
            continue
        db.delete(row)
    db.flush()


def _decision_fingerprint(event_type: str, payload: dict, *, ignore_moderator: bool = False) -> dict:
    """Comparable decision identity (excludes idempotency_key / occurred_at).

    ``_review`` = the review the decision was made in (reviewed product version + the claim). A saved
    undelivered decision is reused (same key, lost-ack retry) only inside the same review; after an
    edit or a re-issue of the card it is never resent for the new version.
    """
    keys = (
        "event_type",
        "moderator_id",
        "moderator_comment",
        "blocking_reason_id",
        "hard_block",
        "field_reports",
        "_review",
    )
    fp = {"event_type": event_type}
    for key in keys:
        if key == "event_type":
            continue
        if ignore_moderator and key == "moderator_id":
            continue
        if key in payload:
            fp[key] = payload[key]
    return fp


def _same_decision(event: OutgoingModerationEvent, event_type: str, payload: dict) -> bool:
    """Hard-block identity ignores moderator_id (orphan hard can be resent by a new assignee).

    J2: an undelivered hard block is matched by ANY hard block (any hard reason / comment / remarks).
    HARD_BLOCKED is terminal and B2B may already have applied the saved body, so the saved body is
    resent unchanged and the card is finalized from it (see _decision_from_saved).
    """
    saved = event.payload or {}
    if _is_hard_block_event(event) and event_type == "BLOCKED" and bool(payload.get("hard_block")):
        return True
    ignore_mod = _is_hard_block_event(event) or (
        event_type == "BLOCKED" and bool(payload.get("hard_block"))
    )
    return _decision_fingerprint(event.event_type, saved, ignore_moderator=ignore_mod) == _decision_fingerprint(
        event_type, payload, ignore_moderator=ignore_mod
    )


def _product_edited_http_error(exc: httpx.HTTPStatusError) -> HTTPException | None:
    if exc.response is None or exc.response.status_code != 409:
        return None
    detail: dict = {}
    try:
        detail = exc.response.json() if exc.response.content else {}
    except Exception:
        detail = {}
    code = str(detail.get("code") or "")
    if code not in {"product_edited_pending", "PRODUCT_EDITED_PENDING"}:
        return None
    return _http_error(
        409,
        "PRODUCT_CHANGED",
        "Product was edited; wait for re-review before approving",
        details=detail.get("details") or {"b2b_code": code},
    )


def _lease_ttl() -> timedelta:
    return timedelta(seconds=float(settings.b2b_timeout_seconds) + 5.0)


def _lease_expiry(now: datetime | None = None) -> datetime:
    return (now or _now()) + _lease_ttl()


def _lease_is_expired(card: ModerationCard, *, now: datetime | None = None) -> bool:
    """Missing expiry with a held lease is treated as expired (takeable)."""
    if card.decision_lease is None:
        return True
    expires = card.decision_lease_expires_at
    if expires is None:
        return True
    clock = now or _now()
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires <= clock


def _release_decision_lease(db: Session, card: ModerationCard, event_id: str) -> None:
    db.execute(
        update(ModerationCard)
        .where(ModerationCard.id == card.id, ModerationCard.decision_lease == event_id)
        .values(decision_lease=None, decision_lease_expires_at=None, updated_at=_now())
        .execution_options(synchronize_session=False)
    )


def _set_event_inflight(db: Session, event_id: str, *, inflight: bool) -> None:
    """Core UPDATE by id — 0 rows is OK (event may have been superseded/deleted mid-flight)."""
    db.execute(
        update(OutgoingModerationEvent)
        .where(OutgoingModerationEvent.id == event_id)
        .values(inflight=inflight)
        .execution_options(synchronize_session=False)
    )


def _clear_inflight(db: Session, card: ModerationCard, event: OutgoingModerationEvent) -> None:
    _set_event_inflight(db, event.id, inflight=False)
    _release_decision_lease(db, card, event.id)
    try:
        db.commit()
    except Exception:
        db.rollback()


def _is_hard_block_event(event: OutgoingModerationEvent) -> bool:
    if bool(getattr(event, "hard_block", False)):
        return True
    if event.event_type != "BLOCKED":
        return False
    return bool((event.payload or {}).get("hard_block"))


def _saved_field_reports(saved: dict) -> list[dict]:
    """Card-format remarks of a saved outbound payload (private copy, else rebuilt from the B2B shape)."""
    private = saved.get("_field_reports")
    if isinstance(private, list):
        return private
    rebuilt: list[dict] = []
    for item in saved.get("field_reports") or []:
        if not isinstance(item, dict):
            continue
        entry = {
            "field_path": item.get("field_name", ""),
            "message": item.get("comment", ""),
            "severity": "ERROR",
        }
        if item.get("sku_id"):
            entry["sku_id"] = item["sku_id"]
        rebuilt.append(entry)
    return rebuilt


def _decision_from_saved(event: OutgoingModerationEvent) -> tuple[str, str | None, list[dict]]:
    """(decision_comment, blocking_reason_id, field_reports) exactly as B2B saw them in the saved body."""
    saved = event.payload or {}
    comment = saved.get("moderator_comment")
    return ("" if comment is None else str(comment), saved.get("blocking_reason_id"), _saved_field_reports(saved))


def _hard_block_pending_error(card: ModerationCard, existing: OutgoingModerationEvent) -> HTTPException:
    saved = existing.payload or {}
    return _http_error(
        409,
        "HARD_BLOCK_DELIVERY_PENDING",
        "Hard-block decision is awaiting B2B delivery and cannot be superseded",
        details={
            "current_status": card.status,
            "pending_event_type": existing.event_type,
            "pending_decision": {
                "blocking_reason_id": saved.get("blocking_reason_id"),
                "moderator_comment": saved.get("moderator_comment"),
                "field_reports": saved.get("field_reports") or [],
            },
        },
    )


def _abort_lost_bind(
    db: Session, card_id: str, moderator_id: str, *, approve: bool, via_ticket: bool
) -> HTTPException:
    """Lease vanished between acquire and bind (EDITED reset / takeover / DELETED): roll back, no B2B HTTP."""
    db.rollback()
    db.expire_all()
    fresh = db.get(ModerationCard, card_id)
    if fresh is None:
        return _http_error(404, _decision_codes(via_ticket=via_ticket)["not_found"], "Product not found")
    _assert_decision_preconditions(fresh, moderator_id, approve=approve, via_ticket=via_ticket)
    # Still IN_REVIEW and ours → somebody else holds the decision slot (J3).
    return _decision_in_progress_error(via_ticket=via_ticket, current_status=fresh.status)


def _decision_in_progress_error(*, via_ticket: bool, current_status: str) -> HTTPException:
    return _http_error(
        409,
        _decision_codes(via_ticket=via_ticket)["wrong_status"],
        "Product is not in review status",
        details={"reason": "DECISION_IN_PROGRESS", "current_status": current_status},
    )


def _review_clause(review: dict | None):
    """SQL guard: the card is still in the SAME review (same claim) the decision was started for."""
    if review is None:
        return true()
    claimed = review.get("claimed_at_dt")
    if claimed is None:
        return ModerationCard.claimed_at.is_(None)
    return ModerationCard.claimed_at == claimed


def _acquire_decision_lease(
    db: Session, card: ModerationCard, event_id: str, review: dict | None = None
) -> bool:
    """CAS: lease NULL or expired, same review. Takeover clears stale inflight. Commits so peers see it."""
    now = _now()
    expires = _lease_expiry(now)
    prev_lease = card.decision_lease
    claimed = db.execute(
        update(ModerationCard)
        .where(
            ModerationCard.id == card.id,
            ModerationCard.status == ModerationCard.Status.IN_REVIEW,
            _review_clause(review),
            or_(
                ModerationCard.decision_lease.is_(None),
                ModerationCard.decision_lease_expires_at.is_(None),
                ModerationCard.decision_lease_expires_at <= now,
            ),
        )
        .values(
            decision_lease=event_id,
            decision_lease_expires_at=expires,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        return False
    if prev_lease and prev_lease != event_id:
        _set_event_inflight(db, prev_lease, inflight=False)
    db.commit()
    db.refresh(card)
    return True


def _sync_card_from(db: Session, card: ModerationCard, fresh: ModerationCard) -> None:
    """Copy finalized state onto the caller's card instance for serializers."""
    db.expire(card)
    try:
        db.refresh(card)
    except Exception:
        # Card row may be gone (DELETED) — leave caller to handle via fresh.
        card.status = fresh.status
        card.decision_at = fresh.decision_at
        card.decision_comment = fresh.decision_comment
        card.blocking_reason_id = fresh.blocking_reason_id
        card.assigned_moderator_id = fresh.assigned_moderator_id
        card.decision_lease = fresh.decision_lease
        card.decision_lease_expires_at = fresh.decision_lease_expires_at
        card.field_reports = fresh.field_reports


def _finalize_card_after_delivery(
    db: Session,
    card: ModerationCard,
    event: OutgoingModerationEvent,
    *,
    target_status: str,
    decision_comment: str,
    blocking_reason_id: str | None,
    field_reports: list,
    moderator_id: str,
    approve: bool,
    via_ticket: bool,
    review: dict | None = None,
) -> None:
    """Txn2 after B2B 2xx: CAS IN_REVIEW → final status + mark delivered. Card was never finalized early."""
    card_id = card.id
    event_id = event.id
    claimed = db.execute(
        update(ModerationCard)
        .where(
            ModerationCard.id == card_id,
            ModerationCard.status == ModerationCard.Status.IN_REVIEW,
            ModerationCard.assigned_moderator_id == moderator_id,
            ModerationCard.decision_lease == event_id,
            _review_clause(review),
        )
        .values(
            status=target_status,
            decision_at=_now(),
            decision_comment=decision_comment,
            blocking_reason_id=blocking_reason_id,
            decision_lease=None,
            decision_lease_expires_at=None,
            updated_at=_now(),
        )
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        # Peer takeover / EDITED / DELETED mid-HTTP — Core UPDATE, 0 rows OK.
        _set_event_inflight(db, event_id, inflight=False)
        _release_decision_lease(db, card, event_id)
        db.commit()
        db.expire_all()
        fresh = db.get(ModerationCard, card_id)
        if fresh is None:
            # DELETED during delivery.
            raise _http_error(
                404, _decision_codes(via_ticket=via_ticket)["not_found"], "Product not found"
            )
        delivered_evt = db.get(OutgoingModerationEvent, event_id)
        # H3: takeover already finalized the same decision → treat as success (200).
        if (
            delivered_evt is not None
            and delivered_evt.delivered
            and fresh.status == target_status
            and fresh.assigned_moderator_id == moderator_id
        ):
            _sync_card_from(db, card, fresh)
            return
        # Defense: already HARD_BLOCKED → 409/403 HARD_BLOCKED; else flat wrong-status / not-assigned.
        _assert_decision_preconditions(fresh, moderator_id, approve=approve, via_ticket=via_ticket)
        raise _http_error(
            409,
            _decision_codes(via_ticket=via_ticket)["wrong_status"],
            "Product is not in review status",
        )
    db.refresh(card)
    card.field_reports = field_reports
    # Mark delivered via Core + ORM-safe refresh (event row may be contested).
    marked = db.execute(
        update(OutgoingModerationEvent)
        .where(OutgoingModerationEvent.id == event_id)
        .values(delivered=True, delivered_at=_now(), inflight=False)
        .execution_options(synchronize_session=False)
    )
    if marked.rowcount != 1:
        # Event gone after card CAS won — unusual; keep card finalization.
        db.commit()
        db.refresh(card)
        return
    db.commit()
    db.refresh(event)
    db.refresh(card)


def _deliver_and_finalize(
    db: Session,
    card: ModerationCard,
    event: OutgoingModerationEvent,
    *,
    target_status: str,
    decision_comment: str,
    blocking_reason_id: str | None,
    field_reports: list,
    moderator_id: str,
    approve: bool,
    via_ticket: bool,
    review: dict | None = None,
) -> None:
    """HTTP after outbound row is committed (card still IN_REVIEW). Finalize only on 2xx/204."""
    request_payload = {k: v for k, v in (event.payload or {}).items() if not str(k).startswith("_")}
    try:
        deliver_moderation_event(event, request_payload)
    except httpx.HTTPStatusError as exc:
        edited = _product_edited_http_error(exc)
        if edited is not None:
            event_id = event.id
            _release_decision_lease(db, card, event_id)
            _supersede_undelivered(db, card)
            db.commit()
            raise edited from None
        _clear_inflight(db, card, event)
        raise _http_error(500, "B2B_EVENT_FAILED", "Could not deliver moderation decision to B2B") from None
    except Exception:
        _clear_inflight(db, card, event)
        raise _http_error(500, "B2B_EVENT_FAILED", "Could not deliver moderation decision to B2B") from None

    _finalize_card_after_delivery(
        db,
        card,
        event,
        target_status=target_status,
        decision_comment=decision_comment,
        blocking_reason_id=blocking_reason_id,
        field_reports=field_reports,
        moderator_id=moderator_id,
        approve=approve,
        via_ticket=via_ticket,
        review=review,
    )


def _bind_lease_to_event(db: Session, card: ModerationCard, lease_token: str, event_id: str) -> bool:
    """Rebind lease token → event id. Returns False if lease was cleared (e.g. EDITED) mid-flight."""
    now = _now()
    bound = db.execute(
        update(ModerationCard)
        .where(ModerationCard.id == card.id, ModerationCard.decision_lease == lease_token)
        .values(
            decision_lease=event_id,
            decision_lease_expires_at=_lease_expiry(now),
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    return bound.rowcount == 1


def _persist_outbound_event(
    db: Session,
    card: ModerationCard,
    *,
    event_type: str,
    payload: dict,
    target_status: str,
    field_reports: list | None = None,
) -> OutgoingModerationEvent:
    """Create outbound row while caller holds decision_lease. Card stays IN_REVIEW."""
    from uuid import uuid4 as _uuid4

    hard = bool(payload.get("hard_block")) if event_type == "BLOCKED" else False
    event = OutgoingModerationEvent(
        card_id=card.id,
        event_type=event_type,
        payload={},
        delivered=False,
        inflight=True,
        hard_block=hard,
        idempotency_key=str(_uuid4()),
    )
    db.add(event)
    db.flush()
    request_payload = {
        **payload,
        "idempotency_key": event.idempotency_key,
        "occurred_at": _now().isoformat(),
        "_target_status": target_status,
        "_field_reports": list(field_reports or []),
    }
    if event_type == "MODERATED":
        snap = card.json_after or {}
        reviewed = snap.get("updated_at")
        if isinstance(reviewed, str) and reviewed.strip():
            request_payload["expected_updated_at"] = reviewed
    event.payload = request_payload
    return event


def _review_identity(card: ModerationCard) -> dict:
    """Which review a decision belongs to: reviewed B2B version + the moderator's claim."""
    snap = card.json_after or {}
    claimed = card.claimed_at
    return {
        "version": snap.get("updated_at") if isinstance(snap, dict) else None,
        "claimed_at": claimed.isoformat() if claimed is not None else None,
        "moderator_id": card.assigned_moderator_id,
    }


def _capture_review(card: ModerationCard) -> dict:
    """Snapshot of the review at the moment the decision request read the card (start of the request)."""
    return {"identity": _review_identity(card), "claimed_at_dt": card.claimed_at}


def _review_interrupted_error() -> HTTPException:
    # Canon moderation-flows.md «Товар изменился (EDITED) во время review»: 409 for the interrupted review,
    # even if the card was issued again to the same moderator meanwhile.
    return _http_error(
        409,
        "PRODUCT_CHANGED",
        "Product was changed during review; reload the card and review it again",
        details={"reason": "REVIEW_INTERRUPTED"},
    )


def _reread_bound_decision(
    db: Session, card_id: str, event_id: str, review: dict, *, via_ticket: bool
) -> OutgoingModerationEvent:
    """Re-read the card and the just-saved decision row before anything is sent to B2B.

    Between saving the decision and this re-read a seller edit (EDITED) can reset the review and delete
    the undelivered row, and a DELETED event can remove the card. Neither may surface as a 500 or let
    the old decision go out: the interrupted review → 409 PRODUCT_CHANGED (REVIEW_INTERRUPTED), a
    deleted card → 404, and no B2B call is made.
    """
    db.expire_all()
    card = db.get(ModerationCard, card_id)
    if card is None:
        raise _http_error(404, _decision_codes(via_ticket=via_ticket)["not_found"], "Product not found")
    event = db.get(OutgoingModerationEvent, event_id)
    if (
        event is None
        or card.status != ModerationCard.Status.IN_REVIEW
        or card.decision_lease != event_id
        or _review_identity(card) != review["identity"]
    ):
        raise _review_interrupted_error()
    return event


def _cleanup_decision_attempt(db: Session, card_id: str, lease_token: str, event_id: str | None) -> None:
    """Undo this attempt's lease / inflight mark by ids (the ORM rows may already be gone)."""
    try:
        db.rollback()
        for token in (lease_token, event_id):
            if token is None:
                continue
            db.execute(
                update(ModerationCard)
                .where(ModerationCard.id == card_id, ModerationCard.decision_lease == token)
                .values(decision_lease=None, decision_lease_expires_at=None, updated_at=_now())
                .execution_options(synchronize_session=False)
            )
        if event_id is not None:
            _set_event_inflight(db, event_id, inflight=False)
        db.commit()
    except Exception:
        db.rollback()


def _execute_decision(
    db: Session,
    card: ModerationCard,
    *,
    moderator_id: str,
    event_type: str,
    payload: dict,
    target_status: str,
    decision_comment: str,
    blocking_reason_id: str | None,
    field_reports: list,
    approve: bool,
    via_ticket: bool,
    review: dict | None = None,
) -> None:
    """IN_REVIEW until B2B 2xx. Fresh lease → immediate 409 DECISION_IN_PROGRESS (no sleep).

    ``review`` is the review the request started in (``_capture_review``). Every step — the re-read,
    the lease CAS and the final CAS — requires the card to still be in THAT review: an edit followed
    by a new issue of the card (even to the same moderator) interrupts it → 409, nothing is sent.
    """
    from uuid import uuid4 as _uuid4

    card_id = card.id
    if review is None:
        review = _capture_review(card)
    for _attempt in range(2):
        db.refresh(card)
        _assert_decision_preconditions(card, moderator_id, approve=approve, via_ticket=via_ticket)
        if _review_identity(card) != review["identity"]:
            raise _review_interrupted_error()
        payload = {**payload, "_review": review["identity"]}

        existing = _find_undelivered_event(db, card)
        if (
            existing is not None
            and _is_hard_block_event(existing)
            and not _same_decision(existing, event_type, payload)
        ):
            raise _hard_block_pending_error(card, existing)

        if card.decision_lease is not None and not _lease_is_expired(card):
            raise _decision_in_progress_error(via_ticket=via_ticket, current_status=card.status)

        lease_token = str(_uuid4())
        if not _acquire_decision_lease(db, card, lease_token, review):
            db.expire_all()
            db.refresh(card)
            _assert_decision_preconditions(card, moderator_id, approve=approve, via_ticket=via_ticket)
            if _review_identity(card) != review["identity"]:
                raise _review_interrupted_error()
            if card.decision_lease is not None and not _lease_is_expired(card):
                raise _decision_in_progress_error(via_ticket=via_ticket, current_status=card.status)
            continue

        event: OutgoingModerationEvent | None = None
        event_id: str | None = None
        try:
            # Re-read undelivered under the lease.
            existing = _find_undelivered_event(db, card)
            if (
                existing is not None
                and _is_hard_block_event(existing)
                and not _same_decision(existing, event_type, payload)
            ):
                _release_decision_lease(db, card, lease_token)
                db.commit()
                raise _hard_block_pending_error(card, existing)
            if existing is not None and _same_decision(existing, event_type, payload):
                event = existing
                event_id = event.id
                _set_event_inflight(db, event.id, inflight=True)
                if not _bind_lease_to_event(db, card, lease_token, event.id):
                    event = None  # rolled back: inflight=True is undone, nothing to clean up
                    raise _abort_lost_bind(db, card_id, moderator_id, approve=approve, via_ticket=via_ticket)
                event_id = event.id
                db.commit()
                event = _reread_bound_decision(db, card_id, event_id, review, via_ticket=via_ticket)
                if _is_hard_block_event(event):
                    # J2: finalize from the body B2B saw, not from this request.
                    decision_comment, blocking_reason_id, field_reports = _decision_from_saved(event)
                    target_status = ModerationCard.Status.HARD_BLOCKED
            else:
                if existing is not None:
                    _supersede_undelivered(db, card)
                event = _persist_outbound_event(
                    db,
                    card,
                    event_type=event_type,
                    payload=payload,
                    target_status=target_status,
                    field_reports=field_reports,
                )
                if not _bind_lease_to_event(db, card, lease_token, event.id):
                    # I1: EDITED cleared lease between acquire and bind — abort, no B2B HTTP.
                    event = None  # rolled back together with the insert
                    raise _abort_lost_bind(db, card_id, moderator_id, approve=approve, via_ticket=via_ticket)
                event_id = event.id
                db.commit()
                # The decision is saved. A seller edit may land right here (before the re-read) and
                # delete this undelivered row together with the review it belonged to.
                event = _reread_bound_decision(db, card_id, event_id, review, via_ticket=via_ticket)

            _deliver_and_finalize(
                db,
                card,
                event,
                target_status=target_status,
                decision_comment=decision_comment,
                blocking_reason_id=blocking_reason_id,
                field_reports=field_reports,
                moderator_id=moderator_id,
                approve=approve,
                via_ticket=via_ticket,
                review=review,
            )
            return
        except HTTPException:
            _cleanup_decision_attempt(db, card_id, lease_token, event_id if event is not None else None)
            raise
        except Exception:
            _cleanup_decision_attempt(db, card_id, lease_token, event_id if event is not None else None)
            raise

    _assert_decision_preconditions(card, moderator_id, approve=approve, via_ticket=via_ticket)
    raise _decision_in_progress_error(via_ticket=via_ticket, current_status=card.status)


def approve_card(
    db: Session,
    *,
    moderator_id: str,
    ticket_id: str | None = None,
    product_id: str | None = None,
    comment: str | None = None,
    protocol_response: bool,
) -> dict:
    via_ticket = ticket_id is not None
    card = _require_card(
        get_card_by_id(db, ticket_id) if ticket_id else get_card_by_product(db, product_id or ""),
        via_ticket=via_ticket,
    )
    review = _capture_review(card)  # the review this approve belongs to
    _assert_decision_preconditions(card, moderator_id, approve=True, via_ticket=via_ticket)
    if not has_skus(card.json_after or {}):
        raise _http_error(409, "NO_SKUS", "Product has no SKUs, cannot approve")

    # Absent → B2B null; explicit "" stays "". Never strip. Card decision_* applied only after 2xx.
    decision_comment = "" if comment is None else comment
    event_payload = {
        "product_id": card.product_id,
        "event_type": "MODERATED",
        "moderator_id": card.assigned_moderator_id,
        "moderator_comment": comment,
    }
    _execute_decision(
        db,
        card,
        moderator_id=moderator_id,
        event_type="MODERATED",
        payload=event_payload,
        target_status=ModerationCard.Status.MODERATED,
        decision_comment=decision_comment,
        blocking_reason_id=None,
        field_reports=[],
        approve=True,
        via_ticket=via_ticket,
        review=review,
    )

    if protocol_response:
        return serialize_ticket(card, protocol=True)
    return serialize_product_decision(card)


def resolve_blocking_reason(db: Session, payload: dict) -> BlockingReason:
    """Picks the deciding reason among all selected ones: any hard-block reason makes the block hard."""
    reason_ids = payload.get("blocking_reason_ids")
    if isinstance(reason_ids, list) and reason_ids:
        ids = [str(r) for r in reason_ids]
    elif payload.get("blocking_reason_id"):
        ids = [str(payload["blocking_reason_id"])]
    else:
        raise _http_error(400, "UNKNOWN_REASON", "Blocking reason not found")

    reasons = []
    for reason_id in dict.fromkeys(ids):
        reason = db.scalar(
            select(BlockingReason).where(BlockingReason.id == reason_id, BlockingReason.is_active.is_(True))
        )
        if reason is None:
            raise _http_error(400, "UNKNOWN_REASON", "Blocking reason not found")
        reasons.append(reason)
    return next((r for r in reasons if r.hard_block), reasons[0])


def decline_card(
    db: Session,
    *,
    moderator_id: str,
    ticket_id: str | None = None,
    product_id: str | None = None,
    payload: dict,
    protocol_response: bool,
) -> dict:
    via_ticket = ticket_id is not None
    card = _require_card(
        get_card_by_id(db, ticket_id) if ticket_id else get_card_by_product(db, product_id or ""),
        via_ticket=via_ticket,
    )
    review = _capture_review(card)  # the review this decision belongs to
    _assert_decision_preconditions(card, moderator_id, via_ticket=via_ticket)

    reason = resolve_blocking_reason(db, payload)
    field_reports = normalize_field_reports(payload.get("field_reports"))
    target_status = (
        ModerationCard.Status.HARD_BLOCKED if reason.hard_block else ModerationCard.Status.BLOCKED
    )

    if "moderator_comment" in payload:
        raw = payload["moderator_comment"]
        b2b_comment = None if raw is None else str(raw)
    elif "comment" in payload:
        raw = payload["comment"]
        b2b_comment = None if raw is None else str(raw)
    else:
        b2b_comment = None
    decision_comment = "" if b2b_comment is None else b2b_comment

    event_payload = {
        "product_id": card.product_id,
        "event_type": "BLOCKED",
        "moderator_id": card.assigned_moderator_id,
        "moderator_comment": b2b_comment,
        "blocking_reason_id": reason.id,
        "hard_block": reason.hard_block,
        "field_reports": b2b_field_reports(field_reports),
    }
    _execute_decision(
        db,
        card,
        moderator_id=moderator_id,
        event_type="BLOCKED",
        payload=event_payload,
        target_status=target_status,
        decision_comment=decision_comment,
        blocking_reason_id=reason.id,
        field_reports=field_reports,
        approve=False,
        via_ticket=via_ticket,
        review=review,
    )

    if protocol_response:
        return serialize_ticket(card, protocol=True)
    return serialize_product_decision(card)


def claim_next(
    db: Session,
    *,
    moderator_id: str,
    queue_priority: int | None = None,
) -> ModerationCard | None:
    """Claim the next PENDING ticket with compare-and-set.

    HARD_BLOCKED is irreversible in the normal flow: a stale PENDING read must not revive a card
    that left PENDING (including HARD_BLOCKED) under concurrency.
    """
    now = _now()
    for _ in range(8):
        stmt = select(ModerationCard).where(ModerationCard.status == ModerationCard.Status.PENDING)
        if queue_priority is not None:
            stmt = stmt.where(ModerationCard.queue_priority == queue_priority).order_by(
                ModerationCard.created_at.asc()
            )
        else:
            stmt = stmt.order_by(ModerationCard.queue_priority.asc(), ModerationCard.created_at.asc())
        card = db.scalars(stmt.limit(1)).first()
        if card is None:
            return None
        card_id = card.id
        claimed = db.execute(
            update(ModerationCard)
            .where(
                ModerationCard.id == card_id,
                ModerationCard.status == ModerationCard.Status.PENDING,
            )
            .values(
                status=ModerationCard.Status.IN_REVIEW,
                assigned_moderator_id=moderator_id,
                claimed_at=now,
                claim_expires_at=now + timedelta(minutes=30),
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            # Lost the race (another claim, or status left PENDING e.g. HARD_BLOCKED). Do not
            # rollback: a concurrent writer's committed state must remain visible on retry.
            db.expire_all()
            continue
        db.commit()
        claimed_card = db.get(ModerationCard, card_id)
        if claimed_card is None or claimed_card.status != ModerationCard.Status.IN_REVIEW:
            return None
        return claimed_card
    return None


def get_ticket_detail(db: Session, ticket_id: str) -> dict:
    card = _require_card(get_card_by_id(db, ticket_id), via_ticket=True)
    return serialize_ticket_detail(card)


def normalize_incoming_event(payload: dict) -> tuple[str, str, str | None, dict]:
    event_type = str(
        payload.get("event_type") or payload.get("event") or payload.get("type") or payload.get("status") or ""
    ).upper()
    event_payload = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
    product_id_raw = event_payload.get("product_id") or payload.get("product_id")
    product_id = str(product_id_raw) if product_id_raw else None
    try:
        if product_id:
            product_id = str(UUID(product_id))
    except ValueError:
        product_id = None
    idempotency_key = str(payload.get("idempotency_key") or payload.get("event_id") or "").strip()
    aliases = {
        "PRODUCT_CREATED": "CREATED",
        "PRODUCT_EDITED": "EDITED",
        "PRODUCT_DELETED": "DELETED",
    }
    return aliases.get(event_type, event_type), idempotency_key, product_id, event_payload


def handle_product_event(db: Session, payload: dict) -> dict:
    event_type, idempotency_key, product_id, event_payload = normalize_incoming_event(payload)
    if product_id is None or not event_type or not idempotency_key:
        raise _http_error(400, "INVALID_REQUEST", "product_id, event and idempotency_key are required")

    existing = db.scalar(
        select(IncomingProductEvent).where(IncomingProductEvent.idempotency_key == idempotency_key)
    )
    if existing is not None:
        return {"status": "duplicate_ignored"}

    incoming = IncomingProductEvent(
        idempotency_key=idempotency_key,
        event_type=event_type,
        product_id=product_id,
    )
    incoming.payload = payload
    db.add(incoming)
    db.flush()

    card = get_card_by_product(db, product_id)

    if event_type == "DELETED":
        if card is not None:
            db.delete(card)
        db.commit()
        return {"status": "archived"}

    if card is not None and card.status == ModerationCard.Status.HARD_BLOCKED and event_type == "EDITED":
        db.commit()
        return {"status": "ignored_hard_blocked"}

    if event_type == "CREATED":
        if card is not None and card.status == ModerationCard.Status.HARD_BLOCKED:
            db.commit()
            return {"status": "ignored_hard_blocked"}
        if card is not None:
            raise _http_error(400, "DUPLICATE_CREATED", "Product already exists in moderation")
        card = ModerationCard(
            product_id=product_id,
            seller_id=str(event_payload.get("seller_id")) if event_payload.get("seller_id") else None,
            category_id=str(event_payload.get("category_id")) if event_payload.get("category_id") else None,
            kind=ModerationCard.Kind.CREATE,
            status=ModerationCard.Status.PENDING,
            queue_priority=int(event_payload.get("queue_priority") or 1),
        )
        card.json_before = None
        card.json_after = event_payload.get("json_after") or event_payload.get("product") or {}
        db.add(card)
        db.commit()
        return {"status": "accepted"}

    if event_type == "EDITED" and card is not None:
        # J1: heal legacy rows of this card (column added after the row was written) before the CAS.
        _heal_hard_block_flags(db, card.id)
        # I2: atomic reset — refuse if undelivered hard_block row exists (same txn as UPDATE).
        hard_pending = exists(
            select(OutgoingModerationEvent.id).where(
                OutgoingModerationEvent.card_id == card.id,
                OutgoingModerationEvent.delivered.is_(False),
                or_(
                    OutgoingModerationEvent.hard_block.is_(True),
                    # J1 defense: pre-migration row not yet backfilled — treat BLOCKED as possibly hard.
                    and_(
                        OutgoingModerationEvent.hard_block.is_(None),
                        OutgoingModerationEvent.event_type == "BLOCKED",
                    ),
                ),
            )
        )
        reset = db.execute(
            update(ModerationCard)
            .where(
                ModerationCard.id == card.id,
                ModerationCard.status != ModerationCard.Status.HARD_BLOCKED,
                ~hard_pending,
            )
            .values(
                status=ModerationCard.Status.PENDING,
                assigned_moderator_id=None,
                claimed_at=None,
                claim_expires_at=None,
                decision_at=None,
                decision_lease=None,
                decision_lease_expires_at=None,
                decision_comment="",
                blocking_reason_id=None,
                updated_at=_now(),
            )
            .execution_options(synchronize_session=False)
        )
        if reset.rowcount != 1:
            db.commit()
            pending = _find_undelivered_event(db, card)
            if pending is not None and _is_hard_block_event(pending):
                return {"status": "ignored_hard_block_pending"}
            return {"status": "ignored_hard_blocked"}
        db.refresh(card)
        _supersede_undelivered(db, card)  # never deletes hard_block=true
        card.json_before = card.json_after
        card.json_after = event_payload.get("json_after") or event_payload.get("product") or card.json_after
        card.kind = ModerationCard.Kind.EDIT
        card.field_reports = []
        db.commit()
        return {"status": "accepted"}

    if event_type == "EDITED" and card is None:
        raise _http_error(400, "NOT_FOUND", "Product not found for EDITED event")

    db.commit()
    return {"status": "accepted"}


def _heal_hard_block_flags(db: Session, card_id: str) -> None:
    """Set hard_block=true on undelivered BLOCKED rows whose payload says hard but whose column does not."""
    rows = db.scalars(
        select(OutgoingModerationEvent).where(
            OutgoingModerationEvent.card_id == card_id,
            OutgoingModerationEvent.delivered.is_(False),
            OutgoingModerationEvent.event_type == "BLOCKED",
            or_(OutgoingModerationEvent.hard_block.is_(None), OutgoingModerationEvent.hard_block.is_(False)),
        )
    ).all()
    for row in rows:
        if bool((row.payload or {}).get("hard_block")):
            db.execute(
                update(OutgoingModerationEvent)
                .where(OutgoingModerationEvent.id == row.id)
                .values(hard_block=True)
                .execution_options(synchronize_session=False)
            )


def backfill_outbound_hard_block(db: Session) -> int:
    """J1: one-off, idempotent. Rows written before the hard_block column existed get it from payload."""
    rows = db.scalars(
        select(OutgoingModerationEvent).where(
            or_(OutgoingModerationEvent.hard_block.is_(None), OutgoingModerationEvent.hard_block.is_(False)),
            OutgoingModerationEvent.event_type == "BLOCKED",
        )
    ).all()
    changed = 0
    for row in rows:
        value = bool((row.payload or {}).get("hard_block"))
        if row.hard_block is None or bool(row.hard_block) != value:
            db.execute(
                update(OutgoingModerationEvent)
                .where(OutgoingModerationEvent.id == row.id)
                .values(hard_block=value)
                .execution_options(synchronize_session=False)
            )
            changed += 1
    db.execute(
        update(OutgoingModerationEvent)
        .where(OutgoingModerationEvent.hard_block.is_(None))
        .values(hard_block=False)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return changed
