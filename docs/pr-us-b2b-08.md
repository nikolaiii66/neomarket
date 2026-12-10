## US-B2B-08 — резервирование и снятие резерва SKU

Реализация канон-flow `reserve-sku`:

- `POST /api/v1/inventory/reserve` — all-or-nothing, `idempotency_key` (TTL 1 час), ответ `200 {order_id, status: RESERVED, reserved_at}`
- `POST /api/v1/inventory/unreserve` — компенсация, ответ `200 {order_id, status: UNRESERVED, processed_at}`
- количества одного SKU в запросе суммируются и сверяются с одним доступным остатком
- `409` при нулевом остатке (`OUT_OF_STOCK`), при положительном но недостаточном (`INSUFFICIENT_STOCK`) и для SKU заблокированного/удалённого товара (`PRODUCT_BLOCKED`, даже при остатке); смешанные причины — `RESERVE_CONFLICT`; в `details.skus` — список проблемных SKU `{sku_id, reason, requested, available}`; ничего не резервируется
- при `active_quantity → 0` — outbox-событие `SKU_OUT_OF_STOCK` в формате B2C `B2BEvent` (`idempotency_key`, `occurred_at`, `payload{sku_id, product_id, available_quantity}`), доставка `POST {B2C_BASE_URL}/api/v1/b2b/events` с `X-Service-Key`; фоновый outbox relay и ручной `relay_pending_outbox` доставляют pending без нового B2B write; B2C принимает событие на том же пути (вместе с `PRODUCT_BLOCKED` / hard / deleted)
- конкуренция: процессный lock + защищённые `UPDATE ... WHERE stock - reserved >= qty` (работает на SQLite, где `FOR UPDATE` — no-op); одинаковый `idempotency_key` из параллельных запросов — один резерв, проигравший получает сохранённый `200`

### DoD tests

- `reserve_all_skus_succeeds`
- `partial_insufficient_stock_returns_409_all_rollback`
- `idempotent_reserve_returns_200_without_double_deduction`
- `sku_out_of_stock_event_emitted`
- `unreserve_restores_quantities`

Дополнительно (фидбек ментора): `reserve_sums_duplicate_sku_quantities`, `reserve_blocked_product_returns_409_even_with_stock`, `reserve_conflict_lists_all_problem_skus_and_reserves_nothing`, `unreserve_conflict_lists_problem_skus`, `sku_out_of_stock_is_delivered_to_b2c`, `reserve_unique_key_conflict_returns_stored_success`, `reserve_idempotency_key_expires_after_ttl`, `pending_b2c_event_delivers_after_outage_without_new_b2b_traffic`, `reserve_zero_stock_returns_409_out_of_stock`, а также конкурентные тесты `test_us_b2b_08_inventory_concurrency.py` (файловая SQLite). B2C: `tests/test_us_b2b_events_ingest.py`.

GHA: `b2b-tests`, `b2c-tests`.

### ADR — all-or-nothing

Рассматривались: (1) одна транзакция + `SELECT FOR UPDATE`, (2) оптимистическая блокировка с retry, (3) двухфазный commit. Выбрана **одна транзакция + защищённые UPDATE** (`FOR UPDATE` остаётся для БД, где он работает): при конкурентных checkout по одному SKU double-sell последнего остатка исключается; реализация проще 2PC/retry-оркестрации — validate всех позиций, затем apply, иначе 409 без частичных резервов. Идемпотентность — отдельно по `idempotency_key`.

Подробнее: `docs/adr-us-b2b-08-reserve-atomicity.md`.

### OpenAPI

Соответствует `neomarket-protocols` `b2b/openapi.yaml` → `/api/v1/inventory/reserve` и `/unreserve`. Отдельный protocols-PR не нужен.

## Pass 15 — partial unreserve replay is idempotent per order

The unreserve journal key is `(order_id, reservation generation, normalized request)`; items are summed per SKU and sorted before hashing, so a replay after another operation, with reordered or split lines, returns the stored result and never releases twice. A new reserve starts a new generation.
Tests: `test_partial_unreserve_replay_after_other_operation_does_not_release_twice`, `test_partial_unreserve_replay_with_reordered_or_split_items_does_not_release_twice`.

## Pass 16 — reserve generation per SKU; reserve refusals are stored under the key

The unreserve journal key is `(order_id, normalized request, reserve generation of each SKU in the request)`. Only a reserve of a SKU bumps that SKU's generation, so an extra reserve of OTHER positions of the same order no longer turns a replay of an applied unreserve into a new operation, while a hold re-created for the same SKU after its release can still be released.
A reserve refused with 409 before any stock change (`OUT_OF_STOCK` / `INSUFFICIENT_STOCK` / `PRODUCT_BLOCKED`) is now stored under its `idempotency_key` like a success: a duplicate or late copy of that request gets the same 409 and can never reserve afterwards (B2C uses this to fence releases, see ORD-01).
Tests: `test_partial_unreserve_replay_after_reserve_of_other_skus_does_not_release_twice`, `test_unreserve_still_releases_hold_created_by_new_reserve_of_same_sku`.
