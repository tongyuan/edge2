(function initializeRadarRefresh(globalObject) {
  "use strict";

  const interval = 60_000;
  const staleAfter = 120_000;
  const timeout = 15_000;
  const lifecycleGrace = 1000;

  function create({ browser, scope, refresh, changed, now = () => Date.now() }) {
    let flight = null;
    let queued = null;
    let lastAttempt = null;
    let periodic;
    let lastStarted;
    let stopped = false;
    const visible = () => !browser.document.hidden;
    const online = () => browser.navigator.onLine !== false;

    function schedule() {
      browser.clearTimeout(periodic);
      if (!stopped && visible() && scope()) {
        const delay = online() && !flight && lastStarted != null
          ? Math.max(0, interval - (now() - lastStarted)) : interval;
        periodic = browser.setTimeout(tick, delay);
      }
    }

    function tick() {
      changed();
      if (online()) request();
      schedule();
    }

    function request({ lifecycle = false, force = false } = {}) {
      const key = scope();
      if (stopped || !key || !visible() || !online()) return Promise.resolve();
      if (flight) {
        if (flight.key === key && !flight.superseded && !queued && !force) return flight.promise;
        // A newer scope or an edit supersedes this result. The next read
        // starts after the outstanding fetch settles.
        flight.superseded = true;
        if (!queued) {
          let finish;
          const promise = new Promise((resolve) => { finish = resolve; });
          queued = { promise, finish };
        }
        return queued.promise;
      }
      if (lifecycle && lastAttempt?.key === key && now() - lastAttempt.at < lifecycleGrace) return Promise.resolve();

      const controller = new AbortController();
      const current = { key, controller, superseded: false };
      flight = current;
      lastStarted = now();
      lastAttempt = { key, at: lastStarted };
      const isCurrent = () => !stopped && !current.superseded && scope() === key;
      const timer = browser.setTimeout(() => controller.abort(), timeout);
      current.promise = Promise.resolve().then(() => refresh(key, controller.signal, isCurrent))
        .finally(() => {
          browser.clearTimeout(timer);
          flight = null;
          if (lastAttempt?.key === key) lastAttempt.at = now();
          const next = queued;
          queued = null;
          if (next) request().then(next.finish, next.finish);
          schedule();
        });
      return current.promise;
    }

    function resume() {
      changed();
      if (visible()) request({ lifecycle: true });
      schedule();
    }

    const pageShown = (event) => { if (event.persisted) resume(); };
    const focused = () => { if (!lastAttempt || now() - lastAttempt.at >= interval) resume(); };
    const offline = () => {
      lastAttempt = null;
      if (flight) {
        flight.superseded = true;
        flight.controller.abort();
      }
      changed();
    };
    browser.document.addEventListener("visibilitychange", resume);
    browser.addEventListener("pageshow", pageShown);
    browser.addEventListener("focus", focused);
    browser.addEventListener("online", resume);
    browser.addEventListener("offline", offline);
    schedule();
    return { request, invalidate() { if (flight) flight.superseded = true; }, stop() {
      stopped = true;
      flight?.controller.abort();
      browser.clearTimeout(periodic);
      browser.document.removeEventListener("visibilitychange", resume);
      browser.removeEventListener("pageshow", pageShown);
      browser.removeEventListener("focus", focused);
      browser.removeEventListener("online", resume);
      browser.removeEventListener("offline", offline);
    } };
  }

  function presentation({ snapshot, refreshing, failed, offline, now = Date.now(), retained = "" }) {
    const remaining = snapshot ? staleAfter - snapshot.ageAtReceipt - (now - snapshot.receivedAt) : 0;
    if (offline || failed || (snapshot && remaining <= 0)) {
      const suffix = offline ? "Offline" : snapshot ? "Last evaluation retained" : "Unavailable";
      return { state: "stale", text: `Intelligence stale · ${suffix}${retained}`, remaining };
    }
    if (snapshot?.cel.pending_captures > 0) return { state: "stale", text: "Intelligence stale · CEL publication pending", remaining };
    if (snapshot && !snapshot.cel.checkpoint) return { state: "stale", text: "Intelligence stale · CEL unavailable", remaining };
    if (refreshing || retained || !snapshot) return { state: "refreshing", text: `Refreshing intelligence${retained}`, remaining };
    return { state: "current", text: "Up to date", remaining };
  }

  function record(freshness, started, previous) {
    const evaluated = Date.parse(freshness?.evaluated_at);
    const served = Date.parse(freshness?.served_at);
    if (!Number.isFinite(evaluated) || !Number.isFinite(served) || !freshness.cel
      || (previous && evaluated < Date.parse(previous.evaluated_at))) {
      throw new Error("The workspace did not receive a consistent current evaluation.");
    }
    const receivedAt = Date.now();
    return { ...freshness, receivedAt, ageAtReceipt: Math.max(0, served - evaluated, receivedAt - started) };
  }

  function detailLines(snapshot, time) {
    return snapshot ? [
      `Last successful intelligence evaluation: ${time(snapshot.evaluated_at)}`,
      `Latest tracked observation received: ${time(snapshot.latest_observation_received_at)}`,
      `Latest CEL publication: ${time(snapshot.cel.published_at)}`,
      `CEL captures pending: ${snapshot.cel.pending_captures ?? "Unavailable"}`,
    ] : [];
  }

  function watch({ scope, signal, publishHealth = false, load, apply, onError }) {
    let snapshot = null;
    let refreshing = false;
    let failed = false;
    let timer;
    const time = (value) => globalObject.formatOperatorTimestampUtcMinus4?.(value) || "Unavailable";
    function changed(settled = false) {
      globalObject.clearTimeout(timer);
      if (signal?.aborted) return;
      const status = presentation({ snapshot, refreshing, failed, offline: globalObject.navigator.onLine === false });
      if (publishHealth) globalObject.edgeMrzShell?.setIntelligenceHealth(status, detailLines(snapshot, time), settled);
      if (status.remaining > 0) timer = globalObject.setTimeout(changed, status.remaining);
    }
    const scheduler = create({
      browser: globalObject, scope: () => signal?.aborted ? null : scope(), changed,
      async refresh(key, readSignal, isCurrent) {
        const started = Date.now();
        refreshing = true;
        changed();
        try {
          const result = await load(readSignal, key);
          if (!isCurrent() || readSignal.aborted || signal?.aborted) return;
          const next = record(result.freshness, started, snapshot);
          apply(result, Boolean(snapshot));
          snapshot = next;
          failed = false;
        } catch (error) {
          if (!isCurrent() || signal?.aborted) return;
          failed = true;
          if (!snapshot) onError?.(error);
        } finally {
          refreshing = false;
          changed(isCurrent());
        }
      },
    });
    signal?.addEventListener("abort", () => {
      scheduler.stop();
      globalObject.clearTimeout(timer);
      if (publishHealth) globalObject.edgeMrzShell?.setIntelligenceHealth(null);
    }, { once: true });
    changed();
    return scheduler.request();
  }

  async function symbolSnapshot(symbol, signal) {
    const response = await globalObject.fetch(`/api/symbols/${encodeURIComponent(symbol)}/live-workspace`, { cache: "no-store", signal });
    if (!response.ok) throw new Error(`Evidence for ${symbol} is temporarily unavailable.`);
    const payload = await response.json();
    const checkpoint = payload.freshness?.cel?.checkpoint;
    const cutoff = Date.parse(payload.freshness?.evaluated_at);
    if (payload.detail?.symbol !== symbol || Date.parse(payload.detail.as_known_at) !== cutoff
      || Date.parse(payload.intelligence?.as_known_at) !== cutoff
      || (checkpoint && (payload.unified?.source_checkpoint !== checkpoint
        || payload.opportunity?.checkpoint !== checkpoint
        || payload.sealed_history?.evidence_snapshot?.verified_checkpoint !== checkpoint))) {
      throw new Error("Symbol Workspace did not receive a consistent current evaluation.");
    }
    return payload;
  }

  const api = { create, staleAfter, presentation, record, detailLines, watch, symbolSnapshot };
  globalObject.edgeRadarRefresh = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window === "undefined" ? globalThis : window);
