# US-CAT-01 — mentor fixes

1. **B2B is the source.** `GET /api/v1/catalog/products` and `/catalog/facets` no longer read B2C product tables. The page (filters, sort, pagination, `total_count`) comes from B2B `GET /api/v1/public/products` and card data (SKUs, characteristics, images) from `POST /api/v1/public/products/batch`, both with `X-Service-Key`. Any B2B error or timeout is `503 B2B_UNAVAILABLE`, never an empty page. Local tables only provide the category tree, `CategoryFilter` definitions and the buyer-side rating.
2. **Published `CatalogFilter`.** `filter[category_id|price_min|price_max|seller_id]` and `filter[attributes][name]=value` (repeat the key or use `[]` for several values) are pushed down to B2B. Flat `category_id/price_min/price_max` stay as shortcuts; the `filter[...]` object wins on conflict. Bad values and unknown keys are `400 INVALID_REQUEST`.
3. **Facets follow the selection.** The facets endpoint accepts the same `filter[...]` object and counts every `CategoryFilter` value (zeros included) over the products B2B returns for category + applied filters.
4. **Default sort is `popularity`** (B2B `popular`). `new`/`date_desc` map to `created_desc`; `price_*` go to B2B; `rating` (buyer-side data) and `discount_desc` are ranked in B2C over the whole B2B selection before pagination.
5. **Price from available variants only.** `min_price`, the price filter and price sorts use only SKUs with `active_quantity > 0` (B2B does the same in its list; the card serializer was fixed too).
6. **Category semantics (split DBs).** Existence is decided by **B2B** (`category_exists` / public list 404). A category that exists only in B2B (not in the B2C `Category` table) is still `200` with an empty page; unknown in B2B is `404 NOT_FOUND`. Local Category rows remain optional for display names and facet definitions.
7. **Characteristic names.** Filter keys keep Unicode letters (Cyrillic). Forwarding uses the original attribute name (`filters[Бренд]=…`). Matching is by `(name, value)` with shared aliases only for OpenAPI English keys (`brand`↔`Бренд`); distinct Cyrillic names never collapse to one empty key.

## Pass 15 — facet key ≠ characteristic name

A directory facet is keyed by `slug` (e.g. `storage`) while products may carry the display `name` («Встроенная память»). One synonym map (slug ↔ name per category) is used for facet counts, cross-facet counts and the product list; characteristic filters are matched in B2C on the whole B2B selection (not narrowed by B2B name matching), so every counted product is listed and `total_count` equals the facet count.
Test: `test_directory_facet_key_differs_from_name_counts_equal_listing`.
