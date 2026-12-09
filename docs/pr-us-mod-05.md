# US-MOD-05 — mentor fixes (r2)

**Queue claim must not revive HARD_BLOCKED under concurrency.**

`claim_next` now uses compare-and-set: only rows still `PENDING` become `IN_REVIEW`. If another writer moved the card to `HARD_BLOCKED` (or any non-PENDING status) after a stale PENDING read, the CAS loses and the claim returns no ticket — the hard decision stays irreversible.

## Pass 14 — undelivered hard block: upgraded DBs and orphan recovery

- **Upgraded DBs.** `ensure_columns` adds new columns with their scalar model default (`hard_block` → `false`), not NULL. At startup, `backfill_outbound_hard_block` copies `payload.hard_block` into the column. The backfill is idempotent.
- **EDITED handling.** PRODUCT_EDITED first fixes the flag on this card's undelivered BLOCKED rows. A NULL flag on a BLOCKED row counts as "possibly hard". EDITED therefore never resets a card that has an undelivered hard block (H1), even if the startup backfill did not run.
- **Orphan recovery.** While a hard block is undelivered, **any** hard block by the assigned moderator resends the **saved** body unchanged, then finalizes the card from it (comment, reason, remarks).
  - Approve and soft block get 409 `HARD_BLOCK_DELIVERY_PENDING` with `details.pending_decision`.
- **Lease lost before binding.** If the lease is lost between acquire and bind and the card is still IN_REVIEW, the response is 409 `*_WRONG_STATUS` with `details.reason = DECISION_IN_PROGRESS`. Nothing is persisted, and no call goes to B2B.

## Pass 15 — RFC 3339 datetimes in `/block` and ticket responses

Moderation columns use `UTCDateTime`; values read back from the DB are timezone-aware, so every `*_at` carries `Z`/offset.
Test: `test_block_and_ticket_responses_return_rfc3339_datetimes_with_offset`.
