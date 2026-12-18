import json
import time
from types import SimpleNamespace

import httpx
import pytest
from app import main
from app.common import APIError
from app.db import Store
from app.gpu import budgets, ccu
from app.gpu.accounts import AccountService
from app.gpu.colab import GoogleColabProvider
from app.gpu.compute import GpuConfig, MockColabProvider
from app.gpu.instances import BudgetError
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from test_v020_instance_routes import _client

ADMIN = {"id": "owner", "role": "admin"}
MEMBER = {"id": "member", "role": "user"}
FREE = {"daily": "unlimited", "monthly": "unlimited"}


@pytest.fixture
def lanes(tmp_path, monkeypatch):
    url = "sqlite:///" + str(tmp_path / "lanes.db")
    api = Store(url)
    now = [time.time()]
    spec = dict(variant="VARIANT_GPU", accelerator="L4", shape="SHAPE_STANDARD")
    provider = MockColabProvider()
    provider.list_specs = lambda: [{"key": spec, "eligible": True}]
    monkeypatch.setattr(ccu, "maybe_sample_balance", lambda *_: None)

    def reserve(key, aid, *, unit_rate=0.05):
        scheduler = Scheduler(
            Store(url), config=GpuConfig(real_enabled=True, unit_rate=unit_rate),
            provider_factory=lambda _: provider, clock=lambda: now[0],
        )
        repo = scheduler.store
        if not repo.get("accounts", aid, "owner"):
            repo.create("accounts", "owner", dict(account_id=aid, provider="colab", connected=True,
                                                  enabled=True, budget=FREE), record_id=aid)
        job, _ = repo.create_job(
            "owner", dict(project_id="p", execution_policy=dict(provider="colab", queue_mode="new_instance")),
            key, admitted=dict(account_id=aid, requested_account_id=aid, budget_units=0.5,
                               snapshot=dict(manifest=dict(compute_spec=spec))),
        )
        for _ in range(4):
            if job["state"] == "allocating":
                break
            job = scheduler._advance(job)
        assert job["state"] == "allocating", job.get("error_message")
        assert repo.get("instances", job["instance_id"])["budget_reserved"] == 0.5
        return scheduler, job

    return api, provider, now, reserve


@pytest.mark.parametrize("scope", ["account", "global", "exact"])
def test_first_create_rechecks_committed_limits(lanes, scope):
    api, provider, now, reserve = lanes
    scheduler, job = reserve("a", "one")
    repo = scheduler.store
    assert provider.create_calls == 0
    cap = 0.5 if scope == "exact" else 0
    if scope != "global":
        AccountService(Repository(api), "owner").update("one", {"budget": dict(FREE, monthly=cap)})
    if scope != "account":
        budgets.save_global(api, dict(FREE, daily=cap))
    scheduler.tick()
    current = repo.get("jobs", job["id"])
    if scope == "exact":
        assert provider.create_calls == 1 and current["state"] == "preparing"
        return
    assert provider.create_calls == 0, current["state"]
    assert current["error_code"] == "gpu_budget_exceeded"
    now[0] += 60
    scheduler.tick()
    assert repo.get("jobs", job["id"])["state"] == "failed"
    assert repo.get("instances", job["instance_id"])["state"] == "deleted"
    assert repo.get("leases", current["lease_id"])["create_attempts"] == 0
    assert provider.delete_calls == 0
    assert not repo.list("usage") and not repo.list("instance_usage_segments")


@pytest.mark.parametrize("cap, patch, error", [
    pytest.param(1.5, None, None, id="exact"),
    pytest.param(1, None, "gpu_budget_exceeded", id="lowered"),
    pytest.param(1.5, {"current_job_id": None}, "gpu_instance_conflict", id="detached-job"),
    pytest.param(1.5, {"lease_id": None}, "gpu_instance_conflict", id="detached-lease"),
    pytest.param(1.5, {"state": "cleanup_pending"}, "gpu_instance_conflict", id="cleanup"),
])
def test_retention_before_first_create(lanes, cap, patch, error, monkeypatch):
    api, provider, _, reserve = lanes
    scheduler, job = reserve("a", "one", unit_rate=1)
    repo = scheduler.store
    iid = job["instance_id"]
    budgets.save_global(api, dict(FREE, daily=1.5))
    with _client(scheduler.instance_service, repo) as client:
        response = client.patch(
            f"/api/gpu/instances/{iid}/retention",
            json={"mode": "retain", "idle_minutes": 1, "key": "retain"},
        )
    assert response.status_code == 202
    instance = repo.get("instances", iid)
    assert response.json()["data"]["state"] == instance["state"] == "allocating"
    assert repo.get("jobs", job["id"])["instance_state"] == "allocating"
    assert instance["current_job_id"] == job["id"]
    assert (instance["budget_reserved"], instance["retention_reserved"]) == (0.5, 1)
    if cap < 1.5:
        budgets.save_global(api, dict(FREE, daily=cap))
    if patch:
        # The scheduler samples balance after binding the lease, before the create intent.
        def invalidate(*_):
            repo.update("instances", iid, patch, "owner")

        monkeypatch.setattr(ccu, "maybe_sample_balance", invalidate)

    scheduler.tick()
    current = repo.get("jobs", job["id"])
    assert current.get("error_code") == error
    assert current["state"] == ("cleaning_up" if error else "preparing")
    assert provider.create_calls == repo.get("leases", current["lease_id"])["create_attempts"] == (0 if error else 1)


def test_existing_handle_is_recovered_after_budget_cut(lanes):
    api, provider, _, reserve = lanes
    scheduler, job = reserve("a", "one")
    assert scheduler._advance(job)["state"] == "preparing"
    # A worker can stop between persisting the handle and advancing the job.
    scheduler.store.update("jobs", job["id"], {"state": "allocating"}, "owner")
    budgets.save_global(api, dict(FREE, daily=0))
    scheduler.tick()
    assert scheduler.store.get("jobs", job["id"])["state"] == "preparing"
    assert provider.create_calls == 1 and provider.delete_calls == 0


@pytest.mark.parametrize("period, label", [("daily", "日"), ("monthly", "月")])
@pytest.mark.parametrize("personal", [False, True])
@pytest.mark.parametrize("operation", ["retain", "allocate"])
def test_instance_limits_report_the_rejecting_scope(tmp_path, period, label, personal, operation):
    api = Store("sqlite:///" + str(tmp_path / "scope.db"))
    scheduler = Scheduler(api, config=GpuConfig(unit_rate=1))
    service = scheduler.instance_service
    api.create("users", "owner", dict(enabled=True), record_id="owner")
    for aid in ("one", "two"):
        scheduler.store.create("accounts", "owner", dict(account_id=aid, provider="colab",
                                                         connected=True, enabled=True, budget=FREE), record_id=aid)
    job = dict(id="j1", owner_id="owner", provider="colab", requested_account_id="one", budget_units=1)
    instance = service.allocate(job)
    expected = ("用户每" if personal else "全局") + label

    cap = 2 if operation == "retain" else 4
    budgets.save_global(api, FREE if personal else {**FREE, period: cap})
    if personal:
        api.update("users", "owner", {"compute_policy": {period + "_units": cap}})
    if operation == "retain":
        with pytest.raises(BudgetError, match=expected):
            service.retention("owner", instance["id"], "retain", 3, "denied")
        return
    service.retention("owner", instance["id"], "retain", 3, "allowed")
    second = dict(job, id="j2", requested_account_id="two")
    assert scheduler._reserve_budget(second, None)[0]
    with pytest.raises(BudgetError, match=expected):
        service.allocate(second)


@pytest.mark.parametrize("second", ["one", "two"])
def test_staggered_balance_samples_without_assignments(lanes, monkeypatch, second):
    _, _, now, reserve = lanes
    balances = iter([10, 9, 8, 7])
    monkeypatch.setattr(ccu, "maybe_sample_balance", lambda *_: dict(balance=next(balances), at=now[0]))
    active = []
    for key, aid in [("a", "one"), ("b", second)]:
        scheduler, job = reserve(key, aid)
        job = scheduler._advance(job)
        assert job["state"] == "preparing", job.get("error_message")
        active.append((scheduler, job))
        now[0] += 10
    for scheduler, job in active:
        failed = scheduler._advance(scheduler._begin_failure(job, "test", "stop"))
        assert failed["state"] == "failed"
        now[0] += 10
    rows = scheduler.store.list("usage")
    assert len(rows) == 2
    assert {row["ccu_attribution"] for row in rows} == ({"contended"} if second == "one" else {"exclusive"})
    assert {row["units_actual"] for row in rows} == ({None} if second == "one" else {2})


@pytest.mark.parametrize("cli", [False, True])
@pytest.mark.parametrize("number, expected", [(None, None), (False, None), ("NaN", None), ("Infinity", None),
                                               ("0", 0), ("14.25", 14.25)])
def test_offline_subscription_protocol(cli, number, expected):
    def respond(request):
        assert request.url.path == ("/tun/m/ccu-info" if cli else "/v1beta/subscription")
        key = "currentBalance" if cli else "paidComputeUnitsBalance"
        data = {} if number is None else {key: number}
        if cli:
            return httpx.Response(200, text=")]}'\n" + json.dumps(data))
        return httpx.Response(200, json={"subscription": data})

    google = SimpleNamespace(access_token=lambda _: "fake", _credential=lambda *a, **k:
                             {"client_id": "764086051850-offline" if cli else "web"})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = GoogleColabProvider(None, "owner", google=google, client=client)
        assert ccu.normalize_subscription(provider.subscription())["balance"] == expected


def test_manual_and_worker_share_cooldown_and_scope(tmp_path, monkeypatch):
    store = Store("sqlite:///" + str(tmp_path / "state.db"))
    repo = Repository(store)
    monkeypatch.setattr(ccu, "_state_path", lambda: tmp_path / "cu.json")
    monkeypatch.setattr(ccu, "sampling_enabled", lambda: True)
    calls = []

    def sample(repo, owner, aid):
        calls.append(aid)
        return {"balance": 0, "token": "never-return", "at": time.time()}

    monkeypatch.setattr(ccu, "maybe_sample_balance", sample)
    for owner, aid in (("owner", "one"), ("owner", "two"), ("other", "other")):
        repo.create("accounts", owner, {"alias": aid, "provider": "google", "budget": {"daily": 200}}, record_id=aid)
    for aid, user in (("one", MEMBER), ("other", ADMIN)):
        with pytest.raises(APIError):
            main.refresh_balance(aid, None, user, store)
    assert not calls
    result = main.refresh_balance("one", None, ADMIN, store)
    assert json.loads(result.body)["data"]["balance"] == 0
    assert calls == ["one"]
    with pytest.raises(APIError, match="45"):
        main.refresh_balance("one", None, ADMIN, store)
    state = ccu.tick_ccu(repo)
    assert sorted(calls) == ["one", "other", "two"]
    at = state["snapshots"]["one"]["sampled_at"]
    assert ccu.snapshot_view(state["snapshots"]["one"], at + 181)["status"] == "stale"
    ccu.tick_ccu(repo, sampler=lambda *_: None, now=at + 65, target="one")
    usage = main.usage(store, "owner", is_admin=True)
    samples = usage["ccu"]["snapshots"]
    assert set(samples) == {"one", "two"}
    assert samples["two"]["status"] == "fresh"
    assert samples["one"]["status"] == "failed" and samples["one"]["stale"]
    assert samples["one"]["sampled_at"] == at and samples["one"]["balance"] == 0
    assert samples["one"]["daily"] == 200 and usage["global_budget"]["monthly"] == 100
    assert "never-return" not in json.dumps(usage)
    member = main.usage(store, "member", is_admin=False)
    assert not member["ccu"]["snapshots"] and "global_budget" not in member


def test_saved_limits_visible_to_existing_scheduler_and_restart(tmp_path):
    url = "sqlite:///" + str(tmp_path / "gpu.db")
    api = Store(url)
    cfg = GpuConfig(daily_units=10, monthly_units=100, unit_rate=0.1, max_job_units=4)
    scheduler = Scheduler(Store(url), config=cfg)
    service = scheduler.instance_service
    accounts = AccountService(Repository(api), "owner")
    aid = accounts.create({"alias": "main", "budget": {"daily_units": 200, "monthly": 0}})["account_id"]

    def check(amount):
        with service._tx() as session:
            service._check_budget(session, service._account_row(session, aid, "owner"), amount, job_owner_id="owner")

    with pytest.raises(BudgetError, match="账号月"):
        check(1)
    saved = accounts.update(aid, {"budget": {"monthly": "unlimited"}})
    assert saved["budget"] == {"daily": 200, "monthly": "unlimited"}
    with pytest.raises(BudgetError, match="全局日"):
        check(11)
    with pytest.raises(APIError):
        main.set_global_budget(FREE, None, MEMBER, api)
    main.set_global_budget({"daily": "unlimited", "monthly": 2}, None, ADMIN, api)
    assert not scheduler.within_period_budget("owner", 3)
    with pytest.raises(BudgetError, match="全局月"):
        check(3)
    assert budgets.global_limits(Store(url), 10, 100) == (None, 2)
    budgets.save_global(api, FREE)
    accounts.update(aid, {"budget": FREE})
    check(201)
    assert scheduler.within_period_budget("owner", 201)
    job = {"provider": "colab", "owner_id": "owner", "budget_units": 5}
    assert not scheduler._reserve_budget(job, None)[0]
    api.create("users", "member", {"compute_policy": {"daily_units": 1}}, record_id="member")
    assert not scheduler.within_period_budget("member", 2)
    budgets.save_global(api, {"daily": None, "monthly": None})
    assert not scheduler.within_period_budget("owner", 11)
    assert budgets.global_limits(api, 10, 100) == (10, 100)


@pytest.mark.parametrize("value", [True, -1, float("nan"), float("inf"), "", "0", {}, []])
def test_invalid_limits_rejected(value):
    for scope in (True, False):
        with pytest.raises(APIError):
            budgets.validate_budget({"daily": value, "monthly": 0}, global_scope=scope)


def test_pending_jobs_and_overlapping_samples_are_not_measured(tmp_path):
    repo = Repository(Store("sqlite:///" + str(tmp_path / "jobs.db")))
    for state in ("running", "queued", "failed"):
        repo.create("jobs", "owner", dict(state=state, provider="colab"))
    repo.create("usage", "owner", dict(units_actual=5, ccu_attribution="contended", units=1))
    result = main.usage(repo.store, "owner", is_admin=True)["reconciliation"]
    assert result["measured_jobs"] == 0 and result["measured_actual_units"] is None
    assert sum(r["pending"] for r in result["recent"]) == 2
