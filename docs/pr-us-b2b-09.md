## US-B2B-09 — приём событий модерации

`POST /api/v1/moderation/events` (alias `/api/v1/events/moderation`), `X-Service-Key` Moderation:

- `MODERATED` — статус `MODERATED`, блокирующая причина и замечания очищаются
- `BLOCKED` — `BLOCKED` или (при `hard_block`) `HARD_BLOCKED`; `blocking_reason_id` обязателен; замечания `field_reports[]` = `{field_name, comment, sku_id?}` сохраняются, `sku_id` виден в карточке продавца
- `HARD_BLOCKED` терминален: ни `MODERATED`, ни мягкий `BLOCKED` его не меняют (и не порождают событий); мягкий `BLOCKED` можно повысить до `HARD_BLOCKED`
- успех и точный повтор (`idempotency_key`) → `204` без тела
- невалидное тело (нет `occurred_at`, неверный uuid/тип, замечание без `comment`) → `400 {code: VALIDATION_ERROR}`, ничего не применяется
- на каждый `BLOCKED` (мягкий и жёсткий, при любом остатке) в B2C уходит `PRODUCT_BLOCKED`: `{event_type, idempotency_key, occurred_at, payload{product_id, reason}}` через outbox (topic `b2c_events`) → `POST {B2C_BASE_URL}/api/v1/b2b/events`; повтор события модерации не создаёт нового
- причина блокировки — общий справочник: карточки с одним `blocking_reason_id` не перезаписывают `title/comment` друг друга

### DoD tests

- `moderated_event_clears_blocking_data`
- `blocked_soft_saves_field_reports`
- `blocked_hard_sets_terminal_status`
- `hard_blocked_product_rejects_seller_edits`
- `duplicate_event_same_idempotency_key_no_side_effects`
- `missing_service_key_returns_401`

Дополнительно (фидбек ментора): доставка в B2C (soft/hard, со стоком), отсутствие повторной доставки, soft-после-hard, апгрейд soft→hard, `sku_id` замечания, изоляция причины между карточками, 400 на невалидные тела.

GHA: `b2b-tests`. Локально: `cd services/b2b && python3 -m pytest -q`.
