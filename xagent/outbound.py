"""The outbox. Queue the seller follow-up a diagnosis implies (pay duty, send invoice, file FDA notice), so that
when a reply says "we've asked the seller", that ask exists as a durable task; and queue proactive customer
messages, each through the same guard as a chat reply.

Idempotent per (shipment, audience, reason): a customer asking three times creates one task.
A dispatcher (WhatsApp templates, partner email/API) would drain the queue; it is out of scope here.
"""
import logging

from xagent import compose, store
from xagent.agent import grounding
from xagent.clock import now_utc, to_iso

log = logging.getLogger("xagent.outbound")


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


def queue_customer_message(conn, diag, booking, reason, text, created_at):
    """Every proactive customer message goes through the grounding + disclosure guard before the outbox.
    A blocked message becomes an ops task with the violations, never a customer message. Returns the task id."""
    violations = grounding.check(text, [diag], booking["consumer_tz"])
    if violations:
        log.warning("customer message blocked: shipment=%s reason=%s violations=%s",
                    booking["shipment_id"], reason, violations)
        return store.queue_task(conn, booking["shipment_id"], "xindus_ops", "BLOCKED:%s" % reason,
                                "Customer message blocked by the guard (%s). Draft: %s" % ("; ".join(violations), text),
                                created_at)
    return store.queue_task(conn, booking["shipment_id"], "consumer", reason, text, created_at)
