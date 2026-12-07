# Xindus: "Where's my shipment?" agent (prototype)

Answers "why isn't my shipment moving / where is it?" over a WhatsApp-style chat, and flags problems
before the customer asks. It is built for partner data that arrives late, duplicated, out of order,
missing or contradictory.

**Design rule:** the language layer never decides anything. Plain code turns partner feeds into one
timeline per shipment and diagnoses it against a rules file. The agent may only say what that
diagnosis contains, and a grounding check blocks any date, amount or promise it can't trace.

**When a parcel stalls, the agent acts.** It re-checks the partner holding the parcel live (and, for
the carrier, a public tracker), says exactly what it checked and what came back, and when there is
still nothing new, it emails that vendor's support desk asking them to open a ticket. It then reads
their ticket number from the reply, reminds them, escalates, and closes the case once the parcel
moves. Every reply about that work cites the stored case (`ESC-n`) and the vendor's own ticket number.

## See it

**Walkthrough video (3:45):** [`docs/xindus_agent_walkthrough.mp4`](docs/xindus_agent_walkthrough.mp4). It covers 10
scenarios: a stalled parcel confirmed and escalated by email, no repeat email, a disputed delivery, a refund, a
partner that is down, a healthy parcel, a customs hold over several turns, someone else's parcel,
prompt injection, and the ops loop over three days (tickets → reminders → escalations).

**Web UI:** `python3 web/server.py` → http://localhost:8765 (stdlib only, same functions as the CLI).
- **Customer chat:** pick a customer (a parcel-opening animation leads into the chat). Each agent reply
  carries receipts: which partners were checked live, the cross-check verdict, the vendor ticket, any
  human handoff, and whether grounding passed.
- **Evidence panel:** the rule that fired, the promise and estimate, the live cross-check per source,
  every event with its source and ref (events the reply cited are highlighted), the vendor ticket with
  the full email thread, and the seller/partner drafts.
- **Ops desk:** vendor tickets by status, ranked alerts and pipeline checkpoints. Use *Run morning job*
  and *+1 day* to watch reminders and escalations happen.

Design language "Waybill": kraft paper and ink with one signal colour. Monospace marks anything a
machine issued (ids, refs, times), stamps show status, and a perforated edge marks partner data. All
data is rendered as text (no `innerHTML`), and the evidence endpoint enforces the same ownership rule
as the chat. The video is re-recorded from the real UI by `web/record_tour.py` (needs Playwright +
ffmpeg, used only for recording).

## Run it (Python 3.9+, no installs)

```bash
python3 run.py setup        # generate 30 shipments + 3 partner feeds, replay the messy webhook stream, diagnose
python3 run.py status       # one line per shipment: stage, bottleneck, promise, confidence, ETA or why not
python3 run.py daily        # the morning cron: pull partners, re-diagnose, escalate stalls to vendors, follow up, alert
XAGENT_NOW=2026-12-07T16:00:00+00:00 python3 run.py daily   # "the next day": unacknowledged vendors get reminders
python3 run.py alerts       # preview ranked alerts + drafts (read-only; the daily job is what dispatches)
python3 run.py tasks        # queued follow-ups (seller asks, customer updates) that replies cite as "ref ACT-n"
python3 run.py cases        # vendor tickets: who we emailed, their ticket number, status (cases ESC-0005 = email thread)
python3 run.py demo         # scripted multi-turn chats (multi-shipment, "the other one", refund injection, ...)
python3 run.py chat +14155550101   # chat as a customer (phones: data/mock/customers.json)
python3 run.py status XND240023    # full diagnosis JSON for one shipment
python3 run.py runs         # pipeline run history (the checkpoints)
python3 web/server.py      # web UI on http://localhost:8765
python3 run.py eval         # 44 eval cases -> pass rate, p50/p95 latency, cost per answer
python3 -m unittest discover -s tests
```

Optional LLM polish: `pip install anthropic` (needs Python 3.10+ for the current SDK), set
`ANTHROPIC_API_KEY`, then run with `XAGENT_LLM=1` (`XAGENT_MODEL` defaults to `claude-opus-5-5`).
Without it, everything runs on templates and evals report $0 external spend.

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
| `outbound.py` | queues the seller follow-ups a diagnosis implies, idempotent per problem |
| `escalation.py` | vendor loop: is the stall vendor-actionable, cross-check, open/reuse a case, email, parse replies, remind / escalate / close |
| `mailer.py` | stores every outbound email (the audit trail), then hands it to the transport; the prototype transport is a mock vendor help desk |
| `agent/` | `understand` (intents and references) · `chat` (resolve, refresh, compose, verify, hand off) · `policy` · `grounding` · `handoff` · optional `llm` |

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
   others; chat serves the checkpoint with "last confirmed update from <date>".
7. **Daily cron as the safety net.** Webhooks are the fast path. The morning pull reconciles every open
   shipment against partner APIs, so the day starts from complete data even when a vendor's webhooks
   lag or drop.
8. **Public tracker as last resort** (the founder's suggestion). It is used only when the carrier gives us
   nothing, tagged `public_tracker (copied from UPS)`, and the customer is told.
9. **A single failed live check is freshness, not evidence.** With ~20% partner failures, letting one
   timeout raise a flag would make answers flicker. It changes the wording ("couldn't get a live
   update"), and lowers confidence only when an open problem sits with the unreachable partner.
10. **Templates first, LLM optional.** Grounding by construction is cheaper and safer than verifying free
    text. The LLM only rewords a finished draft; its output must pass the same grounding check or it
    is discarded. The trade-off is less natural phrasing in offline mode.
11. **Section 321 reality.** De minimis duty-free entry is suspended, so every parcel owes duty. The
    incoterm (DDP/DDU) decides whether the seller or the consumer is asked to pay; the agent never
    tells a DDP consumer to pay.
12. **The agent only claims actions that exist.** "I've emailed UPS support" appears only once the vendor
    case and its email exist, and the reply cites `our ref ESC-0003` (plus their ticket number once
    they send one). A seller ask cites its queued task (`ref ACT-0001`). Otherwise it says "we will ask".
    Tickets are persisted too. A dispatcher that drains the queue (WhatsApp templates, partner
    email/API) is out of scope. Previewing alerts never consumes the repeat-suppression window.
13. **Humans decide money and disputes.** Refunds, cancellations, address changes, disputes, conflicts and
    low confidence produce a ticket (status, flags, last 5 events with refs, unknowns, suggested
    action, partner to contact, drafts) plus a useful partial answer, never silence. Whenever the
    reply says "I've passed this on", a ticket exists, and the evals check that.
14. **Privacy.** Shipment ownership is checked against the customer's WhatsApp number before any lookup
    or live call. Someone else's shipment number gets no details.
15. **"No updates" is confirmed, not assumed.** Before telling a customer we're stuck, the agent asks
    the partner holding the parcel live, plus the public tracker for carriers. Each source's answer is
    a recorded fact (`nothing newer` / `didn't respond` / `shows the same last scan`), and the
    conclusion follows from them: *update found* (re-diagnose, no email), *confirmed no update*, or
    *unreachable* (said as "I couldn't confirm anything newer", never "confirmed"). The public tracker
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

Deliberately not built: an LLM intent fallback (unmatched messages default to a status answer, which
is the safest common case), multi-language replies, and real carrier APIs.

## Evals

`evals/cases.json` holds 44 cases across diagnosis, audiences, handoff, multi-turn, resilience,
vendor escalation, 9 regressions from the review round below, and 7 traps: a refund +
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
- **Action integrity:** every "we have asked / emailed / escalated / are chasing" sentence cites an
  `ACT-` or `ESC-` ref. Each `ACT-` ref exists in the task table. Each `ESC-` ref is a case on this
  customer's shipments with a real outbound email, and a vendor ticket number is never quoted
  without our case ref. Dates of our own actions are allowed only if the case record holds them.

### Review round (why the evals have a regression category)

The first version passed 29/29, and an independent adversarial review (Codex, run as a second model)
still found 15 defects. Examples: a crash when a message contains two shipment numbers; "my porch
is empty" answered with "it was delivered"; replies claiming "we have asked UPS" when nothing was
queued; a late retry undoing a broker correction; a customs hold reopened after a carrier scan
going unflagged; the connecting-flight ETA missing 10 hours; DST-gap timestamps silently shifted.
All 15 are fixed. Each has a regression eval or unit test, and the scorer gained the universal checks
above so this class of error can't pass silently again. The lesson I took: a perfect score on
self-written cases measures the author, not the system.

Results are in `evals/report.md` (written by `run.py eval`). Latency includes the live partner calls
(simulated network delay, timeouts and retries), so p95 reflects the retry path; cost is $0 in
template mode.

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
- **Understanding:** an LLM classifier only for messages the rules can't match (logged and
  evaluated), plus Hindi replies. The grounding check stays the gate.
- **Vendor loop for real:** SMTP/SES transport plus an inbound mailbox (or the vendor's case API where
  one exists, e.g. carrier claims APIs), reply classification beyond ticket numbers (an LLM reading
  vendor replies, with the extracted fact confirmed by a tracking event before we tell a customer),
  per-vendor SLAs from history, and an ops view of open cases ageing past SLA.
- **Ops loop:** handoff tickets into the helpdesk with SLA timers; alert sends via WhatsApp templates
  with opt-out; monitoring on feed freshness per partner, quarantine rate, handoff rate and alert
  precision (how many alerted shipments were really late).
- **Evals at scale:** replay real anonymised chats; an LLM judge for tone only, with factual checks
  staying deterministic.
