"""Audit records for every decision. The audit table is insert-only."""
from psycopg.types.json import Jsonb


def record(conn, tenant, actor, what, inputs=None, outputs=None,
           policy_version=None, event_id=None, action_id=None):
    """Insert one audit row on the caller's connection, so it commits with the decision."""
    conn.execute(
        "INSERT INTO audit (tenant, actor, what, inputs, outputs, policy_version, event_id,"
        " action_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (tenant, actor, what, Jsonb(inputs), Jsonb(outputs), policy_version, event_id, action_id),
    )
