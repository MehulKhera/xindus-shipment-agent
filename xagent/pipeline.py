"""Pipeline: refresh -> ingest -> timeline -> diagnose -> checkpoint, per shipment, plus the daily job.

Checkpointing: every stage run is recorded in pipeline_runs, and each shipment keeps its last GOOD
diagnosis. If a stage or one shipment fails, the last good diagnosis stays in place (with its
computed_at) instead of everything going dark. Next-to-latest beats nothing.
"""
import uuid

from xagent import alerts, diagnosis, escalation, ingest, partner_api, store, timeline
from xagent import milestones as M
from xagent.clock import now_utc, to_iso

ALL_PARTNERS = ("airline", "broker", "carrier")


def partners_to_check(stage):
    """Ask whoever holds the parcel now and whoever reports the next milestone."""
    if stage is None:
        return list(ALL_PARTNERS)
    rules = diagnosis.load_rules()
    owners = {M.MILESTONE_OWNER.get(stage)}
    next_milestone = rules["stage_hours"].get(stage, {}).get("next")
    if next_milestone:
        owners.add(M.MILESTONE_OWNER.get(next_milestone))
    if stage == M.IMPORT_HOLD:
        owners.add("carrier")   # a carrier scan after a hold is how a contradiction shows up
    return [partner for partner in ALL_PARTNERS if partner in owners]


def refresh_shipment(conn, booking, indexes, truth, rng, partners, budget_s=partner_api.DEFAULT_BUDGET_S, force=None):
    """Pull partner APIs for one shipment and ingest whatever comes back. Never raises.

    If the carrier gives us nothing, fall back to the public tracker (the founder's backup idea),
    tagged with its provenance so it is never mistaken for the carrier itself.
    """
    results = {}
    seen_at = to_iso(now_utc())
    for partner in partners:
        response = partner_api.fetch_partner(truth, partner, partner_api.partner_ref(partner, booking), rng,
                                             budget_s, force)
        counts = {"new": 0, "duplicate": 0, "corrected": 0, "quarantined": 0}
        for record in response["records"]:
            ingest.ingest_record(conn, partner, "api_pull", seen_at, record, indexes, counts)
        store.record_feed_attempt(conn, partner, response["status"] == "ok", response["error"])
        status = response["status"]
        partner_new = counts["new"] + counts["corrected"]   # only the partner's own events count as new
        if status == "failed" and partner == "carrier":
            backup = partner_api.fetch_public_tracker(truth, booking["carrier_tracking"])
            backup_counts = {"new": 0, "duplicate": 0, "corrected": 0, "quarantined": 0}
            for record in backup:
                ingest.ingest_record(conn, "public_tracker", "public_tracker", seen_at, record, indexes, backup_counts)
            if backup:
                status = "fallback_public"
        results[partner] = {"status": status, "at": seen_at, "attempts": response["attempts"],
                            "error": response["error"], "new_events": partner_new}
    conn.commit()
    return results


def diagnose_shipment(conn, booking, rules, refresh=None, run_id="adhoc"):
    """Rebuild the timeline from stored events, diagnose, and checkpoint the result."""
    built = timeline.build_timeline(booking["shipment_id"], store.events_for(conn, booking["shipment_id"]), rules)
    result = diagnosis.diagnose(booking, built, rules, refresh)
    store.save_diagnosis(conn, result, run_id, store.events_watermark(conn, booking["shipment_id"]))
    conn.commit()
    return result


def is_finished(diag):
    return bool(diag and diag.get("stage") == M.DELIVERED and not diag.get("flags"))


def run_stage(conn, run_id, stage, work):
    """Run one pipeline stage; record ok / partial / failed. A failed stage leaves prior checkpoints intact."""
    store.start_stage(conn, run_id, stage)
    try:
        detail = work()
    except Exception as error:   # stage-level safety net: record it, keep last good outputs
        store.finish_stage(conn, run_id, stage, "failed", {"error": repr(error)})
        return None
    status = "partial" if detail.get("failed") else "ok"
    store.finish_stage(conn, run_id, stage, status, detail)
    return detail


def run_daily(conn, seed=None):
    """The morning cron: reconcile every open shipment against partner APIs, re-diagnose, escalate confirmed
    stalls to vendors, follow up open vendor tickets, alert.

    Webhooks are the fast path; this pull is the safety net for webhooks that never arrived.
    """
    run_id = "daily-%s" % uuid.uuid4().hex[:8]
    rules = diagnosis.load_rules()
    manifest = ingest.load_manifest()
    indexes = ingest.build_indexes(manifest)
    truth = partner_api.load_truth()
    rng = partner_api.seeded_rng(seed)
    refresh_by_shipment = {}

    def sync():
        failed, recovered = [], 0
        for booking in manifest:
            previous = store.load_diagnosis(conn, booking["shipment_id"])
            if is_finished(previous):
                continue
            result = refresh_shipment(conn, booking, indexes, truth, rng, list(ALL_PARTNERS))
            refresh_by_shipment[booking["shipment_id"]] = result
            recovered += sum(r["new_events"] for r in result.values())
            failed += ["%s:%s" % (booking["shipment_id"], p) for p, r in result.items() if r["status"] == "failed"]
        return {"shipments_synced": len(refresh_by_shipment), "new_events": recovered, "failed": failed}

    def diagnose_all():
        failed = []
        for booking in manifest:
            try:
                diagnose_shipment(conn, booking, rules, refresh_by_shipment.get(booking["shipment_id"]), run_id)
            except Exception as error:   # one bad shipment must not freeze the rest
                failed.append({"shipment_id": booking["shipment_id"], "error": repr(error)})
        return {"diagnosed": len(manifest) - len(failed), "failed": failed}

    def escalate_stalls():
        """Cross-check every stall a vendor can act on (using this morning's pull) and open vendor tickets."""
        opened, confirmed, skipped = [], 0, 0
        vendors = escalation.load_vendors()
        for booking in manifest:
            diag = store.load_diagnosis(conn, booking["shipment_id"])
            refresh = refresh_by_shipment.get(booking["shipment_id"])
            if not diag or not refresh or not escalation.is_eligible(diag, rules):
                continue
            verification = escalation.cross_check(conn, booking, diag, refresh, truth, indexes)
            case, opened_now = escalation.escalate(conn, booking, diag, verification, rules, vendors)
            if opened_now:
                opened.append("%s:%s->%s" % (case["case_id"], booking["shipment_id"], case["vendor_name"]))
            confirmed += verification["conclusion"] in ("no_update_confirmed", "unreachable")
            skipped += case is None
        return {"stalls_confirmed": confirmed, "cases_opened": opened, "not_escalated": skipped}

    def vendor_follow_up():
        diagnoses = {d["shipment_id"]: d for d in store.load_all_diagnoses(conn)}
        return escalation.follow_up(conn, rules, diagnoses, indexes["by_id"])

    def alert():
        drafted = alerts.scan(conn, manifest, store.load_all_diagnoses(conn), rules, dispatch=True)
        return {"alerts": len([a for a in drafted if not a["suppressed"]]),
                "suppressed": len([a for a in drafted if a["suppressed"]])}

    summary = {"run_id": run_id}
    summary["sync"] = run_stage(conn, run_id, "sync", sync)
    summary["diagnose"] = run_stage(conn, run_id, "diagnose", diagnose_all)
    summary["escalate"] = run_stage(conn, run_id, "escalate", escalate_stalls)
    summary["vendor_follow_up"] = run_stage(conn, run_id, "vendor_follow_up", vendor_follow_up)
    summary["alerts"] = run_stage(conn, run_id, "alerts", alert)
    return summary


def diagnose_all_from_store(conn):
    """After a webhook replay: diagnose every shipment from what we have, no partner calls."""
    rules = diagnosis.load_rules()
    run_id = "ingest-%s" % uuid.uuid4().hex[:8]
    for booking in ingest.load_manifest():
        diagnose_shipment(conn, booking, rules, None, run_id)
    return run_id
