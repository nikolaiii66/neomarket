# US-MOD-03 — mentor fixes (r2)

**Refuse approve when a seller edit is saved but `PRODUCT_EDITED` is not delivered yet.**

1. **B2B.** `apply_moderation_event(MODERATED)` checks the moderation outbox: if an undelivered `PRODUCT_EDITED` exists for the product, respond **409** `product_edited_pending` and leave status as-is (`ON_MODERATION`). That stops publishing an unreviewed card while Moderation still holds a stale IN_REVIEW assignment.
2. **Moderation.** When B2B returns that conflict, approve rolls back and responds **409** `PRODUCT_CHANGED` (ticket stays IN_REVIEW). Other B2B failures remain `B2B_EVENT_FAILED` / 500.
