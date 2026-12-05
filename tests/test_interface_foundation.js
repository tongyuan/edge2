const assert = require("node:assert/strict");
const { test } = require("node:test");
const ui = require("../app/static/interface-foundation.js");

globalThis.location = new URL("https://edge.local/mrz/watchlists?group=8&window=5D&sort=name&tracker=migration&tracker_direction=higher&checkpoint=cel:123:7");

test("an evidence link retains checkpoint, exact identity and return context", () => {
  const href = ui.symbolPath("AMD", {
    group: 8, window: "5D", tab: "map", event: "M1", instrument_id: "I1", evidence_id: "E1", version_id: "V1",
  });
  const target = new URL(href, location.origin);
  assert.equal(target.pathname, "/mrz/symbols");
  const params = target.searchParams;
  assert.equal(params.get("symbol"), "AMD");
  assert.equal(params.get("tab"), "map");
  assert.equal(params.get("checkpoint"), "cel:123:7");
  assert.equal(params.get("event"), "M1");
  assert.equal(params.get("version_id"), "V1");
  assert.equal(params.get("instrument_id"), "I1");
  assert.equal(params.get("evidence_id"), "E1");
  assert.equal(params.get("return"), ui.currentPath());
  assert.equal(ui.backNavigation(params.get("return")).label, "← Back to Group Evolution");
});

test("legacy links use the requested boundary and reject out-of-scope return targets", () => {
  for (const invalid of ["//external.local/mrz/watchlists", "/docs", "javascript:alert(1)", "https://user@edge.local/mrz/symbols"]) {
    assert.equal(ui.relativePath(invalid), null);
  }
  const href = ui.symbolPath("AMD", { checkpoint: null, as_known_at: "2026-10-08T17:00:00Z", returnUrl: "//external.local/mrz/watchlists" });
  const params = new URL(href, location.origin).searchParams;
  assert.equal(params.get("as_known_at"), "2026-10-08T17:00:00Z");
  assert.equal(params.has("checkpoint"), false);
  assert.equal(params.has("return"), false);
  assert.equal(ui.backNavigation("/mrz/watchlists?window=5D").label, "← Back to Group Radar");
  assert.equal(ui.backNavigation("/mrz/watchlists?inbox=open").label, "← Back to Inbox");
});

test("ordinary symbol navigation opens the current scope from a historical page", () => {
  const params = new URL(ui.symbolPath("AMD", { group: 8, window: "5D" }), location.origin).searchParams;
  assert.equal(params.get("symbol"), "AMD");
  assert.equal(params.get("window"), "5D");
  assert.equal(params.has("checkpoint"), false);
  assert.equal(params.has("as_known_at"), false);
  assert.equal(params.get("return"), ui.currentPath());
});

test("verification status comes from the reader and distinguishes unavailable evidence", () => {
  const snapshot = { verified_checkpoint: "cel:123:7", publication_no: 7 };
  assert.equal(ui.verification(null, true), "Legacy reconstruction · availability unverified");
  assert.equal(ui.verification({ ...snapshot, verification_status: "verified" }), "Checkpoint #7 · Verified evidence");
  assert.equal(ui.verification({ ...snapshot, verification_status: "partial" }), "Checkpoint #7 · Partial historical provenance");
  assert.equal(ui.verification({ ...snapshot, verification_status: "unavailable" }), "Checkpoint #7 · No evidence in scope");
  assert.equal(ui.trackerLabels.SD, "Standard Deviation");
  assert.equal(ui.trackerAbbreviation("SD"), "STDEV");
  assert.equal(ui.trackerLabel("SD"), "STDEV · Standard Deviation");
  assert.equal(ui.trackerAbbreviation("MSS"), "MSS");
  assert.equal(ui.trackerLabel("MSS"), "Migration Structure Shift");
});

test("opportunity breadth distinguishes missing coverage from measured zero and uses supplied counts", () => {
  globalThis.document = { createElement: (tag) => ({
    tag, dataset: {}, children: [], setAttribute() {}, append(child) { this.children.push(child); },
  }) };
  try {
    assert.equal(ui.opportunityBreadth(undefined, 8).dataset.state, "unavailable");
    assert.equal(ui.opportunityBreadth([{ label: "BTD", count: 0 }], 8).dataset.state, "empty");
    const result = ui.opportunityBreadth([{ label: "BTD", count: 2, href: "/mrz/watchlists?group=8" }], 8);
    assert.equal(result.children[0].href, "/mrz/watchlists?group=8");
    assert.equal(result.children[0].textContent, "BTD · 2 / 8");
  } finally {
    delete globalThis.document;
  }
});
