"""The chat agent. One ChatSession per customer phone number (WhatsApp identity).

Per message:
  1. understand  intents + shipment references from patterns; a message no pattern explains is labelled by
                 the self-hosted open-source model (agent/llm.py), validated against a closed label list
  2. resolve     which shipment(s): explicit id (ownership checked first), "the other one", item words,
                 conversation focus, or ask. Small talk / out-of-scope questions get a direct answer.
  3. refresh     live partner check within a time budget -> ingest -> re-diagnose (checkpoint on failure)
  4. compose     consumer reply (disclosure rule in compose.py) + seller and partner drafts from the diagnosis
  5. verify      grounding check on every date, amount and commitment
  6. hand off    refunds / cancellations / disputes / low confidence -> ticket, with a partial answer
"""
import json
import logging
import random
import time

from xagent import compose, diagnosis, escalation, feeds, ingest, outbound, partner_api, pipeline, store
from xagent import milestones as M
from xagent.agent import grounding, handoff, llm, policy
from xagent.agent.understand import match_by_item, match_items_mentioned, understand
from xagent.clock import now_utc, to_iso

CHAT_REFRESH_BUDGET_S = 0.6
HANDOFF_INTENT_LINES = {"refund", "cancel", "human", "address_change"}
# Intents answered without looking a parcel up ("thanks", "is it insured?"), unless a parcel intent is also present.
DIRECT_INTENTS = {"thanks", "greeting", "out_of_scope"}
PARCEL_INTENTS = {"status", "eta", "refund", "cancel", "not_received", "human", "address_change", "list_all",
                  "lost_question", "recheck", "other_one"}
# "my wallet?" / "the brass lamp" / "XND240001?" is a status question; no need to ask the model.
BARE_PARCEL_MAX_WORDS = 4
log = logging.getLogger("xagent.chat")


class ChatSession:
    def __init__(self, phone, conn, manifest=None, truth=None, rng=None, force_api=None):
        self.phone = phone
        self.conn = conn
        self.manifest = manifest or ingest.load_manifest()
        self.indexes = ingest.build_indexes(self.manifest)
        self.owned = [booking for booking in self.manifest if booking["customer_phone"] == phone]
        self.truth = truth or partner_api.load_truth()
        self.rng = rng or random.Random()
        self.force_api = force_api
        self.rules = diagnosis.load_rules()
        self.focus = None
        self.told = {}   # shipment_id -> answer_signature of the last full answer in this chat
        self.first_name = self.owned[0]["customer_name"].split()[0] if self.owned else None

    # ---- resolution ------------------------------------------------------------------------

    def checkpoint(self, booking):
        return store.load_diagnosis(self.conn, booking["shipment_id"])

    def resolve(self, text, parsed):
        """Returns (bookings, line, mode). mode: single | overview | refused | clarify."""
        intents = parsed["intents"]
        for reference in parsed["references"]:
            booking = self.indexes["by_id"].get(reference) or self.indexes["by_tracking"].get(reference)
            if booking is None:
                return [], policy.unknown_reference_line(reference), "refused"
            if booking["customer_phone"] != self.phone:
                return [], policy.foreign_shipment_line(), "refused"
        explicit = [self.indexes["by_id"].get(r) or self.indexes["by_tracking"].get(r) for r in parsed["references"]]
        if len(explicit) == 1:
            return explicit, None, "single"
        if explicit:
            return explicit, "Here are the shipments you asked about:", "overview"
        if not self.owned:
            return [], ("I couldn't find any shipments linked to this number. Could you share your Xindus "
                        "shipment number? It starts with XND."), "clarify"
        if "other_one" in intents:
            others = [b for b in self.owned if b["shipment_id"] != self.focus]
            pick = match_by_item(text, others) or (others[0] if len(others) == 1 else None)
            if pick:
                return [pick], None, "single"
            active = [b for b in others if not pipeline.is_finished(self.checkpoint(b))]
            if self.focus and len(active) == 1:
                # "the other one" with one open shipment left: that's the one; say what we skipped.
                finished = [b for b in others if b is not active[0]]
                note = " ".join("(Your %s was delivered on %s.)" % (b["item"], self.delivered_day(b)) for b in finished)
                return active, note, "single"
            return others, "You have %d other shipments with us. Which one do you mean?" % len(others), "overview"
        mentioned = match_items_mentioned(text, self.owned)
        if len(mentioned) > 1:
            return mentioned, "Here are the shipments you asked about:", "overview"
        by_item = match_by_item(text, self.owned)
        if by_item:
            return [by_item], None, "single"
        if "list_all" in intents:
            return self.owned, "Here are your shipments with us:", "overview"
        if self.focus:
            return [self.indexes["by_id"][self.focus]], None, "single"
        if len(self.owned) == 1:
            return self.owned, None, "single"
        active = [b for b in self.owned if not pipeline.is_finished(self.checkpoint(b))]
        if len(active) == 1:
            return active, None, "single"
        return self.owned, "You have %d shipments with us. Which one would you like details on?" % len(self.owned), "overview"

    def delivered_day(self, booking):
        diag = self.checkpoint(booking)
        return compose.day(diag["stage_since"], booking["consumer_tz"])

    # ---- data ------------------------------------------------------------------------------

    def current_diagnosis(self, booking, check_all=False):
        """Live check within budget, else the last good checkpoint. Never raises to the customer."""
        last_good = self.checkpoint(booking)
        if pipeline.is_finished(last_good) and not check_all:
            return last_good, {}
        try:
            stage = last_good.get("stage") if last_good else None
            partners = list(pipeline.ALL_PARTNERS) if check_all else pipeline.partners_to_check(stage)
            refresh = pipeline.refresh_shipment(self.conn, booking, self.indexes, self.truth, self.rng,
                                                partners, CHAT_REFRESH_BUDGET_S, self.force_api)
            return pipeline.diagnose_shipment(self.conn, booking, self.rules, refresh, run_id="chat"), refresh
        except Exception as error:   # serve next-to-latest rather than nothing
            return last_good, {"pipeline": {"status": "failed", "error": repr(error)}}

    def confirm_and_escalate(self, booking, diag, refresh):
        """For a stall a vendor can act on: make sure the owning partner was checked live, cross-check,
        then open (or reuse) a vendor ticket. Returns (diag, refresh, verification, case, new_case)."""
        existing = store.latest_case_for_shipment(self.conn, booking["shipment_id"])
        open_case = existing if existing and existing["status"] != "resolved" else None
        if not escalation.is_eligible(diag, self.rules):
            return diag, refresh, None, open_case, False
        owner = diag["flags"][0]["owner"]
        if owner not in refresh:
            refresh = dict(refresh, **pipeline.refresh_shipment(
                self.conn, booking, self.indexes, self.truth, self.rng, [owner], CHAT_REFRESH_BUDGET_S, self.force_api))
            diag = pipeline.diagnose_shipment(self.conn, booking, self.rules, refresh, run_id="chat")
            if not escalation.is_eligible(diag, self.rules):
                return diag, refresh, None, open_case, False
        verification = escalation.cross_check(self.conn, booking, diag, refresh, self.truth, self.indexes)
        if verification["conclusion"] == "update_found":
            diag = pipeline.diagnose_shipment(self.conn, booking, self.rules, refresh, run_id="chat")
            return diag, refresh, verification, open_case, False
        case, opened_now = escalation.escalate(self.conn, booking, diag, verification, self.rules)
        return diag, refresh, verification, case or open_case, opened_now

    def record_non_receipt(self, booking, text):
        """Customer says a 'delivered' parcel never arrived: log it as evidence, then re-diagnose."""
        claim = {"claim_id": "CHAT-%s-%d" % (booking["shipment_id"][-4:], int(time.time() * 1000)),
                 "shipment_id": booking["shipment_id"], "reported_at": to_iso(now_utc()), "text": text}
        store.upsert_event(self.conn, feeds.consumer_claim_event(claim), to_iso(now_utc()))
        return pipeline.diagnose_shipment(self.conn, booking, self.rules, None, run_id="chat")

    # ---- reply -----------------------------------------------------------------------------

    def freshness_note(self, refresh, diag, booking):
        """Say when the answer is not live. Which backup source we used is internal (disclosure rule)."""
        if any(r["status"] == "fallback_public" for r in refresh.values()):
            return "(The carrier's system didn't respond just now, so this is the latest scan available.)"
        failed = [partner for partner, r in refresh.items() if r["status"] == "failed"]
        if failed and diag.get("data_as_of"):
            return "(I couldn't get a live update just now; this is our latest confirmed information.)"
        return None

    def understand_message(self, text):
        """Patterns first. Only a message no intent pattern explains goes to the model (a parcel named in it
        doesn't tell us what they want). Which parcel they mean is always resolved deterministically."""
        parsed = understand(text)
        parsed["llm"] = None
        just_names_a_parcel = parsed["references"] or (len(text.split()) <= BARE_PARCEL_MAX_WORDS
                                                       and match_by_item(text, self.owned))
        if not parsed["defaulted"] or just_names_a_parcel or not llm.enabled():
            return parsed
        labels = llm.classify(text)
        parsed["llm"] = labels
        if "error" in labels:
            return parsed   # deterministic reading (status) stands
        intents = labels["intents"]
        if not set(intents) & (PARCEL_INTENTS | DIRECT_INTENTS):
            intents = intents + ["status"]
        parsed.update(intents=intents, intent_source="llm")
        return parsed

    def direct_reply(self, intents):
        """Small talk and questions tracking data can't answer: short, no parcel lookup, no ticket."""
        lines = []
        if "greeting" in intents:
            lines.append("Hi %s! Which parcel can I help with?" % self.first_name if self.first_name else "Hi! How can I help?")
        if "out_of_scope" in intents:
            lines.append(policy.POLICY_LINES["out_of_scope"])
        if "thanks" in intents:
            lines.append(policy.POLICY_LINES["thanks"])
        return lines

    def respond(self, text):
        started = time.perf_counter()
        text = text[:policy.MAX_MESSAGE_CHARS]
        parsed = self.understand_message(text)
        intents = parsed["intents"]
        lines = policy.policy_preamble(intents)
        result = {"policy_lines": len(lines), "intents": intents, "intent_source": parsed["intent_source"], "llm": parsed["llm"], "mode": None,
                  "shipment_ids": [], "confidence": None, "handoff": False, "ticket": None, "drafts": {},
                  "cited_refs": [], "sources_checked": {}, "grounding_violations": [], "top_flag": None}
        if set(intents) & DIRECT_INTENTS and not set(intents) & PARCEL_INTENTS and not parsed["references"]:
            result["mode"] = "direct"
            return self.finish(result, lines + self.direct_reply(intents), started)
        bookings, resolution_line, mode = self.resolve(text, parsed)
        result.update(mode=mode, shipment_ids=[b["shipment_id"] for b in bookings])

        if mode in ("refused", "clarify"):
            lines.append(resolution_line)
            self.open_ticket_if_promised(result, None, None, text, intents)
            return self.finish(result, lines, started)

        if mode == "overview":
            diagnoses = [self.checkpoint(b) for b in bookings]
            lines.append(resolution_line)
            lines.append("\n".join("- " + compose.consumer_one_liner(d, b) for d, b in zip(diagnoses, bookings)))
            result["grounding_violations"] = grounding.check("\n".join(lines), diagnoses, bookings[0]["consumer_tz"])
            self.open_ticket_if_promised(result, None, None, text, intents)
            return self.finish(result, lines, started)

        booking = bookings[0]
        if resolution_line:
            lines.append(resolution_line)
        diag, refresh = self.current_diagnosis(booking, check_all="recheck" in intents)
        if "not_received" in intents and diag.get("stage") == M.DELIVERED and not any(
                f["code"] == "DELIVERY_DISPUTED" for f in diag["flags"]):
            diag = self.record_non_receipt(booking, text)
        diag, refresh, verification, case, new_case = self.confirm_and_escalate(booking, diag, refresh)
        follow_ups = outbound.queue_follow_ups(self.conn, diag, booking)
        signature = compose.answer_signature(diag, case)
        if diag.get("flags") and self.told.get(booking["shipment_id"]) == signature:
            consumer_text, cited = compose.consumer_no_change(diag, booking, case, follow_ups, "eta" in intents), []
        else:
            consumer_text, cited = compose.consumer_message(diag, booking, self.freshness_note(refresh, diag, booking),
                                                            refs=follow_ups, case=case, verification=verification,
                                                            lead_with_eta="eta" in intents)
        self.told[booking["shipment_id"]] = signature
        actions = {"verification": verification, "vendor_case": case}
        consumer_text = " ".join(filter(None, [consumer_text, self.answer_side_question(intents, diag)]))
        drafts = {"consumer": consumer_text, "seller": compose.seller_message(diag, booking),
                  "partner": compose.partner_message(diag, booking)}
        violations = grounding.check(consumer_text, [diag], booking["consumer_tz"], actions)
        if drafts["seller"]:
            violations += grounding.check(drafts["seller"], [diag], "Asia/Kolkata")

        reasons = policy.handoff_reasons(intents, diag)
        if violations:
            reasons.append("grounding check failed: %s" % "; ".join(violations))
            consumer_text = "Let me get a specialist to confirm the details of %s for you." % booking["shipment_id"]
        lines.append(consumer_text)
        if reasons:
            result["ticket"] = self.persist_ticket(handoff.build_ticket(booking, diag, text, intents, reasons, drafts))
            result["handoff"] = True
            if not set(intents) & HANDOFF_INTENT_LINES:
                lines.append("I've passed this to a specialist (ticket %s), who will follow up here." % result["ticket"]["ticket_id"])
            else:
                lines.append("Your ticket number is %s." % result["ticket"]["ticket_id"])

        self.focus = booking["shipment_id"]
        result.update(confidence=diag.get("confidence"), drafts=drafts, cited_refs=cited, follow_ups=follow_ups,
                      verification=verification, vendor_case=case, vendor_case_opened=new_case,
                      top_flag=diag["flags"][0]["code"] if diag.get("flags") else None,
                      sources_checked=refresh, grounding_violations=violations)
        return self.finish(result, lines, started)

    def open_ticket_if_promised(self, result, booking, diag, text, intents):
        """The policy line tells the customer we passed their request on; make that true even when we
        could not yet tell which shipment it is about."""
        reasons = policy.handoff_reasons(intents, diag)
        if reasons:
            result["ticket"] = self.persist_ticket(handoff.build_ticket(booking, diag, text, intents, reasons, {}))
            result["handoff"] = True

    def persist_ticket(self, ticket):
        store.save_ticket(self.conn, ticket, to_iso(now_utc()))
        return ticket

    def answer_side_question(self, intents, diag):
        """Direct answers to 'is it lost?' and 'give me the seller's number', from the diagnosis only."""
        if "lost_question" in intents and diag.get("stage") and not diag["flags"]:
            return "There's no sign in our tracking data that it's lost."
        if "lost_question" in intents and diag.get("flags") and diag["flags"][0]["code"] != "CARRIER_VISIBILITY_GAP":
            return "There's no sign in our tracking data that it's lost; the delay is explained above."
        return None

    def finish(self, result, lines, started):
        result["reply"] = "\n\n".join(line for line in lines if line)
        result["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
        log.info(json.dumps({
            "event": "chat_turn", "intents": result["intents"], "intent_source": result["intent_source"],
            "llm_error": (result["llm"] or {}).get("error"), "llm_ms": (result["llm"] or {}).get("latency_ms"),
            "mode": result["mode"], "shipments": result["shipment_ids"], "top_flag": result["top_flag"],
            "vendor_case": (result.get("vendor_case") or {}).get("case_id"),
            "vendor_case_opened": result.get("vendor_case_opened", False),
            "ticket": (result["ticket"] or {}).get("ticket_id"), "violations": len(result["grounding_violations"]),
            "words": len(result["reply"].split()), "latency_ms": result["latency_ms"]}))
        return result
