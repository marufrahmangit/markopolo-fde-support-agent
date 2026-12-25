# Team plan: two junior engineers, two weeks

**Goal:** take v1 from a safe demo to running live with the client's support team on real messages, starting with one brand and then all three.

## Who does what

**Junior engineer 1: the approver and support-team experience**
- Week 1:
  - per-brand approver logins, replacing the shared token
  - show the order, the customer's message and any photo on the approval page
  - a "handovers" queue so support staff can see and close chats handed to a person
- Week 2:
  - notify approvers (email or Slack) when a refund over BDT 2,000 or a stuck refund is waiting
  - add the brand name and policy version to every approval

**Junior engineer 2: the channel and operations**
- Week 1:
  - connect the client's real messaging channel
  - send replies through the channel's API
  - map their message IDs to our `event_id` and `seq`
- Week 2:
  - the dashboard per brand: cost, latency, fallbacks, pending approvals
  - alerts
  - the daily job that compares the provider's refunds with ours and alerts on any order refunded twice

**Me**
- Production payment integration and the refund worker. I own anything that moves money.
- On site with the support team: collect real messages, anonymise them and add them to the evaluation. Agree each brand's policy rules with the head of operations.
- Review every pull request, and run the rollout: shadow mode for one brand, then live, then all three.

## What we will not build in these two weeks
- Automatic refunds decided by the model. Refund requests from chat keep going to a person until we have delivery dates and photo checks.
- Voice messages and photo checking by a model. These come after the channel works.
- Writing changes back into the client's order system. Cancellations and address changes stay in our database and are sent to their team, until we have API access and a rollback plan.
- More languages, a mobile app, or training our own model.

## How I check their work
- **Small pull requests,** one feature each, so I can review each one the same day.
- **A checklist on every review:**
  - the tenant is in every query
  - no secrets in code or logs
  - every action has an idempotency key and an audit row
  - errors are handled, never silently swallowed
  - each change adds tests and evaluation cases
- **CI must pass,** including the safety cases, before I review.
- **We pair on day 1** to walk the codebase. A 15-minute demo every second day catches wrong turns early.
- **Anything touching money, tenant isolation or the model's prompts** gets a second look from me, line by line, and a run against the full evaluation.
