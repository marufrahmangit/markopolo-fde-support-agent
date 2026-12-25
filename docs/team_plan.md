# Team plan: two junior engineers, two weeks

**Goal:** take v1 from a safe demo to live use with the client's support team, one brand first, then all three.

## Who does what

**Junior engineer 1: the approver and support-team experience**
- Week 1: per-brand approver logins (replacing the shared token); the order, message and any photo on the approval page; a handover queue where staff see and close chats.
- Week 2: email or Slack alerts when a refund over BDT 2,000 or a stuck refund is waiting; brand and policy version on every approval.

**Junior engineer 2: the channel and operations**
- Week 1: connect the client's real messaging channel, send replies through its API, and map its message IDs to our `event_id` and `seq`.
- Week 2: a per-brand dashboard (cost, latency, fallbacks, pending approvals) with alerts, and a daily job that compares the provider's refunds with ours and alerts on any order refunded twice.

**Me**
- Production payment integration and the refund worker. I own anything that moves money.
- On site with the support team: turn real (anonymised) messages into evaluation cases, and agree each brand's policy rules with the head of operations.
- Review every pull request, and run the rollout: shadow mode for one brand, then live, then all three.

## What we will not build in these two weeks
- Automatic refunds decided by the model. Refund requests from chat keep going to a person until we have delivery dates and photo checks.
- Voice messages and photo checking by a model. These come after the channel works.
- Writing changes back into the client's order system. Cancellations and address changes stay in our database and are sent to their team, until we have API access and a rollback plan.

## How I check their work
- **Small pull requests,** one feature each, so I can review each one the same day.
- **A checklist on every review:** tenant in every query; no secrets in code or logs; an idempotency key and audit row for every action; no swallowed errors; new tests and evaluation cases.
- **CI must pass,** including the safety cases, before I review.
- **We pair on day 1,** then a 15-minute demo every second day catches wrong turns early.
- **Anything touching money, tenant isolation or the model's prompts** gets a second look from me, line by line, and a run against the full evaluation.
