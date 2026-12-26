"""Postgres connection pool, schema and initial data load."""
import atexit
import os
import sys
import threading
from pathlib import Path

from dotenv import load_dotenv
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.orders import clean_orders

load_dotenv()
ORDERS_CSV = Path(__file__).resolve().parent.parent / "data" / "orders.csv"

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    tenant text NOT NULL,
    order_id text NOT NULL,
    phone text,
    item text NOT NULL,
    qty int NOT NULL,
    total_bdt int NOT NULL,
    order_date date,
    status text NOT NULL,
    payment text NOT NULL,
    address text,
    needs_review boolean NOT NULL,
    review_reasons text[] NOT NULL,
    fixes text[] NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, order_id)
);
CREATE INDEX IF NOT EXISTS orders_tenant_phone ON orders (tenant, phone);

CREATE TABLE IF NOT EXISTS policies (
    tenant text NOT NULL,
    version int NOT NULL,
    effective_from timestamptz NOT NULL,
    body text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    created_by text NOT NULL,
    PRIMARY KEY (tenant, version)
);
-- what code may do under this version; a missing or empty entry means a person decides
ALTER TABLE policies ADD COLUMN IF NOT EXISTS rules jsonb;

CREATE TABLE IF NOT EXISTS events (
    tenant text NOT NULL,
    event_id text NOT NULL,
    from_phone text NOT NULL,
    seq int NOT NULL,
    sent_at timestamptz NOT NULL,
    text text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    state text NOT NULL DEFAULT 'received'
        CHECK (state IN ('received', 'processing', 'done', 'superseded')),
    reply jsonb,
    PRIMARY KEY (tenant, event_id)
);
ALTER TABLE events ADD COLUMN IF NOT EXISTS decided_at timestamptz;
-- a voice note: the hash of its audio and what was heard. The audio itself is never stored.
ALTER TABLE events ADD COLUMN IF NOT EXISTS audio_sha256 text;
ALTER TABLE events ADD COLUMN IF NOT EXISTS transcript text;
-- the hash of a photo sent with the message. The photo is stored only with a refund, in photos.
ALTER TABLE events ADD COLUMN IF NOT EXISTS image_sha256 text;
CREATE INDEX IF NOT EXISTS events_conversation ON events (tenant, from_phone, seq);
CREATE INDEX IF NOT EXISTS events_processing ON events (decided_at) WHERE state = 'processing';

CREATE TABLE IF NOT EXISTS conversations (
    tenant text NOT NULL,
    phone text NOT NULL,
    last_seq_done int NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant, phone)
);

CREATE TABLE IF NOT EXISTS actions (
    id bigserial PRIMARY KEY,
    tenant text NOT NULL,
    order_id text,
    phone text,
    event_id text,
    kind text NOT NULL
        CHECK (kind IN ('lookup', 'cancel', 'address_change', 'refund', 'handover')),
    state text NOT NULL,
    amount_bdt int,
    payload jsonb,
    idempotency_key text UNIQUE,
    policy_version int,
    provider_refund_id text,
    attempts int NOT NULL DEFAULT 0,
    last_error text,
    approved_by text,  -- who decided, also when they rejected it
    approved_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (kind <> 'refund' OR order_id IS NOT NULL)
);
-- the earliest time the refund worker may take the action
ALTER TABLE actions ADD COLUMN IF NOT EXISTS next_attempt_at timestamptz NOT NULL DEFAULT now();
CREATE UNIQUE INDEX IF NOT EXISTS one_live_refund_per_order ON actions (tenant, order_id)
    WHERE kind = 'refund' AND state NOT IN ('failed', 'rejected');
CREATE UNIQUE INDEX IF NOT EXISTS one_open_handover_per_customer ON actions (tenant, phone)
    WHERE kind = 'handover' AND state = 'open';

-- the damage photo of a refund claim: one per refund, the last one sent wins
CREATE TABLE IF NOT EXISTS photos (
    action_id bigint PRIMARY KEY REFERENCES actions (id),
    tenant text NOT NULL,
    mime text NOT NULL,
    bytes bytea NOT NULL,
    sha256 text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id bigserial PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT now(),
    tenant text,
    event_id text,
    provider text NOT NULL,
    model text NOT NULL,
    purpose text NOT NULL,
    ok boolean NOT NULL,
    error text,
    latency_ms int NOT NULL,
    input_tokens int NOT NULL DEFAULT 0,
    output_tokens int NOT NULL DEFAULT 0,
    cost_usd numeric(12, 8) NOT NULL DEFAULT 0
);
-- once: earlier versions of this check did not allow 'transcribe' or 'vision'
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'llm_calls_purposes'
                   AND conrelid = 'llm_calls'::regclass
                   AND pg_get_constraintdef(oid) LIKE '%vision%') THEN
        ALTER TABLE llm_calls DROP CONSTRAINT IF EXISTS llm_calls_purpose_check;
        ALTER TABLE llm_calls DROP CONSTRAINT IF EXISTS llm_calls_purposes;
        ALTER TABLE llm_calls ADD CONSTRAINT llm_calls_purposes
            CHECK (purpose IN ('extract', 'reply', 'transcribe', 'vision'));
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS alerts (
    id bigserial PRIMARY KEY,
    tenant text NOT NULL,
    kind text NOT NULL,
    message text NOT NULL,
    opened_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_alert_per_kind ON alerts (tenant, kind)
    WHERE resolved_at IS NULL;

-- insert-only
CREATE TABLE IF NOT EXISTS audit (
    id bigserial PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT now(),
    tenant text NOT NULL,
    actor text NOT NULL,
    what text NOT NULL,
    inputs jsonb,
    outputs jsonb,
    policy_version int,
    event_id text,
    action_id bigint
);

CREATE OR REPLACE FUNCTION refuse_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit is insert-only';
END
$$;
CREATE OR REPLACE TRIGGER audit_insert_only BEFORE UPDATE OR DELETE ON audit
    FOR EACH STATEMENT EXECUTE FUNCTION refuse_audit_change();
"""

# existing orders are left alone: the database holds their live state
INSERT_ORDER = """
INSERT INTO orders (tenant, order_id, phone, item, qty, total_bdt, order_date, status,
                    payment, needs_review, review_reasons, fixes)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (tenant, order_id) DO NOTHING
"""

_pools = {}
_pools_lock = threading.Lock()


def connection(timeout=None):
    """A pooled connection to DATABASE_URL; commits on success, rolls back on error."""
    url = os.environ["DATABASE_URL"]
    with _pools_lock:
        if url not in _pools:
            size = int(os.getenv("DB_POOL_MAX") or 20)
            _pools[url] = ConnectionPool(url, min_size=min(4, size), max_size=size,
                                         kwargs={"row_factory": dict_row}, open=True)
            atexit.register(_pools[url].close)
    return _pools[url].connection(timeout=timeout)


def create_schema():
    with connection() as conn:
        conn.execute(SCHEMA)


def load_orders(csv_path=ORDERS_CSV):
    rows = [
        (o.tenant, o.order_id, o.phone, o.item, o.qty, o.total_bdt, o.order_date, o.status,
         o.payment, o.needs_review, o.review_reasons, o.fixes)
        for o in clean_orders(csv_path).orders
    ]
    with connection() as conn:
        conn.cursor().executemany(INSERT_ORDER, rows)


def init():
    from app.policies import seed_policies  # imported here: policies imports this module

    create_schema()
    load_orders()
    seed_policies()


def row_counts():
    tables = ("orders", "policies", "events", "conversations", "actions", "llm_calls", "audit")
    with connection() as conn:
        return {t: conn.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] for t in tables}


if __name__ == "__main__":
    if sys.argv[1:] != ["init"]:
        sys.exit("usage: python -m app.db init")
    init()
    for table, count in row_counts().items():
        print(f"{table}: {count}")
