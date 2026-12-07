"""Diagnosis: where the shipment is vs where it should be, using config/rules.json. Plain code, no LLM.

Output separates what we OBSERVED (facts, each pointing at an event), what we INFER (flags, each
pointing at a rule and its evidence) and what we DON'T KNOW (unknowns). The agent may only speak
from this object.
"""
import json
import os
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from xagent import milestones as M
from xagent.clock import hours_between, now_utc, parse_iso, to_iso

RULES_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "rules.json")

# Most severe first; the first flag present is the bottleneck.
FLAG_SEVERITY = [
    "CONFLICTING_DATA",
    "DELIVERY_DISPUTED",
    "US_CUSTOMS_HOLD",
    "EXPORT_CUSTOMS_STUCK",
    "MISSED_CONNECTION",
    "CARRIER_VISIBILITY_GAP",
    "STAGE_OVERDUE",
]
ETA_BLOCKING_FLAGS = set(FLAG_SEVERITY)
CUSTODY = (M.HANDED_TO_CARRIER, M.IN_TRANSIT, M.OUT_FOR_DELIVERY)


def load_rules():
    with open(RULES_PATH) as handle:
        return json.load(handle)


def flag(code, owner, reason, action, action_by, evidence, rule, inferred=False, **extra):
    return dict(code=code, owner=owner, reason=reason, action=action, action_by=action_by,
                evidence=evidence, rule=rule, inferred=inferred, **extra)


def next_milestone_owner(stage, rules):
    next_milestone = rules["stage_hours"].get(stage, {}).get("next")
    return M.MILESTONE_OWNER.get(next_milestone) if next_milestone else None


def partner_unreachable(refresh, partner):
    check = refresh.get(partner) if partner else None
    return bool(check and check["status"] == "failed")


def duty_payer(booking):
    """Section 321 de minimis is suspended, so every parcel owes duty. Incoterm decides who pays."""
    return "seller" if booking["incoterm"] == "DDP" else "consumer"


def detect_flags(booking, timeline, rules, refresh, now):
    position = timeline["position"]
    stage = position["milestone"]
    since = parse_iso(position["time"])
    hours_in_stage = hours_between(since, now)
    stage_rule = rules["stage_hours"].get(stage)
    flags = []

    for conflict in timeline["conflicts"]:
        flags.append(flag("CONFLICTING_DATA", "xindus_ops", conflict["description"],
                          "reconcile broker and carrier records before telling anyone a status", "xindus_ops",
                          conflict["event_refs"], "timeline.conflicts", conflict_code=conflict["code"]))

    if stage == M.DELIVERED and timeline["disputes"]:
        dispute = timeline["disputes"][-1]
        flags.append(flag("DELIVERY_DISPUTED", "carrier",
                          "carrier marked it delivered but the consumer reports it never arrived",
                          "open a carrier trace and request proof of delivery (photo/GPS)", "carrier",
                          [position["ref"], dispute["ref"]], "delivered_and_disputed"))

    if stage == M.IMPORT_HOLD:
        reason_code = position["detail"].get("reason", "UNKNOWN")
        reason_rule = rules["import_hold_reasons"].get(reason_code, {
            "agency": position["detail"].get("agency", "CBP"), "plain": "US customs placed a hold",
            "action_by": "broker", "action": "get the hold reason from the broker"})
        action_by = duty_payer(booking) if reason_rule["action_by"] == "duty_payer" else reason_rule["action_by"]
        flags.append(flag("US_CUSTOMS_HOLD", "broker", reason_rule["plain"], reason_rule["action"], action_by,
                          [position["ref"]], "import_hold_reasons.%s" % reason_code, hold_reason=reason_code,
                          agency=reason_rule["agency"], duty_usd=position["detail"].get("duty_usd"),
                          typical_release_hours=stage_rule["typical"]))

    if stage == M.EXPORT_FILED and stage_rule and hours_in_stage > stage_rule["max"]:
        query = position["detail"].get("query_reason")
        query_rule = rules["export_query_reasons"].get(query) if query else None
        if query_rule:
            flags.append(flag("EXPORT_CUSTOMS_STUCK", "broker", query_rule["plain"], query_rule["action"],
                              query_rule["action_by"], [position["ref"]], "stage_hours.EXPORT_FILED.max",
                              hours_in_stage=round(hours_in_stage)))
        else:
            flags.append(flag("EXPORT_CUSTOMS_STUCK", "broker",
                              "Indian export clearance is taking longer than %d hours with no query reported" % stage_rule["max"],
                              "escalate with the broker for the shipping bill status", "broker",
                              [position["ref"]], "stage_hours.EXPORT_FILED.max", hours_in_stage=round(hours_in_stage)))

    if timeline["open_offload"]:
        offload = timeline["open_offload"]
        flags.append(flag("MISSED_CONNECTION", "airline",
                          "the bag was taken off connecting flight %s at %s" % (offload["detail"].get("flight"), offload["location"]),
                          "confirm the rebooked flight with the airline", "airline", [offload["ref"]],
                          "airline_offload_message"))
    elif stage == M.ARRIVED_TRANSIT:
        connection = booking["legs"][1] if len(booking["legs"]) > 1 else {}
        scheduled = connection.get("scheduled_departure_utc")
        if scheduled and hours_between(parse_iso(scheduled), now) > rules["connection_grace_hours"]:
            flags.append(flag("MISSED_CONNECTION", "airline",
                              "it landed at %s but there is no departure on booked connection %s, which was scheduled to leave %d hours ago"
                              % (position["location"], connection["flight"], hours_between(parse_iso(scheduled), now)),
                              "ask the airline whether the bag flew and on which flight", "airline",
                              [position["ref"]], "connection_grace_hours", inferred=True,
                              scheduled_departure=scheduled))

    last_scan = timeline["last_custody_scan"]
    if stage in CUSTODY and last_scan:
        silent_hours = hours_between(parse_iso(last_scan["time"]), now)
        if silent_hours > rules["carrier_visibility_gap_hours"]:
            flags.append(flag("CARRIER_VISIBILITY_GAP", "carrier",
                              "no carrier scan for %d days since it was %s" % (silent_hours // 24, M.CUSTOMER_LABEL[last_scan["milestone"]]),
                              "open a carrier trace for the last scanned location", "carrier",
                              [last_scan["ref"]], "carrier_visibility_gap_hours",
                              silent_hours=round(silent_hours)))

    # A failed partner check is a freshness fact, not evidence about the parcel. It only matters
    # when the stage is also overdue: then we are blind exactly where we need to look.
    waiting_on = next_milestone_owner(stage, rules)
    partner_silent = partner_unreachable(refresh, waiting_on)
    specific = {f["code"] for f in flags}
    if stage_rule and hours_in_stage > stage_rule["max"] and not specific & {
            "EXPORT_CUSTOMS_STUCK", "US_CUSTOMS_HOLD", "MISSED_CONNECTION", "CARRIER_VISIBILITY_GAP"}:
        reason = "no %s update after %d hours (expected within %d)" % (
            M.CUSTOMER_LABEL[stage_rule["next"]], hours_in_stage, stage_rule["max"])
        if partner_silent:
            reason += ", and the %s did not respond when we checked" % waiting_on
        flags.append(flag("STAGE_OVERDUE", waiting_on or "xindus_ops", reason,
                          "chase the %s for the next update" % (waiting_on or "partner"), waiting_on or "xindus_ops",
                          [position["ref"]], "stage_hours.%s.max" % stage, hours_in_stage=round(hours_in_stage),
                          partner_unreachable=partner_silent))

    flags.sort(key=lambda f: FLAG_SEVERITY.index(f["code"]))
    return flags


def remaining_stages(stage, rules):
    """Stages still to pass through after the current one, following the actual route."""
    path = rules["remaining_path"]
    after_flight = path[path.index(M.DEPARTED_ORIGIN) + 1:]
    if stage == M.ARRIVED_TRANSIT:
        return [M.DEPARTED_TRANSIT] + after_flight   # the connecting flight is still ahead
    if stage == M.DEPARTED_TRANSIT:
        return after_flight
    return path[path.index(stage) + 1:] if stage in path else []


def estimate_delivery(stage, since, flags, rules, now, consumer_tz):
    """ETA only when nothing is blocking. Otherwise say why it is unavailable."""
    if stage == M.DELIVERED:
        return None, None
    blocking = [f for f in flags if f["code"] in ETA_BLOCKING_FLAGS]
    if blocking:
        return None, "unavailable until the %s is resolved" % blocking[0]["code"].replace("_", " ").lower()
    remaining = remaining_stages(stage, rules)
    current = rules["stage_hours"][stage]
    rest_typical = sum(rules["stage_hours"][s]["typical"] for s in remaining)
    # If the current stage already ran past its typical time (but not its max), assume it ends now.
    earliest = max(now, since + timedelta(hours=current["typical"])) + timedelta(hours=rest_typical)
    remaining_hours = (earliest - now).total_seconds() / 3600
    window = max(rules["eta_window_min_hours"], remaining_hours * rules["eta_window_pct"] / 100)
    latest = earliest + timedelta(hours=window)
    zone = ZoneInfo(consumer_tz)
    return {"earliest_date": earliest.astimezone(zone).date().isoformat(),
            "latest_date": latest.astimezone(zone).date().isoformat(),
            "basis": "typical stage durations in rules %s" % rules["rule_version"]}, None


def promise_status(booking, stage, position, eta, flags, now):
    promised = date.fromisoformat(booking["promised_date"])
    today = now.astimezone(ZoneInfo(booking["consumer_tz"])).date()
    if stage == M.DELIVERED:
        delivered_on = parse_iso(position["time"]).astimezone(ZoneInfo(booking["consumer_tz"])).date()
        return {"status": "delivered_on_time" if delivered_on <= promised else "delivered_late",
                "promised_date": promised.isoformat(), "days_late": max(0, (delivered_on - promised).days)}
    if today > promised:
        return {"status": "late", "promised_date": promised.isoformat(), "days_late": (today - promised).days}
    if eta is None:
        status = "at_risk" if flags else "unknown"
        return {"status": status, "promised_date": promised.isoformat(), "slack_days": (promised - today).days}
    latest = date.fromisoformat(eta["latest_date"])
    return {"status": "at_risk" if latest > promised else "on_track", "promised_date": promised.isoformat(),
            "slack_days": (promised - latest).days}


def unknowns_for(flags, timeline):
    unknowns = []
    for f in flags:
        if f["code"] == "CARRIER_VISIBILITY_GAP":
            unknowns.append("where the parcel has been since the carrier's last scan")
        elif f["code"] == "MISSED_CONNECTION":
            unknowns.append("which flight it has been rebooked on" if not f["inferred"]
                            else "whether the bag made its connecting flight")
        elif f["code"] == "US_CUSTOMS_HOLD":
            unknowns.append("exactly when customs will release it once the hold is resolved")
        elif f["code"] == "EXPORT_CUSTOMS_STUCK":
            unknowns.append("when Indian customs will grant export clearance")
        elif f["code"] == "DELIVERY_DISPUTED":
            unknowns.append("where the carrier actually left the parcel")
        elif f["code"] == "CONFLICTING_DATA":
            unknowns.append("which partner record is correct")
        elif f["code"] == "STAGE_OVERDUE":
            unknowns.append("why the next update is late")
    return unknowns


def assess_confidence(flags, timeline, refresh, rules):
    reasons = []
    level = "high"
    if any(f["code"] in ("CONFLICTING_DATA", "DELIVERY_DISPUTED") for f in flags):
        level, reasons = "low", reasons + ["partners or the consumer contradict each other"]
    if timeline["position_from_backup_only"]:
        reasons.append("current position comes only from the public tracker")
        level = "low" if level == "low" else "medium"
    if any(f["inferred"] for f in flags):
        reasons.append("a flag is inferred from schedules, not reported by the partner")
        level = "low" if level == "low" else "medium"
    # A failed live check only matters when something is wrong AND we could not reach the partner
    # holding the parcel (or reporting its next step). For a healthy shipment it is just freshness.
    stage = timeline["position"]["milestone"]
    holders = {M.MILESTONE_OWNER.get(stage), next_milestone_owner(stage, rules)}
    unreachable = sorted(p for p in holders if p and refresh.get(p, {}).get("status") in ("failed", "fallback_public"))
    if flags and unreachable:
        reasons.append("could not get a live update from the %s holding the parcel" % " / ".join(unreachable))
        level = "low" if level == "low" else "medium"
    return level, reasons


def diagnose(booking, timeline, rules, refresh=None, now=None):
    now = now or now_utc()
    refresh = refresh or {}
    base = {"shipment_id": booking["shipment_id"], "rule_version": rules["rule_version"],
            "computed_at": to_iso(now), "promised_date": booking["promised_date"],
            "consumer_tz": booking["consumer_tz"], "sources_checked": refresh}
    if timeline["position"] is None:
        return dict(base, stage=None, flags=[], facts=[], eta=None, confidence="low",
                    confidence_reasons=["no events for this shipment"], unknowns=["everything after booking"],
                    bottleneck=None, promise={"status": "unknown", "promised_date": booking["promised_date"]})

    position = timeline["position"]
    stage = position["milestone"]
    since = parse_iso(position["time"])
    flags = detect_flags(booking, timeline, rules, refresh, now)
    eta, eta_unavailable = estimate_delivery(stage, since, flags, rules, now, booking["consumer_tz"])
    confidence, confidence_reasons = assess_confidence(flags, timeline, refresh, rules)
    stage_rule = rules["stage_hours"].get(stage, {})
    facts = [{"ref": ev["ref"], "milestone": ev["milestone"], "time": ev["time"], "location": ev["location"],
              "source": ev["source"], "provenance": ev["provenance"], "detail": ev["detail"]}
             for ev in timeline["events"]]
    return dict(
        base,
        stage=stage,
        stage_since=position["time"],
        stage_ref=position["ref"],
        hours_in_stage=round(hours_between(since, now), 1),
        expected_next=stage_rule.get("next"),
        expected_within_hours=stage_rule.get("max"),
        flags=flags,
        bottleneck=({"stage": stage, "owner": flags[0]["owner"], "code": flags[0]["code"],
                     "reason": flags[0]["reason"], "action": flags[0]["action"], "action_by": flags[0]["action_by"]}
                    if flags else None),
        eta=eta,
        eta_unavailable_reason=eta_unavailable,
        promise=promise_status(booking, stage, position, eta, flags, now),
        facts=facts,
        unknowns=unknowns_for(flags, timeline),
        confidence=confidence,
        confidence_reasons=confidence_reasons,
        data_as_of=max(ev["time"] for ev in timeline["events"]),
        ignored_echoes=timeline["echoes"],
    )
