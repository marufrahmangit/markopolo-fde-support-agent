"""Alerts per brand: opened while a condition holds, resolved when it clears."""
import logging
import os

import httpx

from app import db, metrics

CHECK_EVERY_S = 60
APPROVAL_LIMIT_S = 30 * 60
FAILURE_RATE_LIMIT, P95_LIMIT_MS, COST_LIMIT_USD = 0.20, 10_000, 0.005
MIN_SAMPLES = 5
WEBHOOK_TIMEOUT_S = 5
logging.getLogger("httpx").setLevel(logging.WARNING)  # at INFO it prints the secret webhook URL


def _conditions(recent, hour):
    """{kind: (holds now, message)} from the numbers of the last 15 minutes and the last hour."""
    stuck = recent["refunds"]["stuck"]
    oldest = recent["pending_approvals"]["oldest_age_s"] or 0
    failures = recent["llm_failure_rate"] or 0
    p95 = recent["latency_p95_ms"] or 0
    cost = hour["cost_per_message_usd"] or 0
    return {
        "stuck_refund": (stuck > 0, f"{stuck} stuck refund(s) need a person"),
        "approval_waiting": (
            oldest > APPROVAL_LIMIT_S,
            f"a refund approval has been waiting {oldest // 60} min"),
        "llm_failures": (
            recent["llm_calls"] >= MIN_SAMPLES and failures > FAILURE_RATE_LIMIT,
            f"{failures:.0%} of model calls failed in the last 15 min"),
        "slow_replies": (
            recent["latency_samples"] >= MIN_SAMPLES and p95 > P95_LIMIT_MS,
            f"p95 latency was {p95 / 1000:.1f} s in the last 15 min"),
        "high_cost": (
            cost > COST_LIMIT_USD,
            f"average cost per message was USD {cost:.4f} in the last hour"),
    }


def check():
    """Open and resolve alerts, then send the new ones to the webhook."""
    recent, hour = metrics.per_tenant(15 * 60), metrics.per_tenant(60 * 60)
    opened = []
    with db.connection() as conn:
        for tenant in recent:
            for kind, (holds, message) in _conditions(recent[tenant], hour[tenant]).items():
                if holds:  # the unique index keeps one open alert, also with two app instances
                    opened += conn.execute(
                        "INSERT INTO alerts (tenant, kind, message) VALUES (%s, %s, %s)"
                        " ON CONFLICT (tenant, kind) WHERE resolved_at IS NULL DO NOTHING"
                        " RETURNING tenant, message", (tenant, kind, message),
                    ).fetchall()
                else:
                    conn.execute(
                        "UPDATE alerts SET resolved_at = now()"
                        " WHERE tenant = %s AND kind = %s AND resolved_at IS NULL", (tenant, kind))
    for alert in opened:  # after the commit, so a slow webhook holds nothing
        _notify(f"[{alert['tenant']}] {alert['message']}")


def _notify(message):
    url = (os.getenv("ALERT_WEBHOOK_URL") or "").strip()
    if not url:
        return
    try:
        # Slack reads "text", Discord reads "content"
        httpx.post(url, json={"text": message, "content": message},
                   timeout=WEBHOOK_TIMEOUT_S).raise_for_status()
    except Exception as problem:  # the alert is stored; only the type, the URL is a secret
        logging.warning("alert webhook failed: %s", type(problem).__name__)


def open_alerts():
    with db.connection() as conn:
        return conn.execute(
            "SELECT id, tenant, kind, message, opened_at FROM alerts WHERE resolved_at IS NULL"
            " ORDER BY opened_at, id").fetchall()


def watch(stop):
    """Check every minute, from startup until stopped."""
    while not stop.is_set():
        try:
            check()
        except Exception:  # the next round tries again
            logging.exception("alert check failed")
        stop.wait(CHECK_EVERY_S)
