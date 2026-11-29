# US-CAT-03 — mentor fixes

1. **ImageRef.** Product and SKU `images` are arrays of `{id, url, alt, ordering, is_main}` (required: `id`, `url`, `ordering`). When B2B has no image id, a stable UUID is derived from the URL. `image` (main URL) stays as a convenience field.
2. **Fresh B2B card.** `GET /api/v1/products/{id}` and `/catalog/products/{id}` read `GET {B2B}/api/v1/public/products/{id}` (X-Service-Key) on every request. B2B 404 (not MODERATED, blocked, deleted, nothing in stock) is a 404 for the buyer, so approve/block in B2B is visible immediately; B2B failure is 503 `B2B_UNAVAILABLE`, never 404. B2C tables only supply the category name and the buyer-side rating. The local product serializers were removed.
3. **min_price.** `min_price`/`price` take only SKUs with `available_quantity > 0`; unavailable SKUs stay in `skus` with `in_stock=false`. Card discount/old_price also consider available SKUs only.
