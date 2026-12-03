from uuid import uuid4

from tests.helpers import create_product, create_sku, moderate_product


def test_get_moderated_product_returns_full_payload(
    client, auth_headers, category_id, moderation_headers
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "MODERATED")
    response = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "MODERATED"
    assert data["blocked"] is False
    assert data["blocking_reason"] is None
    assert data["field_reports"] == []
    assert len(data["skus"]) == 1
    assert data["skus"][0]["cost_price"] == 500
    assert "reserved_quantity" in data["skus"][0]
    for field in (
        "id",
        "seller_id",
        "category_id",
        "title",
        "slug",
        "description",
        "status",
        "deleted",
        "images",
        "characteristics",
        "skus",
        "created_at",
        "updated_at",
    ):
        assert field in data


def test_get_blocked_product_returns_blocking_reason_and_field_reports(
    client, auth_headers, category_id, moderation_headers
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"])
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=False)
    response = client.get(f"/api/v1/products/{product['id']}", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "BLOCKED"
    assert data["blocked"] is True
    assert data["blocking_reason"] is not None
    assert data["blocking_reason"]["title"]
    # helpers.moderate_product uses moderator_comment "Blurry product photos" on soft block
    assert data["blocking_reason"]["comment"] == "Blurry product photos"
    assert data["moderator_comment"] == "Blurry product photos"
    assert isinstance(data["field_reports"], list)
    assert len(data["field_reports"]) == 1
    assert data["field_reports"][0]["field_name"] == "images"


def test_get_product_supports_all_five_statuses(client, auth_headers, category_id, moderation_headers):
    statuses = []
    p = create_product(client, auth_headers, category_id, title="A")
    statuses.append(client.get(f"/api/v1/products/{p['id']}", headers=auth_headers).json()["status"])
    create_sku(client, auth_headers, p["id"])
    statuses.append(client.get(f"/api/v1/products/{p['id']}", headers=auth_headers).json()["status"])
    moderate_product(client, moderation_headers, p["id"], "MODERATED")
    statuses.append(client.get(f"/api/v1/products/{p['id']}", headers=auth_headers).json()["status"])
    moderate_product(client, moderation_headers, p["id"], "BLOCKED", hard_block=False)
    statuses.append(client.get(f"/api/v1/products/{p['id']}", headers=auth_headers).json()["status"])
    p2 = create_product(client, auth_headers, category_id, title="B")
    create_sku(client, auth_headers, p2["id"])
    moderate_product(client, moderation_headers, p2["id"], "BLOCKED", hard_block=True)
    statuses.append(client.get(f"/api/v1/products/{p2['id']}", headers=auth_headers).json()["status"])
    assert statuses == ["CREATED", "ON_MODERATION", "MODERATED", "BLOCKED", "HARD_BLOCKED"]


def test_get_others_product_returns_404(client, auth_headers, category_id):
    from app.auth import create_access_token

    product = create_product(client, auth_headers, category_id)
    other = {"Authorization": f"Bearer {create_access_token(str(uuid4()))}"}
    response = client.get(f"/api/v1/products/{product['id']}", headers=other)
    assert response.status_code == 404


def test_get_nonexistent_returns_404(client, auth_headers):
    response = client.get(f"/api/v1/products/{uuid4()}", headers=auth_headers)
    assert response.status_code == 404


def _block(client, moderation_headers, product_id, reason_id, comment, field_reports=None, hard_block=False):
    from datetime import datetime, timezone

    response = client.post(
        "/api/v1/moderation/events",
        headers=moderation_headers,
        json={
            "idempotency_key": str(uuid4()),
            "product_id": product_id,
            "event_type": "BLOCKED",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "hard_block": hard_block,
            "blocking_reason_id": reason_id,
            "moderator_comment": comment,
            "field_reports": field_reports or [],
        },
    )
    assert response.status_code == 204


def _seller_get(client, auth_headers, product_id):
    response = client.get(f"/api/v1/products/{product_id}", headers=auth_headers)
    assert response.status_code == 200
    return response.json()


def test_shared_reason_with_different_comments_does_not_cross_contaminate(
    client, auth_headers, category_id, moderation_headers, monkeypatch
):
    """Same catalog reason, two products: seller sees each decision's comment, not dictionary text."""
    import httpx

    reason_id = str(uuid4())
    dictionary_text = "Photos are unusable"
    catalog = [{"id": reason_id, "title": "Poor media", "description": dictionary_text, "hard_block": False}]
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, json=catalog))

    first = create_product(client, auth_headers, category_id, title="A")
    create_sku(client, auth_headers, first["id"])
    _block(client, moderation_headers, first["id"], reason_id, "First: photo is blurry")
    before = _seller_get(client, auth_headers, first["id"])

    second = create_product(client, auth_headers, category_id, title="B")
    create_sku(client, auth_headers, second["id"])
    _block(client, moderation_headers, second["id"], reason_id, "Second: wrong angle")

    after = _seller_get(client, auth_headers, first["id"])
    other = _seller_get(client, auth_headers, second["id"])

    # Reference title is shared and stable; decision comment is per product.
    assert after["blocking_reason"]["id"] == other["blocking_reason"]["id"] == reason_id
    assert after["blocking_reason"]["title"] == other["blocking_reason"]["title"] == "Poor media"
    assert after["blocking_reason"] == before["blocking_reason"]
    assert after["blocking_reason"]["comment"] == "First: photo is blurry"
    assert other["blocking_reason"]["comment"] == "Second: wrong angle"
    assert after["blocking_reason"]["comment"] != other["blocking_reason"]["comment"]
    assert after["blocking_reason"]["comment"] != dictionary_text
    assert other["blocking_reason"]["comment"] != dictionary_text
    assert after["moderator_comment"] == "First: photo is blurry"
    assert other["moderator_comment"] == "Second: wrong angle"


def test_reason_unknown_to_catalog_is_not_overwritten_by_decision_comment(
    client, auth_headers, category_id, moderation_headers
):
    reason_id = str(uuid4())
    first = create_product(client, auth_headers, category_id, title="A")
    create_sku(client, auth_headers, first["id"])
    _block(client, moderation_headers, first["id"], reason_id, "First comment")
    before = _seller_get(client, auth_headers, first["id"])["blocking_reason"]
    assert before["id"] == reason_id
    assert before["title"] and before["title"] != "First comment"
    assert before["comment"] == "First comment"

    second = create_product(client, auth_headers, category_id, title="B")
    create_sku(client, auth_headers, second["id"])
    _block(client, moderation_headers, second["id"], reason_id, "Another comment")

    card = _seller_get(client, auth_headers, first["id"])
    assert card["blocking_reason"]["id"] == before["id"]
    assert card["blocking_reason"]["title"] == before["title"]  # catalog/neutral title unchanged
    assert card["blocking_reason"]["comment"] == "First comment"  # first decision preserved
    assert card["moderator_comment"] == "First comment"
    other = _seller_get(client, auth_headers, second["id"])
    assert other["blocking_reason"]["comment"] == "Another comment"


def test_field_report_keeps_sku_id_and_product_level_report_has_none(
    client, auth_headers, category_id, moderation_headers
):
    product = create_product(client, auth_headers, category_id)
    sku = create_sku(client, auth_headers, product["id"])
    reason_id = str(uuid4())
    _block(
        client,
        moderation_headers,
        product["id"],
        reason_id,
        "Fix it",
        field_reports=[
            {"field_name": "name", "comment": "Bad SKU name", "sku_id": sku["id"]},
            {"field_name": "title", "comment": "Bad product title"},
        ],
    )
    reports = {r["field_name"]: r for r in _seller_get(client, auth_headers, product["id"])["field_reports"]}
    assert reports["name"]["sku_id"] == sku["id"]
    assert reports["name"]["comment"] == "Bad SKU name"
    assert reports["title"]["sku_id"] is None


def test_seller_card_nested_sku_is_full_sku_response_with_characteristic_ids(
    client, auth_headers, category_id
):
    from uuid import UUID

    created_product = client.post(
        "/api/v1/products",
        headers=auth_headers,
        json={
            "title": "Phone",
            "description": "Desc",
            "category_id": category_id,
            "images": [{"url": "/s3/p.jpg", "ordering": 0}],
            "characteristics": [{"name": "Brand", "value": "Apple"}],
        },
    ).json()
    sku = client.post(
        "/api/v1/skus",
        headers=auth_headers,
        json={
            "product_id": created_product["id"],
            "name": "128GB",
            "price": 1000,
            "discount": 50,
            "article": "ART-7",
            "stock_quantity": 4,
            "images": [{"url": "/s3/s.jpg"}],
            "characteristics": [{"name": "Color", "value": "Black"}],
        },
    ).json()

    card = _seller_get(client, auth_headers, created_product["id"])
    nested = card["skus"][0]
    assert nested == sku
    for field in (
        "id", "product_id", "name", "price", "discount", "cost_price", "stock_quantity",
        "active_quantity", "reserved_quantity", "article", "images", "characteristics",
        "created_at", "updated_at",
    ):
        assert field in nested
    assert "title" not in nested
    assert nested["article"] == "ART-7" and nested["discount"] == 50 and nested["active_quantity"] == 4
    UUID(card["characteristics"][0]["id"])
    UUID(nested["characteristics"][0]["id"])
    assert card["characteristics"][0]["id"] == created_product["characteristics"][0]["id"]


def test_moderation_reads_product_outside_storefront(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    # ON_MODERATION, no stock: invisible on the storefront, still readable by Moderation.
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"], stock=0)
    url = f"/api/v1/products/{product['id']}"

    by_moderation = client.get(url, headers=moderation_headers)
    assert by_moderation.status_code == 200
    data = by_moderation.json()
    assert data["status"] == "ON_MODERATION"
    assert data["title"] == product["title"]
    assert len(data["skus"]) == 1
    sku = data["skus"][0]
    assert "cost_price" not in sku and "reserved_quantity" not in sku
    assert sku["name"] == "SKU" and "active_quantity" in sku and "article" in sku
    assert all("id" in c for c in data["characteristics"] + sku["characteristics"])

    assert client.get(url, headers=b2c_headers).status_code == 404

    reason_id = str(uuid4())
    _block(client, moderation_headers, product["id"], reason_id, "x", hard_block=True)
    hard = client.get(url, headers=moderation_headers)
    assert hard.status_code == 200 and hard.json()["status"] == "HARD_BLOCKED"


def test_storefront_service_read_follows_b2c_visibility_and_seller_read_checks_owner(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    from app.auth import create_access_token

    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"], stock=5)
    moderate_product(client, moderation_headers, product["id"], "MODERATED")
    url = f"/api/v1/products/{product['id']}"

    assert client.get(url, headers=b2c_headers).status_code == 200

    other_seller = {"Authorization": f"Bearer {create_access_token(str(uuid4()))}"}
    assert client.get(url, headers=other_seller).status_code == 404
    assert client.get(url).status_code == 401
    assert client.get(url, headers={"X-Service-Key": "wrong"}).status_code == 401
