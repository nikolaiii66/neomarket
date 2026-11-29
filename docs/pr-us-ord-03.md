# US-ORD-03 — mentor fixes

1. **Cancel states.** Buyer cancel is allowed in CREATED, PAID, ASSEMBLING and DELIVERING (and re-enters from CANCEL_PENDING). DELIVERED and CANCELLED stay 409 `CANCEL_NOT_ALLOWED` with `details.current_status`. The published cancel text lists CREATED/PAID/ASSEMBLING; DELIVERING was added per the mentor's reading of the orders flow, the after-delivery refusal is kept.
2. **Unreserve in B2B, idempotent.** Cancel follows the published algorithm: status -> CANCEL_PENDING (committed, in history), `POST {B2B}/api/v1/inventory/unreserve` `{order_id, items}` (X-Service-Key), success -> CANCELLED, any B2B failure (network, 5xx, 409) -> stays CANCEL_PENDING. B2B's unreserve is idempotent per `order_id`, so repeating it after CANCEL_PENDING (buyer retries cancel) never returns stock twice; B2C does not touch stock itself. History is `<status>, CANCEL_PENDING, CANCELLED`. Cart restore only after CANCELLED.
3. **Tests.** End-to-end checkout -> cancel verifies B2B stock (reserved, released once); the fake B2B unreserve is idempotent per order_id like the real one; HTTP adapter tests check the unreserve request and failure handling.
4. **Address.** Unset optional address fields (apartment, comment, region, ...) are omitted instead of `null` in order responses.

Not done: background worker that retries CANCEL_PENDING (a buyer retry of cancel does the same transition).
