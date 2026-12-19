# EDGE 2.0 — Equal structural development integration (local schema 036)

**19 December 2026 · GO for local operator acceptance.** Base source `1e0739f602c0215d4923bffec73de15ec853edff` with the accepted, uncommitted unified MSS V1.5.6 changes. The isolated preview is on port 18951. Production was untouched. No commit, push, deployment or production alert was performed.

## Implementation

- Structure Breadth uses HH, HL, LH, LL, EH and EL. The global card has three two-column rows with neutral slate for equal levels. The group badges, expanded member filter and confirmed-development links use the same six-category data. The named Group Workspace displays the matching six-category summary, shows equal-only developments neutrally, and links uniquely matched confirmed evidence to the sealed checkpoint. The existing earlier-development evidence remains available.
- The shared breadth projection continues to count each canonical instrument once, using its latest confirmed development in the selected period. Group percentages use total saved membership. The global denominator deduplicates overlapping memberships. Existing evidence coverage and confirmation boundaries are preserved. Developing pivots and initial HIGH/LOW anchors are excluded.
- Confirmed EH/EL use the existing Structural Development preference and delivery pipeline. The persisted native development identity is the common Inbox/outbox/push deduplication key. A successful forward CEL publication must independently resolve exactly one confirmed equal turn with its original anchor, confirmation, midpoint and bounds. Its sealed canonical development identity, checkpoint and instrument are stored in the notification destination. Titles are neutral (e.g., `QAEL · Equal Low (EL) confirmed`), and the body includes the exact pivot price and confirmation evidence. Legacy numeric directional links remain supported. No new toggles were added.

## Schema and deployment compatibility

Actual local upgrade `035_independent_mss_invalidation_notifications.sql` → `036_equal_structural_developments.sql` succeeded. The two four-category constraints were `structural_developments_development_type_check` and `web_push_notifications_development_payload_check`. The migration expands both to six categories and enforces confirmed maturity for EH/EL. It adds nullable `structural_development_alert_release.equal_levels_live_after` and extends the exact-schema signed DHR authorization guard, retaining the advisory lock and independently verified-batch gate. Existing unique, FK, maturity and confirmation checks remain. The migration does not update historical records. No prior migration file was edited.

The persistence classifier/gate, seal reconciliation validator, notification payload builder, browser and PWA destination validators, and exact evidence selector now recognize the equal categories. Separate equal eligibility requires a forward confirmation after both cutoffs, event-time enabled preference and tracked scope, receipt/market/first-known time at or after the new cutoff, and matching sealed evidence. Reconciliation also checks current preference/scope, and past events cannot become eligible on late enablement. Duplicate insert protection remains in the database. Existing SI-1.1.0 HH/HL/LH/LL authorization applies as before.

The original release timestamps, version and availability were unchanged (`live_after` 2026-12-17 20:11:34.722966 UTC). The preview's equal cutoff remains NULL. The explicit, idempotent `scripts/authorize_equal_structural_development.sql` was validated on isolated QA only. It sets the separate boundary once, after the new code is active, without updating the previous cutoff or operator preferences. The full local pre-upgrade custom-format dump is access-controlled in the evidence directory (`schema035-preview.dump`, SHA-256 `67ad3b589fa5007c1a775ae8c927290ff79c842b57fd13a869dd961004d1a971`). It is a local preview rollback point, not a production or cloud disaster-recovery backup.

For a separately authorized release, establish a fresh verified rollback point, preserve webhook custody, finish verification of committed recovery batches, fence recovery, and apply 036 in its own transaction. The app and CEL publisher must both use the accepted source. Update the recovery release to `EDGE-DHR-036`; old signed schema-specific plans must be freshly planned, rehearsed and signed. Verify normal ingestion, CEL reads and independent notifications before explicitly setting the EH/EL cutoff. Do not enqueue historical developments. Before cutoff, the additive schema permits legacy notification behaviour; an older schema-bound recovery writer cannot execute against 036. After equal events have been persisted, retain the expanded constraints, evidence and notification history. Use a compatible forward correction or rehearsed full point-in-time restoration with protected custody/reconciliation of new incoming observations if rollback is necessary. Shrinking constraints or removing equal records would lose accepted evidence. No production authorization or activation is implied by local acceptance.

## Frozen Structure Breadth reconciliation

Same canonical checkpoint `609a91ac-bba3-4ea8-98f8-cc208a51ab19:2411`, 135 distinct tracked instruments across 24 groups, evaluated at 18 December 2026 09:26 SGT (01:26 UTC). Counts shown in the order HH / HL / LH / LL / EH / EL. A dash indicates a category absent from the previous model.

| Period | Before | After | No development / insufficient / unavailable (unchanged) |
| --- | --- | --- | --- |
| 24H | 0 / 1 / 0 / 1 / — / — | 0 / 1 / 0 / 1 / 0 / 0 | 12 / 63 / 58 |
| 5D | 0 / 1 / 0 / 6 / — / — | 0 / 1 / 0 / 6 / 0 / 0 | 8 / 115 / 5 |
| 20D | 0 / 1 / 2 / 9 / — / — | 0 / 1 / 2 / 9 / 0 / 0 | 1 / 120 / 2 |

The actual historical EL occurs outside the December windows. At the same sealed evidence checkpoint, evaluating immediately after SPXUSDT EL #9 confirmation (24 September 2026 00:00 UTC) demonstrates the correction.

| Period | Before | After |
| --- | --- | --- |
| 24H | 0 / 0 / 0 / 1 / — / — | 0 / 0 / 0 / 1 / 0 / 1 |
| 5D | 2 / 1 / 1 / 1 / — / — | 2 / 1 / 0 / 1 / 0 / 1 |
| 20D | 2 / 1 / 1 / 3 / — / — | 2 / 1 / 0 / 3 / 0 / 1 |

SPXUSDT alone changes in that comparison. The 24H no-development count moves from 9 to 8. The 5D and 20D LH count moves to EL, including the Crypto group. The full before/after per-group and contributor inventories are in `breadth-before.json` and `breadth-after.json`. Unit regressions verify HH→EH, LL→EL, EL→HL, EH→EL, exact confirmation bounds and deduplicated memberships.

Actual isolated synthetic QA API snapshots yielded EH 2, EL 4, four directional counts zero and one unavailable instrument across all three periods. Seven unique tracked symbols remained seven despite the additional two-member overlapping group (EH 1/2 and EL 1/2). The isolated browser used these captured API responses for positive fixture inspection and real UI navigation. The real frozen local preview was inspected separately, using current rolling windows: at the later browser evaluation 24H was unavailable, 5D 0/1/0/5/0/0 and 20D 0/1/2/9/0/0. Period changes naturally advance the evaluation time; the like-for-like December table above uses a fixed checkpoint and evaluation instant.

## Notifications and evidence

| Validation | Result |
| --- | --- |
| Confirmed EH and EL on forward sealed capture | One eligible Inbox record each, neutral title and price |
| Inbox vs Web Push | Same native deduplication key and original sealed destination for each |
| Existing HH, HL, LH and LL | Passed existing four-type forward-seal/publisher and retry regression |
| Developing equal levels | No qualifying alert; database rejects developing EH/EL records and outbox payloads |
| Historical/pre-cutover, old market, late, recovery and reconciliation | Suppressed; no retrospective alert |
| Preference and group scope | Disabled and untracked suppressed; delayed seal after re-enable cannot revive historical alert |
| Repeated publish, duplicate webhook, bounded retry | Two logical equal notifications total; no duplicate queue entries |
| Real browser and PWA destination contract | Exact pinned EH/EL selection; service-worker tag and click routing tests passed |
| Physical iPhone | Pending actual qualifying prospective production event and installed PWA test |

The entire before/after frozen MSS JSON comparison matched byte-for-byte. Active BUY **2**, active SELL **11**, BUY INV **8**, SELL INV **1**, unresolved **0**, total **22**. SPXUSDT confirmed originating EL #9 at 0.46495 remains the immutable reference for bullish MSS #11, invalidated by #13 at 0.46195. Both the exact historical EL and invalidation were checked in the actual local browser. The full frozen fingerprints were identical, including 8,815 observations, 423 MRZ events, 2,411 CEL publications, 90 structural developments, 914 notification rows and 3,116 delivery attempts. Notification preferences/subscriptions, all CEL tables and both MSS eligibility tables also match. Zero retrospective Inbox entries and push attempts were added to the frozen fixture. V1.5.6 standalone Pine SHA-256 remains `1b44773a11404a8875bc0b413502e765fd6c70e17dbc6ea1a9760ce756ba2c4a`. No MSS, Pine or EDGEZM contract modification was made in this refinement.

## Regression and browser acceptance

- Python: 77 unaffected focused structural, breadth, lifecycle, regime, CEL and unified MSS tests passed; 2 final Structural Development integration cases passed; 28 generic notification tests passed with 8 existing retired-pressure skips; 2 schema-036 signed DHR/independent-verification tests passed in disposable PostgreSQL 16 clusters. **109 passed, 8 skipped** across the distinct accepted suites. The first combined notification run reused an active-CEL fixture and failed 16 legacy generic tests; rerun in a fresh isolated fixture passed. A PG17 client/PG16 restore mismatch and absent fixture roles were corrected in the disposable PG16 rehearsal. Its legacy MSS queue-count assertion was updated to the already-established schema-034+ forward-seal queue behaviour, retaining the exact one-Inbox-event and protected-evidence checks.
- JavaScript: **50 passed**, zero failures/skips, final run covers Radar, notification and service worker, Opportunity Map, Migration Path, Symbol Workspace, docking and zone export/clipboard. `git diff --check` passes.
- Chrome desktop 1440×1000 and iPhone-sized 390×844: all three period views, six correctly ordered tiles, neutral EH/EL styling, exact global/group contributor populations, member filters and badge links, preserved checkpoint on notification and contributor selection, sealed selected evidence. Group Workspace legacy route independently checked, including both exact confirmed equal deep links. No captured JavaScript exceptions in successful browser sessions.

## Changed files for this refinement

- Backend: `app/structural_intelligence.py`, `app/structure_breadth.py`, `app/repository.py`, `app/notifications.py`.
- Persistence/cutover: `migrations/036_equal_structural_developments.sql`, `scripts/authorize_equal_structural_development.sql`, `scripts/authorize_structural_development_si_1_1.sql`, `scripts/dhr_recovery.py`.
- Frontend: `app/static/group-radar.js`, `group-radar.css`, `group-evidence.js`, `opportunity-map.js`, `symbol-investigation.js`, `notifications.js`, `service-worker.js`, `index.html`, `dock.html` (all under `app/static/`).
- Focused regressions: `tests/test_structure_breadth.py`, `test_structural_intelligence.py`, `test_structural_development_release.py`, `test_unified_mss_notifications.py`, `test_dhr_033.py`, `test_group_radar.js`, `test_notifications.js` (all under `tests/`).
- This report. Earlier worktree modifications from accepted MSS refinements are preserved.

## Local acceptance URLs and screenshots

- [Group Radar 24H](http://127.0.0.1:18951/mrz/watchlists?group=all&window=24H) · [5D](http://127.0.0.1:18951/mrz/watchlists?group=all&window=5D) · [20D](http://127.0.0.1:18951/mrz/watchlists?group=all&window=20D)
- [SPXUSDT Workspace](http://127.0.0.1:18951/mrz/symbols?symbol=SPXUSDT&tab=map) · [Exact sealed EL #9](http://127.0.0.1:18951/mrz/symbols?symbol=SPXUSDT&tab=structural&development=SD%3A2c78f3ac0cc74c78b1e20dab&instrument_id=9133cfaf-3369-4a85-81d9-743ec2aacdc2&checkpoint=609a91ac-bba3-4ea8-98f8-cc208a51ab19%3A2411&evidence_id=0e8ad7f0-a4ff-4d23-9ac3-d4dcb74e8b29&version_id=ff7ef80e-6e9d-47ae-95f5-680be4545ca5)
- Access-controlled evidence at `~/Documents/ChatGPT/edge 2.0/recovery-evidence/equal-structure-breadth-036-20261219/`. Screenshots with prefix `frozen-` are direct local preview views. Those with `qa-` are positive isolated synthetic fixtures, never inserted into frozen data. `SHA256SUMS` verifies the archived results. QA functionality was validated in an isolated browser tab; its synthetic instruments are intentionally absent from the ordinary local preview.

## Physical iPhone acceptance checklist

Following separate production release and prospective cutoff approval:

1. Open the existing installed EDGE PWA via the private production URL; confirm iOS notifications permission and existing registered device are enabled.
2. Confirm Structural Development is enabled in Alert Settings and the instrument is within the selected alert scope. Retain all other preferences.
3. Wait for a genuine live confirmed EH or EL after the new cutoff. Verify exactly one corresponding EDGE Inbox row and one iPhone push with the neutral title, exact price and confirmation description.
4. Tap the push and open the Inbox action. Both should select the same confirmed evidence at its original sealed checkpoint. Verify MRZ and any independently eligible MSS alerts remain separate.
5. Confirm no duplicates after app reopen/reconnect and record delivery receipt. Repeat for the other equal category when a qualifying live event occurs. Do not inject historical or synthetic production observations.

**Verdict:** GO for local operator acceptance of Structure Breadth, exact navigation, schema compatibility, prospective eligibility, Inbox and Web Push pipeline, protected evidence and MSS preservation. Physical iPhone delivery awaits genuine device acceptance. Production release is outside this local acceptance and requires separate approval.
