"""Concurrent reserve/unreserve on a file-backed SQLite DB (the default DATABASE_URL kind).

SELECT ... FOR UPDATE is a no-op on SQLite, so these tests exercise the process-level lock and the guarded
UPDATE statements that protect shared stock.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.auth import create_access_token
from app.db import Base, get_db
from app.main import app
from app.models import Category, Reservation, SKU
from tests.helpers import create_product, create_sku, moderate_product


@pytest.fixture()
def file_db(tmp_path):
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'b2b.db'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def _override():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override
    with TestClient(app) as c:
        yield c, factory
    app.dependency_overrides.clear()
    engine.dispose()


@pytest.fixture()
def stocked_sku(file_db, moderation_headers):
    client, factory = file_db
    seller = {"Authorization": f"Bearer {create_access_token(str(uuid4()))}"}
    with factory() as session:
        category = Category(id=str(uuid4()), name="Phones")
        session.add(category)
        session.commit()
        category_id = category.id

    def make(stock):
        product = create_product(client, seller, category_id)
        sku = create_sku(client, seller, product["id"], stock=stock)
        moderate_product(client, moderation_headers, product["id"], "MODERATED")
        return sku["id"]

    return make


def _run_parallel(calls):
    barrier = Barrier(len(calls))

    def wrap(call):
        barrier.wait()
        return call()

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return list(pool.map(wrap, calls))


def _sku_counts(factory, sku_id):
    with factory() as session:
        sku = session.get(SKU, sku_id)
        return sku.stock_quantity, sku.reserved_quantity


def _reserve_call(client, headers, sku_id, quantity, *, key=None, order_id=None):
    body = {
        "idempotency_key": key or str(uuid4()),
        "order_id": order_id or str(uuid4()),
        "items": [{"sku_id": sku_id, "quantity": quantity}],
    }
    return lambda: client.post("/api/v1/inventory/reserve", headers=headers, json=body)


def test_concurrent_reserves_never_oversell(file_db, stocked_sku, b2c_headers):
    client, factory = file_db
    sku_id = stocked_sku(5)
    responses = _run_parallel([_reserve_call(client, b2c_headers, sku_id, 1) for _ in range(12)])
    codes = sorted(r.status_code for r in responses)
    assert codes == [200] * 5 + [409] * 7
    assert _sku_counts(factory, sku_id) == (5, 5)


def test_concurrent_same_idempotency_key_reserves_once(file_db, stocked_sku, b2c_headers):
    client, factory = file_db
    sku_id = stocked_sku(10)
    key, order_id = str(uuid4()), str(uuid4())
    responses = _run_parallel(
        [_reserve_call(client, b2c_headers, sku_id, 3, key=key, order_id=order_id) for _ in range(8)]
    )
    assert [r.status_code for r in responses] == [200] * 8
    assert len({r.text for r in responses}) == 1  # everyone gets the stored result
    assert _sku_counts(factory, sku_id) == (10, 3)


def test_concurrent_reserve_and_unreserve_keep_counters_consistent(file_db, stocked_sku, b2c_headers):
    client, factory = file_db
    sku_id = stocked_sku(4)
    held_orders = [str(uuid4()) for _ in range(4)]
    for order_id in held_orders:
        assert _reserve_call(client, b2c_headers, sku_id, 1, order_id=order_id)().status_code == 200
    assert _sku_counts(factory, sku_id) == (4, 4)

    def unreserve(order_id):
        return lambda: client.post(
            "/api/v1/inventory/unreserve",
            headers=b2c_headers,
            json={"order_id": order_id, "items": [{"sku_id": sku_id, "quantity": 1}]},
        )

    calls = [unreserve(o) for o in held_orders] + [
        _reserve_call(client, b2c_headers, sku_id, 1) for _ in range(6)
    ]
    responses = _run_parallel(calls)
    assert all(r.status_code in (200, 409) for r in responses)
    assert all(r.status_code == 200 for r in responses[:4])  # every unreserve succeeds exactly once

    stock, reserved = _sku_counts(factory, sku_id)
    with factory() as session:
        active = sum(
            r.quantity for r in session.scalars(select(Reservation).where(Reservation.sku_id == sku_id))
            if r.active
        )
    assert 0 <= reserved <= stock
    assert reserved == active
    assert reserved == sum(1 for r in responses[4:] if r.status_code == 200)
