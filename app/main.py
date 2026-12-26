"""FastAPI application entry point and HTTP routes."""
import html
import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, model_validator

from app import (
    actions, agent, alerts, approvals, audit, db, llm, metrics, policies, refunds, speech, vision,
)
from app.orders import TENANTS, normalise_phone

WORKER_EVERY_S = 1
HEALTH_DB_TIMEOUT_S = 2  # answer the health check even if the database does not
NO_NUL = r"^[^\x00]*$"  # Postgres text cannot hold that character
WINDOW_UNIT_S = {"m": 60, "h": 3600, "d": 86400}


def background(stop):
    """Finish what a crash interrupted and send due refunds, from startup until stopped."""
    while not stop.is_set():
        for job in (agent.recover_events, refunds.run_one):
            try:
                more = job()
            except Exception:  # the next round tries again
                more = False
                logging.exception("background job %s failed", job.__name__)
        if not more:
            stop.wait(WORKER_EVERY_S)


@asynccontextmanager
async def lifespan(app):
    logging.getLogger("uvicorn.error").info("LLM_MODE=%s", llm.mode())
    db.init()  # safe to repeat; here because a free Render service has no preDeployCommand
    stop = threading.Event()
    workers = [threading.Thread(target=background, args=(stop,), daemon=True)
               for _ in range(int(os.getenv("REFUND_WORKERS") or 3))]
    workers.append(threading.Thread(target=alerts.watch, args=(stop,), daemon=True))
    for worker in workers:
        worker.start()
    yield
    stop.set()
    for worker in workers:
        worker.join(timeout=2 * refunds.TIMEOUT_S + 1)  # let the attempt in progress finish


app = FastAPI(lifespan=lifespan)
app.include_router(approvals.router)
app.include_router(metrics.router)


class Event(BaseModel):
    event_id: str = Field(min_length=1, max_length=64, pattern=NO_NUL)
    tenant: str
    sender: str = Field(alias="from")
    seq: int = Field(ge=1, le=2**31 - 1)
    sent_at: AwareDatetime
    text: str | None = Field(default=None, max_length=2000, pattern=NO_NUL)
    # a voice note, sent in the body; never a URL, so that we fetch nothing
    audio_base64: str | None = None
    audio_mime: str | None = None
    # a damage photo for a refund claim, sent the same way
    image_base64: str | None = None
    image_mime: str | None = None

    @model_validator(mode="after")
    def something_to_read(self):
        if self.text is None and self.audio_base64 is None and self.image_base64 is None:
            raise ValueError("text, audio_base64 or image_base64 is required")
        return self


def commit():
    return os.getenv("RENDER_GIT_COMMIT") or "local"


# the curl body is line e09 of data/events.jsonl
LANDING = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Support agent</title>
<style>
  body {{ font: 16px system-ui, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1rem; }}
  pre {{ overflow-x: auto; border: 1px solid #ccc; padding: .75rem; }}
</style>
<h1>Support agent for Aurora, ByteKart and GreenLeaf</h1>
<p>A webhook that answers customers' order messages in Bangla, English and Banglish.</p>
<p>Commit: <code>{commit}</code><br>LLM mode: <code>{llm_mode}</code></p>
<ul>
  <li><a href="/health">/health</a>: service status</li>
  <li><a href="/approve">/approve</a>: refund approvals, for approvers</li>
  <li><a href="/dashboard">/dashboard</a>: operations dashboard, for admins</li>
  <li><a href="/docs">/docs</a>: API docs, where you can try <code>POST /webhook</code>
    with a sample event</li>
</ul>
<h2>Try it with curl</h2>
<p>For bash. An event that was already sent gets its stored reply, marked
  <code>"duplicate": true</code>.</p>
<pre><code>curl -X POST https://fde-support-app.onrender.com/webhook \\
  -H "Content-Type: application/json" \\
  -d '{{"event_id": "e09", "tenant": "greenleaf", "from": "+8801711000001", "seq": 1, "sent_at": "2026-12-21T10:12:00+06:00", "text": "আমার মধুর অর্ডারটা কবে আসবে?"}}'</code></pre>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def landing_page():  # no database: it must load even when that is down
    return LANDING.format(commit=html.escape(commit()), llm_mode=llm.mode())


@app.get("/health")
def health():
    try:
        with db.connection(timeout=HEALTH_DB_TIMEOUT_S) as conn:
            conn.execute("SELECT 1")
        database = "ok"
    except Exception:
        logging.exception("health check cannot reach the database")
        database = "error"
    return {"status": "ok", "llm_mode": llm.mode(),
            "commit": commit(), "db": database}


@app.post("/webhook")
def webhook(event: Event):  # not async: it waits on locks and on the LLM
    if event.tenant not in TENANTS:
        raise HTTPException(400, "unknown tenant")
    phone = normalise_phone(event.sender)
    if phone is None:
        raise HTTPException(400, "invalid phone number")
    audio = image = None
    try:
        if event.audio_base64 is not None or event.audio_mime is not None:
            audio = speech.decode(event.audio_base64, event.audio_mime)
        if event.image_base64 is not None or event.image_mime is not None:
            image = vision.decode(event.image_base64, event.image_mime)
    except ValueError as problem:
        raise HTTPException(400, str(problem)) from None
    try:
        return agent.handle_event(llm.default, event.tenant, phone, event.event_id, event.seq,
                                  event.sent_at, event.text or "", audio, speech.default,
                                  image, vision.default)
    except agent.EventIdReused:
        # never hand one customer's stored reply to another number
        raise HTTPException(409, "event_id already used for another message") from None
    except agent.StillProcessing:
        raise HTTPException(503, "this event is still being processed",
                            headers={"Retry-After": "5"}) from None


admin = APIRouter(prefix="/admin", dependencies=[Depends(approvals.check_admin_token)])


class NewPolicy(BaseModel):
    tenant: str
    body: str = Field(min_length=1, max_length=20000, pattern=NO_NUL)
    rules: dict
    effective_from: AwareDatetime
    created_by: Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=80, pattern=NO_NUL)]


def known_tenant(tenant):
    if tenant not in TENANTS:
        raise HTTPException(400, "unknown tenant")


@admin.post("/policies")
def new_policy(policy: NewPolicy):
    known_tenant(policy.tenant)
    try:
        policies.check_rules(policy.rules)
    except ValueError as problem:
        raise HTTPException(400, str(problem)) from None
    version = policies.add_policy(policy.tenant, policy.body, policy.effective_from,
                                  f"human:{policy.created_by}", policy.rules)
    return {"tenant": policy.tenant, "version": version}


@admin.get("/policies/{tenant}")
def policy_versions(tenant: str):
    known_tenant(tenant)
    return policies.list_versions(tenant)


@admin.get("/audit/event/{tenant}/{event_id:path}")  # an event_id may hold a slash
def audit_event(tenant: str, event_id: str):
    known_tenant(tenant)
    trail = None if "\x00" in event_id else audit.event_trail(tenant, event_id)
    if trail is None:
        raise HTTPException(404, "no such event")
    return trail


@admin.get("/audit/action/{action_id}")
def audit_action(action_id: approvals.ActionId):
    trail = audit.action_trail(action_id)
    if trail is None:
        raise HTTPException(404, "no such action")
    return trail


@admin.get("/actions")
def unfinished_actions(tenant: str | None = None, state: str | None = None):
    if tenant is not None:
        known_tenant(tenant)
    if state is not None and state not in actions.UNFINISHED:
        raise HTTPException(400, "state must be one of: " + ", ".join(actions.UNFINISHED))
    return actions.open_actions(tenant, state)


@admin.get("/metrics")
def tenant_metrics(window: str = "24h"):
    found = re.fullmatch(r"([1-9][0-9]{0,3})([mhd])", window)
    seconds = int(found[1]) * WINDOW_UNIT_S[found[2]] if found else 0
    if not 0 < seconds <= 90 * 86400:
        raise HTTPException(400, "window must look like 15m, 24h or 7d, at most 90d")
    return {"window": window, "generated_at": datetime.now(timezone.utc),
            "tenants": metrics.per_tenant(seconds), "alerts": alerts.open_alerts()}


app.include_router(admin)
