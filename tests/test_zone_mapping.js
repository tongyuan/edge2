const assert = require("node:assert/strict");
const { test } = require("node:test");
const mapping = require("../app/static/zone-mapping.js");
const ui = require("../app/static/interface-foundation.js");

const occurred = "2026-11-30T01:00:00.123456Z";
const later = "2026-11-30T01:00:00.123457Z";
const instrument = { symbol: "QAUP", id: "cel-instrument" };
const row = (id, start = occurred, end = null) => ({
  canonical_event_id: id, event_type: "MRZ_MIGRATED", route: "BTD", effective_at: start,
  ended_effective_at: end, upper_bound: "2.000", lower_bound: "1E-8", price: "1.0000000001",
});
const near = { ...row("candidate"), episode_key: "nm|%\n~", event_type: "MRZ_NEAR_MISS", deviation_pct: "1.21" };
const fixed = new Date("2026-12-02T00:10:00.000Z");
const scope = (rows, options = {}) => mapping.readScope({
  mrz_lifecycles: rows, near_miss_events: [near], as_known_at: later,
  evidence_snapshot: { verification_status: "partial" },
}, { instrument, ...options });
const records = (serialized) => serialized.text.split("\n").slice(1)
  .filter((line) => line.startsWith("Z|")).map((line) => line.split("|").slice(1, 12));

test("UTC−4 retains the exact source fractional seconds, converts offsets and does not follow DST", () => {
  assert.equal(mapping.timestamp(occurred), "2026-11-29T21:00:00.123456-04:00");
  assert.equal(mapping.timestamp("2026-07-01T09:00:00.123456+08:00"), "2026-06-30T21:00:00.123456-04:00");
  assert.equal(mapping.timestamp("2026-01-01T01:22:00Z"), "2025-12-31T21:22:00-04:00");
  assert.equal(mapping.timestamp(null), null);
});

test("export uses durable IDs, preserves ties and the original decimals, and escapes reserved delimiters", () => {
  const evidence = scope([row("activation", occurred, occurred), row("successor", occurred, later), row("active", later)],
    { aliases: { activation: "logical-1", successor: "logical-2", active: "logical-3" } });
  const exported = mapping.serialize(evidence, { now: fixed });
  const items = records(exported);
  assert.equal(exported.count, 4);
  assert.deepEqual(items.map((item) => item[0]), ["m:logical-1", "m:logical-2", "e:nm%7C%25%0A%7E", "m:logical-3"]);
  assert.deepEqual(items[0].slice(5), ["2026-11-29T21:00:00.123456-04:00", "2.000", "1.0000000001", "0.00000001", "historical", "~"]);
  assert.equal(items.at(-1)[5], "~");
  assert.equal(items.at(-1)[9], "active");
});

test("single-zone selection excludes non-zone events, unverified geometry and out-of-scope Near Miss", () => {
  const evidence = scope([row("a")]);
  for (const category of ["HH", "HL", "MSS", "BUY", "SELL", "observation", "reference"]) {
    assert.equal(mapping.selectedZone(evidence, { ...row("a"), category }), null);
  }
  assert.equal(mapping.selectedZone(evidence, { ...row("a"), category: "MRZ", price: "1.1" }), null);
  const zone = mapping.selectedZone(evidence, { ...row("a"), category: "MRZ" });
  assert.match(mapping.serialize(evidence, { record: zone, now: fixed }).text, /^EDGEZM\|2\|SELECTED\|/);
  const replay = scope([row("a")], { checkpoint: "seal:12" });
  assert.equal(mapping.selectedZone(replay, { ...near, category: "NM" }), null);
  assert.equal(mapping.serialize(replay, { now: fixed }).count, 1);
  assert.match(mapping.serialize(replay, { now: fixed }).text, /near_miss_outside_replay/);
});

test("full reads prefer the visible sealed version, remove retractions, and keep newer available native evidence", () => {
  const aliases = { active: "logical", removed: "retracted" };
  const sealedRow = { ...row("logical"), evidence_id: "logical", upper_bound: "4", price: "3" };
  const native = scope([row("removed", occurred, later), row("active", later)], { aliases,
    history: { states: [{ event_key: "active", first_known_at: later }] } });
  const sealed = scope([sealedRow], { checkpoint: "seal:12" });
  const snapshot = mapping.serialize(mapping.latestSnapshot(native, sealed, aliases, later), { now: fixed });
  assert.equal(snapshot.count, 2);
  assert.equal(records(snapshot)[0][6], "4");
  const corrected = mapping.serialize(mapping.latestSnapshot(native, sealed, aliases, occurred), { now: fixed });
  assert.match(corrected.text, /native_version_after_seal/);
  assert.equal(records(corrected).at(-1)[6], "2.000");
  assert.equal(records(corrected).at(-1)[0], "m:logical");
});

test("zero drawable zones are explicit and mixed qualified ticker sources are unavailable", () => {
  const empty = mapping.readScope({ mrz_lifecycles: [{ ...row("a"), price: null }] }, { instrument });
  const result = mapping.serialize(empty, { now: fixed });
  assert.equal(result.count, 0);
  assert.match(result.text, /no_drawable_evidence/);
  const event = (source_event_id) => ({ symbol: "NVDA", source_event_id });
  const bars = { observations: [event("BATS:NVDA|4.3|BTD|reclaim|1760000000000")] };
  assert.equal(mapping.tickerIdentity("NVDA", bars), "BATS:NVDA");
  assert.equal(mapping.tickerIdentity("NVDA", bars, {
    observations: [event("NASDAQ:NVDA|4.3|BTD|reclaim|1760000000000")],
  }), null);
  assert.equal(mapping.tickerIdentity("NVDA", { observations: [event("NASDAQ:AAPL|4.3|BTD|reclaim|1760000000000")] }), null);
  assert.match(mapping.tradingViewUrl("BATS:NVDA"), /symbol=BATS%3ANVDA$/);
  assert.equal(ui.trackerAbbreviation("MRZ"), "MIG");
  assert.equal(ui.trackerAbbreviation("ACT"), "ACT");
});

test("a Near Miss projection alias must match the canonical episode, source event and bounds", () => {
  const canonical = { ...near, source_event_id: "candidate-source", deviation_pct: "1.569506726457399" };
  const evidence = mapping.readScope({ mrz_lifecycles: [], near_miss_events: [canonical] }, { instrument });
  const alias = { ...canonical, category: "NM", canonical_event_id: "display-alias" };
  const zone = mapping.selectedZone(evidence, alias);
  assert.equal(zone.deviation, canonical.deviation_pct);
  assert.deepEqual(records(mapping.serialize(evidence, { record: zone, now: fixed })),
    records(mapping.serialize(evidence, { now: fixed })));
  assert.equal(mapping.selectedZone(evidence, { ...alias, source_event_id: "different" }), null);
  assert.equal(mapping.selectedZone(evidence, { ...alias, price: "1.19" }), null);
  const replay = mapping.readScope({ near_miss_events: [canonical] }, { instrument, checkpoint: "replay" });
  assert.equal(mapping.selectedZone(replay, alias), null);
});

test("legacy formation exports its recorded identity and bounds with optional values absent", () => {
  const formation = { episode_key: "legacy", candidate_identity: "candidate", source_event_id: "native:1",
    route: "STR", observed_at: occurred, candidate_lower: "254.80", candidate_upper: "255.94",
    formation_source_matches: true };
  const detail = { symbol: "QAUP" };
  const history = { near_misses: [formation] };
  const evidence = mapping.readScope(detail, { history, instrument });
  const [record] = mapping.nearMissEvidence(detail, history).rows;
  assert.equal(mapping.selectedZone(evidence, record).id, "e:legacy");
  const output = mapping.serialize(evidence);
  assert.deepEqual(records(output)[0].slice(5), ["~", "255.94", "255.37", "254.80", "~", "~"]);
  assert.match(output.text, /near_miss_native_formation/);
  const unsafe = mapping.readScope(detail, { history: { near_misses: [{ ...formation, observed_at: null }] }, instrument });
  assert.equal(mapping.serialize(unsafe).unavailable, 1);
  assert.match(mapping.serialize(unsafe).text, /nm_occurrence_unavailable/);
});

test("canonical optional deviation is restored only from the exact persisted formation", () => {
  const source = { ...near, canonical_event_id: "candidate", symbol: "QAUP", source_event_id: "source",
    deviation_pct: null, price: null };
  const detail = { symbol: "QAUP", near_miss_events: [source] };
  const formation = { episode_key: near.episode_key, candidate_identity: "candidate", source_event_id: "source",
    formation_source_matches: true, deviation_pct: "1.849148418491484" };
  const record = (original) => records(mapping.serialize(mapping.readScope(detail,
    { history: { near_misses: [original] }, instrument })))[0];
  assert.equal(record(formation)[10], formation.deviation_pct);
  assert.equal(record({ ...formation, candidate_identity: "different" })[10], "~");
});

test("a repeated native candidate retains one export identity and alias", () => {
  const formation = { candidate_identity: "dup", source_event_id: "native:1", route: "BTD",
    observed_at: occurred, candidate_lower: "10", candidate_upper: "11", formation_source_matches: true };
  const detail = { symbol: "QAUP" };
  const history = { near_misses: [{ ...formation, episode_key: "later" }, { ...formation, episode_key: "first" }] };
  const model = mapping.nearMissEvidence(detail, history);
  assert.deepEqual(model.rows[0].episodeAliases, ["later"]);
  const serialized = mapping.serialize(mapping.readScope(detail, { history, instrument }));
  assert.equal(serialized.count, 1);
  assert.match(serialized.text, /near_miss_duplicate=1/);
  assert.equal(records(serialized)[0][0], "e:first");
});

function mssScope({ gap = false, incomplete = false, future = false } = {}) {
  const states = Array.from({ length: 10 }, (_, i) => ({
    event_key: `e${i}`, evidence_id: `e${i}`, version_id: `v${i}`, activation_event_key: "activation",
    supporting_evidence: i && !(gap && i === 6) ? [{ role: "previous_state", support_version_id: `v${i - 1}` }] : [],
  }));
  const pivots = [
    { type: "HH", maturity: "confirmed", pivot_event_key: "e2", supporting_event_ids: ["e1", "e2", "e3"] },
    { type: "LH", maturity: "confirmed", pivot_event_key: "e5", comparison_event_key: "e2",
      supporting_event_ids: ["e4", "e5", "e6"], confirmation_version_id: "v6" },
  ].map((pivot) => ({ ...pivot, event_time: occurred }));
  const mss = {
    mss_id: "verified", event_type: "BULLISH_MSS", checkpoint: "seal:42", lifecycle_id: "activation",
    occurred_at: occurred, trigger_evidence: { evidence_id: "e8", version_id: "v8" },
    migration_midpoint: "2", previous_migration_version_id: "v7",
    broken_reference: {
      pivot_id: "opposing", type: "LH", midpoint: "1.234567", anchor_evidence_id: "e5",
      anchor_occurred_at: occurred, anchor_version_id: "v5", confirmation_version_id: "v6",
      confirmation_evidence_id: "e6", confirmation_occurred_at: later, pivot_version_id: "pivot-version",
      input_versions: states.slice(0, incomplete ? 4 : 7),
    },
  };
  const available = states.slice(0, future ? 10 : 9);
  return scope(available.map((state) => ({ ...row(state.event_key), ...state })), {
    checkpoint: "seal:42", history: { states: available }, intelligence: { pivots },
    opportunity: { mss_history: [
      mss,
      { ...mss, mss_id: "earlier", checkpoint: "seal:39", trigger_evidence: { evidence_id: "old", version_id: "old" } },
    ] },
  });
}

test("selected MSS follows the comparator support and exact migration chain, including unclassified states", () => {
  const evidence = mssScope({ future: true });
  const bundle = mapping.mssInvestigation(evidence, "mss:verified");
  assert.equal(bundle.origin, "m:e1");
  assert.deepEqual(bundle.sequence, Array.from({ length: 8 }, (_, i) => `m:e${i + 1}`));
  const result = mapping.serialize(evidence, { investigation: bundle, now: fixed });
  assert.deepEqual([result.count, result.pivotCount, result.mssCount], [8, 2, 1]);
  const header = result.text.split("\n")[0].split("|");
  assert.deepEqual(header.slice(12), ["2", "1", "MSS", "mss:verified", "m:e1", "mss:verified"]);
  assert.doesNotMatch(result.text, /m:e0|m:e9|mss:earlier/);
  assert.match(result.text, /\|m:e5\|v5\|LH\|.*\|1\.234567\|/);
  assert.equal(result.text, mapping.serialize(evidence, { investigation: bundle, now: fixed }).text);
  const full = mapping.serialize(evidence, { now: fixed });
  assert.equal(full.mssCount, 2);
  const matchingLine = (out, key) => out.text.split("\n").find((line) => line.startsWith(key));
  assert.equal(matchingLine(full, "M|mss:verified|"), matchingLine(result, "M|mss:verified|"));
  assert.throws(() => mapping.mssInvestigation(evidence, "mss:earlier"), /exact verified MSS checkpoint/);
});

test("missing comparison evidence discloses the fallback and a broken lineage cannot be crossed", () => {
  const evidence = mssScope({ gap: true, incomplete: true });
  const bundle = mapping.mssInvestigation(evidence, "mss:verified");
  assert.equal(bundle.origin, null);
  assert.deepEqual(bundle.sequence, ["m:e6", "m:e7", "m:e8"]);
  const exported = mapping.serialize(evidence, { investigation: bundle });
  assert.match(exported.text, /sequence_origin_unresolved/);
  assert.match(exported.text, /mss_broken_zone_not_in_export/);
  assert.match(exported.text, /\|LH\|[^|]+\|1\.234567\|/);
});

test("exact triggering MRZ adds the same verified MSS to a single record and no supporting sequence", () => {
  const evidence = mssScope();
  const match = evidence.zones.find(({ record }) => record.id === "m:e8");
  const event = { ...match.row, category: "MRZ" };
  const result = mapping.serialize(evidence, { record: mapping.selectedZone(evidence, event), event });
  assert.equal(result.count, 1);
  assert.equal(result.mssCount, 1);
  assert.doesNotMatch(result.text, /^S\|/m);
  const corrected = mapping.serialize(evidence, { record: match.record, event: { ...event, version_id: "corrected" } });
  assert.equal(corrected.mssCount, 0);
});

test("a pivot keeps its identity as replay advances from developing to confirmed", () => {
  const candidate = row("a");
  const projection = (checkpoint, maturity) => scope([candidate], {
    aliases: { a: "logical" },
    checkpoint,
    intelligence: { latest_development: {
      pivot_event_key: "a", event_time: occurred, type: "HL", maturity,
      confirmation_occurred_at: maturity === "confirmed" ? later : null,
    } },
  });
  const exported = (evidence) => mapping.serialize(evidence, { now: fixed }).text.split("\n")
    .find((line) => line.startsWith("P|")).split("|");
  const before = exported(projection("seal:23", "developing"));
  const after = exported(projection("seal:24", "confirmed"));
  assert.equal(before[1], after[1]);
  assert.deepEqual(before.slice(4, 7), ["developing", mapping.timestamp(occurred), "~"]);
  assert.deepEqual(after.slice(4, 7), ["confirmed", mapping.timestamp(occurred), mapping.timestamp(later)]);
});

test("Copy Mapping exports confirmed equal extrema with the existing family identity and exact evidence", () => {
  for (const [type, family, midpoint, upper, lower, original] of [
    ["EH", "high", "3703.3325", "3704", "3702.665", "HH"],
    ["EL", "low", "0.46495", "0.465", "0.4649", "LL"],
  ]) {
    const candidate = { ...row("equal"), price: midpoint, upper_bound: upper, lower_bound: lower,
      version_id: "anchor-version" };
    const make = (classification, maturity) => scope([candidate], {
      aliases: { equal: "logical-equal" }, checkpoint: "seal:24",
      intelligence: { pivots: [{ pivot_event_key: "equal", type: classification, maturity,
        event_time: occurred, confirmation_occurred_at: later, confirmation_time: later,
        confirmation_version_id: "confirmation-version", verification: "verified_inputs" }] },
    });
    const before = mapping.serialize(make(original, "confirmed"), { now: fixed });
    const after = mapping.serialize(make(type, "confirmed"), { now: fixed });
    assert.deepEqual(records(after), records(before));
    const pivotLine = result => result.text.split("\n").find(line => line.startsWith("P|"));
    const equal = pivotLine(after).split("|");
    assert.deepEqual(equal, ["P", `p:m:logical-equal:${family}`, "m:logical-equal", type,
      "confirmed", mapping.timestamp(occurred), mapping.timestamp(later), mapping.timestamp(later),
      "anchor-version", "confirmation-version", "checkpoint", "seal:24", "verified_inputs"]);
    assert.equal(pivotLine(before).replace(`|${original}|`, `|${type}|`), pivotLine(after));
    assert.equal(mapping.serialize(make(type, "developing"), { now: fixed }).pivotCount, 0);
  }
});

test("oversized full snapshots retain every drawable zone", () => {
  const evidence = scope(Array.from({ length: 400 }, (_, index) => row(`instrument-zone-${index}`)));
  const serialized = mapping.serialize(evidence, { now: fixed });
  assert.ok(serialized.text.length > 40960);
  assert.equal(serialized.count, 401);
  assert.equal(records(serialized).length, 401);
});

const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const sample = (name) => readFileSync(join(__dirname, "../docs/interface/examples/edgezm-v3", `${name}.txt`), "utf8").trimEnd();

test("v3 exact MSS selections share stable FULL identities and deduplicate canonical states", () => {
  const full = mapping.validateUnified(sample("full-BTCUSDT"), "BTCUSDT").records;
  assert.equal(full.U.size, 4);
  assert.equal(full.M.size, 0);
  assert.equal(full.E.size, 0);
  assert.ok([...full.Q.values()].reduce((total, q) => total + Number(q[2]), 0) > full.C.size);
  for (const number of [6, 15, 16, 19]) {
    const selected = mapping.validateUnified(sample(`selected-BTCUSDT-${number}`), "BTCUSDT").records;
    const [key] = selected.U.keys();
    assert.equal(selected.U.size, 1);
    assert.deepEqual(selected.U.get(key), full.U.get(key));
    assert.deepEqual(selected.Q.get(key), full.Q.get(key));
    const event = selected.U.get(key);
    if (number === 19) {
      assert.equal(event[3], "2026-10-22T09:31:00-04:00");
      assert.equal(selected.C.get(event[4])[6], "81691.24");
      assert.equal(selected.C.get(event[6])[6], "81702.915");
    }
  }
});

test("unified export validation accepts equal pivots and rejects swapped families", () => {
  const original = sample("full-BTCUSDT");
  const equal = original.replace(/^(P\|[^\n]+?\|)HIGH\|confirmed\|/m, "$1EH|confirmed|")
    .replace(/^(P\|[^\n]+?\|)LOW\|confirmed\|/m, "$1EL|confirmed|");
  const { records: validated } = mapping.validateUnified(equal, "BTCUSDT");
  for (const [type, family, wrong] of [["EH", "high", "low"], ["EL", "low", "high"]]) {
    const pivot = [...validated.P.values()].find(row => row[3] === type);
    assert.ok(pivot);
    assert.equal(pivot[1], `p:${pivot[2]}:${family}`);
    assert.throws(() => mapping.validateUnified(equal.replace(`P|${pivot[1]}|`, `P|p:${pivot[2]}:${wrong}|`),
      "BTCUSDT"), /pivot reference/);
  }
});

test("v3 separates the unified MSS from its exact immutable v2 proof", () => {
  for (const [symbol, direction] of [["PIVOTGATE", "bullish"], ["OTHER", "bearish"]]) {
    const full = mapping.validateUnified(sample(`full-${symbol}`), symbol).records;
    const selected = mapping.validateUnified(sample(`selected-${symbol}-7`), symbol).records;
    const [event] = selected.U.values();
    const [seal] = selected.E.values();
    const [proof] = selected.M.values();
    assert.equal(event[2], direction);
    assert.equal(event[10], "sealed_proof");
    assert.equal(seal[1], event[1]);
    assert.equal(seal[2], proof[1]);
    assert.equal(proof[19], "verified");
    assert.deepEqual(full.U.get(event[1]), event);
    assert.deepEqual(full.Q.get(event[1]), selected.Q.get(event[1]));
    const legacyProof = sample(`legacy-selected-${symbol}`).split("\n").find((line) => line.startsWith("M|"));
    assert.ok(sample(`selected-${symbol}-7`).split("\n").includes(legacyProof));
  }
});

test("v3 rejects malformed sequence, escapes, schema, symbol mismatch and oversized inputs", () => {
  const exact = sample("selected-XAUUSD-21");
  const ordered = exact.split("\n").find((line) => line.startsWith("Q|")).split("|");
  const malformed = [
    [exact.replace("EDGEZM|3|", "EDGEZM|4|"), /unsupported schema/],
    [exact.replace("%7C", "%ZZ"), /malformed escape/],
    [exact.replace(ordered.join("|"), [...ordered.slice(0,3), ...ordered.slice(3).reverse()].join("|")), /sequence/],
    [exact + "\n" + ordered.join("|"), /duplicate record/],
    [exact + "x".repeat(40961), /exceeds 40,960 characters/],
  ];
  for (const [input, message] of malformed) assert.throws(() => mapping.validateUnified(input, "XAUUSD"), message);
  assert.throws(() => mapping.validateUnified(exact, "ETHUSDT"), /instrument mismatch/);
});

test("unresolved candidates are excluded and a selected ID never falls back to another MSS", async () => {
  const evidence = scope([row("state")]);
  const candidate = { mss_id: "unresolved", symbol: "QAUP" };
  const readout = { symbol: "QAUP", canonical_instrument_id: instrument.id, mss_history: [],
    unresolved: [candidate], coverage: { status: "reconciliation_required" } };
  assert.equal((await mapping.loadUnifiedFull("QAUP", async () => readout, evidence)).mssCount, 0);
  await assert.rejects(mapping.loadUnifiedSelected("QAUP", { canonical_event_id: "mss:unresolved" },
    async () => readout, evidence), /exact selected MSS is unavailable/);
  await assert.rejects(mapping.loadUnifiedFull("QAUP", async () => ({
    ...readout, mss_history: [candidate, candidate],
  }), evidence), /duplicate identities/);
  await assert.rejects(mapping.loadUnifiedFull("QAUP", async () => ({ ...readout, symbol: "OTHER" }), evidence), /instrument/);
});

test("v4 XAUUSD lifecycle has stable original and invalidation identities and no future leakage", () => {
  const v4 = name => readFileSync(join(__dirname, "../docs/interface/examples/edgezm-v4", name+".txt"), "utf8");
  const full = mapping.validateLifecycle(v4("full-XAUUSD"), "XAUUSD");
  const selected = mapping.validateLifecycle(v4("selected-XAUUSD-invalidation"), "XAUUSD");
  const before = mapping.validateLifecycle(v4("checkpoint-2200-XAUUSD"), "XAUUSD");
  const after = mapping.validateLifecycle(v4("checkpoint-2354-XAUUSD"), "XAUUSD");
  assert.deepEqual(before.lifecycle.map(row=>row[2]), ["INTACT","INTACT"]);
  assert.deepEqual(after.lifecycle.map(row=>row[2]), ["INTACT","INVALIDATED"]);
  const invalidation = full.lifecycle.find(row=>row[2]==="INVALIDATED");
  assert.equal(invalidation[4], selected.header[23]);
  assert.equal(invalidation[9], "3703.3325");
  assert.equal(invalidation[4],after.lifecycle.find(row=>row[2]==="INVALIDATED")[4]);
  assert.throws(()=>mapping.validateLifecycle(v4("malformed-equality"),"XAUUSD"));
  assert.throws(()=>mapping.validateLifecycle(v4("full-XAUUSD")+"\n"+v4("full-XAUUSD").split("\n").find(line=>line.startsWith("L|")),"XAUUSD"));
});

test("v5 separates the originating pivot from the broken trigger and rejects equality", () => {
  const sample = name => readFileSync(join(__dirname,"../docs/interface/examples/edgezm-v5",name+".txt"),"utf8");
  const full = mapping.validateLifecycle(sample("full-XAUUSD"),"XAUUSD");
  assert.deepEqual(full.lifecycle.map(row=>row[2]), ["INTACT","INTACT"]);
  const bearish = full.lifecycle.find(row=>row[13]==="LH");
  assert.equal(full.records.C.get(bearish[12])[6],"3703.3325");
  assert.equal(full.records.C.get(full.records.U.get(bearish[1])[6])[6],"3662.385");
  for(const cp of [2200,2354]) assert.deepEqual(mapping.validateLifecycle(sample(`checkpoint-${cp}-XAUUSD`),"XAUUSD").lifecycle.map(row=>row[2]),["INTACT","INTACT"]);
  const invalid = mapping.validateLifecycle(sample("selected-ZECUSDT-invalidation"),"ZECUSDT");
  assert.equal(invalid.lifecycle[0][2],"INVALIDATED");
  assert.throws(()=>mapping.validateLifecycle(sample("malformed-equality"),"ZECUSDT"));
  assert.throws(()=>mapping.validateLifecycle(sample("malformed-broken-anchor"),"ZECUSDT"));
});

test("v5 preserves original proof and accepts confirmed HH/LL originating swings", () => {
  const sample = name => readFileSync(join(__dirname, "../docs/interface/examples/edgezm-v5", name + ".txt"), "utf8");
  for (const [name, symbol, kind, status, price] of [
    ["selected-ZECUSDT-bearish-HH", "ZECUSDT", "HH", "INTACT", "1305.725"],
    ["selected-BTCUSDT-bullish-LL-invalidated", "BTCUSDT", "LL", "INVALIDATED", "77543.12"],
  ]) {
    const text = sample(name);
    const result = mapping.validateLifecycle(text, symbol);
    const lifecycle = result.lifecycle[0];
    assert.equal(lifecycle[13], kind);
    assert.equal(lifecycle[2], status);
    assert.equal(result.records.C.get(lifecycle[12])[6], price);
    const mutate = change => text.split("\n").map(line => {
      if (!line.startsWith("L|")) return line;
      const values = line.split("|");
      change(values);
      return values.join("|");
    }).join("\n");
    const wrongSide = kind === "HH" ? "LL" : "HH";
    assert.throws(() => mapping.validateLifecycle(mutate(row => {row[13] = wrongSide;}), symbol));
    assert.throws(() => mapping.validateLifecycle(mutate(row => {row[13] = kind === "HH" ? "EL" : "EH";}), symbol));
    assert.throws(() => mapping.validateLifecycle(mutate(row => {row[13] = kind === "HH" ? "HIGH" : "LOW";}), symbol));
    assert.throws(() => mapping.validateLifecycle(mutate(row => {row[12] = row[14];}), symbol));
    assert.throws(() => mapping.validateLifecycle(mutate(row => {row[14] = row[12];}), symbol));
    if (status === "INVALIDATED") {
      assert.throws(() => mapping.validateLifecycle(mutate(row => {row[9] = price;}), symbol));
    }
  }
  assert.throws(() => mapping.validateLifecycle(sample("malformed-LL-equality"), "BTCUSDT"));
});

test("v5 accepts EL and EH anchored invalidations and still requires strict crossing and exact lineage", () => {
  const sample = name => readFileSync(join(__dirname, "../docs/interface/examples/edgezm-v5", name + ".txt"), "utf8");
  for (const [file, symbol, kind, price] of [
    ["selected-SPXUSDT-bullish-EL-exact-invalidation", "SPXUSDT", "EL", "0.46495"],
    ["synthetic-QAEH-EH-exact-invalidation", "QAEH", "EH", "145.15"],
  ]) {
    const text = sample(file);
    const validated = mapping.validateLifecycle(text, symbol);
    const event = validated.lifecycle[0];
    assert.equal(event[2], "INVALIDATED");
    assert.equal(event[13], kind);
    assert.equal(validated.records.C.get(event[12])[6], price);
    assert.equal(validated.header[23], event[4]);
    const mutate = transform => text.split("\n").map(line => {
      if (!line.startsWith("L|")) return line;
      const fields = line.split("|");
      transform(fields);
      return fields.join("|");
    }).join("\n");
    assert.throws(() => mapping.validateLifecycle(mutate(row => {row[9] = price;}), symbol));
    assert.throws(() => mapping.validateLifecycle(mutate(row => {row[13] = kind === "EL" ? "EH" : "EL";}), symbol));
    assert.throws(() => mapping.validateLifecycle(mutate(row => {row[12] = row[14];}), symbol));
    assert.throws(() => mapping.validateLifecycle(mutate(row => {row[14] = row[12];}), symbol));
  }
  assert.throws(() => mapping.validateLifecycle(sample("malformed-EH-equality"), "QAEH"));
});

test("copy confirmations are exclusive, success-only, expire and preserve the latest clipboard payload", async () => {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  const secure = globalThis.isSecureContext;
  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  const timers = new Map();
  let sequence = 0, clipboard = "", denied = false;
  const status = () => {
    const classes = new Set();
    return { textContent: "", classList: { add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c) } };
  };
  const mappingStatus = status(), selectedStatus = status();
  const full = {text:"FULL", count:28, mssCount:4};
  const selected = {text:"SELECTED", count:6, mssCount:1};
  Object.defineProperty(globalThis, "navigator", {configurable:true,value:{clipboard:{writeText:async text => {
    if (denied) throw Object.assign(new Error("Denied"),{name:"NotAllowedError"});
    clipboard=text;
  }}}});
  globalThis.isSecureContext = true;
  globalThis.setTimeout = (fn, delay) => {const id = ++sequence; timers.set(id,{fn,delay}); return id;};
  globalThis.clearTimeout = id => timers.delete(id);
  try {
    const copy = (target, payload) => mapping.copyWithFeedback({},target,()=>payload);
    await copy(mappingStatus,full);
    assert.equal(clipboard,"FULL");
    assert.equal(mappingStatus.textContent,"Copied 28 zones · 4 MSS.");
    await copy(selectedStatus,selected);
    assert.equal(clipboard,"SELECTED");
    assert.equal(mappingStatus.textContent,"");
    assert.equal(selectedStatus.textContent,"Copied 6 zones · 1 MSS.");
    await copy(mappingStatus,full);
    assert.equal(clipboard,"FULL");
    assert.equal(selectedStatus.textContent,"");
    // The older slow payload must never overwrite the later request.
    let release;
    const slow = new Promise(resolve => { release = resolve; });
    const stale = copy(mappingStatus,slow);
    await copy(selectedStatus,selected);
    release(full);
    await stale;
    assert.equal(clipboard,"SELECTED");
    assert.equal(mappingStatus.textContent,"");
    assert.equal(selectedStatus.textContent,"Copied 6 zones · 1 MSS.");
    const timer = [...timers.entries()].find(([,timer]) => timer.delay===3000);
    assert.ok(timer,"three-second fade is scheduled");
    timers.delete(timer[0]); timer[1].fn();
    assert.equal(selectedStatus.classList.contains("copy-feedback-fading"),true);
    const clear = [...timers.values()].find(timer => timer.delay===200);
    clear.fn();
    assert.equal(selectedStatus.textContent,"");
    denied=true;
    await copy(mappingStatus,full);
    assert.match(mappingStatus.textContent,/denied/);
    assert.equal(clipboard,"SELECTED");
  } finally {
    if (descriptor) Object.defineProperty(globalThis,"navigator",descriptor); else delete globalThis.navigator;
    globalThis.isSecureContext=secure;
    globalThis.setTimeout=originalSetTimeout; globalThis.clearTimeout=originalClearTimeout;
  }
});

test("native ClipboardItem writes serialize even when copying rapidly during a physical write", async () => {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis,"navigator");
  const secure = globalThis.isSecureContext;
  const originalItem = globalThis.ClipboardItem;
  const writes = [];
  let releaseFirst;
  const firstPhysical = new Promise(resolve => {releaseFirst=resolve;});
  let started;
  const firstStarted = new Promise(resolve => {started=resolve;});
  class Item { constructor(data) { this.data=data; } }
  Object.defineProperty(globalThis,"navigator",{configurable:true,value:{clipboard:{write:async ([item])=>{
    const value = await (await item.data["text/plain"]).text();
    if (value==="FULL1") {started(); await firstPhysical;}
    writes.push(value);
  }}}});
  globalThis.isSecureContext=true; globalThis.ClipboardItem=Item;
  try {
    const payload=text=>({text,count:1,mssCount:0});
    const first=mapping.writeClipboard(()=>payload("FULL1"));
    await firstStarted;
    const second=mapping.writeClipboard(()=>payload("SELECTED"));
    const third=mapping.writeClipboard(()=>payload("FULL2"));
    const outcomes=Promise.allSettled([first,second,third]);
    await Promise.resolve();
    assert.deepEqual(writes,[]);
    releaseFirst();
    await outcomes;
    assert.deepEqual(writes,["FULL1","FULL2"]);
  } finally {
    if (descriptor) Object.defineProperty(globalThis,"navigator",descriptor); else delete globalThis.navigator;
    globalThis.isSecureContext=secure; globalThis.ClipboardItem=originalItem;
  }
});
