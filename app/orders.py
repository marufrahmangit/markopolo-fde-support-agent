"""Order cleaning, and later lookup scoped by tenant and customer phone."""
import csv
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

TENANTS = {"aurora", "bytekart", "greenleaf"}
STATUSES = {"placed", "packed", "shipped", "delivered", "cancelled"}
PAYMENTS = {"card", "bKash", "COD"}
DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d %b %Y")  # slash dates are day first


@dataclass
class Order:
    tenant: str
    order_id: str
    phone: str | None
    item: str
    qty: int
    total_bdt: int
    order_date: str | None
    status: str
    payment: str
    raw: dict  # the row exactly as it was in the file
    fixes: list = field(default_factory=list)  # "phone", "date", "sign"
    review_reasons: list = field(default_factory=list)

    @property
    def needs_review(self):
        return bool(self.review_reasons)


@dataclass
class Rejected:
    line: int
    row: dict
    reason: str


@dataclass
class CleanResult:
    rows_read: int
    orders: list
    rejected: list


def normalise_phone(text):
    """Return +8801XXXXXXXXX, or None if the text is not a Bangladeshi mobile number."""
    digits = re.sub(r"\D", "", text)
    if digits.startswith("880"):
        digits = digits[3:]
    elif digits.startswith("0"):
        digits = digits[1:]
    return f"+880{digits}" if re.fullmatch(r"1\d{9}", digits) else None


def parse_date(text):
    """Return an ISO date, or None if the text is not a real date in a known format."""
    for date_format in DATE_FORMATS:
        try:
            return datetime.strptime(text.strip(), date_format).date().isoformat()
        except ValueError:
            pass
    return None


def clean_orders(csv_path):
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    unique, rejected, seen, kept, conflicting = [], [], set(), set(), set()
    for line, row in enumerate(rows, start=2):  # line 1 is the header
        content, key = tuple(row.values()), (row["tenant"], row["order_id"])
        if content in seen:
            rejected.append(Rejected(line, row, "exact duplicate row"))
        elif key in kept:
            rejected.append(Rejected(line, row, "conflicting row, needs a person"))
            conflicting.add(key)
        else:
            kept.add(key)
            unique.append(row)
        seen.add(content)

    prices = _unit_prices(unique)
    orders = [_clean_row(row, prices.get(row["item"])) for row in unique]
    for order in orders:
        if (order.tenant, order.order_id) in conflicting:
            order.review_reasons.append("conflicting rows")
    _flag_possible_duplicates(orders)
    return CleanResult(len(rows), orders, rejected)


def _unit_prices(rows):
    """The most common total/qty of each item, counting positive rows only."""
    seen = defaultdict(Counter)
    for row in rows:
        qty, total = int(row["qty"]), int(row["total_bdt"])
        if qty > 0 and total > 0:
            seen[row["item"]][total / qty] += 1
    return {item: counts.most_common(1)[0][0] for item, counts in seen.items()}


def _clean_row(row, unit_price):
    order = Order(
        tenant=row["tenant"],
        order_id=row["order_id"],
        phone=normalise_phone(row["phone"]),
        item=row["item"],
        qty=int(row["qty"]),
        total_bdt=int(row["total_bdt"]),
        order_date=parse_date(row["order_date"]),
        status=row["status"] or "unknown",
        payment=row["payment"],
        raw=row,
    )

    if order.phone is None:
        order.review_reasons.append("invalid phone")
    elif order.phone != row["phone"]:
        order.fixes.append("phone")

    if order.order_date is None:
        order.review_reasons.append("invalid date")
    elif order.order_date != row["order_date"]:
        order.fixes.append("date")

    expected = None if unit_price is None else order.qty * unit_price
    if order.qty <= 0:
        order.review_reasons.append("invalid quantity")
    elif expected is not None and order.total_bdt == -expected:
        order.total_bdt = -order.total_bdt
        order.fixes.append("sign")
    elif order.total_bdt != expected:
        order.review_reasons.append("total mismatch")

    if not row["status"]:
        order.review_reasons.append("missing status")
    elif order.status not in STATUSES:
        order.status = "unknown"
        order.review_reasons.append("invalid status")

    if order.payment not in PAYMENTS:
        order.review_reasons.append("invalid payment")
    return order


def _flag_possible_duplicates(orders):
    groups = defaultdict(list)
    for order in orders:
        if order.phone and order.order_date:  # unknown values never count as equal
            key = (order.tenant, order.phone, order.item, order.qty, order.order_date)
            groups[key].append(order)
    for group in groups.values():
        for order in group:
            for other in group:
                if other.order_id != order.order_id:
                    order.review_reasons.append(f"possible duplicate of {other.order_id}")


# --- lookups: always by tenant AND the customer's own phone ---

def customer_orders(conn, tenant, phone):
    return conn.execute(
        "SELECT * FROM orders WHERE tenant = %s AND phone = %s ORDER BY order_id",
        (tenant, normalise_phone(phone)),
    ).fetchall()


def find_order(conn, tenant, phone, order_id, for_update=False):
    """The order if it belongs to this customer of this tenant, else None."""
    lock = " FOR UPDATE" if for_update else ""
    return conn.execute(
        "SELECT * FROM orders WHERE tenant = %s AND phone = %s AND order_id = %s" + lock,
        (tenant, normalise_phone(phone), order_id),
    ).fetchone()


# --- report for a non-technical reader ---

def _explain(order, reason):
    if reason == "invalid phone":
        return f'the phone number "{order.raw["phone"]}" is not a valid mobile number'
    if reason == "invalid date":
        return f'the order date "{order.raw["order_date"]}" is not a real date'
    if reason == "invalid quantity":
        return f'the quantity "{order.raw["qty"]}" is not a valid number of items'
    if reason == "total mismatch":
        return f"the total of BDT {order.total_bdt} does not match the usual price of the item"
    if reason == "missing status":
        return "the file does not say what stage the order has reached"
    if reason == "conflicting rows":
        return "the file has different versions of this order, and only the first was kept"
    if reason.startswith("possible duplicate of "):
        other = reason.removeprefix("possible duplicate of ")
        return f"may be the same purchase as {other} (same phone, item, quantity and date)"
    return reason


def build_report(result):
    fixes = Counter(fix for order in result.orders for fix in order.fixes)
    review = [order for order in result.orders if order.needs_review]
    lines = [
        "# Order clean-up report",
        "",
        f"**Summary:** {result.rows_read} rows read, {len(result.orders)} orders kept, "
        f"{len(result.rejected)} rejected, {sum(fixes.values())} fixes made, "
        f"{len(review)} orders need a person to check them.",
        "",
        "## Fixed",
        "",
        f"- Phone numbers written in one standard form: {fixes['phone']}",
        f"- Dates written in one standard form: {fixes['date']}",
        f"- Totals with a wrong minus sign: {fixes['sign']}",
    ]
    for order in result.orders:
        if "sign" in order.fixes:
            lines.append(
                f"  - {order.tenant} {order.order_id}: "
                f"{order.raw['total_bdt']} changed to {order.total_bdt} BDT"
            )
    lines += ["", "## Rejected", ""]
    for bad in result.rejected:
        lines.append(
            f"- {bad.row['tenant']} {bad.row['order_id']} (line {bad.line} of the file): "
            f"{bad.reason}. The first row for this order was kept."
        )
    lines += ["", "## Could not decide", ""]
    for order in review:
        reasons = "; ".join(_explain(order, reason) for reason in order.review_reasons)
        lines.append(f"- {order.tenant} {order.order_id}: {reasons}")
    lines += [
        "",
        "## What happens to the orders we could not decide",
        "",
        "Orders that need checking are still shown to the customer who owns them. "
        "Any request to cancel one, change its address or refund it goes to a person.",
        "",
    ]
    return "\n".join(lines)


def main():
    root = Path(__file__).resolve().parent.parent
    report = build_report(clean_orders(root / "data" / "orders.csv"))
    (root / "docs" / "orders_report.md").write_text(report, encoding="utf-8")
    print(report.splitlines()[2])


if __name__ == "__main__":
    main()
