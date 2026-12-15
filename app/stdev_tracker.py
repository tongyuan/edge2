"""Scope observation receipts and project the operator's STDEV tracker."""
from collections import defaultdict
from decimal import Decimal
from fractions import Fraction

from psycopg2.extras import RealDictCursor

from app.db import transaction
from app.stdev_evidence import TIMEFRAMES, _half_quantum, zone_for


def _bounds(price, eqm, sd, supplied):
    # Same half-unit transport intervals as STDEV-2B, with exact rational
    # comparisons at tracker boundaries.
    eqm_error, sd_error, z_error = (Fraction(_half_quantum(value)) for value in (eqm, sd, supplied))
    numerator = Fraction(price) - Fraction(eqm)
    sd, z = Fraction(sd), Fraction(supplied)
    low, high = z - z_error, z + z_error
    denominators = (sd - sd_error, sd + sd_error)
    if denominators[0] > 0:
        limits = [(numerator + variation) / denominator
                  for denominator in denominators for variation in (-eqm_error, eqm_error)]
        low, high = max(low, min(limits)), min(high, max(limits))
    return low, high, numerator == z * sd


def _timeframe(entries, timeframe, route, price):
    supplied = [(receipt, receipt["timeframes"][timeframe]) for receipt in entries
                if receipt["timeframes"][timeframe]["status"] != "NOT_SUPPLIED"]
    if not supplied:
        return {"status": "NOT_SUPPLIED", "depth": 0}
    receipt, original = next((item for item in supplied if item[1]["status"] in {"VALID", "UNAVAILABLE"}),
                             supplied[-1])
    result = {key: original[key] for key in ("status", "reason", "supplied_z", "calculated_z", "supplied_zone",
              "validated_zone", "reference_close_ms", "eqm", "sd") if key in original}
    result.update(methodology=receipt["methodology"], evidence_version=receipt["evidence_version"],
                  reference_policy=receipt["reference_policy"], first_known_at=receipt["first_known_at"].isoformat(),
                  depth=0)
    if any(row["status"] == "CONFLICTING" for _, row in supplied):
        return dict(result, status="CONFLICTING", reason="unresolved_timeframe_conflict")
    if result["status"] != "VALID":
        return result

    declared = Decimal(result["supplied_z"])
    low, high, exact_ratio = _bounds(price, Decimal(result["eqm"]), Decimal(result["sd"]), declared)
    # A producer value exactly on the boundary qualifies when its unrounded
    # decimal ratio and declared classification agree. Other cases use the
    # feasible interval and may leave only the deeper threshold unresolved.
    direction = 1 if route == "STR" else -1
    bottom, top = (low, high) if direction == 1 else (-high, -low)
    exact = exact_ratio and zone_for(declared) == result["supplied_zone"]
    depth = max((n for n in range(1, 5) if bottom >= n or exact and Fraction(declared) * direction == n), default=0)
    unresolved = [n for n in range(1, 5) if depth < n and bottom < n <= top]
    return dict(result, depth=depth, ambiguous_depths=unresolved)


def summarize(rows):
    tags = [row["timeframes"] for row in rows]
    def usable(tag):
        return tag["status"] == "VALID" and 1 not in tag["ambiguous_depths"]

    daily = sum(usable(tag["D"]) for tag in tags)
    weekly = sum(usable(tag["W"]) for tag in tags)
    both = sum(usable(tag["D"]) and usable(tag["W"]) for tag in tags)
    counts = {route: sum(row["route"] == route and row["qualifies"] for row in rows) for route in ("BTD", "STR")}
    qualifying = [tag for row, tag in zip(rows, tags, strict=True) if row["qualifies"]]
    return {
        "count": sum(counts.values()) if daily or weekly else None,
        "routes": counts,
        "qualifying_timeframes": {
            "daily": sum(tag["D"]["depth"] > 0 for tag in qualifying),
            "weekly": sum(tag["W"]["depth"] > 0 for tag in qualifying),
            "both": sum(tag["D"]["depth"] > 0 and tag["W"]["depth"] > 0 for tag in qualifying),
        },
        "coverage": {
            "observations": len(tags), "daily": daily, "weekly": weekly, "both": both,
            "not_supplied": sum(all(slot["status"] == "NOT_SUPPLIED" for slot in tag.values()) for tag in tags),
            "partial": daily + weekly - 2 * both,
            **{status.lower(): sum(any(slot["status"] == status for slot in tag.values()) for tag in tags)
               for status in ("INVALID", "UNAVAILABLE", "CONFLICTING")},
            "ambiguous": sum(any(slot.get("ambiguous_depths") for slot in tag.values()) for tag in tags),
        },
    }


def resolve_timeframes(receipts, route, price):
    return {tf: _timeframe(receipts, tf, route, Decimal(price)) for tf in TIMEFRAMES}


class StdevTracker:
    def __init__(self, database_url):
        self.database_url = database_url

    def _receipts(self, event_ids, *, checkpoint, cutoff, cursor=None):
        if not event_ids:
            return {}
        if cursor is None:
            with transaction(self.database_url) as connection, connection.cursor(cursor_factory=RealDictCursor) as own_cursor:
                return self._receipts(event_ids, checkpoint=checkpoint, cutoff=cutoff, cursor=own_cursor)
        if checkpoint:
            scope = "JOIN cel_publication p USING (capture_id) WHERE p.epoch_id=%s AND p.publication_no<=%s"
            params = (checkpoint.epoch_id, checkpoint.publication_no)
        else:
            scope = "WHERE r.first_known_at<=%s"
            params = (cutoff,)
        cursor.execute(f"""
            SELECT r.event_id, r.methodology, r.evidence_version, r.reference_policy, r.first_known_at, r.timeframes
            FROM stdev_observation_receipt r {scope} AND r.event_id=ANY(%s)
            ORDER BY r.id
        """, (*params, event_ids))
        receipts = defaultdict(list)
        for row in cursor.fetchall():
            receipts[row["event_id"]].append(row)
        return receipts

    def project(self, observations, *, checkpoint=None, cutoff=None, groups=(), cursor=None):
        by_id = {}
        for observation in observations:
            route = observation["route"]
            if (route, observation["observation_type"].lower()) not in {("BTD", "reclaim"), ("STR", "rejection")}:
                continue
            by_id[observation.get("source_event_id") or observation["canonical_event_id"]] = observation
        scope = {"checkpoint": checkpoint, "cutoff": cutoff}
        if cursor is not None:
            scope["cursor"] = cursor
        receipts = self._receipts(list(by_id), **scope)

        membership = defaultdict(list)
        for group in groups:
            for symbol in set(group["members"]):
                membership[symbol].append(str(group["id"]))
        rows = []
        for event_id, observation in by_id.items():
            price, route = observation["price"], observation["route"]
            tags = resolve_timeframes(receipts.get(event_id, ()), route, price)
            rows.append({
                "event_id": f"stdev:{event_id}", "observation_id": event_id,
                "category": "STDEV", "symbol": observation["symbol"], "route": route,
                "observation_type": observation["observation_type"], "price": str(price),
                "occurred_at": observation["effective_at"], "timeframes": tags,
                "qualifies": any(tag["depth"] for tag in tags.values()),
                "group_ids": membership[observation["symbol"]],
            })
        rows.sort(key=lambda row: (row["occurred_at"], row["observation_id"]), reverse=True)
        by_symbol, by_group = defaultdict(list), defaultdict(list)
        for row in rows:
            by_symbol[row["symbol"]].append(row)
            for group_id in row["group_ids"]:
                by_group[group_id].append(row)
        return {
            **summarize(rows),
            "scope": "sealed" if checkpoint else "native",
            "checkpoint": checkpoint.token if checkpoint else None,
            "as_known_at": cutoff.isoformat() if cutoff else None,
            "knowledge_times": sorted({receipt["first_known_at"].isoformat()
                                       for receipts_for_event in receipts.values() for receipt in receipts_for_event}),
            "groups": {str(group["id"]): summarize(by_group[str(group["id"])]) for group in groups},
            "symbols": {symbol: summarize(by_symbol[symbol]) for symbol in set(membership) | by_symbol.keys()},
            "records": [row for row in rows if row["qualifies"]],
        }
