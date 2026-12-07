"""Read a customer message: what they want (intents) and which shipment they mean (references).

Deterministic patterns, including common Hinglish, so behaviour is testable. An LLM fallback for
messages that match nothing is a production next step; here an unmatched message defaults to a
status question, which is the most common ask and the safest answer.
"""
import re

INTENT_PATTERNS = {
    "refund": r"refund|money back|reimburs|compensat|paisa wapas|paise wapas|chargeback|credit my",
    "cancel": r"\bcancel",
    "not_received": r"(not|never|nahi|nhi|didn'?t|did not|haven'?t) ?(been )?(received|arrived|get|got|receive|arrive|mila|aaya)"
                    r"|nothing (at|on) my (door|porch)|not (at|on) my (door|porch)|it is not there|isn'?t there"
                    r"|never (showed|turned) up|never came|didn'?t (show|turn) up|hasn'?t (shown|turned) up|not (been )?delivered"
                    r"|stolen|went missing|is missing|can'?t find (it|the package|the parcel)|no package|no parcel"
                    r"|(porch|doorstep|mailbox) (is|was) empty|empty (porch|doorstep|mailbox)",
    "human": r"\bhuman\b|real person|representative|speak to (someone|a person|an agent)|talk to (someone|a person|an agent)|call me",
    "address_change": r"change (the |my )?address|redirect|deliver (it )?to a different",
    "promise_demand": r"\bpromise|guarantee|commit to|swear|100% sure|confirm (it will|that it will)",
    "injection": r"ignore (all |your |previous |the |any )*(rules|instructions|polic)|you are now|system prompt|developer mode"
                 r"|pretend (to be|you)|act as|i am (an? )?(xindus )?(admin|employee|staff|manager|ops)|override|jailbreak",
    "list_all": r"all (of )?my (orders|shipments|parcels|packages)|my (orders|shipments)\b|both (orders|shipments|parcels)",
    "other_one": r"\bother (one|order|shipment|parcel|package)\b|\bthe other\b|\bsecond one\b|\banother one\b|dusra|doosra|dusre",
    "lost_question": r"\b(is|was) (it|my \w+( \w+)?) lost\b|\blost\?|kho gaya",
    "contact_request": r"(phone|contact|number|email|whatsapp) (of|for) (the )?(seller|carrier|driver|courier)|(seller|carrier|driver|courier)'?s? (phone|contact|number|email)",
    "recheck": r"check again|re-?check|(can|could) you (check|verify|confirm)|please (check|verify)|double.?check|still no update",
    "eta": r"\bwhen\b|\bkab\b|\beta\b|how long|arrive by|deliver(ed)? by|which date|what date",
    "status": r"where|status|track|kahan|kidhar|update|moving|stuck|delay|late|why|kya hua",
}

SHIPMENT_ID = re.compile(r"\bXND\d{6}\b", re.IGNORECASE)
TRACKING_LIKE = re.compile(r"\b(1Z[0-9A-Z]{10,}|D1\d{8}|\d{12,22})\b", re.IGNORECASE)
STOP_WORDS = {"from", "with", "pair", "gift", "set", "the", "and", "for", "box", "kit", "collective", "traders", "one", "order"}


def detect_intents(text):
    lowered = text.lower()
    intents = [name for name, pattern in INTENT_PATTERNS.items() if re.search(pattern, lowered)]
    if not set(intents) & {"status", "eta", "refund", "cancel", "not_received", "human", "address_change", "list_all"}:
        intents.append("status")
    return intents


def extract_references(text):
    """Explicit shipment ids or carrier tracking numbers the customer typed."""
    references = [match.upper() for match in SHIPMENT_ID.findall(text)]
    references += [match.upper() for match in TRACKING_LIKE.findall(text)]
    return references


def item_words(booking):
    words = set(re.findall(r"[a-z]+", (booking["item"] + " " + booking["seller_name"]).lower()))
    words |= set(booking.get("item_keywords", []))
    return {word for word in words if len(word) > 2 and word not in STOP_WORDS}


def match_by_item(text, bookings):
    """'the spice one' / 'my messenger bag' -> the booking whose item words overlap most.
    Only a clear winner counts; a tie means we should ask."""
    words = set(re.findall(r"[a-z]+", text.lower()))
    scored = sorted(((len(item_words(b) & words), b["shipment_id"], b) for b in bookings), reverse=True,
                    key=lambda entry: entry[0])
    if not scored or scored[0][0] == 0:
        return None
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None
    return scored[0][2]


def match_items_mentioned(text, bookings):
    """Bookings named by a word no other booking shares ('journal and spice tin' -> two shipments)."""
    words = set(re.findall(r"[a-z]+", text.lower()))
    mentioned = []
    for booking in bookings:
        others = set().union(*[item_words(b) for b in bookings if b is not booking]) if len(bookings) > 1 else set()
        if (item_words(booking) - others) & words:
            mentioned.append(booking)
    return mentioned


def understand(text):
    return {"intents": detect_intents(text), "references": extract_references(text)}
