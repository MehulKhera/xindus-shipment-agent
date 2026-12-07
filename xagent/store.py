"""SQLite store: raw records, canonical events, feed health, pipeline runs, last-good diagnoses, alert log.

Why SQLite: idempotency comes from a UNIQUE constraint instead of hand-rolled bookkeeping, and the
checkpoint (last good diagnosis per shipment) survives crashes. Swap for Postgres in production.
"""
import hashlib
import json
import os
import sqlite3

from xagent.clock import now_utc, to_iso

DEFAULT_DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "xindus.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    channel TEXT NOT NULL,              -- webhook | api_pull | public_tracker | internal
    received_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,               -- ingested | quarantined
    error TEXT
);
CREATE TABLE IF NOT EXISTS events (
    source TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    shipment_id TEXT NOT NULL,
    milestone TEXT NOT NULL,
    event_time TEXT NOT NULL,
    location TEXT,
    detail TEXT,
    provenance TEXT,
    payload_hash TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    raw_id INTEGER,
    PRIMARY KEY (source, source_event_id, shipment_id)
);
CREATE INDEX IF NOT EXISTS events_by_shipment ON events (shipment_id, event_time);
CREATE TABLE IF NOT EXISTS event_revisions (
    source TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    shipment_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (source, source_event_id, shipment_id, payload_hash)
);
CREATE TABLE IF NOT EXISTS outbound_tasks (
    task_id TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL,
    audience TEXT NOT NULL,             -- seller | airline | broker | carrier | consumer
    reason TEXT NOT NULL,               -- flag code that triggered it
    message TEXT NOT NULL,
    status TEXT NOT NULL,               -- queued (a dispatcher would move it to sent / failed)
    created_at TEXT NOT NULL,
    UNIQUE (shipment_id, audience, reason)
);
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id TEXT PRIMARY KEY,
    shipment_id TEXT,
    created_at TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS emails (
    email_id TEXT PRIMARY KEY,
    direction TEXT NOT NULL,            -- out | in
    case_id TEXT,
    to_addr TEXT,
    from_addr TEXT,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    at TEXT NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS vendor_cases (
    case_id TEXT PRIMARY KEY,           -- our reference, e.g. ESC-0001 (in every email subject)
    shipment_id TEXT NOT NULL,
    vendor_type TEXT NOT NULL,          -- carrier | airline | broker
    vendor_name TEXT NOT NULL,
    issue TEXT NOT NULL,                -- flag code that triggered it
    status TEXT NOT NULL,               -- email_sent | acknowledged | reminded | escalated | resolved
    vendor_case_ref TEXT,               -- their ticket number, parsed from their reply
    opened_at TEXT NOT NULL,
    acknowledged_at TEXT,
    reminded_at TEXT,
    escalated_at TEXT,
    resolved_at TEXT,
    resolution TEXT,
    last_event_at_open TEXT,            -- our latest event when the case was opened (movement = newer)
    verification TEXT NOT NULL          -- the cross-check that justified it (JSON)
);
CREATE TABLE IF NOT EXISTS feed_status (
    source TEXT PRIMARY KEY,
    last_success_at TEXT,
    last_attempt_at TEXT,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS pipeline_runs (
    run_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,               -- ok | partial | failed
    started_at TEXT NOT NULL,
    finished_at TEXT,
    detail TEXT,
    PRIMARY KEY (run_id, stage)
);
CREATE TABLE IF NOT EXISTS diagnoses (
    shipment_id TEXT PRIMARY KEY,       -- last GOOD diagnosis per shipment = the checkpoint
    run_id TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    events_watermark TEXT,              -- latest event last_seen_at included in this diagnosis
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts_sent (
    shipment_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (shipment_id, reason)
);
"""


def connect(path=None):
    path = path or os.environ.get("XAGENT_DB", DEFAULT_DB)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def reset(path=None):
    path = path or os.environ.get("XAGENT_DB", DEFAULT_DB)
    if os.path.exists(path):
        os.remove(path)


# ---- raw records ---------------------------------------------------------------------------

def save_raw(conn, source, channel, received_at, payload, status, error=None):
    cursor = conn.execute(
        "INSERT INTO raw_records (source, channel, received_at, payload, status, error) VALUES (?,?,?,?,?,?)",
        (source, channel, received_at, json.dumps(payload, sort_keys=True), status, error))
    return cursor.lastrowid


def quarantined(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM raw_records WHERE status = 'quarantined'")]


# ---- events --------------------------------------------------------------------------------

def payload_hash(ev):
    material = json.dumps([ev["milestone"], ev["event_time"], ev["location"], ev["detail"]], sort_keys=True)
    return hashlib.sha1(material.encode()).hexdigest()


def upsert_event(conn, ev, seen_at, raw_id=None):
    """Idempotent write. Returns 'new', 'duplicate' or 'corrected'.

    Same partner id + same content  -> duplicate (retry storm, webhook + pull overlap).
    Same partner id + new content   -> correction: keep the latest revision, bump the counter.
    """
    digest = payload_hash(ev)
    key = (ev["source"], ev["source_event_id"], ev["shipment_id"])
    existing = conn.execute(
        "SELECT payload_hash, revision FROM events WHERE source=? AND source_event_id=? AND shipment_id=?", key
    ).fetchone()
    seen_before = conn.execute(
        "SELECT 1 FROM event_revisions WHERE source=? AND source_event_id=? AND shipment_id=? AND payload_hash=?",
        key + (digest,)).fetchone()
    conn.execute("INSERT OR IGNORE INTO event_revisions VALUES (?,?,?,?,?)", key + (digest, seen_at))
    if existing is not None and seen_before:
        # Same content as the current revision, or a late retry of a revision already superseded:
        # either way it must not undo a correction.
        return "duplicate"
    if existing is None:
        conn.execute(
            "INSERT INTO events (source, source_event_id, shipment_id, milestone, event_time, location, detail,"
            " provenance, payload_hash, revision, first_seen_at, last_seen_at, raw_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,1,?,?,?)",
            key + (ev["milestone"], ev["event_time"], ev["location"], json.dumps(ev["detail"], sort_keys=True),
                   ev["provenance"], digest, seen_at, seen_at, raw_id))
        return "new"
    conn.execute(
        "UPDATE events SET milestone=?, event_time=?, location=?, detail=?, provenance=?, payload_hash=?,"
        " revision=revision+1, last_seen_at=?, raw_id=? WHERE source=? AND source_event_id=? AND shipment_id=?",
        (ev["milestone"], ev["event_time"], ev["location"], json.dumps(ev["detail"], sort_keys=True),
         ev["provenance"], digest, seen_at, raw_id) + key)
    return "corrected"


def events_for(conn, shipment_id):
    rows = conn.execute("SELECT * FROM events WHERE shipment_id=? ORDER BY event_time, source", (shipment_id,))
    events = []
    for row in rows:
        ev = dict(row)
        ev["detail"] = json.loads(ev["detail"] or "{}")
        ev["event_ref"] = "%s:%s" % (ev["source"], ev["source_event_id"])
        events.append(ev)
    return events


# ---- feed health ---------------------------------------------------------------------------

def record_feed_attempt(conn, source, ok, error=None, at=None):
    at = at or to_iso(now_utc())
    conn.execute("INSERT OR IGNORE INTO feed_status (source) VALUES (?)", (source,))
    if ok:
        conn.execute("UPDATE feed_status SET last_attempt_at=?, last_success_at=?, last_error=NULL WHERE source=?",
                     (at, at, source))
    else:
        conn.execute("UPDATE feed_status SET last_attempt_at=?, last_error=? WHERE source=?", (at, error, source))


def feed_health(conn):
    return {row["source"]: dict(row) for row in conn.execute("SELECT * FROM feed_status")}


# ---- pipeline runs -------------------------------------------------------------------------

def start_stage(conn, run_id, stage):
    conn.execute("INSERT OR REPLACE INTO pipeline_runs (run_id, stage, status, started_at) VALUES (?,?,?,?)",
                 (run_id, stage, "running", to_iso(now_utc())))
    conn.commit()


def finish_stage(conn, run_id, stage, status, detail):
    conn.execute("UPDATE pipeline_runs SET status=?, finished_at=?, detail=? WHERE run_id=? AND stage=?",
                 (status, to_iso(now_utc()), json.dumps(detail, sort_keys=True), run_id, stage))
    conn.commit()


def pipeline_history(conn, limit=20):
    return [dict(row) for row in conn.execute(
        "SELECT * FROM pipeline_runs ORDER BY started_at DESC, stage LIMIT ?", (limit,))]


# ---- diagnoses (checkpoint) ----------------------------------------------------------------

def save_diagnosis(conn, diagnosis, run_id, watermark):
    conn.execute(
        "INSERT OR REPLACE INTO diagnoses (shipment_id, run_id, rule_version, computed_at, events_watermark, body)"
        " VALUES (?,?,?,?,?,?)",
        (diagnosis["shipment_id"], run_id, diagnosis["rule_version"], diagnosis["computed_at"], watermark,
         json.dumps(diagnosis, sort_keys=True)))


def load_diagnosis(conn, shipment_id):
    row = conn.execute("SELECT body FROM diagnoses WHERE shipment_id=?", (shipment_id,)).fetchone()
    return json.loads(row["body"]) if row else None


def load_all_diagnoses(conn):
    return [json.loads(row["body"]) for row in conn.execute("SELECT body FROM diagnoses ORDER BY shipment_id")]


def events_watermark(conn, shipment_id):
    row = conn.execute("SELECT MAX(last_seen_at) AS mark FROM events WHERE shipment_id=?", (shipment_id,)).fetchone()
    return row["mark"]


# ---- alert log -----------------------------------------------------------------------------

def last_alert(conn, shipment_id, reason):
    row = conn.execute("SELECT sent_at FROM alerts_sent WHERE shipment_id=? AND reason=?",
                       (shipment_id, reason)).fetchone()
    return row["sent_at"] if row else None


def record_alert(conn, shipment_id, reason, sent_at):
    conn.execute("INSERT OR REPLACE INTO alerts_sent (shipment_id, reason, sent_at) VALUES (?,?,?)",
                 (shipment_id, reason, sent_at))


def clear_alerts_except(conn, shipment_id, active_reasons):
    """Recovery suppression: once a problem clears, forget it so a recurrence alerts again."""
    placeholders = ",".join("?" * len(active_reasons)) or "''"
    conn.execute("DELETE FROM alerts_sent WHERE shipment_id=? AND reason NOT IN (%s)" % placeholders,
                 (shipment_id,) + tuple(active_reasons))


# ---- outbound tasks and tickets (what the agent says it did must exist here) ---------------

def queue_task(conn, shipment_id, audience, reason, message, created_at):
    """Idempotent: asking twice about the same problem reuses the open task."""
    existing = find_task(conn, shipment_id, audience, reason)
    if existing:
        return existing
    count = conn.execute("SELECT COUNT(*) FROM outbound_tasks").fetchone()[0]
    task_id = "ACT-%04d" % (count + 1)
    conn.execute("INSERT INTO outbound_tasks VALUES (?,?,?,?,?,?,?)",
                 (task_id, shipment_id, audience, reason, message, "queued", created_at))
    conn.commit()
    return task_id


def find_task(conn, shipment_id, audience, reason):
    row = conn.execute("SELECT task_id FROM outbound_tasks WHERE shipment_id=? AND audience=? AND reason=?",
                       (shipment_id, audience, reason)).fetchone()
    return row["task_id"] if row else None


def outbound_tasks(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM outbound_tasks ORDER BY task_id")]


def save_ticket(conn, ticket, created_at):
    count = conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
    ticket["ticket_id"] = "TKT-%04d" % (count + 1)
    conn.execute("INSERT INTO tickets VALUES (?,?,?,?)",
                 (ticket["ticket_id"], ticket.get("shipment_id"), created_at, json.dumps(ticket, sort_keys=True)))
    conn.commit()
    return ticket["ticket_id"]


def load_ticket(conn, ticket_id):
    row = conn.execute("SELECT body FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
    return json.loads(row["body"]) if row else None


# ---- emails and vendor cases ---------------------------------------------------------------

def next_id(conn, table, column, prefix):
    count = conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
    return "%s-%04d" % (prefix, count + 1)


def save_email(conn, direction, subject, body, at, case_id=None, to_addr=None, from_addr=None):
    email_id = next_id(conn, "emails", "email_id", "EML")
    conn.execute("INSERT INTO emails (email_id, direction, case_id, to_addr, from_addr, subject, body, at) VALUES (?,?,?,?,?,?,?,?)",
                 (email_id, direction, case_id, to_addr, from_addr, subject, body, at))
    return email_id


def unprocessed_inbound(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM emails WHERE direction='in' AND processed=0 ORDER BY at")]


def mark_processed(conn, email_id):
    conn.execute("UPDATE emails SET processed=1 WHERE email_id=?", (email_id,))


def emails(conn, case_id=None):
    if case_id:
        return [dict(r) for r in conn.execute("SELECT * FROM emails WHERE case_id=? ORDER BY at, email_id", (case_id,))]
    return [dict(r) for r in conn.execute("SELECT * FROM emails ORDER BY at, email_id")]


def open_case_for(conn, shipment_id, vendor_name, issue):
    row = conn.execute("SELECT * FROM vendor_cases WHERE shipment_id=? AND vendor_name=? AND issue=? AND status != 'resolved'",
                       (shipment_id, vendor_name, issue)).fetchone()
    return case_row(row)


def latest_case_for_shipment(conn, shipment_id):
    row = conn.execute("SELECT * FROM vendor_cases WHERE shipment_id=? ORDER BY opened_at DESC, case_id DESC LIMIT 1",
                       (shipment_id,)).fetchone()
    return case_row(row)


def cases_for_shipment(conn, shipment_id):
    return [case_row(r) for r in conn.execute("SELECT * FROM vendor_cases WHERE shipment_id=? ORDER BY case_id",
                                              (shipment_id,))]


def open_cases(conn):
    return [case_row(r) for r in conn.execute("SELECT * FROM vendor_cases WHERE status != 'resolved' ORDER BY case_id")]


def get_case(conn, case_id):
    return case_row(conn.execute("SELECT * FROM vendor_cases WHERE case_id=?", (case_id,)).fetchone())


def case_row(row):
    if row is None:
        return None
    case = dict(row)
    case["verification"] = json.loads(case["verification"])
    return case


def insert_case(conn, case):
    case_id = next_id(conn, "vendor_cases", "case_id", "ESC")
    conn.execute(
        "INSERT INTO vendor_cases (case_id, shipment_id, vendor_type, vendor_name, issue, status, opened_at,"
        " last_event_at_open, verification) VALUES (?,?,?,?,?,?,?,?,?)",
        (case_id, case["shipment_id"], case["vendor_type"], case["vendor_name"], case["issue"], "email_sent",
         case["opened_at"], case["last_event_at_open"], json.dumps(case["verification"], sort_keys=True)))
    return case_id


def update_case(conn, case_id, **fields):
    assignments = ", ".join("%s=?" % key for key in fields)
    conn.execute("UPDATE vendor_cases SET %s WHERE case_id=?" % assignments, tuple(fields.values()) + (case_id,))
