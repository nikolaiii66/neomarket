# US-MOD-03 — mentor fixes (r2)

**Refuse approve when a seller edit is saved but `PRODUCT_EDITED` is not delivered yet.**

1. **B2B.** `apply_moderation_event(MODERATED)` checks the moderation outbox: if an undelivered `PRODUCT_EDITED` exists for the product, respond **409** `product_edited_pending` and leave status as-is (`ON_MODERATION`). That stops publishing an unreviewed card while Moderation still holds a stale IN_REVIEW assignment.
2. **Moderation.** When B2B returns that conflict, approve rolls back and responds **409** `PRODUCT_CHANGED` (ticket stays IN_REVIEW). Other B2B failures remain `B2B_EVENT_FAILED` / 500.

## Pass 15 — a decision belongs to the review it was made in

1. **Moderation.** The saved undelivered decision is reused (same idempotency key, lost-ack retry) only within the same review: reviewed product version (`json_after.updated_at`) + the claim (`claimed_at`, assignee). After an edit or a re-issue the old row is superseded and the new decision is sent with the new `expected_updated_at` and a new key.
2. **B2B.** Every seller change of a card in moderation (title/description, SKU added — including while `ON_MODERATION`) bumps the version strictly and emits `PRODUCT_EDITED`, so the `expected_updated_at` CAS refuses an approve of the older version.
Tests: `test_old_undelivered_approve_is_not_resent_for_reissued_card_with_new_version`, B2B `test_stale_approve_after_sku_added_during_review_is_refused`, e2e `test_second_sku_during_review_restarts_review_and_old_approve_is_refused`.
