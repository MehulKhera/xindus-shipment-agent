"""Proactive alerts: find shipments about to miss (or already missing) their promise, rank, draft messages.

Ranking is explainable, not a weighted score: least slack to the promised date first, then the most
severe flag, then the longest time stuck. Repeats within alert_repeat_hours are suppressed; when a
problem clears, its alert record is dropped so a recurrence alerts again.

dispatch=False is a read-only preview. Only dispatch=True (the daily job) queues messages and records
the alert, so looking at drafts never suppresses a real send.
"""
from xagent import compose, outbound, store
from xagent.clock import hours_between, now_utc, parse_iso, to_iso
from xagent.diagnosis import FLAG_SEVERITY


def needs_alert(diag):
    if diag.get("stage") is None:
        return True
    if diag["promise"]["status"] in ("late", "at_risk"):
        return True
    return any(f["code"] in ("DELIVERY_DISPUTED", "CONFLICTING_DATA") for f in diag["flags"])


def alert_reason(diag):
    if diag.get("flags"):
        return diag["flags"][0]["code"]
    return "PROMISE_AT_RISK" if diag.get("stage") else "NO_TRACKING"


def slack_days(diag):
    promise = diag["promise"]
    if promise["status"] in ("late", "delivered_late"):
        return -promise.get("days_late", 0)
    return promise.get("slack_days", 0)


def rank_key(diag):
    severity = FLAG_SEVERITY.index(diag["flags"][0]["code"]) if diag.get("flags") else len(FLAG_SEVERITY)
    return (slack_days(diag), severity, -(diag.get("hours_in_stage") or 0))


def recipients(diag):
    """Who should hear about it: the consumer always; the seller if they must act; the partner holding it."""
    targets = ["consumer"]
    top = diag["flags"][0] if diag.get("flags") else None
    if top and top["action_by"] == "seller":
        targets.append("seller")
    if top and top["owner"] in ("airline", "broker", "carrier"):
        targets.append("partner")
    if top and top["code"] in ("CONFLICTING_DATA", "DELIVERY_DISPUTED"):
        targets.append("xindus_ops")
    return targets


def draft(conn, diag, booking, refs):
    case = store.latest_case_for_shipment(conn, diag["shipment_id"])
    case = case if case and case["status"] != "resolved" else None
    consumer_text, cited = compose.consumer_message(diag, booking, proactive=True, refs=refs, case=case)
    return {"consumer": consumer_text, "seller": compose.seller_message(diag, booking),
            "partner": compose.partner_message(diag, booking), "cited": cited}


def scan(conn, manifest, diagnoses, rules, now=None, dispatch=False):
    now = now or now_utc()
    bookings = {booking["shipment_id"]: booking for booking in manifest}
    candidates = [d for d in diagnoses if needs_alert(d)]
    candidates.sort(key=rank_key)
    results = []
    for rank, diag in enumerate(candidates, start=1):
        reason = alert_reason(diag)
        previous = store.last_alert(conn, diag["shipment_id"], reason)
        suppressed = bool(previous and hours_between(parse_iso(previous), now) < rules["alert_repeat_hours"])
        booking = bookings[diag["shipment_id"]]
        if dispatch and not suppressed:
            refs = outbound.queue_follow_ups(conn, diag, booking)
        else:
            refs = outbound.existing_follow_ups(conn, diag, booking)
        drafts = draft(conn, diag, booking, refs)
        if dispatch and not suppressed:
            refs["consumer"] = store.queue_task(conn, diag["shipment_id"], "consumer", reason, drafts["consumer"], to_iso(now))
            store.record_alert(conn, diag["shipment_id"], reason, to_iso(now))
        results.append({
            "rank": rank,
            "shipment_id": diag["shipment_id"],
            "reason": reason,
            "promise": diag["promise"],
            "slack_days": slack_days(diag),
            "bottleneck": diag.get("bottleneck"),
            "confidence": diag.get("confidence"),
            "send_to": recipients(diag),
            "suppressed": suppressed,
            "suppressed_because": "already sent at %s" % previous if suppressed else None,
            "queued_tasks": refs,
            "drafts": drafts,
        })
    if dispatch:
        for diag in diagnoses:
            active = [alert_reason(diag)] if needs_alert(diag) else []
            store.clear_alerts_except(conn, diag["shipment_id"], active)
        conn.commit()
    return results
