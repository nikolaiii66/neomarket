# US-ORD-03 — mentor fixes (r2)

1. **Buyer vs worker.** Buyer `POST /orders/{id}/cancel` is allowed only from CREATED/PAID/ASSEMBLING/DELIVERING. If the order is already `CANCEL_PENDING`, the buyer gets **409** `CANCEL_NOT_ALLOWED` with `details.current_status` — they must not finish the in-progress cancel.
2. **Warehouse retry.** Completing unreserve after a failed first attempt is `retry_cancel_unreserve` (internal/worker). OpenAPI: worker retries with backoff; that path is separate from the buyer re-request.
3. **Unreserve still in B2B**, idempotent per `order_id`. First cancel: commit CANCEL_PENDING → unreserve → CANCELLED or stay PENDING.

## Pass 15 — a partial B2B 409 does not complete the cancel

B2B 409 lists only the problem lines. Only `RESERVATION_NOT_FOUND` for **every** requested line counts as "already released". If only some lines are listed, the others are still held: B2C re-sends just those lines and needs a 200; otherwise the order stays `CANCEL_PENDING` and the worker retries. Any other reason (e.g. `RESERVATION_MISMATCH`) keeps `CANCEL_PENDING`.
Tests: `test_cancel_not_completed_while_b2b_409_lists_only_some_lines`, `test_cancel_completes_when_every_line_reports_reservation_not_found`.

## Pass 16 — retry releases what is still held

B2B's unreserve 409 lists each problem line with the quantity still `available` in the order's hold. The B2C client narrows the request to what B2B still holds and re-sends it: `RESERVATION_NOT_FOUND` drops the line, `RESERVATION_MISMATCH` with `0 < available < requested` releases exactly `available`. So when part of a line was already released, the background retry frees the remainder and the order becomes `CANCELLED`. A mismatch without a usable `available`, or any other reason, keeps `CANCEL_PENDING`.
Tests: `test_background_cancel_retry_releases_remainder_of_partially_released_line`, `test_cancel_retry_with_unusable_mismatch_stays_pending`.

## Pass 17 — remainder equal to an earlier release

* A narrowed request ("release what is still held") is a new release: B2C sends it with its own fresh `idempotency_key`, so B2B cannot answer it with the saved confirmation of an earlier release that had the same body.
* Success is concluded only from B2B's answer to the **full original** request: after a narrowed 200 the original request is sent again; B2B answers 200 to it only when nothing of the order is held. Otherwise its 409 shows what is still held and the order stays `CANCEL_PENDING` for the worker.
Tests: `test_cancel_releases_remainder_equal_to_an_earlier_release_that_b2b_journaled`, `test_cancel_stays_pending_while_b2b_answers_remainder_with_old_confirmation`; e2e on live B2B + B2C: `e2e/test_order_cancel_b2b.py::test_cancel_releases_remainder_equal_to_earlier_release_saved_by_b2b`.

## Pass 18 — CANCELLED only when the warehouse holds nothing for the order

Supersedes how pass 17 concluded success (B2B's answer to the full original request).

* After each release B2C **reads** what B2B still holds for the order and releases exactly that — also units beyond the order's quantities and SKUs the order does not contain. `CANCELLED` is written only after B2B reports no hold.
* If a release fails or the hold cannot be read, the order stays `CANCEL_PENDING` and the background retry finishes it.

Tests: `test_cancel_releases_units_held_beyond_the_order`, `test_cancel_with_extra_hold_stays_pending_until_nothing_is_held`; on live B2B + B2C: `e2e/test_order_cancel_b2b.py::test_cancel_releases_units_b2b_holds_beyond_the_order`.
