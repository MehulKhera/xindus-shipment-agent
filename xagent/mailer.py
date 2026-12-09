"""Email transport: every outbound email is stored (the outbox is the audit trail), then handed to the
transport. The prototype transport is a mock vendor help desk; a real SMTP/SES transport would replace
`deliver` and nothing else.

Mock desks behave like real ones: some auto-reply at once with a ticket number in their own format
(config/vendors.json case_ref_pattern), some never acknowledge - which is what the daily follow-up
job exists for.
"""
import hashlib
import logging

from xagent import store

FROM_ADDRESS = "shipment-escalations@xindus.example"
log = logging.getLogger("xagent.mailer")


class TransportError(Exception):
    pass


def send_email(conn, to_addr, subject, body, at, case_id, vendor):
    """Store the email as queued, hand it to the transport, record the outcome. Returns (email_id, sent).
    'sent' means the transport accepted it; callers only record an action as done when it was sent."""
    email_id = store.save_email(conn, "out", subject, body, at, case_id, to_addr, FROM_ADDRESS)
    sent = attempt(conn, email_id, to_addr, subject, at, case_id, vendor)
    conn.commit()
    return email_id, sent


def retry(conn, email, vendor):
    """Re-attempt a failed outbound email (the daily job does this)."""
    sent = attempt(conn, email["email_id"], email["to_addr"], email["subject"], email["at"], email["case_id"], vendor)
    conn.commit()
    return sent


def attempt(conn, email_id, to_addr, subject, at, case_id, vendor):
    try:
        deliver(conn, to_addr, subject, at, case_id, vendor)
    except (TransportError, OSError) as error:
        store.set_delivery(conn, email_id, "failed")
        log.warning("email not delivered: email=%s case=%s to=%s error=%r", email_id, case_id, to_addr, error)
        return False
    store.set_delivery(conn, email_id, "sent")
    return True


def deliver(conn, to_addr, subject, at, case_id, vendor):
    """Mock transport + vendor help desk. `transport_down` simulates SMTP refusing the message;
    auto-acknowledging desks reply with a ticket number for new requests."""
    if vendor.get("transport_down"):
        raise TransportError("mock transport refused the message")
    if not vendor.get("auto_ack") or subject.startswith("Re:") or "REMINDER" in subject or "ESCALATION" in subject:
        return
    number = int(hashlib.sha1((case_id + to_addr).encode()).hexdigest()[:6], 16)
    vendor_ref = "%s%06d" % (vendor["case_prefix"], number % 1000000)
    reply = auto_ack_text(vendor["case_ref_pattern"], vendor_ref)
    store.save_email(conn, "in", "Re: " + subject, reply, at, case_id, FROM_ADDRESS, to_addr)


def auto_ack_text(pattern, vendor_ref):
    """Render the desk's acknowledgement using the same wording its pattern parses."""
    label = pattern.split("(")[0].replace("\\", "")
    return ("Thank you for contacting us. Your request has been logged.\n%s%s\n"
            "Our team will respond within 24-48 hours." % (label, vendor_ref))
