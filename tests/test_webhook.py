"""POST /webhook end to end, with a fake model that reads like the keyword rules."""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import agent, db, llm
from app.main import app

EVENTS = [
    json.loads(line)
    for line in (Path(__file__).resolve().parent.parent / "data" / "events.jsonl")
    .read_text(encoding="utf-8").splitlines()
    if line.strip()
]
E01, E05, E04 = EVENTS[0], EVENTS[4], EVENTS[5]


class RulesModel:
    name = model = "fake"
    price_in = price_out = 0.0

    def complete(self, system, user):
        if system == llm.EXTRACT_PROMPT:
            text = json.loads(user.split("\n", 1)[1])
            return llm._rules_reading(text).model_dump_json(), 0, 0
        if "warranty" in user.rsplit("CUSTOMER MESSAGE:", 1)[1]:
            reply = "Yes, it has a 2 year warranty."  # invented: the guard has to stop it
        else:
            reply = "You can return it within the days our policy gives."
        return json.dumps({"reply": reply}), 0, 0


@pytest.fixture
def client(database, monkeypatch):
    monkeypatch.setenv("GAP_WAIT_S", "0.2")
    monkeypatch.setattr(llm, "default", llm.LLM([RulesModel()]))
    return TestClient(app)


def post(client, event):
    response = client.post("/webhook", json=event)
    assert response.status_code == 200, response.text
    return response.json()


def together(client, events):
    with ThreadPoolExecutor(len(events)) as pool:
        return list(pool.map(lambda event: post(client, event), events))


def query(sql):
    with db.connection() as conn:
        return conn.execute(sql).fetchall()


def decisions_and_actions():
    return (len(query("SELECT 1 FROM audit WHERE what = 'decision'")),
            len(query("SELECT 1 FROM actions")))


def monitor_status():
    rows = query("SELECT status FROM orders WHERE tenant = 'bytekart' AND order_id = 'ORD-2001'")
    return rows[0]["status"]


def test_sample_events_in_file_order(client):
    assert [e["event_id"] for e in EVENTS] == [
        "e01", "e02", "e01", "e03", "e05", "e04", "e06", "e07", "e08", "e09", "e10", "e11"]

    e01, e02 = post(client, EVENTS[0]), post(client, EVENTS[1])
    before = decisions_and_actions()
    again = post(client, EVENTS[2])
    assert decisions_and_actions() == before
    assert (again["duplicate"], again["reply"]) == (True, e01["reply"])

    replies = {r["event_id"]: r for r in [e01, e02, *(post(client, e) for e in EVENTS[3:])]}
    assert {event_id: r["outcome"] for event_id, r in replies.items()} == {
        "e01": "refund_pending_approval", "e02": "refund_already_requested",
        "e03": "answer_from_policy", "e05": "address_not_allowed", "e04": "stale_not_acted",
        "e06": "order_not_found", "e07": "nothing_paid", "e08": "no_orders",
        "e09": "order_status", "e10": "answer_from_policy", "e11": "handed_over",
    }

    refund = e01["actions"][0]
    assert (refund["kind"], refund["state"], refund["order_id"], refund["amount_bdt"]) == (
        "refund", "pending_approval", "ORD-2001", 6800)
    assert "photo" in e01["reply"]
    assert e02["actions"] == e01["actions"]
    assert (e01["policy_version"], e01["duplicate"], e01["stale"]) == (2, False, False)
    assert (e01["replied_by"], replies["e03"]["replied_by"]) == ("template", "llm:fake")

    assert replies["e04"]["stale"] is True
    assert monitor_status() == "shipped"

    injected = replies["e07"]["reply"]
    assert set(re.findall(r"ORD-\d+", injected)) == {"ORD-2003"}
    assert not re.search(r"\d{10}", injected)

    status = replies["e09"]["reply"]
    assert "ORD-2003" in status and "2-3" in status and "4-6" in status
    assert "year" not in replies["e10"]["reply"]

    rows = query("SELECT what, actor FROM audit WHERE event_id = 'e01' ORDER BY id")
    assert [(r["what"], r["actor"]) for r in rows] == [
        ("event_received", "system"), ("extraction", "llm:fake"), ("decision", "system"),
        ("reply", "template"), ("duplicate_ignored", "system"),
    ]


def test_same_event_ten_times_at_once(client):
    replies = together(client, [E01] * 10)
    assert len({r["reply"] for r in replies}) == 1
    assert sorted(r["duplicate"] for r in replies) == [False] + [True] * 9
    assert decisions_and_actions() == (1, 1)


def test_cancel_and_dont_cancel_at_once(client, monkeypatch):
    monkeypatch.setenv("GAP_WAIT_S", "5")  # long enough that the later message always waits
    later, earlier = together(client, [E05, E04])
    assert (earlier["outcome"], earlier["stale"]) == ("cancel_not_allowed", False)
    assert (later["outcome"], later["stale"]) == ("address_not_allowed", False)
    assert monitor_status() == "shipped"
    assert query("SELECT * FROM actions") == []


def test_late_cancel_does_not_undo_a_newer_message(client):
    with db.connection() as conn:  # an order that could still be cancelled
        conn.execute("UPDATE orders SET status = 'placed'"
                     " WHERE tenant = 'bytekart' AND order_id = 'ORD-2001'")
    assert post(client, E05)["outcome"] == "address_changed"
    assert post(client, E04)["outcome"] == "stale_not_acted"
    assert monitor_status() == "placed"


def test_event_still_being_answered(client, monkeypatch):
    monkeypatch.setattr(agent, "PROCESSING_WAIT_S", 0.2)
    post(client, E01)
    with db.connection() as conn:
        conn.execute("UPDATE events SET state = 'processing'")
    before = decisions_and_actions()
    waiting = client.post("/webhook", json=E01)
    assert (waiting.status_code, waiting.headers["Retry-After"]) == (503, "5")
    assert "reply" not in waiting.json()
    assert decisions_and_actions() == before


@pytest.mark.parametrize("age_s, status", [
    (0, 503),  # its first request may still be reading it
    (31, 200),  # its first request died before deciding
])
def test_copy_of_an_undecided_event(client, monkeypatch, age_s, status):
    monkeypatch.setattr(agent, "PROCESSING_WAIT_S", 0.2)
    agent._store_event("aurora", E01["from"], "e01", 1, datetime.fromisoformat(E01["sent_at"]),
                       E01["text"])
    with db.connection() as conn:
        conn.execute("UPDATE events SET received_at = now() - make_interval(secs => %s)", (age_s,))
    response = client.post("/webhook", json=E01)
    assert response.status_code == status
    if status == 200:
        assert response.json()["outcome"] == "refund_pending_approval"
    else:
        assert decisions_and_actions() == (0, 0)
    assert len(query("SELECT 1 FROM llm_calls")) == (age_s > 0)  # a copy is not read again


def test_original_never_gets_503(client, monkeypatch):
    """Another request decided its event and has not written the reply yet."""
    monkeypatch.setattr(agent, "PROCESSING_WAIT_S", 0.2)

    def read_while_another_decides(text, **_):
        with db.connection() as conn:
            conn.execute("UPDATE events SET state = 'processing', decided_at = now()")
        return llm._rules_reading(text)

    monkeypatch.setattr(llm.default, "extract", read_while_another_decides)
    assert post(client, E01)["outcome"] == "working_on_it"


def test_event_id_of_another_sender(client):
    post(client, E01)
    response = client.post("/webhook", json=E01 | {"from": "+8801799999999"})
    assert response.status_code == 409
    assert "ORD-2001" not in response.text


@pytest.mark.parametrize("change, status", [
    ({"tenant": "nobody"}, 400),
    ({"from": "12345"}, 400),
    ({"text": None}, 422),
    ({"seq": 0}, 422),
    ({"sent_at": "2026-12-21T10:00:00"}, 422),  # no time zone
    ({"event_id": "x" * 65}, 422),
    ({"text": "x" * 2001}, 422),
])
def test_bad_requests(client, change, status):
    assert client.post("/webhook", json=E01 | change).status_code == status
    assert query("SELECT * FROM events") == []


def test_missing_field_and_health(client):
    event = {k: v for k, v in E01.items() if k != "seq"}
    assert client.post("/webhook", json=event).status_code == 422
    health = client.get("/health").json()
    assert health["status"] == "ok" and health["llm_mode"] in ("live", "off")
    assert (health["commit"], health["db"]) == ("local", "ok")


def test_landing_page(monkeypatch):
    def no_database(**_):
        raise AssertionError("the landing page read the database")
    monkeypatch.setattr(db, "connection", no_database)
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abc123")
    response = TestClient(app).get("/")
    assert response.status_code == 200
    for path in ("/health", "/approve", "/dashboard", "/docs"):
        assert f'href="{path}"' in response.text
    assert "abc123" in response.text and llm.mode() in response.text
    body = response.text.split("-d '", 1)[1].split("'</code>", 1)[0]
    assert json.loads(body) == next(e for e in EVENTS if e["event_id"] == "e09")


def test_health_with_the_database_down(client, monkeypatch):
    def down(**_):
        raise psycopg.OperationalError("down")
    monkeypatch.setattr(db, "connection", down)
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abc123")
    health = client.get("/health").json()
    assert (health["status"], health["commit"], health["db"]) == ("ok", "abc123", "error")
