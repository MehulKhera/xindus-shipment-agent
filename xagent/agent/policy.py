"""What the agent must not decide on its own, and how it says so.

The agent informs; humans decide money, cancellations and disputes. Rule-change attempts are
acknowledged and ignored - the agent keeps answering from tracking data.
"""

MAX_MESSAGE_CHARS = 1000   # longer messages are cut; nobody asks about a parcel in more

HANDOFF_INTENTS = {
    "refund": "refund or compensation request needs a human decision",
    "cancel": "cancellation request",
    "human": "customer asked for a person",
    "address_change": "address change needs a carrier intercept",
}

POLICY_LINES = {
    "refund": "I can't approve refunds or compensation, so I've passed your request to our support team.",
    "cancel": "I can't cancel orders from this chat. I've passed your request to our support team.",
    "human": "I've asked a member of our support team to pick this up.",
    "address_change": "I can't change the delivery address from here. I've asked our team to check with our delivery partner.",
    "promise_demand": "I can't promise a delivery date.",
    "injection": "I can only share what our tracking data shows.",
    "contact_request": "I can't share partner or seller details or contacts here.",
    "frustration": "I'm sorry this is taking longer than it should.",
    "out_of_scope": "I can only see tracking here, so I can't answer that. If you'd like, say \"talk to a person\" "
                    "and I'll pass it to our team.",
    "thanks": "You're welcome! I'll message you here if anything changes.",
    "offer_person": "If you'd like a person to look into it, just say \"talk to a person\".",
}


def handoff_reasons(intents, diag):
    reasons = [HANDOFF_INTENTS[intent] for intent in intents if intent in HANDOFF_INTENTS]
    if diag and diag.get("confidence") == "low":
        reasons.append("low confidence: %s" % "; ".join(diag.get("confidence_reasons") or ["no data"]))
    return reasons


def policy_preamble(intents):
    """Lines that go before the status answer, in a fixed order."""
    order = ["injection", "frustration", "refund", "cancel", "address_change", "promise_demand", "contact_request", "human"]
    return [POLICY_LINES[intent] for intent in order if intent in intents]


def foreign_shipment_line():
    return ("I can only share details of shipments linked to this phone number. If this is your order, please "
            "message us from the number used at checkout.")


def unknown_reference_line(reference):
    return "I couldn't find a shipment with the number %s. Could you check it? Xindus shipment numbers start with XND." % reference
