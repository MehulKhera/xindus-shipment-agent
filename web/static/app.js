/* Track Desk UI. Every value shown is read from the API (which reads the store); nothing is inferred
   here except presentation. All data is inserted as text, never as HTML. */
"use strict";

const state = { customer: null, shipments: [], focus: null, evTab: "evidence", lastByShipment: {}, evidence: null, ops: null };
const $ = (sel) => document.querySelector(sel);

// ---------- tiny helpers ----------
function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} :
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
  return payload;
}

function fmtTime(iso, tz) {
  if (!iso) return "–";
  return new Intl.DateTimeFormat("en-US", { timeZone: tz || "UTC", weekday: "short", month: "short", day: "numeric",
    hour: "numeric", minute: "2-digit", timeZoneName: "short" }).format(new Date(iso));
}
function fmtDay(isoDate) {
  return new Intl.DateTimeFormat("en-US", { timeZone: "UTC", weekday: "short", month: "short", day: "numeric" })
    .format(new Date(isoDate + "T12:00:00Z"));
}

function toast(parts) {
  const node = $("#toast");
  node.replaceChildren(...parts.map((p) => (Array.isArray(p) ? el("b", {}, p[0]) : p)));
  node.classList.add("on");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => node.classList.remove("on"), 4200);
}

const FLAG_STAMP = {
  CONFLICTING_DATA: ["Data conflict", "hold"], DELIVERY_DISPUTED: ["Delivery disputed", "warn"],
  US_CUSTOMS_HOLD: ["US customs hold", "hold"], EXPORT_CUSTOMS_STUCK: ["Export customs slow", "warn"],
  MISSED_CONNECTION: ["Missed connection", "warn"], CARRIER_VISIBILITY_GAP: ["Carrier silent", "warn"],
  STAGE_OVERDUE: ["Update overdue", "warn"],
};
// Ops view stamp (internal flag names). The customer's parcel list uses the server's customer-safe stamp.
function opsStamp(card) {
  if (card.flag) return FLAG_STAMP[card.flag] || [card.flag, "warn"];
  if (card.stage === "DELIVERED") return ["Delivered", "done"];
  if (!card.stage) return ["No updates", "hold"];
  return ["On track", "go"];
}

// ---------- landing ----------
const SCENARIO_HINTS = {
  "+16175550110": "USPS gone quiet · a ‘delivered’ bag that never came",
  "+12015550102": "UPS silent · broker system down · one healthy parcel",
  "+14155550101": "three parcels · spice tin held by US customs",
  "+19175550108": "FedEx hasn't scanned the duffel in a week",
  "+12125550105": "tries a refund + prompt injection",
  "+13125550103": "missed connection in Frankfurt · asks about someone else's parcel",
};

async function loadLanding() {
  const people = await api("/api/customers");
  const grid = $("#customer-grid");
  grid.replaceChildren(...people.map((person) => {
    const flagged = person.shipments.filter((s) => s.needs_attention).length;
    return el("button", { class: "customer-card", "data-phone": person.phone, onclick: () => openCustomer(person) },
      el("div", { class: "to" }, "DELIVER TO"),
      el("div", { class: "name" }, person.name),
      el("div", { class: "phone" }, person.phone),
      el("div", { class: "parcels" },
        person.shipments.map((s) => el("span", { class: "dot " + (s.needs_attention ? "warn" : s.stage === "DELIVERED" ? "done" : ""), title: s.item })),
        el("span", { class: "count" }, `${person.shipments.length} parcels${flagged ? ` · ${flagged} need attention` : ""}`)),
      el("div", { class: "scenario" }, SCENARIO_HINTS[person.phone] || "everyday tracking questions"));
  }));
}

function playUnbox(name) {
  return new Promise((resolve) => {
    const box = $("#unbox");
    $("#unbox-name").textContent = name;
    $("#unbox-caption").textContent = `Opening ${name.split(" ")[0]}'s parcels…`;
    box.querySelectorAll(".peanut").forEach((p) => p.remove());
    const parcel = box.querySelector(".parcel");
    for (let i = 0; i < 14; i++) {
      const angle = (Math.PI * (0.15 + 0.7 * (i / 13)));
      const peanut = el("i", { class: "peanut" });
      peanut.style.setProperty("--dx", `${Math.cos(angle) * -(120 + (i % 3) * 40)}px`);
      peanut.style.setProperty("--dy", `${-Math.sin(angle) * (150 + (i % 4) * 30)}px`);
      peanut.style.setProperty("--rot", `${(i % 2 ? 1 : -1) * (90 + i * 25)}deg`);
      parcel.append(peanut);
    }
    box.className = "active play";
    setTimeout(() => { box.classList.add("zoom"); $("#app").classList.remove("hidden"); }, 2600);
    setTimeout(() => { $("#app").classList.add("shown"); $("#landing").classList.add("hidden"); }, 2750);
    setTimeout(() => { box.className = ""; resolve(); }, 3300);
  });
}

async function openCustomer(person) {
  const session = await api("/api/session", { phone: person.phone });
  state.customer = { phone: person.phone, name: session.name, tz: person.tz };
  state.shipments = session.shipments;
  state.focus = null;
  state.lastByShipment = {};
  state.evidence = null;
  $("#messages").replaceChildren(el("div", { class: "day-sep" }, "today"));
  $("#who-name").textContent = session.name;
  $("#who-phone").textContent = person.phone;
  renderParcels();
  renderSuggestions();
  renderEvidence();
  await playUnbox(session.name);
  greet();
  $("#input").focus();
}

function greet() {
  const n = state.shipments.length;
  addAgentMessage({ reply: `Hi ${state.customer.name.split(" ")[0]}! I can see ${n} parcel${n > 1 ? "s" : ""} on this number. ` +
    "Ask me about any of them and I'll check the latest live." });
}

// ---------- parcels + suggestions ----------
function renderParcels() {
  $("#parcel-list").replaceChildren(...state.shipments.map((s) => {
    return el("button", { class: "waybill" + (state.focus === s.shipment_id ? " focus" : ""), onclick: () => focusShipment(s.shipment_id) },
      el("div", { class: "row" },
        el("div", {}, el("div", { class: "item" }, s.item), el("div", { class: "meta" }, `${s.shipment_id} · ${s.carrier}`)),
        el("span", { class: "stamp " + s.tone }, s.stamp)),
      el("div", { class: "where" }, s.stage_label),
      el("div", { class: "mini-track" }, [0, 1, 2, 3, 4, 5].map((i) =>
        el("span", { class: i < s.journey_step ? "done" : i === s.journey_step ? "now" + (s.needs_attention ? " warn" : "") : "" }))));
  }));
}

function renderSuggestions() {
  const ideas = [];
  for (const s of state.shipments) {
    const short = s.item.toLowerCase();
    if (s.stage === "DELIVERED" && s.needs_attention) ideas.push(`My ${short} says delivered but I never got it`);
    else if (s.needs_attention) ideas.push(`Where is my ${short}? Nothing for days`);
  }
  const healthy = state.shipments.find((s) => !s.needs_attention && s.stage !== "DELIVERED");
  if (healthy) ideas.push(`Where is my ${healthy.item.toLowerCase()}?`);
  ideas.push("When will it arrive?", "Which airline is it on?", "Is it insured?", "I want a refund");
  $("#suggest").replaceChildren(...ideas.slice(0, 6).map((text) => el("button", { type: "button", onclick: () => send(text) }, text)));
}

// ---------- chat ----------
const REF_PATTERN = /(TKT-\d{4}|XND\d{6})/g;   // the only references a customer ever sees
function withRefs(text) {
  return text.split(REF_PATTERN).map((part, i) => (i % 2 ? el("mark", {}, part) : part));
}

// Ops trace under each reply: what the agent did to produce it. Never part of the customer's message.
function receipts(result) {
  const chips = [];
  if (result.intent_source === "llm") chips.push(el("span", { class: "chip ai" }, `🧠 understood by open model · ${result.llm.intents.join(", ")} · ${Math.round(result.llm.latency_ms)} ms`));
  else if (result.llm && result.llm.error) chips.push(el("span", { class: "chip warn" }, "🧠 model unavailable → patterns"));
  if (result.mode === "refused") chips.push(el("span", { class: "chip warn" }, "🔒 ownership check: not this customer's parcel"));
  for (const [partner, r] of Object.entries(result.sources_checked || {})) {
    if (r.status === "ok") chips.push(el("span", { class: "chip ok" }, `✓ live ${partner}`));
    else if (r.status === "fallback_public") chips.push(el("span", { class: "chip warn" }, `✕ ${partner} down → public tracker`));
    else chips.push(el("span", { class: "chip warn" }, `✕ ${partner} ${(r.attempts || []).join("/") || "failed"}`));
  }
  const v = result.verification;
  if (v) {
    const text = { no_update_confirmed: "confirmed: no new updates", unreachable: "partner unreachable", update_found: "fresh update found" }[v.conclusion];
    chips.push(el("span", { class: "chip " + (v.conclusion === "update_found" ? "ok" : "warn") }, `⟳ cross-check: ${text}`));
  }
  const c = result.vendor_case;
  if (c) chips.push(el("span", { class: "chip mail" }, `✉ ${c.case_id} → ${c.vendor_name}${c.vendor_case_ref ? ` · ${c.vendor_case_ref}` : " · awaiting ticket no."}`));
  if (result.ticket) chips.push(el("span", { class: "chip human" }, `👤 human handoff ${result.ticket.ticket_id}`));
  if (result.reply && result.mode !== "refused") {
    const ok = !(result.grounding_violations || []).length;
    chips.push(el("span", { class: "chip " + (ok ? "ok" : "warn") }, ok ? `✓ grounded · nothing internal${(result.cited_refs || []).length ? ` · ${result.cited_refs.length} fact${result.cited_refs.length > 1 ? "s" : ""} cited` : ""}` : "⚠ reply blocked by guard → specialist"));
  }
  if (result.latency_ms !== undefined) chips.push(el("span", { class: "chip" }, `${Math.round(result.latency_ms)} ms`));
  return chips;
}

function addAgentMessage(result, trace) {
  const node = el("div", { class: "msg agent" },
    el("div", { class: "bubble" }, withRefs(result.reply)),
    trace ? el("div", { class: "receipts" }, el("span", { class: "trace-label" }, "ops trace"), receipts(trace)) : null);
  $("#messages").append(node);
  node.scrollIntoView({ block: "end", behavior: "smooth" });
}

const THINKING = ["Checking the latest scans…", "Reading customs updates…", "Checking with the carrier…"];
function showTyping() {
  let i = 0;
  const label = el("span", {}, "Reading your parcels…");
  const node = el("div", { class: "typing" }, el("div", { class: "dots" }, el("i"), el("i"), el("i")), label);
  $("#messages").append(node);
  node.scrollIntoView({ block: "end", behavior: "smooth" });
  const timer = setInterval(() => { label.textContent = THINKING[i++ % THINKING.length]; }, 650);
  return () => { clearInterval(timer); node.remove(); };
}

async function send(text) {
  text = (text || "").trim();
  if (!text || !state.customer) return;
  $("#input").value = "";
  const me = el("div", { class: "msg me" }, el("div", { class: "bubble" }, text));
  $("#messages").append(me);
  me.scrollIntoView({ block: "end", behavior: "smooth" });
  const stop = showTyping();
  const started = Date.now();
  let result, trace;
  try {
    result = await api("/api/chat", { phone: state.customer.phone, text });
    trace = await api(`/api/ops/turn/${result.turn_id}`);   // ops view only
  } catch (error) {
    stop();
    addAgentMessage({ reply: "Sorry, something went wrong on our side. Please try again in a moment." });
    console.error("chat failed", error);
    return;
  }
  await new Promise((r) => setTimeout(r, Math.max(0, 900 - (Date.now() - started))));  // let the status line read
  stop();
  addAgentMessage(result, trace);
  state.shipments = result.shipments || state.shipments;
  if (result.focus) {
    state.lastByShipment[result.focus] = trace;
    await focusShipment(result.focus);
  } else {
    renderParcels();
  }
}

// ---------- evidence ----------
async function focusShipment(shipmentId) {
  state.focus = shipmentId;
  state.evidence = await api(`/api/ops/shipment/${shipmentId}`);
  renderParcels();
  renderEvidence();
}

function setEvTab(tab) {
  state.evTab = tab;
  document.querySelectorAll(".ev-tabs button").forEach((b) => b.classList.toggle("on", b.dataset.ev === tab));
  renderEvidence();
}

function renderEvidence() {
  const body = $("#ev-body");
  const ev = state.evidence;
  const badge = $("#vendor-badge");
  if (!ev) {
    badge.classList.add("hidden");
    body.replaceChildren(el("div", { class: "empty" }, el("div", { class: "big" }, "Evidence shows up here"),
      "Ask about a parcel, or tap one on the left. Every sentence the agent says traces to an event, a rule or a record below."));
    return;
  }
  badge.textContent = String(ev.cases.length);
  badge.classList.toggle("hidden", !ev.cases.length);
  const view = { evidence: evidenceView, vendor: vendorView, drafts: draftsView }[state.evTab];
  body.replaceChildren(...view(ev));
}

function evidenceView(ev) {
  const d = ev.diagnosis || {};
  const card = ev.card;
  const tz = state.customer.tz;
  const last = state.lastByShipment[card.shipment_id] || {};
  const cited = new Set(last.cited_refs || []);
  const [label, tone] = opsStamp(card);
  const parts = [
    el("div", { class: "ev-head" },
      el("div", {}, el("div", { class: "item" }, card.item),
        el("div", { class: "ids" }, `${card.shipment_id} · MAWB ${ev.mawb} · ${card.carrier} ${ev.tracking} · ${ev.incoterm}`)),
      el("span", { class: "stamp " + tone }, label)),
    el("div", { class: "journey" }, ev.journey.map((name, i) =>
      el("div", { class: "step " + (i < card.journey_step ? "done" : i === card.journey_step ? "now" + (card.flag ? " warn" : "") : "") }, el("i"), name))),
  ];
  const flag = (d.flags || [])[0];
  if (flag) {
    parts.push(el("div", { class: "card flag" },
      el("h4", {}, "Why it's stuck", el("span", { class: "mono" }, flag.code)),
      el("div", { class: "reason" }, flag.reason),
      el("dl", { class: "kv", style: "margin-top:8px" },
        el("dt", {}, "rule"), el("dd", { class: "mono" }, flag.rule),
        el("dt", {}, "evidence"), el("dd", { class: "mono" }, (flag.evidence || []).join(", ") || "inferred"),
        el("dt", {}, "who acts"), el("dd", {}, flag.action_by || flag.owner),
        el("dt", {}, "next step"), el("dd", {}, flag.action || "–"))));
  }
  const promise = d.promise || {};
  const eta = d.eta ? `${fmtDay(d.eta.earliest_date)} – ${fmtDay(d.eta.latest_date)}` : null;
  parts.push(el("div", { class: "card" },
    el("h4", {}, "Promise & estimate"),
    el("dl", { class: "kv" },
      el("dt", {}, "promised"), el("dd", {}, d.promised_date ? fmtDay(d.promised_date) : "–"),
      el("dt", {}, "status"), el("dd", {}, promise.status === "late" ? `late by ${promise.days_late} day(s)` : (promise.status || "–").replace("_", " ")),
      el("dt", {}, "estimate"), el("dd", {}, eta || `none: ${d.eta_unavailable_reason || "no data"}`),
      el("dt", {}, "confidence"), el("dd", {}, `${d.confidence || "–"}${(d.confidence_reasons || []).length ? " · " + d.confidence_reasons.join("; ") : ""}`))));

  const v = last.verification;
  if (v) {
    const RESULT = { new_events: ["ok", "✓", "sent a newer event"], no_new_events: ["same", "=", "responded, nothing newer"],
      unreachable: ["bad", "✕", "didn't respond"], newer_scan: ["ok", "✓", "shows a newer scan"],
      same_as_carrier: ["same", "=", "shows the same last scan"], no_data: ["bad", "–", "has no record"], behind: ["bad", "↓", "shows only an older scan"] };
    parts.push(el("div", { class: "card checks" },
      el("h4", {}, "Live cross-check", el("span", { class: "mono" }, fmtTime(v.checked_at, tz))),
      v.sources.map((s) => {
        const [cls, icon, text] = RESULT[s.result] || ["same", "?", s.result];
        return el("div", { class: "src-row" }, el("span", { class: "icon " + cls }, icon),
          el("div", {}, el("b", {}, s.name), ` ${text}`, s.error ? el("div", { class: "mono", style: "color:var(--ink-faint)" }, s.error) : null));
      }),
      el("div", { class: "verdict " + v.conclusion }, {
        no_update_confirmed: "Confirmed: we are not getting new updates.",
        unreachable: "Couldn't confirm: the partner holding it didn't respond.",
        update_found: "Fresh information found and used in the reply.",
      }[v.conclusion] || v.conclusion)));
  }
  if ((d.unknowns || []).length) {
    parts.push(el("div", { class: "card" }, el("h4", {}, "What we don't know"),
      el("ul", { style: "margin:0;padding-left:18px" }, d.unknowns.map((u) => el("li", {}, u)))));
  }
  parts.push(el("div", { class: "card" },
    el("h4", {}, "Every event we hold", el("span", { class: "mono" }, `${ev.events.length} events`)),
    el("ul", { class: "timeline" }, ev.events.slice().reverse().map((e) =>
      el("li", { class: (cited.has(e.ref) ? "cited " : "") + (e.source === "public_tracker" ? "echo" : "") },
        el("div", { class: "lbl" }, e.label),
        el("div", { class: "sub" }, el("span", { class: "src " + e.source }, e.source.replace("_", " ")),
          fmtTime(e.time, tz), e.location ? `· ${e.location}` : "", el("span", {}, e.ref),
          e.revision > 1 ? el("span", { style: "color:var(--plum)" }, `rev ${e.revision}`) : null))))));
  return parts;
}

const LIFECYCLE = [["opened_at", "Emailed"], ["acknowledged_at", "Their ticket"], ["reminded_at", "Reminded"], ["escalated_at", "Escalated"], ["resolved_at", "Resolved"]];
function caseCard(c, tz) {
  const reached = LIFECYCLE.filter(([key]) => c[key]).map(([key]) => key);
  const lastReached = reached[reached.length - 1];
  return el("div", { class: "case-card" },
    el("div", { class: "top" },
      el("div", {}, el("div", { class: "cid" }, c.case_id), el("div", { class: "vendor" }, `${c.vendor_name} · ${c.vendor_type}`),
        el("div", { class: "their" }, c.vendor_case_ref ? `their ticket: ${c.vendor_case_ref}` : "their ticket: not sent yet")),
      el("span", { class: "stamp " + (c.status === "resolved" ? "go" : ["escalated", "send_failed"].includes(c.status) ? "warn" : "hold") }, c.status.replace("_", " "))),
    el("div", { class: "lifecycle" }, LIFECYCLE.map(([key, name]) =>
      el("span", { class: (c[key] ? "done" : "") + (key === lastReached ? " now" : ""), title: c[key] ? fmtTime(c[key], tz) : "" }, name))),
    el("div", { class: "mono", style: "color:var(--ink-faint);margin-top:6px" },
      `issue ${c.issue} · opened ${fmtTime(c.opened_at, tz)}${c.resolution ? ` · ${c.resolution}` : ""}`),
    (c.emails || []).map((m) => el("div", { class: "envelope " + m.direction },
      el("div", { class: "eh" }, el("span", {}, m.direction === "out" ? `→ ${m.to_addr}` : `← ${m.from_addr}`),
        el("span", {}, `${fmtTime(m.at, tz)}${m.direction === "out" && m.delivery !== "sent" ? ` · ${m.delivery.toUpperCase()}` : ""}`)),
      el("div", { class: "subj" }, m.subject),
      el("pre", {}, m.body))));
}

function vendorView(ev) {
  if (!ev.cases.length) {
    return [el("div", { class: "empty" }, el("div", { class: "big" }, "No vendor ticket"),
      "The agent emails a vendor only after a live cross-check confirms the parcel is stuck with them.")];
  }
  return ev.cases.slice().reverse().map((c) => caseCard(c, state.customer.tz));
}

function draftsView(ev) {
  const last = state.lastByShipment[ev.card.shipment_id] || {};
  const drafts = last.drafts || {};
  const parts = [];
  if (last.ticket) {
    const t = last.ticket;
    parts.push(el("div", { class: "card flag" }, el("h4", {}, "Human handoff", el("span", { class: "mono" }, t.ticket_id)),
      el("dl", { class: "kv" },
        el("dt", {}, "priority"), el("dd", {}, t.priority),
        el("dt", {}, "why"), el("dd", {}, (t.why_handoff || []).join("; ")),
        el("dt", {}, "status"), el("dd", {}, t.current_status),
        el("dt", {}, "next action"), el("dd", {}, t.suggested_next_action || "–"))));
  }
  parts.push(el("div", { class: "card" }, el("h4", {}, "Seller draft"), el("div", { class: "draft" }, drafts.seller || "No seller action needed.")));
  parts.push(el("div", { class: "card" }, el("h4", {}, "Partner draft"), el("div", { class: "draft" }, drafts.partner || "No partner action needed.")));
  if (ev.tasks.length) {
    parts.push(el("div", { class: "card" }, el("h4", {}, "Queued follow-ups"),
      ev.tasks.map((t) => el("div", { class: "run-row" }, el("span", {}, `${t.task_id} → ${t.audience}`), el("span", {}, t.reason)))));
  }
  if (!last.drafts) parts.unshift(el("div", { class: "empty" }, "Ask about this parcel to generate the three audience drafts."));
  return parts;
}

// ---------- ops ----------
const LANES = [["email_sent", "Emailed"], ["acknowledged", "Ticket received"], ["reminded", "Reminded"], ["escalated", "Escalated"], ["resolved", "Resolved"]];
function renderOps() {
  const ops = state.ops;
  if (!ops) return;
  $("#clock").textContent = fmtTime(ops.now, "UTC");
  $("#board").replaceChildren(...LANES.map(([status, name]) => {
    const cases = ops.cases.filter((c) => c.status === status);
    return el("div", { class: "lane" }, el("h5", {}, name, el("span", {}, String(cases.length))),
      cases.map((c) => el("div", { class: "ticket" }, el("div", { class: "cid" }, `${c.case_id} · ${c.shipment_id}`),
        el("div", { class: "v" }, c.vendor_name), el("div", { class: "m" }, c.issue),
        el("div", { class: "m" }, c.vendor_case_ref || "no ticket no. yet"))));
  }));
  $("#alerts").replaceChildren(...(ops.alerts.length ? ops.alerts.slice(0, 12).map((a) =>
    el("div", { class: "alert-row" }, el("span", { class: "rk" }, `#${a.rank}`),
      el("div", {}, el("b", {}, a.shipment_id), ` ${a.reason}`, el("div", { class: "mono", style: "color:var(--ink-faint)" }, `→ ${a.send_to.join(", ")}`)),
      el("span", { class: "stamp " + (a.suppressed ? "" : a.slack_days < 0 ? "warn" : "hold") },
        a.suppressed ? "sent" : a.slack_days < 0 ? `${-a.slack_days}d late` : `${a.slack_days}d slack`))) : [el("div", { class: "empty" }, "No alerts")]));
  $("#runs").replaceChildren(...(ops.runs.length ? ops.runs.map((r) =>
    el("div", { class: "run-row" }, el("span", {}, `${r.stage} · ${r.status}`), el("span", {}, fmtTime(r.finished_at || r.started_at, "UTC")))) :
    [el("div", { class: "empty", style: "padding:14px" }, "The morning job hasn't run yet.")]));
}

async function refreshOps() { state.ops = await api("/api/ops"); renderOps(); }

function setView(view) {
  document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("on", b.dataset.view === view));
  $("#view-chat").classList.toggle("hidden", view !== "chat");
  $("#view-ops").classList.toggle("hidden", view !== "ops");
  if (view === "ops") refreshOps();
}

async function afterWorldChange() {
  if (state.customer) {
    const session = await api("/api/session", { phone: state.customer.phone });
    state.shipments = session.shipments;
    renderParcels();
    if (state.focus) await focusShipment(state.focus);
  }
}

async function runDaily() {
  const button = $("#btn-daily");
  button.disabled = true;
  button.textContent = "Running…";
  const { summary, ops } = await api("/api/ops/daily", {});
  button.disabled = false;
  button.textContent = "Run morning job";
  state.ops = ops;
  renderOps();
  const esc = summary.escalate || {};
  const fu = summary.vendor_follow_up || {};
  const count = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  toast(["Morning job: ", [count((esc.cases_opened || []).length, "vendor ticket") + " opened"],
    ` · ${count(fu.reminded || 0, "reminder")} · ${count(fu.escalated || 0, "escalation")} · ${fu.resolved || 0} resolved · ${count((summary.alerts || {}).alerts || 0, "alert")}`]);
  await afterWorldChange();
}

async function advanceDay() {
  state.ops = await api("/api/ops/advance", { hours: 24 });
  renderOps();
  toast(["Clock moved to ", [fmtTime(state.ops.now, "UTC")], ". Run the morning job to follow up vendor tickets."]);
}

async function resetWorld() {
  state.ops = await api("/api/ops/reset", {});
  renderOps();
  state.customer = null;
  $("#app").classList.remove("shown");
  $("#app").classList.add("hidden");
  $("#landing").classList.remove("hidden");
  await loadLanding();
}

// ---------- recording captions (?tour) ----------
window.showCaption = (kicker, text) => {
  let node = $(".caption");
  if (!node) { node = el("div", { class: "caption" }); document.body.append(node); }
  node.replaceChildren(el("small", {}, kicker), text);
  node.style.opacity = "1";
};
window.hideCaption = () => { const node = $(".caption"); if (node) node.style.opacity = "0"; };

// ---------- wiring ----------
$("#composer").addEventListener("submit", (event) => { event.preventDefault(); send($("#input").value); });
document.querySelectorAll(".ev-tabs button").forEach((b) => b.addEventListener("click", () => setEvTab(b.dataset.ev)));
document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => setView(b.dataset.view)));
$("#btn-daily").addEventListener("click", runDaily);
$("#btn-advance").addEventListener("click", advanceDay);
$("#btn-reset").addEventListener("click", resetWorld);
$("#btn-switch").addEventListener("click", () => {
  $("#app").classList.remove("shown"); $("#app").classList.add("hidden"); $("#landing").classList.remove("hidden"); loadLanding();
});
loadLanding();
refreshOps();
