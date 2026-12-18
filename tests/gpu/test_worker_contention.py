"""Deterministic interleavings of the persistent worker, its other lanes and the watchdog."""

import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest
from app.admission import _validate_allocation
from app.common import APIError
from app.db import Store
from app.gpu.artifacts import LocalArtifactStore
from app.gpu.compute import MockGPUExecutor
from app.gpu.mcp import MCPGPUExecutor, MCPTransient
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from test_serial_queue_and_handoff import (
    MultiSpecProvider,
    _create_colab_job,
    _make_scheduler,
    _setup_account,
)
from test_shared_review import rig as rig
from test_transfer_isolation import run_code


def personal(mode, until="uploading"):
    repo = Repository(Store("sqlite://"))
    _setup_account(repo)
    provider = MultiSpecProvider()
    executor = MockGPUExecutor(polls_before_complete=0)
    first, other = (_make_scheduler(repo, provider, executor) for _ in range(2))
    job = _create_colab_job(repo, "A", lifecycle=mode)
    for _ in range(12):
        first.tick()
        job = repo.get("jobs", job["id"])
        if job["state"] == until:
            break
    assert job["state"] == until
    return first, other, provider, job


def enqueue(other, instance_id):
    job = _create_colab_job(other.store, "B", instance_id=instance_id)
    for _ in range(2):
        job = other._advance(job)
    assert job["state"] == "waiting_for_capacity"
    return job


@pytest.mark.parametrize("overlap", [False, True])
def test_claimed_successor_keeps_locked_machine(monkeypatch, overlap):
    first, other, provider, a = personal("save")
    b = enqueue(other, a["instance_id"])
    entered, resume = threading.Event(), threading.Event()
    advance = other._advance

    def pause(job):
        assert job["id"] == b["id"]
        entered.set()
        assert resume.wait(10)
        return advance(job)

    monkeypatch.setattr(other, "_advance", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        # First lane holds A's claim through upload. B is the only claimable job.
        original = first._upload
        held = None

        def upload(job):
            nonlocal held
            held = pool.submit(other.tick_jobs)
            assert entered.wait(5)
            if not overlap:
                resume.set()
                held.result()
            return original(job)

        monkeypatch.setattr(first, "_upload", upload)
        try:
            first.tick_jobs()
            first.tick_jobs()
            assert not provider.delete_calls
        finally:
            resume.set()
        assert held.result()["job_id"] == b["id"]
    for _ in range(8):
        first.tick_jobs()
        if first.store.get("jobs", b["id"])["state"] == "running":
            break
    running = first.store.get("jobs", b["id"])
    assert running["state"] == "running" and running["lease_id"] == a["lease_id"]
    assert provider.create_calls == 1 and provider.delete_calls == 0


def test_expired_successor_claim_is_recovered_under_phase_lock():
    first, other, provider, a = personal("save")
    first.tick_jobs()
    b = enqueue(other, a["instance_id"])
    first.store.update(
        "jobs", b["id"], dict(claim_token="expired", claim_until=first.clock() - 1), b["owner_id"]
    )
    with first.db_store.upload_lock("gpu-phase:" + b["id"]) as acquired:
        assert acquired
        first.tick_jobs()
        assert first.store.get("jobs", b["id"])["claim_token"] == "expired"
        assert first.store.get("jobs", a["id"])["state"] == "cleaning_up"
    first.tick_jobs()
    assert first.store.get("jobs", b["id"])["lease_id"] == a["lease_id"]
    assert provider.create_calls == 1 and provider.delete_calls == 0


@pytest.mark.parametrize(("locked", "spare"), [(True, False), (False, False), (False, True)])
def test_queue_during_retention_transition(monkeypatch, locked, spare):
    first, other, provider, a = personal("retain")
    expected_lease = a["lease_id"]
    if spare:
        hot = _create_colab_job(other.store, "spare", lifecycle="retain", queue_mode="new_instance")
        for _ in range(12):
            hot = other._advance(hot)
            if hot["state"] == "completed":
                break
        assert hot["state"] == "completed" and hot["instance_id"] != a["instance_id"]
        expected_lease = hot["lease_id"]
    first.tick_jobs()
    original = first.instance_service.complete

    def pause(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result["state"] == "retained_idle"
        b = enqueue(other, a["instance_id"] if locked else None)
        other._advance(b)
        return result

    monkeypatch.setattr(first.instance_service, "complete", pause)
    first.tick_jobs()
    (b,) = [j for j in first.store.list("jobs") if j["state"] != "completed"]
    for _ in range(8):
        first.tick_jobs()
        b = first.store.get("jobs", b["id"])
        if b["state"] == "running":
            break
    assert provider.create_calls == (2 if spare else 1) and provider.delete_calls == 0
    assert b["state"] == "running" and b["lease_id"] == expected_lease
    assert first.store.get("leases", expected_lease)["owner_job_id"] == b["id"]


@pytest.mark.parametrize("stage", ["normal", "created", "before_start", "after_start", "after_poll"])
def test_warmup_during_dispatch_contention(rig, monkeypatch, stage):
    other = Scheduler(rig.repo, config=rig.s.config, clock=rig.s.clock)
    entered, resume = threading.Event(), threading.Event()

    def pause():
        entered.set()
        assert resume.wait(10)
        return None, None

    monkeypatch.setattr(other, "_claim_next_job", pause)
    original = rig.store.dispatch_lock
    held = None

    @contextmanager
    def lock():
        with original() as acquired:
            if not acquired:
                resume.set()
                held.result()
            yield acquired

    monkeypatch.setattr(rig.store, "dispatch_lock", lock)
    start = Mock(wraps=rig.executor.start_warmup)
    poll = Mock(wraps=rig.executor.poll_warmup)
    monkeypatch.setattr(rig.executor, "start_warmup", start)
    monkeypatch.setattr(rig.executor, "poll_warmup", poll)
    targets = {
        "created": (rig.provider, "create"),
        "before_start": (rig.s, "_warm_targets"),
        "after_start": (rig.executor, "start_warmup"),
        "after_poll": (rig.executor, "poll_warmup"),
    }
    with ThreadPoolExecutor(max_workers=1) as pool:
        if stage in targets:
            obj, name = targets[stage]
            action = getattr(obj, name)

            def overlap(*args, **kwargs):
                nonlocal held
                result = action(*args, **kwargs)
                held = pool.submit(other.tick_jobs)
                assert entered.wait(5)
                return result

            monkeypatch.setattr(obj, name, overlap)
        try:
            rig.create("colab", warmup_mode="selected", warmup_workflows=["demo-mock"])
            assert rig.inst()["state"] == "warming" and rig.lease().get("handle")
            if stage == "created":
                resume.set()
                held.result()
            rig.s._tick_shared_instances()
            assert rig.inst()["state"] == "warming" and rig.inst()["warmup"]["execution_id"]
            if stage != "after_poll":
                resume.set()
                if held:
                    held.result()
            rig.now += 11
            rig.s._tick_shared_instances()
        finally:
            resume.set()
        if held:
            assert held.result()["acquired"]
    assert rig.inst()["state"] == "retained_idle"
    assert rig.inst()["warmup"]["state"] == "ready"
    assert rig.provider.create_calls == start.call_count == poll.call_count == 1
    assert rig.provider.delete_calls == 0


def test_admission_timeout_after_start_retries_only_commit(rig, monkeypatch):
    rig.create("colab", warmup_mode="selected", warmup_workflows=["demo-mock"])
    admission = rig.store.admission_lock
    start = rig.executor.start_warmup
    busy = False
    launches = []

    def launch(handle, args, eid):
        nonlocal busy
        result = start(handle, args, eid)
        launches.append(eid)
        busy = True
        return result

    @contextmanager
    def lock(*args, **kwargs):
        nonlocal busy
        if busy:
            busy = False
            yield False
            return
        with admission(*args, **kwargs) as acquired:
            yield acquired

    monkeypatch.setattr(rig.store, "admission_lock", lock)
    monkeypatch.setattr(rig.executor, "start_warmup", launch)
    rig.s._tick_shared_instances()
    rig.now += 11
    rig.s._tick_shared_instances()
    assert rig.inst()["state"] == "retained_idle"
    assert rig.inst()["warmup"]["state"] == "ready"
    assert len(launches) == 1 and rig.provider.create_calls == 1 and not rig.provider.delete_calls


def test_personal_lease_deadline_still_bounds_mcp_transfer(monkeypatch):
    scheduler, _, provider, job = personal("save", until="running")
    assert job["deadline_epoch"] > scheduler.clock()
    scheduler.store.update(
        "leases", job["lease_id"], dict(deadline_epoch=scheduler.clock() - 1), job["owner_id"]
    )
    executor = MCPGPUExecutor(scheduler.store, job["owner_id"], google=object())
    poll = Mock()
    monkeypatch.setattr(executor, "poll", poll)
    monkeypatch.setattr(scheduler, "executor_factory", lambda _: executor)
    scheduler.tick_jobs()
    result = scheduler.store.get("jobs", job["id"])
    assert result["state"] == "cleaning_up" and result["error_code"] == "gpu_timeout"
    assert not poll.called and not provider.delete_calls


@pytest.mark.parametrize("drain", ["before_poll", "second_chunk"])
def test_shared_keepalive_expiry_allows_bound_mcp_delivery(rig, monkeypatch, tmp_path, drain):
    rig.create("colab", keepalive_minutes=30)
    rig.now += 29 * 60
    jid = rig.job("a", lock=True)
    job = rig.run(jid, "loading")
    mock_name = rig.lease()["handle"]["runtime_name"]
    handle = dict(rig.lease()["handle"], runtime_name="runtimes/" + rig.lease()["runtime_id"])
    # MockColabProvider only accepts its own name on delete. Restore the
    # prefix during recovery and let it check the runtime and request IDs.
    recover = rig.provider.recover_handle
    monkeypatch.setattr(rig.provider, "recover_handle", lambda h: recover(dict(h, runtime_name=mock_name)))
    rig.repo.update("leases", job["lease_id"], dict(handle=handle), "owner")
    job = rig.run(jid, "running")
    eid = job["execution_id"]
    root = tmp_path / eid
    root.mkdir()
    data = b"RIFF0000WAVE" + b"a" * 1500
    item = dict(
        filename="track.wav",
        path="track.wav",
        size_bytes=len(data),
        mime="audio/wav",
        sha256=hashlib.sha256(data).hexdigest(),
    )
    (root / "track.wav").write_bytes(data)
    (root / "status.json").write_text(json.dumps({"state": "completed"}))
    (root / "meta.json").write_text(json.dumps(dict(execution_id=eid, artifacts=[item])))
    monkeypatch.setattr("app.gpu.mcp._CHUNK", 1024)
    executor = MCPGPUExecutor(rig.repo, "owner", account_id=rig.account, google=object())
    offsets = []

    def expire_keepalive():
        rig.now += 120
        rig.s.watchdog()
        assert rig.inst()["state"] == "draining" and not rig.provider.delete_calls
        assert rig.lease()["deadline_epoch"] < rig.now
        assert job["deadline_epoch"] - rig.now == pytest.approx(1680)
        assert not rig.s._expired(job)
        with pytest.raises(APIError) as err:
            _validate_allocation(rig.repo, {"id": "b"}, dict(instance_id=rig.id, provider="colab"))
        assert err.value.code == "SHARED_INSTANCE_DRAINING"

    def rpc(method, params):
        if params["name"] == "create_session":
            return dict(name=handle["runtime_name"] + "/sessions/mock")
        result = run_code(params["arguments"]["code"], tmp_path)
        if "offset" in result:
            offsets.append(result["offset"])
            if drain == "second_chunk" and len(offsets) == 2:
                expire_keepalive()
        return {"stdout": json.dumps(result)}

    if drain == "before_poll":
        expire_keepalive()
    with monkeypatch.context() as poll:
        poll.setattr(executor, "_rpc", Mock(side_effect=rpc))
        poll.setattr(rig.s, "executor_factory", lambda _: executor)
        rig.s.tick_jobs()
        current = rig.repo.get("jobs", jid)
        assert (current["state"], current.get("error_code"), executor._rpc.call_count) == (
            "uploading",
            None,
            4,
        )
    assert offsets == [0, 1024] and not rig.provider.delete_calls
    (aid,) = rig.run(jid, "completed")["output_asset_ids"]
    assert rig.store.get("assets", aid, "a")["sha256"] == item["sha256"]
    assert rig.inst()["state"] == "releasing"
    rig.s.watchdog()
    assert rig.inst()["state"] == "deleted" and rig.provider.delete_calls == 1


@pytest.mark.parametrize(
    ("stop", "draining"),
    [
        (s, False)
        for s in (
            "none",
            "deadline",
            "cancel",
            "lease",
            "retry",
            "partial",
            "metadata",
            "claim",
            "io_timeout",
        )
    ]
    + [(s, True) for s in ("deadline", "cancel", "lease")],
)
def test_transfer_observes_live_binding_and_returns_claim(rig, monkeypatch, tmp_path, stop, draining):
    if draining:
        rig.create("colab", keepalive_minutes=30)
        rig.now += 29 * 60
    else:
        rig.create("colab")
    jid = rig.job("a", lock=True)
    job = rig.run(jid, "loading")
    # Keep the same Colab-shaped identity for mock start, MCP reads and mock purge.
    handle = dict(rig.lease()["handle"], runtime_name="runtimes/" + rig.lease()["runtime_id"])
    rig.repo.update("leases", job["lease_id"], dict(handle=handle), "owner")
    job = rig.run(jid, "running")
    eid = job["execution_id"]
    root = tmp_path / eid
    root.mkdir()
    data = b"a" * ((128 if stop == "deadline" else 8) * 1024)
    (root / "audio.wav").write_bytes(data)
    (root / "status.json").write_text(json.dumps({"state": "completed"}))
    item = dict(
        filename="audio.wav",
        path="audio.wav",
        size_bytes=len(data),
        mime="audio/wav",
        sha256=hashlib.sha256(data).hexdigest(),
    )
    (root / "meta.json").write_text(json.dumps(dict(execution_id=eid, artifacts=[item])))
    objects = LocalArtifactStore(tmp_path / "assets" / "artifacts")
    executor = MCPGPUExecutor(
        rig.repo,
        "owner",
        account_id=rig.account,
        google=Mock(access_token=lambda _: "fake"),
        artifact_store=objects,
    )
    calls = []
    append = Mock(wraps=objects.append)
    monkeypatch.setattr(objects, "append", append)
    orig_factory = rig.s.executor_factory
    rig.s.executor_factory = lambda _: executor
    rig.now = job["deadline_epoch"] - (1 if stop in ("deadline", "retry", "io_timeout") else 120)
    if draining:
        rig.s.watchdog()
        assert rig.inst()["state"] == "draining" and not rig.s._expired(job)
    during_io = []
    if stop == "deadline":
        rig.s.config = replace(rig.s.config, claim_ttl_seconds=1)

    def rpc(method, params):
        if params["name"] == "create_session":
            return dict(name=handle["runtime_name"] + "/sessions/mock")
        code = params["arguments"]["code"]
        result = run_code(code, tmp_path)
        if stop == "metadata" and "offset" not in result:
            return {"outputTruncated": True}
        if "offset" in result:
            calls.append(result["offset"])
            if stop == "partial" and result["offset"] == 1024:
                rig.s.cancel("a", jid)
            if stop == "metadata":
                assert "total" in result
                rig.s.cancel("a", jid)
            rig.now += 4
            if len(calls) == 1:
                if stop == "deadline":
                    # The claim has expired, but the original lane is still
                    # executing this read. Only it may return the phase lock.
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        during_io.append(pool.submit(rig.s.watchdog).result(timeout=5))
                if stop == "cancel":
                    rig.s.cancel("a", jid)
                if stop == "lease":
                    rig.repo.update(
                        "leases",
                        job["lease_id"],
                        dict(owner_job_id="B", current_job_id="B", active_job_owner_id="b"),
                        "owner",
                    )
                if stop == "claim":
                    rig.repo.update("jobs", jid, dict(claim_token="new-worker"), "a")
                if stop == "retry":
                    raise MCPTransient("mock timeout")
            if len(result["content"]) > 2000:
                return {"outputTruncated": True}
        return {"stdout": json.dumps(result)}

    def post(*args, **kwargs):
        calls.append(kwargs.get("timeout"))
        rig.now += 4
        raise httpx.ReadTimeout("offline")

    if stop == "io_timeout":
        monkeypatch.setattr("app.gpu.mcp.time", Mock())
        monkeypatch.setattr(executor.client, "post", post)
    else:
        monkeypatch.setattr(executor, "_rpc", rpc)
    rig.s.tick_jobs()
    rig.s.executor_factory = orig_factory
    current = rig.repo.get("jobs", jid)
    if stop == "claim":
        assert current["claim_token"] == "new-worker" and current["state"] == "running"
        assert calls == [0] and not append.called and not rig.provider.delete_calls
        return
    assert not current.get("claim_token")
    if stop == "deadline":
        assert len(during_io) == 1 and during_io[0]["acquired"] and during_io[0]["recovered"] == 0
    if stop == "none":
        assert current["state"] == "uploading" and len(calls) > 8
        return
    if stop == "partial":
        assert calls[-1] == 1024 and not any(calls[:-1])
        assert append.call_count == 1
    else:
        assert calls == ([pytest.approx(1, abs=1e-5)] if stop == "io_timeout" else [0])
        assert not append.called
    if stop == "lease":
        assert rig.lease()["owner_job_id"] == "B" and not rig.provider.delete_calls
        return
    assert current["state"] == "cleaning_up"
    rig.now += 2
    assert rig.s.watchdog()["recovered"] == 1
    final = rig.repo.get("jobs", jid)
    if stop in ("cancel", "metadata", "partial"):
        assert final["state"] == "cancelled"
    else:
        assert final["state"] == "failed" and final["error_code"] == "gpu_timeout"
    assert rig.inst()["state"] == ("releasing" if draining else "retained_idle")
    (row,) = rig.repo.list("usage", "a")
    assert row["ended_at"] == rig.now
    if stop == "deadline":
        assert row["ended_at"] == job["deadline_epoch"] + 5
        assert row["minutes"] == pytest.approx(30 + 5 / 60)
    assert row["minutes"] == pytest.approx((rig.now - row["started_at"]) / 60)
    assert rig.provider.create_calls == 1 and not rig.provider.delete_calls
