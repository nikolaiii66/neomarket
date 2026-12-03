# ADR: доставка события CREATED в Moderation (US-B2B-02)

## Контекст

При первом SKU товар переходит в `ON_MODERATION` и должен уведомить Moderation событием `CREATED` с `X-Service-Key` и `idempotency_key`.

## Альтернативы

1. **Синхронный POST** в обработчике `POST /skus` — сразу HTTP в Moderation. Просто, но при недоступности Moderation падает создание SKU или нужен сложный retry в request-path.
2. **Outbox-pattern** — пишем событие в ту же транзакцию, что и SKU; отдельный воркер/релей доставляет с retry и тем же `idempotency_key`.
3. **Fire-and-forget** — фоновый POST без гарантий. Легко сломать очередь модерации при сбое сети.

## Решение

Выбран **outbox** (`outbox_events` + payload с `idempotency_key` и заголовком `X-Service-Key`).

## Критерии

- **Если Moderation недоступна**: SKU и переход статуса всё равно коммитятся; доставка откладывается и повторяется без потери события.
- **Сложность первой итерации**: одна таблица + запись в транзакции; релей можно добавить отдельно, не блокируя кабинет продавца.

## Дополнение (фидбек ментора)

Outbox теперь не только пишется, но и доставляется: `app/outbox.py` после коммита отправляет `PRODUCT_CREATED` / `PRODUCT_EDITED` в `POST /api/v1/b2b/events` Moderation (`X-Service-Key`, тело по `moderation/openapi.yaml`). Доставка best-effort и не блокирует ответ продавцу; при ошибке событие остаётся pending и повторяется с тем же `idempotency_key` (порядок по товару сохраняется — relay останавливается на первом сбое).

## Дополнение (повторный фидбек ментора)

Фоновый **outbox relay** (`start_outbox_relay` в lifespan, интервал `OUTBOX_RELAY_INTERVAL_SECONDS`) периодически вызывает `relay_pending_outbox`: после временного сбоя Moderation событие `PRODUCT_CREATED` доставляется без повторного действия продавца. `images` у SKU необязательны; невалидное тело → 422; `article` без `maxLength` персистится как Text.
