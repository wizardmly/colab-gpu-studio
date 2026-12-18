"""Regressions for shared VM admission, accounting and lifecycle boundaries."""

import uuid
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app import admission, main
from app.common import APIError
from app.config import settings
from app.gpu import ccu, lora_tickets, runtime_worker
from app.gpu.colab import ColabAllocationError
from app.gpu.mcp import MCPGPUExecutor, MCPRateLimited, MCPTransient
from app.gpu.registry import Registry
from test_shared_keepalive import BASE, Rig, spec


@pytest.fixture
def rig(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, tmp_path)
    monkeypatch.setenv("GPU_REAL_ENABLED", "1")
    monkeypatch.setenv("GPU_UNIT_RATE", "0.05")
    monkeypatch.setenv("STUDIO_OFFLINE_TEST", "0")
    monkeypatch.delenv("GPU_REAL_RETENTION_VERIFIED", raising=False)
    monkeypatch.delenv("GPU_REAL_RETENTION_TEST_ENABLED", raising=False)
    monkeypatch.setattr(ccu, "maybe_sample_balance", lambda *_: None)
    rig.client.app.state.store = rig.store
    rig.client.app.include_router(main.router, prefix="/api/gpu")
    rig.viewer = "b"
    rig.store.update("users", "b", {"compute_policy": {"account_access": "none"}})
    rig.project = rig.store.create("projects", "b", {"name": "studio"})["id"]
    registry = Registry(rig.repo)
    registry.bootstrap("owner")
    model = next(m for m in registry.models("owner") if m["model_id"] == "demo-mock")
    rig.repo.update("models", model["id"], {"is_mock": False}, "owner")
    flow = registry.get_workflow("owner", "demo-mock", 1)
    reviewed = {
        key: flow[key]
        for key in ("workflow_key", "model_id", "manifest", "api_graph", "object_info", "sha256")
    }
    rig.repo.create(
        "workflows",
        "owner",
        dict(
            reviewed,
            workflow_version=2,
            active=True,
            state="published",
            review_approved=True,
            smoke_test_kind="real",
        ),
    )
    return rig


def account(rig):
    aid = str(uuid.uuid4())
    rig.repo.create(
        "accounts",
        "owner",
        dict(account_id=aid, provider="colab", enabled=True, alias="second", budget=dict(daily=100)),
        record_id=aid,
    )
    rig.repo.create(
        "credentials", "owner", dict(account_id=aid, purpose="colab", encrypted_refresh_token="test")
    )
    return aid


def submit(rig, **policy):
    return dict(
        project_id=rig.project,
        workflow_key="demo-mock",
        workflow_version=2,
        model_id="demo-mock",
        execution_policy=dict(provider="colab", lifecycle="smart", max_runtime_minutes=30, **policy),
    )


def post(rig, endpoint, payload):
    return rig.client.post(
        "/api/gpu/" + endpoint, json=payload, headers={"Idempotency-Key": str(uuid.uuid4())}
    )


def test_member_ledgers_hide_account_including_existing_rows_and_agent(rig, monkeypatch):
    rig.create(provider="colab")
    jid = rig.job("b")
    rig.run(jid, "running")
    rig.now += 60
    rig.run(jid, "completed")
    assert rig.repo.list("usage", "b")[0]["account_id"] is None
    assert rig.repo.list("instance_usage_segments", "b")[0]["account_id"] == rig.account
    rig.repo.create(
        "usage",
        "b",
        dict(
            account_id=rig.account,
            drive_account_id=rig.account,
            segment_key="private",
            ccu_before=10,
            ccu_after=9,
        ),
    )
    monkeypatch.setenv("GPU_AGENT_OWNER_ID", "b")
    monkeypatch.setenv("GPU_AGENT_TOKEN", "test")
    replies = [
        rig.client.get("/api/gpu/usage"),
        rig.client.get("/api/gpu/settings"),
        rig.client.post(
            "/api/gpu/agent/invoke", headers={"Authorization": "Bearer test"}, json={"tool": "usage.inspect"}
        ),
    ]
    for response in replies:
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        ledger = data.get("budget", data)["ledger"]
        assert len(ledger) == 2
        assert rig.account not in response.text
        for item in ledger:
            assert (
                not {"account_id", "drive_account_id", "segment_key", "ccu_before", "ccu_after"} & item.keys()
            )


@pytest.mark.parametrize("limit", [None, "daily_units", "monthly_units"])
def test_shared_batch_checks_total_but_allows_smart_lifecycle(rig, limit):
    rig.create(provider="colab")
    if limit:
        rig.store.update("users", "b", {"compute_policy": {limit: 1}})
    job = submit(rig, allocation="reuse_instance", instance_id=rig.id)
    response = post(rig, "batches", {"mode": "smart", "jobs": [job, job]})
    if limit:
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "GPU_BUDGET_EXCEEDED"
        assert not rig.repo.list("jobs", "b")
    else:
        assert response.status_code == 202, response.text
        jobs = rig.repo.list("jobs", "b")
        assert len(jobs) == 2 and all(j["shared_instance"] for j in jobs)


@pytest.mark.parametrize("reason", ["oauth", "ccu", "disabled"])
def test_faulty_account_rejects_pin_but_auto_fails_over_and_drains(rig, reason):
    first = rig.create("colab", account_id=rig.account, requested_spec=spec("T4", "HIGHMEM"))
    second = rig.create("colab", account_id=account(rig))
    if reason == "oauth":
        rig.repo.update("credentials", rig.credential["id"], {"revoked": True}, "owner")
    elif reason == "ccu":
        rig.balances[rig.account] = {"balance": 0.2}
    else:
        rig.repo.update("accounts", rig.account, {"enabled": False}, "owner")
    pinned = post(rig, "jobs", submit(rig, instance_id=first["id"], allocation="existing"))
    assert pinned.status_code == 409, pinned.text
    response = post(rig, "jobs", submit(rig))
    assert response.status_code in {201, 202}, response.text
    jid = response.json()["data"]["id"]
    assert rig.repo.get("jobs", jid)["preferred_instance_id"] == second["id"]
    rig.s.watchdog()
    assert rig.repo.get("instances", first["id"])["release_reason"] == (
        "ccu_depleted" if reason == "ccu" else "account_revoked"
    )
    assert rig.run(jid, "running")["instance_id"] == second["id"]


def warm(rig):
    rig.create("colab", warmup_mode="selected", warmup_workflows=["demo-mock"])
    assert rig.inst()["state"] == "warming"
    rig.s.tick()
    assert rig.inst()["warmup"]["execution_id"]


def test_mcp_cooldown_transient_backoff_and_reset(rig, monkeypatch):
    warm(rig)
    poll = Mock(
        side_effect=[
            MCPRateLimited("slow", {"retry-after": "40"}),
            MCPTransient("network"),
            MCPTransient("network"),
            {"state": "running"},
            {"state": "completed"},
        ]
    )
    monkeypatch.setattr(rig.executor, "poll_warmup", poll)
    for failures, delay in [(0, 40), (1, 10), (2, 20), (0, 10)]:
        rig.now = rig.inst()["warmup"]["next_poll"]
        rig.s.tick()
        current = rig.inst()
        assert current["state"] == "warming"
        assert current["warmup"].get("transient_failures", 0) == failures
        assert current["warmup"]["next_poll"] >= rig.now + delay
        if poll.call_count == 1:
            assert rig.repo.mcp_cooldown_until("owner", rig.account) == rig.now + 40
        calls = poll.call_count
        rig.now += delay - 1
        rig.s.tick()
        assert poll.call_count == calls
    rig.now += 1
    rig.s.tick()
    assert rig.inst()["state"] == "retained_idle" and not rig.provider.delete_calls


def test_probe_backoff_reuses_allocated_runtime(rig, monkeypatch):
    probe = Mock(
        side_effect=[
            MCPRateLimited("wait", {"retry-after": "30"}),
            MCPTransient("retry"),
            {"gpu_name": "L4", "vram_total_mb": 23034},
        ]
    )
    monkeypatch.setattr(rig.executor, "probe_hardware", probe, raising=False)
    assert rig.create("colab")["state"] == "allocating"
    for delay in (30, 10):
        calls = probe.call_count
        rig.s.tick()
        assert calls == probe.call_count
        rig.now += delay
        rig.s.tick()
    assert rig.inst()["state"] == "retained_idle"
    assert rig.provider.create_calls == 1 and rig.provider.delete_calls == 0


def test_incremental_failure_keeps_old_cache_only_after_purge(rig, monkeypatch):
    warm(rig)
    rig.now += 10
    rig.s.tick()
    assert rig.inst()["warmup"]["warmed_workflows"] == ["demo-mock"]
    rig.service.trigger_warmup(
        "owner", rig.id, "again", warmup_mode="selected", warmup_workflows=["demo-mock"]
    )
    rig.s.tick()
    eid = rig.inst()["warmup"]["execution_id"]
    purge = Mock(wraps=rig.executor.cancel_and_purge)
    monkeypatch.setattr(rig.executor, "cancel_and_purge", purge)
    monkeypatch.setattr(rig.executor, "poll_warmup", Mock(side_effect=MCPTransient("retry")))
    for _ in range(5):
        rig.now = rig.inst()["warmup"]["next_poll"]
        rig.s.tick()
    purge.assert_called_once_with(rig.lease()["handle"], eid)
    assert rig.inst()["state"] == "retained_idle" and rig.inst()["warmup"]["state"] == "partial"
    assert rig.inst()["warmup"]["warmed_workflows"] == ["demo-mock"]
    assert rig.provider.delete_calls == 0


def test_initial_warmup_finishing_after_boot_deadline_never_becomes_idle(rig, monkeypatch):
    warm(rig)

    def finish(*args):
        rig.now = rig.inst()["keepalive_policy"]["boot_hard_deadline_at"]
        return {"state": "completed"}

    monkeypatch.setattr(rig.executor, "poll_warmup", finish)
    rig.now += 10
    rig.s.tick()
    assert rig.inst()["state"] == "releasing" and rig.inst()["release_reason"] == "boot_timeout"
    assert rig.inst()["keepalive_policy"]["started_at"] is None
    rig.s.tick()
    assert rig.inst()["state"] == "deleted" and rig.provider.delete_calls == 1


def test_shared_concurrency_waits_then_runs(rig):
    first = rig.create("colab")
    rig.store.update("users", "b", {"compute_policy": {"max_concurrent_instances": 1}})
    jid = rig.job("b", lock=True)
    rig.run(jid, "running")
    rig.repo.update("jobs", jid, {"poll_next_at": rig.now + 30}, "b")
    rig.create("colab", account_id=account(rig))
    assert rig.repo.get("instances", first["id"])["state"] == "busy"
    queued = rig.job("b", lock=True)
    rig.run(queued, "waiting_for_capacity")
    rig.s.tick()
    assert rig.repo.get("jobs", queued)["queue_state"] == "waiting_user_concurrency"
    rig.now += 30
    rig.run(jid, "completed")
    rig.run(queued, "running")


@pytest.mark.parametrize("body", [dict(keepalive_mode="unlimited"), dict(extend_minutes=120)])
def test_keepalive_edit_budget_atomic(rig, body):
    rig.repo.update("accounts", rig.account, {"budget": {"daily": 5}}, "owner")
    before = rig.create("colab", requested_spec=spec("A100", "HIGHMEM"), keepalive_minutes=30)
    rig.viewer = "owner"
    res = rig.client.patch(BASE + "/" + rig.id + "/keepalive", json=dict(body, key="longer"))
    assert res.status_code == 409 and res.json()["error"]["code"] == "BUDGET_REJECTED"
    assert rig.inst()["version"] == before["version"]
    assert rig.inst()["retention_reserved"] == pytest.approx(3.75)


def test_auto_ccu_filter_rechecks_after_create(rig):
    other = account(rig)
    rig.balances[rig.account] = {"paid_balance": 0.1}
    row = rig.service.create_shared("owner", "request", provider="colab", warmup_mode="none")
    assert row["account_id"] == other
    rig.balances.clear()
    rig.balances[other] = {"balance": 0.1}
    rig.s.tick()
    assert rig.repo.get("instances", row["id"])["account_id"] == rig.account
    assert rig.repo.get("instances", row["id"])["state"] == "retained_idle"


def test_heartbeat_retry_window(rig, monkeypatch):
    rig.create("colab")
    ping = Mock(side_effect=[TimeoutError(), {"alive": True}])
    monkeypatch.setattr(rig.provider, "keep_alive", ping, raising=False)
    for _ in range(15):
        rig.s.keepalive_retained_instances(interval_seconds=120)
        rig.now += 2
    assert ping.call_count == 1
    assert rig.inst()["keepalive_policy"]["ping_failures"] == 1
    rig.s.keepalive_retained_instances(interval_seconds=120)
    assert ping.call_count == 2 and rig.inst()["keepalive_policy"]["ping_failures"] == 0


def test_attempt_samples_before_lock(rig, monkeypatch):
    rig.create("colab")
    jid = rig.job("b")
    rig.repo.update("jobs", jid, {"state": "failed"}, "b")
    original = rig.store.admission_lock
    locked = False
    calls = []

    @contextmanager
    def tracking(*args, **kwargs):
        nonlocal locked
        with original(*args, **kwargs) as acquired:
            locked = True
            try:
                yield acquired
            finally:
                locked = False

    monkeypatch.setattr(rig.store, "admission_lock", tracking)
    monkeypatch.setattr(
        ccu, "maybe_sample_balance", lambda repo, owner, aid: calls.append((locked, owner, aid))
    )
    res = post(
        rig, f"jobs/{jid}/attempts", {"execution_policy": {"instance_id": rig.id, "allocation": "existing"}}
    )
    assert res.status_code == 202, res.text
    assert calls == [(False, "owner", rig.account)]


def test_auto_fallback_uses_active_workflow_and_memory(rig):
    rig.repo.create(
        "models", "owner", dict(model_id="dual", enabled=True, resource_profile={"min_ram_gb": 24})
    )
    key = "dual-custom"
    for version, shape in [(1, "STANDARD"), (2, "HIGHMEM")]:
        rig.repo.create(
            "workflows",
            "owner",
            dict(
                workflow_key=key,
                workflow_version=version,
                model_id="dual",
                active=version == 2,
                state="published",
                review_approved=True,
                smoke_test_kind="real",
                manifest={"compute_spec": spec("T4", shape)},
            ),
        )
    rig.provider.create_error = ColabAllocationError(8, "NO_RUNTIMES")
    rig.provider.fail_create_times = 2
    row = rig.create("colab", warmup_mode="selected", warmup_workflows=[key])
    assert spec("T4") not in row["provision_spec"]["fallback_specs"]
    rig.s.tick()
    rig.s.tick()
    assert rig.inst()["runtime_spec_reported"] == spec("A100")
    assert rig.s._warm_targets(rig.inst())[0]["workflow_version"] == 2


def test_lora_https_and_retry_preserves_single_use_grants(rig, monkeypatch):
    rig.create("colab")
    item = {"id": "file-id", "size": 12, "lora_drive_account_id": None}
    snap = {"lora_files": [item]}
    monkeypatch.setattr(settings, "site_url", "http://example.org")
    with pytest.raises(APIError) as err:
        admission._validate_allocation(rig.repo, {"id": "b"}, {"provider": "colab"}, job={"snapshot": snap})
    assert err.value.code == "SHARED_LORA_HTTPS_REQUIRED"
    monkeypatch.setattr(settings, "site_url", "https://example.org")
    jid = rig.job("b")
    rig.repo.update("jobs", jid, {"snapshot": snap}, "b")
    job = rig.run(jid, "running")
    eid = job["execution_id"]
    monkeypatch.setattr(lora_tickets, "time", SimpleNamespace(time=lambda: rig.now))
    token = lora_tickets.grant(rig.repo, job, eid, [item])[0]["read_token"]
    rig.now += 950
    retry = lora_tickets.grant(rig.repo, job, eid, [item])[0]["read_token"]
    assert lora_tickets.redeem(rig.repo, eid, token).drive_file_id == item["id"]
    assert lora_tickets.redeem(rig.repo, eid, token) is None
    assert lora_tickets.redeem(rig.repo, eid, retry) is None
    assert lora_tickets.grant(rig.repo, job, eid, [item]) == []
    execution = rig.repo.get("executions", eid)
    assert execution["consumed_lora_indexes"] == [0] and not execution["lora_grants"]


def test_lora_redemption_invalidates_only_siblings_and_expired_grants(rig, monkeypatch):
    rig.create("colab")
    files = [dict(id=str(i), size=10, lora_drive_account_id=None) for i in range(2)]
    jid = rig.job("b")
    rig.repo.update("jobs", jid, {"snapshot": {"lora_files": files}}, "b")
    job = rig.run(jid, "running")
    eid = job["execution_id"]
    monkeypatch.setattr(settings, "site_url", "https://example.org")
    monkeypatch.setattr(lora_tickets, "time", SimpleNamespace(time=lambda: rig.now))
    first = lora_tickets.grant(rig.repo, dict(job, deadline_epoch=rig.now + 900), eid, files)
    rig.now += 500
    second = lora_tickets.grant(rig.repo, job, eid, files)
    rig.now += 401
    assert lora_tickets.redeem(rig.repo, eid, second[0]["read_token"]).drive_file_id == "0"
    grants = rig.repo.get("executions", eid)["lora_grants"]
    assert [g["index"] for g in grants.values()] == [1]
    assert lora_tickets.redeem(rig.repo, eid, first[1]["read_token"]) is None
    late = lora_tickets.grant(rig.repo, job, eid, files)
    assert [item["id"] for item in late] == ["1"]
    assert lora_tickets.redeem(rig.repo, eid, late[0]["read_token"]).drive_file_id == "1"
    assert lora_tickets.redeem(rig.repo, eid, second[1]["read_token"]) is None


@pytest.mark.parametrize("limit", ["max_job_units", "daily_units", "monthly_units"])
def test_budget_falls_through_warm_expensive_gpu_to_affordable_one(rig, limit):
    expensive = rig.create("colab", account_id=rig.account, requested_spec=spec("H100"))
    rig.repo.update(
        "instances",
        expensive["id"],
        {"warmup": dict(expensive["warmup"], warmed_workflows=["demo-mock"])},
        "owner",
    )
    cheap = rig.create("colab", account_id=account(rig), requested_spec=spec("L4"))
    rig.store.update("users", "b", {"compute_policy": {limit: 1}})
    pinned = post(rig, "jobs", submit(rig, instance_id=expensive["id"]))
    assert pinned.status_code == 409 and pinned.json()["error"]["code"] == "GPU_BUDGET_EXCEEDED"
    res = post(rig, "jobs", submit(rig))
    assert res.status_code in {201, 202}, res.text
    jid = res.json()["data"]["id"]
    assert rig.repo.get("jobs", jid)["preferred_instance_id"] == cheap["id"]
    assert rig.run(jid, "running")["instance_id"] == cheap["id"]


def test_cache_limits_survive_worker_boundary(rig, monkeypatch, tmp_path):
    inst = rig.create("colab")
    rig.repo.update("instances", inst["id"], {"warmup": dict(inst["warmup"], cache_slots=8)}, "owner")
    job = rig.run(rig.job("b"), "running")
    payload = MCPGPUExecutor._payload(job, job["execution_id"], str(tmp_path))
    worker = runtime_worker
    monkeypatch.setattr(worker.shutil, "disk_usage", lambda root: SimpleNamespace(total=200 * 2**30))
    monkeypatch.setattr(worker, "MODEL_CACHE_MAX_BYTES", 70 * 2**30)
    monkeypatch.setattr(worker, "WARM_POOL_MAX_ENTRIES", 3)

    def stop(*args):
        raise worker.WorkerError("stop before compute")

    monkeypatch.setattr(worker, "_snapshot", stop)
    worker.run_job(payload, tmp_path)
    assert worker.WARM_POOL_MAX_ENTRIES == 8
    assert worker.MODEL_CACHE_MAX_BYTES == 144 * 2**30


def test_same_user_handoff_replaces_reservation(rig):
    rig.create("colab")
    rig.store.update("users", "b", {"compute_policy": {"daily_units": 1}})
    first = rig.job("b")
    rig.run(first, "running")
    rig.now += 60
    second = rig.job("b")
    rig.run(first, "completed")
    assert rig.inst()["current_job_id"] == second
    assert rig.repo.get("jobs", second)["state"] == "allocating"


def test_retry_other_account_replaces_only_global_reservation(rig):
    account(rig)
    rig.service.config = rig.s.config = replace(rig.s.config, daily_units=2)
    rig.provider.create_error = ColabAllocationError(8, "NO_RUNTIMES")
    rig.provider.fail_create_times = 1
    first = rig.create("colab")
    rig.s.tick()
    assert first["account_id"] != rig.inst()["account_id"]
    assert rig.inst()["state"] == "retained_idle"


def test_draining_auto_reverts_to_ephemeral(rig):
    rig.create("colab")
    res = post(rig, "jobs", submit(rig))
    jid = res.json()["data"]["id"]
    private = account(rig)
    rig.store.update("users", "b", {"compute_policy": {"allowed_account_ids": [private]}})
    rig.service.enter_draining("owner", rig.id, "stop")
    rig.s.tick()
    job = rig.repo.get("jobs", jid)
    assert not job["shared_instance"]
    assert job["execution_policy"]["lifecycle"] == "ephemeral"
    assert rig.s._lifecycle(job) == "save"


def test_overhead_buckets_idempotent_across_multiple_days(rig, monkeypatch):
    rig.create("colab", keepalive_mode="unlimited")
    boot = rig.now
    monkeypatch.setattr(main, "time", SimpleNamespace(time=lambda: rig.now))
    expected = 24 * 1.64
    for elapsed in (24 * 3600, 24 * 3600 + 60, 49 * 3600):
        rig.now = boot + elapsed
        for _ in range(2):
            rig.s.keepalive_retained_instances(interval_seconds=0)
        assert rig.inst()["state"] == "retained_idle"
        day, month = rig.s._usage_totals("owner")
        assert day == pytest.approx(expected)
        assert month == pytest.approx(elapsed / 3600 * 1.64)
        usage = main.usage(rig.store, "owner", is_admin=True)
        assert usage["daily_estimated_units"] == pytest.approx(expected)
        with rig.service._tx() as session:
            daily, monthly = rig.service._budget_totals(session, "owner", rig.account)
        assert daily == pytest.approx(expected + 1.64)
        assert monthly == pytest.approx(month + 1.64)
        rig.repo.update("accounts", rig.account, {"budget": {"daily": expected - 0.01}}, "owner")
        assert rig.s._shared_limit(rig.inst(), {}) == "budget_exhausted"
        rig.repo.update("accounts", rig.account, {"budget": {"daily": expected + 0.01}}, "owner")
        assert rig.s._shared_limit(rig.inst(), {}) is None
        rig.repo.update("accounts", rig.account, {"budget": {"daily": 100}}, "owner")
    for name in ("usage", "instance_usage_segments"):
        rows = rig.repo.list(name, "owner")
        assert len(rows) == 49
        assert all(r["minutes"] == pytest.approx(60) for r in rows)


def test_window_intersects_idle_gaps_and_a_running_jobs_charges(rig):
    rig.create("colab", keepalive_mode="unlimited")
    boot = rig.now
    rig.now += 600
    jid = rig.job("b")
    rig.run(jid, "running")
    rig.now += 1200
    rig.run(jid, "completed")
    # The trailing day starts inside the 10m–30m job. Only its final 10m
    # belong to the tenant, the remaining 23h50m are administrator overhead.
    rig.now = boot + 86400 + 1200
    rig.s.keepalive_retained_instances(interval_seconds=0)
    assert rig.s._usage_totals("b")[0] == pytest.approx(1.64 / 6)
    assert rig.s._usage_totals("owner")[0] == pytest.approx(1.64 * (24 - 1 / 6))
    assert rig.s._usage_totals(None)[0] == pytest.approx(24 * 1.64)


@pytest.mark.parametrize(
    "balance, budget, selected",
    [
        (0, 100, spec("T4")),
        (100, 1.18, spec("T4")),
        (100, 1.25, spec("T4", "HIGHMEM")),
    ],
)
def test_auto_creation_uses_first_affordable_spec(rig, balance, budget, selected):
    rig.viewer = "owner"
    rig.balances[rig.account] = {"paid_balance": balance}
    rig.repo.update("accounts", rig.account, {"budget": {"daily": budget}}, "owner")
    response = post(
        rig, "instances/shared", {"provider": "colab", "gpu_selection": "auto", "warmup_mode": "none"}
    )
    assert response.status_code == 202, response.text
    rig.id = response.json()["data"]["id"]
    row = rig.inst()
    assert row["state"] == "requested" and row["runtime_spec_requested"] == selected
    assert row["retention_reserved"] == pytest.approx(1.15 if selected == spec("T4") else 1.2)
    assert row["provision_spec"]["fallback_specs"][0] == selected
    rig.s.tick()
    assert rig.inst()["state"] == "retained_idle" and rig.inst()["runtime_spec_reported"] == selected


def test_unavailable_shared_batch_persists_downgraded_policy(rig):
    rig.create("colab")
    private = account(rig)
    rig.store.update("users", "b", {"compute_policy": {"allowed_account_ids": [private]}})
    rig.repo.update("credentials", rig.credential["id"], {"revoked": True}, "owner")
    response = post(rig, "batches", {"mode": "smart", "jobs": [submit(rig), submit(rig)]})
    assert response.status_code == 202, response.text
    batch = rig.repo.get("batches", response.json()["data"]["id"], "b")
    assert (
        batch["mode"] == batch["policy_snapshot"]["lifecycle"] == batch["policy_snapshot"]["mode"] == "save"
    )
    jobs = rig.repo.list("jobs", "b")
    assert len(jobs) == 2
    for job in jobs:
        assert not job.get("shared_instance") and job["requested_account_id"] == private
        assert job["execution_policy"]["lifecycle"] == "save"
        assert job["request_body"]["execution_policy"]["lifecycle"] == "smart"


def test_job_rate_limit_is_scoped_to_shared_credential(rig):
    rig.create("colab")
    job = rig.run(rig.job("b"), "running")
    rig.s._defer_rate_limited_job(job, MCPRateLimited("slow", {"retry-after": "60"}))
    assert rig.repo.mcp_cooldown_until("owner", rig.account) == rig.now + 60
    assert rig.repo.mcp_cooldown_until("b", rig.account) == 0
    executor = object.__new__(MCPGPUExecutor)
    assert rig.s._wait_for_mcp_cooldown(job, executor)["poll_retry_at"] == rig.now + 60


def test_unavailable_shared_pool_falls_back_to_assigned_account(rig):
    rig.create("colab")
    private = account(rig)
    rig.store.update("users", "b", {"compute_policy": {"allowed_account_ids": [private]}})
    rig.repo.update("credentials", rig.credential["id"], {"revoked": True}, "owner")
    res = post(rig, "jobs", submit(rig))
    assert res.status_code in {201, 202}, res.text
    job = rig.repo.get("jobs", res.json()["data"]["id"])
    assert job["requested_account_id"] == private
    assert not job.get("shared_instance") and job["execution_policy"]["lifecycle"] == "save"


def test_launch_retry_uses_single_execution(rig, monkeypatch):
    rig.create("colab", warmup_mode="selected", warmup_workflows=["demo-mock"])
    launch = rig.executor.start_warmup
    ids = []

    def launch_once(handle, payload, eid):
        ids.append(eid)
        result = launch(handle, payload, eid)
        if len(ids) == 1:
            raise MCPTransient("response lost")
        return result

    monkeypatch.setattr(rig.executor, "start_warmup", launch_once)
    rig.s.tick()
    rig.now += 10
    rig.s.tick()
    assert len(ids) == 2 and ids[0] == ids[1]
    rig.now += 10
    rig.s.tick()
    assert rig.inst()["state"] == "retained_idle"
