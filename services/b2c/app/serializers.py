from __future__ import annotations

import json
from datetime import datetime, timezone

from app.models import Address, Order, PaymentMethod


# Seller-internal fields that must never appear on B2C product/SKU payloads.
FORBIDDEN_BUYER_SKU_FIELDS = frozenset({"cost_price", "reserved_quantity", "stock_quantity"})


def serialize_address(address: Address) -> dict:
    """Optional fields that are not set are omitted: the published schema has no nullable address fields."""
    data = {
        "id": address.id,
        "country": address.country,
        "region": address.region,
        "city": address.city,
        "street": address.street,
        "building": address.building,
        "apartment": address.apartment,
        "postal_code": address.postal_code,
        "recipient_name": address.recipient_name,
        "recipient_phone": address.recipient_phone,
        "is_default": address.is_default,
        "comment": address.comment,
        "created_at": address.created_at,
    }
    return {key: value for key, value in data.items() if value is not None}


def serialize_payment_method(method: PaymentMethod) -> dict:
    return {
        "id": method.id,
        "type": method.type,
        "card_last4": method.card_last4,
        "card_brand": method.card_brand,
        "is_default": method.is_default,
        "created_at": method.created_at,
    }


def serialize_order(order: Order) -> dict:
    """OrderResponse: omit optional fields when unset (do not emit JSON nulls)."""
    history = json.loads(order.status_history_json or "[]")
    items = []
    for item in order.items:
        line = {
            "sku_id": item.sku_id,
            "product_id": item.product_id,
            "name": item.name,
            "product_title": item.product_title or item.name,
            "sku_name": item.sku_name or "",
            "sku_code": item.sku_code,
            "quantity": item.quantity,
            "unit_price": item.unit_price,
            "line_total": item.line_total,
            "image_url": item.image_url,
        }
        items.append({k: v for k, v in line.items() if v is not None})
    data = {
        "id": order.id,
        "number": order.number or None,
        "buyer_id": order.buyer_id,
        "status": order.status,
        "status_history": history,
        "items": items,
        "subtotal": order.subtotal,
        "delivery_cost": order.delivery_cost,
        "total": order.total,
        "address": serialize_address(order.address) if order.address else {
            "id": order.address_id or order.id,
            "country": "RU",
            "city": "",
            "street": "",
            "building": "",
        },
        "payment_method": serialize_payment_method(order.payment_method) if order.payment_method else None,
        "comment": order.comment,
        "cancel_reason": order.cancel_reason,
        "created_at": order.created_at,
        "paid_at": order.paid_at,
        "delivered_at": order.delivered_at,
    }
    return {key: value for key, value in data.items() if value is not None}


def append_status_history(order: Order, status: str, reason: str | None = None) -> None:
    history = json.loads(order.status_history_json or "[]")
    history.append(
        {
            "status": status,
            "changed_at": datetime.now(timezone.utc).isoformat(),
            "reason": reason,
        }
    )
    order.status_history_json = json.dumps(history)
