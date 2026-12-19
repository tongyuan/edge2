(function initializeOpportunityMap(globalObject) {
  "use strict";

  const STAGE_ORDER = {
    STRUCTURE_ESTABLISHED: 5,
    NEAR_MISS: 4,
    DEVELOPING: 3,
    CONTEXT_OBSERVED: 2,
    HISTORICAL_UNRESOLVED: 1,
  };
  const COLORS = {
    grid: "#223242",
    text: "#91a1b3",
    btd: "#3B82F6",
    str: "#A78BFA",
    mrz: "#14B8A6",
    near: "#C084FC",
  };
  const chartViewport = globalObject.edgeChartViewport;
  const ui = globalObject.edgeInterface;

  // Delegate dismissal so replay and dock renders can replace the map without
  // leaving listeners attached to old controls.
  globalObject.document?.addEventListener("pointerdown", (event) => {
    for (const popup of globalObject.document.querySelectorAll(".opportunity-stdev-settings[open]")) {
      if (!event.composedPath().includes(popup)) popup.open = false;
    }
  }, true);
  globalObject.document?.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    const popup = globalObject.document.querySelector(".opportunity-stdev-settings[open]");
    if (!popup) return;
    event.preventDefault();
    popup.open = false;
    popup.querySelector("summary").focus({ preventScroll: true });
  });

  function node(tag, className, content) {
    const element = globalObject.document.createElement(tag);
    if (className) element.className = className;
    if (content !== undefined) element.textContent = content;
    return element;
  }

  function parseTime(value) {
    return value ? new Date(value).getTime() : Number.NaN;
  }

  function exactTime(value) {
    if (!value) return "Unavailable";
    return globalObject.formatOperatorTimestamp?.(value) || "—";
  }

  function checkpointOf(detail) {
    return detail.evidence_snapshot?.verified_checkpoint || null;
  }

  function chartEnd(detail) {
    return detail.evidence_snapshot?.chart_through || detail.as_known_at || detail.as_of;
  }

  function mrzSpan(detail, item) {
    return checkpointOf(detail) || detail.investigation
      ? [item.effective_at, item.ended_effective_at || chartEnd(detail)]
      : [item.known_at, item.ended_known_at || chartEnd(detail)];
  }

  function replayUrl(path, detail) {
    const token = checkpointOf(detail);
    if (!token || !path?.startsWith("/") || path.startsWith("//")) return path;
    const url = new URL(path, globalObject.location.origin);
    url.searchParams.delete("as_known_at");
    url.searchParams.set("checkpoint", token);
    return `${url.pathname}${url.search}${url.hash}`;
  }

  function canonicalEvidenceHref(detail, options) {
    const checkpoint = checkpointOf(detail);
    const boundary = checkpoint ? { checkpoint } : detail.as_known_at ? { as_known_at: detail.as_known_at } : {};
    const params = new URLSearchParams({ symbol: detail.symbol, from: "watchlists", ...boundary });
    if (options.groupId !== undefined && options.groupId !== null) params.set("group", String(options.groupId));
    if (options.window) params.set("window", String(options.window));
    if (options.returnUrl) params.set("return", replayUrl(String(options.returnUrl), detail));
    if (ui) {
      const { selectedEvidence } = options;
      const scoped = {
        checkpoint, as_known_at: boundary.as_known_at,
        event: selectedEvidence ? eventIdentity(selectedEvidence) : null, event_kind: selectedEvidence?.event_type,
        evidence_id: selectedEvidence?.evidence_id, version_id: selectedEvidence?.version_id,
        instrument_id: detail.evidence_snapshot?.instrument_id,
      };
      return options.embedded
        ? ui.updatePath(ui.currentPath(), { ...scoped, tab: "structural" })
        : ui.symbolPath(detail.symbol, { ...scoped, group: options.groupId, window: options.window,
          returnUrl: options.returnUrl && replayUrl(options.returnUrl, detail) });
    }
    return `/mrz/symbols?${params}`;
  }

  function renderCanonicalEvidenceLink(detail, options = {}) {
    const link = node("a", "opportunity-canonical-link");
    link.href = canonicalEvidenceHref(detail, options);
    link.setAttribute("aria-label", "Open Canonical Evidence");
    link.title = "Open Canonical Evidence";
    const icon = node("span", "opportunity-evidence-icon", "◎");
    icon.setAttribute("aria-hidden", "true");
    link.append(icon, node("span", "", options.label || "Evidence"));
    return link;
  }

  function shortTime(value) {
    return globalObject.formatOperatorDate?.(value, false) || "—";
  }

  function price(value) {
    if (value === null || value === undefined || value === "") return "—";
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) return String(value);
    return numeric.toLocaleString(undefined, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 6,
    });
  }

  function axisPrice(value, symbol, span) {
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) return String(value);
    const upperSymbol = String(symbol || "").toUpperCase();
    const isCrypto = upperSymbol.endsWith("USDT") || upperSymbol.endsWith("USDC");
    let digits = 2;
    if (isCrypto && Math.abs(numeric) < 1) digits = Math.abs(numeric) < 0.01 ? 6 : 4;
    else if (isCrypto && Math.abs(numeric) < 100) digits = 4;
    else if (Number(span) > 0 && Number(span) < 0.01) digits = 4;
    return numeric.toLocaleString(undefined, {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function rangeText(item) {
    if (!item?.lower_bound || !item?.upper_bound) return "—";
    return `${price(item.lower_bound)}–${price(item.upper_bound)}`;
  }

  function stageClass(value) {
    return String(value || "context").toLowerCase().replaceAll("_", "-");
  }

  function eventIdentity(item) {
    return item?.canonical_event_id
      || item?.event_id
      || item?.mrz_lifecycle_event_id
      || [item?.source_tracker, item?.event_type, item?.effective_at, item?.known_at].join(":");
  }

  function focusedEvent(detail, componentState) {
    const rows = timelineRows(detail).filter((item) => !componentState.eventKind || item.event_type === componentState.eventKind);
    const { selectedEventId, evidenceId, versionId } = componentState;
    if (evidenceId || versionId) return rows.find((item) =>
      item.evidence_id === evidenceId && (!versionId || item.version_id === versionId));
    if (!selectedEventId) return null;
    const exact = rows.find((item) => eventIdentity(item) === selectedEventId);
    if (exact) return exact;
    const aliases = rows.filter((item) => item.source_event_id === selectedEventId);
    return aliases.length === 1 ? aliases[0] : null;
  }

  function collectReplayCursors(detail) {
    if (checkpointOf(detail)) return detail.evidence_checkpoints || [checkpointOf(detail)];
    const values = new Set([detail.as_of]);
    for (const at of detail.stdev?.knowledge_times || []) values.add(at);
    [
      ...(detail.observations || []),
      ...(detail.near_miss_events || []),
      ...(detail.mrz_lifecycles || []),
    ].forEach((item) => { if (item.known_at) values.add(item.known_at); });
    return [...values].sort((left, right) => parseTime(left) - parseTime(right));
  }

  function cursorIndexAtOrBefore(cursors, target) {
    const exact = cursors.indexOf(target);
    if (exact >= 0) return exact;
    const targetTime = parseTime(target);
    return cursors.reduce(
      (current, cursor, index) => (parseTime(cursor) <= targetTime ? index : current),
      0,
    );
  }

  function proportionalPosition(value, minimum, maximum) {
    if (!(maximum > minimum)) return 0.5;
    return Math.max(0, Math.min(1, (Number(value) - minimum) / (maximum - minimum)));
  }

  function timeBounds(detail, rangeDays) {
    const times = [];
    (detail.observations || []).forEach((item) => times.push(parseTime(item.effective_at)));
    (detail.near_miss_events || []).forEach((item) => times.push(parseTime(item.effective_at || item.known_at)));
    (detail.mrz_lifecycles || []).forEach((item) => times.push(parseTime(mrzSpan(detail, item)[0])));
    (detail.investigation?.mss || detail.mss || []).forEach((item) => times.push(parseTime(item.effective_at)));
    const finite = times.filter(Number.isFinite);
    const replayCutoff = parseTime(chartEnd(detail));
    const latest = Number.isFinite(replayCutoff) ? replayCutoff : finite.length ? Math.max(...finite) : checkpointOf(detail) ? 0 : Date.now();
    const eligible = finite.filter((value) => value <= latest);
    const earliest = eligible.length ? Math.min(...eligible) : latest - 86400000;
    if (!rangeDays) return { minimum: earliest, maximum: latest };
    return { minimum: latest - rangeDays * 86400000, maximum: latest };
  }

  function chartViewportBounds(detail, componentState) {
    if (!componentState.viewport) componentState.viewport = createOpportunityViewport(detail, componentState.rangeDays);
    return { minimum: componentState.viewport.minimum, maximum: componentState.viewport.maximum };
  }

  function createOpportunityViewport(detail, rangeDays, restored = null) {
    const full = timeBounds(detail, 0);
    const base = chartViewport.createTimeViewport({
      earliest: full.minimum,
      cutoff: full.maximum,
      rangeDays,
    });
    return restored
      ? chartViewport.restoreTimeViewport(base, restored.minimum, restored.maximum)
      : base;
  }

  function refreshOpportunityViewport(previous, next, viewport, rangeDays) {
    const base = createOpportunityViewport(next, rangeDays);
    const priorBase = createOpportunityViewport(previous, rangeDays);
    if (!viewport || (viewport.minimum === priorBase.minimum && viewport.maximum === priorBase.maximum)) return base;
    return { ...base, minimum: viewport.minimum, maximum: viewport.maximum,
      extentMinimum: Math.min(base.extentMinimum, viewport.minimum),
      extentMaximum: Math.max(base.extentMaximum, viewport.maximum),
      baseSpan: Math.max(base.baseSpan, viewport.maximum - viewport.minimum) };
  }

  function retainSelection(prior, updated) {
    if (!prior) return null;
    const identity = ["evidence_id", "version_id", "effective_at", "known_at", "price", "lower_bound", "upper_bound"];
    const proofVersion = (event) => event?.exportProof?.trigger_evidence?.version_id;
    if (updated && proofVersion(prior) === proofVersion(updated)
      && identity.every((key) => (prior[key] ?? null) === (updated[key] ?? null))) return updated;
    return { ...prior, retainedEvidence: true,
      ...(prior.category === "MSS" && {
        support: updated?.support, lifecycle: updated?.lifecycle, currentLifecycle: Boolean(updated?.currentLifecycle),
        opportunity_status: updated?.opportunity_status,
      }),
    };
  }

  function comparisonTimeBounds(details, rangeDays) {
    const all = (details || []).flatMap((detail) => {
      const values = [];
      (detail.observations || []).forEach((item) => values.push(parseTime(item.effective_at)));
      (detail.near_miss_events || []).forEach((item) => values.push(parseTime(item.effective_at || item.known_at)));
      (detail.mrz_lifecycles || []).forEach((item) => values.push(...mrzSpan(detail, item).map(parseTime)));
      values.push(parseTime(chartEnd(detail)));
      return values.filter(Number.isFinite);
    });
    const maximum = all.length ? Math.max(...all) : Date.now();
    const minimum = all.length ? Math.min(...all) : maximum - 86400000;
    return rangeDays
      ? { minimum: Math.max(minimum, maximum - rangeDays * 86400000), maximum }
      : { minimum, maximum };
  }

  function visibleChartItems(detail, bounds) {
    const within = (value) => {
      const time = parseTime(value);
      return Number.isFinite(time) && time >= bounds.minimum && time <= bounds.maximum;
    };
    return {
      observations: (detail.observations || []).filter((item) => within(item.effective_at)),
      near: (detail.near_miss_events || []).filter((item) => item.effective_at && within(item.effective_at)
        && item.lower_bound != null && item.upper_bound != null && Number(item.lower_bound) < Number(item.upper_bound)),
      mrz: (detail.mrz_lifecycles || []).filter((item) => {
        const [start, end] = mrzSpan(detail, item).map(parseTime);
        return start <= bounds.maximum && end >= bounds.minimum;
      }),
    };
  }

  function priceBounds(items) {
    const values = [];
    const add = (value) => {
      const numeric = Number(value);
      if (Number.isFinite(numeric)) values.push(numeric);
    };
    items.observations.forEach((item) => add(item.price));
    items.near.forEach((item) => { add(item.lower_bound); add(item.upper_bound); });
    items.mrz.forEach((item) => {
      add(item.lower_bound); add(item.upper_bound);
      add(item.lower_migration_boundary); add(item.upper_migration_boundary);
    });
    (items.markers || []).forEach((item) => add(item.price));
    if (!values.length) return { minimum: 0, maximum: 1 };
    const minimum = Math.min(...values);
    const maximum = Math.max(...values);
    const padding = Math.max((maximum - minimum) * 0.08, Math.abs(maximum) * 0.01, 0.01);
    return { minimum: minimum - padding, maximum: maximum + padding };
  }

  function drawTriangle(context, xPosition, yPosition, direction, size, fill, stroke = "#0b1119", strokeWidth = 2) {
    const upward = direction === "HIGHER";
    context.beginPath();
    context.moveTo(xPosition, yPosition + (upward ? -size : size));
    context.lineTo(xPosition - size, yPosition + (upward ? size : -size));
    context.lineTo(xPosition + size, yPosition + (upward ? size : -size));
    context.closePath();
    context.fillStyle = fill;
    context.fill();
    context.strokeStyle = stroke;
    context.lineWidth = strokeWidth;
    context.stroke();
  }

  function nearMissDisplayGeometry(anchorX, plotLeft, plotRight, canvasScale = 1, extensionCssPixels = 48) {
    const start = Math.max(plotLeft, Math.min(plotRight, Number(anchorX)));
    const cssPixels = Math.max(40, Math.min(60, Number(extensionCssPixels) || 48));
    const end = Math.min(plotRight, start + cssPixels * Math.max(Number(canvasScale) || 1, 0.01));
    return { start, end, width: Math.max(0, end - start), cssPixels };
  }

  function drawChart(canvas, detail, rangeDays, selectedEventId, onSelect, options = {}) {
    const context = canvas.getContext("2d");
    const width = canvas.width;
    const height = canvas.height;
    const margin = { left: 68, right: 26, top: 30, bottom: 48 };
    const plotWidth = width - margin.left - margin.right;
    const plotHeight = height - margin.top - margin.bottom;
    const times = options.timeBounds || timeBounds(detail, rangeDays);
    const items = visibleChartItems(detail, times);
    const stdev = globalObject.edgeStdevView;
    const stdevRows = detail.investigation?.rows?.filter((item) => item.category === "STDEV") || stdev?.eventRows(detail) || [];
    const visibleStdev = stdevRows.filter((item) =>
      parseTime(item.effective_at) >= times.minimum && parseTime(item.effective_at) <= times.maximum);
    const matchingStdev = new Set(options.stdev?.enabled
      ? visibleStdev.filter((item) => stdev.matches(item, options.stdev)) : []);
    const stdevMarkers = visibleStdev.filter((item) => matchingStdev.has(item) || eventIdentity(item) === selectedEventId);
    items.markers = (detail.investigation?.mss || detail.mss || []).filter((item) => item.price != null && Number.isFinite(Number(item.price))
      && parseTime(item.effective_at) >= times.minimum && parseTime(item.effective_at) <= times.maximum);
    const prices = priceBounds(items);
    const selected = (item) => eventIdentity(item) === selectedEventId || eventIdentity(item) === options.selectedState;
    canvas.dataset.selectedZone = items.mrz.find(selected)?.canonical_event_id || "";
    canvas.dataset.selectedMss = items.markers.find(selected)?.canonical_event_id || "";
    canvas.dataset.selectedNearMiss = items.near.find(selected)?.canonical_event_id || "";
    canvas.dataset.stdevCount = String(matchingStdev.size);
    canvas.dataset.selectedStdev = stdevMarkers.find(selected)?.canonical_event_id || "";
    const x = (value) => margin.left + proportionalPosition(parseTime(value), times.minimum, times.maximum) * plotWidth;
    const y = (value) => margin.top + (1 - proportionalPosition(Number(value), prices.minimum, prices.maximum)) * plotHeight;
    context.clearRect(0, 0, width, height);
    context.fillStyle = "#0b1119";
    context.fillRect(0, 0, width, height);
    context.font = "12px Inter, system-ui, sans-serif";
    context.lineWidth = 1;
    if (checkpointOf(detail) && !chartEnd(detail)) {
      context.fillStyle = COLORS.text;
      context.textAlign = "center";
      context.fillText("No evidence in scope at this checkpoint.", width / 2, height / 2);
      canvas._opportunityHits = [];
      canvas.onclick = null;
      return;
    }
    for (let index = 0; index <= 5; index += 1) {
      const ratio = index / 5;
      const yPosition = margin.top + ratio * plotHeight;
      const priceValue = prices.maximum - ratio * (prices.maximum - prices.minimum);
      context.strokeStyle = COLORS.grid;
      context.beginPath(); context.moveTo(margin.left, yPosition); context.lineTo(width - margin.right, yPosition); context.stroke();
      context.fillStyle = COLORS.text;
      context.textAlign = "right";
      context.fillText(axisPrice(priceValue, detail.symbol, prices.maximum - prices.minimum), margin.left - 10, yPosition + 4);
    }
    const timeTickCount = width < 520 ? 3 : width < 800 ? 4 : 6;
    for (let index = 0; index <= timeTickCount; index += 1) {
      const ratio = index / timeTickCount;
      const xPosition = margin.left + ratio * plotWidth;
      const time = new Date(times.minimum + ratio * (times.maximum - times.minimum));
      context.strokeStyle = "rgba(34,50,66,.48)";
      context.beginPath(); context.moveTo(xPosition, margin.top); context.lineTo(xPosition, height - margin.bottom); context.stroke();
      context.fillStyle = COLORS.text;
      context.textAlign = index === 0 ? "left" : index === timeTickCount ? "right" : "center";
      context.fillText(shortTime(time), xPosition, height - 20);
    }
    context.textAlign = "left";
    context.fillStyle = "#c5d1dd";
    context.fillText("Price", 12, 18);
    context.textAlign = "right";
    context.fillText("Event time (New York) →", width - margin.right, height - 5);

    if (options.timeCursor && Number.isFinite(parseTime(options.timeCursor))) {
      const cursorX = x(options.timeCursor);
      context.save();
      context.setLineDash([4, 4]);
      context.strokeStyle = "rgba(226,232,240,.7)";
      context.lineWidth = 1;
      context.beginPath();
      context.moveTo(cursorX, margin.top);
      context.lineTo(cursorX, height - margin.bottom);
      context.stroke();
      context.restore();
    }

    const zoneHits = [];
    const selectedNearZones = [];
    const canvasScale = width / Math.max(1, canvas.getBoundingClientRect().width || width);
    items.near.forEach((item) => {
      const geometry = nearMissDisplayGeometry(
        x(item.effective_at),
        margin.left,
        width - margin.right,
        canvasScale,
      );
      const start = geometry.start;
      const end = geometry.end;
      const top = y(item.upper_bound);
      const bottom = y(item.lower_bound);
      const isSelected = selected(item);
      context.save();
      context.strokeStyle = isSelected ? "rgba(192,132,252,.72)" : COLORS.near;
      context.lineWidth = isSelected ? 2 : 1.5;
      context.setLineDash([6, 4]);
      context.strokeRect(start, top, Math.max(2, geometry.width), Math.max(2, bottom - top));
      context.restore();
      const hit = { start, end: start + Math.max(2, geometry.width), bandTop: top, bandBottom: top + Math.max(2, bottom - top), left: start, right: Math.max(start + 14 * canvasScale, end), top: Math.min(top, bottom) - 5 * canvasScale, bottom: Math.max(top + 10 * canvasScale, bottom + 5 * canvasScale), item, kind: "near" };
      zoneHits.push(hit);
      if (isSelected) selectedNearZones.push({ start, end, top, bottom, item });
    });
    items.mrz.forEach((item) => {
      const [beginsAt, endsAt] = mrzSpan(detail, item);
      const start = Math.max(margin.left, x(beginsAt));
      const end = Math.min(width - margin.right, x(endsAt));
      const top = y(item.upper_bound);
      const bottom = y(item.lower_bound);
      context.fillStyle = "rgba(20,184,166,.16)";
      context.fillRect(start, top, Math.max(2, end - start), Math.max(3, bottom - top));
      context.strokeStyle = selected(item) ? "#d8fff4" : COLORS.mrz;
      context.lineWidth = selected(item) ? 3 : 1;
      context.strokeRect(start, top, Math.max(2, end - start), Math.max(3, bottom - top));
      context.save();
      context.setLineDash([5, 4]);
      context.strokeStyle = "rgba(20,184,166,.48)";
      [item.lower_migration_boundary, item.upper_migration_boundary].forEach((boundary) => {
        context.beginPath(); context.moveTo(start, y(boundary)); context.lineTo(end, y(boundary)); context.stroke();
      });
      context.restore();
      zoneHits.push({ left: start, right: Math.max(start + 8, end), top: Math.min(top, bottom), bottom: Math.max(top + 8, bottom), item, kind: "mrz" });
    });

    const pointHits = [];
    items.observations.forEach((item) => {
      const xPosition = x(item.effective_at);
      const yPosition = y(item.price);
      const identity = eventIdentity(item);
      const routeColor = item.route === "BTD" ? COLORS.btd : COLORS.str;
      context.beginPath(); context.arc(xPosition, yPosition, 5, 0, Math.PI * 2);
      context.fillStyle = routeColor;
      context.fill();
      context.strokeStyle = "#0b1119";
      context.lineWidth = 1.5;
      context.stroke();
      if (eventIdentity(item) === selectedEventId) {
        context.beginPath(); context.arc(xPosition, yPosition, 10, 0, Math.PI * 2);
        context.strokeStyle = "#ffffff"; context.lineWidth = 2; context.stroke();
      }
      pointHits.push({ x: xPosition, y: yPosition, radius: 12, item });
    });
    for (const item of stdevMarkers) {
      const px = x(item.effective_at), py = y(item.price);
      context.beginPath(); context.arc(px, py, selected(item) ? 7 : 5, 0, Math.PI * 2);
      context.fillStyle = item.route === "BTD" ? "#31ebbc" : "#ff626f";
      context.fill();
      context.strokeStyle = selected(item) ? "#ffffff" : "#102733";
      context.lineWidth = selected(item) ? 2.5 : 1.5;
      context.stroke();
      pointHits.push({ x: px, y: py, radius: 6, item, kind: "stdev" });
    }
    items.markers.forEach((item) => {
      const px = x(item.effective_at), py = y(item.price);
      context.beginPath();
      context.moveTo(px, py - 7); context.lineTo(px + 7, py); context.lineTo(px, py + 7);
      context.lineTo(px - 7, py); context.closePath();
      context.fillStyle = item.isInvalidation ? "#ffc45c" : item.validity === "INVALIDATED" ? "#6f597e" : "#bc76f5"; context.fill();
      context.strokeStyle = item.isInvalidation ? "#ffdf94" : item.direction === "SELL" ? "#ff727d" : "#31ebbc";
      context.lineWidth = selected(item) ? 3 : 1.5; context.stroke();
      pointHits.unshift({ x: px, y: py, radius: 9, item });
    });
    selectedNearZones.forEach(({ start, end, top, bottom }) => {
      context.save();
      context.setLineDash([7, 3]);
      context.strokeStyle = "#f3e6ff";
      context.lineWidth = 3;
      context.strokeRect(start, top, Math.max(2, end - start), Math.max(2, bottom - top));
      context.restore();
    });
    canvas._opportunityHits = [...pointHits, ...zoneHits];
    const inZone = (hit, x, y) => x >= hit.left && x <= hit.right && y >= hit.top && y <= hit.bottom;
    const pointer = (event) => {
      const box = canvas.getBoundingClientRect();
      return [(event.clientX - box.left) * (canvas.width / box.width),
        (event.clientY - box.top) * (canvas.height / box.height)];
    };
    function targets(x, y) {
      const nearby = pointHits
        .map((hit) => ({ hit, distance: Math.hypot(hit.x - x, hit.y - y) }))
        .filter(({ hit, distance }) => distance <= hit.radius)
        .sort((left, right) => left.distance - right.distance);
      const mss = nearby.find(({ hit, distance }) => hit.item.category === "MSS" && distance <= 5 * canvasScale);
      if (mss) return [mss.hit];
      const exactStdev = nearby.filter(({ hit, distance }) => hit.kind === "stdev" && distance <= 5)
        .map(({ hit }) => hit);
      const point = nearby[0];
      const matchingZones = zoneHits.filter((hit) => inZone(hit, x, y));
      const near = matchingZones.filter((hit) => hit.kind === "near");
      // The visible band owns its hit area even when a route observation sits on it.
      const band = near.filter((hit) => x >= hit.start - 3 * canvasScale && x <= hit.end + 3 * canvasScale
        && y >= hit.bandTop - 3 * canvasScale && y <= hit.bandBottom + 3 * canvasScale);
      if (band.length) return [...band, ...exactStdev];
      const edge = detail.investigation && matchingZones.find((hit) => hit.kind === "mrz"
        && Math.min(Math.abs(y - (hit.top + 5)), Math.abs(y - (hit.bottom - 5))) <= 2);
      if (edge) return [edge, ...exactStdev];
      if (exactStdev.length) return exactStdev;
      if (point) return [point.hit];
      return near.length ? near : matchingZones;
    }
    canvas.onmousemove = detail.investigation ? (event) => {
      const [hit] = targets(...pointer(event));
      canvas.title = hit ? `${globalObject.edgeSymbolInvestigation.label(hit.item)} · ${exactTime(hit.item.effective_at)}` : "";
    } : null;
    canvas.onclick = (event) => {
      if (canvas._suppressOpportunityClick) { canvas._suppressOpportunityClick = false; return; }
      const candidates = targets(...pointer(event));
      if (!candidates.length) return;
      const selectedIndex = candidates.findIndex((hit) => eventIdentity(hit.item) === selectedEventId);
      onSelect(candidates[(selectedIndex + 1) % candidates.length].item);
    };

  }

  function renderLegend(options = {}) {
    const legend = node("div", "opportunity-map-legend");
    [
      ["btd", "BTD observation"], ["str", "STR observation"],
      ["mrz", "MRZ zone"], ["near", "Near Miss candidate"],
      ...(options.investigation || options.docked ? [["mss", "MSS"], ["mss-invalidated", "Invalidated MSS"], ["mss-invalidation", "Invalidation"]] : []),
      ...(options.stdev ? [["stdev-btd", "BTD STDEV"], ["stdev-str", "STR STDEV"]] : []),
    ].forEach(([tone, label]) => {
      const item = node("span", tone);
      item.append(node("i", ""), node("b", "", label));
      legend.append(item);
    });
    return legend;
  }

  function renderEventDetails(target, item, options = {}) {
    target.replaceChildren();
    if (!item) {
      target.append(node("p", "", "Select a chart marker to inspect its canonical evidence."));
      return;
    }
    const heading = node("div", "opportunity-selected-event-heading");
    heading.append(
      node("strong", "", `${item.symbol ? `${item.symbol} · ` : ""}${item.source_tracker} · ${item.event_type}`),
      node("span", "", item.canonical_event_id),
    );
    if (options.copySelected) {
      const actions = node("div", "symbol-selected-actions");
      const copy = node("button", "quiet-button", "Copy Selected");
      const feedback = node("small", "symbol-copy-feedback");
      copy.type = "button";
      feedback.setAttribute("role", "status");
      copy.addEventListener("click", () => globalObject.edgeZoneMapping.copyWithFeedback(copy, feedback, options.copySelected));
      actions.append(copy, feedback);
      heading.append(actions);
    }
    if (options.onClose) {
      const close = node("button", "quiet-button", "Close");
      close.type = "button";
      close.addEventListener("click", options.onClose);
      heading.append(close);
    }
    if (item.category === "STDEV") {
      target.append(heading, node("p", "", `${item.observation_type} · ${item.price} · ${exactTime(item.effective_at)}`),
        globalObject.edgeStdevView.observationDetails(target.ownerDocument, item));
      return;
    }
    const grid = node("dl", "opportunity-selected-event-grid");
    [
      ["Event time", exactTime(item.effective_at)],
      item.publication_no ? ["Publication checkpoint", `#${item.publication_no} · ${item.verification?.replaceAll("_", " ") || "published"}`]
        : ["First known", exactTime(item.known_at)],
      ["Price", price(item.price)],
      ["Bounds", rangeText(item)],
      ["Route", item.route || item.mrz_route || "—"],
      ["IPDA location", item.ipda_location_label || item.structural_location || "—"],
      ["MRZ lifecycle", item.mrz_lifecycle_event_id || "—"],
      ["Chart marker", item._classifications?.join(" + ") || item.route || item.direction || item.source_tracker || "Canonical evidence"],
      ["Relationship", item.relationship || "Canonical chart evidence"],
    ].forEach(([term, value]) => {
      grid.append(node("dt", "", term), node("dd", "", value));
    });
    target.append(heading, grid);
  }

  function timelineRows(detail) {
    const records = new Map();
    const structural = detail.structural_intelligence || {};
    const structuralRows = [...(structural.pivots || [])];
    if (structural.latest_development && !structuralRows.some((item) => item.development_id === structural.latest_development.development_id)) structuralRows.push(structural.latest_development);
    const sources = [
      [detail.observations || [], "Route observation"],
      [detail.near_miss_events || [], "Near Miss"],
      [detail.mrz_lifecycles || [], "MRZ"],
      [detail.mss || [], "MSS"],
      [globalObject.edgeStdevView?.eventRows(detail) || [], "STDEV"],
      [structuralRows.map((item) => ({
        ...item,
        canonical_event_id: item.development_id,
        event_type: `STRUCTURAL_${item.type}_${String(item.maturity || "").toUpperCase()}`,
        effective_at: item.event_time,
        known_at: item.confirmation_time || item.first_known_time,
        source_tracker: "structural_intelligence",
        relationship: `${item.type} · ${item.maturity} · detector ${item.detector_version}`,
        lower_bound: item.lower,
        upper_bound: item.upper,
      })), "Structural Development"],
    ];
    sources.forEach(([items, classification]) => items.forEach((item) => {
      const identity = eventIdentity(item);
      const existing = records.get(identity);
      if (!existing) {
        records.set(identity, {
          ...item,
          _classifications: [classification === "Route observation" ? (item.route || classification) : classification],
          _trackers: [item.source_tracker].filter(Boolean),
        });
        return;
      }
      Object.entries(item).forEach(([key, value]) => {
        if ((existing[key] === null || existing[key] === undefined || existing[key] === "") && value !== null && value !== undefined) existing[key] = value;
      });
      const visualClassification = classification === "Route observation" ? (item.route || classification) : classification;
      if (!existing._classifications.includes(visualClassification)) existing._classifications.push(visualClassification);
      if (item.source_tracker && !existing._trackers.includes(item.source_tracker)) existing._trackers.push(item.source_tracker);
    }));
    return [...records.values()].sort((left, right) => parseTime(right.effective_at) - parseTime(left.effective_at)
      || (right.publication_no ?? parseTime(right.known_at)) - (left.publication_no ?? parseTime(left.known_at))
      || eventIdentity(left).localeCompare(eventIdentity(right)));
  }

  function timelineRowsForMode(detail, mode = "all") {
    const rows = timelineRows(detail);
    if (mode !== "key") return rows;
    return rows.filter((item) => item._classifications?.some((value) => ["Near Miss", "MRZ", "Structural Development"].includes(value)));
  }

  function sharedCategory(category) {
    return ({ observation: "Observation", pivot: "Structural evidence", reference: "Evidence reference", MRZ: "MIG" })[category] || category;
  }

  function timelineBody(rows, onSelect, unified = false) {
    const body = node("tbody", "");
    rows.forEach((item) => {
      const row = node("tr", "");
      row.tabIndex = 0;
      row.dataset.eventId = eventIdentity(item);
      const evidence = (unified && (item.broken_reference
        ? `Broken ${item.broken_reference.type} · ${item.broken_reference.midpoint}${item.invalidation_reference ? ` · Invalidation ${item.invalidation_reference.type} ${item.invalidation_reference.midpoint}` : ""}`
        : item.opportunity_status ? item.opportunity_status.replaceAll("_", " ")
          : item.development_id ? globalObject.edgeSymbolInvestigation.pivotProvenance(item)
          : item.deviation_pct != null ? `${Number(item.deviation_pct).toFixed(2)}% deviation` : null))
        || item.relationship
        || item.ipda_location_label
        || item.structural_location
        || "Canonical observed evidence";
      const observed = exactTime(item.effective_at);
      const timeCell = node("td", "opportunity-event-time");
      timeCell.append(node("time", "", observed));
      const boundary = unified ? null : item.seal_recorded_at ? `Sealed ${exactTime(item.seal_recorded_at)}`
        : item.publication_no ? `Publication #${item.publication_no}`
          : item.known_at ? `Known ${exactTime(item.known_at)}` : "First-known time unavailable";
      if (boundary) timeCell.append(node("small", "", boundary));
      row.append(
        timeCell,
        node("td", "", unified ? sharedCategory(item.category) : item._trackers?.join(" + ") || item.source_tracker),
        node("td", "", unified ? globalObject.edgeSymbolInvestigation.label(item) : item.event_type),
        node("td", "", item.development_id && item.price != null ? String(item.price) : item.price ? price(item.price) : rangeText(item)),
        node("td", "", evidence),
      );
      row.setAttribute("aria-label", `${item.event_type}; occurred ${observed}${boundary ? `; ${boundary}` : ""}`);
      row.addEventListener("click", () => onSelect(item));
      row.addEventListener("keydown", (event) => {
        if (event.target === row && (event.key === "Enter" || event.key === " ")) { event.preventDefault(); onSelect(item); }
      });
      body.append(row);
    });
    if (!rows.length) {
      const row = node("tr", ""); const cell = node("td", "opportunity-empty", "No evidence is known at this replay cursor."); cell.colSpan = 5; row.append(cell); body.append(row);
    }
    return body;
  }

  function renderTimeline(detail, onSelect, expanded = false, mode = "all", unified = false, scopedRows = null, selectedId = null) {
    const wrap = node("div", "opportunity-timeline-wrap");
    wrap.classList.toggle("expanded", expanded);
    const table = node("table", "opportunity-timeline-table");
    const head = node("thead", "");
    head.innerHTML = scopedRows
      ? "<tr><th>Occurred at (New York)</th><th>Category</th><th>Event</th><th>Price / bounds</th><th>Details</th></tr>"
      : "<tr><th>Observed / known</th><th>Tracker</th><th>Event</th><th>Price / structural zone</th><th>Evidence details</th></tr>";
    const rows = scopedRows || timelineRowsForMode(detail, mode);
    const selectedIndex = selectedId ? rows.findIndex((row) => eventIdentity(row) === selectedId) : -1;
    const visibleRows = expanded ? rows : selectedIndex >= 8 ? [...rows.slice(0, 7), rows[selectedIndex]] : rows.slice(0, 8);
    table.append(head, timelineBody(visibleRows, onSelect, unified)); wrap.append(table); return wrap;
  }

  function renderMapComponent(target, detail, componentState, options = {}) {
    const mapPanel = node("section", `opportunity-map-panel panel${options.docked ? " docked-opportunity-map-panel" : ""}`);
    mapPanel.classList.toggle("maximized", Boolean(componentState.maximized));
    globalObject.document.body.classList.toggle("opportunity-map-maximized", Boolean(componentState.maximized));
    const mapHeader = node("header", "opportunity-panel-heading");
    mapPanel.setAttribute("aria-label", "Opportunity Map (Time × Price)");
    const mapping = options.mappingActions || (options.docked && globalObject.edgeZoneMapping
      ? (componentState.mapping ||= globalObject.edgeZoneMapping.controls(detail.symbol)).element : null);
    if (options.docked && componentState.mapping) componentState.mapping.setContext(detail, Boolean(checkpointOf(detail) || globalObject.location.search.includes("as_known_at=")));
    const title = mapping || node("div", "");
    if (!mapping) title.append(node("strong", "", "Opportunity Map (Time × Price)"),
      node("small", "", "Actual event time · linear instrument price"));
    const mapTools = node("div", "opportunity-map-tools");
    const ranges = node("div", "opportunity-range-controls");
    let redraw = () => {};
    const legend = renderLegend({ investigation: Boolean(detail.investigation), docked: options.docked, stdev: Boolean(detail.stdev) });
    if (detail.stdev && globalObject.edgeStdevView) {
      const settings = componentState.stdev ||= { enabled: false, timeframe: "any", depth: 1, ...options.initialStdev };
      const popup = node("details", "opportunity-stdev-settings");
      const trigger = node("summary", "quiet-button", "STDEV overlay");
      popup.append(trigger);
      const choices = node("div", "opportunity-stdev-options");
      const toggle = node("input", "");
      toggle.type = "checkbox";
      toggle.checked = settings.enabled;
      const toggleLabel = node("label", "", "Show STDEV observations");
      toggleLabel.prepend(toggle);
      const reflectEnabled = () => {
        trigger.classList.toggle("is-stdev-enabled", settings.enabled);
        trigger.setAttribute("aria-description", settings.enabled ? "Overlay enabled" : "Overlay disabled");
        legend.querySelectorAll(".stdev-btd, .stdev-str").forEach((item) => { item.hidden = !settings.enabled; });
      };
      toggle.addEventListener("change", () => {
        settings.enabled = toggle.checked;
        reflectEnabled();
        redraw();
      });
      reflectEnabled();
      choices.append(toggleLabel, globalObject.edgeStdevView.controls(mapPanel.ownerDocument, settings, (key, value) => {
        settings[key] = value;
        redraw();
      }, { compact: true }));
      popup.append(choices);
      mapTools.append(popup);
    }
    const rangeButtons = new Map();
    [[0, "All"], [90, "90D"], [30, "30D"]].forEach(([days, label]) => {
      const button = node("button", "", label); button.type = "button"; button.setAttribute("aria-pressed", String(componentState.rangeDays === days));
      button.addEventListener("click", () => {
        componentState.rangeDays = days;
        componentState.viewport = createOpportunityViewport(detail, days);
        rangeButtons.forEach((item, value) => item.setAttribute("aria-pressed", String(value === days)));
        options.onRangeChange?.(days, componentState.stdev);
        redraw();
      });
      rangeButtons.set(days, button);
      ranges.append(button);
    });
    mapTools.append(ranges);
    const chartControls = node("div", "chart-workspace-controls opportunity-chart-controls");
    chartControls.setAttribute("role", "toolbar");
    chartControls.setAttribute("aria-label", "Opportunity chart controls");
    const chartButton = (label, icon) => {
      const button = node("button", "quiet-button chart-tool", icon);
      button.type = "button";
      button.title = label;
      button.setAttribute("aria-label", label);
      return button;
    };
    const zoomOut = chartButton("Zoom out", "−");
    const zoomIn = chartButton("Zoom in", "+");
    const reset = chartButton("Reset chart view", "↺");
    const maximize = chartButton("Maximize chart", "⛶"); maximize.setAttribute("aria-pressed", "false");
    zoomOut.addEventListener("click", () => { componentState.viewport = chartViewport.zoomTimeViewport(componentState.viewport, 1 / 1.35); redraw(); });
    zoomIn.addEventListener("click", () => { componentState.viewport = chartViewport.zoomTimeViewport(componentState.viewport, 1.35); redraw(); });
    reset.addEventListener("click", () => { componentState.viewport = createOpportunityViewport(detail, componentState.rangeDays); redraw(); });
    maximize.textContent = componentState.maximized ? "↙" : "⛶"; maximize.title = componentState.maximized ? "Restore chart" : "Maximize chart"; maximize.setAttribute("aria-label", maximize.title); maximize.setAttribute("aria-pressed", String(Boolean(componentState.maximized)));
    maximize.addEventListener("click", () => {
      componentState.maximized = !componentState.maximized;
      const active = componentState.maximized; mapPanel.classList.toggle("maximized", active); document.body.classList.toggle("opportunity-map-maximized", active);
      maximize.textContent = active ? "↙" : "⛶"; maximize.title = active ? "Restore chart" : "Maximize chart"; maximize.setAttribute("aria-label", maximize.title); maximize.setAttribute("aria-pressed", String(active));
      globalObject.requestAnimationFrame(redraw);
    });
    chartControls.append(zoomOut, zoomIn, reset);
    let dockSelection = null;
    if (options.docked) {
      if (globalObject.edgeDocking?.createDockButton) {
        const undock = globalObject.edgeDocking.createDockButton("Undock Opportunity Map");
        undock.addEventListener("click", () => {
          const selection = dockSelection ? {
            event: dockSelection.stateKey && dockSelection.category !== "MSS" ? dockSelection.stateKey : eventIdentity(dockSelection),
            event_kind: dockSelection.event_type, evidence_id: null, version_id: null, development: null,
          } : {};
          globalObject.edgeDocking.undock(detail.symbol, options.returnUrl, {
            ...selection, map_range: componentState.rangeDays,
            map_view_start: mapPanel.dataset.viewStart, map_view_end: mapPanel.dataset.viewEnd,
            map_stdev: mapPanel.dataset.stdev, map_stdev_timeframe: mapPanel.dataset.stdevTimeframe,
            map_stdev_depth: mapPanel.dataset.stdevDepth,
            checkpoint: checkpointOf(detail), as_known_at: new URLSearchParams(globalObject.location.search).get("as_known_at"),
          });
        });
        chartControls.append(undock);
      }
    } else if (globalObject.edgeDocking?.canDock()) {
      const dock = globalObject.edgeDocking.createDockButton("Dock Opportunity Map");
      dock.addEventListener("click", () => {
        const opened = globalObject.edgeDocking.openOpportunityMap(detail.symbol, {
          checkpoint: checkpointOf(detail),
          asKnownAt: detail.investigation?.scope !== "current" ? detail.as_known_at : null,
          rangeDays: componentState.rangeDays,
          viewStart: componentState.viewport?.minimum,
          viewEnd: componentState.viewport?.maximum,
          selectedEventId: componentState.selected?.category === "MSS" ? componentState.selectedEventId
            : componentState.selected?.stateKey || componentState.selectedEventId,
          stdev: componentState.stdev,
          returnUrl: replayUrl(globalObject.edgeDocking.captureWorkspace(detail.symbol), detail),
        });
        if (!opened) globalObject.alert?.("The dock window was blocked. Allow pop-ups for EDGE and try again.");
      });
      chartControls.append(dock);
    }
    chartControls.append(maximize);
    mapTools.append(chartControls);
    mapHeader.append(title, mapTools); mapPanel.append(mapHeader);
    const scroll = node("div", "opportunity-chart-scroll");
    const canvas = node("canvas", "opportunity-map-canvas"); canvas.width = 1120; canvas.height = 280; canvas.setAttribute("aria-label", `Time-price opportunity map for ${detail.symbol}`); canvas.tabIndex = 0;
    scroll.append(canvas); mapPanel.append(scroll, legend);
    const details = node("div", "opportunity-selected-event");
    const previouslySelected = detail.investigation ? componentState.selected : focusedEvent(detail, componentState);
    const missingFocus = !previouslySelected && (componentState.selectedEventId || componentState.evidenceId || componentState.versionId);
    if (previouslySelected) componentState.selectedEventId = eventIdentity(previouslySelected);
    if (options.docked) {
      const collapsible = node("details", "dock-selected-evidence");
      collapsible.open = !componentState.detailsCollapsed;
      collapsible.append(node("summary", "", `Selected canonical evidence · ${detail.symbol}`), details);
      collapsible.addEventListener("toggle", () => {
        componentState.detailsCollapsed = !collapsible.open;
        options.onDetailsChange?.(componentState.detailsCollapsed);
      });
      mapPanel.append(collapsible);
    } else if (options.unified && !detail.investigation) {
      options.unified.selected.replaceChildren(details);
    } else if (!detail.investigation) {
      mapPanel.append(details);
    }
    const renderSelected = (item) => {
      dockSelection = item;
      const zones = globalObject.edgeZoneMapping;
      const scope = componentState.dockMappingScope;
      const state = scope?.history?.states?.find((row) => row.event_key === item?.canonical_event_id);
      const zoneEvent = state ? {
        ...item, category: state.event_type === "MRZ_ACTIVATED" ? "ACT" : "MRZ",
        effective_at: state.observed_at, price: state.midpoint, lower_bound: state.lower, upper_bound: state.upper,
      } : item;
      const zone = scope && !item?.retainedEvidence && item?.category !== "MSS" ? zones.selectedZone(scope, zoneEvent) : null;
      let copySelected;
      if (scope && !item?.retainedEvidence && item?.category === "MSS") {
        const get = async (url) => {
          const response = await globalObject.fetch(url, { cache: "no-store", signal: options.signal });
          if (!response.ok) throw new Error("The selected evidence is unavailable.");
          return response.json();
        };
        if (item.unified) copySelected = () => zones.loadUnifiedSelected(detail.symbol, item, get, scope);
        else if (item.checkpoint) copySelected = () => zones.loadSelectedMss(detail.symbol, item, get, scope);
      } else if (zone) {
        copySelected = () => zones.serialize(scope, { record: zone, event: zoneEvent });
      }
      if (ui && !item && missingFocus) details.replaceChildren(ui.status("unavailable", "The requested event is unavailable in this evidence scope."));
      else if (item?.category === "MSS" && globalObject.edgeSymbolInvestigation) {
        globalObject.edgeSymbolInvestigation.render(details, item, { copySelected });
      } else {
        renderEventDetails(details, item, { copySelected });
      }
      if (item?.retainedEvidence) details.append(node("p", "investigation-limitation",
        "Selected evidence retained from the earlier evaluation."));
      if (!options.docked && item && ui) details.append(renderCanonicalEvidenceLink(detail, { ...options, selectedEvidence: item, label: "Open Canonical Evidence" }));
    };
    if (!detail.investigation) renderSelected(previouslySelected);
    target.append(mapPanel);
    const selectEvidence = (item) => {
      if (detail.investigation) {
        componentState.selectInvestigation(item);
        return;
      }
      componentState.selectedEventId = item.pivot_event_key || eventIdentity(item);
      componentState.eventKind = item.event_type;
      componentState.evidenceId = item.evidence_id;
      componentState.versionId = item.version_id;
      options.onSelectEvidence?.(item, detail);
      renderSelected(item);
      redraw();
      (options.unified?.timeline || target).querySelectorAll(".opportunity-timeline-table tr[data-event-id]").forEach((row) => row.classList.toggle("selected", row.dataset.eventId === eventIdentity(item)));
      (options.unified ? details : mapPanel).scrollIntoView({ block: "nearest", behavior: "smooth" });
    };
    const viewportStatus = node("output", "visually-hidden", "");
    viewportStatus.setAttribute("aria-live", "polite");
    mapPanel.append(viewportStatus);
    redraw = () => {
      const minimumWidth = options.unified || options.docked ? 280 : 680;
      const available = options.docked ? scroll.clientWidth : Math.max(minimumWidth, scroll.clientWidth - 20);
      canvas.width = available;
      canvas.height = options.docked ? scroll.clientHeight
        : componentState.maximized ? Math.max(350, globalObject.innerHeight - 190)
        : options.unified ? 272 : 350;
      canvas.style.width = `${canvas.width}px`;
      canvas.style.height = `${canvas.height}px`;
      const bounds = chartViewportBounds(detail, componentState);
      mapPanel.dataset.rangeDays = String(componentState.rangeDays);
      mapPanel.dataset.viewStart = String(Math.round(bounds.minimum));
      mapPanel.dataset.viewEnd = String(Math.round(bounds.maximum));
      mapPanel.dataset.viewSpanDays = ((bounds.maximum - bounds.minimum) / chartViewport.DAY_MS).toFixed(3);
      mapPanel.dataset.stdev = componentState.stdev?.enabled ? "1" : "0";
      mapPanel.dataset.stdevTimeframe = componentState.stdev?.timeframe || "any";
      mapPanel.dataset.stdevDepth = String(componentState.stdev?.depth || 1);
      viewportStatus.textContent = `Visible chart domain ${shortTime(bounds.minimum)} to ${shortTime(bounds.maximum)}`;
      drawChart(canvas, detail, componentState.rangeDays, componentState.selectedEventId, selectEvidence, {
        timeBounds: bounds, selectedState: componentState.selected?.stateKey, stdev: componentState.stdev,
      });
    };
    componentState.pointers = new Map();
    canvas.onwheel = (event) => {
      event.preventDefault();
      const box = canvas.getBoundingClientRect();
      if (event.ctrlKey || Math.abs(event.deltaY) > Math.abs(event.deltaX)) {
        const anchor = Math.max(0, Math.min(1, (event.clientX - box.left) / Math.max(1, box.width)));
        componentState.viewport = chartViewport.zoomTimeViewport(componentState.viewport, event.deltaY < 0 ? 1.15 : 1 / 1.15, anchor);
      } else {
        const span = componentState.viewport.maximum - componentState.viewport.minimum;
        componentState.viewport = chartViewport.panTimeViewport(componentState.viewport, event.deltaX / Math.max(1, box.width) * span);
      }
      redraw();
    };
    canvas.onkeydown = (event) => {
      const span = componentState.viewport.maximum - componentState.viewport.minimum;
      if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        event.preventDefault();
        const direction = event.key === "ArrowLeft" ? -1 : 1;
        componentState.viewport = chartViewport.panTimeViewport(componentState.viewport, direction * span * 0.1);
        redraw();
      } else if (event.key === "+" || event.key === "=") {
        event.preventDefault();
        componentState.viewport = chartViewport.zoomTimeViewport(componentState.viewport, 1.2);
        redraw();
      } else if (event.key === "-" || event.key === "_") {
        event.preventDefault();
        componentState.viewport = chartViewport.zoomTimeViewport(componentState.viewport, 1 / 1.2);
        redraw();
      } else if (event.key === "Home") {
        event.preventDefault();
        componentState.viewport = createOpportunityViewport(detail, componentState.rangeDays);
        redraw();
      }
    };
    canvas.onpointerdown = (event) => {
      componentState.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      componentState.drag = { id: event.pointerId, x: event.clientX };
      canvas._suppressOpportunityClick = false;
      canvas.setPointerCapture?.(event.pointerId);
      if (componentState.pointers.size === 2) {
        const points = [...componentState.pointers.values()];
        componentState.pinch = { distance: Math.hypot(points[0].x - points[1].x, points[0].y - points[1].y), viewport: { ...componentState.viewport } };
      }
    };
    canvas.onpointermove = (event) => {
      const previous = componentState.pointers.get(event.pointerId);
      if (!previous) return;
      componentState.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      const box = canvas.getBoundingClientRect();
      if (componentState.pointers.size >= 2 && componentState.pinch) {
        const points = [...componentState.pointers.values()];
        const distance = Math.max(1, Math.hypot(points[0].x - points[1].x, points[0].y - points[1].y));
        const anchor = Math.max(0, Math.min(1, (((points[0].x + points[1].x) / 2) - box.left) / Math.max(1, box.width)));
        componentState.viewport = chartViewport.zoomTimeViewport(componentState.pinch.viewport, distance / Math.max(1, componentState.pinch.distance), anchor);
        canvas._suppressOpportunityClick = true;
        redraw();
        return;
      }
      if (!componentState.drag || componentState.drag.id !== event.pointerId) return;
      const delta = event.clientX - componentState.drag.x;
      if (Math.abs(delta) < 4) return;
      const span = componentState.viewport.maximum - componentState.viewport.minimum;
      componentState.viewport = chartViewport.panTimeViewport(componentState.viewport, -delta / Math.max(10, box.width) * span);
      componentState.drag.x = event.clientX;
      canvas._suppressOpportunityClick = true;
      redraw();
    };
    const endPointer = (event) => {
      componentState.pointers.delete(event.pointerId);
      componentState.drag = null;
      if (componentState.pointers.size < 2) componentState.pinch = null;
    };
    canvas.onpointerup = endPointer;
    canvas.onpointercancel = endPointer;
    componentState.resizeObserver?.disconnect();
    componentState.resizeObserver = typeof globalObject.ResizeObserver === "function" ? new globalObject.ResizeObserver(redraw) : null;
    componentState.resizeObserver?.observe(scroll);
    const revealSelection = () => {
      const selected = componentState.selected;
      const related = detail.mrz_lifecycles?.find((row) => row.canonical_event_id === selected?.stateKey);
      const time = parseTime(related?.effective_at || selected?.effective_at);
      const bounds = chartViewportBounds(detail, componentState);
      const span = bounds.maximum - bounds.minimum;
      if (Number.isFinite(time) && (time < bounds.minimum || time > bounds.maximum)) {
        componentState.viewport = chartViewport.restoreTimeViewport(
          createOpportunityViewport(detail, 0), time - span / 2, time + span / 2,
        );
      }
      redraw();
    };
    globalObject.requestAnimationFrame(redraw);
    function update(next) {
      componentState.viewport = refreshOpportunityViewport(detail, next, componentState.viewport, componentState.rangeDays);
      detail = next;
      if (options.docked) {
        componentState.mapping?.setContext(detail, Boolean(checkpointOf(detail)));
        const retained = retainSelection(dockSelection, focusedEvent(detail, componentState));
        renderSelected(retained);
      }
      redraw();
    }
    return { mapPanel, selectEvidence, redraw, revealSelection, update };
  }

  function evidenceLabel(value, fallback = "Unavailable") {
    if (!value) return fallback;
    return String(value).replaceAll("_", " ").toLowerCase().replace(/(^|\s)\S/g, (letter) => letter.toUpperCase());
  }

  function rangeMidpoint(item) {
    const lower = Number(item?.lower_bound);
    const upper = Number(item?.upper_bound);
    return Number.isFinite(lower) && Number.isFinite(upper) ? (lower + upper) / 2 : null;
  }

  function renderCurrentReadout(detail) {
    const intelligence = detail.structural_intelligence || {};
    const activeMrz = (checkpointOf(detail) ? (detail.mrz_lifecycles || []).at(-1) :
      [...(detail.mrz_lifecycles || [])].sort((left, right) => parseTime(right.known_at) - parseTime(left.known_at))[0]) || null;
    const latestNear = [...(detail.near_miss_events || [])].sort((left, right) => parseTime(right.known_at) - parseTime(left.known_at))[0] || null;
    const readout = node("section", "opportunity-current-readout panel");
    const heading = node("header", "opportunity-current-readout-heading");
    const headingCopy = node("div", "");
    headingCopy.append(node("strong", "", "Current Readout"), node("small", "", `Latest canonical opportunity context for ${detail.symbol}.`));
    heading.append(headingCopy);
    const grid = node("dl", "opportunity-current-readout-grid");
    const activeMidpoint = rangeMidpoint(activeMrz);
    const nearMidpoint = rangeMidpoint(latestNear);
    const nearDeviation = latestNear?.deviation_pct ?? latestNear?.minimum_required_allowance_pct;
    const fields = [
      ["IPDA Location", detail.latest_ipda_location || "Unavailable", "location"],
      ["Active MRZ", activeMrz ? `${rangeText(activeMrz)} · Mid ${price(activeMidpoint)} · ${activeMrz.route || activeMrz.mrz_route || "Route unavailable"}` : "Unavailable", "mrz"],
      ["Latest Near Miss", latestNear ? `${rangeText(latestNear)} · Mid ${price(nearMidpoint)}${nearDeviation !== null && nearDeviation !== undefined ? ` · ${Number(nearDeviation).toFixed(2)}%` : " · deviation unavailable"}` : checkpointOf(detail) ? "Outside checkpoint scope" : "Unavailable", "near"],
      ["Migration Structure", intelligence.migration_structure_label || "Undetermined", `structure-${intelligence.migration_structure || "undetermined"}`],
      ["Route Hypothesis", intelligence.route_hypothesis_label || "Unresolved", "route"],
      ["Opportunity Evidence State", evidenceLabel(intelligence.evidence_state, "Insufficient evidence"), `evidence-${intelligence.evidence_state || "insufficient"}`],
    ];
    fields.forEach(([label, value, tone]) => {
      const item = node("div", `opportunity-current-readout-item ${tone}`);
      item.append(node("dt", "", label), node("dd", "", value));
      grid.append(item);
    });
    readout.append(heading, grid);
    return readout;
  }

  function renderOpportunityWorkspace(target, detail, componentState, options = {}) {
    target.replaceChildren();
    if (options.docked) {
      renderMapComponent(target, detail, componentState, options);
      return;
    }
    if (!options.unified) {
      const breadcrumb = node("nav", "opportunity-breadcrumb");
      breadcrumb.setAttribute("aria-label", "Opportunity workspace breadcrumb");
      const groups = node("button", "", "Group Radar"); groups.type = "button"; groups.addEventListener("click", options.onBackToGroups || (() => {}));
      const group = node("button", "", options.groupName || "Selected group"); group.type = "button"; group.addEventListener("click", options.onBackToGroup || (() => {}));
      breadcrumb.append(groups, node("span", "", "/"), group, node("span", "", "/"), node("strong", "", detail.symbol));
      if (!options.embedded) target.append(breadcrumb);
      const header = node("header", "opportunity-symbol-header");
      const identity = node("div", "");
      const headerActions = node("div", "opportunity-symbol-actions");
      const backToGroup = node("button", "quiet-button opportunity-back-to-group", "← Back to Group Evolution");
      backToGroup.type = "button";
      backToGroup.addEventListener("click", options.onBackToGroup || (() => {}));
      if (!options.embedded) headerActions.append(backToGroup);
      headerActions.append(renderCanonicalEvidenceLink(detail, options));
      identity.append(headerActions, node("p", "", "OPPORTUNITY INTELLIGENCE"), node("h3", "", `${detail.symbol} — Opportunity Map`));
      header.append(identity); target.append(header);
      target.append(renderCurrentReadout(detail));
    }

    const replay = node("section", "opportunity-replay panel");
    const replayHeading = node("header", "opportunity-panel-heading");
    const checkpointMode = Boolean(checkpointOf(detail));
    const formatCursor = checkpointMode ? (token) => `Checkpoint #${token.split(":").at(-1)}` : exactTime;
    const replayTitle = node("div", ""); replayTitle.append(node("strong", "", "Historical Replay — As Known At"), node("small", "", checkpointMode ? "Sealed evidence checkpoints" : "Legacy reconstruction · availability unverified"));
    const controls = node("div", "opportunity-replay-controls");
    const previous = node("button", "quiet-button", "Previous"); previous.type = "button";
    const play = node("button", "primary-button", componentState.playing ? "Pause" : "Play"); play.type = "button";
    const next = node("button", "quiet-button", "Next"); next.type = "button";
    const latest = node("button", "quiet-button", "Latest"); latest.type = "button";
    const replaySlider = node("input", "opportunity-replay-slider");
    replaySlider.type = "range";
    replaySlider.setAttribute("aria-label", checkpointMode ? "Historical replay checkpoint" : "Historical replay timestamp");
    const currentReplayIndex = cursorIndexAtOrBefore(
      componentState.cursors,
      componentState.replayTimestamp || detail.as_known_at || componentState.cursors.at(-1),
    );
    replaySlider.min = "0";
    replaySlider.max = String(Math.max(0, componentState.cursors.length - 1));
    replaySlider.step = "1";
    replaySlider.value = String(currentReplayIndex);
    replaySlider.disabled = componentState.cursors.length <= 1;
    const selectedTime = node("output", "opportunity-replay-selected", formatCursor(componentState.cursors[currentReplayIndex]));
    selectedTime.htmlFor = replaySlider.id = `opportunityReplaySlider-${detail.symbol}`;
    const moveTo = (index) => {
      const bounded = Math.max(0, Math.min(componentState.cursors.length - 1, index));
      componentState.cursorIndex = bounded;
      componentState.replayTimestamp = componentState.cursors[bounded];
      componentState.loadCursor(componentState.cursors[bounded]);
    };
    previous.addEventListener("click", () => moveTo(componentState.cursorIndex - 1));
    next.addEventListener("click", () => moveTo(componentState.cursorIndex + 1));
    latest.addEventListener("click", () => moveTo(componentState.cursors.length - 1));
    const loadSliderTime = () => {
      componentState.cursorIndex = Number(replaySlider.value);
      componentState.replayTimestamp = componentState.cursors[componentState.cursorIndex];
      componentState.loadCursor(componentState.replayTimestamp);
    };
    replaySlider.addEventListener("input", () => {
      componentState.cursorIndex = Number(replaySlider.value);
      componentState.replayTimestamp = componentState.cursors[componentState.cursorIndex];
      selectedTime.textContent = formatCursor(componentState.replayTimestamp);
      globalObject.clearTimeout(componentState.sliderTimer);
      componentState.sliderTimer = globalObject.setTimeout(loadSliderTime, 160);
    });
    replaySlider.addEventListener("change", () => {
      globalObject.clearTimeout(componentState.sliderTimer);
      loadSliderTime();
    });
    play.addEventListener("click", () => {
      componentState.playing = !componentState.playing;
      if (!componentState.playing) { globalObject.clearTimeout(componentState.playTimer); renderOpportunityWorkspace(target, detail, componentState, options); return; }
      const advance = () => {
        if (!componentState.playing || options.signal?.aborted) return;
        if (componentState.cursorIndex >= componentState.cursors.length - 1) componentState.cursorIndex = 0;
        else componentState.cursorIndex += 1;
        componentState.replayTimestamp = componentState.cursors[componentState.cursorIndex];
        componentState.loadCursor(componentState.cursors[componentState.cursorIndex]).finally(() => {
          if (componentState.playing) componentState.playTimer = globalObject.setTimeout(advance, 900);
        });
      };
      advance();
    });
    controls.append(previous, play, next); replayHeading.append(replayTitle, controls); replay.append(replayHeading);
    const sliderRow = node("div", "opportunity-replay-slider-row");
    sliderRow.append(replaySlider, selectedTime, latest);
    replay.append(sliderRow, node("p", "opportunity-replay-note", checkpointMode
      ? `${ui?.verification(detail.evidence_snapshot) || `Checkpoint #${detail.evidence_snapshot.publication_no}`}. Near Miss is outside checkpoint scope.`
      : `Reconstructed through ${exactTime(detail.as_known_at)}. Original publication time is unverified.`));
    if (options.unified) options.unified.replay.replaceChildren(replay); else target.append(replay);

    const visualGrid = options.unified ? target : node("div", "opportunity-map-timeline-grid");
    if (!options.unified) target.append(visualGrid);
    const { selectEvidence } = renderMapComponent(visualGrid, detail, componentState, { ...options, workspaceTarget: target });

    const timeline = node("section", "opportunity-event-timeline panel");
    const recordCount = timelineRowsForMode(detail, componentState.timelineMode).length;
    const timelineHeader = node("header", "opportunity-panel-heading");
    const timelineTitle = node("div", ""); timelineTitle.append(node("strong", "", options.unified ? "Event Timeline" : `Opportunity Event Timeline (${detail.symbol})`), node("small", "", `${recordCount} records · newest first`));
    const timelineModes = node("div", "opportunity-range-controls timeline-mode-controls");
    [["all", "All Events"], ["key", "Key Events"]].forEach(([mode, label]) => {
      const button = node("button", "", label); button.type = "button"; button.setAttribute("aria-pressed", String(componentState.timelineMode === mode));
      button.addEventListener("click", () => { componentState.timelineMode = mode; componentState.timelineExpanded = false; renderOpportunityWorkspace(target, detail, componentState, options); });
      timelineModes.append(button);
    });
    timelineHeader.append(timelineTitle, timelineModes);
    const timelineWrap = renderTimeline(detail, selectEvidence, componentState.timelineExpanded, componentState.timelineMode, Boolean(options.unified));
    timeline.append(timelineHeader, timelineWrap);
    if (recordCount > 8) {
      const expansion = node("button", "opportunity-timeline-toggle", componentState.timelineExpanded ? "Show first 8 events" : `View all ${recordCount} events`);
      expansion.type = "button";
      expansion.setAttribute("aria-expanded", String(Boolean(componentState.timelineExpanded)));
      expansion.addEventListener("click", () => {
        componentState.timelineExpanded = !componentState.timelineExpanded;
        const rows = timelineRowsForMode(detail, componentState.timelineMode);
        const body = timelineBody(componentState.timelineExpanded ? rows : rows.slice(0, 8), selectEvidence, Boolean(options.unified));
        timelineWrap.querySelector("tbody").replaceWith(body);
        timelineWrap.classList.toggle("expanded", componentState.timelineExpanded);
        expansion.textContent = componentState.timelineExpanded ? "Show first 8 events" : `View all ${recordCount} events`;
        expansion.setAttribute("aria-expanded", String(componentState.timelineExpanded));
      });
      timeline.append(expansion);
    }
    if (options.unified) options.unified.timeline.replaceChildren(timeline); else visualGrid.append(timeline);
  }

  function renderCandidateTable(target, summary, onSelect, options = {}) {
    target.replaceChildren();
    const header = node("header", "opportunity-candidate-heading");
    const identity = node("div", "", "Symbol Opportunity Candidates");
    const actions = node("div", "opportunity-candidate-actions");
    actions.append(node("span", "", `${summary.candidates.length} research hypotheses`));
    if (options.onCompare && (options.members || []).length >= 2) {
      const compare = node("button", "opportunity-compare-action", "Compare Maps");
      compare.type = "button";
      compare.addEventListener("click", options.onCompare);
      actions.append(compare);
    }
    header.append(identity, actions); target.append(header);
    const wrap = node("div", "opportunity-candidate-table-wrap");
    const table = node("table", "opportunity-candidate-table");
    const head = node("thead", "");
    head.innerHTML = "<tr><th>Symbol</th><th>Hypothesis</th><th>IPDA location</th><th>MRZ levels</th><th>Observations</th><th>Opportunity state</th><th>Latest development</th><th aria-label=\"Open\"></th></tr>";
    const body = node("tbody", "");
    summary.candidates
      .slice()
      .sort((left, right) => (STAGE_ORDER[right.state] || 0) - (STAGE_ORDER[left.state] || 0) || left.symbol.localeCompare(right.symbol))
      .forEach((candidate) => {
        const primary = options.primaryHypotheses?.[candidate.symbol]?.hypothesis || candidate.hypothesis;
        const latestEvidence = options.latestEvidence?.[candidate.symbol];
        const row = node("tr", ""); row.tabIndex = 0;
        const symbol = node("td", "opportunity-candidate-symbol", candidate.symbol);
        const hypothesis = node("td", ""); hypothesis.append(node("b", `route ${String(primary).toLowerCase()}`, primary));
        const location = node("td", "", candidate.ipda_location || "Unavailable");
        const mrz = node("td", "", candidate.mrz ? `${price(candidate.mrz.lower)}–${price(candidate.mrz.upper)}` : "No active MRZ");
        const observations = node("td", "", String(candidate.observation_count ?? 0));
        const stage = node("td", ""); stage.append(node("span", `opportunity-stage ${stageClass(candidate.state)}`, candidate.state_label));
        const latest = node("td", "opportunity-candidate-development", latestEvidence ? `${latestEvidence.event_type.replaceAll("_", " ")} · ${shortTime(latestEvidence.occurred_at)}` : `${candidate.latest_event_type} · ${shortTime(candidate.latest_event_at)}`);
        const open = node("td", "opportunity-candidate-open", "Open →");
        row.append(symbol, hypothesis, location, mrz, observations, stage, latest, open);
        row.addEventListener("click", () => onSelect(candidate.symbol));
        row.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); onSelect(candidate.symbol); } });
        body.append(row);
      });
    if (!summary.candidates.length) { const row = node("tr", ""); const cell = node("td", "opportunity-empty", "No canonical opportunity context is available for this group."); cell.colSpan = 8; row.append(cell); body.append(row); }
    table.append(head, body); wrap.append(table); target.append(wrap);
  }

  function migrationDirectionBreakdown(activityRecords = [], migrationEvidence = {}) {
    const evidenceByKey = new Map(
      (migrationEvidence.events || []).map((item) => [String(item.event_key), item]),
    );
    const categories = { higher: [], lower: [], unchanged: [], unknown: [] };
    activityRecords
      .filter((item) => item.tracker === "mrz" && item.event_type === "MRZ_MIGRATED")
      .forEach((record) => {
        const key = String(record.source_event_id || record.id || "");
        const evidence = evidenceByKey.get(key);
        const canonicalDirection = evidence?.direction;
        const direction = canonicalDirection === "higher" || canonicalDirection === "lower"
          ? canonicalDirection
          : canonicalDirection === "same_midpoint" ? "unchanged" : "unknown";
        categories[direction].push({
          ...record,
          ...(evidence || {}),
          direction,
          canonical_direction: canonicalDirection || "unknown",
          event_key: evidence?.event_key || record.source_event_id || record.id,
        });
      });
    const counts = Object.fromEntries(
      Object.entries(categories).map(([direction, events]) => [direction, events.length]),
    );
    const total = Object.values(counts).reduce((sum, count) => sum + count, 0);
    return {
      total,
      counts,
      categories,
      unique_symbols: new Set(
        Object.values(categories).flat().map((item) => item.symbol),
      ).size,
      reconciled: total === activityRecords.filter(
        (item) => item.tracker === "mrz" && item.event_type === "MRZ_MIGRATED",
      ).length,
    };
  }

  function renderGroupEvolution(target, report, options) {
    const section = node("section", "group-evolution panel");
    const heading = node("header", "group-evolution-heading");
    const title = node("div", ""); title.append(node("h2", "", "Group Evolution"), node("p", "", `Location Flow · Migration Structure · Structural Developments · ${report.window?.key || "Selected window"}`));
    heading.append(title, node("span", "group-evolution-basis", "Canonical evidence")); section.append(heading);
    if (Object.hasOwn(options, "breadth")) {
      const breadth = options.breadth;
      const opportunities = globalObject.edgeGroupRadar?.groupOpportunity(options.opportunities, report.group.id);
      const coverage = globalObject.edgeGroupRadar?.verifiedCoverage(opportunities?.coverage);
      const summary = node("div", "group-evolution-help");
      summary.append(node("p", "", breadth?.evaluated
        ? `Structure Breadth · ${["HH", "HL", "LH", "LL", "EH", "EL"].map((key) => `${key} ${breadth.counts[key] ?? "—"}`).join(" · ")}`
        : "Structure Breadth · Unavailable"),
      node("p", "", coverage ? `Active MSS Breadth · Bullish ${(opportunities.intact_symbol_counts || opportunities.opportunity_counts).BUY} · Bearish ${(opportunities.intact_symbol_counts || opportunities.opportunity_counts).SELL}`
        : "Active MSS Breadth · Unavailable"));
      section.append(summary);
    }
    const grid = node("div", "group-evolution-grid");

    const flow = report.location_flow || {};
    const flowCard = node("article", "group-evolution-card");
    flowCard.append(node("h3", "", `⌖ IPDA Location Flow (${report.window?.key || "window"})`), node("p", "group-evolution-help", "Movement across 20-week IPDA location categories."));
    const flowLayout = node("div", "group-flow-layout");
    const movement = node("section", "group-flow-movement");
    const movementHead = node("div", "group-flow-head"); movementHead.append(node("strong", "", "Movement (Start → Current)"), node("strong", "", "Symbols")); movement.append(movementHead);
    const pathList = node("div", "group-flow-paths");
    const flowInspector = options.flowInspector || node("div", "group-flow-inspector");
    if (!options.flowInspector) flowInspector.hidden = true;
    const groupQuery = new URLSearchParams(globalObject.location?.search || "");
    (flow.paths || []).forEach((path) => {
      const button = node("button", `group-flow-path ${path.direction || ""}`, ""); button.type = "button";
      const label = node("span", "group-flow-path-label"); label.append(node("i", "group-flow-arrow", path.direction === "higher" ? "↑" : "↓"), node("span", "", `${path.start_location_label} → ${path.current_location_label}`));
      button.append(label, node("strong", "", `${path.symbol_count} ${path.symbol_count === 1 ? "symbol" : "symbols"}`));
      button.title = path.symbols.join(", ");
      const key = `${path.start_location}:${path.current_location}`;
      const showContributors = () => {
        flowInspector.replaceChildren(node("strong", "", `${path.start_location_label} → ${path.current_location_label}`));
        const symbols = node("div", "group-flow-symbols");
        path.symbols.forEach((symbol) => { const open = node("button", "group-flow-symbol", symbol); open.type = "button"; open.addEventListener("click", () => options.onSelectSymbol?.(symbol)); symbols.append(open); });
        flowInspector.append(symbols); flowInspector.hidden = false;
      };
      button.addEventListener("click", () => {
        if (path.symbols.length === 1) { options.onSelectSymbol?.(path.symbols[0]); return; }
        ui.visit(ui.updatePath(ui.currentPath(), { flow: key }), { replace: true });
        showContributors();
      });
      if (!options.flowInspector && groupQuery.get("flow") === key) showContributors();
      pathList.append(button);
    });
    if (!Array.isArray(flow.paths)) pathList.append(ui.status("unavailable", "Location flow unavailable.", "opportunity-empty"));
    else if (!flow.paths.length) pathList.append(ui.status("empty", "No start-to-current location changes in this period.", "opportunity-empty"));
    movement.append(pathList, flowInspector);
    const fs = flow.summary;
    const flowSummary = node("aside", "group-evolution-summary"); flowSummary.append(node("h4", "", `Flow Summary (${report.window?.key || "window"})`));
    if (!fs) flowSummary.append(ui.status("unavailable", "Location flow unavailable."));
    else [["lower", "↓", fs.moved_lower ?? 0, "Moved lower"], ["higher", "↑", fs.moved_higher ?? 0, "Moved higher"], ["unchanged", "—", fs.same_bucket ?? 0, "Unchanged"], ["unavailable", "?", (flow.unavailable_members || []).length, "Unavailable"]].forEach(([tone, icon, count, label]) => { const item = node("span", tone); item.append(node("i", "", icon), node("b", "", String(count)), node("em", "", label)); flowSummary.append(item); });
    flowLayout.append(movement, flowSummary); flowCard.append(flowLayout);
    const distribution = report.structural?.current_distribution || {};
    const premium = Number(distribution.deep_premium || 0) + Number(distribution.shallow_premium || 0);
    const equilibrium = Number(distribution.at_eqm || 0);
    const discount = Number(distribution.shallow_discount || 0) + Number(distribution.deep_discount || 0);
    const currentDistribution = node("div", "group-current-distribution");
    currentDistribution.append(node("strong", "", "Current Location (Group)"));
    const distributionTotal = premium + equilibrium + discount + Number(distribution.unavailable || 0);
    const premiumDegrees = distributionTotal ? premium / distributionTotal * 360 : 0;
    const equilibriumDegrees = distributionTotal ? equilibrium / distributionTotal * 360 : 0;
    const discountEnd = distributionTotal ? (premium + equilibrium + discount) / distributionTotal * 360 : 0;
    const donut = node("span", "group-current-donut");
    donut.style.background = `conic-gradient(#ff4d55 0 ${premiumDegrees}deg, #f0b519 ${premiumDegrees}deg ${premiumDegrees + equilibriumDegrees}deg, #19d99a ${premiumDegrees + equilibriumDegrees}deg ${discountEnd}deg, #63788a ${discountEnd}deg 360deg)`;
    donut.append(node("b", "", String(distributionTotal)), node("em", "", "symbols"));
    currentDistribution.append(donut);
    [["premium", "Premium", premium], ["equilibrium", "Equilibrium", equilibrium], ["discount", "Discount", discount], ["unavailable", "Unavailable", Number(distribution.unavailable || 0)]].forEach(([tone, label, count]) => {
      const item = node("span", tone); item.append(node("b", "", String(count)), node("em", "", label)); currentDistribution.append(item);
    });
    flowCard.append(report.structural?.current_distribution ? currentDistribution
      : ui.status("unavailable", "Current group distribution unavailable."));

    const intelligence = report.structural_intelligence || {};
    const structuralSummary = intelligence.summary || {};
    const structureCard = node("article", "group-evolution-card migration-structure-card");
    structureCard.append(node("h3", "", "Migration Structure (Group)"));
    if (intelligence.summary) {
      structureCard.append(node("p", "group-evolution-help", `Backend structural classification from complete canonical MRZ history · ${structuralSummary.eligible_count ?? 0}/${structuralSummary.member_count ?? 0} eligible.`));
    }
    const structureTiles = node("div", "migration-structure-tiles");
    [["ascending", "Ascending"], ["descending", "Descending"], ["transitional", "Transitional"], ["undetermined", "Undetermined"]].forEach(([key, label]) => {
      const count = Number(structuralSummary[key] || 0);
      const percent = Number(structuralSummary.percentages?.[key] || 0);
      const tile = node("article", `migration-structure-tile ${key}`);
      tile.append(node("strong", "", label), node("b", "", String(count)), node("span", "", `${Math.round(percent)}%`));
      structureTiles.append(tile);
    });
    const dominant = String(structuralSummary.dominant_structure || "undetermined");
    const structureFoot = node("div", "migration-structure-foot");
    structureFoot.append(node("span", "", "Group Structure"),
      ui.indicator(dominant === "undetermined" ? "Undetermined" : `${dominant[0].toUpperCase()}${dominant.slice(1)} Dominant`, `structure-dominance ${dominant}`),
      node("em", "", `${structuralSummary.eligible_count || 0} / ${structuralSummary.member_count || 0} eligible · ${Math.round(Number(structuralSummary.coverage_percent || 0))}% coverage`));
    structureCard.append(...(intelligence.summary ? [structureTiles, structureFoot]
      : [ui.status("unavailable", "Migration structure unavailable.")]));
    grid.append(flowCard, structureCard); section.append(grid);

    const activity = report.activity || {}; const activityRecords = activity.records || [];
    const activationRecords = activityRecords.filter((item) => item.tracker === "mrz" && item.event_type === "MRZ_ACTIVATED");
    const migrationRecords = activityRecords.filter((item) => item.tracker === "mrz" && item.event_type === "MRZ_MIGRATED");
    const migrationBreakdown = migrationDirectionBreakdown(
      activityRecords,
      report.directional?.mrz_migrations || {},
    );
    const nearMissRecords = activityRecords.filter((item) => item.tracker === "near_miss");
    const nearMissEpisodeKeys = new Set(nearMissRecords.map((item) => String(item.source_event_id || "")));
    const nearMissEvents = (report.near_miss?.episodes || [])
      .filter((item) => nearMissEpisodeKeys.has(String(item.episode_key)))
      .sort((left, right) => parseTime(right.candidate_timestamp || right.started_at) - parseTime(left.candidate_timestamp || left.started_at));
    const developments = intelligence.developments || [];
    const trackerDetail = options.trackerDetail || node("section", "migration-direction-detail tracker-event-detail");
    if (!options.trackerDetail) trackerDetail.hidden = true; trackerDetail.id = `trackerEventDetail-${report.group?.id || "group"}`;
    const trackerButtons = [];
    const symbolWorkspaceHref = (symbol, event, eventKind) => {
      const group = String(report.group?.id || "all");
      const window = report.window?.key || "24H";
      return ui?.symbolPath(symbol, { group, window, tab: event ? "map" : "structural", event, event_kind: eventKind })
        || `/mrz/symbols?${new URLSearchParams({ symbol, group, window })}`;
    };
    const developmentWorkspaceHref = (item) => {
      const member = Object.values(options.breadthMembers || {}).find((value) => value.symbol === item.symbol);
      const matches = [member?.latest, ...(member?.earlier || [])].filter((event) => event
        && item.maturity === "confirmed" && event.category === item.type
        && event.midpoint === item.midpoint && parseTime(event.pivot_at) === parseTime(item.event_time));
      if (matches.length === 1) {
        const event = matches[0];
        return ui.symbolPath(item.symbol, { group: String(report.group.id), window: report.window.key,
          tab: "structural", development: event.development_id, instrument_id: member.instrument_id, ...event.confirmation });
      }
      return symbolWorkspaceHref(item.symbol, item.development_id);
    };
    const openCell = (symbol, event, eventKind, development) => {
      const cell = node("td", "");
      const open = node("a", "migration-evidence-link", "Open →");
      open.href = development ? developmentWorkspaceHref(development) : symbolWorkspaceHref(symbol, event, eventKind);
      cell.append(open);
      return cell;
    };
    const renderTrackerDetail = (kind, direction = "all") => {
      if (ui) ui.visit(ui.updatePath(ui.currentPath(), { tracker: kind, tracker_direction: direction }), { replace: true });
      const directionLabels = { all: "All", higher: "Higher", lower: "Lower", unchanged: "Unchanged", unknown: "Unknown" };
      const categoryLabels = { near: "Near Miss", activation: "MRZ Activation", migration: "MRZ Migration", development: "Structural Development" };
      let events = [];
      if (kind === "near") events = nearMissEvents;
      else if (kind === "activation") events = activationRecords;
      else if (kind === "development") events = developments;
      else events = direction === "all"
        ? Object.values(migrationBreakdown.categories).flat().sort((left, right) => parseTime(right.occurred_at) - parseTime(left.occurred_at))
        : migrationBreakdown.categories[direction] || [];
      const uniqueSymbols = new Set(events.map((item) => item.symbol)).size;
      const detailHeading = node("header", "migration-direction-detail-heading");
      const headingCopy = node("div", "");
      headingCopy.append(node("h3", "", `${categoryLabels[kind]} — ${kind === "migration" ? directionLabels[direction] : "All"}`), node("p", "", `${events.length} ${events.length === 1 ? "event" : "events"} · ${uniqueSymbols} unique ${uniqueSymbols === 1 ? "symbol" : "symbols"} · ${report.group?.name || "Selected group"} · ${report.window?.key || "Selected period"}`));
      const close = node("button", "migration-direction-close", "Close"); close.type = "button"; close.addEventListener("click", () => {
        trackerDetail.hidden = true;
        if (ui) ui.visit(ui.updatePath(ui.currentPath(), { tracker: null, tracker_direction: null }), { replace: true });
        trackerButtons.forEach((button) => {
          button.setAttribute("aria-expanded", "false");
          if (button.dataset.kind === kind) button.focus({ preventScroll: true });
        });
      });
      detailHeading.append(headingCopy, close);
      const wrap = node("div", "migration-direction-table-wrap"); const table = node("table", "migration-direction-table"); const head = node("thead", ""); const body = node("tbody", "");
      if (kind === "near") {
        head.innerHTML = "<tr><th>Symbol</th><th>Route</th><th>Observation time</th><th>Candidate range</th><th>Midpoint</th><th>% Deviation</th><th>Open</th></tr>";
        events.forEach((item) => {
          const lower = Number(item.candidate_lower); const upper = Number(item.candidate_upper); const midpoint = Number.isFinite(lower) && Number.isFinite(upper) ? price((lower + upper) / 2) : "Unavailable";
          const row = node("tr", ""); row.append(node("td", "migration-symbol", item.symbol), node("td", "", item.route_owner || "Unavailable"), node("td", "", exactTime(item.candidate_timestamp || item.started_at)), node("td", "", item.candidate_lower != null && item.candidate_upper != null ? `${price(item.candidate_lower)}–${price(item.candidate_upper)}` : "Unavailable"), node("td", "", midpoint), node("td", "", item.minimum_required_allowance_pct == null ? "Unavailable" : `${Number(item.minimum_required_allowance_pct).toFixed(2)}%`), openCell(item.symbol, item.candidate_event_id || item.candidate_identity, "MRZ_NEAR_MISS")); body.append(row);
        });
      } else if (kind === "activation") {
        head.innerHTML = "<tr><th>Symbol</th><th>Activation time</th><th>Route</th><th>MRZ range</th><th>Midpoint</th><th>Open</th></tr>";
        events.forEach((item) => {
          const lower = Number(item.next_lower); const upper = Number(item.next_upper); const midpoint = Number.isFinite(lower) && Number.isFinite(upper) ? price((lower + upper) / 2) : "Unavailable";
          const row = node("tr", ""); row.append(node("td", "migration-symbol", item.symbol), node("td", "", exactTime(item.occurred_at)), node("td", "", item.route_owner || "Unavailable"), node("td", "", item.next_lower != null && item.next_upper != null ? `${price(item.next_lower)}–${price(item.next_upper)}` : "Unavailable"), node("td", "", midpoint), openCell(item.symbol, item.source_event_id, "MRZ_ACTIVATED")); body.append(row);
        });
      } else if (kind === "development") {
        head.innerHTML = "<tr><th>Symbol</th><th>Development time</th><th>First known</th><th>Development</th><th>Maturity</th><th>Migration structure</th><th>Route hypothesis</th><th>Open</th></tr>";
        events.forEach((item) => { const row = node("tr", ""); row.append(node("td", "migration-symbol", item.symbol), node("td", "", exactTime(item.event_time)), node("td", "", exactTime(item.first_known_time)), node("td", "", item.type || "Unavailable"), node("td", "", evidenceLabel(item.maturity)), node("td", "", item.migration_structure_label || "Undetermined"), node("td", "", item.route_hypothesis_label || "Unresolved"), openCell(item.symbol, item.development_id, undefined, item)); body.append(row); });
      } else {
        head.innerHTML = "<tr><th>Symbol</th><th>Migration time</th><th>Previous MRZ</th><th>Successor MRZ</th><th>Previous midpoint</th><th>Successor midpoint</th><th>Direction</th><th>Open</th></tr>";
        events.forEach((item) => { const row = node("tr", ""); row.append(node("td", "migration-symbol", item.symbol), node("td", "", exactTime(item.occurred_at)), node("td", "", item.old_lower != null && item.old_upper != null ? `${price(item.old_lower)}–${price(item.old_upper)}` : "Unavailable"), node("td", "", item.new_lower != null && item.new_upper != null ? `${price(item.new_lower)}–${price(item.new_upper)}` : "Unavailable"), node("td", "", item.old_midpoint != null ? price(item.old_midpoint) : "Unavailable"), node("td", "", item.new_midpoint != null ? price(item.new_midpoint) : "Unavailable"), node("td", `migration-direction ${item.direction || direction}`, directionLabels[item.direction] || directionLabels[direction]), openCell(item.symbol, item.event_key, "MRZ_MIGRATED")); body.append(row); });
      }
      if (!events.length) { const row = node("tr", ""); const empty = node("td", "migration-direction-empty", "No qualifying events in the selected period."); empty.colSpan = head.querySelectorAll("th").length; row.append(empty); body.append(row); }
      table.append(head, body); wrap.append(table); trackerDetail.replaceChildren(detailHeading);
      if (kind === "migration") {
        const filters = node("nav", "tracker-detail-filters"); filters.setAttribute("aria-label", "MRZ migration direction");
        [["all", migrationBreakdown.total], ["higher", migrationBreakdown.counts.higher], ["lower", migrationBreakdown.counts.lower], ["unchanged", migrationBreakdown.counts.unchanged], ["unknown", migrationBreakdown.counts.unknown]].forEach(([value, count]) => { if (value === "unknown" && !count) return; const button = node("button", "quiet-button", `${directionLabels[value]} ${count}`); button.type = "button"; button.setAttribute("aria-pressed", String(value === direction)); button.addEventListener("click", () => renderTrackerDetail("migration", value)); filters.append(button); });
        trackerDetail.append(filters);
      }
      trackerDetail.append(wrap); trackerDetail.hidden = false; trackerButtons.forEach((button) => button.setAttribute("aria-expanded", String(button.dataset.kind === kind)));
    };
    const middleRow = node("div", "group-structural-middle-row");
    const eventActivity = node("section", "group-structural-event-activity");
    const activityIntro = node("header", "group-structural-panel-heading");
    activityIntro.append(
      node("h3", "", `Tracker Event Activity (${report.window?.key || "window"})`),
      node("p", "", "Canonical tracker events across group members."),
    );
    const activityMetrics = node("div", "group-structural-event-list");
    [["near", "Near Miss", nearMissEvents.length], ["activation", "MRZ Activation", activationRecords.length]].forEach(([tone, label, count]) => {
      const metric = node("button", `group-structural-event ${tone}`); metric.type = "button"; metric.dataset.kind = tone; metric.setAttribute("aria-controls", trackerDetail.id); metric.setAttribute("aria-expanded", "false"); metric.setAttribute("aria-label", `Inspect ${count} ${label} events`);
      metric.append(node("i", "event-marker", ""), node("span", "", label), node("strong", "", String(count)));
      metric.addEventListener("click", () => renderTrackerDetail(tone)); trackerButtons.push(metric); activityMetrics.append(metric);
    });
    const migrationMetric = node("button", "group-structural-event migration", "");
    migrationMetric.type = "button";
    migrationMetric.dataset.kind = "migration";
    migrationMetric.setAttribute("aria-controls", trackerDetail.id);
    migrationMetric.setAttribute("aria-expanded", "false");
    migrationMetric.setAttribute("aria-label", `Inspect ${migrationRecords.length} canonical MRZ migration events`);
    migrationMetric.append(node("i", "event-marker", ""), node("span", "", "MRZ Migration"), node("strong", "", String(migrationRecords.length)));
    migrationMetric.addEventListener("click", () => renderTrackerDetail("migration"));
    trackerButtons.push(migrationMetric);
    activityMetrics.append(migrationMetric);
    const developmentMetric = node("button", "group-structural-event development", "");
    developmentMetric.type = "button"; developmentMetric.dataset.kind = "development"; developmentMetric.setAttribute("aria-controls", trackerDetail.id); developmentMetric.setAttribute("aria-expanded", "false"); developmentMetric.setAttribute("aria-label", `Inspect ${developments.length} Structural Development events`);
    developmentMetric.append(node("i", "event-marker", ""), node("span", "", "Structural Development"), node("strong", "", String(developments.length)));
    developmentMetric.addEventListener("click", () => renderTrackerDetail("development")); trackerButtons.push(developmentMetric); activityMetrics.append(developmentMetric);
    const trackerAvailable = (kind) => kind === "development" ? Array.isArray(intelligence.developments)
      : Array.isArray(activity.records) && (kind !== "near" || Array.isArray(report.near_miss?.episodes));
    trackerButtons.filter((button) => !trackerAvailable(button.dataset.kind)).forEach((button) => {
      button.disabled = true;
      button.removeAttribute("aria-label");
      button.querySelector("strong").textContent = "Unavailable";
    });
    eventActivity.append(activityIntro, activityMetrics);
    if (Object.hasOwn(options, "opportunities")) {
      const stdev = report.radar_stdev?.groups?.[report.group.id]?.count;
      const mss = options.opportunities?.tracker?.groups?.[report.group.id];
      eventActivity.append(node("p", "group-evolution-help",
        `STDEV ${stdev ?? "Unavailable"} · MSS ${mss ?? "Unavailable"}`));
    }

    const isAccumulationCandidate = (item) => item.migration_structure === "transitional"
      && String(item.route_hypothesis || "").startsWith("BTD_SUPPORTIVE")
      && ["HL", "HH"].includes(item.type);
    const accumulationCount = developments.filter((item) => ["HH", "HL"].includes(item.type)).length;
    const distributionCount = developments.filter((item) => ["LH", "LL"].includes(item.type)).length;
    const equalCount = developments.filter((item) => ["EH", "EL"].includes(item.type) && item.maturity === "confirmed").length;
    const focus = !trackerAvailable("development")
      ? { label: "Evidence Unavailable", tone: "none", summary: "Structural development evidence is unavailable for the selected period." }
      : accumulationCount && distributionCount
      ? { label: "Mixed Developments", tone: "mixed", summary: `${accumulationCount} accumulation and ${distributionCount} distribution developments require attention.` }
      : accumulationCount
        ? { label: "Accumulation Focus", tone: "accumulation", summary: `${accumulationCount} qualifying new accumulation ${accumulationCount === 1 ? "development" : "developments"}.` }
        : distributionCount
          ? { label: "Distribution Focus", tone: "distribution", summary: `${distributionCount} qualifying new distribution ${distributionCount === 1 ? "development" : "developments"}.` }
          : equalCount ? { label: "Equal Levels", tone: "none", summary: `${equalCount} confirmed equal-level ${equalCount === 1 ? "development" : "developments"}.` }
          : { label: "No New Structural Developments", tone: "none", summary: "No qualifying development became known in the selected period." };
    const developmentWrap = node("section", "group-structural-developments");
    const developmentTitle = node("header", "structural-development-heading");
    const developmentCopy = node("div", ""); developmentCopy.append(node("h3", "", `Structural Developments (${report.window?.key || "window"})`), node("p", "", "New or meaningful changes in migration structure."));
    const developmentMeta = node("div", "structural-development-meta");
    developmentMeta.append(
      node("span", `structural-focus ${focus.tone}`, focus.label),
      node("span", "structural-focus-summary", focus.summary),
    );
    developmentTitle.append(developmentCopy, developmentMeta);
    developmentWrap.append(developmentTitle);
    const developmentTable = node("table", "group-transition-table structural-development-table");
    const developmentHead = node("thead", ""); developmentHead.innerHTML = "<tr><th>Symbol</th><th>Development</th><th>Structure (Now)</th><th>Route Hypothesis</th><th>Opportunity</th><th>Evidence</th></tr>";
    const developmentBody = node("tbody", "");
    developments.forEach((item) => {
      const accumulationCandidate = isAccumulationCandidate(item);
      const distributionCandidate = item.migration_structure === "transitional" && String(item.route_hypothesis || "").startsWith("STR_SUPPORTIVE") && ["LH", "LL"].includes(item.type);
      const distributionActive = item.migration_structure === "descending" && item.route_hypothesis === "STR_SUPPORTIVE";
      const opportunity = ["EH", "EL"].includes(item.type) ? "Monitor" : accumulationCandidate ? "Accumulation Candidate" : distributionCandidate ? "Distribution Candidate" : distributionActive ? "Distribution (active)" : item.migration_structure === "ascending" ? "Accumulation" : "Monitor";
      const developmentNames = { HH: "Higher high", HL: "Higher low", LH: "Lower high", LL: "Lower low", HIGH: "High", LOW: "Low", EH: "Equal high", EL: "Equal low" };
      const maturity = item.maturity === "developing" ? "developing" : "confirmed";
      const row = node("tr", accumulationCandidate ? "accumulation-candidate" : "");
      const open = node("a", "group-transition-open", "Open →");
      open.href = developmentWorkspaceHref(item);
      const evidenceCell = node("td", ""); evidenceCell.append(open);
      const opportunityCell = node("td", ""); opportunityCell.append(node("span", `opportunity-label ${opportunity.toLowerCase().replaceAll(" ", "-").replace(/[()]/g, "")}`, opportunity));
      row.append(node("td", "symbol", item.symbol), node("td", "development", `${developmentNames[item.type] || item.type} (${item.type}) — ${maturity}`), node("td", `structure ${item.migration_structure}`, item.migration_structure_label), node("td", "hypothesis", item.route_hypothesis_label), opportunityCell, evidenceCell);
      developmentBody.append(row);
    });
    if (!developments.length) {
      const row = node("tr", "structural-development-empty-row"); const empty = node("td", "migration-direction-empty");
      empty.colSpan = 6;
      empty.append(Array.isArray(intelligence.developments)
        ? ui.status("empty", "No new meaningful structural developments in this selected period.")
        : ui.status("unavailable", "Structural development evidence unavailable."));
      row.append(empty);
      developmentBody.append(row);
    }
    developmentTable.append(developmentHead, developmentBody); developmentWrap.append(developmentTable);
    middleRow.append(eventActivity, developmentWrap);
    section.append(middleRow, trackerDetail);
    const kind = groupQuery.get("tracker");
    const direction = groupQuery.get("tracker_direction");
    if (!options.trackerDetail && ["near", "activation", "migration", "development"].includes(kind) && trackerAvailable(kind)) {
      renderTrackerDetail(kind, ["higher", "lower", "unchanged", "unknown"].includes(direction) ? direction : "all");
    }

    const memberWrap = node("div", "group-transition-table-wrap group-structural-overview");
    memberWrap.append(node("h3", "", "Group Members — Structural Overview"));
    const memberTable = node("table", "group-transition-table"); const memberHead = node("thead", ""); memberHead.innerHTML = "<tr><th>Symbol</th><th>IPDA Location</th><th>Active MRZ (Route)</th><th>Migration Structure</th><th>Route Hypothesis</th><th>Latest Development</th><th>Structure (Recent)</th><th>Opportunity</th><th>View Map</th></tr>"; const memberBody = node("tbody", "");
    (options.membersView || report.members || []).forEach((item) => {
      const row = node("tr", ""); const activeMrz = item.mrz ? `${price(item.mrz.lower)}–${price(item.mrz.upper)} (${item.route || "—"})` : "Inactive";
      const development = item.latest_structural_development ? `${item.latest_structural_development.type} · ${item.latest_structural_development.maturity}` : "No qualified pivot";
      const view = node("button", "group-transition-open", "View Map →"); view.type = "button"; view.addEventListener("click", () => options.onSelectSymbol?.(item.symbol));
      const viewCell = node("td", ""); viewCell.append(view);
      const recent = node("td", ""); const sparkline = node("span", `structure-sparkline ${item.migration_structure || "undetermined"}`);
      const sequence = item.structural_intelligence?.recent_sequence || [];
      (sequence.length ? sequence.slice(-4) : ["—", "—", "—"]).forEach((pivot) => sparkline.append(node("i", "", pivot)));
      recent.append(sparkline);
      const hypothesis = String(item.route_hypothesis || item.structural_intelligence?.route_hypothesis || "");
      const opportunityLabel = item.opportunity || (hypothesis.startsWith("BTD_SUPPORTIVE")
        ? item.migration_structure === "ascending" ? "Accumulation" : item.migration_structure === "transitional" ? "Accumulation Candidate" : "Monitor"
        : hypothesis.startsWith("STR_SUPPORTIVE")
          ? item.migration_structure === "descending" ? "Distribution" : item.migration_structure === "transitional" ? "Distribution Candidate" : "Monitor"
          : "Monitor");
      const opportunity = node("td", ""); opportunity.append(node("span", `opportunity-label ${opportunityLabel.toLowerCase().replaceAll(" ", "-")}`, opportunityLabel));
      row.append(node("td", "", item.symbol), node("td", "", item.location_label || "Unavailable"), node("td", "", activeMrz), node("td", `structure ${item.migration_structure}`, item.structural_intelligence?.migration_structure_label || "Undetermined"), node("td", "", item.route_hypothesis_label || "Unresolved"), node("td", "", development), recent, opportunity, viewCell);
      memberBody.append(row);
    });
    if (options.membersView && !options.membersView.length) {
      const row = node("tr", ""); const empty = node("td", "", "No members match the active filter.");
      empty.colSpan = 9; row.append(empty); memberBody.append(row);
    }
    memberTable.append(memberHead, memberBody); memberWrap.append(memberTable); section.append(memberWrap);
    target.append(section);
  }

  function renderGroup(target, payload, options = {}) {
    target.replaceChildren();
    const summary = payload.groups[0] || { candidates: [] };
    if (options.groupEvolution) renderGroupEvolution(target, options.groupEvolution, options);
    if (!options.groupEvolution) {
      const candidatePanel = node("section", "opportunity-candidates panel");
      renderCandidateTable(candidatePanel, summary, options.onSelectSymbol || (() => {}), options);
      target.append(candidatePanel);
    }
  }

  async function renderInvestigation(target, options) {
    const shared = globalObject.edgeSymbolInvestigation;
    const { unified, investigation, signal } = options;
    const currentCursor = "current";
    let frame;
    let map;
    const state = {
      rangeDays: options.initialRangeDays ?? 90,
      timelineMode: "key", timelineExpanded: false, timelineCollapsed: false,
      viewport: null, selected: null, pointers: new Map(), maximized: false,
    };
    const filterNames = [["all", "All Events"], ["key", "Key Events"], ...["NM", "ACT", "MRZ", "STDEV", "MSS", "HH", "HL", "LH", "LL", "EH", "EL"].map((key) => [key, key === "MRZ" ? "MIG" : key])];

    function renderTimelineSection(focusSelected = false) {
      const section = node("section", "opportunity-event-timeline panel");
      const header = node("header", "opportunity-panel-heading");
      const heading = node("strong", "", "Event Timeline");
      const collapse = node("button", "quiet-button", state.timelineCollapsed ? "Show timeline" : "Hide timeline");
      collapse.type = "button";
      collapse.setAttribute("aria-expanded", String(!state.timelineCollapsed));
      collapse.addEventListener("click", () => { state.timelineCollapsed = !state.timelineCollapsed; renderTimelineSection(); unified.timeline.querySelector("header > button")?.focus(); });
      header.append(heading, collapse);
      section.append(header);
      const filters = node("div", "opportunity-range-controls investigation-timeline-filters");
      if (!state.timelineCollapsed) {
        const rows = shared.filtered(frame.model.rows, state.timelineMode);
        filters.setAttribute("role", "group");
        filters.setAttribute("aria-label", "Event type");
        for (const [key, text] of filterNames) {
          const button = node("button", "", text);
          button.type = "button";
          button.setAttribute("aria-pressed", String(key === state.timelineMode));
          button.addEventListener("click", () => {
            state.timelineMode = key; state.timelineExpanded = false; renderTimelineSection();
            unified.timeline.querySelector('.investigation-timeline-filters [aria-pressed="true"]')?.focus();
          });
          filters.append(button);
        }
        filters.append(node("span", "radar3-muted", `${rows.length} events`));
        section.append(filters);
        if (frame.scope !== currentCursor && ["all", "key", "NM"].includes(state.timelineMode)) {
          section.append(node("p", "investigation-limitation", "Near Miss is unavailable at this replay boundary."));
        }
        const wrap = renderTimeline(frame.detail, state.selectInvestigation, state.timelineExpanded, state.timelineMode, true, rows, state.selectedEventId);
        const table = wrap.querySelector("table");
        const body = table.tBodies[0];
        section.append(wrap);
        const selected = Array.from(body.rows).find((row) => row.dataset.eventId === state.selected?.canonical_event_id);
        if (selected) { selected.classList.add("selected"); selected.setAttribute("aria-current", "true"); }
        if (rows.length > 8) {
          const more = node("button", "opportunity-timeline-toggle", state.timelineExpanded ? "Show first 8 events" : `View all ${rows.length} events`);
          more.type = "button";
          more.setAttribute("aria-expanded", String(state.timelineExpanded));
          more.addEventListener("click", () => { state.timelineExpanded = !state.timelineExpanded; renderTimelineSection(); unified.timeline.querySelector(".opportunity-timeline-toggle")?.focus(); });
          section.append(more);
        }
        unified.timeline.replaceChildren(section);
        if (selected && focusSelected) {
          wrap.scrollTop = Math.max(0, selected.offsetTop - table.offsetTop - 34);
          selected.focus({ preventScroll: true });
        }
      } else unified.timeline.replaceChildren(section);
    }

    function updateSelection(event, { explicit = false, unavailable = null, restoreViewport = false, restoreMigrationViewport = false } = {}) {
      state.selected = event;
      state.selectedEventId = event?.canonical_event_id || null;
      if (explicit && event) {
        let rows = shared.filtered(frame.model.rows, state.timelineMode);
        if (!rows.includes(event)) {
          state.timelineMode = filterNames.some(([key]) => key === event.category) ? event.category : "all";
          rows = shared.filtered(frame.model.rows, state.timelineMode);
        }
        if (rows.indexOf(event) >= 8) state.timelineExpanded = true;
      }
      const mapping = event?.retainedEvidence ? null : investigation.selectedMapping(frame, event);
      shared.render(unified.selected, event, {
        current: frame.model.current, historical: frame.scope !== currentCursor,
        onCurrent: () => updateSelection(frame.model.current, { explicit: true }),
        copySelected: mapping?.copy, mappingZone: mapping?.zone,
        relatedMss: event?.mss_id ? frame.model.mss.filter(row => row.mss_id === event.mss_id && row.canonical_event_id !== event.canonical_event_id) : [],
        onSelect: state.selectInvestigation,
        unavailable: unavailable || (event?.retainedEvidence ? "Selected evidence retained from the earlier evaluation." : null)
          || (event && ((event.category === "MSS" && (!event.stateKey || !event.brokenStateKey || !event.previousStateKey))
          || (event.stateKey && !frame.model.mrz.find((row) => row.stateKey === event.stateKey)?.zoneAvailable))
          ? "Some related chart evidence is unavailable in this scope." : null),
      });
      investigation.select(frame, event, explicit && !restoreMigrationViewport);
      if (!restoreViewport && (explicit || event?.stateKey)) map?.revealSelection(); else map?.redraw();
      renderTimelineSection(explicit);
    }
    state.selectInvestigation = (candidate) => {
      const event = frame.model.rows.find((row) => row.canonical_event_id === eventIdentity(candidate));
      if (event) updateSelection(event, { explicit: true });
    };

    function applyFrame(next, refreshing) {
      frame = next;
      const requested = frame.requested;
      const selected = refreshing ? retainSelection(state.selected, frame.model.rows.find(
        (row) => row.canonical_event_id === state.selected?.canonical_event_id))
        : requested ? shared.resolve(frame.model, requested)
          : frame.model.current || frame.model.rows.find((row) => row.category !== "MSS") || null;
      frame.detail.investigation = { ...frame.model, scope: frame.scope };
      const timeline = unified.timeline.querySelector(".opportunity-timeline-table")?.parentElement;
      const left = timeline?.scrollLeft;
      const top = timeline?.scrollTop;
      state.selected = selected;
      state.selectedEventId = selected?.canonical_event_id || null;
      investigation.render(frame, state.selectInvestigation, refreshing);
      if (refreshing) map.update(frame.detail);
      else {
        state.viewport = createOpportunityViewport(frame.detail, state.rangeDays, options.initialViewport);
        target.replaceChildren();
        map = renderMapComponent(target, frame.detail, state, options);
      }
      updateSelection(selected, { explicit: !refreshing && Boolean(requested),
        restoreViewport: refreshing || Boolean(options.initialViewport),
        restoreMigrationViewport: refreshing || options.restoreMigrationViewport,
        unavailable: requested && !selected ? "The requested event or exact version is unavailable at this boundary." : null });
      if (refreshing && timeline) {
        unified.timeline.querySelector(".opportunity-timeline-table")?.parentElement?.scrollTo(left, top);
      }
    }
    signal?.addEventListener("abort", () => state.resizeObserver?.disconnect(), { once: true });
    if (options.freshness) return globalObject.edgeRadarRefresh.watch({
      ...options.freshness, signal, load: investigation.load, apply: applyFrame,
    });
    const initial = await investigation.load(signal);
    if (!signal?.aborted) applyFrame(initial, false);
  }

  async function renderSymbol(target, symbol, options = {}) {
    target.replaceChildren(ui?.status("loading", `Reconstructing ${symbol}…`, "panel opportunity-loading")
      || node("section", "panel opportunity-loading", `Reconstructing ${symbol}…`));
    let fullDetail = null;
    let requestSequence = 0;
    const query = new URLSearchParams(globalObject.location?.search || "");
    const fetchOptions = { cache: "no-store", signal: options.signal };
    const checkpoint = query.get("checkpoint");
    const initialTime = query.get("as_known_at");
    let checkpointListing = null;
    if (checkpoint) {
      const response = await globalObject.fetch(`/api/symbols/${encodeURIComponent(symbol)}/evidence-checkpoints?${new URLSearchParams({ checkpoint })}`, fetchOptions);
      if (!response.ok) throw new Error("The selected evidence checkpoint is unavailable.");
      checkpointListing = await response.json();
    }
    const componentState = {
      cursors: [], cursorIndex: 0, replayTimestamp: null, rangeDays: [0, 30, 90].includes(Number(options.initialRangeDays)) ? Number(options.initialRangeDays) : 90,
      playing: false, playTimer: null, sliderTimer: null, loadCursor: null,
      selectedEventId: options.initialSelectedEventId || null, eventKind: options.initialEventKind,
      evidenceId: options.initialEvidenceId, versionId: options.initialVersionId,
      timelineExpanded: false, timelineMode: "all", detailsCollapsed: Boolean(options.detailsCollapsed), resizeObserver: null,
      viewport: null, pointers: new Map(), pinch: null, drag: null, maximized: false,
    };
    options.signal?.addEventListener("abort", () => {
      componentState.playing = false;
      globalObject.clearTimeout(componentState.playTimer);
      globalObject.clearTimeout(componentState.sliderTimer);
      componentState.resizeObserver?.disconnect();
    }, { once: true });
    if (options.docked && !checkpoint && !initialTime) {
      let map;
      return globalObject.edgeRadarRefresh.watch({
        scope: () => symbol, signal: options.signal,
        load: (signal) => globalObject.edgeRadarRefresh.symbolSnapshot(symbol, signal),
        apply(payload) {
          const { detail, history, unified, sealed_history, opportunity, intelligence } = payload;
          const regime = unified?.migration_regime;
          detail.structural_intelligence = regime ? { ...intelligence, migration_regime: regime,
            migration_structure: regime.category, migration_structure_label: regime.label } : intelligence;
          const helper = globalObject.edgeSymbolInvestigation;
          const model = helper.create(detail, history, opportunity, sealed_history, unified);
          detail.near_miss_events = model.near;
          detail.mss = model.mss;
          componentState.dockMappingScope = globalObject.edgeZoneMapping.readScope(detail, {
            history, intelligence, aliases: sealed_history?.native_mrz_references,
            instrument: { symbol, id: sealed_history?.evidence_snapshot?.instrument_id || null },
            ticker: globalObject.edgeZoneMapping.tickerIdentity(symbol, detail),
          });
          if (map) map.update(detail);
          else {
            target.replaceChildren();
            componentState.viewport = createOpportunityViewport(detail, componentState.rangeDays, options.initialViewport);
            map = renderMapComponent(target, detail, componentState, options);
          }
        },
        onError(error) {
          target.replaceChildren(ui.status("error", error.message));
        },
      });
    }
    const loadSymbol = async (symbol, cursor = null, preload = false) => {
      const request = ++requestSequence;
      const params = new URLSearchParams();
      if (checkpointListing) params.set("checkpoint", cursor || checkpointListing.selected);
      else if (cursor) params.set("as_known_at", cursor);
      const suffix = params.size ? `?${params}` : "";
      const [response, intelligenceResponse] = await Promise.all([
        globalObject.fetch(`/api/opportunities/${encodeURIComponent(symbol)}${suffix}`, fetchOptions),
        globalObject.fetch(`/api/symbols/${encodeURIComponent(symbol)}/structural-intelligence${suffix}`, fetchOptions),
      ]);
      if (!response.ok || !intelligenceResponse.ok) throw new Error("Opportunity history is unavailable.");
      const detail = await response.json();
      detail.structural_intelligence = await intelligenceResponse.json();
      if (cursor || checkpointListing) detail.near_miss_events = [];
      if ((!cursor && !checkpointListing) || options.docked) {
        const cutoff = checkpointListing ? suffix : `?${new URLSearchParams({ as_known_at: detail.as_known_at })}`;
        const encoded = encodeURIComponent(symbol);
        const [historyResponse, mssResponse] = await Promise.all([
          globalObject.fetch(`/api/symbols/${encoded}/history${cutoff}`, fetchOptions),
          options.docked && !initialTime && (!cursor || checkpointListing) ? globalObject.fetch(checkpointListing
            ? `/api/symbols/${encoded}/opportunity-evidence${suffix}` : `/api/mss-intelligence/${encoded}`, fetchOptions) : null,
        ]);
        const history = historyResponse.ok ? await historyResponse.json() : null;
        if (!cursor && !checkpointListing && globalObject.edgeZoneMapping) {
          detail.near_miss_events = globalObject.edgeZoneMapping.nearMissEvidence(detail, history).rows;
        }
        if (options.docked && globalObject.edgeZoneMapping) {
          componentState.dockMappingScope = globalObject.edgeZoneMapping.readScope(detail, {
            checkpoint: checkpointOf(detail), legacyTime: initialTime, history, intelligence: detail.structural_intelligence,
            instrument: { symbol, id: history?.evidence_snapshot?.instrument_id || null },
            ticker: globalObject.edgeZoneMapping.tickerIdentity(symbol, detail),
          });
        }
        if (mssResponse?.ok && history && globalObject.edgeSymbolInvestigation) {
          const readout = await mssResponse.json();
          const helper = globalObject.edgeSymbolInvestigation;
          detail.mss = checkpointListing && readout.checkpoint === checkpointOf(detail)
            ? helper.create(detail, history, readout).mss
            : !checkpointListing && readout.symbol === symbol ? helper.unifiedMssRows(readout, history.states || []) : [];
        }
      }
      if (request !== requestSequence || options.signal?.aborted) return detail;
      if (checkpointListing) {
        if (checkpointOf(detail) !== params.get("checkpoint") || checkpointOf(detail.structural_intelligence) !== checkpointOf(detail)) {
          throw new Error("Evidence checkpoint mismatch.");
        }
        detail.evidence_checkpoints = checkpointListing.checkpoints;
      }
      if (options.instrumentId && detail.evidence_snapshot?.instrument_id
        && detail.evidence_snapshot.instrument_id !== options.instrumentId) {
        throw new Error("The requested instrument is unavailable at this checkpoint.");
      }
      if (!cursor || !fullDetail || fullDetail.symbol !== symbol) {
        fullDetail = detail;
        componentState.cursors = collectReplayCursors(detail);
        componentState.replayTimestamp = checkpointOf(detail) || cursor || componentState.cursors.at(-1);
        componentState.cursorIndex = cursorIndexAtOrBefore(componentState.cursors, componentState.replayTimestamp);
        componentState.viewport = createOpportunityViewport(detail, componentState.rangeDays, options.initialViewport || null);
      } else {
        componentState.replayTimestamp = cursor;
        componentState.cursorIndex = cursorIndexAtOrBefore(componentState.cursors, cursor);
        componentState.viewport = createOpportunityViewport(detail, componentState.rangeDays);
      }
      componentState.loadCursor = async (cursor) => {
        try {
          componentState.evidenceId = null;
          componentState.versionId = null;
          const replayed = await loadSymbol(symbol, cursor);
          if (options.signal?.aborted || componentState.replayTimestamp !== cursor) return;
          options.onReplayChange?.(replayed.evidence_snapshot, checkpointOf(replayed) ? null : replayed.as_known_at);
        } catch (error) {
          if (!options.signal?.aborted) target.replaceChildren(node("section", "panel opportunity-error", error.message));
        }
      };
      if (!preload) renderOpportunityWorkspace(target, detail, componentState, options);
      return detail;
    };
    if (!checkpointListing && initialTime) {
      await loadSymbol(symbol, null, true);
      componentState.cursors = [...new Set([...componentState.cursors, initialTime])].sort((a, b) => parseTime(a) - parseTime(b));
    }
    const detail = await loadSymbol(symbol, checkpointListing?.selected || initialTime);
    if (checkpoint === "latest" && !options.signal?.aborted) options.onCheckpointResolved?.(checkpointOf(detail));
  }

  globalObject.edgeOpportunityMap = {
    axisPrice,
    collectReplayCursors,
    cursorIndexAtOrBefore,
    comparisonTimeBounds,
    drawChart,
    eventIdentity,
    focusedEvent,
    proportionalPosition,
    renderEventDetails,
    renderCanonicalEvidenceLink,
    renderGroup,
    renderLegend,
    migrationDirectionBreakdown,
    nearMissDisplayGeometry,
    renderSymbol,
    renderInvestigation,
    timelineRows,
    timeBounds, refreshOpportunityViewport, retainSelection,
  };
})(window);
