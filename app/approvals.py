"""Human approval flow for large refunds."""
import hmac
import os
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, StringConstraints

from app import audit, db
from app.orders import TENANTS


def _require(token, variable):
    expected = os.getenv(variable) or ""
    # an unset token lets nobody in
    if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(401, "wrong token")


def check_token(x_approver_token: Annotated[str, Header()] = ""):
    _require(x_approver_token, "APPROVER_TOKEN")


def check_admin_token(x_admin_token: Annotated[str, Header()] = ""):
    _require(x_admin_token, "ADMIN_TOKEN")


router = APIRouter()
protected = [Depends(check_token)]
ActionId = Annotated[int, Path(ge=1, le=2**63 - 1)]


class Approver(BaseModel):
    approver: Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=80, pattern=r"^[^\x00]*$")]


@router.get("/approvals", dependencies=protected)
def list_approvals(tenant: str):
    if tenant not in TENANTS:
        raise HTTPException(400, "unknown tenant")
    with db.connection() as conn:
        refunds = conn.execute(
            "SELECT a.id, a.tenant, a.order_id, a.state, a.amount_bdt,"
            " a.payload->>'reason' AS reason,"
            " coalesce((a.payload->>'photo_required')::boolean, false) AS photo_required,"
            " EXISTS (SELECT 1 FROM photos p WHERE p.action_id = a.id) AS has_photo,"
            " a.payload->'photo_check' AS photo_check,"
            " a.attempts, a.last_error, a.created_at,"
            " o.item, o.qty, o.status AS order_status, o.payment, o.needs_review"
            " FROM actions a LEFT JOIN orders o"
            " ON o.tenant = a.tenant AND o.order_id = a.order_id AND o.phone = a.phone"
            " WHERE a.tenant = %s AND a.kind = 'refund' AND a.state IN ('pending_approval', 'stuck')"
            " ORDER BY a.id",
            (tenant,),
        ).fetchall()
    for refund in refunds:  # no answer stored (yet, or ever) reads the same as a failed check
        if refund["has_photo"] and not refund["photo_check"]:
            refund["photo_check"] = {"status": "unavailable"}
    return refunds


@router.get("/approvals/{action_id}/photo", dependencies=protected)
def photo(action_id: ActionId):
    with db.connection() as conn:
        row = conn.execute(
            "SELECT p.mime, p.bytes FROM photos p JOIN actions a"
            " ON a.id = p.action_id AND a.tenant = p.tenant WHERE p.action_id = %s",
            (action_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "no photo for this refund")
    return Response(row["bytes"], media_type=row["mime"],
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/approvals/{action_id}/approve", dependencies=protected)
def approve(action_id: ActionId, body: Approver):
    return _decide(action_id, "approved", body.approver)


@router.post("/approvals/{action_id}/reject", dependencies=protected)
def reject(action_id: ActionId, body: Approver):
    return _decide(action_id, "rejected", body.approver)


@router.post("/approvals/{action_id}/recheck", dependencies=protected)
def recheck(action_id: ActionId, body: Approver):
    """Give a stuck refund back to the worker, which asks the provider before it pays."""
    with db.connection() as conn:
        action = conn.execute(
            "UPDATE actions SET state = 'unknown', attempts = 0, next_attempt_at = now(),"
            " updated_at = now() WHERE id = %s AND kind = 'refund' AND state = 'stuck'"
            " RETURNING *",
            (action_id,),
        ).fetchone()
        if action:
            audit.record(
                conn, action["tenant"], f"human:{body.approver}", "refund_recheck",
                inputs={"from_state": "stuck", "order_id": action["order_id"],
                        "amount_bdt": action["amount_bdt"]},
                outputs={"state": "unknown"}, policy_version=action["policy_version"],
                event_id=action["event_id"], action_id=action_id,
            )
            return {"id": action_id, "state": "unknown"}
        current = conn.execute(
            "SELECT state FROM actions WHERE id = %s AND kind = 'refund'", (action_id,)
        ).fetchone()
    if current is None:
        raise HTTPException(404, "no such refund")
    raise HTTPException(409, {"message": "this refund is not stuck", "state": current["state"]})


def _decide(action_id, state, name):
    """The first approver wins: only one UPDATE can find the refund still pending."""
    with db.connection() as conn:
        action = conn.execute(
            "UPDATE actions SET state = %s, approved_by = %s, approved_at = now(),"
            " next_attempt_at = now(), updated_at = now()"
            " WHERE id = %s AND state = 'pending_approval' RETURNING *",
            (state, name, action_id),
        ).fetchone()
        if action:
            audit.record(
                conn, action["tenant"], f"human:{name}", f"refund_{state}",
                inputs={"from_state": "pending_approval", "order_id": action["order_id"],
                        "amount_bdt": action["amount_bdt"]},
                outputs={"state": state}, policy_version=action["policy_version"],
                event_id=action["event_id"], action_id=action_id,
            )
            return {"id": action_id, "state": state, "decided_by": name}
        current = conn.execute(
            "SELECT state, approved_by FROM actions WHERE id = %s AND kind = 'refund'",
            (action_id,),
        ).fetchone()
    if current is None:
        raise HTTPException(404, "no such refund")
    raise HTTPException(409, {"message": "this refund is not waiting for approval",
                              "state": current["state"],
                              "decided_by": current["approved_by"] or "system"})


@router.get("/approve", response_class=HTMLResponse)
def approve_page():  # holds no data: the page asks the endpoints above, with the token
    return PAGE


PAGE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Refund approvals</title>
<style>
  body { font: 16px system-ui, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1rem; }
  form { display: flex; flex-wrap: wrap; gap: .75rem; align-items: end; }
  label { display: grid; gap: .25rem; font-size: .875rem; }
  input, select, button { font: inherit; padding: .4rem .6rem; }
  .scroll { overflow-x: auto; }
  table { border-collapse: collapse; width: 100%; }
  th, td { text-align: left; padding: .5rem; border-bottom: 1px solid #ccc; }
  td button { margin-right: .5rem; }
  td img { display: block; max-width: 240px; max-height: 240px; margin-top: .5rem; }
  td p { margin: .25rem 0; max-width: 18rem; }
</style>
<h1>Refund approvals</h1>
<form id="who">
  <label>Token <input id="token" type="password" required autocomplete="off"></label>
  <label>Your name <input id="name" required maxlength="80"></label>
  <label>Brand <select id="tenant">
    <option>aurora</option><option>bytekart</option><option>greenleaf</option>
  </select></label>
  <button>Show refunds</button>
</form>
<p id="message" role="status"></p>
<div class="scroll"><table hidden>
  <thead><tr><th>Order</th><th>Item</th><th>Amount</th><th>Reason</th><th>Photo</th>
    <th>Order status</th><th>Decision</th></tr></thead>
  <tbody></tbody>
</table></div>
<script>
const $ = (selector) => document.querySelector(selector);

async function call(path, body) {
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: {"X-Approver-Token": $("#token").value, "Content-Type": "application/json"},
    body: body && JSON.stringify(body),
  });
  const data = await response.json();
  if (response.ok) return data;
  const detail = data.detail;
  if (response.status === 409 && detail.decided_by) {
    throw new Error(`Already ${detail.state}, decided by ${detail.decided_by}.`);
  }
  throw new Error(typeof detail === "string" ? detail : detail.message || "Please check the form.");
}

let blobs = [];  // object URLs of the photos on screen

async function photo(id, cell) {
  const response = await fetch(`/approvals/${id}/photo`,
                               {headers: {"X-Approver-Token": $("#token").value}});
  if (!response.ok) return cell.append("The photo could not be loaded.");
  const url = URL.createObjectURL(await response.blob());
  blobs.push(url);
  const link = document.createElement("a");
  const image = document.createElement("img");
  link.href = image.src = url;
  link.target = "_blank";
  image.alt = "photo sent by the customer";
  link.append(image);
  cell.append(link);
}

function paragraph(cell, text) {
  const p = document.createElement("p");
  p.textContent = text;  // never as HTML
  cell.append(p);
}

function photoCell(refund, cell) {
  paragraph(cell, refund.photo_required ? "required" : "not required");
  if (!refund.has_photo) return paragraph(cell, "No photo received.");
  const check = refund.photo_check;
  paragraph(cell, "AI suggestion, check the photo yourself");
  if (check.status === "ok") {
    paragraph(cell, `Damage visible: ${check.damage_visible ? "yes" : "no"}. `
      + `Type: ${check.damage_type}. Confidence: ${check.confidence}. `
      + `Shows the ordered item: ${check.shows_item ? "yes" : "no"}.`);
    paragraph(cell, `Notes: ${check.notes}`);
  } else {
    paragraph(cell, "AI check unavailable.");
  }
  photo(refund.id, cell).catch(() => cell.append("The photo could not be loaded."));
}

async function show(note = "") {
  const refunds = await call("/approvals?tenant=" + $("#tenant").value);
  blobs.forEach(URL.revokeObjectURL);
  blobs = [];
  $("tbody").replaceChildren(...refunds.map(row));
  $("table").hidden = !refunds.length;
  $("#message").textContent = [note, refunds.length ? "" : "Nothing is waiting."].join(" ").trim();
}

function row(refund) {
  const tr = document.createElement("tr");
  const cells = [
    refund.order_id, refund.item ? `${refund.item} x${refund.qty}` : "",
    `BDT ${refund.amount_bdt}`, (refund.reason || "").replaceAll("_", " "),
    null,  // the photo and its check
    `${refund.order_status || "?"}, ${refund.payment || "?"}`
      + (refund.needs_review ? ", check details" : ""),
  ];
  for (const text of cells) {
    const cell = tr.insertCell();
    if (text === null) photoCell(refund, cell);
    else cell.textContent = text;  // never as HTML
  }
  const last = tr.insertCell();
  const buttons = refund.state === "stuck"
    ? [["Check again", "recheck"]] : [["Approve", "approve"], ["Reject", "reject"]];
  if (refund.state === "stuck") {
    last.append(`Stuck after ${refund.attempts} attempts (${refund.last_error}). `);
  }
  for (const [label, verb] of buttons) {
    const button = document.createElement("button");
    button.textContent = label;
    button.onclick = async () => {
      for (const b of last.querySelectorAll("button")) b.disabled = true;  // one click only
      let note;
      try {
        const done = await call(`/approvals/${refund.id}/${verb}`, {approver: $("#name").value});
        note = verb === "recheck" ? `${refund.order_id} will be checked again.`
          : `${refund.order_id} ${done.state}.`;
      } catch (error) { note = error.message; }
      await show(note).catch((error) => { $("#message").textContent = error.message; });
    };
    last.append(button);
  }
  return tr;
}

$("#who").onsubmit = (event) => {
  event.preventDefault();
  show().catch((error) => { $("#message").textContent = error.message; });
};
</script>
</html>
"""
