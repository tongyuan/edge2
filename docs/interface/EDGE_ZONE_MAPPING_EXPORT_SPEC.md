# EDGE Zone Mapping Export v1

## Transport and validity

The clipboard payload is a text document. Its first line is the header and each following LF-delimited line represents one drawable zone. Fields use the vertical bar (`|`). There are no comments, quoting rules, subrecords, blank lines or trailing separator. A reader may normalize platform CRLF to LF and accept one final line terminator. Null is the exact token `~`. Literal reserved characters within fields are encoded as `%25` (percent), `%7C` (bar), `%7E` (tilde), `%0D` (carriage return) and `%0A` (line feed). Split before decoding. Accept only those escapes and decode once. A sequential decoder must decode `%25` last. Commas in the coverage code field separate a list of tokens.

Pine v6 can split the document from an `input.text_area` using `str.split`. This contract uses fixed field positions and typed fields. It needs no JSON parser. [TradingView Pine inputs](https://www.tradingview.com/pine-script-docs/concepts/inputs/) · [TradingView Pine strings](https://www.tradingview.com/pine-script-docs/concepts/strings/)

## Header fields

| Position | Field | Values and meaning |
| ---: | --- | --- |
| 1 | Magic | `EDGEZM` |
| 2 | Schema version | `1` |
| 3 | Export type | `FULL` or `SELECTED` |
| 4 | EDGE symbol | Canonical EDGE symbol, required even when the CEL instrument ID is unavailable |
| 5 | EDGE CEL instrument ID | Stable ID where available, else null |
| 6 | TradingView ticker | Exact source-qualified ticker where unambiguous, else null |
| 7 | Evidence scope | `latest` for FULL. `current`, `checkpoint` or `reconstructed` for SELECTED |
| 8 | CEL checkpoint | Token when a verified evidence cursor was consulted. A FULL export can also contain current native evidence as indicated by its coverage |
| 9 | Native as-of cutoff | Fixed UTC−4 timestamp when a native boundary applies. Null for a checkpoint-only selection |
| 10 | Export timestamp | Fixed UTC−4 timestamp of serialization |
| 11 | Record count | Nonnegative integer. SELECTED has exactly one. FULL may contain zero |
| 12 | Coverage | Sorted, comma-delimited codes, or null |

## Zone fields

| Position | Field | Values and meaning |
| ---: | --- | --- |
| 1 | Zone identity | `m:` plus CEL logical evidence ID, `n:` plus native MRZ event key when no alias exists, or `e:` plus canonical Near Miss episode key |
| 2 | Zone type | `MRZ` or `NM` |
| 3 | Route | `BTD` or `STR` |
| 4 | Occurred | Canonical activation, succeeding migration or candidate occurrence |
| 5 | Start | Activation or migration occurrence for MRZ. Authoritative candidate occurrence for Near Miss |
| 6 | End | Authoritative MRZ succession or Near Miss episode end, or null when unknown or not applicable |
| 7 | Upper bound | Exact source decimal |
| 8 | Midpoint | Exact source decimal |
| 9 | Lower bound | Exact source decimal |
| 10 | MRZ state | `active`, `historical` or null. State applies within the export scope. Null on Near Miss and where mixed coverage cannot establish the prior state |
| 11 | Near Miss deviation | Source decimal percentage (e.g. `1.24` means 1.24%). Null on MRZ or if unavailable |

The exporter preserves source decimal text, expands scientific notation without a binary-float conversion and validates positive width and midpoint within bounds. The renderer converts decimals only when drawing. All timestamps are ISO 8601 with fixed `-04:00`, retaining up to six canonical fractional digits. A Pine consumer can parse calendar components with `timestamp("UTC-4", year, month, day, hour, minute, second)`, then add the first three fractional digits right-padded to milliseconds. Keep the source timestamp and input record ordinal for precision and ordering beyond Pine's millisecond chart coordinates. Use `xloc.bar_time`. Equal timestamps and zero-duration lifecycle boundaries are possible. Draw them without inferring a duration. Absence of an end does not authorize extending a historical zone. [TradingView Pine time](https://www.tradingview.com/pine-script-docs/concepts/time/) · [TradingView lines and boxes](https://www.tradingview.com/pine-script-docs/visuals/lines-and-boxes/)

## Coverage codes

| Code | Meaning |
| --- | --- |
| `cel_coverage_limited` | Sealed read reports partial or unavailable evidence |
| `cel_unavailable` | A CEL checkpoint was unavailable to latest export |
| `native_current` | Scope includes the current native projection |
| `legacy_reconstructed` | Wall-clock reconstruction with unverified original publication |
| `near_miss_current_unsealed` | Current Near Miss evidence is outside the sealed ledger |
| `near_miss_outside_replay` | Near Miss is excluded at replay boundaries |
| `near_miss_unavailable_or_unreliable` | At least one native episode lacks an eligible, reliable candidate snapshot |
| `mrz_zone_projection_incomplete` | A native history state is missing from the authoritative zone projection |
| `unlinked_native_mrz` | A current native zone lacks a verified CEL alias |
| `native_version_after_seal` | The current native version was recorded after the selected seal |
| `mixed_mrz_lifecycle` | Native and sealed views disagree on the active slot. The unresolved earlier slot has unknown state/end |
| `undrawable=N` | N source rows had missing or invalid drawable fields |
| `ticker_unavailable` | No unique exact qualified source ticker |
| `no_drawable_mrz`, `no_drawable_evidence` | The corresponding eligible set is empty in the available scope |

The shared Near Miss projection uses reliable candidate snapshots or corroborated persisted native formation evidence. The identity is anchored to the existing episode key. A missing midpoint may be derived exactly from the same recorded bounds. Optional unknown deviation and end stay null. The exporter never calculates a historical percentage from a current price range. One retained candidate per episode is drawn and exported. Repeated episodes for the same exact canonical candidate resolve to one zone without synthesizing a continuous time interval.

Additional coverage codes are `near_miss_native_formation`, `near_miss_duplicate=N`, `nm_identity_unavailable`, `nm_occurrence_unavailable`, `nm_source_unconfirmed`, and `nm_prices_unavailable`. `undrawable=N` includes omitted required-evidence records. Duplicate references resolved to a single exported zone do not count as unavailable. The prior `near_miss_unavailable_or_unreliable` code may appear in older exports.

## Replacement, reconciliation and errors

A FULL snapshot replaces all prior zones for the same EDGE instrument. A SELECTED payload upserts its one zone by ID within the matching instrument. Consumers should validate the complete payload before applying any change. Reject a wrong magic or unsupported version, invalid field count, duplicate IDs, malformed escape, timestamp or number, inconsistent enum/type combinations or count mismatch. Report malformed or incompatible data and keep the previous chart intact. A null ticker requires explicit instrument matching before rendering. Validate qualified ticker and scope before applying a payload to a chart. An older SELECTED replay payload should be explicitly treated as historical, with separate scope or operator confirmation before updating a current display.

Current native keys resolve to published logical IDs when unambiguous. The latest export prefers the visible sealed version, excludes published retractions, and includes available newer native versions without repeating the logical ID. Unknown or unlinked native keys use their own canonical identity. A native key may later acquire a CEL alias. In that case a subsequent FULL replacement is the reconciliation mechanism. With equal occurrence times, preserve the source ordering, with sealed MRZ followed by native additions and Near Miss at equal time across sources. No verified common publication order is asserted across those sources. Unknown fields remain null. The exporter refuses conflicting records with the same ID.

## Actual fixture examples

- [Selected AMZN](examples/stage-5c-i/selected-AMZN.txt) and [complete AMZN](examples/stage-5c-i/full-AMZN.txt) reconcile the same Near Miss identity with the three MRZ states.

- [Selected XLP Near Miss](examples/stage-5c-i/selected-XLP.txt) and [complete XLP mapping](examples/stage-5c-i/full-XLP.txt). The selected record has the same identity and fields in both payloads.
- [Complete NVDA snapshot](examples/stage-5c-i/full-NVDA.txt)
- [Selected XCUUSD Near Miss](examples/stage-5c-i/selected-xcuusd-nm.txt)
- [Selected QAUP replay zone](examples/stage-5c-i/selected-qaup-replay.txt)
- [Corrected QAHOLD complete snapshot](examples/stage-5c-i/corrected-QAHOLD.txt)
- [SOLUSDT complete snapshot](examples/stage-5c-i/full-SOLUSDT.txt)
- [DPST with no drawable zones](examples/stage-5c-i/empty-DPST.txt)

The largest sampled history, SOLUSDT, produced 31 records and 5,157 bytes. TradingView documents a 40,960-character string/input limit and up to 500 IDs each for boxes, lines and labels. EDGE exports the full payload and warns when its text exceeds one Pine input. A future indicator should reject a payload it cannot load or draw within its resource budget. Splitting or paging an input would require separate implementation. [TradingView Pine input limit](https://www.tradingview.com/pine-script-docs/concepts/inputs/) · [TradingView drawing limits](https://www.tradingview.com/pine-script-docs/writing/limitations/)

# EDGE Zone Mapping Export v2

Version 2 remains available through Copy v2, for ordinary zone selections, and when Copy Mapping has no eligible unified MSS. The v1 contract above remains the legacy input format for a compatible renderer. Version 2 uses the same LF framing, field delimiter, reserved-character escaping, null representation, decimal precision, and fixed UTC−4 timestamps. Fields below are listed in wire order. Counts are decimal integers. Examples were generated against the isolated EDGE database.

## Record layout

| Line | Fields in order |
| --- | --- |
| Header (18 fields) | `EDGEZM`, `2`, export type, symbol, CEL instrument ID, TradingView ticker, evidence scope, checkpoint, native cutoff, export timestamp, drawable zone count, sorted coverage codes, pivot count, MSS count, selection type, focused ID, resolved sequence origin zone ID, latest included MSS ID |
| Zone (15 fields) | `Z`, the eleven v1 zone fields in their original order, geometry source scope, geometry source checkpoint, geometry version ID |
| Structural classification (13 fields) | `P`, logical pivot ID, MRZ zone ID, classification, maturity, pivot occurrence, confirming-state occurrence, confirmation first-known time, anchor version ID, confirmation version ID, source scope, source checkpoint, verification |
| Verified MSS (20 fields) | `M`, stable MSS ID, direction, occurrence, triggering zone ID, triggering version ID, triggering midpoint, consumed CEL pivot UUID, broken logical pivot ID, broken zone ID, broken anchor version ID, broken classification, broken pivot occurrence, broken price, confirming zone ID, confirming state version ID, confirming state occurrence, consumed pivot version ID, exact event checkpoint, `verified` |
| MSS sequence (3 + N fields) | `S`, focused MSS ID, number of supporting state identities, ordered MRZ zone IDs |

The header scope is `latest` for FULL or `current`, `checkpoint`, or `reconstructed` for SELECTED. Geometry and pivot scope use the three source scopes. A sealed FULL can include `current` native geometry added or corrected after the seal, including Near Miss. Its individual Z and P scope fields disclose that source. Confirmation occurrence is the timestamp of the confirming state. First-known time is separately nullable, especially at sealed checkpoints without a certified wall-clock knowledge time. Publication proof remains available through the checkpoint and version references. Verification for P is `verified_inputs`, `partial`, or `native_unsealed`. A P uses `HIGH`, `LOW`, `HH`, `HL`, `LH`, `LL`, `EH` or `EL` and `confirmed` or `developing`. Copy Mapping emits equal-high (EH) and equal-low (EL) records only for confirmed canonical pivots. EH belongs to the high family and EL to the low family, retaining the same zone-based structural identity. V1.5.7 renders both as neutral structural labels. Developing rows have null confirmation fields. Neither ordinary observations nor Near Miss receive P records.

Z identities are byte-compatible with v1 after decoding. The P identity is `p:<zone-id>:<high-or-low>`, the instrument-scoped logical anchor and structural family. It remains stable across maturity changes and same-family reclassification. For a broken pivot, M carries both that logical ID and the journal's immutable consumed pivot UUID/version. MSS records use `mss:<canonical-MSS-id>` and directions `bullish` or `bearish`. M records follow canonical publication order from earlier to later, with the final included ID in the header. Readers use the explicit order, including when event timestamps tie. FULL and SELECTED can name the same MSS even when FULL has corrected latest geometry. M anchors come from the original immutable pin, including when its zone is outside current drawable coverage.

## Export scopes

- FULL is a replacement snapshot for the instrument. It ignores displayed ranges, active selections, chart pan and zoom, timeline filters and historical cursor. MRZ and Near Miss Z records retain v1 occurrence order and tie handling.
- SELECTED MRZ contains one Z and any P supported at the selected boundary. An M is included only if the zone and exact version triggered that verified MSS. Its embedded broken reference is sufficient for a line, even though the broken zone is intentionally outside this single-zone export.
- SELECTED NM contains one Z, including recorded deviation when available. It carries no P, M, or S and does not require an MRZ. Sealed replay excludes native Near Miss.
- SELECTED MSS repins to the exact selected event's original seal, even when chosen from a current or later replay timeline. It includes one M, one S, all drawable MRZ states belonging to S, and the P records supported at that seal. Its trigger zone ends only if the seal establishes an end. A bundle contains only the focused M, even if another MSS used one of the same zones.

## Supporting sequence

At the exact event seal, resolve the triggering migration, previous state, consumed opposing pivot and confirmation by canonical version. The structural classifier exposes the actual prior same-family comparison anchor it used when it classified the opposing pivot. Start at the earliest supporting migration of that comparison anchor or of the broken pivot. The local predecessor, anchor and confirmation establish the comparator and broken pivot. Each supporting version must match the consumed pivot's immutable input references. Follow exact previous-state links in the same activation lifecycle through the trigger, including unclassified states. This boundary shows how the eligible opposing pivot was derived without recursively importing the entire history of prior comparisons or treating a previous MSS as a boundary.

If that origin cannot be established, the exporter includes only the contiguous same-lifecycle suffix which can be proven backwards from the trigger. Its header origin stays null and coverage includes `sequence_origin_unresolved`. A missing trigger can leave S empty with `sequence_trigger_unavailable`. With `sequence_zone_unavailable`, S can retain a known canonical identity whose drawable geometry is absent. Z records follow S order for a bundle. The header Z count always refers to actual Z records, not the declared S count. No price or approximate timestamp joins qualify a sequence.

Additional coverage includes `structural_classification_unavailable`, `mss_evidence_unavailable=N`, `mss_broken_reference_unavailable`, `mss_midpoint_unavailable`, `mss_trigger_zone_not_in_export` and `mss_broken_zone_not_in_export`. The last code is expected on a single triggering MRZ selection. Existing v1 coverage tokens remain valid. Copied counts report actual zones and MSS, with applicable unavailable record counts.

## Actual v2 payloads and reconciliation

[Full QAUP](examples/edgezm-v2/full-QAUP.txt) · [Single triggering MRZ](examples/edgezm-v2/selected-MRZ.txt) · [XLP Near Miss](examples/edgezm-v2/selected-XLP-NM.txt) · [Earlier bullish MSS](examples/edgezm-v2/selected-QAUP-1.txt) · [Later bullish MSS](examples/edgezm-v2/selected-QAUP-2.txt) · [Bearish MSS](examples/edgezm-v2/selected-QACLOSED-1.txt).

See [sequence reconciliation and implementation validation](STAGE_5C_TRADINGVIEW_INTEGRATION.md#edgezm-v2-local-validation) and the [Pine renderer contract](EDGE_ZONE_MAPPER_V1_1_RENDERING_SPEC.md).

# EDGE Zone Mapping Export v3

Version 3 carries the unified MSS contract. Copy Mapping selects v3 when the canonical reader returns eligible MSS. Copy Selected uses v3 for a selected unified MSS. Copy v2 remains available for FULL and formerly supported sealed MSS. Ordinary selected MRZ and Near Miss outputs, and explicitly pinned legacy MSS selections, retain v2.

## Wire format

Reuse v2 LF framing, field separator, percent-escapes and exact null token. Split fields before decoding. Decode the five recognized escapes exactly once. Preserve decimal text and ISO 8601 fixed UTC−4 timestamps with up to six source fractional digits. Readers can normalize CRLF and accept one trailing line terminator. Unsupported versions and unknown record types fail closed.

| Line | Fields in order |
| --- | --- |
| Header (22) | First 18 v2 positions, with version `3` and counts/latest ID referring to unified MSS in positions 14 and 18. Append C count, Q count, E count, M count. The v2 sequence-origin zone position is null. Q supplies the exact canonical sequence, including its first state. |
| Zone Z (15), Pivot P (13), Verified M (20) | Exact v2 layouts and meanings. M uses its original immutable v2 MSS identity. M is proof material in v3 and does not create an additional plotted MSS. |
| Canonical state C (13) | `C`, state ID, positive canonical sequence number, `MRZ_ACTIVATED` or `MRZ_MIGRATED`, occurrence, lower bound, midpoint, upper bound, trigger tick, CEL logical evidence ID or null, CEL version ID or null, CEL publication number or null, source trigger observation identity or null. State ID is the native event key for reconstruction or `v:<CEL version ID>` for the immutable pinned state. |
| Unified MSS U (13) | `U`, stable unified `mss:<ID>`, `bullish` or `bearish`, original occurrence, triggering C ID, immediately preceding C ID, broken pivot C ID, `LH` for bullish or `HL` for bearish, confirming C ID, comparison pivot C ID, basis, historical coverage, pivot detector version. |
| Canonical sequence Q (3 + N) | `Q`, unified MSS ID, state count, and exact C IDs in canonical path order. |
| Sealed proof link E (5) | `E`, unified MSS ID, immutable M ID, immutable CEL activation lifecycle ID, seal recorded timestamp. |

The producer writes header, Z, P, M, C, U, Q and E in that order. Each Z, P, M or C identity appears once. U, Q and E are keyed by the unified MSS ID. Shared C references across Q records preserve their complete individual sequences. U follows the authoritative unified event order. C order across different events is first appearance in those sequences. Q is the source of within-event canonical ordering.

## Provenance and validation

- `chronological_projection` uses the existing unified canonical MSS reader's exact prior comparison, broken confirmed pivot, confirming migration, predecessor and trigger. The U coverage is `available_canonical_prefix`. C may have a logical CEL alias and a version ID. Those IDs alone certify neither a sealed MSS nor historical knowledge time. Reconstructed U rows have no E or M.
- `sealed_proof` pins the original event checkpoint and resolves the exact v2 proof and linked supporting sequence from it. E joins the unified identity to the original M. The exporter validates instrument, direction, occurrence, price, comparator and canonical state identities before serialization. If the current chain is unresolved, a retained immutable event can still use the original complete seal. A broken or incomplete proof path blocks v3 rather than substituting a different sequence. The original v2 proof export remains available at its prior eligibility.
- A Q ends on the trigger and its penultimate item is the immediately preceding migration. It contains the comparison, anchor and confirmation in chronological order. Canonical sequence numbers may skip route-only entries. The ordering is strictly increasing by canonical sequence and occurrence. Use the explicit predecessor and confirmation reference rather than imposing arithmetic contiguity on sequence numbers.
- Validate field and declared record counts, instrument, required identities, finite decimal syntax, bound geometry, positive ticks, timestamp format, direction, sequence order, unique identities, reference completeness and one E/M per sealed U. Proof timestamps and exact geometry must match their C references. Unresolved candidates are excluded before serialization. A known qualified event with an invalid or missing reference blocks that v3 payload. No substitution or truncation is applied.
- FULL ignores the chart viewport, selected event and Radar window. It includes the existing Z/P mapping and all qualifying U records, including inactive and superseded events. Q entries are evidence for each MSS, with no connecting instruction between unrelated FULL zones.
- SELECTED contains one U and its exact Q, shared records only once, and associated MRZ Z/P where available. If geometry is absent from the existing zone projection, the C record still carries canonical midpoint and bounds and export coverage discloses the projection gap. The focused ID in the header equals the selected U identity. No adjacent MSS is included. A historical explicit CEL SELECTED export stays pinned to its authorized scope.
- FULL and SELECTED use the same unified U identity within the same instrument. A Stage 6B consumer should use that pair as the plotting deduplication key. It should validate the payload before updating drawings and explicitly reject unsupported versions. Do not render M as a second label in v3.

## Stage 6B rendering handoff

Use U direction and occurrence for the MSS label. Resolve the trigger and immediate predecessor C records for the triggering connection. The broken C record and the U classification give the broken-reference horizontal level and its original anchor. Read the ordered Q for a selected investigation path only. C carries canonical midpoint and bounds, and Z still governs zone occurrence, end, geometry and lifecycle. Parse calendar components using a fixed `UTC-4` offset. Preserve the source fractional timestamp and order when chart time resolution is lower.

The v3 clipboard path refuses a payload over 40,960 characters and offers exact SELECTED or v2 alternatives. It preserves all eligible evidence within the limit. Preserve v2 input compatibility during rollout. v3 requires the Stage 6B mapper. Existing visual options and independent FULL and SELECTED settings remain requirements for Stage 6B. Drawing limits and coordinate behavior require consumer-side tests. [Pine strings](https://www.tradingview.com/pine-script-docs/concepts/strings/) · [Pine drawing limits](https://www.tradingview.com/pine-script-docs/writing/limitations/)

See the [Stage 6A handoff and fixture index](../architecture/UNIFIED_MSS_STAGE_6A_EXPORT_INTEGRATION.md#stage-6b-handoff).

## Version 4 — Independent MSS lifecycle

EDGEZM v4 retains the v3 Z/P/M/C/U/Q/E definitions and immutable proof bytes. The header adds two fields after the v3 22 positions: lifecycle record count and selected invalidation identity (null unless SELECTED focuses an invalidation). FULL may identify an exact sealed checkpoint. SELECTED retains its original MSS focus in the existing header and identifies the invalidation in the new field.

One L record follows the U/Q/E/M inventory for each included U.

| Field | Meaning |
| --- | --- |
| 1–3 | `L`, original `mss:<stable-id>`, `INTACT` / `INVALIDATED` / `UNRESOLVED` |
| 4 | Lifecycle duration in whole seconds, or null if unavailable |
| 5–8 | Stable `mss-invalidation:<id>`, native invalidating migration key, canonical evidence ID, exact migration version ID |
| 9–12 | Invalidation occurrence timestamp, exact invalidating midpoint, publication number, publication timestamp |

Fields 5–12 are null for intact and unresolved breaks. A valid invalidation follows the original break and crosses strictly beyond its original reference in the opposing direction. Its occurrence and publication must be within the export boundary. The consumer draws the existing U path, terminates an invalidated reference at that migration, marks the invalidation amber and mutes the original break. Intact references may extend right. Unresolved evidence is visibly limited. No candle-derived validity is permitted. v1–v3 retain their original parser and proof contracts.

[Full XAUUSD](examples/edgezm-v4/full-XAUUSD.txt) · [Selected XAUUSD invalidation](examples/edgezm-v4/selected-XAUUSD-invalidation.txt) · [Before invalidation at checkpoint 2200](examples/edgezm-v4/checkpoint-2200-XAUUSD.txt) · [After invalidation at checkpoint 2354](examples/edgezm-v4/checkpoint-2354-XAUUSD.txt) · [Rejected equality payload](examples/edgezm-v4/malformed-equality.txt)

The supplied V1.4.5 Pine source is preserved outside this worktree. The isolated candidate is `pine/EDGE ZONE MAPPER.pine` V1.5.6. TradingView compile and actual rendering acceptance are required for final mapper readiness.

## Version 5 — Separate triggering and originating invalidation pivots

Current lifecycle projections carry rule version `MSS-LIFECYCLE-4` (previously `MSS-LIFECYCLE-2` and `MSS-LIFECYCLE-3`) and export as EDGEZM v5. All three rule versions use the same record layout. The v4 envelope shape (24 fields), Z/P/M/C/U/Q/E definitions and immutable historical proof bytes remain unchanged. L increases from 12 to 15 fields. Positions 1–12 retain their prior field definitions. Three additional fields identify the originating invalidation pivot, its confirmed classification and the canonical migration confirming it.

| Field | Meaning |
| --- | --- |
| 13 | Originating invalidation C identity, or null for unavailable originating evidence |
| 14 | Originating confirmed `HL`, `LL` or `EL` for a bullish MSS, or `LH`, `HH` or `EH` for a bearish MSS, or null |
| 15 | Confirming migration C identity, or null |

Both C identities must appear in the original Q sequence. Use the actual latest confirmed swing of the required side after the broken pivot, including a swing confirmed by the trigger. The originating pivot follows the broken pivot, its confirmation is adjacent and occurs at or before the triggering migration, and the two surrounding canonical midpoints prove an actual turning swing. For a verified active or invalidated lifecycle all three fields are mandatory. An UNRESOLVED break may have all three null, and fields 5–12 remain null unless invalidated. The original U broken pivot continues to prove the qualifying break and immutable E/M proof retains its original meaning. The new invalidation uses strict exact decimal comparison with the originating pivot's C midpoint. Equality is rejected as an invalidation. Historical checkpoints cannot contain future origin-confirmation or invalidation publications.

The V1.5.6 development mapper reads v1–v5 and accepts all six originating swing classifications. The original qualification U record still requires a broken LH or HL. For v5 it draws the broken reference only through the triggering migration. The Show invalidation lines setting is enabled by default and controls the originating HL/LL/EL or LH/HH/EH reference only. An active reference is a dashed directional ray of width 2 (teal bullish, red bearish). A canonical invalidation is a finite solid amber segment of width 3 with a small amber endpoint tick at the exported invalidating migration. The existing trigger leg, label with broken price and MRZ zone geometry remain available independently of this setting. The drawing budget counts the extra endpoint tick and the parser validates elapsed lifecycle duration as a non-negative integer rather than a record count. Previous v4 payloads remain readable as the legacy broken-reference lifecycle representation. Re-export in v5 to obtain the corrected validity. The mapper never derives structural validity from candle movement. Actual TradingView compilation and rendering require separate acceptance.

Examples in `examples/edgezm-v5/` include XAUUSD FULL, selected bearish break, checkpoints 2200 and 2354, ZECUSDT selected invalidation and rejected equality and broken-anchor fixtures. V1.5.5 adds [selected ZECUSDT bearish HH](examples/edgezm-v5/selected-ZECUSDT-bearish-HH.txt), [selected BTCUSDT bullish LL invalidation](examples/edgezm-v5/selected-BTCUSDT-bullish-LL-invalidated.txt), and [rejected LL equality](examples/edgezm-v5/malformed-LL-equality.txt). V1.5.6 adds [SPXUSDT EL invalidation](examples/edgezm-v5/selected-SPXUSDT-bullish-EL-exact-invalidation.txt), [isolated QAEH EH invalidation](examples/edgezm-v5/synthetic-QAEH-EH-exact-invalidation.txt), and [rejected EH equality](examples/edgezm-v5/malformed-EH-equality.txt). V1.5.6 retained the existing P-record vocabulary. V1.5.7 adds confirmed EH and EL labels using the existing P-record format and identity rules. Existing v3/v4 fixtures are retained.
