from uuid import UUID, uuid4

from app.models import ProductCharacteristic


def test_create_product_returns_201_with_created_status(client, auth_headers, category_id):
    response = client.post(
        "/api/v1/products",
        headers=auth_headers,
        json={
            "title": "iPhone 15 Pro Max",
            "description": "Flagship phone",
            "category_id": category_id,
            "images": [{"url": "/s3/front.jpg", "ordering": 0}],
            "characteristics": [{"name": "Brand", "value": "Apple"}],
        },
    )
    assert response.status_code == 201
    data = response.json()
    assert data["status"] == "CREATED"
    assert data["skus"] == []
    assert data["title"] == "iPhone 15 Pro Max"
    assert len(data["characteristics"]) == 1
    char = data["characteristics"][0]
    assert char["name"] == "Brand"
    assert char["value"] == "Apple"
    assert str(UUID(char["id"])) == char["id"]


def test_characteristic_id_matches_saved_and_seller_read(client, auth_headers, category_id, db_session):
    created = client.post(
        "/api/v1/products",
        headers=auth_headers,
        json={
            "title": "Phone",
            "description": "Desc",
            "category_id": category_id,
            "characteristics": [{"name": "Brand", "value": "Apple"}, {"name": "Color", "value": "Black"}],
        },
    )
    assert created.status_code == 201
    body = created.json()
    saved = {
        c.id: (c.name, c.value)
        for c in db_session.query(ProductCharacteristic).filter_by(product_id=body["id"]).all()
    }
    assert len(saved) == 2
    assert {c["id"]: (c["name"], c["value"]) for c in body["characteristics"]} == saved

    read = client.get(f"/api/v1/products/{body['id']}", headers=auth_headers)
    assert read.status_code == 200
    assert read.json()["characteristics"] == body["characteristics"]


def test_seller_id_taken_from_jwt(client, valid_jwt_with_fixed_id, category_id):
    token, expected_seller_id = valid_jwt_with_fixed_id
    response = client.post(
        "/api/v1/products",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "title": "Test Product",
            "description": "Test Description",
            "category_id": category_id,
            "images": [{"url": "/s3/test.jpg", "ordering": 0}],
            "seller_id": str(uuid4()),  # must be ignored — IDOR protection
        },
    )
    assert response.status_code == 201
    assert response.json()["seller_id"] == expected_seller_id


def test_missing_images_returns_201(client, auth_headers, category_id):
    response = client.post(
        "/api/v1/products",
        headers=auth_headers,
        json={"title": "Test", "description": "Test", "category_id": category_id},
    )
    assert response.status_code == 201
    data = response.json()
    assert data["status"] == "CREATED"
    assert data["images"] == []


def test_empty_images_returns_201(client, auth_headers, category_id):
    response = client.post(
        "/api/v1/products",
        headers=auth_headers,
        json={"title": "Test", "description": "Test", "category_id": category_id, "images": []},
    )
    assert response.status_code == 201
    data = response.json()
    assert data["status"] == "CREATED"
    assert data["images"] == []


def test_invalid_image_body_returns_422(client, auth_headers, category_id):
    """OpenAPI treats a malformed image as an invalid request body → 422, not 400."""
    cases = [
        [{"ordering": 0}],  # missing url
        [{"url": 123, "ordering": 0}],  # wrong url type
        "not-a-list",  # images must be an array
        [{"url": "/s3/x.jpg", "ordering": "first"}],  # wrong ordering type
    ]
    for images in cases:
        response = client.post(
            "/api/v1/products",
            headers=auth_headers,
            json={
                "title": "Test",
                "description": "Test",
                "category_id": category_id,
                "images": images,
            },
        )
        assert response.status_code == 422, (images, response.status_code, response.text)


def test_missing_description_returns_422(client, auth_headers, category_id):
    response = client.post(
        "/api/v1/products",
        headers=auth_headers,
        json={
            "title": "Test",
            "category_id": category_id,
            "images": [{"url": "/s3/test.jpg", "ordering": 0}],
        },
    )
    assert response.status_code == 422


def test_missing_category_returns_400(client, auth_headers):
    response = client.post(
        "/api/v1/products",
        headers=auth_headers,
        json={
            "title": "Test",
            "description": "Test",
            "images": [{"url": "/s3/test.jpg", "ordering": 0}],
        },
    )
    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "INVALID_REQUEST"
    assert "category" in body["message"].lower()


def test_unknown_category_returns_400(client, auth_headers):
    response = client.post(
        "/api/v1/products",
        headers=auth_headers,
        json={
            "title": "Test",
            "description": "Test",
            "category_id": str(uuid4()),
            "images": [{"url": "/s3/test.jpg", "ordering": 0}],
        },
    )
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_REQUEST"
