# US-MOD-05 — mentor fixes (r2)

**Queue claim must not revive HARD_BLOCKED under concurrency.**

`claim_next` now uses compare-and-set: only rows still `PENDING` become `IN_REVIEW`. If another writer moved the card to `HARD_BLOCKED` (or any non-PENDING status) after a stale PENDING read, the CAS loses and the claim returns no ticket — the hard decision stays irreversible.
