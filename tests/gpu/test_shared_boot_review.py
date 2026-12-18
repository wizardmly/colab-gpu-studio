"""Offline protocol and race regressions for shared boot and release."""

from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from app.gpu.colab import GoogleColabProvider
from test_shared_boot import reject, request
from test_shared_keepalive import BASE, Rig, spec


@pytest.fixture
def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path)


def transport(rig, handler, *, cli=True, oauth=None):
    google = SimpleNamespace(
        access_token=oauth or (lambda _: "offline"),
        _credential=lambda *a, **kw: {"client_id": "764086051850-fake" if cli else "rest"},
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    rig.s.provider_factory = lambda job: GoogleColabProvider(
        rig.repo, "owner", google=google, client=client, account_id=job["account_id"]
    )
    return client


def boot(rig):
    return rig.create("colab", account_id=rig.account, requested_spec=spec("G4"), boot_retries=2)


@pytest.mark.parametrize("phase", ["before_post", "in_post", "lost_response"])
def test_late_tunnel_result_is_fenced_and_cleaned(rig, phase):
    calls, states, nbhs = [], [], set()
    assigned = {"endpoint": "owned", "runtimeProxyInfo": {"url": "https://offline.test", "token": "secret"}}
    pending = True
    visible = False

    def handler(req):
        nonlocal pending, visible
        path = req.url.path
        calls.append((req.method, path))
        if path == "/tun/m/assign":
            nbhs.add(req.url.params["nbh"])
            if pending and req.method == ("GET" if phase == "before_post" else "POST"):
                pending = False
                rig.service.stop("owner", rig.id, "stop")
                rig.now += 181
                rig.s._tick_shared_instances()
                states.append((rig.inst()["state"], rig.inst()["retention_reserved"]))
                if phase == "lost_response":
                    raise httpx.ReadTimeout("late", request=req)
            if req.method == "POST":
                visible = True
            return httpx.Response(200, json=assigned if visible else {"token": "xsrf"})
        if path == "/tun/m/assignments":
            return httpx.Response(200, json={"assignments": [assigned] if visible else []})
        if path == "/tun/m/unassign/owned":
            if req.method == "POST":
                visible = False
            return httpx.Response(200, json={"token": "release"})
        return httpx.Response(500)

    with transport(rig, handler):
        boot(rig)
        if phase != "before_post":
            assert states[0][0] == "releasing" and states[0][1] > 0
        if phase == "lost_response":
            rig.s.tick()
            assert rig.inst()["state"] == "releasing"
            visible = True
        for _ in range(3):
            rig.s.tick()
    assert rig.inst()["state"] == rig.lease()["state"] == "deleted"
    assert rig.inst()["release_reason"] == "manual_stop" and not visible
    assert len(nbhs) == 1
    assert calls.count(("POST", "/tun/m/assign")) == int(phase != "before_post")
    assert calls.count(("POST", "/tun/m/unassign/owned")) == int(phase != "before_post")


@pytest.mark.parametrize("scope", ["account", "global", "exact"])
def test_cooldown_budget_rechecked_at_first_dispatch(rig, scope):
    reject(rig, times=1)
    boot(rig)
    rig.repo.extend_mcp_cooldown("owner", rig.account, rig.now + 120)
    rig.now += 10
    rig.s.tick()
    assert rig.inst()["state"] == "allocating" and not rig.lease()["create_attempts"]
    if scope == "global":
        rig.s.config = rig.service.config = replace(rig.s.config, daily_units=0.1)
    else:
        budget = rig.inst()["retention_reserved"] if scope == "exact" else 0.1
        rig.repo.update("accounts", rig.account, {"budget": {"daily": budget}}, "owner")
    rig.now += 110
    rig.s.tick()
    rig.s.tick()
    if scope == "exact":
        assert rig.inst()["state"] == "retained_idle" and rig.provider.create_calls == 2
    else:
        assert rig.provider.create_calls == 1 and rig.inst()["boot"]["retries_used"] == 0
        assert rig.inst()["state"] == "deleted" and rig.inst()["release_reason"] == "budget_exhausted"
        assert not rig.inst()["retention_reserved"] and not rig.service.usage("owner")


@pytest.mark.parametrize("owner", ["owner", "a"])
def test_unassign_rechecks_new_lease_during_xsrf_fetch(rig, owner):
    assigned = {"endpoint": "reused", "runtimeProxyInfo": {"url": "https://offline.test", "token": "secret"}}
    calls = []

    def handler(req):
        path = req.url.path
        calls.append((req.method, path))
        if path == "/tun/m/assign":
            return httpx.Response(200, json=assigned)
        if path == "/tun/m/assignments":
            return httpx.Response(200, json={"assignments": [assigned]})
        if req.method == "GET" and path == "/tun/m/unassign/reused":
            rig.repo.create(
                "leases",
                owner,
                dict(
                    state="active", account_id=rig.account, request_id="different", tunnel_endpoint="reused"
                ),
                record_id="new-lease",
            )
            return httpx.Response(200, json={"token": "xsrf"})
        return httpx.Response(500)

    with transport(rig, handler):
        boot(rig)
        assert rig.inst()["state"] == "retained_idle"
        rig.service.stop("owner", rig.id, "stop")
        rig.s.tick()
    assert ("POST", "/tun/m/unassign/reused") not in calls
    assert rig.repo.get("leases", "new-lease", owner)["state"] == "active"
    assert rig.inst()["state"] == "releasing" and rig.inst()["retention_reserved"] > 0


@pytest.mark.parametrize("has_timestamp", [True, False])
def test_legacy_boolean_is_insufficient_for_manual_retry(rig, has_timestamp):
    reject(rig)
    boot(rig)
    lid = rig.repo.list("leases")[0]["id"]
    rig.repo.update(
        "leases",
        lid,
        {"operation_name": "operations/old", "remote_deleted": True, "remote_delete_source": None},
        "owner",
    )
    rig.repo.update(
        "instances",
        rig.id,
        dict(
            state="deleted",
            lease_id=None,
            runtime_deleted=True,
            boot={},
            deletion_confirmed_at=rig.now if has_timestamp else None,
            release_reason="NO_RUNTIMES",
        ),
        "owner",
    )
    assert request(rig, "retry", retry_of=rig.id).status_code == 409
    assert rig.client.get(BASE).json()["data"][0]["can_retry"] is False
    assert len(rig.repo.list("instances")) == 1


def test_upgrade_while_old_candidates_exhausted_does_not_certify_old_chain(rig):
    reject(rig)
    boot(rig)
    rig.repo.update("instances", rig.id, {"boot": {}}, "owner")
    rig.s.tick()
    assert rig.inst()["state"] == "deleted"
    assert request(rig, "retry", retry_of=rig.id).status_code == 409


def operation(reason):
    return {
        "name": "operations/one",
        "done": True,
        "error": {
            "code": 8,
            "message": "private-text",
            "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}],
        },
    }


@pytest.mark.parametrize("runtime", ["present", "absent", "delayed"])
def test_failed_rest_operation_accounts_for_observed_vm_once(rig, runtime):
    calls = []

    def handler(req):
        path = req.url.path
        calls.append((req.method, path))
        if req.method == "POST" or path.startswith("/v1/operations/"):
            return httpx.Response(200, json=operation("NO_RUNTIMES"))
        if path == "/v1beta/runtimes":
            return httpx.Response(200, json={"runtimes": []})
        if req.method == "DELETE":
            rig.now += 5
            return httpx.Response(200, json={})
        if runtime == "absent" or (
            ("DELETE", path) in calls and (runtime != "delayed" or calls.count(("GET", path)) >= 3)
        ):
            return httpx.Response(404)
        return httpx.Response(200, json={"connectionInfo": {"token": "private-text"}})

    with transport(rig, handler, cli=False):
        boot(rig)
        if runtime == "delayed":
            assert rig.inst()["state"] == "releasing"
            rig.s.tick()
        elif runtime == "present":
            rig.now += 10
            rig.s.tick()
        rig.service.stop("owner", rig.id, "stop")
        rig.s.tick()
        rig.s.tick()
    usage = rig.service.usage("owner")
    count = {"present": 2, "absent": 0, "delayed": 1}[runtime]
    assert len(usage) == count
    assert all(item["total_duration_seconds"] == pytest.approx(5) for item in usage)
    assert all(item["estimated_units"] == pytest.approx(9.8 * 5 / 3600) for item in usage)
    assert rig.inst()["state"] == "deleted" and not rig.inst()["retention_reserved"]


@pytest.mark.parametrize("async_operation", [True, False])
def test_quota_survives_pending_cleanup(rig, async_operation):
    calls = []

    def handler(req):
        path = req.url.path
        calls.append((req.method, path))
        if req.method == "POST" and async_operation:
            return httpx.Response(200, json={"name": "operations/one", "done": False})
        if req.method == "POST" or path.startswith("/v1/operations/"):
            return httpx.Response(200, json=operation("QUOTA_DENIED"))
        if req.method == "DELETE":
            return httpx.Response(200, json={})
        if calls.count(("GET", path)) >= 3:
            return httpx.Response(404)
        return httpx.Response(200, json={"connectionInfo": {"token": "private-text"}})

    with transport(rig, handler, cli=False):
        boot(rig)
        assert rig.inst()["state"] == "releasing"
        assert rig.inst()["error_code"] == "QUOTA_DENIED"
        for _ in range(3):
            rig.s.tick()
    row = rig.client.get(BASE + "?detail=true").json()["data"][0]
    assert row["state"] == "deleted" and row["error_code"] == row["boot"]["last_error"] == "QUOTA_DENIED"
    assert any(e["message"] == "QUOTA_DENIED" for e in row["events"])
    assert "private-text" not in str(row) and sum(m == "POST" for m, _ in calls) == 1


@pytest.mark.parametrize(
    "status,body,reason",
    [
        (412, {"outcome": "QUOTA_DENIED"}, "QUOTA_DENIED"),
        (503, {"outcome": 5}, "DENYLISTED"),
        (412, {}, "allocation_failed"),
        (503, {}, "allocation_failed"),
        (412, {"outcome": "NO_RUNTIMES"}, "NO_RUNTIMES"),
    ],
)
def test_tunnel_http_status_does_not_invent_capacity(rig, status, body, reason):
    calls = []

    def handler(req):
        calls.append(req.method)
        return httpx.Response(status, json=body)

    with transport(rig, handler):
        boot(rig)
        assert rig.inst()["boot"]["last_error"] == reason
        rig.now += 10
        rig.s.tick()
    assert calls == ["GET"] * (2 if reason == "NO_RUNTIMES" else 1)
    assert rig.inst()["boot"]["retries_used"] == int(reason == "NO_RUNTIMES")
