"""Post one damage photo to a running app and print what was answered and what the check saw.

    python eval/send_photo.py FILE --tenant aurora --phone +8801711000001 --seq 2 \\
        --base-url http://127.0.0.1:8000

With ADMIN_TOKEN set (environment or .env) it also prints the photo check from the audit log.
"""
import argparse
import base64
import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path

import httpx
from dotenv import load_dotenv

MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file", type=Path)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--phone", required=True)
    parser.add_argument("--seq", type=int, required=True)
    parser.add_argument("--base-url", required=True)
    args = parser.parse_args()
    if args.file.suffix.lower() not in MIME:
        sys.exit("the file must be one of: " + ", ".join(MIME))
    sys.stdout.reconfigure(encoding="utf-8")  # replies can be in Bangla

    event_id = f"photo-{uuid.uuid4().hex[:12]}"
    event = {
        "event_id": event_id, "tenant": args.tenant, "from": args.phone, "seq": args.seq,
        "sent_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "image_base64": base64.b64encode(args.file.read_bytes()).decode(),
        "image_mime": MIME[args.file.suffix.lower()],
    }
    load_dotenv()
    token = os.getenv("ADMIN_TOKEN")
    with httpx.Client(base_url=args.base_url, timeout=90) as app:
        response = app.post("/webhook", json=event)
        if not response.is_success:
            sys.exit(f"HTTP {response.status_code} {response.text}")
        body = response.json()
        shown = {"file": args.file.name, "tenant": args.tenant, "event_id": event_id,
                 "outcome": body["outcome"], "reply": body["reply"], "actions": body["actions"]}
        if token:
            trail = app.get(f"/admin/audit/event/{args.tenant}/{event_id}",
                            headers={"X-Admin-Token": token})
            if trail.is_success:
                for row in trail.json()["audit"]:
                    if row["what"] == "photo_check":
                        shown |= {"checked_by": row["actor"], "photo_check": row["outputs"]}
            else:
                print(f"no photo check: audit returned HTTP {trail.status_code}", file=sys.stderr)
    print(json.dumps(shown, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
