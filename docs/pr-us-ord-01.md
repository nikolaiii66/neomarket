# US-ORD-01 — mentor fixes (r2)

1. **Shortage + matching snapshot → RESERVE_FAILED.** When `items_snapshot` matches the cart, known shortfalls are not returned as cart 422; checkout proceeds to B2B reserve and returns 409 `RESERVE_FAILED` with per-line `failed_items`.
2. **Concurrent loser.** Before empty-cart / cart-validation errors, checkout re-reads the idempotency key and returns the winner’s order if it already committed (cart may already be cleared).
3. **Live reserve after released hold.** B2B reserve keys are bound to `(order_id, client key, epoch)`. Releasing a hold after a failed order write bumps the epoch so a replay cannot treat B2B’s cached confirmation as a live reservation.
4. **Price confirm via snapshot.** A matching `items_snapshot` at the current B2B price confirms checkout; a stale `unit_price_at_add` no longer blocks.
5. **Invalid body vs cart.** Malformed `OrderCreateRequest` bodies are 400 `INVALID_REQUEST` (OpenAPI BadRequest); cart/snapshot problems stay 422.
6. **B2B-only SKU.** Checkout `ensure_local_sku`s every line so a catalog SKU with no preloaded B2C rows can be added and ordered.
7. **Empty cart + snapshot.** Non-empty client snapshot against an empty cart is `CART_SNAPSHOT_MISMATCH` (cart changed), not “Cart is empty”.
