"""Web front end for the agent: a thin JSON layer over the same functions the CLI uses.

  python3 web/server.py            -> http://localhost:8765

Stdlib only (http.server). One SQLite connection, one request at a time: this is a demo console, not a
production server. Everything the UI shows comes from the store - the evidence panel reads the same
diagnosis, events, vendor cases and emails the agent's reply was built from.
"""
import json
import os
import sys
import uuid
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("XAGENT_DB", os.path.join(ROOT, "data", "web.db"))

from xagent import alerts, diagnosis, ingest, mockdata, pipeline, store  # noqa: E402
from xagent import milestones as M  # noqa: E402
from xagent.agent.chat import ChatSession  # noqa: E402
from xagent.clock import DEFAULT_NOW, now_utc, parse_iso, to_iso  # noqa: E402

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css", ".js": "application/javascript",
                 ".svg": "image/svg+xml"}
# Six steps a customer recognises; each canonical milestone maps to one of them.
JOURNEY = [
    ("Picked up", [M.PICKED_UP]),
    ("Export customs", [M.EXPORT_FILED, M.EXPORT_CLEARED]),
    ("In flight", [M.DEPARTED_ORIGIN, M.ARRIVED_TRANSIT, M.DEPARTED_TRANSIT, M.ARRIVED_DESTINATION]),
    ("US customs", [M.IMPORT_HOLD, M.IMPORT_CLEARED]),
    ("With carrier", [M.HANDED_TO_CARRIER, M.IN_TRANSIT, M.OUT_FOR_DELIVERY]),
    ("Delivered", [M.DELIVERED]),
]

STATE = {"conn": None, "sessions": {}}


# ---- demo world ------------------------------------------------------------------------------

def reset_world():
    """Fresh world as the webhooks left it: diagnosed, but the morning job hasn't run, so the agent
    itself has to cross-check and escalate when a customer asks."""
    if STATE["conn"]:
        STATE["conn"].close()
    os.environ["XAGENT_NOW"] = DEFAULT_NOW
    store.reset()
    mockdata.generate()
    conn = store.connect()
    ingest.replay_webhook_stream(conn)
    pipeline.diagnose_all_from_store(conn)
    STATE.update(conn=conn, sessions={})


def manifest_by_id():
    return {b["shipment_id"]: b for b in ingest.load_manifest()}


def customers():
    with open(os.path.join(mockdata.MOCK_DIR, "customers.json")) as handle:
        return json.load(handle)


def journey_step(stage):
    for index, (_, milestones) in enumerate(JOURNEY):
        if stage in milestones:
            return index
    return -1


def shipment_card(booking, diag):
    flag = diag["flags"][0] if diag and diag.get("flags") else None
    stage = diag.get("stage") if diag else None
    return {
        "shipment_id": booking["shipment_id"], "item": booking["item"], "seller": booking["seller_name"],
        "carrier": booking["carrier"], "route": " → ".join([booking["legs"][0]["from"]] + [l["to"] for l in booking["legs"]]),
        "stage": stage, "stage_label": M.CUSTOMER_LABEL.get(stage, "no updates yet"),
        "journey_step": journey_step(stage), "flag": flag["code"] if flag else None,
        "promise": diag["promise"] if diag else None,
    }


def customer_shipments(phone):
    conn = STATE["conn"]
    return [shipment_card(b, store.load_diagnosis(conn, b["shipment_id"]))
            for b in ingest.load_manifest() if b["customer_phone"] == phone]


def evidence(shipment_id):
    """Everything behind an answer: diagnosis, every event with its source, vendor cases + emails, tasks."""
    conn = STATE["conn"]
    booking = manifest_by_id()[shipment_id]
    diag = store.load_diagnosis(conn, shipment_id)
    events = [{"milestone": e["milestone"], "label": M.CUSTOMER_LABEL.get(e["milestone"], e["milestone"]),
               "time": e["event_time"], "source": e["source"], "ref": "%s:%s" % (e["source"], e["source_event_id"]),
               "location": e["location"], "revision": e["revision"]}
              for e in store.events_for(conn, shipment_id)]
    cases = [dict(case, emails=store.emails(conn, case["case_id"])) for case in store.cases_for_shipment(conn, shipment_id)]
    tasks = [t for t in store.outbound_tasks(conn) if t["shipment_id"] == shipment_id]
    return {"card": shipment_card(booking, diag), "diagnosis": diag, "events": events, "cases": cases,
            "tasks": tasks, "journey": [name for name, _ in JOURNEY], "incoterm": booking["incoterm"],
            "tracking": booking["carrier_tracking"], "mawb": booking["mawb"]}


def ops_overview():
    conn = STATE["conn"]
    preview = alerts.scan(conn, ingest.load_manifest(), store.load_all_diagnoses(conn), diagnosis.load_rules())
    all_cases = [dict(r) for r in conn.execute("SELECT case_id FROM vendor_cases ORDER BY case_id")]
    return {"now": to_iso(now_utc()),
            "cases": [dict(store.get_case(conn, c["case_id"]), emails=store.emails(conn, c["case_id"])) for c in all_cases],
            "alerts": [{k: a[k] for k in ("rank", "shipment_id", "reason", "slack_days", "send_to", "suppressed", "drafts")}
                       for a in preview],
            "runs": store.pipeline_history(conn, 12)}


# ---- HTTP ------------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("[web] %s\n" % (fmt % args))

    def send_json(self, payload, status=200):
        body = json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if url.path == "/api/customers":
            people = customers()
            return self.send_json([{"phone": phone, "name": info["name"], "tz": info["tz"],
                                    "shipments": customer_shipments(phone)} for phone, info in people.items()])
        if url.path.startswith("/api/shipment/"):
            shipment_id = url.path.rsplit("/", 1)[-1].upper()
            phone = (query.get("phone") or [""])[0]
            booking = manifest_by_id().get(shipment_id)
            if not booking or booking["customer_phone"] != phone:   # same ownership rule as the chat
                return self.send_json({"error": "not your shipment"}, 403)
            return self.send_json(evidence(shipment_id))
        if url.path == "/api/ops":
            return self.send_json(ops_overview())
        return self.serve_static(url.path)

    def do_POST(self):
        url = urlparse(self.path)
        body = self.read_json()
        if url.path == "/api/session":
            phone = body["phone"]
            STATE["sessions"][phone] = ChatSession(phone, STATE["conn"])
            return self.send_json({"phone": phone, "name": customers()[phone]["name"], "shipments": customer_shipments(phone)})
        if url.path == "/api/chat":
            session = STATE["sessions"].get(body["phone"]) or ChatSession(body["phone"], STATE["conn"])
            STATE["sessions"][body["phone"]] = session
            result = session.respond(body["text"])
            result["shipments"] = customer_shipments(body["phone"])
            return self.send_json(result)
        if url.path == "/api/ops/daily":
            summary = pipeline.run_daily(STATE["conn"])
            return self.send_json({"summary": summary, "ops": ops_overview()})
        if url.path == "/api/ops/advance":
            os.environ["XAGENT_NOW"] = to_iso(now_utc() + timedelta(hours=float(body.get("hours", 24))))
            return self.send_json(ops_overview())
        if url.path == "/api/ops/reset":
            reset_world()
            return self.send_json(ops_overview())
        return self.send_json({"error": "unknown endpoint"}, 404)

    def serve_static(self, path):
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        full = os.path.normpath(os.path.join(STATIC_DIR, name))
        if not full.startswith(STATIC_DIR) or not os.path.isfile(full):
            return self.send_json({"error": "not found"}, 404)
        with open(full, "rb") as handle:
            data = handle.read()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(os.path.splitext(full)[1], "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    port = int(os.environ.get("XAGENT_PORT", "8765"))
    reset_world()
    print("Xindus shipment agent UI on http://localhost:%d  (clock frozen at %s)" % (port, parse_iso(DEFAULT_NOW)))
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
