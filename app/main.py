"""FastAPI application entry point and HTTP routes."""
import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import AwareDatetime, BaseModel, Field

from app import agent, approvals, llm, refunds
from app.orders import TENANTS, normalise_phone

WORKER_EVERY_S = 1
NO_NUL = r"^[^\x00]*$"  # Postgres text cannot hold that character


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
    stop = threading.Event()
    worker = threading.Thread(target=background, args=(stop,), daemon=True)
    worker.start()
    yield
    stop.set()
    worker.join(timeout=2 * refunds.TIMEOUT_S + 1)  # let the attempt in progress finish


app = FastAPI(lifespan=lifespan)
app.include_router(approvals.router)


class Event(BaseModel):
    event_id: str = Field(min_length=1, max_length=64, pattern=NO_NUL)
    tenant: str
    sender: str = Field(alias="from")
    seq: int = Field(ge=1, le=2**31 - 1)
    sent_at: AwareDatetime
    text: str = Field(max_length=2000, pattern=NO_NUL)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/webhook")
def webhook(event: Event):  # not async: it waits on locks and on the LLM
    if event.tenant not in TENANTS:
        raise HTTPException(400, "unknown tenant")
    phone = normalise_phone(event.sender)
    if phone is None:
        raise HTTPException(400, "invalid phone number")
    try:
        return agent.handle_event(llm.default, event.tenant, phone, event.event_id, event.seq,
                                  event.sent_at, event.text)
    except agent.EventIdReused:
        # never hand one customer's stored reply to another number
        raise HTTPException(409, "event_id already used by another sender") from None
