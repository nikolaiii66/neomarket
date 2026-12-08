# US-CAT-03 — mentor fixes (r2)

1. **Direct link vs list.** Catalog list still requires at least one in-stock SKU. `GET /api/v1/public/products/{id}` (B2B) and the B2C product card open moderated non-deleted products even when every variant is out of stock (`has_stock`/`in_stock=false`).
2. **Price / discount (canon).** B2B list `price` is pre-discount; buyer current = `max(price − discount, 0)`; strikethrough `old_price` = list `price` when discount > 0 (`flows/b2b-flows.md:190–196`, `flows/b2c-catalog-flows.md:333–339`). Card-level fields follow the cheapest *in-stock* SKU by current price (or cheapest SKU when fully OOS). Empty-SKU moderated cards still open (`has_stock=false`) — no buy path.
3. **ImageRef.** URLs are trimmed; relative paths resolve via `B2B_PUBLIC_MEDIA_BASE_URL`; only valid `http(s)` URLs with host are kept (invalid dropped + logged, ordering reindexed `0..n-1`, first `is_main`).
