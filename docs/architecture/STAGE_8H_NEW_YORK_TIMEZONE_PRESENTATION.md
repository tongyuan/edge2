# EDGE 2.0 — Stage 8H New York timezone presentation

**GO WITH CONDITIONS for local operator acceptance.** The preview on port 18950 displays New York civil time for each event. Actual browser checks covered desktop and 390 × 844 emulation. Device timezone independence was verified in isolated runtime tests across UTC, Asia/Singapore and America/New_York. A run in separate browser timezone profiles and a physical iPhone PWA check remain open. Stage 8I deployment requires separate approval.

## Implementation

`app/static/operator-time.js` provides the shared full timestamp and date-only formatters using `Intl.DateTimeFormat` with `America/New_York`. Full timestamps retain the existing date and minute layout and identify the event’s own EST or EDT offset. Date-only labels come from the same timezone and work across midnight. The formatter rejects unqualified wall-clock strings so the device timezone cannot silently determine their meaning.

Group Radar, member evidence, Structure Breadth, tracker drawers, bias evidence, Symbol Workspace, Event Timeline, MRZ/Near-Miss histories, STDEV evidence, health freshness metadata, the Inbox and diagnostic views use the shared formatter. The Opportunity Map caption reads **Event time (New York)**. Migration Path date labels and state tooltips use the shared formatter while their geometry continues to use epoch milliseconds. The embedded and docked views share these components. Versioned frontend script URLs now use `stage8h-ny-1`. The patch changes presentation and cache keys only. No backend, database migration, TradingView, Pine or exporter files were changed.

## Reconciliation on the read-only preview

| Canonical event | Previous EDGE display | New display |
|---|---|---|
| ETHUSDT MRZ migration #24, 14 Dec 2026 21:33 UTC | 14 Dec 2026 · 17:33 UTC−4 | **14 Dec 2026 · 16:33 EST** |
| ETHUSDT bearish MSS, 16 Oct 2026 01:18 UTC | 15 Oct 2026 · 21:18 UTC−4 | **15 Oct 2026 · 21:18 EDT** |
| XCUUSD bearish MSS, 2 Nov 2026 13:47 UTC | 02 Nov 2026 · 09:47 UTC−4 | **02 Nov 2026 · 08:47 EST** |

Migration #24 stayed selected under the same exact event ID (epoch **1797283980000**) and retained **1436.77 / 1431.88 / 1426.99**. Actual browser checks also verified expanded Crypto members, the directional MSS Tracker drawer, the bearish breadth drawer’s historical support and bias commencement, freshness details and the Inbox. The docked Opportunity Map showed the XCUUSD MSS at 08:47 EST. The docked Migration Path retained the bearish trigger illustration, displayed 08:47 EST in the #6 midpoint tooltip and detail, and returned to Symbol Workspace when Undock was activated. At iPhone width, the #24 event still selected correctly and the page had no horizontal overflow. The local browser returned the Copy Selected success state; the byte-for-byte checks below use frozen serializer inputs.

## Focused validation

- **Autumn**. The formatter displayed 05:59 UTC as 01:59 EDT and 06:00 UTC as 01:00 EST. Both occurrences of 01:30 remained distinguishable with their own designations and epoch values.
- **Spring**. The formatter displayed 06:59 UTC as 01:59 EST and 07:00 UTC as 03:00 EDT. The isolated engine checks retained event ordering, MSS lifecycle behavior and the existing elapsed 24H/5D/20D boundaries across both changes. Chart viewport and Opportunity Map regression tests passed. Chart coordinates and selection keys remain epoch- and identity-based.
- **Exports**. With identical fixture evidence, scope and export clock, the Stage 8F and Stage 8H serializers produced byte-identical v3 FULL and SELECTED payloads for chronological BTCUSDT and sealed PIVOTGATE, plus a byte-identical v2 ETHUSDT #24 zone selection. The fixture comparison includes stable record identities, geometry, MSS sequences and sealed proof links. #24’s wire occurrence remains `2026-12-14T17:33:00-04:00`.
- **Refresh and integrity**. Live health details showed EST. Existing scheduler tests passed for absolute elapsed freshness, failed-refresh retention and historical evidence context. The current snapshot matched the original fixture’s four 20D MSS signals and 1 bullish / 8 bearish active instruments. The protected database fingerprint matched the previously recorded backup fingerprint `22b57725ec98e31798acdbf5fc9dad408391201c03df0e0baf0bf14fc0b560a8`. It covers observations, MRZ, CEL ledger/publications, notification records and preferences. CEL remains at publication 1771 in the fixture. The 890 notification records and STDEV OFF preference match the baseline.
- **Regression results**. 47 focused JavaScript tests passed. Formatter checks passed independently with each of the three device timezone environments, and the local DST engine fixtures passed. No fresh production browser, Pine compilation or physical iPhone delivery test was part of this local change.

## Files modified

- `app/static/` — `operator-time.js`, `activation-feasibility.js`, `app.js`, `group-evidence.js`, `group-radar.js`, `migration-path.js`, `mrz-robustness.js`, `notifications.js`, `opportunity-comparison.js`, `opportunity-map.js`, `radar-refresh.js`, `stdev-view.js`, `symbol-investigation.js`, `workspace.js`.
- Active HTML asset references — `app/static/index.html`, `dock.html`, `activation-feasibility.html`, `mrz-robustness.html`. Archived robustness consumer — `app/dormant/mrz-robustness-report.js` and `mrz-robustness-report.html`.
- Regression — `tests/test_operator_time.js`, `tests/test_monitor_presentation.js`.

## Local inspection

- [ETHUSDT migration #24](http://127.0.0.1:18950/mrz/symbols?symbol=ETHUSDT&tab=map&event=ETHUSDT%3A24%3AMRZ_MIGRATED%3ACRYPTOCOM%3AETHUSDT%7C4.3%7CBTD%7Creclaim%7C1797283980000)
- [Group Radar with Crypto expanded](http://127.0.0.1:18950/mrz/watchlists?group=all&window=20D&expand=2)
- [XCUUSD docked Opportunity Map](http://127.0.0.1:18950/dock/opportunity-map/XCUUSD?event=mss%3A2431bf49-cec3-5153-9515-66a5cdbd1bfb)
- [Before](/Users/tonywong/.codex/visualizations/2026/11/15/01a1dce4-63d3-7ad3-8c0d-39d574c3557e/stage-8h-before.png) · [After](/Users/tonywong/.codex/visualizations/2026/11/15/01a1dce4-63d3-7ad3-8c0d-39d574c3557e/stage-8h-after.png) · [After, selected evidence](/Users/tonywong/.codex/visualizations/2026/11/15/01a1dce4-63d3-7ad3-8c0d-39d574c3557e/stage-8h-selected-after.png)
