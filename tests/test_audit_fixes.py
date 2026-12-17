"""Closed-loop regression tests covering P0/P1 backend & Colab worker fixes."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import ssl
import threading
import time
from email.message import Message
from types import SimpleNamespace

import httpx
from app import history_routes, main, review_routes, storage
from app.db import Store
from app.gpu import runtime_worker as worker
from app.gpu.compute import GpuConfig
from app.gpu.drive import DriveStorage
from app.gpu.google import GoogleService
from app.gpu.instances import InstanceService
from app.gpu.registry import Registry
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from app.security import encrypt_secret
from cryptography.fernet import Fernet
from fastapi.responses import FileResponse
from PIL import Image
from sqlalchemy import event
from starlette.datastructures import Headers


def _drive_coro(coro):
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    finally:
        coro.close()
    raise AssertionError("coroutine did not complete synchronously")


def test_ensure_schema_memoized_per_engine_executes_zero_sql_on_subsequent_init(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    try:
        Repository(store)
        sql_count = [0]

        def count_sql(_conn, _cursor, _stmt, _params, _ctx, _em):
            sql_count[0] += 1

        event.listen(store.engine, "before_cursor_execute", count_sql)
        try:
            Repository(store)
            Repository(store)
        finally:
            event.remove(store.engine, "before_cursor_execute", count_sql)
        assert sql_count[0] == 0
    finally:
        store.engine.dispose()


def test_instance_history_returns_200_with_output_assets(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.settings, "data_dir", tmp_path)
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    try:
        repo = Repository(store)
        owner = "owner-1"
        user = {"id": owner, "role": "admin"}
        proj = store.create("projects", owner, {"title": "p1"})
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (10, 20, 30)).save(buf, format="PNG")
        asset = storage.save_asset(store, owner, proj["id"], buf.getvalue(), "out.png")
        inst = repo.create("instances", owner, {"state": "busy"})
        job = repo.create(
            "jobs",
            owner,
            {
                "project_id": proj["id"],
                "instance_id": inst["id"],
                "state": "completed",
                "output_asset_ids": [asset["id"]],
            },
        )
        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)), state=SimpleNamespace(request_id="req-h"))
        resp = history_routes.instance_history(inst["id"], req, user=user, st=store)
        assert resp.status_code == 200
        data = json.loads(resp.body)["data"]
        assert len(data["jobs"]) == 1
        assert data["jobs"][0]["job_id"] == job["id"]
        assert data["jobs"][0]["artifacts"][0]["id"] == asset["id"]
    finally:
        store.engine.dispose()


def test_real_smoke_curated_lora_imports_from_admission_without_import_error():
    import inspect

    src = inspect.getsource(review_routes.real_smoke)
    assert "from .admission import _apply_loras" in src
    assert "from .main import _apply_loras" not in src


def test_retention_updates_lease_idle_deadline_and_clear(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    try:
        repo = Repository(store)
        owner = "owner-1"
        cfg = GpuConfig(real_enabled=True, daily_units=100, monthly_units=1000, max_job_units=50, unit_rate=0.027)
        svc = InstanceService(repo, config=cfg)
        acct = repo.create("accounts", owner, {"alias": "a1", "enabled": True, "allow_allocation": True, "budget": {"daily": 100}})
        inst = repo.create("instances", owner, {"account_id": acct["id"], "state": "busy", "idle_deadline_at": 1000.0})
        lease = repo.create(
            "leases",
            owner,
            {"account_id": acct["id"], "instance_id": inst["id"], "state": "active", "idle_deadline_at": 1000.0},
        )
        job = repo.create("jobs", owner, {"instance_id": inst["id"], "lease_id": lease["id"], "state": "running"})
        repo.update("instances", inst["id"], {"current_job_id": job["id"], "lease_id": lease["id"]}, owner)

        retained = svc.retention(owner, inst["id"], "retain", 30, "ret-k1")
        lease_retained = repo.get("leases", lease["id"], owner)
        assert lease_retained["idle_deadline_at"] == retained["idle_deadline_at"]
        assert lease_retained["retention_mode"] == "retain"

        cleared = svc.retention(owner, inst["id"], "save", 0, "ret-k2")
        lease_cleared = repo.get("leases", lease["id"], owner)
        assert cleared["idle_deadline_at"] is None
        assert lease_cleared["idle_deadline_at"] is None
        assert lease_cleared["retention_mode"] == "save"
    finally:
        store.engine.dispose()


def test_queue_handoff_no_double_budget_count_and_validate_failure_cleans_lease(tmp_path):
    class DummyColabProvider:
        name = "colab"
        real = True

        def availability(self, job):
            return {"available": True}

    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    try:
        owner = "owner-1"
        proj = store.create("projects", owner, {"title": "p"})
        repo = Repository(store)
        now = time.time()
        spec = {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"}
        cfg = GpuConfig(real_enabled=True, daily_units=1.5, monthly_units=100, max_job_units=10, unit_rate=0.027)
        sched = Scheduler(repo, provider_factory=lambda j: DummyColabProvider(), config=cfg)

        acct = repo.create("accounts", owner, {"alias": "a1", "enabled": True, "allow_allocation": True, "budget": {"daily": 100}})
        inst = repo.create("instances", owner, {"account_id": acct["id"], "state": "busy", "runtime_spec_requested": spec})
        j1 = repo.create(
            "jobs",
            owner,
            {
                "project_id": proj["id"],
                "state": "cleaning_up",
                "cleanup_final_state": "completed",
                "provider": "colab",
                "account_id": acct["id"],
                "instance_id": inst["id"],
                "estimated_units": 0.4,
                "budget_reserved": 0.4,
                "execution_policy": {"provider": "colab", "lifecycle": "save", "allocation": "auto"},
            },
        )
        lease = repo.create(
            "leases",
            owner,
            {
                "account_id": acct["id"],
                "instance_id": inst["id"],
                "owner_job_id": j1["id"],
                "state": "active",
                "deadline_epoch": now + 3600,
                "handle": {"id": "h1", "job_id": j1["id"], "owner_job_id": j1["id"]},
                "selected_spec": spec,
            },
        )
        j1 = repo.update("jobs", j1["id"], {"lease_id": lease["id"]}, owner)
        repo.update("instances", inst["id"], {"current_job_id": j1["id"], "lease_id": lease["id"]}, owner)
        j2 = repo.create(
            "jobs",
            owner,
            {
                "project_id": proj["id"],
                "state": "queued",
                "provider": "colab",
                "account_id": None,
                "max_runtime_minutes": 30,
                "execution_policy": {"provider": "colab", "lifecycle": "save", "allocation": "auto", "gpu_selection": "workflow"},
                "snapshot": {"manifest": {"compute_spec": spec, "dependencies": {"weight_files": []}}},
            },
        )

        handed = sched._try_queue_handoff(j1, lease)
        assert handed is not None
        j2_after = repo.get("jobs", j2["id"], owner)
        assert j2_after["budget_reserved"] > 0.8
        assert j2_after["lease_id"] == lease["id"]

        # Following job must NOT double-count its own budget_reserved in _validate.
        j2_val = sched._validate(j2_after)
        assert j2_val["state"] == "waiting_for_capacity"

        # If a job holding an active lease DOES exceed budget in _validate, it routes through cleaning_up!
        sched_tight = Scheduler(
            repo,
            provider_factory=lambda j: DummyColabProvider(),
            config=GpuConfig(real_enabled=True, daily_units=0.1, monthly_units=100, max_job_units=10, unit_rate=0.027),
        )
        j2_rejected = sched_tight._validate(j2_val)
        assert j2_rejected["state"] == "cleaning_up"
        assert j2_rejected["error_code"] == "gpu_budget_exceeded"
    finally:
        store.engine.dispose()


def test_repository_update_optimistic_locking_prevents_lost_updates(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    try:
        repo = Repository(store)
        owner = "owner-1"
        job = repo.create("jobs", owner, {"state": "running", "progress": 10, "cancel_requested": False})

        # Intercept the FIRST Core UPDATE to gpu_jobs so a second writer commits mid-read-modify-write.
        first_select_done = threading.Event()
        second_writer_done = threading.Event()
        armed = {"done": False}

        def on_sql(_conn, _cursor, stmt, _params, _ctx, _em):
            upper = stmt.lstrip().upper()
            if not armed["done"] and upper.startswith("UPDATE GPU_JOBS"):
                armed["done"] = True
                first_select_done.set()
                second_writer_done.wait(timeout=5.0)

        event.listen(store.engine, "before_cursor_execute", on_sql)
        res_a = {}

        def writer_a():
            res_a["row"] = repo.update("jobs", job["id"], {"progress": 50}, owner)

        t = threading.Thread(target=writer_a)
        t.start()
        assert first_select_done.wait(timeout=5.0)
        # Concurrent writer B updates cancel_requested=True while Writer A is mid-update
        repo.update("jobs", job["id"], {"cancel_requested": True}, owner)
        second_writer_done.set()
        t.join(timeout=5.0)
        event.remove(store.engine, "before_cursor_execute", on_sql)

        final = repo.get("jobs", job["id"], owner)
        assert final["progress"] == 50
        assert final["cancel_requested"] is True
        assert res_a["row"]["cancel_requested"] is True
    finally:
        store.engine.dispose()


def test_requeue_allocation_retry_enables_multi_account_failover_unless_pinned(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    try:
        repo = Repository(store)
        owner = "owner-1"
        svc = InstanceService(repo, config=GpuConfig(real_enabled=True, daily_units=100, monthly_units=1000, max_job_units=50, unit_rate=0.027))
        acct1 = repo.create("accounts", owner, {"alias": "a1", "enabled": True, "allow_allocation": True})
        repo.create("accounts", owner, {"alias": "a2", "enabled": True, "allow_allocation": True})

        j_auto = repo.create(
            "jobs",
            owner,
            {
                "state": "cleaning_up",
                "provider": "colab",
                "account_id": acct1["id"],
                "requested_account_id": None,
                "execution_policy": {"provider": "colab", "account_id": None, "failure_retry": "alloc", "failure_retry_max": 5},
            },
        )
        req_auto = repo.requeue_allocation_retry(j_auto["id"], owner, retry_count=1, retry_at=time.time() + 15, queue_gpu="L4", message="retry")
        assert req_auto["account_id"] is None
        assert svc._requested(req_auto, "account_id") is None

        j_pin = repo.create(
            "jobs",
            owner,
            {
                "state": "cleaning_up",
                "provider": "colab",
                "account_id": acct1["id"],
                "requested_account_id": acct1["id"],
                "execution_policy": {"provider": "colab", "account_id": acct1["id"], "failure_retry": "alloc", "failure_retry_max": 5},
            },
        )
        req_pin = repo.requeue_allocation_retry(j_pin["id"], owner, retry_count=1, retry_at=time.time() + 15, queue_gpu="L4", message="retry")
        assert req_pin["account_id"] == acct1["id"]
        assert svc._requested(req_pin, "account_id") == acct1["id"]
    finally:
        store.engine.dispose()


def test_google_oauth_refresh_serialized_under_lock_and_honors_min_ttl(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.settings, "encryption_key", Fernet.generate_key().decode())
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    try:
        repo = Repository(store)
        owner = "owner-oauth"
        now = 10_000.0
        cred = repo.create(
            "credentials",
            owner,
            {
                "provider": "google",
                "purpose": "drive",
                "account_id": "acct-1",
                "encrypted_access_token": encrypt_secret("stale-token"),
                "encrypted_refresh_token": encrypt_secret("refresh-tok"),
                "expires_at": now + 120.0,  # valid for 60s default, too short for 1800s Drive cache TTL!
                "scope": "https://www.googleapis.com/auth/drive.file",
                "client_id": "cid",
                "encrypted_client_secret": encrypt_secret("csec"),
            },
        )
        assert cred["id"]
        post_calls = [0]
        lock = threading.Lock()

        def handler(_request: httpx.Request) -> httpx.Response:
            time.sleep(0.05)
            with lock:
                post_calls[0] += 1
            return httpx.Response(200, json={"access_token": "fresh-tok", "expires_in": 3600})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            def svc_factory():
                return GoogleService(repo, owner, account_id="acct-1", client=client, clock=lambda: now)
            results: list[str] = []

            def worker_fn():
                results.append(svc_factory().access_token("drive", min_ttl_seconds=1800))

            t1 = threading.Thread(target=worker_fn)
            t2 = threading.Thread(target=worker_fn)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        assert results == ["fresh-tok", "fresh-tok"]
        assert post_calls[0] == 1  # serialized under lock: only ONE upstream refresh!

        # Verify DriveStorage.model_cache also requests min_ttl_seconds=1800 cleanly
        seen_ttls: list[int] = []

        class SpyGoogle:
            def access_token(self, purpose: str, *, min_ttl_seconds: int = 60):
                seen_ttls.append(min_ttl_seconds)
                return "tok-1800"

        ds = DriveStorage({"id": "j1", "owner_id": owner}, repo, google=SpyGoogle())
        ds._owner_folder_id = "root-id"
        ds._folder = lambda name, parent: f"{parent}-{name}"
        mc = ds.model_cache()
        assert seen_ttls == [1800]
        assert mc["access_token"] == "tok-1800"
    finally:
        store.engine.dispose()


def test_download_asset_sets_private_cache_headers_and_returns_304(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.settings, "data_dir", tmp_path)
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    try:
        owner = "owner-1"
        user = {"id": owner, "role": "admin"}
        proj = store.create("projects", owner, {"title": "p1"})
        mp4 = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 64
        asset = storage.save_asset(store, owner, proj["id"], mp4, "clip.mp4")

        async def call_dl(req):
            return main.download_asset(asset["id"], req, user=user, st=store)

        req1 = SimpleNamespace(method="GET", url=SimpleNamespace(path=f"/api/assets/{asset['id']}/download", netloc="localhost"), headers=Headers({}), state=SimpleNamespace())
        resp1 = _drive_coro(main.security_context(req1, call_dl))
        assert isinstance(resp1, FileResponse)
        assert resp1.headers["cache-control"] == "private, no-cache"
        assert resp1.headers["etag"] == f'"{asset["sha256"]}"'
        assert resp1.headers["vary"] == "Cookie, Authorization"

        req2 = SimpleNamespace(method="GET", url=SimpleNamespace(path=f"/api/assets/{asset['id']}/download", netloc="localhost"), headers=Headers({"If-None-Match": f'"{asset["sha256"]}"'}), state=SimpleNamespace())
        resp2 = _drive_coro(main.security_context(req2, call_dl))
        assert resp2.status_code == 304
        assert resp2.headers["cache-control"] == "private, no-cache"
    finally:
        store.engine.dispose()


def test_drive_cache_retries_http_exception_and_ssleoferror_and_strips_auth_on_redirect(tmp_path, monkeypatch):
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)
    payload = b"reliable-stream-payload-" * 32
    md5 = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    sha = hashlib.sha256(payload).hexdigest()

    # 1. IncompleteRead is retried cleanly
    cache = worker.DriveCache("T" * 32, "folder1234567890")
    attempts = [0]

    class IncResp:
        status = 200
        headers = {}

        def read(self, n=-1):
            raise http.client.IncompleteRead(b"partial", len(payload))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    class GoodResp(io.BytesIO):
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.close()

    def open_inc(*a, **k):
        attempts[0] += 1
        return IncResp() if attempts[0] == 1 else GoodResp(payload)

    monkeypatch.setattr(cache, "_open", open_inc)
    dest = tmp_path / "ok.bin"
    cache.fetch({"id": "file1234567890", "size": str(len(payload)), "md5Checksum": md5}, dest, sha256=sha)
    assert attempts[0] == 2
    assert dest.read_bytes() == payload

    # 2. Stale Keep-Alive SSLEOFError reconnects + 302 redirect strips Authorization on googleusercontent
    cache2 = worker.DriveCache("SECRET_TOKEN_1234567890", "folder1234567890")
    seen_hosts_headers: list[tuple[str, dict[str, str]]] = []
    conns = [0]

    def make_msg(d: dict[str, str]) -> Message:
        m = Message()
        for k, v in d.items():
            m[k] = v
        return m

    class FakeR:
        def __init__(self, status: int, body: bytes, hdrs: dict[str, str]):
            self.status, self.reason, self.headers = status, "OK", make_msg(hdrs)
            self._b = io.BytesIO(body)
            self.length = len(body)
            self.will_close = False
            self._c = False

        def read(self, n=None):
            d = self._b.read(n) if n is not None else self._b.read()
            if not d:
                self._c = True
            return d

        def isclosed(self):
            return self._c

        def getheader(self, k, default=None):
            return self.headers.get(k, default)

    script = [
        FakeR(200, b"ok1", {}),
        ssl.SSLEOFError(8, "EOF"),
        FakeR(200, b"ok2", {}),
        FakeR(302, b"", {"Location": "https://doc-01.googleusercontent.com/dl?sig=xyz"}),
        FakeR(200, b"media", {}),
    ]

    class FakeConn:
        def __init__(self, host, port, timeout=120, context=None):
            conns[0] += 1
            self.host = host
            self.sock = object()

        def request(self, m, p, body=None, headers=None):
            seen_hosts_headers.append((self.host, dict(headers or {})))
            self._r = script.pop(0)
            if isinstance(self._r, BaseException):
                raise self._r

        def getresponse(self):
            return self._r

        def close(self):
            self.sock = None

    monkeypatch.setattr(worker.http.client, "HTTPSConnection", FakeConn)
    with cache2._open("GET", "https://www.googleapis.com/drive/v3/files/1") as r1:
        assert r1.read() == b"ok1"
    with cache2._open("GET", "https://www.googleapis.com/drive/v3/files/2") as r2:
        assert r2.read() == b"ok2"
    assert conns[0] == 2  # stale conn closed and fresh conn opened seamlessly

    with cache2._open("GET", "https://www.googleapis.com/drive/v3/files/3?alt=media") as r3:
        assert r3.read() == b"media"
    api_hdrs = [h for host, h in seen_hosts_headers if host == "www.googleapis.com"][-1]
    guc_hdrs = [h for host, h in seen_hosts_headers if "googleusercontent.com" in host][0]
    assert "Authorization" in api_hdrs
    assert "Authorization" not in guc_hdrs


def test_env_pool_immutable_cleans_residue_clears_active_on_install_and_model_cache_evicts(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ENV_POOL_MIN_FREE_BYTES", 0)
    monkeypatch.setattr(worker, "WARM_POOL_MAX_ENTRIES", 1)

    # 1. In-place mutation to live ComfyUI never corrupts .env-pool snapshot
    stage = tmp_path / "stage"
    (stage / "ComfyUI").mkdir(parents=True)
    (stage / "ComfyUI" / "main.py").write_text("original", encoding="utf-8")
    (stage / "env.json").write_text(json.dumps({"key": "comfy-env-1234", "removed": []}), encoding="utf-8")
    pool = tmp_path / ".env-pool"
    worker._env_pool_save(pool, "comfy-env-1234", stage)

    live_root = tmp_path / "live_job"
    live_root.mkdir()
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.setattr(worker, "_site_dir", lambda: site)
    monkeypatch.setattr(worker, "_verify_checkout", lambda *a, **k: None)
    monkeypatch.setattr(worker, "_verify_custom_nodes", lambda *a, **k: None)
    assert worker._env_pool_restore(pool, "comfy-env-1234", live_root, site, "a" * 40, []) is True
    with (live_root / "ComfyUI" / "main.py").open("r+b") as fh:
        fh.write(b"MUTATED!")
    assert (pool / "comfy-env-1234" / "ComfyUI" / "main.py").read_text() == "original"

    # 2. Switching Env A -> Env B removes Env A's exclusive packages and old dist-info
    sa = tmp_path / "sa"
    (sa / "ComfyUI").mkdir(parents=True)
    (sa / "site" / "transformers-4.40.dist-info").mkdir(parents=True)
    (sa / "site" / "transformers-4.40.dist-info" / "METADATA").write_text("4.40")
    (sa / "site" / "pkg_a_only").mkdir(parents=True)
    (sa / "site" / "pkg_a_only" / "x.py").write_text("a")
    (sa / "env.json").write_text(json.dumps({"key": "comfy-env-aaaa", "removed": []}))
    sb = tmp_path / "sb"
    (sb / "ComfyUI").mkdir(parents=True)
    (sb / "site" / "transformers-4.45.dist-info").mkdir(parents=True)
    (sb / "site" / "transformers-4.45.dist-info" / "METADATA").write_text("4.45")
    (sb / "env.json").write_text(json.dumps({"key": "comfy-env-bbbb", "removed": []}))
    worker._env_pool_save(pool, "comfy-env-aaaa", sa)
    worker._env_pool_save(pool, "comfy-env-bbbb", sb)
    assert worker._activate_env_site(pool, "comfy-env-aaaa", site)
    assert worker._activate_env_site(pool, "comfy-env-bbbb", site)
    assert sorted(p.name for p in site.iterdir()) == ["transformers-4.45.dist-info"]

    # 3. Fresh install fallback clears active.json so returning to Env B re-applies site-packages
    fresh_root = tmp_path / "run_fresh"
    fresh_root.mkdir()
    worker._env_pool_set_active(tmp_path / ".env-pool", "comfy-env-bbbb", installed=["transformers-4.45.dist-info"])
    monkeypatch.setattr(worker, "_resolve_uv_cmd", lambda *a, **k: "pip")
    monkeypatch.setattr(worker, "_checkout_comfy", lambda comfy, *a: (comfy.mkdir(parents=True, exist_ok=True), (comfy / "main.py").write_text("#")))
    monkeypatch.setattr(worker, "_pip_install", lambda *a, **k: None)
    monkeypatch.setattr(worker, "_install_custom_nodes", lambda *a, **k: None)
    rec = worker._restore_env(fresh_root, "c" * 40, 60, None, build=False)
    assert rec["source"] == "install"
    assert "key" not in rec
    assert not (tmp_path / ".env-pool" / "active.json").exists()

    # 4. .model-cache evicts orphaned blobs when WARM_POOL_MAX_ENTRIES drops old warm trees
    monkeypatch.setattr(worker, "MODEL_CACHE_MAX_BYTES", 20000)
    monkeypatch.setattr(worker, "MODEL_CACHE_MIN_FREE_BYTES", 0)
    mcache = tmp_path / "run" / ".model-cache"
    for i in range(4):
        ex = tmp_path / "run" / f"ex-{i}"
        wf = ex / "ComfyUI" / "models" / f"m{i}.bin"
        wf.parent.mkdir(parents=True)
        data = bytes([i]) * 10000
        wf.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        worker._pool_store(mcache, sha, wf)
        worker._warm_put(ex, hashlib.sha256(f"fp-{i}".encode()).hexdigest())
    blobs = [p for p in mcache.iterdir() if not p.name.endswith(".ok")]
    total_retained = sum(p.stat().st_size for p in blobs)
    assert total_retained <= 20000
    assert len(blobs) <= 2


def test_registry_imports_safely_with_bootstrap(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    try:
        repo = Repository(store)
        Registry(repo).bootstrap("owner-1")
        assert len(Registry(repo).workflows("owner-1")) >= 5
    finally:
        store.engine.dispose()


def test_atelier_export_locks_only_its_job_across_stores(tmp_path, monkeypatch):
    from contextlib import nullcontext

    import pytest
    from app import atelier_routes
    from app.common import APIError

    url = f"sqlite:///{tmp_path / 'atelier.db'}"
    store, other = Store(url), Store(url)
    repo = Repository(store)
    project = store.create("projects", "owner", {"title": "p", "atelier_project_id": "target"})
    asset = store.create("assets", "owner", {"filename": "a.png", "sha256": "s", "size": 1}, project["id"])
    job = repo.create("jobs", "owner", {"state": "completed", "output_asset_ids": [asset["id"]]}, project["id"])
    calls = []

    def upload(*args):
        with other.dispatch_lock() as dispatch, other.upload_lock("atelier-export:other") as unrelated:
            assert dispatch and unrelated
        with pytest.raises(APIError) as busy:
            atelier_routes.export_job(other, "owner", job["id"])
        assert busy.value.code == "EXPORT_BUSY" and busy.value.retryable
        calls.append(args)
        return {"id": "remote"}

    connector = SimpleNamespace(projects=lambda: [{"id": "target"}], export_asset=upload)
    monkeypatch.setattr(atelier_routes, "connection", lambda *_: nullcontext((connector, {})))
    monkeypatch.setattr(atelier_routes, "open_asset_file", lambda *a, **kw: io.BytesIO(b"x"))
    result = atelier_routes.export_job(store, "owner", job["id"])
    assert result["receipts"][0]["remote_asset_id"] == "remote"
    with other.dispatch_lock() as held:
        assert held
        assert atelier_routes.export_job(store, "owner", job["id"]) == result
    assert len(calls) == 1
