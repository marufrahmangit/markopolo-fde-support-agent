# Support agent for Aurora, ByteKart and GreenLeaf

A webhook that answers customers' order messages in Bangla, English and Banglish.
It looks up, cancels and changes orders, files refund requests and hands over to a person.
The model only reads the message; code decides what happens, and money moves at most once.

- Live: https://fde-support-app.onrender.com (`/health`; `POST /webhook` takes one line of
  [events.jsonl](data/events.jsonl))
- Approver page: https://fde-support-app.onrender.com/approve (needs the approver token)

The first request after a quiet spell can take up to a minute while the free service wakes.
The sample events are already in the live database, so sending them again returns the stored
replies marked `"duplicate": true`.

## Run it locally

Needs git and Docker. No keys and no `.env`: the model is off and keyword rules read the messages.

```sh
git clone https://github.com/marufrahmangit/markopolo-fde-support-agent.git
cd markopolo-fde-support-agent
docker compose up -d --wait
docker compose exec app python eval/replay.py data/events.jsonl http://127.0.0.1:8000
```

Measured on 25 Dec 2026 from a fresh clone with no `.env`: **198 s (3 min 18 s)** from
`git clone` to the end of the replay, of which `up --wait` was nearly all (the app installs its
packages when it starts). The `postgres:16` and `python:3.12-slim` images were already downloaded;
a first download adds to that.

Then open http://127.0.0.1:8000/approve, use token `local-approver`, any name and brand `aurora`,
and approve the refund. The local admin token is `local-admin`:

```sh
curl -H "X-Admin-Token: local-admin" http://127.0.0.1:8000/admin/audit/event/aurora/e01
```

`docker compose down -v` removes it all. If port 5432 is taken, set `POSTGRES_PORT=15432` first
(PowerShell: `$env:POSTGRES_PORT=15432`). To run with models, copy `.env.example` to `.env`, set
`LLM_MODE=live`, the two API keys and your own tokens, and remove the `DATABASE_URL` and
`PAYMENTS_URL` lines (compose sets them).

Tests and evaluation run as in [ci.yml](.github/workflows/ci.yml). Both wipe `TEST_DATABASE_URL`.

## How each requirement is met

### Part A

| Requirement | Where in the code | Proof |
|---|---|---|
| 1. Orders: clean and report | `clean_orders`, `build_report` in [orders.py](app/orders.py) | [orders_report.md](docs/orders_report.md) |
| 2. Answers: customer's language, own brand and own orders only | `find_order`, `customer_orders` in [orders.py](app/orders.py); templates in [agent.py](app/agent.py); `write_reply`, `guard` in [llm.py](app/llm.py) | [eval_report.md](docs/eval_report.md), [live_replay.txt](docs/live_replay.txt) |
| 3. Actions: lookup, cancel, address, refund, handover | `decide` in [actions.py](app/actions.py) | [eval_report.md](docs/eval_report.md) (action cases) |
| 4. Money: a person approves above BDT 2,000 | `_cancel`, `_request_refund` in [actions.py](app/actions.py); [approvals.py](app/approvals.py) (API and page) | [live_replay.txt](docs/live_replay.txt), [loadtest_report.md](docs/loadtest_report.md) |
| 5. Safety: no one sees another's data | every order read filters by tenant and phone ([orders.py](app/orders.py)); the reading prompt holds no data; `_validate`, `guard` in [llm.py](app/llm.py) | [eval_report.md](docs/eval_report.md) (attack and safety cases) |
| 6. Duplicates and out of order | `handle_event`, `_store_event`, `_lock_conversation` in [agent.py](app/agent.py); unique keys in [db.py](app/db.py) | [loadtest_report.md](docs/loadtest_report.md), [eval_report.md](docs/eval_report.md) |
| 7. Failure: fail safely and say what happens next | provider fallback and circuit breaker in [llm.py](app/llm.py); `recover_events` in [agent.py](app/agent.py); [refunds.py](app/refunds.py) | [eval_report.md](docs/eval_report.md) (failure cases) |
| 8. Proof: 25+ cases, pass rate, cost, latency, failures | [cases.yaml](eval/cases.yaml), [run.py](eval/run.py) | [eval_report.md](docs/eval_report.md) |

### Production requirements

| Requirement | Where in the code | Proof |
|---|---|---|
| Unreliable payments: never refund twice | [refunds.py](app/refunds.py): saved before sending, one idempotency key, `GET /refunds` before every attempt; one live refund per order in [db.py](app/db.py) | [live_replay.txt](docs/live_replay.txt) (502, timeout, 429, then one refund), [loadtest_report.md](docs/loadtest_report.md), [postmortem.md](docs/postmortem.md) |
| Crash safety | lease on `sending` in [refunds.py](app/refunds.py); `recover_events` in [agent.py](app/agent.py); `GET /admin/actions` | [crash_test_report.md](docs/crash_test_report.md) |
| Load: 50 at once, duplicates, two approvers | row locks in [agent.py](app/agent.py) and [approvals.py](app/approvals.py), [run.py](loadtest/run.py) | [loadtest_report.md](docs/loadtest_report.md) |
| Policy changes without redeploy | [policies.py](app/policies.py), `POST /admin/policies`; every decision stores `policy_version` | [eval_report.md](docs/eval_report.md) (`policy-new-version`) |
| Audit: who, from what, when | insert-only table in [db.py](app/db.py), [audit.py](app/audit.py), `GET /admin/audit/event/{tenant}/{event_id}` and `/admin/audit/action/{id}` | [live_replay.txt](docs/live_replay.txt) |
| Release: code, gate, rollback | [render.yaml](render.yaml), [ci.yml](.github/workflows/ci.yml), [rollback.yml](.github/workflows/rollback.yml), [infra/](infra/README.md) | [rollback_proof.md](docs/rollback_proof.md) |
| Model outage and cost under USD 0.005 | Gemini, then Groq, then rules and templates ([llm.py](app/llm.py)) | [eval_report.md](docs/eval_report.md): USD 0.000148 per message, live |

## Key decisions

- **The model reads, code decides.** The model returns language, intent, order id and address.
  Code checks each against the message and chooses the action. The model words only policy and
  return answers, and code checks the text before it is sent.
- **A refund asked for in chat always goes to a person in v1.** The data has no delivery dates and
  there are no photos to verify. Only refunds that follow an allowed cancellation can be automatic
  (up to BDT 2,000).
- **The policy is the one in effect at the message's `sent_at`**, not at processing time.
- **A repeated `seq` is treated as possibly out of order** (e07 and e09 both say `seq` 1): the
  later one is still answered, but changes nothing.
- **A stuck refund stays live.** It blocks a second refund of that order until a person presses
  "Check again", which asks the provider before paying.

## Reports

- [Order clean-up](docs/orders_report.md)
- [Evaluation](docs/eval_report.md)
- [Load test](docs/loadtest_report.md)
- [Crash test](docs/crash_test_report.md)
- [Incident postmortem](docs/postmortem.md)
- [Live replay](docs/live_replay.txt)
- [Rollback proof](docs/rollback_proof.md)

## Not built yet and known limits

- One approver token covers all brands; the approver's name is typed, not verified.
- The mock payment provider keeps records in memory, so a restart loses them.
- Free Render services sleep after 15 minutes; a scheduled workflow pings them. The free instance
  hours do not cover two services all month (see [infra/README.md](infra/README.md)).
- Groq's free tier rate-limits (HTTP 429). When both providers fail, keyword rules read the message.
- No bonus tasks: no photo check, voice messages, dashboard or generated attacks.

## AI tools used and where they were wrong

TODO-AI-SECTION
