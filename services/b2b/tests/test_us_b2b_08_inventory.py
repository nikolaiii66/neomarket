import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app import services
from app.config import settings
from app.models import IdempotencyRecord, OutboxEvent, ReservationLot
from tests.helpers import create_product, create_sku, moderate_product


def _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5):
    product = create_product(client, auth_headers, category_id)
    sku = create_sku(client, auth_headers, product["id"], stock=stock)
    moderate_product(client, moderation_headers, product["id"], "MODERATED")
    return sku


RESERVE = "/api/v1/inventory/reserve"
UNRESERVE = "/api/v1/inventory/unreserve"
B2C_URL = "http://b2c.test"


def _reserve(client, headers, items, *, order_id=None, key=None):
    return client.post(
        RESERVE,
        headers=headers,
        json={
            "idempotency_key": key or str(uuid4()),
            "order_id": order_id or str(uuid4()),
            "items": [{"sku_id": sku_id, "quantity": qty} for sku_id, qty in items],
        },
    )


class _B2CCalls:
    """Live view over the recorded outbound POSTs that went to B2C."""

    def __init__(self, recorded):
        self._recorded = recorded

    def _calls(self):
        return [c for c in self._recorded if c["url"].startswith(B2C_URL)]

    def __len__(self):
        return len(self._calls())

    def __getitem__(self, index):
        return self._calls()[index]


@pytest.fixture()
def b2c_calls(monkeypatch, moderation_calls):
    monkeypatch.setattr(settings, "b2c_base_url", B2C_URL)
    monkeypatch.setattr(settings, "b2c_service_key", "test-b2c-key")
    return _B2CCalls(moderation_calls)


def _sku_state(client, auth_headers, product_id, sku_id):
    product = client.get(f"/api/v1/products/{product_id}", headers=auth_headers).json()
    sku = next(s for s in product["skus"] if s["id"] == sku_id)
    active = sku["stock_quantity"] - sku["reserved_quantity"]
    return sku["stock_quantity"], sku["reserved_quantity"], active


def test_reserve_all_skus_succeeds(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    response = client.post(
        "/api/v1/inventory/reserve",
        headers=b2c_headers,
        json={
            "idempotency_key": str(uuid4()),
            "order_id": order_id,
            "items": [{"sku_id": sku["id"], "quantity": 2}],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["order_id"] == order_id
    assert body["status"] == "RESERVED"
    assert datetime.fromisoformat(body["reserved_at"]).tzinfo is not None
    stock, reserved, active = _sku_state(client, auth_headers, sku["product_id"], sku["id"])
    assert stock == 5
    assert reserved == 2
    assert active == 3  # active_quantity decreased


def test_partial_insufficient_stock_returns_409_all_rollback(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    sku_ok = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    sku_short = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=1)
    response = client.post(
        "/api/v1/inventory/reserve",
        headers=b2c_headers,
        json={
            "idempotency_key": str(uuid4()),
            "order_id": str(uuid4()),
            "items": [
                {"sku_id": sku_ok["id"], "quantity": 2},
                {"sku_id": sku_short["id"], "quantity": 5},
            ],
        },
    )
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "INSUFFICIENT_STOCK"
    assert body["details"]["skus"] == [
        {"sku_id": sku_short["id"], "reason": "INSUFFICIENT_STOCK", "requested": 5, "available": 1}
    ]
    _, reserved_ok, _ = _sku_state(client, auth_headers, sku_ok["product_id"], sku_ok["id"])
    _, reserved_short, _ = _sku_state(
        client, auth_headers, sku_short["product_id"], sku_short["id"]
    )
    assert reserved_ok == 0
    assert reserved_short == 0


def test_idempotent_reserve_returns_200_without_double_deduction(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    key = str(uuid4())
    order_id = str(uuid4())
    body = {
        "idempotency_key": key,
        "order_id": order_id,
        "items": [{"sku_id": sku["id"], "quantity": 2}],
    }
    first = client.post("/api/v1/inventory/reserve", headers=b2c_headers, json=body)
    second = client.post("/api/v1/inventory/reserve", headers=b2c_headers, json=body)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json() == second.json()  # stored result incl. reserved_at
    _, reserved, active = _sku_state(client, auth_headers, sku["product_id"], sku["id"])
    assert reserved == 2
    assert active == 3


def test_sku_out_of_stock_event_emitted(
    client, auth_headers, category_id, moderation_headers, b2c_headers, db_session
):
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=2)
    before = len(db_session.scalars(select(OutboxEvent)).all())
    response = client.post(
        "/api/v1/inventory/reserve",
        headers=b2c_headers,
        json={
            "idempotency_key": str(uuid4()),
            "order_id": str(uuid4()),
            "items": [{"sku_id": sku["id"], "quantity": 2}],
        },
    )
    assert response.status_code == 200
    _, reserved, active = _sku_state(client, auth_headers, sku["product_id"], sku["id"])
    assert reserved == 2
    assert active == 0
    db_session.expire_all()
    events = db_session.scalars(select(OutboxEvent)).all()
    assert len(events) == before + 1
    event = json.loads(events[-1].payload_json)
    assert event["event_type"] == "SKU_OUT_OF_STOCK"
    UUID(event["idempotency_key"])
    assert event["payload"] == {
        "sku_id": sku["id"],
        "product_id": sku["product_id"],
        "available_quantity": 0,
    }


def test_unreserve_restores_quantities(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    assert (
        client.post(
            "/api/v1/inventory/reserve",
            headers=b2c_headers,
            json={
                "idempotency_key": str(uuid4()),
                "order_id": order_id,
                "items": [{"sku_id": sku["id"], "quantity": 2}],
            },
        ).status_code
        == 200
    )
    response = client.post(
        "/api/v1/inventory/unreserve",
        headers=b2c_headers,
        json={"order_id": order_id, "items": [{"sku_id": sku["id"], "quantity": 2}]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["order_id"] == order_id
    assert body["status"] == "UNRESERVED"
    assert datetime.fromisoformat(body["processed_at"]).tzinfo is not None
    _, reserved, active = _sku_state(client, auth_headers, sku["product_id"], sku["id"])
    assert reserved == 0
    assert active == 5


def test_reserve_missing_service_key_returns_401(client):
    response = client.post(
        "/api/v1/inventory/reserve",
        json={
            "idempotency_key": str(uuid4()),
            "order_id": str(uuid4()),
            "items": [{"sku_id": str(uuid4()), "quantity": 1}],
        },
    )
    assert response.status_code == 401


def test_reserve_sums_duplicate_sku_quantities(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=3)
    response = _reserve(client, b2c_headers, [(sku["id"], 2), (sku["id"], 2)])
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "INSUFFICIENT_STOCK"
    assert body["details"]["skus"] == [
        {"sku_id": sku["id"], "reason": "INSUFFICIENT_STOCK", "requested": 4, "available": 3}
    ]
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (3, 0, 3)

    # the same duplicates that fit are applied as one summed reservation
    ok = _reserve(client, b2c_headers, [(sku["id"], 1), (sku["id"], 2)])
    assert ok.status_code == 200
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (3, 3, 0)


@pytest.mark.parametrize("hard_block", [False, True])
def test_reserve_blocked_product_returns_409_even_with_stock(
    client, auth_headers, category_id, moderation_headers, b2c_headers, hard_block
):
    blocked = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=10)
    moderate_product(client, moderation_headers, blocked["product_id"], "BLOCKED", hard_block=hard_block)
    response = _reserve(client, b2c_headers, [(blocked["id"], 1)])
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "PRODUCT_BLOCKED"
    assert body["details"]["skus"] == [
        {"sku_id": blocked["id"], "reason": "PRODUCT_BLOCKED", "requested": 1, "available": 10}
    ]
    assert _sku_state(client, auth_headers, blocked["product_id"], blocked["id"]) == (10, 0, 10)


def test_reserve_conflict_lists_all_problem_skus_and_reserves_nothing(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    fine = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    short = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=1)
    blocked = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    moderate_product(client, moderation_headers, blocked["product_id"], "BLOCKED")

    response = _reserve(client, b2c_headers, [(fine["id"], 1), (short["id"], 2), (blocked["id"], 1)])
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "RESERVE_CONFLICT"
    by_sku = {p["sku_id"]: p for p in body["details"]["skus"]}
    assert set(by_sku) == {short["id"], blocked["id"]}
    assert by_sku[short["id"]]["reason"] == "INSUFFICIENT_STOCK"
    assert by_sku[blocked["id"]]["reason"] == "PRODUCT_BLOCKED"
    for sku in (fine, short, blocked):
        assert _sku_state(client, auth_headers, sku["product_id"], sku["id"])[1] == 0


def test_reserve_unknown_sku_returns_404(client, b2c_headers):
    response = _reserve(client, b2c_headers, [(str(uuid4()), 1)])
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"


def test_unreserve_conflict_lists_problem_skus(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    assert _reserve(client, b2c_headers, [(sku["id"], 2)], order_id=order_id).status_code == 200
    # duplicates are summed: 2 + 1 > 2 reserved
    response = client.post(
        UNRESERVE,
        headers=b2c_headers,
        json={
            "order_id": order_id,
            "items": [{"sku_id": sku["id"], "quantity": 2}, {"sku_id": sku["id"], "quantity": 1}],
        },
    )
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "unreserve_conflict"
    assert body["details"]["skus"] == [
        {"sku_id": sku["id"], "reason": "RESERVATION_MISMATCH", "requested": 3, "available": 2}
    ]
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 2, 3)


def test_sku_out_of_stock_is_delivered_to_b2c(
    client, auth_headers, category_id, moderation_headers, b2c_headers, db_session, b2c_calls
):
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=2)
    assert _reserve(client, b2c_headers, [(sku["id"], 1)]).status_code == 200
    assert len(b2c_calls) == 0  # stock remains: no event

    assert _reserve(client, b2c_headers, [(sku["id"], 1)]).status_code == 200
    assert len(b2c_calls) == 1
    call = b2c_calls[0]
    assert call["url"] == f"{B2C_URL}/api/v1/b2b/events"
    assert call["headers"]["X-Service-Key"] == "test-b2c-key"
    body = call["json"]
    assert body["event_type"] == "SKU_OUT_OF_STOCK"
    UUID(body["idempotency_key"])
    assert datetime.fromisoformat(body["occurred_at"]).tzinfo is not None
    assert body["payload"] == {
        "sku_id": sku["id"],
        "product_id": sku["product_id"],
        "available_quantity": 0,
    }
    row = next(
        e for e in db_session.scalars(select(OutboxEvent)).all()
        if json.loads(e.payload_json)["event_type"] == "SKU_OUT_OF_STOCK"
    )
    assert row.delivered_at is not None


def test_sku_out_of_stock_delivery_retries_with_same_idempotency_key(
    client, auth_headers, category_id, moderation_headers, b2c_headers, db_session, monkeypatch
):
    monkeypatch.setattr(settings, "b2c_base_url", B2C_URL)
    sent = []
    statuses = iter([503, 202])

    def flaky_post(url, json=None, headers=None, timeout=None):
        if url.startswith(B2C_URL):
            sent.append(json)
            return httpx.Response(next(statuses))
        return httpx.Response(202)

    monkeypatch.setattr(httpx, "post", flaky_post)
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=1)
    # the reserve itself succeeds even though delivery fails
    assert _reserve(client, b2c_headers, [(sku["id"], 1)]).status_code == 200
    from app.outbox import dispatch_pending_b2c_events

    assert dispatch_pending_b2c_events(db_session) == 1
    assert len(sent) == 2
    assert sent[0]["idempotency_key"] == sent[1]["idempotency_key"]


def test_pending_b2c_event_delivers_after_outage_without_new_b2b_traffic(
    client, auth_headers, category_id, moderation_headers, b2c_headers, db_session, monkeypatch
):
    """Temporary B2C outage: outbox relay delivers SKU_OUT_OF_STOCK without another reserve/write."""
    from app.outbox import outbox_relay_running, relay_pending_outbox

    assert outbox_relay_running()

    monkeypatch.setattr(settings, "b2c_base_url", B2C_URL)
    monkeypatch.setattr(settings, "b2c_service_key", "test-b2c-key")
    sent = []
    down = True

    def flaky_post(url, json=None, headers=None, timeout=None):
        if url.startswith(B2C_URL):
            if down:
                return httpx.Response(503)
            sent.append({"url": url, "json": json, "headers": headers})
            return httpx.Response(202, json={"status": "accepted"})
        return httpx.Response(202)

    monkeypatch.setattr(httpx, "post", flaky_post)
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=1)
    assert _reserve(client, b2c_headers, [(sku["id"], 1)]).status_code == 200

    row = next(
        e
        for e in db_session.scalars(select(OutboxEvent)).all()
        if json.loads(e.payload_json)["event_type"] == "SKU_OUT_OF_STOCK"
    )
    assert row.delivered_at is None
    assert sent == []  # never reached B2C while down

    down = False  # B2C recovered — no new reserve; only the relay tick
    assert relay_pending_outbox(db_session) == 1
    db_session.expire_all()
    assert row.delivered_at is not None or db_session.get(OutboxEvent, row.id).delivered_at is not None
    assert len(sent) == 1
    assert sent[0]["json"]["event_type"] == "SKU_OUT_OF_STOCK"
    assert sent[0]["headers"]["X-Service-Key"] == "test-b2c-key"


def test_reserve_zero_stock_returns_409_out_of_stock(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """available==0 is OUT_OF_STOCK; available>0 but short is INSUFFICIENT_STOCK (separate reasons)."""
    empty = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=0)
    short = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=2)

    zero = _reserve(client, b2c_headers, [(empty["id"], 1)])
    assert zero.status_code == 409
    assert zero.json()["code"] == "OUT_OF_STOCK"
    assert zero.json()["details"]["skus"] == [
        {"sku_id": empty["id"], "reason": "OUT_OF_STOCK", "requested": 1, "available": 0}
    ]

    # Exhaust remaining units so a later reserve also sees available=0
    assert _reserve(client, b2c_headers, [(short["id"], 2)]).status_code == 200
    exhausted = _reserve(client, b2c_headers, [(short["id"], 1)])
    assert exhausted.status_code == 409
    assert exhausted.json()["code"] == "OUT_OF_STOCK"
    assert exhausted.json()["details"]["skus"] == [
        {"sku_id": short["id"], "reason": "OUT_OF_STOCK", "requested": 1, "available": 0}
    ]

    # Positive shortfall stays INSUFFICIENT_STOCK
    partial = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=1)
    insufficient = _reserve(client, b2c_headers, [(partial["id"], 3)])
    assert insufficient.status_code == 409
    assert insufficient.json()["code"] == "INSUFFICIENT_STOCK"
    assert insufficient.json()["details"]["skus"] == [
        {"sku_id": partial["id"], "reason": "INSUFFICIENT_STOCK", "requested": 3, "available": 1}
    ]


def _age_key(db_session, key, hours=2):
    record = db_session.scalar(
        select(IdempotencyRecord).where(IdempotencyRecord.scope == "reserve", IdempotencyRecord.key == key)
    )
    record.created_at = datetime.now(timezone.utc) - timedelta(hours=hours)
    db_session.commit()


def test_reserve_idempotency_key_expires_after_ttl(
    client, auth_headers, category_id, moderation_headers, b2c_headers, db_session
):
    """A key that holds nothing expires after the TTL: the stored refusal is decided anew."""
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=1)
    other_order, key, order_id = str(uuid4()), str(uuid4()), str(uuid4())
    assert _reserve(client, b2c_headers, [(sku["id"], 1)], order_id=other_order).status_code == 200
    assert _reserve(client, b2c_headers, [(sku["id"], 1)], order_id=order_id, key=key).status_code == 409
    release = {"order_id": other_order, "items": [{"sku_id": sku["id"], "quantity": 1}]}
    assert client.post(UNRESERVE, headers=b2c_headers, json=release).status_code == 200
    # Within the TTL the refusal is replayed although the unit is free again.
    assert _reserve(client, b2c_headers, [(sku["id"], 1)], order_id=order_id, key=key).status_code == 409

    _age_key(db_session, key)
    assert _reserve(client, b2c_headers, [(sku["id"], 1)], order_id=order_id, key=key).status_code == 200
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (1, 1, 0)


def test_expired_reserve_key_with_live_hold_does_not_reserve_twice(
    client, auth_headers, category_id, moderation_headers, b2c_headers, db_session
):
    """The key is older than its TTL but its units are still held: a repeat is not a second hold."""
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    key, order_id = str(uuid4()), str(uuid4())
    first = _reserve(client, b2c_headers, [(sku["id"], 2)], order_id=order_id, key=key)
    assert first.status_code == 200
    _age_key(db_session, key)

    repeat = _reserve(client, b2c_headers, [(sku["id"], 2)], order_id=order_id, key=key)
    assert repeat.status_code == 200 and repeat.json() == first.json()
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 2, 3)

    # Released and expired: the old key never brings the hold back.
    release = {"order_id": order_id, "items": [{"sku_id": sku["id"], "quantity": 2}]}
    assert client.post(UNRESERVE, headers=b2c_headers, json=release).status_code == 200
    _age_key(db_session, key)
    late = _reserve(client, b2c_headers, [(sku["id"], 2)], order_id=order_id, key=key)
    assert late.status_code == 409 and late.json()["code"] == "RESERVE_RELEASED"
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 0, 5)


def test_reserve_same_key_different_payload_returns_409(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    key = str(uuid4())
    assert _reserve(client, b2c_headers, [(sku["id"], 1)], key=key).status_code == 200
    other = _reserve(client, b2c_headers, [(sku["id"], 2)], key=key)
    assert other.status_code == 409
    assert other.json()["code"] == "idempotency_conflict"


def test_reserve_unique_key_conflict_returns_stored_success(
    client, auth_headers, category_id, moderation_headers, b2c_headers, monkeypatch
):
    """A concurrent twin commits first: this request must roll back and return the stored 200, not an error."""
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    key, order_id = str(uuid4()), str(uuid4())
    winner = _reserve(client, b2c_headers, [(sku["id"], 2)], order_id=order_id, key=key)
    assert winner.status_code == 200

    real_find = services._find_idempotency
    calls = {"n": 0}

    def blind_first_lookup(db, scope, k):
        # Only the reserve-scope pre-check should be blinded; unreserve stale-ack lookups stay real.
        if scope == "reserve":
            calls["n"] += 1
            return None if calls["n"] == 1 else real_find(db, scope, k)
        return real_find(db, scope, k)

    monkeypatch.setattr(services, "_find_idempotency", blind_first_lookup)
    loser = _reserve(client, b2c_headers, [(sku["id"], 2)], order_id=order_id, key=key)
    assert loser.status_code == 200
    assert loser.json() == winner.json()
    assert calls["n"] == 2
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 2, 3)


def test_rereserve_after_unreserve_cancel_releases_live_hold(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """Stale unreserve ack must not leave a newer live reserve stuck (arbiter B2B-08)."""
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    items = [{"sku_id": sku["id"], "quantity": 2}]

    assert (
        client.post(
            RESERVE,
            headers=b2c_headers,
            json={"idempotency_key": str(uuid4()), "order_id": order_id, "items": items},
        ).status_code
        == 200
    )
    first_release = client.post(
        UNRESERVE, headers=b2c_headers, json={"order_id": order_id, "items": items}
    )
    assert first_release.status_code == 200
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 0, 5)

    # Replay / second attempt takes a fresh hold under a new reserve key, same order_id.
    assert (
        client.post(
            RESERVE,
            headers=b2c_headers,
            json={"idempotency_key": str(uuid4()), "order_id": order_id, "items": items},
        ).status_code
        == 200
    )
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 2, 3)

    # Cancel / second unreserve must free the live hold, not replay the stale ack.
    second_release = client.post(
        UNRESERVE, headers=b2c_headers, json={"order_id": order_id, "items": items}
    )
    assert second_release.status_code == 200
    assert second_release.json()["status"] == "UNRESERVED"
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 0, 5)

    # Exact replay of the second unreserve stays idempotent and does not double-credit stock.
    replay = client.post(UNRESERVE, headers=b2c_headers, json={"order_id": order_id, "items": items})
    assert replay.status_code == 200
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 0, 5)


def test_reserve_after_unreserve_same_key_returns_reserve_released(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """reserve(K) → unreserve → reserve(K) must be 409 RESERVE_RELEASED, stock unchanged."""
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    key = str(uuid4())
    items = [{"sku_id": sku["id"], "quantity": 2}]
    assert (
        client.post(
            RESERVE,
            headers=b2c_headers,
            json={"idempotency_key": key, "order_id": order_id, "items": items},
        ).status_code
        == 200
    )
    assert (
        client.post(
            UNRESERVE, headers=b2c_headers, json={"order_id": order_id, "items": items}
        ).status_code
        == 200
    )
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 0, 5)

    again = client.post(
        RESERVE,
        headers=b2c_headers,
        json={"idempotency_key": key, "order_id": order_id, "items": items},
    )
    assert again.status_code == 409
    assert again.json()["code"] == "RESERVE_RELEASED"
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 0, 5)


def test_partial_unreserve_replay_does_not_release_twice(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """Partial unreserve ack (same seq) replays 200 without freeing the remaining hold twice."""
    sku = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    assert _reserve(client, b2c_headers, [(sku["id"], 3)], order_id=order_id).status_code == 200

    partial = {"order_id": order_id, "items": [{"sku_id": sku["id"], "quantity": 1}]}
    first = client.post(UNRESERVE, headers=b2c_headers, json=partial)
    assert first.status_code == 200
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 2, 3)

    replay = client.post(UNRESERVE, headers=b2c_headers, json=partial)
    assert replay.status_code == 200
    assert replay.json() == first.json()
    # Remaining hold of 2 must still be there (no double release).
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 2, 3)

    # Different payload on same seq applies against live remainder.
    rest = client.post(
        UNRESERVE,
        headers=b2c_headers,
        json={"order_id": order_id, "items": [{"sku_id": sku["id"], "quantity": 2}]},
    )
    assert rest.status_code == 200
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 0, 5)

    # Partial then new reserve then unreserve (seq bump clears prior ack).
    assert _reserve(client, b2c_headers, [(sku["id"], 2)], order_id=order_id).status_code == 200
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 2, 3)
    again = client.post(
        UNRESERVE,
        headers=b2c_headers,
        json={"order_id": order_id, "items": [{"sku_id": sku["id"], "quantity": 2}]},
    )
    assert again.status_code == 200
    assert _sku_state(client, auth_headers, sku["product_id"], sku["id"]) == (5, 0, 5)


def test_partial_unreserve_replay_after_other_operation_does_not_release_twice(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """Repeat of partial unreserve A after another partial unreserve B of the same order is a replay."""
    a = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    b = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    assert _reserve(client, b2c_headers, [(a["id"], 3), (b["id"], 3)], order_id=order_id).status_code == 200

    req_a = {"order_id": order_id, "items": [{"sku_id": a["id"], "quantity": 1}]}
    req_b = {"order_id": order_id, "items": [{"sku_id": b["id"], "quantity": 1}]}
    first_a = client.post(UNRESERVE, headers=b2c_headers, json=req_a)
    assert first_a.status_code == 200
    assert client.post(UNRESERVE, headers=b2c_headers, json=req_b).status_code == 200
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 2, 3)
    assert _sku_state(client, auth_headers, b["product_id"], b["id"]) == (5, 2, 3)

    replay_a = client.post(UNRESERVE, headers=b2c_headers, json=req_a)
    assert replay_a.status_code == 200
    assert replay_a.json() == first_a.json()
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 2, 3)
    assert _sku_state(client, auth_headers, b["product_id"], b["id"]) == (5, 2, 3)


def test_partial_unreserve_replay_with_reordered_or_split_items_does_not_release_twice(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """Same request with items in another order (or one SKU split into lines) does not release again."""
    a = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    b = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    assert _reserve(client, b2c_headers, [(a["id"], 3), (b["id"], 3)], order_id=order_id).status_code == 200

    first = client.post(
        UNRESERVE,
        headers=b2c_headers,
        json={"order_id": order_id, "items": [{"sku_id": a["id"], "quantity": 2}, {"sku_id": b["id"], "quantity": 1}]},
    )
    assert first.status_code == 200
    reordered = client.post(
        UNRESERVE,
        headers=b2c_headers,
        json={"order_id": order_id, "items": [{"sku_id": b["id"], "quantity": 1}, {"sku_id": a["id"], "quantity": 2}]},
    )
    split = client.post(
        UNRESERVE,
        headers=b2c_headers,
        json={
            "order_id": order_id,
            "items": [
                {"sku_id": b["id"], "quantity": 1},
                {"sku_id": a["id"], "quantity": 1},
                {"sku_id": a["id"], "quantity": 1},
            ],
        },
    )
    assert reordered.status_code == 200 and split.status_code == 200
    assert reordered.json() == first.json() == split.json()
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 1, 4)
    assert _sku_state(client, auth_headers, b["product_id"], b["id"]) == (5, 2, 3)


def test_partial_unreserve_replay_after_reserve_of_other_skus_does_not_release_twice(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """Extra reserve of OTHER SKUs of the same order must not turn a replay of an applied unreserve into a new one."""
    a = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    b = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    assert _reserve(client, b2c_headers, [(a["id"], 3)], order_id=order_id).status_code == 200

    req_a = {"order_id": order_id, "items": [{"sku_id": a["id"], "quantity": 1}]}
    first = client.post(UNRESERVE, headers=b2c_headers, json=req_a)
    assert first.status_code == 200
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 2, 3)

    # Composition of the order's hold changes: another SKU is reserved for the same order.
    assert _reserve(client, b2c_headers, [(b["id"], 2)], order_id=order_id).status_code == 200
    assert _sku_state(client, auth_headers, b["product_id"], b["id"]) == (5, 2, 3)

    replay = client.post(UNRESERVE, headers=b2c_headers, json=req_a)
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 2, 3)
    assert _sku_state(client, auth_headers, b["product_id"], b["id"]) == (5, 2, 3)

    # A mixed replay is also unaffected by the other SKU's reserve.
    mixed = {"order_id": order_id, "items": [{"sku_id": a["id"], "quantity": 1}, {"sku_id": b["id"], "quantity": 1}]}
    m1 = client.post(UNRESERVE, headers=b2c_headers, json=mixed)
    assert m1.status_code == 200
    assert _reserve(client, b2c_headers, [(b["id"], 1)], order_id=order_id).status_code == 200
    # b's hold was re-reserved → the mixed request touching b is a NEW operation (new hold can be released) ...
    # ... but a plain replay of the a-only request still replays.
    assert client.post(UNRESERVE, headers=b2c_headers, json=req_a).json() == first.json()
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 1, 4)
    assert _sku_state(client, auth_headers, b["product_id"], b["id"]) == (5, 2, 3)


def test_unreserve_still_releases_hold_created_by_new_reserve_of_same_sku(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """After full release, a new reserve of the same SKU is a new hold; the next unreserve releases it."""
    a = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    b = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    assert _reserve(client, b2c_headers, [(a["id"], 2), (b["id"], 1)], order_id=order_id).status_code == 200
    req = {"order_id": order_id, "items": [{"sku_id": a["id"], "quantity": 2}]}
    assert client.post(UNRESERVE, headers=b2c_headers, json=req).status_code == 200
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 0, 5)
    assert _reserve(client, b2c_headers, [(a["id"], 2)], order_id=order_id).status_code == 200
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 2, 3)
    assert client.post(UNRESERVE, headers=b2c_headers, json=req).status_code == 200
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 0, 5)
    assert _sku_state(client, auth_headers, b["product_id"], b["id"]) == (5, 1, 4)


def test_two_sku_unreserve_replay_after_new_reserve_of_first_sku_keeps_second_hold(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """Unreserve A+B in one request, reserve again only A, replay the WHOLE A+B request.

    B's hold has not changed since the request was applied → B is a replay and must not be released
    again. A has a new hold (new reserve after the release) → only that new hold is released.
    """
    a = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    b = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    assert _reserve(client, b2c_headers, [(a["id"], 3), (b["id"], 3)], order_id=order_id).status_code == 200

    both = {"order_id": order_id, "items": [{"sku_id": a["id"], "quantity": 1}, {"sku_id": b["id"], "quantity": 1}]}
    first = client.post(UNRESERVE, headers=b2c_headers, json=both)
    assert first.status_code == 200
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 2, 3)
    assert _sku_state(client, auth_headers, b["product_id"], b["id"]) == (5, 2, 3)

    # New reserve of the FIRST position only.
    assert _reserve(client, b2c_headers, [(a["id"], 1)], order_id=order_id).status_code == 200
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 3, 2)

    replay = client.post(UNRESERVE, headers=b2c_headers, json=both)
    assert replay.status_code == 200
    assert _sku_state(client, auth_headers, b["product_id"], b["id"]) == (5, 2, 3)  # second position unchanged
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 2, 3)  # only the new hold of A

    # Further replays (also reordered) change nothing at all.
    reordered = {"order_id": order_id, "items": list(reversed(both["items"]))}
    for body in (both, reordered):
        assert client.post(UNRESERVE, headers=b2c_headers, json=body).status_code == 200
        assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 2, 3)
        assert _sku_state(client, auth_headers, b["product_id"], b["id"]) == (5, 2, 3)


def test_unreserve_idempotency_key_separates_identical_bodies(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """Releasing the remaining 2 of 4 after an earlier release of 2: a keyless body {A:2} is a replay of the
    earlier release, a body with its own idempotency_key is a new release; its replay changes nothing."""
    a = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    assert _reserve(client, b2c_headers, [(a["id"], 4)], order_id=order_id).status_code == 200
    half = {"order_id": order_id, "items": [{"sku_id": a["id"], "quantity": 2}]}
    assert client.post(UNRESERVE, headers=b2c_headers, json=half).status_code == 200
    assert client.post(UNRESERVE, headers=b2c_headers, json=half).status_code == 200  # keyless replay
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 2, 3)

    keyed = {**half, "idempotency_key": str(uuid4())}
    applied = client.post(UNRESERVE, headers=b2c_headers, json=keyed)
    assert applied.status_code == 200 and applied.json()["status"] == "UNRESERVED"
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 0, 5)
    replay = client.post(UNRESERVE, headers=b2c_headers, json=keyed)
    assert replay.status_code == 200 and replay.json() == applied.json()
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 0, 5)

    reused = client.post(
        UNRESERVE, headers=b2c_headers, json={**keyed, "items": [{"sku_id": a["id"], "quantity": 1}]}
    )
    assert reused.status_code == 409
    # A key never releases more than the order holds.
    over = {**half, "idempotency_key": str(uuid4())}
    assert _reserve(client, b2c_headers, [(a["id"], 1)], order_id=order_id).status_code == 200
    assert client.post(UNRESERVE, headers=b2c_headers, json=over).status_code == 409
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 1, 4)


def _holds(client, b2c_headers, order_id):
    response = client.get(f"/api/v1/inventory/orders/{order_id}/holds", headers=b2c_headers)
    assert response.status_code == 200, response.text
    assert response.json()["order_id"] == order_id
    return {
        h["reserve_idempotency_key"]: {i["sku_id"]: i["quantity"] for i in h["items"]}
        for h in response.json()["holds"]
    }


@pytest.mark.parametrize("released, added, left", [(2, 1, 1), (3, 1, 2), (3, 2, 2), (2, 2, 1), (1, 3, 5)])
def test_unreserve_replay_after_smaller_new_reserve_keeps_previous_remainder(
    client, auth_headers, category_id, moderation_headers, b2c_headers, released, added, left
):
    """Release part of a hold, reserve FEWER units than were released, repeat the old release.

    The repeat may only see the units reserved after it was applied. The units it left behind the first
    time stay held, whatever the new reserve's size. Further repeats change nothing.
    """
    held = {(2, 1): 3, (3, 1): 5, (3, 2): 5, (2, 2): 3, (1, 3): 4}[(released, added)]
    a = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=10)
    b = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=10)
    order_id = str(uuid4())
    assert _reserve(client, b2c_headers, [(a["id"], held), (b["id"], held)], order_id=order_id).status_code == 200
    old = {"order_id": order_id, "items": [{"sku_id": s["id"], "quantity": released} for s in (a, b)]}
    assert client.post(UNRESERVE, headers=b2c_headers, json=old).status_code == 200
    remainder = held - released
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (10, remainder, 10 - remainder)

    assert _reserve(client, b2c_headers, [(a["id"], added)], order_id=order_id).status_code == 200
    assert _sku_state(client, auth_headers, a["product_id"], a["id"])[1] == remainder + added

    for _ in range(3):
        assert client.post(UNRESERVE, headers=b2c_headers, json=old).status_code == 200
        reserved_a = _sku_state(client, auth_headers, a["product_id"], a["id"])[1]
        assert reserved_a == left
        assert reserved_a >= remainder  # what the request left behind is never released by its repeat
        # The SKU that got no new reserve does not change at all.
        assert _sku_state(client, auth_headers, b["product_id"], b["id"])[1] == remainder


def test_unreserve_replay_does_not_spend_remainder_after_another_release(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """New units are gone already (released by ANOTHER request) → the old repeat releases nothing."""
    a = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=10)
    order_id = str(uuid4())
    body = lambda q: {"order_id": order_id, "items": [{"sku_id": a["id"], "quantity": q}]}  # noqa: E731
    assert _reserve(client, b2c_headers, [(a["id"], 5)], order_id=order_id).status_code == 200
    assert client.post(UNRESERVE, headers=b2c_headers, json=body(3)).status_code == 200
    assert _reserve(client, b2c_headers, [(a["id"], 1)], order_id=order_id).status_code == 200
    assert client.post(UNRESERVE, headers=b2c_headers, json=body(1)).status_code == 200
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (10, 2, 8)
    assert client.post(UNRESERVE, headers=b2c_headers, json=body(3)).status_code == 200
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (10, 2, 8)


def test_unreserve_by_reserve_key_releases_only_that_reserve(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """A late or repeated release of an old reserve does not touch the order's newer hold."""
    a = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=10)
    order_id, old_key, new_key = str(uuid4()), str(uuid4()), str(uuid4())
    release_old = {
        "order_id": order_id,
        "items": [{"sku_id": a["id"], "quantity": 2}],
        "reserve_idempotency_key": old_key,
    }
    assert _reserve(client, b2c_headers, [(a["id"], 2)], order_id=order_id, key=old_key).status_code == 200
    assert _reserve(client, b2c_headers, [(a["id"], 2)], order_id=order_id, key=new_key).status_code == 200
    assert _holds(client, b2c_headers, order_id) == {old_key: {a["id"]: 2}, new_key: {a["id"]: 2}}

    for _ in range(3):
        assert client.post(UNRESERVE, headers=b2c_headers, json=release_old).status_code == 200
        assert _holds(client, b2c_headers, order_id) == {new_key: {a["id"]: 2}}
        assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (10, 2, 8)
    # The released key is closed, the live one still replays its success.
    closed = _reserve(client, b2c_headers, [(a["id"], 2)], order_id=order_id, key=old_key)
    assert closed.status_code == 409 and closed.json()["code"] == "RESERVE_RELEASED"
    assert _reserve(client, b2c_headers, [(a["id"], 2)], order_id=order_id, key=new_key).status_code == 200
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (10, 2, 8)

    foreign = {**release_old, "order_id": str(uuid4()), "reserve_idempotency_key": new_key}
    assert client.post(UNRESERVE, headers=b2c_headers, json=foreign).status_code == 409
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (10, 2, 8)


def test_unreserve_by_unknown_reserve_key_blocks_late_reserve(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """The release overtakes its reserve: the reserve that arrives later must not create a hold."""
    a = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id, key = str(uuid4()), str(uuid4())
    release = {
        "order_id": order_id,
        "items": [{"sku_id": a["id"], "quantity": 2}],
        "reserve_idempotency_key": key,
    }
    assert client.post(UNRESERVE, headers=b2c_headers, json=release).status_code == 200
    late = _reserve(client, b2c_headers, [(a["id"], 2)], order_id=order_id, key=key)
    assert late.status_code == 409 and late.json()["code"] == "RESERVE_RELEASED"
    assert _holds(client, b2c_headers, order_id) == {}
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 0, 5)


def test_order_holds_requires_service_key_and_adopts_untracked_hold(
    client, auth_headers, category_id, moderation_headers, b2c_headers, db_session
):
    """Holds taken before per-reserve tracking existed are reported and can still be released."""
    a = _moderated_sku(client, auth_headers, category_id, moderation_headers, stock=5)
    order_id = str(uuid4())
    assert client.get(f"/api/v1/inventory/orders/{order_id}/holds").status_code == 401
    assert _holds(client, b2c_headers, order_id) == {}
    assert _reserve(client, b2c_headers, [(a["id"], 3)], order_id=order_id).status_code == 200
    db_session.execute(delete(ReservationLot))
    db_session.commit()

    (legacy_key, items), = _holds(client, b2c_headers, order_id).items()
    assert items == {a["id"]: 3}
    release = {
        "order_id": order_id,
        "items": [{"sku_id": a["id"], "quantity": 3}],
        "reserve_idempotency_key": legacy_key,
    }
    assert client.post(UNRESERVE, headers=b2c_headers, json=release).status_code == 200
    assert _holds(client, b2c_headers, order_id) == {}
    assert _sku_state(client, auth_headers, a["product_id"], a["id"]) == (5, 0, 5)
