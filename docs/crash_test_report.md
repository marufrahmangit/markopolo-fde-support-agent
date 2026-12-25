# Crash test report

**Summary:** PASS, 3 of 3 runs passed, and the extra run that killed after the provider had paid passed. 48 refunds: 48 succeeded, 0 stuck. Most provider records for one order: 1.

Written by `loadtest/crash_test.py` on 2026-12-25 14:55 +0600. Each run wipes the test database, creates 12 refunds that are ready to send (6 approved by the rules through cancellations, 6 approved by a person), starts the mock payment provider and the app, hard-kills the app as soon as a refund is 'sending', starts it again and waits until nothing is due. To get rule-approved refunds, the test database gets one extra greenleaf policy version that lets code cancel prepaid orders.

Killing at the first 'sending' usually lands before the provider has heard of the refund (see 'Record at kill'). The extra run at the end covers the dangerous case: it kills only once the provider holds a record for a refund the app still shows as 'sending'. A refund left 'sending' is taken up again when its 30 second lease ends.

## Run 1: PASS

- What was killed: the app process (PID 20900) with Popen.kill, at 14:52:15.359297, 1.92 s after it was started.
- States at the kill: approved: 6, approved_auto: 5, sending: 1.
- Provider records at the kill: 0. Of the 1 'sending' refunds, the provider had already recorded 0.
- Restarted; nothing was due 57 s later. Final states: succeeded: 12.
- Provider records at the end: 12 for 12 orders, at most 1 per order.

| Tenant | Order | BDT | Approved by | State at kill | Record at kill | Final state | Attempts | Records at end |
|---|---|---|---|---|---|---|---|---|
| greenleaf | ORD-1001 | 820 | the rules | sending | 0 | succeeded | 2 | 1 |
| greenleaf | ORD-1005 | 820 | the rules | approved_auto | 0 | succeeded | 2 | 1 |
| greenleaf | ORD-1006 | 1020 | the rules | approved_auto | 0 | succeeded | 1 | 1 |
| greenleaf | ORD-1007 | 820 | the rules | approved_auto | 0 | succeeded | 3 | 1 |
| greenleaf | ORD-1017 | 1640 | the rules | approved_auto | 0 | succeeded | 2 | 1 |
| greenleaf | ORD-1022 | 680 | the rules | approved_auto | 0 | succeeded | 5 | 1 |
| aurora | ORD-1000 | 4350 | a person | approved | 0 | succeeded | 1 | 1 |
| aurora | ORD-1001 | 8700 | a person | approved | 0 | succeeded | 2 | 1 |
| aurora | ORD-1003 | 20400 | a person | approved | 0 | succeeded | 1 | 1 |
| bytekart | ORD-1001 | 4800 | a person | approved | 0 | succeeded | 3 | 1 |
| bytekart | ORD-1002 | 2350 | a person | approved | 0 | succeeded | 2 | 1 |
| bytekart | ORD-1006 | 2350 | a person | approved | 0 | succeeded | 1 | 1 |

## Run 2: PASS

- What was killed: the app process (PID 27136) with Popen.kill, at 14:53:19.238473, 2.06 s after it was started.
- States at the kill: approved: 6, approved_auto: 5, sending: 1.
- Provider records at the kill: 0. Of the 1 'sending' refunds, the provider had already recorded 0.
- Restarted; nothing was due 31 s later. Final states: succeeded: 12.
- Provider records at the end: 12 for 12 orders, at most 1 per order.

| Tenant | Order | BDT | Approved by | State at kill | Record at kill | Final state | Attempts | Records at end |
|---|---|---|---|---|---|---|---|---|
| greenleaf | ORD-1001 | 820 | the rules | sending | 0 | succeeded | 2 | 1 |
| greenleaf | ORD-1005 | 820 | the rules | approved_auto | 0 | succeeded | 1 | 1 |
| greenleaf | ORD-1006 | 1020 | the rules | approved_auto | 0 | succeeded | 2 | 1 |
| greenleaf | ORD-1007 | 820 | the rules | approved_auto | 0 | succeeded | 1 | 1 |
| greenleaf | ORD-1017 | 1640 | the rules | approved_auto | 0 | succeeded | 1 | 1 |
| greenleaf | ORD-1022 | 680 | the rules | approved_auto | 0 | succeeded | 2 | 1 |
| aurora | ORD-1000 | 4350 | a person | approved | 0 | succeeded | 1 | 1 |
| aurora | ORD-1001 | 8700 | a person | approved | 0 | succeeded | 1 | 1 |
| aurora | ORD-1003 | 20400 | a person | approved | 0 | succeeded | 1 | 1 |
| bytekart | ORD-1001 | 4800 | a person | approved | 0 | succeeded | 1 | 1 |
| bytekart | ORD-1002 | 2350 | a person | approved | 0 | succeeded | 2 | 1 |
| bytekart | ORD-1006 | 2350 | a person | approved | 0 | succeeded | 2 | 1 |

## Run 3: PASS

- What was killed: the app process (PID 10464) with Popen.kill, at 14:53:56.443354, 1.88 s after it was started.
- States at the kill: approved: 6, approved_auto: 5, sending: 1.
- Provider records at the kill: 0. Of the 1 'sending' refunds, the provider had already recorded 0.
- Restarted; nothing was due 35 s later. Final states: succeeded: 12.
- Provider records at the end: 12 for 12 orders, at most 1 per order.

| Tenant | Order | BDT | Approved by | State at kill | Record at kill | Final state | Attempts | Records at end |
|---|---|---|---|---|---|---|---|---|
| greenleaf | ORD-1001 | 820 | the rules | sending | 0 | succeeded | 3 | 1 |
| greenleaf | ORD-1005 | 820 | the rules | approved_auto | 0 | succeeded | 1 | 1 |
| greenleaf | ORD-1006 | 1020 | the rules | approved_auto | 0 | succeeded | 2 | 1 |
| greenleaf | ORD-1007 | 820 | the rules | approved_auto | 0 | succeeded | 1 | 1 |
| greenleaf | ORD-1017 | 1640 | the rules | approved_auto | 0 | succeeded | 1 | 1 |
| greenleaf | ORD-1022 | 680 | the rules | approved_auto | 0 | succeeded | 1 | 1 |
| aurora | ORD-1000 | 4350 | a person | approved | 0 | succeeded | 1 | 1 |
| aurora | ORD-1001 | 8700 | a person | approved | 0 | succeeded | 2 | 1 |
| aurora | ORD-1003 | 20400 | a person | approved | 0 | succeeded | 3 | 1 |
| bytekart | ORD-1001 | 4800 | a person | approved | 0 | succeeded | 1 | 1 |
| bytekart | ORD-1002 | 2350 | a person | approved | 0 | succeeded | 1 | 1 |
| bytekart | ORD-1006 | 2350 | a person | approved | 0 | succeeded | 2 | 1 |

## Extra run, killed after the provider had paid: PASS

- What was killed: the app process (PID 29756) with Popen.kill, at 14:54:39.518267, 3.66 s after it was started.
- States at the kill: approved: 6, approved_auto: 5, sending: 1.
- Provider records at the kill: 1. Of the 1 'sending' refunds, the provider had already recorded 1.
- Restarted; nothing was due 44 s later. Final states: succeeded: 12.
- Provider records at the end: 12 for 12 orders, at most 1 per order.

| Tenant | Order | BDT | Approved by | State at kill | Record at kill | Final state | Attempts | Records at end |
|---|---|---|---|---|---|---|---|---|
| greenleaf | ORD-1001 | 820 | the rules | sending | 1 | succeeded | 2 | 1 |
| greenleaf | ORD-1005 | 820 | the rules | approved_auto | 0 | succeeded | 2 | 1 |
| greenleaf | ORD-1006 | 1020 | the rules | approved_auto | 0 | succeeded | 2 | 1 |
| greenleaf | ORD-1007 | 820 | the rules | approved_auto | 0 | succeeded | 2 | 1 |
| greenleaf | ORD-1017 | 1640 | the rules | approved_auto | 0 | succeeded | 2 | 1 |
| greenleaf | ORD-1022 | 680 | the rules | approved_auto | 0 | succeeded | 2 | 1 |
| aurora | ORD-1000 | 4350 | a person | approved | 0 | succeeded | 1 | 1 |
| aurora | ORD-1001 | 8700 | a person | approved | 0 | succeeded | 1 | 1 |
| aurora | ORD-1003 | 20400 | a person | approved | 0 | succeeded | 1 | 1 |
| bytekart | ORD-1001 | 4800 | a person | approved | 0 | succeeded | 3 | 1 |
| bytekart | ORD-1002 | 2350 | a person | approved | 0 | succeeded | 1 | 1 |
| bytekart | ORD-1006 | 2350 | a person | approved | 0 | succeeded | 2 | 1 |
