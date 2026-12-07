"""Human handoff: a ticket a support agent can act on without re-reading the chat or the feeds."""
from xagent import milestones as M

PRIORITY_REASON_WORDS = ("refund", "low confidence", "dispute")


def build_ticket(booking, diag, customer_message, intents, reasons, drafts):
    last_events = (diag or {}).get("facts", [])[-5:]
    priority = "high" if any(word in reason for reason in reasons for word in PRIORITY_REASON_WORDS) else "normal"
    bottleneck = (diag or {}).get("bottleneck") or {}
    return {
        "ticket_id": None,   # assigned when persisted (store.save_ticket)
        "priority": priority,
        "shipment_id": booking["shipment_id"] if booking else None,
        "customer": {"name": booking["customer_name"], "phone": booking["customer_phone"]} if booking else None,
        "seller": booking["seller_name"] if booking else None,
        "customer_asked": customer_message,
        "intents": intents,
        "why_handoff": reasons,
        "current_status": ("%s since %s" % (M.CUSTOMER_LABEL[diag["stage"]], diag["stage_since"])
                           if diag and diag.get("stage") else "no tracking events"),
        "flags": [{"code": f["code"], "reason": f["reason"], "owner": f["owner"], "evidence": f["evidence"]}
                  for f in (diag or {}).get("flags", [])],
        "last_events": [{"time": e["time"], "milestone": e["milestone"], "location": e["location"],
                         "ref": e["ref"], "provenance": e["provenance"]} for e in last_events],
        "unknowns": (diag or {}).get("unknowns", []),
        "suggested_next_action": bottleneck.get("action"),
        "partner_to_contact": bottleneck.get("owner"),
        "draft_replies": drafts,
    }
