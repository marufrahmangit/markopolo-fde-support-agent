"""Database tests."""
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from app import db, policies

APP_DIR = Path(__file__).resolve().parent.parent / "app"


def test_init_twice_does_not_duplicate(database):
    db.init()
    counts = db.row_counts()
    assert counts["orders"] == 184
    assert counts["policies"] == 4


def test_policy_version_by_date(database):
    assert policies.current_policy("aurora", date(2026, 11, 14))["version"] == 1
    assert policies.current_policy("aurora", date(2026, 12, 21))["version"] == 2
    # versions change at midnight in Dhaka
    midnight = datetime(2026, 11, 15, tzinfo=policies.DHAKA)
    assert policies.current_policy("aurora", midnight - timedelta(seconds=1))["version"] == 1
    assert policies.current_policy("aurora", midnight)["version"] == 2
    assert "## Notice" not in policies.current_policy("aurora", date(2026, 11, 14))["body"]


def test_future_policy_waits_for_its_date(database):
    audit_before = db.row_counts()["audit"]
    start = datetime(2027, 2, 1, tzinfo=policies.DHAKA)
    assert policies.add_policy("aurora", "new rules", start, "human:tester", {}) == 3

    assert policies.current_policy("aurora", date(2027, 1, 31))["version"] == 2
    assert policies.current_policy("aurora", start)["version"] == 3
    assert db.row_counts()["audit"] == audit_before + 1
    with db.connection() as conn:
        row = conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    assert (row["tenant"], row["actor"], row["what"], row["policy_version"]) == (
        "aurora", "human:tester", "policy_added", 3
    )


def test_init_fills_missing_rules_only(database):
    with db.connection() as conn:
        conn.execute("UPDATE policies SET rules = NULL WHERE tenant = 'bytekart'")
        conn.execute("UPDATE policies SET rules = '{}' WHERE tenant = 'greenleaf'")
    db.init()
    later = date(2026, 12, 21)
    assert policies.current_policy("bytekart", later)["rules"]["return_days"] == 7
    assert policies.current_policy("greenleaf", later)["rules"] == {}
    assert db.row_counts()["policies"] == 4


def test_only_one_live_refund_per_order(database):
    insert = (
        "INSERT INTO actions (tenant, order_id, kind, state) VALUES (%s, 'ORD-1001', 'refund', %s)"
    )
    with db.connection() as conn:
        conn.execute(insert, ("aurora", "failed"))  # not live, so it does not block
        conn.execute(insert, ("aurora", "pending"))
        conn.execute(insert, ("bytekart", "pending"))  # same order_id, other tenant
    with pytest.raises(psycopg.errors.UniqueViolation):
        with db.connection() as conn:
            conn.execute(insert, ("aurora", "pending"))


def test_only_one_open_handover_per_customer(database):
    insert = (
        "INSERT INTO actions (tenant, phone, kind, state)"
        " VALUES ('aurora', '+8801711000001', 'handover', %s)"
    )
    with db.connection() as conn:
        conn.execute(insert, ("closed",))
        conn.execute(insert, ("open",))
    with pytest.raises(psycopg.errors.UniqueViolation):
        with db.connection() as conn:
            conn.execute(insert, ("open",))


def test_database_refuses_to_update_audit(database):
    with pytest.raises(psycopg.errors.RaiseException, match="insert-only"):
        with db.connection() as conn:
            conn.execute("UPDATE audit SET actor = 'someone else'")


def test_app_never_changes_audit_rows():
    forbidden = re.compile(
        r"\b(UPDATE|DELETE\s+FROM|TRUNCATE(\s+TABLE)?|DROP\s+TABLE)\s+(ONLY\s+)?(public\.)?audit\b",
        re.IGNORECASE,
    )
    for path in APP_DIR.rglob("*.py"):
        assert not forbidden.search(path.read_text(encoding="utf-8")), path.name
