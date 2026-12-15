# EDGE 2.0 — Stage 8E MSS Signal Discovery and Active MSS Bias

**Local acceptance verdict — GO.** Stage 8E is ready for operator acceptance on port 18950. The comparison uses a read-only local restore of the production-derived Stage 8D backup. Production deployment requires separate authorization.

## Implementation

- Group Radar now displays **Active MSS Bias**, **MSS Bias Breadth**, and **MSS Bias** in expanded Group Members. Current direction uses **Bullish** and **Bearish** in tiles, active filters, contributor pills, drawers, and Symbol Overview. Supporting MSS evidence shows bias commencement and whether the break still supports the current bias.
- The existing MSS Tracker tile exposes independent **Total**, **BUY**, and **SELL** targets. Each opens the same MSS evidence drawer with the corresponding direction selected. Verified zero counts remain distinct from unavailable evidence.
- The summary and drawer share the directional tally over the deduplicated MSS occurrence list from the existing authoritative Group Radar snapshot. Counts retain the original occurrence timestamp and include subsequently invalidated and superseded events. Active bias uses the existing lifecycle projection and group aggregation, including total group membership as the breadth denominator. The API contract and all canonical calculations are unchanged.
- Stage 8D refresh continues to replace the live snapshot as a unit while open historical drawers retain their original snapshot. Reopened drawers, expanded members, filter controls, and Symbol Workspace reflect the latest successful evaluation. The update adds no requests or refresh timers.

## Reconciliation

Local CEL checkpoint `609a91ac-bba3-4ea8-98f8-cc208a51ab19:1771`. Each period read used its own internally consistent cutoff on 15 Dec 2026, between 01:12:41 and 01:12:43 UTC−4.

| Metric | 24H | 5D | 20D |
|---|---:|---:|---:|
| MSS total | 0 | 0 | 4 |
| BUY signals | 0 | 0 | 2 |
| SELL signals | 0 | 0 | 2 |
| Bullish groups / unique symbols | 1 / 1 | 1 / 1 | 1 / 1 |
| Bearish groups / unique symbols | 2 / 8 | 2 / 8 | 2 / 8 |

The four 20D signals match the operator’s reference at the recorded occurrence times in UTC−4. SOLUSDT BUY on 27 Nov at 06:23, XAUUSD BUY on 2 Dec at 17:11, SOLUSDT SELL on 3 Dec at 00:26, and SUIUSDT SELL on 3 Dec at 21:35. SOLUSDT contributes one current bearish bias. Crypto breadth is Bearish 7/14 (50%). Precious Metals is Bullish 1/5 (20%) and Bearish 1/5 (20%). An earlier local fixture held an older checkpoint and did not yet contain the cited SUIUSDT signal.

### Isolated lifecycle counters

| Evaluation step | Bullish / bearish instruments | Bullish / bearish groups | Total MSS | BUY / SELL |
|---|---:|---:|---:|---:|
| Before establishment | 0 / 0 | 0 / 0 | 0 | 0 / 0 |
| Bearish establishment | 0 / 2 | 0 / 2 | 2 | 0 / 2 |
| Same-direction reinforcement | 0 / 2 | 0 / 2 | 3 | 0 / 3 |
| Partial support invalidation | 0 / 2 | 0 / 2 | 3 | 0 / 3 |
| Opposing bullish replacement | 1 / 1 | 2 / 1 | 4 | 1 / 3 |
| Complete invalidation without opposing MSS | 0 / 1 | 0 / 1 | 4 | 1 / 3 |
| Recross without new MSS | 0 / 1 | 0 / 1 | 4 | 1 / 3 |
| Fresh qualifying bullish MSS | 1 / 1 | 2 / 1 | 5 | 2 / 3 |
| All signals age out of 20D | 1 / 1 | 2 / 1 | 0 | 0 / 0 |

The bearish peer keeps its group in the bearish count after replacement. Browser tests fed projections from the existing lifecycle reducer through the normal refresh responses and checked the summary, breadth pills, expanded member rows, newly opened global and group drawers, and Symbol Overview. The open historical SELL drawer retained its earlier three-event snapshot while the total advanced to four. An HTTP 503 retained prior counts, and the next successful refresh recovered the healthy indicator.

## Validation and files

- **24 JavaScript tests** passed for Group Radar, Symbol Workspace evidence, and the Stage 8D scheduler. **13 Python tests** passed for lifecycle reconciliation and the live API against a disposable PostgreSQL database. The live API test observed zero notification rows.
- Desktop Chromium at 1440 × 900 and mobile emulation at 390 × 844 verified all three periods, Total/BUY/SELL drawer selection, bias filters and drawers, the exact SOLUSDT MSS link to Symbol Workspace, and the current bearish bias. Browser captures use the four-event backup. A separate desktop run observed the scheduled refresh at 60 seconds with the BUY drawer content and DOM preserved.
- STDEV defaults to OFF. The backup’s saved setting was OFF and had no opt-in time. Stage 8E did not change notification preferences, evidence eligibility, lifecycle rules, or CEL records.

Implementation files are `app/static/group-radar.js`, `app/static/group-radar.css`, `app/static/group-evidence.js`, `app/static/workspace.js`, `app/static/symbol-investigation.js`, `app/static/index.html`, and `app/static/dock.html`. Regression changes are in `tests/test_group_radar.js` and `tests/test_unified_mss.py`.

- [Group Radar with Crypto expanded](http://127.0.0.1:18950/mrz/watchlists?group=all&window=20D&expand=2)
- [20D SELL signals](http://127.0.0.1:18950/mrz/watchlists?group=all&window=20D&drawer=mss&drawer_window=20D&drawer_direction=SELL)
- [SOLUSDT Symbol Workspace](http://127.0.0.1:18950/mrz/symbols?symbol=SOLUSDT&tab=map)
- [Desktop screenshot](/Users/tonywong/.codex/visualizations/2026/11/15/01a1dce4-63d3-7ad3-8c0d-39d574c3557e/stage-8e-desktop.png)
- [Mobile screenshot](/Users/tonywong/.codex/visualizations/2026/11/15/01a1dce4-63d3-7ad3-8c0d-39d574c3557e/stage-8e-mobile.png)
