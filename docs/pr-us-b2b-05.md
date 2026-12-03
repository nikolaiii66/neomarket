## US-B2B-05 — просмотр карточки товара и причин блокировки

Реализация канон-flow `view-product` (`GET /api/v1/products/{id}`):

- MODERATED: полный seller payload, `skus[].cost_price` / `reserved_quantity`, `blocking_reason=null`, `blocked=false`
- BLOCKED: `blocking_reason.title` + `field_reports[]`, `blocked=true`
- чужой / несуществующий товар → **404** (IDOR)
- поддержка всех 5 статусов state machine
- `field_reports[].sku_id` сохраняется и возвращается для замечаний к варианту (для замечаний к товару — `null`)
- справочная причина (`blocking_reason`: id/title/comment) хранится отдельно от данных решения (`moderator_comment`, `field_reports`); новое решение с той же причиной не меняет чужие карточки
- вложенные `skus[]` и `characteristics[]` — те же сериализаторы, что у US-B2B-01/02 (`SKUResponse`, `id` характеристик)
- чтение карточки сервисом: `GET /products/{id}` с `X-Service-Key` — Moderation видит товар в любом статусе вне витринной видимости, B2C — только по правилам видимости; seller JWT — проверка владельца

### DoD tests

- `get_moderated_product_returns_full_payload`
- `get_blocked_product_returns_blocking_reason_and_field_reports`
- `get_others_product_returns_404`
- `get_nonexistent_returns_404`

Дополнительно (фидбек ментора): `shared_reason_with_different_comments_does_not_cross_contaminate`, `reason_unknown_to_catalog_is_not_overwritten`, `field_report_keeps_sku_id`, `nested_sku_is_full_sku_response`, `moderation_reads_product_outside_storefront`, `storefront_service_read_follows_b2c_visibility`.

GHA: `b2b-tests`. Локально: `cd services/b2b && python3 -m pytest -q` → 53 passed.

### ADR — seller vs inter-service GET

Рассматривались: (1) один handler с if по JWT/`X-Service-Key`, (2) два сериализатора/маршрута, (3) permission-класс. Выбраны **два сериализатора** (`serialize_product` для seller JWT и `serialize_public_product` для B2C): читаемее, чем ветвление в одном view, и снижает риск утечки `cost_price` / `reserved_quantity` / `blocking_reason` в витринный ответ — эти поля собираются только в seller-сериализаторе.

Подробнее: `docs/adr-us-b2b-05-get-modes.md`.

### OpenAPI

Соответствует `URFU2026-NeoMarket/neomarket-protocols` `b2b/openapi.yaml` → `ProductDetailResponse` (`blocking_reason` nullable с `title`, `field_reports`, `blocked`). Отдельный protocols-PR не нужен — схема GET `/products/{id}` уже опубликована.

### Mentor follow-up — blocking_reason.comment

On a blocked seller card, `blocking_reason.comment` is the **moderator decision comment** for that product (not the catalog/dictionary description). `blocking_reason.title` stays the reference reason title. Two products with the same reason and different comments therefore show different `blocking_reason.comment` values.
