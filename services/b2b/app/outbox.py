from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import OutboxEvent, Product, SKU

logger = logging.getLogger(__name__)

_relay_stop = threading.Event()
_relay_thread: threading.Thread | None = None
_relay_lock = threading.Lock()

MODERATION_TOPIC = "moderation"
MODERATION_EVENTS_PATH = "/api/v1/b2b/events"
B2C_TOPIC = "b2c_events"
B2C_EVENTS_PATH = "/api/v1/b2b/events"
DEFAULT_QUEUE_PRIORITY = 3


def _snapshot_updated_at(value: datetime | None) -> str | None:
    """RFC3339 UTC so Moderation can echo expected_updated_at for B2B CAS (same clock domain)."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def moderation_snapshot(product: Product) -> dict:
    """Seller-private fields (cost_price, reserved_quantity) are intentionally left out."""
    return {
        "id": product.id,
        "title": product.title,
        "description": product.description,
        "category_id": product.category_id,
        "updated_at": _snapshot_updated_at(product.updated_at),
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


def has_pending_product_edited(db: Session, product_id: str) -> bool:
    """True when a seller PRODUCT_EDITED is saved in the outbox but not yet delivered to Moderation."""
    pending = db.scalars(
        select(OutboxEvent)
        .where(OutboxEvent.topic == MODERATION_TOPIC, OutboxEvent.delivered_at.is_(None))
        .order_by(OutboxEvent.created_at, OutboxEvent.id)
    ).all()
    for event in pending:
        try:
            body = json.loads(event.payload_json or "{}")
        except json.JSONDecodeError:
            continue
        if body.get("event_type") != "PRODUCT_EDITED":
            continue
        payload = body.get("payload") or {}
        pid = payload.get("product_id") or body.get("product_id")
        if str(pid) == str(product_id):
            return True
    return False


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


def enqueue_sku_out_of_stock(db: Session, sku: SKU) -> OutboxEvent:
    """Writes a B2BEvent (b2c/openapi.yaml) SKU_OUT_OF_STOCK with an EventSkuStock payload."""
    body = {
        "event_type": "SKU_OUT_OF_STOCK",
        "idempotency_key": str(uuid4()),
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "payload": {
            "sku_id": sku.id,
            "product_id": sku.product_id,
            "available_quantity": max(sku.stock_quantity - sku.reserved_quantity, 0),
        },
    }
    event = OutboxEvent(topic=B2C_TOPIC, payload_json=json.dumps(body))
    db.add(event)
    return event


def enqueue_product_blocked(db: Session, product: Product, reason: str | None = None) -> OutboxEvent:
    """Writes a B2BEvent (b2c/openapi.yaml) PRODUCT_BLOCKED with an EventProductRef payload.

    Used for soft and hard blocks alike, regardless of the current stock.
    """
    body = {
        "event_type": "PRODUCT_BLOCKED",
        "idempotency_key": str(uuid4()),
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "payload": {"product_id": product.id, "reason": reason},
    }
    event = OutboxEvent(topic=B2C_TOPIC, payload_json=json.dumps(body))
    db.add(event)
    return event


def _post(base_url: str, path: str, service_key: str, timeout: float, body: dict) -> httpx.Response:
    return httpx.post(
        base_url.rstrip("/") + path,
        json=body,
        headers={"X-Service-Key": service_key},
        timeout=timeout,
    )


def _dispatch(db: Session, topic: str, base_url: str, path: str, service_key: str, timeout: float) -> int:
    """Delivers pending events in creation order; stops at the first failure to keep ordering.

    202 (accepted) and 409 (duplicate idempotency_key) both count as delivered. Failed events stay
    pending and are retried with the same idempotency_key on the next dispatch.
    """
    if not base_url:
        return 0
    pending = db.scalars(
        select(OutboxEvent)
        .where(OutboxEvent.topic == topic, OutboxEvent.delivered_at.is_(None))
        .order_by(OutboxEvent.created_at, OutboxEvent.id)
    ).all()
    delivered = 0
    for event in pending:
        event.attempts += 1
        try:
            response = _post(base_url, path, service_key, timeout, json.loads(event.payload_json))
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


def dispatch_pending_moderation_events(db: Session) -> int:
    return _dispatch(
        db,
        MODERATION_TOPIC,
        settings.moderation_base_url,
        MODERATION_EVENTS_PATH,
        settings.moderation_service_key,
        settings.moderation_timeout_seconds,
    )


def dispatch_pending_b2c_events(db: Session) -> int:
    return _dispatch(
        db,
        B2C_TOPIC,
        settings.b2c_base_url,
        B2C_EVENTS_PATH,
        settings.b2c_service_key,
        settings.b2c_timeout_seconds,
    )


def safe_dispatch_pending_moderation_events(db: Session) -> None:
    try:
        dispatch_pending_moderation_events(db)
    except Exception:  # noqa: BLE001 - delivery must never fail the seller's request
        logger.exception("moderation outbox dispatch failed")
        db.rollback()


def safe_dispatch_pending_b2c_events(db: Session) -> None:
    try:
        dispatch_pending_b2c_events(db)
    except Exception:  # noqa: BLE001 - delivery must never fail the inventory request
        logger.exception("b2c outbox dispatch failed")
        db.rollback()


def relay_pending_outbox(db: Session) -> int:
    """One relay tick: deliver any pending moderation/B2C outbox rows.

    Used by the background worker so a temporary Moderation outage is healed without
    another seller write. Safe to call from tests with the request session.
    """
    delivered = 0
    delivered += dispatch_pending_moderation_events(db)
    delivered += dispatch_pending_b2c_events(db)
    return delivered


def run_outbox_relay_once(session_factory: sessionmaker | None = None) -> int:
    from app.db import SessionLocal

    factory = session_factory or SessionLocal
    db = factory()
    try:
        return relay_pending_outbox(db)
    except Exception:  # noqa: BLE001 - relay must never crash the worker loop
        logger.exception("outbox relay tick failed")
        db.rollback()
        return 0
    finally:
        db.close()


def start_outbox_relay() -> None:
    """Daemon thread: periodically relays pending outbox events after downstream recovery."""
    global _relay_thread
    interval = float(settings.outbox_relay_interval_seconds)
    if interval <= 0:
        return
    with _relay_lock:
        if _relay_thread is not None and _relay_thread.is_alive():
            return
        _relay_stop.clear()

        def _loop() -> None:
            while not _relay_stop.wait(interval):
                run_outbox_relay_once()

        _relay_thread = threading.Thread(target=_loop, name="b2b-outbox-relay", daemon=True)
        _relay_thread.start()
        logger.info("outbox relay started (interval=%ss)", interval)


def stop_outbox_relay() -> None:
    global _relay_thread
    _relay_stop.set()
    thread = _relay_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=max(float(settings.outbox_relay_interval_seconds), 1) + 1)
    _relay_thread = None


def outbox_relay_running() -> bool:
    return _relay_thread is not None and _relay_thread.is_alive()
