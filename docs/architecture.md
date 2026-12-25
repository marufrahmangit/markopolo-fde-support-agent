# Architecture: from 3 brands to 200 brands and 1 million messages a day

One million messages a day averages about 12 a second. Evening and sale-day peaks are likely 5 to 10 times that, so we design for **100 messages a second**. The rules from v1 stay the same: **the model reads, code decides, and money moves only through a recorded, idempotent refund**.

```mermaid
flowchart LR
    C[Customers<br/>WhatsApp / Messenger / web] --> I[Ingress API<br/>validate, save event once]
    I --> Q[(Queue<br/>partitioned by brand + customer)]
    Q --> W[Message workers<br/>1. model reads the message<br/>2. code decides, in one DB transaction<br/>3. reply: template or checked model answer]
    W --> L{{Model gateway<br/>Flash-Lite main, second provider fallback,<br/>rules if both down, per-brand budget}}
    W --> DB[(Postgres<br/>tenant on every row + row-level security<br/>orders, policies, actions, audit)]
    W --> O[Channel sender<br/>delivers the reply]
    DB --> RW[Refund workers<br/>outbox, lease, idempotency key,<br/>check provider before retry]
    RW --> P[Payment provider]
    A[Approver app<br/>per-brand logins] --> DB
    DB --> M[Monitoring<br/>metrics per brand, alerts,<br/>daily provider reconciliation]
```

## Data isolation
- Every table carries `tenant`, and every query filters by tenant and, for customer data, the customer's phone. That's how v1 works today.
- **Second wall:** Postgres row-level security. Each transaction sets `app.tenant`, and the database itself refuses rows from another brand, even if a query forgets the filter.
- The model only ever sees one message, one brand's policy and one customer's facts. Caches, logs and metrics are keyed by tenant.
- Approvers get per-brand accounts, replacing v1's single shared token.
- A very large brand can move to its own database later without code changes, because tenant routing lives in one place.

## Queues and ordering
- **Ingress does little:** it validates, saves the event once (unique on brand + event ID), and puts it on the queue. The reply goes out through the channel's API, not in the webhook response, so a slow model never holds a connection open.
- **The queue is partitioned by brand + customer** (Kafka/Redpanda key, or SQS FIFO message group). One customer's messages are handled in order, and thousands of customers in parallel. The per-conversation row lock from v1 stays as a safety net.
- **Duplicates and redelivery are harmless:** the event row and the action's idempotency key make processing safe to repeat. A message that fails 5 times goes to a dead-letter queue and is handed to a person.
- **Refunds have their own outbox and workers,** so a slow model can never cause a second payment (the cause of the 18 Dec incident).

## Model choice and monthly cost
- **Reading messages:** a Flash-Lite-class model (Gemini 3.1 Flash-Lite today) with a second provider as fallback and rules as a last resort.
- **Replies:** templates for every action. The model words only policy answers, and code checks them.
- **Cost:** the live evaluation measured **USD 0.000148 per message** at list price. At 30 million messages a month, that's about **USD 4,500 a month** for models. Caching policy answers per brand and policy version should cut that further.
- **Infrastructure, rough estimate:** managed Postgres with a read replica, USD 1,000–1,500; queue, USD 200–400; app and workers, USD 500–800. Total **about USD 6,000–7,500 a month**, or under USD 0.00025 per message.
- **Guardrails:** each brand gets a model budget, and an alert fires at 80%.

## Monitoring
- **Per brand:** messages, p95 latency, model fallback rate, guard rejections, handover rate, cost per message.
- **Refunds:** pending approvals and their age, stuck refunds, provider error rate.
- **Alerts:**
  - any stuck refund
  - any order with more than one provider refund, from a daily reconciliation against the provider
  - provider error rate above 20% for 5 minutes
  - p95 latency over 10 seconds
  - a brand over budget
- **Tracing:** one trace per event ID across ingress, workers and refunds. The audit table, split by month, answers "who decided this, from what, and when".

## Rollback
- **CI gate:** the evaluation runs on every change. Any safety failure blocks the release. Each brand gets its own golden test set.
- **Canary release:** 5% of brands first, with automatic rollback if error rate, latency or handover rate gets worse. v1 already rolls back automatically when its smoke test fails.
- **Database changes are expand-then-contract,** so old code still runs after a rollback.
- **Prompts, model IDs and policies are versioned data,** rolled back without a redeploy. Policies already work this way.

## The two choices I'm least sure about
1. **Ordering through queue partitions.** It keeps one customer's messages in order. But a slow model call blocks that customer's later messages, and a few very busy customers could overload one partition. The alternative is to order only state-changing actions (cancel, address change, refund) and answer read-only messages in parallel. I'd test both with real traffic.
2. **One shared Postgres for all 200 brands.** It's simple to run and cheap. But a single large brand can slow the others down, and one bad query affects everyone. A database per large brand limits the damage and costs more to operate. I'd start shared, with row-level security, and move brands out when the numbers say so.
