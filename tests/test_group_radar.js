const assert = require("node:assert/strict");
const { test } = require("node:test");
const radar = require("../app/static/group-radar.js");

test("unified Radar keeps two supports in one current opportunity across overlapping groups", () => {
  const event = { mss_id: "newer", symbol: "EXAMPLE", direction: "SELL", trigger: { midpoint: "2390" },
    broken_pivot: { classification: "HL", midpoint: "2350" } };
  const life = { symbol: "EXAMPLE", opportunity_id: "opportunity", direction: "SELL",
    commenced_at: "2026-10-16T01:18:00Z", intact_support_count: 1,
    supports: [{ mss_id: "earlier", structurally_intact: true }, { mss_id: "newer", structurally_intact: false }],
    transitions: [
      { mss_id: "earlier", migration: { occurred_at: "2026-10-16T01:18:00Z" } },
      { mss_id: "newer", migration: { occurred_at: "2026-11-25T03:00:00Z" } },
    ] };
  const saved = ["1", "2"].map((id) => ({ id, name: id, members: ["EXAMPLE"] }));
  const source = { sell_unique_symbols: 1, sell_groups: 2, mss_count: 1, mss_events: [event],
    groups: saved.map(({ id, name }) => ({ group_id: id, name, member_count: 1,
      qualifying_members: { BUY: [], SELL: [life] }, opportunity_counts: { BUY: 0, SELL: 1 },
      reconciliation_members: [], mss_count: 1, mss_events: [event] })) };
  const view = radar.unifiedReadout(source, saved);
  assert.equal(view.sell_unique_symbols, 1);
  assert.equal(view.unique_symbols.SELL.length, 1);
  assert.equal(view.unique_symbols.SELL[0].groups.length, 2);
  assert.equal(view.unique_symbols.SELL[0].intact_support_count, 1);
  assert.deepEqual(view.unique_symbols.SELL[0].supports.map((item) => [item.mss_id, item.structurally_intact, item.occurred_at]),
    [["earlier", true, "2026-10-16T01:18:00Z"], ["newer", false, "2026-11-25T03:00:00Z"]]);
  assert.deepEqual(view.tracker.signalCounts, { BUY: 0, SELL: 1 });
  assert.equal(view.tracker.records.length, 1);
  assert.deepEqual(view.tracker.records[0].group_ids, ["1", "2"]);
});

const groups = [{ id: 1, name: "AI Clouds" }, { id: 2, name: "Semi" }, { id: 3, name: "Indices" }];
const buy = { canonical_instrument_id: "instrument-a", symbol: "AMD", groups: [groups[0], groups[1]] };
const sell = { canonical_instrument_id: "instrument-b", symbol: "NVDA", groups: [groups[0]] };
const opportunities = {
  coverage: { verified_active: 2, verified_inactive: 1, warming_up: 1, unavailable: 1, reconciliation: 1 },
  unique_symbols: { BUY: [buy], SELL: [sell] },
  groups: [
    { group_id: 1, breadth: { BUY: { verified_count: 1 }, SELL: { verified_count: 1 } },
      qualifying_members: { BUY: [buy], SELL: [sell] } },
    { group_id: 2, breadth: { BUY: { verified_count: 1 }, SELL: { verified_count: 0 } },
      qualifying_members: { BUY: [buy], SELL: [] } },
    { group_id: 3, breadth: { BUY: { verified_count: 0 }, SELL: { verified_count: 0 } },
      qualifying_members: { BUY: [], SELL: [] } },
  ],
};
const overview = {
  groups,
  activity_summary: { tracker_event_breakdown: { near_miss: 0, mrz: 1, activation: 0 } },
  radar_tracker: {
    groups: { 1: { NM: 0, ACT: 0, MRZ: 1 }, 2: { NM: 0, ACT: 0, MRZ: 1 }, 3: { NM: 0, ACT: 0, MRZ: 0 } },
    records: [{ category: "MRZ", event_id: "migration-one", group_ids: ["1", "2"] }],
  },
  radar_mss: {
    count: 1, groups: { 1: 1, 2: 1, 3: null },
    records: [{ mss_id: "verified-one", group_ids: ["1", "2"] }],
  },
};

test("BUY and SELL drawers use backend unique and group-specific member lists", () => {
  assert.deepEqual(radar.opportunityRows(opportunities, "BUY"), [buy]);
  assert.deepEqual(radar.opportunityRows(opportunities, "SELL", 1), [sell]);
  assert.deepEqual(radar.opportunityRows(opportunities, "SELL", 2), []);
  assert.deepEqual(radar.filteredGroups(groups, overview, "route:BUY", opportunities).map((g) => g.id), [1, 2]);
  assert.deepEqual(radar.filteredGroups(groups, overview, "route:SELL", opportunities).map((g) => g.id), [1]);
});

test("MSS tracker uses sealed event scope independently of MRZ and current opportunities", () => {
  assert.equal(radar.trackerCount(overview, "MRZ"), 1);
  assert.equal(radar.trackerCount(overview, "MSS"), 1);
  assert.equal(radar.trackerRows(overview, "MSS", 2)[0].mss_id, "verified-one");
  assert.equal(radar.trackerCount(overview, "MSS", 3), null);
  assert.equal(radar.trackerCount(overview, "ACT"), 0);
  assert.equal(radar.trackerCount(overview, "SD"), null);
  assert.deepEqual(radar.filteredGroups(groups, overview, "event:MSS").map((g) => g.id), [1, 2]);
});

test("MSS signal breakdown separates verified zero from unavailable coverage", () => {
  const view = radar.unifiedReadout({ groups: [], mss_count: 0, mss_events: [] }, []);
  assert.deepEqual(view.tracker.signalCounts, { BUY: 0, SELL: 0 });
  assert.equal(radar.trackerCount({ radar_mss: view.tracker }, "MSS"), 0);
  assert.equal(radar.trackerCount({ radar_mss: null }, "MSS"), null);
});

test("coverage exposes unverifiable evaluation and gates retired or unsupported filters", () => {
  assert.equal(radar.coverageText(opportunities.coverage), "3/6 verified · 1 warming up · 1 unavailable · 1 requiring reconciliation");
  assert.match(radar.coverageText({ unavailable: 2, warming_up: 1, reconciliation: 0 }), /^Evaluation unavailable/);
  assert.equal(radar.activeFilter(overview, "health:Improving", opportunities), "all");
  assert.equal(radar.activeFilter(overview, "route:BTD", opportunities), "all");
  assert.equal(radar.activeFilter(overview, "route:BUY", null), "all");
  assert.equal(radar.activeFilter(overview, "route:BUY", opportunities), "route:BUY");
  assert.equal(radar.activeFilter(overview, "event:MSS", opportunities), "event:MSS");
});

test("structure contributors use the exact authoritative category and group membership", () => {
  const member = { symbol: "CRWV", outcome: "LL", earlier: [{ category: "LH" }] };
  const empty = { LH: [], LL: [] };
  const draw = { LH: [], LL: ["inst-1"] };
  const stats = { qualifying: 1, reconstructed: 0, counts: { no_development: 1, insufficient: 1, unavailable: 2 } };
  const data = { summary: { contributors: draw }, groups: { 1: { contributors: draw }, 2: { contributors: empty } },
    members: { "inst-1": member } };
  assert.deepEqual(radar.breadthRows(data, "LL"), [member]);
  assert.deepEqual(radar.breadthRows(data, "LL", 1), [member]);
  assert.deepEqual(radar.breadthRows(data, "LL", 2), []);
  assert.deepEqual(radar.breadthRows(data, "LH", 1), []);
  assert.equal(radar.breadthCoverage(stats), "1 with development · 1 no development · 1 insufficient history · 2 unavailable");
});

test("equal-level breadth contributors and member filters use dedicated neutral categories", () => {
  const high = { symbol: "QAEH", development: { category: "EH" }, counts: {} };
  const low = { symbol: "QAEL", development: { category: "EL" }, counts: {} };
  const data = { summary: { contributors: { EH: ["high"], EL: ["low"] } },
    groups: { 1: { contributors: { EH: ["high"], EL: ["low"] } }, 2: { contributors: { EH: ["high"], EL: [] } } },
    members: { high, low } };
  assert.deepEqual(radar.breadthRows(data, "EH"), [high]);
  assert.deepEqual(radar.breadthRows(data, "EL", 1), [low]);
  assert.deepEqual(radar.breadthRows(data, "EL", 2), []);
  assert.deepEqual(radar.orderedMembers([high,low], "EH", "symbol"), [high]);
  assert.deepEqual(radar.orderedMembers([high,low], "EL", "symbol"), [low]);
  assert.deepEqual(radar.orderedMembers([high,low], "BUY", "symbol"), []);
});

test("member filters and sorts use authoritative period, opportunity and location facts", () => {
  const members = [
    { symbol: "AMD", location: "shallow_premium", migration_structure: "ascending", opportunity: "SELL",
      development: { category: "HH", confirmed_at: "2026-11-29T10:00:00Z" }, counts: { NM: 2 }, recent: "2026-11-29T10:00:00Z" },
    { symbol: "NVDA", location: "deep_discount", migration_structure: "descending", opportunity: "BUY",
      development: { category: "LL", confirmed_at: "2026-11-29T11:00:00Z" }, counts: { MRZ: 1 }, recent: "2026-11-29T11:00:00Z" },
    { symbol: "META", migration_structure: "undetermined", counts: { SD: null } },
  ];
  const select = (filter, sort) => radar.orderedMembers(members, filter, sort).map((item) => item.symbol);
  assert.deepEqual(select("all", "symbol"), ["AMD", "META", "NVDA"]);
  assert.deepEqual(select("all", "ipda"), ["NVDA", "AMD", "META"]);
  assert.deepEqual(select("all", "development"), ["NVDA", "AMD", "META"]);
  assert.deepEqual(select("all", "recent"), ["NVDA", "AMD", "META"]);
  for (const filter of ["BUY", "LL", "descending", "MRZ"]) assert.deepEqual(select(filter, "symbol"), ["NVDA"]);
  for (const filter of ["SELL", "HH", "ascending", "NM"]) assert.deepEqual(select(filter, "symbol"), ["AMD"]);
  assert.deepEqual(select("SD", "symbol"), []);
  assert.deepEqual(members.map((item) => item.symbol), ["AMD", "NVDA", "META"]);
});

test("saved membership populates All Members when the evidence response omits member details", () => {
  const group = { id: 1, membership_total: 3, updated_at: "revision" };
  const savedGroups = [{ id: 1, members: ["NVDA", "AMD", "META"], updated_at: "revision" }];
  const rows = radar.memberEvidence({ groups: [group] }, { savedGroups }, group);
  assert.deepEqual(radar.orderedMembers(rows, "all", "recent").map((row) => row.symbol), ["AMD", "META", "NVDA"]);
  assert.ok(rows.every((row) => !row.location && !row.migration_structure
    && !row.development && !row.opportunity && Object.values(row.counts).every((count) => count === null)));
  assert.deepEqual(radar.orderedMembers(rows, "BUY", "recent"), []);
});

test("partial enrichment keeps inactive roster members and excludes evidence for nonmembers", () => {
  const group = { id: 1, membership_total: 3, updated_at: "revision",
    members: [{ symbol: "AMD", location: "deep_discount", migration_structure: "undetermined" },
      { symbol: "OUTSIDE", location: "at_eqm" }] };
  const savedGroups = [{ id: 1, members: ["AMD", "META", "NVDA"], updated_at: "revision" }];
  const evidence = {
    groups: [group],
    radar_tracker: { groups: { 1: { MRZ: 1, NM: 0 } },
      records: [{ symbol: "NVDA", category: "MRZ", group_ids: ["1"], occurred_at: "2026-11-29T10:00:00Z" }] },
  };
  const rows = radar.memberEvidence(evidence, { savedGroups }, group);
  assert.deepEqual(radar.orderedMembers(rows, "all", "recent").map((row) => row.symbol), ["NVDA", "AMD", "META"]);
  assert.deepEqual(radar.orderedMembers(rows, "MRZ", "recent").map((row) => row.symbol), ["NVDA"]);
  assert.deepEqual(radar.orderedMembers(rows, "undetermined", "recent").map((row) => row.symbol), ["AMD"]);
  assert.equal(rows[0].location, "deep_discount");
  assert.equal(rows[1].counts.NM, 0);
  assert.equal(rows[1].counts.MSS, null);
});

test("missing or changed membership is distinct from a successfully loaded empty roster", () => {
  const group = { id: 1, membership_total: 0, updated_at: "revision" };
  const data = { groups: [group] };
  assert.equal(radar.memberEvidence(data, { savedGroups: [] }, group), null);
  assert.equal(radar.memberEvidence(data, { savedGroups: [{ id: 1, updated_at: "revision" }] }, group), null);
  assert.equal(radar.memberEvidence(data, { savedGroups: [{ id: 1, members: [], updated_at: "different" }] }, group), null);
  assert.deepEqual(radar.memberEvidence(data, { savedGroups: [{ id: 1, members: [], updated_at: "revision" }] }, group), []);
});

test("group search combines partial names and exact saved member symbols in existing sort order", () => {
  const watchlists = [
    { id: 3, name: "Banks" }, { id: 1, name: "AI Clouds" }, { id: 2, name: "NVDA Watch" },
    { id: 4, name: "Cyber Security" },
  ];
  const saved = [
    { id: 1, members: ["NVDA", "IREN"] }, { id: 2, members: ["NVDA"] },
    { id: 3, members: ["CAT"] }, { id: 4, members: ["CATX"] },
  ];
  const search = (term, eligible = watchlists) => radar.searchedGroups(eligible, saved, term).map(({ id }) => id);
  assert.deepEqual(search("  Ai  "), [1]);
  assert.deepEqual(search("nvda"), [1, 2]);
  assert.deepEqual(search("cat"), [3]);
  assert.deepEqual(search("cyber"), [4]);
  assert.deepEqual(search("nvda", [watchlists[2], watchlists[0]]), [2]);
  assert.deepEqual(search("missing"), []);
  assert.deepEqual(search(" "), [3, 1, 2, 4]);
});

test("MSS tracker distinguishes a qualifying zero from unavailable data regardless of unresolved anchor coverage", () => {
  assert.equal(radar.mssTrackerDisplay(0, false), "zero");
  assert.equal(radar.mssTrackerDisplay(0, true), "zero");
  assert.equal(radar.mssTrackerDisplay(null, false), "unavailable");
  assert.equal(radar.mssTrackerDisplay(1, false), "activity");
  assert.equal(radar.mssTrackerDisplay(1, true), "activity");
});
