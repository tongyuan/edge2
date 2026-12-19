const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const vm = require("node:vm");
const investigation = require("../app/static/symbol-investigation.js");
const migration = require("../app/static/migration-path.js");

const timestamp = "2026-11-04T23:58:40Z";
const state = (key, sequence, price) => ({
  event_key: key, sequence, event_type: sequence === 1 ? "MRZ_ACTIVATED" : "MRZ_MIGRATED",
  route: "BTD", observed_at: timestamp, lower: price, upper: price, midpoint: price,
});
const older = state("older", 1, "143.000");
const selected = state("selected", 2, "144.000");
const identical = state("different-event", 3, "144.000");
const trigger = { evidence_id: "exact-id", version_id: "exact-version" };
const broken = { evidence_id: "older-id", version_id: "older-version" };
const event = {
  mss_id: "mss-1", event_type: "BULLISH_MSS", direction: "BUY", occurred_at: timestamp, migration_midpoint: "144",
  trigger_evidence: trigger, broken_reference: { type: "LH", midpoint: "143", anchor_version_id: broken.version_id },
  checkpoint: "seal:30",
};
const detail = {
  symbol: "QAUP",
  mrz_lifecycles: [older, selected, identical].map((record) => ({ canonical_event_id: record.event_key })),
  observations: [{ canonical_event_id: "observation", event_type: "BTD_RECLAIM", effective_at: timestamp, price: "144" }],
};

test("current MSS keeps exact native chart identity and historical support without leaking into a seal", () => {
  const direct = {
    mss_id: "first-break", event_type: "BULLISH_MSS", direction: "BUY", occurred_at: timestamp,
    trigger: { native_key: selected.event_key, midpoint: "144", sequence: 2 },
    preceding_migration: { native_key: older.event_key },
    broken_pivot: { native_key: older.event_key, midpoint: "143", classification: "LH" },
  };
  const oldLife = { opportunity_id: "closed", supports: [{ mss_id: direct.mss_id,
    structurally_intact: true, active_lifecycle_eligible: false }], closure: { reason: "opposing_mss" } };
  const latest = { mss_history: [direct], opportunity_history: [oldLife], current_opportunity: { opportunity_id: "different" } };
  const history = { states: [older, selected, identical] };
  const model = investigation.create(detail, history, { mss_history: [event] }, null, latest);
  const item = investigation.resolve(model, { event: "mss:first-break", kind: "BULLISH_MSS" });
  assert.equal(item.stateKey, "selected");
  assert.equal(item.brokenStateKey, "older");
  assert.equal(item.previousStateKey, "older");
  assert.equal(item.support.structurally_intact, true);
  assert.equal(item.currentLifecycle, false);
  assert.equal(item.exportProof, undefined);
  assert.equal(investigation.filtered(model.rows, "MSS").length, 1);
  const earlier = investigation.create(detail, history, { mss_history: [event] });
  assert.equal(investigation.resolve(earlier, { event: "mss:first-break", kind: "BULLISH_MSS" }), null);
});

test("MSS joins a sealed trigger and opposing pivot by exact references, never by identical geometry", () => {
  const sealed = {
    native_mrz_references: { older: broken.evidence_id, selected: trigger.evidence_id },
    states: [{ ...older, ...broken }, { ...selected, ...trigger }],
  };
  const model = investigation.create(detail, { states: [older, selected, identical] }, { mss_history: [event] }, sealed);
  const result = investigation.resolve(model, { event: "mss:mss-1", ...{ evidenceId: "exact-id", versionId: "exact-version" } });
  assert.equal(result.stateKey, "selected");
  assert.equal(result.brokenStateKey, "older");
  assert.equal(investigation.resolve(model, { event: "different-event" }).stateKey, "different-event");
  assert.equal(investigation.resolve(model, { event: "observation" }).stateKey, undefined);
  assert.equal(investigation.filtered(model.rows, "ACT").length, 1);
  assert.equal(investigation.filtered(model.rows, "MRZ").length, 2);

  const changed = { ...selected, midpoint: "144.0000000000000000001" };
  const unmatched = investigation.create(detail, { states: [older, changed, identical] }, { mss_history: [event] }, sealed);
  assert.equal(unmatched.mss[0].stateKey, undefined);
  assert.equal(unmatched.mss[0].brokenStateKey, "older");
});

test("the timeline preserves original Near Miss evidence and distinguishes pivot and lifecycle records", () => {
  const pivot = { development_id: "dev", type: "HL", maturity: "developing", pivot_event_key: "selected", event_time: timestamp };
  const confirmed = { ...pivot, type: "HH", development_id: "confirmed", maturity: "confirmed" };
  const near = { episode_key: "episode", source_event_id: "candidate", candidate_midpoint: "124.1",
    candidate_lower: "124.00", candidate_upper: "124.20", observed_at: timestamp, deviation_pct: "1.21" };
  const result = investigation.create({ ...detail, structural_intelligence: { pivots: [pivot, confirmed] },
    near_miss_events: [{ canonical_event_id: "canonical-near", episode_key: "episode", deviation_pct: "1.21" }] },
  { near_misses: [near], states: [older, { ...selected, ...trigger }] }, {
    opportunity_history: [{ opportunity_id: "buy", direction: "BUY", status: "replaced",
      transitions: [{ action: "formed", checkpoint: "seal:20", migration_evidence: trigger }],
      closure: { checkpoint: "seal:30", migration_evidence: trigger } }],
  });
  assert.equal(investigation.filtered(result.rows, "NM").length, 1);
  assert.equal(investigation.filtered(result.rows, "NM")[0].deviation_pct, "1.21");
  assert.equal(investigation.filtered(result.rows, "HL").length, 0);
  assert.equal(investigation.filtered(result.rows, "HH").length, 1);
  const confirmation = { evidenceId: trigger.evidence_id, versionId: trigger.version_id };
  assert.equal(investigation.resolve(result, { development: "confirmed", ...confirmation }).stateKey, "selected");
  assert.equal(investigation.resolve(result, { development: "absent", ...confirmation }), null);
  assert.equal(investigation.filtered(result.rows, "BUY").length, 2);
  assert.equal(investigation.filtered(result.rows, "key").length, result.rows.length - 1);
});

test("confirmed equal pivots are dedicated neutral timeline events, deduplicated and exactly resolvable", () => {
  const equalHigh = { development_id: "eh", type: "EH", maturity: "confirmed",
    pivot_event_key: "older", midpoint: "143.0000001", event_time: timestamp,
    confirmation_event_key: "selected", confirmation_occurred_at: "2026-11-05T00:01:00Z",
    confirmation_time: "2026-11-05T00:02:00Z", verification: "verified_inputs" };
  const equalLow = { ...equalHigh, development_id: "el", type: "EL",
    pivot_event_key: "different-event", midpoint: "144.000", verification: "partial" };
  const developing = { ...equalLow, development_id: "developing", maturity: "developing" };
  const model = investigation.create({ ...detail, structural_intelligence: {
    pivots: [equalHigh, equalLow, developing], latest_development: equalLow,
  } }, { states: [older, selected, identical] });
  for (const [kind, pivot] of [["EH", equalHigh], ["EL", equalLow]]) {
    const events = investigation.filtered(model.rows, kind);
    assert.equal(events.length, 1);
    const row = events[0];
    assert.equal(row.canonical_event_id, pivot.development_id);
    assert.equal(row.price, pivot.midpoint);
    assert.equal(row.confirmation_at, pivot.confirmation_occurred_at);
    assert.equal(row.known_at, pivot.confirmation_time);
    assert.equal(row.stateKey, pivot.pivot_event_key);
    assert.equal(row.direction, undefined);
    assert.ok(investigation.filtered(model.rows, "all").includes(row));
    assert.ok(investigation.filtered(model.rows, "key").includes(row));
    assert.equal(investigation.resolve(model, {development: pivot.development_id}), row);
    assert.equal(investigation.resolve(model, {event: pivot.development_id, kind: "STRUCTURAL_"+kind+"_CONFIRMED"}), row);
  }
  assert.equal(investigation.resolve(model, {development: "developing"}).category, "pivot");
  assert.equal(investigation.pivotProvenance(investigation.filtered(model.rows,"EH")[0]), "Verified canonical inputs");
  assert.equal(investigation.pivotProvenance(investigation.filtered(model.rows,"EL")[0]), "Partial canonical evidence");
});

test("only lifecycle formations with an exact visible MSS are folded into that event", () => {
  const formed = { action: "formed", checkpoint: event.checkpoint, migration_evidence: trigger };
  const refreshed = { ...formed, action: "refreshed", checkpoint: "seal:31" };
  const lifecycle = { opportunity_id: "buy", direction: "BUY", status: "active",
    formation: { mss_id: event.mss_id }, transitions: [formed, refreshed] };
  const other = { ...lifecycle, opportunity_id: "other", formation: { mss_id: "another-mss" }, transitions: [formed] };
  const result = investigation.create(detail, { states: [] }, {
    mss_history: [event], opportunity_history: [lifecycle, other],
  });
  const rows = investigation.filtered(result.rows, "key");
  assert.equal(result.mss[0].opportunity_status, "active");
  assert.ok(rows.some((row) => row.canonical_event_id === "opportunity:buy:refreshed:seal:31"));
  assert.ok(rows.some((row) => row.canonical_event_id === "opportunity:other:formed:seal:30"));
  assert.ok(!rows.some((row) => row.canonical_event_id === "opportunity:buy:formed:seal:30"));
});

test("the structural viewport keeps the entire range from the first referenced pivot to the latest state", () => {
  const records = migration.prepareMigrationRecords([identical, older, selected]);
  assert.deepEqual(records.map((record) => record.event_key), ["older", "selected", "different-event"]);
  const intelligence = {
    pivots: [{ development_id: "ref", pivot_event_key: "selected" }, { development_id: "old", pivot_event_key: "older" }],
    recent_sequence_details: [{ development_id: "ref" }],
  };
  assert.deepEqual(migration.sequenceWindow(records, intelligence), { start: 1, size: 2 });
  assert.deepEqual(migration.sequenceWindow([], intelligence), { start: 0, size: 1 });
});

test("selected MSS geometry starts at the canonical reference and clips to the current plot", () => {
  const opposite = { event_key: "broken", midpoint: 117.5, x: 80, chainId: "chain" };
  const prior = { event_key: "prior", midpoint: 148, x: 120, chainId: "chain" };
  const trigger = { event_key: "trigger", midpoint: 116.15, x: 180, chainId: "chain" };
  const records = [opposite, prior, trigger];
  const event = { brokenStateKey: "broken", previousStateKey: "prior", stateKey: "trigger",
    broken_reference: { type: "HL", midpoint: "117.50" } };
  const plot = { left: 60, right: 220, top: 10, bottom: 80 };
  const project = (visible, leftOffset = 0) => migration.mssGeometry(event, records, visible,
    (record) => record.x - leftOffset, (price) => 170 - price, plot);
  const full = project(records);
  assert.deepEqual(full.referenceLine, { start: 80, end: 220, y: 52.5, price: "117.50" });
  assert.deepEqual(full.broken, { x: 80, y: 52.5 });
  assert.equal(full.leg.from.x, 120);
  assert.equal(full.leg.to.x, 180);
  const panned = project([trigger], 70);
  assert.equal(panned.referenceLine.start, plot.left);
  assert.equal(panned.broken, null);
  assert.equal(panned.leg.from.x, 50);
  assert.equal(panned.trigger.x, 110);
  assert.equal(project([opposite, prior]).trigger, null);
  assert.equal(project([], -200).referenceLine, null);
  assert.equal(migration.mssGeometry(null, records, records, () => 0, () => 0, plot), null);
});

test("MSS reports the matching lifecycle status within the supplied evidence scope", () => {
  const formation = { opportunity_id: "buy", direction: "BUY", formation: { mss_id: event.mss_id } };
  const transition = { action: "refreshed", checkpoint: event.checkpoint, migration_evidence: trigger };
  const unrelated = { opportunity_id: "sell", direction: "SELL", status: "verified_active", transitions: [transition] };
  const model = (opportunity_history) => investigation.create(detail, { states: [] }, { mss_history: [event], opportunity_history });
  assert.equal(model([unrelated, { ...formation, status: "invalidated" }]).mss[0].opportunity_status, "invalidated");
  assert.equal(model([{ ...formation, status: "verified_active" }]).mss[0].opportunity_status, "verified_active");
  assert.equal(model([unrelated]).mss[0].opportunity_status, undefined);
  const refreshed = { ...formation, formation: { mss_id: "prior-mss" }, status: "replaced", transitions: [transition] };
  assert.equal(model([unrelated, refreshed]).mss[0].opportunity_status, "replaced");
});


test("refresh keeps the selected MSS proof and updates its lifecycle relationship", () => {
  const window = { edgeChartViewport: require("../app/static/chart-viewport.js") };
  vm.runInNewContext(fs.readFileSync(require.resolve("../app/static/opportunity-map.js"), "utf8"), { window });
  const { retainSelection, refreshOpportunityViewport } = window.edgeOpportunityMap;
  const before = { ...event, canonical_event_id: "mss:mss-1", category: "MSS", price: event.migration_midpoint,
    opportunity_status: "verified_active", currentLifecycle: true };
  const closed = { ...before, opportunity_status: "invalidated", currentLifecycle: false };
  assert.equal(retainSelection(before, closed), closed);
  const replacement = { ...closed, price: "148", opportunity_status: "replaced" };
  const retained = retainSelection(before, replacement);
  assert.equal(retained.price, "144");
  assert.equal(retained.opportunity_status, "replaced");
  assert.equal(retained.currentLifecycle, false);
  assert.equal(retained.retainedEvidence, true);

  const earlier = { ...detail, as_known_at: "2026-11-04T23:59:00Z" };
  const latest = { ...earlier, as_known_at: "2026-11-05T00:01:00Z" };
  const manual = { minimum: Date.parse("2026-11-01T00:00:00Z"), maximum: Date.parse("2026-11-02T00:00:00Z") };
  const refreshed = refreshOpportunityViewport(earlier, latest, manual, 90);
  assert.equal(refreshed.minimum, manual.minimum);
  assert.equal(refreshed.maximum, manual.maximum);
  const base = refreshOpportunityViewport(earlier, earlier, null, 90);
  assert.equal(refreshOpportunityViewport(earlier, latest, base, 90).maximum, Date.parse(latest.as_known_at));
});
