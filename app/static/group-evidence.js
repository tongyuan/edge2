(function initializeGroupRadar(globalObject) {
  "use strict";

  const derive = globalObject.edgeWorkspaceDerivations;
  const ui = globalObject.edgeInterface;
  const query = () => new URLSearchParams(globalObject.location.search);
  const state = {
    scope: derive.parseGroupEvidenceState(globalObject.location?.search || ""),
    overview: null,
    radarOpportunities: null,
    radarBreadth: null,
    radarWindow: null,
    freshness: null,
    refreshing: false,
    refreshFailed: false,
    staleTimer: null,
    drawerSnapshot: null,
    refresh: null,
    detail: null,
    opportunity: null,
    groups: [],
    allSymbols: [],
    editingGroup: null,
    editorMembers: new Set(),
    requestId: 0,
    controller: null,
    lastSuccessful: new Map(),
    sort: query().get("sort") === "name" ? "name" : "recent",
    activityDrawerOpen: new URLSearchParams(globalObject.location?.search || "").get("activity") === "open",
    mounted: false,
  };
  const $ = (selector) => globalObject.document.querySelector(selector);
  const text = (value, fallback = "—") => value === null || value === undefined || value === "" ? fallback : String(value);
  const titleCase = (value) => text(value, "Unavailable").replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());

  function node(tag, className, content) {
    const element = globalObject.document.createElement(tag);
    if (className) element.className = className;
    if (content !== undefined) element.textContent = content;
    return element;
  }

  function exactTime(value) {
    if (!value) return "Unavailable";
    return globalObject.formatOperatorTimestamp?.(value) || "—";
  }

  function shortDate(value) {
    return globalObject.formatOperatorDate?.(value, false) || "—";
  }

  function relativeTime(value) {
    const timestamp = new Date(value);
    if (!value || Number.isNaN(timestamp.getTime())) return "—";
    const seconds = Math.max(0, Math.round((Date.now() - timestamp.getTime()) / 1000));
    if (seconds < 60) return "now";
    if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
    return `${Math.floor(seconds / 86400)}d ago`;
  }

  function operatorDate(value) {
    return globalObject.formatOperatorDate?.(value) || "—";
  }

  function ratio(numerator, denominator) {
    if (!Number.isFinite(Number(numerator)) || !Number.isFinite(Number(denominator))) return "Unavailable";
    if (!Number(denominator)) return "0 / 0 — unavailable";
    return `${numerator} / ${denominator}`;
  }

  function percent(value, total) {
    return total > 0 ? Math.max(0, Math.min(100, Number(value) / Number(total) * 100)) : 0;
  }

  function updateUrl(updates, { replace = false } = {}) {
    const path = ui.updatePath(ui.currentPath(), updates);
    ui.visit(path, { replace });
    state.scope = derive.parseGroupEvidenceState(new URL(path, globalObject.location.origin).search);
  }

  function symbolUrl(symbol) {
    return ui.symbolPath(symbol, { group: state.scope.groupId, window: state.scope.window });
  }

  function groupSymbolUrl(groupId, symbol, context = {}) {
    return ui.symbolPath(symbol, {
      group: String(groupId),
      window: state.scope.window,
      ...context,
    });
  }

  function detailLink(label, href, className = "quiet-button") {
    const link = node("a", className, label);
    link.href = href;
    return link;
  }

  function setLoading(message = "Loading Group Radar…") {
    $("#groupRadarSummary").hidden = true;
    const live = $("#groupEvidenceLive");
    live.hidden = false;
    live.className = "group-evidence-live";
    live.textContent = message;
    $("#groupEvidenceContent").replaceChildren(ui.status("loading", message, "group-evidence-skeleton"));
  }

  function setError(message) {
    const live = $("#groupEvidenceLive");
    live.hidden = false;
    live.className = "group-evidence-live error";
    live.setAttribute("role", "alert");
    live.textContent = message;
    const panel = node("section", "panel group-evidence-error");
    panel.append(node("h2", "", "Radar unavailable"), ui.status("error", message));
    const retry = node("button", "primary-button", "Retry");
    retry.type = "button";
    retry.addEventListener("click", load);
    panel.append(retry);
    $("#groupEvidenceContent").replaceChildren(panel);
  }

  function selectedGroup() {
    if (state.detail?.group) return state.groups.find((group) => String(group.id) === String(state.detail.group.id)) || state.detail.group;
    return state.groups.find((group) => String(group.id) === String(state.scope.groupId)) || null;
  }

  function selectedOpportunitySymbol() {
    return new URLSearchParams(globalObject.location.search).get("symbol") || "";
  }

  function comparisonSelection() {
    const params = new URLSearchParams(globalObject.location.search);
    return {
      active: params.get("compare") === "maps",
      symbolA: params.get("symbol_a") || "",
      symbolB: params.get("symbol_b") || "",
    };
  }

  function openGroup(groupId) {
    const id = String(groupId);
    const expanded = query().get("expand") === id;
    updateUrl({ expand: expanded ? null : id, member_filter: null, member_sort: null,
      drawer: null, drawer_window: null, drawer_group: null, drawer_symbol: null, drawer_route: null, drawer_direction: null,
      breadth_category: null, breadth_snapshot: null, breadth_snapshot_at: null, flow_as_of: null, flow_transition: null });
    render();
    Array.from(globalObject.document.querySelectorAll("[data-radar-trigger]"))
      .find((control) => control.dataset.radarTrigger === `view:${id}`)?.focus({ preventScroll: true });
  }

  function updateMemberControl(key, value, controlId) {
    updateUrl({ [key]: value }, { replace: true });
    render();
    globalObject.document.getElementById(controlId)?.focus({ preventScroll: true });
  }

  function openOpportunitySymbol(symbol) {
    ui.saveScroll();
    globalObject.location.assign(groupSymbolUrl(state.scope.groupId, symbol, { tab: "map" }));
  }

  function openComparison() {
    const members = state.detail?.group?.members || [];
    const preferred = members.includes("AMD") && members.includes("NVDA") ? ["AMD", "NVDA"] : members.slice(0, 2);
    if (preferred.length < 2) return;
    updateUrl({ compare: "maps", symbol: null, symbol_a: preferred[0], symbol_b: preferred[1], activity: null });
    state.activityDrawerOpen = false;
    render();
    globalObject.scrollTo({ top: 0, behavior: "smooth" });
  }

  async function openActivity(groupId) {
    state.activityDrawerOpen = true;
    updateUrl({ group: groupId, radar: state.scope.groupId === "all" ? ui.currentPath() : query().get("radar"),
      activity: "open", dimension: null, bucket: null, evidence: null });
    await load();
    $("#groupActivityDrawer")?.focus();
  }

  function sortedOverviewGroups(groups) {
    if (state.sort === "name") {
      return groups.sort((left, right) => left.name.localeCompare(right.name) || Number(left.id) - Number(right.id));
    }
    return groups.sort((left, right) => {
      const leftChanged = left.activity?.status === "changed";
      const rightChanged = right.activity?.status === "changed";
      if (leftChanged !== rightChanged) return leftChanged ? -1 : 1;
      if (leftChanged && rightChanged) {
        const timeDifference = new Date(right.activity.latest_at).getTime() - new Date(left.activity.latest_at).getTime();
        if (timeDifference) return timeDifference;
      }
      return left.name.localeCompare(right.name) || Number(left.id) - Number(right.id);
    });
  }

  function evidenceCard(kind, title, value, supporting, tone) {
    const card = node("button", `radar-evidence-card ${tone || ""}`);
    card.type = "button";
    card.dataset.inspect = kind;
    card.append(node("span", "evidence-card-label", title), node("strong", "evidence-card-value", value), node("small", "", supporting));
    return card;
  }

  function renderEvidenceCards(payload) {
    const migrations = payload.directional.mrz_migrations;
    const near = payload.near_miss;
    const cards = node("div", "radar-evidence-cards");
    const migrationValue = migrations.status === "available" ? `${migrations.summary.unique_contributors} contributor${migrations.summary.unique_contributors === 1 ? "" : "s"}` : "Unavailable";
    const migrationSupport = migrations.status === "available" && migrations.summary.event_count ? `Latest ${shortDate(migrations.summary.latest_at)} · ${migrations.summary.event_count} event${migrations.summary.event_count === 1 ? "" : "s"}` : "No migration in selected window";
    cards.append(
      evidenceCard("migration", "MRZ Migration", migrationValue, migrationSupport, "migration"),
      evidenceCard("near-miss", "Near Miss", near.status === "available" ? `${near.active_episode_count} active` : "Unavailable", near.status === "available" ? `${near.historical_episode_count} historical in window` : "Episode data unavailable", "near-miss"),
    );
    return cards;
  }

  function renderInspector(payload, kind) {
    const inspector = $("#radarEvidenceInspector");
    if (!inspector) return;
    inspector.replaceChildren();
    const header = node("header", "");
    const close = node("button", "quiet-button", "Close"); close.type = "button";
    close.addEventListener("click", () => { inspector.hidden = true; });
    const list = node("div", "inspector-list");
    let title = "Evidence"; let rows = [];
    if (kind === "migration") {
      title = "Migration contributors"; rows = payload.directional.mrz_migrations.contributors || [];
      rows.forEach((item) => { const row = node("a", "inspector-row"); row.href = symbolUrl(item.symbol); row.append(node("strong", "", item.symbol), node("span", "", `${item.directions.map(titleCase).join(" · ")} · ${item.event_count} event${item.event_count === 1 ? "" : "s"} · latest ${exactTime(item.latest_at)}`)); list.append(row); });
    } else if (kind === "near-miss") {
      title = "Near Miss episodes"; rows = payload.near_miss.episodes || [];
      rows.forEach((item) => { const row = node("a", "inspector-row"); row.href = symbolUrl(item.symbol); row.append(node("strong", item.active ? "active" : "", item.symbol), node("span", "", `${item.route_owner} · ${item.active ? "Active episode" : `Ended ${exactTime(item.ended_at)}`} · started ${exactTime(item.started_at)}`)); list.append(row); });
    }
    if (!rows.length) list.append(node("div", "inspector-empty", "No contributing symbols or events in the selected window."));
    header.append(node("h3", "", title), close); inspector.append(header, list); inspector.hidden = false;
    inspector.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  function drawLocationFlow(canvas, history) {
    if (!canvas || history?.status !== "available") return;
    const rect = canvas.getBoundingClientRect();
    const width = Math.max(420, Math.floor(rect.width)); const height = 180; const scale = globalObject.devicePixelRatio || 1;
    canvas.width = Math.floor(width * scale); canvas.height = Math.floor(height * scale);
    const ctx = canvas.getContext("2d"); ctx.scale(scale, scale);
    const points = history.points || []; const left = 42, right = 12, top = 12, bottom = 24; const chartWidth = width - left - right, chartHeight = height - top - bottom;
    ctx.clearRect(0, 0, width, height); ctx.strokeStyle = "#263747"; ctx.fillStyle = "#8290a1"; ctx.lineWidth = 1; ctx.font = "10px Inter, sans-serif";
    [0, 25, 50, 75, 100].forEach((tick) => { const y = top + chartHeight - chartHeight * tick / 100; ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(width - right, y); ctx.stroke(); ctx.fillText(`${tick}%`, 4, y + 3); });
    const layers = [
      { key: "deep_discount", fill: "rgba(153,38,50,.92)" },
      { key: "shallow_discount", fill: "rgba(255,101,108,.82)" },
      { key: "at_eqm", fill: "rgba(130,144,161,.78)" },
      { key: "shallow_premium", fill: "rgba(73,204,139,.82)" },
      { key: "deep_premium", fill: "rgba(11,115,78,.95)" },
    ];
    const xAt = (index) => left + (points.length <= 1 ? 0 : chartWidth * index / (points.length - 1)); let baseline = points.map(() => 0);
    layers.forEach((layer) => {
      const values = points.map((point) => percent(point.buckets[layer.key], point.aggregate.eligible));
      ctx.beginPath(); ctx.moveTo(xAt(0), top + chartHeight - chartHeight * baseline[0] / 100);
      values.forEach((value, index) => ctx.lineTo(xAt(index), top + chartHeight - chartHeight * (baseline[index] + value) / 100));
      for (let index = values.length - 1; index >= 0; index -= 1) ctx.lineTo(xAt(index), top + chartHeight - chartHeight * baseline[index] / 100);
      ctx.closePath(); ctx.fillStyle = layer.fill; ctx.fill(); baseline = baseline.map((value, index) => value + values[index]);
    });
    ctx.fillStyle = "#8290a1";
    if (points.length) { ctx.fillText(shortDate(points[0].at), left, height - 5); const end = shortDate(points[points.length - 1].at); ctx.fillText(end, width - right - ctx.measureText(end).width, height - 5); }
    canvas._locationChart = { points, left, chartWidth };
  }

  function signed(value, suffix = "") {
    const number = Number(value);
    if (!Number.isFinite(number)) return "Unavailable";
    return `${number > 0 ? "+" : ""}${Number.isInteger(number) ? number : number.toFixed(1)}${suffix}`;
  }

  function renderDistributionSummary(history) {
    const aside = node("aside", "location-distribution-summary");
    aside.append(node("h4", "", "Current Distribution"));
    const table = node("table", "location-summary-table");
    const head = node("thead", ""); head.innerHTML = "<tr><th>Location</th><th>Current</th><th>Change</th></tr>";
    const body = node("tbody", "");
    (history.current_distribution_summary || []).forEach((item) => {
      const row = node("tr", "");
      const current = item.current_eligible
        ? `${item.current_count}/${item.current_eligible} (${Math.round(item.current_percent)}%)`
        : "Unavailable";
      const change = item.change_status === "comparable"
        ? `${signed(item.count_change)} member${Math.abs(item.count_change) === 1 ? "" : "s"} (${signed(item.percentage_point_change, " pp")})`
        : "Coverage changed";
      row.append(node("th", item.key, item.label), node("td", "", current), node("td", item.change_status, change));
      body.append(row);
    });
    table.append(head, body);
    aside.append(table, node("p", "comparison-basis", history.comparison_basis?.message || "Endpoint comparison unavailable."));
    return aside;
  }

  function renderLocationFlow(payload) {
    const panel = node("section", "radar-panel location-flow-panel"); const header = node("header", "radar-panel-heading");
    header.append(node("h3", "", "Group IPDA Location Distribution (20W)"), node("span", "", `Historical evidence · ${state.scope.window}`)); panel.append(header);
    if (payload.location_history?.status !== "available") { panel.append(node("div", "chart-unavailable", payload.location_history?.message || "Historical location data unavailable.")); return panel; }
    const legend = node("div", "flow-legend five-bucket-legend"); [["deep_premium", "Deep Premium"], ["shallow_premium", "Shallow Premium"], ["at_eqm", "Equilibrium"], ["shallow_discount", "Shallow Discount"], ["deep_discount", "Deep Discount"]].forEach(([key, label]) => legend.append(node("span", key, label)));
    const canvas = node("canvas", "location-flow-canvas"); canvas.setAttribute("aria-label", "Historical group member distribution by structural location");
    const tooltip = node("div", "location-flow-tooltip"); tooltip.hidden = true;
    canvas.addEventListener("mousemove", (event) => {
      const chart = canvas._locationChart; if (!chart?.points?.length) return;
      const rect = canvas.getBoundingClientRect();
      const x = event.clientX - rect.left;
      const index = chart.points.length === 1 ? 0 : Math.max(0, Math.min(chart.points.length - 1, Math.round((x - chart.left) / chart.chartWidth * (chart.points.length - 1))));
      const point = chart.points[index];
      const rows = payload.location_history.canonical_buckets.slice().reverse().map((bucket) => `${bucket.label}: ${point.buckets[bucket.key]} (${Math.round(percent(point.buckets[bucket.key], point.aggregate.eligible))}%)`);
      tooltip.textContent = `${exactTime(point.at)} · ${point.aggregate.eligible} eligible · ${rows.join(" · ")}`;
      tooltip.style.left = `${Math.min(rect.width - 260, Math.max(8, x + 10))}px`; tooltip.style.top = `${Math.max(8, event.clientY - rect.top - 36)}px`; tooltip.hidden = false;
    });
    canvas.addEventListener("mouseleave", () => { tooltip.hidden = true; });
    const chart = node("div", "location-chart-column"); chart.append(legend, canvas, tooltip);
    const layout = node("div", "location-distribution-layout"); layout.append(chart, renderDistributionSummary(payload.location_history));
    panel.append(layout); globalObject.requestAnimationFrame(() => drawLocationFlow(canvas, payload.location_history)); return panel;
  }

  function timelineEvents(payload) {
    return {
      migration: (payload.directional.mrz_migrations.events || []).map((event) => ({ ...event, at: event.occurred_at, label: `${event.symbol} · ${titleCase(event.direction)}`, tone: event.direction })),
      "near-miss": (payload.near_miss.episodes || []).flatMap((episode) => { const events = [{ ...episode, at: episode.started_at, label: `${episode.symbol} · Started`, tone: "near-miss" }]; if (episode.ended_at) events.push({ ...episode, at: episode.ended_at, label: `${episode.symbol} · Ended`, tone: "near-miss-ended" }); return events; }),
    };
  }

  function renderTimeline(payload) {
    const panel = node("section", "radar-panel event-timeline-panel"); const header = node("header", "radar-panel-heading"); header.append(node("h3", "", "Group Event Timeline"), node("span", "", `Last ${state.scope.window}`)); panel.append(header);
    const lanes = node("div", "timeline-lanes"); const events = timelineEvents(payload); const start = new Date(payload.window.comparison_at).getTime(); const end = new Date(payload.window.as_of).getTime();
    [["migration", "Migration"], ["near-miss", "Near Miss"]].forEach(([key, label]) => {
      const lane = node("div", "timeline-lane"); lane.append(node("span", `lane-label ${key}`, label)); const track = node("div", "timeline-track");
      (events[key] || []).forEach((event) => { const marker = node("button", `timeline-marker ${event.tone || key}`); marker.type = "button"; marker.title = `${event.label} · ${exactTime(event.at)}`; marker.style.left = `${percent(new Date(event.at).getTime() - start, end - start)}%`; marker.setAttribute("aria-label", marker.title); marker.addEventListener("click", () => { const details = $("#timelineEventDetails"); details.textContent = `${event.label} · ${exactTime(event.at)} · ${text(event.event_key || event.episode_key || event.source_event_key, "Canonical event")}`; details.hidden = false; }); track.append(marker); });
      lane.append(track); lanes.append(lane);
    });
    const axis = node("div", "timeline-axis"); axis.append(node("span", "", shortDate(payload.window.comparison_at)), node("span", "", shortDate(payload.window.as_of))); const detail = node("div", "timeline-event-details"); detail.id = "timelineEventDetails"; detail.hidden = true;
    panel.append(lanes, axis, detail); return panel;
  }

  function statusPill(value, tone) { return node("span", `radar-pill ${tone || ""}`, value); }

  function renderMembers(payload) {
    const panel = node("section", "radar-panel group-members-panel"); const header = node("header", "radar-panel-heading"); header.append(node("h3", "", `Group Members (${payload.group.member_count})`)); panel.append(header);
    const wrap = node("div", "radar-table-wrap"); const table = node("table", "member-evidence-table"); const head = node("thead", ""); head.innerHTML = "<tr><th>Symbol</th><th>Route</th><th>Location</th><th>MRZ Levels</th><th>Near Miss</th><th>Status</th><th aria-label=\"Open\"></th></tr>"; const body = node("tbody", "");
    (payload.members || []).forEach((member) => {
      const row = node("tr", ""); const symbol = node("td", "symbol-cell"); symbol.append(detailLink(member.symbol, symbolUrl(member.symbol), "symbol-link")); const route = node("td", ""); route.append(statusPill(text(member.route), String(member.route || "").toLowerCase())); const location = node("td", ""); location.append(statusPill(member.location_label, member.location?.includes("discount") ? "lower" : member.location?.includes("premium") ? "higher" : "neutral"));
      const mrz = node("td", "mrz-levels-cell");
      if (member.mrz?.status === "active") {
        const details = node("details", "member-mrz-details");
        details.append(node("summary", "", `${member.mrz.lower} – ${member.mrz.upper}`));
        details.append(node("span", "", `Midpoint ${member.mrz.midpoint}`), node("span", "", `Activated ${exactTime(member.mrz.activated_at)}`), node("span", "", `Route ${member.mrz.route_owner}`));
        mrz.append(details);
      } else mrz.append(node("span", "radar-unavailable", member.mrz?.status === "inactive" ? "No active MRZ" : "Unavailable"));
      const near = node("td", "near-miss-cell", member.near_miss ? (member.near_miss.active ? "Active" : "Historical") : "—"); const status = node("td", ""); status.append(statusPill(member.mrz_status, member.mrz_status === "Active" ? "active" : "neutral")); const open = node("td", "radar-open-cell"); open.append(detailLink("Open", symbolUrl(member.symbol), "table-open-link")); row.append(symbol, route, location, mrz, near, status, open); body.append(row);
    });
    table.append(head, body); wrap.append(table); panel.append(wrap); return panel;
  }

  function activityRecordPresentation(record) {
    if (record.tracker === "ipda") {
      return {
        title: "IPDA location change",
        detail: `${record.previous_location_label} → ${record.new_location_label}`,
        tone: record.direction,
      };
    }
    if (record.tracker === "mrz") {
      const labels = {
        MRZ_ACTIVATED: "MRZ activation",
        MRZ_MIGRATED: "MRZ migration",
        ROUTE_CHANGED: "MRZ route change",
      };
      const direction = record.direction && record.direction !== "same_midpoint" ? ` · ${titleCase(record.direction)}` : "";
      return {
        title: labels[record.event_type] || "MRZ event",
        detail: `${record.route_owner}${direction}`,
        tone: "mrz",
      };
    }
    if (record.tracker === "near_miss") {
      return {
        title: record.lifecycle === "ended" ? "Near Miss episode resolved" : "Near Miss episode started",
        detail: record.lifecycle === "ended" ? titleCase(record.ended_reason || "Episode ended") : `${record.route_owner} route`,
        tone: "near-miss",
      };
    }
    return { title: "Tracked event", detail: "Canonical source", tone: "neutral" };
  }

  function closeActivityDrawer() {
    state.activityDrawerOpen = false;
    updateUrl({ activity: null }, { replace: true });
    render();
    $("#groupEvidenceBack")?.focus();
  }

  function renderActivityDrawer(payload) {
    const drawer = node("aside", "group-activity-drawer");
    drawer.id = "groupActivityDrawer";
    drawer.tabIndex = -1;
    ui.configureDrawer(drawer, { labelledBy: "groupActivityDrawerTitle", close: closeActivityDrawer });
    const header = node("header", "activity-drawer-header");
    const identity = node("div", "");
    identity.append(node("p", "", payload.group.name), node("h2", "", `Group Activity — Last ${state.scope.window}`));
    identity.querySelector("h2").id = "groupActivityDrawerTitle";
    const close = node("button", "icon-button", "×");
    close.type = "button";
    close.setAttribute("aria-label", "Close group activity");
    close.addEventListener("click", closeActivityDrawer);
    header.append(identity, close);
    drawer.append(header);

    const summary = payload.activity.summary;
    const metrics = node("div", "activity-drawer-metrics");
    [
      ["IPDA moves", summary.by_tracker.ipda],
      ["MRZ", summary.by_tracker.mrz],
      ["Near Miss", summary.by_tracker.near_miss],
    ].forEach(([label, value]) => {
      const item = node("div", "");
      item.append(node("strong", "", value), node("span", "", label));
      metrics.append(item);
    });
    drawer.append(metrics);

    const ipdaCoverage = payload.activity.coverage.ipda;
    const coverage = node("div", `activity-coverage ${ipdaCoverage.status}`);
    coverage.append(
      node("strong", "", "IPDA comparison coverage"),
      node("span", "", `${ipdaCoverage.fresh_comparable} / ${ipdaCoverage.member_total} members with fresh, comparable observations`),
    );
    drawer.append(coverage);

    const activitySection = node("section", "activity-records");
    activitySection.append(node("h3", "", `Recent activity (${state.scope.window})`));
    const list = node("div", "activity-record-list");
    (payload.activity.records || []).filter((record) => record.tracker !== "pressure").forEach((record) => {
      const presentation = activityRecordPresentation(record);
      const link = node("a", `activity-record ${presentation.tone}`);
      link.href = symbolUrl(record.symbol);
      const time = node("time", "", exactTime(record.occurred_at));
      const copy = node("div", "");
      copy.append(node("strong", "", presentation.title), node("span", "", `${record.symbol} · ${presentation.detail}`));
      link.append(time, copy);
      list.append(link);
    });
    if (!payload.activity.records?.length) {
      const message = payload.activity.status === "no_change"
        ? "Fresh IPDA comparisons show no recorded bucket transition. Event-driven trackers recorded no new event; their freshness is not independently verified."
        : "Coverage is insufficient to determine whether the group changed during this period.";
      list.append(node("p", "activity-record-empty", message));
    }
    activitySection.append(list);
    drawer.append(activitySection);

    const members = node("section", "activity-member-section");
    members.append(node("h3", "", `Group members (${payload.group.member_count})`));
    const memberList = node("div", "activity-member-list");
    payload.members.forEach((member) => {
      const item = node("a", "activity-member-row");
      item.href = symbolUrl(member.symbol);
      const mrz = member.mrz?.status === "active" ? `${member.mrz.lower} – ${member.mrz.upper}` : "No active MRZ";
      item.append(
        node("strong", "", member.symbol),
        node("span", member.location?.includes("discount") ? "lower" : member.location?.includes("premium") ? "higher" : "neutral", member.location_label),
        node("span", "", mrz),
      );
      memberList.append(item);
    });
    members.append(memberList);
    drawer.append(members);

    const fullEvidence = node("button", "primary-button activity-full-evidence", "View full evidence");
    fullEvidence.type = "button";
    fullEvidence.addEventListener("click", () => {
      state.activityDrawerOpen = false;
      updateUrl({ activity: null }, { replace: true });
      render();
      $("#selectedGroupWorkspace")?.scrollIntoView({ block: "start", behavior: "smooth" });
    });
    drawer.append(fullEvidence);
    return drawer;
  }

  function radarDrawer() {
    const params = query();
    const kind = params.get("drawer");
    const groupId = params.get("drawer_group");
    const category = { migration: "MRZ", activation: "ACT", near_miss: "NM", mss: "MSS", stdev: "SD" }[kind];
    if (category) {
      const direction = params.get("drawer_direction") || "all";
      const candidates = { route: ["all", "BTD", "STR"], timeframe: ["any", "D", "W", "both"], depth: ["1", "2", "3", "4"] };
      const stdevFilters = Object.fromEntries(Object.entries(candidates).map(([key, values]) => {
        const value = params.get(`stdev_${key}`);
        return [key, values.includes(value) ? value : values[0]];
      }));
      return { type: "tracker", category, groupId, symbol: params.get("drawer_symbol"),
        direction: direction === "unchanged" ? "same_midpoint" : direction, stdevFilters };
    }
    if (kind === "unique" || (kind === "group" && groupId)) return {
      type: kind, groupId, route: params.get("drawer_route"), symbol: params.get("drawer_symbol"),
    };
    if (kind === "location-flow" && groupId) return { type: kind, groupId, transition: params.get("flow_transition") };
    if (kind === "breadth") return { type: kind, groupId, category: params.get("breadth_category") };
    if (kind === "coverage") return { type: kind };
    return null;
  }

  function flowSnapshot() {
    try {
      const at = query().get("flow_as_of");
      const drawer = radarDrawer();
      if (!at || drawer?.type !== "location-flow") return null;
      const saved = JSON.parse(globalObject.sessionStorage.getItem("edge.radar.location-flow"));
      const group = state.overview?.groups.find((item) => String(item.id) === drawer.groupId);
      return saved?.groupId === drawer.groupId && saved.window.as_of === at &&
        saved.period === state.scope.window && saved.updatedAt === group?.updated_at ? saved : null;
    } catch { return null; }
  }

  function drawerKey(drawer) {
    if (!drawer) return null;
    const params = query();
    return JSON.stringify([drawer.type, drawer.groupId, drawer.symbol, drawer.category, drawer.route,
      params.get("breadth_snapshot"), params.get("breadth_snapshot_at"), params.get("flow_as_of"),
      params.get("drawer_window")]);
  }

  function pinDrawer(breadth = state.radarBreadth) {
    const key = drawerKey(radarDrawer());
    const selected = query().get("drawer_window");
    const window = ui.periods.includes(selected) ? selected : state.radarWindow || state.scope.window;
    state.drawerSnapshot = key && {
      key, overview: state.overview, window,
      opportunities: state.radarOpportunities, breadth,
      flowSnapshot: flowSnapshot(),
    };
  }

  function pinnedBreadth() {
    const params = query();
    if (radarDrawer()?.type !== "breadth") return null;
    const asOf = params.get("breadth_snapshot_at");
    const checkpoint = params.get("breadth_snapshot");
    return asOf && checkpoint ? { as_of: asOf, checkpoint } : null;
  }

  async function restoreDrawer() {
    const key = drawerKey(radarDrawer());
    if (!key) { state.drawerSnapshot = null; return; }
    if (key === state.drawerSnapshot?.key) return;
    const pin = pinnedBreadth();
    pinDrawer(pin ? null : state.radarBreadth);
    if (!pin) return;
    const pinned = state.drawerSnapshot;
    const controller = new AbortController();
    const timer = globalObject.setTimeout(() => controller.abort(), 15_000);
    try {
      const params = new URLSearchParams(pin);
      const response = await globalObject.fetch(`/api/group-structure-breadth?${params}`, { cache: "no-store", signal: controller.signal });
      const breadth = response.ok ? await response.json() : null;
      if (breadth?.checkpoint === pin.checkpoint && Date.parse(breadth.as_of) === Date.parse(pin.as_of)) {
        pinned.breadth = breadth;
      }
    } catch { /* The historical drawer remains unavailable without a verified response. */ }
    finally { globalObject.clearTimeout(timer); }
    if (state.drawerSnapshot === pinned && key === drawerKey(radarDrawer())) render({ preserveContext: true });
  }

  function openRadarDrawer(drawer) {
    const category = { MRZ: "migration", ACT: "activation", NM: "near_miss", MSS: "mss", SD: "stdev" }[drawer.category];
    const breadth = drawer.type === "breadth" ? state.radarBreadth : null;
    const group = drawer.type === "location-flow"
      ? state.overview.groups.find((item) => String(item.id) === drawer.groupId) : null;
    const window = state.overview.window;
    if (group) {
      try { globalObject.sessionStorage.setItem("edge.radar.location-flow", JSON.stringify({
        groupId: drawer.groupId, updatedAt: group.updated_at, period: state.scope.window,
        window, flow: group.location_flow,
      })); } catch { /* optional storage */ }
    }
    updateUrl({ flow_as_of: group ? window.as_of : null, flow_transition: drawer.transition,
      drawer: category || drawer.type, drawer_window: state.radarWindow || state.scope.window, drawer_group: drawer.groupId, drawer_symbol: drawer.symbol, drawer_route: drawer.route,
      drawer_direction: drawer.direction, stdev_route: null, stdev_timeframe: null, stdev_depth: null,
      breadth_category: drawer.type === "breadth" ? drawer.category : null,
      breadth_snapshot: breadth?.checkpoint, breadth_snapshot_at: breadth?.as_of });
    pinDrawer();
    render();
  }

  function closeRadarDrawer() {
    const drawer = radarDrawer();
    if (!drawer) return;
    const scrollTop = globalObject.scrollY;
    const groupKey = drawer.groupId ? `:${drawer.groupId}` : "";
    const key = drawer.type === "coverage" ? drawer.type : `${drawer.type}${groupKey}${drawer.symbol ? `:${drawer.symbol}` : ""}:${drawer.transition || drawer.category || drawer.route}`;
    updateUrl({ drawer: null, drawer_window: null, drawer_group: null, drawer_symbol: null, drawer_route: null, drawer_direction: null,
      flow_as_of: null, flow_transition: null, breadth_category: null, breadth_snapshot: null, breadth_snapshot_at: null,
      stdev_route: null, stdev_timeframe: null, stdev_depth: null }, { replace: true });
    state.drawerSnapshot = null;
    render();
    const triggers = globalObject.document.querySelectorAll("[data-radar-trigger]");
    const directionKey = drawer.category === "MSS" && ["BUY", "SELL", "BUY_INV", "SELL_INV"].includes(drawer.direction)
      ? `${key}:${drawer.direction}` : key;
    (Array.from(triggers).find((control) => control.dataset.radarTrigger === directionKey)
      || Array.from(triggers).find((control) => control.dataset.radarTrigger === key))?.focus({ preventScroll: true });
    globalObject.scrollTo({ top: scrollTop, behavior: "instant" });
  }

  function renderNamedGroup(payload) {
    const workspace = node("section", "selected-group-workspace"); workspace.id = "selectedGroupWorkspace";
    const opportunity = node("section", "opportunity-intelligence"); opportunity.id = "groupOpportunityIntelligence"; opportunity.setAttribute("aria-label", `${payload.group.name} Opportunity Intelligence`); opportunity.append(node("div", "opportunity-loading", "Loading opportunity candidates…")); workspace.append(opportunity);

    return workspace;
  }

  function showTransitionSuccess(item, action) {
    const toast = node("aside", "transition-success-toast");
    const title = action === "PROMOTE" ? "Primary Hypothesis updated" : action === "RETAIN_PRIMARY" ? "Primary Hypothesis retained" : "Review deferred";
    const message = action === "PROMOTE"
      ? `${item.symbol} has been promoted to ${item.candidate_hypothesis}.`
      : action === "RETAIN_PRIMARY"
        ? `${item.symbol} remains ${item.previous_hypothesis}.`
        : `${item.symbol} remains Pending Review.`;
    const close = node("button", "", "×"); close.type = "button"; close.setAttribute("aria-label", "Dismiss confirmation"); close.addEventListener("click", () => toast.remove());
    toast.append(node("strong", "", `✓ ${title}`), node("p", "", message), close);
    globalObject.document.body.append(toast);
    globalObject.setTimeout(() => toast.remove(), 7000);
  }

  async function openTransitionReview(candidate, { syncUrl = true } = {}) {
    const transitionId = Number(candidate?.id || candidate);
    if (!Number.isInteger(transitionId) || transitionId < 1) return;
    if (syncUrl && new URLSearchParams(globalObject.location.search).get("transition") !== String(transitionId)) {
      updateUrl({ transition: transitionId });
    }
    $("#structuralTransitionDialog")?.remove();
    const loading = node("dialog", "structural-transition-dialog transition-review-loading", "Loading canonical transition evidence…"); loading.id = "structuralTransitionDialog"; globalObject.document.body.append(loading);
    loading.addEventListener("close", () => { updateUrl({ transition: null }, { replace: true }); loading.remove(); });
    loading.showModal();
    let response;
    try {
      response = await globalObject.fetch(`/api/structural-transitions/${transitionId}?window=${encodeURIComponent(state.scope.window)}`, { cache: "no-store" });
    } catch (_error) {
      response = null;
    }
    if (!response?.ok) {
      loading.replaceChildren(node("p", "transition-review-error", "Structural transition evidence is unavailable."));
      const dismiss = node("button", "quiet-button", "Close"); dismiss.type = "button"; dismiss.addEventListener("click", () => loading.close()); loading.append(dismiss);
      return;
    }
    const item = await response.json();
    loading.replaceChildren(); loading.classList.remove("transition-review-loading");
    const closePanel = () => loading.close();
    const header = node("header", "transition-review-header");
    const identity = node("div", ""); identity.append(node("h2", "", "Review Structural Transition"), node("p", "", "Review the opposite-route MRZ activation and decide whether to update the Primary Hypothesis."));
    const close = node("button", "transition-review-close", "×"); close.type = "button"; close.setAttribute("aria-label", "Close structural transition review"); close.addEventListener("click", closePanel); header.append(identity, close); loading.append(header);

    const summary = node("section", "transition-symbol-summary");
    const summaryHead = node("div", "transition-symbol-heading"); summaryHead.append(node("strong", "", item.symbol), node("span", `transition-review-status ${item.status.toLowerCase()}`, item.status === "PENDING" ? "Pending Review" : titleCase(item.status)));
    const comparison = node("div", "transition-hypothesis-comparison");
    const effectivePrimary = item.effective_primary_hypothesis || item.previous_hypothesis;
    const current = node("div", ""); current.append(node("span", "", "Current Primary Hypothesis"), node("b", `route ${effectivePrimary.toLowerCase()}`, effectivePrimary));
    const proposed = node("div", ""); proposed.append(node("span", "", "Proposed Hypothesis"), node("b", `route ${item.candidate_hypothesis.toLowerCase()}`, item.candidate_hypothesis));
    comparison.append(current, node("strong", "transition-arrow", "→"), proposed); summary.append(summaryHead, comparison); loading.append(summary);

    const evidenceSection = node("section", "transition-canonical-evidence"); evidenceSection.append(node("h3", "", "Canonical Evidence"));
    const movement = item.ipda_movement || {}; const movementLabel = movement.start?.label && movement.current?.label ? `${movement.start.label} → ${movement.current.label}` : "Unavailable for selected window";
    const previousStructure = item.previous_structure ? `${item.previous_structure.route} · ${item.previous_structure.lower}–${item.previous_structure.upper}` : "No prior-route MRZ available";
    const evidence = node("dl", "transition-review-evidence");
    [["Opposite MRZ Activated", `${item.candidate_hypothesis} · ${item.activation_event_key}`], ["Activation Time", exactTime(item.activation_event_time)], ["Previous Structure", previousStructure], ["New MRZ", `${item.core_mrz_lower}–${item.core_mrz_upper}`], [`IPDA Movement (${item.comparison_window})`, movementLabel], ["Observations", `${item.confirming_observation_count} confirming observations at activation`]].forEach(([label, value]) => evidence.append(node("dt", "", label), node("dd", "", value))); evidenceSection.append(evidence);
    const eventsHeader = node("div", "transition-events-heading"); eventsHeader.append(node("h4", "", "Recent MRZ Events (Canonical)")); const canonical = node("a", "", "View Full Evidence ↗"); canonical.href = item.canonical_evidence_ref; eventsHeader.append(canonical); evidenceSection.append(eventsHeader);
    const recent = node("ul", "transition-recent-events");
    (item.recent_mrz_events || []).forEach((event) => { const row = node("li", ""); row.append(node("span", `route-dot ${event.route.toLowerCase()}`, "●"), node("strong", "", `${event.route} ${titleCase(event.event_type)}`), node("time", "", exactTime(event.occurred_at)), node("em", "", event.relationship === "NEW_OPPOSITE_STRUCTURE" ? "New Opposite Structure" : event.relationship === "PREVIOUS_STRUCTURE" ? "Previous Structure" : "Canonical History")); recent.append(row); });
    if (!recent.children.length) recent.append(node("li", "opportunity-empty", "No recent MRZ event is available.")); evidenceSection.append(recent); loading.append(evidenceSection);

    if (item.status === "PENDING") {
      const decisionSection = node("section", "transition-decision-section"); decisionSection.append(node("h3", "", "Operator Decision"));
      const form = node("form", "transition-review-form"); form.addEventListener("submit", (event) => event.preventDefault());
      let selectedAction = "PROMOTE";
      const options = node("div", "transition-decision-options");
      const decisions = [
        ["PROMOTE", `Promote to ${item.candidate_hypothesis}`, `Update the Primary Hypothesis from ${item.previous_hypothesis} to ${item.candidate_hypothesis}.`],
        ["RETAIN_PRIMARY", `Retain ${item.previous_hypothesis}`, "Keep the current Primary Hypothesis unchanged."],
        ["DEFER", "Defer", "Keep as Pending Review for later."],
      ];
      const confirm = node("button", "primary-button", "Confirm Promotion"); confirm.type = "button";
      decisions.forEach(([value, label, description], index) => { const choice = node("label", "transition-decision-option"); const radio = node("input", ""); radio.type = "radio"; radio.name = "transitionDecision"; radio.value = value; radio.checked = index === 0; radio.addEventListener("change", () => { selectedAction = value; confirm.textContent = value === "PROMOTE" ? "Confirm Promotion" : value === "RETAIN_PRIMARY" ? "Confirm Retention" : "Defer Review"; }); const copy = node("span", ""); copy.append(node("strong", "", label), node("small", "", description)); choice.append(radio, copy); options.append(choice); });
      const operatorFields = node("details", "transition-review-record"); operatorFields.append(node("summary", "", "Review record"));
      const operator = node("input", ""); operator.type = "text"; operator.required = true; operator.maxLength = 120; operator.value = globalObject.localStorage?.getItem("edge2.operatorIdentity") || ""; operator.placeholder = "Operator identity"; operator.setAttribute("aria-label", "Operator identity");
      const note = node("textarea", ""); note.maxLength = 1000; note.placeholder = "Review note (optional)"; note.setAttribute("aria-label", "Review note"); operatorFields.append(operator, note);
      const error = node("p", "transition-review-error", ""); error.hidden = true;
      const footer = node("footer", "transition-review-footer"); const cancel = node("button", "quiet-button", "Cancel"); cancel.type = "button"; cancel.addEventListener("click", closePanel); footer.append(cancel, confirm);
      confirm.addEventListener("click", async () => {
        if (!operator.value.trim()) { operatorFields.open = true; error.textContent = "Operator identity is required."; error.hidden = false; operator.focus(); return; }
        footer.querySelectorAll("button").forEach((button) => { button.disabled = true; }); globalObject.localStorage?.setItem("edge2.operatorIdentity", operator.value.trim());
        const reviewResponse = await globalObject.fetch(`/api/structural-transitions/${item.id}/review`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action: selectedAction, expected_version: item.version, operator_identity: operator.value.trim(), note: note.value.trim() || null }) });
        if (!reviewResponse.ok) { const payload = await reviewResponse.json().catch(() => ({})); error.textContent = payload.detail === "stale_transition" || payload.detail === "primary_hypothesis_changed" ? "This decision is stale. Refresh and review the latest state." : "Unable to record this review."; error.hidden = false; footer.querySelectorAll("button").forEach((button) => { button.disabled = false; }); return; }
        loading.close(); showTransitionSuccess(item, selectedAction); await load();
      });
      form.append(options, operatorFields, error, footer); decisionSection.append(form); loading.append(decisionSection);
    }
  }

  function renderSymbolWorkspace(payload, symbol) {
    const workspace = node("section", "selected-symbol-workspace"); workspace.id = "selectedSymbolWorkspace";
    const opportunity = node("section", "opportunity-intelligence symbol-opportunity-intelligence"); opportunity.id = "symbolOpportunityIntelligence"; opportunity.setAttribute("aria-label", `${symbol} Opportunity Intelligence`); opportunity.append(node("div", "opportunity-loading", `Loading ${symbol} opportunity history…`));
    workspace.append(opportunity);
    return workspace;
  }

  function renderComparisonWorkspace(payload) {
    const workspace = node("section", "selected-symbol-workspace"); workspace.id = "opportunityComparisonWorkspace";
    const comparison = node("section", "opportunity-intelligence comparison-opportunity-intelligence"); comparison.id = "groupOpportunityComparison"; comparison.setAttribute("aria-label", `${payload.group.name} Opportunity Map Comparison`); comparison.append(node("div", "opportunity-loading", "Loading group opportunity comparison…"));
    workspace.append(comparison);
    return workspace;
  }

  function liveEvolutionMembers(detail) {
    const radar = globalObject.edgeGroupRadar;
    const group = { ...detail.group, membership_total: detail.group.member_count, members: detail.members };
    const members = radar.memberEvidence(state.overview, { savedGroups: state.groups,
      breadth: state.radarBreadth?.windows[state.radarWindow], opportunities: state.radarOpportunities }, group);
    if (!members) return null;
    const params = query();
    const filter = params.get("member_filter") || "all";
    const sort = params.get("member_sort");
    return radar.orderedMembers(members, filter, sort || "symbol");
  }

  function render({ preserveContext = false, preserveDrawer = false } = {}) {
    const previousWrapper = $("#groupEvidenceContent .radar-content");
    const previousDrawer = previousWrapper?.querySelector(".radar3-drawer-overlay");
    const key = drawerKey(radarDrawer());
    const existingDrawer = preserveDrawer && previousDrawer?.dataset.radarDrawerKey === key ? previousDrawer : null;
    const sameGroup = preserveContext && previousWrapper?.dataset.groupId === String(state.detail?.group?.id);
    const activityDrawer = sameGroup && previousWrapper.querySelector(".group-activity-drawer");
    const groupContent = sameGroup && previousWrapper.querySelector("#groupOpportunityIntelligence");
    const trackerDetail = query().has("tracker") && groupContent?.querySelector(".tracker-event-detail:not([hidden])");
    const flowInspector = query().has("flow") && groupContent?.querySelector(".group-flow-inspector:not([hidden])");
    const active = globalObject.document.activeElement;
    const scrollers = [".radar3-results-table", "#radarGroupMembers .radar3-table-wrap",
      ".group-structural-overview", ".tracker-event-detail"];
    const scrollLeft = preserveContext ? scrollers.map((selector) => previousWrapper?.querySelector(selector)?.scrollLeft) : [];
    const scroll = { top: globalObject.scrollY, left: globalObject.scrollX, behavior: "instant" };
    const wrapper = node("div", "radar-content");
    const main = node("div", "radar-content-main");
    const namedGroup = state.detail?.scope === "named_group";
    const selectedSymbol = namedGroup ? selectedOpportunitySymbol() : "";
    const comparison = namedGroup ? comparisonSelection() : { active: false };
    const view = comparison.active ? "comparison" : selectedSymbol ? "symbol" : namedGroup ? "group" : "overview";
    main.classList.add(`${view}-workspace-mode`);
    const summary = $("#groupRadarSummary");
    summary.hidden = view !== "overview";
    let drawer;
    if (view === "overview") {
      const window = state.radarWindow || state.scope.window;
      const pinned = state.drawerSnapshot?.key === drawerKey(radarDrawer()) ? state.drawerSnapshot : null;
      const radar = globalObject.edgeGroupRadar.render(state.overview, {
        groups: sortedOverviewGroups([...(state.overview?.groups || [])]),
        savedGroups: state.groups,
        window,
        opportunities: state.radarOpportunities,
        breadth: state.radarBreadth?.windows[window],
        breadthAsOf: state.radarBreadth?.as_of,
        separateBreadthAsOf: !liveScope() && Date.parse(state.radarBreadth?.as_of) !== Date.parse(state.overview?.window?.as_of),
        pinnedCheckpoint: query().has("checkpoint") && query().get("checkpoint") !== "latest",
        filter: query().get("radar_filter"),
        search: query().get("radar_search"),
        onSearch: (value) => updateUrl({ radar_search: value.trim() ? value : null }, { replace: true }),
        drawer: radarDrawer(),
        flowSnapshot: flowSnapshot(),
        existingDrawer,
        keepSearch: preserveContext && globalObject.document.activeElement === $("#groupRadarSearch"),
        preserveFilter: Boolean(liveScope()),
        keepExpanded: preserveContext && Boolean(previousWrapper?.querySelector("#radarGroupMembers")),
        drawerOverview: pinned?.overview,
        drawerEvidence: pinned ? {
          breadth: pinned.breadth?.windows[pinned.window], breadthAsOf: pinned.breadth?.as_of,
          opportunities: pinned.opportunities, window: pinned.window, flowSnapshot: pinned.flowSnapshot,
          historicalBreadth: Boolean(pinnedBreadth()),
        } : null,
        onFlowTransition: (transition) => {
          updateUrl({ flow_transition: transition }, { replace: true });
          render();
          Array.from(globalObject.document.querySelectorAll("[data-flow-transition]"))
            .find((item) => item.dataset.flowTransition === transition)?.focus({ preventScroll: true });
        },
        expandedGroup: query().get("expand"),
        memberFilter: query().get("member_filter"),
        memberSort: query().get("member_sort"),
        onMemberFilter: (value, control) => updateMemberControl("member_filter", value, control),
        onMemberSort: (value, control) => updateMemberControl("member_sort", value, control),
        onEditGroup: (id) => openEditor(state.groups.find((group) => String(group.id) === String(id))),
        onRetry: load,
        onGroup: openGroup,
        onDrawer: openRadarDrawer,
        onCloseDrawer: closeRadarDrawer,
        onStdevFilter: (key, value) => updateUrl({ [`stdev_${key}`]: value }, { replace: true }),
        onDirection: (direction) => {
          updateUrl({ drawer_direction: direction }, { replace: true });
          render();
          $("#groupRadarDrawer .radar3-directions [aria-pressed=true]")?.focus({ preventScroll: true });
        },
        onFilter: (filter) => {
          const trigger = globalObject.document.activeElement?.dataset.radarTrigger;
          updateUrl({ radar_filter: filter === "all" ? null : filter });
          render();
          if (trigger) Array.from(globalObject.document.querySelectorAll("[data-radar-trigger]"))
            .find((control) => control.dataset.radarTrigger === trigger)?.focus({ preventScroll: true });
        },
      });
      main.append(radar.main);
      drawer = radar.drawer;
    }
    else if (view === "group") main.append(renderNamedGroup(state.detail));
    else if (view === "symbol") main.append(renderSymbolWorkspace(state.detail, selectedSymbol));
    else main.append(renderComparisonWorkspace(state.detail));
    wrapper.append(main);
    if (namedGroup && view === "group") wrapper.dataset.groupId = String(state.detail.group.id);
    if (state.activityDrawerOpen && namedGroup && view === "group") {
      wrapper.classList.add("activity-open");
      if (!activityDrawer) wrapper.append(renderActivityDrawer(state.detail));
    }
    if (drawer && !existingDrawer) {
      drawer.dataset.radarDrawerKey = key;
      wrapper.append(drawer);
    }
    const route = $(".group-evidence-route");
    route.classList.toggle("radar3-active", view === "overview");
    route.classList.toggle("radar3-drawer-open", Boolean(drawer));
    if (existingDrawer || (activityDrawer && state.activityDrawerOpen)) previousWrapper.firstElementChild.replaceWith(main);
    else {
      $("#groupEvidenceContent").replaceChildren(wrapper);
      if (drawer) $("#groupRadarDrawer").focus({ preventScroll: true });
    }
    if (namedGroup && globalObject.edgeOpportunityMap) {
      const groupSummary = (state.opportunity?.groups || []).find((item) => String(item.id) === String(state.detail.group.id));
      if (view === "group") {
        const target = $("#groupOpportunityIntelligence");
        if (target) {
          const latestEvidence = {};
          (state.detail.activity?.records || []).forEach((item) => { if (!latestEvidence[item.symbol]) latestEvidence[item.symbol] = item; });
          globalObject.edgeOpportunityMap.renderGroup(target, { groups: groupSummary ? [groupSummary] : [] }, {
            onSelectSymbol: openOpportunitySymbol,
            onCompare: openComparison,
            members: state.detail.group.members,
            groupEvolution: state.detail,
            breadth: state.radarBreadth?.windows[state.radarWindow]?.groups[String(state.detail.group.id)],
            breadthMembers: state.radarBreadth?.windows[state.radarWindow]?.members,
            opportunities: state.radarOpportunities,
            trackerDetail, flowInspector,
            membersView: state.radarWindow ? liveEvolutionMembers(state.detail) : null,
            primaryHypotheses: state.detail.structural_transitions?.primary_hypotheses || {},
            latestEvidence,
            onOpenTransition: openTransitionReview,
            onRefresh: load,
          });
        }
        else if (target) target.replaceChildren(node("section", "panel opportunity-empty", "No canonical opportunity context is available for this group."));
      } else if (view === "symbol") {
        const target = $("#symbolOpportunityIntelligence");
        const backToGroup = () => { updateUrl({ symbol: null }); render(); globalObject.scrollTo({ top: 0, behavior: "smooth" }); };
        const backToGroups = () => { updateUrl({ group: "all", symbol: null }); state.detail = null; render(); globalObject.scrollTo({ top: 0, behavior: "smooth" }); };
        globalObject.edgeOpportunityMap.renderSymbol(target, selectedSymbol, {
          groupId: state.detail.group.id,
          groupName: state.detail.group.name,
          window: state.scope.window,
          returnUrl: `${globalObject.location.pathname}${globalObject.location.search}`,
          onBackToGroup: backToGroup,
          onBackToGroups: backToGroups,
        }).catch((error) => target.replaceChildren(node("section", "panel opportunity-error", error.message)));
      } else if (view === "comparison" && globalObject.edgeOpportunityComparison) {
        const target = $("#groupOpportunityComparison");
        const backToGroup = () => { updateUrl({ compare: null, symbol_a: null, symbol_b: null }); render(); globalObject.scrollTo({ top: 0, behavior: "smooth" }); };
        globalObject.edgeOpportunityComparison.renderComparison(target, {
          groupId: state.detail.group.id,
          groupName: state.detail.group.name,
          window: state.scope.window,
          returnUrl: `${globalObject.location.pathname}${globalObject.location.search}`,
          members: state.detail.group.members,
          symbolA: comparison.symbolA,
          symbolB: comparison.symbolB,
          onBack: backToGroup,
          onSelectionChange: (symbolA, symbolB) => updateUrl({ symbol_a: symbolA, symbol_b: symbolB }, { replace: true }),
        });
      }
    }
    const toolbar = $(".radar-toolbar"); if (toolbar) toolbar.hidden = view !== "overview";
    ui.pageHeader($("#groupEvidenceTitle"), $("#groupEvidenceScope"),
      view === "comparison" ? "Opportunity Comparison" : view === "symbol" ? "Opportunity Intelligence" : view === "group" ? "Group Evolution" : "Opportunity Discovery",
      view === "comparison" ? "Shared chronology · Independent price scales" : view === "symbol" ? "Time – Price · Structural Context · Migration Evidence" : view === "group" ? "Location Flow · Structure Health · Structural Developments" : "");
    $("#groupRadarBreadcrumb").textContent = view === "overview" ? "EDGE Intel / Group Radar" : "GROUP RADAR";
    $("#groupEvidenceEdit").hidden = true; $("#groupEvidenceBack").hidden = view !== "group";
    globalObject.document.querySelectorAll(".group-evolution-header-control").forEach((item) => item.remove());
    if (view === "group") {
      const picker = node("label", "group-evolution-header-control group-evolution-picker", "Group");
      const select = node("select", "");
      (state.groups || []).forEach((group) => {
        const option = node("option", "", `${group.name} (${group.members?.length || group.member_count || 0})`);
        option.value = String(group.id); option.selected = String(group.id) === String(state.detail.group.id); select.append(option);
      });
      select.addEventListener("change", () => { updateUrl({ group: select.value, symbol: null }); state.detail = null; load(); });
      picker.append(select);
      const evidence = node("a", "group-evolution-header-control group-evolution-canonical-link", "Canonical Evidence");
      evidence.href = ui.updatePath("/mrz/events", { group: state.detail.group.id, return: ui.currentPath() });
      const actions = $(".radar-header-actions"); actions?.prepend(picker); actions?.append(evidence);
    }
    ui.segmented($(".radar-header-actions .location-window-selector"), "[data-group-window]", (button) => button.dataset.groupWindow === state.scope.window);
    $("#groupEvidenceSort").value = state.sort;
    const live = $("#groupEvidenceLive"); live.className = "group-evidence-live"; live.setAttribute("role", "status"); live.hidden = view !== "overview"; live.textContent = state.detail?.status === "partial" || state.overview?.status === "partial" ? "Group data loaded with one or more unavailable dimensions." : "Group data loaded.";
    if (preserveContext) {
      if (active && !active.isConnected) {
        const control = active.id ? globalObject.document.getElementById(active.id)
          : Array.from(globalObject.document.querySelectorAll("[data-radar-trigger]"))
            .find((item) => active.dataset.radarTrigger && active.dataset.radarTrigger === item.dataset.radarTrigger);
        control?.focus({ preventScroll: true });
      }
      scrollers.forEach((selector, index) => {
        const scroller = main.querySelector(selector);
        if (scroller && scrollLeft[index]) scroller.scrollLeft = scrollLeft[index];
      });
      globalObject.scrollTo(scroll);
    }
    updateManageMenuState();
    showFreshness();
  }

  async function loadGroups(fetchOptions) {
    const response = await globalObject.fetch("/api/groups", fetchOptions);
    if (!response.ok) throw new Error("Saved group membership unavailable.");
    const { groups } = await response.json();
    if (!Array.isArray(groups)) throw new Error("Saved group membership unavailable.");
    return groups;
  }

  async function loadRadarOpportunities(overview, savedGroups, window, fetchOptions) {
    const checkpoint = query().get("checkpoint");
    if (!checkpoint || checkpoint === "latest") {
      const params = new URLSearchParams({ window, activity_as_of: overview.window.as_of });
      try {
        const response = await globalObject.fetch(`/api/group-mss-intelligence?${params}`, fetchOptions);
        if (!response.ok) return null;
        const readout = await response.json();
        const groups = new Map(readout.groups.map((group) => [String(group.group_id), group]));
        if (readout.window !== window || Date.parse(readout.activity_as_of) !== Date.parse(overview.window.as_of)
          || groups.size !== overview.groups.length || groups.size !== savedGroups.length
          || savedGroups.some((group) => {
            const linked = groups.get(String(group.id));
            return linked?.member_count !== group.members?.length || linked?.name !== group.name;
          })) return null;
        return globalObject.edgeGroupRadar.unifiedReadout(readout, savedGroups);
      } catch (error) {
        if (error.name === "AbortError") throw error;
        return null;
      }
    }
    const params = new URLSearchParams({ tracker_window: window });
    if (overview.window?.as_of) params.set("tracker_as_of", overview.window.as_of);
    if (checkpoint) params.set("checkpoint", checkpoint);
    try {
      const response = await globalObject.fetch(`/api/group-opportunities?${params}`, fetchOptions);
      if (!response.ok) return null;
      const readout = await response.json();
      const groups = new Map(readout.groups.map((group) => [String(group.group_id), group]));
      if (groups.size !== overview.groups.length
        || overview.groups.some((group) => {
          const linked = groups.get(String(group.id));
          return linked?.member_count !== group.membership_total
            || linked.membership_updated_at !== group.updated_at;
        })
        || readout.tracker?.window !== window
        || Date.parse(readout.tracker.as_of) !== Date.parse(overview.window.as_of)
        || (checkpoint && checkpoint !== "latest" && checkpoint !== readout.checkpoint)) return null;
      return readout;
    } catch (error) {
      if (error.name === "AbortError") throw error;
      return null;
    }
  }

  async function loadRadarBreadth(overview, fetchOptions) {
    const queryParams = query();
    const hasBreadthDrawer = queryParams.get("drawer") === "breadth";
    const checkpoint = (hasBreadthDrawer && queryParams.get("breadth_snapshot")) || queryParams.get("checkpoint");
    const cutoff = (hasBreadthDrawer && queryParams.get("breadth_snapshot_at")) || queryParams.get("breadth_as_of") || overview.window.as_of;
    const matches = (data) => {
      const groups = data?.windows?.["24H"]?.groups;
      return groups && Object.keys(groups).length === overview.groups.length
        && overview.groups.every((group) => {
          const linked = groups[String(group.id)];
          return linked?.member_count === group.membership_total && linked.membership_updated_at === group.updated_at;
        })
        && (!checkpoint || checkpoint === "latest" || checkpoint === data.checkpoint)
        && Date.parse(cutoff) === Date.parse(data.as_of) &&
        (cutoff.match(/\.(\d{1,6})/)?.[1] || "").padEnd(6, "0") ===
        (data.as_of.match(/\.(\d{1,6})/)?.[1] || "").padEnd(6, "0");
    };
    if (matches(state.radarBreadth)) return state.radarBreadth;
    try {
      const params = new URLSearchParams({ as_of: cutoff });
      if (checkpoint) params.set("checkpoint", checkpoint);
      const response = await globalObject.fetch(`/api/group-structure-breadth?${params}`, fetchOptions);
      const data = response.ok ? await response.json() : null;
      return matches(data) ? data : null;
    } catch (error) {
      if (error.name === "AbortError") throw error;
      return null;
    }
  }

  function liveScope() {
    const checkpoint = query().get("checkpoint");
    return state.scope.groupId === "all" && (!checkpoint || checkpoint === "latest") ? state.scope.window : null;
  }

  function evolutionScope() {
    const params = query();
    return state.scope.groupId !== "all" && !params.has("checkpoint") && !params.has("as_known_at")
      && !selectedOpportunitySymbol() && !comparisonSelection().active
      ? `${state.scope.groupId}:${state.scope.window}` : null;
  }

  function refreshScope() {
    return liveScope() || evolutionScope();
  }

  function showFreshness(settled = false) {
    globalObject.clearTimeout(state.staleTimer);
    if (!refreshScope()) {
      globalObject.edgeMrzShell?.setIntelligenceHealth(null);
      return;
    }
    const { presentation, detailLines } = globalObject.edgeRadarRefresh;
    const retained = state.radarWindow && state.radarWindow !== state.scope.window ? ` · Showing ${state.radarWindow}` : "";
    const status = presentation({ snapshot: state.freshness, refreshing: state.refreshing,
      failed: state.refreshFailed, offline: globalObject.navigator.onLine === false, retained });
    globalObject.edgeMrzShell?.setIntelligenceHealth(status, detailLines(state.freshness, exactTime), settled);
    if (status.remaining > 0) state.staleTimer = globalObject.setTimeout(showFreshness, status.remaining);
  }

  async function refreshRadar(key, signal, isCurrent) {
    const groupId = key.includes(":") ? key.split(":")[0] : null;
    const window = state.scope.window;
    const started = Date.now();
    state.refreshing = true;
    if (!state.freshness && !state.overview) setLoading();
    showFreshness();
    try {
      const params = new URLSearchParams({ window });
      if (groupId) params.set("group_id", groupId);
      const response = await globalObject.fetch(`/api/group-radar?${params}`, { cache: "no-store", signal });
      if (!response.ok) throw new Error("Group Radar intelligence is temporarily unavailable.");
      const { overview, groups, opportunities, breadth, freshness } = await response.json();
      if (!isCurrent() || signal.aborted) return;
      const evaluated = Date.parse(freshness?.evaluated_at);
      const served = Date.parse(freshness?.served_at);
      if ((groupId && (overview?.scope !== "named_group" || String(overview?.group?.id) !== groupId)) || overview?.window?.key !== window || !Array.isArray(groups) || !Number.isFinite(evaluated)
        || !Number.isFinite(served) || Date.parse(overview.window.as_of) !== evaluated
        || !freshness.cel
        || (freshness.cel.checkpoint && (opportunities?.source_checkpoint !== freshness.cel.checkpoint
          || breadth?.checkpoint !== freshness.cel.checkpoint
          || Date.parse(opportunities.activity_as_of) !== evaluated || Date.parse(breadth.as_of) !== evaluated))
        || (state.freshness && evaluated < Date.parse(state.freshness.evaluated_at))) {
        throw new Error("Group Radar did not receive a consistent current evaluation.");
      }
      const first = !state.freshness;
      const receivedAt = Date.now();
      const radarOpportunities = opportunities ? globalObject.edgeGroupRadar.unifiedReadout(opportunities, groups) : null;
      Object.assign(state, {
        groups, overview: { ...overview, radar_mss: radarOpportunities?.tracker || null }, detail: groupId ? overview : null,
        opportunity: null, radarOpportunities, radarBreadth: breadth, radarWindow: window,
        refreshFailed: false,
        freshness: { ...freshness, receivedAt, ageAtReceipt: Math.max(0, served - evaluated, receivedAt - started) },
      });
      if (!groupId) void restoreDrawer();
      render({ preserveContext: !first, preserveDrawer: !first });
      if (first) {
        ui.restoreScroll();
        const transition = Number(query().get("transition"));
        if (groupId && transition > 0 && !$("#structuralTransitionDialog")) {
          void openTransitionReview(transition, { syncUrl: false });
        }
      }
    } catch (error) {
      if (!isCurrent()) return;
      state.refreshFailed = true;
      if (!state.freshness) setError(error.name === "AbortError" ? "Group Radar request timed out." : error.message);
    } finally {
      if (isCurrent()) {
        state.refreshing = false;
        showFreshness(true);
      }
    }
  }

  function load(options = {}) {
    if (refreshScope()) {
      const group = state.scope.groupId;
      if (group !== state.refreshGroup) {
        state.refreshGroup = group;
        state.refreshFailed = false;
        state.freshness = null;
        state.radarWindow = null;
        state.overview = null;
        state.drawerSnapshot = null;
      }
      state.controller?.abort();
      ++state.requestId;
      ui.segmented($(".radar-header-actions .location-window-selector"), "[data-group-window]",
        (button) => button.dataset.groupWindow === state.scope.window);
      if (!state.freshness && globalObject.navigator.onLine === false) setError("Connect to refresh Group Radar.");
      showFreshness();
      return state.refresh.request(options);
    }
    state.refresh.invalidate();
    state.refreshGroup = null;
    state.refreshing = false;
    state.refreshFailed = false;
    state.freshness = null;
    state.radarWindow = null;
    state.drawerSnapshot = null;
    showFreshness();
    return loadLegacy();
  }

  async function loadLegacy() {
    state.controller?.abort(); const controller = new AbortController(); state.controller = controller; const requestId = ++state.requestId; const scope = { ...state.scope }; setLoading();
    try {
      const fetchOptions = { cache: "no-store", signal: controller.signal };
      const trackerParams = new URLSearchParams({ window: scope.window });
      if (scope.groupId === "all" && query().has("checkpoint")) trackerParams.set("checkpoint", query().get("checkpoint"));
      const requests = [globalObject.fetch(`/api/group-evidence?${trackerParams}`, fetchOptions), loadGroups(fetchOptions)];
      if (scope.groupId !== "all") requests.push(globalObject.fetch("/api/opportunities", fetchOptions),
        globalObject.fetch(`/api/group-evidence/${encodeURIComponent(scope.groupId)}?window=${encodeURIComponent(scope.window)}`, fetchOptions));
      const results = await Promise.all(requests); if (requestId !== state.requestId || scope.window !== state.scope.window || scope.groupId !== state.scope.groupId) return;
      const overviewResponse = results[0]; if (!overviewResponse.ok) throw new Error("Group data service unavailable.");
      const overview = await overviewResponse.json();
      const [radarOpportunities, radarBreadth] = scope.groupId === "all"
        ? await Promise.all([loadRadarOpportunities(overview, results[1], scope.window, fetchOptions),
          loadRadarBreadth(overview, fetchOptions)]) : [null, null];
      if (requestId !== state.requestId || controller.signal.aborted) return;
      state.groups = results[1];
      state.overview = { ...overview, radar_mss: radarOpportunities?.tracker || null };
      state.radarOpportunities = radarOpportunities;
      state.radarBreadth = radarBreadth;
      const opportunityResponse = results[2];
      if (opportunityResponse && !opportunityResponse.ok) throw new Error("Opportunity Intelligence unavailable.");
      state.opportunity = opportunityResponse ? await opportunityResponse.json() : null;
      if (scope.groupId !== "all") { const detailResponse = results[3]; if (detailResponse.status === 404) { updateUrl({ group: "all" }, { replace: true }); state.detail = null; } else if (!detailResponse.ok) throw new Error("Selected group data unavailable."); else state.detail = await detailResponse.json(); } else state.detail = null;
      state.lastSuccessful.set(`${scope.groupId}:${scope.window}`, { groups: state.groups, overview: state.overview, detail: state.detail, opportunity: state.opportunity, radarOpportunities, radarBreadth }); render();
      ui.restoreScroll();
      const requestedTransition = Number(new URLSearchParams(globalObject.location.search).get("transition"));
      if (Number.isInteger(requestedTransition) && requestedTransition > 0 && !$("#structuralTransitionDialog")) {
        await openTransitionReview(requestedTransition, { syncUrl: false });
      }
    } catch (error) {
      if (error.name === "AbortError" || requestId !== state.requestId) return;
      const previous = state.lastSuccessful.get(`${scope.groupId}:${scope.window}`);
      if (previous) {
        state.groups = previous.groups;
        state.overview = previous.overview;
        state.detail = previous.detail;
        state.opportunity = previous.opportunity;
        state.radarOpportunities = previous.radarOpportunities;
        state.radarBreadth = previous.radarBreadth;
        render();
        $("#groupEvidenceLive").textContent = "Showing the last successfully loaded snapshot.";
        $("#groupEvidenceLive").classList.add("error");
      } else setError(error.message || "Group data service unavailable.");
    }
  }

  function closeMenu() { $("#groupEvidenceManageMenu").hidden = true; $("#groupEvidenceManage").setAttribute("aria-expanded", "false"); }

  function updateManageMenuState() {
    const groupSelected = Boolean(selectedGroup()); ["edit", "duplicate", "delete"].forEach((action) => { const button = $(`[data-manage-action="${action}"]`); if (button) button.disabled = !groupSelected; });
  }

  async function ensureSymbols() {
    if (state.allSymbols.length) return state.allSymbols; const response = await globalObject.fetch("/api/symbols", { cache: "no-store" }); if (!response.ok) throw new Error("Canonical symbols unavailable."); state.allSymbols = (await response.json()).symbols || []; return state.allSymbols;
  }

  function renderEditorMembers() {
    const chips = $("#groupEvidenceSelectedChips"); chips.replaceChildren(); [...state.editorMembers].sort().forEach((symbol) => { const chip = node("button", "member-chip", `${symbol} ×`); chip.type = "button"; chip.setAttribute("aria-label", `Remove ${symbol}`); chip.addEventListener("click", () => { state.editorMembers.delete(symbol); renderEditorMembers(); renderSymbolChoices(); }); chips.append(chip); }); $("#groupEvidenceChoicesStatus").textContent = `${state.editorMembers.size} member${state.editorMembers.size === 1 ? "" : "s"} selected`;
  }

  function renderSymbolChoices() {
    const query = $("#groupEvidenceSymbolSearch").value.trim().toLowerCase(); const results = $("#groupEvidenceSymbolChoices"); results.replaceChildren(); const matches = state.allSymbols.filter((item) => !state.editorMembers.has(item.symbol) && (!query || item.symbol.toLowerCase().includes(query))).slice(0, 20); matches.forEach((item) => { const button = node("button", "symbol-result", item.symbol); button.type = "button"; button.addEventListener("click", () => { state.editorMembers.add(item.symbol); $("#groupEvidenceSymbolSearch").value = ""; renderEditorMembers(); renderSymbolChoices(); }); results.append(button); }); if (!matches.length) results.append(node("p", "evidence-empty", query ? "No matching canonical symbols." : "All matching symbols are selected."));
  }

  async function openEditor(group = null) {
    closeMenu(); if ($("#groupEvidenceManageDialog").open) $("#groupEvidenceManageDialog").close(); state.editingGroup = group; state.editorMembers = new Set(group?.members || []); $("#groupEvidenceDialogTitle").textContent = group ? `Edit ${group.name}` : "Create Group"; $("#groupEvidenceName").value = group?.name || ""; $("#groupEvidenceDelete").hidden = !group || query().get("expand") === String(group.id); $("#groupEvidenceSave").textContent = group ? "Save Changes" : "Create Group"; $("#groupEvidenceFormError").hidden = true; $("#groupEvidenceSymbolSearch").value = ""; $("#groupEvidenceDialog").showModal();
    try { await ensureSymbols(); renderEditorMembers(); renderSymbolChoices(); } catch (error) { $("#groupEvidenceChoicesStatus").textContent = error.message; }
  }

  async function groupSaveError(response) {
    const { detail } = (await response.json().catch(() => null)) || {};
    if (response.status === 404) return "This group no longer exists. Cancel and refresh the saved groups.";
    if (response.status === 401) return "Your session has expired. Sign in again before retrying.";
    if (response.status === 403) return "Your account does not have permission to save this group.";
    if (Array.isArray(detail)) {
      const fields = new Set(detail.map((issue) => issue.loc?.[1]));
      if (fields.has("name")) return "Enter a valid group name of up to 80 characters.";
      if (fields.has("members")) return "Choose between 1 and 100 valid symbols.";
      return "The save request was rejected. Reopen Edit Group to refresh its details.";
    }
    if (typeof detail === "string" && detail.trim()) return detail;
    return "The server did not confirm the save. Retry, or check the saved group before closing this draft.";
  }

  async function saveGroup(event) {
    event.preventDefault();
    if (event.submitter?.value === "cancel") { $("#groupEvidenceDialog").close(); return; }
    const error = $("#groupEvidenceFormError");
    const save = $("#groupEvidenceSave");
    const editing = state.editingGroup;
    const payload = { name: $("#groupEvidenceName").value.trim(), members: [...state.editorMembers] };
    if (!payload.name || !payload.members.length) {
      error.textContent = "Add a group name and at least one member.";
      error.hidden = false;
      return;
    }
    if (save.disabled) return;
    save.disabled = true;
    error.hidden = true;
    try {
      const headers = { "Content-Type": "application/json" };
      if (editing?.updated_at) headers["Group-Revision"] = editing.updated_at;
      const url = editing ? `/api/groups/${editing.id}` : "/api/groups";
      let response;
      try {
        response = await globalObject.fetch(url, {
          method: editing ? "PUT" : "POST", headers, body: JSON.stringify(payload),
        });
      } catch {
        throw new Error("The connection was interrupted. Check your connection and retry the save.");
      }
      if (!response.ok) throw new Error(await groupSaveError(response));
      const saved = await response.json();
      $("#groupEvidenceDialog").close();
      ui.saveScroll();
      if (state.scope.groupId === "all" && !editing) {
        updateUrl({ expand: saved.id, member_filter: null, member_sort: null }, { replace: true });
      }
      await load({ force: true });
    } finally {
      save.disabled = false;
    }
  }

  async function deleteGroup(group = state.editingGroup || selectedGroup()) {
    if (!group) return; if (!globalObject.confirm(`Delete “${group.name}”? Canonical MRZ, Near Miss and event evidence will not be changed.`)) return; const response = await globalObject.fetch(`/api/groups/${group.id}`, { method: "DELETE" }); if (!response.ok) throw new Error("Unable to delete group."); if ($("#groupEvidenceDialog").open) $("#groupEvidenceDialog").close(); if ($("#groupEvidenceManageDialog").open) $("#groupEvidenceManageDialog").close(); updateUrl({ group: "all", ...(query().get("expand") === String(group.id) ? { expand: null, member_filter: null, member_sort: null } : {}) }); state.detail = null; await load({ force: true });
  }

  async function duplicateGroup(group = selectedGroup()) {
    if (!group) return; const names = new Set(state.groups.map((item) => item.name.toLowerCase())); let name = `${group.name} Copy`; let index = 2; while (names.has(name.toLowerCase())) { name = `${group.name} Copy ${index}`; index += 1; } const response = await globalObject.fetch("/api/groups", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name, members: group.members }) }); if (!response.ok) throw new Error("Unable to duplicate group."); const saved = await response.json(); updateUrl({ group: "all", expand: saved.id, member_filter: null, member_sort: null }); state.detail = null; await load({ force: true });
  }

  function renderManageList() {
    const list = $("#groupEvidenceManageList"); list.replaceChildren(); state.groups.forEach((group) => { const row = node("article", "manage-group-row"); const identity = node("div", ""); identity.append(node("strong", "", group.name), node("span", "", `${group.members.length} members`)); const actions = node("div", "manage-group-actions"); const edit = node("button", "quiet-button", "Edit"); edit.type = "button"; edit.addEventListener("click", () => openEditor(group)); const remove = node("button", "danger-button", "Delete"); remove.type = "button"; remove.addEventListener("click", () => deleteGroup(group).catch((error) => setError(error.message))); actions.append(edit, remove); row.append(identity, actions); list.append(row); }); if (!state.groups.length) list.append(node("p", "evidence-empty", "No saved groups."));
  }

  function openManageAll() { closeMenu(); renderManageList(); $("#groupEvidenceManageDialog").showModal(); }

  function syncAlertBadge() {
    const source = $("#notificationUnreadBadge"); const target = $("#radarUnreadBadge"); if (!source || !target) return; target.textContent = source.textContent; target.hidden = source.hidden;
  }

  function bindEvents() {
    ui.segmented($(".radar-header-actions .location-window-selector"), "[data-group-window]",
      (button) => button.dataset.groupWindow === state.scope.window, (button) => {
        if (button.dataset.groupWindow === state.scope.window) return;
        const window = button.dataset.groupWindow;
        updateUrl(refreshScope() ? { window } : { window, drawer_group: null, drawer: null, drawer_symbol: null, drawer_route: null,
          drawer_direction: null, flow_as_of: null, flow_transition: null, breadth_category: null, breadth_snapshot: null, breadth_snapshot_at: null });
        ui.saveScroll();
        load();
      });
    $("#groupEvidenceSort").addEventListener("change", (event) => {
      state.sort = event.target.value;
      updateUrl({ sort: state.sort }, { replace: true });
      render();
    });
    $("#groupEvidenceNew").addEventListener("click", () => openEditor()); $("#groupEvidenceEdit").addEventListener("click", () => openEditor(selectedGroup()));
    $("#groupEvidenceBack").addEventListener("click", () => {
      const returnPath = ui.relativePath(query().get("radar"));
      const radar = returnPath && new URL(returnPath, globalObject.location.origin);
      const href = radar?.pathname === "/mrz/watchlists" && !radar.searchParams.has("symbol")
        && ["all", null].includes(radar.searchParams.get("group"))
        ? returnPath : ui.updatePath("/mrz/watchlists", { group: "all", window: state.scope.window, sort: state.sort });
      ui.saveScroll();
      globalObject.location.assign(href);
    });
    $("#groupEvidenceManage").addEventListener("click", () => { const menu = $("#groupEvidenceManageMenu"); menu.hidden = !menu.hidden; $("#groupEvidenceManage").setAttribute("aria-expanded", String(!menu.hidden)); });
    $("#groupEvidenceManageMenu").addEventListener("click", (event) => { const action = event.target.closest("[data-manage-action]")?.dataset.manageAction; if (!action) return; if (action === "edit") openEditor(selectedGroup()); else if (action === "duplicate") duplicateGroup().catch((error) => setError(error.message)); else if (action === "delete") deleteGroup().catch((error) => setError(error.message)); else if (action === "all") openManageAll(); });
    globalObject.document.addEventListener("click", (event) => { if (!event.target.closest(".manage-menu-wrap")) closeMenu(); });
    $("#groupEvidenceForm").addEventListener("submit", (event) => saveGroup(event).catch((error) => { $("#groupEvidenceFormError").textContent = error.message; $("#groupEvidenceFormError").hidden = false; })); $("#groupEvidenceDelete").addEventListener("click", () => deleteGroup().catch((error) => setError(error.message))); $("#groupEvidenceSymbolSearch").addEventListener("input", renderSymbolChoices);
    $("#groupEvidenceDialogClose").addEventListener("click", () => $("#groupEvidenceDialog").close()); $("#groupEvidenceCancel").addEventListener("click", () => $("#groupEvidenceDialog").close());
    $("#groupEvidenceManageClose").addEventListener("click", () => $("#groupEvidenceManageDialog").close()); $("#groupEvidenceManageDone").addEventListener("click", () => $("#groupEvidenceManageDialog").close()); $("#groupEvidenceManageNew").addEventListener("click", () => openEditor());
    globalObject.addEventListener("popstate", () => {
      state.scope = derive.parseGroupEvidenceState(globalObject.location.search);
      state.sort = query().get("sort") === "name" ? "name" : "recent";
      state.activityDrawerOpen = query().get("activity") === "open";
      if (liveScope() && state.freshness) {
        void restoreDrawer();
        render({ preserveContext: true, preserveDrawer: true });
      }
      load();
    });
    const badge = $("#notificationUnreadBadge"); if (badge) new MutationObserver(syncAlertBadge).observe(badge, { childList: true, attributes: true, subtree: true }); syncAlertBadge();
  }

  function mount() {
    if (!globalObject.document?.querySelector('[data-route-panel="watchlists"]')) return Promise.resolve();
    if (state.mounted) return Promise.resolve();
    state.mounted = true;
    const params = query();
    if (state.scope.groupId !== "all" && [...params.keys()].every((key) => ["group", "window", "sort"].includes(key))) {
      updateUrl({ group: "all", expand: state.scope.groupId }, { replace: true });
    }
    bindEvents();
    state.refresh = globalObject.edgeRadarRefresh.create({ browser: globalObject, scope: refreshScope,
      refresh: refreshRadar, changed: showFreshness });
    return load();
  }

  globalObject.edgeGroupEvidence = { mount };
})(window);
