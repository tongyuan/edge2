const assert = require("node:assert/strict");
const test = require("node:test");
const { create } = require("../app/static/radar-refresh.js");

async function setup() {
  let time = 0;
  let key = "24H";
  let nextTimer = 0;
  const timers = new Map();
  const browser = new EventTarget();
  browser.document = new EventTarget();
  browser.document.hidden = false;
  browser.navigator = { onLine: true };
  browser.setTimeout = (callback, after) => {
    const id = ++nextTimer;
    timers.set(id, { at: time + after, callback });
    return id;
  };
  browser.clearTimeout = (id) => timers.delete(id);
  const requests = [];
  const applied = [];
  async function flush() { for (let index = 0; index < 10; index++) await Promise.resolve(); }
  async function advance(ms) {
    const end = time + ms;
    for (;;) {
      const next = [...timers].sort((left, right) => left[1].at - right[1].at)[0];
      if (!next || next[1].at > end) break;
      time = next[1].at;
      timers.delete(next[0]);
      next[1].callback();
      await flush();
    }
    time = end;
    await flush();
  }
  const refresh = create({ browser, scope: () => key, now: () => time, changed() {},
    refresh: (requested, signal, isCurrent) => new Promise((resolve) => {
      const finish = () => {
        if (isCurrent() && !signal.aborted) applied.push(requested);
        resolve();
      };
      requests.push({ key: requested, at: time, finish, signal });
      signal.addEventListener("abort", finish);
    }),
  });
  return { browser, refresh, requests, applied, advance, flush, setKey(value) { key = value; } };
}

test("visible cadence, hours hidden, and resumed lifecycle requests are coalesced", async () => {
  const { browser, refresh, requests, advance, flush } = await setup();
  refresh.request();
  await flush();
  await advance(220);
  requests.at(-1).finish();
  await advance(59_780);
  requests.at(-1).finish();
  await advance(60_000);
  requests.at(-1).finish();
  assert.deepEqual(requests.map(({ at }) => at), [0, 60_000, 120_000]);
  browser.document.hidden = true;
  browser.document.dispatchEvent(new Event("visibilitychange"));
  await advance(3 * 3600_000);
  assert.equal(requests.length, 3);
  browser.document.hidden = false;
  browser.document.dispatchEvent(new Event("visibilitychange"));
  browser.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: true }));
  browser.dispatchEvent(new Event("focus"));
  await flush();
  assert.equal(requests.length, 4);
  requests.at(-1).finish();
  await flush();
  browser.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: true }));
  browser.dispatchEvent(new Event("online"));
  await flush();
  assert.equal(requests.length, 4);
});

test("only the latest window applies even if a previous request finishes after the selection changes", async () => {
  const { refresh, requests, applied, setKey, flush } = await setup();
  const first = refresh.request();
  await flush();
  assert.equal(refresh.request(), first);
  setKey("5D");
  const queued = refresh.request();
  setKey("20D");
  assert.equal(refresh.request(), queued);
  await flush();
  assert.deepEqual(requests.map(({ key }) => key), ["24H"]);
  requests[0].finish();
  await flush();
  assert.deepEqual(applied, []);
  assert.deepEqual(requests.map(({ key }) => key), ["24H", "20D"]);
  requests[1].finish();
  await queued;
  assert.deepEqual(applied, ["20D"]);
});

test("network reconnection, timeout and retry do not accept an expired response", async () => {
  const { browser, refresh, requests, applied, advance, flush } = await setup();
  browser.navigator.onLine = false;
  await refresh.request();
  await advance(120_000);
  assert.equal(requests.length, 0);
  browser.navigator.onLine = true;
  browser.dispatchEvent(new Event("online"));
  await advance(15_000);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].signal.aborted, true);
  requests[0].finish();
  assert.deepEqual(applied, []);
  await advance(45_000);
  requests[1].finish();
  await flush();
  assert.deepEqual(applied, ["24H"]);
});

test("shared freshness distinguishes elapsed time, retained data and publication backlog", () => {
  const { presentation, record } = require("../app/static/radar-refresh.js");
  const evaluated_at = "2026-12-07T01:00:00Z";
  const result = { evaluated_at, served_at: evaluated_at, cel: { checkpoint: "head", pending_captures: 0 } };
  const snapshot = record(result, Date.now());
  const args = { snapshot, now: snapshot.receivedAt };
  assert.equal(presentation(args).state, "current");
  assert.equal(presentation({ ...args, refreshing: true }).state, "refreshing");
  assert.equal(presentation({ ...args, failed: true }).text, "Intelligence stale · Last evaluation retained");
  assert.equal(presentation({ ...args, now: args.now + 120_000 }).state, "stale");
  assert.match(presentation({ ...args, snapshot: { ...snapshot, cel: { pending_captures: 1 } } }).text, /publication pending/);
  assert.throws(() => record({ ...result, evaluated_at: "2026-12-06T01:00:00Z" }, Date.now(), snapshot), /consistent/);
});

test("global health prioritizes verified infrastructure status over workspace freshness", () => {
  const { infrastructureState, consolidatedState } = require("../app/static/mrz-shell.js");
  const healthy = infrastructureState({ ok: true, status: 200 }, { status: "ok" });
  const degraded = infrastructureState({ ok: true, status: 200 }, { status: "degraded", cel: { status: "backlogged" } });
  const unavailable = infrastructureState({ ok: false, status: 503 }, null);
  assert.equal(consolidatedState(healthy, { state: "refreshing" }), "healthy");
  assert.equal(consolidatedState(healthy, { state: "stale" }), "stale");
  assert.equal(consolidatedState(degraded, { state: "stale" }), "degraded");
  assert.equal(consolidatedState(unavailable, { state: "stale" }), "unavailable");
  assert.equal(consolidatedState(healthy, null), "healthy");
});
