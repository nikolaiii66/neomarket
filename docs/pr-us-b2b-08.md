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

## Pass 17 — multi-SKU unreserve replay after a new reserve of one SKU

* The unreserve journal is kept **per line**: one record per (order, SKU, that SKU's reserve generation, normalized request). On a repeat every line is decided on its own — a line whose SKU was not reserved again since the request was applied is a replay and is not released again; a line whose SKU got a new reserve refers to a new hold and is released. Repeating "release A:1 + B:1" after a new reserve of only A releases only A's new hold; B's hold does not change. A full replay returns the saved 200.
* Optional `idempotency_key` in the unreserve body (extension, protocol body unchanged): the release is journaled under (order, key) instead of its body, so two different releases with identical bodies (e.g. the remaining 2 units after an earlier release of 2) stay distinct. Same key → saved 200; same key with another body → 409 `idempotency_conflict`. B2B never releases more than the order holds.
Tests: `test_two_sku_unreserve_replay_after_new_reserve_of_first_sku_keeps_second_hold`, `test_unreserve_idempotency_key_separates_identical_bodies`.

## Pass 18 — a repeated partial release never touches the previous remainder

* Every reserve is stored as a **lot** (`reservation_lots`: order, SKU, reserve key, generation, units still held). `reservations` stays the total per (order, SKU).
* A repeated unreserve only sees lots created **after** it was applied: hold 3, release 2 (1 left), reserve 1 more, repeat "release 2" → only the 1 new unit goes, the earlier remainder stays. Units are taken from the newest reserve first. A first-time release still needs its whole quantity (else 409).
* Optional `reserve_idempotency_key` in the unreserve body (extension): releases exactly what that reserve still holds and closes the key for good, also when the key is not known yet — a reserve that arrives after its own release gets `RESERVE_RELEASED`. Key of another order → 409.
* A reserve key does not expire while its units are held: a repeat after the 1 hour TTL replays the success instead of taking a second hold. The TTL still applies to keys that hold nothing.
* `GET /api/v1/inventory/orders/{order_id}/holds` (extension, B2C service key): what is held for the order right now, per reserve key. Holds taken before lots existed are adopted on first access.

Tests: `test_unreserve_replay_after_smaller_new_reserve_keeps_previous_remainder` (new reserve smaller than / equal to / larger than the first release, second SKU untouched), `test_unreserve_replay_does_not_spend_remainder_after_another_release`, `test_unreserve_by_reserve_key_releases_only_that_reserve`, `test_unreserve_by_unknown_reserve_key_blocks_late_reserve`, `test_expired_reserve_key_with_live_hold_does_not_reserve_twice`, `test_order_holds_requires_service_key_and_adopts_untracked_hold`.
