"""Partner adapters: native record -> canonical events. Pure functions, no I/O.

Canonical event (dict):
  source, source_event_id, shipment_id, milestone, event_time (UTC ISO), location, detail, provenance

Each partner speaks its own dialect:
  airline  JSON per MAWB (consolidation), local wall-clock time of the station, no offset.
  broker   CSV rows per HAWB (= our shipment id), always IST even for US customs events.
  carrier  webhook JSON per tracking number, ISO-8601 with the US local offset.
  public   17track-style aggregator, one coarse latest status; provenance = the carrier it copied.
"""
import csv

from xagent import milestones as M
from xagent.clock import AIRPORT_TZ, local_to_utc, parse_iso, to_iso


class ParseError(ValueError):
    """Record cannot be turned into a trustworthy event; ingestion quarantines it."""


def event(source, source_event_id, shipment_id, milestone, event_time, location="", detail=None, provenance=None):
    return {
        "source": source,
        "source_event_id": source_event_id,
        "shipment_id": shipment_id,
        "milestone": milestone,
        "event_time": to_iso(event_time),
        "location": location,
        "detail": detail or {},
        "provenance": provenance or source,
    }


# ---- airline -------------------------------------------------------------------------------

def airline_time_utc(record):
    station = record.get("station")
    if station not in AIRPORT_TZ:
        raise ParseError("unknown station %r" % station)
    try:
        return local_to_utc(record["local_time"], "%Y-%m-%d %H:%M", AIRPORT_TZ[station])
    except (KeyError, ValueError) as error:
        raise ParseError("bad airline time: %s" % error)


def airline_milestone(code, station, legs):
    if code == "DEP" and station == legs[0]["from"]:
        return M.DEPARTED_ORIGIN
    if code == "ARR" and station == legs[-1]["to"]:
        return M.ARRIVED_DESTINATION
    if code == "ARR" and len(legs) > 1 and station == legs[0]["to"]:
        return M.ARRIVED_TRANSIT
    if code == "DEP" and len(legs) > 1 and station == legs[1]["from"]:
        return M.DEPARTED_TRANSIT
    return None


def parse_airline(record, bookings_by_mawb):
    """One MAWB-level flight message fans out to every shipment in that consolidation.

    A bag listed in bags_not_on_board did not fly this leg: on a departure it gets FLIGHT_OFFLOADED,
    on an arrival it gets nothing (the flight landing is not evidence about that bag).
    """
    bookings = bookings_by_mawb.get(record.get("awb"))
    if not bookings:
        raise ParseError("unknown MAWB %r" % record.get("awb"))
    happened = airline_time_utc(record)
    not_on_board = set(record.get("bags_not_on_board", []))
    source_event_id = "%s:%s:%s:%s" % (record["awb"], record["flight"], record["event"], record["station"])
    detail = {"flight": record["flight"], "pieces": "%s/%s" % (record.get("pieces"), record.get("pieces_total"))}
    events = []
    for booking in bookings:
        milestone = airline_milestone(record["event"], record["station"], booking["legs"])
        if milestone is None:
            continue
        if booking["bag_id"] in not_on_board:
            if record["event"] != "DEP":
                continue
            milestone = M.FLIGHT_OFFLOADED
        events.append(event("airline", source_event_id, booking["shipment_id"], milestone, happened,
                            record["station"], detail))
    return events


# ---- customs broker ------------------------------------------------------------------------

BROKER_EVENT_CODES = {
    "SB_FILED": M.EXPORT_FILED,
    "LEO_GRANTED": M.EXPORT_CLEARED,
    "US_HOLD": M.IMPORT_HOLD,
    "US_RELEASED": M.IMPORT_CLEARED,
}
BROKER_FIELDS = ["ref_id", "hawb", "event_code", "timestamp_ist", "port", "agency", "remarks"]


def broker_row(payload):
    try:
        values = next(csv.reader([payload["csv"]]))
    except (KeyError, StopIteration, csv.Error) as error:
        raise ParseError("bad broker csv: %s" % error)
    if len(values) != len(BROKER_FIELDS):
        raise ParseError("broker csv has %d fields" % len(values))
    return dict(zip(BROKER_FIELDS, values))


def broker_time_utc(payload):
    row = broker_row(payload)
    try:
        return local_to_utc(row["timestamp_ist"], "%d-%m-%Y %H:%M", "Asia/Kolkata")
    except ValueError as error:
        raise ParseError("bad broker time: %s" % error)


def broker_detail(row):
    """Remarks carry the reason: 'QUERY: INVOICE_MISMATCH', 'DUTY_UNPAID USD 18.40', 'FDA_PRIOR_NOTICE'."""
    remarks = row["remarks"].strip()
    detail = {"agency": row["agency"]}
    if remarks.startswith("QUERY:"):
        detail["query_reason"] = remarks.split(":", 1)[1].strip()
    elif remarks.startswith("DUTY_UNPAID"):
        detail["reason"] = "DUTY_UNPAID"
        parts = remarks.split()
        if len(parts) == 3:
            detail["duty_usd"] = float(parts[2])
    elif remarks and remarks != "CORRECTION":
        detail["reason"] = remarks
    return detail


def parse_broker(payload, known_shipments):
    row = broker_row(payload)
    milestone = BROKER_EVENT_CODES.get(row["event_code"])
    if milestone is None:
        raise ParseError("unknown broker event code %r" % row["event_code"])
    if row["hawb"] not in known_shipments:
        raise ParseError("unknown HAWB %r" % row["hawb"])
    return [event("broker", row["ref_id"], row["hawb"], milestone, broker_time_utc(payload),
                  row["port"], broker_detail(row))]


# ---- last-mile carrier ---------------------------------------------------------------------

CARRIER_STATUS_CODES = {
    "LC": M.LABEL_CREATED,
    "AC": M.HANDED_TO_CARRIER,
    "IT": M.IN_TRANSIT,
    "OD": M.OUT_FOR_DELIVERY,
    "DL": M.DELIVERED,
}


def parse_carrier_time(payload):
    if not payload.get("timestamp"):
        raise ParseError("carrier scan without timestamp")
    try:
        return parse_iso(payload["timestamp"])
    except ValueError as error:
        raise ParseError(str(error))


def parse_carrier(payload, bookings_by_tracking):
    booking = bookings_by_tracking.get(payload.get("tracking_number"))
    if booking is None:
        raise ParseError("unknown tracking number %r" % payload.get("tracking_number"))
    milestone = CARRIER_STATUS_CODES.get(payload.get("status_code"))
    if milestone is None:
        raise ParseError("unknown carrier status %r" % payload.get("status_code"))
    detail = {"carrier": payload.get("carrier")}
    if payload.get("pod"):
        detail["proof_of_delivery"] = payload["pod"]
    return [event("carrier", payload["scan_id"], booking["shipment_id"], milestone,
                  parse_carrier_time(payload), payload.get("city", ""), detail)]


# ---- public tracker (backup) ---------------------------------------------------------------

PUBLIC_STATUS = {
    "InfoReceived": M.LABEL_CREATED,
    "InTransit": M.IN_TRANSIT,
    "OutForDelivery": M.OUT_FOR_DELIVERY,
    "Delivered": M.DELIVERED,
}


def parse_public_tracker(payload, bookings_by_tracking):
    """Low-trust backup. It copies the carrier, so it is never independent corroboration."""
    booking = bookings_by_tracking.get(payload.get("number"))
    milestone = PUBLIC_STATUS.get(payload.get("latest_status"))
    if booking is None or milestone is None:
        raise ParseError("unusable public tracker response")
    happened = parse_iso(payload["latest_event_time"])
    return [event("public_tracker", "%s@%s" % (payload["number"], payload["latest_event_time"]),
                  booking["shipment_id"], milestone, happened, payload.get("latest_location", ""),
                  {"coarse_status": payload["latest_status"]},
                  provenance="public_tracker (copied from %s)" % payload.get("provider"))]


# ---- Xindus's own systems ------------------------------------------------------------------

def pickup_event(booking):
    return event("xindus", "PU-%s" % booking["shipment_id"], booking["shipment_id"], M.PICKED_UP,
                 parse_iso(booking["picked_up_at"]), "Seller warehouse, India")


def consumer_claim_event(claim):
    return event("support_crm", claim["claim_id"], claim["shipment_id"], M.DELIVERY_DISPUTED,
                 parse_iso(claim["reported_at"]), "", {"text": claim["text"]})
