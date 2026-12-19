(function initializeGroupRadarView(globalObject) {
  "use strict";

  const categories = ["NM", "ACT", "MRZ", "SD", "MSS"];
  const eventKinds = { NM: "MRZ_NEAR_MISS", ACT: "MRZ_ACTIVATED", MRZ: "MRZ_MIGRATED", SD: "STDEV_OBSERVATION" };
  const trackerKeys = { NM: "near_miss", ACT: "activation", MRZ: "mrz" };
  const breadthLabels = { HH: "Higher High", HL: "Higher Low", LH: "Lower High", LL: "Lower Low", EH: "Equal High", EL: "Equal Low" };
  const biasLabels = { BUY: "Bullish", SELL: "Bearish" };
  const directions = Object.keys(biasLabels);
  const migrationLabels = ["Ascending", "Descending", "Transitional", "Undetermined"];
  const ipdaLabels = ["Premium", "Equilibrium", "Discount", "Unavailable"];
  const ui = globalObject.edgeInterface;

  const flowBuckets = [
    ["deep_discount", "DD", "Deep Discount"], ["shallow_discount", "SD", "Shallow Discount"],
    ["at_eqm", "E", "Equilibrium"], ["shallow_premium", "SP", "Shallow Premium"],
    ["deep_premium", "DP", "Deep Premium"],
  ];
  const flowAbbreviations = new Map(flowBuckets.map(([key, abbreviation]) => [key, abbreviation]));

  function flowCoverage(flow, total) {
    if (!flow) return "Location evidence unavailable";
    const { higher, lower, unchanged, unavailable } = flow.summary;
    return `${total - unavailable}/${total} evaluated · ${higher} higher · ${lower} lower · ${unchanged} unchanged · ${unavailable} unavailable · ${flow.baseline_unavailable} missing baseline · ${flow.current_unavailable} without fresh current evidence`;
  }

  function element(tag, className, text) {
    const node = globalObject.document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function button(label, className, action, key) {
    const control = element("button", className, label);
    control.type = "button";
    control.disabled = !action;
    if (action) control.addEventListener("click", action);
    if (key) control.dataset.radarTrigger = key;
    return control;
  }

  function trackerCount(overview, category, groupId) {
    if (category === "SD") return stdevScope(overview, groupId)?.count ?? null;
    if (category === "MSS") {
      return (groupId == null ? overview.radar_mss?.count : overview.radar_mss?.groups?.[groupId]) ?? null;
    }
    const counts = overview.radar_tracker?.groups;
    if (!trackerKeys[category] || !counts) return null;
    if (groupId != null) return counts[groupId]?.[category] ?? null;
    if (overview.groups.some((group) => counts[group.id]?.[category] == null)) return null;
    return overview.activity_summary?.tracker_event_breakdown?.[trackerKeys[category]] ?? null;
  }

  function trackerRows(overview, category, groupId) {
    if (category === "SD") return (overview.radar_stdev?.records || []).filter((record) =>
      groupId == null || record.group_ids.includes(String(groupId)));
    if (category === "MSS") return (overview.radar_mss?.records || []).filter((record) =>
      groupId == null || record.group_ids.includes(String(groupId)));
    return (overview.radar_tracker?.records || []).filter((record) =>
      record.category === category && (groupId == null || record.group_ids.includes(String(groupId))));
  }

  function stdevScope(overview, groupId, symbol) {
    const stdev = overview.radar_stdev;
    return symbol ? stdev?.symbols[symbol] : groupId == null ? stdev : stdev?.groups[groupId];
  }

  function groupOpportunity(data, groupId) {
    return data?.groups.find((group) => String(group.group_id) === String(groupId));
  }

  function opportunityRows(data, direction, groupId = null) {
    if (!directions.includes(direction)) return [];
    return (groupId == null ? data?.unique_symbols[direction]
      : groupOpportunity(data, groupId)?.qualifying_members[direction]) || [];
  }

  // Adapt the current read contract to the existing Radar cards and drawers.
  const mssTrackerCategories = ["BUY", "SELL", "BUY_INV", "SELL_INV"];
  const mssTrackerLabel = (category) => category.replace("_INV", " INV");

  function independentReadout(readout, savedGroups) {
    const memberships = new Map(savedGroups.map(group => [String(group.id), group]));
    const unique = { BUY: new Map(), SELL: new Map() };
    const tracker = new Map();
    const allMembers = new Set();
    const active = new Set();
    const withheld = new Map();
    const noHistory = new Set();
    const groups = readout.groups.map(group => {
      const id = String(group.group_id);
      const label = { id, name: memberships.get(id)?.name || group.name };
      const qualifying_members = {};
      const breadth = {};
      Object.values(group.members).forEach(member => {
        allMembers.add(member.symbol);
        if (member.coverage?.status === "no_mrz_history") noHistory.add(member.symbol);
      });
      for (const symbol of group.reconciliation_members) {
        if (!withheld.has(symbol)) withheld.set(symbol, {symbol, groups: [], coverage: group.members[symbol]?.coverage});
        withheld.get(symbol).groups.push(label);
      }
      for (const event of group.tracker_events) {
        if (!tracker.has(event.event_id)) tracker.set(event.event_id, {
          ...event, unified: true, groups: [], group_ids: [],
          pivot_type: event.broken_pivot.classification,
          pivot_midpoint: event.broken_pivot.midpoint, migration_midpoint: event.trigger.midpoint,
        });
        const record = tracker.get(event.event_id);
        record.groups.push(label); record.group_ids.push(id);
      }
      for (const direction of directions) {
        const count = group.intact_symbol_counts[direction];
        breadth[direction] = {verified_count: count, denominator: group.member_count,
          percentage: group.member_count ? Math.round(100 * count / group.member_count) : 0};
        qualifying_members[direction] = group.intact_members[direction].map(member => {
          const row = {...member, groups: [label], unified: true, independent: true};
          active.add(member.symbol);
          const prior = unique[direction].get(member.canonical_instrument_id);
          if (prior) prior.groups.push(label);
          else unique[direction].set(member.canonical_instrument_id, {...row, groups: [label]});
          return row;
        });
      }
      const count = Object.values(group.members).filter(member => Object.values(member.intact_counts).some(Boolean)).length;
      const warming = Object.values(group.members).filter(member => member.coverage?.status === "no_mrz_history").length;
      const heldInactive = group.reconciliation_members.filter(symbol => !Object.values(group.members[symbol].intact_counts).some(Boolean)).length;
      const coverage = {verified_active: count, verified_inactive: group.member_count - count - heldInactive - warming,
        unavailable: 0, warming_up: warming, reconciliation: heldInactive, partial_reconciliation: group.reconciliation_members.length - heldInactive};
      return {...group, breadth, qualifying_members, coverage, evaluation: Object.values(group.members)};
    });
    return {...readout, unified: true, independent: true, groups, coverage_complete: !withheld.size && !noHistory.size,
      coverage: {verified_active: active.size, verified_inactive: allMembers.size - active.size - [...withheld.keys()].filter(symbol=>!active.has(symbol)).length - noHistory.size,
        unavailable: 0, warming_up: noHistory.size, reconciliation: [...withheld.keys()].filter(symbol=>!active.has(symbol)).length,
        partial_reconciliation: [...withheld.keys()].filter(symbol=>active.has(symbol)).length},
      reconciliation: [...withheld.values()],
      buy_groups: readout.intact_groups.BUY, sell_groups: readout.intact_groups.SELL,
      buy_unique_symbols: readout.intact_unique_symbols.BUY, sell_unique_symbols: readout.intact_unique_symbols.SELL,
      unique_symbols: Object.fromEntries(directions.map(direction => [direction, [...unique[direction].values()]])),
      tracker: {count: readout.tracker_total, records: [...tracker.values()], signalCounts: readout.tracker_counts,
        groups: Object.fromEntries(groups.map(group => [String(group.group_id), group.tracker_total]))}};
  }

  function unifiedReadout(readout, savedGroups) {
    if (readout.intact_unique_symbols) return independentReadout(readout, savedGroups);
    const names = new Map(savedGroups.map(({ id, name }) => [String(id), name]));
    const membership = new Map(savedGroups.map(({ id, members }) => [String(id), members]));
    const unique = { BUY: new Map(), SELL: new Map() };
    const events = new Map();
    const withheld = new Map();
    const allMembers = new Set();
    const withOpportunity = new Set();
    const coverageFor = (members, active, held) => ({
      verified_active: active, verified_inactive: members - active - held,
      unavailable: 0, warming_up: 0, reconciliation: held,
    });
    const groups = readout.groups.map((group) => {
      const id = String(group.group_id);
      const members = membership.get(id) || [];
      members.forEach((symbol) => allMembers.add(symbol));
      const label = { id, name: names.get(id) || group.name };
      for (const symbol of group.reconciliation_members) {
        if (!withheld.has(symbol)) withheld.set(symbol, { symbol, groups: [] });
        withheld.get(symbol).groups.push(label);
      }
      for (const event of group.mss_events) {
        if (!events.has(event.mss_id)) events.set(event.mss_id, {
          ...event, unified: true, pivot_type: event.broken_pivot.classification,
          pivot_midpoint: event.broken_pivot.midpoint, migration_midpoint: event.trigger.midpoint,
          groups: [], group_ids: [],
        });
        const row = events.get(event.mss_id);
        row.groups.push(label);
        row.group_ids.push(id);
      }
      const qualifying_members = {};
      const breadth = {};
      const evaluation = [];
      for (const direction of directions) {
        const count = group.opportunity_counts[direction];
        breadth[direction] = { verified_count: count, denominator: group.member_count,
          percentage: group.member_count ? Math.round(100 * count / group.member_count) : 0 };
        qualifying_members[direction] = group.qualifying_members[direction].map((life) => {
          const origin = new Map(life.transitions.filter((item) => item.mss_id)
            .map((item) => [item.mss_id, item.migration]));
          const row = { ...life, unified: true, groups: [label], supports: life.supports.map((support) => ({
            ...support, unified: true, symbol: life.symbol,
            event_type: direction === "BUY" ? "BULLISH_MSS" : "BEARISH_MSS",
            occurred_at: origin.get(support.mss_id)?.occurred_at,
          })) };
          withOpportunity.add(life.symbol);
          const combined = unique[direction].get(life.opportunity_id);
          if (combined) combined.groups.push(label);
          else unique[direction].set(life.opportunity_id, { ...row, groups: [label] });
          evaluation.push({ symbol: life.symbol, current_opportunity: row });
          return row;
        });
      }
      return { ...group, breadth, qualifying_members, evaluation,
        coverage: coverageFor(group.member_count, evaluation.length, group.reconciliation_members.length) };
    });
    const records = readout.mss_events.map((event) => events.get(event.mss_id));
    const signalCounts = mssDirectionCounts(records);
    return { ...readout, unified: true, groups, coverage_complete: !withheld.size,
      coverage: coverageFor(allMembers.size, withOpportunity.size, withheld.size),
      reconciliation: [...withheld.values()],
      unique_symbols: Object.fromEntries(directions.map((direction) => [direction, [...unique[direction].values()]])),
      tracker: { count: readout.mss_count, records, signalCounts,
        groups: Object.fromEntries(groups.map((group) => [String(group.group_id), group.mss_count])) },
    };
  }

  function mssDirectionCounts(records) {
    const counts = { BUY: 0, SELL: 0 };
    for (const row of records) {
      const key = row.category || row.direction;
      counts[key] = (counts[key] || 0) + 1;
    }
    return counts;
  }

  function mssRowTone(counts) {
    if (counts.BUY && counts.SELL) return "radar-mss-mixed";
    if (counts.BUY) return "radar-mss-buy";
    if (counts.SELL) return "radar-mss-sell";
    return "";
  }

  function mssTrackerDisplay(count) {
    if (count == null) return "unavailable";
    return count > 0 ? "activity" : "zero";
  }

  function mssBadges(count, signals, options, groupId, symbol) {
    const scope = { type: "tracker", category: "MSS", groupId, ...(symbol && { symbol }) };
    const base = `tracker:${groupId}${symbol ? `:${symbol}` : ""}:MSS`;
    const display = mssTrackerDisplay(count);
    if (display === "zero") return [];
    if (display === "unavailable") return [trackerButton("MSS", null, null, base, true)];
    return mssTrackerCategories.filter((direction) => signals[direction]).map((direction) => {
      const arrow = direction.endsWith("_INV") ? "" : direction === "BUY" ? "↑ " : "↓ ";
      const control = button(`${arrow}${mssTrackerLabel(direction)} ${signals[direction]}`,
        `radar3-tracker is-badge radar-mss-badge tone-${direction.endsWith("_INV") ? "inv" : direction.toLowerCase()}`,
        () => options.onDrawer({ ...scope, direction }), `${base}:${direction}`);
      control.setAttribute("aria-haspopup", "dialog");
      control.setAttribute("aria-expanded", String(options.drawer?.type === scope.type
        && options.drawer.category === scope.category && options.drawer.groupId === groupId
        && (options.drawer.symbol || null) === (symbol || null) && options.drawer.direction === direction));
      return control;
    });
  }

  function verifiedCoverage(coverage) {
    return (coverage?.verified_active || 0) + (coverage?.verified_inactive || 0);
  }

  function coverageText(coverage) {
    if (!coverage) return "Active MSS coverage unavailable";
    const verified = verifiedCoverage(coverage);
    const counts = [[coverage.warming_up, "warming up"], [coverage.unavailable, "unavailable"],
      [coverage.reconciliation, "requiring reconciliation"]];
    const total = verified + counts.reduce((sum, [count]) => sum + count, 0);
    return [verified ? `${verified}/${total} verified` : "Evaluation unavailable",
      ...counts.filter(([count]) => count > 0).map(([count, label]) => `${count} ${label}`),
      ...(coverage.partial_reconciliation ? [`${coverage.partial_reconciliation} with partial reconciliation`] : [])].join(" · ");
  }

  function activeFilter(overview, filter, opportunities) {
    if (filter?.startsWith("event:")) {
      const category = filter.slice(6);
      if (trackerCount(overview, category) !== null) return filter;
    }
    if (filter?.startsWith("route:") && verifiedCoverage(opportunities?.coverage) && directions.includes(filter.slice(6))) {
      return filter;
    }
    return "all";
  }

  function filteredGroups(groups, overview, filter, opportunities) {
    if (filter.startsWith("event:")) return groups.filter((group) => trackerCount(overview, filter.slice(6), group.id) > 0);
    if (filter.startsWith("route:")) {
      return groups.filter((group) => groupOpportunity(opportunities, group.id)?.breadth[filter.slice(6)]?.verified_count > 0);
    }
    return groups;
  }

  function searchedGroups(groups, savedGroups, search) {
    const term = search.trim().toLowerCase();
    if (!term) return groups;
    const membership = new Map(savedGroups.map(({ id, members }) => [String(id), members]));
    return groups.filter((group) => group.name.toLowerCase().includes(term)
      || membership.get(String(group.id))?.some((symbol) => symbol.toLowerCase() === term));
  }

  function labelFilter(filter) {
    if (filter.startsWith("route:")) return `${biasLabels[filter.slice(6)]} Groups`;
    if (filter.startsWith("event:")) return ui.trackerLabel(filter.slice(6));
    return "All Groups";
  }

  function distribution(counts, labels) {
    if (!counts || counts.some((count) => !Number.isInteger(count) || count < 0)) {
      return ui.indicator(null, "radar3-muted");
    }
    const wrap = element("div", "radar3-distribution");
    const total = counts.reduce((sum, count) => sum + count, 0);
    if (total === 0) return ui.indicator("No members", "radar3-muted");
    const pairs = labels.map((label, index) => `${label} ${counts[index]}`);
    const bar = ui.distribution(pairs.join(", "), "radar3-bar");
    counts.forEach((count, index) => {
      const segment = element("span", `tone-${labels[index].toLowerCase()}`);
      segment.style.flexGrow = String(count);
      segment.title = pairs[index];
      if (count) bar.append(segment);
    });
    const text = counts.length === 4 && labels === ipdaLabels
      ? `${counts.slice(0, 3).join(" / ")}${counts[3] ? ` · ${counts[3]} unavailable` : ""}`
      : counts.join(" / ");
    wrap.append(bar, element("small", "", text));
    return wrap;
  }

  function ipdaCounts(group) {
    const ipda = group.structural?.current_distribution;
    return ipda ? [ipda.deep_premium + ipda.shallow_premium, ipda.at_eqm,
      ipda.deep_discount + ipda.shallow_discount, ipda.unavailable] : null;
  }

  function migrationCounts(group) {
    return group.migration_structure
      ? migrationLabels.map((key) => group.migration_structure[key.toLowerCase()]) : null;
  }

  function trackerButton(category, count, onOpen, key, compact = false, selected = false, routeCounts = null) {
    const full = ui.trackerLabel(category) || "Migration Structure Shift";
    const metric = button("", `radar3-tracker tone-${category.toLowerCase()}${compact ? " is-badge" : ""}`, count > 0 || category === "SD" ? onOpen : null, key);
    metric.append(element("span", "", ui.trackerAbbreviation(category)), element("strong", "", count === null && compact ? "—" : count ?? "Unavailable"));
    if (routeCounts && count !== null) {
      const routes = element("small", "stdev-route-counts");
      routes.append(element("span", "stdev-route-BTD", `BTD ${routeCounts.BTD}`),
        element("span", "stdev-route-STR", `STR ${routeCounts.STR}`));
      metric.append(routes);
    }
    const breakdown = routeCounts && count !== null ? ` · BTD ${routeCounts.BTD} · STR ${routeCounts.STR}` : "";
    metric.setAttribute("aria-label", `${full} · ${count ?? "Unavailable"}${breakdown}`);
    metric.title = `${full} · ${count ?? "Evidence unavailable"}`;
    if (count > 0) {
      metric.setAttribute("aria-haspopup", "dialog");
      metric.setAttribute("aria-expanded", String(selected));
    }
    return metric;
  }

  function mssTrackerTile(overview, options) {
    const tile = element("div", "radar3-tracker tone-mss radar3-mss-tile");
    const count = trackerCount(overview, "MSS");
    const selected = options.drawer?.type === "tracker" && options.drawer.category === "MSS"
      && !options.drawer.groupId && !options.drawer.symbol ? options.drawer.direction : null;
    const control = (direction, label, tone = "") => {
      const item = button(label, `radar3-mss-control ${tone}`, !count ? null : () =>
        options.onDrawer({ type: "tracker", category: "MSS", direction }),
      direction === "all" ? "tracker:MSS" : `tracker:MSS:${direction}`);
      if (!item.disabled) {
        item.setAttribute("aria-haspopup", "dialog");
        item.setAttribute("aria-expanded", String(selected === direction));
      }
      return item;
    };
    const total = control("all", `MSS events ${count ?? "Unavailable"}`);
    total.title = "Active breaks formed in the period plus invalidations occurring in the period";
    total.setAttribute("aria-label", `Migration Structure Shift · ${count ?? "Unavailable"}`);
    tile.append(total);
    if (count > 0) {
      const signals = element("div", "radar3-mss-signals");
      for (const direction of mssTrackerCategories.filter(key => overview.radar_mss.signalCounts[key] > 0)) {
        signals.append(control(direction, `${mssTrackerLabel(direction)} ${overview.radar_mss.signalCounts[direction] || 0}`,
          `radar-mss-badge tone-${direction.endsWith("_INV") ? "inv" : direction.toLowerCase()}`));
      }
      tile.append(signals);
    }
    return tile;
  }

  function breadthTotals(data, groupId) {
    return groupId == null ? data?.summary : data?.groups[groupId];
  }

  function breadthRows(data, category, groupId) {
    return (breadthTotals(data, groupId)?.contributors[category] || []).map((id) => data.members[id]);
  }

  function breadthCoverage(stats) {
    if (!stats) return "Evidence unavailable";
    const { no_development: quiet, insufficient, unavailable } = stats.counts;
    return [`${stats.qualifying} with development`, `${quiet} no development`,
      insufficient ? `${insufficient} insufficient history` : "", unavailable ? `${unavailable} unavailable` : "",
      stats.reconstructed ? `${stats.reconstructed} reconstructed` : ""].filter(Boolean).join(" · ");
  }

  function describeMetric(control, label, limitation) {
    control.setAttribute("aria-label", limitation ? `${label}. ${limitation}` : label);
    if (limitation) control.title = limitation;
  }

  function breadthButton(category, stats, options, groupId) {
    const group = groupId != null;
    const available = stats?.evaluated > 0;
    const count = available ? stats.counts[category] ?? null : null;
    const display = group ? `${count}/${stats.member_count}`
      : count ?? (group ? "—" : "Unavailable");
    const key = `breadth${group ? `:${groupId}` : ""}:${category}`;
    const control = button("", `${group ? "radar3-breadth-pill" : "radar3-structure-tile"} tone-${category.toLowerCase()}`,
      count > 0 ? () => options.onDrawer({ type: "breadth", category, groupId }) : null, key);
    control.append(element("span", "", group ? category : `${category} · ${breadthLabels[category]}`),
      element("strong", "", display));
    const limitation = available ? [
      stats.evaluated < stats.member_count ? "Count covers evaluated symbols." : "",
      stats.reconstructed ? "Some history is reconstructed." : "",
    ].filter(Boolean).join(" ") : "Structure Breadth evidence is unavailable for this scope.";
    describeMetric(control, `Confirmed ${breadthLabels[category]} · ${display}`, limitation);
    if (count > 0) {
      control.setAttribute("aria-haspopup", "dialog");
      control.setAttribute("aria-expanded", String(options.drawer?.type === "breadth"
        && options.drawer.category === category && (options.drawer.groupId ?? null) === (groupId ?? null)));
    }
    return control;
  }

  function summaryPanels(overview, options, filter) {
    const panels = element("div", "radar3-summary");
    const evolution = element("section", "radar3-panel");
    const opportunities = element("section", "radar3-panel");
    const tracker = element("section", "radar3-panel");
    evolution.append(element("h2", "", `Structure Breadth (${options.window})`));
    const stats = breadthTotals(options.breadth);
    const structureTiles = element("div", "radar3-structure-tiles");
    for (const category of Object.keys(breadthLabels)) structureTiles.append(breadthButton(category, stats, options));
    evolution.append(structureTiles);
    if (options.separateBreadthAsOf && options.breadthAsOf) evolution.append(element("small", "radar3-coverage", `As of ${time(options.breadthAsOf)}`));
    opportunities.append(element("h2", "", "Active MSS Breadth"));
    const routeTiles = element("div", "radar3-route-tiles");
    const data = options.opportunities;
    const verified = verifiedCoverage(data?.coverage) > 0;
    const opportunityLimitation = !verified ? "Active MSS evidence is unavailable for this scope."
      : !data.coverage_complete ? "Some symbols have limited MSS evidence. " + coverageText(data.coverage) : "";
    for (const direction of directions) {
      const tile = element("div", `radar3-route tone-${direction.toLowerCase()}`);
      const key = direction.toLowerCase();
      const groupFilter = button("", "radar3-opportunity-control",
        data?.[`${key}_groups`] > 0 ? () => options.onFilter(`route:${direction}`) : null, `filter:${direction}`);
      describeMetric(groupFilter, `${biasLabels[direction]} Groups`, opportunityLimitation);
      groupFilter.setAttribute("aria-pressed", String(filter === `route:${direction}`));
      groupFilter.append(element("span", "", "Groups"), element("strong", "", verified ? data[`${key}_groups`] : "Unavailable"));
      const unique = button("", "radar3-opportunity-control",
        data?.[`${key}_unique_symbols`] > 0 ? () => options.onDrawer({ type: "unique", route: direction }) : null, `unique:${direction}`);
      describeMetric(unique, `${biasLabels[direction]} Unique Symbols`, opportunityLimitation);
      if (!unique.disabled) {
        unique.setAttribute("aria-haspopup", "dialog");
        unique.setAttribute("aria-expanded", String(options.drawer?.type === "unique" && options.drawer.route === direction));
      }
      unique.append(element("span", "", "Unique Symbols"), element("strong", "", verified ? data[`${key}_unique_symbols`] : "Unavailable"));
      tile.append(element("h3", "", biasLabels[direction]), groupFilter, unique);
      routeTiles.append(tile);
    }
    opportunities.append(routeTiles);
    if (data?.reconciliation?.length) {
      opportunities.append(button("Reconciliation evidence", "radar3-link radar3-coverage",
        () => options.onDrawer({ type: "coverage" }), "coverage"));
    }
    if (options.pinnedCheckpoint) opportunities.append(element("small", "radar3-coverage", "Selected checkpoint"));
    tracker.append(element("h2", "", `Tracker Events (${options.window})`));
    const metrics = element("div", "radar3-tracker-tiles");
    for (const category of categories) {
      if (category === "MSS") {
        const tile = mssTrackerTile(overview, options);
        if (tile) metrics.append(tile);
        continue;
      }
      metrics.append(trackerButton(category, trackerCount(overview, category),
        () => options.onDrawer({ type: "tracker", category }), `tracker:${category}`, false,
        options.drawer?.type === "tracker" && options.drawer.category === category && !options.drawer.groupId,
        category === "SD" ? overview.radar_stdev?.routes : null));
    }
    tracker.append(metrics);
    panels.append(evolution, opportunities, tracker);
    return panels;
  }

  function configureFilter(overview, options, filter) {
    const select = globalObject.document.querySelector("#groupRadarFilter");
    const filters = [["all", true], ...directions.map((direction) => [`route:${direction}`, verifiedCoverage(options.opportunities?.coverage) > 0]),
      ...categories.map((category) => [`event:${category}`, trackerCount(overview, category) !== null])];
    select.replaceChildren(...filters.map(([key, enabled]) => {
      const label = labelFilter(key);
      const item = element("option", "", enabled ? label : `${label} · Unavailable`);
      item.value = key; item.disabled = !enabled;
      return item;
    }));
    select.value = filter;
    select.onchange = () => options.onFilter(select.value);
    const reset = globalObject.document.querySelector("#groupRadarFilterReset");
    reset.hidden = filter === "all";
    reset.onclick = () => {
      options.onFilter("all");
      select.focus({ preventScroll: true });
    };
  }

  function openLink(row, options, groupId, category) {
    const link = element("a", "radar3-link", "Open →");
    const event = category === "NM" ? row.candidate_event_id || row.event_id : row.event_id;
    link.href = ui.symbolPath(row.symbol, {
      group: groupId,
      window: options.window,
      tab: category || row.event_id ? "map" : "structural",
      event,
      event_kind: eventKinds[category],
      instrument_id: row.instrument_id,
      evidence_id: row.evidence_id,
      version_id: row.version_id,
      ...(row.checkpoint ? { checkpoint: row.checkpoint } : {}),
      ...(category === "SD" && !row.checkpoint ? { as_known_at: row.as_known_at } : {}),
    });
    return link;
  }

  function migrationLink(event, options, groupId) {
    const evidence = event.trigger_evidence;
    if (event.mss_id) {
      const link = element("a", "radar3-link", "Open →");
      link.href = ui.symbolPath(event.symbol, {
        group: groupId, window: options.window, tab: "map", event: event.event_type?.endsWith("_INVALIDATED") ? `mss-invalidation:${event.event_id}` : `mss:${event.mss_id}`,
        event_kind: event.event_type,
        ...(event.unified ? { checkpoint: null, as_known_at: null } : { instrument_id: event.canonical_instrument_id, ...evidence }),
      });
      return link;
    }
    return openLink({
      symbol: event.symbol,
      instrument_id: event.canonical_instrument_id,
      ...evidence,
    }, options, groupId, "MRZ");
  }

  function table(headers, rows, className = "") {
    const wrap = element("div", `radar3-table-wrap ${className}`.trim());
    wrap.tabIndex = 0;
    wrap.setAttribute("role", "region");
    wrap.setAttribute("aria-label", className ? "Group results" : "Evidence rows");
    const table = element("table", "");
    const head = element("thead", "");
    const heading = element("tr", "");
    headers.forEach((label) => {
      const cell = element("th", "", label);
      if (label === "IPDA Breadth (P / E / D)") {
        cell.replaceChildren(element("span", "radar3-ipda-heading", "IPDA Breadth"),
          element("span", "radar3-ipda-heading", "(P / E / D)"));
      }
      cell.scope = "col";
      heading.append(cell);
    });
    head.append(heading);
    const body = element("tbody", "");
    rows.forEach(({ cells, id, expansion, rowTone }) => {
      const row = element("tr", rowTone || "");
      if (id != null) row.dataset.groupId = id;
      cells.forEach((value, index) => {
        const cell = element("td", "");
        cell.dataset.label = headers[index];
        if (value !== null) cell.append(value);
        row.append(cell);
      });
      body.append(row);
      if (expansion) {
        const expanded = element("tr", "radar4-expansion");
        const cell = element("td", "");
        cell.colSpan = headers.length;
        cell.append(expansion);
        expanded.append(cell);
        body.append(expanded);
      }
    });
    table.append(head, body);
    wrap.append(table);
    return wrap;
  }

  const memberFilters = [
    ["all", "All Members"], ...Object.entries(biasLabels),
    ...Object.keys(breadthLabels).map((name) => [name, name]),
    ...migrationLabels.map((name) => [name.toLowerCase(), name]),
    ...categories.filter((name) => name !== "SD").map((name) => [name, name]),
  ];
  const memberSorts = [
    ["recent", "Most Recent Activity"], ["symbol", "Symbol"],
    ["development", "Structural Development Recency"], ["ipda", "IPDA Location"],
  ];

  function memberEvidence(overview, options, group) {
    const groupId = String(group.id);
    const saved = options.savedGroups.find((item) => String(item.id) === groupId);
    const symbols = saved?.members;
    if (!Array.isArray(symbols) || symbols.length !== group.membership_total || saved.updated_at !== group.updated_at
      || symbols.some((symbol) => typeof symbol !== "string" || !symbol.trim())
      || new Set(symbols).size !== symbols.length) return null;

    const memberFacts = new Map((group.members || []).map((member) => [member.symbol, member]));
    const developments = options.breadth?.members || {};
    const opportunity = groupOpportunity(options.opportunities, groupId);
    const evaluations = new Map((opportunity?.evaluation || []).map((item) => [item.symbol, item]));
    const bySymbol = new Map(Object.values(developments).map((item) => [item.symbol, item]));
    const trackers = Object.fromEntries(categories.map((category) => [category, trackerRows(overview, category, groupId)]));
    return symbols.map((symbol) => {
      const member = memberFacts.get(symbol);
      const development = bySymbol.get(symbol);
      const evaluation = evaluations.get(symbol);
      const records = categories.flatMap((category) => trackers[category].filter((item) => item.symbol === symbol));
      return { ...member, symbol, instrumentId: development?.instrument_id || evaluation?.canonical_instrument_id,
        development: development?.latest, opportunity: evaluation?.current_opportunity?.direction,
        intactCounts: evaluation?.intact_counts, mssCoverage: evaluation?.coverage?.status,
        mssSignals: mssDirectionCounts(trackers.MSS.filter((item) => item.symbol === symbol)),
        recent: [member?.latest_activity_at, ...records.map((item) => item.occurred_at)].filter(Boolean).sort().at(-1),
        counts: Object.fromEntries(categories.map((category) => {
          if (category === "SD") return [category, stdevScope(overview, groupId, symbol)?.count ?? null];
          const count = trackers[category].filter((item) => item.symbol === symbol).length;
          return [category, count || (trackerCount(overview, category, groupId) === null ? null : 0)];
        })),
      };
    });
  }

  function orderedMembers(members, filter, sort) {
    const rank = (item) => flowBuckets.findIndex(([key]) => item.location === key);
    const timestamp = (value) => Date.parse(value) || 0;
    const compare = {
      recent: (a, b) => timestamp(b.recent) - timestamp(a.recent),
      development: (a, b) => timestamp(b.development?.confirmed_at) - timestamp(a.development?.confirmed_at),
      ipda: (a, b) => (rank(a) < 0 ? Infinity : rank(a)) - (rank(b) < 0 ? Infinity : rank(b)),
      symbol: () => 0,
    };
    return members.filter((item) => filter === "all" || item.opportunity === filter || item.intactCounts?.[filter] > 0
      || item.development?.category === filter || item.migration_structure === filter || item.counts[filter] > 0)
      .sort((a, b) => (compare[sort] || compare.recent)(a, b) || a.symbol.localeCompare(b.symbol)
        || (a.instrumentId || "").localeCompare(b.instrumentId || ""));
  }

  function memberWorkspace(overview, options, group) {
    const panel = element("section", "radar4-members");
    panel.id = "radarGroupMembers";
    panel.setAttribute("aria-label", `${group.name} group members`);
    const filter = memberFilters.some(([key]) => key === options.memberFilter) ? options.memberFilter : "all";
    const sort = memberSorts.some(([key]) => key === options.memberSort) ? options.memberSort : "recent";
    const members = memberEvidence(overview, options, group);
    const ordered = members && orderedMembers(members, "all", sort);
    const visible = ordered && (filter === "all" ? ordered : orderedMembers(ordered, filter, sort));
    if (ordered) {
      try {
        const key = ui.groupMemberOrderKey(group, options.window, sort);
        globalObject.sessionStorage.setItem(key, JSON.stringify(ordered.map((member) => member.symbol)));
      } catch { /* optional navigation preference */ }
    }
    const header = element("header", "radar4-member-header");
    const title = element("div", "radar4-member-title");
    title.append(element("h3", "", group.name),
      element("p", "radar3-muted", visible ? `${visible.length} of ${members.length} members` : "Membership unavailable"));
    const picker = (label, values, selected, change, id) => {
      const wrapper = element("label", "radar3-filter", label);
      const select = element("select", "");
      select.id = id;
      for (const [key, text] of values) {
        const option = element("option", "", text);
        option.value = key;
        select.append(option);
      }
      select.value = selected;
      select.addEventListener("change", () => change(select.value, id));
      wrapper.append(select);
      return wrapper;
    };
    header.append(title);
    if (members) header.append(picker("Member filter", memberFilters, filter, options.onMemberFilter, "radar4MemberFilter"),
      picker("Member sort", memberSorts, sort, options.onMemberSort, "radar4MemberSort"),
      button("Edit Group", "quiet-button", () => options.onEditGroup(group.id), `edit:${group.id}`));
    header.append(button("Collapse", "quiet-button", () => options.onGroup(group.id)));
    panel.append(header);
    if (!members) {
      panel.append(ui.status("error", "Unable to load the saved membership for this group."),
        button("Retry", "quiet-button", options.onRetry));
      return panel;
    }
    if (!visible.length) {
      panel.append(ui.status("empty", members.length ? "No members match this filter." : "This group has no saved members."));
      return panel;
    }
    panel.append(table(["Symbol", "IPDA Location", "Migration Structure", "Structural Development",
      "Active MSS", "Tracker Events", "Open"], visible.map((member) => {
      const location = element("span", `radar4-location tone-${member.location?.endsWith("discount") ? "discount"
        : member.location?.endsWith("premium") ? "premium" : "equilibrium"}`, flowAbbreviations.get(member.location) || "Unavailable");
      const fullLocation = member.location_label || locationLabel(member.location);
      location.title = fullLocation;
      location.setAttribute("aria-label", fullLocation);
      const development = member.development?.category;
      const opened = options.drawer?.type === "tracker" && options.drawer.symbol === member.symbol
        && options.drawer.groupId === String(group.id);
      const badges = element("div", "radar3-badges");
      for (const category of categories) {
        if (category === "MSS") badges.append(...mssBadges(member.counts.MSS, member.mssSignals, options, String(group.id), member.symbol));
        else badges.append(trackerButton(category, member.counts[category],
          () => options.onDrawer({ type: "tracker", groupId: String(group.id), symbol: member.symbol, category }),
          `tracker:${group.id}:${member.symbol}:${category}`, true, opened && options.drawer.category === category));
      }
      const open = element("a", "radar3-link", "Open →");
      open.href = ui.symbolPath(member.symbol, { tab: "map", group: group.id, window: options.window, instrument_id: member.instrumentId });
      open.setAttribute("aria-label", `Open ${member.symbol}`);
      const structure = element("span", `tone-${member.migration_structure}`,
        member.migration_structure_label || locationLabel(member.migration_structure));
      if (member.migration_regime?.transition) {
        const transition = member.migration_regime.transition;
        const id = transition.triggering_mss.mss_id;
        const link = element("a", "radar3-link", structure.textContent);
        link.href = ui.symbolPath(member.symbol, { tab: "map", group: group.id, window: options.window,
          checkpoint: null, as_known_at: null, event: `mss:${id}` });
        link.title = `Inspect transition · migration #${transition.commencement.sequence}`;
        structure.replaceChildren(link);
      }
      const developmentBadge = development ? element("a", `radar3-breadth-pill tone-${development.toLowerCase()}`, development) : null;
      if (developmentBadge) {
        developmentBadge.href = ui.symbolPath(member.symbol, {
          tab: "structural", group: group.id, window: options.window, breadth_category: development,
          development: member.development.development_id, instrument_id: member.instrumentId, ...member.development.confirmation,
        });
        developmentBadge.setAttribute("aria-label", `Open confirmed ${breadthLabels[development]} for ${member.symbol}`);
      }
      return { rowTone: mssRowTone(member.mssSignals), cells: [element("strong", "", member.symbol), location, structure,
        developmentBadge,
        (() => {
          const counts = member.intactCounts || (member.opportunity ? {[member.opportunity]: 1} : {});
          const container = element("div", "radar3-badges");
          for (const direction of directions) {
            if (!counts[direction]) continue;
            container.append(button(`${biasLabels[direction]} ${counts[direction]}`,
              `radar3-breadth-pill tone-${direction.toLowerCase()}`,
              () => options.onDrawer({type: "group", groupId: String(group.id), symbol: member.symbol, route: direction}),
              `group:${group.id}:${member.symbol}:${direction}`));
          }
          if (member.mssCoverage === "reconciliation_required") {
            const held = element("span", "", "Unresolved");
            held.title = "One or more MSS references require reconciliation";
            container.append(held);
          } else if (!container.childElementCount && member.mssCoverage === "no_mrz_history") {
            container.title = "No canonical MRZ history";
          }
          return container;
        })(),
        badges, open] };
    }), "radar4-member-table"));
    return panel;
  }

  function tableRows(overview, visible, options) {
    return visible.map((group) => {
      const flowMetric = element("div", "radar3-structure-values");
      for (const cell of group.location_flow?.cells || []) {
        if (!cell.count || cell.direction === "unchanged") continue;
        const tone = cell.direction === "higher" ? "ascending" : "descending";
        const label = `${flowAbbreviations.get(cell.fromKey)} → ${flowAbbreviations.get(cell.toKey)} · ${cell.count}`;
        const control = button(label, `radar3-breadth-pill tone-${tone}`, () =>
          options.onDrawer({ type: "location-flow", groupId: String(group.id), transition: cell.key }),
          `location-flow:${group.id}:${cell.key}`);
        control.title = `${cell.fromLabel} to ${cell.toLabel} · ${cell.count} symbol${cell.count === 1 ? "" : "s"}`;
        control.setAttribute("aria-label", control.title);
        control.setAttribute("aria-haspopup", "dialog");
        control.setAttribute("aria-expanded", String(options.drawer?.type === "location-flow" && options.drawer.groupId === String(group.id) && options.drawer.transition === cell.key));
        flowMetric.append(control);
      }
      const breadth = element("div", "radar3-breadth");
      const evidence = groupOpportunity(options.opportunities, group.id);
      const structure = element("div", "radar3-structure-values");
      const structuralTotals = breadthTotals(options.breadth, group.id);
      for (const category of Object.keys(breadthLabels)) {
        if (structuralTotals?.counts[category] > 0) {
          structure.append(breadthButton(category, structuralTotals, options, String(group.id)));
        }
      }
      for (const direction of directions) {
        const value = evidence?.breadth[direction];
        if (!value?.verified_count) continue;
        const pill = button(`${biasLabels[direction]} ${value.verified_count}/${value.denominator} (${value.percentage}%) ›`,
          `radar3-breadth-pill tone-${direction.toLowerCase()}`,
          () => options.onDrawer({ type: "group", route: direction, groupId: String(group.id) }), `group:${group.id}:${direction}`);
        pill.setAttribute("aria-haspopup", "dialog");
        pill.setAttribute("aria-expanded", String(options.drawer?.type === "group"
          && options.drawer.route === direction && options.drawer.groupId === String(group.id)));
        breadth.append(pill);
      }
      const badges = element("div", "radar3-badges");
      const signals = mssDirectionCounts(trackerRows(overview, "MSS", group.id));
      for (const category of categories) {
        if (category === "MSS") badges.append(...mssBadges(trackerCount(overview, category, group.id), signals, options, String(group.id)));
        else badges.append(trackerButton(category, trackerCount(overview, category, group.id),
          () => options.onDrawer({ type: "tracker", category, groupId: String(group.id) }),
          `tracker:${group.id}:${category}`, true, options.drawer?.category === category && options.drawer.groupId === String(group.id)));
      }
      const expanded = options.expandedGroup === String(group.id);
      const view = button(expanded ? "Collapse" : "View →", "radar3-link", () => options.onGroup(group.id), `view:${group.id}`);
      view.setAttribute("aria-label", `${expanded ? "Collapse" : "View"} ${group.name} members`);
      view.setAttribute("aria-expanded", String(expanded));
      if (expanded) view.setAttribute("aria-controls", "radarGroupMembers");
      return { id: group.id, rowTone: mssRowTone(signals), expansion: expanded ? memberWorkspace(overview, options, group) : null, cells: [element("strong", "", group.name), group.membership_total.toString(),
        distribution(ipdaCounts(group), ipdaLabels), flowMetric.childElementCount ? flowMetric : null, distribution(migrationCounts(group), migrationLabels),
        structure.childElementCount ? structure : null, breadth.childElementCount ? breadth : null, badges, view] };
    });
  }

  function legend() {
    const wrapper = element("div", "radar3-legend");
    for (const [title, labels] of [["IPDA Breadth (P / E / D)", ipdaLabels], ["Migration Structure", migrationLabels]]) {
      const section = element("div", "radar3-legend-section");
      section.append(element("strong", "", title));
      for (const label of labels) {
        const item = element("span", "radar3-legend-item", label);
        item.prepend(element("i", `tone-${label.toLowerCase()}`));
        section.append(item);
      }
      wrapper.append(section);
    }
    const flow = element("div", "radar3-legend-section");
    flow.append(element("strong", "", "Location Flow"));
    for (const [, abbreviation, label] of flowBuckets) flow.append(element("span", "", `${abbreviation} — ${label}`));
    wrapper.append(flow);
    return wrapper;
  }

  function time(value, unavailable = "Unavailable") {
    return value ? globalObject.formatOperatorTimestamp(value) : unavailable;
  }

  function mssDrawer(options, group, content, rows) {
    const labels = { all: "Total", BUY: "BUY", SELL: "SELL", BUY_INV: "BUY INV", SELL_INV: "SELL INV" };
    const signals = mssDirectionCounts(rows);
    const direction = Object.hasOwn(labels, options.drawer.direction) ? options.drawer.direction : "all";
    const controls = element("div", "radar3-directions");
    controls.setAttribute("role", "group");
    controls.setAttribute("aria-label", "MSS direction");
    for (const [key, label] of Object.entries(labels)) {
      const count = key === "all" ? rows.length : (signals[key] || 0);
      if (!count) continue;
      const control = button(`${label} ${count}`, "quiet-button", () => options.onDirection(key));
      control.setAttribute("aria-pressed", String(direction === key));
      controls.append(control);
    }
    if (controls.childElementCount) content.append(controls);
    content.append(element("p", "radar3-drawer-summary", "Active breaks by formation and invalidations by their own occurrence"));
    const selected = direction === "all" ? rows : rows.filter((row) => (row.category || row.direction) === direction);
    if (!selected.length) content.append(ui.status("empty", rows.length ? "No MSS matches this direction." : "No MSS occurred in this period."));
    else content.append(table(["Symbol", "Canonical MSS evidence", "View"], selected.map((row) => {
      const detail = element("div", "radar3-evidence-stack");
      const pivot = row.pivot_type === "LH" ? "Lower High (LH)" : "Higher Low (HL)";
      detail.append(element("strong", `tone-${row.direction.toLowerCase()}`, `${biasLabels[row.direction]} MSS${row.category?.endsWith("_INV") ? " Invalidated" : ""}`),
        element("span", "", `Broken ${pivot} · ${row.pivot_midpoint}`),
        ...(row.invalidation_pivot ? [element("span", "", `Invalidation ${row.invalidation_pivot.classification} #${row.invalidation_pivot.sequence} · ${row.invalidation_pivot.midpoint}`)] : []),
        element("span", "", `${row.category?.endsWith("_INV") ? "Invalidating" : "Triggering"} migration midpoint · ${row.migration_midpoint ?? "Unavailable"}`),
        element("span", "", `Occurred · ${time(row.occurred_at)}`),
        element("span", "", row.groups.map((item) => item.name).join(", ")));
      return { cells: [element("strong", "", row.symbol), detail, migrationLink(row, options, group?.id)] };
    })));
  }

  function eventDrawer(overview, options, group, heading, content) {
    const { category, groupId, direction, symbol } = options.drawer;
    const scoped = trackerRows(overview, category, groupId);
    const rows = symbol ? scoped.filter((item) => item.symbol === symbol) : scoped;
    heading.textContent = `${ui.trackerLabel(category)} (${options.window})`;
    const count = symbol ? rows.length : trackerCount(overview, category, groupId);
    const unit = category === "NM" ? "episode" : "event";
    content.append(element("p", "radar3-drawer-summary",
      `${[group?.name || "All tracked groups", symbol].filter(Boolean).join(" · ")} · ${count ?? "Unavailable"} ${unit}${count === 1 ? "" : "s"}`));
    if (category === "MSS" && count !== null) {
      mssDrawer(options, group, content, rows);
      return;
    }
    if (!rows.length) {
      content.append(ui.status(count === null ? "unavailable" : "empty",
        count === null ? "Tracker evidence unavailable." : "No qualifying evidence in this period."));
      return;
    }
    const directionLabels = { all: "Total", higher: "Higher", lower: "Lower", same_midpoint: "Unchanged", unknown: "Unknown" };
    const chosen = Object.hasOwn(directionLabels, direction) ? direction : "all";
    if (category === "MRZ") {
      const filters = element("div", "radar3-directions");
      filters.setAttribute("role", "group");
      filters.setAttribute("aria-label", "Migration direction");
      for (const [key, label] of Object.entries(directionLabels)) {
        const events = key === "all" ? rows : rows.filter((row) => row.direction === key);
        const control = button(`${label} ${events.length}`, "quiet-button", () => options.onDirection(key));
        control.setAttribute("aria-pressed", String(chosen === key));
        filters.append(control);
      }
      content.append(filters);
    }
    const shown = category === "MRZ" && chosen !== "all" ? rows.filter((row) => row.direction === chosen) : rows;
    const headers = category === "NM" ? ["Symbol", "Episode evidence (New York)", "Candidate / Route", "Reference", "View"]
      : ["Symbol", "Event time (New York)", "Recorded (New York)", "MRZ Range / Route", "Reference", "View"];
    function range(lower, upper) {
      return lower == null || upper == null ? null : `${lower}–${upper}`;
    }
    if (!shown.length) content.append(ui.status("empty", "No migrations match this direction."));
    else content.append(table(headers, shown.map((row) => {
      const detail = element("div", "radar3-event-time");
      if (category === "NM") {
        for (const [action, timestamp] of Object.entries(row.lifecycle_events)) {
          detail.append(element("div", "", `${action === "started" ? "Started" : "Ended"} · ${time(timestamp)}`));
        }
      } else detail.textContent = time(row.occurred_at);
      const timestamp = category === "NM" ? [] : [time(row.recorded_at)];
      const shape = category === "NM" ? range(row.candidate_lower, row.candidate_upper)
        : range(row.next_lower, row.next_upper);
      const prior = category === "MRZ" ? range(row.previous_lower, row.previous_upper) : null;
      const deviation = category === "NM" && row.minimum_required_allowance_pct != null
        ? `${row.minimum_required_allowance_pct}%` : null;
      const bounds = prior && shape ? `${prior} → ${shape}` : shape;
      const geometry = element("div", "");
      geometry.append(element("div", "", [row.route, directionLabels[row.direction]].filter(Boolean).join(" · ")),
        element("div", "", [bounds, deviation].filter(Boolean).join(" · ") || "Range unavailable"));
      return { cells: [element("strong", "", row.symbol), detail, ...timestamp, geometry,
        element("code", "", row.event_id), openLink(row, options, groupId, category)] };
    })));
    if (new URLSearchParams(globalObject.location.search).has("checkpoint")) {
      content.append(element("p", "radar3-muted", category === "NM"
        ? "Near Miss is outside CEL checkpoint coverage. This drawer shows the live Radar scope."
        : "Counts use the live Radar snapshot. Open resolves the native MRZ reference at the selected CEL checkpoint."));
    }
  }

  function stdevDrawer(overview, options, group, heading, content) {
    const { groupId, symbol, stdevFilters } = options.drawer;
    const stdev = globalObject.edgeStdevView;
    const snapshot = overview.radar_stdev;
    const scope = stdevScope(overview, groupId, symbol);
    const badge = scope?.count ?? null;
    heading.textContent = `STDEV Evidence (${options.window})`;
    heading.classList.add("stdev-drawer-heading");
    content.append(element("p", "radar3-drawer-summary",
      [group?.name || "All tracked groups", symbol, snapshot?.checkpoint ? "Sealed checkpoint" : "Native evidence"].filter(Boolean).join(" · ")));
    const filters = { route: "all", timeframe: "any", depth: 1, ...stdevFilters };
    const controls = stdev.controls(globalObject.document, filters, (key, value) => {
      filters[key] = value;
      options.onStdevFilter?.(key, value);
      renderRows();
    }, { includeRoute: true });
    content.append(controls);
    const results = element("div", "stdev-drawer-results");
    const readout = element("section", "stdev-drawer-selection");
    const coverage = scope?.coverage;
    function renderRows() {
      const rows = trackerRows(overview, "SD", groupId).filter((row) =>
        (!symbol || row.symbol === symbol) && stdev.matches(row, filters));
      const btd = rows.filter((row) => row.route === "BTD").length;
      const summary = element("p", "radar3-drawer-summary",
        badge == null ? "Tracker evidence unavailable" :
          `${rows.length} matching observation${rows.length === 1 ? "" : "s"} · BTD ${btd} · STR ${rows.length - btd} · Tracker total ${badge}`);
      summary.setAttribute("aria-live", "polite");
      results.replaceChildren(summary);
      readout.replaceChildren();
      if (!rows.length) {
        results.append(ui.status(badge == null ? "unavailable" : "empty",
          badge == null ? (coverage?.observations ? "No usable STDEV evidence in this period." : "No canonical observations in this period.")
            : "No observations match these STDEV filters."));
        return;
      }
      const tag = (key, row) => {
        const value = row.timeframes[key];
        return element("span", value.depth >= filters.depth ? `stdev-route-${row.route}` : "radar3-muted", stdev.tagText(value));
      };
      const select = (row) => {
        readout.replaceChildren(element("strong", "", `${row.symbol} · ${row.route} ${row.observation_type} · ${row.price}`),
          element("p", "radar3-muted", time(row.occurred_at)), stdev.observationDetails(globalObject.document, row));
      };
      results.append(table(["Symbol", "Route", "Daily STDEV", "Weekly STDEV", "Observation price", "Occurred at (New York)", "Open"], rows.map((row) => ({
        cells: [button(row.symbol, "radar3-link stdev-row-choice", () => select(row)), row.route, tag("D", row), tag("W", row),
          row.price, time(row.occurred_at),
          openLink({ ...row, checkpoint: snapshot.checkpoint, as_known_at: snapshot.as_known_at }, options, groupId, "SD")],
      }))));
    }
    content.append(results, readout);
    if (coverage) {
      const diagnostics = element("details", "stdev-coverage");
      diagnostics.append(element("summary", "", "Evidence Coverage"), element("p", "radar3-muted",
        `${coverage.observations} canonical observations · Usable Daily ${coverage.daily} · Usable Weekly ${coverage.weekly} · Both ${coverage.both} · Partial ${coverage.partial} · Not supplied ${coverage.not_supplied} · Unavailable ${coverage.unavailable} · Invalid ${coverage.invalid} · Conflicting ${coverage.conflicting} · Precision limitations ${coverage.ambiguous}`));
      content.append(diagnostics);
    }
    renderRows();
  }

  function namedMssLink(event, label, options, groupId) {
    const link = migrationLink(event, options, groupId);
    link.textContent = label;
    return link;
  }

  function opportunityDrawer(overview, options, group, heading, content) {
    const { route: direction, groupId } = options.drawer;
    const data = options.opportunities;
    const rows = opportunityRows(data, direction, groupId).filter((row) =>
      !options.drawer.symbol || row.symbol === options.drawer.symbol);
    const key = direction.toLowerCase();
    heading.classList.add(`tone-${key}`);
    if (group) {
      heading.textContent = `${group.name} — Active ${biasLabels[direction]} MSS`;
      const stats = groupOpportunity(data, groupId);
      const value = stats.breadth[direction];
      const basis = element("div", "radar3-opportunity-basis");
      basis.append(element("strong", "", group.name), element("span", "", `Direction · ${biasLabels[direction]}`),
        element("span", "", `Members · ${value.denominator}`),
        element("span", "", `Qualifying Symbols · ${value.verified_count}`),
        element("strong", `tone-${key}`, `${biasLabels[direction]} ${value.verified_count}/${value.denominator} (${value.percentage}%)`));
      content.append(basis);
      if (!data.unified || stats.reconciliation_members.length) content.append(element("small", "radar3-coverage",
        data.unified ? `${stats.reconciliation_members.length} symbols require reconciliation` : coverageText(stats.coverage)));
    } else {
      const count = data[`${key}_groups`];
      const unique = data[`${key}_unique_symbols`];
      heading.textContent = `Active ${biasLabels[direction]} MSS — Unique Symbols (${unique})`;
      content.append(element("p", "radar3-drawer-summary",
        `${unique} active across ${count} group${count === 1 ? "" : "s"}`));
    }
    if (!rows.length) {
      content.append(ui.status("empty", "No qualifying instruments."));
      return;
    }
    if (data.independent) {
      for (const row of rows) {
        const section = element("section", "radar3-evidence-stack radar3-opportunity-support");
        section.append(element("strong", `tone-${key}`, `${row.symbol} · ${row.intact_count} intact`),
          element("span", "", row.groups.map(item => item.name).join(", ")));
        section.append(table(["MSS", "Occurred", "Broken pivot", "Reference price", "Open"], row.intact_mss.map(event => ({
          cells: [biasLabels[direction], time(event.occurred_at), event.broken_pivot.classification,
            `${event.broken_pivot.midpoint}${event.invalidation_pivot ? ` · Invalidation ${event.invalidation_pivot.classification} ${event.invalidation_pivot.midpoint}` : ""}`, migrationLink({...event, unified: true}, options, groupId)],
        }))));
        content.append(section);
      }
      return;
    }
    if (data.unified) {
      for (const row of rows) {
        const section = element("section", "radar3-evidence-stack radar3-opportunity-support");
        section.append(element("strong", `tone-${key}`, `${row.symbol} · ${biasLabels[direction]}`),
          element("span", "", `Legacy opportunity since ${time(row.commenced_at)} · ${row.intact_support_count} active supporting MSS`),
          element("span", "", row.groups.map((item) => item.name).join(", ")));
        const latest = row.supports.find((item) => item.mss_id === row.latest_supporting_mss_id);
        if (latest) section.append(namedMssLink(latest, `Latest supporting MSS · ${time(latest.occurred_at)}`, options, groupId));
        section.append(table(["MSS", "Occurred", "Broken pivot", "Reference price", "Status", "Open"], row.supports.map((support) => {
          const occurred = element("time", "radar3-support-time");
          if (support.occurred_at) occurred.dateTime = support.occurred_at;
          time(support.occurred_at).split(" · ").forEach((part) => occurred.append(element("span", "", part)));
          const status = element("span", "radar3-evidence-stack", support.structurally_intact ? "Structurally valid" : "Invalidated");
          if (support.invalidation) {
            status.append(element("small", "", `Migration #${support.invalidation.sequence} · ${time(support.invalidation.occurred_at)}`));
          }
          return { cells: [support.event_type === "BULLISH_MSS" ? "Bullish MSS" : "Bearish MSS", occurred,
            support.reference.classification, support.reference.midpoint, status, migrationLink(support, options, groupId)] };
        })));
        content.append(section);
      }
      return;
    }
    content.append(table(["Symbol", "Verified MSS evidence", "View"], rows.map((row) => {
      const evidence = group ? categories.filter((category) => trackerRows(overview, category, group.id)
        .some((event) => event.symbol === row.symbol)) : [];
      const detail = element("div", "radar3-evidence-stack");
      const age = row.age_seconds;
      const ageLabel = age == null ? "Unavailable" : age >= 86400 ? `${Math.floor(age / 86400)}d`
        : age >= 3600 ? `${Math.floor(age / 3600)}h` : `${Math.floor(age / 60)}m`;
      detail.append(element("strong", `tone-${key}`, biasLabels[direction]),
        element("span", "", `Current IPDA · ${locationLabel(row.current_ipda_location)}`),
        element("span", "", `Formation IPDA · ${locationLabel(row.formation.formation_ipda_location)}`),
        element("span", "", `Formation age · ${ageLabel}`),
        element("span", "", row.groups.map((item) => item.name).join(", ")));
      if (row.latest_refresh) detail.append(
        element("span", "", `Latest refresh · ${time(row.latest_refresh.occurred_at)}`),
        namedMssLink(row.formation, "Open forming MSS", options, groupId));
      for (const historical of row.unresolved_history || []) {
        detail.append(namedMssLink(historical, "Earlier MSS · requires reconciliation", options, groupId));
      }
      if (evidence.length) {
        const tags = element("span", "radar3-evidence-tags");
        tags.setAttribute("aria-label", `${options.window} tracker events`);
        evidence.forEach((category) => tags.append(element("span", `radar3-tracker is-badge tone-${category.toLowerCase()}`, ui.trackerAbbreviation(category))));
        detail.append(tags);
      }
      return { cells: [element("strong", `tone-${key}`, row.symbol), detail,
        migrationLink(row.latest_refresh || row.formation, options, groupId)] };
    })));
  }

  function locationLabel(value) {
    if (!value) return "Unavailable";
    if (value === "at_eqm") return "Equilibrium";
    return value.replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
  }

  function structureDrawer(options, group, heading, content) {
    const { category, groupId } = options.drawer;
    const stats = breadthTotals(options.breadth, groupId);
    const rows = breadthRows(options.breadth, category, groupId);
    heading.textContent = `${group ? `${group.name} · ` : ""}Structure Breadth · ${category} (${options.window})`;
    if (!stats) {
      content.append(ui.status("unavailable", "Evidence for this historical selection is unavailable."));
      return;
    }
    content.append(element("p", "radar3-drawer-summary",
      `${rows.length}/${stats.member_count} ${group ? "group members" : "unique symbols"} (${stats.percentages[category]}%) · Confirmed ${breadthLabels[category]}`),
      element("p", "radar3-muted", `Period · ${time(options.breadth.comparison_at)} to ${time(options.breadthAsOf)}`),
      element("p", "radar3-muted", breadthCoverage(stats)));
    if (!rows.length) {
      content.append(ui.status("empty", "No symbols have this latest confirmed development in the selected period."));
      return;
    }
    for (const member of rows) {
      const event = member.latest;
      const card = element("article", "radar3-structure-evidence");
      const open = element("a", "radar3-link", "Open →");
      open.href = ui.symbolPath(member.symbol, {
        tab: "structural", group: groupId, window: options.window, breadth_category: category,
        development: event.development_id, instrument_id: member.instrument_id, ...event.confirmation,
      });
      const identity = element("div", "radar3-structure-evidence-heading");
      identity.append(element("strong", "", member.symbol), open);
      const provenance = event.provenance === "reconstructed" ? "Reconstructed · original publication unverified"
        : "Verified prospective CEL evidence";
      card.append(identity,
        element("div", `tone-${category.toLowerCase()}`, `Confirmed ${breadthLabels[category]} · ${event.midpoint}`),
        element("span", "", `Confirmation · ${time(event.confirmed_at)}`),
        element("span", "", `Previous reference · ${event.previous.type} ${event.previous.midpoint}`),
        element("span", "", `Migration Structure · ${locationLabel(member.migration_structure)}`),
        element("span", "", member.groups.map((item) => item.name).join(", ")), element("span", "", provenance));
      if (member.earlier.length) {
        const context = element("details", "radar3-structure-history");
        context.append(element("summary", "", `Earlier confirmed developments (${member.earlier.length})`));
        for (const earlier of member.earlier) {
          const link = element("a", "radar3-link", `${earlier.category} · ${earlier.midpoint} · ${time(earlier.confirmed_at)}`);
          link.href = ui.symbolPath(member.symbol, { group: groupId, window: options.window,
            development: earlier.development_id, instrument_id: member.instrument_id, ...earlier.confirmation });
          context.append(link);
        }
        card.append(context);
      }
      content.append(card);
    }
  }

  function locationFlowDrawer(overview, options, group, heading, content) {
    const snapshot = options.flowSnapshot;
    const flow = snapshot?.flow || group.location_flow;
    const window = snapshot?.window || overview.window;
    const cells = flow.cells;
    const selected = cells.find((cell) => cell.key === options.drawer.transition);
    heading.textContent = `${group.name} · Location Flow (${options.window})`;
    content.append(element("p", "", `${time(window.comparison_at)} → ${time(window.as_of)} · ${group.membership_total} members`),
      element("p", "radar3-muted", flowCoverage(flow, group.membership_total)),
      element("p", "radar3-muted", "Canonical IPDA observations. Current evidence requires a comparable observation in the selected period."));
    const viewport = element("div", "radar3-flow-chart");
    const canvas = element("canvas", "");
    canvas.width = 420; canvas.height = 365;
    canvas.setAttribute("aria-label", "Previous to current IPDA bucket flow");
    const paths = ui.drawBucketFlow(canvas, { cells, buckets: flowBuckets.map(([key, , label]) => ({ key, label })) }, selected?.key);
    const context = canvas.getContext("2d");
    canvas.addEventListener("click", (event) => {
      const rect = canvas.getBoundingClientRect();
      const x = (event.clientX - rect.left) * canvas.width / rect.width;
      const y = (event.clientY - rect.top) * canvas.height / rect.height;
      const match = [...paths].reverse().find(({ path, lineWidth }) => {
        context.lineWidth = lineWidth;
        return context.isPointInStroke(path, x, y);
      });
      if (match) options.onFlowTransition(match.cell.key);
    });
    viewport.append(canvas);
    const controls = element("div", "radar3-directions radar3-flow-choices");
    for (const cell of cells) {
      const choice = button(`${cell.fromLabel} → ${cell.toLabel} · ${cell.count}`, "quiet-button",
        () => options.onFlowTransition(cell.key));
      choice.dataset.flowTransition = cell.key;
      choice.setAttribute("aria-pressed", String(cell === selected));
      controls.append(choice);
    }
    content.append(viewport, controls);
    if (!selected) {
      content.append(ui.status("empty", "The selected transition is unavailable in this snapshot."));
      return;
    }
    content.append(element("h3", "", `${selected.fromLabel} → ${selected.toLabel} · ${selected.count} symbol${selected.count === 1 ? "" : "s"}`));
    content.append(table(["Symbol", "Previous location", "Current location", "View"], selected.contributors.map((row) => {
      const endpoint = (label, date, event) => {
        const evidence = element("a", "radar3-link", time(date));
        evidence.href = ui.symbolPath(row.symbol, { tab: "map", group: group.id, window: options.window,
          checkpoint: null, as_known_at: null, event });
        const details = element("div", "radar3-evidence-stack");
        details.append(element("span", "", label), evidence);
        return details;
      };
      const open = element("a", "radar3-link", "Open →");
      open.href = ui.symbolPath(row.symbol, { tab: "map", group: group.id, window: options.window,
        checkpoint: null, as_known_at: null, event: row.current_event_id });
      return { cells: [row.symbol, endpoint(selected.fromLabel, row.comparison_observed_at, row.comparison_event_id),
        endpoint(selected.toLabel, row.current_observed_at, row.current_event_id), open] };
    }), "radar3-flow-contributors"));
  }

  function enableDrawerResize(overlay, panel) {
    const desktop = globalObject.matchMedia("(min-width: 821px) and (pointer: fine)");
    const route = globalObject.document.querySelector(".group-evidence-route");
    const key = "edge.radar.drawer-width";
    const apply = (width) => {
      if (!Number.isFinite(width) || width === 0) return;
      route.style.setProperty("--radar4-preferred-width", `clamp(300px, ${Math.round(width)}px, min(67vw, 900px))`);
      route.classList.add("radar4-custom-width");
    };
    try { apply(Number(globalObject.localStorage.getItem(key))); } catch { /* optional preference */ }
    const boundary = element("div", "radar4-drawer-boundary");
    boundary.setAttribute("aria-hidden", "true");
    let drag = null;
    boundary.addEventListener("pointerdown", (event) => {
      if (!desktop.matches || event.button !== 0) return;
      event.preventDefault();
      drag = { id: event.pointerId, start: event.clientX, width: panel.getBoundingClientRect().width };
      boundary.setPointerCapture(event.pointerId);
    });
    boundary.addEventListener("pointermove", (event) => {
      if (drag?.id === event.pointerId) apply(drag.width + drag.start - event.clientX);
    });
    const finish = (event) => {
      if (drag?.id !== event.pointerId) return;
      drag = null;
      try { globalObject.localStorage.setItem(key, String(Math.round(panel.getBoundingClientRect().width))); }
      catch { /* optional preference */ }
    };
    boundary.addEventListener("pointerup", finish);
    boundary.addEventListener("pointercancel", finish);
    overlay.append(boundary);
  }

  function renderDrawer(overview, options) {
    const { drawer } = options;
    if (!drawer) return null;
    const group = overview.groups.find((item) => String(item.id) === drawer.groupId);
    if ((drawer.groupId && !group && !options.historicalBreadth)
      || (drawer.type === "tracker" && drawer.category !== "SD" && !(drawer.symbol
        ? trackerRows(overview, drawer.category, drawer.groupId).some((item) => item.symbol === drawer.symbol)
        : drawer.category === "MSS" && !drawer.groupId ? trackerCount(overview, "MSS") !== null
          : trackerCount(overview, drawer.category, drawer.groupId) > 0))
      || (drawer.type === "breadth" && (!Object.hasOwn(breadthLabels, drawer.category)
        || (!options.historicalBreadth && !(breadthTotals(options.breadth, drawer.groupId)?.counts[drawer.category] > 0))))
      || (drawer.type === "coverage" && !options.opportunities?.reconciliation?.length)
      || (drawer.type === "location-flow" && !group?.location_flow)
      || (["unique", "group"].includes(drawer.type) && !opportunityRows(options.opportunities, drawer.route, drawer.groupId).length)) return null;
    const overlay = element("div", "radar3-drawer-overlay");
    const panel = element("aside", "radar3-drawer");
    panel.id = "groupRadarDrawer";
    panel.tabIndex = -1;
    const header = element("header", "");
    const heading = element("h2", "", "");
    heading.id = "groupRadarDrawerTitle";
    const close = button("×", "quiet-button radar3-drawer-close", options.onCloseDrawer);
    close.setAttribute("aria-label", "Close evidence drawer");
    header.append(heading, close);
    const content = element("div", "radar3-drawer-body");
    if (drawer.type === "tracker" && drawer.category === "SD") stdevDrawer(overview, options, group, heading, content);
    else if (drawer.type === "tracker") eventDrawer(overview, options, group, heading, content);
    else if (drawer.type === "location-flow") locationFlowDrawer(overview, options, group, heading, content);
    else if (drawer.type === "breadth") structureDrawer(options, group, heading, content);
    else if (drawer.type === "coverage") {
      heading.textContent = "Active MSS Reconciliation";
      content.append(element("p", "radar3-drawer-summary", options.opportunities.unified
        ? `${options.opportunities.reconciliation.length} symbols require reconciliation`
        : coverageText(options.opportunities.coverage)));
      content.append(table(["Symbol", "Historical evidence", "View"], options.opportunities.reconciliation.map((row) => {
        if (options.opportunities.unified) {
          const link = element("a", "radar3-link", "Open →");
          link.href = ui.symbolPath(row.symbol, { group: row.groups[0]?.id, window: options.window, tab: "map" });
          const ids = row.coverage?.unresolved_invalidation_mss_ids || [];
          const detail = element("div", "radar3-evidence-stack", ids.length ? "Originating confirmed invalidation pivot unavailable" : "Requires reconciliation");
          for (const id of ids) {
            const exact = element("a", "radar3-link", "Inspect MSS →");
            exact.href = ui.symbolPath(row.symbol,{group:row.groups[0]?.id,window:options.window,tab:"map",event:`mss:${id}`});
            detail.append(exact);
          }
          return { cells: [row.symbol, detail, link] };
        }
        const detail = element("div", "radar3-evidence-stack");
        detail.append(element("strong", "", `${row.formation.direction} · Requires reconciliation`));
        return { cells: [row.symbol, detail, migrationLink(row.formation, options)] };
      })));
    }
    else opportunityDrawer(overview, options, group, heading, content);
    panel.append(header, content);
    overlay.append(panel);
    enableDrawerResize(overlay, panel);
    ui.configureDrawer(panel, { labelledBy: heading.id, close: options.onCloseDrawer, modal: true });
    overlay.addEventListener("click", (event) => { if (event.target === overlay) options.onCloseDrawer(); });
    return overlay;
  }

  function render(overview, options) {
    if (!overview) return { main: ui.status("loading", "Loading Group Radar…"), drawer: null };
    const availableFilter = activeFilter(overview, options.filter, options.opportunities);
    const filterUnavailable = options.preserveFilter && availableFilter === "all"
      && (directions.some((direction) => options.filter === `route:${direction}`)
        || categories.some((category) => options.filter === `event:${category}`));
    const filter = filterUnavailable ? options.filter : availableFilter;
    const filtered = filterUnavailable ? [] : filteredGroups(options.groups, overview, filter, options.opportunities);
    globalObject.document.querySelector("#groupRadarSummary").replaceChildren(summaryPanels(overview, options, filter));
    configureFilter(overview, options, filter);
    const main = element("section", "radar3-results");
    const results = element("div", "");
    const filterSummary = filter === "all" ? null : element("p", "radar3-filter-summary",
      `Showing ${filtered.length} of ${overview.groups.length} groups · ${labelFilter(filter)}`);
    const doc = globalObject.document;
    const search = doc.querySelector("#groupRadarSearch");
    const clear = doc.querySelector("#groupRadarSearchClear");
    const count = doc.querySelector("#groupEvidenceGroupCount");
    const clearSearch = () => {
      search.value = "";
      applySearch();
      search.focus();
    };
    const renderResults = (keepExpanded = false) => {
      const matching = searchedGroups(filtered, options.savedGroups, search.value);
      const searching = Boolean(search.value.trim());
      clear.hidden = !search.value;
      if (filterSummary) filterSummary.hidden = searching;
      count.textContent = searching ? `Groups (${matching.length} of ${filtered.length})` : `Groups (${filtered.length})`;
      if (matching.length) {
        results.replaceChildren(table(["Group", "Members", "IPDA Breadth (P / E / D)", "Location Flow",
          "Migration Structure", "Structure Breadth", "Active MSS Breadth", `Tracker Events (${options.window})`, "View"],
        tableRows(overview, matching, options), "radar3-results-table"));
      } else {
        const message = filterUnavailable ? "Evidence for the active filter is unavailable."
          : searching ? "No groups match your search." : overview.groups.length
          ? "No groups match this filter." : "No saved groups. Create a group to begin.";
        const empty = ui.status("empty", message, "panel radar3-empty");
        if (searching) empty.append(button("Clear search", "quiet-button", clearSearch));
        results.replaceChildren(empty);
      }
      if (keepExpanded && !matching.some((group) => String(group.id) === options.expandedGroup)) {
        const group = options.groups.find((item) => String(item.id) === options.expandedGroup);
        if (group) results.append(element("p", "radar3-filter-summary", "Expanded group is outside the current filter or search."),
          memberWorkspace(overview, options, group));
      }
    };
    const applySearch = () => {
      options.onSearch(search.value);
      renderResults();
    };
    if (!options.keepSearch) search.value = options.search || "";
    search.oninput = applySearch;
    clear.onclick = clearSearch;
    renderResults(options.keepExpanded);
    main.append(results);
    if (filterSummary) main.append(filterSummary);
    main.append(legend());
    return { main, drawer: options.existingDrawer || renderDrawer(options.drawerOverview || overview, {
      ...options, ...options.drawerEvidence,
    }) };
  }

  const api = { mssTrackerDisplay, unifiedReadout, groupOpportunity, opportunityRows, verifiedCoverage, coverageText, trackerCount, trackerRows,
    activeFilter, filteredGroups, searchedGroups, breadthRows, breadthCoverage, memberEvidence, orderedMembers, render };
  globalObject.edgeGroupRadar = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window === "undefined" ? globalThis : window);
