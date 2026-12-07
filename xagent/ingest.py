"""Ingestion: raw partner record -> adapter -> idempotent event write. Bad records are quarantined, never fatal.

The same function serves every channel (webhook replay, daily API pull, live chat refresh, public
tracker), so there is exactly one path from partner data to the timeline.
"""
import json
import os
from collections import Counter

from xagent import feeds, mockdata, store
from xagent.clock import now_utc, to_iso


def load_manifest():
    return mockdata.load_json("manifest.json")


def build_indexes(manifest):
    by_mawb, by_tracking = {}, {}
    for booking in manifest:
        by_mawb.setdefault(booking["mawb"], []).append(booking)
        by_tracking[booking["carrier_tracking"]] = booking
    return {
        "by_id": {booking["shipment_id"]: booking for booking in manifest},
        "by_mawb": by_mawb,
        "by_tracking": by_tracking,
    }


def normalize(source, payload, indexes):
    if source == "airline":
        return feeds.parse_airline(payload, indexes["by_mawb"])
    if source == "broker":
        return feeds.parse_broker(payload, indexes["by_id"])
    if source == "carrier":
        return feeds.parse_carrier(payload, indexes["by_tracking"])
    if source == "public_tracker":
        return feeds.parse_public_tracker(payload, indexes["by_tracking"])
    raise feeds.ParseError("unknown source %r" % source)


def ingest_record(conn, source, channel, received_at, payload, indexes, counts):
    """Store the raw record, then its canonical events. Returns the shipment ids touched."""
    try:
        events = normalize(source, payload, indexes)
    except (feeds.ParseError, KeyError, ValueError, TypeError, AttributeError) as error:
        # Any record an adapter cannot read is quarantined for a human, never guessed and never fatal.
        store.save_raw(conn, source, channel, received_at, payload, "quarantined", "%s: %s" % (type(error).__name__, error))
        counts["quarantined"] += 1
        return set()
    raw_id = store.save_raw(conn, source, channel, received_at, payload, "ingested")
    touched = set()
    for ev in events:
        outcome = store.upsert_event(conn, ev, received_at, raw_id)
        counts[outcome] += 1
        if outcome != "duplicate":
            touched.add(ev["shipment_id"])
    return touched


def ingest_internal_events(conn, events, received_at, counts):
    """Events from Xindus's own systems (pickup scan, support CRM claims) - already canonical."""
    for ev in events:
        counts[store.upsert_event(conn, ev, received_at)] += 1


def replay_webhook_stream(conn, manifest=None):
    """Replay the recorded partner stream in arrival order, plus internal pickup and claim events."""
    manifest = manifest or load_manifest()
    indexes = build_indexes(manifest)
    counts = Counter()
    seen_at = to_iso(now_utc())
    ingest_internal_events(conn, [feeds.pickup_event(booking) for booking in manifest], seen_at, counts)
    claims = mockdata.load_json("consumer_claims.json")
    ingest_internal_events(conn, [feeds.consumer_claim_event(claim) for claim in claims], seen_at, counts)

    with open(os.path.join(mockdata.MOCK_DIR, "webhook_stream.jsonl")) as handle:
        for line in handle:
            delivery = json.loads(line)
            counts["received"] += 1
            ingest_record(conn, delivery["source"], "webhook", delivery["received_at"], delivery["payload"],
                          indexes, counts)
            store.record_feed_attempt(conn, delivery["source"], ok=True, at=delivery["received_at"])
    conn.commit()
    return dict(counts)
