"""Invariant tests. Run: python3 -m unittest discover -s tests"""
import json
import os
import random
import shutil
import sys
import tempfile
import unittest
from datetime import timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from xagent import alerts, compose, diagnosis, escalation, feeds, ingest, mockdata, outbound, pipeline, store, timeline  # noqa: E402
from xagent import milestones as M  # noqa: E402
from xagent.agent import grounding, llm  # noqa: E402
from xagent.agent.understand import understand  # noqa: E402
from xagent.agent.chat import ChatSession  # noqa: E402
from xagent.clock import local_to_utc, parse_iso  # noqa: E402


def fresh_db():
    handle, path = tempfile.mkstemp(suffix=".db")
    os.close(handle)
    os.remove(path)
    return store.connect(path)


def stream():
    with open(os.path.join(mockdata.MOCK_DIR, "webhook_stream.jsonl")) as handle:
        return [json.loads(line) for line in handle]


def ingest_all(conn, deliveries):
    manifest = ingest.load_manifest()
    indexes = ingest.build_indexes(manifest)
    counts = {"new": 0, "duplicate": 0, "corrected": 0, "quarantined": 0}
    for booking in manifest:
        store.upsert_event(conn, feeds.pickup_event(booking), "2026-12-06T00:00:00+00:00")
    for delivery in deliveries:
        ingest.ingest_record(conn, delivery["source"], "webhook", delivery["received_at"], delivery["payload"], indexes, counts)
    conn.commit()
    return counts


def timelines(conn):
    rules = diagnosis.load_rules()
    return {b["shipment_id"]: timeline.build_timeline(b["shipment_id"], store.events_for(conn, b["shipment_id"]), rules)
            for b in ingest.load_manifest()}


class IngestionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mockdata.generate()

    def test_replay_order_does_not_change_timelines(self):
        # Corrections are ordered by received_at in reality; keep the correction last in both runs.
        deliveries = stream()
        correction = [d for d in deliveries if "CORRECTION" in json.dumps(d["payload"])]
        others = [d for d in deliveries if d not in correction]
        shuffled = list(others)
        random.Random(3).shuffle(shuffled)
        first, second = fresh_db(), fresh_db()
        ingest_all(first, others + correction)
        ingest_all(second, shuffled + correction)
        positions = lambda tls: {sid: (t["position"] or {}).get("ref") for sid, t in tls.items()}
        self.assertEqual(positions(timelines(first)), positions(timelines(second)))

    def test_ingesting_twice_is_idempotent(self):
        conn = fresh_db()
        ingest_all(conn, stream())
        before = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        counts = ingest_all(conn, stream())
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], before)
        self.assertEqual(counts["new"], 0)

    def test_broker_correction_bumps_revision_and_wins(self):
        conn = fresh_db()
        ingest_all(conn, stream())
        row = conn.execute("SELECT revision FROM events WHERE shipment_id='XND240017' AND milestone='EXPORT_FILED'").fetchone()
        self.assertEqual(row["revision"], 2)

    def test_malformed_record_is_quarantined_not_fatal(self):
        conn = fresh_db()
        counts = ingest_all(conn, stream())
        self.assertEqual(counts["quarantined"], 1)
        self.assertIn("without timestamp", store.quarantined(conn)[0]["error"])

    def test_offloaded_bag_does_not_inherit_flight_departure(self):
        conn = fresh_db()
        ingest_all(conn, stream())
        milestones = {e["milestone"] for e in store.events_for(conn, "XND240021")}
        self.assertIn(M.FLIGHT_OFFLOADED, milestones)
        self.assertNotIn(M.DEPARTED_TRANSIT, milestones)
        self.assertNotIn(M.ARRIVED_DESTINATION, milestones)
        sibling = {e["milestone"] for e in store.events_for(conn, "XND240007")}
        self.assertIn(M.ARRIVED_DESTINATION, sibling)


class TimeAndRulesTest(unittest.TestCase):
    def test_dst_is_handled_by_zone_not_fixed_offset(self):
        summer = local_to_utc("2026-07-01 10:00", "%Y-%m-%d %H:%M", "America/New_York")
        winter = local_to_utc("2026-12-01 10:00", "%Y-%m-%d %H:%M", "America/New_York")
        self.assertEqual(summer.hour, 14)
        self.assertEqual(winter.hour, 15)

    def test_import_hold_after_release_reopens(self):
        def ev(milestone, time, ref):
            return {"event_ref": ref, "milestone": milestone, "event_time": time, "location": "JFK",
                    "source": "broker", "provenance": "broker", "detail": {}}
        events = [ev(M.ARRIVED_DESTINATION, "2026-12-01T00:00:00+00:00", "a"),
                  ev(M.IMPORT_CLEARED, "2026-12-02T00:00:00+00:00", "b"),
                  ev(M.IMPORT_HOLD, "2026-12-03T00:00:00+00:00", "c")]
        events[0]["source"] = "airline"
        built = timeline.build_timeline("X", events, diagnosis.load_rules())
        self.assertEqual(built["position"]["milestone"], M.IMPORT_HOLD)


def ev(milestone, time, ref, source, detail=None):
    return {"event_ref": ref, "milestone": milestone, "event_time": time, "location": "", "source": source,
            "provenance": source, "detail": detail or {}}


class ReviewRegressionTest(unittest.TestCase):
    """Defects found by the Codex adversarial review; each test reproduces one."""

    def test_stale_retry_does_not_undo_correction(self):
        conn = fresh_db()
        base = {"source": "carrier", "source_event_id": "S1", "shipment_id": "X", "location": "", "detail": {},
                "provenance": "carrier", "event_time": "2026-12-01T00:00:00+00:00"}
        self.assertEqual(store.upsert_event(conn, dict(base, milestone=M.IN_TRANSIT), "t1"), "new")
        self.assertEqual(store.upsert_event(conn, dict(base, milestone=M.DELIVERED), "t2"), "corrected")
        self.assertEqual(store.upsert_event(conn, dict(base, milestone=M.IN_TRANSIT), "t3"), "duplicate")
        self.assertEqual(store.events_for(conn, "X")[0]["milestone"], M.DELIVERED)

    def test_hold_after_custody_is_a_conflict(self):
        events = [ev(M.IMPORT_CLEARED, "2026-12-01T00:00:00+00:00", "a", "broker"),
                  ev(M.HANDED_TO_CARRIER, "2026-12-02T00:00:00+00:00", "b", "carrier"),
                  ev(M.IMPORT_HOLD, "2026-12-03T00:00:00+00:00", "c", "broker")]
        built = timeline.build_timeline("X", events, diagnosis.load_rules())
        self.assertIn("CUSTODY_WHILE_CUSTOMS_HOLD", [c["code"] for c in built["conflicts"]])

    def test_offload_clears_once_bag_arrives(self):
        events = [ev(M.ARRIVED_TRANSIT, "2026-12-01T00:00:00+00:00", "a", "airline"),
                  ev(M.FLIGHT_OFFLOADED, "2026-12-01T06:00:00+00:00", "b", "airline"),
                  ev(M.ARRIVED_DESTINATION, "2026-12-02T06:00:00+00:00", "c", "airline")]
        built = timeline.build_timeline("X", events, diagnosis.load_rules())
        self.assertIsNone(built["open_offload"])

    def test_older_public_delivered_contradicting_carrier_is_kept_as_conflict(self):
        events = [ev(M.DELIVERED, "2026-12-01T00:00:00+00:00", "p", "public_tracker"),
                  ev(M.IN_TRANSIT, "2026-12-01T10:00:00+00:00", "c", "carrier")]
        built = timeline.build_timeline("X", events, diagnosis.load_rules())
        self.assertIn("BACKUP_CONTRADICTS_OWNER", [c["code"] for c in built["conflicts"]])

    def test_connecting_eta_counts_the_second_flight(self):
        remaining = diagnosis.remaining_stages(M.ARRIVED_TRANSIT, diagnosis.load_rules())
        self.assertEqual(remaining[:2], [M.DEPARTED_TRANSIT, M.ARRIVED_DESTINATION])

    def test_nonexistent_dst_time_is_rejected(self):
        with self.assertRaises(ValueError):
            local_to_utc("2026-03-08 02:30", "%Y-%m-%d %H:%M", "America/New_York")


class AgentAndAlertTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mockdata.generate()
        cls.conn = fresh_db()
        ingest.replay_webhook_stream(cls.conn)
        pipeline.diagnose_all_from_store(cls.conn)

    def test_other_customers_shipment_is_refused(self):
        session = ChatSession("+13125550103", self.conn, rng=random.Random(1))
        reply = session.respond("where is XND240001")
        self.assertEqual(reply["mode"], "refused")
        self.assertNotIn("bedsheet", reply["reply"].lower())

    def test_grounding_catches_invented_date_and_refund_promise(self):
        diag = store.load_diagnosis(self.conn, "XND240023")
        self.assertTrue(grounding.check("It will arrive Mon, Jan 5.", [diag], "America/Los_Angeles"))
        self.assertTrue(grounding.check("We will refund you in full.", [diag], "America/Los_Angeles"))
        self.assertTrue(grounding.check("It should arrive tomorrow.", [diag], "America/Los_Angeles"))
        self.assertFalse(grounding.check("The promised date was Fri, Dec 11.", [diag], "America/Los_Angeles"))

    def test_alert_repeat_is_suppressed_and_cleared_on_recovery(self):
        conn = fresh_db()
        rules = diagnosis.load_rules()
        manifest = ingest.load_manifest()
        diagnoses = store.load_all_diagnoses(self.conn)
        preview = alerts.scan(conn, manifest, diagnoses, rules)
        first = alerts.scan(conn, manifest, diagnoses, rules, dispatch=True)
        second = alerts.scan(conn, manifest, diagnoses, rules, dispatch=True)
        self.assertFalse(any(a["suppressed"] for a in preview))
        self.assertTrue(first and not any(a["suppressed"] for a in first))
        self.assertTrue(all(a["suppressed"] for a in second))

        top = first[0]
        healed = [dict(d, flags=[], promise={"status": "on_track", "slack_days": 3}) if d["shipment_id"] == top["shipment_id"] else d
                  for d in diagnoses]
        alerts.scan(conn, manifest, healed, rules, dispatch=True)
        self.assertIsNone(store.last_alert(conn, top["shipment_id"], top["reason"]))

    def test_alerts_rank_late_before_at_risk(self):
        results = alerts.scan(fresh_db(), ingest.load_manifest(), store.load_all_diagnoses(self.conn), diagnosis.load_rules())
        slacks = [a["slack_days"] for a in results]
        self.assertEqual(slacks, sorted(slacks))


class VendorEscalationTest(unittest.TestCase):
    """The loop: confirmed stall -> one email per (shipment, vendor, issue) -> ticket number parsed ->
    reminder after the ack SLA -> escalation after the resolution SLA -> closed on movement."""

    @classmethod
    def setUpClass(cls):
        mockdata.generate()
        base = fresh_db()
        ingest.replay_webhook_stream(base)
        pipeline.diagnose_all_from_store(base)
        pipeline.run_daily(base, seed=1)
        cls.base_path = base.execute("PRAGMA database_list").fetchone()["file"]
        base.close()

    def setUp(self):
        handle, path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        shutil.copyfile(self.base_path, path)      # each test mutates its own copy
        self.conn = store.connect(path)
        self.rules = diagnosis.load_rules()
        self.bookings = {b["shipment_id"]: b for b in ingest.load_manifest()}

    def tearDown(self):
        os.environ.pop("XAGENT_NOW", None)

    def case_for(self, shipment_id):
        return store.latest_case_for_shipment(self.conn, shipment_id)

    def outbound(self, case_id):
        return [e for e in store.emails(self.conn, case_id) if e["direction"] == "out"]

    def follow_up_at(self, hours_after_open):
        opened = parse_iso(self.case_for("XND240020")["opened_at"])
        os.environ["XAGENT_NOW"] = (opened + timedelta(hours=hours_after_open)).isoformat()
        diagnoses = {d["shipment_id"]: d for d in store.load_all_diagnoses(self.conn)}
        return escalation.follow_up(self.conn, self.rules, diagnoses, self.bookings)

    def test_repeat_escalation_reuses_the_open_case(self):
        case = self.case_for("XND240020")
        diag = store.load_diagnosis(self.conn, "XND240020")
        again, opened_now = escalation.escalate(self.conn, self.bookings["XND240020"], diag, case["verification"], self.rules)
        self.assertFalse(opened_now)
        self.assertEqual(again["case_id"], case["case_id"])
        self.assertEqual(len(self.outbound(case["case_id"])), 1)

    def test_vendor_ticket_number_is_parsed_from_the_auto_reply(self):
        ups = self.case_for("XND240018")      # UPS desk auto-acknowledges
        usps = self.case_for("XND240020")     # USPS desk never does
        self.assertEqual(ups["status"], "acknowledged")
        self.assertRegex(ups["vendor_case_ref"], r"^UPS-CASE-\d+$")
        self.assertEqual(usps["status"], "email_sent")
        self.assertIsNone(usps["vendor_case_ref"])

    def test_healthy_or_unconfirmed_shipment_is_not_escalated(self):
        diag = store.load_diagnosis(self.conn, "XND240012")
        verification = {"conclusion": "no_update_confirmed"}
        self.assertEqual(escalation.escalate(self.conn, self.bookings["XND240012"], diag, verification, self.rules), (None, False))
        stalled = store.load_diagnosis(self.conn, "XND240019")
        self.assertEqual(escalation.escalate(self.conn, self.bookings["XND240019"], stalled, {"conclusion": "update_found"},
                                             self.rules), (None, False))

    def test_unacknowledged_request_gets_a_reminder_after_the_ack_sla(self):
        self.assertEqual(self.follow_up_at(12)["reminded"], 0)
        counts = self.follow_up_at(24)          # "after 24 hours" includes exactly 24h (daily job at the same hour)
        usps = self.case_for("XND240020")
        self.assertGreaterEqual(counts["reminded"], 1)
        self.assertEqual(usps["status"], "reminded")
        self.assertTrue(self.outbound(usps["case_id"])[-1]["subject"].startswith("REMINDER"))
        self.assertEqual(self.case_for("XND240018")["status"], "acknowledged")   # acknowledged cases just wait

    def test_no_movement_after_the_resolution_sla_goes_to_the_escalation_contact(self):
        self.follow_up_at(48)
        case = self.case_for("XND240018")
        last = self.outbound(case["case_id"])[-1]
        self.assertEqual(case["status"], "escalated")
        self.assertTrue(last["subject"].startswith("ESCALATION"))
        self.assertEqual(last["to_addr"], escalation.vendor_config(escalation.load_vendors(), "carrier", "UPS")["escalation_email"])
        self.assertIn(case["vendor_case_ref"], last["body"])
        self.follow_up_at(73)                                                     # escalated once, not every day
        self.assertEqual(len([e for e in self.outbound(case["case_id"]) if e["subject"].startswith("ESCALATION")]), 1)

    def test_movement_closes_the_case_and_queues_a_customer_update(self):
        case = self.case_for("XND240019")
        scan_time = parse_iso(case["last_event_at_open"]) + timedelta(hours=30)
        store.upsert_event(self.conn, feeds.event("carrier", "TEST-MOVE-1", "XND240019", M.OUT_FOR_DELIVERY,
                                                  scan_time, "Brooklyn, NY"), scan_time.isoformat())
        self.conn.commit()
        self.follow_up_at(31)
        closed = store.get_case(self.conn, case["case_id"])
        self.assertEqual(closed["status"], "resolved")
        self.assertIn("OUT_FOR_DELIVERY", closed["resolution"])
        self.assertTrue(store.find_task(self.conn, "XND240019", "consumer", "VENDOR_CASE_RESOLVED:%s" % case["case_id"]))


    def test_only_the_issues_own_evidence_closes_a_case(self):
        dispute = self.case_for("XND240027")   # FedEx delivery dispute
        later = parse_iso(dispute["last_event_at_open"]) + timedelta(hours=5)
        store.upsert_event(self.conn, feeds.event("broker", "TEST-CLR", "XND240027", M.IMPORT_CLEARED, later, "JFK"),
                           later.isoformat())
        store.upsert_event(self.conn, feeds.event("carrier", "TEST-SCAN", "XND240027", M.IN_TRANSIT, later, "Newark, NJ"),
                           later.isoformat())
        self.conn.commit()
        self.assertIsNone(escalation.moved_since(self.conn, dispute))   # a dispute waits for a person

        gap = self.case_for("XND240020")       # USPS visibility gap: a broker event is not a carrier scan
        store.upsert_event(self.conn, feeds.event("broker", "TEST-CLR-2", "XND240020",
                                                  M.IMPORT_CLEARED, parse_iso(gap["last_event_at_open"]) + timedelta(hours=2), "JFK"),
                           later.isoformat())
        self.assertIsNone(escalation.moved_since(self.conn, gap))

    def test_failed_vendor_email_is_not_claimed_and_is_retried(self):
        os.environ["XAGENT_NOW"] = "2026-12-06T15:00:00+00:00"
        self.conn.execute("DELETE FROM vendor_cases WHERE shipment_id='XND240018'")
        self.conn.commit()
        down = {"carrier": {"UPS": dict(escalation.load_vendors()["carrier"]["UPS"], transport_down=True)}}
        diag = store.load_diagnosis(self.conn, "XND240018")
        verification = {"conclusion": "no_update_confirmed", "sources": [], "checked_at": "2026-12-06T15:00:00+00:00"}
        case, opened = escalation.escalate(self.conn, self.bookings["XND240018"], diag, verification, self.rules,
                                           dict(escalation.load_vendors(), **down))
        self.assertTrue(opened)
        self.assertEqual(case["status"], "send_failed")
        self.assertEqual([e["delivery"] for e in self.outbound(case["case_id"])], ["failed"])
        line = compose.vendor_action_line(diag, self.bookings["XND240018"], case)
        self.assertTrue(line.startswith("We're contacting our delivery partner"))
        diagnoses = {d["shipment_id"]: d for d in store.load_all_diagnoses(self.conn)}
        counts = escalation.follow_up(self.conn, self.rules, diagnoses, self.bookings)   # transport back up
        self.assertGreaterEqual(counts["resent"], 1)
        self.assertEqual(self.outbound(case["case_id"])[0]["delivery"], "sent")
        self.assertIn(store.get_case(self.conn, case["case_id"])["status"], ("email_sent", "acknowledged"))


class CustomerReplyTest(unittest.TestCase):
    """What a customer may see, how short it is, and how messages outside the patterns are read."""

    @classmethod
    def setUpClass(cls):
        mockdata.generate()
        cls.conn = fresh_db()
        ingest.replay_webhook_stream(cls.conn)
        pipeline.diagnose_all_from_store(cls.conn)
        pipeline.run_daily(cls.conn, seed=1)

    def tearDown(self):
        os.environ.pop("XAGENT_LLM_URL", None)

    def test_disclosure_guard_blocks_internal_refs_and_allows_ours(self):
        leaked = ("We emailed USPS (our ref ESC-0003). UPS opened case UPS-CASE-364339 on Emirates SkyCargo MAWB "
                  "176-31000001; a public tracking service agrees. Flag CARRIER_VISIBILITY_GAP.")
        labels = {v.split(" in reply")[0] for v in grounding.disclosure_violations(leaked)}
        self.assertEqual(labels, {"internal case/task ref", "vendor ticket number", "partner name",
                                  "air waybill number", "backup tracking source", "internal code"})
        self.assertEqual(grounding.disclosure_violations("Brass lamp (XND240020), ticket TKT-0001, pickups, $18.40"), [])
        self.assertTrue(grounding.disclosure_violations("We've asked USPS to locate it."))   # carriers by role only

    def test_stall_reply_says_what_we_do_without_vendor_details(self):
        reply = ChatSession("+16175550110", self.conn, rng=random.Random(3)).respond("where is my brass lamp?")["reply"]
        self.assertIn("We've asked our delivery partner to locate it", reply)
        for internal in ("ESC-", "support", "emailed", "public track", "USPS", "lost", "can't give"):
            self.assertNotIn(internal, reply)
        self.assertLessEqual(len(reply.split()), 80)

    def test_repeat_question_with_nothing_new_is_short(self):
        session = ChatSession("+16175550110", self.conn, rng=random.Random(3))
        session.respond("where is my brass lamp?")
        again = session.respond("when will it arrive?")["reply"]
        self.assertTrue(again.startswith("No change on your Brass lamp"))
        self.assertIn("Sorry for the delay", again)

    def test_small_talk_and_out_of_scope_answer_directly_without_a_ticket(self):
        session = ChatSession("+16175550110", self.conn, rng=random.Random(3))
        for text, phrase in (("thanks!", "You're welcome"), ("is my lamp insured?", "can only see tracking")):
            result = session.respond(text)
            self.assertEqual((result["mode"], result["handoff"]), ("direct", False))
            self.assertIn(phrase, result["reply"])

    def test_intent_patterns_on_edge_phrasings(self):
        self.assertEqual(understand("how heavy was the box when it shipped?")["intents"], ["out_of_scope"])
        self.assertIn("status", understand("how much is the customs duty?")["intents"])
        self.assertEqual(understand("ok thanks")["intents"], ["thanks"])
        self.assertTrue(understand("is it coming")["defaulted"])

    def test_proactive_message_that_leaks_is_blocked_into_an_ops_task(self):
        booking = {b["shipment_id"]: b for b in ingest.load_manifest()}["XND240020"]
        diag = store.load_diagnosis(self.conn, "XND240020")
        task = outbound.queue_customer_message(self.conn, diag, booking, "TEST_LEAK",
                                               "We emailed USPS support (our ref ESC-0001).", "2026-12-06T15:00:00+00:00")
        queued = [t for t in store.outbound_tasks(self.conn) if t["task_id"] == task][0]
        self.assertEqual((queued["audience"], queued["reason"]), ("xindus_ops", "BLOCKED:TEST_LEAK"))
        self.assertFalse([t for t in store.outbound_tasks(self.conn) if t["reason"] == "TEST_LEAK"])

    def test_public_tracker_evidence_classes(self):
        scan = parse_iso("2026-12-01T10:00:00+00:00")
        self.assertEqual(escalation.public_tracker_result(scan + timedelta(minutes=4), scan), "same_as_carrier")
        self.assertEqual(escalation.public_tracker_result(scan + timedelta(hours=3), scan), "newer_scan")
        self.assertEqual(escalation.public_tracker_result(scan - timedelta(hours=3), scan), "behind")
        self.assertEqual(escalation.public_tracker_result(None, scan), "no_data")
        self.assertFalse({"behind", "no_data", "unreachable"} & escalation.CONFIRMING_RESULTS)

    def test_reply_gate_blocks_a_leak_on_any_path(self):
        session = ChatSession("+14155550101", self.conn, rng=random.Random(3))
        session.owned[0] = dict(session.owned[0], item="Emirates SkyCargo ESC-9999 set")   # poisoned data
        result = session.respond("all my orders")
        self.assertEqual(result["mode"], "overview")
        self.assertNotIn("ESC-9999", result["reply"])
        self.assertTrue(result["handoff"])
        self.assertIn("specialist", result["reply"])

    def test_no_checkpoint_and_failed_refresh_gives_a_safe_answer(self):
        session = ChatSession("+16175550110", self.conn, rng=random.Random(3))
        session.current_diagnosis = lambda booking, check_all=False: (None, {"pipeline": {"status": "failed"}})
        result = session.respond("where is my brass lamp?")
        self.assertIn("can't see any tracking for XND240020", result["reply"])
        self.assertTrue(result["handoff"])

    def test_conversation_reuses_its_ticket_and_carries_the_transcript(self):
        session = ChatSession("+16175550110", self.conn, rng=random.Random(3))
        first = session.respond("I want a refund for the messenger bag")["ticket"]
        second = session.respond("refund the messenger bag please")["ticket"]
        self.assertEqual(first["ticket_id"], second["ticket_id"])
        saved = store.load_ticket(self.conn, second["ticket_id"])
        self.assertEqual(saved["customer"]["phone"], "+16175550110")
        self.assertEqual(saved["transcript"][-1]["text"], "refund the messenger bag please")
        anonymous = ChatSession("+14155550101", self.conn, rng=random.Random(3)).respond("human please")["ticket"]
        self.assertEqual(anonymous["customer"]["phone"], "+14155550101")

    def test_outbox_queues_a_fresh_notice_when_a_problem_recurs(self):
        booking = {b["shipment_id"]: b for b in ingest.load_manifest()}["XND240019"]
        diag = store.load_diagnosis(self.conn, "XND240019")
        at = "2026-12-06T15:00:00+00:00"
        first = outbound.queue_customer_message(self.conn, diag, booking, "TEST_GAP", "Duffel: first wording.", at)
        again = outbound.queue_customer_message(self.conn, diag, booking, "TEST_GAP", "Duffel: newer wording.", at)
        self.assertEqual(first, again)
        self.assertEqual([t["message"] for t in store.outbound_tasks(self.conn) if t["task_id"] == first], ["Duffel: newer wording."])
        store.clear_alerts_except(self.conn, "XND240019", [])          # problem cleared
        recurred = outbound.queue_customer_message(self.conn, diag, booking, "TEST_GAP", "Duffel: stuck again.", at)
        self.assertNotEqual(first, recurred)

    def test_old_database_schema_is_migrated(self):
        handle, path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        import sqlite3
        old = sqlite3.connect(path)
        old.executescript("""CREATE TABLE outbound_tasks (task_id TEXT PRIMARY KEY, shipment_id TEXT NOT NULL,
            audience TEXT NOT NULL, reason TEXT NOT NULL, message TEXT NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, UNIQUE (shipment_id, audience, reason));
            INSERT INTO outbound_tasks VALUES ('ACT-0001','X','consumer','R','m','queued','t');
            CREATE TABLE tickets (ticket_id TEXT PRIMARY KEY, shipment_id TEXT, created_at TEXT NOT NULL, body TEXT NOT NULL);""")
        old.close()
        conn = store.connect(path)
        self.assertEqual(len(store.outbound_tasks(conn)), 1)
        conn.execute("UPDATE outbound_tasks SET status='superseded'")
        store.queue_task(conn, "X", "consumer", "R", "again", "t")       # allowed now: the old one is superseded
        self.assertEqual(len(store.outbound_tasks(conn)), 2)
        self.assertIn("phone", {r["name"] for r in conn.execute("PRAGMA table_info(tickets)")})

    def test_model_output_is_validated_against_the_label_list(self):
        self.assertEqual(llm.validated('{"intents": ["refund", "delete_database", "refund"]}'), {"intents": ["refund"]})
        self.assertIsNone(llm.validated('{"intents": ["delete_database"]}'))
        self.assertIsNone(llm.validated("not json"))
        self.assertIsNone(llm.validated('{"intents": [["refund"]]}'))
        self.assertIsNone(llm.validated('{"intents": "refund"}'))

    def test_model_server_down_falls_back_to_rules_quickly(self):
        os.environ["XAGENT_LLM_URL"] = "http://127.0.0.1:9"   # nothing listens on the discard port
        result = ChatSession("+16175550110", self.conn, rng=random.Random(3)).respond("is it coming")
        self.assertEqual(result["intent_source"], "rules")
        self.assertIn("error", result["llm"])
        self.assertLess(result["llm"]["latency_ms"], llm.TIMEOUT_S * 1000 + 200)


if __name__ == "__main__":
    unittest.main()
