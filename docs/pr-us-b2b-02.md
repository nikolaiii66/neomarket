## US-B2B-02 — добавление варианта товара (SKU)

Реализация канон-flow `add-sku` (`POST /api/v1/skus`):

- первый SKU: товар `CREATED` → `ON_MODERATION`, в outbox событие `PRODUCT_CREATED`, которое реально отправляется в Moderation
- SKU к товару `MODERATED`/`BLOCKED`: товар возвращается в `ON_MODERATION` и уходит `PRODUCT_EDITED` (blocking data сбрасываются)
- SKU к товару, уже находящемуся в `ON_MODERATION` (в т.ч. второй SKU): статус не меняется, событие не отправляется
- `HARD_BLOCKED` → `403`
- `images` необязательны (OpenAPI default `[]`); невалидное тело `images` → `422`
- `article` без ограничения длины (OpenAPI); outbox-relay доставляет pending-события после восстановления Moderation без действия продавца

### DoD tests

- `first_sku_transitions_product_to_on_moderation`
- `first_sku_emits_created_event_to_moderation`
- `second_sku_no_state_change`
- `add_sku_to_hard_blocked_returns_403`
- `missing_images_returns_201` / `empty_images_returns_201` / `invalid_image_body_returns_422`
- `article_longer_than_255_is_accepted_and_persisted`
- `pending_event_delivers_after_moderation_recovers_without_seller_action`

Схема SKU по `b2b/openapi.yaml`: `SKUCreate.name` (не `title`), `cost_price: null`, `discount`, `article`; `SKUResponse` с `name`, `discount`, `active_quantity`, `article`, `created_at`, `updated_at`, `id` характеристик.

GHA: workflow `b2b-tests`. Локально: `cd services/b2b && python3 -m pytest -q` → 47 passed.

### ADR — доставка CREATED в Moderation

Рассматривались: (1) синхронный POST в обработчике, (2) outbox-pattern, (3) fire-and-forget. Выбран **outbox**: если Moderation недоступна, создание SKU и переход статуса всё равно коммитятся, а доставка ретраится с тем же `idempotency_key`; для первой итерации достаточно одной таблицы и записи в той же транзакции, без блокировки кабинета продавца на сетевых сбоях. Синхронный POST отвергнут из‑за связанности availability; fire-and-forget — из‑за потери событий.

Критерии: поведение при недоступности Moderation; сложность реализации на первой итерации.

Подробнее: `docs/adr-us-b2b-02-moderation-event.md`.

### Формат события (обновлено по фидбеку ментора)

Событие соответствует `IncomingB2BEvent` из `moderation/openapi.yaml` и доставляется `POST {MODERATION_BASE_URL}/api/v1/b2b/events` с заголовком `X-Service-Key`:

```json
{
  "event_type": "PRODUCT_CREATED",
  "idempotency_key": "<uuid>",
  "occurred_at": "<date-time>",
  "payload": {
    "product_id": "<uuid>", "seller_id": "<uuid>", "category_id": "<uuid>",
    "queue_priority": 3,
    "json_after": { "title": "...", "skus": [ ... ] }
  }
}
```

`PRODUCT_EDITED` дополнительно содержит `payload.json_before`. Outbox хранит тело события; после коммита relay (`app/outbox.py`) доставляет его, `202`/`409` считаются доставкой, при сбое событие остаётся pending и повторяется с тем же `idempotency_key`.

## Pass 15 — SKU added while ON_MODERATION restarts the review

The status stays `ON_MODERATION`, but the card under review changed: B2B bumps the product version (`updated_at`, always strictly increasing) and emits `PRODUCT_EDITED` (json_before/json_after). Moderation returns the ticket to `PENDING`; an approve of the version without the new SKU gets 409. Same reason as canon `flows/b2b-flows.md:262` — a new SKU must not reach the storefront without moderation.
Tests: `test_second_sku_keeps_on_moderation_and_restarts_review`, `test_stale_approve_after_sku_added_during_review_is_refused`, e2e `test_second_sku_during_review_restarts_review_and_old_approve_is_refused`.
