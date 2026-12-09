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
# Requests that need something done (not just information); never dropped when several parcels are in scope.
ACTION_INTENTS = {"not_received", "refund", "cancel", "human", "address_change"}
MAX_PARCELS_PER_REPLY = 3
TRANSCRIPT_TURNS = 6        # last 6 messages (customer and agent) ride on a handoff ticket, ending with the trigger
OFFER_PERSON_AFTER = 2      # consecutive "no change" answers on the same parcel before we offer a person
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
        self.unchanged_streak = {}   # shipment_id -> consecutive "no change" answers
        self.transcript = []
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
            return "(Live update unavailable just now; this is our latest confirmed information.)"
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
        self.transcript.append({"from": "customer", "text": text})
        parsed = self.understand_message(text)
        intents = parsed["intents"]
        lines = policy.policy_preamble(intents)
        result = {"policy_lines": len(lines), "intents": intents, "intent_source": parsed["intent_source"],
                  "llm": parsed["llm"], "mode": None, "shipment_ids": [], "confidence": None, "handoff": False,
                  "ticket": None, "tickets": [], "drafts": {}, "cited_refs": [], "sources_checked": {},
                  "grounding_violations": [], "top_flag": None}
        if set(intents) & DIRECT_INTENTS and not set(intents) & PARCEL_INTENTS and not parsed["references"]:
            result["mode"] = "direct"
            return self.finish(result, lines + self.direct_reply(intents), started, [])
        bookings, resolution_line, mode = self.resolve(text, parsed)
        result.update(mode=mode, shipment_ids=[b["shipment_id"] for b in bookings])
        actionable = set(intents) & ACTION_INTENTS

        if mode in ("refused", "clarify"):
            lines.append(resolution_line)
            self.hand_off_if_needed(result, None, None, text, intents, {}, candidates=self.owned if mode == "clarify" else [])
            return self.finish(result, lines, started, [])

        if mode == "overview" and not (actionable and parsed["references"]):
            diagnoses = [self.checkpoint(b) for b in bookings]
            lines.append(resolution_line)
            lines.append("\n".join("- " + compose.consumer_one_liner(d, b) if d else "- %s (%s): no tracking yet"
                                   % (b["item"], b["shipment_id"]) for d, b in zip(diagnoses, bookings)))
            if actionable:   # an action about "one of these": ask which, and never drop the request
                lines.append("Which of these is it about?")
                self.hand_off_if_needed(result, None, None, text, intents, {}, candidates=bookings)
            return self.finish(result, lines, started, [self.evidence(d, b) for d, b in zip(diagnoses, bookings) if d])

        # One parcel, or an action about parcels the customer named explicitly: answer each in turn.
        selected = bookings[:MAX_PARCELS_PER_REPLY]
        if resolution_line and mode == "single":
            lines.append(resolution_line)
        answers = [self.answer_parcel(booking, text, intents, result) for booking in selected]
        lines += [answer["text"] for answer in answers]
        if len(bookings) > len(selected):
            lines.append("Ask me about %s separately and I'll check those too."
                         % ", ".join(b["shipment_id"] for b in bookings[len(selected):]))
        if result["tickets"]:
            ids = ", ".join(t["ticket_id"] for t in result["tickets"])
            lines.append("Your ticket number is %s." % ids if set(intents) & HANDOFF_INTENT_LINES else
                         "I've passed this to a specialist (ticket %s), who will follow up here." % ids)
        last = answers[-1]
        self.focus = selected[-1]["shipment_id"]
        result.update(confidence=last["diag"].get("confidence") if last["diag"] else None, drafts=last["drafts"],
                      cited_refs=[ref for a in answers for ref in a["cited"]], follow_ups=last["follow_ups"],
                      verification=last["verification"], vendor_case=last["case"], vendor_case_opened=last["new_case"],
                      top_flag=last["top_flag"], sources_checked=last["refresh"])
        return self.finish(result, lines, started, [a["evidence"] for a in answers if a["evidence"]])

    def answer_parcel(self, booking, text, intents, result):
        """Check, act on and describe one parcel. Opens or reuses its handoff ticket; doesn't finalise the reply."""
        diag, refresh = self.current_diagnosis(booking, check_all="recheck" in intents)
        if diag is None:   # no checkpoint and the live refresh failed: say so, and get a person on it
            self.hand_off_if_needed(result, booking, None, text, intents, {}, extra_reasons=["no diagnosis available"])
            return {"text": "I can't see any tracking for %s right now." % booking["shipment_id"], "diag": None,
                    "drafts": {}, "cited": [], "follow_ups": {}, "verification": None, "case": None, "new_case": False,
                    "top_flag": None, "refresh": refresh, "evidence": None}
        if "not_received" in intents and diag.get("stage") == M.DELIVERED and not any(
                f["code"] == "DELIVERY_DISPUTED" for f in diag["flags"]):
            diag = self.record_non_receipt(booking, text)
        diag, refresh, verification, case, new_case = self.confirm_and_escalate(booking, diag, refresh)
        follow_ups = outbound.queue_follow_ups(self.conn, diag, booking)
        signature = compose.answer_signature(diag, case)
        unchanged = bool(diag.get("flags")) and self.told.get(booking["shipment_id"]) == signature
        self.unchanged_streak[booking["shipment_id"]] = self.unchanged_streak.get(booking["shipment_id"], 0) + 1 if unchanged else 0
        self.told[booking["shipment_id"]] = signature
        if unchanged:
            consumer_text, cited = compose.consumer_no_change(diag, booking, case, follow_ups, "eta" in intents), []
            if self.unchanged_streak[booking["shipment_id"]] >= OFFER_PERSON_AFTER and "human" not in intents:
                consumer_text += " " + policy.POLICY_LINES["offer_person"]
        else:
            consumer_text, cited = compose.consumer_message(diag, booking, self.freshness_note(refresh, diag, booking),
                                                            refs=follow_ups, case=case, verification=verification,
                                                            lead_with_eta="eta" in intents)
        consumer_text = " ".join(filter(None, [consumer_text, self.answer_side_question(intents, diag)]))
        drafts = {"consumer": consumer_text, "seller": compose.seller_message(diag, booking),
                  "partner": compose.partner_message(diag, booking)}
        extra = []
        if drafts["seller"] and grounding.check(drafts["seller"], [diag], "Asia/Kolkata"):   # seller boundary
            extra.append("seller draft failed the guard")
            drafts["seller"] = None
        self.hand_off_if_needed(result, booking, diag, text, intents, drafts, extra_reasons=extra)
        return {"text": consumer_text, "diag": diag, "drafts": drafts, "cited": cited, "follow_ups": follow_ups,
                "verification": verification, "case": case, "new_case": new_case, "refresh": refresh,
                "top_flag": diag["flags"][0]["code"] if diag.get("flags") else None,
                "evidence": self.evidence(diag, booking, {"verification": verification, "vendor_case": case})}

    @staticmethod
    def evidence(diag, booking, actions=None):
        return {"diag": diag, "zone": booking["consumer_tz"], "actions": actions or {}}

    # ---- handoff ---------------------------------------------------------------------------

    def hand_off_if_needed(self, result, booking, diag, text, intents, drafts, candidates=(), extra_reasons=()):
        """Open (or add to) this conversation's ticket when policy says a person must decide. One open ticket per
        conversation and parcel: asking three times appends context instead of creating three tickets."""
        reasons = policy.handoff_reasons(intents, diag) + list(extra_reasons)
        if not reasons:
            return None
        ticket = self.upsert_ticket(booking, diag, text, intents, reasons, drafts, candidates)
        if ticket and ticket["ticket_id"] not in [t["ticket_id"] for t in result["tickets"]]:
            result["tickets"].append(ticket)
            result["ticket"], result["handoff"] = ticket, True
        return ticket

    def upsert_ticket(self, booking, diag, text, intents, reasons, drafts, candidates):
        shipment_id = booking["shipment_id"] if booking else None
        context = {"customer": {"name": self.owned[0]["customer_name"] if self.owned else None, "phone": self.phone},
                   "transcript": self.transcript[-TRANSCRIPT_TURNS:],
                   "candidate_shipments": [b["shipment_id"] for b in candidates]}
        existing = store.open_ticket(self.conn, self.phone, shipment_id)
        if existing:
            existing["why_handoff"] = list(dict.fromkeys(existing["why_handoff"] + reasons))
            existing["customer_asked"] = text
            existing.update(context)
            store.update_ticket(self.conn, existing)
            return existing
        ticket = dict(handoff.build_ticket(booking, diag, text, intents, reasons, drafts), **context)
        store.save_ticket(self.conn, ticket, to_iso(now_utc()), phone=self.phone)
        return ticket

    def answer_side_question(self, intents, diag):
        """Direct answers to 'is it lost?', from the diagnosis only."""
        if "lost_question" in intents and diag.get("stage") and not diag["flags"]:
            return "There's no sign in our tracking data that it's lost."
        if "lost_question" in intents and diag.get("flags") and diag["flags"][0]["code"] != "CARRIER_VISIBILITY_GAP":
            return "There's no sign in our tracking data that it's lost; the delay is explained above."
        return None

    # ---- the one exit --------------------------------------------------------------------

    def finish(self, result, lines, started, evidence):
        """Every reply leaves through here: the whole assembled text is checked against the facts and actions of
        the parcels it talks about. A failing reply is never sent; a person is asked to confirm instead."""
        reply = "\n\n".join(line for line in lines if line)
        zone = evidence[0]["zone"] if evidence else (self.owned[0]["consumer_tz"] if self.owned else "UTC")
        violations = grounding.check(reply, [e["diag"] for e in evidence], zone, [e["actions"] for e in evidence])
        if violations:
            result["grounding_violations"] = violations
            try:
                ticket = self.upsert_ticket(None, None, self.transcript[-1]["text"], result["intents"],
                                            ["reply blocked by the guard: %s" % "; ".join(violations)], {}, [])
                result.update(ticket=ticket, handoff=True)
                reply = ("Let me get a specialist to confirm the details for you. I've passed this on (ticket %s)."
                         % ticket["ticket_id"])
            except Exception as error:   # can't even record the handoff: promise nothing
                log.error("handoff persist failed: %r", error)
                reply = "Let me get a specialist to confirm the details for you. Please bear with us."
        result["reply"] = reply
        self.transcript.append({"from": "agent", "text": reply})
        result["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
        log.info(json.dumps({
            "event": "chat_turn", "intents": result["intents"], "intent_source": result["intent_source"],
            "llm_error": (result["llm"] or {}).get("error"), "llm_ms": (result["llm"] or {}).get("latency_ms"),
            "mode": result["mode"], "shipments": result["shipment_ids"], "top_flag": result["top_flag"],
            "vendor_case": (result.get("vendor_case") or {}).get("case_id"),
            "vendor_case_opened": result.get("vendor_case_opened", False),
            "tickets": [t["ticket_id"] for t in result["tickets"]] or ([result["ticket"]["ticket_id"]] if result["ticket"] else []),
            "violations": len(violations), "words": len(reply.split()), "latency_ms": result["latency_ms"]}))
        return result
