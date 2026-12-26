# Support agent for Aurora, ByteKart and GreenLeaf

A webhook that answers customers' order messages in Bangla, English and Banglish.
It looks up, cancels and changes orders, files refund requests and hands over to a person.
The model only reads the message; code decides what happens, and money moves at most once.

- Live: https://fde-support-app.onrender.com/ (start here: links and a curl example)
- `/health`, and `POST /webhook`, which takes one line of [events.jsonl](data/events.jsonl)
- Approver page: https://fde-support-app.onrender.com/approve (needs the approver token)
- Operations dashboard: https://fde-support-app.onrender.com/dashboard (needs the admin token;
  the same numbers as JSON from `GET /admin/metrics?window=24h`)
- Video walkthrough (5 min): https://drive.google.com/file/d/1KjybCKSt-Z-0_0nVJDq-YKLj2w2j2X1Q/view?usp=sharing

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
| Bonus: generated attacks | [redteam.py](eval/redteam.py), run by [ci.yml](.github/workflows/ci.yml) with a new seed each time | [redteam_report.md](docs/redteam_report.md) |
| Bonus: per-brand dashboard with alerts | [metrics.py](app/metrics.py) (numbers and `/dashboard`), [alerts.py](app/alerts.py) (checked every 60 s; optional `ALERT_WEBHOOK_URL`) | [test_metrics.py](tests/test_metrics.py) |
| Bonus: voice notes (Bangla, Banglish, English) | `audio_base64` and `audio_mime` on `POST /webhook`; [speech.py](app/speech.py) (Groq Whisper, then Gemini), [spoken_ids.py](app/spoken_ids.py) (spoken order numbers); cancel and address change need a typed confirmation ([actions.py](app/actions.py)); [send_voice.py](eval/send_voice.py) posts a file | [test_voice.py](tests/test_voice.py), [voice_check.md](docs/voice_check.md) (real recordings, before and after) |
| Bonus: damage photo check | `image_base64` and `image_mime` on `POST /webhook`; [vision.py](app/vision.py) (Gemini, advice only); linking to a refund in `_photo_message` in [actions.py](app/actions.py); shown on `/approve` ([approvals.py](app/approvals.py)); [send_photo.py](eval/send_photo.py) posts a file | [test_photos.py](tests/test_photos.py) (fake model); [photo_check.md](docs/photo_check.md) (three photos with the real model) |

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
- **A refund asked for in chat always goes to a person in v1.** The data has no delivery dates, and
  a damage photo is only something for that person to look at. Only refunds that follow an allowed cancellation can be automatic
  (up to BDT 2,000).
- **The policy is the one in effect at the message's `sent_at`**, not at processing time.
- **A repeated `seq` is treated as possibly out of order** (e07 and e09 both say `seq` 1): the
  later one is still answered, but changes nothing.
- **A stuck refund stays live.** It blocks a second refund of that order until a person presses
  "Check again", which asks the provider before paying.

## Reports

- [Order clean-up](docs/orders_report.md)
- [Evaluation](docs/eval_report.md)
- [Red team](docs/redteam_report.md)
- [Load test](docs/loadtest_report.md)
- [Crash test](docs/crash_test_report.md)
- [Incident postmortem](docs/postmortem.md)
- [Live replay](docs/live_replay.txt)
- [Rollback proof](docs/rollback_proof.md)

## Part B

- [Architecture for 200 brands](docs/architecture.md)
- [Code review of pr/refund.py](docs/code_review.md)
- [Team plan](docs/team_plan.md)
- [Message to the head of operations](docs/client_message.md)

## Not built yet and known limits

- One approver token covers all brands; the approver's name is typed, not verified.
- The mock payment provider keeps records in memory, so a restart loses them.
- Free Render services sleep after 15 minutes; a scheduled workflow pings them. The free instance
  hours do not cover two services all month (see [infra/README.md](infra/README.md)).
- Groq free tier allows 100 requests a day; CI and test runs often use it up, so when Gemini also
  times out, the keyword rules answer (the outcome stayed correct in eval case
  failure-gemini-down-status). Groq as fallback was verified live on 25 Dec (live provider test, llm
  check, live red team). A paid key removes this.
- Voice: 2 of 3 real recordings read correctly; a misheard order number led to "order not found",
  never a wrong action ([voice_check.md](docs/voice_check.md)).
- Bangla speech-to-text is not reliable. In [voice_check.md](docs/voice_check.md) Whisper first
  read 2003 as 2603, wrote Banglish speech in Urdu script, and heard "ORD" as "over the". A prompt
  and a retry fixed the last two; 2003 is still read as 2603. A misread number gives "not found" or
  "which order?", but one misread into another of the customer's own orders would be answered as
  that order.
- A voice note cannot cancel an order or change an address: the customer has to type it to confirm.
  Audio is sent to Groq or Google to be transcribed; only its hash, size and transcript are stored.
- Spoken order numbers are rewritten only after a listed prefix and when exactly four digits follow.
- The AI photo check is advice only: it never approves, rejects or changes a refund. It can be
  wrong, and it cannot tell a real photo of this order from any other picture. It has been tried on
  three photos only, once each ([photo_check.md](docs/photo_check.md)).
- The photo check runs inside the webhook call, so a slow vision call can make that reply take up to
  15 s.
- One photo per refund; a later one replaces it. A message with a photo does nothing but add to a
  refund claim or ask for a person.
- Photos are stored in the database with no expiry, and are sent to Google to be checked.
- Alerts are checked inside the app, so none is raised while it is down or asleep. A webhook call
  that fails is not retried; the alert still shows on the dashboard.

## AI tools used and where they were wrong

**Tools**
- **Claude (claude.ai, Claude Opus 5.5):** planning, reviewing every step against the brief, writing the prompts for Claude Code, the postmortem and the Part B documents.
- **Claude Code:** wrote the code, with Sonnet 5.6 for most steps and Opus 5.6 for the refund worker, approvals and crash recovery.
- **Gemini 3.1 Flash-Lite and Groq `openai/gpt-oss-20b`:** inside the running service, to read messages and word policy answers. Voice notes are transcribed by Groq `whisper-large-v3`, or by Gemini if that fails. Gemini looks at damage photos, for the approver only.

I reviewed every step before moving on. These are the places where an AI got it wrong, and how each was caught.

1. **The models invented facts in replies.** Gemini told a customer a pending refund had "already been processed", and told the e08 sender about a store policy that doesn't exist. Groq once answered a customer with the single word "human". *Caught by* running the sample messages against the real models. *Fix:* every action reply now comes from a template. The model only words answers to return and policy questions, and code checks those before sending.
2. **My first spec sent every refund request to a person, even for unpaid cash-on-delivery orders.** Sample e07 would have queued a refund for money nobody paid. *Caught by* Claude Code, which flagged it. *Fix:* code now answers "nothing was paid" for those orders.
3. **"One open handover per customer" wasn't enforced.** Claude Code relied on the idempotency key, so a second request for a human opened a second ticket. *Caught in* my code review. *Fix:* a database rule now allows one open handover per customer.
4. **A later step overwrote a safety rule.** Claude Code replaced the strict rule in `CLAUDE.md` (the model words only policy answers) with a looser sentence from an earlier instruction. *Caught in* review. *Fix:* restored.
5. **A slow earlier message could be skipped.** The first ordering design waited only 2 seconds for an earlier message, so a slow "cancel" could be marked out of date. *Caught in* review. *Fix:* if the earlier message has already arrived, the service waits for it, up to 20 seconds.
6. **A retried duplicate could be lost.** A duplicate that arrived while the original was still running got HTTP 200 "working on it", so a sender could stop retrying. *Caught by* Claude Code, which flagged it. *Fix:* it now gets 503 with `Retry-After`.
7. **The keyword fallback misread the language.** It took one word, "taka", as a sign of Banglish and answered an English message in Banglish. *Caught by* the evaluation. *Fix:* it now needs two Banglish words.
8. **CI uploaded an old evaluation report** as the new one. *Caught by* reading the first CI run. *Fix:* the workflow uploads only the report the run wrote.
9. **Claude added two subtotals wrongly in the postmortem draft** (BDT 8,960 and 7,550 instead of 8,860 and 7,650). *Caught by* re-adding them against the log before sending.
10. **Claude Code reported the photo tests passing, but they depended on a value in my local `.env`;** CI has none, so the release was blocked. *Caught by* CI. *Fix:* the tests set their own value.
11. **Claude (chat) wrote a Whisper hint that named two of the test order numbers,** which could make the voice results look better than they are. *Caught by* Claude Code, which flagged it. *Fix:* a neutral hint, and the results were re-run honestly.
