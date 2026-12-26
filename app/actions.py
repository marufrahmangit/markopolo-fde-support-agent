"""Code that decides which action to take for an event."""
import hashlib
from dataclasses import dataclass, field, replace

from psycopg.types.json import Jsonb

from app import audit, db
from app.orders import customer_orders, find_order, normalise_phone
from app.policies import DHAKA, current_policy

AUTO_REFUND_LIMIT_BDT = 2000
PAID_ONLINE = {"card", "bKash"}
CHANGES = {"cancel", "address_change", "refund_request"}
ON_THE_WAY = {"placed", "packed", "shipped"}
NEEDS_ORDER = CHANGES | {"order_status"}
# a voice note may be misheard, so these have to be typed; a refund request goes to a person anyway
TYPE_TO_CONFIRM = {"cancel", "address_change"}
UNHEARD = "voice_not_understood"  # the intent and the outcome of a voice note we could not make out
# "open" is a handover no person has closed
UNFINISHED = ("pending_approval", "approved", "approved_auto", "sending", "retry_wait",
              "unknown", "stuck", "open")
OUTCOMES = (
    "order_status", "order_not_found", "ask_which_order", "no_orders", "cancelled",
    "cancel_not_allowed", "address_changed", "ask_address", "address_not_allowed",
    "refund_pending_approval", "refund_already_requested", "nothing_paid", "handed_over",
    "stale_not_acted", "answer_from_policy", "voice_confirm_needed", UNHEARD,
    "photo_received", "photo_not_used",
)


@dataclass
class Decision:
    outcome: str
    action: dict | None = None  # the action row created or reused
    order: dict | None = None
    policy_version: int | None = None
    facts: dict = field(default_factory=dict)  # JSON-safe, for the reply
    photo_for: int | None = None  # the refund the message's photo was attached to


@dataclass
class _Request:
    conn: object
    tenant: str
    phone: str | None
    event_id: str
    version: int | None
    rules: dict
    voice: bool
    image: tuple | None  # (bytes, mime type) of a photo sent with the message


def decide(conn, tenant, phone, intent, order_id, new_address, now, stale, event_id, voice=False,
           image=None):
    """Act on one event. `now` is the event's sent_at, `voice` says it was a voice note.

    The caller commits, so the change, its actions and the audit row land together.
    """
    policy = current_policy(tenant, now, conn)
    request = _Request(
        conn, tenant, normalise_phone(phone), event_id,
        policy["version"] if policy else None,
        (policy and policy["rules"]) or {}, voice, image,
    )
    decision = _decide(request, intent, order_id, new_address, now, stale)
    decision.policy_version = request.version

    action = decision.action or {}
    audit.record(
        conn, tenant, "system", "decision",
        inputs={
            "phone": phone, "intent": intent, "order_id": order_id,
            "new_address": new_address, "now": now.isoformat(), "stale": stale, "voice": voice,
            "photo": image is not None,
        },
        outputs={
            "outcome": decision.outcome, "facts": decision.facts,
            "action_kind": action.get("kind"), "action_state": action.get("state"),
            "photo_attached_to": decision.photo_for,
        },
        policy_version=request.version, event_id=event_id, action_id=action.get("id"),
    )
    return decision


def _decide(request, intent, order_id, new_address, now, stale):
    if intent == UNHEARD:
        return Decision(UNHEARD)
    if stale and (intent in CHANGES or (request.image and intent != "human")):
        return Decision("stale_not_acted")
    if request.image:
        return _photo_message(request, intent, order_id, now, stale)
    if intent == "human":
        return _handover(request, order_id)
    if intent not in NEEDS_ORDER:
        return _answer_from_policy(request, intent, now)

    if not order_id:
        orders = customer_orders(request.conn, request.tenant, request.phone)
        if not orders:
            return Decision("no_orders")
        if len(orders) > 1:
            return Decision("ask_which_order", facts={"orders": [_facts(o) for o in orders]})
        order_id = orders[0]["order_id"]

    order = find_order(
        request.conn, request.tenant, request.phone, order_id, for_update=intent in CHANGES
    )
    if order is None:
        # the same answer whether or not the order exists for someone else
        return Decision("order_not_found", facts={"order_id": order_id})

    if request.voice and intent in TYPE_TO_CONFIRM:
        return Decision("voice_confirm_needed", order=order,
                        facts=_facts(order) | {"action": intent})
    if intent == "cancel":
        return _cancel(request, order)
    if intent == "address_change":
        return _change_address(request, order, new_address)
    if intent == "refund_request":
        return _request_refund(request, order)
    facts = _facts(order)
    if order["status"] in ON_THE_WAY and request.rules.get("delivery_days"):
        facts["delivery_days"] = request.rules["delivery_days"]
    return Decision("order_status", order=order, facts=facts)


def _photo_message(request, intent, order_id, now, stale):
    """A photo can join a refund claim. Nothing else is done from a message that carries one."""
    waiting = [] if stale else _waiting_refunds(request, order_id)

    if intent == "human":  # asking for a person is never dropped
        decision = _handover(request, order_id)
        if len(waiting) == 1:
            _attach(request, decision, waiting[0])
            decision.facts = {"photo_received": True}
        return decision

    if len(waiting) == 1:
        refund = waiting[0]
        order = find_order(request.conn, request.tenant, request.phone, refund["order_id"])
        ignored = intent in TYPE_TO_CONFIRM  # say that the cancel or new address was not done
        decision = Decision("photo_received", refund, order,
                            facts=_facts(order) | {"other_ignored": ignored})
    elif waiting:  # several claims are waiting and the message does not say which
        orders = [find_order(request.conn, request.tenant, request.phone, r["order_id"])
                  for r in waiting]
        return Decision("ask_which_order", facts={"orders": [_facts(o) for o in orders]})
    elif intent == "refund_request":
        decision = _decide(replace(request, image=None), intent, order_id, None, now, stale)
        if decision.outcome != "refund_pending_approval":
            return decision  # no refund came of it, so the photo is not kept
        refund = decision.action
        decision.outcome = "photo_received"
    elif order_id and not find_order(request.conn, request.tenant, request.phone, order_id):
        return Decision("order_not_found", facts={"order_id": order_id})
    else:
        return Decision("photo_not_used")

    _attach(request, decision, refund)
    return decision


def _waiting_refunds(request, order_id):
    """This customer's refunds that a person has not decided, locked until the photo is stored.

    Only the given order's, if the message names one.
    """
    return request.conn.execute(
        "SELECT a.* FROM actions a JOIN orders o"
        " ON o.tenant = a.tenant AND o.order_id = a.order_id AND o.phone = a.phone"
        " WHERE a.tenant = %s AND a.phone = %s AND a.kind = 'refund'"
        " AND a.state = 'pending_approval' AND (%s::text IS NULL OR a.order_id = %s)"
        " ORDER BY a.id FOR UPDATE OF a",
        (request.tenant, request.phone, order_id, order_id),
    ).fetchall()


def _attach(request, decision, refund):
    """Keep the photo with the refund, replacing an earlier one and what was said about it.

    The refund's state is not touched.
    """
    data, mime = request.image
    request.conn.execute(
        "INSERT INTO photos (action_id, tenant, mime, bytes, sha256) VALUES (%s, %s, %s, %s, %s)"
        " ON CONFLICT (action_id) DO UPDATE SET mime = excluded.mime, bytes = excluded.bytes,"
        " sha256 = excluded.sha256, created_at = now()",
        (refund["id"], request.tenant, mime, data, hashlib.sha256(data).hexdigest()),
    )
    request.conn.execute(
        "UPDATE actions SET payload = payload - 'photo_check' WHERE id = %s AND tenant = %s",
        (refund["id"], request.tenant),
    )
    decision.photo_for = refund["id"]


def _facts(order):
    keys = ("order_id", "item", "qty", "total_bdt", "status", "payment")
    day = order["order_date"]
    return {k: order[k] for k in keys} | {"order_date": day.isoformat() if day else None}


def _blocker(order, rules, statuses_rule):
    """Why code may not change this order, or None if it may."""
    if not rules.get(statuses_rule):
        return "no_rule"
    if order["needs_review"]:
        return "needs_review"
    if order["status"] not in rules[statuses_rule]:
        return "status"
    return None


def _cancel(request, order):
    reason = _blocker(order, request.rules, "cancel_statuses")
    allowed_payments = request.rules.get("cancel_payments")
    if not reason and allowed_payments is not None and order["payment"] not in allowed_payments:
        reason = "payment"
    if reason:
        return Decision("cancel_not_allowed", order=order, facts=_facts(order) | {"reason": reason})

    request.conn.execute(
        "UPDATE orders SET status = 'cancelled', updated_at = now()"
        " WHERE tenant = %s AND order_id = %s AND phone = %s",
        (request.tenant, order["order_id"], request.phone),
    )
    order = order | {"status": "cancelled"}
    action = _create_action(request, "cancel", "done", order["order_id"])

    refund = "none"  # cash on delivery: nothing was paid
    if order["payment"] in PAID_ONLINE:
        if _live_refund(request, order["order_id"]):
            refund = "already_requested"
        else:
            small = order["total_bdt"] <= AUTO_REFUND_LIMIT_BDT
            refund = "approved_auto" if small else "pending_approval"
            action = _create_action(
                request, "refund", refund, order["order_id"],
                amount=order["total_bdt"], payload={"reason": "cancelled_order"},
            )
    return Decision("cancelled", action, order, facts=_facts(order) | {"refund": refund})


def _change_address(request, order, new_address):
    reason = _blocker(order, request.rules, "address_statuses")
    if reason:
        return Decision("address_not_allowed", order=order,
                        facts=_facts(order) | {"reason": reason})
    new_address = (new_address or "").strip()
    if not new_address:
        return Decision("ask_address", order=order, facts=_facts(order))

    request.conn.execute(
        "UPDATE orders SET address = %s, updated_at = now()"
        " WHERE tenant = %s AND order_id = %s AND phone = %s",
        (new_address, request.tenant, order["order_id"], request.phone),
    )
    action = _create_action(
        request, "address_change", "done", order["order_id"],
        payload={"old": order["address"], "new": new_address},
    )
    return Decision("address_changed", action, order | {"address": new_address},
                    facts=_facts(order) | {"address": new_address})


def _request_refund(request, order):
    # cash on delivery is paid at the door; an unknown status is left for a person to judge
    if order["payment"] == "COD" and order["status"] not in ("delivered", "unknown"):
        return Decision("nothing_paid", order=order, facts=_facts(order))
    photo = bool(request.rules.get("photo_required"))
    existing = _live_refund(request, order["order_id"])
    action = None
    if not existing:
        action = _create_action(
            request, "refund", "pending_approval", order["order_id"],
            amount=order["total_bdt"],
            payload={"reason": "customer_request", "photo_required": photo},
        )
    if action is None:
        return Decision("refund_already_requested", existing, order, facts=_facts(order))
    return Decision("refund_pending_approval", action, order,
                    facts=_facts(order) | {"photo_required": photo})


def _handover(request, order_id):
    order = None
    if order_id:
        order = find_order(request.conn, request.tenant, request.phone, order_id)
    action = _create_action(request, "handover", "open", order["order_id"] if order else None)
    if action is None:
        action = request.conn.execute(
            "SELECT * FROM actions WHERE tenant = %s AND phone = %s"
            " AND kind = 'handover' AND state = 'open'",
            (request.tenant, request.phone),
        ).fetchone()
    return Decision("handed_over", action, order)


def _answer_from_policy(request, intent, now):
    rules = request.rules
    keys = ("returns", "return_days", "sealed_only", "sale_return_days", "damaged_refund",
            "damaged_report_hours")
    month = now.astimezone(DHAKA).month
    facts = {k: rules.get(k) for k in keys} | {
        "intent": intent,
        "sale_items_now": [s["item"] for s in rules.get("sale_items", []) if month in s["months"]],
    }
    return Decision("answer_from_policy", facts=facts)


def _live_refund(request, order_id):
    """Call only after the order was found for this customer."""
    return request.conn.execute(
        "SELECT * FROM actions WHERE tenant = %s AND order_id = %s AND kind = 'refund'"
        " AND state NOT IN ('failed', 'rejected')",
        (request.tenant, order_id),
    ).fetchone()


def _create_action(request, kind, state, order_id, amount=None, payload=None):
    """Insert the action, or return None if a unique rule says it already exists."""
    return request.conn.execute(
        "INSERT INTO actions (tenant, order_id, phone, event_id, kind, state, amount_bdt,"
        " payload, idempotency_key, policy_version)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT DO NOTHING RETURNING *",
        (request.tenant, order_id, request.phone, request.event_id, kind, state, amount,
         Jsonb(payload), f"{request.tenant}:{request.event_id}:{kind}", request.version),
    ).fetchone()


def open_actions(tenant=None, state=None):
    """Actions that are not finished, oldest first."""
    with db.connection() as conn:
        return conn.execute(
            "SELECT id, tenant, order_id, phone, event_id, kind, state, amount_bdt, attempts,"
            " last_error, created_at, updated_at,"
            " extract(epoch FROM now() - created_at)::int AS age_s FROM actions"
            " WHERE state = ANY(%s) AND (%s::text IS NULL OR tenant = %s)"
            " ORDER BY created_at, id",
            ([state] if state else list(UNFINISHED), tenant, tenant),
        ).fetchall()
