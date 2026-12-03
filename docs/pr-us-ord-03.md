# US-ORD-03 — mentor fixes (r2)

1. **Buyer vs worker.** Buyer `POST /orders/{id}/cancel` is allowed only from CREATED/PAID/ASSEMBLING/DELIVERING. If the order is already `CANCEL_PENDING`, the buyer gets **409** `CANCEL_NOT_ALLOWED` with `details.current_status` — they must not finish the in-progress cancel.
2. **Warehouse retry.** Completing unreserve after a failed first attempt is `retry_cancel_unreserve` (internal/worker). OpenAPI: worker retries with backoff; that path is separate from the buyer re-request.
3. **Unreserve still in B2B**, idempotent per `order_id`. First cancel: commit CANCEL_PENDING → unreserve → CANCELLED or stay PENDING.
