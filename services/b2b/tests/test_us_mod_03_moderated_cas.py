"""MOD-03: MODERATED apply must CAS on reviewed updated_at (TOCTOU between read and UPDATE)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timezone
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.auth import create_access_token
from app.db import Base, get_db
from app.main import app
from app.models import Category, Product
from app import services as b2b_services
from tests.helpers import create_product, create_sku


EVENTS = "/api/v1/moderation/events"


@pytest.fixture()
def file_db(tmp_path):
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'b2b-cas.db'}",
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
    b2b_services.moderated_cas_probe = None
    engine.dispose()


def _reviewed_iso(session, product_id: str) -> str:
    updated = session.get(Product, product_id).updated_at
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    else:
        updated = updated.astimezone(timezone.utc)
    return updated.isoformat().replace("+00:00", "Z")


def test_moderated_cas_refuses_seller_edit_between_read_and_update(file_db, moderation_headers, monkeypatch):
    """Barrier after read / before CAS UPDATE: seller edit must yield 409, never MODERATED+unseen title."""
    client, factory = file_db
    seller = {"Authorization": f"Bearer {create_access_token(str(uuid4()))}"}
    with factory() as session:
        category = Category(id=str(uuid4()), name="Phones")
        session.add(category)
        session.commit()
        category_id = category.id

    product = create_product(client, seller, category_id)
    create_sku(client, seller, product["id"])
    monkeypatch.setattr("app.config.settings.moderation_base_url", "")

    with factory() as session:
        reviewed = _reviewed_iso(session, product["id"])

    barrier = Barrier(2)
    edited_title = f"Unseen-{uuid4().hex[:8]}"

    def probe(_db, _product):
        barrier.wait(timeout=5)
        # Second thread performs the seller edit while approve is between read and UPDATE.
        barrier.wait(timeout=5)

    b2b_services.moderated_cas_probe = probe

    def do_approve():
        return client.post(
            EVENTS,
            headers=moderation_headers,
            json={
                "idempotency_key": str(uuid4()),
                "product_id": product["id"],
                "event_type": "MODERATED",
                "occurred_at": "2026-01-01T00:00:00Z",
                "expected_updated_at": reviewed,
                "moderator_comment": "ok",
            },
        )

    def do_edit():
        barrier.wait(timeout=5)
        try:
            return client.put(
                f"/api/v1/products/{product['id']}",
                headers=seller,
                json={"title": edited_title, "description": "raced"},
            )
        finally:
            barrier.wait(timeout=5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        approve_f = pool.submit(do_approve)
        edit_f = pool.submit(do_edit)
        approve_r = approve_f.result(timeout=30)
        edit_r = edit_f.result(timeout=30)

    assert edit_r.status_code == 200, edit_r.text
    assert approve_r.status_code == 409, approve_r.text
    assert approve_r.json()["code"] == "product_edited_pending"
    data = client.get(f"/api/v1/products/{product['id']}", headers=seller).json()
    assert data["status"] == "ON_MODERATION"
    assert data["title"] == edited_title


def test_moderated_cas_refuses_stale_expected_after_sku_added_on_moderation(
    file_db, moderation_headers, monkeypatch
):
    """SKU added while ON_MODERATION bumps updated_at → old expected_updated_at must 409."""
    from datetime import datetime

    from app.models import OutboxEvent

    client, factory = file_db
    seller = {"Authorization": f"Bearer {create_access_token(str(uuid4()))}"}
    with factory() as session:
        category = Category(id=str(uuid4()), name="Phones")
        session.add(category)
        session.commit()
        category_id = category.id

    product = create_product(client, seller, category_id)
    create_sku(client, seller, product["id"])
    monkeypatch.setattr("app.config.settings.moderation_base_url", "")
    with factory() as session:
        for row in session.scalars(select(OutboxEvent)).all():
            row.delivered_at = datetime.now(timezone.utc)
        session.commit()
        reviewed = _reviewed_iso(session, product["id"])

    second = create_sku(client, seller, product["id"])
    assert second is not None
    with factory() as session:
        for row in session.scalars(select(OutboxEvent)).all():
            if row.delivered_at is None:
                row.delivered_at = datetime.now(timezone.utc)
        session.commit()

    refused = client.post(
        EVENTS,
        headers=moderation_headers,
        json={
            "idempotency_key": str(uuid4()),
            "product_id": product["id"],
            "event_type": "MODERATED",
            "occurred_at": "2026-01-01T00:00:00Z",
            "expected_updated_at": reviewed,
            "moderator_comment": "stale",
        },
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "product_edited_pending"
    data = client.get(f"/api/v1/products/{product['id']}", headers=seller).json()
    assert data["status"] == "ON_MODERATION"
    assert len(data["skus"]) == 2


def test_moderated_cas_succeeds_when_expected_matches(file_db, moderation_headers, monkeypatch):
    from datetime import datetime

    from app.models import OutboxEvent

    client, factory = file_db
    seller = {"Authorization": f"Bearer {create_access_token(str(uuid4()))}"}
    with factory() as session:
        category = Category(id=str(uuid4()), name="Phones")
        session.add(category)
        session.commit()
        category_id = category.id

    product = create_product(client, seller, category_id)
    create_sku(client, seller, product["id"])
    monkeypatch.setattr("app.config.settings.moderation_base_url", "")
    # Drain CREATE outbox so pending PRODUCT_EDITED check is clean.
    with factory() as session:
        for row in session.scalars(select(OutboxEvent)).all():
            row.delivered_at = datetime.now(timezone.utc)
        session.commit()
        reviewed = _reviewed_iso(session, product["id"])

    ok = client.post(
        EVENTS,
        headers=moderation_headers,
        json={
            "idempotency_key": str(uuid4()),
            "product_id": product["id"],
            "event_type": "MODERATED",
            "occurred_at": "2026-01-01T00:00:00Z",
            "expected_updated_at": reviewed,
            "moderator_comment": "ok",
        },
    )
    assert ok.status_code == 204, ok.text
    data = client.get(f"/api/v1/products/{product['id']}", headers=seller).json()
    assert data["status"] == "MODERATED"
