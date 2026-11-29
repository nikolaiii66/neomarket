from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import OutboxEvent, Product

logger = logging.getLogger(__name__)

MODERATION_TOPIC = "moderation"
MODERATION_EVENTS_PATH = "/api/v1/b2b/events"
DEFAULT_QUEUE_PRIORITY = 3


def moderation_snapshot(product: Product) -> dict:
    """Seller-private fields (cost_price, reserved_quantity) are intentionally left out."""
    return {
        "id": product.id,
        "title": product.title,
        "description": product.description,
        "category_id": product.category_id,
        "images": [
            {"url": i.url, "ordering": i.ordering} for i in sorted(product.images, key=lambda x: x.ordering)
        ],
        "characteristics": [{"name": c.name, "value": c.value} for c in product.characteristics],
        "skus": [
            {
                "id": s.id,
                "name": s.name,
                "price": s.price,
                "discount": s.discount,
                "article": s.article,
                "images": [
                    {"url": i.url, "ordering": i.ordering} for i in sorted(s.images, key=lambda x: x.ordering)
                ],
                "characteristics": [{"name": c.name, "value": c.value} for c in s.characteristics],
            }
            for s in product.skus
            if not s.deleted
        ],
    }


def enqueue_moderation_event(
    db: Session,
    event_type: str,
    product: Product,
    *,
    json_before: dict | None = None,
) -> OutboxEvent:
    """Writes an IncomingB2BEvent (moderation/openapi.yaml) into the outbox within the caller's transaction."""
    payload: dict = {
        "product_id": product.id,
        "seller_id": product.seller_id,
        "category_id": product.category_id,
        "queue_priority": DEFAULT_QUEUE_PRIORITY,
        "json_after": moderation_snapshot(product),
    }
    if event_type == "PRODUCT_EDITED":
        payload["json_before"] = json_before if json_before is not None else {}
    body = {
        "event_type": event_type,
        "idempotency_key": str(uuid4()),
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "payload": payload,
    }
    event = OutboxEvent(topic=MODERATION_TOPIC, payload_json=json.dumps(body))
    db.add(event)
    return event


def _post(body: dict) -> httpx.Response:
    return httpx.post(
        settings.moderation_base_url.rstrip("/") + MODERATION_EVENTS_PATH,
        json=body,
        headers={"X-Service-Key": settings.moderation_service_key},
        timeout=settings.moderation_timeout_seconds,
    )


def dispatch_pending_moderation_events(db: Session) -> int:
    """Delivers pending events in creation order; stops at the first failure to keep per-product ordering.

    202 (accepted) and 409 (duplicate idempotency_key) both count as delivered. Failed events stay
    pending and are retried with the same idempotency_key on the next dispatch.
    """
    if not settings.moderation_base_url:
        return 0
    pending = db.scalars(
        select(OutboxEvent)
        .where(OutboxEvent.topic == MODERATION_TOPIC, OutboxEvent.delivered_at.is_(None))
        .order_by(OutboxEvent.created_at, OutboxEvent.id)
    ).all()
    delivered = 0
    for event in pending:
        event.attempts += 1
        try:
            response = _post(json.loads(event.payload_json))
        except httpx.HTTPError as exc:
            event.last_error = f"{type(exc).__name__}: {exc}"
            break
        if response.status_code in (202, 409):
            event.delivered_at = datetime.now(timezone.utc)
            event.last_error = None
            delivered += 1
        else:
            event.last_error = f"HTTP {response.status_code}"
            break
    db.commit()
    return delivered


def safe_dispatch_pending_moderation_events(db: Session) -> None:
    try:
        dispatch_pending_moderation_events(db)
    except Exception:  # noqa: BLE001 - delivery must never fail the seller's request
        logger.exception("moderation outbox dispatch failed")
        db.rollback()
