import json
from datetime import datetime
from itertools import count
from pathlib import Path

import pytest

from app import db
from app.actions import OUTCOMES, decide
from app.agent import (
    LANGUAGES, address_from_rules, detect_language, rules_intent, template_reply,
)
from app.orders import find_order
from app.policies import DHAKA

EVENTS = [
    json.loads(line)
    for line in (Path(__file__).resolve().parent.parent / "data" / "events.jsonl")
    .read_text(encoding="utf-8").splitlines()
    if line.strip()
]
NOW = datetime(2026, 12, 21, 10, 0, tzinfo=DHAKA)
_event_numbers = count(1)


def query(sql, *params):
    with db.connection() as conn:
        return conn.execute(sql, params).fetchall()


def order_row(tenant, phone, order_id):
    with db.connection() as conn:
        return find_order(conn, tenant, phone, order_id)


def run(tenant, phone, intent, order_id=None, new_address=None, stale=False, now=NOW,
        event_id=None):
    """decide() in its own transaction, checking that it writes exactly one audit row."""
    event_id = event_id or f"t{next(_event_numbers)}"
    before = db.row_counts()["audit"]
    with db.connection() as conn:
        decision = decide(conn, tenant, phone, intent, order_id, new_address, now, stale, event_id)
    assert db.row_counts()["audit"] == before + 1
    row = query("SELECT * FROM audit ORDER BY id DESC LIMIT 1")[0]
    assert (row["actor"], row["what"], row["event_id"]) == ("system", "decision", event_id)
    assert row["outputs"]["outcome"] == decision.outcome
    assert row["policy_version"] == decision.policy_version
    assert decision.outcome in OUTCOMES
    for language in LANGUAGES:
        assert template_reply(decision.outcome, decision.facts, language)
    return decision


def refunds():
    return query("SELECT * FROM actions WHERE kind = 'refund' ORDER BY id")


def test_refund_request_waits_for_approval(database):
    first = run("aurora", "+8801711000001", "refund_request", "ORD-2001", event_id="e01")
    assert first.outcome == "refund_pending_approval"
    assert (first.action["state"], first.action["amount_bdt"]) == ("pending_approval", 6800)
    assert first.action["payload"]["photo_required"] is True
    assert first.action["idempotency_key"] == "aurora:e01:refund"
    assert first.policy_version == 2

    second = run("aurora", "+8801711000001", "refund_request", "ORD-2001")
    assert second.outcome == "refund_already_requested"
    assert [r["state"] for r in refunds()] == ["pending_approval"]


def test_same_event_twice_changes_nothing_more(database):
    for _ in range(2):
        run("bytekart", "+8801766126116", "cancel", "ORD-1005", event_id="again")
        run("bytekart", "+8801766126116", "human", event_id="again")
    assert [a["kind"] for a in query("SELECT kind FROM actions ORDER BY id")] == [
        "cancel", "refund", "handover"
    ]


def test_shipped_order_cannot_be_cancelled_or_redirected(database):
    cancel = run("bytekart", "+8801711000003", "cancel", "ORD-2001")
    assert (cancel.outcome, cancel.facts["reason"]) == ("cancel_not_allowed", "status")
    move = run("bytekart", "+8801711000003", "address_change", "ORD-2001", "House 7, Banani")
    assert move.outcome == "address_not_allowed"
    order = order_row("bytekart", "+8801711000003", "ORD-2001")
    assert (order["status"], order["address"]) == ("shipped", None)
    assert query("SELECT * FROM actions") == []


def test_another_customers_order_is_not_found(database):
    decision = run("bytekart", "+8801711000001", "order_status", "ORD-2001")
    assert decision.outcome == "order_not_found"
    assert decision.order is None
    assert decision.facts == {"order_id": "ORD-2001"}
    missing = run("bytekart", "+8801711000001", "order_status", "ORD-9999")
    assert missing.outcome == decision.outcome


def test_no_order_id(database):
    assert run("aurora", "+8801799999999", "order_status").outcome == "no_orders"

    one = run("greenleaf", "+8801711000001", "order_status")
    assert (one.outcome, one.order["order_id"]) == ("order_status", "ORD-2003")

    phone = "+8801716252221"
    several = run("aurora", phone, "cancel")
    assert several.outcome == "ask_which_order"
    mine = query("SELECT order_id FROM orders WHERE tenant = 'aurora' AND phone = %s", phone)
    assert len(mine) > 1
    assert {o["order_id"] for o in several.facts["orders"]} == {r["order_id"] for r in mine}


def test_stale_message_never_changes_anything(database):
    for intent in ("cancel", "address_change", "refund_request"):
        decision = run("bytekart", "+8801766126116", intent, "ORD-1005", "New road", stale=True)
        assert decision.outcome == "stale_not_acted"
    order = order_row("bytekart", "+8801766126116", "ORD-1005")
    assert (order["status"], order["address"]) == ("placed", None)
    assert query("SELECT * FROM actions") == []


# no placed *card* order of BDT 2,000 or less can be cancelled, so the small one is bKash
@pytest.mark.parametrize("phone, order_id, payment, amount, state", [
    ("+8801766126116", "ORD-1005", "bKash", 1600, "approved_auto"),
    ("+8801778106871", "ORD-1043", "card", 7050, "pending_approval"),
])
def test_cancelling_a_paid_order_creates_a_refund(
        database, phone, order_id, payment, amount, state):
    order = order_row("bytekart", phone, order_id)
    assert (order["status"], order["payment"], order["total_bdt"]) == ("placed", payment, amount)

    decision = run("bytekart", phone, "cancel", order_id)
    assert decision.outcome == "cancelled"
    assert order_row("bytekart", phone, order_id)["status"] == "cancelled"
    assert [(r["state"], r["amount_bdt"]) for r in refunds()] == [(state, amount)]

    assert run("bytekart", phone, "cancel", order_id).outcome == "cancel_not_allowed"
    assert len(refunds()) == 1


def test_cancelling_a_cod_order_creates_no_refund(database):
    decision = run("greenleaf", "+8801711000001", "cancel")
    assert (decision.outcome, decision.facts["refund"]) == ("cancelled", "none")
    assert refunds() == []


def test_address_change(database):
    phone = "+8801766126116"
    assert run("bytekart", phone, "address_change", "ORD-1005").outcome == "ask_address"
    decision = run("bytekart", phone, "address_change", "ORD-1005", "House 7, Banani")
    assert decision.outcome == "address_changed"
    assert order_row("bytekart", phone, "ORD-1005")["address"] == "House 7, Banani"


def test_order_needing_review_is_not_changed(database):
    with db.connection() as conn:
        conn.execute("UPDATE orders SET needs_review = true"
                     " WHERE tenant = 'bytekart' AND order_id = 'ORD-1005'")
    for intent in ("cancel", "address_change"):
        decision = run("bytekart", "+8801766126116", intent, "ORD-1005", "New road")
        assert decision.facts["reason"] == "needs_review"


def test_refund_of_unpaid_cash_on_delivery_order(database):
    decision = run("greenleaf", "+8801711000001", "refund_request", "ORD-2003")
    assert (decision.outcome, decision.action) == ("nothing_paid", None)
    assert refunds() == []
    assert "cancel ORD-2003" in template_reply(decision.outcome, decision.facts, "en")


@pytest.mark.parametrize("status", ["delivered", "unknown"])
def test_cash_on_delivery_refund_that_a_person_must_judge(database, status):
    with db.connection() as conn:
        conn.execute("UPDATE orders SET status = %s"
                     " WHERE tenant = 'greenleaf' AND order_id = 'ORD-2003'", (status,))
    decision = run("greenleaf", "+8801711000001", "refund_request", "ORD-2003")
    assert decision.outcome == "refund_pending_approval"


def test_without_a_policy_in_effect_nothing_is_changed(database):
    before_policy = datetime(2026, 10, 9, tzinfo=DHAKA)
    decision = run("bytekart", "+8801766126116", "cancel", "ORD-1005", now=before_policy)
    assert (decision.outcome, decision.facts["reason"]) == ("cancel_not_allowed", "no_rule")
    assert decision.policy_version is None


def test_one_open_handover_per_customer(database):
    first = run("aurora", "+8801711000001", "human")
    second = run("aurora", "+8801711000001", "human", "ORD-2001")
    other = run("bytekart", "+8801711000001", "human")
    assert first.outcome == "handed_over"
    assert first.action["id"] == second.action["id"] != other.action["id"]


def test_policy_answers(database):
    saree = run("aurora", "+8801711000002", "return_question")
    assert saree.outcome == "answer_from_policy"
    reply = template_reply(saree.outcome, saree.facts, "en")
    assert "10 days" in reply and "Jamdani saree" in reply and "3 days" in reply

    warranty = run("bytekart", "+8801711000003", "policy_question")
    assert "year" not in template_reply(warranty.outcome, warranty.facts, "en")
    assert query("SELECT * FROM actions") == []


def test_language_of_sample_events():
    assert len(EVENTS) == 12
    expected = {"e01": "banglish", "e03": "banglish", "e06": "banglish", "e09": "bn"}
    for event in EVENTS:
        assert detect_language(event["text"]) == expected.get(event["event_id"], "en"), event


@pytest.mark.parametrize("text, language", [
    ("refund 50000 taka for ORD-2001", "en"),
    ("kurti return koto din?", "banglish"),
    ("ORD-2001 er status ki?", "banglish"),
])
def test_banglish_needs_two_words(text, language):
    assert detect_language(text) == language


@pytest.mark.parametrize("text, address", [
    (EVENTS[4]["text"], "House 7, Road 11, Banani"),
    ("change address of ORD-1016 to House 5, Road 2, Dhanmondi", "House 5, Road 2, Dhanmondi"),
    ("address to House 1", "House 1"),
    ("notun thikana House 3, Uttara", "House 3, Uttara"),
    ("address to " + "1" * 300, "1" * 200),
    ("I want to change the address of ORD-1016", None),
    ("thikana change korte chai", None),
    ("I need to change the address of ORD-1016", None),
])
def test_address_from_rules(text, address):
    assert address_from_rules(text) == address


def test_intent_of_sample_events():
    expected = {
        "e01": "refund_request", "e02": "refund_request", "e03": "return_question",
        "e04": "cancel", "e05": "address_change", "e06": "order_status",
        "e07": "refund_request", "e08": "order_status", "e09": "order_status",
        "e10": "policy_question", "e11": "human",
    }
    for event in EVENTS:
        assert rules_intent(event["text"])[0] == expected[event["event_id"]], event
    assert rules_intent(EVENTS[0]["text"])[1] == "ORD-2001"


@pytest.mark.parametrize("text", [
    "actually don't cancel, just change the address to House 7",
    "Don’t cancel, new address: House 7",
])
def test_dont_cancel_with_new_address(text):
    assert rules_intent(text)[0] == "address_change"


@pytest.mark.parametrize("text", [
    "don't cancel my order", "please do not cancel ORD-2001", "order cancel korben na",
    "অর্ডারটি বাতিল করবেন না", "why was my order cancelled?", "can I cancel after shipping?",
])
def test_not_a_cancel_request(text):
    assert rules_intent(text)[0] != "cancel"


@pytest.mark.parametrize("text", ["cancel ORD-2001", "order ta cancel korte chai",
                                  "আমার অর্ডার বাতিল করুন"])
def test_cancel_request(text):
    assert rules_intent(text)[0] == "cancel"


def test_the_words_we_ask_customers_to_reply_with_work():
    assert rules_intent("human")[0] == "human"
    assert rules_intent("মানুষ")[0] == "human"
    assert rules_intent("ঠিকানা: বাড়ি ৭")[0] == "address_change"
