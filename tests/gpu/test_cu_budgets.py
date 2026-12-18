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
from app.gpu.compute import GpuConfig
from app.gpu.instances import BudgetError
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler

ADMIN = {"id": "owner", "role": "admin"}
MEMBER = {"id": "member", "role": "user"}
FREE = {"daily": "unlimited", "monthly": "unlimited"}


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
