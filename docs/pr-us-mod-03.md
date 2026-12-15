# US-MOD-03 — mentor fixes (r2)

**Refuse approve when a seller edit is saved but `PRODUCT_EDITED` is not delivered yet.**

1. **B2B.** `apply_moderation_event(MODERATED)` checks the moderation outbox: if an undelivered `PRODUCT_EDITED` exists for the product, respond **409** `product_edited_pending` and leave status as-is (`ON_MODERATION`). That stops publishing an unreviewed card while Moderation still holds a stale IN_REVIEW assignment.
2. **Moderation.** When B2B returns that conflict, approve rolls back and responds **409** `PRODUCT_CHANGED` (ticket stays IN_REVIEW). Other B2B failures remain `B2B_EVENT_FAILED` / 500.

## Pass 15 — a decision belongs to the review it was made in

1. **Moderation.** The saved undelivered decision is reused (same idempotency key, lost-ack retry) only within the same review: reviewed product version (`json_after.updated_at`) + the claim (`claimed_at`, assignee). After an edit or a re-issue the old row is superseded and the new decision is sent with the new `expected_updated_at` and a new key.
2. **B2B.** Every seller change of a card in moderation (title/description, SKU added — including while `ON_MODERATION`) bumps the version strictly and emits `PRODUCT_EDITED`, so the `expected_updated_at` CAS refuses an approve of the older version.
Tests: `test_old_undelivered_approve_is_not_resent_for_reissued_card_with_new_version`, B2B `test_stale_approve_after_sku_added_during_review_is_refused`, e2e `test_second_sku_during_review_restarts_review_and_old_approve_is_refused`.

## Pass 16 — a started decision belongs to the review it started in

Approve/decline capture the review (reviewed version, claim time, moderator) when the request first reads the card. The re-read inside the decision, the decision-lease CAS and the final CAS all require the card to still be in THAT review (`claimed_at` in the WHERE clause). If the seller edited the product and the card was issued again — even to the same moderator — the started request gets 409 `PRODUCT_CHANGED` (`REVIEW_INTERRUPTED`, canon «Товар изменился (EDITED) во время review») and nothing is sent to B2B; a new approve in the new review works as usual.
Test: `test_started_approve_is_refused_after_edit_and_reissue_to_same_moderator` (ticket and product routes).

## Pass 17 — edit between saving the decision and its re-read

* After the decision row is committed the service re-reads card and row by id (`_reread_bound_decision`) instead of refreshing ORM objects. If a seller edit reset the review and deleted the undelivered row → 409 `PRODUCT_CHANGED` (`REVIEW_INTERRUPTED`); if the product was deleted → 404. Nothing is sent to B2B; cleanup of the lease / inflight flag works by ids.
Test: `test_edit_between_saving_decision_and_its_reread_returns_409_and_sends_nothing` (EDITED / DELETED × ticket / product route).
