"""End-to-end: seller (B2B) -> Moderation decision -> B2B status -> B2C storefront, three real services over HTTP.

Each service runs in its own uvicorn process with its own SQLite file, so nothing is mocked: the Moderation
decision is delivered to B2B by Moderation itself, and B2C reads B2B exactly as in production.
"""

from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from jose import jwt

ROOT = Path(__file__).resolve().parents[1]
JWT_SECRET = "dev-secret-change-me"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_ready(url: str, proc: subprocess.Popen) -> None:
    deadline = time.time() + 30
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"service for {url} exited early with {proc.returncode}")
        try:
            httpx.get(url, timeout=1)
            return
        except httpx.HTTPError:
            time.sleep(0.2)
    raise RuntimeError(f"{url} did not start")


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("e2e")
    ports = {"b2b": _free_port(), "moderation": _free_port(), "b2c": _free_port()}
    url = {name: f"http://127.0.0.1:{port}" for name, port in ports.items()}
    base_env = {**os.environ, "JWT_SECRET": JWT_SECRET}
    envs = {
        "b2b": {
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp}/b2b.db",
            "MODERATION_BASE_URL": url["moderation"],
            "MODERATION_SERVICE_KEY": "dev-service-key",
        },
        "moderation": {
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp}/moderation.db",
            "B2B_BASE_URL": url["b2b"],
            "B2B_SERVICE_KEY": "moderation-service-key",
        },
        "b2c": {
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp}/b2c.db",
            "B2B_BASE_URL": url["b2b"],
            "B2B_SERVICE_KEY": "b2c-service-key",
        },
    }
    procs = []
    try:
        for name in ("b2b", "moderation", "b2c"):
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(ports[name]), "--log-level", "warning"],
                cwd=ROOT / "services" / name,
                env={**base_env, **envs[name]},
            )
            procs.append(proc)
            _wait_ready(url[name] + "/openapi.json", proc)
        stack_info = {**url, "b2b_db": str(tmp / "b2b.db"), "b2b_proc": procs[0]}
        yield stack_info
    finally:
        for proc in procs:
            proc.terminate()
        for proc in procs:
            proc.wait(timeout=10)


def _seller_headers(seller_id: str) -> dict[str, str]:
    token = jwt.encode(
        {"sub": seller_id, "role": "seller", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        JWT_SECRET,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


def _storefront_ids(stack) -> set[str]:
    response = httpx.get(stack["b2c"] + "/api/v1/catalog/products", params={"limit": 100})
    assert response.status_code == 200, response.text
    return {item["id"] for item in response.json()["items"]}


def _claim(stack, moderator: str) -> dict:
    response = httpx.post(stack["moderation"] + "/api/v1/queue/claim", headers={"X-Moderator-Id": moderator}, json={})
    assert response.status_code == 200, response.text
    return response.json()


def test_moderator_approval_reaches_storefront_and_seller_edit_resets_the_ticket(stack):
    seller, moderator = str(uuid.uuid4()), str(uuid.uuid4())
    seller_headers = _seller_headers(seller)
    b2b = stack["b2b"]
    title = f"E2E phone {uuid.uuid4().hex[:8]}"
    category_id = str(uuid.uuid4())
    with sqlite3.connect(stack["b2b_db"]) as conn:  # B2B has no category API: categories are reference data
        conn.execute("INSERT INTO categories (id, name) VALUES (?, ?)", (category_id, "E2E phones"))

    product = httpx.post(
        b2b + "/api/v1/products",
        headers=seller_headers,
        json={
            "title": title,
            "description": "Desc",
            "category_id": category_id,
            "images": [{"url": "/s3/p.jpg", "ordering": 0}],
        },
    )
    assert product.status_code == 201, product.text
    product_id = product.json()["id"]
    sku = httpx.post(
        b2b + "/api/v1/skus",
        headers=seller_headers,
        json={
            "product_id": product_id,
            "name": "128GB",
            "price": 99900,
            "cost_price": 70000,
            "stock_quantity": 5,
            "images": [{"url": "/s3/sku.jpg", "ordering": 0}],
        },
    )
    assert sku.status_code == 201, sku.text
    assert product_id not in _storefront_ids(stack)  # ON_MODERATION is not on the storefront

    ticket = _claim(stack, moderator)
    assert ticket["product_id"] == product_id

    # Seller edits title/description while the moderator holds the ticket: B2B emits EDITED, Moderation resets.
    edited = httpx.put(
        b2b + f"/api/v1/products/{product_id}",
        headers=seller_headers,
        json={"title": title + " v2", "description": "Changed"},
    )
    assert edited.status_code == 200, edited.text
    stale = httpx.post(
        stack["moderation"] + f"/api/v1/tickets/{ticket['id']}/approve",
        headers={"X-Moderator-Id": moderator},
        json={},
    )
    assert stale.status_code == 409, stale.text
    assert product_id not in _storefront_ids(stack)

    ticket = _claim(stack, moderator)
    assert ticket["product_id"] == product_id
    approved = httpx.post(
        stack["moderation"] + f"/api/v1/tickets/{ticket['id']}/approve",
        headers={"X-Moderator-Id": moderator},
        json={"comment": "ok"},
    )
    assert approved.status_code == 200, approved.text

    assert product_id in _storefront_ids(stack)
    card = httpx.get(stack["b2c"] + f"/api/v1/products/{product_id}")
    assert card.status_code == 200, card.text
    body = card.json()
    assert body["title"] == title + " v2"
    assert any(s["in_stock"] and s["available_quantity"] == 5 for s in body["skus"])
    seller_view = httpx.get(b2b + f"/api/v1/products/{product_id}", headers=seller_headers).json()
    assert seller_view["status"] == "MODERATED"


COUNTERFEIT_REASON_ID = "b4c5d6e7-8901-2345-5678-567890123456"


def _seller_product_in_review(stack, moderator: str) -> tuple[str, dict[str, str], dict]:
    seller = str(uuid.uuid4())
    headers = _seller_headers(seller)
    category_id = str(uuid.uuid4())
    with sqlite3.connect(stack["b2b_db"]) as conn:
        conn.execute("INSERT INTO categories (id, name) VALUES (?, ?)", (category_id, "E2E block"))
    product = httpx.post(
        stack["b2b"] + "/api/v1/products",
        headers=headers,
        json={
            "title": f"Fake {uuid.uuid4().hex[:6]}",
            "description": "Desc",
            "category_id": category_id,
            "images": [{"url": "/s3/p.jpg", "ordering": 0}],
        },
    ).json()
    sku = httpx.post(
        stack["b2b"] + "/api/v1/skus",
        headers=headers,
        json={
            "product_id": product["id"],
            "name": "Std",
            "price": 1000,
            "cost_price": 500,
            "stock_quantity": 3,
            "images": [{"url": "/s3/s.jpg", "ordering": 0}],
        },
    )
    assert sku.status_code == 201, sku.text
    ticket = _claim(stack, moderator)
    assert ticket["product_id"] == product["id"]
    return product["id"], headers, ticket


def test_hard_block_is_visible_to_the_seller_in_b2b_and_cannot_be_approved(stack):
    moderator = str(uuid.uuid4())
    product_id, seller_headers, ticket = _seller_product_in_review(stack, moderator)

    blocked = httpx.post(
        stack["moderation"] + f"/api/v1/tickets/{ticket['id']}/block",
        headers={"X-Moderator-Id": moderator},
        json={"blocking_reason_ids": [COUNTERFEIT_REASON_ID], "moderator_comment": "fake", "field_reports": []},
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["status"] == "HARD_BLOCKED"

    seller_view = httpx.get(stack["b2b"] + f"/api/v1/products/{product_id}", headers=seller_headers).json()
    assert seller_view["status"] == "HARD_BLOCKED"
    assert product_id not in _storefront_ids(stack)
    approve = httpx.post(
        stack["moderation"] + f"/api/v1/tickets/{ticket['id']}/approve",
        headers={"X-Moderator-Id": moderator},
        json={},
    )
    assert approve.status_code == 409
    assert httpx.get(stack["b2b"] + f"/api/v1/products/{product_id}", headers=seller_headers).json()["status"] == "HARD_BLOCKED"


def test_hard_block_is_not_finalized_while_b2b_is_down(stack):
    """Runs last: it stops B2B. Moderation must answer an error and keep the ticket in review."""
    moderator = str(uuid.uuid4())
    product_id, _headers, ticket = _seller_product_in_review(stack, moderator)

    stack["b2b_proc"].terminate()
    stack["b2b_proc"].wait(timeout=10)
    blocked = httpx.post(
        stack["moderation"] + f"/api/v1/tickets/{ticket['id']}/block",
        headers={"X-Moderator-Id": moderator},
        json={"blocking_reason_ids": [COUNTERFEIT_REASON_ID], "field_reports": []},
    )
    assert blocked.status_code >= 500, blocked.text
    detail = httpx.get(stack["moderation"] + f"/api/v1/tickets/{ticket['id']}", headers={"X-Moderator-Id": moderator})
    assert detail.json()["status"] == "IN_REVIEW"
