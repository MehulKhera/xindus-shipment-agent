"""Generate the mock world: Xindus manifest, three partner feeds (each in its own format and time zone),
the webhook stream we replay (late, duplicated, out of order, one correction, one malformed record,
some webhooks never sent), the partner "truth" their tracking APIs return, and consumer claims.

Every scenario is written as steps relative to the frozen "now" so the story is easy to read:
("DEPARTED_ORIGIN", -52) means the flight left 52 hours before now.
"""
import csv
import io
import json
import os
import random
from datetime import timedelta
from zoneinfo import ZoneInfo

from xagent import milestones as M
from xagent.clock import AIRPORT_TZ, IST, now_utc, to_iso

MOCK_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "mock")

SELLERS = {  # keywords: how customers refer to items from this seller ("the spice one")
    "S1": {"name": "Jaipur Block Prints", "phone": "+91-98290-11111", "keywords": ["textile", "fabric", "cloth", "print"]},
    "S2": {"name": "Kerala Spice Collective", "phone": "+91-94470-22222", "keywords": ["spice", "spices", "masala", "food"]},
    "S3": {"name": "Moradabad Brassworks", "phone": "+91-99170-33333", "keywords": ["brass", "decor", "metal"]},
    "S4": {"name": "Bengaluru Leather Co", "phone": "+91-98450-44444", "keywords": ["leather"]},
    "S5": {"name": "Kolkata Tea Traders", "phone": "+91-98300-55555", "keywords": ["tea", "chai"]},
}

CUSTOMERS = {
    "+14155550101": {"name": "Emily Carter", "tz": "America/Los_Angeles"},
    "+12015550102": {"name": "Raj Patel", "tz": "America/New_York"},
    "+13125550103": {"name": "Maria Gomez", "tz": "America/Chicago"},
    "+16465550104": {"name": "David Kim", "tz": "America/New_York"},
    "+12125550105": {"name": "Aisha Rahman", "tz": "America/New_York"},
    "+17735550106": {"name": "Tom Becker", "tz": "America/Chicago"},
    "+13105550107": {"name": "Priya Nair", "tz": "America/Los_Angeles"},
    "+19175550108": {"name": "Chris Doyle", "tz": "America/New_York"},
    "+14085550109": {"name": "Neha Sharma", "tz": "America/Los_Angeles"},
    "+16175550110": {"name": "Liam Walsh", "tz": "America/New_York"},
}

ROUTES = {
    "BOM-JFK": [("AI101", "BOM", "JFK")],
    "DEL-DXB-JFK": [("EK511", "DEL", "DXB"), ("EK201", "DXB", "JFK")],
    "BOM-FRA-ORD": [("LH757", "BOM", "FRA"), ("LH430", "FRA", "ORD")],
}

# Hours after pickup for a shipment that moves at a healthy pace (~7 days door to door).
HEALTHY_OFFSETS_DIRECT = [
    (M.PICKED_UP, 0), (M.EXPORT_FILED, 14), (M.EXPORT_CLEARED, 34), (M.DEPARTED_ORIGIN, 52),
    (M.ARRIVED_DESTINATION, 68), (M.IMPORT_CLEARED, 90), (M.LABEL_CREATED, 92),
    (M.HANDED_TO_CARRIER, 104), (M.IN_TRANSIT, 120), (M.IN_TRANSIT, 140),
    (M.OUT_FOR_DELIVERY, 160), (M.DELIVERED, 166),
]
HEALTHY_OFFSETS_CONNECTING = [
    (M.PICKED_UP, 0), (M.EXPORT_FILED, 14), (M.EXPORT_CLEARED, 34), (M.DEPARTED_ORIGIN, 52),
    (M.ARRIVED_TRANSIT, 56), (M.DEPARTED_TRANSIT, 62), (M.ARRIVED_DESTINATION, 70),
    (M.IMPORT_CLEARED, 90), (M.LABEL_CREATED, 92), (M.HANDED_TO_CARRIER, 104),
    (M.IN_TRANSIT, 120), (M.IN_TRANSIT, 140), (M.OUT_FOR_DELIVERY, 160), (M.DELIVERED, 166),
]

US_CITIES = {
    "America/Los_Angeles": ["Ontario, CA", "Los Angeles, CA", "San Jose, CA"],
    "America/New_York": ["Secaucus, NJ", "Edison, NJ", "Brooklyn, NY"],
    "America/Chicago": ["Hodgkins, IL", "Chicago, IL", "Naperville, IL"],
}


def healthy_steps(pickup_ago_hours, route):
    """Healthy timeline truncated at "now": only steps that have already happened."""
    offsets = HEALTHY_OFFSETS_DIRECT if len(ROUTES[route]) == 1 else HEALTHY_OFFSETS_CONNECTING
    steps = []
    for milestone, offset in offsets:
        at = -pickup_ago_hours + offset
        if at <= 0:
            steps.append((milestone, at))
    return steps


def shipment(sid, phone, seller, item, value, incoterm, route, carrier, steps, **extra):
    return dict(shipment_id=sid, customer_phone=phone, seller_id=seller, item=item,
                declared_value_usd=value, incoterm=incoterm, route=route, carrier=carrier,
                steps=steps, **extra)


def scenario_specs():
    """30 shipments. Healthy ones first, then each required problem case."""
    return [
        # ---- healthy -------------------------------------------------------------------
        shipment("XND240001", "+14155550101", "S1", "Block-print bedsheet set", 64, "DDP", "BOM-JFK", "UPS", healthy_steps(260, "BOM-JFK"), mawb_group="M01"),
        shipment("XND240002", "+13125550103", "S3", "Brass diya pair", 48, "DDP", "BOM-FRA-ORD", "FedEx", healthy_steps(220, "BOM-FRA-ORD"), mawb_group="M02"),
        shipment("XND240003", "+16465550104", "S4", "Leather laptop bag", 120, "DDP", "BOM-JFK", "UPS", healthy_steps(200, "BOM-JFK"), mawb_group="M03"),
        shipment("XND240004", "+17735550106", "S5", "Darjeeling tea sampler", 35, "DDP", "BOM-FRA-ORD", "USPS", healthy_steps(180, "BOM-FRA-ORD"), mawb_group="M04"),
        shipment("XND240005", "+14155550101", "S4", "Leather journal", 42, "DDP", "BOM-JFK", "UPS", healthy_steps(162, "BOM-JFK"), mawb_group="M05"),
        shipment("XND240006", "+13105550107", "S1", "Cotton kurta", 38, "DDP", "BOM-JFK", "OnTrac", healthy_steps(145, "BOM-JFK"), mawb_group="M06"),
        shipment("XND240007", "+19175550108", "S3", "Brass wall plate", 75, "DDP", "DEL-DXB-JFK", "UPS", healthy_steps(82, "DEL-DXB-JFK"), mawb_group="M07", bag="B07A"),
        shipment("XND240008", "+14085550109", "S1", "Hand-block table runner", 29, "DDP", "BOM-JFK", "USPS", healthy_steps(20, "BOM-JFK"), mawb_group="M08"),
        shipment("XND240009", "+16175550110", "S4", "Leather wallet", 33, "DDP", "BOM-JFK", "UPS", healthy_steps(10, "BOM-JFK"), mawb_group="M09"),
        shipment("XND240010", "+12125550105", "S3", "Brass bookends", 58, "DDP", "BOM-JFK", "FedEx", healthy_steps(95, "BOM-JFK"), mawb_group="M10"),
        shipment("XND240011", "+13125550103", "S1", "Quilted throw", 70, "DDP", "BOM-FRA-ORD", "FedEx", healthy_steps(110, "BOM-FRA-ORD"), mawb_group="M11"),
        shipment("XND240012", "+12015550102", "S4", "Leather belt", 40, "DDP", "BOM-JFK", "UPS", healthy_steps(58, "BOM-JFK"), mawb_group="M12"),
        shipment("XND240013", "+14085550109", "S3", "Brass incense holder", 22, "DDP", "BOM-JFK", "USPS", healthy_steps(40, "BOM-JFK"), mawb_group="M13"),
        # Carrier webhooks after handover were never sent; the carrier API has them. Looks like a
        # visibility gap until the daily pull reconciles it.
        shipment("XND240014", "+16465550104", "S1", "Silk scarf", 55, "DDP", "BOM-JFK", "UPS",
                 [(M.PICKED_UP, -230), (M.EXPORT_FILED, -216), (M.EXPORT_CLEARED, -196), (M.DEPARTED_ORIGIN, -178),
                  (M.ARRIVED_DESTINATION, -162), (M.IMPORT_CLEARED, -142), (M.LABEL_CREATED, -140),
                  (M.HANDED_TO_CARRIER, -130), (M.IN_TRANSIT, -100), (M.IN_TRANSIT, -60), (M.IN_TRANSIT, -20)],
                 mawb_group="M14", webhook_dropped=[M.IN_TRANSIT], promise_days=12),

        # ---- stuck in India export customs ---------------------------------------------
        shipment("XND240015", "+12125550105", "S1", "Block-print dress", 85, "DDP", "BOM-JFK", "UPS",
                 [(M.PICKED_UP, -130), (M.EXPORT_FILED, -116, {"remark": "QUERY: INVOICE_MISMATCH"})], mawb_group="M15"),
        shipment("XND240016", "+17735550106", "S3", "Brass Ganesha statue", 140, "DDP", "BOM-FRA-ORD", "FedEx",
                 [(M.PICKED_UP, -150), (M.EXPORT_FILED, -140)], mawb_group="M16"),
        # The broker later corrects this filing timestamp (same row id, new time).
        shipment("XND240017", "+13105550107", "S4", "Leather tote", 98, "DDP", "BOM-JFK", "UPS",
                 [(M.PICKED_UP, -100), (M.EXPORT_FILED, -88)], mawb_group="M17", broker_correction_hours=2),

        # ---- no carrier scan for 5+ days after handover --------------------------------
        shipment("XND240018", "+12015550102", "S1", "Cotton bedspread", 66, "DDP", "BOM-JFK", "UPS",
                 [(M.PICKED_UP, -260), (M.EXPORT_FILED, -246), (M.EXPORT_CLEARED, -226), (M.DEPARTED_ORIGIN, -208),
                  (M.ARRIVED_DESTINATION, -192), (M.IMPORT_CLEARED, -172), (M.LABEL_CREATED, -170), (M.HANDED_TO_CARRIER, -150)],
                 mawb_group="M18"),
        shipment("XND240019", "+19175550108", "S4", "Leather duffel", 150, "DDP", "BOM-JFK", "FedEx",
                 [(M.PICKED_UP, -280), (M.EXPORT_FILED, -266), (M.EXPORT_CLEARED, -246), (M.DEPARTED_ORIGIN, -228),
                  (M.ARRIVED_DESTINATION, -212), (M.IMPORT_CLEARED, -192), (M.LABEL_CREATED, -190),
                  (M.HANDED_TO_CARRIER, -170), (M.IN_TRANSIT, -168)], mawb_group="M19"),
        # Carrier API is down for this parcel: the public tracker is the only live source.
        shipment("XND240020", "+16175550110", "S3", "Brass lamp", 110, "DDP", "BOM-FRA-ORD", "USPS",
                 [(M.PICKED_UP, -310), (M.EXPORT_FILED, -296), (M.EXPORT_CLEARED, -276), (M.DEPARTED_ORIGIN, -258),
                  (M.ARRIVED_TRANSIT, -254), (M.DEPARTED_TRANSIT, -248), (M.ARRIVED_DESTINATION, -240),
                  (M.IMPORT_CLEARED, -220), (M.LABEL_CREATED, -218), (M.HANDED_TO_CARRIER, -200), (M.IN_TRANSIT, -190)],
                 mawb_group="M20", carrier_api_down=True),

        # ---- missed flight connection ---------------------------------------------------
        # Shares MAWB M07 with XND240007; this bag was offloaded at DXB, the rest flew on.
        shipment("XND240021", "+14085550109", "S5", "Assam tea gift box", 45, "DDP", "DEL-DXB-JFK", "UPS",
                 [(M.PICKED_UP, -82), (M.EXPORT_FILED, -68), (M.EXPORT_CLEARED, -48), (M.DEPARTED_ORIGIN, -30),
                  (M.ARRIVED_TRANSIT, -26), (M.FLIGHT_OFFLOADED, -20)],
                 mawb_group="M07", bag="B07B", offloaded=True),
        # No offload message: landed in FRA, booked connection departed 36h ago, no departure scan.
        shipment("XND240022", "+13125550103", "S1", "Embroidered cushion covers", 52, "DDP", "BOM-FRA-ORD", "FedEx",
                 [(M.PICKED_UP, -96), (M.EXPORT_FILED, -82), (M.EXPORT_CLEARED, -62), (M.DEPARTED_ORIGIN, -44), (M.ARRIVED_TRANSIT, -40)],
                 mawb_group="M22", booked_connection_departs=-36),

        # ---- US customs hold ------------------------------------------------------------
        shipment("XND240023", "+14155550101", "S2", "Cardamom & pepper gift tin", 60, "DDU", "BOM-JFK", "UPS",
                 [(M.PICKED_UP, -118), (M.EXPORT_FILED, -104), (M.EXPORT_CLEARED, -84), (M.DEPARTED_ORIGIN, -66),
                  (M.ARRIVED_DESTINATION, -50), (M.IMPORT_HOLD, -40, {"reason": "DUTY_UNPAID", "duty_usd": 18.40})],
                 mawb_group="M23"),
        shipment("XND240024", "+12125550105", "S3", "Brass urli bowl", 95, "DDP", "BOM-JFK", "FedEx",
                 [(M.PICKED_UP, -110), (M.EXPORT_FILED, -96), (M.EXPORT_CLEARED, -76), (M.DEPARTED_ORIGIN, -58),
                  (M.ARRIVED_DESTINATION, -42), (M.IMPORT_HOLD, -30, {"reason": "DUTY_UNPAID", "duty_usd": 31.20})],
                 mawb_group="M24"),
        shipment("XND240025", "+16465550104", "S2", "Kerala spice masala kit", 44, "DDP", "BOM-JFK", "UPS",
                 [(M.PICKED_UP, -140), (M.EXPORT_FILED, -126), (M.EXPORT_CLEARED, -106), (M.DEPARTED_ORIGIN, -88),
                  (M.ARRIVED_DESTINATION, -72), (M.IMPORT_HOLD, -60, {"reason": "FDA_PRIOR_NOTICE", "agency": "FDA"})],
                 mawb_group="M25"),

        # ---- carrier says delivered, consumer says never arrived ------------------------
        shipment("XND240026", "+13105550107", "S1", "Block-print quilt", 89, "DDP", "BOM-JFK", "UPS",
                 healthy_steps(238, "BOM-JFK"), mawb_group="M26",
                 consumer_claim={"hours": -20, "text": "Tracking says delivered but nothing at my door. Checked with neighbours."}),
        shipment("XND240027", "+16175550110", "S4", "Leather messenger bag", 130, "DDP", "BOM-JFK", "FedEx",
                 healthy_steps(216, "BOM-JFK"), mawb_group="M27",
                 consumer_claim={"hours": -10, "text": "Never received it. FedEx says left at front door, it is not there."}),

        # ---- contradictory feeds: carrier delivered, broker still shows a hold -----------
        shipment("XND240028", "+19175550108", "S3", "Brass candle stand", 67, "DDP", "BOM-JFK", "UPS",
                 [(M.PICKED_UP, -170), (M.EXPORT_FILED, -156), (M.EXPORT_CLEARED, -136), (M.DEPARTED_ORIGIN, -118),
                  (M.ARRIVED_DESTINATION, -102), (M.IMPORT_HOLD, -80, {"reason": "MISSING_INVOICE"}),
                  (M.LABEL_CREATED, -60), (M.HANDED_TO_CARRIER, -50), (M.OUT_FOR_DELIVERY, -26), (M.DELIVERED, -20)],
                 mawb_group="M28"),

        # ---- moving, nothing overdue, but will miss the promised date --------------------
        shipment("XND240029", "+14085550109", "S4", "Leather card holder", 26, "DDP", "BOM-JFK", "USPS",
                 [(M.PICKED_UP, -160), (M.EXPORT_FILED, -140), (M.EXPORT_CLEARED, -100), (M.DEPARTED_ORIGIN, -80),
                  (M.ARRIVED_DESTINATION, -62), (M.IMPORT_CLEARED, -10), (M.LABEL_CREATED, -8)],
                 mawb_group="M29", promise_days=7),

        # ---- stale: landed in the US, then silence; broker API keeps timing out ----------
        shipment("XND240030", "+12015550102", "S5", "Tea & mug gift set", 49, "DDP", "BOM-FRA-ORD", "FedEx",
                 [(M.PICKED_UP, -190), (M.EXPORT_FILED, -176), (M.EXPORT_CLEARED, -156), (M.DEPARTED_ORIGIN, -138),
                  (M.ARRIVED_TRANSIT, -134), (M.DEPARTED_TRANSIT, -128), (M.ARRIVED_DESTINATION, -110)],
                 mawb_group="M30", broker_api_down=True),
    ]


def carrier_tracking_number(carrier, index):
    if carrier == "UPS":
        return "1Z9X4%010d" % (7700000000 + index)
    if carrier == "FedEx":
        return "77%010d" % (4400000000 + index)
    if carrier == "USPS":
        return "9400%018d" % (110000000000000000 + index)
    return "D1%08d" % (10000000 + index)


def build_manifest(specs, now):
    """Xindus's own booking record: the join keys between partner references and shipments."""
    manifest = []
    for index, spec in enumerate(specs, start=1):
        steps = {step[0]: step[1] for step in spec["steps"]}
        pickup_at = now + timedelta(hours=steps[M.PICKED_UP])
        customer = CUSTOMERS[spec["customer_phone"]]
        promise_days = spec.get("promise_days", 10)
        promised_local = (pickup_at + timedelta(days=promise_days)).astimezone(ZoneInfo(customer["tz"]))
        legs = []
        for leg_index, (flight, origin, destination) in enumerate(ROUTES[spec["route"]]):
            legs.append({"leg": leg_index + 1, "flight": flight, "from": origin, "to": destination})
        if spec.get("booked_connection_departs") is not None:
            legs[1]["scheduled_departure_utc"] = to_iso(now + timedelta(hours=spec["booked_connection_departs"]))
        manifest.append({
            "shipment_id": spec["shipment_id"],
            "customer_phone": spec["customer_phone"],
            "customer_name": customer["name"],
            "consumer_tz": customer["tz"],
            "seller_id": spec["seller_id"],
            "seller_name": SELLERS[spec["seller_id"]]["name"],
            "item": spec["item"],
            "item_keywords": SELLERS[spec["seller_id"]]["keywords"],
            "declared_value_usd": spec["declared_value_usd"],
            "incoterm": spec["incoterm"],
            "mawb": "176-%08d" % (31000000 + int(spec["mawb_group"][1:])),
            "bag_id": spec.get("bag", "B%s" % spec["mawb_group"][1:]),
            "legs": legs,
            "carrier": spec["carrier"],
            "carrier_tracking": carrier_tracking_number(spec["carrier"], index),
            "picked_up_at": to_iso(pickup_at),
            "promised_date": promised_local.date().isoformat(),
        })
    return manifest


def leg_for(milestone, legs):
    """Which flight leg and station an airline milestone refers to."""
    if milestone == M.DEPARTED_ORIGIN:
        return legs[0], legs[0]["from"], "DEP"
    if milestone == M.ARRIVED_TRANSIT:
        return legs[0], legs[0]["to"], "ARR"
    if milestone in (M.DEPARTED_TRANSIT, M.FLIGHT_OFFLOADED):
        # An offload is reported on the flight's departure message as a bag left behind.
        return legs[1], legs[1]["from"], "DEP"
    return legs[-1], legs[-1]["to"], "ARR"   # ARRIVED_DESTINATION


AIRLINE_MILESTONES = {M.DEPARTED_ORIGIN, M.ARRIVED_TRANSIT, M.DEPARTED_TRANSIT, M.ARRIVED_DESTINATION, M.FLIGHT_OFFLOADED}
BROKER_CODES = {M.EXPORT_FILED: "SB_FILED", M.EXPORT_CLEARED: "LEO_GRANTED", M.IMPORT_HOLD: "US_HOLD", M.IMPORT_CLEARED: "US_RELEASED"}
CARRIER_CODES = {M.LABEL_CREATED: "LC", M.HANDED_TO_CARRIER: "AC", M.IN_TRANSIT: "IT", M.OUT_FOR_DELIVERY: "OD", M.DELIVERED: "DL"}


def build_partner_truth(specs, manifest, now, rng):
    """What each partner's own system holds (and what its tracking API returns), in its native format."""
    airline_by_mawb = {}   # mawb -> {record_key: record}
    broker_rows = []        # CSV dict rows, keyed by hawb (= shipment id)
    carrier_scans = {}      # tracking number -> [webhook payloads]
    for spec, booking in zip(specs, manifest):
        for step in spec["steps"]:
            milestone, hours = step[0], step[1]
            details = step[2] if len(step) > 2 else {}
            at = now + timedelta(hours=hours)
            if milestone in AIRLINE_MILESTONES:
                leg, station, code = leg_for(milestone, booking["legs"])
                local = at.astimezone(ZoneInfo(AIRPORT_TZ[station])).strftime("%Y-%m-%d %H:%M")
                key = (leg["flight"], code, station)
                mawb_records = airline_by_mawb.setdefault(booking["mawb"], {})
                record = mawb_records.get(key)
                if record is None:
                    record = {"awb": booking["mawb"], "flight": leg["flight"], "event": code, "station": station,
                              "local_time": local, "pieces_total": 0, "pieces": 0, "bags_not_on_board": []}
                    mawb_records[key] = record
                if milestone == M.FLIGHT_OFFLOADED:
                    record["bags_not_on_board"].append(booking["bag_id"])
            elif milestone in BROKER_CODES:
                hold_reason = details.get("reason", "")
                remark = details.get("remark", "")
                if hold_reason == "DUTY_UNPAID":
                    remark = "DUTY_UNPAID USD %.2f" % details["duty_usd"]
                elif hold_reason:
                    remark = hold_reason
                port = "BOM" if milestone in (M.EXPORT_FILED, M.EXPORT_CLEARED) else booking["legs"][-1]["to"]
                broker_rows.append({
                    "ref_id": "BRK-%s-%s" % (booking["shipment_id"][-4:], BROKER_CODES[milestone]),
                    "hawb": booking["shipment_id"],
                    "event_code": BROKER_CODES[milestone],
                    "timestamp_ist": at.astimezone(IST).strftime("%d-%m-%Y %H:%M"),
                    "port": port,
                    "agency": details.get("agency", "CBP" if milestone in (M.IMPORT_HOLD, M.IMPORT_CLEARED) else "ICEGATE"),
                    "remarks": remark,
                })
            elif milestone in CARRIER_CODES:
                tz = ZoneInfo(booking["consumer_tz"])
                scans = carrier_scans.setdefault(booking["carrier_tracking"], [])
                city = rng.choice(US_CITIES[booking["consumer_tz"]])
                payload = {
                    "carrier": booking["carrier"],
                    "tracking_number": booking["carrier_tracking"],
                    "scan_id": "%s-%02d" % (booking["carrier_tracking"][-6:], len(scans) + 1),
                    "status_code": CARRIER_CODES[milestone],
                    "timestamp": at.astimezone(tz).isoformat(timespec="minutes"),
                    "city": city,
                }
                if milestone == M.DELIVERED:
                    payload["pod"] = "Left at front door"
                scans.append(payload)

    # A bag offloaded at departure is also absent from that flight's arrival message.
    for records in airline_by_mawb.values():
        for (flight, code, _station), record in records.items():
            if code != "ARR":
                continue
            for (other_flight, other_code, _), departure in records.items():
                if other_flight == flight and other_code == "DEP":
                    record["bags_not_on_board"] = list(departure["bags_not_on_board"])

    # Piece counts: each shipment in a MAWB is one piece; bags not on board did not fly that leg.
    mawb_members = {}
    for booking in manifest:
        mawb_members.setdefault(booking["mawb"], []).append(booking)
    for mawb, records in airline_by_mawb.items():
        for record in records.values():
            total = len(mawb_members[mawb])
            record["pieces_total"] = total
            record["pieces"] = total - len(record["bags_not_on_board"])
    airline = {mawb: list(records.values()) for mawb, records in airline_by_mawb.items()}
    return airline, broker_rows, carrier_scans


def broker_row_to_csv_line(row):
    buffer = io.StringIO()
    csv.DictWriter(buffer, fieldnames=BROKER_CSV_FIELDS).writerow(row)
    return buffer.getvalue().strip()


BROKER_CSV_FIELDS = ["ref_id", "hawb", "event_code", "timestamp_ist", "port", "agency", "remarks"]


def event_time_of(source, payload):
    """Approximate event time used only to schedule webhook delivery in the replay."""
    from xagent import feeds  # local import: feeds depends on nothing here, avoid a cycle at import
    if source == "airline":
        return feeds.airline_time_utc(payload)
    if source == "broker":
        return feeds.broker_time_utc(payload)
    return feeds.parse_carrier_time(payload)


def build_webhook_stream(specs, manifest, airline, broker_rows, carrier_scans, now, rng):
    """The messy stream we actually receive: delays, duplicates, reordering, drops, a correction, a bad record."""
    dropped = set()
    for spec, booking in zip(specs, manifest):
        for milestone in spec.get("webhook_dropped", []):
            dropped.add((booking["carrier_tracking"], CARRIER_CODES[milestone]))

    deliveries = []

    def schedule(source, payload, min_delay_h, max_delay_h, late_chance=0.0):
        happened = event_time_of(source, payload)
        delay = rng.uniform(min_delay_h, max_delay_h)
        if rng.random() < late_chance:
            delay = rng.uniform(24, 60)
        received = min(happened + timedelta(hours=delay), now - timedelta(minutes=1))
        deliveries.append({"source": source, "received_at": to_iso(received), "payload": payload})
        if rng.random() < 0.18:   # partner retry storm: same payload sent again later
            again = min(received + timedelta(hours=rng.uniform(0.2, 10)), now - timedelta(minutes=1))
            deliveries.append({"source": source, "received_at": to_iso(again), "payload": payload})

    for records in airline.values():
        for record in records:
            schedule("airline", record, 0.2, 3)
    for row in broker_rows:
        schedule("broker", {"csv": broker_row_to_csv_line(row)}, 0.5, 8)
    for tracking, scans in carrier_scans.items():
        for scan in scans:
            if (tracking, scan["status_code"]) in dropped:
                continue
            schedule("carrier", scan, 0.05, 2, late_chance=0.08)

    # Broker correction: same ref_id re-sent with a corrected timestamp.
    for spec, booking in zip(specs, manifest):
        shift = spec.get("broker_correction_hours")
        if not shift:
            continue
        original = next(r for r in broker_rows if r["hawb"] == booking["shipment_id"] and r["event_code"] == "SB_FILED")
        corrected = dict(original)
        corrected_time = event_time_of("broker", {"csv": broker_row_to_csv_line(original)}) + timedelta(hours=shift)
        corrected["timestamp_ist"] = corrected_time.astimezone(IST).strftime("%d-%m-%Y %H:%M")
        corrected["remarks"] = "CORRECTION"
        deliveries.append({"source": "broker", "received_at": to_iso(now - timedelta(hours=30)),
                           "payload": {"csv": broker_row_to_csv_line(corrected)}})
        # The partner API serves the corrected row too.
        original.update(corrected)

    # A malformed carrier webhook (missing timestamp): must be quarantined, not crash ingestion.
    deliveries.append({"source": "carrier", "received_at": to_iso(now - timedelta(hours=5)),
                       "payload": {"carrier": "UPS", "tracking_number": manifest[0]["carrier_tracking"],
                                   "scan_id": "BAD-001", "status_code": "IT", "city": "Secaucus, NJ"}})

    deliveries.sort(key=lambda d: d["received_at"])
    return deliveries


def build_public_tracker(manifest, carrier_scans):
    """A 17track-style aggregator: one coarse latest status per carrier tracking number, copied from the carrier."""
    status_names = {"LC": "InfoReceived", "AC": "InTransit", "IT": "InTransit", "OD": "OutForDelivery", "DL": "Delivered"}
    tracker = {}
    for booking in manifest:
        scans = carrier_scans.get(booking["carrier_tracking"])
        if not scans:
            continue
        latest = scans[-1]
        tracker[booking["carrier_tracking"]] = {
            "number": booking["carrier_tracking"],
            "provider": booking["carrier"],
            "latest_status": status_names[latest["status_code"]],
            "latest_event_time": latest["timestamp"],
            "latest_location": latest["city"],
        }
    return tracker


def build_consumer_claims(specs, now):
    claims = []
    for spec in specs:
        claim = spec.get("consumer_claim")
        if claim:
            claims.append({"claim_id": "CLM-%s" % spec["shipment_id"][-4:], "shipment_id": spec["shipment_id"],
                           "reported_at": to_iso(now + timedelta(hours=claim["hours"])), "text": claim["text"]})
    return claims


def build_partner_outages(specs, manifest):
    """Partner API refs that always fail (to exercise the public-tracker backup and stale paths)."""
    outages = {"carrier": [], "broker": []}
    for spec, booking in zip(specs, manifest):
        if spec.get("carrier_api_down"):
            outages["carrier"].append(booking["carrier_tracking"])
        if spec.get("broker_api_down"):
            outages["broker"].append(booking["shipment_id"])
    return outages


def generate(seed=7):
    rng = random.Random(seed)
    now = now_utc()
    specs = scenario_specs()
    manifest = build_manifest(specs, now)
    airline, broker_rows, carrier_scans = build_partner_truth(specs, manifest, now, rng)
    stream = build_webhook_stream(specs, manifest, airline, broker_rows, carrier_scans, now, rng)

    os.makedirs(MOCK_DIR, exist_ok=True)
    write_json("manifest.json", manifest)
    write_json("customers.json", CUSTOMERS)
    write_json("sellers.json", SELLERS)
    write_json("airline_api.json", airline)
    write_json("carrier_api.json", carrier_scans)
    write_json("public_tracker.json", build_public_tracker(manifest, carrier_scans))
    write_json("consumer_claims.json", build_consumer_claims(specs, now))
    write_json("partner_outages.json", build_partner_outages(specs, manifest))
    with open(os.path.join(MOCK_DIR, "broker_api.csv"), "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=BROKER_CSV_FIELDS)
        writer.writeheader()
        writer.writerows(broker_rows)
    with open(os.path.join(MOCK_DIR, "webhook_stream.jsonl"), "w") as handle:
        for delivery in stream:
            handle.write(json.dumps(delivery) + "\n")
    return {"shipments": len(manifest), "stream_records": len(stream)}


def write_json(name, data):
    with open(os.path.join(MOCK_DIR, name), "w") as handle:
        json.dump(data, handle, indent=2)


def load_json(name):
    with open(os.path.join(MOCK_DIR, name)) as handle:
        return json.load(handle)
