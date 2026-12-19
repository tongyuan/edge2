(function initializeEdgeDocking(globalObject) {
  const FEATURES = {
    "opportunity-map": { name: "edge-opportunity-map-dock", width: 1120, height: 760 },
    "migration-path": { name: "edge-migration-path-dock", width: 1080, height: 620 },
    inbox: { name: "edge-inbox-dock", width: 430, height: 720 },
  };
  const STORAGE_PREFIX = "edgeDockWindow:";

  function isStandalone() {
    return Boolean(globalObject.matchMedia?.("(display-mode: standalone)").matches || globalObject.navigator?.standalone);
  }

  function canDock() {
    const usefulWidth = Number(globalObject.screen?.availWidth || globalObject.innerWidth || 0);
    return typeof globalObject.open === "function" && !isStandalone() && usefulWidth >= 700;
  }

  function decorateDockButton(button, label) {
    if (!button) return button;
    button.classList.add("opportunity-dock-button", "dock-icon-button");
    button.setAttribute("aria-label", label);
    button.title = label;
    button.replaceChildren();
    const namespace = "http://www.w3.org/2000/svg";
    const icon = globalObject.document.createElementNS(namespace, "svg");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("aria-hidden", "true");
    icon.setAttribute("focusable", "false");
    const rectangle = globalObject.document.createElementNS(namespace, "rect");
    rectangle.setAttribute("width", "18"); rectangle.setAttribute("height", "18");
    rectangle.setAttribute("x", "3"); rectangle.setAttribute("y", "3"); rectangle.setAttribute("rx", "2");
    const horizontal = globalObject.document.createElementNS(namespace, "path"); horizontal.setAttribute("d", "M3 9h18");
    const vertical = globalObject.document.createElementNS(namespace, "path"); vertical.setAttribute("d", "M9 21V9");
    icon.append(rectangle, horizontal, vertical);
    button.append(icon);
    return button;
  }

  function createDockButton(label) {
    const button = globalObject.document.createElement("button");
    button.type = "button";
    return decorateDockButton(button, label);
  }

  function readSize(feature) {
    const defaults = FEATURES[feature];
    if (!defaults) throw new Error(`Unknown dock feature: ${feature}`);
    try {
      const stored = JSON.parse(globalObject.localStorage?.getItem(`${STORAGE_PREFIX}${feature}`) || "null");
      return {
        width: Math.max(360, Math.min(Number(stored?.width) || defaults.width, Number(globalObject.screen?.availWidth) || 2400)),
        height: Math.max(480, Math.min(Number(stored?.height) || defaults.height, Number(globalObject.screen?.availHeight) || 1600)),
      };
    } catch {
      return { width: defaults.width, height: defaults.height };
    }
  }

  function writeSize(feature, width, height) {
    try {
      globalObject.localStorage?.setItem(`${STORAGE_PREFIX}${feature}`, JSON.stringify({
        width: Math.round(width), height: Math.round(height),
      }));
    } catch { /* Window sizing is a convenience only. */ }
  }

  function dockUrl(feature, context = {}) {
    if (feature === "inbox") return "/dock/inbox";
    if (feature === "migration-path") {
      const params = new URLSearchParams({ symbol: String(context.symbol || "").toUpperCase(), focus: "migration-path", chart_only: "1" });
      if (context.checkpoint) params.set("checkpoint", context.checkpoint);
      else if (context.asKnownAt) params.set("as_known_at", context.asKnownAt);
      if (context.returnUrl) params.set("return", context.returnUrl);
      if (Number.isFinite(Number(context.windowStart))) params.set("migration_start", String(Math.max(0, Math.round(Number(context.windowStart)))));
      if (Number.isFinite(Number(context.windowSize)) && Number(context.windowSize) > 0) params.set("migration_size", String(Math.round(Number(context.windowSize))));
      if (context.selectedEventId) params.set("migration_event", String(context.selectedEventId));
      if (context.mssEventId) params.set("event", context.mssEventId);
      if (Number.isFinite(Number(context.priceZoom))) params.set("migration_price_zoom", String(context.priceZoom));
      if (["all", "intact", "selected", "off"].includes(context.mssMode)) params.set("mss_mode", context.mssMode);
      return `/mrz/symbols?${params}`;
    }
    if (feature !== "opportunity-map") throw new Error(`Unknown dock feature: ${feature}`);
    const symbol = String(context.symbol || "").trim().toUpperCase();
    if (!symbol) throw new Error("A symbol is required to dock the Opportunity Map.");
    const query = new URLSearchParams();
    if (context.checkpoint) query.set("checkpoint", context.checkpoint);
    else if (context.asKnownAt) query.set("as_known_at", context.asKnownAt);
    const rangeDays = Number(context.rangeDays);
    if ([0, 30, 90].includes(rangeDays)) query.set("range", String(rangeDays));
    const viewStart = Number(context.viewStart);
    const viewEnd = Number(context.viewEnd);
    if (Number.isFinite(viewStart) && Number.isFinite(viewEnd) && viewEnd > viewStart) {
      query.set("view_start", String(Math.round(viewStart)));
      query.set("view_end", String(Math.round(viewEnd)));
    }
    if (context.selectedEventId) query.set("event", String(context.selectedEventId));
    if (context.stdev) query.set("stdev", context.stdev.enabled ? "1" : "0");
    if (context.stdev?.timeframe) query.set("stdev_timeframe", context.stdev.timeframe);
    if (context.stdev?.depth) query.set("stdev_depth", context.stdev.depth);
    if (context.returnUrl && String(context.returnUrl).startsWith("/")) query.set("return", context.returnUrl);
    return `/dock/opportunity-map/${encodeURIComponent(symbol)}${query.size ? `?${query}` : ""}`;
  }

  function openDock(feature, context = {}) {
    if (!canDock()) return null;
    const config = FEATURES[feature];
    const size = readSize(feature);
    const features = `popup=yes,resizable=yes,scrollbars=yes,width=${size.width},height=${size.height}`;
    const dock = globalObject.open(dockUrl(feature, context), config.name, features);
    if (!dock) {
      globalObject.dispatchEvent?.(new CustomEvent("edge:dock-blocked", { detail: { feature } }));
      return null;
    }
    try { dock.focus(); } catch { /* Browser focus policy may decline the request. */ }
    return dock;
  }

  function trackDockedWindow(feature) {
    let timer = null;
    const save = () => writeSize(feature, globalObject.outerWidth, globalObject.outerHeight);
    const queueSave = () => {
      globalObject.clearTimeout(timer);
      timer = globalObject.setTimeout(save, 180);
    };
    globalObject.addEventListener?.("resize", queueSave);
    globalObject.addEventListener?.("pagehide", save);
    return save;
  }

  function openInMain(path) {
    const safePath = String(path || "/").startsWith("/") ? String(path || "/") : "/";
    let target = null;
    try {
      if (globalObject.opener && !globalObject.opener.closed && globalObject.opener.location.origin === globalObject.location.origin) {
        target = globalObject.opener;
        target.location.assign(safePath);
      }
    } catch { target = null; }
    if (!target) target = globalObject.open(safePath, "edge-main-workspace");
    try { target?.focus(); } catch { /* Focus is best effort. */ }
    return target;
  }

  function workspacePath(symbol, origin, changes = {}) {
    const base = globalObject.location.origin;
    const target = new URL("/mrz/symbols", base);
    try {
      const candidate = new URL(origin, base);
      if (candidate.origin === base && candidate.pathname === target.pathname
        && !candidate.username && !candidate.password && !candidate.searchParams.has("chart_only")
        && candidate.searchParams.get("symbol")?.toUpperCase() === symbol.toUpperCase()) {
        target.search = candidate.search;
        target.hash = candidate.hash;
      }
    } catch { /* Fall back to the embedded workspace. */ }
    const params = target.searchParams;
    params.set("symbol", symbol.toUpperCase());
    params.set("tab", "map");
    for (const [key, value] of Object.entries(changes)) {
      if (value == null || value === "") params.delete(key);
      else params.set(key, value);
    }
    return target.pathname + target.search + target.hash;
  }

  function captureWorkspace(symbol) {
    const map = globalObject.document.querySelector("#symbolMapPanel .opportunity-map-panel")?.dataset;
    const migration = globalObject.document.querySelector("#migrationPathCanvas")?.dataset;
    const { pathname, search, hash } = globalObject.location;
    return workspacePath(symbol, pathname + search + hash, {
      map_range: map?.rangeDays, map_view_start: map?.viewStart, map_view_end: map?.viewEnd, map_stdev: map?.stdev,
      map_stdev_timeframe: map?.stdevTimeframe, map_stdev_depth: map?.stdevDepth,
      migration_start: migration?.windowStart, migration_size: migration?.windowSize,
      migration_price_zoom: migration?.priceZoom, mss_mode: migration?.mssMode,
    });
  }

  function undock(symbol, origin, changes) {
    const path = workspacePath(symbol, origin, changes);
    try {
      const opener = globalObject.opener;
      if (opener && !opener.closed && opener.location.origin === globalObject.location.origin) {
        opener.location.assign(path);
        try { opener.focus(); } catch { /* Navigation has already succeeded. */ }
        globalObject.close();
        return;
      }
    } catch { /* An inaccessible opener cannot receive the return navigation. */ }
    globalObject.location.replace(path);
  }

  const exported = {
    canDock,
    captureWorkspace,
    workspacePath,
    undock,
    createDockButton,
    decorateDockButton,
    dockUrl,
    openDock,
    openInbox: () => openDock("inbox"),
    openMigrationPath: (symbol, context = {}) => openDock("migration-path", { ...context, symbol }),
    openOpportunityMap: (symbol, context = {}) => openDock("opportunity-map", { ...context, symbol }),
    openInMain,
    readSize,
    trackDockedWindow,
    writeSize,
  };
  globalObject.edgeDocking = exported;
  if (typeof module === "object" && module.exports) module.exports = exported;
}(globalThis));
