"""Offline admission, identity and release races at the actual provider boundary."""

from dataclasses import replace

import httpx
import pytest
from app.gpu.colab import ColabError
from app.gpu.instances import InstanceConflict
from app.gpu.mcp import MCPGPUExecutor
from test_shared_boot_review import boot, operation, transport
from test_shared_keepalive import BASE, Rig, spec

ASSIGN = "/tun/m/assign"
LIST = "/tun/m/assignments"
RELEASE = "/tun/m/unassign/shared"
ASSIGNED = dict(endpoint="shared", runtimeProxyInfo=dict(url="https://local.invalid", token="private"))


@pytest.fixture
def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path)


def ok(**data):
    return httpx.Response(200, json=data)


@pytest.mark.parametrize("cli", [True, False], ids=["xsrf", "oauth"])
@pytest.mark.parametrize("retry", [False, True], ids=["initial", "retry"])
@pytest.mark.parametrize(
    "edit,reason",
    [
        ("stop", "manual_stop"),
        ("daily", "budget_exhausted"),
        ("monthly", "budget_exhausted"),
        ("disabled", "account_revoked"),
        ("credential", "account_revoked"),
        ("deadline", "boot_timeout"),
        ("balance", "ccu_depleted"),
    ],
)
def test_final_admission_after_wait(rig, cli, retry, edit, reason):
    posts = []
    changed = False

    def intervene():
        nonlocal changed
        if changed or len(posts) != int(retry) or rig.inst()["state"] != "allocating":
            return
        # REST cleanup for the rejected first attempt also requests credentials.
        if retry and not rig.lease()["boot_retry"]:
            return
        changed = True
        if edit == "stop":
            rig.service.stop("owner", rig.id, "cancel")
        elif edit == "deadline":
            rig.now += 5
        elif edit == "daily":
            rig.repo.update("accounts", rig.account, {"budget": {"daily": 0.01}}, "owner")
        elif edit == "monthly":
            rig.service.config = rig.s.config = replace(rig.s.config, monthly_units=9.79)
        elif edit == "disabled":
            rig.repo.update("accounts", rig.account, {"allow_allocation": False}, "owner")
        elif edit == "credential":
            rig.repo.update("credentials", rig.credential["id"], {"revoked": True}, "owner")
        else:
            rig.balances[rig.account] = {"paid_balance": 0}

    def oauth(_):
        if not cli:
            intervene()
        return "offline"

    def handler(req):
        if req.method == "POST":
            posts.append(req.url.path)
            if cli:
                return httpx.Response(412, json={"outcome": "NO_RUNTIMES"})
            return ok(**operation("NO_RUNTIMES"))
        if req.url.path == ASSIGN:
            intervene()
            return ok(token="xsrf")
        if req.url.path == "/v1/operations/one":
            return ok(**operation("NO_RUNTIMES"))
        if req.url.path == "/v1beta/runtimes":
            return ok(runtimes=[])
        return httpx.Response(404)

    with transport(rig, handler, cli=cli, oauth=oauth):
        rig.repo.extend_mcp_cooldown("owner", rig.account, rig.now + 2699 - 10 * retry)
        boot(rig)
        rig.now = rig.inst()["keepalive_policy"]["boot_hard_deadline_at"] - 1 - 10 * retry
        rig.s._tick_shared_instances()
        if retry:
            assert rig.inst()["boot"]["next_retry_at"] == rig.now + 10
            rig.now += 10
            # The extra lease has its own 45-minute window. Delay its first I/O too.
            rig.repo.extend_mcp_cooldown("owner", rig.account, rig.now + 2699)
            rig.s._tick_shared_instances()
            rig.now += 2699
            rig.s._tick_shared_instances()
        assert changed and len(posts) == int(retry)
        for _ in range(5):
            rig.now += 600
            rig.s._tick_shared_instances()
    row = rig.inst()
    assert row["release_reason"] == reason and row["state"] == "deleted"
    assert row["retention_reserved"] == 0 and not rig.service.usage("owner")
    assert rig.lease()["remote_delete_source"] == "not_submitted"
    assert row["boot"]["attempts"] == len(posts) == int(retry)
    assert row["boot"]["retries_used"] == 0


@pytest.mark.parametrize("prior", ["inflight", "legacy"])
def test_unsent_proof_does_not_settle_previous_request(rig, prior):
    def oauth(_):
        rig.repo.create(
            "leases",
            "owner",
            dict(
                instance_id=rig.id,
                account_id=rig.account,
                shared_keepalive=True,
                state="deleted" if prior == "legacy" else "creating",
                create_attempts=1,
                operation_done=False,
                submit_pending=prior == "inflight",
            ),
        )
        rig.service.stop("owner", rig.id, "cancel")
        return "offline"

    with transport(rig, lambda req: pytest.fail("unexpected I/O"), cli=False, oauth=oauth):
        boot(rig)
        for _ in range(3):
            rig.now += 181
            rig.s._tick_shared_instances()
    assert rig.inst()["state"] == "releasing" and rig.inst()["retention_reserved"] > 0
    assert not rig.lease().get("confirmed_absent")


def foreign_lease(rig):
    rig.repo.create(
        "leases",
        "a",
        dict(
            state="active",
            account_id=rig.account,
            request_id="foreign",
            tunnel_endpoint="shared",
        ),
        record_id="foreign",
    )


def test_cooldown_stop_cannot_clear_an_inconsistent_inflight_marker(rig):
    rig.repo.extend_mcp_cooldown("owner", rig.account, rig.now + 60)
    boot(rig)
    rig.repo.update("leases", rig.lease()["id"], {"submit_pending": True}, "owner")
    rig.service.stop("owner", rig.id, "stop")
    rig.s._tick_shared_instances()
    assert rig.inst()["state"] == "releasing" and rig.inst()["retention_reserved"] > 0
    assert not rig.lease().get("remote_deleted")


@pytest.mark.parametrize("when", ["adopt", "refresh", "cached"])
def test_never_adopt_refresh_or_use_a_members_tunnel(rig, when):
    probes = []
    rig.executor.probe_hardware = lambda handle: probes.append(handle) or {}

    def handler(req):
        if req.url.path == ASSIGN:
            if when == "adopt":
                foreign_lease(rig)
            return ok(**ASSIGNED)
        assert req.url.path == LIST
        if when == "refresh":
            foreign_lease(rig)
        proxy = dict(url="https://member.invalid", token="foreign-secret")
        return ok(assignments=[dict(ASSIGNED, runtimeProxyInfo=proxy) if when == "refresh" else ASSIGNED])

    with transport(rig, handler) as client:
        boot(rig)
        if when == "cached":
            assert rig.inst()["state"] == "retained_idle"
            foreign_lease(rig)
            cached = rig.lease()
            provider = rig.s.provider_factory(rig.inst())
            executor = MCPGPUExecutor(
                rig.repo, "owner", account_id=rig.account, google=provider.google, client=client
            )
            with pytest.raises(ColabError):
                executor._refresh_tunnel_proxy(cached)
            job = rig.repo.get("jobs", rig.job(lock=True), "a")
            with rig.service._tx() as session, pytest.raises(InstanceConflict, match="隧道"):
                inst = rig.service._find(session, "instances", rig.id, "owner")
                rig.service._claim_shared(session, inst, job)
            assert not rig.inst().get("current_job_id")
        else:
            assert rig.inst()["state"] == "releasing" and not probes
            assert rig.lease().get("proxy_url") != "https://member.invalid"
            if when == "adopt":
                assert not rig.lease().get("encrypted_proxy_token")
        assert rig.repo.get("leases", "foreign", "a")["state"] == "active"


@pytest.mark.parametrize("change", ["foreign_nbh", "missing_nbh", "expired", "takeover"])
def test_unassign_checks_remote_and_scheduler_claim_after_xsrf(rig, change):
    release_started = False
    posts = []

    def handler(req):
        nonlocal release_started
        if req.method == "POST":
            posts.append(req.url.path)
        if req.url.path == ASSIGN:
            if change == "missing_nbh" and release_started:
                return ok(token="new-xsrf")
            return ok(**ASSIGNED)
        if req.url.path == LIST:
            other = change == "foreign_nbh" and release_started
            return ok(assignments=[dict(ASSIGNED, nbh="other") if other else ASSIGNED])
        assert req.url.path == RELEASE
        release_started = True
        if change == "expired":
            rig.now += 181
        elif change == "takeover":
            rig.repo.update("instances", rig.id, {"io_token": "successor"}, "owner")
        return ok(token="release")

    with transport(rig, handler):
        boot(rig)
        rig.service.stop("owner", rig.id, "stop")
        rig.s._tick_shared_instances()
    assert release_started and not posts
    assert rig.inst()["state"] == "releasing" and rig.inst()["retention_reserved"] > 0


@pytest.mark.parametrize("mode", ["legacy", "late", "both_stale"])
def test_lost_or_late_assignment_survives_stale_list_until_deleted(rig, mode):
    legacy = mode == "legacy"
    visible = exists = False
    posts, nbhs = [], set()

    def handler(req):
        nonlocal exists
        if req.method == "POST":
            posts.append(req.url.path)
        if req.url.path == ASSIGN:
            nbhs.add(req.url.params["nbh"])
            if req.method == "POST":
                rig.service.stop("owner", rig.id, "stop")
                rig.now += 181
                rig.s._tick_shared_instances()
                exists = True
            elif mode == "both_stale" and not visible:
                return ok(token="stale")
            return ok(**ASSIGNED) if exists else ok(token="xsrf")
        if req.url.path == LIST:
            return ok(assignments=[ASSIGNED] if exists and visible else [])
        assert req.url.path == RELEASE
        if req.method == "POST":
            exists = False
        return ok(token="release")

    with transport(rig, handler):
        if legacy:
            rig.repo.extend_mcp_cooldown("owner", rig.account, rig.now + 60)
        boot(rig)
        if legacy:
            # Simulate a pre-upgrade lost response with no submission markers.
            rig.repo.update("instances", rig.id, {"boot": {}}, "owner")
            rig.repo.update(
                "leases", rig.lease()["id"], {"create_attempts": 1, "operation_done": False}, "owner"
            )
            rig.service.stop("owner", rig.id, "stop")
        rig.now += 181
        rig.s._tick_shared_instances()
        assert rig.inst()["state"] == "releasing" and rig.inst()["retention_reserved"] > 0
        assert not rig.lease().get("confirmed_absent")
        visible = exists = True
        for _ in range(3):
            rig.s._tick_shared_instances()
    assert not exists and rig.inst()["state"] == "deleted"
    assert posts == ([RELEASE] if legacy else [ASSIGN, RELEASE]) and len(nbhs) == 1


@pytest.mark.parametrize("failure", ["timeout", "503"])
def test_async_rejection_survives_runtime_get_failure(rig, failure):
    calls = []

    def handler(req):
        calls.append(req.method)
        if req.method == "POST":
            return ok(name="operations/one", done=False)
        if req.url.path == "/v1/operations/one":
            return ok(**operation("QUOTA_DENIED"))
        if req.url.path == "/v1beta/runtimes":
            return ok(runtimes=[])
        if len(calls) == 3:
            if failure == "timeout":
                raise httpx.ReadTimeout("private-text", request=req)
            return httpx.Response(503)
        return httpx.Response(404)

    with transport(rig, handler, cli=False):
        boot(rig)
        assert rig.inst()["state"] == "releasing" and rig.inst()["error_code"] == "QUOTA_DENIED"
        rig.s._tick_shared_instances()
    row = rig.client.get(BASE + "?detail=true").json()["data"][0]
    assert row["error_code"] == row["boot"]["last_error"] == row["release_reason"] == "QUOTA_DENIED"
    assert row["release_confirmed"] and row["state"] == "deleted"
    assert any(event["message"] == "QUOTA_DENIED" for event in row["events"])
    assert "private-text" not in str(row) and calls.count("POST") == 1


@pytest.mark.parametrize("outcome", ["UNKNOWN", "ACCELERATOR_UNAVAILABLE", "UNDEFINED_OUTCOME", {}, False, 0])
def test_unknown_or_denied_get_with_token_never_submits(rig, outcome):
    methods = []

    def handler(req):
        methods.append(req.method)
        return ok(token="xsrf", outcome=outcome)

    with transport(rig, handler):
        boot(rig)
        rig.now += 180
        rig.s._tick_shared_instances()
    assert methods == ["GET"]
    assert rig.inst()["error_code"] == (
        outcome if outcome == "ACCELERATOR_UNAVAILABLE" else "allocation_failed"
    )


@pytest.mark.parametrize(
    "body,posts,reason",
    [
        ({"outcome": "NO_RUNTIMES"}, 2, "NO_RUNTIMES"),
        ({"outcome": 5}, 1, "DENYLISTED"),
        ({}, 1, "allocation_unknown"),
        ({"outcome": "UNKNOWN"}, 1, "allocation_unknown"),
    ],
)
def test_post_503_requires_explicit_capacity_evidence(rig, body, posts, reason):
    methods = []

    def handler(req):
        methods.append(req.method)
        return ok(token="xsrf") if req.method == "GET" else httpx.Response(503, json=body)

    with transport(rig, handler):
        boot(rig)
        rig.now += 10
        rig.s._tick_shared_instances()
    row = rig.inst()
    assert (
        methods.count("POST") == posts and (row.get("error_code") or row["boot"].get("last_error")) == reason
    )
    if reason == "allocation_unknown":
        assert row["state"] == "releasing" and row["retention_reserved"] > 0


def test_three_failed_allocations_bill_the_observed_vms_once(rig):
    deleted = set()

    def handler(req):
        if req.method == "POST" or req.url.path.startswith("/v1/operations/"):
            return ok(**operation("NO_RUNTIMES"))
        if req.method == "DELETE":
            deleted.add(req.url.path)
            rig.now += 31
            return ok()
        return httpx.Response(404) if req.url.path in deleted else ok(connectionInfo={})

    with transport(rig, handler, cli=False):
        rig.create(
            "colab",
            account_id=rig.account,
            requested_spec=spec("G4"),
            boot_retries=2,
            keepalive_mode="unlimited",
        )
        for delay in (9, 1, 19, 1, 3600):
            rig.now += delay
            rig.s._tick_shared_instances()
    usage = rig.service.usage("owner")
    assert len(deleted) == len(usage) == 3
    assert sum(row["total_duration_seconds"] for row in usage) == pytest.approx(93)
