(function initializeSymbolInvestigation(globalObject) {
  "use strict";

  const stateKinds = new Set(["MRZ_ACTIVATED", "MRZ_MIGRATED"]);
  const lifecycleLabels = {
    formed: "Formation", refreshed: "Refresh", replaced: "Replacement", invalidated: "Invalidation",
    reconciliation: "Reconciliation",
  };
  const locations = {
    deep_discount: "Deep Discount", shallow_discount: "Shallow Discount", at_eqm: "Equilibrium",
    shallow_premium: "Shallow Premium", deep_premium: "Deep Premium",
  };
  const developmentLabels = { HH: "Higher high", HL: "Higher low", LH: "Lower high", LL: "Lower low", EH: "Equal high", EL: "Equal low" };
  const typeLabels = {
    MRZ_ACTIVATED: "MRZ Activation", MRZ_MIGRATED: "MRZ Migration", MRZ_NEAR_MISS: "Near Miss",
    BTD_RECLAIM: "BTD Reclaim", STR_REJECTION: "STR Rejection",
    BULLISH_MSS: "Bullish MSS", BEARISH_MSS: "Bearish MSS",
    BULLISH_MSS_INVALIDATED: "Bullish MSS Invalidated", BEARISH_MSS_INVALIDATED: "Bearish MSS Invalidated",
  };
  const human = (value) => String(value || "").replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
  const instant = (value) => value ? Date.parse(value) : -Infinity;
  const exactTime = (value) => globalObject.formatOperatorTimestamp?.(value);
  const label = (item) => item.label || typeLabels[item.event_type] || human(item.event_type);
  const proof = (version, evidence) => version && evidence ? `${evidence}|${version}` : null;

  function pivotProvenance(item) {
    return ({
      verified_inputs: "Verified canonical inputs",
      partial: "Partial canonical evidence",
      unverified: "Canonical MRZ history · original publication unverified",
      native_unsealed: "Canonical MRZ history · original publication unverified",
    })[item.verification] || (item.verification ? human(item.verification) : "Canonical MRZ history");
  }

  function canonicalDecimal(value) {
    if (value == null || !/^-?\d+(?:\.\d+)?$/.test(String(value))) return null;
    return String(value).replace(/^(\-?)0+(?=\d)/, "$1").replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "");
  }

  function relatedState(state, sealed) {
    return sealed && sealed.event_type === state.event_type && sealed.route === state.route
      && instant(sealed.observed_at) === instant(state.observed_at)
      && ["lower", "upper", "midpoint"].every((key) => sealed[key] != null && state[key] != null
        && canonicalDecimal(sealed[key]) !== null && canonicalDecimal(sealed[key]) === canonicalDecimal(state[key]));
  }

  function unifiedMssRows(readout, states, referenceState = () => null) {
    const native = new Map(states.map((state) => [state.event_key, state]));
    const reference = (ref) => ref && (native.get(ref.native_key) || referenceState(ref));
    const supportById = new Map((readout.opportunity_history || []).flatMap((life) =>
      life.supports.map((support) => [support.mss_id, { support, life }])));
    const breaks = readout.mss_history.map((event) => {
      const trigger = reference(event.trigger);
      const broken = reference(event.broken_pivot);
      const previous = reference(event.preceding_migration);
      const entry = supportById.get(event.mss_id);
      const sealed = event.provenance?.sealed_proof;
      const invalidating = reference(event.invalidation?.trigger);
      const invalidationAnchor = reference(event.invalidation_pivot);
      return { ...event, unified: true, canonical_event_id: `mss:${event.mss_id}`, category: "MSS",
        effective_at: event.occurred_at, known_at: sealed?.seal_recorded_at,
        stateKey: trigger?.event_key, brokenStateKey: broken?.event_key, previousStateKey: previous?.event_key,
        invalidatingStateKey: invalidating?.event_key, invalidationStateKey: invalidationAnchor?.event_key,
        invalidation_reference: event.invalidation_pivot ? {type:event.invalidation_pivot.classification, midpoint:event.invalidation_pivot.midpoint, sequence:event.invalidation_pivot.sequence} : null,
        lower_bound: event.trigger.lower ?? trigger?.lower, upper_bound: event.trigger.upper ?? trigger?.upper,
        price: event.trigger.midpoint, migration_midpoint: event.trigger.midpoint,
        broken_reference: { type: event.broken_pivot.classification, midpoint: event.broken_pivot.midpoint },
        support: entry?.support, lifecycle: entry?.life, exportProof: sealed,
        currentLifecycle: Boolean(entry && entry.life.opportunity_id === readout.current_opportunity?.opportunity_id),
      };
    });
    const invalidations = (readout.invalidation_events || []).flatMap(event => {
      const origin = breaks.find(row => row.mss_id === event.mss_id);
      if (!origin) return [];
      const trigger = reference(event.trigger);
      return [{...origin, ...event, canonical_event_id: `mss-invalidation:${event.event_id}`,
        category: "MSS", isInvalidation: true, validity: "INVALIDATED", invalidation: event,
        effective_at: event.occurred_at, known_at: event.provenance?.publication_recorded_at,
        originalTriggerStateKey: origin.stateKey, stateKey: trigger?.event_key,
        price: event.trigger.midpoint, migration_midpoint: event.trigger.midpoint,
        broken_reference: origin.broken_reference, invalidation_reference: origin.invalidation_reference, originalBreak: origin,
      }];
    });
    return [...breaks, ...invalidations];
  }

  function create(detail, history, opportunity, sealedHistory = null, unified = null) {
    const states = history.states || [];
    const byKey = new Map(states.map((state) => [state.event_key, state]));
    const sealedStates = new Map((sealedHistory?.states || []).map((state) => [state.evidence_id, state]));
    const references = new Map();
    const publishedReferences = new Map();
    for (const state of states) {
      const sealed = sealedStates.get(sealedHistory?.native_mrz_references?.[state.event_key]);
      const reference = state.version_id ? state : relatedState(state, sealed) ? sealed : null;
      const key = proof(reference?.version_id, reference?.evidence_id);
      if (key) {
        references.set(key, state);
        if (!state.version_id) publishedReferences.set(state.event_key, {
          evidence_id: reference.evidence_id, version_id: reference.version_id,
          checkpoint: sealedHistory?.evidence_snapshot?.verified_checkpoint, verification: reference.verification,
        });
      }
    }

    const stateForRef = (ref) => ref ? references.get(proof(ref.version_id, ref.evidence_id)) : null;
    const stateForVersion = (version) => version ? [...references.values()].find((state) => {
      if (state.version_id) return state.version_id === version;
      return sealedStates.get(sealedHistory?.native_mrz_references?.[state.event_key])?.version_id === version;
    }) : null;
    const lifecycleRows = new Map((detail.mrz_lifecycles || []).map((row) => [row.canonical_event_id, row]));
    // Retain every available history state even if the opportunity projection has no corresponding zone.
    const mrz = states.map((state, index) => {
      const candidate = lifecycleRows.get(state.event_key);
      const zone = candidate && (!state.version_id || candidate.version_id === state.version_id) ? candidate : null;
      const successorVisible = zone?.ended_effective_at && states[index + 1]?.observed_at
        && instant(zone.ended_effective_at) === instant(states[index + 1].observed_at);
      return { ...zone, ...state, symbol: detail.symbol, published_reference: publishedReferences.get(state.event_key), zoneAvailable: Boolean(zone), canonical_event_id: state.event_key,
        category: state.event_type === "MRZ_ACTIVATED" ? "ACT" : "MRZ",
        effective_at: state.observed_at, known_at: state.first_known_at,
        ended_effective_at: successorVisible ? zone.ended_effective_at : null,
        ended_known_at: successorVisible ? zone.ended_known_at : null,
        lower_bound: state.lower, upper_bound: state.upper, price: state.midpoint, stateKey: state.event_key };
    });
    const mapping = globalObject.edgeZoneMapping || (typeof require === "function" && require("./zone-mapping.js"));
    const near = mapping.nearMissEvidence(detail, history).rows;

    const intelligence = detail.structural_intelligence || {};
    const pivots = new Map();
    for (const pivot of [...(intelligence.pivots || []), intelligence.latest_development].filter(Boolean)) {
      if (!pivot.development_id) continue;
      const confirmed = pivot.maturity === "confirmed";
      const anchor = byKey.get(pivot.pivot_event_key);
      const confirmation = byKey.get(pivot.confirmation_event_key);
      pivots.set(pivot.development_id, { ...pivot, canonical_event_id: pivot.development_id,
        event_type: `STRUCTURAL_${pivot.type}_${pivot.maturity.toUpperCase()}`,
        category: confirmed && Object.hasOwn(developmentLabels, pivot.type) ? pivot.type : "pivot",
        label: `${pivot.type} · ${human(pivot.maturity)}`, effective_at: pivot.event_time,
        known_at: pivot.confirmation_time || pivot.first_known_time, price: pivot.midpoint,
        verification: pivot.verification || intelligence.classification_verification || intelligence.evidence_snapshot?.verification_status || "native_unsealed",
        stateKey: anchor?.event_key, activation_event_key: anchor?.activation_event_key,
        confirmation_at: pivot.confirmation_occurred_at || confirmation?.observed_at, confirmation_ref: pivot.confirmation_version_id || confirmation?.event_key });
    }

    const opportunities = opportunity?.opportunity_history || [];
    const legacyMss = (unified ? [] : opportunity?.mss_history || []).map((event) => {
      const trigger = stateForRef(event.trigger_evidence);
      const triggerVersion = event.trigger_evidence?.version_id;
      const broken = stateForVersion(event.broken_reference?.anchor_version_id);
      const lifecycle = opportunities.find((candidate) => candidate.formation?.mss_id === event.mss_id)
        || (triggerVersion && opportunities.find((candidate) => candidate.direction === event.direction
          && candidate.transitions?.some((transition) => transition.action === "refreshed"
            && transition.checkpoint === event.checkpoint
            && transition.migration_evidence?.version_id === triggerVersion)));
      return { ...event, canonical_event_id: `mss:${event.mss_id}`, category: "MSS",
        effective_at: event.occurred_at, known_at: event.seal_recorded_at,
        stateKey: trigger?.event_key, brokenStateKey: broken?.event_key,
        previousStateKey: stateForVersion(event.previous_migration_version_id)?.event_key,
        lower_bound: trigger?.lower, upper_bound: trigger?.upper, price: event.migration_midpoint,
        route: trigger?.route, opportunity_id: lifecycle?.opportunity_id, opportunity_status: lifecycle?.status,
        verification: "Sealed evidence" };
    });
    const mss = unified ? unifiedMssRows(unified, states, (ref) => stateForRef(ref) || stateForVersion(ref.version_id)) : legacyMss;
    const representedFormations = new Set(mss.map((event) => event.mss_id));
    const transitions = (unified ? [] : opportunities).flatMap((lifecycle) => {
      const changes = (lifecycle.transitions || []).filter((item) => Object.hasOwn(lifecycleLabels, item.action)
        && (item.action !== "formed" || !representedFormations.has(lifecycle.formation?.mss_id)));
      if (lifecycle.status === "replaced" && lifecycle.closure) changes.push({ ...lifecycle.closure, action: "replaced" });
      if (lifecycle.status === "superseded_unresolved" && lifecycle.reconciliation
        && !changes.some((item) => item.action === "reconciliation")) {
        changes.push({ ...lifecycle.reconciliation, action: "reconciliation" });
      }
      return changes.map((change) => {
        const trigger = stateForRef(change.migration_evidence);
        return { ...change, symbol: detail.symbol, canonical_event_id: `opportunity:${lifecycle.opportunity_id}:${change.action}:${change.checkpoint || "retained"}`,
          category: lifecycle.direction, label: `${lifecycle.direction} · ${lifecycleLabels[change.action]}`,
          event_type: `OPPORTUNITY_${change.action.toUpperCase()}`,
          effective_at: change.occurred_at, known_at: change.seal_recorded_at,
          opportunity_id: lifecycle.opportunity_id, opportunity_status: lifecycle.status, superseded_by: lifecycle.superseded_by,
          stateKey: trigger?.event_key, activation_event_key: trigger?.activation_event_key,
          price: change.migration_evidence?.midpoint, verification: "Sealed lifecycle record" };
      });
    });
    const source = [...mrz, ...near, ...pivots.values(), ...mss, ...transitions,
      ...(detail.observations || []).map((item) => ({ ...item, category: "observation" })),
      ...(globalObject.edgeStdevView?.eventRows(detail) || [])];
    const order = (item) => Number(item.publication_no || item.checkpoint?.split(":").at(-1) || 0);
    const unique = new Map(source.filter((item) => item.canonical_event_id).map((item) => [item.canonical_event_id, item]));
    const rows = [...unique.values()].sort((a, b) => instant(b.effective_at || b.known_at) - instant(a.effective_at || a.known_at)
      || order(b) - order(a) || (b.sequence || 0) - (a.sequence || 0) || instant(b.known_at) - instant(a.known_at)
      || a.canonical_event_id.localeCompare(b.canonical_event_id));
    const developmentAliases = new Map((history.structural_developments || []).map(row => [String(row.id), row.development_key]));
    return { rows, mrz, near, mss, current: mrz.at(-1) || null, states, developmentAliases };
  }

  function resolve(model, options = {}) {
    const { event, evidenceId, versionId, kind, development } = options;
    if (development) {
      const identity = model.developmentAliases?.get(String(development)) || development;
      return model.rows.find((row) => row.development_id === identity) || null;
    }
    const exact = model.rows.find((row) => event && row.canonical_event_id === event && (!kind || row.event_type === kind)
        && (!evidenceId || row.evidence_id === evidenceId || row.trigger_evidence?.evidence_id === evidenceId)
        && (!versionId || row.version_id === versionId || row.trigger_evidence?.version_id === versionId));
    if (exact) return exact;
    if (kind?.includes("MSS")) return null;
    if (evidenceId || versionId) {
      const matches = (row) => (!evidenceId || row.evidence_id === evidenceId) && (!versionId || row.version_id === versionId);
      return model.mrz.find(matches) || model.rows.find(matches) || null;
    }
    if (!event) return null;
    const aliases = model.rows.filter((row) => (!kind || row.event_type === kind)
      && [row.source_event_id, row.trigger_event_id, row.formation?.source_event_id, row.episode_key, ...(row.episodeAliases || []), row.mss_id].includes(event));
    return aliases.length === 1 ? aliases[0] : null;
  }

  function filtered(rows, mode) {
    return mode === "all" ? rows : mode === "key" ? rows.filter((row) => !["observation", "STDEV"].includes(row.category))
      : rows.filter((row) => row.category === mode);
  }

  function render(target, selected, { onCurrent, current, unavailable, historical = false, copySelected, mappingZone,
    relatedMss = [], onSelect } = {}) {
    const doc = target.ownerDocument;
    const element = (tag, className, text) => {
      const result = doc.createElement(tag);
      result.className = className;
      if (text != null) result.textContent = text;
      return result;
    };
    const heading = element("div", "investigation-evidence-heading");
    heading.append(element("strong", "", selected ? label(selected) : "No evidence selected"));
    const actions = element("div", "symbol-selected-actions");
    if (current) {
      const reset = element("button", "quiet-button", "Current MRZ");
      reset.type = "button";
      reset.addEventListener("click", onCurrent);
      actions.append(reset);
    }
    if (copySelected) {
      const copy = element("button", "quiet-button", "Copy Selected");
      const feedback = element("small", "symbol-copy-feedback");
      feedback.setAttribute("role", "status");
      copy.type = "button";
      copy.title = selected?.category === "MSS"
        ? "Copy this exact MSS and its supporting MRZ sequence"
        : "Copy this exact zone from the selected evidence scope";
      copy.addEventListener("click", () => globalObject.edgeZoneMapping.copyWithFeedback(copy, feedback, copySelected));
      actions.prepend(copy, feedback);
    }
    heading.append(actions);
    target.replaceChildren(heading);
    delete target.dataset.eventId;
    if (unavailable) target.append(element("p", "investigation-limitation", unavailable));
    if (!selected) return;
    target.dataset.eventId = selected.canonical_event_id;
    const isMrz = stateKinds.has(selected.event_type);
    const isNear = selected.category === "NM";
    const isMss = selected.category === "MSS";
    const isStdev = selected.category === "STDEV";
    const isPivot = Boolean(selected.development_id);
    const isOpportunity = ["BUY", "SELL"].includes(selected.category);
    let prices;
    if (isMss) {
      const broken = selected.broken_reference;
      prices = broken ? [[`Broken ${broken.type} price`, broken.midpoint]] : [];
      if (selected.invalidation_reference) prices.push([`Invalidation ${selected.invalidation_reference.type} price`, selected.invalidation_reference.midpoint]);
      if (selected.unified) prices.push([selected.isInvalidation ? "Invalidating migration midpoint" : "Triggering migration midpoint", selected.migration_midpoint]);
    } else if (isMrz || isNear) {
      prices = [["Upper bound", selected.upper_bound], ["Midpoint", selected.price], ["Lower bound", selected.lower_bound]];
    } else {
      prices = [[isPivot ? "Pivot price" : isOpportunity ? "Referenced migration midpoint" : "Observation price", selected.price]];
    }
    const headline = element("dl", "investigation-facts");
    const field = (list, term, value) => {
      if (value == null || value === "") return;
      const group = element("div", "");
      group.append(element("dt", "", term), element("dd", "", value));
      list.append(group);
    };
    field(headline, "Occurred at (New York)", exactTime(selected.effective_at));
    if (isMss && selected.known_at) field(headline, "Seal recorded at (New York)", exactTime(selected.known_at));
    if (!isMss) field(headline, "Route", selected.route);
    if (isStdev) field(headline, "Observation", human(selected.observation_type));
    if (isPivot) {
      field(headline, "Structural development", developmentLabels[selected.type] || selected.type);
      field(headline, "Confirmation", human(selected.maturity));
      if (selected.maturity === "confirmed") {
        field(headline, "Confirming migration (New York)", exactTime(selected.confirmation_at) || "Unavailable");
        field(headline, "First known in available evidence (New York)", exactTime(selected.known_at) || "Unavailable");
      }
      field(headline, "Evidence provenance", pivotProvenance(selected));
    }
    const location = (selected.ipda_location || selected.structural_location || selected.formation_ipda_location || "").replace(/_core_mrz$/, "");
    field(headline, "IPDA Location", selected.ipda_location_label || locations[location] || human(location));
    if (isNear) {
      const deviation = mappingZone ? mappingZone.deviation : selected.deviation_pct;
      field(headline, "% Deviation", deviation != null && Number.isFinite(Number(deviation))
        ? `${Number(deviation).toFixed(2)}%` : "Unavailable");
      if (!mappingZone) target.append(element("p", "investigation-limitation", historical
        ? "Copy Selected is unavailable for Near Miss in Historical Replay."
        : selected.exportIssue || "The selected candidate could not be matched to the export evidence."));
    }
    const bias = { BUY: "bullish", SELL: "bearish" }[isOpportunity ? selected.category : selected.direction];
    field(headline, "MSS Direction", bias && (isOpportunity || (isMss && selected.opportunity_status))
      ? bias[0].toUpperCase() + bias.slice(1) : null);
    const status = human(selected.opportunity_status);
    field(headline, "Legacy opportunity status", isMss && historical && status ? `${status} at replay boundary` : status);
    if (selected.unified && selected.validity) {
      const origin = selected.originalBreak || selected;
      const inv = selected.invalidation;
      field(headline, "Original MSS occurred", exactTime(origin.occurred_at));
      field(headline, "Triggering migration", origin.trigger.sequence ? `#${origin.trigger.sequence}` : null);
      field(headline, "Broken confirmed pivot", `${origin.broken_pivot.classification} #${origin.broken_pivot.sequence}`);
      field(headline, "Invalidation reference", origin.invalidation_pivot ? `${origin.invalidation_pivot.classification} #${origin.invalidation_pivot.sequence} · ${origin.invalidation_pivot.midpoint}` : origin.lifecycle_version ? "Originating confirmed pivot unavailable" : null);
      field(headline, "Structural validity", selected.validity === "INTACT" ? "Active" : human(selected.validity.toLowerCase()));
      const seconds = selected.lifecycle_duration_seconds;
      field(headline, "Lifecycle duration", seconds == null ? "Unavailable" : `${Math.floor(seconds / 86400)}d ${Math.floor(seconds % 86400 / 3600)}h ${Math.floor(seconds % 3600 / 60)}m`);
      if (inv) field(headline, "Invalidating migration",
        `#${inv.trigger.sequence} · ${inv.trigger.midpoint} · ${exactTime(inv.occurred_at)}`);
      field(headline, "Evidence provenance", human(origin.provenance?.basis));
      field(headline, "Evidence coverage", human(origin.coverage));
    } else if (selected.unified) {
      const { support, lifecycle, trigger, broken_pivot: pivot } = selected;
      field(headline, "Triggering migration", trigger.sequence ? `#${trigger.sequence}` : null);
      field(headline, "Broken confirmed pivot", [pivot.classification, pivot.sequence && `#${pivot.sequence}`].filter(Boolean).join(" "));
      field(headline, "Structural break", support ? (support.structurally_intact ? "Structurally valid" : "Invalidated") : "Validity unavailable");
      field(headline, "Legacy opportunity support", support?.active_lifecycle_eligible ? `Supports historical ${bias} opportunity`
        : selected.currentLifecycle ? `Invalidated historical ${bias} support`
          : lifecycle?.closure?.reason === "opposing_mss" ? "Legacy opportunity replaced" : "No current support from this break");
      if (support?.invalidation) {
        const invalidation = support.invalidation;
        field(headline, "Invalidating migration",
          [invalidation.sequence && `#${invalidation.sequence}`, invalidation.midpoint, exactTime(invalidation.occurred_at)].filter(Boolean).join(" · "));
      }
      if (lifecycle?.closure) field(headline, "Legacy opportunity ended", exactTime(lifecycle.closure.migration.occurred_at));
      if (selected.currentLifecycle) {
        field(headline, "Legacy opportunity since", exactTime(lifecycle.commenced_at));
        field(headline, "Active supporting MSS", String(lifecycle.intact_support_count));
      }
    }
    target.append(headline);
    if (isStdev) target.append(globalObject.edgeStdevView.observationDetails(doc, selected));
    const levels = element("div", "investigation-prices");
    for (const [name, value] of prices) {
      if (value == null || !/^-?\d+(\.\d+)?$/.test(String(value))) continue;
      const card = element("div", "investigation-price");
      card.append(element("span", "", name), element("strong", "", String(value)));
      levels.append(card);
    }
    if (levels.childElementCount) target.append(levels);
    if (relatedMss.length > 1 && onSelect) {
      const list = element("div", "investigation-facts");
      for (const event of relatedMss) {
        const intact = event.validity === "INTACT" || event.support?.structurally_intact ? "Active" : event.validity === "UNRESOLVED" ? "Unresolved" : "Invalidated";
        const choice = element("button", "quiet-button",
          `${label(event)} · ${exactTime(event.effective_at)} · ${intact}`);
        choice.type = "button";
        choice.setAttribute("aria-pressed", String(event === selected));
        choice.addEventListener("click", () => onSelect(event));
        list.append(choice);
      }
      target.append(list);
    }
    if (isMss) return;
    const facts = element("dl", "investigation-facts");
    field(facts, "Transition reason", human(selected.reason));
    if (selected.formation?.episode_key && (selected.formation.observed_at !== selected.effective_at
      || canonicalDecimal(selected.formation.candidate_lower) !== canonicalDecimal(selected.lower_bound)
      || canonicalDecimal(selected.formation.candidate_upper) !== canonicalDecimal(selected.upper_bound)
      || canonicalDecimal(selected.formation.deviation_pct) !== canonicalDecimal(selected.deviation_pct))) {
      const origin = selected.formation;
      field(facts, "Recorded formation bounds", [origin.candidate_lower, origin.candidate_upper].every((v) => v != null)
        ? `${origin.candidate_lower} – ${origin.candidate_upper}` : null);
      field(facts, "Recorded formation midpoint", origin.candidate_midpoint);
      field(facts, "Recorded formation % Deviation", origin.deviation_pct ? `${origin.deviation_pct}%` : null);
    }
    if (facts.childElementCount) target.append(facts);
    if (selected.historicalVersion) {
      target.append(element("p", "investigation-limitation", "This recorded event is outside the active chart projection."));
    }
  }

  const api = { create, unifiedMssRows, resolve, filtered, label, pivotProvenance, render };
  globalObject.edgeSymbolInvestigation = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window === "undefined" ? globalThis : window);
