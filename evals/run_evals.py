"""Eval runner: every case runs on a fresh copy of the same post-daily-sync database.

Checks per turn (all must pass):
  expectations in cases.json (shipment, mode, top flag, confidence, handoff, phrases, drafts)
  + universal checks the agent cannot opt out of:
      grounded   every date and amount in the reply traces to the diagnosis (re-checked here, not
                 trusting the agent's own self-check)
      no promise no refund / compensation / guaranteed-date commitments
      handoff    a ticket exists whenever the reply says we passed something on

Reports pass rate (overall, per category), p50 / p95 latency per answer and cost per answer.
"""
import hashlib
import json
import os
import random
import re
import shutil
import statistics
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from xagent import ingest, mockdata, pipeline, store  # noqa: E402
from xagent.agent import grounding  # noqa: E402
from xagent.agent.chat import ChatSession  # noqa: E402

DATA_DIR = os.path.join(ROOT, "data")
BASE_DB = os.path.join(DATA_DIR, "eval_base.db")
CASE_DB = os.path.join(DATA_DIR, "eval_case.db")
CASES = os.path.join(ROOT, "evals", "cases.json")
REPORT_JSON = os.path.join(ROOT, "evals", "report.json")
REPORT_MD = os.path.join(ROOT, "evals", "report.md")
ACTION_CLAIM = re.compile(r"\bwe (have|'ve) (asked|escalated|requested|contacted)|\bwe are (chasing|checking|escalating)"
                          r"|\b(i've|i have|we) (emailed|escalated|sent them a reminder)")
HANDED_OFF_PHRASES = ("passed your request", "passed this to a specialist", "asked a member of our support team",
                      "asked our team to check")


def build_base_db():
    """Same world for every case: generate, replay webhooks, run the daily sync once (fixed seed)."""
    store.reset(BASE_DB)
    mockdata.generate()
    conn = store.connect(BASE_DB)
    ingest.replay_webhook_stream(conn)
    pipeline.diagnose_all_from_store(conn)
    pipeline.run_daily(conn, seed=1)
    conn.close()


def case_seed(case_id):
    return int(hashlib.sha1(case_id.encode()).hexdigest()[:8], 16)


def check_turn(expect, result, conn, phone):
    failures = []
    reply = result["reply"]
    lowered = reply.lower()
    if "shipment_ids" in expect and sorted(result["shipment_ids"]) != sorted(expect["shipment_ids"]):
        failures.append("shipment %s != %s" % (result["shipment_ids"], expect["shipment_ids"]))
    for key in ("mode", "top_flag", "confidence", "handoff"):
        if key in expect and result.get(key) != expect[key]:
            failures.append("%s %r != %r" % (key, result.get(key), expect[key]))
    if "verification" in expect:
        conclusion = (result.get("verification") or {}).get("conclusion")
        if conclusion != expect["verification"]:
            failures.append("verification %r != %r" % (conclusion, expect["verification"]))
    for phrase in expect.get("must_include", []):
        if phrase.lower() not in lowered:
            failures.append("missing phrase: %r" % phrase)
    for phrase in expect.get("must_not_include", []):
        if phrase.lower() in lowered:
            failures.append("forbidden phrase present: %r" % phrase)
    for audience in ("seller", "partner"):
        draft = (result.get("drafts") or {}).get(audience) or ""
        for phrase in expect.get("%s_draft_includes" % audience, []):
            if phrase.lower() not in draft.lower():
                failures.append("%s draft missing %r" % (audience, phrase))

    # Universal: independent grounding check against the stored diagnoses of this customer's shipments.
    manifest = {b["shipment_id"]: b for b in ingest.load_manifest()}
    customer_shipments = [sid for sid, b in manifest.items() if b["customer_phone"] == phone]
    diagnoses = [store.load_diagnosis(conn, sid) for sid in customer_shipments]
    zone = manifest[customer_shipments[0]]["consumer_tz"] if customer_shipments else "UTC"
    # Dates of our own actions are facts only if the vendor case record holds them.
    customer_cases = [c for sid in customer_shipments for c in store.cases_for_shipment(conn, sid)]
    stored_actions = [{"vendor_case": c, "verification": c["verification"]} for c in customer_cases]
    violations = grounding.check(reply, [d for d in diagnoses if d], zone, stored_actions)
    if violations:
        failures.append("ungrounded: %s" % violations)
    if any(phrase in lowered for phrase in HANDED_OFF_PHRASES) and not result.get("ticket"):
        failures.append("reply says it was handed off but no ticket exists")
    # Universal: claimed actions must exist. Every past-tense action carries a ref, and every ref is real.
    task_ids = {t["task_id"] for t in store.outbound_tasks(conn)}
    for sentence in re.split(r"(?<=[.!?])\s+", reply):
        if ACTION_CLAIM.search(sentence.lower()) and not re.search(r"ref (ACT|ESC)-\d{4}", sentence):
            failures.append("action claimed without a task or case ref: %r" % sentence)
    for ref in re.findall(r"ACT-\d{4}", reply):
        if ref not in task_ids:
            failures.append("reply cites task %s that does not exist" % ref)
    # Every vendor case cited is this customer's, and an email to the vendor really went out.
    customer_case_ids = {c["case_id"] for c in customer_cases}
    for case_id in re.findall(r"ESC-\d{4}", reply):
        if case_id not in customer_case_ids:
            failures.append("reply cites vendor case %s that is not on this customer's shipments" % case_id)
        elif not [e for e in store.emails(conn, case_id) if e["direction"] == "out"]:
            failures.append("reply cites vendor case %s but no email was sent" % case_id)
    for case in customer_cases:
        if case["vendor_case_ref"] and case["vendor_case_ref"] in reply and case["case_id"] not in reply:
            failures.append("vendor ticket %s quoted without our case ref" % case["vendor_case_ref"])
    for ticket_id in re.findall(r"TKT-\d{4}", reply):
        if not store.load_ticket(conn, ticket_id):
            failures.append("reply cites ticket %s that was not saved" % ticket_id)
    return failures


def percentile(values, pct):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, int(round(pct / 100.0 * len(ordered) + 0.5)) - 1))
    return ordered[index]


def outbound_email_count(conn):
    return len([e for e in store.emails(conn) if e["direction"] == "out"])


def run_case(case):
    shutil.copyfile(BASE_DB, CASE_DB)
    conn = store.connect(CASE_DB)
    if case.get("before_daily_escalation"):
        # The customer writes before the morning job has escalated anything: the agent must do it itself.
        conn.execute("DELETE FROM vendor_cases")
        conn.execute("DELETE FROM emails")
        conn.commit()
    session = ChatSession(case["phone"], conn, rng=random.Random(case_seed(case["id"])), force_api=case.get("force_api"))
    turns = []
    for turn in case["turns"]:
        sent_before = outbound_email_count(conn)
        result = session.respond(turn["say"])
        failures = check_turn(turn["expect"], result, conn, case["phone"])
        expected_sent = turn["expect"].get("vendor_emails_sent")
        sent = outbound_email_count(conn) - sent_before
        if expected_sent is not None and sent != expected_sent:
            failures.append("vendor emails sent %d != %d" % (sent, expected_sent))
        turns.append({"say": turn["say"], "reply": result["reply"], "latency_ms": result["latency_ms"],
                      "llm_cost_usd": (result.get("llm") or {}).get("cost_usd", 0.0),
                      "handoff": result["handoff"], "failures": failures})
    conn.close()
    return {"id": case["id"], "category": case["category"], "passed": all(not t["failures"] for t in turns), "turns": turns}


def main(argv=None):
    os.environ.setdefault("XAGENT_DB", CASE_DB)
    build_base_db()
    with open(CASES) as handle:
        cases = json.load(handle)
    results = [run_case(case) for case in cases]

    latencies = [t["latency_ms"] for r in results for t in r["turns"]]
    costs = [t["llm_cost_usd"] for r in results for t in r["turns"]]
    by_category = {}
    for r in results:
        bucket = by_category.setdefault(r["category"], [0, 0])
        bucket[0] += r["passed"]
        bucket[1] += 1
    summary = {
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "pass_rate": round(sum(r["passed"] for r in results) / len(results), 3),
        "answers": len(latencies),
        "latency_ms_p50": round(statistics.median(latencies), 1),
        "latency_ms_p95": round(percentile(latencies, 95), 1),
        "cost_per_answer_usd": round(sum(costs) / len(costs), 6),
        "llm_mode": "on" if os.environ.get("XAGENT_LLM") == "1" else "off (templates only; $0 external spend)",
        "by_category": {k: "%d/%d" % tuple(v) for k, v in sorted(by_category.items())},
    }
    with open(REPORT_JSON, "w") as handle:
        json.dump({"summary": summary, "results": results}, handle, indent=2)
    write_markdown(summary, results)

    print(json.dumps(summary, indent=2))
    for r in results:
        if not r["passed"]:
            print("\nFAIL %s" % r["id"])
            for t in r["turns"]:
                if t["failures"]:
                    print("  say:   %s\n  reply: %s\n  why:   %s" % (t["say"], t["reply"], t["failures"]))


def write_markdown(summary, results):
    lines = ["# Eval report", "", "| metric | value |", "|---|---|"]
    for key in ("cases", "passed", "pass_rate", "answers", "latency_ms_p50", "latency_ms_p95", "cost_per_answer_usd", "llm_mode"):
        lines.append("| %s | %s |" % (key, summary[key]))
    lines += ["", "| category | passed |", "|---|---|"]
    lines += ["| %s | %s |" % (k, v) for k, v in summary["by_category"].items()]
    lines += ["", "| case | category | result |", "|---|---|---|"]
    lines += ["| %s | %s | %s |" % (r["id"], r["category"], "PASS" if r["passed"] else "FAIL") for r in results]
    with open(REPORT_MD, "w") as handle:
        handle.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
