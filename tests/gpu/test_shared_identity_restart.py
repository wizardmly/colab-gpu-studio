"""Restart the API with persistent records produced by the real shared scheduler."""

import pytest
from app.config import settings
from app.db import Store
from app.gpu.repository import Repository
from app.main import app
from fastapi.testclient import TestClient
from sqlalchemy import text
from starlette.datastructures import State
from test_shared_allocation_races import ready_machine
from test_shared_keepalive import Rig


@pytest.fixture
def shared(monkeypatch, tmp_path):
    url = f"sqlite:///{tmp_path / 'shared.db'}"
    rig = Rig(monkeypatch, tmp_path, database_url=url)
    # Rig injects MockColabProvider and MockGPUExecutor even for Colab policy.
    rig.create(provider="colab")
    yield rig
    rig.store.engine.dispose()


def snapshot(store):
    with store.engine.connect() as conn:
        return {
            table: conn.execute(text(f"SELECT * FROM gpu_{table} ORDER BY id")).all()
            for table in (
                "jobs",
                "executions",
                "instances",
                "accounts",
                "leases",
                "instance_usage_segments",
                "usage",
                "credentials",
            )
        }


def restart(rig, monkeypatch):
    before = snapshot(rig.store)
    url = str(rig.store.engine.url)
    rig.store.engine.dispose()
    store = Store(url)
    try:
        Repository(store)
        assert snapshot(store) == before
    finally:
        store.engine.dispose()
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setattr(app, "state", State())
    with TestClient(app) as client:
        reopened = app.state.repo.store
        try:
            assert reopened.engine is not store.engine and str(reopened.engine.url) == url
            assert client.get("/api/health").json()["status"] == "ok"
            assert snapshot(reopened) == before
        finally:
            reopened.engine.dispose()


def test_recovered_legacy_cancel_restart(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, tmp_path, database_url=f"sqlite:///{tmp_path / 'cancel.db'}")
    with ready_machine(rig) as calls:
        jid = rig.job(lock=True)
        job = rig.run(jid, "allocating")
        assert not job.get("execution_id")
        rig.repo.update("jobs", jid, dict(state="cancelled", cancel_requested=True), "a")
        for state in ("busy", "releasing", "deleted"):
            assert rig.inst()["state"] == state
            restart(rig, monkeypatch)
            rig.now += 60
            rig.s._tick_shared_instances()
        restart(rig, monkeypatch)
        assert calls.count("DELETE") == 1
        assert not rig.repo.list("executions")
        assert not rig.service.usage("a") and not rig.repo.list("usage", "a")
        for ledger in ("instance_usage_segments", "usage"):
            rows = rig.repo.list(ledger, "owner")
            assert sum(row["total_duration_seconds"] for row in rows) == pytest.approx(120)
        cancelled = rig.repo.get("jobs", jid, "a")
        assert cancelled["state"] == "cancelled" and cancelled["account_id"] == job["account_id"]
        assert not cancelled["lease_id"] and not cancelled["instance_id"]
        assert any(
            event.get("job_id") == jid and event.get("instance_id") == rig.id and event["state"] == "busy"
            for event in rig.repo.list("events", "owner")
        )
        # Neither lost_job nor a historical bind event authorizes restoring a
        # cross-owner link without an execution or a member usage segment.
        assert rig.inst()["release_reason"] == "lost_job"
        rig.repo.update("jobs", jid, {"instance_id": rig.id}, "a")
        rejects_restart(rig)


@pytest.mark.parametrize("stage", ["busy", "draining", "releasing", "retained_idle", "deleted", "reused"])
def test_shared_restart(shared, stage, monkeypatch):
    rig = shared
    jid = rig.job(lock=True)
    job = rig.run(jid, "running")
    assert rig.inst()["current_job_id"] == jid and rig.lease()["active_job_owner_id"] == "a"
    if stage in {"draining", "releasing"}:
        mode = "graceful" if stage == "draining" else "force"
        rig.service.stop("owner", rig.id, "stop", stop_mode=mode, force_interrupt_active_job=True)
    elif stage != "busy":
        rig.now += 60
        job = rig.run(jid, "completed")
        assert not job["lease_id"] and not rig.inst()["current_job_id"]
        if stage == "deleted":
            rig.service.stop("owner", rig.id, "stop", stop_mode="graceful")
            rig.s.tick()
            assert rig.lease()["state"] == "deleted"
        if stage == "reused":
            rig.run(rig.job("b", lock=True), "running")
    assert rig.inst()["state"] == ("busy" if stage == "reused" else stage)
    execution = rig.repo.get("executions", job["execution_id"], "a")
    assert execution["instance_id"] == job["instance_id"] == rig.id
    assert execution["lease_id"] == rig.lease()["id"]
    restart(rig, monkeypatch)


@pytest.mark.parametrize("stage", ["allocating", "starting", "cancelled", "uploading", "detached", "retry"])
def test_shared_between_transactions(shared, stage, monkeypatch):
    rig = shared
    jid = rig.job(lock=True)
    if stage in {"allocating", "cancelled"}:
        job = rig.run(jid, "allocating")
        assert not job.get("execution_id") and rig.inst()["current_job_id"] == jid
        if stage == "cancelled":
            rig.s.cancel("a", jid)
            rig.run(jid, "cancelled")
    elif stage == "starting":
        rig.run(jid, "loading")
        rig.repo.prepare_execution(jid, "a", rig.lease()["id"], rig.now)
    elif stage == "uploading":
        rig.run(jid, "uploading")
    elif stage == "detached":
        job = rig.run(jid, "cleaning_up")
        rig.service.complete(job, purged=True)
        assert not rig.inst()["current_job_id"] and rig.repo.get("jobs", jid)["lease_id"]
    else:
        job = rig.run(jid, "running")
        rig.s.cancel("a", jid)
        rig.run(jid, "cancelled")
        queued = rig.repo.retry_attempt(jid, "a", "retry")
        assert queued["attempt_history"][-1]["execution_id"] == job["execution_id"]
    restart(rig, monkeypatch)


@pytest.mark.parametrize("state", ["running", "completed"])
def test_shared_repairs_only_missing_copies(shared, state, monkeypatch):
    rig = shared
    job = rig.run(rig.job(), state)
    with rig.store.engine.begin() as conn:
        conn.execute(text("UPDATE gpu_jobs SET instance_id=NULL, data=json_remove(data, '$.account_id')"))
        conn.execute(
            text("UPDATE gpu_executions SET account_id=NULL, data=json_remove(data, '$.instance_id')")
        )
        conn.execute(text("UPDATE gpu_leases SET instance_id=NULL"))
        conn.execute(text("UPDATE gpu_instances SET data=json_remove(data, '$.current_job_id')"))
    store = Store(str(rig.store.engine.url))
    try:
        Repository(store)
        with store.engine.connect() as conn:
            for table in ("jobs", "executions", "leases"):
                row = conn.execute(
                    text(
                        f"SELECT owner_id, instance_id, json_extract(data, '$.instance_id'), "
                        f"account_id, json_extract(data, '$.account_id') FROM gpu_{table}"
                    )
                ).one()
                assert tuple(row) == (
                    "owner" if table == "leases" else "a",
                    rig.id,
                    rig.id,
                    rig.account,
                    rig.account,
                )
            current = job["id"] if state == "running" else None
            assert conn.execute(
                text("SELECT current_job_id, json_extract(data, '$.current_job_id') FROM gpu_instances")
            ).one() == (current, current)
    finally:
        store.engine.dispose()
    restart(rig, monkeypatch)


def rejects_restart(rig):
    # The credentials pass runs first and would repair this missing copy.
    # A rejected reference must roll back that earlier write as well.
    with rig.store.engine.begin() as conn:
        conn.execute(text("UPDATE gpu_credentials SET account_id=NULL"))
    before = snapshot(rig.store)
    store = Store(str(rig.store.engine.url))
    try:
        with pytest.raises(ValueError, match="legacy .* owner mismatch"):
            Repository(store)
        assert snapshot(store) == before
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    ("table", "change"),
    [
        ("instances", "data=json_set(data, '$.is_shared', 0)"),
        ("instances", "data=json_set(data, '$.shared_created_by', 'b')"),
        ("instances", "owner_id='b'"),
        ("instances", "data=json_set(data, '$.lease_id', 'other')"),
        ("jobs", "data=json_remove(data, '$.shared_instance')"),
        ("jobs", "data=json_set(data, '$.shared_instance_owner_id', 'b')"),
        ("jobs", "data=json_set(data, '$.execution_id', 'absent')"),
        ("jobs", "data=json_set(data, '$.instance_id', 'other')"),
        ("jobs", "instance_id='other'"),
        ("executions", "owner_id='b'"),
        ("executions", "data=json_set(data, '$.job_id', 'other')"),
        ("executions", "data=json_set(data, '$.lease_id', 'other')"),
        ("executions", "data=json_set(data, '$.worker_session_id', 'other')"),
        ("executions", "data=json_set(data, '$.account_id', 'other')"),
        ("executions", "instance_id='other'"),
        ("accounts", "owner_id='b'"),
        ("leases", "owner_id='a'"),
        ("leases", "data=json_set(data, '$.shared_keepalive', 1)"),
        ("leases", "data=json_set(data, '$.instance_id', 'other')"),
        ("leases", "account_id='other'"),
        ("leases", "state='active'"),
        ("leases", "data=json_set(data, '$.runtime_id', 'other')"),
        ("instance_usage_segments", "owner_id='b'"),
    ],
)
def test_forged_shared_history_rolls_back(shared, table, change):
    shared.run(shared.job(), "completed")
    shared.service.stop("owner", shared.id, "stop")
    shared.s.tick()
    assert shared.inst()["state"] == "deleted"
    with shared.store.engine.begin() as conn:
        conn.execute(text(f"UPDATE gpu_{table} SET {change}"))
    rejects_restart(shared)


@pytest.mark.parametrize(
    ("table", "change"),
    [
        ("instances", "current_job_id=NULL"),
        ("instances", "data=json_set(data, '$.active_job_owner_id', 'b')"),
        ("instances", "data=json_set(data, '$.current_job_id', 'other')"),
        ("instances", "state='deleted'"),
        ("leases", "data=json_set(data, '$.active_job_owner_id', 'b')"),
        ("leases", "data=json_set(data, '$.current_job_id', 'other')"),
        ("leases", "data=json_set(data, '$.owner_job_id', 'other')"),
        ("leases", "data=json_set(data, '$.handle.owner_id', 'a')"),
        ("leases", "state='idle'"),
        ("jobs", "data=json_remove(data, '$.lease_id')"),
        ("jobs", "data=json_remove(data, '$.execution_id')"),
        ("executions", "state='completed'"),
    ],
)
def test_forged_active_binding(shared, table, change):
    shared.run(shared.job(), "running")
    with shared.store.engine.begin() as conn:
        conn.execute(text(f"UPDATE gpu_{table} SET {change}"))
    rejects_restart(shared)


@pytest.mark.parametrize(
    "forgery", ["unknown_user", "retagged_pair", "extra_execution", "reverse", "private", "lease"]
)
def test_approval_is_scoped_to_exact_row_and_direction(shared, forgery):
    job = shared.run(shared.job(), "completed")
    if forgery == "unknown_user":
        with shared.store.engine.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE id='a'"))
    elif forgery == "retagged_pair":
        with shared.store.engine.begin() as conn:
            conn.execute(text("UPDATE gpu_jobs SET owner_id='b'"))
            conn.execute(text("UPDATE gpu_executions SET owner_id='b'"))
    elif forgery == "extra_execution":
        execution = shared.repo.get("executions", job["execution_id"])
        shared.repo.create("executions", "a", execution)
    elif forgery == "reverse":
        shared.repo.create("instances", "owner", dict(is_shared=True, current_job_id=job["id"]))
    elif forgery == "private":
        private = shared.repo.create("instances", "b", dict(is_shared=False))
        shared.repo.create("jobs", "a", dict(instance_id=private["id"]))
    else:
        shared.repo.create("leases", "a", dict(instance_id=shared.id, shared_keepalive=True))
    rejects_restart(shared)
