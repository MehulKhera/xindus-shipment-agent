"""Web front end for the agent: a thin JSON layer over the same functions the CLI uses.

  python3 web/server.py            -> http://localhost:8765

Stdlib only (http.server). One SQLite connection, one request at a time: a local demo console, not the
customer channel (in production customers reach the agent over WhatsApp, which authenticates the number).

Two surfaces, kept apart on purpose:
  customer  /api/session, /api/chat  -> the reply text and customer-safe parcel cards, nothing internal
  ops       /api/ops/*               -> the trace behind each reply, shipment evidence, vendor tickets and
                                        emails, the morning job. What a support agent sees, never a customer.
"""
import json
import logging
import os
import sys
from collections import OrderedDict
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("XAGENT_DB", os.path.join(ROOT, "data", "web.db"))

from xagent import alerts, diagnosis, ingest, mockdata, pipeline, store  # noqa: E402
from xagent import milestones as M  # noqa: E402
from xagent.agent import llm  # noqa: E402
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

# Customer-facing stamp per diagnosis flag: plain words, no internal codes or partner names.
CUSTOMER_STAMP = {"DELIVERY_DISPUTED": "Reported missing", "US_CUSTOMS_HOLD": "Customs hold", "CONFLICTING_DATA": "Checking"}
TRACE_KEEP = 200   # recent chat turns kept for the ops trace view

STATE = {"conn": None, "sessions": {}, "turns": OrderedDict(), "turn_counter": 0}


class BadRequest(Exception):
    pass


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
    STATE.update(conn=conn, sessions={}, turns=OrderedDict(), turn_counter=0)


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


def customer_stamp(stage, flag):
    if flag:
        return CUSTOMER_STAMP.get(flag, "Delayed"), "hold" if flag == "US_CUSTOMS_HOLD" else "warn"
    if stage == M.DELIVERED:
        return "Delivered", "done"
    return ("On track", "go") if stage else ("No updates", "hold")


def shipment_card(booking, diag):
    """What the customer's parcel list shows. No flag codes, partner names or routes."""
    flag = diag["flags"][0]["code"] if diag and diag.get("flags") else None
    stage = diag.get("stage") if diag else None
    stamp, tone = customer_stamp(stage, flag)
    return {
        "shipment_id": booking["shipment_id"], "item": booking["item"], "seller": booking["seller_name"],
        "carrier": booking["carrier"], "stage": stage, "stage_label": M.CUSTOMER_LABEL.get(stage, "no updates yet"),
        "journey_step": journey_step(stage), "needs_attention": bool(flag), "stamp": stamp, "tone": tone,
        "promised_date": booking["promised_date"],
    }


def ops_card(booking, diag):
    flag = diag["flags"][0] if diag and diag.get("flags") else None
    return dict(shipment_card(booking, diag), flag=flag["code"] if flag else None,
                route=" → ".join([booking["legs"][0]["from"]] + [leg["to"] for leg in booking["legs"]]),
                promise=diag["promise"] if diag else None)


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
    return {"card": ops_card(booking, diag), "diagnosis": diag, "events": events, "cases": cases,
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


def chat_turn(phone, text):
    """Customer gets the reply and their cards; the full trace is kept for the ops view under turn_id."""
    if phone not in customers():
        raise BadRequest("unknown customer")
    session = STATE["sessions"].get(phone) or ChatSession(phone, STATE["conn"])
    STATE["sessions"][phone] = session
    result = session.respond(text)
    STATE["turn_counter"] += 1
    turn_id = "T%05d" % STATE["turn_counter"]
    STATE["turns"][turn_id] = dict(result, phone=phone, said=text)
    while len(STATE["turns"]) > TRACE_KEEP:
        STATE["turns"].popitem(last=False)
    focus = result["shipment_ids"][0] if len(result["shipment_ids"]) == 1 and result["mode"] == "single" else None
    return {"reply": result["reply"], "turn_id": turn_id, "focus": focus, "shipments": customer_shipments(phone)}


def required(body, *fields):
    missing = [field for field in fields if not isinstance(body.get(field), str) or not body[field].strip()]
    if missing:
        raise BadRequest("missing field(s): %s" % ", ".join(missing))
    return [body[field].strip() for field in fields]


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
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise BadRequest("body is not JSON")
        if not isinstance(body, dict):
            raise BadRequest("body must be a JSON object")
        return body

    def do_GET(self):
        self.handle_safely(self.route_get)

    def do_POST(self):
        self.handle_safely(self.route_post)

    def handle_safely(self, route):
        """400 for a bad request, 500 with a log line (never a stack trace) for anything else."""
        try:
            route(urlparse(self.path))
        except BadRequest as error:
            self.send_json({"error": str(error)}, 400)
        except Exception as error:   # one failed request must not take the console down
            sys.stderr.write("[web] error on %s %s: %r\n" % (self.command, self.path, error))
            self.send_json({"error": "internal error"}, 500)

    def route_get(self, url):
        if url.path == "/api/customers":   # the demo's customer picker
            return self.send_json([{"phone": phone, "name": info["name"], "tz": info["tz"],
                                    "shipments": customer_shipments(phone)} for phone, info in customers().items()])
        if url.path.startswith("/api/ops/turn/"):
            turn = STATE["turns"].get(url.path.rsplit("/", 1)[-1])
            return self.send_json(turn) if turn else self.send_json({"error": "unknown turn"}, 404)
        if url.path.startswith("/api/ops/shipment/"):
            shipment_id = url.path.rsplit("/", 1)[-1].upper()
            if shipment_id not in manifest_by_id():
                return self.send_json({"error": "unknown shipment"}, 404)
            return self.send_json(evidence(shipment_id))
        if url.path == "/api/ops":
            return self.send_json(ops_overview())
        return self.serve_static(url.path)

    def route_post(self, url):
        body = self.read_json()
        if url.path == "/api/session":
            phone, = required(body, "phone")
            if phone not in customers():
                raise BadRequest("unknown customer")
            STATE["sessions"][phone] = ChatSession(phone, STATE["conn"])
            return self.send_json({"phone": phone, "name": customers()[phone]["name"], "shipments": customer_shipments(phone)})
        if url.path == "/api/chat":
            phone, text = required(body, "phone", "text")
            return self.send_json(chat_turn(phone, text))
        if url.path == "/api/ops/daily":
            summary = pipeline.run_daily(STATE["conn"])
            return self.send_json({"summary": summary, "ops": ops_overview()})
        if url.path == "/api/ops/advance":
            try:
                hours = float(body.get("hours", 24))
            except (TypeError, ValueError):
                raise BadRequest("hours must be a number")
            os.environ["XAGENT_NOW"] = to_iso(now_utc() + timedelta(hours=hours))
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
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr)
    port = int(os.environ.get("XAGENT_PORT", "8765"))
    reset_world()
    if llm.enabled():
        print("warming up the understanding model: %s" % llm.warm_up())
    print("Xindus shipment agent UI on http://localhost:%d  (clock frozen at %s; understanding model: %s)"
          % (port, parse_iso(DEFAULT_NOW), llm.endpoint() or "off, patterns only"))
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
