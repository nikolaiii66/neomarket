from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

logger = logging.getLogger(__name__)

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.auth import ACCESS_TOKEN_TTL_SECONDS, create_access_token, create_refresh_token, verify_password
from app.b2b_client import B2BClient
from app.models import (
    Address,
    Buyer,
    CartItem,
    IncomingB2BEvent,
    Order,
    OrderItem,
    PaymentMethod,
    PendingReserveRelease,
    Product,
    ReserveKeyEpoch,
    SKU,
)
from app.serializers import (
    append_status_history,
    serialize_order,
)


def _err(status: int, code: str, message: str, details: Any = None) -> HTTPException:
    body: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        body["details"] = details
    return HTTPException(status_code=status, detail=body)


def resolve_cart_identity(
    buyer_id: str | None,
    session_id: str | None,
    *,
    require_any: bool = True,
) -> tuple[str | None, str | None]:
    if buyer_id:
        return buyer_id, None
    if session_id:
        return None, session_id
    if require_any:
        raise _err(400, "MISSING_CART_IDENTITY", "Provide Authorization or X-Session-Id")
    return None, None


def _cart_query(user_id: str | None, session_id: str | None):
    q = select(CartItem).options(
        selectinload(CartItem.sku).selectinload(SKU.images),
        selectinload(CartItem.sku).selectinload(SKU.product).selectinload(Product.images),
    )
    if user_id:
        return q.where(CartItem.user_id == user_id)
    return q.where(CartItem.session_id == session_id)


BLOCKED_STATUSES = {"BLOCKED", "HARD_BLOCKED"}

# Buyer-facing labels for unavailable_reason (OpenAPI reason codes stay English).
_UNAVAILABLE_MESSAGES = {
    "OUT_OF_STOCK": "Нет в наличии",
    "PRODUCT_BLOCKED": "Товар заблокирован",
    "PRODUCT_ON_MODERATION": "Товар на модерации",
    "PRODUCT_DELETED": "Товар удалён",
}


def _unavailable_reason(data: dict | None, quantity: int) -> str | None:
    """Compute why a cart line cannot be checked out. Never stored in DB.

    Block / return-to-moderation are not out of stock: status comes from the B2B batch card.
    """
    if not data:
        return "PRODUCT_DELETED"
    if data.get("product_deleted") or data.get("sku_missing"):
        return "PRODUCT_DELETED"
    status = data.get("product_status")
    if status in BLOCKED_STATUSES:
        return "PRODUCT_BLOCKED"
    if status != "MODERATED":
        return "PRODUCT_ON_MODERATION"
    available_qty = int(data.get("active_quantity") or 0)
    if available_qty <= 0 or available_qty < quantity:
        return "OUT_OF_STOCK"
    return None


def _unavailable_message(reason: str | None) -> str | None:
    if reason is None:
        return None
    return _UNAVAILABLE_MESSAGES.get(reason)


def _live_sellable(data: dict | None) -> bool:
    return bool(
        data
        and not data.get("product_deleted")
        and not data.get("sku_missing")
        and data.get("product_status") == "MODERATED"
        and int(data.get("active_quantity") or 0) > 0
    )


def _available_for_qty_change(data: dict | None) -> int:
    """Stock that can be set on an existing cart line. Blocked/missing → 0 (409), not 404."""
    if not data or data.get("product_deleted") or data.get("sku_missing"):
        return 0
    if data.get("product_status") != "MODERATED":
        return 0
    return max(int(data.get("active_quantity") or 0), 0)


def _build_cart_response(
    db: Session,
    b2b: B2BClient,
    items: list[CartItem],
    *,
    cart_id: str | None = None,
    enrichment: dict[str, dict] | None = None,
) -> dict:
    if enrichment is None:
        enrichment = b2b.enrich_skus(db, [i.sku_id for i in items])
    out_items = []
    subtotal = 0
    items_count = 0
    all_valid = True
    latest = None
    for item in items:
        data = enrichment.get(item.sku_id)
        reason = _unavailable_reason(data, item.quantity)
        available = reason is None
        if data:
            product_id = data["product_id"]
            name = f"{data['product_title']} — {data['sku_name']}"
            sku_code = data["sku_code"]
            image = data["image"]
            available_qty = int(data["active_quantity"])
            unit_price = (
                max(int(data["price"]) - int(data.get("discount") or 0), 0)
                if data["live"]
                else item.unit_price_at_add
            )
        else:
            product_id = item.sku.product_id
            name = "Unavailable"
            sku_code = item.sku_id
            image = None
            available_qty = 0
            unit_price = item.unit_price_at_add
        # Unavailable lines stay in the response but do not contribute to totals.
        line_total = unit_price * item.quantity if available else 0
        if not available:
            all_valid = False
        subtotal += line_total
        items_count += item.quantity
        if latest is None or (item.updated_at and item.updated_at > latest):
            latest = item.updated_at
        line = {
            "sku_id": item.sku_id,
            "product_id": product_id,
            "name": name,
            "sku_code": sku_code,
            "quantity": item.quantity,
            "unit_price": unit_price,
            "unit_price_at_add": item.unit_price_at_add,
            "line_total": line_total,
            "available_quantity": available_qty,
            "is_available": available,
            "unavailable_reason": reason,
            "unavailable_message": _unavailable_message(reason),
        }
        if image is not None:
            line["image"] = image
        out_items.append(line)
    body = {
        "id": cart_id or (items[0].user_id or items[0].session_id if items else None),
        "items": out_items,
        "items_count": items_count,
        "subtotal": subtotal,
        "total_amount": subtotal,
        "is_valid": all_valid if items else True,
    }
    if latest is not None:
        body["updated_at"] = latest.isoformat()
    return body


def get_cart(db: Session, b2b: B2BClient, user_id: str | None, session_id: str | None) -> dict:
    user_id, session_id = resolve_cart_identity(user_id, session_id)
    items = list(db.scalars(_cart_query(user_id, session_id)).all())
    return _build_cart_response(db, b2b, items, cart_id=user_id or session_id)


def clear_cart(db: Session, user_id: str | None, session_id: str | None) -> None:
    user_id, session_id = resolve_cart_identity(user_id, session_id)
    items = list(db.scalars(_cart_query(user_id, session_id)).all())
    for item in items:
        db.delete(item)
    db.commit()


def add_cart_item(
    db: Session,
    b2b: B2BClient,
    user_id: str | None,
    session_id: str | None,
    sku_id: str,
    quantity: int,
) -> dict:
    user_id, session_id = resolve_cart_identity(user_id, session_id)
    # Resolve via B2B (incl. B2B-only SKUs); mirror locally only after the SKU is sellable.
    data = b2b.enrich_skus(db, [sku_id]).get(sku_id)
    if not _live_sellable(data):
        raise _err(404, "NOT_FOUND", "SKU not found or unavailable")
    b2b.ensure_local_sku(db, sku_id)

    existing = db.scalar(
        select(CartItem).where(
            CartItem.sku_id == sku_id,
            CartItem.user_id == user_id if user_id else CartItem.session_id == session_id,
        )
    )
    # The cart never holds more than is available: a re-add is checked against existing + new quantity.
    if data["active_quantity"] < (existing.quantity if existing else 0) + quantity:
        raise _err(409, "INSUFFICIENT_STOCK", "Not enough stock")
    if existing:
        existing.quantity += quantity
        existing.updated_at = datetime.now(timezone.utc)
    else:
        db.add(
            CartItem(
                user_id=user_id,
                session_id=session_id,
                sku_id=sku_id,
                quantity=quantity,
                unit_price_at_add=max(int(data["price"]) - int(data.get("discount") or 0), 0),
            )
        )
    db.commit()
    return get_cart(db, b2b, user_id, session_id)


def update_cart_item(
    db: Session,
    b2b: B2BClient,
    user_id: str | None,
    session_id: str | None,
    sku_id: str,
    quantity: int,
) -> dict:
    user_id, session_id = resolve_cart_identity(user_id, session_id)
    item = db.scalar(
        select(CartItem).where(
            CartItem.sku_id == sku_id,
            CartItem.user_id == user_id if user_id else CartItem.session_id == session_id,
        )
    )
    if not item:
        raise _err(404, "NOT_FOUND", "Cart item not found")
    enrichment = b2b.enrich_skus(db, [sku_id])
    data = enrichment.get(sku_id)
    # OpenAPI: missing cart line → 404; existing line with zero/insufficient stock → 409.
    if _available_for_qty_change(data) < quantity:
        raise _err(409, "INSUFFICIENT_STOCK", "Not enough stock")
    item.quantity = quantity
    item.updated_at = datetime.now(timezone.utc)
    db.commit()
    return get_cart(db, b2b, user_id, session_id)


def delete_cart_item(
    db: Session,
    b2b: B2BClient,
    user_id: str | None,
    session_id: str | None,
    sku_id: str,
) -> dict:
    user_id, session_id = resolve_cart_identity(user_id, session_id)
    item = db.scalar(
        select(CartItem).where(
            CartItem.sku_id == sku_id,
            CartItem.user_id == user_id if user_id else CartItem.session_id == session_id,
        )
    )
    if item:
        db.delete(item)
        db.commit()
    return get_cart(db, b2b, user_id, session_id)


def validate_cart(
    db: Session,
    b2b: B2BClient,
    user_id: str | None,
    session_id: str | None,
    *,
    items: list[CartItem] | None = None,
    enrichment: dict[str, dict] | None = None,
) -> dict:
    user_id, session_id = resolve_cart_identity(user_id, session_id)
    if items is None:
        items = list(db.scalars(_cart_query(user_id, session_id)).all())
    if enrichment is None:
        enrichment = b2b.enrich_skus(db, [i.sku_id for i in items])
    cart = _build_cart_response(db, b2b, items, cart_id=user_id or session_id, enrichment=enrichment)
    issues: list[dict] = []
    for item in items:
        data = enrichment.get(item.sku_id)
        reason = _unavailable_reason(data, item.quantity)
        if reason in {"PRODUCT_DELETED", "PRODUCT_BLOCKED", "PRODUCT_ON_MODERATION"}:
            issues.append(
                {
                    "sku_id": item.sku_id,
                    "type": "PRODUCT_DELETED" if reason == "PRODUCT_DELETED" else "PRODUCT_BLOCKED",
                    "message": {
                        "PRODUCT_DELETED": "Product deleted",
                        "PRODUCT_BLOCKED": "Product blocked",
                        "PRODUCT_ON_MODERATION": "Product is under moderation",
                    }[reason],
                }
            )
            continue
        if reason == "OUT_OF_STOCK":
            if data["live"] and 0 < data["active_quantity"] < item.quantity:
                issues.append(
                    {
                        "sku_id": item.sku_id,
                        "type": "QUANTITY_REDUCED",
                        "message": "Available quantity reduced",
                        "old_value": item.quantity,
                        "new_value": data["active_quantity"],
                    }
                )
            else:
                issues.append({"sku_id": item.sku_id, "type": "OUT_OF_STOCK", "message": "Out of stock"})
                continue
        current = max(int(data["price"]) - int(data.get("discount") or 0), 0)
        if current != item.unit_price_at_add:
            issues.append(
                {
                    "sku_id": item.sku_id,
                    "type": "PRICE_CHANGED",
                    "message": "Price changed",
                    "old_value": item.unit_price_at_add,
                    "new_value": current,
                }
            )
    return {"is_valid": len(issues) == 0 and bool(items), "cart": cart, "issues": issues}


def merge_guest_cart(db: Session, user_id: str, session_id: str) -> None:
    """Moves guest lines into the buyer cart; for a SKU present in both, keeps MAX(quantity)."""
    guest_items = list(db.scalars(select(CartItem).where(CartItem.session_id == session_id)).all())
    for guest in guest_items:
        existing = db.scalar(
            select(CartItem).where(CartItem.user_id == user_id, CartItem.sku_id == guest.sku_id)
        )
        if existing:
            existing.quantity = max(existing.quantity, guest.quantity)
            db.delete(guest)
        else:
            guest.user_id = user_id
            guest.session_id = None
    db.commit()


def merge_carts(db: Session, b2b: B2BClient, user_id: str, session_id: str) -> dict:
    merge_guest_cart(db, user_id, session_id)
    return get_cart(db, b2b, user_id, None)


def login_buyer(db: Session, email: str, password: str, session_id: str | None) -> dict:
    buyer = db.scalar(select(Buyer).where(Buyer.email == email.strip().lower()))
    if buyer is None or not verify_password(password, buyer.password_hash):
        raise _err(401, "UNAUTHORIZED", "Invalid email or password")
    if session_id:
        merge_guest_cart(db, buyer.id, session_id)
    return {
        "access_token": create_access_token(buyer.id),
        "refresh_token": create_refresh_token(buyer.id),
        "token_type": "Bearer",
        "expires_in": ACCESS_TOKEN_TTL_SECONDS,
        "user_id": buyer.id,
    }


def _request_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def _order_id_for(buyer_id: str, idempotency_key: str) -> str:
    """Stable order id per (buyer, key): concurrent retries reserve in B2B with an identical request."""
    return str(uuid5(NAMESPACE_URL, f"neomarket:order:{buyer_id}:{idempotency_key}"))


def _order_by_idempotency_key(db: Session, idempotency_key: str) -> Order | None:
    return db.scalar(select(Order).where(Order.idempotency_key == idempotency_key))


def _reserve_epoch(db: Session, order_id: str) -> int:
    row = db.get(ReserveKeyEpoch, order_id)
    return int(row.epoch) if row is not None else 0


def _bump_reserve_epoch(
    db: Session, order_id: str, *, sync_pending: bool = False, from_epoch: int | None = None
) -> int:
    """After releasing a hold, next reserve must not reuse B2B's cached confirmation for the old key.

    Compare-and-set: the epoch moves ``from_epoch → from_epoch + 1`` only if nobody moved it yet.
    Two parallel attempts that both learn the hold of epoch N is gone therefore BOTH continue with
    epoch N+1 (one B2B reserve key → one hold), never N+1 and N+2 (two keys → a double hold).
    ``from_epoch=None`` means "from the current value".

    When ``sync_pending`` is True (caller is about to reserve again), update ``PendingReserveRelease.epoch``
    in the same transaction so the worker never sees epoch lag with a live hold.
    """
    for _ in range(3):
        current = _reserve_epoch(db, order_id)
        base = current if from_epoch is None else from_epoch
        if current != base:
            new_epoch = current  # a peer already advanced past the epoch we observed
        elif db.get(ReserveKeyEpoch, order_id) is None:
            db.add(ReserveKeyEpoch(order_id=order_id, epoch=base + 1))
            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                continue
            new_epoch = base + 1
        else:
            moved = db.execute(
                update(ReserveKeyEpoch)
                .where(ReserveKeyEpoch.order_id == order_id, ReserveKeyEpoch.epoch == base)
                .values(epoch=base + 1)
                .execution_options(synchronize_session=False)
            )
            if moved.rowcount != 1:
                db.rollback()
                continue
            new_epoch = base + 1
        if sync_pending:
            pending = db.get(PendingReserveRelease, order_id)
            if pending is not None and int(pending.epoch or 0) < new_epoch:
                pending.epoch = new_epoch
        db.commit()
        return new_epoch
    return _reserve_epoch(db, order_id)


def _b2b_idempotency_key(idempotency_key: str, order_id: str, epoch: int = 0) -> str:
    """Reserve key bound to order + epoch. Epoch bumps after unreserve so a stale confirmation cannot pay.

    ``order_id`` is already ``uuid5(buyer, idempotency_key)``, so (order_id, epoch) identifies the hold;
    the key is derivable from a ``PendingReserveRelease`` row alone (the release fences with it).
    """
    return str(uuid5(NAMESPACE_URL, f"neomarket:reserve:{order_id}:{epoch}"))


def _load_order(db: Session, order_id: str) -> Order | None:
    return db.scalar(
        select(Order)
        .where(Order.id == order_id)
        .options(
            selectinload(Order.items),
            selectinload(Order.address),
            selectinload(Order.payment_method),
        )
    )


def _replay_existing(db: Session, existing: Order, buyer_id: str, req_hash: str) -> tuple[dict, int]:
    """Idempotent replay: only the buyer who created the order may get it back."""
    if existing.buyer_id != buyer_id:
        raise _err(409, "IDEMPOTENCY_CONFLICT", "Idempotency key already used")
    if existing.idempotency_request_hash and existing.idempotency_request_hash != req_hash:
        raise _err(409, "IDEMPOTENCY_CONFLICT", "Idempotency key already used with different body")
    return serialize_order(_load_order(db, existing.id)), 201  # type: ignore[arg-type]


def _replay_if_created(
    db: Session, idempotency_key: str, buyer_id: str, req_hash: str
) -> tuple[dict, int] | None:
    """Second look for a winner that committed while this request was in flight (cart may already be empty)."""
    existing = _order_by_idempotency_key(db, idempotency_key)
    if existing is None:
        return None
    return _replay_existing(db, existing, buyer_id, req_hash)


def _snapshot_mismatches(snapshot: list[dict], cart_items: list[CartItem], enrichment: dict[str, dict]) -> list[dict]:
    """Compares the client's items_snapshot with the cart as B2B prices it right now."""
    expected: dict[str, dict] = {}
    for line in snapshot:
        entry = expected.setdefault(str(line["sku_id"]), {"quantity": 0, "prices": set()})
        entry["quantity"] += int(line["quantity"])
        entry["prices"].add(int(line["unit_price"]))
    current: dict[str, dict] = {}
    for item in cart_items:
        data = enrichment.get(item.sku_id)
        if data and data.get("live") and data.get("price") is not None:
            price = max(int(data["price"]) - int(data.get("discount") or 0), 0)
        else:
            price = item.unit_price_at_add
        entry = current.setdefault(item.sku_id, {"quantity": 0, "unit_price": price})
        entry["quantity"] += item.quantity
    mismatches = []
    for sku_id in sorted(expected.keys() | current.keys()):
        want, have = expected.get(sku_id), current.get(sku_id)
        if want is None or have is None:
            same = False
        else:
            same = want["quantity"] == have["quantity"] and want["prices"] == {have["unit_price"]}
        if not same:
            mismatches.append(
                {
                    "sku_id": sku_id,
                    "snapshot": None
                    if want is None
                    else {"quantity": want["quantity"], "unit_price": sorted(want["prices"])[0]},
                    "current": None if have is None else dict(have),
                }
            )
    return mismatches


def _snapshot_mismatch_error(validation: dict, mismatches: list[dict]) -> HTTPException:
    """422 in the published CartValidationResponse shape (+ code/message/details for the mismatch)."""
    issues = list(validation.get("issues") or [])
    for m in mismatches:
        snap, cur = m["snapshot"], m["current"]
        if snap and cur and snap["unit_price"] != cur["unit_price"]:
            issues.append(
                {
                    "sku_id": m["sku_id"],
                    "type": "PRICE_CHANGED",
                    "message": "Price differs from items_snapshot",
                    "old_value": snap["unit_price"],
                    "new_value": cur["unit_price"],
                }
            )
        if snap and cur and cur["quantity"] < snap["quantity"]:
            issues.append(
                {
                    "sku_id": m["sku_id"],
                    "type": "QUANTITY_REDUCED",
                    "message": "Cart quantity is lower than in items_snapshot",
                    "old_value": snap["quantity"],
                    "new_value": cur["quantity"],
                }
            )
        if (snap and cur is None) or (cur and snap is None):
            issues.append(
                {
                    "sku_id": m["sku_id"],
                    "type": "QUANTITY_REDUCED",
                    "message": "Cart contents changed since items_snapshot",
                    "old_value": (snap or {}).get("quantity"),
                    "new_value": (cur or {}).get("quantity", 0),
                }
            )
    return HTTPException(
        status_code=422,
        detail={
            "is_valid": False,
            "cart": validation.get("cart") or {"items": [], "items_count": 0, "subtotal": 0, "total_amount": 0, "is_valid": True},
            "issues": issues,
            "code": "CART_SNAPSHOT_MISMATCH",
            "message": "items_snapshot does not match the current cart",
            "details": {"mismatches": mismatches},
        },
    )


def _moderated_live(data: dict | None) -> bool:
    """Catalog identity is live and sellable status-wise (stock may still be short)."""
    return bool(
        data
        and data.get("live")
        and not data.get("product_deleted")
        and not data.get("sku_missing")
        and data.get("product_status") == "MODERATED"
    )


_SHORTAGE_ISSUE_TYPES = frozenset({"OUT_OF_STOCK", "QUANTITY_REDUCED"})
_PRICE_ISSUE_TYPES = frozenset({"PRICE_CHANGED"})


def create_order(
    db: Session,
    b2b: B2BClient,
    buyer_id: str,
    payload: dict,
    idempotency_key: str,
) -> tuple[dict, int]:
    req_hash = _request_hash(payload)
    existing = _order_by_idempotency_key(db, idempotency_key)
    if existing:
        return _replay_existing(db, existing, buyer_id, req_hash)

    address = db.scalar(select(Address).where(Address.id == str(payload["address_id"]), Address.buyer_id == buyer_id))
    if not address:
        raise _err(404, "NOT_FOUND", "Address not found")
    payment = db.scalar(
        select(PaymentMethod).where(
            PaymentMethod.id == str(payload["payment_method_id"]),
            PaymentMethod.buyer_id == buyer_id,
        )
    )
    if not payment:
        raise _err(404, "NOT_FOUND", "Payment method not found")

    snapshot = payload.get("items_snapshot")
    cart_items = list(db.scalars(_cart_query(buyer_id, None)).all())
    if not cart_items:
        # Winner may have committed (and cleared the cart) since our first idempotency lookup.
        replay = _replay_if_created(db, idempotency_key, buyer_id, req_hash)
        if replay is not None:
            return replay
        if snapshot:
            # Non-empty client snapshot vs empty cart = cart changed, not "buy from empty cart".
            empty_validation = {
                "is_valid": False,
                "cart": {"items": [], "items_count": 0, "subtotal": 0, "total_amount": 0, "is_valid": True},
                "issues": [],
            }
            mismatches = _snapshot_mismatches(snapshot, [], {})
            raise _snapshot_mismatch_error(empty_validation, mismatches)
        raise _err(400, "INVALID_REQUEST", "Cart is empty")

    # One B2B read feeds validation, the snapshot check and the order prices, so they cannot disagree.
    enrichment = b2b.enrich_skus(db, [i.sku_id for i in cart_items])
    validation = validate_cart(db, b2b, buyer_id, None, items=cart_items, enrichment=enrichment)

    if snapshot is not None:
        mismatches = _snapshot_mismatches(snapshot, cart_items, enrichment)
        if mismatches:
            replay = _replay_if_created(db, idempotency_key, buyer_id, req_hash)
            if replay is not None:
                return replay
            raise _snapshot_mismatch_error(validation, mismatches)
        # Matching snapshot confirms current B2B prices (stale unit_price_at_add no longer blocks).
        skip_issue_types = _PRICE_ISSUE_TYPES | _SHORTAGE_ISSUE_TYPES
    else:
        # Shortage response must not depend on snapshot presence: still go to B2B reserve → RESERVE_FAILED.
        # Price changes without a confirming snapshot remain cart 422.
        skip_issue_types = _SHORTAGE_ISSUE_TYPES

    blocking = [i for i in validation["issues"] if i["type"] not in skip_issue_types]
    if blocking or any(not _moderated_live(enrichment.get(i.sku_id)) for i in cart_items):
        replay = _replay_if_created(db, idempotency_key, buyer_id, req_hash)
        if replay is not None:
            return replay
        issues = blocking or validation["issues"]
        raise HTTPException(
            status_code=422,
            detail={
                "code": "CART_INVALID",
                "message": "Cart has blocking validation issues",
                **validation,
                "issues": issues,
            },
        )

    order_id = _order_id_for(buyer_id, idempotency_key)
    # B2B-only catalog variants must be mirrored before order rows are written.
    for item in cart_items:
        b2b.ensure_local_sku(db, item.sku_id)
    # The lines THIS request confirmed: current cart, priced by the same B2B read that passed the
    # snapshot check. The order is always written from them (positions, quantities AND prices).
    line_snapshot = _line_snapshot_from_cart(cart_items, enrichment)
    reserve_items = _reserve_items_from_snapshot(line_snapshot)

    def _replay_or(exc: HTTPException) -> tuple[dict, int]:
        # A same-key peer may have committed the order meanwhile: the unchanged request gets that
        # order, never a warehouse/cart refusal produced by its own (later) view of the cart.
        replay = _replay_if_created(db, idempotency_key, buyer_id, req_hash)
        if replay is not None:
            return replay
        raise exc

    # Same-session commit before reserve (no second connection — avoids SQLite "database is locked").
    record_status = _record_pending_reserve(db, order_id, line_snapshot)
    if record_status in {"CONFLICT", "RELEASING"}:
        return _wait_for_same_key_order(db, idempotency_key, buyer_id, req_hash)
    if record_status == "OK":
        # Re-read before taking NEW stock: the winner may have committed and dropped its row just now.
        replay = _replay_if_created(db, idempotency_key, buyer_id, req_hash)
        if replay is not None:
            _clear_pending_reserve(db, order_id)
            return replay
    if record_status == "IN_FLIGHT":
        held = _reserve_items_from_snapshot(_saved_line_snapshot(db, order_id, line_snapshot))
        if held != reserve_items:
            # An earlier attempt with this key holds OTHER quantities. Its lines are not what this
            # request confirmed, so neither the warehouse nor the order may use them.
            pending = db.get(PendingReserveRelease, order_id)
            due = pending is not None and _utc_naive(pending.release_after) <= _utc_naive()
            if not due:
                return _wait_for_same_key_order(db, idempotency_key, buyer_id, req_hash)
            # That attempt failed (row is due): release its hold, then reserve exactly our lines.
            outcome = _release_held_row(db, b2b, order_id, held)
            if outcome != "RELEASED":
                return _replay_or(_b2b_unavailable_err())
            record_status = _record_pending_reserve(db, order_id, line_snapshot)
            if record_status != "OK":
                return _wait_for_same_key_order(db, idempotency_key, buyer_id, req_hash)

    try:
        confirmed_epoch = _perform_reserve(db, b2b, idempotency_key, order_id, reserve_items, line_snapshot)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if exc.status_code == 409 and detail.get("code") == "RESERVE_FAILED":
            if record_status != "IN_FLIGHT":
                _clear_pending_reserve(db, order_id)
            return _replay_or(exc)
        _mark_pending_reserve_due(db, order_id)
        if record_status == "IN_FLIGHT":
            return _wait_for_same_key_order(db, idempotency_key, buyer_id, req_hash)
        return _replay_or(exc)
    except Exception:
        _mark_pending_reserve_due(db, order_id)
        raise

    def _reserve_again() -> tuple[dict, int] | None:
        """Take ONE new hold under the current epoch's key, tracked by a HELD row; None → claim again."""
        nonlocal confirmed_epoch
        again = _record_pending_reserve(db, order_id, line_snapshot)
        if again in {"CONFLICT", "RELEASING", "NEWER"} or (
            again == "IN_FLIGHT"
            and _reserve_items_from_snapshot(_saved_line_snapshot(db, order_id, line_snapshot)) != reserve_items
        ):
            # A peer owns the new epoch's hold with its own lines — its order is the answer.
            return _wait_for_same_key_order(db, idempotency_key, buyer_id, req_hash)
        try:
            confirmed_epoch = _perform_reserve(db, b2b, idempotency_key, order_id, reserve_items, line_snapshot)
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            if exc.status_code == 409 and detail.get("code") == "RESERVE_FAILED":
                if again == "OK":
                    _clear_pending_reserve(db, order_id)
                return _replay_or(exc)
            _mark_pending_reserve_due(db, order_id)
            return _replay_or(exc)
        return None

    claim_retries = 0
    while True:
        now = datetime.now(timezone.utc)
        pending = db.get(PendingReserveRelease, order_id)
        if pending is not None and pending.state == PendingReserveRelease.STATE_RELEASING:
            db.rollback()
            return _wait_for_same_key_order(db, idempotency_key, buyer_id, req_hash)
        # A "reserved" answer may be a LATE answer: B2B created the hold, the worker released it, and
        # only then did the answer reach us. It proves nothing about the hold now. Ask B2B again with
        # the very key that answer belongs to: B2B replays the success only while that hold was never
        # released (any unreserve of the order tombstones the key → RESERVE_RELEASED). The order row
        # below then consumes the HELD row of exactly that epoch in the same transaction, and a release
        # has to claim that row first — so no release can slip in between this check and PAID.
        try:
            live = _hold_is_live(b2b, order_id, confirmed_epoch, reserve_items)
        except HTTPException as exc:
            _mark_pending_reserve_due(db, order_id)
            return _replay_or(exc)
        if not live:
            db.rollback()
            replay = _replay_if_created(db, idempotency_key, buyer_id, req_hash)
            if replay is not None:
                return replay
            if claim_retries >= 1:
                _mark_pending_reserve_due(db, order_id)
                raise _b2b_unavailable_err()
            claim_retries += 1
            # The confirmed hold is gone: retire its epoch (CAS) and reserve once under the next key.
            _bump_reserve_epoch(db, order_id, sync_pending=True, from_epoch=confirmed_epoch)
            outcome = _reserve_again()
            if outcome is not None:
                return outcome
            continue
        # The hold has exactly our quantities (checked above / guarded by the epoch claim below);
        # order rows carry the prices this request confirmed.
        lines = line_snapshot
        order = Order(
            id=order_id,
            buyer_id=buyer_id,
            status="PAID",
            number=f"NM-{now.strftime('%Y%m%d')}-{order_id[:8]}",
            address_id=address.id,
            payment_method_id=payment.id,
            comment=payload.get("comment"),
            idempotency_key=idempotency_key,
            idempotency_request_hash=req_hash,
            paid_at=now,
            delivery_cost=0,
        )
        append_status_history(order, "PAID")
        subtotal = 0
        for line in lines:
            unit_price = int(line["unit_price"])
            qty = int(line["quantity"])
            line_total = unit_price * qty
            subtotal += line_total
            product_title = line["product_title"]
            sku_name = line["sku_name"]
            order.items.append(
                OrderItem(
                    sku_id=str(line["sku_id"]),
                    product_id=str(line["product_id"]),
                    name=f"{product_title} — {sku_name}",
                    product_title=product_title,
                    sku_name=sku_name,
                    sku_code=line.get("sku_code"),
                    quantity=qty,
                    unit_price=unit_price,
                    line_total=line_total,
                    image_url=line.get("image_url"),
                )
            )
        snap_skus = {str(line["sku_id"]) for line in lines}
        for cart_line in list(db.scalars(_cart_query(buyer_id, None)).all()):
            if cart_line.sku_id in snap_skus:
                db.delete(cart_line)
        order.subtotal = subtotal
        order.total = subtotal
        db.add(order)
        claimed = db.execute(
            delete(PendingReserveRelease)
            .where(
                PendingReserveRelease.order_id == order_id,
                PendingReserveRelease.state == PendingReserveRelease.STATE_HELD,
                # Only the hold WE got (and just re-confirmed) — the epoch of the key B2B answered for.
                # A row re-recorded after a release belongs to a newer epoch.
                PendingReserveRelease.epoch == confirmed_epoch,
            )
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            db.rollback()
            # Mid-flight loser: winner may already have committed — never bump epoch / re-reserve blindly.
            replay = _replay_if_created(db, idempotency_key, buyer_id, req_hash)
            if replay is not None:
                return replay
            pending_now = db.get(PendingReserveRelease, order_id)
            if pending_now is not None and pending_now.state == PendingReserveRelease.STATE_RELEASING:
                return _wait_for_same_key_order(db, idempotency_key, buyer_id, req_hash)
            current_epoch = _reserve_epoch(db, order_id)
            if current_epoch > confirmed_epoch:
                # Epoch grew (confirmed release elsewhere) — safe to reserve once under the new epoch.
                if claim_retries >= 1:
                    raise _err(409, "RESERVE_FAILED", "Could not reserve stock for the order")
                claim_retries += 1
                outcome = _reserve_again()
                if outcome is not None:
                    return outcome
                continue
            return _wait_for_same_key_order(db, idempotency_key, buyer_id, req_hash)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            winner = _order_by_idempotency_key(db, idempotency_key)
            if winner is None:
                _release_reservation(db, b2b, order_id, reserve_items)
                raise
            # Delete pending only if same epoch as our attempt; other epoch → overdue for worker.
            pending_left = db.get(PendingReserveRelease, order_id)
            if pending_left is not None and int(pending_left.epoch or 0) == confirmed_epoch:
                _clear_pending_reserve(db, order_id)
            elif pending_left is not None:
                _mark_pending_reserve_due(db, order_id)
            return _replay_existing(db, winner, buyer_id, req_hash)
        except Exception:
            db.rollback()
            _release_reservation(db, b2b, order_id, reserve_items)
            raise
        return serialize_order(_load_order(db, order_id)), 201  # type: ignore[arg-type]

def _perform_reserve(
    db: Session,
    b2b: B2BClient,
    idempotency_key: str,
    order_id: str,
    reserve_items: list[dict],
    lines: list[dict] | None = None,
) -> int:
    """Reserve in B2B under the current epoch's key; returns the epoch whose key B2B confirmed."""
    epoch = _reserve_epoch(db, order_id)
    reserve_key = _b2b_idempotency_key(idempotency_key, order_id, epoch)
    reserve_result = b2b.reserve(
        order_id=order_id,
        idempotency_key=reserve_key,
        items=reserve_items,
    )
    if reserve_result.get("released"):
        # The hold of this epoch is gone. CAS from the epoch we used: parallel attempts that saw the
        # same tombstone all move to ONE next key (one hold), never to two different keys.
        # Pending.epoch is aligned in the same txn before the retry reserve (avoids worker leak on 503).
        epoch = _bump_reserve_epoch(db, order_id, sync_pending=True, from_epoch=epoch)
        if lines is not None:
            # The release may have been the worker's (it dropped our row). A new hold is taken only
            # while a HELD row tracks it — otherwise nobody could ever release it.
            status = _record_pending_reserve(db, order_id, lines)
            if status not in {"OK", "IN_FLIGHT"} or (
                status == "IN_FLIGHT"
                and _reserve_items_from_snapshot(_saved_line_snapshot(db, order_id, lines)) != reserve_items
            ):
                raise _b2b_unavailable_err()
        reserve_key = _b2b_idempotency_key(idempotency_key, order_id, epoch)
        reserve_result = b2b.reserve(
            order_id=order_id,
            idempotency_key=reserve_key,
            items=reserve_items,
        )
    if not reserve_result.get("reserved"):
        if reserve_result.get("released"):
            raise _b2b_unavailable_err()
        # B2B stores this refusal under the key (a late copy can never reserve). Next attempt with
        # the same checkout key must therefore use the next reserve key.
        _bump_reserve_epoch(db, order_id, sync_pending=True, from_epoch=epoch)
        raise _err(
            409,
            "RESERVE_FAILED",
            "Could not reserve stock for the order",
            details={"failed_items": reserve_result.get("failed_items", [])},
        )
    return epoch


def _hold_is_live(b2b: B2BClient, order_id: str, epoch: int, items: list[dict]) -> bool:
    """True only if B2B still holds what the reserve key of ``epoch`` reserved.

    Re-sends that key: B2B replays its stored success while the hold is intact and answers
    ``RESERVE_RELEASED`` once any unreserve of the order happened after it. Raises 503 on no answer.
    """
    result = b2b.reserve(order_id=order_id, idempotency_key=_b2b_idempotency_key("", order_id, epoch), items=items)
    return bool(result.get("reserved"))


def _b2b_unavailable_err() -> HTTPException:
    return _err(503, "B2B_UNAVAILABLE", "Warehouse did not confirm the reservation; retry")


def _unreserve_fenced(db: Session, b2b: B2BClient, order_id: str, epochs: list[int], items: list[dict]) -> None:
    """Release the order's hold so that no reserve of these epochs can survive it.

    A reserve that timed out on our side may still be queued in B2B and complete after our unreserve.
    So after the unreserve each tracked reserve key is re-sent: B2B decides it now — replays its stored
    refusal / release tombstone (nothing held) or applies it (``reserved``) — and an applied one is
    released again. From then on a late copy of the original request can only replay; it can never
    create a hold that no order and no outbox row would release. Raises 503 if B2B does not confirm.
    """
    b2b.unreserve(order_id=order_id, items=items)
    for epoch in sorted(set(epochs)):
        result = b2b.reserve(
            order_id=order_id, idempotency_key=_b2b_idempotency_key("", order_id, epoch), items=items
        )
        if result.get("reserved"):
            b2b.unreserve(order_id=order_id, items=items)


def _utc_naive(dt: datetime | None = None) -> datetime:
    """SQLite drops tzinfo; keep naive UTC everywhere for pending-reserve comparisons."""
    value = dt or datetime.now(timezone.utc)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _line_snapshot_from_cart(cart_items: list[CartItem], enrichment: dict[str, dict]) -> list[dict]:
    """Freeze B2B-priced lines before reserve; order write must use this, not a cart re-read."""
    lines: list[dict] = []
    for item in cart_items:
        data = enrichment[item.sku_id]
        unit_price = max(int(data["price"]) - int(data.get("discount") or 0), 0)
        lines.append(
            {
                "sku_id": item.sku_id,
                "quantity": int(item.quantity),
                "product_id": data["product_id"],
                "product_title": data["product_title"],
                "sku_name": data["sku_name"],
                "sku_code": data.get("sku_code"),
                "unit_price": unit_price,
                "image_url": (data["image"] or {}).get("url") if data.get("image") else None,
            }
        )
    return lines


def _saved_line_snapshot(db: Session, order_id: str, fallback: list[dict]) -> list[dict]:
    """Lines recorded for this order's current hold (PendingReserveRelease), else ``fallback``."""
    row = db.get(PendingReserveRelease, order_id)
    if row is None or not row.items_json:
        return fallback
    try:
        lines = json.loads(row.items_json)
    except (TypeError, ValueError):
        return fallback
    if not lines or not isinstance(lines, list) or "unit_price" not in (lines[0] or {}):
        return fallback
    return lines


def _reserve_items_from_snapshot(lines: list[dict]) -> list[dict]:
    totals: dict[str, int] = {}
    for line in lines:
        sku_id = str(line["sku_id"])
        totals[sku_id] = totals.get(sku_id, 0) + int(line["quantity"])
    # Canonical (sorted) so the same hold is always the same B2B request / comparable between attempts.
    return [{"sku_id": sku_id, "quantity": totals[sku_id]} for sku_id in sorted(totals)]


def _wait_for_same_key_order(
    db: Session, idempotency_key: str, buyer_id: str, req_hash: str
) -> tuple[dict, int]:
    """Concurrent same-key: wait ≥ 2×B2B timeout for winner's order; never invent a cart error."""
    import time

    from app.config import settings

    deadline = time.monotonic() + max(2.0 * float(settings.b2b_timeout_seconds), 1.0)
    while time.monotonic() < deadline:
        replay = _replay_if_created(db, idempotency_key, buyer_id, req_hash)
        if replay is not None:
            return replay
        time.sleep(0.05)
    raise _err(503, "SERVICE_UNAVAILABLE", "Checkout in progress for this idempotency key; retry")


def _record_pending_reserve(db: Session, order_id: str, items: list[dict]) -> str:
    """Commit pending-reserve outbox in the request session before reserve.

    Returns ``OK`` | ``NEWER`` | ``RELEASING`` | ``CONFLICT`` | ``IN_FLIGHT``.
    Do not overwrite an existing HELD row for the same epoch (mid-flight peer owns the snapshot).
    """
    from app.config import settings

    grace = max(float(settings.pending_reserve_grace_seconds), 0.0)
    now = _utc_naive()
    epoch = _reserve_epoch(db, order_id)
    row = db.get(PendingReserveRelease, order_id)
    if row is not None:
        if row.state == PendingReserveRelease.STATE_RELEASING:
            db.commit()
            return "RELEASING"
        if int(row.epoch or 0) > epoch:
            db.commit()
            return "NEWER"
        if (
            row.state == PendingReserveRelease.STATE_HELD
            and int(row.epoch or 0) == epoch
            and (row.items_json or "[]") not in {"", "[]"}
        ):
            # Peer already recorded this epoch's snapshot — do not clobber; build order from saved.
            db.commit()
            return "IN_FLIGHT"
        row.items_json = json.dumps(items)
        row.epoch = epoch
        row.state = PendingReserveRelease.STATE_HELD
        row.attempts = 0
        row.release_after = now + timedelta(seconds=grace)
        row.created_at = now
        db.commit()
        return "OK"
    row = PendingReserveRelease(
        order_id=order_id,
        items_json=json.dumps(items),
        epoch=epoch,
        state=PendingReserveRelease.STATE_HELD,
        attempts=0,
        release_after=now + timedelta(seconds=grace),
        created_at=now,
    )
    db.add(row)
    try:
        db.commit()
        return "OK"
    except IntegrityError:
        # ON CONFLICT DO NOTHING equivalent — peer won the first insert.
        db.rollback()
        peer = db.get(PendingReserveRelease, order_id)
        if peer is not None and peer.state == PendingReserveRelease.STATE_RELEASING:
            return "RELEASING"
        return "CONFLICT"


def _clear_pending_reserve(db: Session, order_id: str, *, state: str | None = None) -> None:
    """Drop the order's pending row; with ``state`` only if it is still in that state (e.g. the
    RELEASING row a releaser claimed — never a fresh HELD row a checkout recorded meanwhile)."""
    try:
        stmt = delete(PendingReserveRelease).where(PendingReserveRelease.order_id == order_id)
        if state is not None:
            stmt = stmt.where(PendingReserveRelease.state == state)
        db.execute(stmt.execution_options(synchronize_session=False))
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("failed to clear pending reserve for %s", order_id)


def _mark_pending_reserve_due(db: Session, order_id: str) -> None:
    """Allow the worker to release immediately (known failure / uncertain reserve outcome)."""
    row = db.get(PendingReserveRelease, order_id)
    if row is None:
        return
    row.release_after = _utc_naive()
    # Keep HELD so checkout can still claim; worker claims via HELD→RELEASING.
    if not row.state:
        row.state = PendingReserveRelease.STATE_HELD
    try:
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("failed to mark pending reserve due for %s", order_id)


def _release_held_row(db: Session, b2b: B2BClient, order_id: str, fallback_items: list[dict]) -> str:
    """Release the hold tracked by this order's pending row — same claim protocol as the worker.

    Returns ``RELEASED`` (confirmed in B2B, row gone, epoch advanced), ``ORDER_OWNS`` (a paid order
    owns the hold — never released), ``NOT_CLAIMED`` (no HELD row: a peer consumed or claimed it) or
    ``UNCONFIRMED`` (B2B did not confirm; row handed back to the worker, HELD and due now).

    The order write consumes the pending row (DELETE … WHERE state=HELD) in its own transaction, so
    claiming HELD→RELEASING first serializes this release with a parallel same-key attempt.
    The release is fenced (see ``_unreserve_fenced``) so a reserve that B2B completes late cannot
    leave a hold behind.
    """
    db.rollback()
    claimed = db.execute(
        update(PendingReserveRelease)
        .where(
            PendingReserveRelease.order_id == order_id,
            PendingReserveRelease.state == PendingReserveRelease.STATE_HELD,
        )
        .values(state=PendingReserveRelease.STATE_RELEASING)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if claimed.rowcount != 1:
        return "NOT_CLAIMED"
    if db.get(Order, order_id) is not None:
        # A paid order owns this hold — never release it.
        _clear_pending_reserve(db, order_id)
        return "ORDER_OWNS"
    row = db.get(PendingReserveRelease, order_id)
    saved = json.loads(row.items_json or "[]") if row is not None else []
    row_epoch = int(row.epoch or 0) if row is not None else _reserve_epoch(db, order_id)
    release_items = (
        _reserve_items_from_snapshot(saved) if saved and "unit_price" in (saved[0] or {}) else fallback_items
    )
    try:
        _unreserve_fenced(db, b2b, order_id, [row_epoch, _reserve_epoch(db, order_id)], release_items)
    except HTTPException:
        logger.error("could not release B2B reservation for order %s", order_id)
        # Unconfirmed: hand the row back to the worker (HELD, due now); same key until confirmed.
        db.execute(
            update(PendingReserveRelease)
            .where(
                PendingReserveRelease.order_id == order_id,
                PendingReserveRelease.state == PendingReserveRelease.STATE_RELEASING,
            )
            .values(state=PendingReserveRelease.STATE_HELD, release_after=_utc_naive())
            .execution_options(synchronize_session=False)
        )
        db.commit()
        return "UNCONFIRMED"
    _clear_pending_reserve(db, order_id, state=PendingReserveRelease.STATE_RELEASING)
    try:
        _bump_reserve_epoch(db, order_id, sync_pending=True, from_epoch=row_epoch)
    except Exception:
        db.rollback()
        logger.error("could not bump reserve epoch for order %s", order_id)
    return "RELEASED"


def _release_reservation(db: Session, b2b: B2BClient, order_id: str, items: list[dict]) -> None:
    """Unreserve after a failed order write (see ``_release_held_row``)."""
    _release_held_row(db, b2b, order_id, items)


def process_pending_reserve_releases(db: Session, b2b: B2BClient) -> list[str]:
    """Claim HELD→RELEASING then unreserve. Epoch bumps only after confirmed unreserve.

    Skip unreserve **only** when an Order already owns the hold. If epochs diverge but there is no
    Order, align to current epoch and still unreserve (silent delete would leak a live B2B hold).
    """
    now = _utc_naive()
    rows = list(db.scalars(select(PendingReserveRelease)).all())
    released: list[str] = []
    for row in rows:
        order_id = row.order_id
        try:
            due = _utc_naive(row.release_after) if row.release_after is not None else now
            if due > now:
                continue
            if row.state == PendingReserveRelease.STATE_RELEASING:
                # Prior crash mid-release — finish unreserve with stored snapshot.
                items = json.loads(row.items_json or "[]")
                attempts = int(row.attempts or 0)
                claimed_epoch = int(row.epoch or 0)
            else:
                items = json.loads(row.items_json or "[]")
                attempts = int(row.attempts or 0)
                claimed_epoch = int(row.epoch or 0)
                claimed = db.execute(
                    update(PendingReserveRelease)
                    .where(
                        PendingReserveRelease.order_id == order_id,
                        PendingReserveRelease.epoch == claimed_epoch,
                        PendingReserveRelease.state == PendingReserveRelease.STATE_HELD,
                    )
                    .values(state=PendingReserveRelease.STATE_RELEASING)
                    .execution_options(synchronize_session=False)
                )
                db.commit()
                if claimed.rowcount != 1:
                    continue

            order = db.get(Order, order_id)
            if order is not None:
                # PAID (or any) order owns the live hold — drop stale pending, never unreserve.
                _clear_pending_reserve(db, order_id)
                continue

            current_epoch = _reserve_epoch(db, order_id)
            requeue_epoch = current_epoch if current_epoch != claimed_epoch else claimed_epoch
            reserve_items = _reserve_items_from_snapshot(items) if items and "unit_price" in (items[0] or {}) else items

            try:
                # Fence the reserve key of the tracked epoch first: a reserve that timed out on our
                # side may complete in B2B later; after the fence it can only replay.
                _unreserve_fenced(db, b2b, order_id, [claimed_epoch, current_epoch], reserve_items)
            except HTTPException:
                existing = db.get(PendingReserveRelease, order_id)
                if existing is not None and int(existing.epoch or 0) > requeue_epoch:
                    continue
                if existing is None:
                    db.add(
                        PendingReserveRelease(
                            order_id=order_id,
                            items_json=json.dumps(items),
                            epoch=requeue_epoch,
                            state=PendingReserveRelease.STATE_HELD,
                            attempts=attempts + 1,
                            release_after=now + timedelta(seconds=_cancel_backoff_seconds(attempts + 1)),
                            created_at=now,
                        )
                    )
                else:
                    existing.items_json = json.dumps(items)
                    existing.epoch = requeue_epoch
                    existing.state = PendingReserveRelease.STATE_HELD
                    existing.attempts = attempts + 1
                    existing.release_after = now + timedelta(seconds=_cancel_backoff_seconds(attempts + 1))
                db.commit()
                continue
            # Confirmed unreserve (or idempotent empty hold) — bump epoch, drop OUR (RELEASING) row.
            _clear_pending_reserve(db, order_id, state=PendingReserveRelease.STATE_RELEASING)
            try:
                _bump_reserve_epoch(db, order_id, sync_pending=True, from_epoch=claimed_epoch)
            except Exception:
                logger.error("could not bump reserve epoch after dangling release %s", order_id)
            released.append(order_id)
        except Exception:
            logger.exception("dangling reserve release skipped for order %s", order_id)
            try:
                db.rollback()
            except Exception:
                pass
    return released


# Buyer-facing cancel: CANCEL_PENDING is in-progress — buyer re-request is refused (worker retries unreserve).
BUYER_CANCELLABLE = {"CREATED", "PAID", "ASSEMBLING", "DELIVERING"}
# Back-compat alias for older imports/tests.
CANCELLABLE = BUYER_CANCELLABLE | {"CANCEL_PENDING"}


def _load_order_for_cancel(db: Session, order_id: str) -> Order | None:
    return db.scalar(
        select(Order)
        .where(Order.id == order_id)
        .options(
            selectinload(Order.items),
            selectinload(Order.address),
            selectinload(Order.payment_method),
        )
    )


def _cancel_backoff_seconds(attempts: int) -> float:
    """Exponential backoff with capped exponent to avoid overflow on huge attempt counts."""
    from app.config import settings

    base = max(float(settings.cancel_retry_base_seconds), 0.1)
    cap = max(float(settings.cancel_retry_max_seconds), base)
    exp = min(max(attempts - 1, 0), 30)
    return min(cap, base * (2 ** exp))


def _claim_cancel_pending(db: Session, order_id: str) -> Order | None:
    """Atomic claim: only one worker processes a CANCEL_PENDING order until next_retry_at."""
    now = datetime.now(timezone.utc)
    order = _load_order_for_cancel(db, order_id)
    if order is None or order.status != "CANCEL_PENDING":
        return None
    due = order.cancel_next_retry_at
    if due is not None:
        if due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        if due > now:
            return None
    attempts = int(order.cancel_attempts or 0) + 1
    next_at = now + timedelta(seconds=_cancel_backoff_seconds(attempts))
    claimed = db.execute(
        update(Order)
        .where(
            Order.id == order_id,
            Order.status == "CANCEL_PENDING",
            (Order.cancel_next_retry_at.is_(None)) | (Order.cancel_next_retry_at <= now),
        )
        .values(cancel_attempts=attempts, cancel_next_retry_at=next_at, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        return None
    db.commit()
    return _load_order_for_cancel(db, order_id)


def retry_cancel_unreserve(db: Session, b2b: B2BClient, order_id: str, *, claim: bool = False) -> dict:
    """Internal/worker path: finish a CANCEL_PENDING cancel by calling B2B unreserve again.

    Buyer ``POST .../cancel`` must not do this — while cancel is in progress the buyer gets 409
    with ``current_status: CANCEL_PENDING``. Warehouse retry stays service-side (OpenAPI worker).
    Batch worker passes ``claim=True`` for atomic lease; explicit single-order retry does not.
    """
    order = _claim_cancel_pending(db, order_id) if claim else _load_order_for_cancel(db, order_id)
    if order is None:
        raise _err(404, "NOT_FOUND", "Order not found")
    if order.status != "CANCEL_PENDING":
        raise _err(
            409,
            "CANCEL_NOT_ALLOWED",
            "Can't retry unreserve in this state",
            details={"current_status": order.status},
        )
    items = [{"sku_id": i.sku_id, "quantity": i.quantity} for i in order.items]
    try:
        b2b.unreserve(order_id=order.id, items=items)
    except HTTPException as exc:
        logger.error(
            "worker unreserve failed for order %s → stays CANCEL_PENDING: %s",
            order.id,
            getattr(exc, "detail", exc),
        )
        db.commit()
        return serialize_order(_load_order_for_cancel(db, order_id))  # type: ignore[arg-type]
    finalized = db.execute(
        update(Order)
        .where(Order.id == order_id, Order.status == "CANCEL_PENDING")
        .values(
            status="CANCELLED",
            updated_at=datetime.now(timezone.utc),
            cancel_next_retry_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    if finalized.rowcount == 1:
        db.refresh(order)
        append_status_history(order, "CANCELLED", reason=order.cancel_reason)
        db.commit()
    else:
        db.rollback()
    return serialize_order(_load_order_for_cancel(db, order_id))  # type: ignore[arg-type]


def process_pending_cancel_retries(db: Session, b2b: B2BClient) -> list[str]:
    """Retry unreserve for due CANCEL_PENDING orders (background / internal worker).

    Completes cancel when B2B recovers **without** a new buyer request. One order's failure
    must not abort the rest of the batch.
    """
    now = datetime.now(timezone.utc)
    pending_ids = list(
        db.scalars(
            select(Order.id)
            .where(
                Order.status == "CANCEL_PENDING",
                (Order.cancel_next_retry_at.is_(None)) | (Order.cancel_next_retry_at <= now),
            )
            .order_by(Order.updated_at)
        ).all()
    )
    cancelled: list[str] = []
    for order_id in pending_ids:
        try:
            result = retry_cancel_unreserve(db, b2b, order_id, claim=True)
            if result.get("status") == "CANCELLED":
                cancelled.append(order_id)
        except Exception:
            logger.exception("cancel retry skipped for order %s", order_id)
            try:
                db.rollback()
            except Exception:
                pass
    return cancelled


def cancel_order(
    db: Session,
    b2b: B2BClient,
    buyer_id: str,
    order_id: str,
    *,
    reason: str | None = None,
    restore_cart: bool = False,
) -> dict:
    order = _load_order_for_cancel(db, order_id)
    if not order or order.buyer_id != buyer_id:
        raise _err(404, "NOT_FOUND", "Order not found")
    # In-progress cancel: refuse with current status (do not finish unreserve on buyer retry).
    if order.status not in BUYER_CANCELLABLE:
        raise _err(
            409,
            "CANCEL_NOT_ALLOWED",
            "Can't cancel order in this state",
            details={"current_status": order.status},
        )

    from app.config import settings

    items = [{"sku_id": i.sku_id, "quantity": i.quantity} for i in order.items]
    now = datetime.now(timezone.utc)
    # Cover the in-flight buyer unreserve so the worker does not double-unreserve.
    lease_until = now + timedelta(seconds=float(settings.b2b_timeout_seconds) + 1.0)
    claimed = db.execute(
        update(Order)
        .where(
            Order.id == order_id,
            Order.buyer_id == buyer_id,
            Order.status.in_(tuple(BUYER_CANCELLABLE)),
        )
        .values(
            status="CANCEL_PENDING",
            cancel_reason=reason,
            updated_at=now,
            cancel_attempts=0,
            cancel_next_retry_at=lease_until,
        )
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        fresh = _load_order_for_cancel(db, order_id)
        if fresh is None or fresh.buyer_id != buyer_id:
            raise _err(404, "NOT_FOUND", "Order not found")
        raise _err(
            409,
            "CANCEL_NOT_ALLOWED",
            "Can't cancel order in this state",
            details={"current_status": fresh.status},
        )
    db.refresh(order)
    append_status_history(order, "CANCEL_PENDING", reason=reason)
    db.commit()
    try:
        b2b.unreserve(order_id=order.id, items=items)
        outcome = "CANCELLED"
    except HTTPException as exc:
        logger.error(
            "unreserve failed for order %s → CANCEL_PENDING: %s",
            order.id,
            getattr(exc, "detail", exc),
        )
        outcome = "CANCEL_PENDING"
        # Allow worker to pick up immediately after buyer-side failure.
        order.cancel_next_retry_at = datetime.now(timezone.utc)
        db.commit()
    if outcome == "CANCELLED":
        finalized = db.execute(
            update(Order)
            .where(Order.id == order_id, Order.status == "CANCEL_PENDING")
            .values(
                status="CANCELLED",
                updated_at=datetime.now(timezone.utc),
                cancel_next_retry_at=None,
                cancel_reason=reason if reason is not None else order.cancel_reason,
            )
            .execution_options(synchronize_session=False)
        )
        if finalized.rowcount == 1:
            db.refresh(order)
            append_status_history(order, "CANCELLED", reason=order.cancel_reason)
        else:
            db.refresh(order)
    if restore_cart and order.status == "CANCELLED":
        for item in order.items:
            existing = db.scalar(
                select(CartItem).where(CartItem.user_id == buyer_id, CartItem.sku_id == item.sku_id)
            )
            if existing:
                existing.quantity += item.quantity
            else:
                db.add(
                    CartItem(
                        user_id=buyer_id,
                        sku_id=item.sku_id,
                        quantity=item.quantity,
                        unit_price_at_add=item.unit_price,
                    )
                )
    db.commit()
    return serialize_order(_load_order_for_cancel(db, order_id))  # type: ignore[arg-type]


def list_orders(db: Session, buyer_id: str, *, limit: int, offset: int, status: str | None) -> dict:
    q = (
        select(Order)
        .where(Order.buyer_id == buyer_id)
        .options(
            selectinload(Order.items),
            selectinload(Order.address),
            selectinload(Order.payment_method),
        )
        .order_by(Order.created_at.desc())
    )
    if status:
        q = q.where(Order.status == status)
    orders = list(db.scalars(q).all())
    total = len(orders)
    page = orders[offset : offset + limit]
    return {
        "items": [serialize_order(o) for o in page],
        "total_count": total,
        "limit": limit,
        "offset": offset,
    }


def get_order(db: Session, buyer_id: str, order_id: str) -> dict:
    order = db.scalar(
        select(Order)
        .where(Order.id == order_id)
        .options(
            selectinload(Order.items),
            selectinload(Order.address),
            selectinload(Order.payment_method),
        )
    )
    if not order or order.buyer_id != buyer_id:
        raise _err(404, "NOT_FOUND", "Order not found")
    return serialize_order(order)


SUPPORTED_B2B_EVENTS = {
    "PRODUCT_BLOCKED",
    "PRODUCT_HARD_BLOCKED",
    "PRODUCT_DELETED",
    "SKU_OUT_OF_STOCK",
    "SKU_BACK_IN_STOCK",
    "PRICE_CHANGED",
}


def _clear_cart_lines_for_product(db: Session, product_id: str) -> int:
    sku_ids = list(db.scalars(select(SKU.id).where(SKU.product_id == product_id)).all())
    if not sku_ids:
        return 0
    items = db.scalars(select(CartItem).where(CartItem.sku_id.in_(sku_ids))).all()
    for item in items:
        db.delete(item)
    return len(items)


def _clear_cart_lines_for_sku(db: Session, sku_id: str) -> int:
    items = db.scalars(select(CartItem).where(CartItem.sku_id == sku_id)).all()
    for item in items:
        db.delete(item)
    return len(items)


def handle_b2b_event(db: Session, payload: dict[str, Any]) -> dict:
    """Accept B2BEvent from B2B outbox (b2c/openapi.yaml POST /api/v1/b2b/events).

    Idempotent by ``idempotency_key``. Duplicates return 409 so the B2B outbox can mark delivery done.
    """
    event_type = str(payload.get("event_type") or "").strip().upper()
    idempotency_key = str(payload.get("idempotency_key") or "").strip()
    event_payload = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    if not event_type or event_type not in SUPPORTED_B2B_EVENTS:
        raise _err(400, "INVALID_REQUEST", "Unsupported or missing event_type")
    if not idempotency_key:
        raise _err(400, "INVALID_REQUEST", "idempotency_key is required")
    occurred_raw = payload.get("occurred_at")
    if not occurred_raw:
        raise _err(400, "INVALID_REQUEST", "occurred_at is required")
    # Same full RFC 3339 grammar as B2B/Moderation (app.timeutil): ASCII digits, leap second.
    from app.timeutil import parse_rfc3339

    try:
        parse_rfc3339(occurred_raw, field_name="occurred_at")
    except ValueError as exc:
        raise _err(400, "INVALID_REQUEST", str(exc)) from exc

    product_id = event_payload.get("product_id")
    sku_id = event_payload.get("sku_id")
    product_id_str = str(product_id) if product_id else None
    sku_id_str = str(sku_id) if sku_id else None
    available_qty: int | None = None
    new_price: int | None = None
    old_price: int | None = None

    if event_type in {"PRODUCT_BLOCKED", "PRODUCT_HARD_BLOCKED", "PRODUCT_DELETED"}:
        if not product_id_str:
            raise _err(400, "INVALID_REQUEST", "payload.product_id is required")
    elif event_type == "SKU_OUT_OF_STOCK":
        if not sku_id_str or not product_id_str:
            raise _err(400, "INVALID_REQUEST", "payload.sku_id and payload.product_id are required")
        try:
            available_qty = max(int(event_payload.get("available_quantity", 0)), 0)
        except (TypeError, ValueError) as exc:
            raise _err(400, "INVALID_REQUEST", "payload.available_quantity must be an integer") from exc
    elif event_type == "SKU_BACK_IN_STOCK":
        if not sku_id_str:
            raise _err(400, "INVALID_REQUEST", "payload.sku_id is required")
        try:
            available_qty = max(int(event_payload.get("available_quantity", 0)), 0)
        except (TypeError, ValueError) as exc:
            raise _err(400, "INVALID_REQUEST", "payload.available_quantity must be an integer") from exc
    elif event_type == "PRICE_CHANGED":
        if not sku_id_str:
            raise _err(400, "INVALID_REQUEST", "payload.sku_id is required")
        if event_payload.get("new_price") is None:
            raise _err(400, "INVALID_REQUEST", "payload.new_price is required")
        try:
            new_price = int(event_payload["new_price"])
            if event_payload.get("old_price") is not None:
                old_price = int(event_payload["old_price"])
        except (TypeError, ValueError) as exc:
            raise _err(400, "INVALID_REQUEST", "payload prices must be integers") from exc

    existing = db.scalar(
        select(IncomingB2BEvent).where(IncomingB2BEvent.idempotency_key == idempotency_key)
    )
    if existing is not None:
        raise _err(409, "DUPLICATE_EVENT", "idempotency_key already used")

    db.add(
        IncomingB2BEvent(
            idempotency_key=idempotency_key,
            event_type=event_type,
            product_id=product_id_str,
            sku_id=sku_id_str,
            payload_text=json.dumps(payload),
        )
    )

    if event_type in {"PRODUCT_BLOCKED", "PRODUCT_HARD_BLOCKED"}:
        product = db.get(Product, product_id_str)
        if product is not None:
            product.status = "HARD_BLOCKED" if event_type == "PRODUCT_HARD_BLOCKED" else "BLOCKED"
        # Canon: soft/hard block removes in-stock cart lines even when the local product row is missing.
        _clear_cart_lines_for_product(db, product_id_str)
    elif event_type == "PRODUCT_DELETED":
        product = db.get(Product, product_id_str)
        if product is not None:
            product.deleted = True
        _clear_cart_lines_for_product(db, product_id_str)
    elif event_type == "SKU_OUT_OF_STOCK":
        # Keep cart lines: buyer still sees «Нет в наличии» (OUT_OF_STOCK); qty change → 409.
        sku = db.get(SKU, sku_id_str)
        if sku is not None:
            sku.active_quantity = available_qty or 0
    elif event_type == "SKU_BACK_IN_STOCK":
        sku = db.get(SKU, sku_id_str)
        if sku is not None and available_qty and available_qty > 0:
            sku.active_quantity = available_qty
    elif event_type == "PRICE_CHANGED":
        sku = db.get(SKU, sku_id_str)
        if sku is not None and new_price is not None:
            if old_price is not None:
                sku.old_price = old_price
            sku.price = new_price

    try:
        db.commit()
    except IntegrityError:
        # Concurrent duplicate delivery raced past the pre-insert lookup.
        db.rollback()
        still = db.scalar(
            select(IncomingB2BEvent).where(IncomingB2BEvent.idempotency_key == idempotency_key)
        )
        if still is not None:
            raise _err(409, "DUPLICATE_EVENT", "idempotency_key already used")
        # No row after rollback — do not ack as delivered (would drop the event).
        raise _err(500, "EVENT_APPLY_FAILED", "Could not persist B2B event")
    return {"status": "accepted"}
