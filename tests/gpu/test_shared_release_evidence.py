"""Shared lease provenance, delayed visibility and shutdown accounting, entirely offline."""

import uuid

import httpx
import pytest
from app.gpu.accounts import AccountService
from app.gpu.colab import ColabError, _uuid_to_web_safe_base64
from app.gpu.instances import InstanceConflict
from app.gpu.mcp import MCPGPUExecutor
from app.security import decrypt_secret
from test_shared_boot import request
from test_shared_boot_fences import ASSIGN, ASSIGNED, LIST, RELEASE, ok
from test_shared_boot_review import boot, transport
from test_shared_keepalive import BASE, Rig, spec


@pytest.fixture
def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path)


@pytest.mark.parametrize("lookup", ["token_only", "partial", "other", "new_pair"])
def test_same_endpoint_and_url_do_not_authenticate_list_token(rig, lookup):
    moved = False
    paths = []

    def handler(req):
        paths.append(req.url.path)
        if req.url.path == LIST:
            proxy = dict(ASSIGNED["runtimeProxyInfo"], token="unbound-list-token")
            return ok(assignments=[dict(ASSIGNED, runtimeProxyInfo=proxy)])
        if req.url.path == ASSIGN:
            if not moved:
                return ok(**ASSIGNED)
            if lookup == "token_only":
                return ok(token="xsrf")
            if lookup == "partial":
                return ok(endpoint="shared", runtimeProxyInfo={"token": "missing-url"})
            if lookup == "other":
                return ok(**dict(ASSIGNED, endpoint="other"))
            return ok(
                **dict(ASSIGNED, runtimeProxyInfo=dict(url="https://owned.invalid", token="bound-token"))
            )
        return httpx.Response(403)

    with transport(rig, handler) as client:
        boot(rig)
        assert rig.inst()["state"] == "retained_idle"
        assert decrypt_secret(rig.lease()["encrypted_proxy_token"]) == "private"
        moved = True
        paths.clear()
        provider = rig.s.provider_factory(rig.inst())
        executor = MCPGPUExecutor(
            rig.repo, "owner", account_id=rig.account, google=provider.google, client=client
        )
        if lookup == "new_pair":
            assert executor._refresh_tunnel_proxy(rig.lease()) == ("https://owned.invalid", "bound-token")
        else:
            with pytest.raises(ColabError):
                executor._execute_tunnel_code(rig.lease(), "")
            assert decrypt_secret(rig.lease()["encrypted_proxy_token"]) == "private"
        assert paths == [LIST, ASSIGN]


@pytest.mark.parametrize("legacy", [False, True])
def test_rest_lease_keeps_its_protocol_when_credential_changes(rig, legacy):
    calls = []
    visible = True

    def handler(req):
        calls.append((req.method, req.url.path))
        if req.method == "POST" or req.url.path.startswith("/v1/operations/"):
            return ok(name="operations/create", done=True, response={})
        if req.method == "DELETE":
            return httpx.Response(204)
        return ok(connectionInfo={"token": "offline"}) if visible else httpx.Response(404)

    with transport(rig, handler, cli=False):
        boot(rig)
        assert rig.lease()["allocation_protocol"] == "rest" and rig.lease()["runtime_observed"]
        if legacy:
            rig.repo.update("leases", rig.lease()["id"], {"allocation_protocol": None}, "owner")
    calls.clear()
    with transport(rig, handler):
        rig.service.stop("owner", rig.id, "stop")
        rig.s._tick_shared_instances()
        path = "/v1beta/runtimes/" + rig.lease()["runtime_id"]
        assert ("DELETE", path) in calls
        assert rig.inst()["state"] == "releasing" and rig.inst()["retention_reserved"] == 9.8
        visible = False
        rig.s._tick_shared_instances()
    assert not any("/tun/" in path for _, path in calls)
    assert rig.inst()["state"] == "deleted" and not rig.inst()["retention_reserved"]


def test_live_lease_blocks_normal_account_disconnect(rig):
    from app.common import APIError

    boot(rig)
    with pytest.raises(APIError) as exc:
        AccountService(rig.repo, "owner").require_no_active_resources(rig.account)
    assert exc.value.code == "ACCOUNT_HAS_ACTIVE_RESOURCES"


def test_pre_upgrade_provider_delete_alone_cannot_authorize_retry(rig):
    boot(rig)
    rig.service.stop("owner", rig.id, "cancel")
    rig.s._tick_shared_instances()
    row = rig.inst()
    rig.repo.update(
        "instances",
        rig.id,
        dict(
            keepalive_policy=dict(row["keepalive_policy"], started_at=None),
            boot=dict(row["boot"], release_evidence="provider_delete"),
            release_reason="remote_reclaimed",
        ),
        "owner",
    )
    history = rig.client.get(BASE).json()["data"][0]
    assert not history["release_confirmed"] and not history["can_retry"]
    assert request(rig, "retry", retry_of=rig.id).status_code == 409


def test_legacy_token_only_done_rechecks_original_nbh_and_releases_once(rig):
    rig.repo.extend_mcp_cooldown("owner", rig.account, rig.now + 60)
    boot(rig)
    lease = rig.lease()
    nbh = _uuid_to_web_safe_base64(uuid.UUID(lease["request_id"]))
    # Old schedulers set done after seeing only XSRF on a lost POST. Simulate
    # a crash after that write but before the terminal instance transaction.
    rig.repo.update(
        "leases", lease["id"], dict(create_attempts=1, operation_done=True, tunnel_nbh=nbh), "owner"
    )
    rig.repo.update("instances", rig.id, {"boot": {}}, "owner")
    rig.service.stop("owner", rig.id, "cancel")
    exists = False
    posts, lookups = [], []

    def handler(req):
        nonlocal exists
        if req.method == "POST":
            posts.append(req.url.path)
        if req.url.path == ASSIGN:
            lookups.append(req.url.params["nbh"])
            return ok(**ASSIGNED) if exists else ok(token="xsrf", nbh=nbh, variant="GPU", acc="G4")
        if req.url.path == LIST:
            return ok(assignments=[ASSIGNED] if exists else [])
        if req.url.path == RELEASE and req.method == "POST":
            exists = False
        return ok(token="release")

    with transport(rig, handler, cli=False):
        rig.now += 181
        rig.s._tick_shared_instances()
        assert rig.inst()["state"] == "releasing" and rig.inst()["retention_reserved"] == 9.8
        assert lookups == [nbh]
        exists = True
        rig.s._tick_shared_instances()
        rig.s._tick_shared_instances()
    assert rig.inst()["state"] == "deleted" and not rig.inst()["retention_reserved"]
    assert not exists and posts == [RELEASE] and set(lookups) == {nbh}
    assert not rig.client.get(BASE).json()["data"][0]["can_retry"]


@pytest.mark.parametrize("origin", ["sync", "async", "lost", "takeover"])
def test_success_then_missing_runtime_never_opens_a_second_create(rig, origin):
    visible = deleted = False
    posts, deletes = [], []

    def handler(req):
        nonlocal deleted
        name = "runtimes/" + rig.lease()["runtime_id"]
        operation = dict(
            name="operations/create", done=True, response={"name": name}, metadata={"runtime": name}
        )
        if req.method == "POST":
            posts.append(req.url.path)
            if origin == "takeover":
                rig.service.stop("owner", rig.id, "stop")
                rig.now += 181
                rig.s._tick_shared_instances()
            if origin == "lost":
                raise httpx.ReadTimeout("offline", request=req)
            if origin == "async":
                return ok(name="operations/create", done=False)
            return ok(**operation)
        if req.url.path == "/v1/operations":
            return ok(operations=[operation] if origin == "lost" else [])
        if req.url.path == "/v1/operations/create":
            return ok(**operation)
        if not visible or deleted:
            return httpx.Response(404)
        if req.method == "DELETE":
            deletes.append(req.url.path)
            deleted = True
            return httpx.Response(204)
        return ok(name=name, connectionInfo={"token": "local"})

    with transport(rig, handler, cli=False):
        boot(rig)
        for _ in range(2):
            rig.now += 10
            rig.s._tick_shared_instances()
        row = rig.client.get(BASE).json()["data"][0]
        assert row["state"] == ("allocating" if origin in {"sync", "async"} else "releasing")
        assert not row["can_retry"] and not row["release_confirmed"] and row["retention_reserved"] == 9.8
        assert request(rig, "repeat", retry_of=rig.id).status_code == 409
        visible = True
        rig.s._tick_shared_instances()
        if origin in {"sync", "async"}:
            assert rig.inst()["state"] == "retained_idle"
            rig.service.stop("owner", rig.id, "stop")
        rig.s._tick_shared_instances()
        rig.s._tick_shared_instances()
    assert posts == ["/v1beta/runtimes"]
    assert deletes == ["/v1beta/runtimes/" + rig.lease()["runtime_id"]]
    assert rig.inst()["state"] == "deleted" and not rig.inst()["retention_reserved"]


@pytest.mark.parametrize("result", ["ack", "pending", "missing", "error", "foreign", "create_echo"])
def test_success_without_visible_runtime_requires_strict_delete_evidence(rig, result):
    deletes = []
    finished = False

    def handler(req):
        name = "runtimes/" + rig.lease()["runtime_id"]
        if req.method == "POST" or req.url.path == "/v1/operations/create":
            return ok(name="operations/create", done=True, response={"name": name})
        if req.url.path == "/v1/operations/remove":
            return ok(name="operations/remove", done=finished, metadata={"runtime": name})
        if req.method == "DELETE":
            deletes.append(req.url.params.get("allowMissing"))
            if result == "ack":
                return httpx.Response(204)
            if result == "pending":
                return ok(name="operations/remove", done=False)
            if result == "error":
                return ok(done=True, error={"code": 8})
            if result == "foreign":
                return ok(done=True, metadata={"runtime": "runtimes/other"})
            if result == "create_echo":
                return ok(name="operations/create", done=True, response={"name": name})
        return httpx.Response(404)

    with transport(rig, handler, cli=False):
        boot(rig)
        rig.service.stop("owner", rig.id, "cancel")
        rig.s._tick_shared_instances()
        assert deletes == ["false"]
        if result != "ack":
            assert rig.inst()["state"] == "releasing" and rig.inst()["retention_reserved"] == 9.8
        if result == "pending":
            rig.s._tick_shared_instances()
            assert rig.inst()["state"] == "releasing"
            finished = True
            rig.s._tick_shared_instances()
            assert deletes == ["false"]
    assert (rig.inst()["state"] == "deleted") == (result in {"ack", "pending"})


@pytest.mark.parametrize("listing", ["present", "incomplete", "malformed"])
def test_observed_runtime_disappears_before_ready_then_returns(rig, listing):
    phase = "starting"
    posts = []

    def handler(req):
        name = "runtimes/" + rig.lease()["runtime_id"]
        if req.method == "POST":
            posts.append(req.url.path)
        if req.method == "POST" or req.url.path == "/v1/operations/create":
            return ok(name="operations/create", done=True, response={"name": name})
        if req.url.path == "/v1beta/runtimes":
            if phase == "gone":
                return ok(runtimes=[])
            if listing == "present":
                return ok(runtimes=[{"name": name}])
            if listing == "incomplete":
                return ok(runtimes=[], nextPageToken="more")
            return ok(runtimes=[{}])
        if phase == "starting":
            return ok(name=name, connectionInfo={})
        if phase == "ready":
            return ok(name=name, connectionInfo={"token": "offline"})
        if phase == "foreign":
            return ok(name="runtimes/other", connectionInfo={"url": "https://other.invalid", "token": "other"})
        return httpx.Response(404)

    with transport(rig, handler, cli=False):
        boot(rig)
        assert rig.lease()["runtime_observed"] and rig.inst()["state"] == "allocating"
        phase = "missing"
        for _ in range(2):
            rig.s._tick_shared_instances()
        assert rig.inst()["state"] == "allocating" and rig.inst()["retention_reserved"] == 9.8
        assert request(rig, "retry", retry_of=rig.id).status_code == 409
        phase = "ready"
        rig.s._tick_shared_instances()
        assert rig.inst()["state"] == "retained_idle"
        phase = "foreign"
        with pytest.raises(ColabError):
            rig.s.provider_factory(rig.inst()).connection_info(rig.lease()["handle"])
        phase = "missing"
        rig.service.stop("owner", rig.id, "stop")
        rig.s._tick_shared_instances()
        assert rig.inst()["state"] == "releasing" and rig.inst()["retention_reserved"] == 9.8
        phase = "gone"
        rig.s._tick_shared_instances()
    assert rig.inst()["state"] == "deleted" and not rig.inst()["retention_reserved"]
    assert posts == ["/v1beta/runtimes"]


@pytest.mark.parametrize("stop", [False, True])
def test_crash_after_claim_without_submission_releases_exactly_once(rig, stop):
    with transport(rig, lambda req: pytest.fail("no remote calls before submission"), cli=False):
        rig.id = request(rig).json()["data"]["id"]
        rig.s._new_shared_lease(rig.inst(), {})
        token, snapshot = rig.s._claim_shared_io(rig.inst())
        assert rig.lease()["unsubmitted_request_id"] == snapshot["request_id"]
        if stop:
            rig.service.stop("owner", rig.id, "cancel")
        for delay in (181, 3600, 7200):
            rig.now += delay
            rig.s._tick_shared_instances()
        with pytest.raises(InstanceConflict):
            rig.s._before_shared_submit(rig.inst(), snapshot, token)
    assert rig.inst()["state"] == "deleted" and not rig.inst()["retention_reserved"]
    assert rig.lease()["remote_delete_source"] == "not_submitted"
    assert rig.inst()["boot"]["attempts"] == 0 and not rig.service.usage("owner")


@pytest.mark.parametrize("reason", ["graceful", "force", "expired", "quarantined"])
def test_shared_job_completion_keeps_budget_until_confirmed_delete(rig, reason):
    boot(rig)
    job = rig.repo.get("jobs", rig.job(lock=True), "a")
    with rig.service._tx() as session:
        inst = rig.service._find(session, "instances", rig.id, "owner")
        rig.service._claim_shared(session, inst, job)
    if reason == "expired":
        rig.now = rig.inst()["keepalive_policy"]["deadline_at"] + 1
    elif reason != "quarantined":
        rig.service.stop(
            "owner", rig.id, "stop", stop_mode=reason, force_interrupt_active_job=reason == "force"
        )
    rig.now += 2
    with rig.service._tx() as session:
        inst = rig.service._find(session, "instances", rig.id, "owner")
        rig.service._complete_shared(session, inst, job, clean=reason != "quarantined")
    rig.repo.update("accounts", rig.account, {"budget": {"daily": 10}}, "owner")
    delete = rig.provider.delete
    rig.provider.delete = lambda *_: False
    rig.s._tick_shared_instances()
    assert rig.inst()["state"] in {"releasing", "quarantined"}
    assert rig.inst()["retention_reserved"] == 9.8
    assert request(rig, "another").status_code == 409
    # Reproduce the old completion code's zeroed reservation on upgrade.
    rig.repo.update("instances", rig.id, {"retention_reserved": 0}, "owner")
    assert request(rig, "legacy-pending").status_code == 409
    rig.provider.delete = delete
    rig.s._tick_shared_instances()
    assert rig.inst()["state"] == "deleted" and not rig.inst()["retention_reserved"]
    assert rig.provider.create_calls == rig.provider.delete_calls == 1
    with pytest.raises(KeyError):
        rig.service.record_usage("b", {"instance_id": rig.id}, instance_owner_id="owner")
    rig.service.record_usage("owner", {"instance_id": rig.id})
    assert rig.inst()["retention_reserved"] == 0
    if reason != "expired":
        assert request(rig, "after-release").status_code == 202


@pytest.mark.parametrize("delay_at", ["create", "inspect", "probe"])
def test_success_during_last_second_never_starts_unlimited_lease(rig, delay_at):
    calls = []
    deleted = False

    def handler(req):
        nonlocal deleted
        calls.append(req.method)
        if req.method == "POST" or req.url.path == "/v1/operations/create":
            if delay_at == "create" and req.method == "POST":
                rig.now += 5
            return ok(
                name="operations/create",
                done=True,
                response={"name": "runtimes/" + rig.lease()["runtime_id"]},
            )
        if req.method == "DELETE":
            deleted = True
            return httpx.Response(204)
        if delay_at == "inspect" and rig.inst()["state"] == "allocating":
            rig.now += 5
        return httpx.Response(404) if deleted else ok(connectionInfo={"token": "local"})

    def probe(_):
        if delay_at == "probe":
            rig.now += 5
        return {}

    with transport(rig, handler, cli=False):
        rig.executor.probe_hardware = probe
        rig.repo.extend_mcp_cooldown("owner", rig.account, rig.now + 2699)
        rig.create("colab", account_id=rig.account, requested_spec=spec("G4"), keepalive_mode="unlimited")
        rig.now += 2699
        rig.s._tick_shared_instances()
        assert rig.inst()["state"] == "releasing" and rig.inst()["release_reason"] == "boot_timeout"
        assert rig.inst()["keepalive_policy"]["started_at"] is None
        assert rig.inst()["retention_reserved"] == 9.8
        rig.now += 600
        rig.s._tick_shared_instances()
    assert calls.count("POST") == calls.count("DELETE") == 1
    assert rig.inst()["state"] == "deleted" and not rig.inst()["retention_reserved"]
