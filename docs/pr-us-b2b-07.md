## US-B2B-07 — каталог товаров для B2C (service-to-service)

Реализация канон-flow `catalog-for-b2c`:

- `GET /api/v1/public/products` + `X-Service-Key` → страница `{items, total_count, limit, offset}`; `items` — `ProductPublicShortResponse` (`id, title, slug, status, category_id, min_price, cover_image, created_at`). Только `MODERATED`, `deleted=false`, есть доступный остаток
- фильтры и сортировка применяются **до** пагинации, `total_count` — число совпадений: `category_id` (с подкатегориями), `search` (≥3 символов, по title/description), `min_price`/`max_price` (по минимальной цене доступных SKU), `seller_id`, `filters[<name>]=v` (deepObject; значения одного ключа — OR, разные ключи — AND; по характеристикам товара и SKU, имя в snake_case); `sort`: `created_desc` (по умолчанию), `price_asc`, `price_desc`, `popular` (по суммарному reserved_quantity — прокси популярности)
- `POST /api/v1/public/products/batch` (`product_ids` обязателен, ≤100) и `GET /public/products/{id}` → `ProductPublicResponse` (`seller_id, status, created_at, updated_at`; SKU: `name, discount, active_quantity, article`; у характеристик товара и SKU `id`). Batch — только publishable (как GET catalog): без ON_MODERATION / BLOCKED / OOS; порядок запроса, без дублей и без 404 на скрытые
- `POST /api/v1/public/products/cart-batch` — отдельный cart enrichment: non-deleted cards включая blocked / on-moderation / zero-stock (B2C labels reasons)
- расширение вне канона: `?ids=` сужает каталог до списка id
- ответ без `cost_price` и `reserved_quantity`
- без ключа → `401`

### DoD tests

- `catalog_returns_moderated_in_stock_products`
- `catalog_excludes_hard_blocked`
- `catalog_missing_service_key_returns_401`
- `catalog_response_has_no_cost_price`
- `batch_ids_returns_visible_subset`

Дополнительно (фидбек ментора): `catalog_excludes_deleted_and_zero_stock_products`, `catalog_pagination_reports_total_count`, `catalog_sort_changes_first_page_and_defaults_to_created_desc`, `catalog_filters_by_category_search_price_and_seller`, `catalog_filters_by_characteristics`, `batch_validates_product_ids`; `batch_ids_returns_visible_subset` теперь ходит через POST.

GHA: `b2b-tests`. Локально: `cd services/b2b && python3 -m pytest -q` → 59 passed.

### ADR — разграничение режимов

Рассматривались: (1) один URL с if по JWT/`X-Service-Key`, (2) два отдельных URL, (3) два view + permission на одном path. Выбраны **два URL** (`/api/v1/products` seller vs `/api/v1/public/products` B2C) и отдельные сериализаторы: минимальный риск утечки sensitive-полей в витрину и проще добавлять новый режим отдельным prefix, не раздувая общий handler.

Подробнее: `docs/adr-us-b2b-07-catalog-modes.md`.

### OpenAPI

Соответствует `neomarket-protocols` `b2b/openapi.yaml` (Public Catalog: list + batch). Отдельный protocols-PR не нужен.

### Mentor follow-up — Cyrillic brand filter

`filters[brand]=…` matches products whose characteristic name is the canon Cyrillic **"Бренд"** (and similarly Память/memory, Цвет/color). Keys are casefolded and aliased; ASCII-only normalization that wiped Cyrillic is removed.

## Pass 15 — RFC 3339 datetimes in every response

All `DateTime(timezone=True)` columns use `UTCDateTime` (`app/timeutil.py`): stored as UTC, read back timezone-aware, so `created_at`/`updated_at` in the public list, `batch`, `cart-batch` and card responses always carry `Z`/offset (SQLite used to return naive values).
Test: `test_catalog_list_and_batches_return_rfc3339_datetimes_with_offset`.
