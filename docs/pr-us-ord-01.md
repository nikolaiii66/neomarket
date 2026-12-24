# US-ORD-01 — mentor fixes (r2)

1. **Shortage + matching snapshot → RESERVE_FAILED.** When `items_snapshot` matches the cart, known shortfalls are not returned as cart 422; checkout proceeds to B2B reserve and returns 409 `RESERVE_FAILED` with per-line `failed_items`.
2. **Concurrent loser.** Before empty-cart / cart-validation errors, checkout re-reads the idempotency key and returns the winner’s order if it already committed (cart may already be cleared).
3. **Live reserve after released hold.** B2B reserve keys are bound to `(order_id, client key, epoch)`. Releasing a hold after a failed order write bumps the epoch so a replay cannot treat B2B’s cached confirmation as a live reservation.
4. **Price confirm via snapshot.** A matching `items_snapshot` at the current B2B price confirms checkout; a stale `unit_price_at_add` no longer blocks.
5. **Invalid body vs cart.** Malformed `OrderCreateRequest` bodies are 400 `INVALID_REQUEST` (OpenAPI BadRequest); cart/snapshot problems stay 422.
6. **B2B-only SKU.** Checkout `ensure_local_sku`s every line so a catalog SKU with no preloaded B2C rows can be added and ordered.
7. **Empty cart + snapshot.** Non-empty client snapshot against an empty cart is `CART_SNAPSHOT_MISMATCH` (cart changed), not “Cart is empty”.

## Pass 15 — reserve and order use one snapshot; compensation never releases a paid order

1. On a same-key retry the saved line snapshot of the current hold (`PendingReserveRelease.items_json`) is used both for `reserve` and for the order lines, so a changed cart cannot make the hold differ from the order.
2. Compensation after a failed order write follows the worker protocol: CAS `HELD → RELEASING` first (the order write consumes the `HELD` row in its own transaction), checks that no order exists, then unreserves; an unconfirmed unreserve goes back to `HELD` for the worker. If the commit actually succeeded, nothing is released.
Tests: `test_retry_after_failure_with_changed_cart_reserves_and_orders_the_same_lines`, `test_compensation_after_uncertain_commit_never_releases_paid_order_hold`.

## Pass 16 — late reserve, parallel retries, confirmed lines

* **Late reserve completion.** Every release of an order-less hold (worker and compensation) is fenced: unreserve, then re-send the hold's reserve key, and unreserve again if B2B applied it now. B2B stores the reserve outcome (success, 409 refusal, release tombstone) under the key, so a reserve that B2B completes after B2C gave up can only replay — it never leaves a hold without an order or an outbox row. The reserve key is derived from `(order_id, epoch)` so the worker can fence from the pending row alone.
* **Parallel retries after a release.** The reserve epoch moves by compare-and-set from the epoch the attempt used: attempts that saw the same `RESERVE_RELEASED` all continue under ONE next key (one hold). A re-reserve after a release is taken only while a HELD pending row tracks it; the order write consumes only the row of the epoch it reserved. After a definite 409 the epoch also advances (the refusal is stored under the old key).
* **Confirmed lines.** The order is always written from the lines THIS request confirmed (cart priced by the B2B read that passed the snapshot check). If an earlier failed attempt with the same key still holds other quantities, that hold is released (fenced) and exactly the confirmed quantities are reserved; a hold of a still-running attempt is waited for.
* **Unchanged retry after the order exists.** A fresh pending row re-reads the order before taking new stock, and every reserve failure re-checks for the created order, so the same request gets that order instead of a warehouse refusal produced by a changed cart.
Tests: `test_reserve_completed_late_by_b2b_is_still_released`, `test_parallel_retries_after_release_reserve_once`, `test_retry_after_failure_orders_newly_confirmed_quantities`, `test_retry_after_failure_orders_newly_confirmed_price`, `test_parallel_retry_with_changed_cart_returns_created_order`.

## Pass 17 — late success answer for a released hold

* Before `PAID` the attempt re-sends the reserve key whose answer it got. B2B replays the stored success only while that hold was never released (any unreserve of the order tombstones the key → `RESERVE_RELEASED`). The order row then consumes the HELD pending row of exactly that epoch in the same transaction; a release must claim that row first, so no release can slip in between the check and `PAID`.
* If the hold is gone, the epoch is retired (CAS) and ONE new hold is taken under the next key, tracked by a HELD row; if stock is gone, the checkout fails without an order.
Test: `test_late_reserve_success_for_released_hold_never_pays_without_live_hold` (stock available → one live hold of the order's quantity; sold out → no order, no hold).

## Pass 18 — a PAID order is backed by exactly its positions and quantities

Supersedes the "re-send the reserve key" check of pass 17.

* Before `PAID` B2C **reads** what B2B holds for the order: exactly the order's lines under exactly the confirmed reserve key. Anything an earlier attempt left is released by its own key first; if B2B cannot answer, no order is written. The order stores the epoch of the reserve that backs it (`orders.reserve_epoch`).
* Every background or compensating release is addressed to one reserve key, so a release that arrives late cannot reduce a newer hold.
* HELD → RELEASING is one-way. If the answer to a release is lost, the hold is treated as gone: the row stays `RELEASING` until B2B confirms, and the next checkout attempt finishes that release and takes a new hold before `PAID`.
* A retry after the warehouse key expired leaves one hold: B2B replays keys whose units are still held, and B2C does not accept a hold larger than the order.

Tests (order status and warehouse hold are both checked): `test_late_release_of_previous_attempt_keeps_hold_of_paid_order`, `test_release_applied_with_lost_answer_during_checkout_never_leaves_paid_order_without_hold`, `test_retry_after_warehouse_key_expired_leaves_single_hold`, `test_checkout_releases_leftover_holds_of_the_order_before_paid`, `test_checkout_without_confirmed_hold_state_creates_no_order`, `test_repeat_that_reserved_after_order_was_cancelled_is_released_by_worker`; the three cases on live B2B + B2C over a faulty link: `e2e/test_order_checkout_b2b.py`.
