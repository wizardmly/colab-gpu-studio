"""Offline state-machine tests with a real SQL repository and a controlled clock."""

import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from app.admission import _validate_allocation
from app.common import APIError, current_user, envelope
from app.db import Store
from app.gpu import ccu
from app.gpu.colab import ColabAllocationError
from app.gpu.compute import GpuConfig, MockColabProvider, MockGPUExecutor
from app.gpu.instances import InstanceConflict
from app.gpu.registry import Registry
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from app.gpu.sharing import rank_shared_instances, spec_compatible_for_shared
from app.instance_routes import router
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

BASE = "/api/gpu/instances"


def spec(card, shape="STANDARD"):
    return dict(variant="VARIANT_GPU", accelerator=card, shape="SHAPE_" + shape)


class Rig:
    def __init__(self, monkeypatch, tmp_path, *, database_url="sqlite:///:memory:"):
        from app.config import settings

        monkeypatch.setattr(settings, "data_dir", tmp_path)
        monkeypatch.setenv("GPU_STORAGE", "local")
        self.store = Store(database_url)
        self.repo = Repository(self.store)
        self.now = time.time()
        self.provider = MockColabProvider()
        self.executor = MockGPUExecutor(polls_before_complete=0)
        self.s = Scheduler(
            self.repo,
            config=GpuConfig(real_enabled=True, unit_rate=0.05, daily_units=100),
            provider_factory=lambda job: self.provider,
            executor_factory=lambda job: self.executor,
            clock=lambda: self.now,
        )
        self.service = self.s.instance_service
        self.account = str(uuid.uuid4())
        self.repo.create(
            "accounts",
            "owner",
            dict(
                account_id=self.account,
                provider="colab",
                connected=True,
                enabled=True,
                alias="private-alias",
                budget=dict(daily=100),
            ),
            record_id=self.account,
        )
        self.credential = self.repo.create(
            "credentials", "owner", dict(account_id=self.account, purpose="colab", encrypted_refresh_token="test")
        )
        for uid in ("a", "b", "c"):
            self.store.create(
                "users",
                uid,
                dict(enabled=True, compute_policy=dict(allow_real_gpu=uid != "c")),
                record_id=uid,
            )
        self.viewer = "owner"
        app = FastAPI()
        app.state.repo, app.state.instance_service = self.repo, self.service
        app.dependency_overrides[current_user] = lambda: {
            "id": self.viewer,
            "role": "admin" if self.viewer == "owner" else "user",
        }

        @app.exception_handler(APIError)
        async def api_error(request: Request, exc: APIError):
            return JSONResponse(
                envelope(error=dict(code=exc.code, message=exc.message)), status_code=exc.status
            )

        app.include_router(router)
        self.client = TestClient(app)
        self.balances = {}
        monkeypatch.setattr(ccu, "read_state", lambda: {"snapshots": self.balances})

    def create(self, provider="mock", **options):
        self.kind = provider
        row = self.service.create_shared(
            "owner", str(uuid.uuid4()), provider=provider, **dict({"warmup_mode": "none"}, **options)
        )
        self.id = row["id"]
        self.s.tick()
        return self.inst()

    def inst(self):
        return self.repo.get("instances", self.id, "owner")

    def lease(self):
        return self.repo.get("leases", self.inst()["lease_id"], "owner")

    def job(self, uid="a", *, lock=False, workflow="demo-mock"):
        policy = dict(provider=self.kind, lifecycle="save", max_runtime_minutes=30)
        if lock:
            policy.update(instance_id=self.id, allocation="existing")
        row, _ = self.repo.create_job(
            uid,
            dict(project_id="p", workflow_key=workflow, execution_policy=policy),
            str(uuid.uuid4()),
            admitted=dict(
                snapshot=dict(manifest=dict(compute_spec=spec("T4"))),
                requested_instance_id=self.id if lock else None,
                created_epoch=self.now,
                budget_units=0.1,
            ),
        )
        return row["id"]

    def run(self, jid, state):
        for _ in range(35):
            job = self.repo.get("jobs", jid)
            if job["state"] == state:
                return job
            if job["state"] in {"failed", "cancelled", "completed"}:
                break
            self.s.tick()
        pytest.fail(
            str([job["state"], job.get("error_code"), job.get("error_message"), self.inst()["state"]])
        )


@pytest.fixture
def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path)


def test_t06_gpu_guard_and_ranking(rig):
    inst = rig.create(requested_spec=spec("T4"))
    for card, profile in [(spec("T4", "HIGHMEM"), dict(min_ram_gb=24)), (spec("L4"), dict(min_vram_gb=24))]:
        job = dict(snapshot=dict(manifest=dict(compute_spec=card), resource_profile=profile))
        with pytest.raises(APIError) as err:
            _validate_allocation(rig.repo, {"id": "a"}, dict(provider="mock", instance_id=rig.id), job=job)
        assert (err.value.status, err.value.code) == (422, "INSTANCE_SPEC_INCOMPATIBLE")
        assert not rank_shared_instances([inst], dict(job, execution_policy={"provider": "mock"}))
    l4 = dict(
        inst, runtime_spec_reported=spec("L4"), hardware_profile=dict(vram_total_mb=23034, ram_total_mb=54272)
    )
    assert spec_compatible_for_shared(l4, spec("L4"), {"min_vram_gb": 24, "min_ram_gb": 40})
    assert not spec_compatible_for_shared(l4, spec("L4"), {"min_ram_gb": 60})
    assert not spec_compatible_for_shared(l4, spec("T4"), {}, "specific")
    a100 = dict(l4, runtime_spec_reported=spec("A100"), warmup={"warmed_workflows": ["hot"]})
    assert rank_shared_instances([l4, a100], {"workflow_key": "hot"})[0] == a100


def test_t07_expiry_drains_and_delivers(rig):
    rig.create(keepalive_minutes=30)
    rig.now += 29 * 60
    jid = rig.job(lock=True)
    rig.run(jid, "running")
    rig.now += 120
    rig.s.watchdog()
    assert rig.inst()["state"] == "draining"
    with pytest.raises(APIError) as err:
        _validate_allocation(rig.repo, {"id": "b"}, dict(instance_id=rig.id, provider="mock"))
    assert err.value.code == "SHARED_INSTANCE_DRAINING"
    assert rig.run(jid, "completed")["output_asset_ids"]
    rig.s.watchdog()
    assert rig.inst()["state"] == "deleted" and rig.provider.delete_calls == 1


@pytest.mark.parametrize("mode", ["graceful", "force"])
def test_t08_stop(rig, mode):
    rig.create()
    jid = rig.job()
    rig.run(jid, "running")
    rig.now += 60
    if mode == "force":
        with pytest.raises(InstanceConflict, match="BUSY_CONFIRM"):
            rig.service.stop("owner", rig.id, "stop", stop_mode=mode)
    result = rig.service.stop("owner", rig.id, "stop", stop_mode=mode, force_interrupt_active_job=True)
    if mode == "graceful":
        assert result["state"] == "draining"
        rig.run(jid, "completed")
    else:
        assert rig.run(jid, "cancelled")["error_code"] == "SHARED_INSTANCE_STOPPED_BY_ADMIN"
        assert rig.repo.list("usage", "a")[0]["minutes"] == 1
    rig.s.tick()
    assert rig.inst()["state"] == "deleted"


@pytest.mark.parametrize("mode", ["timed", "unlimited"])
def test_t09_watchdog(rig, mode):
    Registry(rig.repo).bootstrap("owner")
    assert (
        rig.create(keepalive_mode=mode, warmup_mode="selected", warmup_workflows=["demo-mock"])["state"]
        == "warming"
    )
    for _ in range(2):
        rig.s.watchdog()
        rig.s.tick()
    assert rig.inst()["state"] == "retained_idle"
    rig.now += 600
    rig.s.watchdog()
    rig.s.keepalive_retained_instances()
    if mode == "unlimited":
        assert rig.lease()["deadline_epoch"] == rig.now + 43200
    jid = rig.job()
    rig.run(jid, "running")
    rig.s.watchdog()
    assert rig.lease()["active_job_owner_id"] == "a" and rig.provider.delete_calls == 0


@pytest.mark.parametrize("busy", [True, False])
@pytest.mark.parametrize("reason", ["budget_exhausted", "ccu_depleted", "account_revoked"])
def test_t10_limits(rig, busy, reason):
    rig.create(provider="colab")
    if busy:
        jid = rig.job()
        rig.run(jid, "running")
    if reason == "ccu_depleted":
        rig.balances[rig.account] = dict(balance=0.4)
    else:
        patch = {"enabled": False} if reason == "account_revoked" else {"budget": {"daily": 0}}
        rig.repo.update("accounts", rig.account, patch, "owner")
    rig.s.watchdog()
    assert rig.inst()["release_reason"] == reason
    if busy:
        assert rig.inst()["state"] == "draining"
        rig.run(jid, "completed")
        rig.s.tick()
    assert rig.inst()["state"] == "deleted"


@pytest.mark.parametrize("uid, limit", [("owner", 1.65), ("a", 1.65), ("a", 0.8)])
def test_shared_reuse_personal_quota(rig, uid, limit):
    from app.gpu.budgets import save_global

    rig.store.create("users", "owner", dict(enabled=True), record_id="owner")
    rig.store.update("users", uid, {"compute_policy": {"daily_units": limit, "allow_real_gpu": True}})
    save_global(rig.store, {"daily": 1.65, "monthly": "unlimited"})
    rig.create(provider="colab", keepalive_mode="unlimited")
    assert rig.inst()["retention_reserved"] == pytest.approx(1.64)
    jid = rig.job(uid, lock=True)
    if limit < 0.82:
        assert "用户每日" in rig.run(jid, "failed")["error_message"]
    else:
        rig.run(jid, "running")
        assert rig.inst()["budget_reserved"] == pytest.approx(0.82)


def test_t11_dual_ledger_and_quota(rig):
    rig.create(provider="colab", keepalive_mode="unlimited")
    rig.now += 600
    rig.s.keepalive_retained_instances()
    for uid, minutes in (("a", 15), ("b", 10)):
        if uid == "b":
            rig.now += 900
        jid = rig.job(uid)
        rig.run(jid, "running")
        rig.now += minutes * 60
        rig.run(jid, "completed")
        assert rig.inst()["state"] == "retained_idle"
    rig.store.update("users", "a", {"compute_policy": {"daily_units": 0.4}})
    assert rig.run(rig.job("a"), "failed")["error_code"] == "gpu_budget_exceeded"
    rig.now += 600
    rig.service.stop("owner", rig.id, "end")
    rig.s.watchdog()
    rig.s.watchdog()
    for table in ("usage", "instance_usage_segments"):
        rows = rig.repo.list(table)
        assert len(rows) == 3
        assert {r["owner_id"]: r["minutes"] for r in rows} == {"owner": 35, "a": 15, "b": 10}
        assert sum(r["estimated_units"] for r in rows) == pytest.approx(1.64)


def test_t13_fair_handoff(rig):
    rig.create()
    first = rig.job()
    rig.run(first, "running")
    siblings = [rig.job() for _ in range(3)]
    rig.now += 65
    other = rig.job("b")
    rig.now += 61
    rig.run(first, "completed")
    assert rig.inst()["current_job_id"] == other
    assert rig.lease()["active_job_owner_id"] == "b"
    rig.run(other, "completed")
    assert rig.inst()["current_job_id"] in siblings and rig.provider.create_calls == 1


@pytest.mark.parametrize("busy", [True, False])
def test_t14_reclaim(rig, monkeypatch, busy):
    rig.create()
    if busy:
        jid = rig.job()
        rig.run(jid, "running")
        monkeypatch.setattr(rig.executor, "poll", lambda *_: {"deleted": True})
        assert rig.run(jid, "failed")["error_code"] == "gpu_runtime_missing"
    else:
        monkeypatch.setattr(rig.provider, "keep_alive", lambda *_: {"deleted": True}, raising=False)
        rig.s.keepalive_retained_instances()
    assert rig.inst()["release_reason"] == "remote_reclaimed"
    assert rig.lease()["state"] == rig.inst()["state"] == "deleted"


def test_t15_revocation(rig):
    rig.create()
    first = rig.job("b")
    rig.run(first, "running")
    second = rig.job("b", lock=True)
    rig.service.update_sharing(
        "owner", rig.id, "limit", sharing_scope="selected_users", shared_user_ids=["a"]
    )
    rig.viewer = "b"
    assert not rig.client.get(BASE).json()["data"]
    rig.run(first, "completed")
    assert rig.run(second, "failed")["error_code"] == "SHARED_INSTANCE_ACCESS_REVOKED"


def test_t16_emergency_stop(rig):
    rig.create()
    jid = rig.job()
    rig.run(jid, "running")
    assert rig.s.stop("a")["instances_stopping"] == 0
    rig.run(jid, "cancelled")
    assert rig.inst()["state"] == "retained_idle"
    rig.run(rig.job("b"), "completed")
    assert rig.provider.delete_calls == 0 and rig.provider.create_calls == 1


@pytest.mark.parametrize("h3", [False, True])
def test_t17_replay_and_no_runtimes(rig, h3):
    if h3:
        rig.repo.create(
            "workflows", "owner", dict(workflow_key="minimax-h3-test", workflow_version=1, state="published",
                                       model_id="demo-mock", manifest=dict(compute_spec=spec("L4")))
        )

    def post(_):
        response = rig.client.post(
            BASE + "/shared",
            headers={"Idempotency-Key": "same"},
            json=dict(provider="mock", warmup_mode="all_published" if h3 else "none"),
        )
        assert response.status_code == 202, response.text
        return response.json()["data"]["id"]

    with ThreadPoolExecutor(2) as pool:
        identifiers = list(pool.map(post, range(2)))
    assert len(set(identifiers)) == len(rig.repo.list("instances")) == 1
    rig.id = identifiers[0]
    rig.provider.create_error = ColabAllocationError(8, "NO_RUNTIMES")
    rig.provider.fail_create_times = 1
    rig.s.tick()
    rig.s.tick()
    assert rig.inst()["provision_spec"]["attempted_pairs"][0][1] == "L4:SHAPE_STANDARD"
    assert rig.inst()["runtime_spec_reported"] == (spec("A100") if h3 else spec("T4", "HIGHMEM"))


def test_shared_patch_contract_and_replay(rig):
    Registry(rig.repo).bootstrap("owner")
    row = rig.create()
    path = BASE + "/" + rig.id
    changes = {"extend_minutes": 60, "expected_version": row["version"], "key": "extend"}
    reply = rig.client.patch(path + "/keepalive", json=changes)
    assert reply.status_code == 202
    assert reply.json()["data"]["keepalive_policy"]["max_minutes"] == 300
    assert rig.client.patch(path + "/keepalive", json=changes).status_code == 202
    assert rig.client.patch(path + "/keepalive", json={**changes, "extend_minutes": 120}).status_code == 409
    assert rig.client.patch(
        path + "/sharing",
        json={"sharing_scope": "selected_users", "shared_user_ids": ["b", "b"], "key": "share"},
    ).json()["data"]["shared_user_ids"] == ["b"]
    assert (
        rig.client.post(path + "/warmup", json=dict(warmup_workflows=["demo-mock"], key="warm")).status_code
        == 202
    )
    rig.s.tick()
    rig.s.tick()
    assert rig.inst()["warmup"]["warmed_workflows"] == ["demo-mock"]
    assert (
        rig.inst()["keepalive_policy"]["deadline_at"] == rig.lease()["deadline_epoch"] == rig.now + 300 * 60
    )


def test_t13_waits_on_busy_and_rechecks_access(rig):
    rig.create()
    first = rig.job()
    rig.run(first, "running")
    second = rig.job("b", lock=True)
    for _ in range(3):
        rig.s._advance(rig.repo.get("jobs", second))
    assert rig.repo.get("jobs", second)["queue_state"] == "waiting_shared_instance"
    assert rig.client.get(BASE).json()["data"][0]["queue_depth"] == 1
    rig.store.update("users", "b", {"enabled": False})
    rig.run(first, "completed")
    assert rig.inst()["state"] == "retained_idle"
    assert rig.run(second, "failed")["error_code"] == "SHARED_INSTANCE_ACCESS_REVOKED"


def test_t04_worker_failure_reuses_after_purge(rig):
    rig.create()
    rig.executor.fail_on_poll = True
    rig.run(rig.job(), "failed")
    assert rig.inst()["state"] == "retained_idle"
    rig.executor.fail_on_poll = False
    rig.run(rig.job("b"), "completed")
    assert rig.provider.create_calls == 1 and rig.provider.delete_calls == 0


def test_watchdog_reads_global_override_after_shared_boot(rig):
    from app.gpu.budgets import save_global

    rig.create(provider="colab")
    rig.repo.update("accounts", rig.account, {"budget": {"daily": "unlimited", "monthly": "unlimited"}}, "owner")
    save_global(rig.store, {"daily": "unlimited", "monthly": "unlimited"})
    assert rig.s._shared_limit(rig.inst(), {}) is None
    save_global(rig.store, {"daily": None, "monthly": 0})
    rig.s.watchdog()
    assert rig.inst()["release_reason"] == "budget_exhausted"
