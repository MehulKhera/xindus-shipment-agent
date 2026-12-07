"""Queue the seller follow-up a diagnosis implies (pay duty, send invoice, file FDA notice), so that when
a reply says "we have asked the seller", that ask exists as a durable task with a ref.

Idempotent per (shipment, audience, reason): a customer asking three times creates one task.
A dispatcher (WhatsApp templates, partner email/API) would drain the queue; it is out of scope here.
"""
from xagent import compose, store
from xagent.clock import now_utc, to_iso


def follow_ups_for(diag, booking):
    """(ref key, task audience, reason, message) for each ask this diagnosis implies."""
    top = diag["flags"][0] if diag.get("flags") else None
    if not top:
        return []
    asks = []
    seller_text = compose.seller_message(diag, booking)
    if top["action_by"] == "seller" and seller_text:
        asks.append(("seller", "seller", top["code"], seller_text))
    return asks   # partner asks are vendor cases with real emails: see escalation.py


def queue_follow_ups(conn, diag, booking):
    """Queue (or reuse) each ask. Returns {"seller": task_id}."""
    created_at = to_iso(now_utc())
    return {key: store.queue_task(conn, booking["shipment_id"], audience, reason, message, created_at)
            for key, audience, reason, message in follow_ups_for(diag, booking)}


def existing_follow_ups(conn, diag, booking):
    """Read-only: refs of asks already queued, so a preview shows what was actually sent."""
    refs = {}
    for key, audience, reason, _ in follow_ups_for(diag, booking):
        task_id = store.find_task(conn, booking["shipment_id"], audience, reason)
        if task_id:
            refs[key] = task_id
    return refs
