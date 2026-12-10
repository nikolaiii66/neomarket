## US-B2B-09 — приём событий модерации

`POST /api/v1/moderation/events` (alias `/api/v1/events/moderation`), `X-Service-Key` Moderation:

- `MODERATED` — статус `MODERATED`, блокирующая причина и замечания очищаются
- `BLOCKED` — `BLOCKED` или (при `hard_block`) `HARD_BLOCKED`; `blocking_reason_id` обязателен; замечания `field_reports[]` = `{field_name, comment, sku_id?}` сохраняются, `sku_id` виден в карточке продавца; `comment` обязателен, но пустая строка `""` допустима (как в OpenAPI, без minLength)
- `HARD_BLOCKED` терминален: ни `MODERATED`, ни мягкий `BLOCKED` его не меняют (и не порождают событий); мягкий `BLOCKED` можно повысить до `HARD_BLOCKED`; неполный decision body на уже hard-blocked → `400`, статус не трогаем; concurrent hard vs approve/soft — hard побеждает (process lock + conditional UPDATE)
- успех и точный повтор (`idempotency_key`) → `204` без тела
- невалидное тело (нет `occurred_at`, неверный uuid/тип, замечание без поля `comment`) → `400 {code: VALIDATION_ERROR}`, ничего не применяется
- на каждый `BLOCKED` (мягкий и жёсткий, при любом остатке) в B2C уходит `PRODUCT_BLOCKED`: `{event_type, idempotency_key, occurred_at, payload{product_id, reason}}` через outbox (topic `b2c_events`) → `POST {B2C_BASE_URL}/api/v1/b2b/events`; B2C снимает позиции из корзин; повтор события модерации не создаёт нового
- причина блокировки — общий справочник: карточки с одним `blocking_reason_id` не перезаписывают `title/comment` друг друга

### DoD tests

- `moderated_event_clears_blocking_data`
- `blocked_soft_saves_field_reports`
- `blocked_hard_sets_terminal_status`
- `hard_blocked_product_rejects_seller_edits`
- `duplicate_event_same_idempotency_key_no_side_effects`
- `missing_service_key_returns_401`

Дополнительно (фидбек ментора): доставка в B2C (soft/hard, со стоком), отсутствие повторной доставки, soft-после-hard, апгрейд soft→hard, `sku_id` замечания, изоляция причины между карточками, 400 на невалидные тела, empty remark `""`, incomplete decision на HARD_BLOCKED → 400, concurrent hard wins (`test_us_b2b_09_moderation_concurrency.py`). B2C: `soft_and_hard_block_remove_in_stock_cart_lines`.

GHA: `b2b-tests`, `b2c-tests`.

## Pass 15 — strict RFC 3339 `occurred_at`

One parser (`app/timeutil.parse_rfc3339`) in B2B, B2C and Moderation: ASCII digits only, offset hour ≤ 23 / minute ≤ 59, `T`/`Z` in any case, any fraction length, and second `60` only at 23:59:60 UTC (a real leap second). Everything else → 400 `VALIDATION_ERROR`, product unchanged.
Tests: `test_occurred_at_outside_rfc3339_returns_400_and_product_unchanged`, `test_valid_rfc3339_occurred_at_including_leap_second_is_accepted`.

## Pass 16 — RFC 3339 checked as a whole string; leap seconds only where they occur

`parse_rfc3339` (same module in all three services) matches the whole string (`fullmatch`: a trailing newline or space is a 400). A leap second `:60` is accepted only at 23:59:60 UTC at the end of a month in which one occurs (RFC 3339 §5.7 / Appendix D): up to the last month end already decided by IERS Bulletin C, exactly the 27 IERS dates (1972-06-30 … 2016-12-31); for months not yet announced, only a month end. Mid-month or non-IERS 23:59:60, and any `:60` before 1972, are 400 and leave the product unchanged.
Tests: new cases in `test_occurred_at_outside_rfc3339_returns_400_and_product_unchanged` and `test_valid_rfc3339_occurred_at_including_leap_second_is_accepted`.
