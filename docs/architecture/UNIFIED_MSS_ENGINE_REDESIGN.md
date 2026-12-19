# Unified MSS Engine Redesign

## MSS-1 — Architecture audit

Production baseline verified on 18 December 2026 SGT at commit `7af229887ee96c303caeab0c7c9ef36de7d99dd5`, schema 034, image `sha256:8a1363441c0f5aff0225f25ada1455fe7f531b672299b708e016d34ad2dd283b` for app and managed publisher. Initial live health was ready at CEL checkpoint 2411, with no pending captures. Production is read-only for this development. The dirty source checkout `edge2-stage-a` (9854e789) has unrelated DHR, UI and intelligence changes. This isolated candidate branches directly from the deployed revision.

### Dependency map

| Boundary | Current implementation and consumers | Required change |
| --- | --- | --- |
| Source and immutable proof | `repository.py`, `cel.py`, `cel_capture.py`, `cel_replay.py`, `cel_pivots.py`, `cel_opportunities.py`; 024–027 CEL migrations | Keep canonical evidence, sealed pivot consumption and legacy proof intact. |
| Break qualification | `mss_rules.first_crossing`, `unified_mss.scan_mss`, `structural_intelligence.classify_structural_history`; `UnifiedMssEvidence.project` reconciles native sequence and sealed aliases | Preserve exact qualifying breaks and stable unified identities. |
| Lifecycle | `unified_mss.replay_opportunities` already checks each intact reference independently, but closes an active opportunity on opposing MSS and marks otherwise intact supports ineligible | Replace current-state single-direction authority with per-MSS lifecycle and stable invalidation records. |
| Persistent regime | `migration_regime.reconstruct_regime` consumes support invalidation timestamps and qualifying breaks; owns its own transition-specific opposing MSS rule | Supply independent invalidations directly. Preserve regime transition precedence and classifications. |
| Aggregation/read API | `unified_mss.aggregate_groups`, `api.py` live Group Radar, Symbol Workspace, unified MSS and sealed event endpoints; `group_evidence.py` legacy trackers | Authoritative intact counts, directional overlap, timed invalidation events and exact identities. |
| Notification authority | `unified_mss_notifications.record_at_publication` called during CEL seal; schema 034 cutover and eligibility table; `notifications.py` Inbox, claim/retry and payload; `publish_cel_opportunities.py`; `service-worker.js` | Add prospective invalidation witnesses and distinct source IDs, reuse existing MSS preference and outbox retry. |
| Operator UI | `group-radar.js`, `interface-foundation.js`, `workspace.js`, `workspace-derivations.js`, `migration-path.js`, `opportunity-map.js`, `dock-workspace.js`, `index.html` and associated styles | Consume the lifecycle contract for intact breadth, directional tracker categories, exact invalidation evidence and overlays. |
| Export | `zone-mapping.js` and `docs/interface/EDGE_ZONE_MAPPING_EXPORT_SPEC.md` implement EDGEZM v3 with U/Q/E/M records; approved TradingView mapper source is absent from repository and searched local Pine files | Extend versioned export while preserving legacy readers. Obtain accepted mapper source for corresponding consumer changes and validation. |
| Baseline tests | `test_unified_mss.py`, `test_unified_mss_notifications.py`, `test_cel_prospective_mss.py`, `test_cel_pivots.py`, `test_cel_opportunities.py`, `test_structure_breadth.py`, `test_zone_mapping.js`, `test_group_radar.js`, `test_notifications.js` | Retain qualification and sealed tests. Replace supersession expectations under the new authoritative contract. |

The main source of contradictory presentation is the opportunity fold's `opposing_mss` closure and `active_lifecycle_eligible` flag. Legacy CEL opportunities remain immutable compatibility evidence. Structural invalidation already uses strict midpoint comparisons in the unified fold. The new lifecycle can reuse that comparison and emit an independent, durable-identity derived record on the first crossing. Preserve unresolved chain status without converting it into a synthetic invalidation.

### Genuine XAUUSD and delivery evidence

Verified native migration #21 (3666.795), #22 (3631.800), #23 (3763.3425), #24 (3662.385), #25 (3703.3325), #26 (3661.80), #27 (3703.3325). None of #22–27 moves below the original broken LH 3628.4975. #27 strictly crosses above the bearish reference 3662.385. The requested coexistence progression is supported by the actual canonical geometry.

Production independently recorded Structural Development LL confirmed (#31378) and MRZ Migration (#31379) from #27 after the new SI cutoff. For each notification all four recorded subscription attempts returned DELIVERED. The service worker permits both event types and uses the unique notification source key as its tag, so these two events have distinct tags. Physical iPhone receipt is unverified. The original #26 break predates the production schema 034 prospective cutoff and cannot be used to diagnose the new forward MSS notification mechanism.

### Gate

**GO for MSS-2**. Canonical evidence supports the requested independent model. The accepted Pine consumer source and actual device-level receipt are dependencies for later-stage acceptance. A fresh read-only PostgreSQL snapshot is being independently restored for MSS-3. No production mutation is needed.

## MSS-2 — Independent lifecycle implementation

`app/unified_mss.py` now derives each break's independent INTACT, INVALIDATED or UNRESOLVED validity from the same chronological canonical migration chain. The first strict opposing crossing produces a stable UUID derived from the original MSS identity. Its original trigger, broken pivot, invalidating migration, exact midpoint, occurrence, publication metadata and duration are retained. Opposing formation, ordinary price observations, equality, elapsed time and recrosses do not invalidate or revive an existing MSS. Migration Structure still uses its own existing regime transition rules and the canonical break/invalidation fold. Legacy opportunity projection and immutable CEL records are available for compatibility and historical inspection.

A material sealed lineage correction holds uncertain current evidence. The last pre-correction checkpoint supplies the original proven invalidations, so later corrected geometry cannot substitute a different invalidation or revive its MSS. New uncertainty remains visible as reconciliation required. The previously sealed record stays inspectable. Synthetic lifecycle and actual CEL pivot replacement tests verify this behavior. No assumption about automatic resolution of a materially corrected lineage is made.

**Gate: GO.** Strict comparison, independent coexisting directions, multiple invalidations on a single migration, simultaneous formation, no expiry, deduplication, and material correction isolation passed in disposable fixtures.

## MSS-3 — Production-derived reconciliation

The source was read-only production PostgreSQL 16.14 at schema 034, CEL checkpoint `609a91ac-bba3-4ea8-98f8-cc208a51ab19:2411`, latest accepted observation 18 December 2026 09:31:03 SGT. Snapshot SHA-256 `ca97b39868611f970fec1e1b8b24e7705735c2e94a5a31b605e25b54b77934b6`. An isolated PostgreSQL 16.15 restore reconciled all 37 source table fingerprints. Applying schema 035 to the isolated restore preserved 32 normalized protected-evidence fingerprints byte for byte and produced zero retrospective invalidation eligibility or notification rows.

| Full available universe | Count |
| --- | ---: |
| Canonical instruments inspected | 152 |
| Instruments with MRZ history | 94 |
| Instruments without MRZ history | 58 |
| Qualifying MSS | 22 |
| Intact bullish MSS | 2 |
| Intact bearish MSS | 10 |
| Invalidated bullish MSS | 8 |
| Invalidated bearish MSS | 2 |
| Instruments with opposing intact MSS | 1 (ETHUSDT) |
| Previously suppressed intact MSS solely because of opposing formation | 3 (ETHUSDT, SOLUSDT, XAUUSD) |

All original qualifying break identities, directions and occurrence ordering matched the old evaluation. All 152 persistent Migration Structure classifications matched. No unresolved material lineage was found in this production-derived snapshot. The 58 instruments without canonical MRZ history remain distinct in coverage from instruments with evaluated history. Material correction tests use isolated synthetic CEL fixtures.

Tracked-group breadth changes from bullish 1 unique symbol across 1 group and bearish 7 unique symbols across 2 groups to bullish 2 across 2 groups and bearish 8 across 2 groups. Directional counts may overlap. Each instrument counts once per direction across overlapping memberships. Group percentages use total stored group membership.

At the fixed evaluation cutoff, 18 December 2026 09:26 SGT, the four global tracker categories reconcile as follows.

| Period | BUY | SELL | BUY INV | SELL INV | Total displayed MSS events |
| --- | ---: | ---: | ---: | ---: | ---: |
| 24H | 1 | 0 | 0 | 1 | 2 |
| 5D | 1 | 0 | 0 | 1 | 2 |
| 20D | 2 | 2 | 1 | 1 | 6 |

### XAUUSD acceptance

| Canonical migration | Independent result | Verified checkpoint |
| --- | --- | --- |
| #21 at 3666.795, 2 December, breaks LH #19 at 3628.4975 | Bullish 1 | 1 |
| #26 at 3661.80, 16 December 20:22 EST, breaks HL #24 at 3662.385 | Bullish 1 and Bearish 1 | 2200 |
| #27 at 3703.3325, 17 December 15:24 EST | Bearish MSS invalidated, Bullish 1 remains | 2354 |

Original bullish ID `5ede48f2-666d-5663-b964-47344b4f4e3e`; original bearish ID `92442426-5970-5380-b814-3025c66bdcfa`; stable bearish invalidation ID `d26e409c-657a-56e7-8968-4ed596695210`. The bearish lifecycle lasted 19h 2m. Migration Structure remains Ascending. The original bullish break is still the same 2 December occurrence. There is no fresh BUY restoration event.

| Window | XAUUSD tracker | Intact MSS |
| --- | --- | --- |
| 24H | SELL INV 1 | Bullish 1 |
| 5D | SELL INV 1 | Bullish 1 |
| 20D | BUY 1, SELL INV 1 | Bullish 1 |

Actual local API responses reconciled all three windows and the exact invalidation link in global Events History. Earlier pinned checkpoint 2200 included both intact directions and no future invalidation. Checkpoint 2354 included the original break and its first invalidation.

**Gate: GO.** No change to qualification or regime semantics was observed.

## MSS-4 — Operator interface and TradingView mapping

Group Radar retains three cards, the existing table and seven-column members workspace. Intact MSS Breadth shows overlapping directional unique-symbol and group counts. Member badges show individual intact counts. Four tracker categories use formation or invalidation occurrence as specified. Contributor and tracker drawers use the authoritative event identity and current evaluation checkpoint. Unavailable canonical MRZ history and unresolved lineage are surfaced contextually.

Symbol Workspace, both maps, Key Events, Selected Evidence and global Events History now expose invalidations and the original break. The Migration Path defaults to All MSS, and provides Intact MSS only, Selected MSS, Off and Fit MSS History. Muted invalidated references terminate at the first invalidating migration, with distinct amber markers. Evidence selection focuses the original reference and invalidating migration. Desktop 1440×1000 and iPhone-sized 390×844 browser tests verified XAUUSD member badges, exact drawer navigation, selected prices, chart modes (3/1/2/0 visible event records for All/Intact/Selected/Off), Fit, toolbar sizing, Maximize/Restore and actual desktop Migration Path Dock/Undock with selection and mode retained. The existing chart viewport/reset implementation remains in use.

The operator supplied V1.4.5 at `/Users/tonywong/edge2/pine/EDGE ZONE MAPPER.pine`. Its SHA-256 is `6ccb0dd2dcab540508ff8f4ea8d650fd0a6fb3b7218c10fd8bcb432fbc709a45`. The isolated candidate `pine/EDGE ZONE MAPPER.pine` is V1.5.0, SHA-256 `c8bbfc1d5ac8791013ca66b11df9e8520ff768b4ce040dc32b7bc9b3f1ee179f`. The original is unchanged. The new EDGEZM v4 envelope adds one L lifecycle record per U and a selected invalidation identity while preserving legacy v1–v3 parsing and immutable proof records. See `docs/interface/EDGE_ZONE_MAPPING_EXPORT_SPEC.md` and `docs/interface/examples/edgezm-v4/`. Actual FULL, SELECTED invalidation and historical checkpoint payloads passed the JS validator, including malformed equality and duplicate lifecycle rejection. Pine rendering implements status-specific reference extents, labels and drawing budget accounting. TradingView compilation and visual rendering require the TradingView runtime and remain pending operator testing.

**Gate: GO for local interface and export contract; NO-GO for final TradingView consumer acceptance until V1.5.0 compiles and renders the fixtures in TradingView.**

## MSS-5 — Prospective notification integration

Migration `035_independent_mss_invalidation_notifications.sql` installs an independent cutover, append-only invalidation eligibility receipts, stable unique invalidation/original MSS IDs, and an independent notification event type. At a genuine forward migration seal, the existing schema 034 MSS preference, tracked-group scope, capture provenance, cutover and recovery exclusion govern eligibility. Schema 035 additionally checks occurrence and reception at or after its own cutover. The publisher creates receipts and outbox rows transactionally with the seal and uses the existing bounded delivery worker and retry logic. Both bullish and bearish invalidations have direction-specific titles, exact references, distinct notification tags and exact checkpoint links. No reconstruction, reconciliation, old replay or deployment backlog can retrospectively enqueue an invalidation.

Production's original missing XAUUSD MSS #26 predates the schema 034 notification cutover. The later genuine #27 Structural Development and MRZ events had separate persisted Inbox identities (#31378 and #31379). Four recorded subscription delivery attempts for each returned DELIVERED. Inspection found neither a shared deduplication identity nor a rejected push provider response. The service worker accepts both event types and uses the stable source key in its notification tag. Physical iPhone receipt remains unverified, so the reported absent Structural Development device notification cannot be attributed to a proven EDGE server delivery defect. No alert was replayed.

Local positive eligibility, migration alert independence, pre-cutover suppression, stable receipts, publisher restart and bounded retry assertions passed. Existing STDEV and prospective SI-1.1.0 tests passed. The DHR schema guard rejects mismatched approvals and unknown future schema versions. Schema 035 requires a newly signed EDGE-DHR-035 recovery approval and keeps the committed-batch independent verification guard. Recovery inventory includes both notification eligibility tables and cutover records. No historical recovery was performed.

**Gate: GO for local notification implementation and prospective safety. Physical iPhone receipt remains a separate acceptance gate.**

## MSS-6 — Final local validation and release boundary

| Validation | Result |
| --- | --- |
| Focused independent MSS, unified MSS, Migration Structure, structural intelligence, Structure Breadth, notification and DHR schema Python tests | 64 passed |
| CEL pivot/prospective MSS and STDEV notification tests | 18 passed |
| Actual CEL corrected-anchor and independent material lifecycle focused rerun | 5 passed (includes previously counted tests) |
| Structural Development prospective release test (all four confirmed pivot types) | 1 passed |
| DHR signed-manifest tests | 5 passed |
| Focused JavaScript suite including export, notifications, chart, Group Radar and docking | 44 passed |
| Real browser desktop/iPhone-sized tests and exact API event navigation | Passed |
| Source-to-restore protected table fingerprints | 37/37 matched |
| Schema 035 normalized protected fingerprints | 32/32 matched |
| Retrospective invalidation alerts from migration/isolated baseline | 0 |
| Pine V1.5.0 actual TradingView compiler and rendering | Pending |
| Physical iPhone prospective delivery | Pending |

The test database reset needed a fixture-only replica setting to truncate append-only test journals, and STDEV tests required their expected disposable database name. Both suites subsequently passed with normal runtime guards active. No production database state or security control was changed. The render regression was corrected by wrapping the chart toolbar, allowing Fit MSS History its natural width and preserving the mode/price zoom in the dock return context. The separate old local preview at 18950 was preserved.

Local inspection: `http://127.0.0.1:18951/mrz/watchlists?group=all&window=20D` and `http://127.0.0.1:18951/mrz/symbols?symbol=XAUUSD&tab=map`. Exact XAUUSD invalidation: `http://127.0.0.1:18951/mrz/symbols?symbol=XAUUSD&tab=map&checkpoint=609a91ac-bba3-4ea8-98f8-cc208a51ab19%3A2411&event=mss-invalidation%3Ad26e409c-657a-56e7-8968-4ed596695210&event_kind=BEARISH_MSS_INVALIDATED&instrument_id=460bbc5c-672b-4d3a-aadf-05d674f8578d`.

Candidate is the isolated local branch `development/unified-mss-lifecycle` based on the deployed schema 034 revision. The final candidate commit and verification checksums are recorded in the private acceptance evidence directory `/Users/tonywong/Documents/ChatGPT/edge 2.0/recovery-evidence/unified-mss-redesign-20261218/`. No source was pushed. Production remains on its separately deployed schema 034 release. A future authorized deployment must verify a fresh backup/restore, preserve live webhook custody, apply schema 035 and establish its prospective cutoff, pin app/publisher artifacts, prove existing ingress and CEL operation, and validate real push receipt. Rollback must use the established rehearsed database rollback preserving observations received after the fence. An old release must not be paired with a changed schema or newly created outbox payload without explicit compatibility verification.

**Final verdict: local implementation and integrated evidence validation GO. Production release NO-GO pending TradingView runtime acceptance, separate deployment authorization and real prospective device delivery acceptance.**


## Operator interface acceptance refinements — 18 December 2026

The isolated candidate on port 18951 was refined after operator review. The original candidate commit remains `1e0739f602c0215d4923bffec73de15ec853edff`; this presentation refinement is pending local acceptance in its working tree. No backend, schema, canonical calculations, CEL records, notification code or EDGEZM contract changed.

### Root cause and implementation

The Migration Path iterated all qualifying break geometries but produced the callout and exact broken-reference price only inside the selected-event code path (`selectedVisible && overlay.trigger` and the selected-only broken pivot label). Fit MSS History included the relevant canonical states, but could not reveal labels that had never been generated. The invalidation diamond also drew directly over the canonical migration midpoint.

`app/static/migration-path.js` now places a two-line callout per visible MSS lifecycle, before ordinary pivot/state labels. It reserves each box, avoids canonical markers and other callouts, and uses collision-aware candidate positions and a compact selectable overflow list only when the viewport cannot fit every annotation. Each original triggering leg appears once. An invalidated leg is muted in its original direction; the amber reference sits at the broken LH/HL price and stops exactly at the invalidating migration time. The amber callout and line select the original invalidation event, and the endpoint uses a small cap only when the actual endpoint is visible. Fit preserves the relevant chronological states and adds space around the price bounds. No invalidation diamond is drawn over the migration midpoint. Existing pan, zoom, mode and dock/undock interactions remain available.

Group Radar, Symbol Workspace, Migration Path, drawers and legacy opportunity presentation now use Active MSS terminology. Tracker summaries, group/member badges and drawer controls omit zero-count MSS categories. Verified all-zero activity hides the MSS subsection; unavailable/reconciliation-limited evidence retains a distinct presentation. The other tracker categories and their counts are unchanged. The summary grid preserves its regular two-by-two layout when the MSS subsection is hidden.

The local V1.5.0 Pine source uses the amber horizontal reference, muted triggering leg, and combined directional invalidation caption and optional broken-reference price at the reference endpoint. The drawing budget was adjusted for the combined label. EDGEZM v4 and earlier payload readers, eligibility, validity intervals and proof checks are unchanged. Updated Pine checksum `e9a566a4a2f2469116a747ea2ee2b8d05c0e93ac558863dfea590ebbec1b2abf`. TradingView compile and visual testing remain pending, and the accepted V1.4.5 original remains unchanged.

### Validation

- Focused JavaScript regression suite: 45/45 passed, including legacy exports, v4 lifecycle payloads, notification links, chart navigation, reference geometry, synthetic simultaneous/overlapping callouts and verified-zero/unavailable presentation cases.
- Actual desktop (1440×1000) and iPhone-sized (390×844) browser tests confirmed both XAUUSD labels after Fit MSS History with no MSS selected, actual click on the amber invalidation callout, preservation of both labels when selected, All/Active/Selected/Off modes, Maximize/Restore, and desktop Dock/Undock with selected evidence and mode retained. The browser test found no uncaught exceptions.
- Genuine ETHUSDT simultaneously active bullish and bearish references remained visible in Active MSS only mode. The synthetic layout test verified four distinct overlapping-reference callouts, including two invalidations sharing one migration, without overlapping boxes or marker occlusion.
- All three tracker windows were exercised in the actual browser. 24H and 5D global summary show BUY 1 and SELL INV 1; XAUUSD shows SELL INV 1. 20D global summary shows BUY 2, SELL 2, BUY INV 1 and SELL INV 1; XAUUSD shows BUY 1 and SELL INV 1. All three member readouts remain Bullish 1, Ascending. All tested drawers omit zero-count controls and retain the exact invalidation link.
- XAUUSD #21 Bullish MSS at broken LH 3628.4975 and #26 Bearish MSS invalidated at broken HL 3662.385 both are readable simultaneously. The amber reference is at 3662.385 through #27 (3703.3325), and the selected evidence retains both exact prices and the original lifecycle identity.

Screenshots and regression logs are in `/Users/tonywong/Documents/ChatGPT/edge 2.0/recovery-evidence/mss-interface-acceptance-20261218/`. The local preview is `http://127.0.0.1:18951/mrz/watchlists?group=all&window=20D` and `http://127.0.0.1:18951/mrz/symbols?symbol=XAUUSD&tab=map`. A highly dense viewport can use the selectable overflow list for labels that cannot fit legibly. Actual Pine runtime and physical notification acceptance remain separate pending conditions from the integrated redesign.

**Operator interface acceptance verdict: GO for local visual review. TradingView runtime acceptance remains pending. No production deployment authorized or performed.**


## Originating pivot correction

The subsequent operator-approved correction supersedes the earlier broken-pivot invalidation projection and XAUUSD acceptance result. See [MSS originating invalidation anchor correction](MSS_ORIGINATING_INVALIDATION_ANCHOR_CORRECTION.md) for the exact corrected readout, full-universe reconciliation, STDEV overlay defaults, EDGEZM v5 and local acceptance evidence.

The subsequent [originating swing eligibility refinement (V1.5.5)](MSS_ORIGINATING_SWING_ELIGIBILITY_V1_5_5.md) expands the confirmed originating anchor to HL/LL and LH/HH while retaining the original MSS qualification and independently replayed lifecycle. Its frozen universe reconciliation supersedes the earlier validity totals.

The subsequent [equal-swing eligibility and timeline refinement (V1.5.6)](MSS_EQUAL_SWING_ELIGIBILITY_V1_5_6.md) includes EL and EH originating references, the final SPXUSDT #11 validity reconciliation, and dedicated confirmed equal-pivot timeline filters. Its frozen reconciliation supersedes the earlier validity totals.
