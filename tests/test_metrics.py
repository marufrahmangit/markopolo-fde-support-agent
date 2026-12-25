"""Per-brand metrics, alerts and the dashboard."""
import re

import httpx
import pytest
from psycopg.types.json import Jsonb
from test_refunds import add_refund
from test_webhook import client, query  # noqa: F401

from app import alerts, db

ADMIN = {"X-Admin-Token": "admin-token"}


@pytest.fixture(autouse=True)
def admin_token(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN["X-Admin-Token"])
    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)


def run(sql, *values):
    with db.connection() as conn:
        conn.execute(sql, values)


def add_message(n, tenant="aurora", latency_ms=100, ago_s=0, read_by="llm:fake"):
    reply = None if latency_ms is None else Jsonb({"latency_ms": latency_ms})
    run("INSERT INTO events (tenant, event_id, from_phone, seq, sent_at, text, state, reply,"
        " received_at) VALUES (%s, %s, '+8801711000001', 1, now(), 'x', 'done', %s,"
        " now() - make_interval(secs => %s))", tenant, f"m{n}", reply, ago_s)
    run("INSERT INTO audit (tenant, actor, what, event_id, at) VALUES"
        " (%s, %s, 'extraction', %s, now() - make_interval(secs => %s))",
        tenant, read_by, f"m{n}", ago_s)


def add_call(tenant="aurora", error=None, cost=0, ago_s=0):
    run("INSERT INTO llm_calls (tenant, provider, model, purpose, ok, error, latency_ms,"
        " cost_usd, at) VALUES (%s, 'fake', 'fake', 'extract', %s, %s, 1, %s,"
        " now() - make_interval(secs => %s))", tenant, error is None, error, cost, ago_s)


def metrics(client, window="24h"):  # noqa: F811
    response = client.get(f"/admin/metrics?window={window}", headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


def test_metrics_of_a_seeded_scenario(client):  # noqa: F811
    for n, latency in enumerate((100, 200, 300, 400)):
        add_message(n, latency_ms=latency, read_by="rules" if n == 0 else "llm:fake")
    add_message(4, latency_ms=None)  # answered by recovery: counted, but not timed
    add_message(5, latency_ms=9000, ago_s=2 * 86400)  # outside the window
    add_message(6, tenant="bytekart", latency_ms=50)
    add_call(cost=0.001)
    add_call(cost=0.002)
    add_call(error="ReadTimeout")
    add_call(error="guard: order id", cost=0.002)
    add_call(cost=1, ago_s=2 * 86400)
    add_refund("pending_approval", order_id="ORD-1")
    add_refund("pending_approval", order_id="ORD-2")
    add_refund("retry_wait", order_id="ORD-3")
    add_refund("unknown", order_id="ORD-4")
    add_refund("stuck", order_id="ORD-5")
    add_refund("succeeded", order_id="ORD-6")
    add_refund("succeeded", order_id="ORD-7")
    run("UPDATE actions SET created_at = now() - interval '2 hours' WHERE order_id = 'ORD-1'")
    run("UPDATE actions SET updated_at = now() - interval '2 days' WHERE order_id = 'ORD-7'")
    run("INSERT INTO actions (tenant, phone, kind, state) VALUES"
        " ('aurora', '+8801711000001', 'handover', 'open')")

    body = metrics(client)
    aurora = body["tenants"]["aurora"]
    assert 7200 <= aurora["pending_approvals"].pop("oldest_age_s") < 7260
    assert aurora == {
        "messages": 5, "latency_samples": 4, "latency_p50_ms": 250, "latency_p95_ms": 385,
        "cost_usd": 0.005, "cost_per_message_usd": 0.001, "rules_share": 0.2,
        "llm_calls": 4, "llm_failure_rate": 0.25, "guard_rejections": 1,
        "refunds": {"pending_approval": 2, "retry_wait": 1, "unknown": 1, "stuck": 1,
                    "succeeded": 1},
        "open_handovers": 1, "pending_approvals": {"count": 2},
    }
    assert body["tenants"]["bytekart"]["messages"] == 1
    assert body["tenants"]["greenleaf"] == {
        "messages": 0, "latency_samples": 0, "latency_p50_ms": None, "latency_p95_ms": None,
        "cost_usd": 0, "cost_per_message_usd": None, "rules_share": None, "llm_calls": 0,
        "llm_failure_rate": None, "guard_rejections": 0,
        "refunds": dict.fromkeys(("pending_approval", "retry_wait", "unknown", "stuck",
                                  "succeeded"), 0),
        "open_handovers": 0, "pending_approvals": {"count": 0, "oldest_age_s": None},
    }
    assert body["alerts"] == []
    assert metrics(client, "7d")["tenants"]["aurora"]["messages"] == 6


@pytest.mark.parametrize("window", ["", "24", "0h", "-1h", "1w", "91d", "99999h"])
def test_bad_window(client, window):  # noqa: F811
    assert client.get(f"/admin/metrics?window={window}", headers=ADMIN).status_code == 400


def test_wrong_token(client):  # noqa: F811
    for headers in ({}, {"X-Admin-Token": "wrong"}):
        assert client.get("/admin/metrics", headers=headers).status_code == 401


def five_slow_messages():
    for n in range(5):
        add_message(n, latency_ms=11_000)


def five_calls_two_failed():
    for n in range(5):
        add_call(error="ReadTimeout" if n < 2 else None)


def costly_message():
    add_message(0)
    add_call(cost=0.006)


def old_approval():
    add_refund("pending_approval")
    run("UPDATE actions SET created_at = now() - interval '31 minutes'")


def age(table, column):
    return lambda: run(f"UPDATE {table} SET {column} = now() - interval '2 hours'")


@pytest.mark.parametrize("kind, seed, clear", [
    ("stuck_refund", lambda: add_refund("stuck"),
     lambda: run("UPDATE actions SET state = 'succeeded'")),
    ("approval_waiting", old_approval, lambda: run("UPDATE actions SET state = 'approved'")),
    ("llm_failures", five_calls_two_failed, age("llm_calls", "at")),
    ("slow_replies", five_slow_messages, age("events", "received_at")),
    ("high_cost", costly_message, age("llm_calls", "at")),
])
def test_alert_opens_once_and_resolves(client, monkeypatch, kind, seed, clear):  # noqa: F811
    sent = []
    monkeypatch.setenv("ALERT_WEBHOOK_URL", "https://hooks.example/secret")
    monkeypatch.setattr(httpx, "post", lambda url, json, timeout: sent.append(json)
                        or httpx.Response(200, request=httpx.Request("POST", url)))
    seed()
    alerts.check()
    alerts.check()
    assert query("SELECT tenant, kind, resolved_at FROM alerts") == [
        {"tenant": "aurora", "kind": kind, "resolved_at": None}]
    (shown,) = metrics(client)["alerts"]
    assert sent == [{"text": f"[aurora] {shown['message']}",
                     "content": f"[aurora] {shown['message']}"}]

    clear()
    alerts.check()
    assert query("SELECT count(*) AS n FROM alerts WHERE resolved_at IS NOT NULL") == [{"n": 1}]
    assert metrics(client)["alerts"] == []
    assert len(sent) == 1


def test_no_alert_below_the_limits(database):
    for n in range(4):  # too few to judge
        add_message(n, latency_ms=60_000)
        add_call(error="ReadTimeout")
    add_refund("pending_approval")  # only just asked
    add_message(9, tenant="bytekart")
    for _ in range(5):  # one in five is 20%, not above it
        add_call(tenant="bytekart", error="ReadTimeout" if _ == 0 else None, cost=0.001)
    alerts.check()
    assert query("SELECT * FROM alerts") == []


def test_broken_webhook_does_not_fail_the_check(database, monkeypatch, caplog):
    def refuse(url, **kwargs):
        raise httpx.ConnectError(f"cannot reach {url}")

    monkeypatch.setenv("ALERT_WEBHOOK_URL", "https://hooks.example/secret")
    monkeypatch.setattr(httpx, "post", refuse)
    add_refund("stuck")
    alerts.check()
    assert len(query("SELECT 1 FROM alerts")) == 1
    assert "ConnectError" in caplog.text and "secret" not in caplog.text


def test_dashboard_never_reads_tenant_data_as_html(client):  # noqa: F811
    hostile = "<img src=x onerror=alert(1)>"
    run("INSERT INTO alerts (tenant, kind, message) VALUES ('aurora', 'stuck_refund', %s)", hostile)
    page = client.get("/dashboard")
    assert page.status_code == 200 and hostile not in page.text  # the page is static
    # data arrives as JSON and the script has no way to turn a string into HTML
    assert metrics(client)["alerts"][0]["message"] == hostile
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(", page.text)
    assert "node.textContent = text" in page.text
