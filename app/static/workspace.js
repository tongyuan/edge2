(function initializeMrzWorkspace(globalObject) {
  "use strict";

  const derive = globalObject.edgeWorkspaceDerivations;
  const ui = globalObject.edgeInterface;
  const state = {
    symbols: [],
    symbolPayload: null,
    groups: [],
    events: [],
    preferences: null,
    locationHistory: null,
    locationWindow: "24H",
    locationTaxonomyLevel: "sector",
    locationTaxonomyMode: "movement",
    locationTaxonomySort: "lower",
    locationTaxonomySelection: null,
    locationFlowSelection: null,
    locationSymbolFilter: "all",
    peerWindow: "24H",
    peerLocationHistory: null,
    peerPressure: null,
    peerContextKey: null,
    peerSelection: null,
    selectedGroupId: "all",
    editingGroupId: null,
    symbolBoardSort: derive.restoreSymbolBoardSort(globalObject.localStorage),
  };
  let locationFlowPaths = [];
  const locationLabels = {
    deep_discount: "Deep Discount",
    shallow_discount: "Shallow Discount",
    at_eqm: "At EQM",
    shallow_premium: "Shallow Premium",
    deep_premium: "Deep Premium",
    deep_discount_core_mrz: "Deep Discount",
    shallow_discount_core_mrz: "Shallow Discount",
    shallow_premium_core_mrz: "Shallow Premium",
    deep_premium_core_mrz: "Deep Premium",
    below_ipda_range: "Below IPDA Range",
    above_ipda_range: "Above IPDA Range",
  };
  const pressureLabels = {
    higher: "↑ Higher",
    lower: "↓ Lower",
    neutral: "↔ Neutral",
  };

  const $ = (selector) => document.querySelector(selector);
  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function routeName() {
    const path = globalObject.location.pathname.replace(/\/$/, "");
    if (path === "" || path === "/") return "overview";
    return path.split("/").pop() || "overview";
  }
  function symbolReturnNavigation() {
    const params = new URLSearchParams(globalObject.location.search);
    const navigation = ui.backNavigation(params.get("return"));
    if (navigation) return navigation;
    if (params.get("from") !== "watchlists") return null;
    const target = new URL("/mrz/watchlists", globalObject.location.origin);
    target.searchParams.set("group", params.get("group") || "all");
    target.searchParams.set("window", params.get("window") || "24H");
    const symbol = params.get("symbol");
    const replayTimestamp = params.get("as_known_at");
    const checkpoint = params.get("checkpoint");
    if (symbol) target.searchParams.set("symbol", symbol);
    if (checkpoint) target.searchParams.set("checkpoint", checkpoint);
    else if (replayTimestamp) target.searchParams.set("as_known_at", replayTimestamp);
    return { href: `${target.pathname}${target.search}`, label: "← Back to Opportunity History" };
  }
  function configureSymbolReturnNavigation() {
    const link = $("#symbolContextBackLink");
    if (!link || routeName() !== "symbols") return;
    const navigation = symbolReturnNavigation();
    link.hidden = false;
    const kind = new URLSearchParams(globalObject.location.search).get("event_kind");
    const fromInbox = navigation?.label === "← Back to Inbox"
      && ["BULLISH_MSS", "BEARISH_MSS"].includes(kind);
    link.href = fromInbox || navigation?.href.startsWith("/mrz/watchlists")
      ? navigation.href : "/mrz/watchlists?group=all&window=24H";
    link.textContent = fromInbox ? navigation.label : "← Back to Group Radar";
    link.setAttribute("aria-label", fromInbox ? "Back to Inbox" : "Back to Group Radar");
  }
  function configureEventsReturnNavigation() {
    const link = $("#eventsContextBackLink");
    if (!link || routeName() !== "events") return;
    const navigation = ui.backNavigation(new URLSearchParams(globalObject.location.search).get("return"));
    link.hidden = !navigation;
    if (!navigation) return;
    link.href = navigation.href;
    link.textContent = navigation.label;
  }
  function activateRoute() {
    const route = routeName();
    document.querySelectorAll("[data-route-panel]").forEach((panel) => {
      panel.hidden = panel.dataset.routePanel !== route;
    });
    document.querySelectorAll("[data-route]").forEach((link) => {
      if (link.dataset.route === route) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    });
  }
  function formatPrice(value) {
    if (value === null || value === undefined) return "—";
    return new Intl.NumberFormat("en-US", { maximumFractionDigits: 12 }).format(Number(value));
  }
  function exactTime(value) {
    if (!value) return "—";
    return globalObject.formatOperatorTimestamp?.(value) || "—";
  }
  function operatorDate(value) {
    return globalObject.formatOperatorDate?.(value) || "—";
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
  function pressureBySymbol() {
    const result = new Map();
    const categories = state.symbolPayload?.pressure?.categories || {};
    Object.entries(categories).forEach(([direction, members]) => {
      (members || []).forEach((member) => result.set(member.symbol, { ...member, direction }));
    });
    return result;
  }
  function pressureSourceBySymbol() {
    const result = new Map();
    const sources = state.symbolPayload?.taxonomy_pressure?.sources || {};
    Object.values(sources).flat().forEach((member) => result.set(member.symbol, member));
    return result;
  }
  function latestEvents() { return derive.latestEventsBySymbol(state.events); }
  function selectedGroup() {
    return state.groups.find((group) => String(group.id) === String(state.selectedGroupId)) || null;
  }
  function groupNamesForSymbol(symbol) {
    return (derive.groupMembership(state.groups).get(symbol) || []).map((group) => group.name);
  }
  function symbolLink(symbol, label = "Open") {
    const link = element("a", "event-open", label);
    link.href = `/mrz/symbols?symbol=${encodeURIComponent(symbol)}`;
    return link;
  }
  function empty(message) { return element("div", "empty-inline", message); }

  function eventList(events, { showGroups = true, limit = null, emptyMessage = "No current attention events in this window." } = {}) {
    const visible = limit ? events.slice(0, limit) : events;
    if (visible.length === 0) return empty(emptyMessage);
    const list = element("ul", "event-list");
    visible.forEach((event) => {
      const row = element("li", "event-row");
      const time = element("time", "", relativeTime(event.occurred_at));
      time.dateTime = event.occurred_at || "";
      time.title = exactTime(event.occurred_at);
      row.append(
        time,
        element("strong", "event-symbol", event.symbol),
        element("span", "event-name", derive.eventLabel(event)),
        element("span", "event-context", showGroups ? groupNamesForSymbol(event.symbol).join(" · ") || event.body : event.body),
        symbolLink(event.symbol),
      );
      list.append(row);
    });
    return list;
  }

  function renderOverview(attention) {
    const tracked = derive.uniqueTrackedSymbols(state.groups);
    const trackedStates = state.symbols.filter((item) => tracked.has(item.symbol));
    $("#overviewGroupCount").textContent = String(state.groups.length);
    $("#overviewSymbolCount").textContent = String(tracked.size);
    $("#overviewActiveCount").textContent = String(trackedStates.filter((item) => item.mrz_status === "active").length);
    $("#overviewAttentionCount").textContent = String(attention.length);
    $("#overviewAttention").replaceChildren(eventList(attention, { limit: 6 }));

    const list = element("ul", "group-status-list");
    if (state.groups.length === 0) list.append(empty("Create a trading watchlist to elevate symbols into the operator workflow."));
    state.groups.forEach((group) => {
      const members = new Set(group.members || []);
      const active = state.symbols.filter((item) => members.has(item.symbol) && item.mrz_status === "active").length;
      const count = attention.filter((event) => members.has(event.symbol)).length;
      const row = element("li", "group-status-row");
      row.append(element("strong", "", group.name), element("span", "", `${active}/${group.member_count} active MRZ`), element("span", "", `${count} current attention`));
      list.append(row);
    });
    $("#overviewGroups").replaceChildren(list);
  }

  function scopedAttention() {
    const attention = derive.deriveAttention(state.events, state.groups);
    if (state.selectedGroupId === "all") return attention;
    const members = new Set(selectedGroup()?.members || []);
    return attention.filter((event) => members.has(event.symbol));
  }
  function renderWatchlistTabs(attention) {
    const tabs = $("#watchlistTabs");
    tabs.replaceChildren();
    if (state.groups.length > 1) {
      tabs.append(watchlistTab("all", "ALL GROUPS", attention.length));
    } else if (state.groups.length === 1 && state.selectedGroupId === "all") {
      state.selectedGroupId = String(state.groups[0].id);
    }
    state.groups.forEach((group) => {
      const members = new Set(group.members || []);
      tabs.append(watchlistTab(group.id, group.name.toUpperCase(), attention.filter((event) => members.has(event.symbol)).length));
    });
    if (state.groups.length === 0) tabs.append(empty("No trading watchlists yet."));
  }
  function watchlistTab(id, label, count) {
    const button = element("button", "");
    button.type = "button";
    button.setAttribute("role", "tab");
    button.setAttribute("aria-selected", String(String(state.selectedGroupId) === String(id)));
    button.append(document.createTextNode(label), element("b", "", String(count)));
    button.addEventListener("click", () => {
      state.selectedGroupId = String(id);
      state.peerContextKey = null;
      state.peerSelection = null;
      renderWatchlists(derive.deriveAttention(state.events, state.groups));
      loadPeerContext().catch(showError);
    });
    return button;
  }
  function renderWatchlists(attention) {
    renderWatchlistTabs(attention);
    const symbols = derive.symbolsForWatchlist(state.symbols, state.groups, state.selectedGroupId);
    const currentAttention = scopedAttention();
    const group = selectedGroup();
    const title = group ? group.name.toUpperCase() : "ALL GROUPS";
    const eventCounts = (type) => currentAttention.filter((event) => event.event_type === type).length;
    const pressureCount = symbols.filter((symbol) => (pressureBySymbol().get(symbol.symbol)?.direction || "neutral") !== "neutral").length;
    $("#watchlistSummary").replaceChildren(
      summaryCell(title, `${symbols.length} symbols`, group ? "Trading watchlist" : `${state.groups.length} watchlists`),
      summaryCell("ACTIVE MRZ", symbols.filter((item) => item.mrz_status === "active").length, "Current authority"),
      summaryCell("NEW MRZ", eventCounts("MRZ_ACTIVATED"), "Last 24 hours"),
      summaryCell("MIGRATION", eventCounts("MRZ_MIGRATED"), "Last 24 hours"),
      summaryCell("PRESSURE WATCHES", pressureCount, "Canonical direction"),
    );
    $("#watchlistAttentionHeading").textContent = title;
    $("#watchlistAttention").replaceChildren(eventList(currentAttention, { limit: 8 }));
    renderPeerContext(group);
    renderSymbolBoard(symbols);
    $("#editWatchlistButton").hidden = !group;
  }
  function summaryCell(label, value, support) {
    const cell = element("div", "");
    cell.append(element("span", "", label), element("strong", "", String(value)), element("small", "", support));
    return cell;
  }

  function peerCountButton(label, count, support, selected, onClick, disabled = false) {
    const button = element("button", "peer-count-button");
    button.type = "button";
    button.disabled = disabled;
    button.setAttribute("aria-expanded", String(selected));
    button.append(
      element("span", "", label),
      element("strong", "", String(count)),
      element("small", "", support),
    );
    button.addEventListener("click", onClick);
    return button;
  }

  function selectPeerDetail(type, key, label) {
    state.peerSelection = { type, key, label };
    renderPeerContext(selectedGroup());
    $("#peerContextDrilldown").scrollIntoView?.({ behavior: "smooth", block: "nearest" });
  }

  function renderPeerContext(group) {
    const content = $("#peerContextContent");
    document.querySelectorAll("[data-peer-window]").forEach((button) => {
      button.setAttribute("aria-pressed", String(button.dataset.peerWindow === state.peerWindow));
    });
    if (!group) {
      $("#peerContextHeading").textContent = "Select one watchlist";
      $("#peerContextStatus").textContent = state.groups.length
        ? "Choose a named watchlist tab to inspect peer context."
        : "Create a watchlist to inspect peer context.";
      content.hidden = true;
      return;
    }
    content.hidden = false;
    $("#peerContextHeading").textContent = group.name;
    const loaded = state.peerContextKey === `${group.id}:${state.peerWindow}`;
    $("#peerContextStatus").textContent = loaded ? "" : `Loading ${state.peerWindow} peer context…`;

    const hasCurrentState = Boolean(group.current_state?.members);
    const locations = hasCurrentState ? derive.derivePeerLocation(group) : [];
    const locationTarget = $("#peerLocation"); locationTarget.replaceChildren();
    if (!hasCurrentState) locationTarget.append(empty("Loading current peer locations…"));
    locations.forEach(({ key, members }) => {
      const label = key === "unavailable" ? "Unavailable" : locationLabels[key];
      locationTarget.append(peerCountButton(
        label,
        members.length,
        `${members.length} of ${group.member_count}`,
        state.peerSelection?.type === "location" && state.peerSelection.key === key,
        () => selectPeerDetail("location", key, label),
        !hasCurrentState,
      ));
    });

    const flow = loaded
      ? derive.derivePeerLocationFlow(
        state.peerLocationHistory,
        group.members,
        state.symbolPayload?.pressure || {},
      )
      : { counts: { higher: 0, lower: 0, unchanged: 0 }, comparable: 0, categories: {} };
    $("#peerLocationFlowHeading").textContent = `Structural movement · ${state.peerWindow}`;
    $("#peerLocationFlowCoverage").textContent = loaded
      ? `${flow.comparable} of ${group.member_count} comparable members`
      : "Loading comparable members";
    const flowTarget = $("#peerLocationFlow"); flowTarget.replaceChildren();
    [
      ["higher", "↑ Moved Higher"],
      ["lower", "↓ Moved Lower"],
      ["unchanged", "↔ Unchanged"],
    ].forEach(([key, label]) => flowTarget.append(peerCountButton(
      label,
      flow.counts[key] || 0,
      `${state.peerWindow} start → current`,
      state.peerSelection?.type === "flow" && state.peerSelection.key === key,
      () => selectPeerDetail("flow", key, label),
      !loaded,
    )));

    const recent = loaded ? state.peerPressure : null;
    $("#peerPressureHeading").textContent = `Recent directional pressure · ${state.peerWindow}`;
    const pressureTarget = $("#peerPressure"); pressureTarget.replaceChildren();
    [
      ["higher", "↑ Higher pressure"],
      ["lower", "↓ Lower pressure"],
      ["none", "— No recent directional pressure"],
    ].forEach(([key, label]) => pressureTarget.append(peerCountButton(
      label,
      recent?.counts?.[key] || 0,
      key === "none" ? "No directional event in window" : "Latest event per member",
      state.peerSelection?.type === "pressure" && state.peerSelection.key === key,
      () => selectPeerDetail("pressure", key, label),
      !loaded,
    )));
    renderPeerContextDrilldown(group, locations, flow, recent);
  }

  function renderPeerContextDrilldown(group, locations, flow, recent) {
    const panel = $("#peerContextDrilldown");
    const selection = state.peerSelection;
    if (!selection) { panel.hidden = true; $("#peerContextMembers").replaceChildren(); return; }
    let members = [];
    if (selection.type === "location") {
      members = locations.find((item) => item.key === selection.key)?.members || [];
    } else if (selection.type === "flow") {
      members = flow.categories?.[selection.key] || [];
    } else if (selection.type === "pressure") {
      members = recent?.categories?.[selection.key] || [];
    }
    panel.hidden = false;
    $("#peerContextDrilldownHeading").textContent = `${selection.label} · ${members.length}`;
    $("#peerContextDrilldownSupport").textContent = selection.type === "location"
      ? `${group.name} · current canonical state`
      : `${group.name} · ${state.peerWindow}`;
    const target = $("#peerContextMembers"); target.replaceChildren();
    if (!members.length) { target.append(empty("No members in this selection.")); return; }
    members.forEach((member) => {
      const item = element("li", "peer-context-member");
      const heading = element("div", "peer-context-member-heading");
      heading.append(symbolLink(member.symbol, member.symbol));
      const context = element("div", "peer-context-member-body");
      if (selection.type === "location") {
        context.append(
          element("span", "", member.current_location ? locationLabels[member.current_location] : "Location unavailable"),
          element("span", "", `Route · ${member.route_owner || "—"}`),
          element("span", "", member.has_active_mrz ? "Active MRZ" : "No active MRZ"),
        );
      } else if (selection.type === "flow") {
        const signed = member.direction === "higher" ? `+${member.magnitude}` : member.direction === "lower" ? `-${member.magnitude}` : "0";
        const migrations = member.migrationEvents || [];
        const migration = migrations.length
          ? [...new Set(migrations.map((event) => event.direction === "higher" ? "↑" : "↓"))].join(" / ")
          : "—";
        context.append(
          element("strong", "", `${member.start_location_label} → ${member.current_location_label}`),
          element("span", "", `${signed} bucket${Number(member.magnitude) === 1 ? "" : "s"} · ${member.direction}`),
          element("span", `pressure-${member.pressure}`, `Current pressure · ${pressureLabels[member.pressure] || pressureLabels.neutral}`),
          element("span", "", `MRZ migration · ${migration}`),
        );
      } else {
        const event = member.latest_event;
        context.append(
          element("span", "", event ? `Latest directional · ${member.recent_direction === "higher" ? "↑ Higher" : "↓ Lower"} · ${relativeTime(event.occurred_at)}` : "Latest directional · —"),
          element("span", `pressure-${member.current_pressure}`, `Current pressure · ${pressureLabels[member.current_pressure] || pressureLabels.neutral}`),
          element("span", "", `Location · ${member.current_location_label || "Unavailable"}`),
          element("span", "", `Route · ${member.route_owner || "—"}`),
        );
        if (event?.occurred_at) {
          const time = element("time", "", exactTime(event.occurred_at));
          time.dateTime = event.occurred_at;
          context.append(time);
        }
      }
      item.append(heading, context); target.append(item);
    });
  }
  function renderSymbolBoard(symbols) {
    const pressure = pressureBySymbol();
    const latest = latestEvents();
    const body = $("#watchlistBoard");
    body.replaceChildren();
    if (symbols.length === 0) {
      const row = element("tr", "");
      const cell = element("td", "", "No symbols in this watchlist scope.");
      cell.colSpan = 8;
      row.append(cell); body.append(row); return;
    }
    const rows = symbols
      .map((symbol) => derive.currentAuthorityRow(symbol, pressure.get(symbol.symbol), latest.get(symbol.symbol)))
    const sorted = derive.sortSymbolBoardRows(rows, state.symbolBoardSort);
    const select = $("#symbolBoardSort");
    if (select) select.value = state.symbolBoardSort;
    const groups = state.symbolBoardSort === "attention"
      ? derive.groupSymbolBoardRows(sorted)
      : [{ key: null, label: null, rows: sorted }];
    groups.forEach((group) => {
      if (group.label) {
        const heading = element("tr", "symbol-board-group-row");
        const cell = element("th", "", group.label);
        cell.colSpan = 8;
        cell.scope = "rowgroup";
        heading.append(cell);
        body.append(heading);
      }
      group.rows.forEach((item) => {
        const row = element("tr", item.latestEvent || item.pressure !== "neutral" ? "" : "quiet");
        const symbolCell = element("td", "");
        const button = element("button", "symbol-button", item.symbol);
        button.type = "button";
        button.addEventListener("click", () => { globalObject.location.href = `/mrz/symbols?symbol=${encodeURIComponent(item.symbol)}`; });
        symbolCell.append(button);
        const activated = element("td", "", relativeTime(item.activatedAt));
        activated.title = exactTime(item.activatedAt);
        const event = item.latestEvent ? `${derive.eventLabel(item.latestEvent)} · ${relativeTime(item.latestEvent.occurred_at)}` : "—";
        row.append(
          symbolCell,
          element("td", item.active ? "active-state" : "inactive-state", item.active ? "● ACTIVE" : "—"),
          element("td", "", item.active ? `${formatPrice(item.lower)}–${formatPrice(item.upper)}` : "—"),
          element("td", "", item.route || "—"), activated,
          element("td", "", locationLabels[item.location] || "—"),
          element("td", `pressure-${item.pressure}`, pressureLabels[item.pressure] || pressureLabels.neutral),
          element("td", "", event),
        );
        body.append(row);
      });
    });
  }

  function renderAttention(attention) {
    $("#attentionQueue").replaceChildren(eventList(attention));
    const badge = $("#navAttentionCount");
    badge.textContent = String(attention.length);
    badge.hidden = attention.length === 0;
  }

  function originatingSymbolGroup(context) {
    const origin = ui.relativePath(context.get("return"));
    const returnParams = origin && new URL(origin, globalObject.location.origin);
    if (returnParams?.pathname !== "/mrz/watchlists" && context.get("from") !== "watchlists") return null;
    const id = context.get("group") || returnParams?.searchParams.get("expand");
    return state.groups.find((group) => String(group.id) === id
      && (!context.has("symbol") || group.members.includes(context.get("symbol")))) || null;
  }

  function renderSymbolOptions() {
    if (routeName() !== "symbols") return;
    const select = $("#symbolSelect");
    const context = new URLSearchParams(globalObject.location.search);
    const group = originatingSymbolGroup(context);
    let members = [...(group?.members || state.symbols.map((item) => item.symbol))];
    if (group) {
      const origin = new URL(ui.relativePath(context.get("return")) || "/mrz/watchlists", globalObject.location.origin);
      const sort = origin.searchParams.get("member_sort");
      if (sort === "symbol") members.sort((a, b) => a.localeCompare(b));
      const key = ui.groupMemberOrderKey(group, context.get("window"), sort);
      try {
        const order = JSON.parse(globalObject.sessionStorage.getItem(key));
        if (Array.isArray(order) && order.length === members.length
          && new Set(order).size === members.length && members.every((member) => order.includes(member))) members = order;
      } catch { /* saved group order is an optional navigation preference */ }
    }
    $("#symbolPickerLabel").textContent = group ? "Group Member" : "Tracked instrument";
    select.replaceChildren(...(group ? [] : [new Option("Select a symbol", "")]),
      ...members.map((member) => new Option(member, member)));
    const symbol = context.get("symbol") || "";
    if (symbol && !members.includes(symbol)) select.add(new Option(symbol, symbol));
    select.value = symbol;
    loadSymbolDetail(symbol);
  }

  function currentPressureLabel(direction, evidence = {}) {
    const count = Number(evidence.recent_pressure_observation_count
      ?? (evidence.recent_sequence || []).length);
    const higher = Number(evidence.recent_higher_observation_count || 0);
    const lower = Number(evidence.recent_lower_observation_count || 0);
    if (direction === "higher") return `↑ Higher (${higher}/${count})`;
    if (direction === "lower") return `↓ Lower (${lower}/${count})`;
    return count ? `— Neutral (${higher} above / ${lower} below)` : "— Neutral · no evidence";
  }
  function renderPressureEvidence(pressure) {
    const container = $("#detailPressureEvidence");
    container.replaceChildren();
    const sequence = pressure?.evidence?.recent_sequence || [];
    if (!sequence.length) {
      container.append(element("p", "pressure-evidence-empty", "No qualifying outside-envelope observations for this MRZ lifecycle."));
      return;
    }
    sequence.forEach((item) => {
      const direction = item.direction === "UP" ? "higher" : "lower";
      const type = item.observation_type === "reclaim" ? "R" : item.observation_type === "rejection" ? "X" : "•";
      const card = element("article", `pressure-observation ${direction}`);
      card.title = `${item.direction_label || direction} · ${item.route || "—"} ${item.observation_type || "observation"} · ${exactTime(item.observed_at)}`;
      card.append(
        element("strong", "", `${direction === "higher" ? "↑" : "↓"}${type}`),
        element("b", "", formatPrice(item.observation_price)),
        element("time", "", operatorDate(item.observed_at)),
      );
      container.append(card);
    });
    container.append(element("p", "pressure-evidence-legend", "R = Reclaim · X = Rejection · ↑ above envelope · ↓ below envelope"));
  }
  let symbolDetailRequest;

  function symbolRange(lower, upper) {
    return lower == null || upper == null ? "—" : `${formatPrice(lower)} – ${formatPrice(upper)}`;
  }

  function renderSymbolHistory(history, symbol, options = {}) {
    globalObject.edgeMigrationPath?.setData({
      symbol, migrations: history?.migrations || [], states: history?.states || [],
      developments: history?.structural_developments || [], checkpoint: history?.evidence_snapshot?.verified_checkpoint,
      formatPrice, exactTime, ...options,
    });
  }

  function humanStructuralDevelopment(development) {
    if (!development) return "No qualifying development";
    const names = { HH: "Higher high", HL: "Higher low", LH: "Lower high", LL: "Lower low", EH: "Equal high", EL: "Equal low" };
    const maturity = development.maturity === "developing" ? "developing" : "confirmed";
    return `${names[development.type] || development.type} · ${maturity}`;
  }

  function renderSymbolStructuralIntelligence(detail, intelligence, opportunity, symbol, model, onSupport) {
    const profile = state.symbols.find((item) => item.symbol === symbol);
    const location = detail?.current_price_location;
    const badges = { deep_discount: "DD", shallow_discount: "SD", at_eqm: "E", shallow_premium: "SP", deep_premium: "DP" };
    const fullLocation = location === "at_eqm" ? "Equilibrium" : locationLabels[location];
    const ipda = badges[location] ? element("span", `symbol-data-badge location-${location}`, badges[location]) : null;
    if (ipda) ipda.title = fullLocation;
    const locationValue = element("span", "");
    if (ipda) locationValue.append(ipda, " ");
    locationValue.append(fullLocation || "Unavailable");
    const active = detail?.mrz_status === "active";
    const range = element("span", "");
    if (active) {
      range.append(element("span", "symbol-data-badge", detail.route_owner || "Owner unavailable"),
        element("span", "symbol-data-line", symbolRange(detail.core_mrz_lower, detail.core_mrz_upper)));
      if (detail.core_mrz_lower != null && detail.core_mrz_upper != null) {
        range.append(element("span", "symbol-data-line", `Mid ${formatPrice(detail.core_mrz_midpoint ?? (Number(detail.core_mrz_lower) + Number(detail.core_mrz_upper)) / 2)}`));
      }
    } else range.textContent = detail ? "No active MRZ" : "Unavailable";
    const coverage = opportunity?.coverage?.status;
    let currentOpportunity = element("span", "radar3-badges");
    if (opportunity?.intact_counts && ["available", "reconciliation_required"].includes(coverage)) {
      for (const direction of ["BUY", "SELL"]) {
        const count = opportunity.intact_counts[direction];
        if (!count) continue;
        const badge = element("span", `symbol-data-badge tone-${direction.toLowerCase()}`,
          `${direction === "BUY" ? "Bullish" : "Bearish"} ${count}`);
        currentOpportunity.append(badge);
      }
      if (coverage === "reconciliation_required") currentOpportunity.append(element("span", "symbol-data-badge", "Requires reconciliation"));
      else if (!currentOpportunity.childNodes.length) currentOpportunity.textContent = "No active MSS";
    } else if (["reconciliation", "reconciliation_required"].includes(coverage)) {
      currentOpportunity.textContent = "Requires reconciliation";
    } else if (["available", "no_mrz_history", "verified_inactive"].includes(coverage)) {
      currentOpportunity.textContent = "No active MSS";
    } else currentOpportunity.textContent = "Unavailable";
    const name = element("span", "", symbol);
    const displayName = detail?.instrument_name || profile?.instrument_name || profile?.display_name || profile?.name;
    if (displayName && displayName !== symbol) name.append(element("span", "symbol-data-line", displayName));
    const populate = (target, fields) => $(target).replaceChildren(...fields.map(([term, value]) => {
      const group = element("div", "");
      const description = element("dd", "");
      description.append(value);
      group.append(element("dt", "", term), description);
      return group;
    }));
    populate("#symbolOverviewRows", [["Instrument", name], ["IPDA Location", locationValue],
      ["Active MRZ", range], ["Active MSS", currentOpportunity]]);
    const sequence = element("span", "symbol-sequence");
    const entries = intelligence.recent_sequence_details?.length ? intelligence.recent_sequence_details
      : (intelligence.recent_sequence || []).map((type) => ({ type }));
    for (const item of entries) {
      const badge = element("span", `symbol-data-badge ${item.maturity === "developing" ? "developing" : ""}`, item.type);
      badge.title = humanStructuralDevelopment(item);
      sequence.append(badge);
    }
    const regime = intelligence.migration_regime;
    const structureLabel = intelligence.migration_structure_label || "Unavailable";
    const transitionId = regime?.transition?.triggering_mss?.mss_id;
    const canInspect = transitionId && onSupport && model.mss.some((event) => event.mss_id === transitionId);
    const migrationStructure = canInspect
      ? element("button", "symbol-regime-link", structureLabel)
      : element("span", "", structureLabel);
    if (regime?.commencement) {
      migrationStructure.title = `Since migration #${regime.commencement.sequence} · ${exactTime(regime.commencement.occurred_at)}`;
    }
    if (canInspect) {
      migrationStructure.type = "button";
      migrationStructure.setAttribute("aria-label", `${structureLabel} — Inspect transition MSS`);
      migrationStructure.title = ["Inspect transition MSS", migrationStructure.title].filter(Boolean).join(" · ");
      migrationStructure.addEventListener("click", () => onSupport(transitionId));
    }
    populate("#symbolStructuralContextRows", [["Migration Structure", migrationStructure],
      ["Recent Structural Sequence", entries.length ? sequence : "No qualified pivots"],
      ["Latest Structural Development", humanStructuralDevelopment(intelligence.latest_development)]]);
  }

  function configureSymbolHeader(context, symbol) {
    const group = originatingSymbolGroup(context);
    const navigation = symbolReturnNavigation();
    $("#symbolHeaderName").textContent = symbol ? `${symbol} — Symbol Workspace` : "Symbol Workspace";
    ui.breadcrumbs($("#symbolBreadcrumb"), group && navigation ? [
      { label: "Group Radar", href: navigation.href },
      { label: `${group.name} (${group.members.length})` },
      { label: "Symbol Workspace" },
    ] : [{ label: "Symbol Workspace" }]);
    configureSymbolReturnNavigation();
  }

  async function pinNativeMrzReference(symbol, context, signal) {
    const checkpoint = context.get("checkpoint");
    const originKey = context.get("event");
    const kind = context.get("event_kind");
    if (!checkpoint || !originKey || context.has("evidence_id") || !["MRZ_ACTIVATED", "MRZ_MIGRATED"].includes(kind)) return;
    const params = new URLSearchParams({ checkpoint, kind, native_key: originKey });
    const response = await fetch(`/api/symbols/${encodeURIComponent(symbol)}/canonical-evidence?${params}`,
      { signal, cache: "no-store" });
    if (!response.ok) throw new Error("The canonical evidence checkpoint is unavailable.");
    const evidence = await response.json();
    if (signal.aborted) return;
    if (checkpoint !== "latest" && evidence.checkpoint !== checkpoint) throw new Error("Evidence checkpoint mismatch.");
    const [record] = evidence.records;
    const changes = { checkpoint: evidence.checkpoint };
    if (evidence.records.length === 1 && evidence.native_key === originKey && record.kind === kind) {
      for (const key of ["instrument_id", "evidence_id", "version_id"]) changes[key] = record[key];
    }
    Object.entries(changes).forEach(([key, value]) => context.set(key, value));
    ui.visit(ui.updatePath(ui.currentPath(), changes), { replace: true });
  }

  function configureSymbolMapSplit() {
    const maps = $("#symbolMaps");
    const boundary = $("#symbolMapsBoundary");
    const preference = "edge.symbol-workspace.map-split";
    const enabled = globalObject.matchMedia("(min-width: 731px) and (pointer: fine)");
    const apply = (value) => {
      const ratio = Math.round(Math.min(70, Math.max(38, value)));
      maps.style.setProperty("--symbol-map-split", `${ratio}%`);
      return ratio;
    };
    try {
      const saved = globalObject.localStorage.getItem(preference);
      if (saved && Number.isFinite(Number(saved))) apply(Number(saved));
    } catch { /* optional preference */ }
    let drag;
    boundary.addEventListener("pointerdown", (event) => {
      if (!enabled.matches || event.button !== 0) return;
      event.preventDefault();
      drag = { id: event.pointerId, box: maps.getBoundingClientRect() };
      boundary.setPointerCapture(event.pointerId);
    });
    globalObject.addEventListener("pointermove", (event) => {
      if (drag?.id === event.pointerId) drag.ratio = apply(100 * (event.clientX - drag.box.left) / drag.box.width);
    });
    const finish = (event) => {
      if (drag?.id !== event.pointerId) return;
      try { if (drag.ratio) globalObject.localStorage.setItem(preference, String(drag.ratio)); }
      catch { /* optional preference */ }
      drag = null;
    };
    globalObject.addEventListener("pointerup", finish);
    globalObject.addEventListener("pointercancel", finish);
  }

  async function loadSymbolDetail(symbol) {
    symbolDetailRequest?.abort();
    const request = new AbortController();
    symbolDetailRequest = request;
    const status = $("#symbolEmpty");
    const panel = $("#symbolDetail");
    const context = new URLSearchParams(globalObject.location.search);
    const chartOnly = context.get("chart_only") === "1";
    const live = !context.get("checkpoint") && !context.get("as_known_at");
    configureSymbolHeader(context, symbol);
    document.body.classList.remove("opportunity-map-maximized");
    panel.hidden = true;
    status.hidden = false;
    status.textContent = symbol ? `Loading ${symbol}…` : "Select a tracked instrument.";
    $("#symbolHeaderSubtitle").hidden = true;
    const unified = { selected: $("#symbolSelectedEvidence"), timeline: $("#symbolTimeline") };
    const target = $("#symbolMapPanel");
    for (const slot of [target, ...Object.values(unified)]) slot.replaceChildren();
    if (!symbol) return;

    const api = globalObject.edgeSymbolInvestigation;
    const map = globalObject.edgeOpportunityMap;
    const path = `/api/symbols/${encodeURIComponent(symbol)}`;
    const mapPath = `/api/opportunities/${encodeURIComponent(symbol)}`;
    const mssPath = `/api/mss-intelligence/${encodeURIComponent(symbol)}`;
    const get = async (url, signal = request.signal, optional = false) => {
      const response = await fetch(url, { cache: "no-store", signal });
      if (optional && !response.ok) return null;
      if (!response.ok) throw new Error(`Evidence for ${symbol} is unavailable in this scope.`);
      return response.json();
    };
    const requireScope = (checkpoint, payloads) => {
      if (!checkpoint) return;
      const expectedInstrument = context.get("instrument_id") || payloads[0]?.evidence_snapshot?.instrument_id;
      if (payloads.some((payload) => payload?.evidence_snapshot?.verified_checkpoint !== checkpoint
        || (expectedInstrument && payload.evidence_snapshot.instrument_id !== expectedInstrument))) {
        throw new Error("Evidence checkpoint or instrument mismatch.");
      }
    };
    const pinned = (checkpoint, legacy) => checkpoint ? `?${new URLSearchParams({ checkpoint })}`
      : legacy ? `?${new URLSearchParams({ as_known_at: legacy })}` : "";
    const notifiedMss = async (checkpoint, signal) => {
      if (!checkpoint) return null;
      const readout = await get(mssPath + pinned(checkpoint), signal, true);
      if (readout?.source_checkpoint !== checkpoint || readout?.symbol !== symbol) return null;
      const event = context.get("event");
      if (!event?.startsWith("mss:") && !event?.startsWith("mss-invalidation:")) return readout;
      const identity = event.split(":")[1];
      const receipt = await get(`${mssPath}/events/${encodeURIComponent(identity)}${pinned(checkpoint)}`, signal, true);
      if (receipt?.source_checkpoint !== checkpoint || receipt.event?.symbol !== symbol) return readout;
      if (event.startsWith("mss:") && !readout.mss_history.some(row => row.mss_id === identity)) {
        readout.mss_history.push({...receipt.event, validity: "UNRESOLVED", invalidation: null});
      }
      return readout;
    };
    try {
      if (chartOnly && live) {
        const eventId = context.get("event");
        let selectedMss;
        return globalObject.edgeRadarRefresh.watch({
          scope: () => symbol, signal: request.signal,
          load: (signal) => globalObject.edgeRadarRefresh.symbolSnapshot(symbol, signal),
          apply(payload, refreshing) {
            const { detail, history, intelligence, unified, sealed_history, opportunity } = payload;
            if (unified?.migration_regime) {
              intelligence.migration_regime = unified.migration_regime;
              intelligence.migration_structure = unified.migration_regime.category;
              intelligence.migration_structure_label = unified.migration_regime.label;
            }
            detail.structural_intelligence = intelligence;
            const model = api.create(detail, history, opportunity, sealed_history, unified);
            if (refreshing && !globalObject.edgeMigrationPath.activeInvestigation()) selectedMss = null;
            selectedMss = model.mss.find((event) => event.canonical_event_id === (refreshing ? selectedMss?.canonical_event_id : eventId))
              || selectedMss;
            panel.hidden = false;
            status.hidden = true;
            renderSymbolHistory(history, symbol, { intelligence, refreshing, autoShow: true, mssEvents: model.mss });
            if (selectedMss) globalObject.edgeMigrationPath.showInvestigationSelection(selectedMss, false);
          },
          onError(error) {
            panel.hidden = false;
            status.hidden = false;
            $("#migrationPathPanel").hidden = false;
            status.textContent = error.message;
          },
        });
      }
      if (chartOnly) {
        const checkpoint = context.get("checkpoint");
        const legacy = context.get("as_known_at");
        const suffix = pinned(checkpoint, legacy);
        const eventId = context.get("event");
        const [history, intelligence, mss, sealed] = await Promise.all([
          get(`${path}/history${suffix}`), get(`${path}/structural-intelligence${suffix}`),
          !checkpoint && !legacy ? get(mssPath, request.signal, true)
            : notifiedMss(checkpoint, request.signal),
          checkpoint ? get(`${path}/opportunity-evidence${suffix}`, request.signal, true) : null,
        ]);
        if (request.signal.aborted) return;
        requireScope(checkpoint === "latest" ? history.evidence_snapshot.verified_checkpoint : checkpoint, [history, intelligence]);
        panel.hidden = false;
        status.hidden = true;
        const events = mss || sealed ? api.create({ symbol }, history, sealed, null, mss).mss : [];
        renderSymbolHistory(history, symbol, { intelligence, legacyTime: legacy, mssEvents: events });
        const selected = events.find((event) => event.canonical_event_id === eventId);
        if (selected) globalObject.edgeMigrationPath.showInvestigationSelection(selected, false);
        return;
      }

      await pinNativeMrzReference(symbol, context, request.signal);
      if (request.signal.aborted) return;
      const initialCheckpoint = context.get("checkpoint");
      const explicitTime = !initialCheckpoint && context.get("as_known_at");
      const current = !initialCheckpoint && !explicitTime;
      let selectState;
      const selectMigration = (record) => selectState?.({ canonical_event_id: record.event_key });
      const load = async (signal) => {
        const legacyTime = explicitTime || null;
        let detail, history, intelligence, opportunity, sealedHistory, unifiedMss, checkpoint, seal, freshness;
        if (current) {
          const snapshot = await globalObject.edgeRadarRefresh.symbolSnapshot(symbol, signal);
          ({ detail, history, intelligence, opportunity, sealed_history: sealedHistory, unified: unifiedMss, freshness } = snapshot);
          seal = freshness.cel.checkpoint;
        } else {
          const listing = initialCheckpoint === "latest"
            ? await get(`${path}/evidence-checkpoints?checkpoint=latest`, signal) : null;
          checkpoint = initialCheckpoint === "latest" ? listing?.selected : initialCheckpoint;
          if (initialCheckpoint === "latest" && !checkpoint) throw new Error("The selected evidence checkpoint is unavailable.");
          detail = await get(`${mapPath}${pinned(checkpoint, legacyTime)}`, signal);
          const boundary = checkpoint ? null : detail.as_known_at || legacyTime;
          if (!checkpoint && !boundary) throw new Error("The native evidence cutoff is unavailable.");
          const suffix = pinned(checkpoint, boundary);
          seal = checkpoint;
          [history, intelligence, opportunity, unifiedMss] = await Promise.all([
            get(`${path}/history${suffix}`, signal),
            get(`${path}/structural-intelligence${suffix}`, signal),
            seal ? get(`${path}/opportunity-evidence${pinned(seal)}`, signal, true) : null,
            notifiedMss(checkpoint, signal),
          ]);
        }
        requireScope(checkpoint, [detail, history, intelligence]);
        const evidenceInstrument = history.evidence_snapshot?.instrument_id || sealedHistory?.evidence_snapshot?.instrument_id;
        const scopedOpportunity = opportunity?.checkpoint === seal
          && (!evidenceInstrument || opportunity.canonical_instrument_id === evidenceInstrument) ? opportunity : null;
        // Legacy Near Miss snapshots can be revised after formation and are not certified at an earlier boundary.
        const exportDetail = { ...detail };
        if (!current) detail.near_miss_events = [];
        const currentMss = unifiedMss?.symbol === symbol
          && (!evidenceInstrument || unifiedMss.canonical_instrument_id === evidenceInstrument) ? unifiedMss : null;
        const regime = currentMss?.migration_regime;
        if (regime) Object.assign(intelligence, { migration_regime: regime,
          migration_structure: regime.category, migration_structure_label: regime.label });
        detail.structural_intelligence = intelligence;
        const model = api.create(detail, current ? history : { ...history, near_misses: [] }, scopedOpportunity, sealedHistory, currentMss);
        detail.mrz_lifecycles = model.mrz.filter((event) => event.zoneAvailable);
        if (current) detail.near_miss_events = model.near;
        const observations = detail.observations || [];
        const lastLocation = observations.at(-1)?.ipda_location;
        const active = model.current;
        const symbolContext = history.symbol_context || {
          mrz_status: active ? "active" : "inactive", core_mrz_lower: active?.lower_bound,
          core_mrz_upper: active?.upper_bound, core_mrz_midpoint: active?.price, route_owner: active?.route,
          current_price_location: lastLocation,
        };
        const requested = ["event", "evidence_id", "version_id", "development"].some((item) => context.has(item))
          ? { event: context.get("event"), kind: context.get("event_kind"), development: context.get("development"),
              evidenceId: context.get("evidence_id"), versionId: context.get("version_id") } : null;
        if (!requested?.development && (requested?.evidenceId || requested?.versionId) && checkpoint
          && !["BULLISH_MSS", "BEARISH_MSS"].includes(requested.kind) && !api.resolve(model, requested)) {
          const refParams = new URLSearchParams({ checkpoint });
          if (requested.evidenceId) refParams.set("evidence_id", requested.evidenceId);
          if (requested.versionId) refParams.set("version_id", requested.versionId);
          const exact = await get(`${path}/canonical-evidence?${refParams}`, signal, true);
          const [record] = exact?.records || [];
          if (record && exact.records.length === 1 && exact.checkpoint === checkpoint && record.instrument_id === evidenceInstrument
            && (!requested.evidenceId || record.evidence_id === requested.evidenceId) && (!requested.versionId || record.version_id === requested.versionId)) {
            model.rows.push({ symbol, canonical_event_id: `version:${record.version_id}`, event_type: record.kind,
              evidence_id: record.evidence_id, version_id: record.version_id, effective_at: record.occurred_at,
              publication_no: record.publication_no, verification: record.verification, effect: record.effect,
              capture_origin: record.capture_origin, category: "reference",
              historicalVersion: true });
          }
        }
        if (signal.aborted || request.signal.aborted) throw new DOMException("Superseded evidence request", "AbortError");
        return { detail, history, model, intelligence, opportunity: scopedOpportunity, symbolContext, requested,
          scope: checkpoint || legacyTime || "current", currentMss, checkpoint, legacyTime,
          exportDetail, aliases: sealedHistory?.native_mrz_references, instrument: evidenceInstrument, freshness };
      };

      const zones = globalObject.edgeZoneMapping;
      const mappingActions = zones.controls(symbol, (url, optional) => get(url, request.signal, optional),
        () => !request.signal.aborted);

      const range = context.get("map_range");
      const minimum = Number(context.get("map_view_start"));
      const maximum = Number(context.get("map_view_end"));
      const timeframe = context.get("map_stdev_timeframe");
      const depth = Number(context.get("map_stdev_depth"));
      await map.renderInvestigation(target, {
        unified, mappingActions: mappingActions.element, signal: request.signal, groupId: originatingSymbolGroup(context)?.id, window: context.get("window"),
        freshness: current ? { publishHealth: true, scope: () => symbol,
          onError: (error) => { status.hidden = false; status.textContent = error.message; } } : null,
        restoreMigrationViewport: context.has("migration_start") && Number(context.get("migration_size")) > 0,
        initialViewport: minimum > 0 && maximum > minimum ? { minimum, maximum } : null,
        initialStdev: { enabled: context.get("map_stdev") !== "0",
          timeframe: ["any", "D", "W", "both"].includes(timeframe) ? timeframe : "any",
          depth: [1, 2, 3, 4].includes(depth) ? depth : 1 },
        initialRangeDays: range === null ? (context.has("event") ? 0 : 90) : Number(range),
        onRangeChange: (days, stdev) => ui.visit(ui.updatePath(ui.currentPath(), {map_range: days,
          ...(stdev ? {map_stdev: stdev.enabled ? "1" : "0", map_stdev_timeframe: stdev.timeframe, map_stdev_depth: stdev.depth} : {})}), { replace: true }),
        investigation: {
          load,
          render(frame, select, refreshing) {
            selectState = select;
            const ticker = zones.tickerIdentity(symbol, frame.exportDetail);
            mappingActions.setContext(frame.exportDetail, frame.scope !== "current", frame.checkpoint);
            if (frame.scope !== "current") {
              const scope = $("#symbolHeaderSubtitle");
              const back = element("a", "", "Open current workspace");
              const changes = Object.fromEntries([...ui.identityKeys, "checkpoint", "as_known_at", "development",
                "migration_event", "migration_start", "migration_size"].map((key) => [key, null]));
              back.href = ui.updatePath(ui.currentPath(), changes);
              const description = frame.checkpoint ? ui.verification(frame.history.evidence_snapshot)
                : `Evidence as of ${exactTime(frame.legacyTime)}`;
              scope.replaceChildren(`${description} · `, back);
              scope.hidden = false;
            }
            frame.mappingScope = zones.readScope(frame.exportDetail, {
              instrument: { symbol, id: frame.instrument }, ticker, checkpoint: frame.checkpoint,
              legacyTime: frame.legacyTime, aliases: frame.aliases, history: frame.history,
              intelligence: frame.intelligence, opportunity: frame.opportunity,
            });
            renderSymbolStructuralIntelligence(frame.symbolContext, frame.intelligence,
              frame.currentMss || frame.opportunity, symbol, frame.model,
              (id) => select({ canonical_event_id: `mss:${id}` }));
            panel.hidden = false;
            status.hidden = true;
            renderSymbolHistory(frame.history, symbol, { intelligence: frame.intelligence, legacyTime: frame.legacyTime,
              onSelection: selectMigration, mssEvents: frame.model.mss, onMssSelection: select, autoShow: true, refreshing });
          },
          selectedMapping(frame, event) {
            if (event?.category === "STDEV") return null;
            const fetchEvidence = (url) => get(url, request.signal);
            if (event?.unified) {
              return { copy: () => zones.loadUnifiedSelected(symbol, event, fetchEvidence, frame.mappingScope) };
            }
            if (event?.category === "MSS" && event.checkpoint
              && frame.opportunity?.mss_history?.some((item) => item.mss_id === event.mss_id)) {
              return { copy: () => zones.loadSelectedMss(symbol, event, fetchEvidence, frame.mappingScope) };
            }
            const zone = zones.selectedZone(frame.mappingScope, event);
            return zone ? { zone, copy: () => zones.serialize(frame.mappingScope, { record: zone, event }) } : null;
          },
          select(frame, event, reveal) {
            globalObject.edgeMigrationPath?.showInvestigationSelection(event, reveal);
            const pinnedContext = frame.checkpoint ? frame.instrument : null;
            ui.visit(ui.updatePath(ui.currentPath(), {
              checkpoint: frame.checkpoint, as_known_at: frame.legacyTime,
              event: event?.canonical_event_id, event_kind: event?.event_type,
              evidence_id: event?.evidence_id, version_id: event?.version_id, instrument_id: pinnedContext,
              development: event?.development_id,
            }), { replace: true });
          },
        },
      });
      if (!request.signal.aborted && !context.has("event") && !context.has("evidence_id")) ui.restoreScroll();
    } catch (error) {
      if (!request.signal.aborted) status.replaceChildren(ui.status("error", error.message || `Unable to load ${symbol}.`));
    }
  }

  function syncLocationUrl() {
    if (routeName() !== "location-distribution") return;
    const url = new URL(globalObject.location.href);
    url.searchParams.set("window", state.locationWindow);
    url.searchParams.set("taxonomy_level", state.locationTaxonomyLevel);
    url.searchParams.set("view", state.locationTaxonomyMode);
    url.searchParams.set("sort", state.locationTaxonomySort);
    if (state.locationTaxonomySelection) url.searchParams.set("taxonomy", state.locationTaxonomySelection); else url.searchParams.delete("taxonomy");
    if (state.locationFlowSelection) url.searchParams.set("transition", state.locationFlowSelection); else url.searchParams.delete("transition");
    if (state.locationSymbolFilter !== "all") url.searchParams.set("movement", state.locationSymbolFilter); else url.searchParams.delete("movement");
    globalObject.history.replaceState({}, "", url);
  }

  function restoreLocationStateFromUrl() {
    const params = new URLSearchParams(globalObject.location.search);
    if (["24H", "5D", "20D"].includes(params.get("window"))) state.locationWindow = params.get("window");
    if (["asset_class", "sector", "industry"].includes(params.get("taxonomy_level"))) state.locationTaxonomyLevel = params.get("taxonomy_level");
    if (["movement", "all"].includes(params.get("view"))) state.locationTaxonomyMode = params.get("view");
    if (["lower", "higher", "lower_pct", "higher_pct", "name"].includes(params.get("sort"))) state.locationTaxonomySort = params.get("sort");
    state.locationTaxonomySelection = params.get("taxonomy") || null;
    state.locationFlowSelection = params.get("transition") || null;
    if (["all", "lower", "unchanged", "higher"].includes(params.get("movement"))) state.locationSymbolFilter = params.get("movement");
  }

  function renderLocationDistribution() {
    document.querySelectorAll("[data-location-window]").forEach((button) => {
      button.setAttribute("aria-pressed", String(button.dataset.locationWindow === state.locationWindow));
    });
    if (!state.locationHistory) return;
    const history = state.locationHistory;
    const coverage = history.coverage || {};
    const fullReport = derive.deriveLocationTransitionHeatmap(history);
    const coverageCards = $("#locationCoverageCards"); coverageCards.replaceChildren();
    [
      ["Eligible", coverage.total_eligible ?? history.universe?.now_eligible ?? 0],
      ["Comparable", coverage.comparable_symbols ?? fullReport.totals.comparable],
      ["New observations", coverage.comparable_with_new_observation ?? 0],
    ].forEach(([label, value]) => {
      const card = element("article", ""); card.append(element("span", "", label), element("strong", "", String(value))); coverageCards.append(card);
    });
    const strip = $("#locationCoverageStrip"); strip.replaceChildren();
    [
      ["Comparison", exactTime(history.comparison_at)],
      ["Current", exactTime(history.current_at)],
      ["No new observations", coverage.comparable_without_new_observation ?? 0],
      ["Unavailable / incomparable", coverage.unavailable_or_incomparable ?? 0],
    ].forEach(([label, value]) => {
      const item = element("div", ""); item.append(element("dt", "", label), element("dd", "", String(value))); strip.append(item);
    });
    $("#locationTaxonomyWindow").textContent = state.locationWindow;
    $("#locationFlowWindow").textContent = state.locationWindow;
    const levelSelect = $("#locationTaxonomyLevel"); if (levelSelect.value !== state.locationTaxonomyLevel) levelSelect.value = state.locationTaxonomyLevel;
    const sortSelect = $("#locationTaxonomySort"); if (sortSelect.value !== state.locationTaxonomySort) sortSelect.value = state.locationTaxonomySort;
    document.querySelectorAll("[data-taxonomy-mode]").forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.taxonomyMode === state.locationTaxonomyMode)));
    const overview = derive.deriveLocationTaxonomyOverview(history, state.symbols, {
      level: state.locationTaxonomyLevel, mode: state.locationTaxonomyMode, sort: state.locationTaxonomySort,
    });
    const selectedExists = overview.groups.some((group) => group.name === state.locationTaxonomySelection);
    if (!selectedExists) state.locationTaxonomySelection = overview.groups[0]?.name || null;
    const statusBits = [`${overview.groups.length} of ${overview.totalTaxonomies} taxonomies shown`];
    if (overview.unclassifiedComparable) statusBits.push(`${overview.unclassifiedComparable} comparable symbol${overview.unclassifiedComparable === 1 ? "" : "s"} lack ${state.locationTaxonomyLevel.replace("_", " ")} metadata`);
    if (overview.unknownDirectionComparable) statusBits.push(`${overview.unknownDirectionComparable} comparable symbol${overview.unknownDirectionComparable === 1 ? " has" : "s have"} unknown canonical direction`);
    $("#locationTaxonomyStatus").textContent = statusBits.join(" · ");
    const cards = $("#locationTaxonomyCards"); cards.replaceChildren();
    if (!overview.groups.length) cards.append(empty(state.locationTaxonomyMode === "movement" ? "No classified taxonomies moved in this window." : "No classified taxonomies are available."));
    overview.groups.forEach((group) => cards.append(locationTaxonomyCard(group)));
    const flowReport = derive.deriveLocationTaxonomyFlow(history, state.symbols, state.locationTaxonomyLevel, state.locationTaxonomySelection);
    if (state.locationFlowSelection && !flowReport.cells.some((cell) => cell.key === state.locationFlowSelection && cell.count)) state.locationFlowSelection = null;
    renderLocationFlow(flowReport);
    const memberReport = derive.deriveLocationTaxonomyMembers(history, state.symbols, state.locationTaxonomyLevel, state.locationTaxonomySelection);
    renderLocationContributors(flowReport, memberReport);
    syncLocationUrl();
  }

  function locationTaxonomyCard(group) {
    const button = element("button", "location-taxonomy-card");
    button.type = "button";
    button.setAttribute("aria-pressed", String(group.name === state.locationTaxonomySelection));
    button.setAttribute("aria-label", `${group.name}: ${group.comparable} comparable; ${group.lower} moved lower, ${group.unchanged} same bucket, ${group.higher} moved higher.`);
    const heading = element("span", "location-taxonomy-card-heading"); heading.append(element("strong", "", group.name), element("small", "", `${group.comparable} comparable`));
    const bar = element("span", "location-taxonomy-bar");
    [["lower", group.lower], ["unchanged", group.unchanged], ["higher", group.higher]].forEach(([direction, count]) => {
      const segment = element("i", direction); segment.style.flexGrow = String(count); segment.hidden = count === 0; bar.append(segment);
    });
    const percentage = (share) => share === null ? "—" : `${Math.round(share * 100)}%`;
    const counts = element("span", "location-taxonomy-counts");
    counts.append(
      element("span", "lower", `↓ ${group.lower} lower (${percentage(group.lower_share)})`),
      element("span", "same", `${group.unchanged} same`),
      element("span", "higher", `↑ ${group.higher} higher (${percentage(group.higher_share)})`),
    );
    button.append(heading, bar, counts);
    button.addEventListener("click", () => {
      state.locationTaxonomySelection = group.name;
      state.locationFlowSelection = null;
      state.locationSymbolFilter = "all";
      renderLocationDistribution();
    });
    return button;
  }

  function renderLocationFlow(report) {
    const name = state.locationTaxonomySelection || "No taxonomy selected";
    $("#locationFlowScope").textContent = state.locationTaxonomySelection
      ? `${name} · ${report.totals.comparable} comparable symbol${report.totals.comparable === 1 ? "" : "s"}`
      : "Select a taxonomy to inspect its endpoint flow.";
    $("#locationFlowLower").textContent = String(report.totals.lower);
    $("#locationFlowSame").textContent = String(report.totals.unchanged);
    $("#locationFlowHigher").textContent = String(report.totals.higher);
    const canvas = $("#locationFlowCanvas");
    locationFlowPaths = ui.drawBucketFlow(canvas, report, state.locationFlowSelection);
    const visibleCells = locationFlowPaths.map(({ cell }) => cell);
    const targets = $("#locationFlowTargets"); targets.replaceChildren();
    visibleCells.forEach((cell) => {
      const button = element("button", "visually-hidden", `${cell.fromLabel} to ${cell.toLabel}: ${cell.count} symbols`);
      button.type = "button"; button.setAttribute("aria-pressed", String(state.locationFlowSelection === cell.key));
      button.addEventListener("click", () => selectLocationFlow(cell)); targets.append(button);
    });
  }

  function selectLocationFlow(cell) {
    state.locationFlowSelection = cell.key;
    renderLocationDistribution();
    $("#locationContributorsHeading")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function renderLocationContributors(report, memberReport) {
    const cell = report.cells.find((item) => item.key === state.locationFlowSelection && item.count);
    const target = $("#locationContributorRows"); target.replaceChildren();
    const levelLabels = { sector: "Sector Symbols", industry: "Industry Symbols", asset_class: "Asset Class Symbols" };
    $("#locationContributorsHeading").textContent = levelLabels[state.locationTaxonomyLevel] || "Taxonomy Symbols";
    const totals = memberReport.totals;
    $("#locationFilterAllCount").textContent = String(totals.all);
    $("#locationFilterLowerCount").textContent = String(totals.lower);
    $("#locationFilterUnchangedCount").textContent = String(totals.unchanged);
    $("#locationFilterHigherCount").textContent = String(totals.higher);
    document.querySelectorAll("[data-location-symbol-filter]").forEach((button) => {
      button.setAttribute("aria-pressed", String(button.dataset.locationSymbolFilter === state.locationSymbolFilter));
      button.disabled = Boolean(cell);
    });
    $("#locationClearFlow").hidden = !cell;
    let members;
    if (cell) {
      members = cell.members;
      $("#locationContributorScope").textContent = `Selected flow: ${cell.fromLabel} → ${cell.toLabel} · ${cell.count} of ${totals.comparable} comparable · ${totals.all} total symbols`;
    } else {
      members = state.locationSymbolFilter === "all" ? memberReport.members : memberReport.members.filter((item) => item.direction === state.locationSymbolFilter);
      const filterLabels = { all: "All symbols", lower: "Moving lower", unchanged: "Unchanged", higher: "Moving higher" };
      $("#locationContributorScope").textContent = `${filterLabels[state.locationSymbolFilter]} · ${members.length} shown · ${totals.comparable} comparable · ${totals.all} total symbols`;
    }
    if (!members.length) {
      const row = element("tr", ""); const data = element("td", "location-contributors-empty", state.locationTaxonomySelection ? "No symbols match this filter." : "Select a taxonomy to inspect its symbols."); data.colSpan = 6; row.append(data); target.append(row); return;
    }
    members.forEach((item) => {
      const row = element("tr", "");
      const symbol = element("td", "", item.symbol); symbol.dataset.label = "Symbol";
      const previous = element("td", "", item.start_location_label || "—"); previous.dataset.label = "Previous";
      const current = element("td", "", item.current_location_label || "—"); current.dataset.label = "Current";
      const movementLabels = { lower: "Lower", unchanged: "Same", higher: "Higher", unavailable: "Unavailable" };
      const movement = element("td", `location-movement ${item.direction || "unavailable"}`, movementLabels[item.direction] || "Unavailable"); movement.dataset.label = "Movement";
      const freshness = element("td", ""); freshness.dataset.label = "Observation freshness";
      if (item.comparable) freshness.append(element("strong", item.has_new_observation ? "is-fresh" : "", item.has_new_observation ? `New observation inside ${state.locationWindow}` : `No new observation inside ${state.locationWindow}`), element("small", "", `${exactTime(item.comparison_observed_at)} → ${exactTime(item.current_observed_at)}`));
      else freshness.append(element("strong", "", "Comparison unavailable"), element("small", "", item.current_observed_at ? `Current · ${exactTime(item.current_observed_at)}` : "No canonical observation"));
      const open = element("td", ""); open.append(symbolLink(item.symbol, "Open details"));
      row.append(symbol, previous, current, movement, freshness, open); target.append(row);
    });
  }
  async function loadLocationHistory(window) {
    state.locationWindow = window;
    state.locationFlowSelection = null;
    $("#locationTaxonomyStatus").textContent = `Loading ${window} canonical history…`;
    document.querySelectorAll("[data-location-window]").forEach((button) => {
      button.disabled = true;
      button.setAttribute("aria-pressed", String(button.dataset.locationWindow === window));
    });
    try {
      const response = await fetch(`/api/location-distribution/history?window=${encodeURIComponent(window)}`, { cache: "no-store" });
      if (!response.ok) throw new Error("Unable to load canonical location history.");
      state.locationHistory = await response.json();
      renderLocationDistribution();
    } catch (error) {
      $("#locationTaxonomyStatus").textContent = error.message || "Unable to load canonical location history.";
    } finally {
      document.querySelectorAll("[data-location-window]").forEach((button) => { button.disabled = false; });
    }
  }
  function summaryArticle(label, value) { const node = element("article", ""); node.append(element("span", "", label), element("strong", "", String(value))); return node; }
  async function loadPeerContext() {
    const group = selectedGroup();
    if (!group) { renderPeerContext(null); return; }
    const key = `${group.id}:${state.peerWindow}`;
    state.peerContextKey = null;
    renderPeerContext(group);
    const [groupResponse, historyResponse, pressureResponse] = await Promise.all([
      fetch(`/api/groups/${encodeURIComponent(group.id)}`, { cache: "no-store" }),
      fetch(`/api/location-distribution/history?window=${encodeURIComponent(state.peerWindow)}`, { cache: "no-store" }),
      fetch(`/api/groups/${encodeURIComponent(group.id)}/peer-pressure?window=${encodeURIComponent(state.peerWindow)}`, { cache: "no-store" }),
    ]);
    if (!groupResponse.ok || !historyResponse.ok || !pressureResponse.ok) throw new Error("Unable to load peer context.");
    const [groupReport, history, pressure] = await Promise.all([
      groupResponse.json(), historyResponse.json(), pressureResponse.json(),
    ]);
    if (`${selectedGroup()?.id}:${state.peerWindow}` !== key) return;
    state.groups = state.groups.map((item) => (
      String(item.id) === String(groupReport.id) ? groupReport : item
    ));
    state.peerLocationHistory = history;
    state.peerPressure = pressure;
    state.peerContextKey = key;
    renderPeerContext(selectedGroup());
  }

  const RETIRED_PRESSURE_EVENT_TYPES = new Set([
    "CURRENT_PRESSURE_CHANGED",
    "POST_ACTIVATION_PRESSURE_CHANGED",
  ]);

  function renderEventHistoryTable(events, target, emptyMessage) {
    if (!events.length) {
      target.replaceChildren(empty(emptyMessage));
      return;
    }
    const table = element("table", "event-history-table");
    const head = element("thead", "");
    head.innerHTML = "<tr><th>Date (New York)</th><th>Symbol</th><th>Event</th><th>Details</th><th aria-label=\"Open\"></th></tr>";
    const body = element("tbody", "");
    events.forEach((event) => {
      const row = element("tr", "");
      const eventCell = element("td", "");
      const tone = event.event_type === "CURRENT_PRESSURE_CHANGED"
        ? (event.current_state === "UP" ? "higher" : event.current_state === "DOWN" ? "lower" : "neutral")
        : event.event_type === "POST_ACTIVATION_PRESSURE_CHANGED" ? "cumulative"
          : event.event_type === "MRZ_NEAR_MISS" ? "near-miss" : "authority";
      eventCell.append(element("span", `event-type-chip ${tone}`, derive.eventLabel(event)));
      const details = event.event_type === "CURRENT_PRESSURE_CHANGED"
        ? `${event.details || event.body} · ${event.previous_state_label || event.previous_state} → ${event.current_state_label || event.current_state}`
        : event.event_type === "POST_ACTIVATION_PRESSURE_CHANGED"
          ? `Historical cumulative bias · ${event.body}`
          : event.body;
      const time = element("time", "", exactTime(event.occurred_at));
      time.dateTime = event.occurred_at || "";
      const timeCell = element("td", ""); timeCell.append(time);
      const detailCell = element("td", "event-history-details");
      detailCell.append(element("span", "", details || "Canonical event"));
      if (event.event_type === "CURRENT_PRESSURE_CHANGED") detailCell.append(element("small", "", `Trigger ${event.source_trigger_event_id} · Lifecycle ${event.lifecycle_activation_event_id}`));
      const open = element("td", "");
      if (event.event_type?.includes("MSS") && event.destination?.startsWith("/mrz/symbols?")) {
        const exact = element("a", "radar3-link", "Open");
        exact.href = event.destination;
        open.append(exact);
      } else open.append(symbolLink(event.symbol, "Open"));
      row.append(timeCell, element("td", "event-symbol", event.symbol), eventCell, detailCell, open);
      body.append(row);
    });
    table.append(head, body);
    target.replaceChildren(table);
  }

  function renderEvents() {
    const target = $("#eventsList");
    if (!target) return;
    const filter = $("#eventTypeFilter")?.value || "all";
    const symbolQuery = $("#eventSymbolSearch")?.value.trim().toUpperCase() || "";
    const events = state.events.filter((event) => (
      !RETIRED_PRESSURE_EVENT_TYPES.has(event.event_type)
      && (filter === "all" || event.event_type === filter)
      && (!symbolQuery || String(event.symbol || "").toUpperCase().includes(symbolQuery))
    ));
    renderEventHistoryTable(events, target, symbolQuery
      ? `No events found for symbols matching “${symbolQuery}”.`
      : "No operational events match the selected type.");
  }

  function openWatchlistDialog(group = null) {
    state.editingGroupId = group?.id || null;
    $("#watchlistDialogTitle").textContent = group ? `Edit ${group.name}` : "New watchlist";
    $("#watchlistName").value = group?.name || "";
    $("#deleteWatchlistButton").hidden = !group;
    $("#watchlistFormError").hidden = true;
    const selected = new Set(group?.members || []);
    const choices = $("#watchlistSymbolChoices"); choices.replaceChildren();
    state.symbols.forEach((symbol) => {
      const label = element("label", ""); const input = document.createElement("input"); input.type = "checkbox"; input.value = symbol.symbol; input.checked = selected.has(symbol.symbol); label.append(input, document.createTextNode(symbol.symbol)); choices.append(label);
    });
    $("#watchlistDialog").showModal();
  }
  async function saveWatchlist(event) {
    event.preventDefault();
    if (event.submitter?.value === "cancel") { $("#watchlistDialog").close(); return; }
    const members = [...document.querySelectorAll("#watchlistSymbolChoices input:checked")].map((input) => input.value);
    const payload = { name: $("#watchlistName").value.trim(), members };
    if (!payload.name || members.length === 0) { $("#watchlistFormError").textContent = "Add a name and at least one symbol."; $("#watchlistFormError").hidden = false; return; }
    const editing = state.editingGroupId !== null;
    const url = editing ? `/api/groups/${state.editingGroupId}` : "/api/groups";
    const response = await fetch(url, { method: editing ? "PUT" : "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    if (!response.ok) { const body = await response.json().catch(() => ({})); $("#watchlistFormError").textContent = body.detail || "Unable to save watchlist."; $("#watchlistFormError").hidden = false; return; }
    const saved = await response.json();
    state.selectedGroupId = String(saved.id);
    $("#watchlistDialog").close();
    await refreshGroups();
  }
  async function deleteWatchlist() {
    const group = selectedGroup();
    if (!group || !globalObject.confirm(`Delete ${group.name}? Canonical EDGE events and symbol monitoring are unaffected.`)) return;
    const response = await fetch(`/api/groups/${group.id}`, { method: "DELETE" });
    if (!response.ok) throw new Error("Unable to delete watchlist.");
    $("#watchlistDialog").close(); state.selectedGroupId = "all"; await refreshGroups();
  }
  async function refreshGroups() {
    const response = await fetch("/api/groups", { cache: "no-store" });
    if (!response.ok) throw new Error("Unable to load watchlists.");
    state.groups = (await response.json()).groups || [];
    if (state.groups.length === 1 && state.selectedGroupId === "all") state.selectedGroupId = String(state.groups[0].id);
    renderAll();
  }

  function renderPreferences() {
    const prefs = state.preferences;
    if (!prefs) return;
    const scope = document.querySelector(`input[name="alertScope"][value="${prefs.alert_scope}"]`);
    if (scope) scope.checked = true;
    const activation = $("#prefActivation");
    const migration = $("#prefMigration");
    const nearMiss = $("#prefNearMiss");
    const structuralDevelopment = $("#prefStructuralDevelopment");
    if (activation) activation.checked = prefs.activation_enabled;
    if (migration) migration.checked = prefs.migration_enabled;
    if (nearMiss) nearMiss.checked = prefs.near_miss_enabled;
    if (structuralDevelopment) {
      structuralDevelopment.checked = prefs.structural_development_enabled;
      structuralDevelopment.disabled = !prefs.structural_development_available;
    }
    const stdev = $("#prefStdev");
    stdev.checked = prefs.stdev_enabled ?? false;
    $("#prefStdevOptions").hidden = !stdev.checked;
    $("#prefStdevRoute").value = prefs.stdev_route ?? "all";
    $("#prefStdevTimeframe").value = prefs.stdev_timeframe ?? "W";
    $("#prefStdevDepth").value = prefs.stdev_depth ?? 2;
    const mss = $("#prefMss");
    if (mss) mss.checked = prefs.mss_enabled;
    const structuralHelp = $("#prefStructuralDevelopmentHelp");
    if (structuralHelp) structuralHelp.textContent = prefs.structural_development_available
      ? "Meaningful changes in MRZ migration structure. Opt in to new live developments only."
      : "Meaningful changes in MRZ migration structure. Pending structural detector validation.";
  }
  async function savePreferences(event) {
    event.preventDefault();
    $("#alertPreferencesError").hidden = true;
    $("#alertPreferencesSaved").textContent = "";
    const selectedScope = document.querySelector('input[name="alertScope"]:checked');
    const payload = {
      alert_scope: selectedScope?.value || "ALL_SYMBOLS",
      activation_enabled: $("#prefActivation")?.checked ?? false,
      migration_enabled: $("#prefMigration")?.checked ?? false,
      mss_enabled: $("#prefMss")?.checked ?? false,
      stdev_enabled: $("#prefStdev").checked,
      stdev_route: $("#prefStdevRoute").value,
      stdev_timeframe: $("#prefStdevTimeframe").value,
      stdev_depth: Number($("#prefStdevDepth").value),
      pressure_enabled: false,
      near_miss_enabled: $("#prefNearMiss")?.checked ?? false,
      structural_transition_enabled: state.preferences?.structural_transition_enabled ?? false,
      structural_development_enabled: !$("#prefStructuralDevelopment")?.disabled
        && ($("#prefStructuralDevelopment")?.checked ?? false),
    };
    const response = await fetch("/api/notifications/preferences", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    if (!response.ok) { $("#alertPreferencesError").textContent = "Unable to save alert preferences."; $("#alertPreferencesError").hidden = false; return; }
    state.preferences = await response.json(); renderPreferences(); $("#alertPreferencesSaved").textContent = "Preferences saved.";
  }

  function renderAll() {
    const attention = derive.deriveAttention(state.events, state.groups);
    renderOverview(attention); renderAttention(attention); renderSymbolOptions(); renderLocationDistribution(); renderEvents(); renderPreferences();
  }
  async function initialize() {
    const startupParams = new URLSearchParams(globalObject.location.search);
    if (startupParams.get("chart_only") === "1") document.body.dataset.chartOnly = "migration-path";
    activateRoute();
    configureSymbolReturnNavigation();
    configureEventsReturnNavigation();
    if (routeName() === "events") {
      const eventSearch = new URLSearchParams(globalObject.location.search);
      const requestedSymbol = eventSearch.get("symbol");
      if (requestedSymbol) $("#eventSymbolSearch").value = requestedSymbol;
      $("#eventTypeFilter").value = derive.eventHistoryFilterFromSearch(
        globalObject.location.search,
      );
    }
    if (routeName() === "location-distribution") restoreLocationStateFromUrl();
    if (routeName() === "watchlists") {
      await globalObject.edgeGroupEvidence.mount();
      $("#workspaceStatus").hidden = true;
      return;
    }
    try {
      const needsLocationHistory = routeName() === "location-distribution";
      const [symbolsResponse, groupsResponse, eventsResponse, preferencesResponse, locationHistoryResponse] = await Promise.all([
        fetch("/api/symbols", { cache: "no-store" }), fetch("/api/groups", { cache: "no-store" }), fetch("/api/mrz/events?limit=500", { cache: "no-store" }), fetch("/api/notifications/preferences", { cache: "no-store" }), needsLocationHistory ? fetch(`/api/location-distribution/history?window=${state.locationWindow}`, { cache: "no-store" }) : Promise.resolve(null),
      ]);
      if (![symbolsResponse, groupsResponse, eventsResponse, preferencesResponse, locationHistoryResponse].filter(Boolean).every((response) => response.ok)) throw new Error("One or more MRZ workspace sources are unavailable.");
      state.symbolPayload = await symbolsResponse.json(); state.symbols = state.symbolPayload.symbols || [];
      state.groups = (await groupsResponse.json()).groups || [];
      state.events = (await eventsResponse.json()).events || [];
      state.preferences = await preferencesResponse.json();
      state.locationHistory = locationHistoryResponse ? await locationHistoryResponse.json() : null;
      if (state.groups.length === 1) state.selectedGroupId = String(state.groups[0].id);
      renderAll();
      $("#workspaceStatus").hidden = true;
      if (routeName() !== "symbols" || !startupParams.has("symbol")) ui.restoreScroll();
    } catch (error) { $("#workspaceStatus").textContent = error.message || "Unable to load MRZ workspace."; $("#workspaceStatus").classList.add("error"); }
  }

  $("#newWatchlistButton")?.addEventListener("click", () => openWatchlistDialog());
  $("#editWatchlistButton")?.addEventListener("click", () => openWatchlistDialog(selectedGroup()));
  $("#watchlistForm")?.addEventListener("submit", (event) => saveWatchlist(event).catch(showError));
  $("#deleteWatchlistButton")?.addEventListener("click", () => deleteWatchlist().catch(showError));
  configureSymbolMapSplit();
  $("#symbolSelect")?.addEventListener("change", (event) => {
    const symbol = event.target.value;
    const changes = Object.fromEntries([...ui.identityKeys, "checkpoint", "as_known_at", "development", "breadth_category", "focus", "migration_event", "migration_start", "migration_size", "migration_price_zoom", "map_view_start", "map_view_end"].map((key) => [key, null]));
    ui.visit(ui.updatePath(ui.currentPath(), { ...changes, symbol }));
    loadSymbolDetail(symbol).catch(showError);
  });
  globalObject.addEventListener("popstate", () => {
    if (routeName() !== "symbols") return;
    configureSymbolReturnNavigation();
    renderSymbolOptions();
  });
  document.querySelectorAll("[data-peer-window]").forEach((button) => button.addEventListener("click", () => {
    state.peerWindow = button.dataset.peerWindow;
    state.peerSelection = null;
    loadPeerContext().catch(showError);
  }));
  $("#peerContextDrilldownClose")?.addEventListener("click", () => {
    state.peerSelection = null;
    renderPeerContext(selectedGroup());
  });
  $("#symbolBoardSort")?.addEventListener("change", (event) => {
    state.symbolBoardSort = derive.persistSymbolBoardSort(
      globalObject.localStorage,
      event.target.value,
    );
    renderSymbolBoard(
      derive.symbolsForWatchlist(state.symbols, state.groups, state.selectedGroupId),
    );
  });
  document.querySelectorAll("[data-location-window]").forEach((button) => button.addEventListener("click", () => loadLocationHistory(button.dataset.locationWindow)));
  document.querySelectorAll("[data-taxonomy-mode]").forEach((button) => button.addEventListener("click", () => {
    state.locationTaxonomyMode = button.dataset.taxonomyMode;
    renderLocationDistribution();
  }));
  $("#locationTaxonomyLevel")?.addEventListener("change", (event) => {
    state.locationTaxonomyLevel = event.target.value; state.locationTaxonomySelection = null; state.locationFlowSelection = null; state.locationSymbolFilter = "all"; renderLocationDistribution();
  });
  $("#locationTaxonomySort")?.addEventListener("change", (event) => {
    state.locationTaxonomySort = event.target.value; renderLocationDistribution();
  });
  document.querySelectorAll("[data-location-symbol-filter]").forEach((button) => button.addEventListener("click", () => {
    if (state.locationFlowSelection) return;
    state.locationSymbolFilter = button.dataset.locationSymbolFilter;
    renderLocationDistribution();
  }));
  $("#locationClearFlow")?.addEventListener("click", () => {
    state.locationFlowSelection = null;
    state.locationSymbolFilter = "all";
    renderLocationDistribution();
  });
  $("#locationFlowCanvas")?.addEventListener("mousemove", (event) => {
    const canvas = event.currentTarget; const bounds = canvas.getBoundingClientRect();
    const x = (event.clientX - bounds.left) * canvas.width / bounds.width; const y = (event.clientY - bounds.top) * canvas.height / bounds.height;
    const context = canvas.getContext("2d");
    const hit = [...locationFlowPaths].reverse().find((item) => { context.lineWidth = item.lineWidth; return context.isPointInStroke(item.path, x, y); });
    canvas.style.cursor = hit ? "pointer" : "default";
    const tooltip = $("#locationFlowTooltip");
    if (!hit) { tooltip.hidden = true; return; }
    tooltip.textContent = `${hit.cell.fromLabel} → ${hit.cell.toLabel} · ${hit.cell.count} symbol${hit.cell.count === 1 ? "" : "s"}`;
    tooltip.style.left = `${event.clientX - bounds.left + 12}px`; tooltip.style.top = `${event.clientY - bounds.top + 12}px`; tooltip.hidden = false;
  });
  $("#locationFlowCanvas")?.addEventListener("mouseleave", () => { $("#locationFlowTooltip").hidden = true; });
  $("#locationFlowCanvas")?.addEventListener("click", (event) => {
    const canvas = event.currentTarget; const bounds = canvas.getBoundingClientRect();
    const x = (event.clientX - bounds.left) * canvas.width / bounds.width; const y = (event.clientY - bounds.top) * canvas.height / bounds.height;
    const context = canvas.getContext("2d");
    const hit = [...locationFlowPaths].reverse().find((item) => { context.lineWidth = item.lineWidth; return context.isPointInStroke(item.path, x, y); });
    if (hit) selectLocationFlow(hit.cell);
  });
  $("#eventTypeFilter")?.addEventListener("change", renderEvents);
  $("#eventSymbolSearch")?.addEventListener("input", renderEvents);
  $("#prefStdev")?.addEventListener("change", (event) => {
    $("#prefStdevOptions").hidden = !event.currentTarget.checked;
  });
  $("#alertPreferencesForm")?.addEventListener("submit", (event) => savePreferences(event).catch(showError));
  function showError(error) { $("#workspaceStatus").hidden = false; $("#workspaceStatus").textContent = error.message || "The request could not be completed."; $("#workspaceStatus").classList.add("error"); }
  document.addEventListener("DOMContentLoaded", initialize, { once: true });
}(globalThis));
