"""Email transport: every outbound email is stored (the outbox is the audit trail), then handed to the
transport. The prototype transport is a mock vendor help desk; a real SMTP/SES transport would replace
`deliver` and nothing else.

Mock desks behave like real ones: some auto-reply at once with a ticket number in their own format
(config/vendors.json case_ref_pattern), some never acknowledge - which is what the daily follow-up
job exists for.
"""
import hashlib

from xagent import store

FROM_ADDRESS = "shipment-escalations@xindus.example"


def send_email(conn, to_addr, subject, body, at, case_id, vendor):
    email_id = store.save_email(conn, "out", subject, body, at, case_id, to_addr, FROM_ADDRESS)
    deliver(conn, to_addr, subject, at, case_id, vendor)
    conn.commit()
    return email_id


def deliver(conn, to_addr, subject, at, case_id, vendor):
    """Mock vendor help desk. Auto-acknowledging desks reply with a ticket number for new requests."""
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
