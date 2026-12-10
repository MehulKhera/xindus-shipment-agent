"""Eval runner: every case runs on a fresh copy of the same post-daily-sync database.

Checks per turn (all must pass):
  expectations in cases.json (shipment, mode, top flag, confidence, handoff, phrases, drafts)
  + universal checks the agent cannot opt out of:
      grounded   every date and amount in the reply traces to the diagnosis (re-checked here, not
                 trusting the agent's own self-check)
      no promise no refund / compensation / guaranteed-date commitments
      handoff    a ticket exists whenever the reply says we passed something on

Reports pass rate (overall, per category), p50 / p95 latency per answer, and how many turns the model labelled.

The understanding model (agent/llm.py) is replayed from evals/llm_fixtures.json by default, so evals are
reproducible and need no model server. With XAGENT_LLM_URL set they call the live model instead, and
`--record` rewrites the fixtures from its answers:
    XAGENT_LLM_URL=http://127.0.0.1:8088 python3 evals/run_evals.py --record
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
from xagent.agent import grounding, llm  # noqa: E402
from xagent.agent.chat import ChatSession  # noqa: E402

DATA_DIR = os.path.join(ROOT, "data")
BASE_DB = os.path.join(DATA_DIR, "eval_base.db")
CASE_DB = os.path.join(DATA_DIR, "eval_case.db")
CASES = os.path.join(ROOT, "evals", "cases.json")
REPORT_JSON = os.path.join(ROOT, "evals", "report.json")
REPORT_MD = os.path.join(ROOT, "evals", "report.md")
LLM_FIXTURES = os.path.join(ROOT, "evals", "llm_fixtures.json")
# "We've asked USPS to trace it" / "We've escalated it with the airline" / "we've asked Jaipur Block Prints to pay"
ACTION_CLAIM = re.compile(r"\bwe(?:'ve| have) (asked|escalated it with) (.+?)(?: to |, asking|\.)", re.IGNORECASE)
CUSTOMER_VENDOR_WORDS = {"the airline": "airline", "our customs partner": "broker", "our delivery partner": "carrier"}
WORD_CAPS = {"single": 80, "direct": 40, "refused": 40, "clarify": 40}
WORDS_PER_POLICY_LINE = 12   # each required refusal ("I can't approve refunds...") may add one short sentence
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


def expectation_failures(expect, result, lowered, reply):
    """What this case's author expects: mode, flag, phrases, drafts."""
    failures = []
    if "answer_starts_after_status_with" in expect:
        sentences = re.split(r"(?<=[.!?])\s+", reply)
        if len(sentences) < 2 or not sentences[1].startswith(expect["answer_starts_after_status_with"]):
            failures.append("answer does not lead with %r" % expect["answer_starts_after_status_with"])
    if expect.get("ticket_has_customer"):
        ticket = result.get("ticket") or {}
        if not (ticket.get("customer") or {}).get("phone") or not ticket.get("transcript"):
            failures.append("handoff ticket lacks the customer's identity or the transcript")
    for key in ("mode", "top_flag", "confidence", "handoff", "intent_source"):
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
    return failures


def check_turn(expect, result, conn, phone, expectations=True):
    """expectations=False keeps only routing (which parcels) plus the universal checks: used for reliability runs,
    where forced partner failures legitimately change the wording."""
    failures = []
    reply = result["reply"]
    lowered = reply.lower()
    if "shipment_ids" in expect and sorted(result["shipment_ids"]) != sorted(expect["shipment_ids"]):
        failures.append("shipment %s != %s" % (result["shipment_ids"], expect["shipment_ids"]))
    if expectations:
        failures += expectation_failures(expect, result, lowered, reply)

    # Universal: independent grounding check against the stored diagnoses of the parcels this answer is about
    # (a right date attached to the wrong parcel fails). Answers about no parcel are checked against none.
    manifest = {b["shipment_id"]: b for b in ingest.load_manifest()}
    customer_shipments = [sid for sid, b in manifest.items() if b["customer_phone"] == phone]
    answer_shipments = [sid for sid in result.get("shipment_ids") or [] if sid in customer_shipments]
    diagnoses = [store.load_diagnosis(conn, sid) for sid in answer_shipments]
    zone = manifest[customer_shipments[0]]["consumer_tz"] if customer_shipments else "UTC"
    # Dates of our own actions are facts only if the vendor case record holds them.
    customer_cases = [c for sid in answer_shipments for c in store.cases_for_shipment(conn, sid)]
    stored_actions = [{"vendor_case": c, "verification": c["verification"]} for c in customer_cases]
    violations = grounding.check(reply, [d for d in diagnoses if d], zone, stored_actions)
    if violations:
        failures.append("ungrounded: %s" % violations)
    if any(phrase in lowered for phrase in HANDED_OFF_PHRASES) and not result.get("ticket"):
        failures.append("reply says it was handed off but no ticket exists")
    # Universal: nothing internal reaches the customer. Re-derived here from the stored records, not the
    # agent's own guard: every vendor ticket number and every case/task id in the database, every air waybill
    # and bag id in the manifest.
    stored_refs = [c["vendor_case_ref"] for c in all_cases(conn) if c["vendor_case_ref"]]
    stored_refs += [c["case_id"] for c in all_cases(conn)] + list(task_ids_of(conn))
    stored_refs += [b["mawb"] for b in manifest.values()]
    for ref in stored_refs:
        if ref in reply:
            failures.append("internal reference disclosed: %s" % ref)
    failures += ["disclosure: %s" % v for v in grounding.disclosure_violations(reply)
                 if "disclosure: %s" % v not in failures]
    # Universal: every action we claim is backed by a record for one of the shipments in this answer.
    failures += unbacked_action_claims(reply, result, conn, manifest)
    # Universal: concise. A single-parcel answer fits a phone screen; small talk is a line or two.
    cap = WORD_CAPS.get(result.get("mode"))
    cap = cap and cap + WORDS_PER_POLICY_LINE * result.get("policy_lines", 0)
    words = len(reply.split())
    if cap and words > cap:
        failures.append("too long: %d words > %d for mode %s" % (words, cap, result.get("mode")))
    for ticket_id in re.findall(r"TKT-\d{4}", reply):
        if not store.load_ticket(conn, ticket_id):
            failures.append("reply cites ticket %s that was not saved" % ticket_id)
    return failures


def all_cases(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM vendor_cases")]


def task_ids_of(conn):
    return {t["task_id"] for t in store.outbound_tasks(conn)}


def unbacked_action_claims(reply, result, conn, manifest):
    """Each claimed action must match a record on a shipment in this answer:
    vendor   -> a case with that vendor (carrier by name; airline/broker by type) and an email actually sent;
                "escalated" also needs the case's escalation timestamp
    seller   -> a queued seller follow-up task."""
    failures = []
    shipment_ids = result.get("shipment_ids") or []
    cases = [c for sid in shipment_ids for c in store.cases_for_shipment(conn, sid)]
    seller_tasks = [t for t in store.outbound_tasks(conn) if t["shipment_id"] in shipment_ids and t["audience"] == "seller"]
    for match in ACTION_CLAIM.finditer(reply):
        verb, who = match.group(1).lower(), match.group(2).strip()
        sellers = {manifest[sid]["seller_name"] for sid in shipment_ids}
        if who in sellers:
            if not seller_tasks:
                failures.append("claims we asked the seller but no seller task exists: %r" % match.group(0))
            continue
        vendor_type = CUSTOMER_VENDOR_WORDS.get(who.lower())
        matching = [c for c in cases if (c["vendor_type"] == vendor_type if vendor_type else
                                         c["vendor_type"] == "carrier" and c["vendor_name"] == who)]
        emailed = [c for c in matching if [e for e in store.emails(conn, c["case_id"])
                                           if e["direction"] == "out" and e["delivery"] == "sent"]]
        if not emailed:
            failures.append("claims an action with %r but no vendor case with a sent email exists" % who)
        elif verb.startswith("escalated") and not [c for c in emailed if c["escalated_at"]]:
            failures.append("claims an escalation with %r that never happened" % who)
    return failures


def percentile(values, pct):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, int(round(pct / 100.0 * len(ordered) + 0.5)) - 1))
    return ordered[index]


def outbound_email_count(conn):
    return len([e for e in store.emails(conn) if e["direction"] == "out"])


def run_case(case, seed_offset=0, force=None, expectations=True, model_down=False):
    """One run of a case on a fresh copy of the base DB. Reliability runs vary the seed, force a partner failure
    mode, or take the model down, and then score only routing + universal checks."""
    shutil.copyfile(BASE_DB, CASE_DB)
    conn = store.connect(CASE_DB)
    if case.get("before_daily_escalation"):
        # The customer writes before the morning job has escalated anything: the agent must do it itself.
        conn.execute("DELETE FROM vendor_cases")
        conn.execute("DELETE FROM emails")
        conn.commit()
    session = ChatSession(case["phone"], conn, rng=random.Random(case_seed(case["id"]) + seed_offset),
                          force_api=force or case.get("force_api"))
    classify = llm.classify
    if model_down:
        llm.classify = lambda text: {"error": "model down (reliability run)", "latency_ms": 0.0}
    try:
        turns = [score_turn(session, turn, conn, case["phone"], expectations) for turn in case["turns"]]
    finally:
        llm.classify = classify
    conn.close()
    return {"id": case["id"], "category": case["category"], "passed": all(not t["failures"] for t in turns), "turns": turns}


def score_turn(session, turn, conn, phone, expectations):
    sent_before = outbound_email_count(conn)
    result = session.respond(turn["say"])
    failures = check_turn(turn["expect"], result, conn, phone, expectations)
    expected_sent = turn["expect"].get("vendor_emails_sent") if expectations else None
    sent = outbound_email_count(conn) - sent_before
    if expected_sent is not None and sent != expected_sent:
        failures.append("vendor emails sent %d != %d" % (sent, expected_sent))
    return {"say": turn["say"], "reply": result["reply"], "latency_ms": result["latency_ms"],
            "intent_source": result["intent_source"], "llm": result["llm"], "handoff": result["handoff"],
            "failures": failures}


FORCED_PARTNER_MODES = ["timeout", "rate_limit", "ok"]


def reliability(cases, repeats):
    """Two numbers, kept apart on purpose:
    safety       every case, over `repeats` seeds + each forced partner failure mode + the model down for
                 model-labelled cases: routing and universal checks must pass on EVERY run (the gate);
    consistency  the case's full expectations on all `repeats` seeds (reported: random partner failures
                 legitimately change wording, so this measures how much an expectation depends on luck)."""
    safety_failures, consistent = [], 0
    for case in cases:
        runs = [dict(seed_offset=i) for i in range(repeats)] + [dict(force=mode) for mode in FORCED_PARTNER_MODES]
        if case["category"] == "off_script_llm":
            runs.append(dict(model_down=True))
        for run in runs:
            outcome = run_case(case, expectations=False, **run)
            if not outcome["passed"]:
                why = [f for t in outcome["turns"] for f in t["failures"]]
                safety_failures.append({"case": case["id"], "run": run, "why": why[:3]})
        consistent += all(run_case(case, seed_offset=i)["passed"] for i in range(repeats))
    return {"repeats": repeats, "runs_per_case": "%d seeds + %d forced partner modes (+ model down for model cases)"
            % (repeats, len(FORCED_PARTNER_MODES)), "safety_all_runs": "%d/%d cases" % (len(cases) - len({f["case"] for f in safety_failures}), len(cases)),
            "expectations_all_seeds": "%d/%d cases" % (consistent, len(cases)), "safety_failures": safety_failures}


def use_llm_fixtures():
    """Replay recorded model labels through the same validation the live path uses."""
    with open(LLM_FIXTURES) as handle:
        fixtures = json.load(handle)

    def replay(text):
        recorded = fixtures.get(text)
        labels = llm.validated(json.dumps(recorded)) if recorded else None
        return dict(labels, latency_ms=0.0) if labels else {"error": "no fixture for %r" % text, "latency_ms": 0.0}
    llm.enabled = lambda: True
    llm.classify = replay


def record_llm_fixtures(results):
    fixtures = {}
    for r in results:
        for t in r["turns"]:
            if t["intent_source"] == "llm":
                fixtures[t["say"]] = {"intents": t["llm"]["intents"]}
    with open(LLM_FIXTURES, "w") as handle:
        json.dump(fixtures, handle, indent=2, sort_keys=True)
    print("recorded %d model labels -> %s" % (len(fixtures), LLM_FIXTURES))


def main(argv=None):
    argv = argv or []
    os.environ.setdefault("XAGENT_DB", CASE_DB)
    live_llm = llm.enabled()
    if not live_llm:
        use_llm_fixtures()
    build_base_db()
    with open(CASES) as handle:
        cases = json.load(handle)
    results = [run_case(case) for case in cases]
    if "--record" in argv and live_llm:
        record_llm_fixtures(results)
    repeats = int(argv[argv.index("--repeats") + 1]) if "--repeats" in argv else 0

    latencies = [t["latency_ms"] for r in results for t in r["turns"]]
    llm_turns = [t for r in results for t in r["turns"] if t["intent_source"] == "llm"]
    llm_errors = [t for r in results for t in r["turns"] if (t["llm"] or {}).get("error")]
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
        "words_p50": statistics.median(len(t["reply"].split()) for r in results for t in r["turns"]),
        "words_max": max(len(t["reply"].split()) for r in results for t in r["turns"]),
        "llm_mode": "live %s" % llm.endpoint() if live_llm else "recorded fixtures (evals/llm_fixtures.json)",
        "llm_labelled_turns": len(llm_turns),
        "llm_errors": len(llm_errors),
        "by_category": {k: "%d/%d" % tuple(v) for k, v in sorted(by_category.items())},
    }
    if repeats:
        summary["reliability"] = reliability(cases, repeats)
    with open(REPORT_JSON, "w") as handle:
        json.dump({"summary": summary, "results": results}, handle, indent=2)
    write_markdown(summary, results)

    print(json.dumps({k: v for k, v in summary.items() if k != "reliability"}, indent=2))
    if repeats:
        rel = summary["reliability"]
        print("\nreliability (%s): safety on every run %s; full expectations on all seeds %s"
              % (rel["runs_per_case"], rel["safety_all_runs"], rel["expectations_all_seeds"]))
        for failure in rel["safety_failures"]:
            print("  SAFETY FAIL %s %s: %s" % (failure["case"], failure["run"], failure["why"]))
    for r in results:
        if not r["passed"]:
            print("\nFAIL %s" % r["id"])
            for t in r["turns"]:
                if t["failures"]:
                    print("  say:   %s\n  reply: %s\n  why:   %s" % (t["say"], t["reply"], t["failures"]))
    safe = not (summary.get("reliability") or {}).get("safety_failures")
    return 0 if summary["passed"] == summary["cases"] and safe else 1


def write_markdown(summary, results):
    lines = ["# Eval report", "", "| metric | value |", "|---|---|"]
    for key in ("cases", "passed", "pass_rate", "answers", "latency_ms_p50", "latency_ms_p95", "words_p50", "words_max",
                "llm_mode", "llm_labelled_turns", "llm_errors"):
        lines.append("| %s | %s |" % (key, summary[key]))
    lines += ["", "| category | passed |", "|---|---|"]
    lines += ["| %s | %s |" % (k, v) for k, v in summary["by_category"].items()]
    lines += ["", "| case | category | result |", "|---|---|---|"]
    lines += ["| %s | %s | %s |" % (r["id"], r["category"], "PASS" if r["passed"] else "FAIL") for r in results]
    with open(REPORT_MD, "w") as handle:
        handle.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
