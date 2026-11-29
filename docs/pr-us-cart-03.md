# US-CART-03 — mentor fixes

1. **Live B2B data.** `B2BClient.enrich_skus` calls `POST {B2B_BASE_URL}/api/v1/public/products/batch` (`X-Service-Key`) on every cart read, add, patch, validate and checkout; price, `active_quantity`, status and images come from that response. The local B2C tables give only identity (sku -> product_id) and a last-known hint for lines B2B no longer returns. B2B failure -> 503 `B2B_UNAVAILABLE`.
2. **Merge on login.** `POST /api/v1/auth/login` (email + password, optional `X-Session-Id`) merges the guest cart into the buyer cart, keeping MAX(quantity); `POST /cart/merge` remains as the explicit variant. `buyers.password_hash` (PBKDF2) is a new nullable column.
3. **Add only MODERATED; re-moderation.** Add/patch require a live card with status MODERATED. An existing line whose product left MODERATED is kept with `is_available=false`, `unavailable_reason=PRODUCT_ON_MODERATION`, `line_total=0` and is excluded from `subtotal`/`total_amount`. `/cart/validate` reports it as `PRODUCT_BLOCKED` (the enum has no moderation value).
4. **400 for invalid cart bodies.** A body that fails validation on POST /cart/items, PATCH /cart/items/{sku_id} and /auth/login returns 400 `INVALID_REQUEST`.
5. **No nulls.** `updated_at` and `image` are omitted when absent; a SKU that vanished from B2B keeps the real `product_id` UUID (from the local mirror) and reason `PRODUCT_DELETED`.

Re-add rule (locked by `test_re_add_is_capped_by_available_stock`): the cart never holds more than the available stock, so a re-add is checked against `existing + added` and answers 409 `INSUFFICIENT_STOCK` otherwise.
