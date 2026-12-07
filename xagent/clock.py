"""Time: one frozen "now" for reproducible runs, and every timestamp normalised to UTC.

Partners send local times in their own zone; we convert at the adapter boundary and never let a
naive datetime past it.
"""
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")

# Simulated "now" so mock data, diagnosis and evals are deterministic. Override with XAGENT_NOW.
DEFAULT_NOW = "2026-12-06T15:00:00+00:00"

AIRPORT_TZ = {
    "BOM": "Asia/Kolkata",
    "DEL": "Asia/Kolkata",
    "BLR": "Asia/Kolkata",
    "DXB": "Asia/Dubai",
    "FRA": "Europe/Berlin",
    "JFK": "America/New_York",
    "ORD": "America/Chicago",
    "LAX": "America/Los_Angeles",
}


def now_utc():
    return parse_iso(os.environ.get("XAGENT_NOW", DEFAULT_NOW))


def parse_iso(value):
    """ISO-8601 with an explicit offset -> aware UTC datetime. Naive input is rejected."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no offset: %s" % value)
    return parsed.astimezone(UTC)


def local_to_utc(local_text, fmt, zone_name):
    """Partner local wall-clock time (no offset) in a named zone -> UTC. Handles DST via zoneinfo."""
    naive = datetime.strptime(local_text, fmt)
    zone = ZoneInfo(zone_name)
    moment = naive.replace(tzinfo=zone).astimezone(UTC)
    # A wall time skipped by a DST jump (e.g. 02:30 on spring-forward day) does not exist: reject it so
    # the record is quarantined instead of silently shifted. Repeated fall-back times take the first one.
    if moment.astimezone(zone).replace(tzinfo=None) != naive:
        raise ValueError("local time %s does not exist in %s (DST gap)" % (local_text, zone_name))
    return moment


def to_iso(moment):
    return moment.astimezone(UTC).isoformat()


def hours_between(earlier, later):
    return (later - earlier).total_seconds() / 3600.0


def format_day(moment, zone_name):
    """Human date used in replies, e.g. 'Thu, Dec 3'. The grounding check uses the same format."""
    local = moment.astimezone(ZoneInfo(zone_name))
    return local.strftime("%a, %b ") + str(local.day)
