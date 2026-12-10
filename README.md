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

**What the customer hears is short, calm and true.** "Brass lamp (XND240020): on its way through the US
delivery network (Secaucus, NJ), last update Sat, Nov 28. Tracking hasn't updated since then. Sorry for the
delay; it was due on Thu, Dec 3. We've asked our delivery partner to locate it. I'll update you as soon as it
moves." Partners are named by role only ("our delivery partner", "the airline", "our customs partner"). Dates
follow one rule: with room before the promised date, "we're working to get it to you by" it; close to or past
it, an apology. Case refs, vendor ticket numbers, flight and air waybill numbers stay in the ops view.

## Demo

Video (4 min): [`docs/xindus_agent_walkthrough.mp4`](docs/xindus_agent_walkthrough.mp4), recorded from the real web UI.

## Run it

Python 3.9+, standard library only. No API keys.

```bash
python3 run.py setup          # build the mock world: 30 shipments, 3 messy partner feeds, diagnoses
python3 web/server.py         # web UI at http://localhost:8765 (customer chat + ops view + ops desk)
python3 run.py chat +14155550101   # or chat in the terminal (phones in data/mock/customers.json)
python3 run.py daily          # the morning job: pull partners, escalate stalls to vendors, follow up, alert
python3 run.py eval           # 64 eval cases; add --repeats 3 for reliability runs
python3 -m unittest discover -s tests
```

**Open-source model (optional).** Qwen3-4B-Instruct (Apache-2.0, from Hugging Face) runs locally through
llama.cpp and labels customer messages the patterns don't understand. It never writes replies or facts.

```bash
brew install llama.cpp
sh scripts/serve_model.sh                                   # first run downloads ~2.5 GB
XAGENT_LLM_URL=http://127.0.0.1:8088 python3 web/server.py
```

Without it, everything runs on patterns alone and the evals replay the model's recorded labels.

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
