"""Send each line of a jsonl file, in order, to a running app and print what came back.

    python eval/replay.py data/events.jsonl http://127.0.0.1:8000
"""
import json
import sys

import httpx


def main(path, base_url):
    sys.stdout.reconfigure(encoding="utf-8")  # replies can be in Bangla
    with open(path, encoding="utf-8") as lines, httpx.Client(base_url=base_url, timeout=60) as app:
        for line in filter(str.strip, lines):
            response = app.post("/webhook", content=line.encode(),
                                headers={"Content-Type": "application/json"})
            if response.is_success:
                body = response.json()
                print(f"{body['event_id']}  {body['outcome']}\n    {body['reply']}")
            else:
                print(f"{json.loads(line)['event_id']}  HTTP {response.status_code} {response.text}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: python eval/replay.py <events.jsonl> <base url>")
    main(*sys.argv[1:])
