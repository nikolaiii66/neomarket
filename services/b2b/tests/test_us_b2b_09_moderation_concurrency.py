"""Concurrent moderation decisions: HARD_BLOCKED must not lose to in-flight approve/soft."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.auth import create_access_token
from app.db import Base, get_db
from app.main import app
from app.models import Category
from tests.helpers import create_product, create_sku, moderate_product


EVENTS = "/api/v1/moderation/events"


@pytest.fixture()
def file_db(tmp_path):
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'b2b-mod.db'}",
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


def _event(product_id, event_type="BLOCKED", *, hard_block=False):
    body = {
        "idempotency_key": str(uuid4()),
        "product_id": product_id,
        "event_type": event_type,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "hard_block": hard_block,
        "moderator_comment": "hard" if hard_block else ("approve" if event_type == "MODERATED" else "soft"),
    }
    if event_type == "BLOCKED":
        body["blocking_reason_id"] = str(uuid4())
    return body


def test_concurrent_hard_block_wins_over_approve_and_soft(file_db, moderation_headers):
    client, factory = file_db
    seller = {"Authorization": f"Bearer {create_access_token(str(uuid4()))}"}
    with factory() as session:
        category = Category(id=str(uuid4()), name="Phones")
        session.add(category)
        session.commit()
        category_id = category.id

    product = create_product(client, seller, category_id)
    create_sku(client, seller, product["id"])
    moderate_product(client, moderation_headers, product["id"], "MODERATED")

    barrier = Barrier(3)

    def post(body):
        barrier.wait()
        return client.post(EVENTS, headers=moderation_headers, json=body)

    hard = _event(product["id"], hard_block=True)
    soft = _event(product["id"], hard_block=False)
    approve = _event(product["id"], "MODERATED")

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(post, [hard, soft, approve]))

    assert all(r.status_code == 204 for r in results)
    data = client.get(f"/api/v1/products/{product['id']}", headers=seller).json()
    assert data["status"] == "HARD_BLOCKED"
    # Seller mutations stay forbidden after the race.
    assert client.delete(f"/api/v1/products/{product['id']}", headers=seller).status_code == 403


def test_concurrent_seller_edit_does_not_clear_hard_blocked(file_db, moderation_headers):
    """Seller PATCH racing a hard block must not clear HARD_BLOCKED (CAS)."""
    client, factory = file_db
    seller = {"Authorization": f"Bearer {create_access_token(str(uuid4()))}"}
    with factory() as session:
        category = Category(id=str(uuid4()), name="Phones")
        session.add(category)
        session.commit()
        category_id = category.id

    product = create_product(client, seller, category_id)
    create_sku(client, seller, product["id"])
    moderate_product(client, moderation_headers, product["id"], "MODERATED")

    barrier = Barrier(2)

    def hard_block():
        barrier.wait()
        return client.post(
            EVENTS,
            headers=moderation_headers,
            json=_event(product["id"], hard_block=True),
        )

    def seller_edit():
        barrier.wait()
        return client.patch(
            f"/api/v1/products/{product['id']}",
            headers=seller,
            json={"title": "Hijacked after hard block"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_hard = pool.submit(hard_block)
        f_edit = pool.submit(seller_edit)
        hard_r, edit_r = f_hard.result(), f_edit.result()

    assert hard_r.status_code == 204
    assert edit_r.status_code in {200, 403}
    data = client.get(f"/api/v1/products/{product['id']}", headers=seller).json()
    assert data["status"] == "HARD_BLOCKED"
    # Follow-up seller mutation stays forbidden.
    assert client.patch(
        f"/api/v1/products/{product['id']}",
        headers=seller,
        json={"title": "Still blocked"},
    ).status_code == 403


def test_concurrent_duplicate_moderation_event_one_204_one_409(file_db, moderation_headers):
    """Two identical moderation deliveries: one 204, one 409 DUPLICATE_EVENT."""
    client, factory = file_db
    seller = {"Authorization": f"Bearer {create_access_token(str(uuid4()))}"}
    with factory() as session:
        category = Category(id=str(uuid4()), name="Phones")
        session.add(category)
        session.commit()
        category_id = category.id

    product = create_product(client, seller, category_id)
    create_sku(client, seller, product["id"])
    body = _event(product["id"], hard_block=False)
    barrier = Barrier(2)

    def post():
        barrier.wait()
        return client.post(EVENTS, headers=moderation_headers, json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: post(), range(2)))

    codes = sorted(r.status_code for r in results)
    assert codes == [204, 409]
    assert any(r.status_code == 409 and r.json().get("code") == "DUPLICATE_EVENT" for r in results)
    data = client.get(f"/api/v1/products/{product['id']}", headers=seller).json()
    assert data["status"] == "BLOCKED"
