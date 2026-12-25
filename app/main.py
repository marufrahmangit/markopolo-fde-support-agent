"""FastAPI application entry point and HTTP routes."""
from fastapi import FastAPI, HTTPException
from pydantic import AwareDatetime, BaseModel, Field

from app import agent, llm
from app.orders import normalise_phone

TENANTS = {"aurora", "bytekart", "greenleaf"}
NO_NUL = r"^[^\x00]*$"  # Postgres text cannot hold that character

app = FastAPI()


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
