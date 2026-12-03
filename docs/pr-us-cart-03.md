# US-CART-03 — mentor fixes

1. **Live B2B data.** `B2BClient.enrich_skus` calls `POST {B2B_BASE_URL}/api/v1/public/products/batch` (`X-Service-Key`) on every cart read, add, patch, validate and checkout; price, `active_quantity`, status and images come from that response. Batch returns non-deleted cards (blocked / on-moderation / zero-stock included) so reasons stay accurate. Unknown local SKUs are resolved via `GET /api/v1/public/skus/{id}` and mirrored on successful add (shared cart+order dependency). B2B failure -> 503 `B2B_UNAVAILABLE`.
2. **Merge on login.** `POST /api/v1/auth/login` (email + password, optional `X-Session-Id`) merges the guest cart into the buyer cart, keeping MAX(quantity); `POST /cart/merge` remains as the explicit variant. `buyers.password_hash` (PBKDF2) is a new nullable column.
3. **Add only MODERATED; re-moderation.** Add requires a sellable MODERATED SKU with stock. An existing line whose product left MODERATED / was blocked is kept with `PRODUCT_ON_MODERATION` / `PRODUCT_BLOCKED` (not `OUT_OF_STOCK`). `/cart/validate` reports blocked/moderation as `PRODUCT_BLOCKED` (the enum has no moderation value).
4. **Qty change.** Missing cart line → 404; existing line with zero/insufficient stock → 409 `INSUFFICIENT_STOCK` (OpenAPI).
5. **400 for invalid cart bodies.** A body that fails validation on POST /cart/items, PATCH /cart/items/{sku_id} and /auth/login returns 400 `INVALID_REQUEST`.
6. **No nulls.** `updated_at` and `image` are omitted when absent; a SKU that vanished from B2B keeps the real `product_id` UUID (from the local mirror) and reason `PRODUCT_DELETED`.

Re-add rule (locked by `test_re_add_is_capped_by_available_stock`): the cart never holds more than the available stock, so a re-add is checked against `existing + added` and answers 409 `INSUFFICIENT_STOCK` otherwise.
