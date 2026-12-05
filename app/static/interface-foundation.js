(function initializeInterfaceFoundation(globalObject) {
  "use strict";

  const periods = Object.freeze(["24H", "5D", "20D"]);
  const tabs = Object.freeze(["map", "structural"]);
  const trackerLabels = Object.freeze({
    NM: "Near Miss", ACT: "MRZ Activation", MRZ: "MRZ Migration", SD: "Standard Deviation",
    MSS: "Migration Structure Shift",
  });
  const identityKeys = ["instrument_id", "evidence_id", "version_id", "event", "event_kind"];

  function trackerAbbreviation(category) {
    return ({ SD: "STDEV", MRZ: "MIG" })[category] || category;
  }

  function trackerLabel(category) {
    const label = trackerLabels[category];
    return ["SD", "MRZ"].includes(category) ? `${trackerAbbreviation(category)} · ${label}` : label;
  }

  function drawBucketFlow(canvas, report, selectedKey) {
    const context = canvas.getContext("2d");
    context.clearRect(0, 0, canvas.width, canvas.height);
    context.fillStyle = "#0b0f14"; context.fillRect(0, 0, canvas.width, canvas.height);
    const displayBuckets = [...report.buckets].reverse();
    const rowY = new Map(displayBuckets.map((bucket, index) => [bucket.key, 76 + index * 61]));
    const leftX = 26; const nodeWidth = Math.min(178, canvas.width * .30); const rightX = canvas.width - leftX - nodeWidth; const nodeHeight = 42;
    context.fillStyle = "#edf3fa"; context.font = "700 12px Inter, system-ui, sans-serif";
    context.fillText("PREVIOUS", leftX + 8, 28); context.fillText("CURRENT", rightX + 8, 28);
    const paths = [];
    const visibleCells = report.cells.filter((cell) => cell.count).sort((left, right) => left.direction.localeCompare(right.direction) || right.count - left.count);
    const maximum = Math.max(1, ...visibleCells.map((cell) => cell.count));
    visibleCells.forEach((cell) => {
      const startY = rowY.get(cell.fromKey); const endY = rowY.get(cell.toKey);
      const path = new Path2D(); path.moveTo(leftX + nodeWidth, startY); const gap = rightX - leftX - nodeWidth; path.bezierCurveTo(leftX + nodeWidth + gap * .35, startY, rightX - gap * .35, endY, rightX, endY);
      const selected = selectedKey === cell.key;
      const colors = { lower: "#d46c7b", unchanged: "#8f99a8", higher: "#4fc6a6" };
      const lineWidth = 4 + (cell.count / maximum) * 17;
      context.save(); context.strokeStyle = colors[cell.direction]; context.globalAlpha = selected ? 1 : selectedKey ? .34 : .72; context.lineCap = "round"; context.lineWidth = lineWidth; context.stroke(path); context.restore();
      paths.push({ path, cell, lineWidth: lineWidth + 10 });
    });
    const previousCounts = new Map(); const currentCounts = new Map();
    displayBuckets.forEach((bucket) => { previousCounts.set(bucket.key, 0); currentCounts.set(bucket.key, 0); });
    visibleCells.forEach((cell) => { previousCounts.set(cell.fromKey, previousCounts.get(cell.fromKey) + cell.count); currentCounts.set(cell.toKey, currentCounts.get(cell.toKey) + cell.count); });
    displayBuckets.forEach((bucket) => {
      const y = rowY.get(bucket.key) - nodeHeight / 2;
      [[leftX, previousCounts.get(bucket.key)], [rightX, currentCounts.get(bucket.key)]].forEach(([x, count]) => {
        context.fillStyle = "#172231"; context.strokeStyle = "#39506d"; context.lineWidth = 1;
        context.beginPath(); context.roundRect(x, y, nodeWidth, nodeHeight, 7); context.fill(); context.stroke();
        context.fillStyle = "#edf3fa"; context.font = "600 12px Inter, system-ui, sans-serif"; context.fillText(bucket.label, x + 11, y + 17);
        context.fillStyle = "#bac5d3"; context.font = "12px Inter, system-ui, sans-serif"; context.fillText(`${count} symbol${count === 1 ? "" : "s"}`, x + 11, y + 34);
      });
    });
    return paths;
  }

  function relativePath(candidate, origin = globalObject.location?.origin) {
    if (!candidate || !origin) return null;
    try {
      const url = new URL(candidate, origin);
      if (url.origin !== origin || !url.pathname.startsWith("/mrz/") || url.username || url.password) return null;
      return `${url.pathname}${url.search}${url.hash}`;
    } catch {
      return null;
    }
  }

  function currentPath() {
    return relativePath(globalObject.location?.href);
  }

  function updatePath(path, updates) {
    const url = new URL(path, globalObject.location.origin);
    Object.entries(updates).forEach(([key, value]) => {
      if (value === null || value === undefined || value === "") url.searchParams.delete(key);
      else url.searchParams.set(key, String(value));
    });
    return `${url.pathname}${url.search}${url.hash}`;
  }

  function symbolPath(symbol, options = {}) {
    const origin = relativePath(options.returnUrl || currentPath());
    const search = new URLSearchParams(globalObject.location?.search || "");
    const exactEvidence = options.event || options.evidence_id || options.version_id || options.development;
    const boundary = Object.hasOwn(options, "checkpoint") ? options.checkpoint : exactEvidence && search.get("checkpoint");
    const legacy = Object.hasOwn(options, "as_known_at") ? options.as_known_at : exactEvidence && search.get("as_known_at");
    const target = {
      symbol,
      tab: tabs.includes(options.tab) ? options.tab : "structural",
      group: options.group,
      window: periods.includes(options.window) ? options.window : null,
      checkpoint: boundary,
      as_known_at: boundary ? null : legacy,
      development: options.development,
      breadth_category: options.breadth_category,
      return: origin,
    };
    for (const key of identityKeys) target[key] = options[key];
    return updatePath("/mrz/symbols", target);
  }

  function groupMemberOrderKey(group, period, sort) {
    return `edge.radar.member-order:${group.id}:${group.updated_at}:${period}:${sort || "recent"}`;
  }

  function backNavigation(candidate) {
    const href = relativePath(candidate);
    if (!href) return null;
    const target = new URL(href, globalObject.location.origin);
    const params = target.searchParams;
    let page = "Previous Workspace";
    if (params.get("inbox") === "open") page = "Inbox";
    else if (target.pathname === "/mrz/watchlists") {
      if (params.get("compare") === "maps") page = "Opportunity Comparison";
      else if (params.has("symbol")) page = "Opportunity Map";
      else page = params.has("group") && params.get("group") !== "all" ? "Group Evolution" : "Group Radar";
    } else if (target.pathname === "/mrz/symbols") page = "Symbol Workspace";
    else if (target.pathname === "/mrz/events") page = "Events History";
    return { href, label: `← Back to ${page}` };
  }

  function saveScroll(path = currentPath()) {
    if (!path) return;
    try { globalObject.sessionStorage.setItem(`edge.scroll:${path}`, String(globalObject.scrollY)); } catch { /* optional storage */ }
  }

  function restoreScroll(path = currentPath()) {
    if (!path) return;
    try {
      const offset = globalObject.sessionStorage.getItem(`edge.scroll:${path}`);
      if (offset !== null) globalObject.requestAnimationFrame(() => {
        if (path === currentPath()) globalObject.scrollTo({ top: Number(offset), behavior: "instant" });
      });
    } catch { /* optional storage */ }
  }

  function visit(path, { replace = false } = {}) {
    if (!replace) saveScroll();
    globalObject.history[replace ? "replaceState" : "pushState"](globalObject.history.state, "", path);
  }

  function create(tag, className, content) {
    const node = globalObject.document.createElement(tag);
    if (className) node.className = className;
    if (content !== undefined) node.textContent = content;
    return node;
  }

  function pageHeader(heading, subtitle, title, description) {
    heading.textContent = title;
    subtitle.textContent = description;
  }

  function breadcrumbs(target, items) {
    target.setAttribute("aria-label", "Breadcrumb");
    target.replaceChildren(...items.map(({ label, href }) => {
      const crumb = create(href ? "a" : "span", "", label);
      if (href) crumb.href = href;
      else crumb.setAttribute("aria-current", "page");
      return crumb;
    }));
  }

  function segmented(container, selector, selected, onSelect) {
    const buttons = Array.from(container.querySelectorAll(selector));
    const isTabs = container.getAttribute("role") === "tablist";
    buttons.forEach((button) => {
      const isSelected = selected(button);
      button.setAttribute(isTabs ? "aria-selected" : "aria-pressed", String(isSelected));
      if (isTabs) button.tabIndex = isSelected ? 0 : -1;
    });
    if (!onSelect) return;
    buttons.forEach((button, index) => {
      button.addEventListener("click", () => onSelect(button));
      button.addEventListener("keydown", (event) => {
        const target = { ArrowLeft: (index + buttons.length - 1) % buttons.length,
          ArrowRight: (index + 1) % buttons.length, Home: 0, End: buttons.length - 1 }[event.key];
        if (target === undefined) return;
        event.preventDefault();
        buttons[target].focus();
        buttons[target].click();
      });
    });
  }

  function status(kind, message, className = "") {
    const output = create("p", `edge-interface-status ${className}`.trim(), message);
    output.dataset.state = kind;
    output.setAttribute("role", kind === "error" ? "alert" : "status");
    return output;
  }

  function verification(snapshot, legacy = false) {
    if (!snapshot?.verified_checkpoint) return legacy ? "Legacy reconstruction · availability unverified" : "Live evidence · availability unverified";
    const description = {
      verified: "Verified evidence", partial: "Partial historical provenance", unavailable: "No evidence in scope",
    }[snapshot.verification_status] || "Evidence verification unavailable";
    return `Checkpoint #${snapshot.publication_no} · ${snapshot.coverage_exclusion || description}`;
  }

  function indicator(label, className, qualifier = "") {
    const output = create("span", className, label ?? "Unavailable");
    if (qualifier) output.title = qualifier;
    return output;
  }

  function distribution(label, className) {
    const output = create("div", className);
    output.setAttribute("role", "img");
    output.setAttribute("aria-label", label || "Distribution unavailable");
    return output;
  }

  function opportunityBreadth(entries, total) {
    if (!Array.isArray(entries) || !Number.isInteger(total) || total < 0
      || entries.some(({ count }) => !Number.isInteger(count) || count < 0 || count > total)) {
      return status("unavailable", "Opportunity breadth unavailable.");
    }
    const qualifying = entries.filter(({ count }) => count > 0);
    if (!qualifying.length) return status("empty", "No qualifying opportunity.");
    const group = create("div", "interface-opportunity-breadth");
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", "Opportunity breadth");
    qualifying.forEach(({ label, count, href }) => {
      const target = relativePath(href);
      const item = create(target ? "a" : "span", "quiet-button", `${label} · ${count} / ${total}`);
      if (target) item.href = target;
      group.append(item);
    });
    return group;
  }

  function configureDrawer(drawer, { labelledBy, close, modal = false }) {
    drawer.setAttribute("role", "dialog");
    drawer.setAttribute("aria-labelledby", labelledBy);
    if (modal) drawer.setAttribute("aria-modal", "true");
    drawer.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        close();
      }
      if (event.key !== "Tab" || !modal) return;
      const items = Array.from(drawer.querySelectorAll("a[href], button:not(:disabled), select:not(:disabled), input:not(:disabled), [tabindex='0']"));
      const first = items[0];
      const last = items.at(-1);
      if (!first) event.preventDefault();
      else if (event.shiftKey && [first, drawer].includes(globalObject.document.activeElement)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && globalObject.document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    });
  }

  if (globalObject.document) {
    if (currentPath()) globalObject.history.scrollRestoration = "manual";
    globalObject.document.addEventListener("click", (event) => {
      const link = event.target.closest?.("a[href]");
      if (link && relativePath(link.href)) saveScroll();
    }, true);
    globalObject.addEventListener("pagehide", () => saveScroll());
  }

  const api = { periods, tabs, trackerLabels, trackerAbbreviation, trackerLabel, drawBucketFlow, identityKeys, relativePath, currentPath,
    updatePath, symbolPath, groupMemberOrderKey, backNavigation, saveScroll, restoreScroll, visit, pageHeader, breadcrumbs, segmented,
    status, verification, indicator, distribution, opportunityBreadth, configureDrawer };
  globalObject.edgeInterface = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window === "undefined" ? globalThis : window);
