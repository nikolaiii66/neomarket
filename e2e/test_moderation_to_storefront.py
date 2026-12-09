"""End-to-end: seller (B2B) -> Moderation decision -> B2B status -> B2C storefront, three real services over HTTP.

Each service runs in its own uvicorn process with its own SQLite file, so nothing is mocked: the Moderation
decision is delivered to B2B by Moderation itself, and B2C reads B2B exactly as in production.
"""

from __future__ import annotations

import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import httpx
from jose import jwt

JWT_SECRET = "dev-secret-change-me"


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
    # Module-scoped stack may have leftover queue cards from prior tests — claim until ours.
    ticket = None
    for _ in range(20):
        ticket = _claim(stack, moderator)
        if ticket["product_id"] == product["id"]:
            break
    assert ticket is not None and ticket["product_id"] == product["id"]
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


def test_second_sku_during_review_restarts_review_and_old_approve_is_refused(stack):
    """claim → 2nd SKU → still ON_MODERATION, PRODUCT_EDITED resets the ticket → the approve of the
    version the moderator saw (1 SKU) is refused → re-claim of the new version → approve → MODERATED."""
    seller, moderator = str(uuid.uuid4()), str(uuid.uuid4())
    seller_headers = _seller_headers(seller)
    category_id = str(uuid.uuid4())
    with sqlite3.connect(stack["b2b_db"]) as conn:
        conn.execute("INSERT INTO categories (id, name) VALUES (?, ?)", (category_id, "E2E second sku"))
    product = httpx.post(
        stack["b2b"] + "/api/v1/products",
        headers=seller_headers,
        json={
            "title": f"Two-SKU {uuid.uuid4().hex[:6]}",
            "description": "Desc",
            "category_id": category_id,
            "images": [{"url": "/s3/p.jpg", "ordering": 0}],
        },
    )
    assert product.status_code == 201, product.text
    product_id = product.json()["id"]
    first = httpx.post(
        stack["b2b"] + "/api/v1/skus",
        headers=seller_headers,
        json={
            "product_id": product_id,
            "name": "First",
            "price": 1000,
            "cost_price": 500,
            "stock_quantity": 2,
            "images": [{"url": "/s3/s1.jpg", "ordering": 0}],
        },
    )
    assert first.status_code == 201, first.text

    ticket = None
    for _ in range(20):
        ticket = _claim(stack, moderator)
        if ticket["product_id"] == product_id:
            break
    assert ticket is not None and ticket["product_id"] == product_id

    second = httpx.post(
        stack["b2b"] + "/api/v1/skus",
        headers=seller_headers,
        json={
            "product_id": product_id,
            "name": "Second",
            "price": 2000,
            "cost_price": 900,
            "stock_quantity": 3,
            "images": [{"url": "/s3/s2.jpg", "ordering": 0}],
        },
    )
    assert second.status_code == 201, second.text

    b2b_view = httpx.get(stack["b2b"] + f"/api/v1/products/{product_id}", headers=seller_headers).json()
    assert b2b_view["status"] == "ON_MODERATION"
    assert len(b2b_view["skus"]) == 2

    stale = httpx.post(
        stack["moderation"] + f"/api/v1/tickets/{ticket['id']}/approve",
        headers={"X-Moderator-Id": moderator},
        json={"comment": "saw one sku"},
    )
    assert stale.status_code == 409, stale.text
    assert httpx.get(stack["b2b"] + f"/api/v1/products/{product_id}", headers=seller_headers).json()[
        "status"
    ] == "ON_MODERATION"
    assert product_id not in _storefront_ids(stack)

    fresh = None
    for _ in range(20):
        fresh = _claim(stack, moderator)
        if fresh["product_id"] == product_id:
            break
    assert fresh is not None and fresh["product_id"] == product_id
    approved = httpx.post(
        stack["moderation"] + f"/api/v1/tickets/{fresh['id']}/approve",
        headers={"X-Moderator-Id": moderator},
        json={"comment": "ok with both skus"},
    )
    assert approved.status_code == 200, approved.text
    seller_view = httpx.get(stack["b2b"] + f"/api/v1/products/{product_id}", headers=seller_headers).json()
    assert seller_view["status"] == "MODERATED"
    assert len(seller_view["skus"]) == 2
    assert product_id in _storefront_ids(stack)


def test_concurrent_seller_edit_and_approve_never_publishes_unseen_title(stack):
    """Barrier race on live B2B+Moderation: never MODERATED with a title the moderator did not see."""
    seller, moderator = str(uuid.uuid4()), str(uuid.uuid4())
    seller_headers = _seller_headers(seller)
    reviewed_title = f"Reviewed {uuid.uuid4().hex[:6]}"
    edited_title = f"Unseen edit {uuid.uuid4().hex[:6]}"
    category_id = str(uuid.uuid4())
    with sqlite3.connect(stack["b2b_db"]) as conn:
        conn.execute("INSERT INTO categories (id, name) VALUES (?, ?)", (category_id, "E2E race"))
    product = httpx.post(
        stack["b2b"] + "/api/v1/products",
        headers=seller_headers,
        json={
            "title": reviewed_title,
            "description": "Desc",
            "category_id": category_id,
            "images": [{"url": "/s3/p.jpg", "ordering": 0}],
        },
    )
    assert product.status_code == 201, product.text
    product_id = product.json()["id"]
    assert (
        httpx.post(
            stack["b2b"] + "/api/v1/skus",
            headers=seller_headers,
            json={
                "product_id": product_id,
                "name": "Std",
                "price": 1000,
                "cost_price": 500,
                "stock_quantity": 2,
                "images": [{"url": "/s3/s.jpg", "ordering": 0}],
            },
        ).status_code
        == 201
    )

    for _ in range(15):
        # Ensure a claimable IN_REVIEW ticket with the reviewed title.
        view = httpx.get(stack["b2b"] + f"/api/v1/products/{product_id}", headers=seller_headers).json()
        if view["status"] == "MODERATED" or view["title"] != reviewed_title:
            put = httpx.put(
                stack["b2b"] + f"/api/v1/products/{product_id}",
                headers=seller_headers,
                json={"title": reviewed_title, "description": "reset"},
            )
            assert put.status_code == 200, put.text
        ticket = _claim(stack, moderator)
        assert ticket["product_id"] == product_id
        ticket_id = ticket["id"]
        barrier = Barrier(2)

        def do_edit():
            barrier.wait(timeout=5)
            return httpx.put(
                stack["b2b"] + f"/api/v1/products/{product_id}",
                headers=seller_headers,
                json={"title": edited_title, "description": "raced"},
            )

        def do_approve():
            barrier.wait(timeout=5)
            return httpx.post(
                stack["moderation"] + f"/api/v1/tickets/{ticket_id}/approve",
                headers={"X-Moderator-Id": moderator},
                json={},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            edit_f = pool.submit(do_edit)
            approve_f = pool.submit(do_approve)
            edit_r = edit_f.result(timeout=20)
            approve_r = approve_f.result(timeout=20)

        assert edit_r.status_code == 200, edit_r.text
        assert approve_r.status_code in {200, 409}, approve_r.text

        b2b_view = httpx.get(stack["b2b"] + f"/api/v1/products/{product_id}", headers=seller_headers).json()
        if b2b_view["status"] == "MODERATED":
            assert b2b_view["title"] != edited_title, b2b_view
            assert b2b_view["title"] == reviewed_title
        else:
            assert b2b_view["status"] == "ON_MODERATION"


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
    assert blocked.json().get("code") == "B2B_EVENT_FAILED"
