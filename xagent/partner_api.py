"""Mock partner tracking APIs (~20% timeouts / rate limits) and the public-tracker backup.

fetch_partner never raises: it returns {"status": "ok"|"failed", "records", "attempts", "error"} so
callers branch on data, not exceptions. Each partner call is bounded by a time budget so a chat
reply never waits on a slow partner; a Retry-After longer than the budget is deferred, not slept.
"""
import csv
import os
import random
import time

from xagent import mockdata

ATTEMPT_TIMEOUT_S = 0.25
DEFAULT_BUDGET_S = 0.6
TIMEOUT_RATE = 0.10
RATE_LIMIT_RATE = 0.10


class PartnerTimeout(Exception):
    pass


class RateLimited(Exception):
    def __init__(self, retry_after_s):
        super().__init__("429 Too Many Requests, retry after %.1fs" % retry_after_s)
        self.retry_after_s = retry_after_s


def load_truth():
    """What each partner's system returns, keyed by the reference that partner understands."""
    with open(os.path.join(mockdata.MOCK_DIR, "broker_api.csv")) as handle:
        broker = {}
        for row in csv.DictReader(handle):
            broker.setdefault(row["hawb"], []).append({"csv": mockdata.broker_row_to_csv_line(row)})
    return {
        "airline": mockdata.load_json("airline_api.json"),
        "broker": broker,
        "carrier": mockdata.load_json("carrier_api.json"),
        "public_tracker": mockdata.load_json("public_tracker.json"),
        "outages": mockdata.load_json("partner_outages.json"),
    }


def call_partner(truth, partner, ref, rng, force=None):
    """One HTTP-like call. force = 'timeout' | 'rate_limit' | 'ok' lets evals pin the failure mode."""
    roll = rng.random()
    if force == "timeout" or ref in truth["outages"].get(partner, []) or (force is None and roll < TIMEOUT_RATE):
        time.sleep(ATTEMPT_TIMEOUT_S)
        raise PartnerTimeout("%s API timed out after %.2fs" % (partner, ATTEMPT_TIMEOUT_S))
    if force == "rate_limit" or (force is None and roll < TIMEOUT_RATE + RATE_LIMIT_RATE):
        raise RateLimited(rng.choice([0.1, 0.2, 2.0, 5.0]))
    time.sleep(rng.uniform(0.02, 0.08))
    return truth[partner].get(ref, [])


def fetch_partner(truth, partner, ref, rng, budget_s=DEFAULT_BUDGET_S, force=None):
    deadline = time.monotonic() + budget_s
    attempts = []
    while True:
        remaining = deadline - time.monotonic()
        try:
            records = call_partner(truth, partner, ref, rng, force)
            attempts.append("ok")
            return {"status": "ok", "records": records, "attempts": attempts, "error": None}
        except RateLimited as limited:
            attempts.append("429 retry_after=%.1fs" % limited.retry_after_s)
            if limited.retry_after_s >= deadline - time.monotonic():
                return {"status": "failed", "records": [], "attempts": attempts,
                        "error": "rate limited; retry deferred to next sync"}
            time.sleep(limited.retry_after_s)
        except PartnerTimeout as timeout:
            attempts.append("timeout")
            if deadline - time.monotonic() < ATTEMPT_TIMEOUT_S or len(attempts) >= 2:
                return {"status": "failed", "records": [], "attempts": attempts, "error": str(timeout)}
        if remaining <= 0:
            return {"status": "failed", "records": [], "attempts": attempts, "error": "time budget spent"}


def fetch_public_tracker(truth, tracking_number):
    """Backup for when the carrier gives us nothing. Coarse and second-hand, but better than silence."""
    time.sleep(0.03)
    record = truth["public_tracker"].get(tracking_number)
    return [record] if record else []


def partner_ref(partner, booking):
    return {"airline": booking["mawb"], "broker": booking["shipment_id"], "carrier": booking["carrier_tracking"]}[partner]


def seeded_rng(seed=None):
    return random.Random(seed)
