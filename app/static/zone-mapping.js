(function initializeZoneMapping(root) {
  "use strict";

  const mrzKinds = new Set(["MRZ_ACTIVATED", "MRZ_MIGRATED"]);

  function timestamp(value) {
    if (value == null) return null;
    const parts = String(value).match(/^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$/);
    if (!parts) throw new Error("The evidence contains an unsupported timestamp.");
    const instant = Date.parse(parts[1] + parts[3]);
    if (!Number.isFinite(instant)) throw new Error("The evidence contains an invalid timestamp.");
    return new Date(instant - 4 * 60 * 60 * 1000).toISOString().slice(0, 19) + (parts[2] || "") + "-04:00";
  }

  function candidateTime(value) {
    try { return timestamp(value); } catch { return null; }
  }

  function decimal(value) {
    const match = String(value).match(/^(-?)(\d+)(?:\.(\d+))?(?:[Ee]([+-]?\d+))?$/);
    if (!match) return null;
    if (!match[4]) return String(value);
    const [, sign, whole, fraction = "", exponent] = match;
    const digits = whole + fraction;
    const at = whole.length + Number(exponent);
    if (!Number.isSafeInteger(at) || Math.abs(at) > 1000) return null;
    if (at <= 0) return sign + "0." + "0".repeat(-at) + digits;
    if (at >= digits.length) return sign + digits.padEnd(at, "0");
    return sign + digits.slice(0, at) + "." + digits.slice(at);
  }

  function compareDecimal(left, right) {
    const places = Math.max(...[left, right].map((value) => value.split(".")[1]?.length || 0));
    const asInteger = (value) => {
      const [whole, fraction = ""] = value.split(".");
      return BigInt(whole + fraction.padEnd(places, "0"));
    };
    const delta = asInteger(left) - asInteger(right);
    return delta < 0n ? -1 : delta > 0n ? 1 : 0;
  }

  function tickerIdentity(symbol, ...details) {
    const identities = new Set();
    for (const detail of details) {
      for (const event of detail?.observations || []) {
        const source = event.source_event_id || event.canonical_event_id || "";
        const identity = source.match(/^([A-Z0-9_]+:[A-Z0-9_.!+-]+)\|4\.3\|(?:BTD|STR)\|(?:reclaim|rejection)\|\d+$/)?.[1];
        if (event.symbol === symbol && identity) identities.add(identity);
      }
    }
    if (identities.size !== 1) return null;
    const identity = [...identities][0];
    return identity.split(":")[1] === symbol ? identity : null;
  }

  function tradingViewUrl(ticker) {
    return ticker ? `https://www.tradingview.com/chart/?${new URLSearchParams({ symbol: ticker })}` : null;
  }

  function occurrenceKey(value) {
    const [seconds, fraction = ""] = value.slice(0, -6).split(".");
    return seconds + fraction.padEnd(6, "0");
  }

  function zone(row, id, kind, last = false) {
    const upper = decimal(row.upper_bound);
    const midpoint = decimal(row.price);
    const lower = decimal(row.lower_bound);
    if (!id || !["BTD", "STR"].includes(row.route) || !row.effective_at
      || upper == null || midpoint == null || lower == null || compareDecimal(lower, upper) >= 0
      || compareDecimal(lower, midpoint) > 0 || compareDecimal(midpoint, upper) > 0) return null;
    const occurred = timestamp(row.effective_at);
    let end = kind === "MRZ" ? timestamp(row.ended_effective_at) : candidateTime(row.ended_at);
    if (end && occurrenceKey(end) < occurrenceKey(occurred)) end = null;
    return { id, kind, route: row.route, occurred, start: occurred, end, upper, midpoint, lower,
      state: kind === "MRZ" ? end ? "historical" : last ? "active" : null : null,
      deviation: kind === "NM" ? decimal(row.deviation_pct) : null };
  }

  function midpointOf(lower, upper) {
    const places = Math.max(...[lower, upper].map((value) => value.split(".")[1]?.length || 0));
    const scaled = (value) => {
      const [whole, fraction = ""] = value.split(".");
      return BigInt(whole + fraction.padEnd(places, "0"));
    };
    const sum = (scaled(lower) + scaled(upper)) * 5n;
    const digits = String(sum < 0n ? -sum : sum).padStart(places + 2, "0");
    const position = digits.length - places - 1;
    return `${sum < 0n ? "-" : ""}${digits.slice(0, position)}.${digits.slice(position)}`.replace(/\.?0+$/, "");
  }

  function nearMissEvidence(detail, history) {
    const sources = detail.near_miss_events || [];
    const formations = [...(history?.near_misses || [])].reverse();
    const episodes = new Map(sources.filter((row) => row.episode_key).map((row) => [row.episode_key, row]));
    const rows = formations.map((formation) => {
      const source = episodes.get(formation.episode_key);
      if (source) episodes.delete(formation.episode_key);
      const exactFormation = Boolean(source && formation.formation_source_matches
        && formation.candidate_identity === source.canonical_event_id && formation.source_event_id === source.source_event_id);
      const field = (name, fallback) => source ? source[name] ?? (exactFormation ? fallback : null) : fallback;
      return { ...source,
        episode_key: formation.episode_key,
        canonical_event_id: source?.canonical_event_id || formation.candidate_identity || formation.episode_key,
        candidateIdentity: source?.canonical_event_id || formation.candidate_identity,
        source_event_id: source?.source_event_id || formation.source_event_id,
        symbol: source?.symbol || detail.symbol, route: field("route", formation.route),
        effective_at: source && Object.hasOwn(source, "candidate_occurred_at")
          ? source.candidate_occurred_at ?? (exactFormation ? formation.observed_at : null)
          : field("effective_at", formation.observed_at),
        known_at: source?.known_at || formation.started_at, ended_at: field("ended_at", formation.ended_at),
        upper_bound: field("upper_bound", formation.candidate_upper), lower_bound: field("lower_bound", formation.candidate_lower),
        price: field("price", formation.candidate_midpoint), deviation_pct: field("deviation_pct", formation.deviation_pct),
        structural_location: field("structural_location", formation.structural_location),
        nativeFormation: !source && Boolean(formation.formation_source_matches && formation.candidate_identity),
        unverifiedFormation: !source && !formation.formation_source_matches, formation };
    });
    for (const source of sources) {
      if (!source.episode_key || episodes.get(source.episode_key) === source) rows.push({ ...source,
        candidateIdentity: source.canonical_event_id,
        effective_at: Object.hasOwn(source, "candidate_occurred_at") ? source.candidate_occurred_at : source.effective_at });
    }

    const unique = new Map();
    let duplicates = 0;
    for (const row of rows) {
      row.event_type = "MRZ_NEAR_MISS";
      row.category = "NM";
      const lower = decimal(row.lower_bound);
      const upper = decimal(row.upper_bound);
      if (row.price == null && lower != null && upper != null) row.price = midpointOf(lower, upper);
      if (!row.episode_key || !row.candidateIdentity) row.exportIssue = "Historical candidate identity is unavailable.";
      else if (!candidateTime(row.effective_at)) row.exportIssue = "Original candidate timestamp is unavailable.";
      else if (row.symbol !== detail.symbol || row.unverifiedFormation || !["BTD", "STR"].includes(row.route)) {
        row.exportIssue = "The recorded candidate source could not be confirmed.";
      } else if (!zone(row, row.episode_key, "NM")) row.exportIssue = "Candidate price evidence is incomplete or invalid.";

      const key = JSON.stringify([row.symbol, row.route, row.candidateIdentity || row.episode_key]);
      const prior = unique.get(key);
      if (!prior) unique.set(key, row);
      else {
        const samePrices = ["lower_bound", "price", "upper_bound"].every((key) => {
          const left = decimal(prior[key]), right = decimal(row[key]);
          return left != null && right != null && compareDecimal(left, right) === 0;
        });
        if (prior.source_event_id === row.source_event_id && candidateTime(prior.effective_at) === candidateTime(row.effective_at) && samePrices) {
          prior.episodeAliases = [...(prior.episodeAliases || []), row.episode_key];
          duplicates++;
        } else prior.exportIssue = "The candidate identity has conflicting source evidence.";
      }
    }
    return { rows: [...unique.values()], duplicates };
  }

  function readScope(detail, { aliases = {}, checkpoint = null, legacyTime = null, ticker, instrument, history, intelligence, opportunity } = {}) {
    const zones = [];
    const byEvent = new Map();
    const limitations = new Set();
    const mrz = (detail.mrz_lifecycles || []).filter((row) => mrzKinds.has(row.event_type));
    const near = checkpoint || legacyTime ? { rows: [], duplicates: 0 } : nearMissEvidence(detail, history);
    let omitted = 0;
    for (const [index, row] of mrz.entries()) {
      const identity = row.evidence_id || aliases[row.canonical_event_id];
      const record = zone(row, identity ? `m:${identity}` : `n:${row.canonical_event_id}`, "MRZ", index === mrz.length - 1);
      if (!record || !row.canonical_event_id) { omitted++; continue; }
      zones.push({ record, row, identity });
      byEvent.set(row.canonical_event_id, record);
    }
    for (const row of near.rows) {
      const record = row.exportIssue ? null : zone(row, row.episode_key && `e:${row.episode_key}`, "NM");
      if (!record || !row.canonical_event_id) {
        limitations.add(!row.episode_key || !row.candidateIdentity ? "nm_identity_unavailable"
          : !candidateTime(row.effective_at) ? "nm_occurrence_unavailable" : row.unverifiedFormation || row.exportIssue?.includes("source")
            ? "nm_source_unconfirmed" : "nm_prices_unavailable");
        omitted++;
        continue;
      }
      if (row.nativeFormation) limitations.add("near_miss_native_formation");
      zones.push({ record, row });
      byEvent.set(row.canonical_event_id, record);
    }
    if (checkpoint || legacyTime) limitations.add("near_miss_outside_replay");
    if (!checkpoint && !legacyTime) limitations.add("near_miss_current_unsealed");
    if (!checkpoint) limitations.add(legacyTime ? "legacy_reconstructed" : "native_current");
    if (checkpoint && detail.evidence_snapshot?.verification_status !== "verified") limitations.add("cel_coverage_limited");
    if (history) {
      if (history.states?.length > mrz.length) limitations.add("mrz_zone_projection_incomplete");
    }
    if (near.duplicates) limitations.add(`near_miss_duplicate=${near.duplicates}`);
    if (omitted) limitations.add(`undrawable=${omitted}`);
    const mode = checkpoint ? "checkpoint" : legacyTime ? "reconstructed" : "current";
    const scope = { zones, byEvent, limitations, omitted, mode, checkpoint, asOf: checkpoint ? null : detail.as_known_at || legacyTime,
      ticker, instrument, history, intelligence, mss: [] };
    const pivots = qualifiedPivots(intelligence);
    for (const item of zones) {
      item.sourceScope = mode;
      item.sourceCheckpoint = checkpoint;
      if (item.record.kind !== "MRZ") continue;
      const pivot = pivots.get(item.row.canonical_event_id);
      if (pivot) item.pivot = structuralRecord(scope, item, pivot);
    }
    if (!intelligence || intelligence.classification_verification?.startsWith("unavailable")) {
      limitations.add("structural_classification_unavailable");
    }
    scope.mss = [...(opportunity?.mss_history || [])].reverse().map(mssRecord);
    return scope;
  }

  function latestSnapshot(native, sealed, aliases = {}, sealRecordedAt = null) {
    if (!sealed) {
      native.limitations.add("cel_unavailable");
      return native;
    }
    const sealedById = new Map(sealed.zones.map((item) => [item.identity, item]));
    const sourceKey = (row) => row.trigger_event_id && `${row.event_type}|${row.trigger_event_id}`;
    const publishedOrigins = new Set(sealed.zones.map((item) => sourceKey(item.row)).filter(Boolean));
    const additions = [];
    const recorded = new Map((native.history?.states || []).map((row) => [row.event_key, timestamp(row.first_known_at)]));
    const sealTime = timestamp(sealRecordedAt);
    let nativeCorrection = false;
    for (const item of native.zones) {
      if (item.record.kind === "NM") {
        additions.push(item);
        continue;
      }
      const mapped = aliases[item.row.canonical_event_id];
      if (mapped) {
        const nativeTime = recorded.get(item.row.canonical_event_id);
        if (sealedById.has(mapped) && nativeTime && sealTime && occurrenceKey(nativeTime) > occurrenceKey(sealTime)) {
          sealedById.set(mapped, item);
          nativeCorrection = true;
        }
        // A published alias with no visible version is a retraction at the selected seal.
        continue;
      }
      if (publishedOrigins.has(sourceKey(item.row))) continue;
      additions.push(item);
    }
    const zones = [...sealedById.values(), ...additions];
    const omitted = native.omitted + sealed.omitted;
    const limitations = new Set([...native.limitations, ...sealed.limitations]
      .filter((value) => value !== "near_miss_outside_replay" && !value.startsWith("undrawable=")));
    if (omitted) limitations.add(`undrawable=${omitted}`);
    if (nativeCorrection) limitations.add("native_version_after_seal");
    const active = zones.filter((item) => item.record.state === "active");
    if (active.length > 1) {
      // A single projected active state is meaningful. Missing closures stay unknown.
      const newest = active.reduce((best, item) =>
        occurrenceKey(item.record.occurred) > occurrenceKey(best.record.occurred) ? item : best);
      for (const item of active) {
        if (item !== newest) zones[zones.indexOf(item)] = { ...item, record: { ...item.record, state: null } };
      }
      limitations.add("mixed_mrz_lifecycle");
    }
    if (additions.some((item) => item.record.kind === "MRZ")) limitations.add("unlinked_native_mrz");
    if (!zones.some((item) => item.record.kind === "MRZ")) limitations.add("no_drawable_mrz");
    return { ...native, zones, mss: sealed.mss, limitations, omitted, checkpoint: sealed.checkpoint, mode: "latest" };
  }

  function selectedZone(scope, event) {
    if (!event || !["ACT", "MRZ", "NM"].includes(event.category)) return null;
    let record = scope.byEvent.get(event.canonical_event_id);
    if (!record && event.category === "NM" && event.episode_key && event.source_event_id) {
      record = scope.zones.find(({ row }) => row.episode_key === event.episode_key
        && row.source_event_id === event.source_event_id)?.record;
    }
    if (!record) return null;
    const prices = [event.upper_bound, event.price, event.lower_bound].map(decimal);
    const expected = [record.upper, record.midpoint, record.lower];
    return prices.every((value, index) => value != null && compareDecimal(value, expected[index]) === 0)
      && event.route === record.route && timestamp(event.effective_at) === record.occurred ? record : null;
  }

  const pivotTypes = new Set(["HIGH", "LOW", "HH", "HL", "LH", "LL"]);
  const pivotFamily = (type) => ["HIGH", "HH", "LH"].includes(type) ? "high" : "low";
  const pivotId = (zoneId, type) => `p:${zoneId}:${pivotFamily(type)}`;

  function qualifiedPivots(intelligence) {
    const pivots = new Map();
    for (const pivot of [...(intelligence?.pivots || []), intelligence?.latest_development]) {
      if (!pivotTypes.has(pivot?.type) || !["confirmed", "developing"].includes(pivot.maturity)) continue;
      const previous = pivots.get(pivot.pivot_event_key);
      if (!previous || previous.maturity === "developing") pivots.set(pivot.pivot_event_key, pivot);
    }
    return pivots;
  }

  function structuralRecord(scope, item, pivot) {
    return {
      id: pivotId(item.record.id, pivot.type), zoneId: item.record.id,
      type: pivot.type, maturity: pivot.maturity, occurred: timestamp(pivot.event_time),
      confirmed: timestamp(pivot.confirmation_occurred_at), known: timestamp(pivot.confirmation_time),
      anchorVersion: item.row.version_id || null, confirmationVersion: pivot.confirmation_version_id || null,
      scope: scope.mode, checkpoint: scope.checkpoint, verification: pivot.verification || "native_unsealed",
    };
  }

  function mssRecord(event) {
    const broken = event.broken_reference;
    const trigger = event.trigger_evidence;
    const direction = { BULLISH_MSS: "bullish", BEARISH_MSS: "bearish" }[event.event_type];
    const expected = direction === "bullish" ? "LH" : "HL";
    if (!event.mss_id || !event.checkpoint || !direction || !trigger?.evidence_id || !trigger.version_id
      || broken?.type !== expected || !broken.pivot_id || !broken.anchor_version_id
      || !broken.confirmation_version_id || !event.occurred_at) return null;
    const brokenZone = broken.anchor_evidence_id ? `m:${broken.anchor_evidence_id}` : null;
    return {
      id: `mss:${event.mss_id}`, direction, occurred: timestamp(event.occurred_at),
      triggerZone: `m:${trigger.evidence_id}`, triggerVersion: trigger.version_id, midpoint: decimal(event.migration_midpoint),
      brokenPivot: broken.pivot_id, brokenLabel: brokenZone && pivotId(brokenZone, broken.type), brokenZone,
      brokenVersion: broken.anchor_version_id, brokenType: broken.type, brokenOccurred: timestamp(broken.anchor_occurred_at),
      brokenPrice: decimal(broken.midpoint), confirmationVersion: broken.confirmation_version_id,
      confirmationZone: broken.confirmation_evidence_id ? `m:${broken.confirmation_evidence_id}` : null,
      confirmationOccurred: timestamp(broken.confirmation_occurred_at), pivotVersion: broken.pivot_version_id,
      checkpoint: event.checkpoint, lifecycle: event.lifecycle_id,
      proof: event,
    };
  }

  function mssInvestigation(scope, id) {
    const event = scope.mss.find((record) => record?.id === id);
    if (!event || scope.checkpoint !== event.checkpoint) throw new Error("The exact verified MSS checkpoint is unavailable.");
    const states = scope.history?.states || [];
    const index = new Map(states.map((state, ordinal) => [state.version_id, ordinal]));
    const byKey = new Map(states.map((state, ordinal) => [state.event_key, ordinal]));
    const trigger = index.get(event.triggerVersion);
    const broken = index.get(event.brokenVersion);
    const confirmation = index.get(event.confirmationVersion);
    const proof = event.proof.broken_reference;
    const proofVersions = new Map((proof.input_versions || []).map((ref) => [ref.evidence_id, ref.version_id]));
    const limitations = new Set();
    const items = new Map(scope.zones.map((item) => [item.record.id, item]));
    let origin = null;
    let sequence = [];
    if (trigger === undefined || states[trigger].activation_event_key !== event.lifecycle
      || states[trigger].evidence_id !== event.proof.trigger_evidence.evidence_id) {
      limitations.add("sequence_trigger_unavailable");
    } else {
      let start = trigger;
      while (start > 0 && states[start - 1].activation_event_key === event.lifecycle
        && states[start].supporting_evidence?.some((edge) =>
          edge.role === "previous_state" && edge.support_version_id === states[start - 1].version_id)) {
        if (start === trigger && states[start - 1].version_id !== event.proof.previous_migration_version_id) break;
        start--;
      }
      const pivots = qualifiedPivots(scope.intelligence);
      const reference = states[broken] && pivots.get(states[broken].event_key);
      const comparator = reference && pivots.get(reference.comparison_event_key);
      const support = [...(comparator?.supporting_event_ids || []), ...(reference?.supporting_event_ids || [])];
      const positions = support.map((key) => byKey.get(key));
      const evidencedOrigin = comparator && comparator.maturity === "confirmed"
        && reference.maturity === "confirmed" && reference.type === event.brokenType
        && reference.confirmation_version_id === event.confirmationVersion
        && broken >= start && confirmation >= broken && confirmation < trigger
        && support.length > 0 && positions.every((pos) => pos >= start && pos <= confirmation
          && proofVersions.get(states[pos].evidence_id) === states[pos].version_id)
        ? Math.min(...positions) : null;
      if (evidencedOrigin !== null) {
        start = evidencedOrigin;
        origin = `m:${states[start].evidence_id}`;
      } else {
        limitations.add("sequence_origin_unresolved");
      }
      sequence = states.slice(start, trigger + 1).map((state) => `m:${state.evidence_id}`);
    }
    const selected = sequence.map((zoneId) => items.get(zoneId)).filter(Boolean);
    if (selected.length !== sequence.length) limitations.add("sequence_zone_unavailable");
    return { selection: "MSS", focus: event.id, origin, sequence, items: selected, mss: [event], limitations,
      unavailable: sequence.length - selected.length + (sequence.length === 0 ? 1 : 0) };
  }

  function token(value) {
    if (value == null) return "~";
    return String(value).replace(/[%|~\r\n]/g, (char) =>
      ({ "%": "%25", "|": "%7C", "~": "%7E", "\r": "%0D", "\n": "%0A" })[char]);
  }

  function serialize(scope, { record = null, event = null, investigation = null, now = new Date() } = {}) {
    const limitations = new Set([...scope.limitations, ...(investigation?.limitations || [])]);
    if (record || investigation) {
      for (const value of limitations) {
        if (value.startsWith("undrawable=")) limitations.delete(value);
      }
    }
    if (!scope.ticker) limitations.add("ticker_unavailable");
    const items = investigation?.items || (record ? scope.zones.filter((item) => item.record === record) : scope.zones);
    const selectedVersion = event?.version_id || event?.published_reference?.version_id;
    const sourceMss = investigation?.mss || (record ? scope.mss.filter((shift) =>
      shift?.triggerZone === record.id && shift.triggerVersion === selectedVersion) : scope.mss);
    const unavailableMss = sourceMss.filter((shift) => !shift).length;
    if (unavailableMss) limitations.add(`mss_evidence_unavailable=${unavailableMss}`);
    const shifts = sourceMss.filter(Boolean);
    const uniqueZones = new Map();
    const uniquePivots = new Map();
    const uniqueMss = new Map();
    const insert = (entries, id, fields, order = null) => {
      const line = fields.map(token).join("|");
      if (entries.has(id) && entries.get(id).line !== line) throw new Error("Evidence identity is ambiguous. Nothing was copied.");
      entries.set(id, { line, order });
    };
    for (const { record: row, pivot, row: source, sourceScope, sourceCheckpoint } of items) {
      insert(uniqueZones, row.id, ["Z", row.id, row.kind, row.route, row.occurred, row.start, row.end,
        row.upper, row.midpoint, row.lower, row.state, row.deviation, sourceScope, sourceCheckpoint,
        source.version_id], occurrenceKey(row.occurred));
      if (pivot) insert(uniquePivots, pivot.id, ["P", pivot.id, pivot.zoneId, pivot.type, pivot.maturity,
        pivot.occurred, pivot.confirmed, pivot.known, pivot.anchorVersion, pivot.confirmationVersion,
        pivot.scope, pivot.checkpoint, pivot.verification]);
    }
    let partialMss = 0;
    for (const shift of shifts) {
      const missingReference = !shift.brokenZone || !shift.brokenOccurred || shift.brokenPrice === null;
      if (missingReference) limitations.add("mss_broken_reference_unavailable");
      if (shift.midpoint === null) limitations.add("mss_midpoint_unavailable");
      if (missingReference || shift.midpoint === null) partialMss++;
      if (!uniqueZones.has(shift.triggerZone)) limitations.add("mss_trigger_zone_not_in_export");
      if (shift.brokenZone && !uniqueZones.has(shift.brokenZone)) limitations.add("mss_broken_zone_not_in_export");
      insert(uniqueMss, shift.id, ["M", shift.id, shift.direction, shift.occurred, shift.triggerZone, shift.triggerVersion,
        shift.midpoint, shift.brokenPivot, shift.brokenLabel, shift.brokenZone, shift.brokenVersion, shift.brokenType,
        shift.brokenOccurred, shift.brokenPrice, shift.confirmationZone, shift.confirmationVersion,
        shift.confirmationOccurred, shift.pivotVersion, shift.checkpoint, "verified"]);
    }
    const sequence = investigation?.sequence;
    const zones = [...uniqueZones.values()];
    if (!investigation) zones.sort((a, b) => a.order < b.order ? -1 : a.order > b.order ? 1 : 0);
    if (!zones.length) limitations.add("no_drawable_evidence");
    const selection = investigation?.selection || record?.kind;
    const header = ["EDGEZM", 2, selection ? "SELECTED" : "FULL", scope.instrument.symbol, scope.instrument.id,
      scope.ticker, selection ? scope.mode : "latest", scope.checkpoint, timestamp(scope.asOf), timestamp(now.toISOString()),
      zones.length, [...limitations].sort().join(",") || null, uniquePivots.size, uniqueMss.size,
      selection, investigation?.focus || record?.id, investigation?.origin, shifts.at(-1)?.id].map(token).join("|");
    const sequenceLine = sequence ? ["S", investigation.focus, sequence.length, ...sequence].map(token).join("|") : null;
    return {
      text: [header, ...zones.map(({ line }) => line), ...[...uniquePivots.values()].map(({ line }) => line),
        ...[...uniqueMss.values()].map(({ line }) => line), ...(sequenceLine ? [sequenceLine] : [])].join("\n"),
      count: zones.length, pivotCount: uniquePivots.size, mssCount: uniqueMss.size,
      unavailable: (investigation?.unavailable ?? (record ? 0 : scope.omitted || 0)) + unavailableMss + partialMss,
    };
  }

  function writeClipboard(createPayload) {
    let payload;
    const clipboard = root.navigator?.clipboard;
    if (!root.isSecureContext || !clipboard) return Promise.reject(new Error("Clipboard access requires a secure browser context."));
    if (clipboard.write && root.ClipboardItem) {
      const text = Promise.resolve().then(createPayload).then((result) => {
        payload = result;
        return new Blob([result.text], { type: "text/plain" });
      });
      // Start writing in the click handler. WebKit may require transient activation.
      try {
        return clipboard.write([new root.ClipboardItem({ "text/plain": text })]).then(() => payload);
      } catch (error) {
        text.catch(() => {});
        return Promise.reject(error);
      }
    }
    if (!clipboard.writeText) return Promise.reject(new Error("Clipboard writing is unavailable in this browser."));
    return Promise.resolve().then(createPayload).then(async (result) => {
      await clipboard.writeText(result.text);
      return result;
    });
  }

  async function copyWithFeedback(button, status, createPayload, isCurrent = () => true) {
    button.disabled = true;
    status.textContent = "Copying…";
    try {
      const result = await writeClipboard(createPayload);
      const limit = result.text.length > 40960 ? " Exceeds one Pine text input." : "";
      const omitted = result.unavailable ? ` · ${result.unavailable} unavailable` : "";
      const shifts = result.mssCount ? ` · ${result.mssCount} MSS` : "";
      if (isCurrent()) status.textContent = `Copied ${result.count} ${result.count === 1 ? "zone" : "zones"}${shifts}${omitted}.${limit}`;
    } catch (error) {
      if (isCurrent()) status.textContent = error.name === "NotAllowedError"
        ? "Clipboard access was denied. Check browser permissions and try again."
        : `Copy failed. ${error.message || "Check clipboard access and retry."}`;
    } finally {
      if (isCurrent()) button.disabled = false;
    }
  }

  async function loadSealed(symbol, seal, get, nativeReferences = false) {
    const path = `/api/symbols/${encodeURIComponent(symbol)}`;
    const query = new URLSearchParams({ checkpoint: seal });
    const [detail, history, intelligence, opportunity] = await Promise.all([
      get(`/api/opportunities/${encodeURIComponent(symbol)}?${query}`),
      get(`${path}/history?${query}${nativeReferences ? "&native_references=true" : ""}`),
      get(`${path}/structural-intelligence?${query}`),
      get(`${path}/opportunity-evidence?${query}`),
    ]);
    const id = history.evidence_snapshot?.instrument_id || null;
    if (detail.symbol !== symbol || [detail, history, intelligence].some(({ evidence_snapshot: evidence }) =>
      evidence?.verified_checkpoint !== seal || (evidence.instrument_id || null) !== id)
      || opportunity.checkpoint !== seal || (opportunity.canonical_instrument_id || null) !== id) {
      throw new Error("The sealed evidence could not be matched to this instrument.");
    }
    return { detail, history, intelligence, opportunity, instrument: { symbol, id }, checkpoint: seal };
  }

  async function loadSelectedMss(symbol, event, get, scope) {
    if (scope.checkpoint !== event.checkpoint) {
      const sealed = await loadSealed(symbol, event.checkpoint, get);
      if (scope.instrument.id && sealed.instrument.id !== scope.instrument.id) {
        throw new Error("The MSS belongs to another instrument.");
      }
      scope = readScope(sealed.detail, { ...sealed, ticker: tickerIdentity(symbol, sealed.detail) });
    }
    return serialize(scope, { investigation: mssInvestigation(scope, event.canonical_event_id) });
  }

  async function loadLatest(symbol, get) {
    const path = `/api/symbols/${encodeURIComponent(symbol)}`;
    const mapPath = `/api/opportunities/${encodeURIComponent(symbol)}`;
    const [current, latest] = await Promise.all([get(mapPath), get(`${path}/evidence-checkpoints`, true)]);
    const nativeQuery = new URLSearchParams({ as_known_at: current.as_known_at });
    const [proof, currentHistory, intelligence] = await Promise.all([
      latest?.selected ? loadSealed(symbol, latest.selected, get, true) : null,
      get(`${path}/history?${nativeQuery}`),
      get(`${path}/structural-intelligence?${nativeQuery}`),
    ]);
    if (current.symbol !== symbol) throw new Error("The latest evidence could not be matched to this instrument.");
    const instrument = proof?.instrument || { symbol, id: null };
    const ticker = tickerIdentity(symbol, current, proof?.detail);
    const aliases = proof?.history.native_mrz_references;
    const native = readScope(current, { aliases, instrument, ticker, history: currentHistory, intelligence });
    const sealed = proof ? readScope(proof.detail, { ...proof, ticker }) : null;
    return latestSnapshot(native, sealed, aliases, proof?.opportunity.seal_recorded_at);
  }

  function controls(symbol, get = async (path, optional) => {
    const response = await root.fetch(path, { cache: "no-store" });
    if (!response.ok && optional) return null;
    if (!response.ok) throw new Error("The latest evidence is unavailable.");
    return response.json();
  }, isCurrent = () => true) {
    const container = root.document.createElement("div");
    container.className = "symbol-mapping-actions";
    const copy = root.document.createElement("button");
    copy.className = "quiet-button";
    copy.id = "symbolCopyMapping";
    copy.type = "button";
    copy.textContent = "Copy Mapping";
    const tradingView = root.document.createElement("a");
    tradingView.className = "quiet-button";
    tradingView.id = "symbolTradingView";
    tradingView.target = "_blank";
    tradingView.rel = "noopener noreferrer";
    const status = root.document.createElement("small");
    status.id = "symbolMappingStatus";
    status.setAttribute("role", "status");
    container.append(copy, tradingView, status);
    copy.onclick = () => copyWithFeedback(copy, status, async () => {
      const snapshot = await loadLatest(symbol, get);
      if (!isCurrent()) throw new Error("The selected symbol changed. Nothing was copied.");
      return serialize(snapshot);
    }, isCurrent);
    return {
      element: container,
      setContext(detail, replay) {
        const ticker = tickerIdentity(symbol, detail);
        if (ticker) tradingView.href = tradingViewUrl(ticker);
        else tradingView.removeAttribute("href");
        tradingView.setAttribute("aria-disabled", String(!ticker));
        tradingView.textContent = ticker ? "TradingView ↗" : "TradingView unavailable";
        tradingView.title = ticker ? `Open ${ticker} on TradingView` : "TradingView ticker unavailable: no unique qualified source";
        copy.title = replay ? "Copy latest available mapping, independent of Historical Replay" : "Copy the complete latest mapping";
        copy.setAttribute("aria-label", replay ? "Copy Mapping (latest evidence)" : "Copy Mapping");
      },
    };
  }

  const api = { tickerIdentity, tradingViewUrl, timestamp, nearMissEvidence, readScope, latestSnapshot, selectedZone, serialize, loadLatest, loadSelectedMss, mssInvestigation, writeClipboard, copyWithFeedback, controls };
  root.edgeZoneMapping = api;
  if (typeof module === "object" && module.exports) module.exports = api;
})(globalThis);
