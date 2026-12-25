"""Crash test: kill the app while it is sending refunds, restart it, check nobody is paid twice.

    python loadtest/crash_test.py

Starts data/mock_payments.py and the app as subprocesses on free ports, and WIPES
TEST_DATABASE_URL before each run. Writes docs/crash_test_report.md. Exits 1 if a run fails.
Three runs kill as soon as a refund is 'sending', which is usually before the provider has heard of
it. One more run waits for the worst moment: the provider has paid and the app has not saved that.
"""
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import httpx
import psycopg
from dotenv import load_dotenv
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import actions, approvals, db, policies  # noqa: E402
from app.orders import clean_orders  # noqa: E402

REPORT = ROOT / "docs" / "crash_test_report.md"
RUNS = 3
DUE = ["approved", "approved_auto", "sending", "retry_wait", "unknown"]
SETTLE_S = 180


def query(sql, *params):
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def wait_for(condition, seconds, pause=0.1):
    """True as soon as condition() is, False if it is not within the time."""
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(pause)
    return True


def free_port():
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        return free.getsockname()[1]


def answers(url):
    try:
        return httpx.get(url, timeout=2).is_success
    except httpx.HTTPError:
        return False


def fresh_database():
    name = conninfo_to_dict(os.environ["DATABASE_URL"]).get("dbname", "")
    if "test" not in name:
        sys.exit("refusing to wipe a database without 'test' in its name")
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    db.init()


def create_refunds(run):
    """Twelve refunds ready to send: 6 approved by the rules, 6 by a person."""
    orders = [o for o in clean_orders(ROOT / "data" / "orders.csv").orders
              if o.phone and not o.needs_review and o.payment != "COD"]
    small = [o for o in orders if o.tenant == "greenleaf" and o.total_bdt <= 2000
             and o.status in ("placed", "packed", "shipped")][:6]
    big = [o for tenant in ("aurora", "bytekart")
           for o in [o for o in orders if o.tenant == tenant and o.total_bdt > 2000][:3]]

    # the shop's own policy lets code cancel only unpaid orders, which leaves nothing to refund
    now = datetime.now().astimezone()
    policy = policies.current_policy("greenleaf", now)
    policies.add_policy("greenleaf", policy["body"], now, "crash-test",
                        policy["rules"] | {"cancel_payments": ["COD", "card", "bKash"]})

    def ask(conn, order, intent, kind):
        return actions.decide(conn, order.tenant, order.phone, intent, order.order_id, None, now,
                              False, f"crash-{run}-{kind}-{order.tenant}-{order.order_id}")

    with db.connection() as conn:  # one commit, so all twelve appear together
        for order in small:
            ask(conn, order, "cancel", "auto")
        pending = [ask(conn, o, "refund_request", "person").action["id"] for o in big]
    for action_id in pending:
        approvals.approve(action_id, approvals.Approver(approver="crash-test"))


def refunds():
    return query("SELECT id, tenant, order_id, amount_bdt, state, attempts, approved_by"
                 " FROM actions WHERE kind = 'refund' ORDER BY id")


def a_refund_is_sending(conn, mock_url):
    return conn.execute("SELECT 1 FROM actions WHERE state = 'sending' LIMIT 1").fetchone()


def sending_and_already_paid(conn, mock_url):
    sending = conn.execute(  # for a second or more: its answer is hanging, not about to be saved
        "SELECT tenant, order_id FROM actions WHERE state = 'sending'"
        " AND updated_at < now() - interval '1 second'").fetchall()
    return any(httpx.get(f"{mock_url}/refunds", params={"tenant": t, "order_id": o})
               .json()["refunds"] for t, o in sending)


class MomentNeverCame(Exception):
    """The mock answered every payment at once, so there was nothing to interrupt."""


def one_run(run, kill_now, pause):
    fresh_database()
    create_refunds(run)
    created = refunds()
    mock_port, app_port = free_port(), free_port()
    mock_url, app_url = f"http://127.0.0.1:{mock_port}", f"http://127.0.0.1:{app_port}"
    token = secrets.token_hex(16)
    name = f"crash-test-app-{run}-{os.getpid()}"  # to see its database connections
    env = os.environ | {"PAYMENTS_URL": mock_url, "LLM_MODE": "off", "ADMIN_TOKEN": token,
                        "PGAPPNAME": name}
    log = tempfile.TemporaryFile()
    processes = []

    def start(command, **extra):
        processes.append(subprocess.Popen([sys.executable, *command], cwd=ROOT, env=env | extra,
                                          stdout=log, stderr=log))
        return processes[-1]

    def start_app():
        return start(["-m", "uvicorn", "app.main:app", "--port", str(app_port)])

    try:
        start(["data/mock_payments.py"], PORT=str(mock_port))
        if not wait_for(lambda: answers(f"{mock_url}/refunds"), 20):
            raise RuntimeError("the mock payment provider did not start")

        app = start_app()
        started = time.monotonic()
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as watch:
            if not wait_for(lambda: kill_now(watch, mock_url), 60, pause):
                raise MomentNeverCame
            app.kill()
            killed_at, after_s = datetime.now().astimezone(), time.monotonic() - started
            app.wait()
        # on Windows the process we started has a child: be sure nothing of the app is left
        gone = "SELECT 1 FROM pg_stat_activity WHERE application_name = %s"
        if not wait_for(lambda: not query(gone, name), 10):
            raise RuntimeError("the app is still connected to the database after the kill")
        at_kill = refunds()
        records_at_kill = httpx.get(f"{mock_url}/refunds").json()["refunds"]

        app = start_app()
        restarted = time.monotonic()
        due = "SELECT 1 FROM actions WHERE kind = 'refund' AND state = ANY(%s) LIMIT 1"
        wait_for(lambda: app.poll() is not None or not query(due, DUE), SETTLE_S, pause=1)
        settled_s = time.monotonic() - restarted
        if not wait_for(lambda: answers(f"{app_url}/health"), 20):
            raise RuntimeError("the restarted app does not answer")
        stuck = httpx.get(f"{app_url}/admin/actions?state=stuck",
                          headers={"X-Admin-Token": token}).raise_for_status().json()
        records = httpx.get(f"{mock_url}/refunds").json()["refunds"]
        final = refunds()
    except MomentNeverCame:
        raise
    except Exception:
        log.seek(0)
        print(log.read().decode(errors="replace")[-3000:], file=sys.stderr)
        raise
    finally:
        for process in processes:
            process.kill()
            process.wait()
        log.close()
    return {
        "run": run, "pid": processes[1].pid, "killed_at": killed_at, "after_s": after_s,
        "created": created, "at_kill": at_kill, "records_at_kill": records_at_kill,
        "final": final, "records": records, "stuck": {a["id"] for a in stuck},
        "settled_s": settled_s,
    }


def per_order(records):
    return Counter((r["tenant"], r["order_id"]) for r in records)


def problems(data):
    """What is wrong with a run. Empty means it passed."""
    found = []
    final, records = data["final"], data["records"]
    count = per_order(records)
    amounts = {(r["tenant"], r["order_id"], r["amount_bdt"]) for r in records}
    if len(data["created"]) != 12 or len(final) != 12:
        found.append(f"expected 12 refunds, created {len(data['created'])}, ended {len(final)}")
    if not any(r["state"] == "sending" for r in data["at_kill"]):
        found.append("the kill came too late: no refund was left 'sending'")
    for r in final:
        order = (r["tenant"], r["order_id"])
        label = f"{r['tenant']} {r['order_id']}"
        if r["state"] == "succeeded":
            if count[order] != 1 or (*order, r["amount_bdt"]) not in amounts:
                found.append(f"{label} succeeded with {count[order]} provider records"
                             " or a wrong amount")
        elif r["state"] != "stuck" or r["id"] not in data["stuck"]:
            found.append(f"{label} ended {r['state']}, not succeeded or a listed stuck")
        elif count[order] > 1:
            found.append(f"{label} is stuck with {count[order]} provider records")
    strangers = set(count) - {(r["tenant"], r["order_id"]) for r in final}
    if strangers:
        found.append(f"the provider has records for orders with no refund: {sorted(strangers)}")
    return found


def paid_but_not_saved(data):
    """How many refunds were 'sending' at the kill although the provider had recorded them."""
    before = per_order(data["records_at_kill"])
    return sum(before[r["tenant"], r["order_id"]] > 0
               for r in data["at_kill"] if r["state"] == "sending")


def states(rows):
    return ", ".join(f"{s}: {n}" for s, n in sorted(Counter(r["state"] for r in rows).items()))


def section(data, found, title):
    at_kill = {r["id"]: r for r in data["at_kill"]}
    before, after = per_order(data["records_at_kill"]), per_order(data["records"])
    sending = [r for r in data["at_kill"] if r["state"] == "sending"]
    paid = paid_but_not_saved(data)
    lines = [
        f"## {title}: {'FAIL' if found else 'PASS'}",
        "",
        f"- What was killed: the app process (PID {data['pid']}) with Popen.kill, at "
        f"{data['killed_at']:%H:%M:%S.%f}, {data['after_s']:.2f} s after it was started.",
        f"- States at the kill: {states(data['at_kill'])}.",
        f"- Provider records at the kill: {len(data['records_at_kill'])}. Of the {len(sending)} "
        f"'sending' refunds, the provider had already recorded {paid}.",
        f"- Restarted; nothing was due {data['settled_s']:.0f} s later. Final states: "
        f"{states(data['final'])}.",
        f"- Provider records at the end: {len(data['records'])} for {len(after)} orders, at most "
        f"{max(after.values(), default=0)} per order.",
        *(f"- **Problem:** {problem}" for problem in found),
        "",
        "| Tenant | Order | BDT | Approved by | State at kill | Record at kill | Final state "
        "| Attempts | Records at end |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in data["final"]:
        order = (r["tenant"], r["order_id"])
        lines.append(
            f"| {r['tenant']} | {r['order_id']} | {r['amount_bdt']} "
            f"| {'a person' if r['approved_by'] else 'the rules'} | {at_kill[r['id']]['state']} "
            f"| {before[order]} | {r['state']} | {r['attempts']} | {after[order]} |")
    return "\n".join(lines)


def main():
    load_dotenv(ROOT / ".env")
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]
    runs, sections = [], []
    for run in range(1, RUNS + 1):
        data = one_run(run, a_refund_is_sending, pause=0)
        found = problems(data)
        runs.append((data, found))
        sections.append(section(data, found, f"Run {run}"))
        print(f"run {run}: {'FAIL ' + '; '.join(found) if found else 'PASS'}")

    for attempt in range(3):
        try:
            extra = one_run(RUNS + 1 + attempt, sending_and_already_paid, pause=0.1)
            break
        except MomentNeverCame:
            print("extra run: every payment was answered at once, trying again")
    else:
        sys.exit("the extra run never found a paid refund still 'sending'")
    extra_found = problems(extra)
    if not paid_but_not_saved(extra):
        extra_found.append("the kill missed the moment: no paid refund was left 'sending'")
    sections.append(section(extra, extra_found, "Extra run, killed after the provider had paid"))
    print(f"extra run: {'FAIL ' + '; '.join(extra_found) if extra_found else 'PASS'}")

    every = [data for data, _ in runs] + [extra]
    final = [r for data in every for r in data["final"]]
    passed = sum(not found for _, found in runs)
    ok = passed == RUNS and not extra_found
    ends = Counter(r["state"] for r in final)
    most = max((n for data in every for n in per_order(data["records"]).values()), default=0)
    summary = (
        f"**Summary:** {'PASS' if ok else 'FAIL'}, {passed} of {RUNS} runs passed, and the extra "
        f"run that killed after the provider had paid {'failed' if extra_found else 'passed'}. "
        f"{len(final)} refunds: {ends['succeeded']} succeeded, {ends['stuck']} stuck. "
        f"Most provider records for one order: {most}.")
    intro = [
        "# Crash test report", "", summary, "",
        f"Written by `loadtest/crash_test.py` on {datetime.now().astimezone():%Y-%m-%d %H:%M %z}. "
        "Each run wipes the test database, creates 12 refunds that are ready to send (6 approved "
        "by the rules through cancellations, 6 approved by a person), starts the mock payment "
        "provider and the app, hard-kills the app as soon as a refund is 'sending', starts it "
        "again and waits until nothing is due. To get rule-approved refunds, the test database "
        "gets one extra greenleaf policy version that lets code cancel prepaid orders.",
        "",
        "Killing at the first 'sending' usually lands before the provider has heard of the refund "
        "(see 'Record at kill'). The extra run at the end covers the dangerous case: it kills only "
        "once the provider holds a record for a refund the app still shows as 'sending'. A refund "
        "left 'sending' is taken up again when its 30 second lease ends.",
    ]
    REPORT.write_text("\n".join(intro) + "\n\n" + "\n\n".join(sections) + "\n", encoding="utf-8")
    print(summary)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
