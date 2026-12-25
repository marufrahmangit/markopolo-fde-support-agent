"""Per-brand numbers from the events, llm_calls, actions and audit tables, and their page."""
from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from app import db
from app.orders import TENANTS

SINCE = "now() - make_interval(secs => %(secs)s)"

# each query returns one row per tenant
EVENTS = f"""
SELECT tenant, count(*) AS messages, count(reply->>'latency_ms') AS latency_samples,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY (reply->>'latency_ms')::int) AS p50,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY (reply->>'latency_ms')::int) AS p95
FROM events WHERE received_at >= {SINCE} GROUP BY tenant"""

# a guard rejection is not a failed call: the provider answered, we would not send its text
CALLS = f"""
SELECT tenant, count(*) AS llm_calls, sum(cost_usd) AS cost,
    count(*) FILTER (WHERE NOT ok AND coalesce(error, '') NOT LIKE 'guard: %%') AS failed,
    count(*) FILTER (WHERE error LIKE 'guard: %%') AS guard_rejections
FROM llm_calls WHERE at >= {SINCE} GROUP BY tenant"""

READS = f"""
SELECT tenant, count(*) AS reads, count(*) FILTER (WHERE actor = 'rules') AS by_rules
FROM audit WHERE what = 'extraction' AND at >= {SINCE} GROUP BY tenant"""

# what is waiting is counted whatever its age; only finished refunds are limited to the window
ACTIONS = f"""
SELECT tenant,
    count(*) FILTER (WHERE kind = 'refund' AND state = 'pending_approval') AS pending_approval,
    count(*) FILTER (WHERE kind = 'refund' AND state = 'retry_wait') AS retry_wait,
    count(*) FILTER (WHERE kind = 'refund' AND state = 'unknown') AS unknown,
    count(*) FILTER (WHERE kind = 'refund' AND state = 'stuck') AS stuck,
    count(*) FILTER (WHERE kind = 'refund' AND state = 'succeeded'
                     AND updated_at >= {SINCE}) AS succeeded,
    count(*) FILTER (WHERE kind = 'handover' AND state = 'open') AS open_handovers,
    extract(epoch FROM now() - min(created_at) FILTER (
        WHERE kind = 'refund' AND state = 'pending_approval'))::int AS oldest_s
FROM actions GROUP BY tenant"""


def _share(part, whole):
    return round(part / whole, 4) if whole else None


def per_tenant(seconds):
    """The numbers of every tenant over the last `seconds`. None means nothing to measure."""
    with db.connection() as conn:
        events, calls, reads, actions = (
            {row["tenant"]: row for row in conn.execute(query, {"secs": seconds})}
            for query in (EVENTS, CALLS, READS, ACTIONS)
        )
    numbers = {}
    for tenant in TENANTS:
        e, c = events.get(tenant, {}), calls.get(tenant, {})
        r, a = reads.get(tenant, {}), actions.get(tenant, {})
        messages, cost = e.get("messages", 0), float(c.get("cost") or 0)
        numbers[tenant] = {
            "messages": messages,
            "latency_samples": e.get("latency_samples", 0),
            "latency_p50_ms": None if e.get("p50") is None else round(e["p50"]),
            "latency_p95_ms": None if e.get("p95") is None else round(e["p95"]),
            "cost_usd": round(cost, 8),
            "cost_per_message_usd": round(cost / messages, 8) if messages else None,
            "rules_share": _share(r.get("by_rules", 0), r.get("reads", 0)),
            "llm_calls": c.get("llm_calls", 0),
            "llm_failure_rate": _share(c.get("failed", 0), c.get("llm_calls", 0)),
            "guard_rejections": c.get("guard_rejections", 0),
            "refunds": {state: a.get(state, 0) for state in
                        ("pending_approval", "retry_wait", "unknown", "stuck", "succeeded")},
            "open_handovers": a.get("open_handovers", 0),
            "pending_approvals": {"count": a.get("pending_approval", 0),
                                  "oldest_age_s": a.get("oldest_s")},
        }
    return numbers


router = APIRouter()


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_page():  # holds no data: the page asks /admin/metrics, with the token
    return PAGE


PAGE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Operations dashboard</title>
<style>
  body { font: 16px system-ui, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1rem; }
  form { display: flex; flex-wrap: wrap; gap: .75rem; align-items: end; }
  label { display: grid; gap: .25rem; font-size: .875rem; }
  input, select, button { font: inherit; padding: .4rem .6rem; }
  #alerts p { background: #b00020; color: #fff; padding: .5rem .75rem; margin: .5rem 0; }
  #cards { display: grid; gap: 1rem; grid-template-columns: repeat(auto-fit, minmax(17rem, 1fr)); }
  section { border: 1px solid #ccc; padding: 0 1rem 1rem; }
  table { border-collapse: collapse; width: 100%; }
  th, td { padding: .3rem 0; border-bottom: 1px solid #ccc; font-weight: normal; }
  th { text-align: left; }
  td { text-align: right; }
</style>
<h1>Operations dashboard</h1>
<form id="who">
  <label>Admin token <input id="token" type="password" required autocomplete="off"></label>
  <label>Window <select id="window">
    <option>1h</option><option selected>24h</option><option>7d</option>
  </select></label>
  <button>Show</button>
</form>
<p id="message" role="status"></p>
<div id="alerts"></div>
<div id="cards"></div>
<script>
const $ = (selector) => document.querySelector(selector);
let shown = null;  // {token, window} once "Show" was pressed
let latest = 0;  // an older answer that arrives late is dropped

function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;  // never as HTML
  return node;
}

const or = (value, format) => value === null ? "-" : format(value);
const ms = (value) => or(value, (v) => `${v} ms`);
const percent = (value) => or(value, (v) => `${(100 * v).toFixed(1)}%`);
const usd = (value) => or(value, (v) => `USD ${v.toFixed(6)}`);
const age = (value) => or(value, (v) => v < 3600 ? `${Math.floor(v / 60)} min`
  : `${(v / 3600).toFixed(1)} h`);

function card([tenant, n]) {
  const rows = [
    ["Messages", n.messages],
    ["Latency p50 / p95", `${ms(n.latency_p50_ms)} / ${ms(n.latency_p95_ms)}`],
    ["Cost, total", usd(n.cost_usd)],
    ["Cost per message", usd(n.cost_per_message_usd)],
    ["Read by rules (no model)", percent(n.rules_share)],
    ["LLM call failure rate", percent(n.llm_failure_rate)],
    ["Guard rejections", n.guard_rejections],
    ["Refunds waiting for approval", n.refunds.pending_approval],
    ["Oldest approval waiting", age(n.pending_approvals.oldest_age_s)],
    ["Refunds waiting to retry", n.refunds.retry_wait],
    ["Refunds with unknown result", n.refunds.unknown],
    ["Refunds stuck", n.refunds.stuck],
    ["Refunds succeeded", n.refunds.succeeded],
    ["Open handovers", n.open_handovers],
  ];
  const section = element("section", "");
  const table = document.createElement("table");
  for (const [label, value] of rows) {
    const tr = table.insertRow();
    tr.append(element("th", label), element("td", value));
  }
  section.append(element("h2", tenant), table);
  return section;
}

async function show() {
  const mine = ++latest;
  const response = await fetch("/admin/metrics?window=" + shown.window,
                               {headers: {"X-Admin-Token": shown.token}});
  const data = await response.json();
  if (mine !== latest) return;
  if (!response.ok) {
    $("#alerts").replaceChildren();
    $("#cards").replaceChildren();
    throw new Error(typeof data.detail === "string" ? data.detail : "Please check the form.");
  }
  $("#alerts").replaceChildren(...data.alerts.map((alert) => element("p",
    `${alert.tenant}: ${alert.message} (since ${new Date(alert.opened_at).toLocaleString()})`)));
  $("#cards").replaceChildren(...Object.entries(data.tenants).map(card));
  $("#message").textContent = `Updated ${new Date().toLocaleTimeString()}.`
    + (data.alerts.length ? "" : " No open alerts.");
}

function refresh() {
  show().catch((error) => { $("#message").textContent = "Not updated: " + error.message; });
}

$("#who").onsubmit = (event) => {
  event.preventDefault();
  shown = {token: $("#token").value, window: $("#window").value};
  refresh();
};
setInterval(() => { if (shown) refresh(); }, 30000);
</script>
</html>
"""
