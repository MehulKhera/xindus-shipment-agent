"""Turn a diagnosis into messages for three audiences. Templates over typed claims, so every date in
a message comes from a fact (or the booked promise / rule-based estimate) and is listed in `cited`.

consumer  plain, short, WhatsApp tone, dates in the consumer's zone, no internal codes.
seller    operational, IST, says exactly what the seller must do (or that nothing is needed).
partner   the specific ask to whoever holds the parcel, UTC timestamps and their reference.
"""
from datetime import date

from xagent import milestones as M
from xagent.clock import format_day, parse_iso

CARRIER_DISPLAY = {"UPS": "UPS", "FedEx": "FedEx", "USPS": "USPS", "OnTrac": "OnTrac"}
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
# tracker, airline or broker names, flight numbers, MAWB/bag ids. The carrier is named (it is on their label).

def asked(refs, audience, done, planned):
    """Past tense only when the follow-up exists as a queued task (the eval checks the task exists)."""
    return done if refs.get(audience) else planned


def vendor_display(owner, booking):
    """How a customer hears about the partner holding the parcel."""
    return {"carrier": CARRIER_DISPLAY.get(booking["carrier"], booking["carrier"]), "airline": "the airline",
            "broker": "our customs partner"}.get(owner)


def consumer_bottleneck_line(diag, booking, cited, refs):
    """What the problem is, from the top flag, in one or two short sentences."""
    top = diag["flags"][0]
    zone = booking["consumer_tz"]
    code = top["code"]
    carrier = CARRIER_DISPLAY.get(booking["carrier"], booking["carrier"])
    seller = booking["seller_name"]
    if code == "US_CUSTOMS_HOLD":
        if top["hold_reason"] == "DUTY_UNPAID" and top["action_by"] == "consumer":
            duty = "$%.2f " % top["duty_usd"] if top.get("duty_usd") else ""
            return ("US customs is holding it until the %simport duty is paid. Under your order's terms (DDU) you pay "
                    "it; we'll send you the official payment link. Release usually takes about %d days after payment."
                    % (duty, round(top["typical_release_hours"] / 24)))
        if top["hold_reason"] == "DUTY_UNPAID":
            return ("US customs is holding it until the import duty is paid. Your seller covers it, and %s. "
                    "You don't need to do anything."
                    % asked(refs, "seller", "we've asked %s to pay" % seller, "we're asking %s to pay" % seller))
        if top["action_by"] == "seller":
            return ("US customs is holding it: %s. %s. You don't need to do anything."
                    % (top["reason"], asked(refs, "seller", "We've asked %s to sort this out" % seller,
                                            "We're asking %s to sort this out" % seller)))
        return ("US customs is holding it: %s. Our customs partner is finding out what's needed. You don't need "
                "to do anything yet." % top["reason"])
    if code == "EXPORT_CUSTOMS_STUCK":
        if top["action_by"] == "seller":
            return ("It's still with Indian export customs: %s. %s."
                    % (top["reason"], asked(refs, "seller", "We've asked %s to send what's needed" % seller,
                                            "We're asking %s to send what's needed" % seller)))
        return "It has been with Indian export customs for %d days, longer than the usual 3." % (top["hours_in_stage"] // 24)
    if code == "MISSED_CONNECTION":
        fact = fact_by_ref(diag, top["evidence"][0])
        cited.append(fact["ref"])
        if top["inferred"]:
            return ("It reached the connecting airport%s on %s but hasn't been seen leaving on its connecting flight."
                    % (where(fact), day(fact["time"], zone)))
        return ("It missed its connecting flight%s on %s, and the new flight isn't confirmed yet."
                % (where(fact), day(fact["time"], zone)))
    if code == "CARRIER_VISIBILITY_GAP":
        fact = fact_by_ref(diag, top["evidence"][0])
        cited.append(fact["ref"])
        since = "then" if fact["ref"] == diag["stage_ref"] else "%s%s" % (day(fact["time"], zone), where(fact))
        return "%s hasn't scanned it since %s. That doesn't mean it's lost." % (carrier, since)
    if code == "DELIVERY_DISPUTED":
        proof = position_fact(diag)["detail"].get("proof_of_delivery")
        note = " The carrier's delivery note says \"%s\"." % proof if proof else ""
        return "I'm sorry it isn't with you.%s" % note
    if code == "CONFLICTING_DATA":
        return "Our partners' records don't agree, so a specialist will confirm where it is rather than guess."
    if code == "STAGE_OVERDUE":
        return "Its next update is overdue."
    return ""


CHECK_CONCLUSION = {
    "no_update_confirmed": "I checked live just now and there's nothing newer.",
    "unreachable": "I couldn't get a live update just now.",
    "update_found": "I checked live just now and found a newer update, included above.",
}
VENDOR_ASK = {   # what we asked the vendor, in customer words
    "CARRIER_VISIBILITY_GAP": "trace it",
    "STAGE_OVERDUE": "confirm where it is",
    "EXPORT_CUSTOMS_STUCK": "confirm the export paperwork status",
    "MISSED_CONNECTION": "confirm its new flight",
    "DELIVERY_DISPUTED": "check the proof of delivery and trace it",
}


def verification_line(verification):
    """The live cross-check, as one conclusion. Only when a check actually ran."""
    if not verification or not verification["sources"] or verification.get("issue") == "DELIVERY_DISPUTED":
        return None
    return CHECK_CONCLUSION.get(verification["conclusion"])


def vendor_action_line(diag, booking, case):
    """What we are doing with the partner holding the parcel, stated only from the case record."""
    top = diag["flags"][0] if diag.get("flags") else None
    if not top or top["code"] not in VENDOR_ASK:
        return None
    if case is None:
        who = vendor_display(top["owner"], booking)
        if not who or (top["code"] == "EXPORT_CUSTOMS_STUCK" and top["action_by"] == "seller"):
            return None
        return "We'll ask %s to %s." % (who, VENDOR_ASK[top["code"]])
    who = vendor_display(case["vendor_type"], booking)
    if case["status"] == "send_failed":   # our email hasn't gone out yet: say what's true
        return "We're contacting %s to %s. I'll message you here when it moves." % (who, VENDOR_ASK[case["issue"]])
    verb = "escalated it with %s, asking them" % who if case["escalated_at"] else "asked %s" % who
    return "We've %s to %s. I'll message you here when it moves." % (verb, VENDOR_ASK[case["issue"]])


def consumer_eta_line(diag):
    promise = diag["promise"]
    promised = calendar_day(promise["promised_date"])
    if diag["eta"]:
        eta = diag["eta"]
        window = calendar_day(eta["earliest_date"])
        if eta["latest_date"] != eta["earliest_date"]:
            window += " to " + calendar_day(eta["latest_date"])
        line = "Estimated delivery: %s (an estimate, not a guarantee)." % window
        if promise["status"] == "at_risk":
            line += " That may be after the promised %s." % promised
        elif promise["status"] == "late":
            line += " Sorry, that's past the promised %s." % promised
        return line
    if promise["status"] == "late":
        return "It's past the promised %s, and I can't give a reliable new date yet." % promised
    return "I can't give a reliable date yet (it was promised for %s)." % promised


def consumer_message(diag, booking, freshness_note=None, proactive=False, refs=None, case=None,
                     verification=None, lead_with_eta=False):
    """Returns (text, cited_refs).

    refs           queued seller follow-up tasks by audience (outbound.queue_follow_ups): past tense only if queued
    case           the open vendor case for this shipment, if any (escalation.escalate / store)
    verification   the live cross-check, if one ran (escalation.cross_check)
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
        checked = verification_line(verification)
        body = [consumer_bottleneck_line(diag, booking, cited, refs), checked, vendor_action_line(diag, booking, case)]
        if freshness_note and not checked:   # the cross-check line already says whether the live check worked
            body.append(freshness_note)
    else:
        body = ["It's moving normally.", freshness_note]
    lines = [status, eta] + body if lead_with_eta else [status] + body + [eta]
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
