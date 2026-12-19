# MSS originating invalidation anchor correction

## Root cause and approved correction

The earlier independent lifecycle fold used the original broken trigger pivot midpoint for the later invalidation comparison. This conflated the two structural anchors. The corrected version `MSS-LIFECYCLE-2` freezes the originating confirmed swing at the original trigger, using the canonical chain through that migration. A bearish break requires the immediately preceding confirmed high of type LH after the broken HL; a bullish break requires the mirrored confirmed low of type HL after the broken LH. The trigger itself may confirm the preceding swing. A different swing classification, absent reference, ambiguous lineage or missing trigger-time sealed publication is unresolved. The break identity and historical evidence are retained. Each valid reference is evaluated independently, with strict decimal comparisons and no supersession or recross reactivation.

The original qualification engine and canonical ledger are unchanged. No additional database migration is needed. Schema 035 remains a local candidate for prospective invalidation notification receipts. The versioned invalidation identity is stable per original MSS under the corrected rule, distinguishing corrected derived events from previous v1 projections. Original MSS identities and immutable CEL proof remain unchanged. Existing prospective capture and cutover restrictions still apply; receipt JSON records both anchors and their versions. No historical alert replay occurred.

## Exact XAUUSD validation

| Migration | Canonical midpoint | Classification or role |
|---|---:|---|
| #19 | 3628.4975 | Broken LH for bullish #21 |
| #20 | 3573.13 | Originating confirmed HL for bullish #21 |
| #21 | 3666.795 | Bullish break, confirms #20 |
| #22 | 3631.800 | HL |
| #23 | 3763.3425 | HH |
| #24 | 3662.385 | Broken HL for bearish #26 |
| #25 | 3703.3325 | Originating confirmed LH for bearish #26 |
| #26 | 3661.80 | Bearish break, confirms #25 |
| #27 | 3703.3325 | Equality with #25, so no invalidation |

Both directions are active at checkpoints 2200 and 2354 and at frozen head 2411. Bullish #21 retains its original ID `5ede48f2-666d-5663-b964-47344b4f4e3e`; bearish #26 retains `92442426-5970-5380-b814-3025c66bdcfa`. The original broken trigger references and occurrence/publication data match the baseline. The old derived XAUUSD SELL INV for #27 disappears because it never satisfied the corrected threshold. This is a correction to the local projection and no canonical event is removed. Persistent Migration Structure remains governed by its existing transition algorithm; the bearish transition is now Transitional · Deteriorating because it has neither failed nor matured. This reverses the prior incorrect Ascending readout caused by premature invalidation.

## Frozen universe reconciliation

Canonical snapshot checkpoint `609a91ac-bba3-4ea8-98f8-cc208a51ab19:2411`. All 152 instruments, all 22 original qualifying break identities, trigger and broken reference values, directions and occurrence times matched. The complete per-event comparison follows.

| Symbol | Direction | Trigger | Prior validity | Corrected validity | Confirmed invalidation reference | First invalidation |
|---|---|---:|---|---|---|---|
| BTCUSDT | BUY | #6 | INVALIDATED | UNRESOLVED | Unavailable | — |
| BTCUSDT | SELL | #15 | INVALIDATED | INVALIDATED | LH #14 · 82318.725 | #16 · 82423.00 |
| BTCUSDT | BUY | #16 | INVALIDATED | UNRESOLVED | Unavailable | — |
| BTCUSDT | SELL | #19 | INTACT | UNRESOLVED | Unavailable | — |
| ETHUSDT | SELL | #10 | INTACT | INTACT | LH #8 · 2564.28 | — |
| ETHUSDT | BUY | #25 | INTACT | INTACT | HL #24 · 1431.88 | — |
| SOLUSDT | SELL | #14 | INTACT | UNRESOLVED | Unavailable | — |
| SOLUSDT | BUY | #31 | INVALIDATED | UNRESOLVED | Unavailable | — |
| SOLUSDT | SELL | #34 | INTACT | INTACT | LH #33 · 72.80 | — |
| SPXUSDT | BUY | #11 | INVALIDATED | UNRESOLVED | Unavailable | — |
| SPXUSDT | BUY | #23 | INVALIDATED | INVALIDATED | HL #22 · 0.35655 | #25 · 0.3468 |
| SPXUSDT | SELL | #25 | INTACT | UNRESOLVED | Unavailable | — |
| SUIUSDT | SELL | #12 | INTACT | INTACT | LH #10 · 1.0349 | — |
| SUIUSDT | SELL | #22 | INTACT | INTACT | LH #21 · 0.67405 | — |
| USOIL | BUY | #9 | INVALIDATED | UNRESOLVED | Unavailable | — |
| WLDUSDT | BUY | #8 | INVALIDATED | INVALIDATED | HL #7 · 0.3639 | #21 · 0.3432 |
| WLDUSDT | SELL | #17 | INTACT | INTACT | LH #15 · 0.51725 | — |
| XAUUSD | BUY | #21 | INTACT | INTACT | HL #20 · 3573.13 | — |
| XAUUSD | SELL | #26 | INVALIDATED | INTACT | LH #25 · 3703.3325 | — |
| XCUUSD | SELL | #6 | INTACT | UNRESOLVED | Unavailable | — |
| ZECUSDT | BUY | #18 | INVALIDATED | INVALIDATED | HL #17 · 1233.815 | #21 · 888.045 |
| ZECUSDT | SELL | #21 | INTACT | UNRESOLVED | Unavailable | — |

| Status | Before | After |
|---|---:|---:|
| Active bullish | 2 | 2 |
| Active bearish | 10 | 6 |
| Invalidated bullish | 8 | 3 |
| Invalidated bearish | 2 | 1 |
| Unresolved bullish | 0 | 5 |
| Unresolved bearish | 0 | 5 |

Ten breaks on six instruments lack the required confirmed originating HL/LH at the original trigger; they remain recorded as unresolved, and are excluded from active/invalidation totals. Other valid MSS on the same instrument remain independently eligible. Tracked unique active symbols change from BUY 2 / SELL 8 to BUY 2 / SELL 5. The directional group counts remain 2 / 2. The two regime differences from the unchanged regime algorithm are XAUUSD Ascending → Transitional · Deteriorating and USOIL Descending → Transitional · Improving. The USOIL originating pivot is unavailable, so the prior purported invalidation is no longer evidence of a failed transition. No regime rule was edited.

| Tracker period at 18 December 09:26 SGT | Old BUY / SELL / BUY INV / SELL INV | Corrected | XAUUSD corrected |
|---|---|---|---|
| 24H | 1 / 0 / 0 / 1 | 1 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |
| 5D | 1 / 0 / 0 / 1 | 1 / 1 / 0 / 0 | 0 / 1 / 0 / 0 |
| 20D | 2 / 2 / 1 / 1 | 2 / 3 / 0 / 0 | 1 / 1 / 0 / 0 |

## Interface and mapping

Migration Path now displays finite trigger evidence and a separate originating structural validity line. Invalidated references are amber and terminate at the exact invalidating migration. The callout includes broken price, originating reference and invalidating migration number. A missing anchor has no fabricated validity line. Fit includes the newest canonical state when any MSS remains active, so XAUUSD #27 equality is visible. Symbol Overview, Selected Evidence, both maps, tracker summaries, group members, supporting drawers, exact history links and notification payloads consume the corrected read model. Partial coverage displays valid individual MSS alongside explicit reconciliation needs.

STDEV overlay defaults to enabled, Daily or Weekly, minimum 1SD when opening a Symbol Workspace. Existing toggle, timeframe and threshold controls still work. Dock/Undock retains explicit settings. Desktop and iPhone-sized XAUUSD previews each rendered 25 matching STDEV observations on first load, and disabling/re-enabling immediately changed the count to 0 and back. STDEV calculation, evidence and notification preferences were not modified.

EDGEZM v5 preserves original U/Q/E/M proof and adds three L fields identifying the originating pivot, its classification and confirmation C key. Legacy v1–v4 parsing remains supported. Local Pine V1.5.0 consumes v5 and renders the separate reference. Actual V5 XAUUSD and ZECUSDT FULL/SELECTED and historical checkpoint exports passed, malformed equality and broken-trigger anchor substitution were rejected. TradingView runtime compilation and visual acceptance remain pending.

## Validation

- Full affected Python suite: 70 passed, including canonical qualification, strict recross/equality/later crossing, independent coexisting MSS, material correction and sealed replay, regime precedence, prospective notifications, and Structure Breadth. Final stricter trigger-time publication gate rerun: 37 passed.
- Focused JavaScript tests: 46 passed, including previous export contracts, v5 exact anchor fixtures, chart geometry, drawer and docking controls, STDEV views and notification links.
- Real browser 1440×1000 and 390×844: XAUUSD both labels at Fit #19–27 without selection, genuine BTCUSDT bearish invalidation and ZECUSDT bullish invalidation endpoints and selected evidence, and STDEV enabled on first render/toggle. Actual Group Radar checks confirmed the XAUUSD badges across 24H, 5D and 20D.
- Frozen restored preview remained at checkpoint 2411 and 914 notification outbox rows with zero MSS invalidation eligibility records and zero retrospective invalidation notifications. Before/after final evaluations reconcile exactly. No production connection or write was used.

## Acceptance

Local candidate preview: http://127.0.0.1:18951/mrz/symbols?symbol=XAUUSD&tab=map. Group Radar: http://127.0.0.1:18951/mrz/watchlists?group=all&window=20D. The unchanged local base commit is `1e0739f602c0215d4923bffec73de15ec853edff`, with the accepted interface refinements and current correction preserved as uncommitted working-tree changes. Screenshots, JSON comparisons, test logs and SHA-256 manifest are in `/Users/tonywong/Documents/ChatGPT/edge 2.0/recovery-evidence/mss-origin-anchor-correction-20261218/`.

**GO for local operator acceptance. Production NO-GO until the operator accepts the reconciliation outcomes and separately authorizes deployment, and the Pine consumer passes TradingView runtime acceptance.** No commit, push, deploy, production write or historical recovery occurred.

The subsequent [originating swing eligibility refinement (V1.5.5)](MSS_ORIGINATING_SWING_ELIGIBILITY_V1_5_5.md) expands the confirmed originating anchor to HL/LL and LH/HH while retaining the original MSS qualification and independently replayed lifecycle. Its frozen universe reconciliation supersedes the earlier validity totals.
