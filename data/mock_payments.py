"""Client's payment provider (mock). Run: python3 mock_payments.py  (port 9000, or set PORT).
POST /refund  JSON {tenant, order_id, amount_bdt}, optional header Idempotency-Key
GET  /refunds?tenant=..&order_id=..
It is as unreliable as the real one."""
import json, os, random, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
LOCK, DONE, KEYS = threading.Lock(), [], {}

class H(BaseHTTPRequestHandler):
    def send(self, code, body):
        data = json.dumps(body).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        u = urlparse(self.path)
        if u.path != "/refunds":
            return self.send(404, {"error": "not found"})
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        with LOCK:
            rows = [r for r in DONE if all(r.get(k) == v for k, v in q.items())]
        self.send(200, {"refunds": rows})

    def do_POST(self):
        if self.path != "/refund":
            return self.send(404, {"error": "not found"})
        try:
            b = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            rec = {"tenant": str(b["tenant"]), "order_id": str(b["order_id"]), "amount_bdt": int(b["amount_bdt"])}
        except (ValueError, KeyError, TypeError):
            return self.send(400, {"error": "bad request"})
        roll = random.random()
        if roll < 0.10:
            return self.send(429, {"error": "slow down"})
        if roll < 0.25:
            return self.send(500, {"error": "failed, nothing refunded"})
        key = self.headers.get("Idempotency-Key")
        with LOCK:
            if key and key in KEYS:
                old = KEYS[key]
                if any(old[k] != rec[k] for k in rec):
                    return self.send(409, {"error": "key reused with different body"})
                return self.send(200, old)
            rec["refund_id"] = uuid.uuid4().hex
            DONE.append(rec)
            if key:
                KEYS[key] = rec
        if roll < 0.45:
            time.sleep(12)  # money has moved, but the answer is late
        self.send(200, rec)

ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 9000))), H).serve_forever()
