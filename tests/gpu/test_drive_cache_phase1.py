"""Phase 1 tests: parallel Drive Range fetch + retry, portable env key, SSD hardlink pool, and cache inspection."""
from __future__ import annotations

import hashlib
import io
import json
import os
import urllib.error
from types import SimpleNamespace

import httpx
from app import review_routes
from app.db import Store
from app.gpu import runtime_worker as worker
from app.gpu.compute import GpuConfig
from app.gpu.drive import DriveStorage
from app.gpu.repository import Repository
from app.security import encrypt_secret


class _FakeResponse(io.BytesIO):
    def __init__(self, payload: bytes, status: int = 200, headers: dict | None = None):
        super().__init__(payload)
        self.status = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def test_drive_cache_parallel_range_fetch_reconstructs_and_retries_transient_503(tmp_path, monkeypatch):
    payload = os.urandom(15_000)
    md5 = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    monkeypatch.setattr(worker, "DRIVE_CHUNK_THRESHOLD", 4096)
    monkeypatch.setattr(worker, "DRIVE_RANGE_CHUNK_SIZE", 4096)
    monkeypatch.setattr(worker, "DRIVE_RANGE_WORKERS", 4)
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)

    cache = worker.DriveCache("A" * 32, "folder1234567890")
    seen_ranges: list[str] = []
    failed_once = {"hit": False}

    def fake_open(method, url, *, body=None, headers=None, timeout=120):
        rng = (headers or {}).get("Range", "")
        seen_ranges.append(rng)
        assert rng.startswith("bytes=")
        start_s, end_s = rng[len("bytes="):].split("-")
        start, end = int(start_s), int(end_s)
        if start == 4096 and not failed_once["hit"]:
            failed_once["hit"] = True
            raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)
        return _FakeResponse(payload[start : end + 1], status=206)

    monkeypatch.setattr(cache, "_open", fake_open)
    dest = tmp_path / "model.safetensors"
    cache.fetch({"id": "file1234567890", "size": str(len(payload)), "md5Checksum": md5}, dest)

    assert dest.read_bytes() == payload
    assert failed_once["hit"] is True
    assert "bytes=0-4095" in seen_ranges
    assert "bytes=4096-8191" in seen_ranges
    assert "bytes=8192-12287" in seen_ranges
    assert "bytes=12288-14999" in seen_ranges


def test_drive_cache_range_fetch_falls_back_gracefully_on_200_ok(tmp_path, monkeypatch):
    payload = b"fallback-200-body-" * 500
    md5 = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    monkeypatch.setattr(worker, "DRIVE_CHUNK_THRESHOLD", 1024)
    monkeypatch.setattr(worker, "DRIVE_RANGE_CHUNK_SIZE", 1024)

    cache = worker.DriveCache("B" * 32, "folder1234567890")
    monkeypatch.setattr(cache, "_open", lambda *a, **k: _FakeResponse(payload, status=200))

    dest = tmp_path / "fallback.safetensors"
    cache.fetch({"id": "file1234567890", "size": str(len(payload)), "md5Checksum": md5}, dest)
    assert dest.read_bytes() == payload


def test_portable_env_key_ignores_system_packages_and_pack_unpack_excludes_gpu_stack(tmp_path, monkeypatch):
    commit = "a" * 40
    monkeypatch.setattr(worker, "_requirements_hash", lambda c, t: "req123456789")

    # CPU container vs GPU container have completely different system packages; portable key must match!
    cpu_dists = [SimpleNamespace(metadata={"Name": "torch"}, version="2.6.0+cpu")]
    gpu_dists = [
        SimpleNamespace(metadata={"Name": "torch"}, version="2.6.0+cu124"),
        SimpleNamespace(metadata={"Name": "nvidia-cublas-cu12"}, version="12.4.5"),
    ]
    monkeypatch.setattr(worker.importlib.metadata, "distributions", lambda: cpu_dists)
    cpu_key = worker._env_key(commit, 10)
    monkeypatch.setattr(worker.importlib.metadata, "distributions", lambda: gpu_dists)
    gpu_key = worker._env_key(commit, 10)
    assert cpu_key == gpu_key
    assert "-portable-" in cpu_key

    # Packing on CPU must never include torch/nvidia/triton, while keeping pure incremental packages like einops.
    comfy = tmp_path / "src" / "ComfyUI"
    comfy.mkdir(parents=True)
    (comfy / "main.py").write_text("# comfy", encoding="utf-8")

    site_src = tmp_path / "site_src"
    site_src.mkdir()
    before = worker._site_state(site_src)
    (site_src / "einops").mkdir()
    (site_src / "einops" / "__init__.py").write_text("ok = True", encoding="utf-8")
    (site_src / "torch").mkdir()
    (site_src / "torch" / "__init__.py").write_text("cpu_torch = True", encoding="utf-8")
    (site_src / "nvidia_cublas_cu12.dist-info").mkdir()
    (site_src / "triton").mkdir()

    archive = tmp_path / "env.tar.gz"
    stats = worker._pack_env(comfy, site_src, before, cpu_key, archive)
    assert stats["site_entries_added"] == 1  # only einops

    # Unpacking onto a GPU VM must keep GPU torch intact and install einops + ComfyUI.
    gpu_root = tmp_path / "gpu_job"
    gpu_root.mkdir()
    site_gpu = tmp_path / "site_gpu"
    site_gpu.mkdir()
    (site_gpu / "torch").mkdir()
    (site_gpu / "torch" / "__init__.py").write_text("cuda_torch = True", encoding="utf-8")

    worker._unpack_env(archive, gpu_root, site_gpu)
    assert (gpu_root / "ComfyUI" / "main.py").is_file()
    assert (site_gpu / "einops" / "__init__.py").read_text(encoding="utf-8") == "ok = True"
    assert (site_gpu / "torch" / "__init__.py").read_text(encoding="utf-8") == "cuda_torch = True"


def test_local_ssd_shared_weight_pool_hardlinks_across_different_workflows(tmp_path):
    shared_bytes = b"shared-qwen-encoder-weights" * 20
    unique_bytes = b"unique-i2v-unet-weights" * 20
    shared_sha = hashlib.sha256(shared_bytes).hexdigest()
    unique_sha = hashlib.sha256(unique_bytes).hexdigest()
    shared_md5 = hashlib.md5(shared_bytes, usedforsecurity=False).hexdigest()
    unique_md5 = hashlib.md5(unique_bytes, usedforsecurity=False).hexdigest()

    fetch_calls: list[str] = []

    class FakeDriveCache:
        def __init__(self):
            self.blobs = {
                "text_encoders/shared.safetensors": (shared_bytes, shared_sha, shared_md5),
                "diffusion_models/unique.safetensors": (unique_bytes, unique_sha, unique_md5),
            }

        def lookup(self, target, sha256, size):
            if target in self.blobs:
                data, sha, md5 = self.blobs[target]
                if sha == sha256 and len(data) == size:
                    return {"id": f"id-{target}", "size": str(len(data)), "md5Checksum": md5}
            return None

        def fetch(self, entry, destination, *, sha256=None):
            target = entry["id"].removeprefix("id-")
            fetch_calls.append(target)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(self.blobs[target][0])

    pool_dir = tmp_path / ".model-cache"
    cache = FakeDriveCache()

    # Job 1 (workflow A) downloads shared weight from Drive and populates local SSD pool.
    comfy_a = tmp_path / "exec-a" / "ComfyUI"
    comfy_a.mkdir(parents=True)
    manifest_a = {
        "weight_files": [
            {
                "repo_id": "acme/h3",
                "filename": "shared.safetensors",
                "revision": "1" * 40,
                "sha256": shared_sha,
                "size": len(shared_bytes),
                "target": "text_encoders/shared.safetensors",
            }
        ]
    }
    res_a = worker._restore_weights(comfy_a, manifest_a, 60, cache, prep=False, pool_dir=pool_dir)
    assert res_a[0]["source"] == "drive"
    assert fetch_calls == ["text_encoders/shared.safetensors"]

    # Job 2 (different workflow B) needs shared + unique: shared must hit local_ssd with 0 Drive calls!
    comfy_b = tmp_path / "exec-b" / "ComfyUI"
    comfy_b.mkdir(parents=True)
    manifest_b = {
        "weight_files": [
            manifest_a["weight_files"][0],
            {
                "repo_id": "acme/h3",
                "filename": "unique.safetensors",
                "revision": "1" * 40,
                "sha256": unique_sha,
                "size": len(unique_bytes),
                "target": "diffusion_models/unique.safetensors",
            },
        ]
    }
    res_b = {r["target"]: r for r in worker._restore_weights(comfy_b, manifest_b, 60, cache, prep=False, pool_dir=pool_dir)}
    assert res_b["text_encoders/shared.safetensors"]["source"] == "local_ssd"
    assert res_b["text_encoders/shared.safetensors"]["seconds"] == 0.0
    assert res_b["diffusion_models/unique.safetensors"]["source"] == "drive"
    assert fetch_calls == ["text_encoders/shared.safetensors", "diffusion_models/unique.safetensors"]
    assert (comfy_b / "models" / "text_encoders/shared.safetensors").read_bytes() == shared_bytes
    assert os.stat(comfy_a / "models" / "text_encoders/shared.safetensors").st_ino == os.stat(
        comfy_b / "models" / "text_encoders/shared.safetensors"
    ).st_ino


def test_drive_storage_inspect_model_cache_and_cache_status_route(monkeypatch):
    sha_hit = "1" * 64
    sha_miss = "2" * 64
    commit = "c" * 40

    def handler(request: httpx.Request):
        q = request.url.params.get("q", "")
        if "mimeType = 'application/vnd.google-apps.folder'" in q:
            mapping = {
                "AI-Studio": "root-id",
                "owner-1": "owner-id",
                "models": "models-id",
                "runtime-cache": "rt-id",
                "env": "env-id",
                "diffusion_models": "dm-id",
                "vae": "vae-id",
            }
            for name, fid in mapping.items():
                if f"name = '{name}'" in q:
                    return httpx.Response(200, json={"files": [{"id": fid, "name": name}]})
            return httpx.Response(200, json={"files": []})
        if "'env-id' in parents" in q:
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "env-file-1",
                            "name": f"comfy-{commit[:12]}-py312-portable-reqabcdef123456.tar.gz",
                            "size": "123456",
                            "appProperties": {"sha256": "9" * 64, "size": "123456"},
                        }
                    ]
                },
            )
        if "'dm-id' in parents" in q:
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "dm-file-1",
                            "name": "krea2.safetensors",
                            "size": "1000",
                            "appProperties": {"sha256": sha_hit, "size": "1000"},
                        }
                    ]
                },
            )
        if "'vae-id' in parents" in q:
            return httpx.Response(200, json={"files": []})
        raise AssertionError(f"unexpected query: {q}")

    store = Store("sqlite:///:memory:")
    repo = Repository(store)
    repo.create(
        "credentials",
        "owner-1",
        {
            "provider": "google",
            "purpose": "drive",
            "account_id": "acct-1",
            "encrypted_access_token": encrypt_secret("tok"),
            "encrypted_refresh_token": encrypt_secret("ref"),
            "expires_at": 9999999999,
        },
    )
    storage = DriveStorage(
        {"id": "inspect", "owner_id": "owner-1"},
        repo,
        account_id="acct-1",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    weights = [
        {"target": "diffusion_models/krea2.safetensors", "filename": "krea2.safetensors", "sha256": sha_hit, "size": 1000},
        {"target": "vae/vae.safetensors", "filename": "vae.safetensors", "sha256": sha_miss, "size": 500},
    ]
    report = storage.inspect_model_cache(weights, comfy_commit=commit)
    assert report["cached_count"] == 1
    assert report["total_count"] == 2
    assert report["cached_bytes"] == 1000
    assert report["total_bytes"] == 1500
    assert report["all_cached"] is False
    assert report["env_cached"] is True
    assert report["env_portable"] is True
    assert report["items"][0]["cached"] is True and report["items"][1]["cached"] is False

    # Verify workflow_cache_status route returns graceful offline status without touching network.
    wf = repo.create(
        "workflows",
        "owner-1",
        {
            "workflow_key": "krea2-test",
            "workflow_version": "1.0.0",
            "model_id": "krea2",
            "state": "published",
            "active": True,
            "review_approved": True,
            "sha256": "f" * 64,
            "manifest": {"comfy_commit": commit, "weight_files": weights},
            "api_graph": {},
            "object_info": {},
        },
    )
    monkeypatch.setattr(review_routes.GpuConfig, "from_env", lambda: GpuConfig(real_enabled=False))
    req = SimpleNamespace(state=SimpleNamespace(request_id="cache-status-test"))
    resp = review_routes.workflow_cache_status(wf["id"], req, user={"id": "owner-1", "role": "admin"}, st=store)
    data = json.loads(resp.body)["data"]
    assert data["available"] is False
    assert data["total_count"] == 2
    assert data["total_bytes"] == 1500


def test_drive_cache_store_resumes_after_429_and_connection_drop_using_range_query(tmp_path, monkeypatch):
    payload = b"0123456789abcdef" * 300  # 4800 bytes
    sha = hashlib.sha256(payload).hexdigest()
    md5 = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    src = tmp_path / "big.safetensors"
    src.write_bytes(payload)

    monkeypatch.setattr(worker, "UPLOAD_CHUNK", 1600)
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)

    cache = worker.DriveCache("C" * 32, "folder1234567890")
    monkeypatch.setattr(cache, "_parent", lambda target, create=True: ("parent1234567890", "big.safetensors"))
    monkeypatch.setattr(cache, "_list", lambda name, parent, folder: [])

    committed = bytearray()
    injected = {"hit_429": False, "dropped_after_commit": False}

    def fake_open(method, url, *, body=None, headers=None, timeout=120):
        headers = headers or {}
        if method == "POST" and "uploadType=resumable" in url:
            return _FakeResponse(b"", status=200, headers={"Location": "https://www.googleapis.com/upload/drive/v3/files?upload_id=u1"})
        if method == "PUT" and "upload_id=u1" in url:
            cr = headers.get("Content-Range", "")
            if cr == f"bytes */{len(payload)}":
                if len(committed) == len(payload):
                    return _FakeResponse(json.dumps({"id": "fid", "size": str(len(payload)), "md5Checksum": md5}).encode(), status=200)
                rng_hdr = {"Range": f"bytes=0-{len(committed) - 1}"} if committed else {}
                raise urllib.error.HTTPError(url, 308, "Resume Incomplete", rng_hdr, None)
            span = cr.split(" ")[1].split("/")[0]
            start, end = (int(x) for x in span.split("-"))
            assert start == len(committed), f"expected resume at {len(committed)}, got {start}"
            if start == 1600 and not injected["hit_429"]:
                injected["hit_429"] = True
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
            committed.extend(body)
            if start == 1600 and not injected["dropped_after_commit"]:
                injected["dropped_after_commit"] = True
                # Simulate TCP drop AFTER Drive committed bytes 1600..3199
                raise TimeoutError("socket dropped after server commit")
            if len(committed) < len(payload):
                raise urllib.error.HTTPError(url, 308, "Resume Incomplete", {"Range": f"bytes=0-{len(committed) - 1}"}, None)
            return _FakeResponse(json.dumps({"id": "fid", "size": str(len(payload)), "md5Checksum": md5}).encode(), status=200)
        raise AssertionError(f"unexpected {method} {url}")

    monkeypatch.setattr(cache, "_open", fake_open)
    cache.store("diffusion_models/big.safetensors", src, sha, md5, len(payload))
    assert bytes(committed) == payload
    assert injected == {"hit_429": True, "dropped_after_commit": True}


def test_disk_budget_allows_parallel_prep_when_roomy_and_throttles_when_tight(tmp_path, monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    # Ample disk (100 GB free) -> three 15 GB jobs run in parallel simultaneously.
    monkeypatch.setattr(worker.shutil, "disk_usage", lambda _: SimpleNamespace(total=100 * 1024**3, used=0, free=100 * 1024**3))
    budget_roomy = worker._DiskBudget(tmp_path, min_free_bytes=6 * 1024**3)
    lock = threading.Lock()
    state = {"cur": 0, "peak": 0}
    barrier = threading.Barrier(3, timeout=3.0)

    def run_roomy(_):
        with budget_roomy.reserve(15 * 1024**3):
            with lock:
                state["cur"] += 1
                state["peak"] = max(state["peak"], state["cur"])
            barrier.wait()
            with lock:
                state["cur"] -= 1

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(run_roomy, range(3)))
    assert state["peak"] == 3

    # Tight disk (28 GB free) -> two 20 GB jobs must serialize (peak == 1), never deadlock.
    monkeypatch.setattr(worker.shutil, "disk_usage", lambda _: SimpleNamespace(total=100 * 1024**3, used=72 * 1024**3, free=28 * 1024**3))
    budget_tight = worker._DiskBudget(tmp_path, min_free_bytes=6 * 1024**3)
    state_tight = {"cur": 0, "peak": 0}

    def run_tight(_):
        with budget_tight.reserve(20 * 1024**3):
            with lock:
                state_tight["cur"] += 1
                state_tight["peak"] = max(state_tight["peak"], state_tight["cur"])
            time.sleep(0.05)
            with lock:
                state_tight["cur"] -= 1

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run_tight, range(2)))
    assert state_tight["peak"] == 1
