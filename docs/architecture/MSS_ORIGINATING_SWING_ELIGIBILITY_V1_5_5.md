# MSS originating swing eligibility refinement — V1.5.5

**GO for local operator acceptance.** TradingView runtime and physical iPhone push receipt remain separate acceptance requirements. The approved unified MSS redesign worktree at HEAD `1e0739f602c0215d4923bffec73de15ec853edff` is the implementation base. Previously accepted local changes remain intact.

## Correction

The previous lifecycle projection selected the latest confirmed swing of the necessary side after the broken pivot, then accepted only HL for a bullish break or LH for a bearish break. That excluded valid LL and HH originating swings. The same selection now accepts HL/LL for BUY and LH/HH for SELL, and records the actual classification. The rule version is `MSS-LIFECYCLE-3`. Confirmation may occur on the triggering migration. Chronological, canonical identity, publication order and blocked-lineage checks are unchanged. Later swings cannot change the frozen anchor. Initial or equal swings and missing/unverified evidence remain ineligible.

Qualification still requires a canonical MRZ midpoint crossing a confirmed opposing LH or HL. The validity fold still uses strict decimal crossings of the frozen origin, permanent invalidation, and independent coexisting directional MSS. No canonical MRZ, pivot classification, CEL, or notification preference changes were necessary.

The Tracker Events card always displays the evaluated MSS count, including zero. Only missing tracker data displays Unavailable. The existing compact group/member badges continue to omit verified zero categories. Current reconciliation detail remains accessible. The occurrence boundaries and four BUY, SELL, BUY INV and SELL INV categories are unchanged.

## Frozen universe reconciliation

Checkpoint `609a91ac-bba3-4ea8-98f8-cc208a51ab19:2411`, 152 instruments. Exactly 22 original qualifying MSS identities, directions, occurrence times, triggering/preceding migration refs, broken and comparison pivots, confirmation, supporting sequences, first-crossing evidence and sealed proof matched the fresh baseline. Protected database table fingerprints match before and after the replay and browser inspection.

| Classification | Previous | Revised |
| --- | ---: | ---: |
| Active bullish | 2 | 2 |
| Invalidated bullish | 3 | 7 |
| Unresolved bullish | 5 | 1 |
| Active bearish | 6 | 11 |
| Invalidated bearish | 1 | 1 |
| Unresolved bearish | 5 | 0 |

Nine formerly unresolved MSS now have reliable originating swings. Five bearish breaks become active, four bullish breaks become invalidated. The remaining bullish break at SPXUSDT #11 is unresolved because its actual confirmed originating low #9 is EL at 0.46495, equal to the initial LOW #5. No earlier or later anchor is substituted.

### Complete per-MSS reconciliation

Trigger and broken reference prices are listed at their exact canonical precision. The identity column is the original unchanged MSS UUID. Newly derived invalidations remain associated with that same original identity.

| Symbol | Original MSS identity | Direction | Trigger midpoint | Broken pivot | Previous | Originating reference | Revised | First invalidating migration | Remaining limitation |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| BTCUSDT | `d89443ef-cc0a-5f9d-ae9d-7553838176c9` | BUY | #6 · 79745.715 | LH #4 · 78940.345 | UNRESOLVED | LL #5 · 77543.12 | INVALIDATED | #8 · 77337.495 | — |
| BTCUSDT | `387a29ff-47eb-5bbc-82ed-44e6ccf582ae` | SELL | #15 · 81526.575 | HL #13 · 81776.0 | INVALIDATED | LH #14 · 82318.725 | INVALIDATED | #16 · 82423.00 | — |
| BTCUSDT | `2bf0ce0f-29c2-51f7-9c97-43ce8379c972` | BUY | #16 · 82423.00 | LH #14 · 82318.725 | UNRESOLVED | LL #15 · 81526.575 | INVALIDATED | #20 · 80673.405 | — |
| BTCUSDT | `7fb6387e-cc73-5703-b875-c428ad516324` | SELL | #19 · 81691.24 | HL #17 · 81702.915 | UNRESOLVED | HH #18 · 82563.205 | INTACT | — | — |
| ETHUSDT | `2ff93fbb-2796-5aa8-a0da-71f97f23a99d` | SELL | #10 · 2445.865 | HL #7 · 2493.72 | INTACT | LH #8 · 2564.28 | INTACT | — | — |
| ETHUSDT | `238f4136-3b9b-5f3b-a709-6a36f4aa1fdd` | BUY | #25 · 1481.32 | LH #23 · 1475.99 | INTACT | HL #24 · 1431.88 | INTACT | — | — |
| SOLUSDT | `75055755-70c2-566c-ab40-8b0bfe89e464` | SELL | #14 · 109.81 | HL #9 · 117.35 | UNRESOLVED | HH #11 · 120.97 | INTACT | — | — |
| SOLUSDT | `05134d41-0a8f-5017-a06d-8145449c9727` | BUY | #31 · 73.55 | LH #29 · 72.40 | UNRESOLVED | LL #30 · 70.27 | INVALIDATED | #35 · 60.395 | — |
| SOLUSDT | `5fa762b8-95cc-521b-8381-5afde0f3c9ff` | SELL | #34 · 71.115 | HL #32 · 71.165 | INTACT | LH #33 · 72.80 | INTACT | — | — |
| SPXUSDT | `f207f6e8-2b73-5b25-906c-41f58b2e4486` | BUY | #11 · 0.48875 | LH #7 · 0.4884 | UNRESOLVED | Unavailable | UNRESOLVED | — | EL #9 equals LOW #5 at 0.46495; no eligible originating swing |
| SPXUSDT | `fd93bb51-4016-5be0-86a3-c6121636e960` | BUY | #23 · 0.37735 | LH #21 · 0.37585 | INVALIDATED | HL #22 · 0.35655 | INVALIDATED | #25 · 0.3468 | — |
| SPXUSDT | `1c3ce8e9-7a58-520e-83a6-579a8dc90ae6` | SELL | #25 · 0.3468 | HL #22 · 0.35655 | UNRESOLVED | HH #23 · 0.37735 | INTACT | — | — |
| SUIUSDT | `f89a1658-0c4d-5332-bd7f-65454e24459b` | SELL | #12 · 0.9106 | HL #9 · 0.99875 | INTACT | LH #10 · 1.0349 | INTACT | — | — |
| SUIUSDT | `a5888361-6f73-57e4-b44a-975c86e94eb6` | SELL | #22 · 0.6551 | HL #20 · 0.65795 | INTACT | LH #21 · 0.67405 | INTACT | — | — |
| USOIL | `ab00b838-1cc7-5d3f-b42d-4425d0ccf5e4` | BUY | #9 · 95.215 | LH #7 · 93.225 | UNRESOLVED | LL #8 · 89.42 | INVALIDATED | #13 · 86.375 | — |
| WLDUSDT | `a196ae76-74ea-5e6b-8000-a6b0085a1e5d` | BUY | #8 · 0.43545 | LH #6 · 0.39745 | INVALIDATED | HL #7 · 0.3639 | INVALIDATED | #21 · 0.3432 | — |
| WLDUSDT | `992c1832-5b60-57b7-acd9-f98a2bcdc591` | SELL | #17 · 0.47715 | HL #13 · 0.49355 | INTACT | LH #15 · 0.51725 | INTACT | — | — |
| XAUUSD | `5ede48f2-666d-5663-b964-47344b4f4e3e` | BUY | #21 · 3666.795 | LH #19 · 3628.4975 | INTACT | HL #20 · 3573.13 | INTACT | — | — |
| XAUUSD | `92442426-5970-5380-b814-3025c66bdcfa` | SELL | #26 · 3661.80 | HL #24 · 3662.385 | INTACT | LH #25 · 3703.3325 | INTACT | — | — |
| XCUUSD | `2431bf49-cec3-5153-9515-66a5cdbd1bfb` | SELL | #6 · 6.45773 | HL #4 · 6.498845 | UNRESOLVED | HH #5 · 6.54071 | INTACT | — | — |
| ZECUSDT | `3da0d8bc-0488-5d34-961a-87102b2ea4f1` | BUY | #18 · 1305.725 | LH #16 · 1252.245 | INVALIDATED | HL #17 · 1233.815 | INVALIDATED | #21 · 888.045 | — |
| ZECUSDT | `0afb56f8-0615-5a1a-8a8b-d3377c5e369b` | SELL | #21 · 888.045 | HL #17 · 1233.815 | UNRESOLVED | HH #18 · 1305.725 | INTACT | — | — |

### Derived invalidations and regime

All four previous derived invalidation UUIDs, original MSS links, trigger migrations and prices are retained. Four first invalidations are newly derivable. The stable invalidation identity namespace remains unchanged, so the existing receipt and original-MSS uniqueness constraints continue to enforce deduplication.

| Symbol | Original break | New invalidating migration | Derived invalidation UUID |
| --- | --- | --- | --- |
| BTCUSDT | #6 | #8 · 77337.495 | `ce914d97-284e-5dea-8dd5-8a5233cfc398` |
| BTCUSDT | #16 | #20 · 80673.405 | `0e998781-fe5d-5820-a04f-b6f13d29dbd9` |
| SOLUSDT | #31 | #35 · 60.395 | `cab0face-5eb5-5ec2-9d1d-40bf0188b67e` |
| USOIL | #9 | #13 · 86.375 | `3f3e94eb-0bb9-5c61-87ff-40ac6a355d7b` |

USOIL is the sole regime change (Transitional · Improving → Descending), because the newly established LL reference permits a genuine failed-transition invalidation. The accepted regime algorithm was unchanged. Tracked active unique symbols change from BUY 2 / SELL 5 to BUY 2 / SELL 9. The group counts remain BUY 2 / SELL 2.

### Tracker totals at the original evaluation boundary

The same frozen 18 December 2026 09:26 SGT boundary was used for before and after comparisons.

| Period | Previous BUY / SELL / BUY INV / SELL INV | Revised |
| --- | --- | --- |
| 24H | 1 / 0 / 0 / 0 | 1 / 0 / 0 / 0 |
| 5D | 1 / 1 / 0 / 0 | 1 / 1 / 0 / 0 |
| 20D | 2 / 3 / 0 / 0 | 2 / 3 / 1 / 0 |

The actual browser tested at the current local evaluation time on 19 December 2026. Tracker totals were 24H = 0, 5D = 2 and 20D = 6. The 24H zero is visible despite SPXUSDT reconciliation; the 20D card shows BUY 2, SELL 3 and BUY INV 1.

## Required reference cases

- ZECUSDT #18 remains invalidated by #21 at 888.045, with HL #17 at 1233.815 and broken LH #16 at 1252.245 unchanged.
- ZECUSDT #21 becomes active with broken HL #17 and originating HH #18 at 1305.725. The complete sequence through migration #31 was evaluated. Subsequent canonical migrations #23–#31 have midpoints 923.765, 888.045, 785.05, 748.65, 725.675, 762.89, 843.83, 801.785 and 742.62. Route change #22 repeats 888.045 and is not a migration. None exceed 1305.725.
- XAUUSD #21 and #26 remain active. #27 equals originating LH #25 at 3703.3325 and causes no invalidation.
- ETHUSDT #25 retains HL #24 at 1431.88. The frozen snapshot ends at #25, so subsequent #26 at 1432.845 was verified with the existing isolated regression fixture. It remains above the frozen low.
- SPXUSDT #11 is genuinely unresolved because of the EL #9 classification. Canonical evidence remains accessible.

## Consumer and notification validation

Existing Migration Path, Opportunity Map, Selected Evidence, Symbol Overview, Event Timeline, active-bias and tracker aggregation, contributor drawers, Events History, regime projection and notification payloads consume the actual reference classification. The shared canvas marker still gives actual invalidation amber precedence while allowing both events at ZECUSDT #21 to be selected. In Active MSS only mode #21 displays the red bearish diamond. BTCUSDT #6 displays its LL reference and amber invalidation endpoint at #8. Native mapping clipboard FULL and SELECTED payloads and exclusive confirmation behavior were validated.

Prospective integrated tests covered live LL/HH formation and invalidation, independent MRZ notifications, exact event links, existing sealed lineage, cutover suppression, retries and deduplication. All historical newly derived invalidations were read-only projections. The preview retained 914 outbox rows and 3,116 push delivery attempts, with zero unified MSS or invalidation eligibility receipts, unchanged checkpoint and matching fingerprints. No retrospective notification was created. Physical device receipt remains pending a genuine qualifying live event. Structural Development and MSS Web Push retain the existing independent event types and preferences.

## EDGEZM v5 and Pine V1.5.5

EDGEZM v5 field 14 already carries a pivot type. Both JS and Pine validators accept HL/LL or LH/HH and retain their existing sequence, turning-point geometry, confirmation and strict crossing checks. Both lifecycle rule versions continue to serialize in v5. Selection also verifies the exact anchor identity, classification, midpoint and confirmation. No record fields, immutable proof bytes or schema changes were required.

V1.5.5 differs from the accepted V1.5.4 only in the version, explanatory toggle tooltip and originating anchor validator condition. Drawing logic, resource accounting, existing labels, trigger legs, MRZ geometry and finite invalidation references remain byte-identical. The canonical Pine and standalone file match SHA-256:

`eb4fd4732ae7a3d4ca3c4fd02b743725d87beabb583b6e657febf3abe24bef52`

The standalone file is [EDGE_ZONE_MAPPER_V1.5.5.pine](</Users/tonywong/Documents/ChatGPT/edge 2.0/EDGE_ZONE_MAPPER_V1.5.5.pine>). Actual FULL and SELECTED exports for ZECUSDT, BTCUSDT and XAUUSD passed, as did a sealed checkpoint ZECUSDT comparison. Invalid equality, opposite-side classifications, EL/EH, substituted anchors and non-adjacent confirmation are rejected in JS regression fixtures. TradingView compilation, runtime rendering of HH/LL examples, the invalidation toggle and backward compatibility in the actual Pine runtime remain pending operator acceptance.

## Regression results

| Suite | Result |
| --- | --- |
| Python lifecycle, regime, Structure Breadth, sealed CEL and MSS notification suite | 46 passed |
| Isolated live Group Radar API expiry test | 1 passed |
| JavaScript migration path, mapping, investigation, Opportunity Map, docking, Group Radar and notifications | 47 passed |
| Actual local Chrome desktop and iPhone-sized browser | PASS, all periods, actual zero, HH/LL evidence, shared marker selection, XAU equality, SPX unresolved, maximize and clipboard |
| Actual Group Radar active count and ZEC contributor drawer Open navigation | PASS |
| Frozen protected evidence and notification fingerprints | PASS |

The separate live Radar API run completed the single initially skipped fixture test. All 47 affected Python tests and 47 JavaScript tests passed.

## Files modified by this refinement

- `app/unified_mss.py`: expanded originating reference eligibility and versioned lifecycle projection.
- `app/static/group-radar.js`: zero and unavailable presentation.
- `app/static/zone-mapping.js`: v2/v3 lifecycle version support in the unchanged EDGEZM v5 envelope and HL/LL or LH/HH validation.
- `app/static/index.html`, `app/static/dock.html`: updated local asset versions.
- `pine/EDGE ZONE MAPPER.pine`: V1.5.5.
- `docs/interface/EDGE_ZONE_MAPPING_EXPORT_SPEC.md` and `docs/interface/examples/edgezm-v5/`: revised specification and three real anchor regression examples.
- `tests/test_independent_mss_lifecycle.py`, `tests/test_unified_mss.py`, `tests/test_cel_prospective_mss.py`, `tests/test_unified_mss_notifications.py`, `tests/test_group_radar.js`, `tests/test_zone_mapping.js`.
- This report and reference links in prior architecture reports.

The local snapshot, prior uncommitted interface changes, canonical data and existing notification settings were preserved. No production access, deployment, commit, push, database schema change or recovery was performed.

## Local inspection

- [Group Radar 24H](http://127.0.0.1:18951/mrz/watchlists?group=all&window=24H)
- [Group Radar 20D](http://127.0.0.1:18951/mrz/watchlists?group=all&window=20D)
- [ZECUSDT Symbol Workspace](http://127.0.0.1:18951/mrz/symbols?symbol=ZECUSDT&tab=map)
- [BTCUSDT Symbol Workspace](http://127.0.0.1:18951/mrz/symbols?symbol=BTCUSDT&tab=map)
- [XAUUSD Symbol Workspace](http://127.0.0.1:18951/mrz/symbols?symbol=XAUUSD&tab=map)

Screenshots, raw before/after inventories, full reconciliation CSV, reference traces, fingerprints, mapping exports and logs are stored privately at `/Users/tonywong/Documents/ChatGPT/edge 2.0/recovery-evidence/mss-anchor-v155-20261219/`.

**Verdict: GO for local acceptance.** Production deployment requires separate authorization. TradingView V1.5.5 compilation and visual acceptance are outstanding.


The subsequent [equal-swing eligibility and timeline refinement (V1.5.6)](MSS_EQUAL_SWING_ELIGIBILITY_V1_5_6.md) includes EL and EH originating references, the final SPXUSDT #11 validity reconciliation, and dedicated confirmed equal-pivot timeline filters. Its frozen reconciliation supersedes the earlier validity totals.
