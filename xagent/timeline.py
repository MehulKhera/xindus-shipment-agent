"""One clean timeline per shipment, built from stored events. Pure function, order-independent.

Separate tracks instead of "furthest milestone wins":
  export customs, flight legs, import customs (a hold can reopen after release), last-mile custody.
The position is derived from the tracks, and contradictions between tracks are recorded as
conflicts - never silently resolved.
"""
from xagent import milestones as M
from xagent.clock import hours_between, parse_iso

CUSTODY_MILESTONES = (M.HANDED_TO_CARRIER, M.IN_TRANSIT, M.OUT_FOR_DELIVERY, M.DELIVERED)
IMPORT_MILESTONES = (M.IMPORT_HOLD, M.IMPORT_CLEARED)


def compact(ev):
    return {
        "ref": ev["event_ref"],
        "milestone": ev["milestone"],
        "time": ev["event_time"],
        "location": ev.get("location") or "",
        "source": ev["source"],
        "provenance": ev.get("provenance") or ev["source"],
        "detail": ev.get("detail") or {},
        "revision": ev.get("revision", 1),
    }


def split_by_authority(events):
    """Owner events are authoritative. A non-owner copy (public tracker) is kept only if it adds
    information the owner has not given us - and is never counted as corroboration."""
    authoritative, backup_only, echoes = [], [], []
    for ev in events:
        if M.MILESTONE_OWNER.get(ev["milestone"]) == ev["source"] or ev["source"] in ("xindus", "support_crm"):
            authoritative.append(ev)
    carrier_events = [ev for ev in authoritative if ev["source"] == "carrier" and M.is_progress(ev["milestone"])]
    latest_owner = max(carrier_events, key=lambda ev: ev["time"]) if carrier_events else None
    contradictions = []
    for ev in events:
        if ev in authoritative:
            continue
        # Public trackers relabel scans coarsely (an acceptance scan shows as "InTransit"), so a copy is
        # recognised by its timestamp matching any carrier event, not by its label.
        same_as_owner = any(abs(hours_between(parse_iso(c["time"]), parse_iso(ev["time"]))) < 0.1 for c in carrier_events)
        if same_as_owner:
            echoes.append(ev)                       # a copy of what the owner told us
        elif latest_owner is None or ev["time"] > latest_owner["time"]:
            backup_only.append(ev)                  # newer than anything the owner sent: new information
        elif M.PROGRESS_RANK.get(ev["milestone"], -1) > M.PROGRESS_RANK[latest_owner["milestone"]]:
            contradictions.append(ev)               # older, yet claims more progress than the owner's latest
        else:
            echoes.append(ev)                       # older and behind the owner: stale copy
    return authoritative, backup_only, echoes, contradictions


def import_status(events):
    """Latest import-customs event by time. A hold after a release means customs reopened it."""
    customs = [ev for ev in events if ev["milestone"] in IMPORT_MILESTONES]
    return max(customs, key=lambda ev: ev["time"]) if customs else None


def derive_position(progress_events, latest_import):
    """Furthest progress milestone, except an open import hold pins the position unless custody moved on."""
    if not progress_events:
        return None
    furthest = max(progress_events, key=lambda ev: (M.PROGRESS_RANK[ev["milestone"]], ev["time"]))
    if latest_import and latest_import["milestone"] == M.IMPORT_HOLD:
        if M.PROGRESS_RANK[furthest["milestone"]] <= M.PROGRESS_RANK[M.IMPORT_CLEARED]:
            return latest_import
    return furthest


def find_conflicts(progress_events, latest_import, events, tolerance_hours):
    conflicts = []
    custody = [ev for ev in progress_events if ev["milestone"] in CUSTODY_MILESTONES]
    if latest_import and latest_import["milestone"] == M.IMPORT_HOLD and custody:
        # The broker's latest word is an open hold, yet the carrier has (or had) the parcel. Whichever came
        # first, one of the two records is wrong - never pick one silently.
        conflicts.append({
            "code": "CUSTODY_WHILE_CUSTOMS_HOLD",
            "description": "the carrier reports it %s while the broker's latest status is an open US customs hold"
                           % M.CUSTOMER_LABEL[custody[-1]["milestone"]].replace(" by the carrier", ""),
            "event_refs": [latest_import["ref"], custody[-1]["ref"]],
        })

    # Same milestone from two different sources at clearly different times.
    by_milestone = {}
    for ev in events:
        by_milestone.setdefault(ev["milestone"], []).append(ev)
    for milestone, group in by_milestone.items():
        sources = {ev["source"] for ev in group}
        if len(sources) < 2 or milestone == M.IN_TRANSIT:
            continue
        times = sorted(parse_iso(ev["time"]) for ev in group)
        if hours_between(times[0], times[-1]) > tolerance_hours:
            conflicts.append({
                "code": "SOURCES_DISAGREE_ON_TIME",
                "description": "'%s' is reported at different times by %s" % (M.CUSTOMER_LABEL[milestone], ", ".join(sorted(sources))),
                "event_refs": [ev["ref"] for ev in group],
            })

    # A later milestone stamped well before an earlier one (holds excluded: they can repeat).
    ordered = sorted((ev for ev in progress_events if ev["milestone"] != M.IMPORT_HOLD),
                     key=lambda ev: M.PROGRESS_RANK[ev["milestone"]])
    for earlier, later in zip(ordered, ordered[1:]):
        if hours_between(parse_iso(later["time"]), parse_iso(earlier["time"])) > tolerance_hours:
            conflicts.append({
                "code": "IMPOSSIBLE_ORDER",
                "description": "'%s' is stamped before '%s'" % (M.CUSTOMER_LABEL[later["milestone"]], M.CUSTOMER_LABEL[earlier["milestone"]]),
                "event_refs": [earlier["ref"], later["ref"]],
            })
    return conflicts


def backup_contradictions(contradictions):
    return [{"code": "BACKUP_CONTRADICTS_OWNER",
             "description": "%s reports '%s', which the carrier's own later scans do not show" % (ev["provenance"], M.CUSTOMER_LABEL[ev["milestone"]]),
             "event_refs": [ev["ref"]]} for ev in contradictions]


def build_timeline(shipment_id, stored_events, rules):
    events = sorted((compact(ev) for ev in stored_events), key=lambda ev: (ev["time"], ev["ref"]))
    authoritative, backup_only, echoes, contradictions = split_by_authority(events)
    usable = authoritative + backup_only
    progress = [ev for ev in usable if M.is_progress(ev["milestone"])]
    latest_import = import_status(authoritative)
    position = derive_position(progress, latest_import)

    custody_scans = [ev for ev in usable if ev["milestone"] in CUSTODY_MILESTONES]
    offloads = [ev for ev in authoritative if ev["milestone"] == M.FLIGHT_OFFLOADED]
    flew_after_offload = [ev for ev in authoritative
                          if ev["milestone"] in (M.DEPARTED_TRANSIT, M.ARRIVED_DESTINATION)
                          and offloads and ev["time"] > offloads[-1]["time"]]
    return {
        "shipment_id": shipment_id,
        "events": usable,
        "echoes": [ev["ref"] for ev in echoes],
        "position": position,
        "import_status": latest_import,
        "last_custody_scan": custody_scans[-1] if custody_scans else None,
        "open_offload": offloads[-1] if offloads and not flew_after_offload else None,
        "disputes": [ev for ev in authoritative if ev["milestone"] == M.DELIVERY_DISPUTED],
        "conflicts": find_conflicts(progress, latest_import, authoritative + backup_only,
                                    rules["conflict_time_tolerance_hours"]) + backup_contradictions(contradictions),
        "position_from_backup_only": bool(position and position in backup_only),
    }
