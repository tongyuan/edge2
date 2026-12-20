(function initializeZoneMapping(root) {
  "use strict";

  const mrzKinds = new Set(["MRZ_ACTIVATED", "MRZ_MIGRATED"]);
  const pineTextLimit = 40960;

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

  const pivotTypes = new Set(["HIGH", "LOW", "HH", "HL", "LH", "LL", "EH", "EL"]);
  const pivotFamily = (type) => ["HIGH", "HH", "LH", "EH"].includes(type) ? "high" : "low";
  const pivotId = (zoneId, type) => `p:${zoneId}:${pivotFamily(type)}`;

  function qualifiedPivots(intelligence) {
    const pivots = new Map();
    for (const pivot of [...(intelligence?.pivots || []), intelligence?.latest_development]) {
      if (!pivotTypes.has(pivot?.type) || !["confirmed", "developing"].includes(pivot.maturity)) continue;
      if (["EH", "EL"].includes(pivot.type) && pivot.maturity !== "confirmed") continue;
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

  function untoken(value) {
      if (value === "~") return null;
      if (/[\r~]/.test(value) || /%(?!25|7C|7E|0D|0A)/.test(value)) (() => { throw new Error("Invalid EDGEZM evidence: malformed escape. Nothing was copied."); })();
      return value.replace(/%(25|7C|7E|0D|0A)/g, (_, code) =>
        ({ "25": "%", "7C": "|", "7E": "~", "0D": "\r", "0A": "\n" })[code]);
  }

  function validateUnified(text, symbol) {
    if (text.length > pineTextLimit) {
      throw new Error("The complete mapping exceeds 40,960 characters. Select an individual MSS and use Copy Selected. Nothing was copied.");
    }
    const invalid = (reason) => { throw new Error(`Invalid EDGEZM evidence: ${reason}. Nothing was copied.`); };
    const fixedTime = (value) => Boolean(value && value.endsWith("-04:00") && timestamp(value) === value);
    const number = (value) => typeof value === "string" && /^-?\d+(?:\.\d+)?$/.test(value);
    const count = (value) => typeof value === "string" && /^\d+$/.test(value) && Number.isSafeInteger(Number(value));
    const prices = (lower, middle, upper) => [lower, middle, upper].every(number)
      && compareDecimal(lower, upper) < 0 && compareDecimal(lower, middle) <= 0 && compareDecimal(middle, upper) <= 0;
    const [header, ...lines] = text.replace(/\r\n/g, "\n").replace(/\n$/, "").split("\n").map((line) => line.split("|").map(untoken));
    if (header[0] !== "EDGEZM" || header[1] !== "3") invalid("unsupported schema version");
    if (header.length !== 22 || !header[3] || !header[4] || !fixedTime(header[9])
      || (header[8] !== null && !fixedTime(header[8]))
      || (header[5] && header[5].split(":")[1] !== header[3])) invalid("header fields");
    if (symbol && header[3] !== symbol) invalid("instrument mismatch");
    const full = header[2] === "FULL";
    if (full ? (header[6] !== "latest" || header[14] || header[15])
      : (header[2] !== "SELECTED" || !["current", "checkpoint"].includes(header[6]) || header[14] !== "MSS" || !header[15])) {
      invalid("scope");
    }
    const formats = { Z: [15,10], P: [13,12], M: [20,21], C: [13,18], U: [13,13], Q: [null,19], E: [5,20] };
    const records = Object.fromEntries(Object.keys(formats).map((kind) => [kind, new Map()]));
    for (const row of lines) {
      const [kind, id] = row;
      const [length] = Object.hasOwn(formats, kind) ? formats[kind] : [];
      if (length === undefined || !id || (length !== null && row.length !== length)
        || (kind === "Q" && (!count(row[2]) || Number(row[2]) !== row.length - 3))
        || records[kind].has(id)) invalid("malformed or duplicate record");
      records[kind].set(id, row);
    }
    for (const [kind, [, index]] of Object.entries(formats)) {
      if (!count(header[index]) || Number(header[index]) !== records[kind].size) invalid("record count mismatch");
    }
    for (const row of records.Z.values()) {
      if (!["MRZ", "NM"].includes(row[2]) || !["BTD", "STR"].includes(row[3]) || !fixedTime(row[4]) || !fixedTime(row[5])
        || (row[6] && !fixedTime(row[6])) || !prices(row[9], row[8], row[7])) invalid("zone geometry");
    }
    for (const row of records.P.values()) {
      if (records.Z.get(row[2])?.[2] !== "MRZ" || !pivotTypes.has(row[3])
        || row[1] !== pivotId(row[2], row[3])
        || !["confirmed", "developing"].includes(row[4]) || !fixedTime(row[5])
        || [6,7].some((index) => row[index] !== null && !fixedTime(row[index]))) invalid("pivot reference");
    }
    for (const row of records.C.values()) {
      if (!count(row[2]) || Number(row[2]) < 1 || !mrzKinds.has(row[3]) || !fixedTime(row[4])
        || !prices(row[5], row[6], row[7]) || !number(row[8]) || compareDecimal(row[8], "0") <= 0
        || (row[11] !== null && !count(row[11]))
        || (row[1].startsWith("v:") ? row[1] !== `v:${row[10]}` || !row[9] : !row[1].startsWith(`${header[3]}:`))) {
        invalid("canonical state reference, symbol or geometry");
      }
    }
    const { U, Q, C, E, M } = records;
    if (!U.size || U.size !== Q.size || header[17] !== [...U.keys()].at(-1)
      || (!full && (U.size !== 1 || !U.has(header[15])))) invalid("MSS selection");
    const usedStates = new Set();
    const usedProofs = new Set();
    for (const [id, u] of U) {
      const q = Q.get(id)?.slice(3) || [];
      const states = q.map((key) => C.get(key));
      const [trigger, previous, broken, confirmation, comparison] = [4,5,6,8,9].map((i) => C.get(u[i]));
      const correctDirection = u[2] === "bullish" ? u[7] === "LH" : u[2] === "bearish" && u[7] === "HL";
      if (!id.startsWith("mss:") || !correctDirection || !u[11] || !u[12] || !fixedTime(u[3])
        || !trigger || !previous || !broken || !confirmation || !comparison || states.some((state) => !state)
        || q.at(-1) !== u[4] || q.at(-2) !== u[5] || ![u[6],u[8],u[9]].every((key) => q.includes(key))
        || trigger[3] !== "MRZ_MIGRATED" || trigger[4] !== u[3]
        || q.indexOf(u[9]) >= q.indexOf(u[6]) || q.indexOf(u[6]) >= q.indexOf(u[8])
        || q.indexOf(u[8]) >= q.indexOf(u[4])
        || states.some((state, i) => i && (Number(state[2]) <= Number(states[i-1][2])
          || occurrenceKey(state[4]) <= occurrenceKey(states[i-1][4])))
        || (u[2] === "bullish" ? compareDecimal(trigger[6], broken[6]) <= 0 : compareDecimal(trigger[6], broken[6]) >= 0)) {
        invalid("MSS canonical sequence or direction");
      }
      for (const key of q) usedStates.add(key);
      const seal = E.get(id);
      if (u[10] === "chronological_projection" && !seal && u[11] === "available_canonical_prefix") continue;
      const proof = seal && M.get(seal[2]);
      if (u[10] !== "sealed_proof" || !proof || !seal[3] || !fixedTime(seal[4])
        || proof[2] !== u[2] || proof[3] !== u[3] || proof[19] !== "verified"
        || !proof[7] || !proof[17] || !proof[18]
        || !number(proof[6]) || compareDecimal(proof[6], trigger[6]) !== 0
        || !number(proof[13]) || compareDecimal(proof[13], broken[6]) !== 0
        || proof[11] !== u[7] || proof[12] !== broken[4] || proof[16] !== confirmation[4]
        || [[trigger,4,5],[broken,9,10],[confirmation,14,15]].some(([state, logical, version]) =>
          proof[version] !== state[10] || proof[logical] !== `m:${state[9]}`)) invalid("sealed MSS proof");
      if (usedProofs.has(seal[2])) invalid("duplicate sealed MSS link");
      usedProofs.add(seal[2]);
    }
    if (usedStates.size !== C.size || usedProofs.size !== M.size || E.size !== M.size) invalid("unreferenced evidence");
    return { header, records };
  }

  function hasOriginatingPivot(event) {
    return ["MSS-LIFECYCLE-2", "MSS-LIFECYCLE-3", "MSS-LIFECYCLE-4"].includes(event.lifecycle_version);
  }

  function lifecycleLine(event, sequence) {
    if (!event.validity) return null;
    const inv = event.invalidation;
    const row = ["L", `mss:${event.mss_id}`, event.validity,
      event.lifecycle_duration_seconds == null ? null : Math.floor(event.lifecycle_duration_seconds),
      inv ? `mss-invalidation:${inv.event_id}` : null,
      inv?.trigger?.native_key, inv?.trigger?.evidence_id, inv?.trigger?.version_id,
      inv ? timestamp(inv.occurred_at) : null, inv ? decimal(inv.trigger.midpoint) : null,
      inv?.trigger?.publication_no, inv?.provenance?.publication_recorded_at
        ? timestamp(inv.provenance.publication_recorded_at) : null];
    if (!hasOriginatingPivot(event)) return row;
    const anchor = event.invalidation_pivot;
    const keyFor = ref => {
      const state = sequence.find(candidate => (ref.version_id && candidate.version_id === ref.version_id)
        || (ref.native_key && candidate.native_key === ref.native_key));
      if (!state || state.version_id !== ref.version_id || timestamp(state.occurred_at) !== timestamp(ref.occurred_at)
        || compareDecimal(decimal(state.midpoint), decimal(ref.midpoint)) !== 0) {
        throw new Error("The originating invalidation pivot does not match the canonical trigger sequence.");
      }
      return state.native_key || `v:${state.version_id}`;
    };
    return [...row, ...(anchor ? [keyFor(anchor),anchor.classification,keyFor(anchor.confirmation)] : [null,null,null])];
  }

  function validateLifecycle(text, symbol) {
    if (text.length > pineTextLimit) throw new Error("The complete mapping exceeds 40,960 characters. Nothing was copied.");
    const lines = text.replace(/\r\n/g, "\n").replace(/\n$/, "").split("\n");
    const header = lines[0].split("|").map(untoken);
    if (!["4","5"].includes(header[1])) return validateUnified(text, symbol);
    const corrected = header[1] === "5";
    if (header.length !== 24 || !/^\d+$/.test(header[22])) throw new Error("Invalid MSS lifecycle header.");
    const rows = lines.slice(1).filter(line => line.startsWith("L|")).map(line => line.split("|").map(untoken));
    const v3 = header.slice(0, 22);
    v3[1] = "3";
    if (v3[2] === "FULL" && v3[6] === "checkpoint") v3[6] = "latest";
    const proof = validateUnified([v3.map(token).join("|"), ...lines.slice(1).filter(line => !line.startsWith("L|"))].join("\n"), symbol);
    if (header[6] === "checkpoint") {
      const bound = Number(header[7]?.split(":").at(-1));
      if (!Number.isSafeInteger(bound) || bound < 1 || Array.from(proof.records.C.values()).some(state =>
        !state[9] || !state[10] || !state[11] || Number(state[11]) > bound)) {
        throw new Error("Invalid pinned MSS lifecycle checkpoint.");
      }
    }
    const seen = new Set(), invalidations = new Set();
    const fixedTime = value => Boolean(value && value.endsWith("-04:00") && timestamp(value) === value);
    const number = value => typeof value === "string" && /^-?\d+(?:\.\d+)?$/.test(value);
    const fail = () => { throw new Error("Invalid MSS lifecycle or invalidation evidence."); };
    if (rows.length !== Number(header[22]) || rows.length !== proof.records.U.size) fail();
    for (const row of rows) {
      const [, id, status, duration, invalidation, native, evidence, version, occurred, midpoint, publication, recorded] = row;
      const original = proof.records.U.get(id);
      if (!original || seen.has(id) || row.length !== (corrected ? 15 : 12) || !["INTACT","INVALIDATED","UNRESOLVED"].includes(status)
        || (duration !== null && !/^\d+$/.test(duration))) fail();
      seen.add(id);
      let threshold = proof.records.C.get(original[6]);
      if (corrected) {
        const [anchorKey, kind, confirmedKey] = row.slice(12);
        if (anchorKey === null && kind === null && confirmedKey === null) {
          if (status !== "UNRESOLVED") fail();
          threshold = null;
        } else {
          const q = proof.records.Q.get(id).slice(3);
          const index = q.indexOf(anchorKey), known = q.indexOf(confirmedKey);
          const anchor = proof.records.C.get(anchorKey), confirmation = proof.records.C.get(confirmedKey);
          const before = proof.records.C.get(q[index-1]);
          if (!anchor || !confirmation || !before || index <= q.indexOf(original[6]) || known !== index+1
            || known > q.indexOf(original[4]) || !(original[2] === "bullish" ? ["HL", "LL", "EL"] : ["LH", "HH", "EH"]).includes(kind)
            || (original[2] === "bullish" ? compareDecimal(anchor[6],before[6]) >= 0 || compareDecimal(confirmation[6],anchor[6]) <= 0
              : compareDecimal(anchor[6],before[6]) <= 0 || compareDecimal(confirmation[6],anchor[6]) >= 0)) fail();
          threshold = anchor;
        }
      }
      if (status === "INVALIDATED") {
        if (!invalidation?.startsWith("mss-invalidation:") || invalidations.has(invalidation)
          || !native?.startsWith(header[3] + ":") || !evidence || !version || !fixedTime(occurred)
          || occurrenceKey(occurred) <= occurrenceKey(original[3]) || !number(midpoint)
          || !/^\d+$/.test(publication || "") || !fixedTime(recorded)
          || (header[7] && Number(publication) > Number(header[7].split(":").at(-1)))
          || (!threshold || (original[2] === "bullish" ? compareDecimal(midpoint, threshold[6]) >= 0 : compareDecimal(midpoint, threshold[6]) <= 0))) fail();
        invalidations.add(invalidation);
      } else if (row.slice(4,12).some(value => value !== null)) fail();
      if (header[23] && header[23] === invalidation && header[15] !== id) fail();
    }
    if (header[23] && (!invalidations.has(header[23]) || header[2] !== "SELECTED")) fail();
    return {...proof, header, lifecycle: rows};
  }

  function serialize(scope, { record = null, event = null, investigation = null, bundles = null, now = new Date() } = {}) {
    const limitations = new Set([...scope.limitations, ...(investigation?.limitations || [])]);
    if (record || investigation) {
      for (const value of limitations) {
        if (value.startsWith("undrawable=")) limitations.delete(value);
      }
    }
    if (!scope.ticker) limitations.add("ticker_unavailable");
    const items = investigation?.items || (record ? scope.zones.filter((item) => item.record === record) : scope.zones);
    const selectedVersion = event?.version_id || event?.published_reference?.version_id;
    const sourceMss = bundles ? bundles.flatMap((bundle) => bundle.sealed ? [bundle.sealed] : [])
      : investigation?.mss || (record ? scope.mss.filter((shift) =>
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
    const canonical = new Map();
    const unified = new Map();
    const sequences = new Map();
    const seals = new Map();
    const lifecycle = new Map();
    for (const bundle of bundles || []) {
      for (const state of bundle.states) insert(canonical, state[1], state);
      insert(unified, bundle.event[1], bundle.event);
      insert(sequences, bundle.event[1], bundle.sequence);
      if (bundle.seal) insert(seals, bundle.event[1], bundle.seal);
      if (bundle.lifecycle) insert(lifecycle, bundle.event[1], bundle.lifecycle);
    }
    const header = ["EDGEZM", lifecycle.size ? ([...lifecycle.values()].some(record => record.line.split("|").length === 15) ? 5 : 4) : bundles ? 3 : 2, selection ? "SELECTED" : "FULL", scope.instrument.symbol, scope.instrument.id,
      scope.ticker, selection ? (scope.mode === "latest" ? "current" : scope.mode) : lifecycle.size && scope.mode === "checkpoint" ? "checkpoint" : "latest", scope.checkpoint, timestamp(scope.asOf), timestamp(now.toISOString()),
      zones.length, [...limitations].sort().join(",") || null, uniquePivots.size, bundles ? unified.size : uniqueMss.size,
      selection, investigation?.focus || record?.id, investigation?.origin,
      bundles ? bundles.at(-1)?.event[1] : shifts.at(-1)?.id,
      ...(bundles ? [canonical.size, sequences.size, seals.size, uniqueMss.size] : []),
      ...(lifecycle.size ? [lifecycle.size, investigation?.invalidationFocus] : [])].map(token).join("|");
    const sequenceLine = sequence ? ["S", investigation.focus, sequence.length, ...sequence].map(token).join("|") : null;
    const lines = [header, ...zones.map(({ line }) => line)];
    for (const group of [uniquePivots, uniqueMss, canonical, unified, sequences, seals, lifecycle]) {
      lines.push(...Array.from(group.values(), ({ line }) => line));
    }
    if (sequenceLine) lines.push(sequenceLine);
    const text = lines.join("\n");
    if (bundles) validateLifecycle(text, scope.instrument.symbol);
    return {
      text, count: zones.length, pivotCount: uniquePivots.size, mssCount: bundles ? unified.size : uniqueMss.size,
      unavailable: (investigation?.unavailable ?? (record ? 0 : scope.omitted || 0)) + unavailableMss + partialMss,
    };
  }

  let latestCopy = 0;
  let previousWrite = Promise.resolve();
  let cancelPreparation = () => {};
  let visibleFeedback = null;
  let fadeTimer = null;
  let clearTimer = null;

  function writeClipboard(createPayload, isCurrent = () => true) {
    const request = ++latestCopy;
    cancelPreparation();
    const clipboard = root.navigator?.clipboard;
    if (!root.isSecureContext || !clipboard) return Promise.reject(new Error("Clipboard access requires a secure browser context."));

    // Prepare asynchronously, but release data to the clipboard in click order.
    // A superseded preparation cannot write after a newer action succeeds.
    const prior = previousWrite;
    const payload = Promise.resolve().then(createPayload);
    let released = false;
    const cancelled = new Promise((_, reject) => {
      cancelPreparation = () => {
        if (!released) reject(new Error("Copy superseded."));
      };
    });
    const prepared = Promise.all([payload, prior]).then(([result]) => {
      if (request !== latestCopy || !isCurrent()) throw new Error("Copy superseded.");
      released = true;
      return result;
    });
    const ready = Promise.race([prepared, cancelled]);
    let operation;
    if (clipboard.write && root.ClipboardItem) {
      // Invoke write during the click itself for WebKit transient activation.
      // The deferred blob waits for the previous write to settle.
      const text = ready.then(result => new Blob([result.text], { type: "text/plain" }));
      // A browser may refuse a write without consuming its promised data.
      text.catch(() => {});
      try {
        operation = clipboard.write([new root.ClipboardItem({ "text/plain": text })]).then(() => ready);
      } catch (error) {
        text.catch(() => {});
        operation = Promise.reject(error);
      }
    } else if (clipboard.writeText) {
      operation = ready.then(async result => {
        await clipboard.writeText(result.text);
        return result;
      });
    } else {
      ready.catch(() => {});
      operation = Promise.reject(new Error("Clipboard writing is unavailable in this browser."));
    }
    // A cancelled intermediate preparation cannot release a later write
    // ahead of an older, already-started clipboard write.
    previousWrite = Promise.allSettled([prior, operation]).then(() => {});
    return operation;
  }

  function presentCopyFeedback(status, message) {
    root.clearTimeout(fadeTimer);
    root.clearTimeout(clearTimer);
    if (visibleFeedback && visibleFeedback !== status) {
      visibleFeedback.textContent = "";
      visibleFeedback.classList.remove("copy-feedback-fading");
    }
    visibleFeedback = status;
    status.classList.add("copy-feedback");
    status.classList.remove("copy-feedback-fading");
    status.textContent = message;
    fadeTimer = root.setTimeout(() => {
      status.classList.add("copy-feedback-fading");
      clearTimer = root.setTimeout(() => {
        if (visibleFeedback === status) {
          status.textContent = "";
          status.classList.remove("copy-feedback-fading");
          visibleFeedback = null;
        }
      }, 200);
    }, 3000);
  }

  async function copyWithFeedback(button, status, createPayload, isCurrent = () => true) {
    const operation = writeClipboard(createPayload, isCurrent);
    const request = latestCopy;
    try {
      const result = await operation;
      if (request !== latestCopy || !isCurrent()) return;
      const shifts = result.mssCount ? ` · ${result.mssCount} MSS` : "";
      presentCopyFeedback(status, `Copied ${result.count} ${result.count === 1 ? "zone" : "zones"}${shifts}.`);
    } catch (error) {
      if (request !== latestCopy || !isCurrent()) return;
      presentCopyFeedback(status, error.name === "NotAllowedError"
        ? "Clipboard access was denied. Check browser permissions and try again."
        : `Copy failed. ${error.message || "Check clipboard access and retry."}`);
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

  function unifiedLines(event, sequence, references, provenance, sealed = null) {
    const key = (state) => state?.native_key || (state?.version_id && `v:${state.version_id}`);
    const id = `mss:${event.mss_id}`;
    const [trigger, previous, broken, confirmation, comparison] = references;
    const states = sequence.map((state) => ["C", key(state), state.sequence, state.type, timestamp(state.occurred_at),
      decimal(state.lower), decimal(state.midpoint), decimal(state.upper), decimal(state.tick),
      state.evidence_id, state.version_id, state.publication_no, state.trigger_origin]);
    return {
      states,
      event: ["U", id, event.direction === "BUY" ? "bullish" : "bearish", timestamp(event.occurred_at),
        key(trigger), key(previous), key(broken), event.broken_pivot.classification, key(confirmation), key(comparison),
        provenance.basis, event.coverage, provenance.detector_version],
      sequence: ["Q", id, states.length, ...states.map((state) => state[1])],
      sealed,
      seal: sealed && ["E", id, sealed.id, sealed.lifecycle, timestamp(sealed.proof.seal_recorded_at)],
      lifecycle: lifecycleLine(event, sequence),
    };
  }

  async function unifiedBundle(event, readout, get, seals) {
    const { symbol, canonical_instrument_id: id } = readout;
    if (!event.mss_id || !id || event.symbol !== symbol || event.canonical_instrument_id !== id
      || { BUY: "BULLISH_MSS", SELL: "BEARISH_MSS" }[event.direction] !== event.event_type) {
      throw new Error("The exact MSS does not match the selected instrument or direction.");
    }
    const provenance = event.provenance;
    if (provenance?.basis === "chronological_projection" && !provenance.sealed_proof
      && event.coverage === "available_canonical_prefix") {
      const references = [event.trigger, event.preceding_migration, event.broken_pivot, event.confirmation, event.comparison_pivot];
      for (const ref of references) {
        const exact = event.supporting_sequence.find((state) => state.native_key === ref.native_key);
        if (!exact || ["occurred_at", "midpoint", "version_id"].some((field) => exact[field] !== ref[field])) {
          throw new Error("The canonical MSS sequence could not be matched to its references.");
        }
      }
      return { bundle: unifiedLines(event, event.supporting_sequence, references, provenance) };
    }
    const proof = provenance?.sealed_proof;
    if (provenance?.basis !== "sealed_proof" || !proof?.checkpoint || !proof.mss_id) {
      throw new Error("The selected MSS has no supported canonical evidence.");
    }
    if (!seals.has(proof.checkpoint)) seals.set(proof.checkpoint, loadSealed(symbol, proof.checkpoint, get));
    const pinned = await seals.get(proof.checkpoint);
    if (pinned.instrument.id !== id) throw new Error("The MSS belongs to another instrument.");
    const scope = readScope(pinned.detail, { ...pinned, ticker: tickerIdentity(symbol, pinned.detail) });
    const investigation = mssInvestigation(scope, `mss:${proof.mss_id}`);
    const [sealed] = investigation.mss;
    if (!investigation.origin || investigation.unavailable || sealed.checkpoint !== proof.checkpoint
      || sealed.direction !== (event.direction === "BUY" ? "bullish" : "bearish")
      || sealed.occurred !== timestamp(event.occurred_at)
      || compareDecimal(sealed.midpoint, decimal(event.trigger.midpoint)) !== 0
      || compareDecimal(sealed.brokenPrice, decimal(event.broken_pivot.midpoint)) !== 0
      || sealed.brokenType !== event.broken_pivot.classification) {
      throw new Error("The complete immutable MSS sequence is unavailable at its original checkpoint.");
    }
    const states = new Map(pinned.history.states.map((state) => [`m:${state.evidence_id}`, state]));
    const sequence = investigation.sequence.map((key) => {
      const state = states.get(key);
      return { ...state, type: state.event_type, occurred_at: state.observed_at,
        tick: state.trigger_price_tick, trigger_origin: state.canonical_evidence_ref };
    });
    const forVersion = (version) => sequence.find((state) => state.version_id === version);
    const pivot = qualifiedPivots(pinned.intelligence).get(states.get(sealed.brokenZone)?.event_key);
    const comparison = sequence.find((state) => state.event_key === pivot?.comparison_event_key);
    const references = [forVersion(sealed.triggerVersion), forVersion(sealed.proof.previous_migration_version_id),
      forVersion(sealed.brokenVersion), forVersion(sealed.confirmationVersion), comparison];
    if (references.some((reference) => !reference)) throw new Error("A sealed MSS reference is missing from its immutable sequence.");
    const bundle = unifiedLines(event, sequence, references, {
      ...provenance, detector_version: sealed.proof.detector_version,
    }, sealed);
    return { bundle, scope, items: investigation.items };
  }

  async function readUnified(symbol, scope, get, selectedId = null) {
    const suffix = scope.mode === "checkpoint" && scope.checkpoint ? `?${new URLSearchParams({checkpoint: scope.checkpoint})}` : "";
    const readout = await get(`/api/mss-intelligence/${encodeURIComponent(symbol)}${suffix}`);
    if (readout.symbol !== symbol || !Array.isArray(readout.mss_history)
      || (scope.instrument.id && scope.instrument.id !== readout.canonical_instrument_id)) {
      throw new Error("Unified evidence could not be matched to this instrument.");
    }
    const entries = selectedId
      ? readout.mss_history.filter((event) => `mss:${event.mss_id}` === selectedId) : readout.mss_history;
    if (selectedId && entries.length !== 1) throw new Error("The exact selected MSS is unavailable.");
    if (new Set(entries.map((event) => event.mss_id)).size !== entries.length) {
      throw new Error("The MSS inventory contains duplicate identities.");
    }
    const seals = new Map();
    const bundles = await Promise.all(entries.map((event) => unifiedBundle(event, readout, get, seals)));
    return { bundles, readout };
  }

  async function loadUnifiedSelected(symbol, event, get, currentScope) {
    const selected = event;
    event = event.originalBreak || event;
    const { bundles: [entry], readout } = await readUnified(symbol, currentScope, get, event.canonical_event_id);
    if (selected.isInvalidation) {
      const exactInvalidation = readout.invalidation_events?.find(item => `mss-invalidation:${item.event_id}` === selected.canonical_event_id);
      if (!exactInvalidation || ["native_key", "version_id", "midpoint", "occurred_at"].some(field =>
          selected.trigger?.[field] !== exactInvalidation.trigger[field])) {
        throw new Error("The selected invalidation changed. Reopen the evidence and retry.");
      }
    }
    const exact = readout.mss_history.find((item) => `mss:${item.mss_id}` === event.canonical_event_id);
    if (event.trigger && [event.trigger, event.broken_pivot].some((ref, index) => {
      const latest = index ? exact.broken_pivot : exact.trigger;
      return ["native_key", "version_id", "midpoint", "occurred_at"].some((field) => ref?.[field] !== latest?.[field]);
    })) {
      throw new Error("The selected MSS evidence changed. Reopen the event and retry.");
    }
    const anchorIdentity = anchor => anchor && [anchor.native_key,anchor.version_id,anchor.midpoint,anchor.classification,
      anchor.confirmation?.native_key,anchor.confirmation?.version_id,anchor.confirmation?.occurred_at];
    if (hasOriginatingPivot(event) && JSON.stringify(anchorIdentity(event.invalidation_pivot)) !== JSON.stringify(anchorIdentity(exact.invalidation_pivot))) {
      throw new Error("The originating invalidation reference changed. Reopen the event and retry.");
    }
    const scope = { ...(entry.scope || currentScope), instrument: { symbol, id: readout.canonical_instrument_id } };
    const keys = new Set(entry.bundle.sequence.slice(3));
    const items = entry.items || scope.zones.filter(({ row }) => keys.has(row.canonical_event_id));
    const limitations = items.length < keys.size ? ["mss_sequence_zone_projection_incomplete"] : [];
    return serialize(scope, { bundles: [entry.bundle], investigation: {
      selection: "MSS", focus: event.canonical_event_id, items, limitations,
      invalidationFocus: selected.isInvalidation ? selected.canonical_event_id : null,
    } });
  }

  async function loadUnifiedFull(symbol, get, scope) {
    const { bundles, readout } = await readUnified(symbol, scope, get);
    if (!bundles.length) return serialize(scope);
    if ((scope.checkpoint && readout.source_checkpoint && scope.checkpoint !== readout.source_checkpoint)
      || (scope.asOf && readout.mss_history.some((event) => event.supporting_sequence?.some((state) =>
        state.native_recorded_at && occurrenceKey(timestamp(state.native_recorded_at)) > occurrenceKey(timestamp(scope.asOf)))))) {
      throw new Error("The evidence changed while preparing the mapping. Retry Copy Mapping.");
    }
    const limitations = new Set(scope.limitations);
    if (readout.coverage?.status === "reconciliation_required") limitations.add("unified_mss_reconciliation_required");
    if (readout.unresolved?.length) limitations.add(`unified_mss_unresolved=${readout.unresolved.length}`);
    return serialize({ ...scope, limitations, instrument: { symbol, id: readout.canonical_instrument_id } },
      { bundles: bundles.map(({ bundle }) => bundle) });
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
    let replayCheckpoint = null;
    copy.onclick = () => copyWithFeedback(copy, status, async () => {
      const snapshot = replayCheckpoint
        ? (() => loadSealed(symbol, replayCheckpoint, get).then(sealed => readScope(sealed.detail, {...sealed, ticker: tickerIdentity(symbol, sealed.detail)})))()
        : loadLatest(symbol, get);
      const resolvedSnapshot = await snapshot;
      if (!isCurrent()) throw new Error("The selected symbol changed. Nothing was copied.");
      const payload = await loadUnifiedFull(symbol, get, resolvedSnapshot);
      if (!isCurrent()) throw new Error("The selected symbol changed. Nothing was copied.");
      return payload;
    }, isCurrent);
    return {
      element: container,
      setContext(detail, replay, checkpoint = null) {
        replayCheckpoint = replay ? checkpoint || detail.evidence_snapshot?.verified_checkpoint || null : null;
        const ticker = tickerIdentity(symbol, detail);
        if (ticker) tradingView.href = tradingViewUrl(ticker);
        else tradingView.removeAttribute("href");
        tradingView.setAttribute("aria-disabled", String(!ticker));
        tradingView.textContent = ticker ? "TradingView ↗" : "TradingView unavailable";
        tradingView.title = ticker ? `Open ${ticker} on TradingView` : "TradingView ticker unavailable: no unique qualified source";
        copy.title = replay ? "Copy mapping at the selected sealed checkpoint" : "Copy the complete latest mapping";
        copy.setAttribute("aria-label", replay ? "Copy Mapping (selected checkpoint)" : "Copy Mapping");
      },
    };
  }

  const api = { tickerIdentity, tradingViewUrl, timestamp, nearMissEvidence, readScope, latestSnapshot, selectedZone, serialize,
    loadLatest, loadSelectedMss, loadUnifiedFull, loadUnifiedSelected, validateUnified, validateLifecycle, mssInvestigation, writeClipboard, copyWithFeedback, controls };
  root.edgeZoneMapping = api;
  if (typeof module === "object" && module.exports) module.exports = api;
})(globalThis);
