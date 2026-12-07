"""Last line of defence before a message is sent: every date and amount must trace to the diagnosis,
and no sentence may commit Xindus to money or a delivery date.

Templates are grounded by construction; this check matters most when an LLM rewords a draft.
"""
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
    return violations
