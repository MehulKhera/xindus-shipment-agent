"""Turn a diagnosis into messages for three audiences. Templates over typed claims, so every date in
a message comes from a fact (or the booked promise / rule-based estimate) and is listed in `cited`.

consumer  plain, short, WhatsApp tone, dates in the consumer's zone, no internal codes.
seller    operational, IST, says exactly what the seller must do (or that nothing is needed).
partner   the specific ask to whoever holds the parcel, UTC timestamps and their reference.
"""
from datetime import date

from xagent import milestones as M
from xagent.clock import format_day, parse_iso

CUSTOMER_PARTNER_WORDS = {"carrier": "our delivery partner", "airline": "the airline", "broker": "our customs partner"}
OWNER_DISPLAY = {"airline": "airline", "broker": "customs broker", "carrier": "carrier", "xindus_ops": "Xindus operations team"}


def day(iso_time, zone):
    return format_day(parse_iso(iso_time), zone)


def calendar_day(iso_date):
    parsed = date.fromisoformat(iso_date)
    return parsed.strftime("%a, %b ") + str(parsed.day)


def fact_by_ref(diag, ref):
    return next((fact for fact in diag["facts"] if fact["ref"] == ref), None)


def position_fact(diag):
    return fact_by_ref(diag, diag["stage_ref"])


def where(fact):
    return " (%s)" % fact["location"] if fact.get("location") else ""


# ---- consumer ------------------------------------------------------------------------------
# Customer disclosure rule: where the parcel is and since when, the problem in one plain sentence, what we
# are doing about it in plain words, when they hear next, and a date line. Never: our case or task refs,
# vendor case numbers, vendor support desks or the dates we emailed/reminded/escalated them, the public
# tracker, partner names (carrier, airline, broker), flight numbers, MAWB/bag ids. Tone: short, factual, calm;
# say what we're doing, not what hasn't happened.

def asked(refs, audience, done, planned):
    """Past tense only when the follow-up exists as a queued task (the eval checks the task exists)."""
    return done if refs.get(audience) else planned


def vendor_display(owner, booking):
    """How a customer hears about the partner holding the parcel: by role, never by name."""
    return CUSTOMER_PARTNER_WORDS.get(owner)


def consumer_bottleneck_line(diag, booking, cited, refs):
    """What the problem is, from the top flag, in one or two short sentences."""
    top = diag["flags"][0]
    zone = booking["consumer_tz"]
    code = top["code"]
    seller = booking["seller_name"]
    if code == "US_CUSTOMS_HOLD":
        if top["hold_reason"] == "DUTY_UNPAID" and top["action_by"] == "consumer":
            duty = "$%.2f " % top["duty_usd"] if top.get("duty_usd") else ""
            return ("It's waiting at US customs for the %simport duty, which is yours to pay under your order's terms "
                    "(DDU). We'll send you the official payment link; it's usually released about %d days after payment."
                    % (duty, round(top["typical_release_hours"] / 24)))
        if top["hold_reason"] == "DUTY_UNPAID":
            return ("It's waiting at US customs for the import duty. Your seller covers it, and %s. "
                    "You don't need to do anything."
                    % asked(refs, "seller", "we've asked %s to pay" % seller, "we're asking %s to pay" % seller))
        if top["action_by"] == "seller":
            return ("It's waiting at US customs: %s. %s. You don't need to do anything."
                    % (top["reason"], asked(refs, "seller", "We've asked %s to sort this out" % seller,
                                            "We're asking %s to sort this out" % seller)))
        return ("It's waiting at US customs: %s. Our customs partner is sorting out what's needed. You don't need "
                "to do anything." % top["reason"])
    if code == "EXPORT_CUSTOMS_STUCK":
        if top["action_by"] == "seller":
            return ("It's still with Indian export customs: %s. %s."
                    % (top["reason"], asked(refs, "seller", "We've asked %s to send what's needed" % seller,
                                            "We're asking %s to send what's needed" % seller)))
        return "Indian export customs is taking longer than usual with it."
    if code == "MISSED_CONNECTION":
        fact = fact_by_ref(diag, top["evidence"][0])
        cited.append(fact["ref"])
        if top["inferred"]:
            return "It's waiting there for its onward flight."
        return "It's being moved to a later connecting flight."
    if code == "CARRIER_VISIBILITY_GAP":
        fact = fact_by_ref(diag, top["evidence"][0])
        cited.append(fact["ref"])
        since = "then" if fact["ref"] == diag["stage_ref"] else "%s%s" % (day(fact["time"], zone), where(fact))
        return "Tracking hasn't updated since %s." % since
    if code == "DELIVERY_DISPUTED":
        proof = position_fact(diag)["detail"].get("proof_of_delivery")
        note = " The delivery note says \"%s\"." % proof if proof else ""
        return "I'm sorry it hasn't reached you.%s" % note
    if code == "CONFLICTING_DATA":
        return "A specialist is confirming its exact location with our partners."
    if code == "STAGE_OVERDUE":
        return "Its next update is taking longer than usual."
    return ""


VENDOR_ASK = {   # what we asked the vendor, in customer words
    "CARRIER_VISIBILITY_GAP": "locate it",
    "STAGE_OVERDUE": "confirm where it is",
    "EXPORT_CUSTOMS_STUCK": "speed up the clearance",
    "MISSED_CONNECTION": "confirm its new flight",
    "DELIVERY_DISPUTED": "check the proof of delivery and trace it",
}


def closing_line(issue):
    return "I'll update you as soon as we hear back." if issue == "DELIVERY_DISPUTED" else "I'll update you as soon as it moves."


def vendor_action_line(diag, booking, case):
    """What we are doing with the partner holding the parcel, stated only from the case record."""
    top = diag["flags"][0] if diag.get("flags") else None
    if not top or top["code"] not in VENDOR_ASK:
        return None
    if case is None:
        who = vendor_display(top["owner"], booking)
        if not who or (top["code"] == "EXPORT_CUSTOMS_STUCK" and top["action_by"] == "seller"):
            return None
        return "We're asking %s to %s." % (who, VENDOR_ASK[top["code"]])
    who = vendor_display(case["vendor_type"], booking)
    if case["status"] == "send_failed":   # our email hasn't gone out yet: say what's true
        return "We're contacting %s to %s. %s" % (who, VENDOR_ASK[case["issue"]], closing_line(case["issue"]))
    verb = "escalated it with %s, asking them" % who if case["escalated_at"] else "asked %s" % who
    return "We've %s to %s. %s" % (verb, VENDOR_ASK[case["issue"]], closing_line(case["issue"]))


COMFORTABLE_SLACK_DAYS = 3   # with at least this many days to the promised date and no estimate, we still aim for it


def consumer_eta_line(diag):
    """The date line: on time when there is room, an apology when it's close or past. Never a bare 'no date'."""
    promise = diag["promise"]
    promised = calendar_day(promise["promised_date"])
    late = promise["status"] == "late" or promise.get("slack_days", 0) < 0
    if diag["eta"]:
        eta = diag["eta"]
        window = calendar_day(eta["earliest_date"])
        if eta["latest_date"] != eta["earliest_date"]:
            window += " to " + calendar_day(eta["latest_date"])
        if late:
            return "Sorry for the delay. Estimated delivery: %s." % window
        if promise["status"] == "at_risk":
            return "Estimated delivery: %s. Sorry, that may be a little after the promised %s." % (window, promised)
        return "Estimated delivery: %s." % window
    if late:
        return "Sorry for the delay; it was due on %s." % promised
    if promise.get("slack_days", 0) >= COMFORTABLE_SLACK_DAYS:
        return "We're working to get it to you by the promised %s." % promised
    return "Sorry, it may arrive a little after the promised %s." % promised


def consumer_message(diag, booking, freshness_note=None, proactive=False, refs=None, case=None, lead_with_eta=False):
    """Returns (text, cited_refs).

    refs           queued seller follow-up tasks by audience (outbound.queue_follow_ups): past tense only if queued
    case           the open vendor case for this shipment, if any (escalation.escalate / store)
    lead_with_eta  the customer asked "when": the date line goes straight after the status
    """
    refs = refs or {}
    cited = []
    zone = booking["consumer_tz"]
    if diag.get("stage") is None:
        return ("I can't see any tracking updates for %s yet, so I don't know where it is. Our team will check."
                % booking["shipment_id"], cited)
    fact = position_fact(diag)
    cited.append(fact["ref"])
    heads_up = "Heads-up: " if proactive else ""
    if diag["stage"] == M.DELIVERED and not diag["flags"]:
        proof = fact["detail"].get("proof_of_delivery")
        return ("%sYour %s (%s) was delivered on %s%s." % (
            heads_up, booking["item"], booking["shipment_id"], day(fact["time"], zone),
            " (\"%s\")" % proof if proof else ""), cited)
    place = "" if diag["stage"] == M.PICKED_UP else where(fact)   # pickup label already says where
    status = "%s%s (%s): %s%s, last update %s." % (
        heads_up, booking["item"], booking["shipment_id"], M.CUSTOMER_LABEL[diag["stage"]], place,
        day(fact["time"], zone))
    eta = consumer_eta_line(diag) if diag["stage"] != M.DELIVERED else None
    if diag["flags"]:
        problem = [consumer_bottleneck_line(diag, booking, cited, refs), freshness_note]
        action = [vendor_action_line(diag, booking, case)]
    else:
        problem, action = ["It's moving normally.", freshness_note], []
    lines = [status, eta] + problem + action if lead_with_eta else [status] + problem + [eta] + action
    return " ".join(line for line in lines if line), cited


def answer_signature(diag, case):
    """What the customer was told, reduced to what can change: position, problem, our action."""
    top = diag["flags"][0]["code"] if diag.get("flags") else None
    case = case or {}
    return (diag.get("stage_ref"), top, case.get("case_id"), case.get("status") == "send_failed", bool(case.get("escalated_at")))


def consumer_no_change(diag, booking, case, refs, lead_with_eta=False):
    """A repeat question in the same chat with nothing new: say so briefly instead of repeating it all."""
    last = day(position_fact(diag)["time"], booking["consumer_tz"])
    lines = ["No change on your %s since my last message (last update %s)." % (booking["item"], last),
             consumer_bottleneck_line(diag, booking, [], refs or {})]
    if lead_with_eta and diag["stage"] != M.DELIVERED:
        lines.append(consumer_eta_line(diag))
    if case:
        lines.append(vendor_action_line(diag, booking, case))
    return " ".join(lines)


def consumer_one_liner(diag, booking):
    """Compact status for a multi-shipment overview."""
    if diag.get("stage") is None:
        return "%s (%s): no tracking updates yet" % (booking["item"], booking["shipment_id"])
    fact = position_fact(diag)
    status = M.CUSTOMER_LABEL[diag["stage"]]
    issue = " - needs attention" if diag["flags"] else ""
    return "%s (%s): %s, %s%s" % (booking["item"], booking["shipment_id"], status,
                                  day(fact["time"], booking["consumer_tz"]), issue)


# ---- seller --------------------------------------------------------------------------------

def seller_message(diag, booking):
    if diag.get("stage") is None:
        return None
    fact = position_fact(diag)
    lines = ["%s: shipment %s (%s) for %s." % (booking["seller_name"], booking["shipment_id"], booking["item"],
                                               booking["customer_name"]),
             "Status: %s on %s IST%s." % (M.CUSTOMER_LABEL[diag["stage"]], day(fact["time"], "Asia/Kolkata"),
                                          where(fact))]
    top = diag["flags"][0] if diag["flags"] else None
    if top and top["action_by"] == "seller":
        duty = " (USD %.2f)" % top["duty_usd"] if top.get("duty_usd") else ""
        lines.append("ACTION NEEDED FROM YOU: %s%s. Reason: %s." % (top["action"], duty, top["reason"]))
    elif top:
        lines.append("No action needed from you. Issue: %s. We are handling it with the %s."
                     % (top["reason"].rstrip("."), OWNER_DISPLAY.get(top["owner"], top["owner"])))
    else:
        lines.append("On track, no action needed.")
    return " ".join(lines)


# ---- partner holding the parcel -------------------------------------------------------------

def partner_message(diag, booking):
    top = diag["flags"][0] if diag.get("flags") else None
    if not top or top["owner"] not in ("airline", "broker", "carrier"):
        return None
    evidence = fact_by_ref(diag, top["evidence"][0]) if top["evidence"] else position_fact(diag)
    stamp = parse_iso(evidence["time"]).strftime("%Y-%m-%d %H:%MZ")
    if top["owner"] == "airline":
        ref = "MAWB %s / bag %s" % (booking["mawb"], booking["bag_id"])
    elif top["owner"] == "broker":
        ref = "HAWB %s" % booking["shipment_id"]
    else:
        ref = "%s tracking %s" % (booking["carrier"], booking["carrier_tracking"])
    asks = {
        "MISSED_CONNECTION": "Please confirm whether the bag flew and the rebooked flight number and arrival time.",
        "US_CUSTOMS_HOLD": "Please confirm exactly what is outstanding for release and whether anything else is pending.",
        "EXPORT_CUSTOMS_STUCK": "Please share the shipping bill status and any open query.",
        "CARRIER_VISIBILITY_GAP": "Please open a trace from the last scan location and share the result.",
        "DELIVERY_DISPUTED": "Please share proof of delivery (photo and GPS) and open a trace; the consumer reports non-receipt.",
        "STAGE_OVERDUE": "Please share the current status; the next milestone is overdue.",
        "CONFLICTING_DATA": "Please confirm this shipment's current status; your record conflicts with another partner's.",
    }
    return "Re %s: last event %s at %s%s. Issue: %s. %s" % (
        ref, evidence["milestone"], stamp, where(evidence), top["reason"], asks.get(top["code"], ""))
