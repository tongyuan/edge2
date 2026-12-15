(function initializeStdevView(globalObject) {
  "use strict";

  const timeframes = { any: "Daily or Weekly", D: "Daily", W: "Weekly", both: "Both qualify" };
  const routes = { all: "All", BTD: "BTD", STR: "STR" };

  function matches(row, { route = "all", timeframe = "any", depth = 1 } = {}) {
    if (route !== "all" && row.route !== route) return false;
    const daily = row.timeframes.D.depth >= depth;
    const weekly = row.timeframes.W.depth >= depth;
    return ({ any: daily || weekly, D: daily, W: weekly, both: daily && weekly })[timeframe];
  }

  function tagText(tag) {
    if (tag.status !== "VALID") return ({
      NOT_SUPPLIED: "Not supplied", UNAVAILABLE: "Unavailable", INVALID: "Invalid", CONFLICTING: "Conflict",
    })[tag.status] || "Unavailable";
    const value = Number(tag.supplied_z);
    return `${value < 0 ? "−" : "+"}${Math.abs(value).toFixed(2)}SD`;
  }

  function inlineTags(row) {
    return `D ${tagText(row.timeframes.D)} · W ${tagText(row.timeframes.W)}`;
  }

  function eventRows(detail) {
    return (detail.stdev?.records || []).map((row) => ({
      ...row, canonical_event_id: row.event_id, source_event_id: row.observation_id,
      event_type: "STDEV_OBSERVATION", effective_at: row.occurred_at,
      label: `STDEV · ${row.route}`, source_tracker: "STDEV", relationship: inlineTags(row),
    }));
  }

  function controls(doc, filters, change, { includeRoute = false, compact = false } = {}) {
    const bar = doc.createElement("div");
    bar.className = "stdev-filter-controls";
    const choices = [
      ...(includeRoute ? [["route", "Route", routes]] : []),
      ["timeframe", "Timeframe", timeframes],
      ["depth", "Minimum extension", Object.fromEntries([1, 2, 3, 4].map(
        (value) => [value, `${value}SD${compact ? "" : " and beyond"}`]))],
    ];
    for (const [key, label, options] of choices) {
      const field = doc.createElement("label");
      field.textContent = label;
      const select = doc.createElement("select");
      select.setAttribute("aria-label", label);
      for (const [value, text] of Object.entries(options)) {
        const option = doc.createElement("option");
        option.value = value;
        option.textContent = text;
        select.append(option);
      }
      if (Object.hasOwn(options, filters[key])) select.value = filters[key];
      select.addEventListener("change", () => change(key, select.value));
      field.append(select);
      bar.append(field);
    }
    return bar;
  }

  function observationDetails(doc, row) {
    const result = doc.createElement("div");
    result.className = "stdev-observation-tags";
    for (const [key, label] of [["D", "Daily"], ["W", "Weekly"]]) {
      const tag = row.timeframes[key];
      const field = doc.createElement("details");
      const header = doc.createElement("summary");
      header.className = tag.depth ? `stdev-route-${row.route}` : "radar3-muted";
      header.textContent = `${label} · ${tagText(tag)}${tag.depth ? " · Qualifies" : ""}`;
      const facts = doc.createElement("dl");
      const operatorTime = globalObject.formatOperatorTimestamp;
      const rows = [
        ["Status", tag.status.replaceAll("_", " ")],
        ["Exact standardized position", tag.supplied_z],
        ["Zone", tag.validated_zone || tag.supplied_zone],
        ["Uncertain at", tag.ambiguous_depths?.map((value) => `${value}SD`).join(", ")],
        ["Reference close (New York)", tag.reference_close_ms && Number.isFinite(new Date(tag.reference_close_ms).valueOf())
          ? operatorTime?.(new Date(tag.reference_close_ms).toISOString()) : null],
        ["EQM", tag.eqm], ["Standard deviation", tag.sd], ["Methodology", tag.methodology],
        ["First known (New York)", tag.first_known_at && operatorTime?.(tag.first_known_at)],
      ];
      for (const [name, value] of rows) {
        if (!value) continue;
        const term = doc.createElement("dt");
        const data = doc.createElement("dd");
        term.textContent = name;
        data.textContent = value;
        facts.append(term, data);
      }
      field.append(header, facts);
      result.append(field);
    }
    return result;
  }

  const api = { matches, tagText, inlineTags, eventRows, controls, observationDetails };
  globalObject.edgeStdevView = api;
  if (typeof module !== "undefined") module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
