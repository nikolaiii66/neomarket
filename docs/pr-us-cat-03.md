# US-CAT-03 — mentor fixes (r2)

1. **Direct link vs list.** Catalog list still requires at least one in-stock SKU. `GET /api/v1/public/products/{id}` (B2B) and the B2C product card open moderated non-deleted products even when every variant is out of stock (`has_stock`/`in_stock=false`).
2. **Price / discount.** B2B `discount` is kopecks off the current price. B2C `old_price` is `price + discount` (or null). Card-level `price`/`old_price`/`discount` follow the cheapest in-stock SKU (or the cheapest SKU when fully OOS) so strikethrough is not inflated by a pricier discounted variant.
3. **ImageRef ordering.** Product and SKU images are sorted by B2B ordering, clamped to OpenAPI `minimum: 0`, reindexed `0..n-1`, with the first marked `is_main`.
