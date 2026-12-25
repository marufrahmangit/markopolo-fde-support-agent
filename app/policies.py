"""Versioned policy of each tenant, stored in the database."""
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app import audit, db

DHAKA = ZoneInfo("Asia/Dhaka")
POLICY_DIR = Path(__file__).resolve().parent.parent / "data" / "policies"


def current_policy(tenant, at):
    """The highest version in effect at `at`, or None. A date means its Dhaka midnight."""
    if not isinstance(at, datetime):
        at = datetime(at.year, at.month, at.day, tzinfo=DHAKA)
    with db.connection() as conn:
        return conn.execute(
            "SELECT tenant, version, effective_from, body FROM policies"
            " WHERE tenant = %s AND effective_from <= %s ORDER BY version DESC LIMIT 1",
            (tenant, at),
        ).fetchone()


def add_policy(tenant, body, effective_from, created_by):
    """Create the tenant's next policy version and return its number."""
    with db.connection() as conn:
        return _add(conn, tenant, body, effective_from, created_by)


def _add(conn, tenant, body, effective_from, created_by):
    if effective_from.tzinfo is None:
        raise ValueError("effective_from needs a time zone")
    # one writer per tenant at a time, so two calls cannot take the same version number
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (tenant,))
    version = conn.execute(
        "SELECT coalesce(max(version), 0) + 1 AS v FROM policies WHERE tenant = %s", (tenant,)
    ).fetchone()["v"]
    conn.execute(
        "INSERT INTO policies (tenant, version, effective_from, body, created_by)"
        " VALUES (%s, %s, %s, %s, %s)",
        (tenant, version, effective_from, body, created_by),
    )
    audit.record(
        conn, tenant, created_by, "policy_added",
        inputs={"effective_from": effective_from.isoformat(), "body": body},
        outputs={"version": version},
        policy_version=version,
    )
    return version


def seed_policies():
    """Load data/policies once. A tenant that already has a version is left alone."""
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
                continue
            for body, day in versions:
                start = datetime(day.year, day.month, day.day, tzinfo=DHAKA)
                _add(conn, tenant, body, start, "system")
