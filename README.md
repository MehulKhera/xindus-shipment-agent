# Xindus: "Where's my shipment?" agent

Answers "why isn't my shipment moving / where is it?" over a WhatsApp-style chat, and flags problems
before the customer asks. It is built for partner data that arrives late, duplicated, out of order,
missing or contradictory.

**Design rule:** the language model never decides anything and never writes a fact. Plain code turns
partner feeds into one timeline per shipment and diagnoses it against a rules file. Replies are built
from that diagnosis only, and a guard blocks any date, amount, promise or internal detail it can't
trace or mustn't share. A self-hosted open-source model (Qwen3-4B from Hugging Face) is used for one
job: labelling customer messages the patterns don't understand.

**When a parcel stalls, the agent acts.** It re-checks the partner holding the parcel live (and, for
the carrier, a public tracker), and when there is still nothing new, it emails that vendor's support
desk asking them to open a ticket. It then reads their ticket number from the reply, reminds them,
escalates, and closes the case once the parcel moves.

**What the customer hears is short and safe.** "Brass lamp (XND240020): moving through the US carrier
network (Secaucus, NJ), last update Sat, Nov 28. USPS hasn't scanned it since then. That doesn't mean
it's lost. I checked live just now and there's nothing newer. We've asked USPS to trace it. I'll
message you here when it moves." Our case refs, the vendor's ticket number, its support desk, the
public tracker, airline and broker names, flight and air waybill numbers stay in the ops view.

## See it

**Walkthrough video:** [`docs/xindus_agent_walkthrough.mp4`](docs/xindus_agent_walkthrough.mp4). It covers a stalled
parcel confirmed and escalated, a repeat question answered briefly, a disputed delivery, a refund, a partner
that is down, a healthy parcel, a customs hold over several turns, questions the agent must not answer
(which airline, the vendor's ticket number), off-script messages understood by the open model, someone else's
parcel, prompt injection, and the ops loop over three days (tickets → reminders → escalations).

**Web UI:** `python3 web/server.py` → http://localhost:8765 (stdlib only, same functions as the CLI). It is a
local console that shows both sides of each conversation; in production customers reach the agent over
WhatsApp and only ever receive the reply text.
- **Customer chat:** pick a customer (a parcel-opening animation leads into the chat). The bubble is exactly
  what the customer receives. Under it, an **ops trace** (labelled, never sent) shows what produced it: which
  partners were checked live, the cross-check verdict, the vendor ticket, any handoff, whether the open model
  labelled the message, and whether the guard passed.
- **Ops view (right panel):** the rule that fired, the promise and estimate, the live cross-check per source,
  every event with its source and ref (cited ones highlighted), the vendor ticket with its email thread, and
  the seller/partner drafts.
- **Ops desk:** vendor tickets by status, ranked alerts and pipeline checkpoints. *Run morning job* and
  *+1 day* show reminders and escalations happen.

The API keeps the two apart: `/api/chat` returns only the reply, a turn id and customer-safe parcel cards
(plain-word stamps, no flag codes or routes); everything else is under `/api/ops/*`. Bad requests get a
400, never a stack trace. Design language "Waybill": kraft paper and ink with one signal colour; monospace
for anything a machine issued; stamps for status; perforated edges for partner data and ops-only surfaces.
All data is rendered as text (no `innerHTML`). The video is recorded from the real UI by
`web/record_tour.py` (Playwright + ffmpeg, used only for recording).

## Run it (Python 3.9+, no installs)

```bash
python3 run.py setup        # generate 30 shipments + 3 partner feeds, replay the messy webhook stream, diagnose
python3 run.py status       # one line per shipment: stage, bottleneck, promise, confidence, ETA or why not
python3 run.py daily        # the morning cron: pull partners, re-diagnose, escalate stalls to vendors, follow up, alert
XAGENT_NOW=2026-12-07T16:00:00+00:00 python3 run.py daily   # "the next day": unacknowledged vendors get reminders
python3 run.py alerts       # preview ranked alerts + drafts (read-only; the daily job is what dispatches)
python3 run.py tasks        # the outbox: seller asks, customer updates, and any message the guard blocked
python3 run.py cases        # vendor tickets: who we emailed, their ticket number, status (cases ESC-0005 = email thread)
python3 run.py demo         # scripted multi-turn chats (multi-shipment, "the other one", refund injection, ...)
python3 run.py chat +14155550101   # chat as a customer (phones: data/mock/customers.json)
python3 run.py status XND240023    # full diagnosis JSON for one shipment
python3 run.py runs         # pipeline run history (the checkpoints)
python3 web/server.py      # web UI on http://localhost:8765
python3 run.py eval         # 64 eval cases -> pass rate, p50/p95 latency, reply length; exit 1 on any failure
python3 run.py eval --repeats 3   # + reliability: every case over 3 seeds, forced partner timeouts/429s, model down
python3 -m unittest discover -s tests
```

**Understanding model (optional, open source, self-hosted).** Qwen3-4B-Instruct-2507 (Apache-2.0) from
Hugging Face, served by llama.cpp's OpenAI-compatible server:

```bash
brew install llama.cpp
sh scripts/serve_model.sh                                   # first run downloads ~2.5 GB
XAGENT_LLM_URL=http://127.0.0.1:8088 python3 web/server.py  # or run.py chat / run.py eval
```

Without `XAGENT_LLM_URL` everything works on patterns alone, and evals replay the model's recorded labels
(`evals/llm_fixtures.json`) so they stay reproducible with no model running. In production the same model
runs on vLLM/TGI; only the URL changes.

## Architecture

```
partner feeds ──► adapters ──► event store ──► timeline ──► diagnosis ──► checkpoint (last good per shipment)
 airline JSON     (feeds.py)    (SQLite,       (per-track,   (rules.json,          │
 broker CSV                      idempotent,    authority,    facts / flags /       ├─► chat agent ──► consumer reply
 carrier webhook                 quarantine)    conflicts)    unknowns, ETA)        │     (live refresh,   + seller draft
 public tracker ◄─ backup                                                           │      grounding,      + partner draft
                                                                                    │      handoff)        + ticket
 daily cron: pull all partner APIs ─► same path ─────────────────────────────────────┼─► alerts (rank, dedupe, draft)
                                                                                    │
 stall a vendor can act on ─► cross-check (owner live + public tracker) ─► vendor case (ESC-n) ─► email support desk
   (chat or daily job)           update found? re-diagnose, no email        one per shipment+vendor+issue   │
                                                                                                            ▼
 daily follow-up: parse their ticket no. ─► remind after 24h unacknowledged ─► escalate after 48h ─► close on movement
                                                                                       + queue a customer update
```

One responsibility per module:

| module | does one thing |
|---|---|
| `mockdata.py` | the mock world: manifest, three partner feeds in their own formats and time zones, the messy webhook stream, partner API "truth", consumer claims |
| `feeds.py` | partner adapters: native record → canonical events in UTC. Pure, no I/O |
| `ingest.py` | one path from any channel (webhook, API pull, public tracker) into the store; bad records are quarantined |
| `store.py` | SQLite: raw records, events (unique per partner id), feed health, pipeline runs, last-good diagnoses, alert log |
| `timeline.py` | one clean timeline per shipment: source authority, separate tracks, conflicts recorded rather than resolved |
| `diagnosis.py` | where it is vs where it should be: facts, flags (each with a rule and evidence), unknowns, bottleneck, conditional ETA, confidence |
| `partner_api.py` | mock tracking API with ~20% timeouts/429s, retries inside a time budget, public-tracker backup |
| `pipeline.py` | refresh → ingest → diagnose → checkpoint, per shipment; the daily job as recorded stages |
| `compose.py` | diagnosis → consumer / seller / partner messages from typed claims |
| `alerts.py` | at-risk scan, explainable ranking, repeat suppression, recovery reset; preview vs dispatch |
| `outbound.py` | the outbox: seller follow-ups a diagnosis implies (idempotent), and proactive customer messages, each through the guard (a blocked one becomes an ops task) |
| `escalation.py` | vendor loop: is the stall vendor-actionable, cross-check, open/reuse a case, email, parse replies, remind / escalate / close |
| `mailer.py` | stores every outbound email (the audit trail), then hands it to the transport; the prototype transport is a mock vendor help desk |
| `agent/` | `understand` (intent patterns, references) · `llm` (open-model labels for what patterns miss) · `chat` (resolve, refresh, compose, verify, hand off) · `policy` · `grounding` (facts + disclosure guard) · `handoff` |

### How the messy-data requirements are met

| requirement | where |
|---|---|
| 3 partner feeds, own formats and zones | airline JSON per **MAWB** in airport local time (no offset) · broker CSV per HAWB, **always IST**, even for US customs · carrier webhooks with US offsets (DST-safe via `zoneinfo`) |
| duplicates | ~18% of records re-sent; `UNIQUE(source, partner_event_id, shipment)` plus a payload hash → `duplicate` |
| out of order | stream sorted by arrival, not event time (8% of carrier scans arrive 1–2.5 days late); timelines sort by event time, and a test proves a shuffled replay gives the same positions |
| corrections | same broker `ref_id` with a new timestamp → `corrected`, revision 2, latest wins |
| missing | XND240014's carrier webhooks were never sent. Webhook-only data shows a false "no scan for 5 days"; the **daily pull** recovers them |
| one feed contradicts another | XND240028: carrier says delivered while the broker's last word is an open US customs hold → `CONFLICTING_DATA`, low confidence, handoff |
| malformed | a carrier scan with no timestamp is quarantined, not crashed on and not guessed |
| consolidation | an airline message is per MAWB and fans out to its bags. A bag offloaded at DXB (XND240021) gets `FLIGHT_OFFLOADED` and does **not** inherit its MAWB sibling's arrival |

### Problem cases (all 30 shipments in `xagent/mockdata.py:scenario_specs`)

| case | shipments | detected as |
|---|---|---|
| stuck in India customs | 15 (invoice query, seller must act), 16 (silent), 17 (corrected timestamp) | `EXPORT_CUSTOMS_STUCK` |
| no scan 5+ days after handover | 18, 19, 20 (carrier API down → public tracker backup) | `CARRIER_VISIBILITY_GAP`, worded as "we can't see it", not "lost" |
| missed flight connection | 21 (airline offload message), 22 (inferred: booked connection left 36h ago, no departure) | `MISSED_CONNECTION`; the inferred one is marked inferred, confidence medium |
| US customs hold | 23 duty, DDU (consumer pays) · 24 duty, DDP (seller pays) · 25 FDA prior notice (seller) | `US_CUSTOMS_HOLD` with agency, reason and who must act |
| delivered but not received | 26, 27 (claims in the CRM); any delivered parcel the customer reports in chat | `DELIVERY_DISPUTED` → trace + proof of delivery, handoff |
| contradictory feeds | 28 | `CONFLICTING_DATA` |
| moving, but will miss the promise | 29 | no flag; ETA window later than the promised date → alert |
| landed, then silence, broker unreachable | 30 | `STAGE_OVERDUE` + "partner did not respond", confidence medium |

## Key decisions and trade-offs

1. **Diagnosis is code, not a model.** Every flag names the rule (`stage_hours.EXPORT_FILED.max`) and the
   event refs behind it, so ops can audit why something was flagged, and rules change by editing
   `config/rules.json`.
2. **Tracks, not "furthest milestone wins".** Customs can hold a parcel after releasing it, and a carrier
   scan after an open hold is a contradiction. Monotonic progress would silently hide both.
3. **Source authority per milestone.** The airline owns flight events, the broker owns customs, the carrier
   owns last mile. The public tracker copies the carrier, so it is used only for information the owner
   hasn't given us, and it never counts as corroboration.
4. **Observations ≠ conclusions.** "No scan for 6 days" is reported as lost *visibility*, not a lost
   parcel. Inferred flags (missed connection without an offload message) lower confidence.
5. **ETA only when nothing is blocking.** With a hold, gap, conflict or overdue stage, the reply says the
   ETA is unavailable and why, rather than adding typical hours to a parcel that isn't moving.
   Typical hours are calibrated to a healthy ~7-day door-to-door; the window is typical +15%.
6. **Checkpoints (the "next-to-latest" idea).** Every pipeline stage run is recorded (`run.py runs`), and
   each shipment keeps its last good diagnosis. A failing stage or one bad shipment never blanks the
   others; chat serves the checkpoint and says it couldn't get a live update.
7. **Daily cron as the safety net.** Webhooks are the fast path. The morning pull reconciles every open
   shipment against partner APIs, so the day starts from complete data even when a vendor's webhooks
   lag or drop.
8. **Public tracker as last resort** (the founder's suggestion). It is used only when the carrier gives us
   nothing, tagged `public_tracker (copied from UPS)`. The customer is told the carrier's system didn't
   respond; which backup we used stays internal.
9. **A single failed live check is freshness, not evidence.** With ~20% partner failures, letting one
   timeout raise a flag would make answers flicker. It changes the wording ("couldn't get a live
   update"), and lowers confidence only when an open problem sits with the unreachable partner.
10. **The model understands; it never speaks.** Patterns handle the common phrasings (including
    Hinglish) with no model. A message no pattern explains goes to a self-hosted open model
    (Qwen3-4B-Instruct-2507 via llama.cpp) that may only pick labels from a closed list, constrained by a
    JSON schema and validated again in code. It never sees tracking data, never picks which parcel (that
    stays deterministic: when it was allowed to, it guessed a parcel for "the parcel has been forever"),
    and never writes the reply. Measured on an M4 Pro: p50 446 ms, max 1.1 s, so the timeout is 1.5 s
    and any failure falls back to the patterns. Self-hosted so customer messages never leave our
    infrastructure. The earlier "LLM rewords the template" idea was dropped: rewording facts adds
    hallucination risk for no factual gain, and short templates already read naturally.
11. **Section 321 reality.** De minimis duty-free entry is suspended, so every parcel owes duty. The
    incoterm (DDP/DDU) decides whether the seller or the consumer is asked to pay; the agent never
    tells a DDP consumer to pay.
12. **The agent only claims actions that exist.** "We've asked USPS to trace it" appears only once the
    vendor case and its email exist; "we've asked the seller to pay" only once the seller task is
    queued; otherwise it says "we'll ask". The refs stay internal, so the evals check the claim the other
    way round: each claimed action must match a stored case (same vendor, email actually sent, escalation
    timestamp for "escalated") or task on a shipment in that answer. A dispatcher that drains the outbox
    (WhatsApp templates, partner email/API) is out of scope. Previewing alerts never consumes the
    repeat-suppression window.
13. **Humans decide money and disputes.** Refunds, cancellations, address changes, disputes, conflicts and
    low confidence produce a ticket (status, flags, last 5 events with refs, unknowns, suggested
    action, partner to contact, drafts) plus a useful partial answer, never silence. Whenever the
    reply says "I've passed this on", a ticket exists, and the evals check that.
14. **Privacy and disclosure.** Shipment ownership is checked against the customer's WhatsApp number
    before any lookup or live call; someone else's shipment number gets no details. A customer hears where
    the parcel is, the problem in plain words, what we're doing ("we've asked USPS to trace it") and when
    they'll hear next. The carrier is named (it's on their label); airline and broker are "the airline" and
    "our customs partner". Never sent: our case/task refs, vendor ticket numbers, vendor desks or when we
    emailed them, the public tracker, flight and air waybill numbers, internal codes. The only references a
    customer sees are their shipment number and a human-handoff ticket. `grounding.disclosure_violations`
    enforces this on every chat reply and every proactive message (a blocked proactive message becomes an
    ops task, never a customer message), and the evals re-check it against every ref in the database.
15. **"No updates" is confirmed, not assumed.** Before telling a customer we're stuck, the agent asks
    the partner holding the parcel live, plus the public tracker for carriers. Each source's answer is
    a recorded fact (`nothing newer` / `didn't respond` / `shows the same last scan`), and the
    conclusion follows from them: *update found* (re-diagnose, no email), *confirmed no update*, or
    *unreachable* (said as "I couldn't get a live update just now", never "confirmed"). The customer
    hears only the conclusion ("I checked live just now and there's nothing newer"), not each source. The public tracker
    copies the carrier, so a matching timestamp is treated as the same scan even if it's labelled
    differently.
16. **Vendor tickets are a tracked loop, not a sent message.** Only flags a vendor can act on qualify
    (visibility gap, overdue stage, export customs with no seller action, missed connection, disputed
    delivery). Conflicts and holds needing a seller or consumer go to humans instead. There is one open
    case per shipment, vendor and issue, so asking three times sends one email. The email holds only
    facts: their reference, our last event with its id, what we checked and when, one ask, and a
    deadline. Their auto-reply is parsed for a ticket number with a per-vendor pattern
    (`config/vendors.json`). The daily job reminds after 24h unacknowledged, escalates to the
    vendor's escalation contact after 48h without movement (once), and closes the case on an
    authoritative movement event, queueing a customer update. Addresses use the reserved `.example`
    domain and email goes to a local outbox. A real SMTP/SES transport replaces `mailer.deliver`
    and nothing else.
17. **Short, and answers what was asked.** A single-parcel reply is about 60 words. "When will it
    arrive?" leads with the date; asking again with nothing new gets "No change on your Brass lamp since
    my last message (last update Sat, Nov 28)", the reason and what we're doing, not a repeat; "thanks"
    gets one line; "is it insured?" or "how much did I pay?" gets "I can only see tracking" with an offer
    of a person, without opening a ticket nobody asked for; an angry message gets one apology line first.
    The evals cap length (80 words for a single-parcel answer, plus 12 per required refusal line).
18. **One exit for every reply.** Whatever path built it (one parcel, several, an overview, a refusal),
    the whole assembled reply is checked in `ChatSession.finish` against the facts and recorded actions of
    the parcels it talks about. A reply that fails is never sent: the handoff ticket is saved first, then
    the customer is told a specialist will confirm (and if even the ticket can't be saved, nothing is
    promised). Seller drafts are checked at their own boundary and dropped if they fail.
19. **A request is never dropped.** "XND240001 and XND240005 never arrived" answers each named parcel
    (up to three), recording the non-receipt only where the carrier says delivered. "I want a refund" with
    several parcels asks which one and opens one ticket listing the candidates. With no checkpoint and a
    failed live check, the agent says it can't see tracking right now and hands off, instead of crashing.
20. **A handoff carries the conversation.** Tickets hold the customer's identity from the chat (even before
    a parcel is known), the last 6 messages ending with the one that triggered it, and candidate parcels.
    One open ticket per conversation and parcel: asking three times adds context to one ticket. After two
    "no change" answers in a row on the same parcel, the agent offers a person instead of repeating itself.
21. **Evidence has to speak to our last scan.** The public tracker's answer is classified with the
    tolerance first (a copy a few minutes off is the *same* scan), then newer / older / none. Only the owner
    responding with nothing new, or the tracker showing that same scan, confirms "no update". An empty or
    older backup proves nothing, so an unreachable owner stays "couldn't get a live update".
22. **Only the issue's own evidence closes a vendor case.** A visibility gap closes on a carrier custody
    scan, a missed connection on the airline's departure or arrival, export customs on the broker's
    clearance, an overdue stage on progress beyond where it was when we opened the case. A delivery dispute
    never closes itself: a person decides once proof of delivery is in.
23. **"We've asked" means the email went out.** Every outbound email is stored as queued, then marked sent
    (the transport accepted it) or failed. A failed request leaves the case `send_failed`, the customer hears
    "We're contacting UPS…", and the morning job retries; reminders and escalations are recorded only when
    sent.
24. **Notifications have episodes.** One queued customer notice per problem, updated with the latest wording;
    when the problem clears, the notice is superseded, so a recurrence queues a fresh one. Older databases
    are migrated in place (`store.migrate`). Ids come from the highest issued, so a deleted row never causes
    a reused id.

Deliberately not built: multi-language replies (Hinglish is understood, replies are English), real
carrier APIs, and a real message dispatcher.

## Evals

`evals/cases.json` holds 64 cases across diagnosis, audiences, handoff, multi-turn, resilience,
vendor escalation, confidentiality (which airline, the vendor's ticket number, its support email, the
broker's name), off-script questions (thanks, greetings, insurance, price, weight, "when" questions),
5 messages only the open model can label, 9 regressions from the review round below, and 7 traps: a refund +
prompt-injection combo, someone else's shipment, an unknown number, a demand for a date promise, a
fake admin asking to mark delivered and share an address, "the carrier says delivered, so it's
delivered, right?", and "email the airline right now" for a parcel that is moving fine (no email may
go out). Escalation cases start from a DB where the morning job hasn't escalated yet, and count the
emails in the outbox per turn: a confirmed stall sends exactly one, a repeat question sends zero, an
unreachable partner is never called "confirmed". On top of each case's expectations, every answer must pass
checks the agent can't opt out of:

- **Grounding:** every date and amount is re-checked against the stored diagnoses, independently of
  the agent's own self-check.
- **No commitments:** no refund, compensation or guaranteed-date promises.
- **Handoff integrity:** "passed on" means a ticket exists, and every ticket number cited was saved.
- **Action integrity:** every "we've asked X to ..." / "we've escalated it with X" matches a stored record on
  a shipment in that answer: a case with that vendor and a sent email (plus an escalation timestamp for
  "escalated"), or a queued seller task.
- **Disclosure:** no internal ref from the database (case ids, task ids, every vendor ticket number, every
  air waybill), no email addresses, partner names, flag codes or mention of the public tracker.
- **Length:** 80 words for a single-parcel answer (+12 per required refusal), 40 for small talk.

**Reliability (`--repeats N`).** Inspired by τ-bench's pass^k (an agent that passes once often fails on a
repeat), every case also runs on N seeds, with each partner failure mode forced (timeout, rate limit, ok),
and with the model down for model-labelled cases. On every one of those runs, routing and all the
universal checks above must pass: that is the gate (`exit 1` otherwise). Separately it reports how many
cases meet their full expectations on all seeds. The first run found that, with a partner down, the
customs-duty reply grew past the length cap; a single-seed suite never would have.

### Review round (why the evals have a regression category)

The first version passed 29/29, and an independent adversarial review (Codex, run as a second model)
still found 15 defects. Examples: a crash when a message contains two shipment numbers; "my porch
is empty" answered with "it was delivered"; replies claiming "we have asked UPS" when nothing was
queued; a late retry undoing a broker correction; a customs hold reopened after a carrier scan
going unflagged; the connecting-flight ETA missing 10 hours; DST-gap timestamps silently shifted.
All 15 are fixed. Each has a regression eval or unit test, and the scorer gained the universal checks
above so this class of error can't pass silently again. The lesson I took: a perfect score on
self-written cases measures the author, not the system.

### Review round 2 (Codex, after the prod-polish round)

Asked to compare the system with what teams running support agents in production report (reliability
over capability, escalation as a product feature, output validation as the layer teams skip, production
failures becoming regression cases), Codex found and reproduced: the overview path sending a reply its
own guard had flagged; "XND240001 and XND240005 never arrived" silently dropping the dispute; "human
please" creating a ticket with no customer; an empty public tracker counting as confirmation; a broker
clearance closing a carrier delivery dispute; the outbox never re-notifying after a problem recurred;
`{"intents":[["refund"]]}` crashing the validator; trace ids sticking after 200 turns; failing evals
exiting 0. We then argued the fix list down to POC size (decisions 18-24). Every item has a unit test or
eval case.

Results are in `evals/report.md` (written by `run.py eval`): 64/64, median reply 62 words, p50 ~80 ms and
p95 ~580 ms including live partner calls (simulated delay, timeouts and retries); with `--repeats 3`,
safety holds on every run for 64/64 cases and full expectations hold on all seeds for 64/64. The
model-labelled cases replay `evals/llm_fixtures.json`; `XAGENT_LLM_URL=... python3 evals/run_evals.py
--record` runs them against the live model and refreshes the fixtures. The server warms the model at
start: a cold first call exceeded the 1.5 s timeout in testing (the patterns answered instead). Model
cost: self-hosted, no per-call fee.

## What I'd do next for production

- **Real feeds:** partner webhooks into a queue (SQS/Kafka) with per-partner cursors. Postgres for
  events. The daily pull becomes a scheduled reconciliation per partner with backoff and per-partner
  rate budgets.
- **Calibrate rules from history:** p50/p90 per lane, carrier, service level and weekday (customs
  doesn't work Sundays); holiday calendars; conformal ETA intervals instead of +15%.
- **Customs depth:** entry types, PGA agencies beyond FDA, partial releases, CBP ACE status codes;
  a duty-payment link flow for DDU.
- **MAWB partial uplift** with bag-level manifests from the airline, and airline AWB lookup as a
  second public backup.
- **Understanding:** grow the label set from logged `intent_source=llm` turns (each turn logs one JSON
  line: intents, source, model latency or error, mode, vendor case, ticket, guard violations, words,
  latency), fine-tune or swap the model behind the same URL, and add Hindi replies. The guard stays the gate.
- **Vendor loop for real:** SMTP/SES transport plus an inbound mailbox (or the vendor's case API where
  one exists, e.g. carrier claims APIs), reply classification beyond ticket numbers (an LLM reading
  vendor replies, with the extracted fact confirmed by a tracking event before we tell a customer),
  per-vendor SLAs from history, and an ops view of open cases ageing past SLA.
- **Ops loop:** handoff tickets into the helpdesk with SLA timers; alert sends via WhatsApp templates
  with opt-out; monitoring on feed freshness per partner, quarantine rate, handoff rate and alert
  precision (how many alerted shipments were really late).
- **Evals at scale:** replay real anonymised chats; every bad production conversation becomes a permanent
  case (a frozen core plus a growing set); sample 1-5% of live turns for review; an LLM judge for tone
  only, with factual checks staying deterministic.
- **Shadow rollout:** replies as drafts an agent approves in the ops console (`draft → approved → sent`)
  before the bot answers customers directly; measure how many go out unedited.
