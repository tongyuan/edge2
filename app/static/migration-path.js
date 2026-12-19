(function initializeMigrationPath(globalObject) {
  "use strict";
  const DEFAULT_WINDOW_SIZE = 6;
  const chartViewport = globalObject.edgeChartViewport;
  let model = { symbol: "", records: [], developments: [], selectedDevelopment: null, migrationCount: 0, generated: false, selected: null, hits: [], windowStart: 0, windowSize: DEFAULT_WINDOW_SIZE, intelligence: null, pointers: new Map(), pinchDistance: 0, suppressClick: false, chartOnly: false, priceZoom: 0 };
  let resizeObserver = null;

  function prepareMigrationRecords(rows = []) {
    return rows.map((row) => {
      const lower = Number(row.to_lower ?? row.lower); const upper = Number(row.to_upper ?? row.upper);
      const sequence = Number(row.sequence); const activation = row.activation_event_key || `unlinked:${row.event_key}`;
      const midpoint = Number(row.midpoint);
      const calculated = { midpoint: (lower + upper) / 2 };
      return { ...row, lower, upper, midpoint: Number.isFinite(midpoint) ? midpoint : calculated.midpoint, sequence, time: new Date(row.observed_at).getTime(), chainId: activation, segmentId: activation };
    }).filter((row) => Number.isFinite(row.lower) && Number.isFinite(row.upper) && row.lower <= row.upper && Number.isFinite(row.time) && Number.isFinite(row.sequence))
      .sort((a, b) => a.time - b.time || a.sequence - b.sequence || String(a.event_key).localeCompare(String(b.event_key)));
  }

  function dateLabel(value) { return globalObject.formatOperatorDate?.(value) || "—"; }
  function countLabel(count) { return `${count} migration${count === 1 ? "" : "s"}`; }
  function byId(id) { return document.querySelector(id); }
  function sequenceWindow(records, intelligence) {
    const wanted = new Set((intelligence?.recent_sequence_details || []).map((item) => item.development_id));
    const pivots = [...(intelligence?.pivots || []), intelligence?.latest_development].filter(Boolean);
    const keys = new Set(pivots.filter((item) => wanted.has(item.development_id)).map((item) => item.pivot_event_key));
    const first = records.findIndex((item) => keys.has(item.event_key));
    const start = first < 0 ? latestWindowStart(records.length) : first;
    return { start, size: Math.max(1, records.length - start) };
  }

  function canHidePath(chartOnly) { return !chartOnly; }
  function dismissDetail() { const detail = byId("#migrationRecordDetail"); if (detail) detail.hidden = true; }

  function decimalPlaces(value) {
    const text = String(value ?? "").trim().toLowerCase();
    if (!text || text.includes("e")) {
      const number = Number(value); if (!Number.isFinite(number)) return 0;
      const normalized = number.toFixed(8).replace(/0+$/, "");
      return normalized.includes(".") ? normalized.split(".")[1].length : 0;
    }
    return text.includes(".") ? text.split(".")[1].replace(/0+$/, "").length : 0;
  }

  function migrationPricePrecision(records = []) {
    return Math.min(8, Math.max(0, ...records.flatMap((record) => [
      decimalPlaces(record.to_lower ?? record.lower), decimalPlaces(record.to_upper ?? record.upper),
    ])));
  }

  function niceStep(span, targetTickCount = 5) {
    if (!Number.isFinite(span) || span <= 0) return 1;
    const rough = span / Math.max(1, targetTickCount); const power = 10 ** Math.floor(Math.log10(rough)); const fraction = rough / power;
    return (fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 5 ? 5 : 10) * power;
  }

  function linearPriceScale(records = [], targetTickCount = 5, paddingFactor = .08) {
    const values = records.flatMap((record) => [record.lower, record.upper]).filter(Number.isFinite);
    if (!values.length) return { minimum: 0, maximum: 1, ticks: [0, 1], step: 1 };
    const actualMinimum = Math.min(...values); const actualMaximum = Math.max(...values); const span = actualMaximum - actualMinimum;
    const normalizedPadding = Math.max(.005, Number(paddingFactor) || .08);
    const padding = Math.max(span * normalizedPadding, Math.abs((actualMinimum + actualMaximum) / 2 || 1) * .002);
    const paddedMinimum = actualMinimum - padding; const paddedMaximum = actualMaximum + padding; const step = niceStep(paddedMaximum - paddedMinimum, targetTickCount);
    let minimum = paddedMinimum; let maximum = paddedMaximum;
    if (actualMinimum > 0 && minimum <= 0) minimum = Math.max(Number.EPSILON, paddedMinimum);
    if (maximum <= minimum) maximum = minimum + step;
    const ticks = []; const firstTick = Math.ceil((minimum - (step * 1e-9)) / step) * step;
    for (let value = firstTick; value <= maximum + (step * 1e-9); value += step) { ticks.push(Number(value.toPrecision(12))); if (ticks.length > 12) break; }
    return { minimum, maximum, ticks, step };
  }

  function clampWindowStart(recordCount, requestedStart, windowSize = DEFAULT_WINDOW_SIZE) {
    return chartViewport.clampWindowStart(recordCount, requestedStart, windowSize);
  }
  function latestWindowStart(recordCount, windowSize = DEFAULT_WINDOW_SIZE) { return Math.max(0, recordCount - windowSize); }
  function recordsInWindow(records, windowStart, windowSize = DEFAULT_WINDOW_SIZE) {
    const start = clampWindowStart(records.length, windowStart, windowSize); return records.slice(start, start + windowSize);
  }
  function collisionAwareIndices(positions, minimumGap, required = []) {
    if (!positions.length) return [];
    const requiredSet = new Set(required.filter((index) => index >= 0 && index < positions.length));
    const selected = [...requiredSet].sort((left, right) => positions[left] - positions[right]);
    for (let index = positions.length - 1; index >= 0; index -= 1) {
      if (!requiredSet.has(index) && selected.every((other) => Math.abs(positions[index] - positions[other]) >= minimumGap)) selected.push(index);
    }
    return selected.sort((left, right) => left - right);
  }
  function labelPriority(pivot, selected) {
    if (selected) return 0;
    if (!pivot) return 4;
    if (pivot.maturity === "developing") return 3;
    return ["HIGH", "LOW"].includes(pivot.type) ? 2 : 1;
  }

  function placeStateLabels(candidates, markers, bounds, reserved = []) {
    const occupied = [...reserved];
    const placed = [];
    for (const label of [...candidates].sort((a, b) => a.priority - b.priority || b.index - a.index)) {
      const { x, y, half, side, preferred, priority } = label;
      if (half * 2 > bounds.right - bounds.left) continue;
      const halfHeight = 7;
      const middle = Math.max(bounds.left + half, Math.min(bounds.right - half, x));
      const opposite = y - side * 19;
      const offsets = priority === 4 ? [preferred, preferred + side * 16]
        : [preferred, preferred + side * 16, preferred + side * 32, opposite, opposite - side * 16];
      const top = offsets.find((center) =>
        center - halfHeight >= bounds.top && center + halfHeight <= bounds.bottom
        && occupied.every((other) => Math.abs(center - other.top) >= halfHeight + (other.halfHeight ?? 7) + 3
          || Math.abs(middle - other.middle) >= half + other.half + 5)
        && markers.every((marker) => Math.abs(center - marker.y) >= halfHeight + marker.radius + 1
          || Math.abs(middle - marker.x) >= half + marker.radius + 1));
      if (top === undefined) continue;
      const position = { ...label, middle, top, halfHeight };
      occupied.push(position);
      placed.push(position);
    }
    return placed;
  }

  function visibleRecords() { return recordsInWindow(model.records, model.windowStart, model.windowSize); }
  function formatMigrationPrice(value) { return model.priceFormatter?.format(Number(value)) || model.formatPrice?.(value) || String(value); }

  function renderDetail(record) {
    const target = byId("#migrationRecordDetail"); if (!target || !record) return;
    const latest = record === model.records.at(-1); const range = `${formatMigrationPrice(record.lower)} – ${formatMigrationPrice(record.upper)}`; const hasPrevious = Number.isFinite(Number(record.from_lower)) && Number.isFinite(Number(record.from_upper)); const previous = hasPrevious ? `${formatMigrationPrice(record.from_lower)} – ${formatMigrationPrice(record.from_upper)}` : "—";
    target.replaceChildren(); const heading = document.createElement("strong"); heading.textContent = `#${record.sequence}${latest ? " (Latest)" : ""}`;
    const pivot = structuralPivot(record);
    const rows = [["State", record.event_type === "MRZ_ACTIVATED" ? "Activation" : "Migration"], ["MRZ Range", range], ["Midpoint", formatMigrationPrice(record.midpoint)], ["Route", record.route || "—"], ["Observed At", model.exactTime(record.observed_at)], record.publication_no ? ["Publication checkpoint", `#${record.publication_no} · ${record.verification}`] : ["First Known", record.first_known_at ? model.exactTime(record.first_known_at) : "Unavailable"], ["Canonical Reference", record.evidence_id || record.canonical_evidence_ref || record.event_key || "Unavailable"]];
    if (pivot) rows.splice(2, 0, ["Structural Pivot", `${pivot.type} · ${pivot.maturity}`]);
    if (model.selectedDevelopment?.pivot_event_key === record.event_key) {
      const evidence = model.selectedDevelopment.supporting_event_keys || [];
      rows.splice(3, 0, ["Supporting Migrations", evidence.join(", ") || "Unavailable"]);
    }
    if (hasPrevious) rows.splice(2, 0, ["Previous MRZ", previous]);
    const list = document.createElement("dl"); rows.forEach(([label, value]) => { const dt = document.createElement("dt"); dt.textContent = label; const dd = document.createElement("dd"); dd.textContent = value; list.append(dt, dd); }); target.append(heading, list);
  }

  function structuralPivot(record) {
    const candidates = [...(model.intelligence?.pivots || [])];
    if (model.intelligence?.latest_development) candidates.push(model.intelligence.latest_development);
    if (model.selectedDevelopment) candidates.push(model.selectedDevelopment);
    return candidates.find((item) => item.pivot_event_key === record.event_key) || null;
  }

  function renderWindowControls() {
    const records = visibleRecords(); const older = byId("#migrationOlderButton"); const newer = byId("#migrationNewerButton"); const summary = byId("#migrationWindowSummary");
    if (older) older.disabled = model.windowStart === 0;
    if (newer) newer.disabled = model.windowStart >= latestWindowStart(model.records.length, model.windowSize);
    if (summary) summary.textContent = records.length ? `States #${records[0].sequence}–#${records.at(-1).sequence} · ${records.length} of ${model.records.length}` : "No verified migration states";
  }

  function hitAt(x, y, cycle = false) {
    const label = model.hits.find(item => item.callout && x >= item.left && x <= item.right && y >= item.top && y <= item.bottom);
    if (label) return label;
    const points = model.hits.filter((item) => Math.hypot(x - item.x, y - item.y) <= 10);
    const references = model.hits.filter(item => item.reference && x >= item.left && x <= item.right && Math.abs(y - item.y) <= 5);
    if (!points.length && references.length) {
      const selected = cycle ? references.findIndex(item => item.event.canonical_event_id === model.activeMss?.canonical_event_id) : -1;
      return references[(selected + 1) % references.length];
    }
    const choices = points.length ? points : model.hits.filter((item) => x >= item.left && x <= item.right && y >= item.top && y <= item.bottom);
    if (!choices.length) return null;
    const closest = Math.min(...choices.map((item) => Math.hypot(x - item.x, y - item.y)));
    const matches = choices.filter((item) => Math.hypot(x - item.x, y - item.y) <= closest + 2);
    const selected = cycle ? matches.findIndex((item) => item.event ? item.event.canonical_event_id === model.activeMss?.canonical_event_id : item.record === model.selected) : -1;
    return matches[(selected + 1) % matches.length];
  }

  function renderTiedStates(records) {
    const target = byId("#migrationTiedStates");
    if (!target) return;
    const times = new Map();
    for (const record of records) times.set(record.time, (times.get(record.time) || 0) + 1);
    const tied = records.filter((record) => times.get(record.time) > 1);
    target.hidden = !tied.length;
    target.replaceChildren(...tied.map((record) => {
      const control = document.createElement("button");
      control.className = "quiet-button"; control.type = "button";
      control.textContent = `#${record.sequence}`;
      control.title = model.exactTime(record.observed_at);
      control.setAttribute("aria-label", `State ${record.sequence} · ${control.title}`);
      control.setAttribute("aria-pressed", String(record === model.selected));
      control.addEventListener("click", () => {
        selectRecord(record);
        target.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
      });
      return control;
    }));
  }

  function mssPresentation(event) {
    return event.direction === "SELL"
      ? { color: "#ff727d", label: "Bearish MSS" }
      : { color: "#31ebbc", label: "Bullish MSS" };
  }

  // One marker per canonical migration. An actual invalidation takes visual
  // precedence at a shared state; every distinct event remains selectable.
  function groupMssMarkers(events) {
    const groups = new Map();
    for (const event of events) {
      if (!event.stateKey) continue;
      const group = groups.get(event.stateKey) || [];
      if (!group.some(item => item.canonical_event_id === event.canonical_event_id)) group.push(event);
      groups.set(event.stateKey, group);
    }
    return new Map([...groups].map(([key, events]) => {
      const primary = events.find(event => event.isInvalidation) || events[0];
      return [key, { events, color: primary.isInvalidation ? "#ffc45c" : mssPresentation(primary).color,
        kind: primary.isInvalidation ? "invalidation" : primary.direction === "SELL" ? "bearish" : "bullish" }];
    }));
  }

  function mssGeometry(event, records, visible, x, y, plot) {
    if (!event) return null;
    const find = (key) => records.find((record) => record.event_key === key);
    const broken = find(event.brokenStateKey);
    const trigger = find(event.stateKey);
    const prior = find(event.previousStateKey);
    const corrected = Boolean(event.lifecycle_version);
    const anchor = corrected ? find(event.invalidationStateKey) : broken;
    const price = corrected ? event.invalidation_reference?.midpoint : event.broken_reference?.midpoint;
    const endState = find(event.invalidatingStateKey);
    const invalidatedAt = Date.parse(event.invalidation?.occurred_at || "");
    let endpoint = plot.right;
    if (event.validity === "INVALIDATED") {
      if (endState) endpoint = x(endState);
      else if (Number.isFinite(invalidatedAt)) endpoint = x({time: invalidatedAt});
      else endpoint = trigger ? x(trigger) : plot.left;
    } else if (event.validity === "UNRESOLVED" && trigger) endpoint = x(trigger);
    const inside = (yy) => yy >= plot.top && yy <= plot.bottom;
    const line = (record, value, finish) => {
      if (!record || value == null || !inside(y(value))) return null;
      const start = Math.max(plot.left, x(record));
      const end = Math.min(plot.right, finish);
      return start < end ? {start,end,y:y(value),price:value} : null;
    };
    const isVisible = record => record && visible.includes(record);
    const brokenPrice = event.broken_reference?.midpoint;
    return {
      referenceLine: line(anchor,price,endpoint),
      triggerReference: corrected && trigger ? line(broken,brokenPrice,x(trigger)) : null,
      endpointVisible: endpoint >= plot.left && endpoint <= plot.right,
      broken: isVisible(broken) && inside(y(brokenPrice)) ? {x:x(broken),y:y(brokenPrice)} : null,
      leg: prior && trigger && prior.chainId === trigger.chainId
        ? {from:{x:x(prior),y:y(prior.midpoint)},to:{x:x(trigger),y:y(trigger.midpoint)}} : null,
      trigger: isVisible(trigger) && inside(y(trigger.midpoint)) ? {x:x(trigger),y:y(trigger.midpoint)} : null,
    };
  }

  function placeMssCallouts(items, markers, plot) {
    const placed = [];
    const clamp = (value, low, high) => Math.max(low, Math.min(high, value));
    const intersects = (a, b, gap = 4) => a.x < b.x + b.width + gap && a.x + a.width + gap > b.x
      && a.y < b.y + b.height + gap && a.y + a.height + gap > b.y;
    for (const item of items) {
      const { point, width, height } = item;
      if (width + 6 > plot.right - plot.left || height + 6 > plot.bottom - plot.top) continue;
      const left = plot.left + 3, right = plot.right - width - 3;
      const top = plot.top + 3, bottom = plot.bottom - height - 3;
      const xs = [point.x - width - 12, point.x + 12, point.x - width / 2, left, right];
      const ys = [point.y - height - 10, point.y + 10, top, bottom];
      for (let x = left; x < right; x += 20) xs.push(x);
      for (let y = top; y < bottom; y += 12) ys.push(y);
      let best = null, bestScore = Infinity;
      for (const x of xs) for (const y of ys) {
        const box = {...item, x: clamp(x,left,right), y: clamp(y,top,bottom)};
        if (placed.some(other => intersects(box, other))) continue;
        const obscured = markers.some(marker => intersects(box, {x: marker.cx - 8, y: marker.cy - 8, width: 16, height: 16}, 1));
        if (obscured) continue;
        const crosses = items.filter(other => other.line && other.line.y >= box.y && other.line.y <= box.y + height
          && other.line.start <= box.x + width && other.line.end >= box.x).length;
        const score = Math.hypot(box.x + width/2 - point.x, box.y + height/2 - point.y) + crosses * 180;
        if (score < bestScore) { best = box; bestScore = score; }
      }
      if (best) placed.push(best);
    }
    return placed;
  }

  function drawMssCallout(context, box) {
    const {point, color, title, reference, anchorLabel, invalidatedBy, width, height, x, y} = box;
    context.strokeStyle = color;
    context.lineWidth = box.focused ? 2 : 1;
    context.beginPath();
    context.moveTo(point.x, point.y);
    context.lineTo(Math.max(x, Math.min(x + width, point.x)), Math.max(y, Math.min(y + height, point.y)));
    context.stroke();
    context.fillStyle = "#101d28";
    context.beginPath(); context.roundRect(x,y,width,height,5); context.fill(); context.stroke();
    context.textAlign = "left"; context.fillStyle = color;
    context.font = "600 12px system-ui"; context.fillText(title, x + 7, y + 11);
    context.font = "12px system-ui"; context.fillText(reference, x + 7, y + 27);
    if (invalidatedBy) context.fillStyle = "#ffc45c";
    if (anchorLabel) context.fillText(anchorLabel, x + 7, y + 43);
    if (invalidatedBy) context.fillText(invalidatedBy, x + 7, y + 59);
    return {middle:x+width/2, top:y+height/2, half:width/2, halfHeight:height/2};
  }

  function draw() {
    const records = visibleRecords();
    if (!model.generated || !records.length) return;
    const canvas = byId("#migrationPathCanvas"); const host = byId("#migrationChartScroll"); if (!canvas || !host) return;
    renderWindowControls();
    canvas.dataset.priceZoom = String(model.priceZoom);
    canvas.dataset.selectedState = model.selected?.event_key || "";
    canvas.dataset.brokenState = model.activeMss?.brokenStateKey || "";
    canvas.dataset.visibleStates = records.map((record) => record.sequence).join(",");
    renderTiedStates(records);
    canvas.dataset.windowStart = String(model.windowStart);
    canvas.dataset.windowSize = String(model.windowSize);
    const panel = byId("#migrationPathPanel"); const expanded = panel?.classList.contains("chart-maximized") || globalObject.document.body?.dataset.chartOnly === "migration-path";
    const cssWidth = host.clientWidth - 2; if (cssWidth < 1) return; const cssHeight = expanded ? Math.max(300, host.clientHeight - 2) : model.mssEvents.length && model.mssMode !== "off" ? 330 : cssWidth < 680 ? 286 : 300; const ratio = Math.max(1, globalObject.devicePixelRatio || 1);
    canvas.width = Math.round(cssWidth * ratio); canvas.height = Math.round(cssHeight * ratio); canvas.style.width = `${cssWidth}px`; canvas.style.height = `${cssHeight}px`;
    const context = canvas.getContext("2d"); context.setTransform(ratio, 0, 0, ratio, 0, 0); context.clearRect(0, 0, cssWidth, cssHeight);
    context.font = "12px system-ui"; context.textBaseline = "middle";

    const priceScale = linearPriceScale(records, 5, .08 * (2 ** (-model.priceZoom))); const formattedTicks = priceScale.ticks.map((value) => formatMigrationPrice(value));
    const widestTick = Math.max(0, ...formattedTicks.map((label) => context.measureText(label).width));
    const pad = { left: Math.ceil(widestTick) + 18, right: 26, top: 38, bottom: 48 }; const width = cssWidth - pad.left - pad.right; const height = cssHeight - pad.top - pad.bottom;
    const firstTime = records[0].time; const lastTime = records.at(-1).time; const span = Math.max(1, lastTime - firstTime);
    const x = (item) => lastTime === firstTime
      ? (item.time === firstTime ? pad.left + width / 2 : pad.left + ((item.time - firstTime) / span) * width)
      : pad.left + ((item.time - firstTime) / span) * width;
    const y = (price) => pad.top + (1 - ((price - priceScale.minimum) / (priceScale.maximum - priceScale.minimum))) * height;
    priceScale.ticks.forEach((value, index) => { const yy = y(value); if (yy < pad.top - 1 || yy > pad.top + height + 1) return; context.strokeStyle = "rgba(35,53,70,.72)"; context.lineWidth = 1; context.beginPath(); context.moveTo(pad.left, yy); context.lineTo(cssWidth - pad.right, yy); context.stroke(); context.fillStyle = "#a9b7c6"; context.textAlign = "right"; context.fillText(formattedTicks[index], pad.left - 10, yy); });
    const positions = records.map((item) => ({ item, cx: x(item), cy: y(item.midpoint) }));
    const activeMss = model.mssMode === "off" ? null : model.activeMss?.originalBreak || model.activeMss;
    const displayed = model.mssMode === "all" ? model.mssEvents : model.mssMode === "intact" ? model.mssEvents.filter(e => e.validity === "INTACT")
      : model.mssMode === "selected" && model.activeMss ? [model.activeMss.originalBreak || model.activeMss, ...(model.activeMss.isInvalidation ? [model.activeMss] : model.mssEvents.filter(e => e.isInvalidation && e.mss_id === model.activeMss.mss_id))] : [];
    canvas.dataset.mssMode = model.mssMode;
    canvas.dataset.mssDisplayed = String(displayed.length);
    const plot = { left: pad.left, right: pad.left + width, top: pad.top, bottom: pad.top + height };
    const overlay = mssGeometry(activeMss, model.records, records, x, y, plot);
    const mssColor = activeMss && mssPresentation(activeMss).color;
    const eventMarkers = groupMssMarkers(displayed);
    delete canvas.dataset.brokenPivotPrice;
    delete canvas.dataset.invalidationPivotPrice;
    delete canvas.dataset.mssCallout;
    delete canvas.dataset.mssReferenceStart;
    delete canvas.dataset.mssReferenceEnd;
    delete canvas.dataset.mssIncomingLeg;
    canvas.dataset.activeMss = activeMss?.canonical_event_id || "";
    function clipPlot() {
      context.save();
      context.beginPath();
      context.rect(plot.left, plot.top, width, height);
      context.clip();
    }

    model.hits = [];
    positions.forEach((point, index) => {
      const next = positions[index + 1]; const validityKnown = next && next.item.chainId === point.item.chainId; const bandEnd = validityKnown ? next.cx : point.cx; const top = y(point.item.upper); const bottom = y(point.item.lower); const bandHeight = Math.max(.75, bottom - top);
      context.fillStyle = point.item === model.selected ? "rgba(123,104,238,.82)" : "rgba(105,91,207,.66)"; context.strokeStyle = point.item === model.selected ? "#a99cff" : "#7c70dc"; context.lineWidth = 1;
      if (validityKnown && bandEnd > point.cx) { context.fillRect(point.cx, top, bandEnd - point.cx, bandHeight); context.strokeRect(point.cx, top, bandEnd - point.cx, bandHeight); }
      else { context.beginPath(); context.moveTo(point.cx - 7, top); context.lineTo(point.cx + 7, top); context.stroke(); context.beginPath(); context.moveTo(point.cx - 7, bottom); context.lineTo(point.cx + 7, bottom); context.stroke(); }
      model.hits.push({ record: point.item, x: point.cx, y: point.cy, left: Math.min(point.cx - 10, bandEnd), right: Math.max(point.cx + 10, bandEnd), top: Math.min(top, bottom) - 18, bottom: Math.max(top, bottom) + 18 });
    });

    context.setLineDash([5, 5]); context.strokeStyle = "#758799"; context.lineWidth = 1.25;
    positions.forEach((point, index) => { const previous = positions[index - 1]; if (!previous || previous.item.chainId !== point.item.chainId) return; context.beginPath(); context.moveTo(previous.cx, previous.cy); context.lineTo(point.cx, point.cy); context.stroke(); });
    context.setLineDash([]);
    const selectedVisible = displayed.some(event => event.canonical_event_id === activeMss?.canonical_event_id);
    const callouts = [];
    const overlays = [];
    for (const event of displayed.filter(event => !event.isInvalidation)) {
      const geometry = mssGeometry(event, model.records, records, x, y, plot);
      if (!geometry) continue;
      const focused = event.canonical_event_id === activeMss?.canonical_event_id;
      const {color, label} = mssPresentation(event);
      const invalidated = event.validity === "INVALIDATED";
      const referenceColor = invalidated ? "#ffc45c" : color;
      const evidence = invalidated ? displayed.find(row => row.isInvalidation && row.mss_id === event.mss_id) || event : event;
      clipPlot();
      context.strokeStyle = referenceColor;
      context.globalAlpha = event.validity === "UNRESOLVED" ? .55 : 1;
      if (geometry.triggerReference) {
        const line = geometry.triggerReference;
        context.strokeStyle = color; context.globalAlpha = .8;
        context.lineWidth = 1.3; context.setLineDash([2,4]);
        context.beginPath(); context.moveTo(line.start,line.y); context.lineTo(line.end,line.y); context.stroke();
        context.setLineDash([]); context.globalAlpha = 1; context.strokeStyle = referenceColor;
        model.hits.push({event,reference:true,x:(line.start+line.end)/2,y:line.y,left:line.start,right:line.end,top:line.y-5,bottom:line.y+5});
      }
      if (geometry.referenceLine) {
        const { start, end, y: levelY, price } = geometry.referenceLine;
        if (focused) {
          canvas.dataset.brokenPivotPrice = event.broken_reference?.midpoint;
          canvas.dataset.invalidationPivotPrice = price;
          canvas.dataset.mssReferenceStart = String(start);
          canvas.dataset.mssReferenceEnd = String(end);
        }
        context.lineWidth = focused ? 2.5 : 1.8;
        context.setLineDash(invalidated ? [] : [5, 4]);
        context.beginPath();
        context.moveTo(start, levelY);
        context.lineTo(end, levelY);
        context.stroke();
        context.setLineDash([]);
        if (invalidated && geometry.endpointVisible) {
          context.beginPath(); context.moveTo(end,levelY-4); context.lineTo(end,levelY+4); context.stroke();
        }
        model.hits.push({event:evidence, reference:true, x:(start+end)/2, y:levelY, left:start,right:end,top:levelY-5,bottom:levelY+5});
      }
      if (geometry.leg) {
        if (focused) canvas.dataset.mssIncomingLeg = "true";
        context.strokeStyle = color;
        context.globalAlpha = event.validity === "UNRESOLVED" ? .75 : 1;
        context.lineWidth = focused ? 4 : 3;
        context.beginPath();
        context.moveTo(geometry.leg.from.x, geometry.leg.from.y);
        context.lineTo(geometry.leg.to.x, geometry.leg.to.y);
        context.stroke();
      }
      context.restore();
      const line = geometry.referenceLine;
      const point = invalidated && line ? {x:line.end,y:line.y} : geometry.trigger || (line && {x:line.end,y:line.y});
      if (point) {
        const title = label + (invalidated ? " Invalidated" : event.validity === "UNRESOLVED" ? " Unresolved" : "");
        const exact = value => String(value).replace(/^-?\d+/, digits => digits.replace(/\B(?=(\d{3})+(?!\d))/g, ","));
        const reference = `Broken ${event.broken_reference.type} · ${exact(event.broken_reference.midpoint)}`;
        const anchor = event.invalidation_reference;
        const anchorLabel = anchor ? `Invalidation ${anchor.type} #${anchor.sequence} · ${exact(anchor.midpoint)}` : event.lifecycle_version ? "Invalidation anchor unavailable" : null;
        const invalidatedBy = invalidated && event.invalidation?.trigger?.sequence ? `Invalidated by #${event.invalidation.trigger.sequence}` : null;
        context.font = "600 12px system-ui"; const titleWidth = context.measureText(title).width;
        context.font = "12px system-ui";
        const textWidth = Math.max(...[reference,anchorLabel,invalidatedBy].filter(Boolean).map(text=>context.measureText(text).width));
        callouts.push({point,event:evidence,color,title,reference,anchorLabel,invalidatedBy,width:Math.ceil(Math.max(titleWidth,textWidth))+14,height:37+(anchorLabel?16:0)+(invalidatedBy?16:0),line,focused});
        overlays.push({id:event.canonical_event_id,title,reference,anchorLabel,invalidatedBy,start:line?.start,end:line?.end,price:line?.price,triggerPrice:geometry.triggerReference?.price,invalidated,color:referenceColor});
      }
    }
    canvas.dataset.mssOverlays = JSON.stringify(overlays);
    const renderedMarkers = [];
    positions.forEach((point) => {
      const group = eventMarkers.get(point.item.event_key);
      const broken = selectedVisible && point.item.event_key === activeMss?.brokenStateKey && overlay?.broken;
      const selectedEvent = group?.events.some(event => event.canonical_event_id === model.activeMss?.canonical_event_id);
      const selectedState = point.item === model.selected;
      const px = point.cx, py = point.cy;
      context.fillStyle = group?.color || "#8193a5";
      context.beginPath();
      if (group) {
        context.moveTo(px, py - 7); context.lineTo(px + 7, py);
        context.lineTo(px, py + 7); context.lineTo(px - 7, py); context.closePath();
      } else {
        context.arc(px, py, 5, 0, Math.PI * 2);
      }
      context.fill();
      if (selectedEvent || selectedState || broken) {
        context.strokeStyle = broken ? mssColor : "#fff";
        context.lineWidth = 2;
        context.beginPath();
        if (group) {
          context.moveTo(px, py - 10); context.lineTo(px + 10, py);
          context.lineTo(px, py + 10); context.lineTo(px - 10, py); context.closePath();
        } else {
          context.arc(px, py, 8, 0, Math.PI * 2);
        }
        context.stroke();
      }
      renderedMarkers.push({ state:point.item.event_key, sequence:point.item.sequence,
        x:px, y:py, kind:group?.kind || "midpoint", color:group?.color || "#8193a5",
        eventIds:group?.events.map(event => event.canonical_event_id) || [] });
      // Keep every event selectable at the same coordinate, including an
      // opposing trigger at an invalidating migration. Repeated taps cycle.
      for (const event of group?.events || []) {
        model.hits.unshift({record:point.item,event,x:px,y:py,left:px-8,right:px+8,top:py-8,bottom:py+8});
      }
    });
    canvas.dataset.migrationMarkers = JSON.stringify(renderedMarkers);
    const labels = [];
    const boxes = placeMssCallouts(callouts, positions, plot);
    canvas.dataset.mssLabels = JSON.stringify(boxes.map(({title, reference, anchorLabel, invalidatedBy, event, x, y, width, height}) => ({title, reference, anchorLabel, invalidatedBy, id:event.canonical_event_id, x, y, width, height})));
    for (const box of boxes) {
      labels.push(drawMssCallout(context, box));
      model.hits.unshift({event:box.event,callout:true,x:box.x+box.width/2,y:box.y+box.height/2,left:box.x,right:box.x+box.width,top:box.y,bottom:box.y+box.height});
      if (box.focused) canvas.dataset.mssCallout = box.title;
    }
    const overflow = byId("#migrationMssOverflow");
    if (overflow) {
      const unplaced = callouts.filter(item => !boxes.some(box => box.event.canonical_event_id === item.event.canonical_event_id));
      overflow.hidden = !unplaced.length;
      overflow.replaceChildren(...unplaced.map(item => {
        const button = document.createElement("button");
        button.type = "button"; button.className = "quiet-button";
        button.textContent = [item.title,item.reference,item.anchorLabel,item.invalidatedBy].filter(Boolean).join(" · "); button.style.color = item.color;
        button.onclick = () => model.onMssSelection ? model.onMssSelection(item.event) : showInvestigationSelection(item.event);
        return button;
      }));
    }
    context.font = "12px system-ui";
    const xPositions = positions.map((point) => point.cx);
    const markers = positions.map(({ item, cx, cy }) => ({
      x: cx, y: cy, radius: item === model.selected || item.event_key === activeMss?.brokenStateKey ? 10 : eventMarkers.has(item.event_key) ? 7 : 5,
    }));
    const candidates = positions.map((point, index) => {
      const pivot = structuralPivot(point.item);
      const selected = point.item === model.selected || model.selectedDevelopment?.pivot_event_key === point.item.event_key;
      const side = ["LOW", "HL", "LL", "EL"].includes(pivot?.type) ? 1 : -1;
      const label = pivot ? `${pivot.type}${pivot.maturity === "developing" ? "…" : ""} · #${point.item.sequence}` : `#${point.item.sequence}`;
      return {
        index, label, side, x: point.cx, y: point.cy,
        half: context.measureText(label).width / 2,
        priority: labelPriority(pivot, Boolean(selected)),
        preferred: pivot ? point.cy + side * 19 : y(point.item.upper) - 13,
        color: selected || index === positions.length - 1 ? "#f4f8fb" : "#d3dde6",
      };
    });
    const placed = placeStateLabels(candidates, markers, {
      left: plot.left - 6, right: cssWidth - 4, top: 5, bottom: cssHeight - 34,
    }, labels);
    for (const label of placed) {
      if (label.priority === 4 || (Math.abs(label.top - label.preferred) < 8 && Math.abs(label.middle - label.x) < 8)) continue;
      const side = Math.sign(label.top - label.y);
      context.strokeStyle = label.color;
      context.lineWidth = 1;
      context.beginPath();
      context.moveTo(label.x, label.y + side * markers[label.index].radius);
      context.lineTo(Math.max(label.middle - label.half, Math.min(label.middle + label.half, label.x)), label.top - side * label.halfHeight);
      context.stroke();
    }
    context.textAlign = "center";
    placed.forEach((label) => {
      context.fillStyle = label.color;
      context.fillText(label.label, label.middle, label.top);
    });
    collisionAwareIndices(xPositions, 88, [0, positions.length - 1]).forEach((index) => { const point = positions[index]; context.fillStyle = "#9aacbc"; context.textAlign = index === 0 ? "left" : index === positions.length - 1 ? "right" : "center"; context.fillText(dateLabel(point.item.observed_at).replace(/ \d{4}$/, ""), point.cx, cssHeight - 19); });
    context.strokeStyle = "#6f8293"; context.beginPath(); context.moveTo(pad.left, pad.top + height); context.lineTo(cssWidth - pad.right, pad.top + height); context.stroke();
  }

  function selectRecord(record, { reveal = true } = {}) { if (!record) return; if (model.onSelection) { model.onSelection(record); return; } model.selected = record; if (model.chartOnly) model.activeMss = null; renderDetail(record); const detail = byId("#migrationRecordDetail"); if (detail) detail.hidden = !reveal; draw(); }
  function shiftWindow(direction) {
    const previousStart = model.windowStart; const step = Math.max(1, model.windowSize - 1);
    model.windowStart = clampWindowStart(model.records.length, model.windowStart + (direction * step), model.windowSize);
    if (model.windowStart === previousStart) return;
    model.manualViewport = true;
    if (model.onSelection) draw();
    else { const records = visibleRecords(); selectRecord(direction < 0 ? records[0] : records.at(-1)); }
  }
  function zoom(direction) {
    if (!model.records.length) return;
    model.manualViewport = true;
    if (model.records.length <= 3) {
      const nextPriceZoom = Math.max(-3, Math.min(3, model.priceZoom + (direction < 0 ? 1 : -1)));
      if (nextPriceZoom === model.priceZoom) return;
      model.priceZoom = nextPriceZoom;
      draw();
      return;
    }
    const previousSize = model.windowSize;
    model.windowSize = Math.max(3, Math.min(model.records.length, previousSize + direction));
    if (model.windowSize === previousSize) return;
    model.windowStart = clampWindowStart(model.records.length, model.windowStart, model.windowSize);
    draw();
  }
  function resetView() {
    model.manualViewport = false;
    model.windowSize = model.initialWindow.size;
    model.windowStart = model.initialWindow.start;
    model.priceZoom = 0;
    if (!model.onSelection) model.selected = model.records.at(-1) || null;
    if (model.selected && !model.onSelection) renderDetail(model.selected);
    const detail = byId("#migrationRecordDetail"); if (detail) detail.hidden = true;
    draw();
  }
  function toggleMaximize() {
    const panel = byId("#migrationPathPanel"); const button = byId("#migrationMaximize");
    const active = panel?.classList.toggle("chart-maximized");
    if (button) { button.textContent = active ? "↙" : "⛶"; button.title = active ? "Restore chart" : "Maximize chart"; button.setAttribute("aria-label", button.title); button.setAttribute("aria-pressed", String(Boolean(active))); }
    globalObject.setTimeout(draw, 0);
  }
  function show({ preserveViewport = false, scroll = true, stateOnly = false, selectLatest = true } = {}) { if ((!model.migrationCount && !stateOnly) || !model.records.length) return; model.generated = true; if (!preserveViewport) model.windowStart = latestWindowStart(model.records.length, model.windowSize); if (!model.onSelection && selectLatest) model.selected ||= model.records.at(-1); byId("#migrationPathPanel").hidden = false; byId("#migrationGenerateButton").hidden = true; if (!model.onSelection) renderDetail(model.selected); const detail = byId("#migrationRecordDetail"); if (detail) detail.hidden = true; renderWindowControls(); draw(); if (scroll) byId("#migrationPathPanel").scrollIntoView?.({ behavior: "smooth", block: "nearest" }); }
  function hide() { if (!canHidePath(model.chartOnly)) return; model.generated = false; byId("#migrationPathPanel").hidden = true; if (model.records.length) byId("#migrationGenerateButton").hidden = false; }

  function setData({ symbol, migrations = [], states = [], developments = [], formatPrice, exactTime, checkpoint, legacyTime, autoShow = false, intelligence, onSelection, mssEvents = [], onMssSelection, refreshing = false }) {
    const source = states.length ? states : migrations; const records = prepareMigrationRecords(source); const precision = migrationPricePrecision(records); const migrationCount = migrations.length;
    const params = new URLSearchParams(globalObject.location.search); const requestedSize = Number(params.get("migration_size")); const requestedStart = params.has("migration_start") ? Number(params.get("migration_start")) : NaN;
    const chartOnly = params.get("chart_only") === "1";
    const initialWindow = onSelection ? sequenceWindow(records, intelligence)
      : { start: latestWindowStart(records.length), size: Math.min(DEFAULT_WINDOW_SIZE, Math.max(1, records.length)) };
    const preserve = model.symbol === symbol && (refreshing || (onSelection && model.onSelection === onSelection));
    const keepViewport = Boolean(preserve && (model.manualViewport || Number.isFinite(requestedStart)));
    const windowSize = keepViewport ? Math.max(1, Math.min(model.windowSize, records.length))
      : requestedSize > 0 ? Math.min(records.length || 1, requestedSize) : initialWindow.size;
    let windowStart = Number.isFinite(requestedStart)
      ? clampWindowStart(records.length, requestedStart, windowSize) : initialWindow.start;
    if (keepViewport) {
      const prior = records.findIndex((record) => record.event_key === model.records[model.windowStart]?.event_key);
      windowStart = prior >= 0 ? clampWindowStart(records.length, prior, windowSize) : latestWindowStart(records.length, windowSize);
    }
    const developmentId = params.get("development");
    const selectedDevelopment = developmentId ? (
      developments.find((item) => String(item.id) === developmentId)
      || [...(intelligence?.pivots || []), intelligence?.latest_development].find((item) => item?.development_id === developmentId)
      || null
    ) : null;
    const requestedEvent = params.get("migration_event") || selectedDevelopment?.pivot_event_key;
    const selected = preserve ? records.find((record) => record.event_key === model.selected?.event_key) || null
      : onSelection ? null : records.find((record) => record.event_key === requestedEvent) || records.at(-1) || null;
    const wasGenerated = preserve && model.generated;
    const detailWasOpen = preserve && !byId("#migrationRecordDetail").hidden;
    if (!preserve && !onSelection && requestedEvent && !Number.isFinite(requestedStart) && selected) {
      windowStart = clampWindowStart(records.length, records.indexOf(selected) - Math.floor(windowSize / 2), windowSize);
    }
    const wasHidden = preserve && model.migrationCount && !model.generated;
    const keepMaximized = preserve && byId("#migrationPathPanel").classList.contains("chart-maximized");
    model = { ...model, symbol, records, developments, selectedDevelopment, migrationCount, generated: false,
      selected, hits: [], windowStart, windowSize, initialWindow, formatPrice, exactTime, chartOnly, intelligence,
      onSelection, mssEvents, onMssSelection, mssMode: preserve ? model.mssMode || "all" : ["all", "intact", "selected", "off"].includes(params.get("mss_mode")) ? params.get("mss_mode") : "all",
      activeMss: null, manualViewport: keepViewport, priceZoom: preserve ? model.priceZoom : Math.max(-3, Math.min(3, Number(params.get("migration_price_zoom")) || 0)),
      priceFormatter: new Intl.NumberFormat("en-US", { minimumFractionDigits: precision, maximumFractionDigits: precision }),
      pointers: preserve ? model.pointers : new Map(),
      pinchDistance: preserve ? model.pinchDistance : 0, suppressClick: preserve && model.suppressClick };
    const count = migrationCount; byId("#migrationCountBadge").textContent = countLabel(count); byId("#migrationEmptyState").hidden = count > 0; byId("#migrationGenerateButton").hidden = count === 0; byId("#migrationPathPanel").hidden = true; byId("#migrationLimitedNote").hidden = count === 0 || count > 3;
    const panel = byId("#migrationPathPanel"); panel.classList.toggle("chart-maximized", Boolean(keepMaximized && count));
    const maximize = byId("#migrationMaximize");
    maximize.textContent = keepMaximized && count ? "↙" : "⛶"; maximize.title = keepMaximized && count ? "Restore chart" : "Maximize chart"; maximize.setAttribute("aria-label", maximize.title); maximize.setAttribute("aria-pressed", String(Boolean(keepMaximized && count)));
    const detail = byId("#migrationRecordDetail"); if (detail) detail.hidden = true;
    byId("#migrationLimitedNote").textContent = count ? "Limited verified history; no broader trend is implied."
      : "Only an activation is in scope. No migration path is available.";
    if (!count && records.length) byId("#migrationPathSummary").textContent = "One canonical activation";
    if (count) byId("#migrationPathSummary").textContent = `${countLabel(count)} · ${records.length} canonical states · ${dateLabel(records[0].observed_at)} – ${dateLabel(records.at(-1).observed_at)}`;
    byId("#migrationGenerateButton").onclick = show;
    const hideButton = byId("#migrationHideButton"); hideButton.hidden = !canHidePath(chartOnly); hideButton.onclick = hide;
    byId("#migrationOlderButton").onclick = () => shiftWindow(-1); byId("#migrationNewerButton").onclick = () => shiftWindow(1);
    byId("#migrationZoomIn").onclick = () => zoom(-1); byId("#migrationZoomOut").onclick = () => zoom(1); byId("#migrationResetView").onclick = resetView; byId("#migrationMaximize").onclick = toggleMaximize;
    const dock = byId("#migrationDock");
    globalObject.edgeDocking?.decorateDockButton?.(dock, chartOnly ? "Undock MRZ Migration Path" : "Dock MRZ Migration Path");
    dock.hidden = !chartOnly && !globalObject.edgeDocking?.canDock?.();
    dock.onclick = () => {
      const docking = globalObject.edgeDocking;
      const viewport = { windowStart: model.windowStart, windowSize: model.windowSize, priceZoom: model.priceZoom,
        selectedEventId: model.selected?.event_key, mssEventId: model.activeMss?.canonical_event_id, mssMode: model.mssMode };
      if (chartOnly) {
        const origin = params.get("return");
        const event = viewport.mssEventId || viewport.selectedEventId;
        const changed = viewport.selectedEventId && (viewport.selectedEventId !== params.get("migration_event")
          || !new URL(docking.workspacePath(symbol, origin), globalObject.location.origin).searchParams.has("event"));
        const selection = changed && !model.activeMss && (origin || params.has("migration_event") || model.selected !== model.records.at(-1))
          ? { event, event_kind: null, evidence_id: null, version_id: null, development: null } : {};
        docking.undock(symbol, origin, {
          ...selection, ...(viewport.mssEventId && { event: viewport.mssEventId, event_kind: model.activeMss.event_type }),
          migration_start: viewport.windowStart, migration_size: viewport.windowSize, migration_price_zoom: viewport.priceZoom, mss_mode: viewport.mssMode,
          checkpoint, as_known_at: checkpoint ? null : legacyTime,
        });
        return;
      }
      const opened = docking?.openMigrationPath(symbol, { returnUrl: docking.captureWorkspace(symbol), checkpoint, asKnownAt: legacyTime, ...viewport });
      if (!opened) globalObject.alert?.("The dock window was blocked. Allow pop-ups for EDGE and try again.");
    };
    const mode = byId("#migrationMssMode");
    if (mode) {
      mode.value = model.mssMode;
      mode.onchange = () => { model.mssMode = mode.value; draw(); };
    }
    const fit = byId("#migrationFitMss");
    if (fit) {
      fit.disabled = !model.mssEvents.length;
      fit.onclick = () => {
        const keys = new Set(model.mssEvents.flatMap(event => [event.stateKey, event.brokenStateKey, event.previousStateKey, event.invalidationStateKey, event.invalidatingStateKey, event.originalTriggerStateKey]));
        const indices = model.records.map((record, index) => keys.has(record.event_key) ? index : -1).filter(index => index >= 0);
        if (!indices.length) return;
        // Active validity extends through the current observed migration, even
        // when no later migration has invalidated the break.
        if (model.mssEvents.some(event => event.validity === "INTACT")) indices.push(model.records.length - 1);
        model.windowStart = Math.min(...indices);
        model.windowSize = Math.max(2, Math.max(...indices) - model.windowStart + 1);
        model.windowStart = clampWindowStart(model.records.length, model.windowStart, model.windowSize);
        model.manualViewport = true; model.priceZoom = -1; draw();
      };
    }
    const canvas = byId("#migrationPathCanvas"); canvas.onclick = (event) => { if (model.suppressClick) { model.suppressClick = false; return; } const rect = canvas.getBoundingClientRect(); const hit = hitAt(event.clientX - rect.left, event.clientY - rect.top, true); if (hit?.event) { if (model.onMssSelection) model.onMssSelection(hit.event); else showInvestigationSelection(hit.event); } else if (hit) selectRecord(hit.record); else dismissDetail(); };
    canvas.onwheel = (event) => { event.preventDefault(); if (Math.abs(event.deltaY) > Math.abs(event.deltaX)) zoom(event.deltaY > 0 ? 1 : -1); else shiftWindow(event.deltaX > 0 ? 1 : -1); };
    canvas.onpointerdown = (event) => {
      model.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY, panX: event.clientX });
      model.pinchDistance = 0;
      if (model.pointers.size === 1) model.suppressClick = false;
      canvas.setPointerCapture?.(event.pointerId);
    };
    canvas.onpointermove = (event) => {
      const point = model.pointers.get(event.pointerId);
      if (!point) return;
      point.x = event.clientX;
      point.y = event.clientY;
      if (model.pointers.size > 1) {
        const [first, second] = model.pointers.values();
        const distance = Math.hypot(first.x - second.x, first.y - second.y);
        if (model.pinchDistance && Math.abs(distance - model.pinchDistance) >= 24) {
          zoom(distance > model.pinchDistance ? -1 : 1);
          model.pinchDistance = distance;
          model.suppressClick = true;
        } else if (!model.pinchDistance) model.pinchDistance = distance;
        return;
      }
      const delta = point.x - point.panX;
      if (Math.abs(delta) < 28) return;
      point.panX = point.x;
      shiftWindow(delta < 0 ? 1 : -1);
      model.suppressClick = true;
    };
    const releasePointer = (event) => {
      model.pointers.delete(event.pointerId);
      model.pinchDistance = 0;
      for (const point of model.pointers.values()) point.panX = point.x;
    };
    canvas.onpointerup = releasePointer;
    canvas.onpointercancel = releasePointer;
    canvas.onmousemove = (event) => { const rect = canvas.getBoundingClientRect(); const hit = hitAt(event.clientX - rect.left, event.clientY - rect.top); const pivot = hit && structuralPivot(hit.record); canvas.title = hit ? `MRZ #${hit.record.sequence}${pivot ? ` · ${pivot.type} (${pivot.maturity})` : ""} · ${model.exactTime(hit.record.observed_at)}` : ""; };
    canvas.onkeydown = (event) => { if (event.key === "Escape") { dismissDetail(); return; } if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return; event.preventDefault(); const recordsNow = visibleRecords(); const selectedIndex = recordsNow.findIndex((record) => record === model.selected); const nextIndex = selectedIndex < 0 ? (event.key === "ArrowLeft" ? recordsNow.length - 1 : 0) : event.key === "ArrowLeft" ? selectedIndex - 1 : selectedIndex + 1; if (nextIndex >= 0 && nextIndex < recordsNow.length) selectRecord(recordsNow[nextIndex]); else shiftWindow(event.key === "ArrowLeft" ? -1 : 1); };
    resizeObserver?.disconnect(); if (typeof globalObject.ResizeObserver === "function") { resizeObserver = new globalObject.ResizeObserver(draw); resizeObserver.observe(byId("#migrationChartScroll")); }
    renderWindowControls();
    if (refreshing && wasGenerated && records.length) {
      model.generated = true;
      panel.hidden = false;
      byId("#migrationGenerateButton").hidden = true;
      if (detailWasOpen && selected) {
        renderDetail(selected);
        detail.hidden = false;
      }
      draw();
    } else if (count && !wasHidden && (autoShow || params.get("focus") === "migration-path")) {
      globalObject.requestAnimationFrame(() => {
        if (model.symbol === symbol) show({ preserveViewport: true, scroll: !autoShow, selectLatest: !refreshing });
      });
    }
    if (chartOnly && !refreshing) globalObject.edgeDocking?.trackDockedWindow?.("migration-path");
  }

  function showInvestigationSelection(event, reveal = true) {
    model.selected = model.records.find((record) => record.event_key === event?.stateKey) || null;
    model.activeMss = event?.category === "MSS" ? event : null;
    model.selectedDevelopment = event?.development_id ? event : null;
    const selected = model.records.indexOf(model.selected);
    const related = model.records.findIndex((record) => record.event_key === model.activeMss?.brokenStateKey);
    const previous = model.records.findIndex((record) => record.event_key === model.activeMss?.previousStateKey);
    const original = model.records.findIndex(record => record.event_key === model.activeMss?.originalTriggerStateKey);
    const anchor = model.records.findIndex(record => record.event_key === model.activeMss?.invalidationStateKey);
    const indices = [selected, related, previous, original, anchor].filter((index) => index >= 0);
    if (visibleRecords().length && indices.some((index) => index < model.windowStart || index >= model.windowStart + model.windowSize) && reveal) {
      const first = Math.min(...indices);
      const last = Math.max(...indices);
      model.windowSize = Math.max(model.windowSize, last - first + 1);
      model.windowStart = clampWindowStart(model.records.length, Math.min(first, Math.max(model.windowStart, last - model.windowSize + 1)), model.windowSize);
    }
    if (reveal && selected >= 0 && !model.generated) {
      const stateOnly = !model.migrationCount;
      if (stateOnly) byId("#migrationLimitedNote").hidden = false;
      show({ preserveViewport: true, scroll: false, stateOnly });
    }
    draw();
  }

  function setStructuralIntelligence(intelligence) {
    model.intelligence = intelligence || null;
    if (model.selected) renderDetail(model.selected);
    if (model.generated) draw();
  }

  const exported = { placeMssCallouts, groupMssMarkers, mssGeometry, sequenceWindow, showInvestigationSelection, activeInvestigation: () => model.activeMss, canHidePath, clampWindowStart, collisionAwareIndices, labelPriority, placeStateLabels, countLabel, dismissDetail, latestWindowStart, linearPriceScale, migrationPricePrecision, prepareMigrationRecords, recordsInWindow, setData, setStructuralIntelligence };
  globalObject.edgeMigrationPath = exported;
  if (typeof module === "object" && module.exports) module.exports = exported;
}(globalThis));
