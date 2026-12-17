"""Offline tests for Colab worker full-stack speedups (Keep-Alive, inline hashing, parallel prestart, GPU flags)."""

from __future__ import annotations

import hashlib
import http.client
import io
import threading
import time
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.gpu import runtime_worker as worker


class _FakeStreamResponse(io.BytesIO):
    def __init__(self, payload: bytes, status: int = 200, headers: dict | None = None):
        super().__init__(payload)
        self.status = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def _make_manifest(weights: list[dict], *, workflow_key: str = "custom-wf") -> dict:
    return {
        "workflow_key": workflow_key,
        "comfy_commit": "a" * 40,
        "node_allowlist": ["CheckpointLoaderSimple"],
        "custom_nodes": [],
        "weight_files": weights,
    }


def test_parallel_range_fetch_hashes_inline_without_post_disk_reread_and_handles_spill(tmp_path, monkeypatch):
    payload = bytes((i * 31) % 256 for i in range(18_500))
    md5 = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    sha = hashlib.sha256(payload).hexdigest()

    monkeypatch.setattr(
        worker,
        "_verify_file_hashes",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not re-read disk after download")),
    )
    monkeypatch.setattr(worker, "DRIVE_CHUNK_THRESHOLD", 4096)
    monkeypatch.setattr(worker, "DRIVE_RANGE_CHUNK_SIZE", 4096)
    monkeypatch.setattr(worker, "DRIVE_RANGE_WORKERS", 4)
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)

    cache = worker.DriveCache("A" * 32, "folder1234567890")

    # 1a. Normal RAM-buffered inline hashing
    monkeypatch.setattr(worker, "DRIVE_HASH_RAM_BUDGET", 64 * 1024)

    def fake_open(method, url, *, body=None, headers=None, timeout=120):
        rng = (headers or {}).get("Range", "")
        s, e = (int(x) for x in rng[len("bytes="):].split("-"))
        return _FakeStreamResponse(payload[s : e + 1], status=206)

    monkeypatch.setattr(cache, "_open", fake_open)
    dest_ram = tmp_path / "ram.safetensors"
    cache.fetch({"id": "file-ram-123456", "size": str(len(payload)), "md5Checksum": md5}, dest_ram, sha256=sha)
    assert dest_ram.read_bytes() == payload
    assert not dest_ram.with_name(dest_ram.name + ".part").exists()

    # 1b. Tiny RAM budget forces out-of-order chunks to spill cleanly via read_at
    monkeypatch.setattr(worker, "DRIVE_HASH_RAM_BUDGET", 1024)
    later_done = threading.Event()

    def out_of_order_open(method, url, *, body=None, headers=None, timeout=120):
        rng = (headers or {}).get("Range", "")
        s, e = (int(x) for x in rng[len("bytes="):].split("-"))
        if s == 4096:
            later_done.wait(timeout=2.0)
        elif s >= 8192:
            later_done.set()
        return _FakeStreamResponse(payload[s : e + 1], status=206)

    monkeypatch.setattr(cache, "_open", out_of_order_open)
    dest_spill = tmp_path / "spill.safetensors"
    cache.fetch({"id": "file-spill-1234", "size": str(len(payload)), "md5Checksum": md5}, dest_spill, sha256=sha)
    assert dest_spill.read_bytes() == payload

    # 1c. Corrupted bytes are still caught by inline MD5 / SHA256 checks
    monkeypatch.setattr(worker, "DRIVE_HASH_RAM_BUDGET", 64 * 1024)
    bad = bytearray(payload)
    bad[9000] ^= 0xFF
    bad_bytes = bytes(bad)

    def corrupted_open(method, url, *, body=None, headers=None, timeout=120):
        rng = (headers or {}).get("Range", "")
        s, e = (int(x) for x in rng[len("bytes="):].split("-"))
        return _FakeStreamResponse(bad_bytes[s : e + 1], status=206)

    monkeypatch.setattr(cache, "_open", corrupted_open)
    with pytest.raises(worker.WorkerError, match="size/md5 check"):
        cache.fetch(
            {"id": "file-badmd5-123", "size": str(len(payload)), "md5Checksum": md5},
            tmp_path / "bad_md5.safetensors",
            sha256=sha,
        )

    bad_md5 = hashlib.md5(bad_bytes, usedforsecurity=False).hexdigest()
    with pytest.raises(worker.WorkerError, match="sha256 mismatch"):
        cache.fetch(
            {"id": "file-badsha-123", "size": str(len(payload)), "md5Checksum": bad_md5},
            tmp_path / "bad_sha.safetensors",
            sha256=sha,
        )


def test_single_stream_fetch_hashes_inline_without_post_disk_reread(tmp_path, monkeypatch):
    payload = b"small-env-archive-bytes-" * 64
    md5 = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    sha = hashlib.sha256(payload).hexdigest()

    monkeypatch.setattr(
        worker,
        "_verify_file_hashes",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not re-read disk after download")),
    )
    monkeypatch.setattr(worker, "DRIVE_CHUNK_THRESHOLD", 1024 * 1024)

    cache = worker.DriveCache("B" * 32, "folder1234567890")
    monkeypatch.setattr(cache, "_open", lambda *a, **k: _FakeStreamResponse(payload, status=200))

    dest = tmp_path / "env.tar.gz"
    cache.fetch({"id": "small-file-1234", "size": str(len(payload)), "md5Checksum": md5}, dest, sha256=sha)
    assert dest.read_bytes() == payload

    with pytest.raises(worker.WorkerError, match="sha256 mismatch"):
        cache.fetch(
            {"id": "small-file-1234", "size": str(len(payload)), "md5Checksum": md5},
            tmp_path / "bad.tar.gz",
            sha256="0" * 64,
        )


def test_drive_cache_keepalive_reuses_socket_retries_stale_and_preserves_308(monkeypatch):
    def make_headers(items: dict[str, str]) -> Message:
        msg = Message()
        for k, v in items.items():
            msg[k] = v
        return msg

    class FakeHTTPResponse:
        def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None):
            self.status = status
            self.reason = "OK" if status < 300 else "Status"
            self.headers = make_headers(headers or {})
            self._buf = io.BytesIO(body)
            self.length = len(body)
            self.will_close = False
            self._closed = False

        def read(self, amt: int | None = None) -> bytes:
            data = self._buf.read(amt) if amt is not None else self._buf.read()
            if not data:
                self._closed = True
            return data

        def isclosed(self) -> bool:
            return self._closed

        def getheader(self, name: str, default=None):
            return self.headers.get(name, default)

    created_conns = []
    scripted = [
        FakeHTTPResponse(200, b'{"files":[{"id":"1"}]}'),
        FakeHTTPResponse(200, b'{"files":[{"id":"2"}]}'),
        http.client.RemoteDisconnected("stale idle socket"),
        FakeHTTPResponse(200, b'{"ok":true}'),
        FakeHTTPResponse(308, b"", {"Range": "bytes=0-1023"}),
        FakeHTTPResponse(302, b"", {"Location": "https://evil.example.com/pwn"}),
    ]

    class FakeHTTPSConnection:
        def __init__(self, host, port, timeout=120, context=None):
            self.host = host
            self.port = port
            self.timeout = timeout
            self.sock = object()
            self.requests = []
            created_conns.append(self)

        def request(self, method, path, body=None, headers=None):
            self.requests.append((method, path, body, dict(headers or {})))
            self._next = scripted.pop(0)
            if isinstance(self._next, BaseException):
                raise self._next

        def getresponse(self):
            return self._next

        def close(self):
            self.sock = None

    monkeypatch.setattr(worker.http.client, "HTTPSConnection", FakeHTTPSConnection)
    cache = worker.DriveCache("C" * 32, "folder1234567890")

    # 1. Two sequential calls reuse the exact same pooled connection.
    with cache._open("GET", "https://www.googleapis.com/drive/v3/files?q=1") as r1:
        assert r1.read() == b'{"files":[{"id":"1"}]}'
    with cache._open("GET", "https://www.googleapis.com/drive/v3/files?q=2") as r2:
        assert r2.read() == b'{"files":[{"id":"2"}]}'
    assert len(created_conns) == 1
    assert len(created_conns[0].requests) == 2

    # 2. A stale RemoteDisconnected on the reused socket transparently opens a fresh one and succeeds.
    with cache._open("GET", "https://www.googleapis.com/drive/v3/files?q=3") as r3:
        assert r3.read() == b'{"ok":true}'
    assert len(created_conns) == 2

    # 3. HTTP 308 preserves Range header for Drive resumable upload offset checks.
    committed, final_payload = cache._query_upload_offset("https://www.googleapis.com/upload/drive/v3/files?id=up1", 4096)
    assert committed == 1024
    assert final_payload is None
    assert len(created_conns) == 2  # still reused the same keep-alive socket!

    # 4. Redirect to a non-Google host is rejected cleanly.
    with pytest.raises(worker.WorkerError, match="non-Google URL"):
        cache._open("GET", "https://www.googleapis.com/drive/v3/files/123?alt=media")


def test_detect_comfy_flags_adapts_to_vram_gpu_arch_and_cli_support(tmp_path, monkeypatch):
    comfy = tmp_path / "ComfyUI"
    (comfy / "comfy").mkdir(parents=True)
    cli_args = comfy / "comfy" / "cli_args.py"
    cli_args.write_text(
        'parser.add_argument("--highvram")\n'
        'parser.add_argument("--use-sage-attention")\n'
        'parser.add_argument("--use-ck-attention")\n',
        encoding="utf-8",
    )

    present_pkgs: set[str] = {"comfy_kitchen"}
    monkeypatch.setattr(worker.importlib.util, "find_spec", lambda name: object() if name in present_pkgs else None)

    a100 = {"devices": [{"name": "NVIDIA A100-SXM4-80GB", "memory_mib": 81153}]}
    l4 = {"devices": [{"name": "NVIDIA L4", "memory_mib": 23034}]}
    t4 = {"devices": [{"name": "Tesla T4", "memory_mib": 15109}]}

    assert worker._detect_comfy_flags(comfy, a100) == ["--highvram", "--use-ck-attention"]
    assert worker._detect_comfy_flags(comfy, l4) == ["--use-ck-attention"]
    assert worker._detect_comfy_flags(comfy, t4) == []

    present_pkgs.add("sageattention")
    assert worker._detect_comfy_flags(comfy, a100) == ["--highvram", "--use-sage-attention"]
    assert worker._detect_comfy_flags(comfy, t4) == []

    # Older ComfyUI checkout lacking attention flags omits them gracefully.
    cli_args.write_text('parser.add_argument("--highvram")\n', encoding="utf-8")
    assert worker._detect_comfy_flags(comfy, a100) == ["--highvram"]
    assert worker._detect_comfy_flags(comfy, l4) == []


def test_run_comfy_falls_back_to_standard_flags_when_accelerated_startup_exits(tmp_path, monkeypatch):
    weights = [{"target": "checkpoints/m.safetensors", "sha256": "b" * 64, "size": 4, "source": "drive", "drive_file_id": "1" * 33}]
    manifest = _make_manifest(weights)
    seed = tmp_path / "seed"
    comfy = seed / "ComfyUI"
    (comfy / "comfy").mkdir(parents=True)
    (comfy / "comfy" / "cli_args.py").write_text(
        '"--highvram"\n"--use-ck-attention"\n', encoding="utf-8"
    )
    weight_file = comfy / "models" / "checkpoints" / "m.safetensors"
    weight_file.parent.mkdir(parents=True, exist_ok=True)
    weight_file.write_bytes(b"1234")
    worker._warm_put(seed, worker._warm_fingerprint("a" * 40, [], weights))

    monkeypatch.setattr(
        worker.importlib.util, "find_spec", lambda name: object() if name == "comfy_kitchen" else None
    )
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)

    spawned_args: list[list[str]] = []

    class FakeProc:
        def __init__(self, exit_immediately: bool):
            self._exit = exit_immediately
            self.terminated = False

        def poll(self):
            return 1 if self._exit else None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self._exit = True

    def fake_popen(args, **kwargs):
        spawned_args.append(list(args))
        return FakeProc(exit_immediately=len(spawned_args) == 1)

    monkeypatch.setattr(worker.subprocess, "Popen", fake_popen)

    def fake_http_json(url, method="GET", body=None, timeout=30):
        if url.endswith("/system_stats"):
            if len(spawned_args) == 1:
                raise worker.WorkerError("not ready")
            return {"system": {"comfyui_version": "0.44.0"}}
        if url.endswith("/prompt"):
            return {"prompt_id": "p-1"}
        if url.endswith("/history/p-1"):
            return {"p-1": {"status": {"completed": True}, "outputs": {"node": {
                "images": [{"filename": "same.png", "subfolder": folder} for folder in ("first", "second")],
            }}}}
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(worker, "_http_json", fake_http_json)

    exec_root = tmp_path / "exec"
    exec_root.mkdir()
    payload = {
        "snapshot": {},
        "_gpu_diagnostics": {"devices": [{"name": "NVIDIA A100-SXM4-80GB", "memory_mib": 81153}]},
    }
    monkeypatch.setattr(worker, "urlopen", lambda req, timeout: _FakeStreamResponse(
        b"first" if "subfolder=first" in req.full_url else b"second"
    ))
    outputs = worker._run_comfy(exec_root, payload, manifest, {}, worker._Stages(exec_root))

    assert [out["filename"] for out in outputs] == ["same.png", "same-2.png"]
    assert [(exec_root / out["path"]).read_bytes() for out in outputs] == [b"first", b"second"]
    assert len(spawned_args) == 2
    assert "--highvram" in spawned_args[0] and "--use-ck-attention" in spawned_args[0]
    assert "--highvram" not in spawned_args[1] and "--use-ck-attention" not in spawned_args[1]


def test_restore_comfy_prestarts_comfy_while_weights_download_and_cleans_up_on_error(tmp_path, monkeypatch):
    weights = [{"target": "checkpoints/m.safetensors", "sha256": "b" * 64, "size": 4, "source": "drive", "drive_file_id": "1" * 33}]
    manifest = _make_manifest(weights)
    fake_cache = SimpleNamespace(folder_id="folder1234567890")
    monkeypatch.setattr(worker, "_drive_cache", lambda p, k="folder_id": fake_cache)

    def fake_env(root, *a, **k):
        comfy = root / "ComfyUI"
        (comfy / "comfy").mkdir(parents=True, exist_ok=True)
        (comfy / "main.py").write_text("# comfy", encoding="utf-8")
        (comfy / "comfy" / "cli_args.py").write_text('"--use-ck-attention"\n', encoding="utf-8")
        return {"source": "drive"}

    monkeypatch.setattr(worker, "_restore_env", fake_env)

    class FakeProc:
        def __init__(self):
            self.terminated = False
            self.alive = True

        def poll(self):
            return None if self.alive else 0

        def terminate(self):
            self.terminated = True
            self.alive = False

        def wait(self, timeout=None):
            self.alive = False
            return 0

        def kill(self):
            self.alive = False

    # Case 1: ComfyUI starts while _restore_weights is blocked waiting on weights
    prestart_seen = threading.Event()
    procs: list[FakeProc] = []

    def fake_popen(args, **kwargs):
        proc = FakeProc()
        procs.append(proc)
        prestart_seen.set()
        return proc

    def blocking_weights(staged, manifest, timeout, cache, prep=False, **kwargs):
        assert prestart_seen.wait(timeout=3.0), "ComfyUI should prestart while weights are still downloading"
        out = staged / "models" / "checkpoints" / "m.safetensors"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"1234")
        return [{"target": "checkpoints/m.safetensors", "sha256": "b" * 64, "source": "drive", "seconds": 0.1}]

    monkeypatch.setattr(worker.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(worker, "_restore_weights", blocking_weights)

    root1 = tmp_path / "job-ok"
    root1.mkdir()
    env, restored, prestarted = worker._restore_comfy(root1, {}, manifest, "a" * 40, [], 60, worker._Stages(root1))
    assert env == {"source": "drive"}
    assert len(restored) == 1
    assert prestarted is not None
    assert (root1 / "ComfyUI" / "models" / "checkpoints" / "m.safetensors").is_file()
    worker._stop_prestarted(prestarted)
    assert procs[0].terminated is True

    # Case 2: If weights download fails after prestart, background process is terminated & log closed
    prestart_seen.clear()

    def failing_weights(staged, manifest, timeout, cache, prep=False, **kwargs):
        assert prestart_seen.wait(timeout=3.0)
        raise worker.WorkerError("simulated weight failure")

    monkeypatch.setattr(worker, "_restore_weights", failing_weights)
    root2 = tmp_path / "job-err"
    root2.mkdir()
    with pytest.raises(worker.WorkerError, match="simulated weight failure"):
        worker._restore_comfy(root2, {}, manifest, "a" * 40, [], 60, worker._Stages(root2))
    assert len(procs) == 2
    assert procs[1].terminated is True


def test_restore_weights_prep_false_schedules_largest_first(tmp_path):
    items = [
        {
            "target": "loras/small.safetensors",
            "sha256": hashlib.sha256(b"z" * 100).hexdigest(),
            "size": 100,
            "source": "drive",
            "drive_file_id": "1" * 20,
        },
        {
            "target": "diffusion_models/huge.safetensors",
            "sha256": hashlib.sha256(b"z" * 5000).hexdigest(),
            "size": 5000,
            "source": "drive",
            "drive_file_id": "2" * 20,
        },
        {
            "target": "text_encoders/medium.safetensors",
            "sha256": hashlib.sha256(b"z" * 1000).hexdigest(),
            "size": 1000,
            "source": "drive",
            "drive_file_id": "3" * 20,
        },
    ]
    manifest = _make_manifest(items)

    started: list[str] = []
    started_lock = threading.Lock()
    top_two_ready = threading.Barrier(2, timeout=2.0)

    class LptCache:
        def lookup(self, target, sha256, size):
            return {"id": target, "size": str(size), "md5Checksum": "deadbeef"}

        def fetch(self, entry, destination: Path, *, sha256=None):
            name = Path(entry["id"]).name
            with started_lock:
                started.append(name)
            if name in {"huge.safetensors", "medium.safetensors"}:
                # Both largest files must enter concurrently before small.safetensors runs.
                top_two_ready.wait()
            time.sleep(0.01)
            destination.parent.mkdir(parents=True, exist_ok=True)
            size = int(entry["size"])
            destination.write_bytes(b"z" * size)

    comfy = tmp_path / "ComfyUI"
    comfy.mkdir()
    results = worker._restore_weights(comfy, manifest, 60, LptCache(), prep=False)

    assert set(started[:2]) == {"huge.safetensors", "medium.safetensors"}
    assert started[2] == "small.safetensors"
    assert [r["target"] for r in results] == [item["target"] for item in items]
