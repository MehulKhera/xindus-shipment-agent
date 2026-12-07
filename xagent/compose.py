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

def asked(refs, audience, done, planned):
    """Past tense only when the follow-up exists as a queued task; then cite its ref."""
    return "%s (ref %s)" % (done, refs[audience]) if refs.get(audience) else planned


def consumer_bottleneck_line(diag, booking, cited, refs):
    """What the problem is, from the top flag. Vendor follow-up is said separately (vendor_action_line)."""
    top = diag["flags"][0]
    zone = booking["consumer_tz"]
    code = top["code"]
    carrier = CARRIER_DISPLAY.get(booking["carrier"], booking["carrier"])
    seller = booking["seller_name"]
    if code == "US_CUSTOMS_HOLD":
        if top["hold_reason"] == "DUTY_UNPAID" and top["action_by"] == "consumer":
            duty = " of $%.2f" % top["duty_usd"] if top.get("duty_usd") else ""
            return ("It is held by US customs because the import duty%s has not been paid. Under your order's "
                    "terms (DDU) the duty is payable by the receiver, so our team will share the official payment "
                    "link with you. Customs usually releases a parcel within about %d days of payment."
                    % (duty, round(top["typical_release_hours"] / 24)))
        if top["hold_reason"] == "DUTY_UNPAID":
            return ("It is held by US customs until the import duty is paid. Under your order the seller covers the "
                    "duty, and %s. You don't need to do anything."
                    % asked(refs, "seller", "we have asked %s to pay it" % seller, "we will ask %s to pay it" % seller))
        return ("It is held by US customs because %s. %s. You don't need to do anything."
                % (top["reason"], asked(refs, "seller", "We have asked %s to sort this out" % seller,
                                        "We will ask %s to sort this out" % seller)))
    if code == "EXPORT_CUSTOMS_STUCK":
        if top["action_by"] == "seller":
            return ("It is still with Indian export customs: %s. %s."
                    % (top["reason"], asked(refs, "seller", "We have asked %s to send what is needed" % seller,
                                            "We will ask %s to send what is needed" % seller)))
        return "It has been with Indian export customs for %d days, longer than the usual 3." % (top["hours_in_stage"] // 24)
    if code == "MISSED_CONNECTION":
        fact = fact_by_ref(diag, top["evidence"][0])
        cited.append(fact["ref"])
        if top["inferred"]:
            return ("It landed at the connecting airport%s on %s, but we haven't seen it leave on its booked "
                    "connecting flight." % (where(fact), day(fact["time"], zone)))
        return ("It was taken off its connecting flight %s%s on %s, and we don't have the new flight yet."
                % (fact["detail"].get("flight", ""), where(fact), day(fact["time"], zone)))
    if code == "CARRIER_VISIBILITY_GAP":
        fact = fact_by_ref(diag, top["evidence"][0])
        cited.append(fact["ref"])
        since = "then" if fact["ref"] == diag["stage_ref"] else "%s%s" % (day(fact["time"], zone), where(fact))
        return ("%s hasn't scanned it since %s. That doesn't mean it is lost, but we can't see it right now."
                % (carrier, since))
    if code == "DELIVERY_DISPUTED":
        proof = position_fact(diag)["detail"].get("proof_of_delivery")
        note = " The carrier's delivery note says \"%s\"." % proof if proof else ""
        return "I'm sorry it isn't with you.%s" % note
    if code == "CONFLICTING_DATA":
        return ("Our partners' records for this parcel don't agree with each other, so rather than guess, a "
                "specialist will confirm where it is.")
    if code == "STAGE_OVERDUE":
        return "Its next update is overdue."
    return ""


CHECK_PHRASES = {
    "no_new_events": "%s has nothing newer",
    "unreachable": "%s's system didn't respond",
    "new_events": "%s has a newer update",
    "same_as_carrier": "%s shows the same last scan",
    "no_data": "%s has no record of it",
    "newer_scan": "%s shows a newer scan",
}
VENDOR_ASK = {
    "CARRIER_VISIBILITY_GAP": "open a trace",
    "STAGE_OVERDUE": "confirm the current status",
    "EXPORT_CUSTOMS_STUCK": "confirm the shipping bill status",
    "MISSED_CONNECTION": "confirm the rebooked flight",
    "DELIVERY_DISPUTED": "share proof of delivery (photo and GPS) and open a trace",
}


def verification_line(verification, booking):
    """What the live cross-check found, source by source. Only called when a check actually ran."""
    if not verification or not verification["sources"] or verification.get("issue") == "DELIVERY_DISPUTED":
        return None
    parts = [CHECK_PHRASES[s["result"]] % s["name"] for s in verification["sources"]]
    found = {"update_found": "So there is fresh information, included above.",
             "no_update_confirmed": "So I can confirm we are not getting new updates on this parcel right now.",
             "unreachable": "So I couldn't confirm anything newer."}.get(verification["conclusion"], "")
    return "I just checked: %s. %s" % (", and ".join(parts), found)


def vendor_action_line(diag, booking, case, verification=None, new_case=False):
    """The follow-up with the vendor holding the parcel, stated only from the case record."""
    top = diag["flags"][0] if diag.get("flags") else None
    if not top or top["code"] not in VENDOR_ASK:
        return None
    zone = booking["consumer_tz"]
    if case is None:
        owner = {"carrier": CARRIER_DISPLAY.get(booking["carrier"], booking["carrier"]),
                 "airline": "the airline", "broker": "our customs broker"}.get(top["owner"])
        if not owner or (top["code"] == "EXPORT_CUSTOMS_STUCK" and top["action_by"] == "seller"):
            return None
        return "We will ask %s to %s." % (owner, VENDOR_ASK[top["code"]])
    their = " %s opened case %s." % (case["vendor_name"], case["vendor_case_ref"]) if case["vendor_case_ref"] else \
        " They haven't sent a ticket number yet."
    if new_case:
        line = "I've emailed %s support asking them to %s (our ref %s).%s" % (
            case["vendor_name"], VENDOR_ASK[case["issue"]], case["case_id"], their)
    else:
        line = "We emailed %s support on %s asking them to %s (our ref %s).%s" % (
            case["vendor_name"], day(case["opened_at"], zone), VENDOR_ASK[case["issue"]], case["case_id"], their)
        if case["escalated_at"]:
            line += " We escalated it to their escalation contact on %s." % day(case["escalated_at"], zone)
        elif case["reminded_at"]:
            line += " We sent them a reminder on %s." % day(case["reminded_at"], zone)
    return line + " I'll message you here as soon as there's movement."


def consumer_eta_line(diag):
    promise = diag["promise"]
    promised = calendar_day(promise["promised_date"])
    if diag["eta"]:
        eta = diag["eta"]
        window = calendar_day(eta["earliest_date"])
        if eta["latest_date"] != eta["earliest_date"]:
            window += " to " + calendar_day(eta["latest_date"])
        line = "Estimated delivery: %s (an estimate from typical transit times, not a guarantee)." % window
        if promise["status"] == "at_risk":
            line += " That may be later than the promised date of %s." % promised
        elif promise["status"] == "late":
            line += " I'm sorry, that is past the promised date of %s." % promised
        return line
    if promise["status"] == "late":
        return "It is past the promised date of %s, and I can't give a reliable new date yet." % promised
    return "I can't give a reliable delivery date until this is resolved. The promised date was %s." % promised


def consumer_message(diag, booking, freshness_note=None, proactive=False, refs=None, case=None,
                     verification=None, new_case=False):
    """Returns (text, cited_refs).

    refs          queued seller follow-up task ids (outbound.queue_follow_ups)
    verification  the live cross-check, if one ran (escalation.cross_check)
    case          the vendor case for this shipment, if any (escalation.escalate / store)
    """
    refs = refs or {}
    cited = []
    zone = booking["consumer_tz"]
    if diag.get("stage") is None:
        return ("I can't find any tracking updates for %s yet, so I don't know where it is. Our team "
                "will check." % booking["shipment_id"], cited)
    fact = position_fact(diag)
    cited.append(fact["ref"])
    opener = "Heads-up about your" if proactive else "Your"
    status_opener = "Heads-up about your" if proactive else "Latest on your"
    lines = []
    if diag["stage"] == M.DELIVERED and not diag["flags"]:
        proof = fact["detail"].get("proof_of_delivery")
        lines.append("%s %s from %s (%s) was delivered on %s%s." % (
            opener, booking["item"], booking["seller_name"], booking["shipment_id"], day(fact["time"], zone),
            " (\"%s\")" % proof if proof else ""))
    else:
        lines.append("%s %s from %s (%s): latest update on %s, %s%s." % (
            status_opener, booking["item"], booking["seller_name"], booking["shipment_id"],
            day(fact["time"], zone), M.CUSTOMER_LABEL[diag["stage"]], where(fact)))
        if diag["flags"]:
            lines.append(consumer_bottleneck_line(diag, booking, cited, refs))
            lines.append(verification_line(verification, booking))
            lines.append(vendor_action_line(diag, booking, case, verification, new_case))
        else:
            lines.append("It is moving normally.")
        if diag["stage"] != M.DELIVERED:
            lines.append(consumer_eta_line(diag))
    checked_line = verification_line(verification, booking) if diag["flags"] else None
    if freshness_note and not checked_line:   # the cross-check line already says which system didn't respond
        lines.append(freshness_note)
    return " ".join(line for line in lines if line), cited


def consumer_one_liner(diag, booking):
    """Compact status for a multi-shipment overview."""
    if diag.get("stage") is None:
        return "%s (%s): no tracking updates yet" % (booking["item"], booking["shipment_id"])
    fact = position_fact(diag)
    status = M.CUSTOMER_LABEL[diag["stage"]]
    issue = " - needs attention" if diag["flags"] else ""
    return "%s (%s): %s on %s%s" % (booking["item"], booking["shipment_id"], status,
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
