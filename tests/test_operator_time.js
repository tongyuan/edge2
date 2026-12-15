const assert = require("node:assert/strict");
const {
  formatOperatorTimestamp,
  formatOperatorDate,
} = require("../app/static/operator-time.js");

const cases = [
  ["ordinary same-day conversion", "2026-08-21T12:30:00Z", "21 Aug 2026 · 08:30 EDT"],
  ["previous-day conversion", "2026-08-21T01:30:00Z", "20 Aug 2026 · 21:30 EDT"],
  ["month boundary", "2026-09-01T02:15:00Z", "31 Aug 2026 · 22:15 EDT"],
  ["year boundary", "2027-01-01T01:05:00Z", "31 Dec 2026 · 20:05 EST"],
  ["before fallback", "2026-11-01T05:59:00Z", "01 Nov 2026 · 01:59 EDT"],
  ["after fallback", "2026-11-01T06:00:00Z", "01 Nov 2026 · 01:00 EST"],
  ["first 01:30", "2026-11-01T01:30:00-04:00", "01 Nov 2026 · 01:30 EDT"],
  ["second 01:30", "2026-11-01T01:30:00-05:00", "01 Nov 2026 · 01:30 EST"],
  ["before spring advance", "2027-03-14T06:59:00Z", "14 Mar 2027 · 01:59 EST"],
  ["after spring advance", "2027-03-14T07:00:00Z", "14 Mar 2027 · 03:00 EDT"],
  ["winter midnight boundary", "2026-12-15T04:30:00Z", "14 Dec 2026 · 23:30 EST"],
  ["ETHUSDT migration", 1797283980000, "14 Dec 2026 · 16:33 EST"],
  ["winter", "2026-01-15T12:00:00Z", "15 Jan 2026 · 07:00 EST"],
];

for (const [name, input, expected] of cases) {
  assert.equal(formatOperatorTimestamp(input), expected, name);
}

const input = "2026-08-21T01:30:00Z";
const expected = "20 Aug 2026 · 21:30 EDT";
for (const timezone of ["UTC", "Asia/Singapore", "America/New_York"]) {
  process.env.TZ = timezone;
  assert.equal(
    formatOperatorTimestamp(input),
    expected,
    `formatter must ignore system timezone ${timezone}`,
  );
  assert.equal(formatOperatorDate(input, false), "20 Aug");
  assert.equal(formatOperatorDate("2027-01-01T01:05:00Z"), "31 Dec 2026");
}

assert.equal(formatOperatorDate(null), null, "missing chart date");
assert.equal(formatOperatorTimestamp(null), null, "missing timestamp");
assert.equal(formatOperatorTimestamp("not-a-timestamp"), null, "invalid timestamp");

assert.equal(formatOperatorTimestamp("2026-11-01T01:30:00"), null, "ambiguous wall time");
assert.equal(formatOperatorDate("2026-12-15T04:30:00Z"), "14 Dec 2026");

console.log("operator timestamp tests passed");
