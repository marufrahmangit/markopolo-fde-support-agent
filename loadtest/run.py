"""Load test: 50 messages at once, then two approvers per refund, then the refunds must settle.

    python loadtest/run.py --base-url http://127.0.0.1:8000

The app, the mock payment provider and the database must be running and fresh (no events yet).
DATABASE_URL, PAYMENTS_URL, APPROVER_TOKEN and ADMIN_TOKEN must be the app's own (.env is read).
Writes docs/loadtest_report.md, one section per LLM_MODE. Exits 1 if any check fails.
"""
import argparse
import asyncio
import math
import os
import random
import re
import sys
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import httpx
import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.orders import clean_orders  # noqa: E402

REPORT = ROOT / "docs" / "loadtest_report.md"
DUE = ["approved", "approved_auto", "sending", "retry_wait", "unknown"]
SETTLE_S = 300
RETRY = "503 Retry-After"  # allowed only for the copy of a message still being processed
BIG_BDT = 2000
TEXT = {
    "status": "Where is my order {}?",
    "cancel": "Please cancel order {}",
    "address": "Please change the address of {}. New address: House 12, Road 5, Dhanmondi, Dhaka",
    "refund": "I want a refund for order {}",
}
INTRO = """# Load test report

Written by `loadtest/run.py`. Each run starts from a fresh database and a freshly started mock
payment provider, sends 50 webhook messages at the same moment (real orders from data/orders.csv),
has two approvers approve every waiting refund at the same moment, and waits for the refunds to
settle. There is one section for each LLM_MODE.
"""


def query(sql, *params):
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def provider_records():
    return httpx.get(f"{os.environ['PAYMENTS_URL']}/refunds", timeout=30).json()["refunds"]


# --- the workload ---

def build_workload(run_id):
    """(the seq 2 messages that go first, the other 47, what kind each event_id is)."""
    orders = [o for o in clean_orders(ROOT / "data" / "orders.csv").orders
              if o.phone and not o.needs_review]
    used = set()  # one order per customer

    def take(count, want):
        found = []
        for order in orders:
            customer = (order.tenant, order.phone)
            if len(found) < count and customer not in used and want(order):
                used.add(customer)
                found.append(order)
        if len(found) < count:
            sys.exit("data/orders.csv does not have enough orders for this workload")
        return found

    def open_bytekart(o):
        return o.tenant == "bytekart" and o.status in ("placed", "packed")

    def prepaid(o):
        return open_bytekart(o) and o.payment != "COD"

    def refundable(o):
        return o.payment != "COD" or o.status == "delivered"

    # the scarce kinds of order are taken first
    auto = take(2, lambda o: prepaid(o) and o.total_bdt <= BIG_BDT)
    ordered_pair = take(1, open_bytekart)  # its seq 2 cancels what its seq 1 readdresses
    big_cancel = take(3, lambda o: prepaid(o) and o.total_bdt > BIG_BDT)
    moved = take(3, open_bytekart)
    not_moved = take(3, lambda o: o.tenant == "aurora" and o.status != "cancelled")
    not_cancelled = take(2, lambda o: o.tenant == "aurora" and o.status != "cancelled")
    cod_cancel = take(1, lambda o: o.tenant == "greenleaf" and o.payment == "COD"
                      and o.status in ("placed", "packed", "shipped"))
    big = take(8, lambda o: refundable(o) and o.total_bdt > BIG_BDT)
    small = take(4, lambda o: refundable(o) and o.total_bdt <= BIG_BDT)
    asking = take(8, lambda o: o.status != "cancelled")
    refund_pairs = take(2, lambda o: refundable(o) and o.total_bdt > BIG_BDT)

    kinds = {}

    def message(order, kind, seq=1):
        event_id = f"lt-{run_id}-{len(kinds) + 1:02}"
        kinds[event_id] = kind
        return {"event_id": event_id, "tenant": order.tenant, "from": order.raw["phone"],
                "seq": seq, "sent_at": datetime.now().astimezone().isoformat(),
                "text": TEXT[kind].format(order.order_id)}

    pairs = [(message(o, "address"), message(o, "cancel", 2)) for o in ordered_pair]
    pairs += [(message(o, "refund"), message(o, "status", 2)) for o in refund_pairs]
    groups = [(auto, "cancel"), (big_cancel, "cancel"), (moved, "address"),
              (not_moved, "address"), (not_cancelled, "cancel"), (cod_cancel, "cancel"),
              (big, "refund"), (small, "refund"), (asking, "status")]
    singles = [[message(o, kind) for o in group] for group, kind in groups]
    auto_m, big_cancel_m, moved_m, _, _, _, big_m, small_m, asking_m = singles
    copies = auto_m[:1] + big_cancel_m[:1] + big_m[:4] + moved_m[:2] + small_m[:1] + asking_m[:1]
    rest = [m for group in singles for m in group] + [dict(m) for m in copies]
    random.Random(1).shuffle(rest)
    return [second for _, second in pairs], [first for first, _ in pairs] + rest, kinds


# --- talking to the app ---

async def call(app, statuses, method, url, **options):
    """(status, body). Every outcome is noted, so no failure can hide."""
    try:
        response = await app.request(method, url, **options)
    except httpx.HTTPError as problem:
        statuses.append((url.split("?")[0], type(problem).__name__))
        return 0, None
    status = response.status_code
    if status == 503 and "retry-after" in response.headers:
        status = RETRY
    statuses.append((url.split("?")[0], status))
    is_json = response.headers.get("content-type", "").startswith("application/json")
    return status, response.json() if is_json else None


async def send_all(app, statuses, early, rest):
    """All in flight at once. The seq 2s leave a moment before everything else."""
    async def send(message):
        started = time.monotonic()
        status, body = await call(app, statuses, "POST", "/webhook", json=message)
        return message, status, body, round((time.monotonic() - started) * 1000)

    first = [asyncio.create_task(send(m)) for m in early]
    await asyncio.sleep(0.2)
    return await asyncio.gather(*first, *(send(m) for m in rest))


async def race(app, statuses, action_id):
    headers = {"X-Approver-Token": os.environ["APPROVER_TOKEN"]}
    answers = await asyncio.gather(*(
        call(app, statuses, "POST", f"/approvals/{action_id}/approve", headers=headers,
             json={"approver": name})
        for name in ("loadtest-a", "loadtest-b")))
    return sorted(status for status, _ in answers)


async def run(base_url):
    run_id = uuid.uuid4().hex[:8]
    statuses = []
    async with httpx.AsyncClient(base_url=base_url, timeout=60) as app:
        mode = (await app.get("/health")).json()["llm_mode"]
        if query("SELECT 1 FROM events LIMIT 1") or provider_records():
            sys.exit("needs a fresh database and a freshly started mock payment provider")
        early, rest, kinds = build_workload(run_id)
        print(f"LLM_MODE={mode}: sending {len(early) + len(rest)} messages at once")
        results = await send_all(app, statuses, early, rest)

        pending = query("SELECT id, amount_bdt FROM actions"
                        " WHERE kind = 'refund' AND state = 'pending_approval' ORDER BY id")
        print(f"approving {len(pending)} refunds, two approvers each")
        races = await asyncio.gather(*(race(app, statuses, p["id"]) for p in pending))

        print("waiting for the refunds to settle")
        started = time.monotonic()
        while (query("SELECT 1 FROM actions WHERE kind = 'refund' AND state = ANY(%s) LIMIT 1",
                     DUE) and time.monotonic() - started < SETTLE_S):
            await asyncio.sleep(1)
        settled_s = time.monotonic() - started
        _, stuck = await call(app, statuses, "GET", "/admin/actions?state=stuck",
                              headers={"X-Admin-Token": os.environ["ADMIN_TOKEN"]})
    return {
        "mode": mode, "run_id": run_id, "base_url": base_url, "kinds": kinds, "early": early,
        "results": results, "statuses": statuses, "pending": pending, "races": races,
        "settled_s": settled_s, "stuck": {a["id"] for a in stuck or []},
    }


# --- checking ---

def check(data):
    """[(what, passed, what was seen)], plus the rows the report counts."""
    like = f"lt-{data['run_id']}-%"
    ids = set(data["kinds"])
    refunds = query("SELECT id, tenant, order_id, state, amount_bdt FROM actions"
                    " WHERE kind = 'refund' ORDER BY id")
    records = provider_records()
    decisions = query("SELECT id, event_id, outputs->>'outcome' AS outcome FROM audit"
                      " WHERE what = 'decision' AND event_id LIKE %s", like)
    answers, retries = defaultdict(list), Counter()
    for message, status, body, _ in data["results"]:
        if status == RETRY:
            retries[message["event_id"]] += 1
        else:
            answers[message["event_id"]].append(body if status == 200 else None)
    checks = []

    def add(what, passed, seen):
        checks.append((what, bool(passed), seen))

    codes = Counter(code for _, code in data["statuses"])
    broken = [(url, code) for url, code in data["statuses"]
              if not (url == "/webhook" and code == RETRY)
              and (not isinstance(code, int) or code >= 500 or (url == "/webhook" and code != 200))]
    # a 503 is for a copy only: the original of that event must still be answered
    broken += [(e, RETRY) for e in retries
               if not any(a and not a["duplicate"] for a in answers[e])]
    add("No 5xx for an original, no lost request; a copy may get 503 with Retry-After", not broken,
        ", ".join(f"HTTP {code}: {n}" for code, n in sorted(codes.items(), key=str))
        + (f". Broken: {broken[:5]}" if broken else ""))

    per_event = Counter(d["event_id"] for d in decisions)
    wrong = [e for e in sorted(ids) if per_event[e] != 1]
    add("Each event_id has exactly one decision audit row", not wrong and set(per_event) == ids,
        f"{len(decisions)} decision rows for {len(ids)} event_ids"
        + (f". Wrong: {wrong[:5]}" if wrong else ""))

    repeated = {e: a for e, a in answers.items() if len(a) + retries[e] == 2}
    good = [e for e, a in repeated.items()
            if all(a) and sorted(x["duplicate"] for x in a) == [False, True][:len(a)]
            and len({x["reply"] for x in a}) == 1]
    flagged_wrongly = [e for e, a in answers.items() if e not in repeated
                       and (not a[0] or a[0]["duplicate"])]
    add("Duplicates got duplicate=true and the same reply, or 503 with Retry-After",
        len(repeated) == 10 and len(good) == 10 and not flagged_wrongly,
        f"{len(good)} of {len(repeated)} pairs right, "
        f"{len(flagged_wrongly)} other messages wrongly marked or unanswered")

    received = {r["event_id"]: r["received_at"] for r in
                query("SELECT event_id, received_at FROM events WHERE event_id LIKE %s", like)}
    decided = {d["event_id"]: d["id"] for d in decisions}
    by_customer = {(m["tenant"], m["from"]): m["event_id"] for m, *_ in data["results"]
                   if m["seq"] == 1}
    held = 0
    for second in data["early"]:
        first = by_customer[second["tenant"], second["from"]]
        in_order = decided.get(first, math.inf) < decided.get(second["event_id"], -1)
        overtaken = received[second["event_id"]] < received[first]
        stale = any(a and a["stale"] for e in (first, second["event_id"]) for a in answers[e])
        held += in_order and overtaken and not stale
    add("Seq 2 that arrived first waited for seq 1", held == 3,
        f"{held} of 3 customers: seq 2 arrived first, seq 1 was decided first, neither was stale")

    both = [r for r in data["races"] if r == [200, 409]]
    add("Each approval race: one 200, one 409", data["races"] and len(both) == len(data["races"]),
        f"{len(both)} of {len(data['races'])} races")

    big = [p for p in data["pending"] if p["amount_bdt"] > BIG_BDT]
    add(f"At least 6 refunds above BDT {BIG_BDT:,} waited for a person", len(big) >= 6,
        f"{len(big)} of the {len(data['pending'])} waiting refunds")

    live = Counter((r["tenant"], r["order_id"]) for r in refunds
                   if r["state"] not in ("failed", "rejected"))
    paid = Counter((r["tenant"], r["order_id"]) for r in records)
    add("No order has more than one live refund", live and max(live.values()) == 1,
        f"{sum(live.values())} live refunds on {len(live)} orders")
    add("The provider has at most one record per order", paid and max(paid.values()) == 1,
        f"{len(records)} records for {len(paid)} orders")

    amounts = {(r["tenant"], r["order_id"]): r["amount_bdt"] for r in records}
    unfinished = [r for r in refunds if not (
        (r["state"] == "succeeded"
         and amounts.get((r["tenant"], r["order_id"])) == r["amount_bdt"])
        or (r["state"] == "stuck" and r["id"] in data["stuck"]))]
    states = Counter(r["state"] for r in refunds)
    add("Every refund ended succeeded (and paid), or stuck and listed by GET /admin/actions",
        refunds and not unfinished,
        ", ".join(f"{s}: {n}" for s, n in sorted(states.items()))
        + f"; settled in {data['settled_s']:.0f} s (limit {SETTLE_S} s)")
    return checks, {"refunds": refunds, "records": records, "like": like}


# --- the report ---

def percentile(values, share):
    ordered = sorted(values)
    return ordered[math.ceil(share * len(ordered)) - 1]


def short_error(text):
    """Only the kind of error: provider messages can name the account."""
    return " ".join(text.split()[:2]) if text.startswith(("HTTP", "guard")) else text


def section(data, checks, rows):
    ids, results = data["kinds"], data["results"]
    latency = [r[3] for r in results]
    read_by = {r["actor"]: r["n"] for r in query(
        "SELECT actor, count(*) AS n FROM audit WHERE what = 'extraction'"
        " AND event_id LIKE %s GROUP BY actor", rows["like"])}
    calls = query("SELECT provider, model, ok, error, cost_usd FROM llm_calls"
                  " WHERE event_id LIKE %s", rows["like"])
    rules = read_by.get("rules", 0)
    cost = float(sum(c["cost_usd"] for c in calls))
    passed = sum(ok for _, ok, _ in checks)
    verdict = "PASS" if passed == len(checks) else "FAIL"
    p50, p95 = percentile(latency, 0.5), percentile(latency, 0.95)

    customers = {(m["tenant"], m["from"]) for m, *_ in results}
    first_answers = {m["event_id"]: body for m, status, body, _ in results
                     if status == 200 and not body["duplicate"]}
    outcomes = Counter(body["outcome"] for body in first_answers.values())
    kinds = Counter(ids.values())
    lines = [
        f"## LLM_MODE={data['mode']}",
        "",
        f"**Summary:** {verdict}, {passed} of {len(checks)} checks. {len(results)} messages at once: "
        f"p50 {p50} ms, p95 {p95} ms, max {max(latency)} ms. {rules} of {len(ids)} messages were "
        f"read by the rules, {len(ids) - rules} by a model. "
        f"Cost per message USD {cost / len(results):.6f}.",
        "",
        f"Run {data['run_id']} on {datetime.now().astimezone():%Y-%m-%d %H:%M %z} against "
        f"{data['base_url']}.",
        "",
        "### What was sent",
        "",
        f"- {len(results)} messages in flight at once: {len(ids)} different ones from "
        f"{len(customers)} customers, and {len(results) - len(ids)} exact copies of some of them.",
        "- Of the different ones: "
        + ", ".join(f"{n} {kind}" for kind, n in sorted(kinds.items())) + ".",
        "- 3 customers' seq 2 was sent 0.2 s before their seq 1.",
        f"- Then both approvers approved each of the {len(data['pending'])} waiting refunds at once.",
        "",
        "### Counts",
        "",
        "- Outcomes: " + ", ".join(f"{o}: {n}" for o, n in sorted(outcomes.items())) + ".",
        f"- Refunds: {len(rows['refunds'])}, of which {len(data['pending'])} needed approval. "
        f"Provider records: {len(rows['records'])}.",
        "",
        "### Latency of POST /webhook",
        "",
        f"p50 {p50} ms, p95 {p95} ms, max {max(latency)} ms (measured by the sender).",
        "",
        "### Checks",
        "",
        "| Check | Result | Seen |",
        "|---|---|---|",
        *(f"| {what} | {'PASS' if ok else '**FAIL**'} | {seen} |" for what, ok, seen in checks),
        "",
        "### Language model",
        "",
        "- Messages read by: "
        + ", ".join(f"{actor}: {n}" for actor, n in sorted(read_by.items())) + ".",
        f"- **{rules} of {len(ids)} messages "
        + ("fell back to the rules.**" if data["mode"] == "live"
           else "were read by the rules, as LLM_MODE=off intends.**"),
    ]
    if not calls:
        lines.append("- No provider was called, so the cost is zero.")
    else:
        lines += ["", "| Provider and model | Calls ok | Calls failed | Why they failed |",
                  "|---|---|---|---|"]
        for name in sorted({(c["provider"], c["model"]) for c in calls}):
            mine = [c for c in calls if (c["provider"], c["model"]) == name]
            why = Counter(short_error(c["error"]) for c in mine if not c["ok"])
            lines.append(
                f"| {name[0]} {name[1]} | {sum(c['ok'] for c in mine)} | {sum(why.values())} | "
                + (", ".join(f"{e}: {n}" for e, n in why.most_common()) or "-") + " |")
        lines += [
            "",
            f"Cost from llm_calls: USD {cost:.6f} for {len(calls)} calls, "
            f"USD {cost / len(results):.6f} per message. This is list price; a free tier bills "
            "nothing. Failed calls count no tokens, and a provider is skipped for 30 s after "
            "3 failures in a minute, so it is not tried for every message.",
        ]
    return "\n".join(lines)


def write_report(mode, text):
    """Replace this mode's section and keep the other's."""
    old = REPORT.read_text(encoding="utf-8") if REPORT.exists() else ""
    found = re.finditer(r"^## LLM_MODE=(\w+)$.*?(?=^## |\Z)", old, re.M | re.S)
    sections = {m[1]: m[0].rstrip() for m in found} | {mode: text}
    body = "\n\n".join(sections[m] for m in ("off", "live") if m in sections)
    REPORT.write_text(f"{INTRO}\n{body}\n", encoding="utf-8")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")
    args = argparse.ArgumentParser()
    args.add_argument("--base-url", required=True)
    data = asyncio.run(run(args.parse_args().base_url))
    checks, rows = check(data)
    text = section(data, checks, rows)
    write_report(data["mode"], text)
    print(next(line for line in text.splitlines() if line.startswith("**Summary:**")))
    failed = [(what, seen) for what, ok, seen in checks if not ok]
    for what, seen in failed:
        print(f"!!! FAILED: {what} -- {seen}", file=sys.stderr)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
