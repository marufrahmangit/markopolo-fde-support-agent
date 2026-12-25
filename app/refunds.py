"""Idempotent refund execution through the payment provider.

    python -m app.refunds once      take every refund that is due now, then exit

pending_approval -> approved | rejected                      (a person, app/approvals.py)
approved | approved_auto | retry_wait | unknown -> sending   (the worker, below)
sending -> succeeded | retry_wait | unknown | stuck

The provider can record a refund and answer too late, so a timeout never counts as a failure:
every attempt first asks the provider whether the refund already exists.
"""
import os
import ssl
import sys
from urllib.parse import quote

import httpx

from app import audit, db

TIMEOUT_S = 5
MAX_ATTEMPTS = 8
MAX_BACKOFF_S = 60
RECHECK_S = 15  # after a timeout
LEASE_S = 30  # longer than one attempt; a refund still 'sending' after this was left by a crash
TLS = ssl.create_default_context()  # made once: the workers make a client at every poll


def provider():
    return httpx.Client(base_url=os.environ["PAYMENTS_URL"], timeout=TIMEOUT_S, verify=TLS)


def run_due():
    """Take refunds until none is due."""
    while run_one():
        pass


def run_one():
    """One attempt at one due refund. False if none is due."""
    with provider() as client:
        action = _claim()
        if action:
            _finish(action, *_attempt(client, action))
    return action is not None


def _claim():
    """Mark the next due refund 'sending', committed before the provider hears about it."""
    with db.connection() as conn:
        action = conn.execute(
            "SELECT * FROM actions WHERE kind = 'refund' AND next_attempt_at <= now()"
            " AND state IN ('approved', 'approved_auto', 'sending', 'retry_wait', 'unknown')"
            " ORDER BY next_attempt_at, id LIMIT 1 FOR UPDATE SKIP LOCKED"
        ).fetchone()
        if action is None:
            return None
        claimed = conn.execute(
            "UPDATE actions SET state = 'sending', attempts = attempts + 1, updated_at = now(),"
            " next_attempt_at = now() + make_interval(secs => %s) WHERE id = %s RETURNING *",
            (LEASE_S, action["id"]),
        ).fetchone()
        _audit(conn, claimed, action["state"], {})
        return claimed


def _attempt(client, action):
    """Ask, then pay if needed. Returns (new state, error, provider's refund_id)."""
    last_look = action["attempts"] > MAX_ATTEMPTS  # the last POST timed out: only ask, never pay
    order = {"tenant": action["tenant"], "order_id": action["order_id"]}
    try:
        found = client.get("/refunds", params=order).raise_for_status().json()["refunds"]
        if found:
            return "succeeded", None, found[0]["refund_id"]
        if last_look:
            return "stuck", action["last_error"], None

        response = client.post(
            "/refund", json=order | {"amount_bdt": action["amount_bdt"]},
            # quoted because an event_id may hold characters a header cannot
            headers={"Idempotency-Key": quote(action["idempotency_key"], safe=":")},
        )
        if response.status_code in (429, 500):  # the provider says nothing was refunded
            state = "stuck" if action["attempts"] >= MAX_ATTEMPTS else "retry_wait"
            return state, f"HTTP {response.status_code}", None
        return "succeeded", None, response.raise_for_status().json()["refund_id"]
    except httpx.HTTPStatusError as problem:
        error = f"HTTP {problem.response.status_code}"
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as problem:
        error = type(problem).__name__
    # the money may have moved, so this is not a failure
    return "stuck" if last_look else "unknown", error, None


def _finish(action, state, error, refund_id):
    delay = 0
    if state == "retry_wait":
        delay = min(MAX_BACKOFF_S, 2 ** action["attempts"])
    elif state == "unknown":
        delay = RECHECK_S
    with db.connection() as conn:
        # no row if the lease ran out and another worker took over: its result counts
        saved = conn.execute(
            "UPDATE actions SET state = %s, last_error = %s, provider_refund_id = %s,"
            " next_attempt_at = now() + make_interval(secs => %s), updated_at = now()"
            " WHERE id = %s AND state = 'sending' AND attempts = %s RETURNING *",
            (state, error, refund_id, delay, action["id"], action["attempts"]),
        ).fetchone()
        if saved:
            _audit(conn, saved, "sending", {"error": error, "provider_refund_id": refund_id})


def _audit(conn, action, old_state, outputs):
    audit.record(
        conn, action["tenant"], "system", f"refund_{action['state']}",
        inputs={"from_state": old_state, "attempt": action["attempts"],
                "order_id": action["order_id"], "amount_bdt": action["amount_bdt"]},
        outputs={"state": action["state"]} | outputs,
        policy_version=action["policy_version"], event_id=action["event_id"],
        action_id=action["id"],
    )


if __name__ == "__main__":
    if sys.argv[1:] != ["once"]:
        sys.exit("usage: python -m app.refunds once")
    run_due()
