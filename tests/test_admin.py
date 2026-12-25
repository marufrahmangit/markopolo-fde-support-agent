"""Admin endpoints and the recheck of a stuck refund."""
import pytest
from test_refunds import TOKEN, add_refund, step, use  # noqa: F401
from test_webhook import E01, client, post, query  # noqa: F401

from app import policies, refunds
from app.main import admin

ADMIN = {"X-Admin-Token": "admin-token"}
POLICY = {
    "tenant": "aurora", "body": "New returns policy.", "created_by": "Rima",
    "effective_from": "2026-01-01T00:00:00+06:00",
    "rules": {"returns": True, "return_days": 5},
}


@pytest.fixture(autouse=True)
def admin_token(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN["X-Admin-Token"])


def get(client, path):  # noqa: F811
    response = client.get(path, headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


def test_no_admin_route_without_the_token(client, monkeypatch):  # noqa: F811
    def refused(headers):
        for route in admin.routes:
            path = route.path.replace(":path", "").format(tenant="aurora", event_id="e01", action_id=1)
            for method in route.methods:
                response = client.request(method, path, headers=headers, json=POLICY)
                assert response.status_code == 401, (method, path)

    assert len(admin.routes) == 5
    monkeypatch.setenv("APPROVER_TOKEN", "test-token")
    for headers in ({}, {"X-Admin-Token": "wrong"}, {"X-Admin-Token": "test-token"}, TOKEN):
        refused(headers)
    monkeypatch.setenv("ADMIN_TOKEN", "")  # not configured: nobody gets in
    refused({"X-Admin-Token": ""})
    refused(ADMIN)
    assert len(query("SELECT 1 FROM policies")) == 4


def test_new_policy_is_current_at_once(client):  # noqa: F811
    assert post(client, E01)["policy_version"] == 2
    added = client.post("/admin/policies", headers=ADMIN, json=POLICY)
    assert added.json() == {"tenant": "aurora", "version": 3}

    listed = get(client, "/admin/policies/aurora")
    assert listed["current_version"] == 3
    assert [(v["version"], v["current"]) for v in listed["versions"]] == [
        (1, False), (2, False), (3, True)]
    assert all(v["effective_from"] for v in listed["versions"])

    later = post(client, E01 | {"event_id": "after", "seq": 2})
    assert later["policy_version"] == 3
    assert query("SELECT policy_version FROM audit WHERE what = 'decision'"
                 " AND event_id = 'after'") == [{"policy_version": 3}]
    assert query("SELECT actor FROM audit WHERE what = 'policy_added' AND policy_version = 3"
                 " AND tenant = 'aurora'") == [{"actor": "human:Rima"}]


def test_future_policy_is_listed_but_not_current(client):  # noqa: F811
    future = POLICY | {"effective_from": "2999-01-01T00:00:00+06:00"}
    assert client.post("/admin/policies", headers=ADMIN, json=future).is_success
    assert get(client, "/admin/policies/aurora")["current_version"] == 2


@pytest.mark.parametrize("change, status", [
    ({"rules": {"return_day": 5}}, 400),
    ({"rules": {"delivery_days": {"dhaka": "2", "outside": "4", "abroad": "9"}}}, 400),
    ({"rules": {"return_days": "5"}}, 400),
    ({"rules": {"sale_items": None}}, 400),
    ({"tenant": "nobody"}, 400),
    ({"effective_from": "2026-01-01T00:00:00"}, 422),  # no time zone
    ({"created_by": " "}, 422),
])
def test_bad_policy_is_not_stored(client, change, status):  # noqa: F811
    response = client.post("/admin/policies", headers=ADMIN, json=POLICY | change)
    assert response.status_code == status, response.text
    assert len(query("SELECT 1 FROM policies")) == 4


def test_seeded_rules_pass_the_check(database):
    for row in query("SELECT rules FROM policies"):
        policies.check_rules(row["rules"])


def test_audit_of_a_replayed_event(client):  # noqa: F811
    first = post(client, E01)
    post(client, E01)
    trail = get(client, "/admin/audit/event/aurora/e01")
    assert [r["what"] for r in trail["audit"]] == [
        "event_received", "extraction", "decision", "reply", "duplicate_ignored"]
    assert trail["event"]["event_id"] == "e01"
    assert trail["response"]["reply"] == first["reply"]
    (call,) = trail["llm_calls"]
    assert {"provider", "model", "latency_ms", "input_tokens", "output_tokens",
            "cost_usd"} <= set(call)
    assert client.get("/admin/audit/event/bytekart/e01", headers=ADMIN).status_code == 404


def test_audit_of_a_refund(use, client):  # noqa: F811
    use(500)
    refund = post(client, E01)["actions"][0]
    assert client.post(f"/approvals/{refund['id']}/approve", headers=TOKEN,
                       json={"approver": "Rima"}).is_success
    step()
    step()
    trail = get(client, f"/admin/audit/action/{refund['id']}")
    assert trail["action"]["state"] == "succeeded"
    assert [(r["what"], r["actor"], r["inputs"].get("attempt")) for r in trail["audit"]] == [
        ("decision", "system", None), ("refund_approved", "human:Rima", None),
        ("refund_sending", "system", 1), ("refund_retry_wait", "system", 1),
        ("refund_sending", "system", 2), ("refund_succeeded", "system", 2),
    ]
    assert client.get("/admin/audit/action/999", headers=ADMIN).status_code == 404


def test_unfinished_actions(client):  # noqa: F811
    stuck = add_refund("stuck", last_error="HTTP 500")
    add_refund("succeeded", order_id="ORD-2002")
    add_refund("rejected", order_id="ORD-2003")
    add_refund("pending_approval", tenant="bytekart")
    post(client, E01 | {"event_id": "h", "text": "I want to talk to a human"})

    listed = get(client, "/admin/actions")
    assert sorted((a["tenant"], a["state"]) for a in listed) == [
        ("aurora", "open"), ("aurora", "stuck"), ("bytekart", "pending_approval")]
    (only,) = get(client, "/admin/actions?tenant=aurora&state=stuck")
    assert (only["id"], only["last_error"]) == (stuck, "HTTP 500")
    assert only["age_s"] >= 0
    for bad in ("state=done", "tenant=nobody"):
        assert client.get(f"/admin/actions?{bad}", headers=ADMIN).status_code == 400


# --- check again ---

def recheck(client, action_id):  # noqa: F811
    return client.post(f"/approvals/{action_id}/recheck", headers=TOKEN,
                       json={"approver": "Rima"})


def test_recheck_finds_the_refund_without_paying(use, client):  # noqa: F811
    fake = use()
    fake.records["any"] = {"tenant": "aurora", "order_id": "ORD-2001", "refund_id": "r9"}
    action = add_refund("stuck", attempts=8)
    assert recheck(client, action).json() == {"id": action, "state": "unknown"}
    refunds.run_due()
    assert query("SELECT state, provider_refund_id, attempts FROM actions") == [
        {"state": "succeeded", "provider_refund_id": "r9", "attempts": 1}]
    assert fake.posts == []
    assert query("SELECT actor FROM audit WHERE what = 'refund_recheck'") == [
        {"actor": "human:Rima"}]


def test_recheck_with_no_record_pays_with_the_same_key(use, client):  # noqa: F811
    fake = use()
    assert recheck(client, add_refund("stuck", attempts=8)).is_success
    refunds.run_due()
    assert fake.posts == ["aurora:ORD-2001:refund"]


@pytest.mark.parametrize("state", ["pending_approval", "unknown", "succeeded", "rejected"])
def test_only_a_stuck_refund_can_be_rechecked(use, client, state):  # noqa: F811
    use()
    action = add_refund(state, attempts=3)
    assert recheck(client, action).status_code == 409
    assert query("SELECT state, attempts FROM actions") == [{"state": state, "attempts": 3}]


def test_who_may_recheck(use, client):  # noqa: F811
    use()
    url = f"/approvals/{add_refund('stuck')}/recheck"
    for headers in ({}, ADMIN):
        assert client.post(url, headers=headers, json={"approver": "A"}).status_code == 401
    assert recheck(client, 999).status_code == 404
