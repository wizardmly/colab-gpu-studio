"""Only offline transports. Execute the generated Colab probes against temporary roots."""

import hashlib
import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from app import worker
from app.gpu.artifacts import LocalArtifactStore
from app.gpu.mcp import (
    MCPError,
    MCPGPUExecutor,
    MCPTruncated,
    build_bootstrap_code,
    build_cancel_code,
    build_purge_code,
)
from app.gpu.scheduler import Scheduler
from app.storage import asset_path
from test_shared_keepalive import Rig


def run_code(code, base):
    code = code.replace("signal.SIGKILL", "9")  # Linux signal number, unavailable on Windows
    out = []
    code = code.replace("/content/ai-studio", base.as_posix()).replace(
        "'/proc'", repr((base / "proc").as_posix())
    )
    exec(compile(code, "offline-probe", "exec"), {"print": out.append})
    return json.loads(out[-1])


@pytest.mark.parametrize("flag", [False, "false", "False", 0, "0"])
def test_explicit_false_is_not_truncation(flag):
    value = MCPGPUExecutor._tool_value({"structuredContent": {"stdout": "{}", "outputTruncated": flag}})
    assert value == {}


@pytest.mark.parametrize("flag", [2, None, [], {}, "no", "partial", 0.0])
def test_ambiguous_flag_fails_closed(flag):
    with pytest.raises(MCPError, match="invalid Colab truncation flag"):
        MCPGPUExecutor._tool_value({"stdout": "{}", "outputTruncated": flag})


def test_execution_error_precedes_truncation(caplog):
    with pytest.raises(MCPError) as exc:
        MCPGPUExecutor._tool_value(
            {"executionError": {"name": "private-name", "value": "private-log"}, "outputTruncated": True}
        )
    assert not isinstance(exc.value, MCPTruncated)
    assert "private" not in str(exc.value) + caplog.text


def offline_executor(base, eid):
    executor = object.__new__(MCPGPUExecutor)
    executor.owner_id = "owner"
    executor.artifact_store = LocalArtifactStore(base / "objects")
    executor._session = lambda *_: "offline"
    root = base / eid
    root.mkdir()
    (root / "status.json").write_text(json.dumps(dict(state="completed")))
    (root / "worker.log").write_text("private-log" * 1024)
    return executor, root


def test_windowed_probe_and_media_resume_same_offset(tmp_path, caplog):
    eid = str(uuid.uuid4())
    executor, root = offline_executor(tmp_path, eid)
    content = b"private-audio---" * 2048
    (root / "track.wav").write_bytes(content)
    item = dict(
        path="track.wav",
        filename="track.wav",
        mime="audio/wav",
        size_bytes=len(content),
        metadata=dict(notes="private-note" * 1300),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    (root / "meta.json").write_text(json.dumps(dict(execution_id=eid, artifacts=[item])))
    probes, offsets, ids = [], [], set()

    def execute(handle, session, rid, code):
        assert rid not in ids and "Popen" not in code
        ids.add(rid)
        result = run_code(code, tmp_path)
        if "status.json" in code:
            probes.append("runtime_logs" in result)
        else:
            offsets.append((result["offset"], int(re.search(r"_chunk = _f.read\((\d+)\)", code)[1])))
        raw = json.dumps(result)
        limit = 5000 if result.get("offset", 0) > 0 else 8000
        return executor._tool_value(
            {
                "structuredContent": {
                    "outputTruncated": "true" if len(raw) > limit else "false",
                    "stdout": raw[:limit],
                }
            }
        )

    executor._exec_code_on_handle = execute
    job = dict(id="A", owner_id="a", execution_id=eid)
    result = executor.poll({}, job)
    verified, path = executor.artifact_store.verify_manifest(result["artifacts"][0], "a", eid)
    assert verified["size_bytes"] == len(content) and path.read_bytes() == content
    assert probes[:2] == [True, False] and len(probes) > 3
    assert offsets[:2] == [(0, 1048576), (0, 16384)]
    assert (4096, 4096) in offsets and (4096, 2048) in offsets
    assert (
        "private" not in caplog.text and "stage=metadata" in caplog.text and "stage=artifact" in caplog.text
    )
    offsets.clear()
    assert executor.poll({}, job)["artifacts"] == result["artifacts"] and not offsets


@pytest.mark.parametrize("mode", ["running", "changed_hash", "always"])
def test_probe_recovery_is_bounded(tmp_path, mode):
    eid = str(uuid.uuid4())
    executor, root = offline_executor(tmp_path, eid)
    (root / "status.json").write_text(json.dumps(dict(state="running")))
    calls = []

    def execute(handle, session, rid, code):
        calls.append(code)
        if mode == "always" or len(calls) <= (1 if mode == "running" else 2):
            raise MCPTruncated("truncated")
        value = run_code(code, tmp_path)
        if mode == "changed_hash":
            value["sha256"] = "0" * 64
        return value

    executor._exec_code_on_handle = execute
    if mode == "running":
        assert executor.poll_warmup({"owner_job_id": "warm"}, eid)["state"] == "running"
        assert "worker.log" not in calls[-1]
    else:
        with pytest.raises(MCPError, match="checksum" if mode == "changed_hash" else "minimum window"):
            executor.poll({}, dict(id="A", execution_id=eid))
    assert 2 <= len(calls) <= 13 and all("Popen" not in code for code in calls)


def test_cleanup_is_scoped_and_idempotent(tmp_path):
    eid, other = str(uuid.uuid4()), str(uuid.uuid4())
    root = tmp_path / eid
    root.mkdir()
    marker = root / "marker.json"
    marker.write_text(json.dumps(dict(execution_id=other)))
    for sibling in (other, ".warm/ComfyUI/input", ".warm-pool/key/ComfyUI/output", "ai-studio-other"):
        folder = tmp_path / sibling
        folder.mkdir(parents=True)
        (folder / "preserve").touch()
    cancel, purge = build_cancel_code(eid), build_purge_code(eid)
    assert "interrupt" not in cancel and "queue" not in cancel and "killpg" not in cancel
    for code in (cancel, purge):
        with pytest.raises(ValueError, match="wrong execution"):
            run_code(code, tmp_path)
    marker.write_text(json.dumps(dict(execution_id=eid)))
    assert run_code(cancel, tmp_path)["cancelled"]
    assert run_code(purge, tmp_path)["purged"] and run_code(purge, tmp_path)["purged"]
    assert not root.exists() and len(list(tmp_path.rglob("preserve"))) == 4
    with pytest.raises(ValueError, match="retired"):
        run_code(build_bootstrap_code(eid, {}, "pass"), tmp_path)


@pytest.mark.parametrize("fault", ["truncate", "cancel", "purge", "recover"])
def test_parallel_workers_distinct_tenants(monkeypatch, tmp_path, fault):
    rig = Rig(monkeypatch, tmp_path)
    first = rig.create()["id"]
    second = rig.create()["id"]
    assert first != second
    rig.id = first
    a = rig.job("a", lock=True)
    active = rig.run(a, "running")
    rig.id = second
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    poll, purge = rig.executor.poll, rig.executor.cancel_and_purge
    times, attempts = {}, []

    def blocked(handle, job):
        if job["id"] == a:
            times["a_start"] = time.perf_counter_ns()
            entered.set()
            assert release.wait(15)
            times["a_end"] = time.perf_counter_ns()
            if fault == "truncate":
                raise MCPTruncated("truncated")
        else:
            times["b_start"] = time.perf_counter_ns()
        result = poll(handle, job)
        if job["id"] == b:
            times["b_end"] = time.perf_counter_ns()
        return result

    def cleanup(handle, eid):
        if eid == active["execution_id"]:
            attempts.append(eid)
            if fault == "purge" or (fault == "recover" and len(attempts) < 2):
                raise TimeoutError("private-provider-error")
        return purge(handle, eid)

    monkeypatch.setattr(rig.executor, "poll", blocked)
    monkeypatch.setattr(rig.executor, "cancel_and_purge", cleanup)
    lane = Scheduler(
        rig.repo,
        config=rig.s.config,
        clock=rig.s.clock,
        provider_factory=rig.s.provider_factory,
        executor_factory=rig.s.executor_factory,
    )
    monkeypatch.setattr(worker, "Scheduler", lambda store: lane)
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(rig.s.tick_jobs)
        try:
            assert entered.wait(5)
            rig.now += rig.s.config.claim_ttl_seconds + 1
            b = rig.job("b", lock=True)
            if fault == "cancel":
                rig.s.cancel("a", a)
            fast = pool.submit(worker._job_loop, rig.store, 0.1, done)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                finished = rig.repo.get("jobs", b, "b")
                if finished["state"] in {"completed", "failed"}:
                    break
                time.sleep(0.02)
            assert finished["state"] == "completed" and not slow.done()
            assert rig.repo.get("jobs", a)["state"] == "running"
            assert rig.inst()["state"] == "retained_idle"
        finally:
            done.set()
            release.set()
        fast.result()
        slow.result()
    assert times["a_start"] < times["b_start"] < times["b_end"] < times["a_end"]
    assert rig.executor.start_calls == rig.provider.create_calls == 2
    assert rig.provider.delete_calls == 0
    assert active["execution_id"] != finished["execution_id"]
    outcome = {"truncate": "failed", "cancel": "cancelled"}.get(fault, "completed")
    final = rig.run(a, outcome)
    if fault == "truncate":
        assert final["error_code"] == "gpu_transfer_truncated"
    assert len(attempts) == {"purge": 3, "recover": 2}.get(fault, 1)
    assert rig.repo.get("instances", first)["state"] == (
        "quarantined" if fault == "purge" else "retained_idle"
    )
    assert rig.inst()["state"] == "retained_idle"
    (aid,) = finished["output_asset_ids"]
    asset = rig.store.get("assets", aid, "b")
    assert rig.store.get("assets", aid, "a") is None
    assert asset_path(asset).read_bytes() == rig.executor.output
    for owner, job, instance in (("a", final, first), ("b", finished, second)):
        for table in ("usage", "instance_usage_segments"):
            (row,) = rig.repo.list(table, owner)
            assert (row["job_id"], row["execution_id"], row["instance_id"]) == (
                job["id"],
                job["execution_id"],
                instance,
            )


def test_rebinding_between_cancel_and_purge_stops_old_control(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, tmp_path)
    rig.create()
    job = rig.run(rig.job(lock=True), "cleaning_up")
    lease = rig.lease()
    handle = dict(lease["handle"], runtime_name="runtimes/" + lease["runtime_id"])
    rig.repo.update("leases", lease["id"], {"handle": handle}, "owner")
    executor = object.__new__(MCPGPUExecutor)
    executor.store, executor.owner_id, executor.account_id = rig.repo, "owner", lease["account_id"]
    controls = []

    def rebind(*args):
        controls.append(args[-1])
        rig.repo.update(
            "leases",
            lease["id"],
            {
                "owner_job_id": "other",
                "current_job_id": "other",
                "active_job_owner_id": "b",
            },
            "owner",
        )
        return dict(execution_id=job["execution_id"], cancelled=True)

    executor._control = rebind
    with pytest.raises(MCPError):
        executor.cancel_and_purge(handle, str(uuid.uuid4()))
    assert not controls
    with pytest.raises(MCPError):
        executor.cancel_and_purge(handle, job["execution_id"])
    assert len(controls) == 1 and "rmtree" not in controls[0]
    assert rig.lease()["owner_job_id"] == "other" and rig.provider.delete_calls == 0


def test_stale_attempt_is_not_retried_or_handed_off(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, tmp_path)
    rig.create()
    job = rig.run(rig.job(lock=True), "cleaning_up")
    calls = []

    def lose_claim(handle, eid):
        calls.append(eid)
        rig.repo.update("jobs", job["id"], dict(claim_token="replacement"), "a")
        raise TimeoutError

    monkeypatch.setattr(rig.executor, "cancel_and_purge", lose_claim)
    rig.s._cleanup(job)
    rig.s._release_claim(job["id"], "old", "a")
    assert rig.repo.get("jobs", job["id"])["claim_token"] == "replacement"
    assert calls == [job["execution_id"]]
    assert rig.inst()["state"] == "busy" and rig.lease()["current_job_id"] == job["id"]
    assert not rig.provider.delete_calls and not rig.repo.list("usage", "a")


@pytest.mark.parametrize("locked", [False, True])
def test_batch_uses_only_allowed_idle_instances(monkeypatch, tmp_path, locked):
    rig = Rig(monkeypatch, tmp_path)
    first = rig.create()["id"]
    second = rig.create()["id"]
    policy = dict(provider="mock", queue_mode="queue", lifecycle="save")
    if locked:
        policy.update(instance_id=first, allocation="existing")
    child = dict(
        project_id="p",
        workflow_key="demo-mock",
        execution_policy=policy,
        requested_instance_id=first if locked else None,
        snapshot=dict(manifest=dict(compute_spec=rig.inst()["runtime_spec_reported"])),
    )
    batch, _ = rig.repo.create_batch("a", [child, child], "batch", {"mode": "save"})
    a, b = batch["job_ids"]
    rig.run(a, "running")
    entered, release = threading.Event(), threading.Event()
    poll = rig.executor.poll

    def pause(handle, job):
        if job["id"] == a:
            entered.set()
            assert release.wait(10)
        return poll(handle, job)

    monkeypatch.setattr(rig.executor, "poll", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(rig.s.tick_jobs)
        try:
            assert entered.wait(5)
            for _ in range(8):
                rig.s.tick_jobs()
                if rig.repo.get("jobs", b)["state"] == "running":
                    break
            follower = rig.repo.get("jobs", b)
            if locked:
                assert follower["queue_state"] == "waiting_shared_instance" and not follower.get("lease_id")
                assert rig.executor.start_calls == 1
            else:
                assert follower["state"] == "running" and rig.executor.max_concurrent == 2
                assert {rig.repo.get("jobs", a)["instance_id"], follower["instance_id"]} == {first, second}
        finally:
            release.set()
        pending.result()
    rig.run(a, "completed")
    rig.run(b, "completed")
    assert rig.provider.create_calls == 2 and not rig.provider.delete_calls
    assert rig.repo.get("batches", batch["id"])["finished_jobs"] == 2


def test_quarantine_and_watchdog_release_during_other_tenant_poll(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, tmp_path)
    first = rig.create()["id"]
    second = rig.create()["id"]
    b = rig.job("b", lock=True)
    b_active = rig.run(b, "running")
    entered, release = threading.Event(), threading.Event()
    poll, purge = rig.executor.poll, rig.executor.cancel_and_purge

    def block_b(handle, job):
        if job["id"] == b:
            entered.set()
            assert release.wait(12)
        return poll(handle, job)

    monkeypatch.setattr(rig.executor, "poll", block_b)
    with ThreadPoolExecutor(max_workers=1) as pool:
        blocked = pool.submit(rig.s.tick_jobs)
        try:
            assert entered.wait(5)
            rig.id = first
            a = rig.job("a", lock=True)
            a_active = rig.run(a, "running")
            calls = []

            def refuse_a(handle, eid):
                assert eid == a_active["execution_id"]
                calls.append(handle["runtime_id"])
                return False

            monkeypatch.setattr(rig.executor, "cancel_and_purge", refuse_a)
            rig.s.cancel("a", a)
            rig.run(a, "cancelled")
            assert calls == [rig.lease()["runtime_id"]] * 3
            assert rig.inst()["state"] == "quarantined"
            rig.s.watchdog()
            assert rig.provider.deleted == [rig.lease()["handle"]["runtime_name"]]
            assert rig.repo.get("instances", second)["current_job_id"] == b
            assert rig.repo.get("jobs", b)["execution_id"] == b_active["execution_id"]
            assert not blocked.done()
        finally:
            release.set()
        blocked.result()
    monkeypatch.setattr(rig.executor, "cancel_and_purge", purge)
    assert rig.run(b, "completed")["output_asset_ids"]
    assert rig.repo.get("instances", second)["state"] == "retained_idle"
