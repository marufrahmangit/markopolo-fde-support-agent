"""Refund worker, approvals and crash recovery."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from test_webhook import E01, client, decisions_and_actions, post, query  # noqa: F401

from app import agent, refunds
from app.main import app

MOCK_PAYMENTS = Path(__file__).resolve().parent.parent / "data" / "mock_payments.py"
TOKEN = {"X-Approver-Token": "test-token"}


class FakeProvider:
    """Plays one step per POST; after the last step every POST succeeds."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.records = {}  # by Idempotency-Key, as the real one does it
        self.posts = []  # the key of every POST

    def __call__(self, request):
        if request.method == "GET":
            wanted = dict(request.url.params)
            assert set(wanted) == {"tenant", "order_id"}
            found = [r for r in self.records.values() if wanted.items() <= r.items()]
            return httpx.Response(200, json={"refunds": found})

        key = request.headers["Idempotency-Key"]
        self.posts.append(key)
        order = json.loads(request.content)
        # the claim was committed before the provider heard about it
        assert {"state": "sending"} in query("SELECT state FROM actions WHERE kind = 'refund'")
        step = self.steps.pop(0) if self.steps else 200
        if step in (429, 500):
            return httpx.Response(step, json={"error": "nothing refunded"})
        if step != "timeout before recording":
            self.records.setdefault(key, order | {"refund_id": f"r{len(self.records) + 1}"})
        if step != 200:
            raise httpx.ReadTimeout("too late")
        return httpx.Response(200, json=self.records[key])


@pytest.fixture
def use(database, monkeypatch):
    monkeypatch.setenv("APPROVER_TOKEN", TOKEN["X-Approver-Token"])

    def install(*steps):
        fake = FakeProvider(*steps)
        monkeypatch.setattr(refunds, "provider", lambda: httpx.Client(
            transport=httpx.MockTransport(fake), base_url="http://payments"))
        return fake
    return install


def add_refund(state="approved_auto", tenant="aurora", order_id="ORD-2001", amount=1500,
               **columns):
    values = {
        "tenant": tenant, "order_id": order_id, "phone": "+8801711000001", "kind": "refund",
        "state": state, "amount_bdt": amount, "idempotency_key": f"{tenant}:{order_id}:refund",
        "payload": Jsonb({"reason": "customer_request", "photo_required": True}),
    } | columns
    with agent.db.connection() as conn:
        return conn.execute(
            f"INSERT INTO actions ({', '.join(values)})"
            f" VALUES ({', '.join(['%s'] * len(values))}) RETURNING id", list(values.values()),
        ).fetchone()["id"]


def step():
    """One attempt, without waiting for its time to come. Returns the refund afterwards."""
    with agent.db.connection() as conn:
        conn.execute("UPDATE actions SET next_attempt_at = now()")
    assert refunds.run_one()
    return query("SELECT *, extract(epoch FROM next_attempt_at - updated_at)::int AS delay"
                 " FROM actions WHERE kind = 'refund'")[0]


def audited_states():
    return [r["what"].removeprefix("refund_") for r in
            query("SELECT what FROM audit WHERE what LIKE 'refund\\_%' ORDER BY id")]


# --- the worker ---

@pytest.mark.parametrize("status", [429, 500])
def test_refused_then_paid(use, status):
    fake = use(status)
    add_refund()
    first = step()
    assert (first["state"], first["attempts"], first["delay"]) == ("retry_wait", 1, 2)
    assert not refunds.run_one()  # not due yet
    assert step()["state"] == "succeeded"
    assert len(fake.records) == 1
    assert audited_states() == ["sending", "retry_wait", "sending", "succeeded"]


def test_recorded_then_timeout_is_found_by_get(use):
    fake = use("timeout after recording")
    add_refund()
    first = step()
    assert (first["state"], first["delay"]) == ("unknown", 15)
    second = step()
    assert (second["state"], second["provider_refund_id"]) == ("succeeded", "r1")
    assert (len(fake.posts), len(fake.records)) == (1, 1)


def test_timeout_with_nothing_recorded_reuses_the_key(use):
    fake = use("timeout before recording")
    add_refund()
    assert step()["state"] == "unknown"
    assert step()["state"] == "succeeded"
    assert fake.posts == ["aurora:ORD-2001:refund"] * 2
    assert len(fake.records) == 1


def test_crash_while_sending(use):
    fake = use()
    fake.records["any"] = {"tenant": "aurora", "order_id": "ORD-2001", "refund_id": "r9"}
    fake.records["other"] = {"tenant": "bytekart", "order_id": "ORD-2001", "refund_id": "r8"}
    add_refund("sending", attempts=1)
    done = step()
    assert (done["state"], done["provider_refund_id"], fake.posts) == ("succeeded", "r9", [])


def test_refund_being_sent_is_left_alone(use):
    use()
    add_refund()
    refunds._claim()
    assert not refunds.run_one()


def test_late_worker_cannot_overwrite_the_next_one(use):
    use()
    add_refund()
    slow = refunds._claim()
    assert step()["state"] == "succeeded"
    refunds._finish(slow, "retry_wait", "HTTP 500", None)
    assert query("SELECT state FROM actions") == [{"state": "succeeded"}]


def test_eight_failures_are_stuck_and_still_block(use, client):  # noqa: F811
    fake = use(*[500] * 8)
    add_refund()
    waits = [step() for _ in range(8)]
    assert [w["delay"] for w in waits] == [2, 4, 8, 16, 32, 60, 60, 0]
    assert (waits[-1]["state"], fake.records) == ("stuck", {})
    with agent.db.connection() as conn:
        conn.execute("UPDATE actions SET next_attempt_at = now()")
    assert not refunds.run_one()  # nobody takes it again

    assert post(client, E01)["outcome"] == "refund_already_requested"
    with pytest.raises(psycopg.errors.UniqueViolation):
        add_refund("pending_approval", idempotency_key="another")
    listed = client.get("/approvals?tenant=aurora", headers=TOKEN).json()
    assert [r["state"] for r in listed] == ["stuck"]


@pytest.mark.parametrize("last, state", [
    ("timeout after recording", "succeeded"), ("timeout before recording", "stuck"),
])
def test_timeout_on_the_last_attempt_is_checked_but_not_paid_again(use, last, state):
    fake = use(*[500] * 7, last)
    add_refund()
    for _ in range(8):
        latest = step()
    assert latest["state"] == "unknown"
    assert step()["state"] == state
    assert len(fake.posts) == 8


def test_key_with_characters_a_header_cannot_hold(use):
    fake = use()
    add_refund(idempotency_key="aurora:ঘটনা\n1:refund")
    assert step()["state"] == "succeeded"
    assert len(fake.posts) == 1


def test_provider_that_cannot_be_asked_is_not_paid(use, monkeypatch):
    def down(request):
        assert request.method == "GET"
        raise httpx.ConnectError("no")
    use()
    monkeypatch.setattr(refunds, "provider", lambda: httpx.Client(
        transport=httpx.MockTransport(down), base_url="http://payments"))
    add_refund()
    assert step()["state"] == "unknown"


def test_three_workers_never_send_the_same_refund_twice(use, monkeypatch):
    fake = use()
    senders = set()

    def slow(request):  # slow enough that the workers are sending at the same time
        if request.method == "POST":
            senders.add(threading.get_ident())
            time.sleep(0.05)
        return fake(request)

    monkeypatch.setattr(refunds, "provider", lambda: httpx.Client(
        transport=httpx.MockTransport(slow), base_url="http://payments"))
    monkeypatch.delenv("REFUND_WORKERS", raising=False)  # the default is 3
    for number in range(30):
        add_refund(order_id=f"ORD-{number}")

    unfinished = "SELECT 1 FROM actions WHERE state <> 'succeeded' LIMIT 1"
    with TestClient(app):  # startup starts the workers
        deadline = time.monotonic() + 30
        while query(unfinished) and time.monotonic() < deadline:
            time.sleep(0.1)

    assert not query(unfinished)
    assert len(senders) == 3
    assert Counter(fake.posts) == Counter(f"aurora:ORD-{n}:refund" for n in range(30))
    assert {a["attempts"] for a in query("SELECT attempts FROM actions")} == {1}


# --- approvals ---

def test_webhook_to_approval_to_refund(use, client):  # noqa: F811
    fake = use()
    refund = post(client, E01)["actions"][0]
    assert not refunds.run_one()  # nothing is paid before a person agrees

    (listed,) = client.get("/approvals?tenant=aurora", headers=TOKEN).json()
    assert (listed["id"], listed["order_id"], listed["amount_bdt"], listed["reason"],
            listed["photo_required"]) == (refund["id"], "ORD-2001", 6800, "customer_request", True)
    assert listed["item"]
    assert client.get("/approvals?tenant=bytekart", headers=TOKEN).json() == []

    url = f"/approvals/{refund['id']}/approve"
    assert client.post(url, headers=TOKEN, json={"approver": " Rima "}).json() == {
        "id": refund["id"], "state": "approved", "decided_by": "Rima"}
    refunds.run_due()
    assert [r["amount_bdt"] for r in fake.records.values()] == [6800]
    rows = query("SELECT actor, what, policy_version FROM audit WHERE what LIKE 'refund\\_%'"
                 " ORDER BY id")
    assert [tuple(r.values()) for r in rows] == [
        ("human:Rima", "refund_approved", 2), ("system", "refund_sending", 2),
        ("system", "refund_succeeded", 2)]


def test_two_approvers_at_once(use, client):  # noqa: F811
    fake = use()
    url = f"/approvals/{add_refund('pending_approval')}/approve"
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(
            lambda name: client.post(url, headers=TOKEN, json={"approver": name}), ["A", "B"]))
        assert sorted(r.status_code for r in replies) == [200, 409]
        winner = next(r for r in replies if r.status_code == 200).json()["decided_by"]
        loser = next(r for r in replies if r.status_code == 409)
        assert loser.json()["detail"]["decided_by"] == winner
        list(pool.map(lambda _: refunds.run_due(), range(2)))
    assert (len(fake.posts), len(fake.records)) == (1, 1)
    assert audited_states() == ["approved", "sending", "succeeded"]


def test_rejected_refund_is_never_paid(use, client):  # noqa: F811
    fake = use()
    url = f"/approvals/{add_refund('pending_approval')}"
    assert client.post(f"{url}/reject", headers=TOKEN, json={"approver": "A"}).is_success
    late = client.post(f"{url}/approve", headers=TOKEN, json={"approver": "B"})
    assert (late.status_code, late.json()["detail"]["decided_by"]) == (409, "A")
    refunds.run_due()
    assert fake.posts == []


def test_who_may_approve(use, client, monkeypatch):  # noqa: F811
    use()
    pending = f"/approvals/{add_refund('pending_approval')}/approve"
    auto = f"/approvals/{add_refund(tenant='bytekart')}/approve"
    name = {"approver": "A"}
    for headers in ({}, {"X-Approver-Token": "wrong"}):
        assert client.get("/approvals?tenant=aurora", headers=headers).status_code == 401
        assert client.post(pending, headers=headers, json=name).status_code == 401
    assert client.post(pending, headers=TOKEN, json={"approver": " "}).status_code == 422
    assert client.post(auto, headers=TOKEN, json=name).status_code == 409
    assert client.post("/approvals/999/approve", headers=TOKEN, json=name).status_code == 404
    assert client.get("/approvals?tenant=nobody", headers=TOKEN).status_code == 400

    monkeypatch.setenv("APPROVER_TOKEN", "")  # not configured: nobody gets in
    assert client.post(pending, headers={"X-Approver-Token": ""}, json=name).status_code == 401
    assert query("SELECT state FROM actions WHERE tenant = 'aurora'") == [
        {"state": "pending_approval"}]
    assert "test-token" not in client.get("/approve").text


# --- events ---

def leave_processing(client, seconds_ago):  # noqa: F811
    """E01 as it is when the app dies after deciding."""
    first = post(client, E01)
    with agent.db.connection() as conn:
        facts = conn.execute("SELECT outputs->'facts' AS facts FROM audit"
                             " WHERE what = 'decision'").fetchone()["facts"]
        conn.execute("UPDATE events SET state = 'processing', reply = %s,"
                     " decided_at = now() - make_interval(secs => %s)",
                     (Jsonb(first | {"reply": None, "facts": facts}), seconds_ago))
    return first


@pytest.mark.parametrize("by_retry", [True, False])
def test_stuck_event_is_answered_without_deciding_again(client, by_retry):  # noqa: F811
    first = leave_processing(client, 31)
    before = decisions_and_actions()
    if not by_retry:
        agent.recover_events()
    assert query("SELECT state FROM events")[0]["state"] == (
        "processing" if by_retry else "done")
    again = post(client, E01)
    assert (again["reply"], again["outcome"], again["actions"], again["duplicate"]) == (
        first["reply"], "refund_pending_approval", first["actions"], True)
    assert "facts" not in again
    assert decisions_and_actions() == before == (1, 1)


def test_recovery_leaves_a_recent_event_alone(client):  # noqa: F811
    leave_processing(client, 5)
    agent.recover_events()
    assert query("SELECT state FROM events") == [{"state": "processing"}]


@pytest.mark.parametrize("earlier_is_here", [True, False])
def test_wait_for_an_earlier_message(client, monkeypatch, earlier_is_here):  # noqa: F811
    monkeypatch.setattr(agent, "EARLIER_WAIT_S", 1.5)  # GAP_WAIT_S is 0.2 here
    if earlier_is_here:
        with agent.db.connection() as conn:
            conn.execute("INSERT INTO events (tenant, event_id, from_phone, seq, sent_at, text)"
                         " VALUES ('aurora', 'first', '+8801711000001', 1, now(), 'hi')")
    started = time.monotonic()
    post(client, E01 | {"seq": 2})
    waited = time.monotonic() - started
    assert waited >= 1.5 if earlier_is_here else 0.2 <= waited < 1.5


# --- the client's real mock provider ---

def test_soak_with_the_real_provider(database, monkeypatch):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("PAYMENTS_URL", url)
    orders = query("SELECT tenant, order_id, total_bdt FROM orders WHERE total_bdt > 0"
                   " ORDER BY order_id, tenant LIMIT 30")  # the brands share order numbers
    assert len({o["order_id"] for o in orders}) < len(orders) == 30
    for order in orders:
        add_refund("approved", order["tenant"], order["order_id"], order["total_bdt"])

    def work(_):  # like one instance of the app
        while time.monotonic() - started < 180 and query(
                "SELECT 1 FROM actions WHERE state <> 'succeeded' LIMIT 1"):
            if not refunds.run_one():
                time.sleep(0.2)

    server = subprocess.Popen([sys.executable, str(MOCK_PAYMENTS)],
                              env=os.environ | {"PORT": str(port)}, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                httpx.get(f"{url}/refunds")
                break
            except httpx.ConnectError:
                time.sleep(0.1)
        started = time.monotonic()
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(work, range(3)))
        took = time.monotonic() - started
        records = httpx.get(f"{url}/refunds").json()["refunds"]
    finally:
        server.kill()
        server.wait()

    actions = query("SELECT * FROM actions")
    audit = Counter(audited_states())
    print(f"\nsoak: {len(actions)} refunds, {sum(a['attempts'] for a in actions)} attempts,"
          f" {audit['unknown']} timeouts, {audit['retry_wait']} refused (429/500),"
          f" {len(records)} provider records, {took:.1f}s with 3 workers")
    assert {a["state"] for a in actions} == {"succeeded"}
    assert Counter((r["tenant"], r["order_id"], r["amount_bdt"]) for r in records) == Counter(
        (o["tenant"], o["order_id"], o["total_bdt"]) for o in orders)
    assert {a["provider_refund_id"] for a in actions} == {r["refund_id"] for r in records}
