# Postmortem: customers refunded twice on 18 Dec 2026

**Summary.** Between 02:02 and 02:27 (Dhaka time) on 18 December, the old refund worker paid **12 refunds twice**. Customers received **BDT 16,510** more than they were owed. That night 60 orders were refunded, and 72 payment requests reached the provider. Finance found the problem later that day. No alert fired.

## Which orders, and how much

- **Retried after a timeout (7 orders, BDT 8,860):** ORD-3004 (820), ORD-3013 (1,600), ORD-3022 (1,450), ORD-3031 (1,900), ORD-3040 (820), ORD-3049 (820), ORD-3058 (1,450)
- **Paid by both workers (5 orders, BDT 7,650):** ORD-3007 (1,900), ORD-3020 (1,600), ORD-3033 (1,900), ORD-3046 (1,600), ORD-3059 (650)
- **Total: 12 orders, BDT 16,510 refunded twice.**

## Root causes

1. **A retry after a timeout paid again (7 orders).** The worker waited 5 seconds for the payment provider. When a request ran past that, it sent the refund again straight away. The provider takes about 8 seconds on slow requests, but it still completes them, so both requests paid. The requests had no idempotency key, so the provider couldn't tell the second one was a repeat. For example, ORD-3004 timed out at 02:02:46, was retried at 02:02:47, and the provider completed both.
2. **The queue handed the same message to the second worker (5 orders).** A message stays hidden from other workers for 30 seconds. Five times the AI model took 41 seconds to answer, and the worker couldn't extend that time. The message reappeared, the other worker paid it, and then the first worker paid it too. Messages m507, m520, m533, m546 and m559 were each paid twice this way.
3. **Nothing checked whether the order was already refunded.** The refund wasn't saved anywhere before the money moved. Neither worker asked the provider whether the refund already existed. One order could be refunded any number of times.
4. **Contributing factors:** the AI call sat between "read the message" and "pay", and it had no time limit. All 12 refunds were under BDT 2,000, so they were paid without a person checking. No alert compared the provider's records with ours.

## Immediate fix (the same day)

- Pause the refund worker. Refunds wait in the queue without being paid.
- Ask the provider for every refund since 18 Dec and confirm the 12 duplicates above. Finance decides with the client whether to recover the money or write it off. We don't take money back from customers automatically.
- Hotfix before restarting: send an idempotency key with every payment, and on a timeout ask the provider whether the refund exists before trying again. Set a time limit on the AI call, and raise the queue's hidden time above the longest possible processing time.

## The change that stops it happening again

- **Save the refund before paying.** The database allows one live refund per order. The worker saves "sending" before it calls the provider and uses the same idempotency key on every attempt.
- **A timeout means "unknown", not "failed".** The worker asks the provider whether the refund went through. It pays again only if the provider has no record.
- **Keep the AI out of the payment path.** The model reads the message and code makes the decision. A separate worker with a lease does the paying, so a slow model can't cause a second payment.
- **Watch for it.** A daily check compares the provider's records with ours and alerts on any order refunded more than once. Tests in CI simulate timeouts, delayed answers and crashed workers.

Our new service does all of these. The crash and load tests in `docs/` show one provider record per order every time.
