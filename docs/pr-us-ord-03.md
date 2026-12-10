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
