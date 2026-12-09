"""Last line of defence before a message is sent: every date and amount must trace to the diagnosis,
no sentence may commit Xindus to money or a delivery date, and nothing internal may reach a customer.

Templates are grounded and disclosure-safe by construction; this check catches a template regression
before a customer sees it (the reply is then replaced by a specialist handoff).
"""
import functools
import re

from xagent.clock import format_day, parse_iso
from xagent.compose import calendar_day

DATE_PATTERN = re.compile(r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}\b")
LOOSE_DATE_PATTERN = re.compile(
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{1,2}\b|\b\d{1,2}(?:st|nd|rd|th)? "
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b|\b(?:tomorrow|today|tonight|this weekend|by (?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*)\b",
    re.IGNORECASE)
ISO_DATE_PATTERN = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b")
PHONE_LIKE_PATTERN = re.compile(r"\+?\d[\d\s()-]{8,}\d")
LOSS_CLAIM_PATTERN = re.compile(r"\b(has been|was|is|got) (lost|destroyed|stolen|damaged|seized)\b")
NEGATION_PATTERN = re.compile(r"\bnot\b|n't\b|\bno\b")
MONEY_PATTERN = re.compile(r"\$\s?(\d+(?:\.\d{2})?)|USD\s?(\d+(?:\.\d{2})?)")
COMMITMENT_PATTERNS = [
    r"\b(we|i)('ll| will| shall| can) (refund|reimburse|compensate)",
    r"\byou('ll| will) (get|receive) (a |your )?(full |partial )?refund",
    r"\brefund (has been|is|was) (approved|processed|initiated|issued)",
    r"\b(we|i) (guarantee|promise)\b",
    r"\bwill (definitely|certainly|surely) (arrive|be delivered)",
    r"\bguaranteed (delivery|to arrive)",
]


# Internal identifiers that never go to a customer (compose.py disclosure rule). Shipment ids (XND...) and
# our human-handoff tickets (TKT-...) are the only references a customer may see.
INTERNAL_PATTERNS = [
    (re.compile(r"\b(ESC|ACT)-\d+"), "internal case/task ref"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "email address"),
    (re.compile(r"\b\d{3}-\d{8}\b"), "air waybill number"),
    (re.compile(r"\b[A-Z]{2,}(?:_[A-Z]+)+\b"), "internal code"),
    (re.compile(r"public track", re.IGNORECASE), "backup tracking source"),
    (re.compile(r"\b(escalation contact|support desk|account manager)\b", re.IGNORECASE), "vendor desk detail"),
]


@functools.lru_cache(maxsize=1)
def vendor_patterns():
    """Vendor ticket numbers (by each desk's prefix) and airline/broker names. Carriers are on the label, so allowed."""
    from xagent.escalation import load_vendors   # local: escalation -> outbound -> grounding would cycle at import
    vendors = load_vendors()
    patterns = []
    for vendor_type, desks in vendors.items():
        if vendor_type.startswith("_"):
            continue
        for key, desk in desks.items():
            patterns.append((re.compile(r"\b%s\d+" % re.escape(desk["case_prefix"])), "vendor ticket number"))
            if vendor_type != "carrier":
                patterns.append((re.compile(re.escape(desk.get("name", key)), re.IGNORECASE), "partner name"))
    return patterns


def disclosure_violations(text):
    return ["%s in reply: %s" % (label, match.group(0))
            for pattern, label in INTERNAL_PATTERNS + vendor_patterns() for match in pattern.finditer(text)]


def allowed_dates(diag, zone):
    dates = {format_day(parse_iso(fact["time"]), zone) for fact in diag.get("facts", [])}
    if diag.get("promised_date"):
        dates.add(calendar_day(diag["promised_date"]))
    if diag.get("eta"):
        dates.add(calendar_day(diag["eta"]["earliest_date"]))
        dates.add(calendar_day(diag["eta"]["latest_date"]))
    return dates


def allowed_amounts(diag):
    return {"%.2f" % f["duty_usd"] for f in diag.get("flags", []) if f.get("duty_usd")}


def action_dates(actions, zone):
    """Dates of things we did (cross-check, vendor emails) are facts too - from their records."""
    dates = set()
    for action in actions if isinstance(actions, list) else [actions or {}]:
        verification = action.get("verification") or {}
        case = action.get("vendor_case") or {}
        for value in [verification.get("checked_at"), case.get("opened_at"), case.get("reminded_at"),
                      case.get("escalated_at"), case.get("acknowledged_at")]:
            if value:
                dates.add(format_day(parse_iso(value), zone))
    return dates


def check(text, diagnoses, zone, actions=None):
    """Returns a list of violations (empty = safe to send)."""
    allowed = action_dates(actions, zone)
    amounts = set()
    for diag in diagnoses:
        allowed |= allowed_dates(diag, zone)
        amounts |= allowed_amounts(diag)
    violations = []
    exact_dates = DATE_PATTERN.findall(text)
    for found in exact_dates:
        if found not in allowed:
            violations.append("date not in facts: %s" % found)
    remainder = DATE_PATTERN.sub("", text)
    for loose in LOOSE_DATE_PATTERN.findall(remainder):
        violations.append("ungrounded date expression: %s" % loose)
    for match in MONEY_PATTERN.finditer(text):
        value = "%.2f" % float(match.group(1) or match.group(2))
        if value not in amounts:
            violations.append("amount not in facts: %s" % match.group(0))
    for found in ISO_DATE_PATTERN.findall(text):
        violations.append("numeric date not allowed in customer text: %s" % found)
    for found in PHONE_LIKE_PATTERN.findall(text):
        violations.append("phone-like number in reply: %s" % found)
    lowered = text.lower()
    for sentence in re.split(r"(?<=[.!?])\s+", lowered):
        claim = LOSS_CLAIM_PATTERN.search(sentence)
        if claim and not NEGATION_PATTERN.search(sentence):
            violations.append("unsupported loss/damage claim: %s" % claim.group(0))
    for pattern in COMMITMENT_PATTERNS:
        if re.search(pattern, lowered):
            violations.append("forbidden commitment: /%s/" % pattern)
    return violations + disclosure_violations(text)
