"""Canonical shipment milestones: the one vocabulary every partner feed is mapped into.

Order matters: a shipment's progress is the furthest milestone reached, so a late-arriving
older event can never move a shipment backwards.
"""

PICKED_UP = "PICKED_UP"
EXPORT_FILED = "EXPORT_FILED"            # India shipping bill filed by broker
EXPORT_CLEARED = "EXPORT_CLEARED"        # Let Export Order (LEO) granted
DEPARTED_ORIGIN = "DEPARTED_ORIGIN"      # flight left India
ARRIVED_TRANSIT = "ARRIVED_TRANSIT"      # landed at connection hub
DEPARTED_TRANSIT = "DEPARTED_TRANSIT"    # left connection hub
ARRIVED_DESTINATION = "ARRIVED_DESTINATION"  # landed in the US
IMPORT_HOLD = "IMPORT_HOLD"              # CBP hold (duty / documents / inspection)
IMPORT_CLEARED = "IMPORT_CLEARED"        # CBP release
HANDED_TO_CARRIER = "HANDED_TO_CARRIER"  # last-mile carrier acceptance scan
IN_TRANSIT = "IN_TRANSIT"                # last-mile movement scan
OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
DELIVERED = "DELIVERED"

# Not progress milestones: annotations attached to the timeline.
FLIGHT_OFFLOADED = "FLIGHT_OFFLOADED"    # airline bumped the bag off its booked flight
LABEL_CREATED = "LABEL_CREATED"          # carrier label exists; NOT custody (parcel not yet scanned)
DELIVERY_DISPUTED = "DELIVERY_DISPUTED"  # consumer says "never arrived"

PROGRESS_ORDER = [
    PICKED_UP,
    EXPORT_FILED,
    EXPORT_CLEARED,
    DEPARTED_ORIGIN,
    ARRIVED_TRANSIT,
    DEPARTED_TRANSIT,
    ARRIVED_DESTINATION,
    IMPORT_HOLD,
    IMPORT_CLEARED,
    HANDED_TO_CARRIER,
    IN_TRANSIT,
    OUT_FOR_DELIVERY,
    DELIVERED,
]
PROGRESS_RANK = {milestone: rank for rank, milestone in enumerate(PROGRESS_ORDER)}

# Which partner is the source of truth for each milestone. When two sources disagree about a
# milestone, the owner wins; anyone else's claim is recorded as a conflict.
MILESTONE_OWNER = {
    PICKED_UP: "xindus",
    EXPORT_FILED: "broker",
    EXPORT_CLEARED: "broker",
    DEPARTED_ORIGIN: "airline",
    ARRIVED_TRANSIT: "airline",
    DEPARTED_TRANSIT: "airline",
    ARRIVED_DESTINATION: "airline",
    FLIGHT_OFFLOADED: "airline",
    IMPORT_HOLD: "broker",
    IMPORT_CLEARED: "broker",
    HANDED_TO_CARRIER: "carrier",
    IN_TRANSIT: "carrier",
    OUT_FOR_DELIVERY: "carrier",
    DELIVERED: "carrier",
    DELIVERY_DISPUTED: "consumer",
    LABEL_CREATED: "carrier",
}

# Plain-language labels used in replies.
CUSTOMER_LABEL = {
    PICKED_UP: "picked up from the seller in India",
    EXPORT_FILED: "submitted to Indian export customs",
    EXPORT_CLEARED: "cleared by Indian export customs",
    DEPARTED_ORIGIN: "departed India on its flight",
    ARRIVED_TRANSIT: "landed at the connecting airport",
    DEPARTED_TRANSIT: "departed the connecting airport",
    ARRIVED_DESTINATION: "landed in the US",
    IMPORT_HOLD: "held by US customs",
    IMPORT_CLEARED: "cleared by US customs",
    HANDED_TO_CARRIER: "handed to the US delivery carrier",
    IN_TRANSIT: "moving through the US carrier network",
    OUT_FOR_DELIVERY: "out for delivery",
    DELIVERED: "marked delivered by the carrier",
    FLIGHT_OFFLOADED: "taken off its booked connecting flight",
    DELIVERY_DISPUTED: "reported as not received",
    LABEL_CREATED: "given a US carrier label",
}


def is_progress(milestone):
    return milestone in PROGRESS_RANK
