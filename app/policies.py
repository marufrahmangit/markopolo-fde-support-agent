"""Versioned policy of each tenant, stored in the database."""
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app import audit, db

DHAKA = ZoneInfo("Asia/Dhaka")
POLICY_DIR = Path(__file__).resolve().parent.parent / "data" / "policies"

_AURORA_V1 = {
    "cancel_statuses": [], "address_statuses": [], "returns": True, "return_days": 7,
    "damaged_refund": True, "photo_required": True,
}
SEED_RULES = {
    ("aurora", 1): _AURORA_V1,
    ("aurora", 2): _AURORA_V1 | {
        "return_days": 10, "sale_return_days": 3,
        "sale_items": [{"item": "Jamdani saree", "months": [12]}],
    },
    ("bytekart", 1): {
        "cancel_statuses": ["placed", "packed"], "address_statuses": ["placed", "packed"],
        "returns": True, "return_days": 7, "sealed_only": True, "no_warranty_duration": True,
    },
    ("greenleaf", 1): {
        "cancel_statuses": ["placed", "packed", "shipped"], "cancel_payments": ["COD"],
        "address_statuses": [], "returns": False, "damaged_refund": True,
        "damaged_report_hours": 24, "delivery_days": {"dhaka": "2-3", "outside": "4-6"},
    },
}


Text = Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")]  # Postgres cannot hold NUL
Days = Annotated[int, Field(ge=0)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _SaleItem(_Strict):
    item: Text
    months: list[Annotated[int, Field(ge=1, le=12)]]


class _DeliveryDays(_Strict):
    dhaka: Text
    outside: Text


class Rules(_Strict):
    """Every rule the code reads. Each may be left out, but none may be null."""
    cancel_statuses: list[Text] = None
    cancel_payments: list[Text] = None
    address_statuses: list[Text] = None
    returns: bool = None
    return_days: Days = None
    sale_return_days: Days = None
    sale_items: list[_SaleItem] = None
    sealed_only: bool = None
    damaged_refund: bool = None
    damaged_report_hours: Days = None
    photo_required: bool = None
    delivery_days: _DeliveryDays = None
    no_warranty_duration: bool = None


def check_rules(rules):
    """Raise ValueError for a key the code does not read or a value it cannot use."""
    try:
        Rules.model_validate(rules)
    except ValidationError as error:
        problems = (f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())
        raise ValueError("rules: " + "; ".join(problems)) from None


def list_versions(tenant):
    """Every version of the tenant's policy, marking the one in effect now."""
    with db.connection() as conn:
        current = current_policy(tenant, datetime.now(DHAKA), conn)
        versions = conn.execute(
            "SELECT version, effective_from, created_at, created_by, body, rules FROM policies"
            " WHERE tenant = %s ORDER BY version", (tenant,),
        ).fetchall()
    number = current["version"] if current else None
    return {"tenant": tenant, "current_version": number,
            "versions": [v | {"current": v["version"] == number} for v in versions]}


def current_policy(tenant, at, conn=None):
    """The highest version in effect at `at`, or None. A date means its Dhaka midnight."""
    if not isinstance(at, datetime):
        at = datetime(at.year, at.month, at.day, tzinfo=DHAKA)
    with nullcontext(conn) if conn else db.connection() as c:
        return c.execute(
            "SELECT tenant, version, effective_from, body, rules FROM policies"
            " WHERE tenant = %s AND effective_from <= %s ORDER BY version DESC LIMIT 1",
            (tenant, at),
        ).fetchone()


def add_policy(tenant, body, effective_from, created_by, rules):
    """Create the tenant's next policy version and return its number."""
    with db.connection() as conn:
        return _add(conn, tenant, body, effective_from, created_by, rules)


def _add(conn, tenant, body, effective_from, created_by, rules):
    if effective_from.tzinfo is None:
        raise ValueError("effective_from needs a time zone")
    # one writer per tenant at a time, so two calls cannot take the same version number
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (tenant,))
    version = conn.execute(
        "SELECT coalesce(max(version), 0) + 1 AS v FROM policies WHERE tenant = %s", (tenant,)
    ).fetchone()["v"]
    conn.execute(
        "INSERT INTO policies (tenant, version, effective_from, body, created_by, rules)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (tenant, version, effective_from, body, created_by, Jsonb(rules)),
    )
    audit.record(
        conn, tenant, created_by, "policy_added",
        inputs={"effective_from": effective_from.isoformat(), "body": body, "rules": rules},
        outputs={"version": version},
        policy_version=version,
    )
    return version


def seed_policies():
    """Load data/policies once. Later runs only fill in rules that seeded versions lack."""
    text = {p.stem: p.read_text(encoding="utf-8") for p in POLICY_DIR.glob("*.md")}
    seeds = {
        "aurora": [
            (text["aurora"].split("## Notice")[0].rstrip() + "\n", date(2026, 3, 1)),
            (text["aurora"], date(2026, 11, 15)),
        ],
        "bytekart": [(text["bytekart"], date(2026, 10, 10))],
        "greenleaf": [(text["greenleaf"], date(2026, 9, 1))],
    }
    with db.connection() as conn:
        for tenant, versions in seeds.items():
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (tenant,))
            if conn.execute("SELECT 1 FROM policies WHERE tenant = %s", (tenant,)).fetchone():
                for version, (body, _) in enumerate(versions, start=1):
                    _add_missing_rules(conn, tenant, version, body)
                continue
            for version, (body, day) in enumerate(versions, start=1):
                start = datetime(day.year, day.month, day.day, tzinfo=DHAKA)
                _add(conn, tenant, body, start, "system", SEED_RULES[tenant, version])


def _add_missing_rules(conn, tenant, version, body):
    rules = SEED_RULES[tenant, version]
    updated = conn.execute(
        "UPDATE policies SET rules = %s"
        " WHERE tenant = %s AND version = %s AND body = %s AND rules IS NULL",
        (Jsonb(rules), tenant, version, body),
    ).rowcount
    if updated:
        audit.record(conn, tenant, "system", "policy_rules_added",
                     inputs={"rules": rules}, policy_version=version)
