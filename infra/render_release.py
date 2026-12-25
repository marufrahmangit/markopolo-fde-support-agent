"""Releases of the app on Render, for .github/workflows and by hand.

    python infra/render_release.py current               print the live deploy id
    python infra/render_release.py deploy [--commit SHA] call the deploy hook, print the deploy id
    python infra/render_release.py wait DEPLOY_ID        poll until it is live, 10 minutes at most
    python infra/render_release.py smoke [--commit SHA]  check the running app
    python infra/render_release.py rollback [DEPLOY_ID]  default: the previous live deploy

current, wait, rollback need RENDER_API_KEY and RENDER_SERVICE_ID. deploy also needs
RENDER_DEPLOY_HOOK_URL. smoke needs APP_URL and ADMIN_TOKEN. Secrets are never printed.
"""
import argparse
import json
import os
import sys
import time

import httpx

API = "https://api.render.com/v1"
WAIT_S = 600
SMOKE_S = 180
POLL_S = 10
FAILED = {"build_failed", "update_failed", "pre_deploy_failed", "canceled", "deactivated"}


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"{name} is not set")
    return value


def log(text):
    print(text, file=sys.stderr, flush=True)  # stdout is only for the id a command returns


def api(method, path, **options):
    response = httpx.request(
        method, f"{API}/services/{env('RENDER_SERVICE_ID')}{path}", timeout=30,
        headers={"Authorization": f"Bearer {env('RENDER_API_KEY')}"}, **options)
    return response.raise_for_status().json()


def unwrap(item):
    """A list item is {"deploy": {...}, "cursor": ...}; a single deploy comes bare."""
    return item.get("deploy", item)


def deploys(**params):
    """Newest first."""
    return [unwrap(i) for i in api("GET", "/deploys", params={"limit": 10} | params)]


def current():
    raw = api("GET", "/deploys", params={"limit": 10})
    log(json.dumps(raw, indent=2))
    live = next((d["id"] for d in map(unwrap, raw) if d["status"] == "live"), None)
    if live is None:
        log("no live deploy among the last 10, so there is nothing to roll back to")
    return live


def deploy(commit=None):
    known = {d["id"] for d in deploys()}
    hook = httpx.URL(env("RENDER_DEPLOY_HOOK_URL"))
    if commit:
        hook = hook.copy_add_param("ref", commit)  # this commit, not whatever is newest
    try:
        response = httpx.post(hook, timeout=30)
    except httpx.HTTPError as problem:
        sys.exit(f"deploy hook failed: {type(problem).__name__}")  # the message may hold the URL
    if not response.is_success:
        sys.exit(f"deploy hook failed: HTTP {response.status_code}")
    try:
        return response.json()["deploy"]["id"]
    except (ValueError, KeyError, TypeError):
        log(f"HTTP {response.status_code} without a deploy id, looking for the new deploy")
    deadline = time.monotonic() + WAIT_S  # 202: Render queues it behind a deploy in progress
    while time.monotonic() < deadline:
        for found in deploys():
            if found["id"] not in known and (
                    not commit or (found.get("commit") or {}).get("id") == commit):
                return found["id"]
        time.sleep(POLL_S)
    sys.exit("no new deploy appeared")


def wait(deploy_id):
    deadline = time.monotonic() + WAIT_S
    status = None
    while time.monotonic() < deadline:
        try:
            status = unwrap(api("GET", f"/deploys/{deploy_id}"))["status"]
            log(f"{deploy_id}: {status}")
        except httpx.HTTPStatusError as problem:
            code = problem.response.status_code
            if code != 429 and code < 500:
                raise
            log(f"Render API: HTTP {code}, trying again")
        except httpx.TransportError as problem:
            log(f"Render API: {type(problem).__name__}, trying again")
        if status == "live":
            return
        if status in FAILED:
            sys.exit(f"deploy {deploy_id} failed: {status}")
        time.sleep(POLL_S)
    sys.exit(f"deploy {deploy_id} not live after {WAIT_S} s, last status {status}")


def smoke_problem(app, token, commit):
    """What is wrong with the running app, or None."""
    try:
        health = httpx.get(f"{app}/health", timeout=60)
        if health.status_code != 200:
            return f"/health returned HTTP {health.status_code}"
        body = health.json()
        if body.get("db") != "ok":
            return f"/health says db is {body.get('db')}"
        if commit and body.get("commit") != commit:
            return f"/health says commit {body.get('commit')}, expected {commit}"
        policies = httpx.get(f"{app}/admin/policies/aurora", timeout=60,
                             headers={"X-Admin-Token": token})
        if policies.status_code != 200:
            return f"/admin/policies/aurora returned HTTP {policies.status_code}"
    except (httpx.HTTPError, ValueError) as problem:
        return type(problem).__name__
    return None


def smoke(commit=None):
    app, token = env("APP_URL").rstrip("/"), env("ADMIN_TOKEN")
    deadline = time.monotonic() + SMOKE_S
    while problem := smoke_problem(app, token, commit):
        if time.monotonic() > deadline:
            sys.exit(f"smoke test failed: {problem}")
        log(f"{problem}, trying again")  # the old instance can answer for a moment
        time.sleep(POLL_S)
    log("smoke test passed")


def rollback(deploy_id=None):
    if not deploy_id:
        previous = deploys(status="deactivated", limit=1)  # was live, then replaced
        if not previous:
            sys.exit("there is no previous live deploy")
        deploy_id = previous[0]["id"]
    new = unwrap(api("POST", "/rollback", json={"deployId": deploy_id}))
    log(f"rolling back to {deploy_id} as deploy {new['id']}")
    wait(new["id"])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("current")
    commands.add_parser("deploy").add_argument("--commit")
    commands.add_parser("wait").add_argument("deploy_id")
    commands.add_parser("smoke").add_argument("--commit")
    commands.add_parser("rollback").add_argument("deploy_id", nargs="?")
    args = vars(parser.parse_args())
    command = args.pop("command")
    result = {"current": current, "deploy": deploy, "wait": wait, "smoke": smoke,
              "rollback": rollback}[command](**args)
    if command in ("current", "deploy"):
        print(result or "")


if __name__ == "__main__":
    main()
