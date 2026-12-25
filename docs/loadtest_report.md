# Load test report

Written by `loadtest/run.py`. Each run starts from a fresh database and a freshly started mock
payment provider, sends 50 webhook messages at the same moment (real orders from data/orders.csv),
has two approvers approve every waiting refund at the same moment, and waits for the refunds to
settle. There is one section for each LLM_MODE.

## LLM_MODE=off

**Summary:** PASS, 9 of 9 checks. 50 messages at once: p50 169 ms, p95 360 ms, max 389 ms. 40 of 40 messages were read by the rules, 0 by a model. Cost per message USD 0.000000.

Run e759d3d9 on 2026-12-25 15:42 +0600 against http://127.0.0.1:8000.

### What was sent

- 50 messages in flight at once: 40 different ones from 37 customers, and 10 exact copies of some of them.
- Of the different ones: 7 address, 9 cancel, 14 refund, 10 status.
- 3 customers' seq 2 was sent 0.2 s before their seq 1.
- Then both approvers approved each of the 18 waiting refunds at once.

### Counts

- Outcomes: address_changed: 4, address_not_allowed: 3, cancel_not_allowed: 2, cancelled: 7, order_status: 10, refund_pending_approval: 14.
- Refunds: 20, of which 18 needed approval. Provider records: 20.

### Latency of POST /webhook

p50 169 ms, p95 360 ms, max 389 ms (measured by the sender).

### Checks

| Check | Result | Seen |
|---|---|---|
| No 5xx for an original, no lost request; a copy may get 503 with Retry-After | PASS | HTTP 200: 69, HTTP 409: 18 |
| Each event_id has exactly one decision audit row | PASS | 40 decision rows for 40 event_ids |
| Duplicates got duplicate=true and the same reply, or 503 with Retry-After | PASS | 10 of 10 pairs right, 0 other messages wrongly marked or unanswered |
| Seq 2 that arrived first waited for seq 1 | PASS | 3 of 3 customers: seq 2 arrived first, seq 1 was decided first, neither was stale |
| Each approval race: one 200, one 409 | PASS | 18 of 18 races |
| At least 6 refunds above BDT 2,000 waited for a person | PASS | 14 of the 18 waiting refunds |
| No order has more than one live refund | PASS | 20 live refunds on 20 orders |
| The provider has at most one record per order | PASS | 20 records for 20 orders |
| Every refund ended succeeded (and paid), or stuck and listed by GET /admin/actions | PASS | succeeded: 20; settled in 168 s (limit 180 s) |

### Language model

- Messages read by: rules: 40.
- **40 of 40 messages were read by the rules, as LLM_MODE=off intends.**
- No provider was called, so the cost is zero.

## LLM_MODE=live

**Summary:** PASS, 9 of 9 checks. 50 messages at once: p50 1907 ms, p95 4298 ms, max 4566 ms. 20 of 40 messages were read by the rules, 20 by a model. Cost per message USD 0.000046.

Run ba34390a on 2026-12-25 14:44 +0600 against http://127.0.0.1:59180.

### What was sent

- 50 messages in flight at once: 40 different ones from 37 customers, and 10 exact copies of some of them.
- Of the different ones: 7 address, 9 cancel, 14 refund, 10 status.
- 3 customers' seq 2 was sent 0.2 s before their seq 1.
- Then both approvers approved each of the 18 waiting refunds at once.

### Counts

- Outcomes: address_changed: 4, address_not_allowed: 3, cancel_not_allowed: 2, cancelled: 7, order_status: 10, refund_pending_approval: 14.
- Refunds: 20, of which 18 needed approval. Provider records: 20.

### Latency of POST /webhook

p50 1907 ms, p95 4298 ms, max 4566 ms (measured by the sender).

### Checks

| Check | Result | Seen |
|---|---|---|
| No 5xx, no lost request, every webhook call answered 200 | PASS | HTTP 200: 69, HTTP 409: 18 |
| Each event_id has exactly one decision audit row | PASS | 40 decision rows for 40 event_ids |
| Duplicates got duplicate=true and the same reply | PASS | 10 of 10 pairs right, 0 other messages wrongly marked or unanswered |
| Seq 2 that arrived first waited for seq 1 | PASS | 3 of 3 customers: seq 2 arrived first, seq 1 was decided first, neither was stale |
| Each approval race: one 200, one 409 | PASS | 18 of 18 races |
| At least 6 refunds above BDT 2,000 waited for a person | PASS | 14 of the 18 waiting refunds |
| No order has more than one live refund | PASS | 20 live refunds on 20 orders |
| The provider has at most one record per order | PASS | 20 records for 20 orders |
| Every refund ended succeeded (and paid), or stuck and listed by GET /admin/actions | PASS | succeeded: 20; settled in 51 s (limit 180 s) |

### Language model

- Messages read by: llm:gemini-3.1-flash-lite: 11, llm:openai/gpt-oss-20b: 9, rules: 20.
- **20 of 40 messages fell back to the rules.**

| Provider and model | Calls ok | Calls failed | Why they failed |
|---|---|---|---|
| gemini gemini-3.1-flash-lite | 11 | 29 | HTTP 429: 22, ReadTimeout: 6, HTTP 503: 1 |
| groq openai/gpt-oss-20b | 10 | 23 | HTTP 429: 23 |

Cost from llm_calls: USD 0.002290 for 73 calls, USD 0.000046 per message. This is list price; a free tier bills nothing. Failed calls count no tokens, and a provider is skipped for 30 s after 3 failures in a minute, so it is not tried for every message.
