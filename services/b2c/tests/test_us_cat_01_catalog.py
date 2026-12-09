"""US-CAT-01: catalog with filters, sort, facets; B2B proxy unhappy paths."""

import uuid

import httpx
import pytest

from app.b2b_client import B2BClient, HttpB2BCatalogApi, set_b2b_client
from app.config import settings
from app.models import (
    Category,
    CategoryFilter,
    FilterValue,
    ProductCharacteristic,
    SKU,
)
from app.schemas import ALLOWED_SORTS
from tests.conftest import _make_product


def test_catalog_returns_filtered_sorted_products(client, seeded_catalog):
    """Category filter + price_asc sort + pagination."""
    response = client.get(
        "/api/v1/products",
        params={
            "category_id": seeded_catalog["category"].id,
            "sort": "price_asc",
            "limit": 1,
            "offset": 0,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total_count"] == 2
    assert body["limit"] == 1
    assert body["offset"] == 0
    assert len(body["items"]) == 1
    # Product 1 is cheaper (15000) than Product 2 (20000)
    assert body["items"][0]["id"] == seeded_catalog["products"][0].id

    page2 = client.get(
        "/api/v1/catalog/products",
        params={
            "category_id": seeded_catalog["category"].id,
            "sort": "price_asc",
            "limit": 1,
            "offset": 1,
        },
    )
    assert page2.status_code == 200
    assert page2.json()["items"][0]["id"] == seeded_catalog["products"][1].id


def test_facets_return_counts_per_filter_value(client, seeded_catalog):
    response = client.get(
        "/api/v1/catalog/facets",
        params={"category_id": seeded_catalog["category"].id},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["category_id"] == seeded_catalog["category"].id
    expected_filter_ids = {seeded_catalog["filters"][0].id}
    actual_filter_ids = {f["id"] for f in body["filters"]}
    assert expected_filter_ids == actual_filter_ids
    values = [val for facet in body["facets"] for val in facet.get("values", [])]
    values_by_value = {val["value"]: val["count"] for val in values}
    assert values_by_value["Apple"] == 1
    assert values_by_value["Samsung"] == 1


@pytest.mark.parametrize("sort", ["invalid", "title_asc", "title_desc", "totally_invalid"])
def test_invalid_sort_returns_400(client, seeded_catalog, sort):
    response = client.get(
        "/api/v1/products",
        params={"category_id": seeded_catalog["category"].id, "sort": sort},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "INVALID_REQUEST"
    msg = body["message"]
    for allowed in ("price_asc", "price_desc", "popularity", "new"):
        assert allowed in msg
    for allowed in ALLOWED_SORTS:
        assert allowed in msg


def test_b2b_unavailable_returns_502(client, seeded_catalog, b2b_client):
    b2b_client.unavailable = True
    response = client.get(
        "/api/v1/catalog/products",
        params={"category_id": seeded_catalog["category"].id, "sort": "popularity"},
    )
    assert response.status_code in (502, 503)
    assert response.json()["code"] == "B2B_UNAVAILABLE"

    facets = client.get(
        "/api/v1/catalog/facets",
        params={"category_id": seeded_catalog["category"].id},
    )
    assert facets.status_code in (502, 503)
    assert facets.json()["code"] == "B2B_UNAVAILABLE"


def test_search_title_returns_matching_products(client, seeded_catalog):
    response = client.get(
        "/api/v1/products",
        params={"category_id": seeded_catalog["category"].id, "search": "Product 1"},
    )
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == seeded_catalog["products"][0].id


def test_search_description_returns_matching_products(client, seeded_catalog):
    response = client.get(
        "/api/v1/products",
        params={"category_id": seeded_catalog["category"].id, "search": "Description 1"},
    )
    assert response.status_code == 200
    assert len(response.json()["items"]) == 2


@pytest.mark.parametrize("search", ["t", "te", "tes"])
def test_short_query_returns_400(client, seeded_catalog, search):
    response = client.get(
        "/api/v1/products",
        params={"category_id": seeded_catalog["category"].id, "search": search},
    )
    assert response.status_code == 400


def test_empty_results_returns_200(client, seeded_catalog):
    response = client.get(
        "/api/v1/products",
        params={"category_id": seeded_catalog["category"].id, "search": "Not exists"},
    )
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_special_chars_do_not_break_query(client, seeded_catalog):
    response = client.get(
        "/api/v1/products",
        params={"category_id": seeded_catalog["category"].id, "search": "!@#$%^&*()"},
    )
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_products_list_filters_only_visible_products(client, visibility_catalog):
    response = client.get(
        "/api/v1/products",
        params={"category_id": visibility_catalog["category"].id},
    )
    assert response.status_code == 200
    ids = {item["id"] for item in response.json()["items"]}
    assert visibility_catalog["visible_product"].id in ids
    assert visibility_catalog["hidden_by_status_product"].id not in ids
    assert visibility_catalog["hidden_by_stock_product"].id not in ids


def test_facets_returns_empty_list_for_empty_category(client, db_session):
    from app.models import Category
    import uuid

    empty = Category(id=str(uuid.uuid4()), name="Empty", slug="empty")
    db_session.add(empty)
    db_session.commit()
    response = client.get("/api/v1/catalog/facets", params={"category_id": empty.id})
    assert response.status_code == 200
    body = response.json()
    assert body["category_id"] == empty.id
    assert body["facets"] == []


def test_price_filter_applies(client, seeded_catalog):
    response = client.get(
        "/api/v1/products",
        params={
            "category_id": seeded_catalog["category"].id,
            "price_max": 16000,
            "sort": "price_asc",
        },
    )
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == seeded_catalog["products"][0].id


SELLER_1 = str(uuid.uuid4())
SELLER_2 = str(uuid.uuid4())


@pytest.fixture()
def rich_catalog(db_session, category):
    """Four products where every filter excludes at least one, and popularity order != rating order."""
    brand = CategoryFilter(id=str(uuid.uuid4()), category_id=category.id, name="Brand", slug="brand")
    brand.values.extend(FilterValue(id=str(uuid.uuid4()), value=v) for v in ("Apple", "Samsung", "Xiaomi"))
    color = CategoryFilter(id=str(uuid.uuid4()), category_id=category.id, name="Color", slug="color")
    color.values.extend(FilterValue(id=str(uuid.uuid4()), value=v) for v in ("Black", "White"))
    db_session.add_all([brand, color])

    spec = {
        # key: (brand, color, price, seller, rating, reserved)
        "A": ("Apple", "Black", 30000, SELLER_1, 1.0, 1),
        "B": ("Apple", "White", 50000, SELLER_1, 3.0, 9),
        "C": ("Samsung", "Black", 20000, SELLER_2, 5.0, 5),
        "D": ("Xiaomi", "Black", 10000, SELLER_2, 2.0, 0),
    }
    products = {}
    for key, (b, c, price, seller, rating, reserved) in spec.items():
        product, sku = _make_product(
            db_session, category_id=category.id, title=f"Phone {key}", price=price, stock=5
        )
        product.seller_id = seller
        product.rating = rating
        sku.reserved_quantity = reserved
        db_session.add_all(
            [
                ProductCharacteristic(product_id=product.id, name="Brand", value=b),
                ProductCharacteristic(product_id=product.id, name="Color", value=c),
            ]
        )
        products[key] = product
    db_session.commit()
    return {"category": category, "products": products}


def _ids(response, catalog):
    names = {p.id: key for key, p in catalog["products"].items()}
    return [names[item["id"]] for item in response.json()["items"]]


def _list(client, catalog, *params, **kwargs):
    return client.get(
        "/api/v1/catalog/products",
        params=[("filter[category_id]", catalog["category"].id), *params],
    )


def test_default_sort_is_popularity_not_rating(client, rich_catalog):
    default = client.get("/api/v1/catalog/products", params={"category_id": rich_catalog["category"].id})
    assert _ids(default, rich_catalog) == ["B", "C", "A", "D"]  # by popularity
    explicit = client.get(
        "/api/v1/catalog/products",
        params={"category_id": rich_catalog["category"].id, "sort": "popularity"},
    )
    assert _ids(explicit, rich_catalog) == ["B", "C", "A", "D"]
    by_rating = client.get(
        "/api/v1/catalog/products",
        params={"category_id": rich_catalog["category"].id, "sort": "rating"},
    )
    assert _ids(by_rating, rich_catalog) == ["C", "B", "D", "A"]  # rating is still available explicitly


def test_rating_sort_paginates_over_whole_selection(client, rich_catalog):
    page = client.get(
        "/api/v1/catalog/products",
        params={"category_id": rich_catalog["category"].id, "sort": "rating", "limit": 2, "offset": 1},
    )
    assert page.json()["total_count"] == 4
    assert _ids(page, rich_catalog) == ["B", "D"]


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ([("filter[price_min]", "15000"), ("filter[price_max]", "40000")], {"A", "C"}),
        ([("filter[price_min]", "35000")], {"B"}),
        ([("filter[seller_id]", SELLER_1)], {"A", "B"}),
        ([("filter[attributes][brand]", "Apple")], {"A", "B"}),
        ([("filter[attributes][brand]", "Apple"), ("filter[attributes][brand]", "Samsung")], {"A", "B", "C"}),
        ([("filter[attributes][brand][]", "Samsung"), ("filter[attributes][brand][]", "Xiaomi")], {"C", "D"}),
        ([("filter[attributes][brand]", "apple"), ("filter[attributes][color]", "Black")], {"A"}),
        (
            [("filter[seller_id]", SELLER_2), ("filter[price_max]", "15000"), ("filter[attributes][color]", "Black")],
            {"D"},
        ),
    ],
)
def test_published_catalog_filter_object_is_applied(client, rich_catalog, b2b_catalog, params, expected):
    response = _list(client, rich_catalog, *params)
    assert response.status_code == 200
    assert set(_ids(response, rich_catalog)) == expected
    assert response.json()["total_count"] == len(expected)
    # the selection is executed by B2B, not by B2C
    sent = dict(b2b_catalog.list_calls[-1])
    assert sent["category_id"] == rich_catalog["category"].id


def test_filter_object_overrides_flat_shortcuts_and_still_accepts_them(client, rich_catalog):
    flat = client.get(
        "/api/v1/catalog/products",
        params={"category_id": rich_catalog["category"].id, "price_max": 15000},
    )
    assert set(_ids(flat, rich_catalog)) == {"D"}
    mixed = client.get(
        "/api/v1/catalog/products",
        params={"category_id": rich_catalog["category"].id, "price_max": 15000, "filter[price_max]": 25000},
    )
    assert set(_ids(mixed, rich_catalog)) == {"C", "D"}


@pytest.mark.parametrize(
    "params",
    [
        [("filter[price_min]", "abc")],
        [("filter[price_max]", "-5")],
        [("filter[seller_id]", "not-a-uuid")],
        [("filter[category_id]", "not-a-uuid")],
        [("filter[unknown]", "1")],
        [("filter[attributes]", "red")],
    ],
)
def test_invalid_catalog_filter_returns_400(client, rich_catalog, params):
    response = client.get("/api/v1/catalog/products", params=params)
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_REQUEST"


def _facet_counts(response):
    return {
        facet["name"]: {v["value"]: v["count"] for v in facet["values"]}
        for facet in response.json()["facets"]
    }


def test_facets_are_recomputed_from_the_filtered_selection(client, rich_catalog):
    url, base = "/api/v1/catalog/facets", [("category_id", rich_catalog["category"].id)]
    unfiltered = _facet_counts(client.get(url, params=base))
    assert unfiltered == {
        "brand": {"Apple": 2, "Samsung": 1, "Xiaomi": 1},
        "color": {"Black": 3, "White": 1},
    }

    # Disjunctive for the selected attribute (canon facets example keeps sibling brand counts).
    black = _facet_counts(client.get(url, params=[*base, ("filter[attributes][color]", "Black")]))
    assert black == {
        "brand": {"Apple": 1, "Samsung": 1, "Xiaomi": 1},
        "color": {"Black": 3, "White": 1},
    }

    cheap = _facet_counts(client.get(url, params=[*base, ("filter[price_max]", "25000")]))
    assert cheap == {
        "brand": {"Apple": 0, "Samsung": 1, "Xiaomi": 1},
        "color": {"Black": 2, "White": 0},
    }

    seller = _facet_counts(client.get(url, params=[*base, ("filter[seller_id]", SELLER_1)]))
    assert seller["brand"] == {"Apple": 2, "Samsung": 0, "Xiaomi": 0}


def test_facets_ignore_products_b2b_does_not_show(client, rich_catalog, b2b_catalog):
    b2b_catalog.stock.update({s.id: 0 for s in rich_catalog["products"]["B"].skus})
    counts = _facet_counts(
        client.get("/api/v1/catalog/facets", params={"category_id": rich_catalog["category"].id})
    )
    assert counts["brand"]["Apple"] == 1
    assert counts["color"]["White"] == 0


def test_catalog_reads_live_b2b_data_not_b2c_tables(client, rich_catalog, b2b_catalog, db_session):
    products = rich_catalog["products"]
    sku_c = products["C"].skus[0]
    b2b_catalog.prices[sku_c.id] = 99000
    b2b_catalog.stock.update({s.id: 0 for s in products["D"].skus})
    response = client.get(
        "/api/v1/catalog/products",
        params={"category_id": rich_catalog["category"].id, "sort": "price_desc"},
    )
    assert _ids(response, rich_catalog) == ["C", "B", "A"]
    assert response.json()["items"][0]["min_price"] == 99000
    db_session.refresh(sku_c)
    assert sku_c.price == 20000 and products["D"].skus[0].active_quantity == 5


def test_price_comes_only_from_available_variants(client, db_session, category):
    product, cheap_sold_out = _make_product(
        db_session, category_id=category.id, title="Mixed phone", price=100, stock=0, sku_name="sold out"
    )
    db_session.add(SKU(id=str(uuid.uuid4()), product_id=product.id, name="in stock", price=40000, active_quantity=3))
    other, _ = _make_product(db_session, category_id=category.id, title="Other phone", price=25000, stock=2)
    db_session.commit()

    def query(**params):
        response = client.get(
            "/api/v1/catalog/products", params={"category_id": category.id, **params}
        )
        assert response.status_code == 200
        return response.json()["items"]

    by_id = {i["id"]: i for i in query(sort="price_asc")}
    assert by_id[product.id]["min_price"] == 40000  # not 100 from the sold-out SKU
    assert [i["id"] for i in query(sort="price_asc")] == [other.id, product.id]
    assert [i["id"] for i in query(sort="price_desc")] == [product.id, other.id]
    assert [i["id"] for i in query(price_max=1000)] == []
    assert [i["id"] for i in query(price_min=30000)] == [product.id]


def test_b2b_failure_is_an_error_not_an_empty_catalog(client, rich_catalog, b2b_catalog):
    b2b_catalog.unavailable = True
    for url, params in [
        ("/api/v1/catalog/products", {"category_id": rich_catalog["category"].id}),
        ("/api/v1/products", {"category_id": rich_catalog["category"].id, "sort": "rating"}),
        ("/api/v1/catalog/facets", {"category_id": rich_catalog["category"].id}),
    ]:
        response = client.get(url, params=params)
        assert response.status_code == 503, url
        assert response.json()["code"] == "B2B_UNAVAILABLE"
        assert "items" not in response.json()


@pytest.mark.parametrize("failure", ["status", "network"])
def test_http_failure_of_b2b_list_is_unavailable_not_empty(client, rich_catalog, monkeypatch, failure):
    def fake_get(url, params=None, headers=None, timeout=None):
        if failure == "network":
            raise httpx.ConnectError("down")
        return httpx.Response(500)

    monkeypatch.setattr(httpx, "get", fake_get)
    set_b2b_client(B2BClient())
    response = client.get("/api/v1/catalog/products", params={"category_id": rich_catalog["category"].id})
    assert response.status_code == 503
    assert response.json()["code"] == "B2B_UNAVAILABLE"


def test_http_catalog_client_calls_b2b_public_list(monkeypatch):
    sent = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        sent.update(url=url, params=params, headers=headers)
        return httpx.Response(200, json={"items": [], "total_count": 0, "limit": 5, "offset": 0})

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    monkeypatch.setattr(settings, "b2b_service_key", "svc-key")
    result = HttpB2BCatalogApi().list_products([("sort", "popular"), ("limit", "5")])
    assert result["total_count"] == 0
    assert sent["url"] == "http://b2b.test/api/v1/public/products"
    assert sent["headers"] == {"X-Service-Key": "svc-key"}
    assert sent["params"] == [("sort", "popular"), ("limit", "5")]


def test_empty_existing_category_is_200_and_nonexistent_is_404(client, db_session):
    empty = Category(id=str(uuid.uuid4()), name="Empty", slug="empty-cat")
    db_session.add(empty)
    db_session.commit()
    missing = str(uuid.uuid4())

    for url in ("/api/v1/catalog/products", "/api/v1/products"):
        ok = client.get(url, params={"category_id": empty.id})
        assert ok.status_code == 200
        assert ok.json() == {"items": [], "total_count": 0, "limit": 20, "offset": 0}
        by_filter = client.get(url, params={"filter[category_id]": empty.id})
        assert by_filter.status_code == 200
        for params in ({"category_id": missing}, {"filter[category_id]": missing}):
            not_found = client.get(url, params=params)
            assert not_found.status_code == 404
            assert not_found.json()["code"] == "NOT_FOUND"

    assert client.get("/api/v1/catalog/facets", params={"category_id": missing}).status_code == 404


def test_category_with_only_hidden_products_is_still_200(client, db_session, category):
    _make_product(db_session, category_id=category.id, title="Sold out", stock=0)
    response = client.get("/api/v1/catalog/products", params={"category_id": category.id})
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_b2b_only_category_is_200_empty_not_404(client, b2b_catalog):
    """Category exists in B2B but not in the B2C Category table → empty page, not 404."""
    remote_id = str(uuid.uuid4())
    b2b_catalog.remote_categories.add(remote_id)
    for url in ("/api/v1/catalog/products", "/api/v1/products"):
        response = client.get(url, params={"category_id": remote_id})
        assert response.status_code == 200, response.text
        assert response.json() == {"items": [], "total_count": 0, "limit": 20, "offset": 0}
    facets = client.get("/api/v1/catalog/facets", params={"category_id": remote_id})
    assert facets.status_code == 200
    assert facets.json()["category_id"] == remote_id
    assert facets.json()["facets"] == []


def test_nonempty_b2b_only_category_facets_from_visible_products(client, b2b_catalog):
    """Non-empty B2B-only category (no local CategoryFilter): facets appear for visible products."""
    remote_id = str(uuid.uuid4())
    b2b_catalog.remote_categories.add(remote_id)
    b2b_catalog.register_remote_variant(
        category_id=remote_id,
        title="Remote Black Phone",
        stock=3,
        price=5000,
        characteristics=[{"name": "color", "value": "Black"}, {"name": "brand", "value": "Acme"}],
    )
    b2b_catalog.register_remote_variant(
        category_id=remote_id,
        title="Remote White Phone",
        stock=2,
        price=6000,
        characteristics=[{"name": "color", "value": "White"}, {"name": "brand", "value": "Acme"}],
    )
    listed = client.get("/api/v1/catalog/products", params={"category_id": remote_id})
    assert listed.status_code == 200
    assert listed.json()["total_count"] == 2
    facets = client.get("/api/v1/catalog/facets", params={"category_id": remote_id})
    assert facets.status_code == 200
    counts = _facet_counts(facets)
    assert counts["brand"]["Acme"] == 2
    assert counts["color"]["Black"] == 1
    assert counts["color"]["White"] == 1


def test_facet_counters_honor_selected_characteristic_canon_form(client, rich_catalog):
    """Canon ``filters[brand]=Apple`` shrinks the list and non-brand facets; brand stays disjunctive.

    See ``flows/b2c-catalog-flows.md:67`` and facet example ``:154–174`` (Samsung count stays > 0).
    """
    cat = rich_catalog["category"].id
    listed = client.get(
        "/api/v1/catalog/products",
        params=[("category_id", cat), ("filters[brand]", "Apple")],
    )
    assert listed.status_code == 200
    assert set(_ids(listed, rich_catalog)) == {"A", "B"}
    assert listed.json()["total_count"] == 2

    selected = _facet_counts(
        client.get(
            "/api/v1/catalog/facets",
            params=[("category_id", cat), ("filters[brand]", "Apple")],
        )
    )
    assert selected["brand"]["Apple"] == 2
    assert selected["brand"]["Samsung"] == 1  # disjunctive: brand filter excluded for brand facet
    assert selected["brand"]["Xiaomi"] == 1
    assert selected["color"]["Black"] == 1
    assert selected["color"]["White"] == 1


@pytest.mark.parametrize(
    "params",
    [
        [("filters[brand]", "Apple")],
        [("brand", "Apple")],  # facets flat form
        [("filters", '{"brand":["Apple"]}')],
        [("filter[attributes][brand]", "Apple")],
    ],
)
def test_facet_filter_forms_all_accepted(client, rich_catalog, params):
    """All canon/protocols filter encodings must produce the same Apple selection facets."""
    cat = rich_catalog["category"].id
    response = client.get("/api/v1/catalog/facets", params=[("category_id", cat), *params])
    assert response.status_code == 200, params
    counts = _facet_counts(response)
    assert counts["brand"]["Apple"] == 2
    assert counts["color"]["Black"] == 1
    assert counts["color"]["White"] == 1


def test_invalid_filters_json_returns_400(client, rich_catalog):
    response = client.get(
        "/api/v1/catalog/facets",
        params=[("category_id", rich_catalog["category"].id), ("filters", "{not-json")],
    )
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_REQUEST"


def test_status_change_between_list_and_batch_hides_from_list_and_facets(
    client, rich_catalog, b2b_catalog
):
    """If status flips after list IDs and before batch, neither list nor facets include the product."""
    product_b = rich_catalog["products"]["B"]
    real_batch = b2b_catalog.batch_products

    def batch_with_race(product_ids):
        cards = real_batch(product_ids)
        out = []
        for card in cards:
            if card["id"] == product_b.id:
                flipped = dict(card)
                flipped["status"] = "BLOCKED"
                out.append(flipped)
            else:
                out.append(card)
        return out

    b2b_catalog.batch_products = batch_with_race  # type: ignore[method-assign]
    listed = client.get(
        "/api/v1/catalog/products",
        params={"category_id": rich_catalog["category"].id, "sort": "new"},
    )
    assert listed.status_code == 200
    assert product_b.id not in {i["id"] for i in listed.json()["items"]}

    facets = client.get(
        "/api/v1/catalog/facets", params={"category_id": rich_catalog["category"].id}
    )
    assert facets.status_code == 200
    counts = _facet_counts(facets)
    # Product B is Apple/White — must not inflate those counters after the race.
    assert counts["brand"]["Apple"] == 1
    assert counts["color"]["White"] == 0


def test_forwarded_cyrillic_attribute_filters_stay_distinct(client, db_session, category, b2b_catalog):
    """B2C→B2B filter forwarding must keep Cyrillic names distinct (no collapse to empty key)."""
    from app.models import ProductCharacteristic

    brand_prod, _ = _make_product(db_session, category_id=category.id, title="Brand Apple", price=1000, stock=2)
    shade_prod, _ = _make_product(db_session, category_id=category.id, title="Shade Apple", price=1100, stock=2)
    db_session.add_all(
        [
            ProductCharacteristic(product_id=brand_prod.id, name="Бренд", value="Apple"),
            ProductCharacteristic(product_id=shade_prod.id, name="Оттенок", value="Apple"),
        ]
    )
    db_session.commit()

    by_brand = client.get(
        "/api/v1/catalog/products",
        params=[("category_id", category.id), ("filter[attributes][Бренд]", "Apple")],
    )
    assert by_brand.status_code == 200
    assert [i["id"] for i in by_brand.json()["items"]] == [brand_prod.id]

    by_shade = client.get(
        "/api/v1/catalog/products",
        params=[("category_id", category.id), ("filter[attributes][Оттенок]", "Apple")],
    )
    assert by_shade.status_code == 200
    assert [i["id"] for i in by_shade.json()["items"]] == [shade_prod.id]

    # Characteristic filters are matched in B2C (facet synonyms), not narrowed by B2B name matching.
    assert not any(k.startswith("filters[") for k, _ in b2b_catalog.list_calls[-1])


def test_catalog_price_filter_uses_current_price_after_discount(
    client, seeded_catalog, b2b_catalog, db_session
):
    """B2C list max_price must match card current price (max(price−discount,0))."""
    product = seeded_catalog["products"][0]
    sku = seeded_catalog["skus"][0]
    # List price 10000 / discount 4000 → current 6000; must match max_price=7000.
    b2b_catalog.prices[sku.id] = 10000
    # FakeB2B discount comes from old_price − price on local SKU.
    sku.price = 10000
    sku.old_price = 14000  # discount 4000 in FakeB2B._card
    db_session.commit()

    hit = client.get("/api/v1/catalog/products", params={"max_price": 7000})
    assert hit.status_code == 200
    ids = {i["id"] for i in hit.json()["items"]}
    assert product.id in ids

    miss = client.get("/api/v1/catalog/products", params={"max_price": 5000})
    assert product.id not in {i["id"] for i in miss.json()["items"]}


def test_b2b_only_category_disjunctive_facets_keep_unselected_brand(client, b2b_catalog):
    """B2B-only category: filters[brand]=Apple must still list Samsung with a non-zero count."""
    remote_id = str(uuid.uuid4())
    b2b_catalog.remote_categories.add(remote_id)
    b2b_catalog.register_remote_variant(
        category_id=remote_id,
        title="Apple Phone",
        stock=2,
        price=5000,
        characteristics=[{"name": "brand", "value": "Apple"}],
    )
    b2b_catalog.register_remote_variant(
        category_id=remote_id,
        title="Samsung A",
        stock=2,
        price=4000,
        characteristics=[{"name": "brand", "value": "Samsung"}],
    )
    b2b_catalog.register_remote_variant(
        category_id=remote_id,
        title="Samsung B",
        stock=2,
        price=4500,
        characteristics=[{"name": "brand", "value": "Samsung"}],
    )
    facets = client.get(
        "/api/v1/catalog/facets",
        params=[("category_id", remote_id), ("filters[brand]", "Apple")],
    )
    assert facets.status_code == 200
    counts = _facet_counts(facets)
    assert counts["brand"]["Apple"] == 1
    assert counts["brand"]["Samsung"] == 2


def test_flat_brand_filter_consistent_between_facets_and_product_list(client, b2b_catalog):
    """Flat brand=Samsung on B2B-only category: list total_count matches facet Samsung count."""
    remote_id = str(uuid.uuid4())
    b2b_catalog.remote_categories.add(remote_id)
    b2b_catalog.register_remote_variant(
        category_id=remote_id,
        title="Apple Phone",
        stock=2,
        price=5000,
        characteristics=[{"name": "brand", "value": "Apple"}],
    )
    b2b_catalog.register_remote_variant(
        category_id=remote_id,
        title="Samsung A",
        stock=2,
        price=4000,
        characteristics=[{"name": "brand", "value": "Samsung"}],
    )
    b2b_catalog.register_remote_variant(
        category_id=remote_id,
        title="Samsung B",
        stock=2,
        price=4500,
        characteristics=[{"name": "brand", "value": "Samsung"}],
    )
    facets = client.get(
        "/api/v1/catalog/facets",
        params={"category_id": remote_id, "brand": "Samsung"},
    )
    assert facets.status_code == 200
    samsung_count = _facet_counts(facets)["brand"]["Samsung"]
    listed = client.get(
        "/api/v1/catalog/products",
        params={"category_id": remote_id, "brand": "Samsung"},
    )
    assert listed.status_code == 200
    assert listed.json()["total_count"] == samsung_count
    assert listed.json()["total_count"] == 2


@pytest.mark.parametrize("noise", ["utm_source", "_", "in_stock", "locale"])
def test_unknown_flat_query_keys_ignored_on_products_and_facets(client, rich_catalog, noise):
    """Pass8: flat x=v is an attribute filter only for known facet names; junk keys are silent no-ops."""
    cat = rich_catalog["category"].id
    base_list = client.get("/api/v1/catalog/products", params={"category_id": cat})
    assert base_list.status_code == 200
    base_total = base_list.json()["total_count"]
    assert base_total == 4

    base_facets = client.get("/api/v1/catalog/facets", params={"category_id": cat})
    assert base_facets.status_code == 200
    base_counts = _facet_counts(base_facets)

    noisy_list = client.get(
        "/api/v1/catalog/products",
        params={"category_id": cat, noise: "tg" if noise == "utm_source" else "1"},
    )
    assert noisy_list.status_code == 200
    assert noisy_list.json()["total_count"] == base_total

    noisy_facets = client.get(
        "/api/v1/catalog/facets",
        params={"category_id": cat, noise: "tg" if noise == "utm_source" else "1"},
    )
    assert noisy_facets.status_code == 200
    assert _facet_counts(noisy_facets) == base_counts


def test_canonical_unknown_attribute_filter_still_applies(client, rich_catalog):
    """Canonical filters[x] / filter[attributes][x] still filter even when x is unknown."""
    cat = rich_catalog["category"].id
    via_filters = client.get(
        "/api/v1/catalog/products",
        params=[("category_id", cat), ("filters[utm_source]", "tg")],
    )
    assert via_filters.status_code == 200
    assert via_filters.json()["total_count"] == 0

    via_deep = client.get(
        "/api/v1/catalog/products",
        params=[("category_id", cat), ("filter[attributes][utm_source]", "tg")],
    )
    assert via_deep.status_code == 200
    assert via_deep.json()["total_count"] == 0


def test_memory_facet_full_name_counts_and_filters(client, b2b_catalog):
    """«Объём памяти» facets + filters[memory] share the same key; value is not stripped to bare digits."""
    from app.catalog import _norm_key

    for name in ("Объём памяти", "Объем памяти", "память", "memory"):
        assert _norm_key(name) == "memory"
    assert _norm_key("оригинальный товар") == "original"

    remote_id = str(uuid.uuid4())
    b2b_catalog.remote_categories.add(remote_id)
    phone256 = b2b_catalog.register_remote_variant(
        category_id=remote_id,
        title="Mem 256",
        stock=2,
        price=5000,
        characteristics=[{"name": "Объём памяти", "value": "256"}],
    )[0]["id"]
    phone128 = b2b_catalog.register_remote_variant(
        category_id=remote_id,
        title="Mem 128",
        stock=2,
        price=4000,
        characteristics=[{"name": "Объём памяти", "value": "128"}],
    )[0]["id"]
    phone_gb = b2b_catalog.register_remote_variant(
        category_id=remote_id,
        title="Mem 256GB",
        stock=2,
        price=4500,
        characteristics=[{"name": "Объём памяти", "value": "256 ГБ"}],
    )[0]["id"]

    facets = client.get("/api/v1/catalog/facets", params={"category_id": remote_id})
    assert facets.status_code == 200
    counts = _facet_counts(facets)
    assert "memory" in counts
    assert counts["memory"]["256"] == 1
    assert counts["memory"]["128"] == 1
    assert counts["memory"]["256 ГБ"] == 1

    listed = client.get(
        "/api/v1/catalog/products",
        params=[("category_id", remote_id), ("filters[memory]", "256")],
    )
    assert listed.status_code == 200
    ids = {i["id"] for i in listed.json()["items"]}
    assert ids == {phone256}
    assert phone_gb not in ids

    listed_gb = client.get(
        "/api/v1/catalog/products",
        params=[("category_id", remote_id), ("filters[memory]", "256 ГБ")],
    )
    assert {i["id"] for i in listed_gb.json()["items"]} == {phone_gb}


def test_status_race_pagination_pages_do_not_overlap(client, rich_catalog, b2b_catalog, monkeypatch):
    """When batch drops a card mid-page, full re-scan keeps pages disjoint and total=visible."""
    from app.b2b_client import B2BClient

    products = rich_catalog["products"]
    cat = rich_catalog["category"].id
    # Cheapest under price_asc so the first B2B page includes the victim.
    victim = products["D"]
    real_batch = B2BClient.batch_public_products
    calls = {"n": 0}

    def flaky_batch(self, product_ids):
        cards = real_batch(self, product_ids)
        calls["n"] += 1
        if calls["n"] == 1 and victim.id in cards:
            cards = {k: v for k, v in cards.items() if k != victim.id}
            b2b_catalog.statuses[victim.id] = "BLOCKED"
        return cards

    monkeypatch.setattr(B2BClient, "batch_public_products", flaky_batch)
    page1 = client.get(
        "/api/v1/catalog/products",
        params={"category_id": cat, "limit": 2, "offset": 0, "sort": "price_asc"},
    )
    assert page1.status_code == 200
    ids1 = [i["id"] for i in page1.json()["items"]]
    total = page1.json()["total_count"]
    page2 = client.get(
        "/api/v1/catalog/products",
        params={"category_id": cat, "limit": 2, "offset": 2, "sort": "price_asc"},
    )
    assert page2.status_code == 200
    ids2 = [i["id"] for i in page2.json()["items"]]
    assert set(ids1).isdisjoint(set(ids2))
    assert victim.id not in ids1 and victim.id not in ids2
    assert page1.json()["total_count"] == page2.json()["total_count"] == total
    # 4 products − 1 blocked = 3 visible → pages of 2 cover them without duplicates.
    assert total == 3
    assert len(ids1) + len(ids2) == 3


def test_directory_facet_key_differs_from_name_counts_equal_listing(client, rich_catalog, db_session):
    """Facet key (slug ``storage``) ≠ characteristic name («Встроенная память»).

    Every product the facet counts for a value is listed when that value is selected, and the other
    facets are recounted over the same products (B2B-split catalog: matching happens in B2C).
    """
    from app.models import SKUCharacteristic

    category = rich_catalog["category"]
    storage = CategoryFilter(
        id=str(uuid.uuid4()), category_id=category.id, name="Встроенная память", slug="storage"
    )
    storage.values.extend(FilterValue(id=str(uuid.uuid4()), value=v) for v in ("256", "128"))
    db_session.add(storage)
    products = rich_catalog["products"]
    # A: product-level by display name; B: variant-level by display name; C: by slug; D: none.
    db_session.add(ProductCharacteristic(product_id=products["A"].id, name="Встроенная память", value="256"))
    sku_b = db_session.query(SKU).filter(SKU.product_id == products["B"].id).first()
    db_session.add(SKUCharacteristic(sku_id=sku_b.id, name="Встроенная память", value="256"))
    db_session.add(ProductCharacteristic(product_id=products["C"].id, name="storage", value="128"))
    db_session.commit()

    facets = client.get("/api/v1/catalog/facets", params={"category_id": category.id})
    assert facets.status_code == 200
    counts = _facet_counts(facets)
    assert counts["storage"] == {"256": 2, "128": 1}

    for value, expected in (("256", {"A", "B"}), ("128", {"C"})):
        for form in (f"filters[storage]", "filter[attributes][storage]", "filters[Встроенная память]"):
            listed = _list(client, rich_catalog, (form, value))
            assert listed.status_code == 200, listed.text
            assert set(_ids(listed, rich_catalog)) == expected, (form, value)
            assert listed.json()["total_count"] == len(expected)
        # Other facets are recounted over exactly the listed products.
        selected = client.get(
            "/api/v1/catalog/facets",
            params=[("category_id", category.id), ("filters[storage]", value)],
        )
        color_counts = _facet_counts(selected)["color"]
        expected_colors = {"Black": 0, "White": 0}
        spec_colors = {"A": "Black", "B": "White", "C": "Black", "D": "Black"}
        for key in expected:
            expected_colors[spec_colors[key]] += 1
        assert color_counts == expected_colors
