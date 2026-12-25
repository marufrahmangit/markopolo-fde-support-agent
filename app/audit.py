"""Audit records for every decision. The audit table is insert-only."""
from psycopg.types.json import Jsonb

from app import db


def record(conn, tenant, actor, what, inputs=None, outputs=None,
           policy_version=None, event_id=None, action_id=None):
    """Insert one audit row on the caller's connection, so it commits with the decision."""
    conn.execute(
        "INSERT INTO audit (tenant, actor, what, inputs, outputs, policy_version, event_id,"
        " action_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (tenant, actor, what, Jsonb(inputs), Jsonb(outputs), policy_version, event_id, action_id),
    )


def event_trail(tenant, event_id):
    """An event, its stored response, its audit rows and its model calls, or None."""
    with db.connection() as conn:
        event = conn.execute(
            "SELECT * FROM events WHERE tenant = %s AND event_id = %s", (tenant, event_id)
        ).fetchone()
        if event is None:
            return None
        rows = conn.execute(
            "SELECT * FROM audit WHERE tenant = %s AND event_id = %s ORDER BY at, id",
            (tenant, event_id),
        ).fetchall()
        calls = conn.execute(
            "SELECT at, provider, model, purpose, ok, error, latency_ms, input_tokens,"
            " output_tokens, cost_usd FROM llm_calls WHERE tenant = %s AND event_id = %s"
            " ORDER BY at, id", (tenant, event_id),
        ).fetchall()
    response = event.pop("reply")
    return {"event": event, "response": response, "audit": rows, "llm_calls": calls}


def action_trail(action_id):
    """An action and its audit rows, or None."""
    with db.connection() as conn:
        action = conn.execute("SELECT * FROM actions WHERE id = %s", (action_id,)).fetchone()
        if action is None:
            return None
        # with the decision that made it: one decision can make two actions but names only one
        rows = conn.execute(
            "SELECT * FROM audit WHERE action_id = %s"
            " OR (tenant = %s AND event_id = %s AND what = 'decision') ORDER BY at, id",
            (action_id, action["tenant"], action["event_id"]),
        ).fetchall()
    return {"action": action, "audit": rows}
