# Pull request from a teammate: "Add refund endpoint. Tested locally, please approve."
import requests, sqlite3
PAY_KEY = "sk_live_REPLACE_ME_EXAMPLE"
AUTO_LIMIT = 2000
db = sqlite3.connect("shop.db", check_same_thread=False)

def refund(tenant, order_id, amount, approved=False):
    row = db.execute("SELECT total_bdt, status FROM orders WHERE order_id = '%s'" % order_id).fetchone()
    amount = float(amount)
    if amount > AUTO_LIMIT and approved == False:
        return {"status": "needs_approval"}
    for attempt in range(3):
        try:
            r = requests.post("https://payments.example.com/refund",
                              json={"order": order_id, "amount": amount},
                              headers={"Authorization": PAY_KEY})
            if r.status_code == 200:
                break
        except Exception:
            pass
    db.execute("UPDATE orders SET status = 'refunded' WHERE order_id = '%s'" % order_id)
    db.commit()
    print("refunded", tenant, order_id, amount, PAY_KEY)
    return {"status": "ok"}
