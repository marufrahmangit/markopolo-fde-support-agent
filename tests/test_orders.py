from collections import Counter
from pathlib import Path

import pytest

from app.orders import clean_orders

CSV = Path(__file__).resolve().parent.parent / "data" / "orders.csv"


@pytest.fixture(scope="module")
def result():
    return clean_orders(CSV)


def with_fix(result, fix):
    return [o for o in result.orders if fix in o.fixes]


def with_reason(result, reason):
    return [o for o in result.orders if reason in o.review_reasons]


def test_rows_in_orders_out(result):
    assert result.rows_read == 185
    assert len(result.orders) == 184
    assert [(r.row["tenant"], r.row["order_id"], r.reason) for r in result.rejected] == [
        ("aurora", "ORD-1010", "exact duplicate row")
    ]


def test_phones(result):
    assert len(with_fix(result, "phone")) == 134
    assert len(with_reason(result, "invalid phone")) == 0


def test_dates(result):
    assert len(with_fix(result, "date")) == 107
    invalid = with_reason(result, "invalid date")
    assert [(o.tenant, o.order_id, o.raw["order_date"], o.order_date) for o in invalid] == [
        ("bytekart", "ORD-1010", "31/11/2026", None)
    ]


def test_sign_fix(result):
    fixed = with_fix(result, "sign")
    assert [(o.tenant, o.order_id, o.raw["total_bdt"], o.total_bdt) for o in fixed] == [
        ("aurora", "ORD-1005", "-13600", 13600)
    ]


def test_missing_status(result):
    missing = with_reason(result, "missing status")
    assert len(missing) == 26
    assert all(o.status == "unknown" for o in missing)


def test_possible_duplicates(result):
    found = {
        (o.tenant, o.order_id, reason.removeprefix("possible duplicate of "))
        for o in result.orders
        for reason in o.review_reasons
        if reason.startswith("possible duplicate of ")
    }
    pairs = [
        ("aurora", "ORD-1005", "ORD-1044"),
        ("bytekart", "ORD-1014", "ORD-1015"),
        ("bytekart", "ORD-1050", "ORD-1056"),
    ]
    assert found == {(t, a, b) for t, a, b in pairs} | {(t, b, a) for t, a, b in pairs}


def test_needs_review_total(result):
    assert sum(o.needs_review for o in result.orders) == 31


def test_same_order_id_in_two_tenants(result):
    keys = Counter((o.tenant, o.order_id) for o in result.orders)
    assert keys["aurora", "ORD-2001"] == 1
    assert keys["bytekart", "ORD-2001"] == 1
    by_key = {(o.tenant, o.order_id): o for o in result.orders}
    aurora, bytekart = by_key["aurora", "ORD-2001"], by_key["bytekart", "ORD-2001"]
    assert aurora.phone != bytekart.phone
    assert aurora.item != bytekart.item
