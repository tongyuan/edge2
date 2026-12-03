const assert = require("node:assert/strict");
const test = require("node:test");
const stdev = require("../app/static/stdev-view.js");

test("STDEV depth filters use backend decisions and retain both tags", () => {
  const row = { event_id: "stdev:obs-1", observation_id: "obs-1", route: "BTD", timeframes: {
    D: { status: "VALID", depth: 1, supplied_z: "-1.99999999999" },
    W: { status: "VALID", depth: 3, supplied_z: "-3.25" },
  } };
  assert.equal(stdev.inlineTags(row), "D −2.00SD · W −3.25SD");
  assert.equal(stdev.matches(row, { timeframe: "D", depth: 2 }), false);
  assert.equal(stdev.matches(row, { timeframe: "W", depth: 3 }), true);
  assert.equal(stdev.matches(row, { timeframe: "both", depth: 2 }), false);
  assert.equal(stdev.matches(row, { timeframe: "both", depth: 1 }), true);
  assert.equal(stdev.matches(row, { route: "STR" }), false);
  assert.equal(stdev.matches(row, { depth: 4 }), false);
  const [event] = stdev.eventRows({ stdev: { records: [row] } });
  assert.equal(event.canonical_event_id, "stdev:obs-1");
  assert.equal(event.source_event_id, "obs-1");
  assert.equal(stdev.tagText({ status: "NOT_SUPPLIED" }), "Not supplied");
});
