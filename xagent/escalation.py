"""Confirm a stall with a live cross-check, then escalate to the vendor holding the parcel.

  cross_check   ask the partner that owns the stalled step (and, for carriers, a public tracker)
                whether anything is newer than our last event -> a recorded verification
  escalate      if the stall is confirmed (or the partner is unreachable), email that vendor's support
                desk to open a ticket - one open case per (shipment, vendor, issue), never duplicates
  process_inbox parse vendor replies for their ticket number
  follow_up     daily: close cases when the parcel moves (and queue a customer update), remind vendors
                that never acknowledged, escalate to their escalation contact past the resolution SLA

Every sentence the agent says about this comes from the verification or case records.
"""
import json
import os
import re
from datetime import timedelta

from xagent import compose, ingest, mailer, outbound, partner_api, store
from xagent import milestones as M
from xagent.clock import hours_between, now_utc, parse_iso, to_iso

VENDORS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "vendors.json")

ASKS = {
    "CARRIER_VISIBILITY_GAP": ("Trace request", "Please open a trace from the last scan location and tell us where the parcel is."),
    "STAGE_OVERDUE": ("Status request", "Please confirm the current status; the next milestone is overdue."),
    "EXPORT_CUSTOMS_STUCK": ("Shipping bill status", "Please share the shipping bill status, any open query and the expected clearance time."),
    "MISSED_CONNECTION": ("Rebooking confirmation", "Please confirm whether the bag flew, and the rebooked flight number and arrival time."),
    "DELIVERY_DISPUTED": ("Proof of delivery / trace", "The consumer reports non-receipt. Please share proof of delivery (photo and GPS) and open a trace."),
}


def load_vendors():
    with open(VENDORS_PATH) as handle:
        return json.load(handle)


def vendor_for(booking, diag, vendors):
    """(vendor_type, display name, config, their reference) for the partner owning the top flag, or None."""
    top = diag["flags"][0]
    owner = top["owner"]
    if owner == "carrier":
        config = vendors["carrier"][booking["carrier"]]
        return "carrier", booking["carrier"], config, "%s tracking %s" % (booking["carrier"], booking["carrier_tracking"])
    if owner == "airline":
        evidence = compose.fact_by_ref(diag, top["evidence"][0]) if top["evidence"] else None
        flight = (evidence or {}).get("detail", {}).get("flight") or booking["legs"][-1]["flight"]
        config = vendors["airline"][flight[:2]]
        return "airline", config["name"], config, "MAWB %s, bag %s, flight %s" % (booking["mawb"], booking["bag_id"], flight)
    if owner == "broker":
        config = vendors["broker"]["default"]
        return "broker", config["name"], config, "HAWB %s" % booking["shipment_id"]
    return None


def vendor_config(vendors, vendor_type, vendor_name):
    for key, config in vendors[vendor_type].items():
        if key == vendor_name or config.get("name") == vendor_name:
            return config
    raise KeyError(vendor_name)


def is_eligible(diag, rules):
    top = diag["flags"][0] if diag.get("flags") else None
    if not top or top["code"] not in rules["vendor_escalation"]["eligible_flags"]:
        return False
    # A customs query the seller must answer goes to the seller, not the broker.
    return not (top["code"] == "EXPORT_CUSTOMS_STUCK" and top["action_by"] == "seller")


# ---- cross-check ----------------------------------------------------------------------------

def cross_check(conn, booking, diag, refresh, truth, indexes):
    """What the partner owning the stall (and a public tracker, for carriers) says right now."""
    owner = diag["flags"][0]["owner"]
    checked_at = to_iso(now_utc())
    sources = []
    owner_check = refresh.get(owner)
    if owner_check:
        if owner_check["new_events"]:
            result = "new_events"
        elif owner_check["status"] in ("failed", "fallback_public"):
            result = "unreachable"
        else:
            result = "no_new_events"
        sources.append({"source": owner, "name": owner_display(owner, booking), "result": result,
                        "error": owner_check.get("error")})
    if owner == "carrier":
        last_scan_at = latest_custody_scan(diag)
        public = partner_api.fetch_public_tracker(truth, booking["carrier_tracking"])
        counts = {"new": 0, "duplicate": 0, "corrected": 0, "quarantined": 0}
        for record in public:
            ingest.ingest_record(conn, "public_tracker", "public_tracker", checked_at, record, indexes, counts)
        latest = parse_iso(public[0]["latest_event_time"]) if public else None
        if latest is None:
            result = "no_data"
        elif last_scan_at and latest > parse_iso(last_scan_at):
            result = "newer_scan"
        else:
            result = "same_as_carrier"
        sources.append({"source": "public_tracker", "name": "a public tracking service", "result": result,
                        "latest_event_time": to_iso(latest) if latest else None})
    results = {s["result"] for s in sources}
    if results & {"new_events", "newer_scan"}:
        conclusion = "update_found"
    elif results & {"no_new_events", "same_as_carrier", "no_data"}:
        conclusion = "no_update_confirmed"
    elif results == {"unreachable"}:
        conclusion = "unreachable"
    else:
        conclusion = "not_checked"
    return {"checked_at": checked_at, "owner": owner, "issue": diag["flags"][0]["code"], "sources": sources,
            "conclusion": conclusion, "last_event_at": diag.get("data_as_of")}


def latest_custody_scan(diag):
    scans = [f for f in diag["facts"] if f["milestone"] in (M.HANDED_TO_CARRIER, M.IN_TRANSIT, M.OUT_FOR_DELIVERY, M.DELIVERED)
             and f["source"] == "carrier"]
    return scans[-1]["time"] if scans else None


def owner_display(owner, booking):
    return booking["carrier"] if owner == "carrier" else {"airline": "the airline", "broker": "our customs broker"}.get(owner, owner)


# ---- escalate --------------------------------------------------------------------------------

def escalate(conn, booking, diag, verification, rules, vendors=None):
    """Open (or reuse) a vendor case and email their support desk.
    Returns (case, opened_now): (None, False) when nothing is escalated; an existing open case for the
    same shipment, vendor and issue is reused, so a repeat question never sends a repeat email."""
    if verification["conclusion"] not in ("no_update_confirmed", "unreachable") or not is_eligible(diag, rules):
        return None, False
    vendors = vendors or load_vendors()
    vendor = vendor_for(booking, diag, vendors)
    if vendor is None:
        return None, False
    vendor_type, vendor_name, config, their_ref = vendor
    issue = diag["flags"][0]["code"]
    existing = store.open_case_for(conn, booking["shipment_id"], vendor_name, issue)
    if existing:
        return existing, False
    opened_at = to_iso(now_utc())
    case_id = store.insert_case(conn, {"shipment_id": booking["shipment_id"], "vendor_type": vendor_type,
                                       "vendor_name": vendor_name, "issue": issue, "opened_at": opened_at,
                                       "last_event_at_open": diag.get("data_as_of"), "verification": verification})
    deadline = to_iso(parse_iso(opened_at) + timedelta(hours=rules["vendor_escalation"]["resolution_sla_hours"]))
    subject, body = vendor_request_email(case_id, vendor_name, their_ref, diag, booking, verification, deadline)
    mailer.send_email(conn, config["support_email"], subject, body, opened_at, case_id, config)
    process_inbox(conn, vendors)
    return store.get_case(conn, case_id), True


def stamp(iso_time):
    return parse_iso(iso_time).strftime("%Y-%m-%d %H:%MZ")


def vendor_request_email(case_id, vendor_name, their_ref, diag, booking, verification, deadline):
    top = diag["flags"][0]
    title, ask = ASKS[top["code"]]
    evidence = compose.fact_by_ref(diag, top["evidence"][0]) if top["evidence"] else compose.position_fact(diag)
    checks = "\n".join("- %s: %s" % (s["name"], SOURCE_RESULT_TEXT[s["result"]]) for s in verification["sources"])
    subject = "[Xindus %s] %s: %s" % (case_id, title, their_ref)
    body = (
        "Hello %s support,\n\n"
        "Please open a ticket for the shipment below.\n\n"
        "Xindus reference: %s (shipment %s)\n"
        "Your reference: %s\n"
        "Issue: %s\n"
        "Last event we have: %s at %s%s (event %s)\n"
        "What we checked at %s:\n%s\n\n"
        "Request: %s\n"
        "Please reply with your ticket number. If the parcel has not moved by %s we will escalate.\n\n"
        "Xindus Shipment Operations"
        % (vendor_name, case_id, booking["shipment_id"], their_ref, top["reason"], evidence["milestone"],
           stamp(evidence["time"]), " (%s)" % evidence["location"] if evidence.get("location") else "",
           evidence["ref"], stamp(verification["checked_at"]), checks, ask, stamp(deadline)))
    return subject, body


SOURCE_RESULT_TEXT = {
    "new_events": "returned a newer event",
    "no_new_events": "responded, nothing newer than our last event",
    "unreachable": "did not respond",
    "newer_scan": "shows a newer scan",
    "same_as_carrier": "shows the same last scan",
    "no_data": "has no record",
}


def process_inbox(conn, vendors=None):
    """Read vendor replies; a ticket number moves the case to 'acknowledged'."""
    vendors = vendors or load_vendors()
    acknowledged = 0
    for email in store.unprocessed_inbound(conn):
        case = store.get_case(conn, email["case_id"]) if email["case_id"] else None
        if case:
            config = vendor_config(vendors, case["vendor_type"], case["vendor_name"])
            match = re.search(config["case_ref_pattern"], email["body"])
            if match and not case["vendor_case_ref"]:
                store.update_case(conn, case["case_id"], vendor_case_ref=match.group(1), acknowledged_at=email["at"],
                                  status="acknowledged" if case["status"] in ("email_sent", "reminded") else case["status"])
                acknowledged += 1
        store.mark_processed(conn, email["email_id"])
    conn.commit()
    return acknowledged


# ---- daily follow-up -------------------------------------------------------------------------

def moved_since(conn, case):
    """An authoritative progress event newer than our last event when the case was opened."""
    for ev in store.events_for(conn, case["shipment_id"]):
        if (M.is_progress(ev["milestone"]) and ev["source"] != "public_tracker"
                and case["last_event_at_open"] and ev["event_time"] > case["last_event_at_open"]):
            return ev
    return None


def follow_up(conn, rules, diagnoses, bookings, vendors=None):
    """Close, remind or escalate every open case. Returns counts."""
    vendors = vendors or load_vendors()
    now = now_utc()
    sla = rules["vendor_escalation"]
    counts = {"resolved": 0, "reminded": 0, "escalated": 0, "waiting": 0}
    process_inbox(conn, vendors)
    for case in store.open_cases(conn):
        config = vendor_config(vendors, case["vendor_type"], case["vendor_name"])
        booking = bookings[case["shipment_id"]]
        moved = moved_since(conn, case)
        age = hours_between(parse_iso(case["opened_at"]), now)
        subject_ref = "[Xindus %s]" % case["case_id"]
        if moved:
            store.update_case(conn, case["case_id"], status="resolved", resolved_at=to_iso(now),
                              resolution="parcel moved: %s at %s" % (moved["milestone"], moved["event_time"]))
            diag = diagnoses.get(case["shipment_id"])
            if diag:
                update, _ = compose.consumer_message(diag, booking, proactive=True)
                outbound.queue_customer_message(conn, diag, booking, "VENDOR_CASE_RESOLVED:%s" % case["case_id"],
                                                update, to_iso(now))
            counts["resolved"] += 1
        elif age >= sla["resolution_sla_hours"] and not case["escalated_at"]:
            body = ("Escalating %s %s: no movement since we opened this request at %s%s.\n"
                    "Original request was sent to %s. Please assign an owner and reply with a status.\n\n"
                    "Xindus Shipment Operations"
                    % (subject_ref, case["issue"], stamp(case["opened_at"]),
                       " (your ticket %s)" % case["vendor_case_ref"] if case["vendor_case_ref"] else "",
                       config["support_email"]))
            mailer.send_email(conn, config["escalation_email"], "ESCALATION %s %s" % (subject_ref, booking["shipment_id"]),
                              body, to_iso(now), case["case_id"], config)
            store.update_case(conn, case["case_id"], status="escalated", escalated_at=to_iso(now))
            counts["escalated"] += 1
        elif case["status"] == "email_sent" and age >= sla["ack_sla_hours"]:
            body = ("Reminder: we have not received a ticket number for %s, sent at %s. Please confirm receipt.\n\n"
                    "Xindus Shipment Operations" % (subject_ref, stamp(case["opened_at"])))
            mailer.send_email(conn, config["support_email"], "REMINDER %s %s" % (subject_ref, booking["shipment_id"]),
                              body, to_iso(now), case["case_id"], config)
            store.update_case(conn, case["case_id"], status="reminded", reminded_at=to_iso(now))
            counts["reminded"] += 1
        else:
            counts["waiting"] += 1
    conn.commit()
    return counts
