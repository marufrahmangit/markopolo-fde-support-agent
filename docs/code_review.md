# Code review: `pr/refund.py` ("Add refund endpoint")

**Verdict: request changes.** Thanks for picking this up. The approval limit is a good start. I can't approve it yet, though. As written it can refund a customer twice, refund another brand's order, or tell a customer they were refunded when no money moved. Last month's incident came from exactly these mistakes. The comments are ordered from most to least serious. Happy to pair on the fix.

## Critical: these lose money or leak data

1. **It marks the order refunded even when every payment attempt failed.** If all 3 attempts fail, the loop ends, and the code still runs the `UPDATE ... 'refunded'` and returns `{"status": "ok"}`. The customer is told they're refunded and gets nothing. Only mark it refunded after the provider confirms, and return a failure or pending state otherwise.

2. **The retries can pay twice.** A timeout or dropped connection doesn't mean the refund failed. The provider may have paid and answered late. The loop then sends the same refund again with no `Idempotency-Key`, which is exactly how 12 customers were paid twice on 18 Dec. Fix:
   - send one `Idempotency-Key` per refund, the same on every attempt
   - before retrying, call `GET /refunds` to see if it already went through
   - set a timeout on `requests.post` (there is none now, so it can hang forever)

3. **Queries ignore the brand.** `WHERE order_id = ...` has no tenant. Order IDs repeat across brands: ORD-2001 exists in both Aurora and ByteKart. The `UPDATE` would mark every brand's ORD-2001 as refunded. That's the cross-brand bug from last month. Add `tenant` (and the customer's phone, for customer-facing calls) to every query.

4. **SQL injection.** `order_id` is pasted into the SQL with `%`, and it comes from a customer's message. `ORD-1' OR '1'='1` would update every order. Use parameters: `db.execute("... WHERE tenant = ? AND order_id = ?", (tenant, order_id))`.

5. **A live payment key is in the code and printed to the logs.** `PAY_KEY = "sk_live_..."` will end up in git history, and `print(..., PAY_KEY)` writes it to every log line. Read it from an environment variable, never log it, and rotate this key if it was ever real.

## High: wrong amounts or a bypassed approval

6. **The amount isn't checked against the order.** `row` is fetched and then never used. A caller can refund more than the order total, a negative amount, or an order that doesn't exist (`row` is `None`). Use the order's total from the database, or check `0 < amount <= total`. Use integer taka, not `float`, for money.
7. **The approval rule can be bypassed.** `approved=True` is just an argument, so any caller can skip approval. Splitting one refund into several under BDT 2,000 also skips it. Approval should be a stored decision by a named person that the refund checks, and the limit should count everything already refunded on that order.
8. **No status check.** It will refund an order that's already refunded, cancelled, or cash-on-delivery and never paid. Check the status first, and let the database allow only one live refund per order.
9. **The request doesn't match the provider's API.** The provider expects `{tenant, order_id, amount_bdt}` with a whole-number amount. This sends `{order, amount}` as a float, so every call would get a 400, and point 1 would then mark the order refunded anyway.

## Medium

10. **No audit trail.** Record who asked, who approved, the amount, the provider's refund ID and the time. `print` isn't an audit.
11. **`except Exception: pass` hides every error,** and the retries don't wait. Back off on 429/500, log the error, and stop retrying on a 4xx.
12. **A single SQLite connection shared across threads** (`check_same_thread=False`) isn't safe under load, and two concurrent calls can both refund. We use Postgres with a row lock or unique constraint for this.

## Low

13. `approved == False` → `not approved`. The hardcoded URL should come from config.
14. "Tested locally" isn't something reviewers can see. Please add tests for these cases: provider timeout, then success; three failures; repeated call for the same order; another brand's order ID; amount above the total.

If it helps, our service already handles points 1 to 3 and 6 to 11, in `app/refunds.py`, `app/actions.py` and `app/approvals.py`. It may be quicker to call those than to fix this file.
