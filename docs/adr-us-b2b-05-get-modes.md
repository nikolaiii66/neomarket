# ADR: два режима GET карточки (US-B2B-05)

## Контекст

`GET /api/v1/products/{id}` должен отдавать seller-view (с `cost_price` / `reserved_quantity`, `blocking_reason`, `field_reports`) и отдельно обслуживать inter-service/B2C без sensitive-полей.

## Альтернативы

1. **Один view/handler с if по auth** (JWT vs `X-Service-Key`) — меньше файлов, но легко смешать поля и случайно отдать `cost_price`.
2. **Два view / два сериализатора** (`serialize_product` + `serialize_public_product`, seller route vs `/public/products`) — явное разделение контрактов.
3. **Permission-класс / policy object** — гибко, но избыточно для первой итерации B2B.

## Решение

Выбраны **два сериализатора и раздельные маршруты** (seller JWT → `ProductOut` / `ProductDetailResponse`, B2C service-key → public payload без sensitive).

## Критерии

- **Читаемость**: seller и public контракты не пересекаются в одном if-лабиринте.
- **Риск утечки**: `cost_price` / `reserved_quantity` / `blocking_reason` собираются только в seller-сериализаторе; public path физически не включает эти поля.

## Дополнение (фидбек ментора)

- **Один маршрут, три режима доступа**: `GET /products/{id}` по канону OpenAPI принимает seller JWT (владелец, полный `ProductDetailResponse`) или `X-Service-Key` (`ProductPublicResponse` без `cost_price`/`reserved_quantity`). Moderation (service key) читает любой существующий товар вне зависимости от статуса и остатков — нужно для снимка изменений; B2C (service key) подчиняется правилам витрины (`MODERATED`, не удалён, есть active stock), иначе 404.
- **Справочник причин vs решение**: `blocking_reasons` — справочник Moderation; строка создаётся один раз при первом упоминании (title/description берутся из `GET /api/v1/blocking-reasons` Moderation, при недоступности — нейтральный title) и больше не перезаписывается. Данные конкретного решения лежат в `products.moderator_comment` и `field_reports` (включая `sku_id`).

## Дополнение (seller card comment)

В `ProductDetailResponse` поле `blocking_reason.comment` — объяснение конкретного решения модератора (`product.moderator_comment`), а не текст из справочника причин. `title` остаётся справочным. Так две карточки с одной причиной и разными комментариями показывают разные explanations.
