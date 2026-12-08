"""Trusted Colab worker installed by :mod:`app.gpu.mcp`.

This file is intentionally boring: it is the only code allowed to run inside a
remote Colab runtime.  The worker accepts a JSON snapshot, never a command or
Python string from the caller, and records every outcome in status.json.
"""

from __future__ import annotations

import base64
import contextlib
import csv
import hashlib
import http.client
import importlib.metadata
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

MAX_OUTPUT_BYTES = 100 * 1024 * 1024
COMFY_REPO = "https://github.com/comfyanonymous/ComfyUI"
SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
COMMIT = re.compile(r"^[0-9a-fA-F]{40}$")
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3"
DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
DRIVE_TOKEN = re.compile(r"^[A-Za-z0-9._~+/=-]{20,4096}$")
FOLDER_MIME = "application/vnd.google-apps.folder"
UPLOAD_CHUNK = 64 * 1024 * 1024  # must be a multiple of 256 KiB
DRIVE_CHUNK_THRESHOLD = 64 * 1024 * 1024
DRIVE_RANGE_CHUNK_SIZE = 64 * 1024 * 1024
DRIVE_RANGE_WORKERS = 8
DRIVE_HASH_RAM_BUDGET = 256 * 1024 * 1024
DRIVE_FETCH_RETRIES = 4
DRIVE_UPLOAD_RETRIES = 5
PREP_MAX_WORKERS = 3
PREP_MIN_FREE_BYTES = 6 * 1024 * 1024 * 1024
COMFY_HIGHVRAM_THRESHOLD_MIB = 60000
_FAST_ATTN_GPU_HINTS = (
    "A100", "H100", "H200", "B100", "B200", "L4", "L40", "G4",
    "RTX PRO", "RTX 30", "RTX 40", "RTX 50", "A10", "A40", "A6000",
)
DRIVE_RETRYABLE_CODES = frozenset({429, 500, 502, 503, 504})
_RANGE_END_RE = re.compile(r"bytes\s*=\s*\d+-(\d+)", re.IGNORECASE)
_SYSTEM_GPU_PREFIXES = (
    "torch", "torchvision", "torchaudio", "triton", "nvidia",
    "cuda", "cudnn", "cublas", "cufft", "curand", "cusolver", "cusparse",
    "nccl", "nvjitlink", "nvtx",
)
# Third-party ComfyUI nodes that were read line by line and pinned. Nothing else may be installed;
# no pip step runs for them (their only dependency, einops, is already in ComfyUI's requirements).
REVIEWED_CUSTOM_NODES = {
    ("https://github.com/xmarre/Comfyui_Minimax_h3_latent_Upscaler-Plus", "1ddcc33e9b674aaabbccc3808fe36e1a47bdd36d"):
        "Comfyui_Minimax_h3_latent_Upscaler",
    # Read-only reviewed fork: pure torch node, no install-time dependency beyond ComfyUI.
    ("https://github.com/huwhitememes/comfyui-krea2-conditioning", "729cda4fade982988a375b01928f515458407a5c"):
        "comfyui-krea2-conditioning",
}
REPO_ID = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GITHUB_REPO_URL = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CUSTOM_NODE_DIR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")

# Retained Comfy services deliberately have no payload-controlled filesystem or
# network address.  The root is fixed in the worker image; tests may replace the
# module constant with an isolated directory, but callers cannot do so.
COMFY_SERVICE_ROOT = Path("/content/ai-studio/comfy-services")
COMFY_SERVICE_STATE = "state.json"
COMFY_SERVICE_LOCK = "manager.lock"
COMFY_JOB_LOCK = "job.lock"
COMFY_SERVICE_ACTIONS = frozenset({"health", "read_safe_log", "stop_current_job"})
COMFY_SERVICE_PORT = 8188
COMFY_SERVICE_HOST = "127.0.0.1"
MAX_SAFE_LOG_BYTES = 8 * 1024
_SERVICE_HANDLES: dict[int, Any] = {}
_SERVICE_LOG_HANDLES: dict[int, Any] = {}


class WorkerError(RuntimeError):
    pass


class _KeepAliveResponse:
    """File-like HTTP response wrapper that recycles clean Keep-Alive connections."""

    def __init__(
        self,
        conn: http.client.HTTPSConnection,
        resp: http.client.HTTPResponse,
        cache: "DriveCache",
        key: tuple[str, int],
    ):
        self._conn = conn
        self._resp = resp
        self._cache = cache
        self._key = key
        self.status = resp.status
        self.headers = resp.headers
        self._eof = False

    def read(self, amt: int | None = None) -> bytes:
        data = self._resp.read(amt) if amt is not None else self._resp.read()
        if not data or self._resp.isclosed():
            self._eof = True
        return data

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        if not self._eof and not self._resp.isclosed():
            length = getattr(self._resp, "length", None)
            if length is not None and 0 <= length <= 65536:
                try:
                    self._resp.read(65536)
                    if self._resp.isclosed():
                        self._eof = True
                except Exception:
                    pass
        can_reuse = (
            (self._eof or self._resp.isclosed())
            and not self._resp.will_close
            and str(self._resp.headers.get("Connection", "")).lower() != "close"
        )
        if can_reuse:
            self._cache._put_conn(self._key, conn)
        else:
            try:
                conn.close()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            conn, self._conn = self._conn, None
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        else:
            self.close()


def _safe_error(exc: BaseException) -> str:
    value = str(exc).replace("Authorization", "[redacted]").replace("Bearer", "[redacted]")
    value = re.sub(r"(?i)(token|secret|password|api[_-]?key)[=: ]+\S+", r"\1=[redacted]", value)
    return value[:1400] or exc.__class__.__name__


def _log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())} UTC] {message}", flush=True)


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def _status(root: Path, state: str, **fields: Any) -> None:
    # Later stage updates keep the measured GPU so the coordinator can still poll it.
    path = root / "status.json"
    if "gpu_diagnostics" not in fields and path.exists():
        previous = json.loads(path.read_text(encoding="utf-8")).get("gpu_diagnostics")
        if previous:
            fields["gpu_diagnostics"] = previous
    _atomic_json(root / "status.json", {"state": state, "updated_at": time.time(), **fields})


def _probe_gpu() -> dict | None:
    """Read the allocated device, independently of the requested Colab spec."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, check=True, timeout=10,
        )
        devices = [
            {"name": name.strip(), "memory_mib": int(memory)}
            for name, memory in csv.reader(result.stdout.splitlines())
        ]
    except (OSError, ValueError, subprocess.SubprocessError):
        # Device reporting is informational and must never stop generation.
        return None
    return {"source": "runtime_nvidia_smi", "captured_at": time.time(), "devices": devices} if devices else None


def _instance_service_name(instance_id: str) -> str:
    """Return a non-path-derived directory name for a validated UUID."""
    try:
        parsed = uuid.UUID(instance_id)
    except (AttributeError, ValueError, TypeError) as exc:
        raise WorkerError("instance_id must be a UUID") from exc
    if str(parsed) != str(instance_id).lower():
        raise WorkerError("instance_id must use canonical UUID form")
    return hashlib.sha256(("comfy-service:" + parsed.hex).encode("ascii")).hexdigest()[:32]


def _comfy_service_dir(instance_id: str) -> Path:
    """Resolve the only directory a retained service may use."""
    name = _instance_service_name(instance_id)
    root = COMFY_SERVICE_ROOT.expanduser().resolve()
    if COMFY_SERVICE_ROOT.exists() and COMFY_SERVICE_ROOT.is_symlink():
        raise WorkerError("Comfy service root must not be a symlink")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    service = root / name
    if service.exists() and service.is_symlink():
        raise WorkerError("Comfy service directory must not be a symlink")
    resolved = service.resolve()
    if root not in resolved.parents:
        raise WorkerError("Comfy service directory escaped fixed root")
    return resolved


@contextlib.contextmanager
def _file_lock(path: Path):
    """Serialize worker-local service management without trusting a PID lock."""
    # Service management runs in the Linux runtime; coordinators also import
    # this module for the fixed worker protocol on Windows.
    import fcntl

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a+") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield stream
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _service_fingerprint(
    commit: str, custom_nodes: list[dict], weights: list[dict], manifest: dict | None = None
) -> str:
    """Fingerprint the inputs that make a resident process safe to reuse.

    A declared dependency signature is authoritative when present.  For old
    manifests, the installed package set remains a deterministic fallback; it
    is intentionally separate from the warm-disk fingerprint below.
    """
    manifest = manifest or {}
    declared = manifest.get("dependency_signature", manifest.get("dependencies_signature"))
    if declared is None:
        declared = manifest.get("dependencies", manifest.get("requirements_sha256"))
    if declared is None:
        packages = sorted(f"{d.metadata.get('Name', '').lower()}=={d.version}" for d in importlib.metadata.distributions())
        declared = hashlib.sha256("\n".join(packages).encode()).hexdigest()
    body = {
        "version": 1,
        "comfy_commit": commit,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "custom_nodes": sorted(f"{n.get('repo')}@{n.get('commit')}" for n in custom_nodes),
        "weights": sorted(
            (w.get("target"), w.get("sha256"), w.get("size"), w.get("source", "huggingface"))
            for w in weights
        ),
        "dependencies": declared,
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _process_metadata(pid: int) -> dict:
    """Read identity data from Linux procfs; failure means ownership is unknown."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise WorkerError("Comfy process ownership is unknown")
    proc = Path("/proc") / str(pid)
    try:
        raw_stat = (proc / "stat").read_text(encoding="utf-8")
        after_comm = raw_stat.rsplit(")", 1)[1].split()
        start_id = after_comm[19]
        raw_cmdline = (proc / "cmdline").read_bytes()
        cmdline = [item.decode("utf-8", "replace") for item in raw_cmdline.split(b"\0") if item]
        cwd = os.readlink(proc / "cwd")
    except (OSError, IndexError, UnicodeError) as exc:
        raise WorkerError("Comfy process ownership is unknown") from exc
    return {"start_id": start_id, "cmdline": cmdline, "cwd": cwd}


def _trusted_process_metadata(service_dir: Path, state: dict) -> dict:
    """Verify PID, start time, command and cwd before any reuse or signal."""
    pid = state.get("pid")
    expected_start = state.get("process_start_id", state.get("start_id"))
    if not isinstance(expected_start, str) or not expected_start:
        raise WorkerError("Comfy process ownership is unknown")
    metadata = _process_metadata(pid)
    if metadata.get("start_id") != expected_start:
        raise WorkerError("Comfy process ownership check failed")
    expected_cwd = (service_dir / "ComfyUI").resolve()
    actual_cwd = Path(str(metadata.get("cwd", ""))).resolve()
    command = metadata.get("cmdline")
    if not isinstance(command, list) or len(command) != 6:
        raise WorkerError("Comfy process ownership check failed")
    if Path(command[0]).name != Path(sys.executable).name or command[1] != "main.py":
        raise WorkerError("Comfy process ownership check failed")
    if command[2:] != ["--listen", COMFY_SERVICE_HOST, "--port", str(COMFY_SERVICE_PORT)]:
        raise WorkerError("Comfy process ownership check failed")
    if actual_cwd != expected_cwd:
        raise WorkerError("Comfy process ownership check failed")
    return metadata


def _read_service_state(service_dir: Path) -> dict | None:
    try:
        value = json.loads((service_dir / COMFY_SERVICE_STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _service_api_url(path: str) -> str:
    if path not in {"/system_stats", "/interrupt"}:
        raise WorkerError("Comfy service endpoint is not allowed")
    return f"http://{COMFY_SERVICE_HOST}:{COMFY_SERVICE_PORT}{path}"


def _stop_service_if_owned(service_dir: Path) -> bool:
    """Stop only the process whose complete identity matches its state file."""
    state = _read_service_state(service_dir)
    if not state:
        return False
    _trusted_process_metadata(service_dir, state)
    pid = state["pid"]
    handle = _SERVICE_HANDLES.pop(pid, None)
    log_handle = _SERVICE_LOG_HANDLES.pop(pid, None)
    try:
        if handle is not None:
            if handle.poll() is None:
                handle.terminate()
                try:
                    handle.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    handle.kill()
            return True
        os.killpg(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return True
    finally:
        if log_handle is not None:
            log_handle.close()
        (service_dir / COMFY_SERVICE_STATE).unlink(missing_ok=True)


def _start_comfy_service(service_dir: Path, fingerprint: str, cache_reason: str) -> dict:
    comfy = service_dir / "ComfyUI"
    if not comfy.is_dir() or comfy.is_symlink():
        raise WorkerError("Comfy service checkout is unavailable")
    log_path = service_dir / "comfy.log"
    log_handle = log_path.open("ab", buffering=0)
    args = [sys.executable, "main.py", "--listen", COMFY_SERVICE_HOST, "--port", str(COMFY_SERVICE_PORT)]
    try:
        process = subprocess.Popen(
            args,
            cwd=comfy,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            shell=False,
            start_new_session=True,
        )
        metadata = _process_metadata(process.pid)
        state = {
            "pid": process.pid,
            "process_start_id": metadata["start_id"],
            "start_id": metadata["start_id"],
            "env_fingerprint": fingerprint,
            "cache_reason": cache_reason,
            "cwd": str(comfy.resolve()),
            "argv": args,
            "host": COMFY_SERVICE_HOST,
            "port": COMFY_SERVICE_PORT,
            "updated_at": time.time(),
        }
        _SERVICE_HANDLES[process.pid] = process
        _SERVICE_LOG_HANDLES[process.pid] = log_handle
        _atomic_json(service_dir / COMFY_SERVICE_STATE, state)
        _http_json(_service_api_url("/system_stats"), timeout=5)
        return {**state, "system_stats": True, "service_dir": str(service_dir)}
    except Exception:
        try:
            if "process" in locals() and process.poll() is None:
                process.terminate()
        finally:
            log_handle.close()
        raise


def _ensure_comfy_service(
    instance_id: str,
    commit: str,
    custom_nodes: list[dict],
    weights: list[dict],
    *,
    manifest: dict | None = None,
    expected_fingerprint: str | None = None,
) -> dict:
    """Return a real, healthy resident service or fail closed."""
    service_dir = _comfy_service_dir(instance_id)
    fingerprint = expected_fingerprint or _service_fingerprint(commit, custom_nodes, weights, manifest)
    state = _read_service_state(service_dir)
    restart_reason = None
    if state is not None:
        _trusted_process_metadata(service_dir, state)
        if state.get("env_fingerprint") == fingerprint:
            try:
                stats = _http_json(_service_api_url("/system_stats"), timeout=5)
            except WorkerError:
                restart_reason = "restart_health_failed"
            else:
                state.update(cache_reason="hot_reuse", updated_at=time.time())
                _atomic_json(service_dir / COMFY_SERVICE_STATE, state)
                return {**state, "system_stats": stats, "service_dir": str(service_dir)}
        else:
            restart_reason = "restart_fingerprint_mismatch"
        _stop_service_if_owned(service_dir)
    reason = restart_reason or "cold_start"
    return _start_comfy_service(service_dir, fingerprint, reason)


def _validate_workbench_request(request: dict) -> dict:
    if not isinstance(request, dict):
        raise WorkerError("workbench action must be a JSON object")
    action = request.get("action")
    if action not in COMFY_SERVICE_ACTIONS:
        raise WorkerError("workbench action is not allowed")
    allowed = {"action", "instance_id"} | ({"max_bytes"} if action == "read_safe_log" else set())
    if set(request) - allowed:
        raise WorkerError("workbench action contains unsupported fields")
    _instance_service_name(request.get("instance_id"))
    if action == "read_safe_log":
        limit = request.get("max_bytes", MAX_SAFE_LOG_BYTES)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_SAFE_LOG_BYTES:
            raise WorkerError("max_bytes is outside the safe bound")
    return request


def _safe_log(service_dir: Path, limit: int) -> str:
    try:
        raw = (service_dir / "comfy.log").read_bytes()[-limit:]
    except OSError as exc:
        raise WorkerError("safe log is unavailable") from exc
    text = raw.decode("utf-8", "replace")
    text = re.sub(r"(?i)authorization\s*:\s*bearer\s+\S+", "Authorization: Bearer [redacted]", text)
    text = re.sub(r"(?i)\b(token|secret|password|api[_-]?key)\s*[=:]\s*\S+", r"\1=[redacted]", text)
    return text[-limit:]


def _handle_workbench_action(request: dict) -> dict:
    request = _validate_workbench_request(request)
    service_dir = _comfy_service_dir(request["instance_id"])
    state = _read_service_state(service_dir)
    try:
        if state is None:
            raise WorkerError("service state is unavailable")
        _trusted_process_metadata(service_dir, state)
        if request["action"] == "health":
            stats = _http_json(_service_api_url("/system_stats"), timeout=5)
            return {
                "state": "healthy",
                "cache_reason": state.get("cache_reason", "unknown"),
                "pid": state["pid"],
                "process_start_id": state.get("process_start_id"),
                "system_stats": stats,
            }
        if request["action"] == "read_safe_log":
            return {
                "state": "ok",
                "cache_reason": state.get("cache_reason", "unknown"),
                "log": _safe_log(service_dir, request.get("max_bytes", MAX_SAFE_LOG_BYTES)),
            }
        _http_json(_service_api_url("/interrupt"), "POST", {}, timeout=5)
        return {"state": "interrupt_requested", "cache_reason": state.get("cache_reason", "unknown")}
    except Exception as exc:  # safe protocol never reports an unprobed healthy state
        return {"state": "unknown", "reason": _safe_error(exc)[:200]}


def _main_workbench_action(path: str) -> int:
    action_path = Path(path)
    if action_path.is_symlink() or not action_path.is_file():
        return 2
    try:
        request = json.loads(action_path.read_text(encoding="utf-8"))
        result = _handle_workbench_action(request)
    except Exception as exc:  # malformed/unsupported requests fail closed
        result = {"state": "unknown", "reason": _safe_error(exc)[:200]}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


def _run(
    args: list[str], *, cwd: Path | None = None, timeout: float, capture: bool = True
) -> subprocess.CompletedProcess:
    if not isinstance(args, list) or not args or any(not isinstance(item, str) for item in args):
        raise WorkerError("internal command must be an argument list")
    try:
        return subprocess.run(
            args, cwd=cwd, timeout=timeout, check=True, shell=False, capture_output=capture, text=True
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkerError("controlled command timed out") from exc
    except subprocess.CalledProcessError as exc:
        tail = ((exc.stderr or "") + (exc.stdout or "")).strip()[-600:]
        raise WorkerError(
            f"controlled command failed ({Path(args[0]).name} {' '.join(args[1:3])}): {tail}"
        ) from exc
    except OSError as exc:
        raise WorkerError("controlled command failed") from exc


def _snapshot(payload: dict) -> tuple[dict, dict, dict]:
    snapshot = payload.get("snapshot")
    if not isinstance(snapshot, dict):
        raise WorkerError("missing immutable snapshot")
    manifest = snapshot.get("manifest")
    graph = snapshot.get("bound_graph")
    if not isinstance(manifest, dict):
        raise WorkerError("missing workflow manifest")
    if manifest.get("state") != "published" or manifest.get("reviewed") is not True:
        raise WorkerError("workflow is not reviewed and published")
    _reviewed_custom_nodes(manifest.get("custom_nodes"))
    if snapshot.get("custom_nodes"):
        raise WorkerError("custom_nodes belong in the reviewed manifest")
    if not isinstance(graph, dict):
        graph = {}
    return snapshot, manifest, graph


def _reviewed_custom_nodes(items: Any) -> list[dict]:
    """Allow curated pins or admin-reviewed GitHub repositories pinned to an exact 40-char commit."""
    items = items or []
    if not isinstance(items, list):
        raise WorkerError("custom_nodes must be a list")
    for item in items:
        if not isinstance(item, dict):
            raise WorkerError("custom node is not a reviewed, pinned repository")
        repo = item.get("repo")
        commit = item.get("commit")
        directory = item.get("dir")
        if REVIEWED_CUSTOM_NODES.get((repo, commit)) == directory:
            continue
        if (
            item.get("reviewed") is True
            and isinstance(repo, str)
            and GITHUB_REPO_URL.fullmatch(repo)
            and isinstance(commit, str)
            and COMMIT.fullmatch(commit)
            and isinstance(directory, str)
            and CUSTOM_NODE_DIR.fullmatch(directory)
        ):
            continue
        raise WorkerError("custom node is not a reviewed, pinned repository")
    return items


def _install_custom_nodes(comfy: Path, items: list[dict], timeout: float) -> None:
    for item in items:
        _log(f"安装 ComfyUI 节点 {item['dir']}")
        folder = comfy / "custom_nodes" / item["dir"]
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(mode=0o700, parents=True)
        _run(["git", "init", "-q"], cwd=folder, timeout=30)
        _run(["git", "fetch", "-q", "--depth", "1", item["repo"], item["commit"]], cwd=folder, timeout=timeout)
        _run(["git", "checkout", "-q", "--detach", "FETCH_HEAD"], cwd=folder, timeout=timeout)
        req_file = folder / "requirements.txt"
        if item.get("install_requirements") is True and req_file.is_file():
            safe_lines = [
                line.strip()
                for line in req_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                if line.strip()
                and not line.strip().startswith("#")
                and not line.strip().startswith("-")
                and not _is_system_gpu_entry(re.split(r"[<>=!~;\s\[]", line.strip(), maxsplit=1)[0])
            ]
            if safe_lines:
                _log(f"安装自定义节点依赖 {item['dir']}（{len(safe_lines)} 项）")
                installer = _install_python_packages(safe_lines, cwd=folder, timeout=timeout)
                _log(f"自定义节点依赖安装完成 {item['dir']}（{installer}）")
    _verify_custom_nodes(comfy, items)


def _verify_custom_nodes(comfy: Path, items: list[dict]) -> None:
    for item in items:
        head = _run(["git", "rev-parse", "HEAD"], cwd=comfy / "custom_nodes" / item["dir"], timeout=30).stdout.strip()
        if head.lower() != item["commit"].lower():
            raise WorkerError(f"custom node {item['dir']} is not the reviewed commit")


def _validate_weights(manifest: dict) -> list[dict]:
    weights = manifest.get("weight_files", manifest.get("weights"))
    if not isinstance(weights, list) or not weights:
        raise WorkerError("no reviewed model weights; refusing to run")
    checked = []
    for item in weights:
        if not isinstance(item, dict):
            raise WorkerError("weight manifest is invalid")
        source = item.get("source", "huggingface")
        if source not in {"huggingface", "drive"}:
            raise WorkerError("weight source is unknown")
        sha256 = item.get("sha256")
        if not isinstance(sha256, str) or not SHA256.fullmatch(sha256):
            raise WorkerError("weight sha256 is not locked")
        if source == "drive":
            drive_file_id = item.get("drive_file_id")
            if not isinstance(drive_file_id, str) or not DRIVE_ID.fullmatch(drive_file_id):
                raise WorkerError("Drive file id is invalid")
            size = item.get("size")
            if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
                raise WorkerError("Drive weight size must be a positive integer")
            target = item.get("target")
            if not isinstance(target, str) or not target or target.startswith("/") or ".." in Path(target).parts:
                raise WorkerError("weight target path traversal refused")
            checked.append({"source": "drive", "drive_file_id": drive_file_id, "sha256": sha256.lower(), "target": target, "size": size})
            continue
        repo_id, filename, revision = (item.get(key) for key in ("repo_id", "filename", "revision"))
        if not isinstance(repo_id, str) or not REPO_ID.fullmatch(repo_id):
            raise WorkerError("weight repo_id is not an allowed Hugging Face repository")
        if not isinstance(filename, str) or not filename or filename.startswith("/"):
            raise WorkerError("weight filename is invalid")
        path = Path(filename)
        if ".." in path.parts or path.is_absolute():
            raise WorkerError("weight filename path traversal refused")
        if not isinstance(revision, str) or not COMMIT.fullmatch(revision):
            raise WorkerError("weight revision must be a fixed commit")
        target = item.get("target", filename)
        if not isinstance(target, str) or not target or target.startswith("/") or ".." in Path(target).parts:
            raise WorkerError("weight target path traversal refused")
        size = item.get("size")
        if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size <= 0):
            raise WorkerError("weight size must be a positive integer")
        checked.append({"repo_id": repo_id, "filename": filename, "revision": revision, "sha256": sha256.lower(), "target": target, "size": size})
    return checked


_H3_REF2V_COMMIT = "2c75dc1b379a59e0880619d029607af5169a62ef"
_H3_WEIGHT_INPUTS = {
    "UNETLoader": ("unet_name", "diffusion_models"),
    "CLIPLoader": ("clip_name", "text_encoders"),
    "VAELoader": ("vae_name", "vae"),
    "LoraLoaderModelOnly": ("lora_name", "loras"),
    "MinimaxH3LatentUpscaler3DRefineHandoff": ("model_name", "latent_upscale_models"),
}
_H3_OTHER_NODES = {
    "BasicGuider", "BasicScheduler", "CreateVideo", "KSamplerSelect", "LoadImage",
    "MiniMaxH3ReferenceToVideo", "MiniMaxH3SigmaShift", "RandomNoise", "SamplerCustomAdvanced",
    "SaveVideo", "VAEDecode", "VAEDecodeAudio",
}


def _h3_job_weights(
    graph: dict, weights: list[dict], user_loras: list[dict]
) -> list[dict]:
    """Select dependencies from the bound graph of the reviewed H3 workflow."""
    targets = {item["target"] for item in weights}
    uploaded = {item.get("target") for item in user_loras}
    used = set()
    for node in graph.values():
        kind = node["class_type"]
        if kind in _H3_OTHER_NODES:
            continue
        if kind not in _H3_WEIGHT_INPUTS:
            return weights
        field, folder = _H3_WEIGHT_INPUTS[kind]
        inputs = node.get("inputs")
        name = inputs.get(field) if isinstance(inputs, dict) else None
        if not isinstance(name, str):
            return weights
        target = f"{folder}/{name}"
        if target in targets:
            used.add(target)
        elif kind != "LoraLoaderModelOnly" or name not in uploaded:
            return weights
    return [item for item in weights if item["target"] in used] if used else weights


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def run_cuda_smoke(root: Path) -> dict:
    """Run only real CUDA probes; a missing GPU is a hard failure."""
    try:
        nvidia = _run(
            ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
            timeout=30,
        ).stdout.strip()
        import torch

        available = bool(torch.cuda.is_available())
        count = int(torch.cuda.device_count())
        names = [str(torch.cuda.get_device_name(index)) for index in range(count)] if available else []
    except Exception as exc:
        raise WorkerError("CUDA smoke probe failed") from exc
    if not available or count < 1 or not nvidia:
        raise WorkerError("CUDA GPU is not available")
    payload = {
        "cuda_available": available,
        "device_count": count,
        "device_names": names,
        "nvidia_smi": nvidia[:4000],
    }
    content = json.dumps(payload, sort_keys=True).encode("utf-8")
    (root / "outputs").mkdir(mode=0o700, exist_ok=True)
    output = root / "outputs" / "cuda-smoke.json"
    output.write_bytes(content)
    return {
        "filename": output.name,
        "mime": "application/json",
        "path": str(output.relative_to(root)),
        "size": len(content),
        "metadata": {"cuda_smoke": True},
    }


class _Stages:
    """Wall-clock seconds per worker stage, mirrored into status.json so the server can show them."""

    def __init__(self, root: Path):
        self.root, self.timings, self._name, self._start = root, {}, None, 0.0

    def start(self, name: str) -> None:
        self.end()
        self._name, self._start = name, time.time()
        _status(self.root, "running", stage=name, timings=self.timings, stage_started=self._start)
        _log(f"阶段 {name}")

    def end(self) -> None:
        if self._name:
            self.timings[self._name] = round(time.time() - self._start, 1)
            self._name = None


def _checkout_comfy(comfy: Path, commit: str, timeout: float) -> None:
    if not COMMIT.fullmatch(commit):
        raise WorkerError("ComfyUI commit must be a fixed 40-character commit")
    comfy.mkdir(mode=0o700, parents=True, exist_ok=True)
    _log(f"获取 ComfyUI 源码 {commit[:12]}")
    _run(["git", "init", "-q"], cwd=comfy, timeout=30)
    _run(["git", "fetch", "-q", "--depth", "1", COMFY_REPO, commit], cwd=comfy, timeout=timeout)
    _run(["git", "checkout", "-q", "--detach", "FETCH_HEAD"], cwd=comfy, timeout=timeout)


def _verify_checkout(comfy: Path, commit: str) -> None:
    current = _run(["git", "rev-parse", "HEAD"], cwd=comfy, timeout=30).stdout.strip()
    if current.lower() != commit.lower():
        raise WorkerError("ComfyUI checkout is not the reviewed commit")
    if not (comfy / "requirements.txt").is_file():
        raise WorkerError("reviewed ComfyUI checkout has no requirements.txt")


def _site_dir() -> Path:
    return Path(sysconfig.get_paths()["purelib"])


def _site_state(site: Path) -> dict[str, int]:
    return {entry.name: entry.stat().st_mtime_ns for entry in site.iterdir()}


def _is_system_gpu_entry(name: str) -> bool:
    """Exclude Colab's preinstalled CUDA/torch stack so CPU prep env archives work on GPU VMs."""
    norm = name.lower().replace("-", "_")
    return any(
        norm == prefix
        or norm.startswith(prefix + "_")
        or norm.startswith(prefix + ".")
        for prefix in _SYSTEM_GPU_PREFIXES
    )


def _requirements_hash(commit: str, timeout: float) -> str:
    url = COMFY_REPO.replace("https://github.com/", "https://raw.githubusercontent.com/") + f"/{commit}/requirements.txt"
    with urlopen(url, timeout=timeout) as response:
        return hashlib.sha256(response.read(1024 * 1024)).hexdigest()[:12]


def _env_key(
    commit: str, timeout: float, custom_nodes: list[dict] | None = None, *, req_hash: str | None = None
) -> str:
    """Portable env cache key shared across CPU prep and GPU runtimes.

    Colab's preinstalled torch/nvidia stack is excluded from packed site diffs, so
    keying on Python minor version + ComfyUI commit + requirements + custom_nodes
    lets a CPU prep env cache hit reliably on T4/L4/A100 GPU runtimes.
    """
    requirements = req_hash or _requirements_hash(commit, timeout)
    py = f"py{sys.version_info.major}{sys.version_info.minor}"
    key = f"comfy-{commit[:12]}-{py}-portable-req{requirements}"
    if custom_nodes:
        pins = "\n".join(sorted(f"{n['repo']}@{n['commit']}" for n in custom_nodes))
        key += "-nodes" + hashlib.sha256(pins.encode()).hexdigest()[:12]
    return key


def _legacy_env_key(
    commit: str, timeout: float, custom_nodes: list[dict] | None = None, *, req_hash: str | None = None
) -> str:
    """Previous full-image-hash key kept as read-only fallback for existing Drive env archives."""
    packages = sorted(f"{d.metadata['Name'].lower()}=={d.version}" for d in importlib.metadata.distributions())
    image = hashlib.sha256("\n".join(packages).encode()).hexdigest()[:12]
    requirements = req_hash or _requirements_hash(commit, timeout)
    py = f"py{sys.version_info.major}{sys.version_info.minor}"
    key = f"comfy-{commit[:12]}-{py}-img{image}-req{requirements}"
    if custom_nodes:
        pins = "\n".join(sorted(f"{n['repo']}@{n['commit']}" for n in custom_nodes))
        key += "-nodes" + hashlib.sha256(pins.encode()).hexdigest()[:12]
    return key


_UV_CMD: list[str] | bool | None = None


def _is_uv_entry(name: str) -> bool:
    norm = name.lower().replace("-", "_")
    return norm == "uv" or norm.startswith("uv_") or norm.startswith("uv.")


def _find_uv_cmd() -> list[str] | None:
    which = shutil.which("uv")
    if which:
        return [which]
    for candidate in (Path.home() / ".local" / "bin" / "uv", Path("/usr/local/bin/uv")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return [str(candidate)]
    try:
        probe = subprocess.run(
            [sys.executable, "-m", "uv", "--version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        if probe.returncode == 0:
            return [sys.executable, "-m", "uv"]
    except OSError:
        pass
    return None


def _resolve_uv_cmd(timeout: float) -> list[str] | None:
    """Locate or bootstrap astral's uv once per VM to accelerate ComfyUI/custom-node installs."""
    global _UV_CMD
    if os.environ.get("STUDIO_DISABLE_UV") == "1":
        return None
    if _UV_CMD is False:
        return None
    if isinstance(_UV_CMD, list):
        return _UV_CMD
    found = _find_uv_cmd()
    if found:
        _UV_CMD = found
        return found
    if os.environ.get("STUDIO_OFFLINE_TEST") == "1":
        _UV_CMD = False
        return None
    try:
        _log("首次引导安装 uv 以加速依赖解析")
        _run(
            [
                sys.executable,
                "-u",
                "-m",
                "pip",
                "install",
                "-q",
                "--disable-pip-version-check",
                "--no-cache-dir",
                "uv",
            ],
            cwd=Path("."),
            timeout=min(max(30.0, timeout), 90.0),
            capture=True,
        )
        found = _find_uv_cmd()
    except Exception as exc:  # noqa: BLE001 - uv bootstrap is purely an acceleration
        _log(f"uv 引导跳过，继续使用 pip：{_safe_error(exc)[:160]}")
        found = None
    _UV_CMD = found if found else False
    return found


def _install_python_packages(args: list[str], *, cwd: Path, timeout: float) -> str:
    """Install Python packages via uv when available, falling back transparently to pip."""
    uv_cmd = _resolve_uv_cmd(timeout)
    if uv_cmd:
        cmd = [*uv_cmd, "pip", "install", "--python", sys.executable, "--no-progress"]
        if sys.prefix == sys.base_prefix:
            cmd.extend(["--system", "--break-system-packages"])
        try:
            _run([*cmd, *args], cwd=cwd, timeout=timeout, capture=False)
            return "uv"
        except Exception as exc:  # noqa: BLE001 - fall back to pip for exotic build requirements
            _log(f"uv 装包失败，自动回退 pip：{_safe_error(exc)[:160]}")
    base = [sys.executable, "-u", "-m", "pip", "install", "--disable-pip-version-check"]
    _run([*base, *args], cwd=cwd, timeout=timeout, capture=False)
    return "pip"


def _pip_install(comfy: Path, timeout: float) -> None:
    _log("安装 ComfyUI 运行依赖")
    installer = _install_python_packages(
        ["-r", str(comfy / "requirements.txt"), "huggingface_hub"],
        cwd=comfy,
        timeout=timeout,
    )
    importlib.invalidate_caches()
    _log(f"ComfyUI 运行依赖安装完成（{installer}）")


def _pack_env(comfy: Path, site: Path, before: dict[str, int], key: str, out: Path) -> dict:
    """Tar the ComfyUI checkout plus incremental non-GPU site-packages entries."""
    after = _site_state(site)
    added = sorted(
        name for name, mtime in after.items()
        if before.get(name) != mtime and not _is_system_gpu_entry(name) and not _is_uv_entry(name)
    )
    removed = sorted(
        name for name in before
        if name not in after and not _is_system_gpu_entry(name) and not _is_uv_entry(name)
    )
    with tarfile.open(out, "w:gz", compresslevel=1) as tar:
        tar.add(comfy, arcname="ComfyUI")
        for name in added:
            tar.add(site / name, arcname=f"site/{name}")
        meta = json.dumps({"key": key, "removed": removed}).encode()
        info = tarfile.TarInfo("env.json")
        info.size = len(meta)
        tar.addfile(info, io.BytesIO(meta))
    return {"site_entries_added": len(added), "site_entries_removed": len(removed)}


def _unpack_env(
    archive: Path,
    root: Path,
    site: Path,
    *,
    env_pool_dir: Path | None = None,
    env_key: str | None = None,
) -> None:
    stage = root / ".env-stage"
    shutil.rmtree(stage, ignore_errors=True)
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(stage, filter="data")
    if env_pool_dir is not None and env_key:
        _env_pool_save(env_pool_dir, env_key, stage)
    staged_site = stage / "site"
    installed_names = (
        sorted(e.name for e in staged_site.iterdir() if not _is_system_gpu_entry(e.name))
        if staged_site.is_dir()
        else []
    )
    if env_pool_dir is not None:
        prev_installed = _env_pool_active_state(env_pool_dir).get("installed") or []
        next_set = set(installed_names)
        for old_name in prev_installed:
            if old_name not in next_set and not _is_system_gpu_entry(old_name):
                _remove(site / old_name)
    removed = json.loads((stage / "env.json").read_text())["removed"]
    for name in removed:
        if not _is_system_gpu_entry(name):
            _remove(site / name)
    if staged_site.is_dir():
        for entry in staged_site.iterdir():
            if _is_system_gpu_entry(entry.name):
                continue
            _remove(site / entry.name)
            shutil.move(str(entry), str(site / entry.name))
    shutil.move(str(stage / "ComfyUI"), str(root / "ComfyUI"))
    shutil.rmtree(stage, ignore_errors=True)
    importlib.invalidate_caches()
    if env_pool_dir is not None and env_key:
        _env_pool_set_active(env_pool_dir, env_key, installed=installed_names)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


WARM_VERSION = 1
WARM_POOL_MAX_ENTRIES = 3
ENV_POOL_MAX_ENTRIES = 4
ENV_POOL_MIN_FREE_BYTES = 8 * 1024 * 1024 * 1024
MODEL_CACHE_MAX_BYTES = 70 * 1024 * 1024 * 1024
MODEL_CACHE_MIN_FREE_BYTES = 10 * 1024 * 1024 * 1024
_ENV_POOL_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
_WARM_LEFTOVERS = ("input", "output", "temp", "models/loras/user")


def _copy_tree(src: Path, dst: Path) -> None:
    """Copy a directory tree with independent inodes so live mutations never corrupt pool snapshots."""
    if dst.exists() or dst.is_symlink():
        _remove(dst)
    dst.mkdir(mode=0o700, parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        rel = Path(dirpath).relative_to(src)
        target_dir = dst / rel
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for dname in dirnames:
            s_sub = Path(dirpath) / dname
            d_sub = target_dir / dname
            if s_sub.is_symlink():
                os.symlink(os.readlink(s_sub), d_sub)
            else:
                d_sub.mkdir(mode=0o700, exist_ok=True)
        for fname in filenames:
            s_file = Path(dirpath) / fname
            d_file = target_dir / fname
            if s_file.is_symlink():
                os.symlink(os.readlink(s_file), d_file)
            else:
                shutil.copy2(s_file, d_file)


def _env_pool_active_state(env_pool: Path) -> dict[str, Any]:
    try:
        state = json.loads((env_pool / "active.json").read_text("utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return state if isinstance(state, dict) else {}


def _env_pool_active_key(env_pool: Path) -> str | None:
    key = _env_pool_active_state(env_pool).get("key")
    return key if isinstance(key, str) and _ENV_POOL_KEY_RE.fullmatch(key) else None


def _env_pool_set_active(
    env_pool: Path, key: str, *, installed: list[str] | None = None
) -> None:
    if not _ENV_POOL_KEY_RE.fullmatch(key):
        return
    try:
        env_pool.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload: dict[str, Any] = {"key": key, "updated_at": time.time()}
        if installed is not None:
            payload["installed"] = [str(name) for name in installed]
        _atomic_json(env_pool / "active.json", payload)
    except OSError:
        pass


def _env_pool_has(env_pool: Path, key: str) -> bool:
    if not isinstance(key, str) or not _ENV_POOL_KEY_RE.fullmatch(key):
        return False
    entry = env_pool / key
    return (entry / "ready.ok").is_file() and (entry / "ComfyUI").is_dir() and (entry / "env.json").is_file()


def _env_pool_touch(env_dir: Path, key: str) -> None:
    try:
        _atomic_json(env_dir / "ready.ok", {"key": key, "used_at": time.time()})
    except OSError:
        pass


def _env_pool_evict(env_pool: Path, keep_key: str | None = None) -> None:
    if not env_pool.is_dir():
        return
    entries: list[tuple[float, str, Path]] = []
    for sub in env_pool.iterdir():
        if not sub.is_dir() or sub.name.startswith("."):
            continue
        marker = sub / "ready.ok"
        if not marker.is_file():
            continue
        try:
            used_at = float(json.loads(marker.read_text("utf-8")).get("used_at", 0))
        except (OSError, ValueError, TypeError):
            try:
                used_at = marker.stat().st_mtime
            except OSError:
                used_at = 0.0
        entries.append((used_at, sub.name, sub))
    entries.sort(key=lambda item: item[0], reverse=True)
    keep_present = any(name == keep_key for _u, name, _p in entries)
    other_limit = max(0, ENV_POOL_MAX_ENTRIES - (1 if keep_present else 0))
    other_kept = 0
    for _used_at, name, path in entries:
        if name == keep_key:
            continue
        if other_kept < other_limit:
            other_kept += 1
            continue
        shutil.rmtree(path, ignore_errors=True)


def _env_pool_save(env_pool: Path, key: str, stage: Path) -> bool:
    if not isinstance(key, str) or not _ENV_POOL_KEY_RE.fullmatch(key):
        return False
    probe_root = env_pool if env_pool.exists() else env_pool.parent
    try:
        if probe_root.exists() and shutil.disk_usage(probe_root).free < ENV_POOL_MIN_FREE_BYTES:
            return False
    except OSError:
        pass
    tmp = env_pool / f".tmp-{key}-{uuid.uuid4().hex[:8]}"
    try:
        env_pool.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not (stage / "ComfyUI").is_dir() or not (stage / "env.json").is_file():
            return False
        _copy_tree(stage / "ComfyUI", tmp / "ComfyUI")
        if (stage / "site").is_dir():
            _copy_tree(stage / "site", tmp / "site")
        shutil.copy2(stage / "env.json", tmp / "env.json")
        _atomic_json(tmp / "ready.ok", {"key": key, "used_at": time.time()})
        dest = env_pool / key
        if dest.exists() or dest.is_symlink():
            _remove(dest)
        os.replace(tmp, dest)
        _env_pool_evict(env_pool, keep_key=key)
        return True
    except OSError:
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _apply_env_site_dir(
    env_dir: Path, site: Path, *, prev_installed: list[str] | None = None
) -> list[str]:
    staged_site = env_dir / "site"
    next_installed = (
        sorted(e.name for e in staged_site.iterdir() if not _is_system_gpu_entry(e.name))
        if staged_site.is_dir()
        else []
    )
    next_set = set(next_installed)
    for old_name in prev_installed or []:
        if old_name not in next_set and not _is_system_gpu_entry(old_name):
            _remove(site / old_name)
    meta = json.loads((env_dir / "env.json").read_text("utf-8"))
    for name in meta.get("removed") or []:
        if not _is_system_gpu_entry(name):
            _remove(site / name)
    if staged_site.is_dir():
        for entry in staged_site.iterdir():
            if _is_system_gpu_entry(entry.name):
                continue
            dst = site / entry.name
            if entry.is_dir() and not entry.is_symlink():
                _copy_tree(entry, dst)
            elif entry.is_symlink():
                _remove(dst)
                os.symlink(os.readlink(entry), dst)
            else:
                _remove(dst)
                shutil.copy2(entry, dst)
    importlib.invalidate_caches()
    return next_installed


def _activate_env_site(env_pool: Path, key: str, site: Path) -> bool:
    if not _env_pool_has(env_pool, key):
        return False
    env_dir = env_pool / key
    active_state = _env_pool_active_state(env_pool)
    if active_state.get("key") == key:
        _env_pool_touch(env_dir, key)
        return True
    prev_installed = active_state.get("installed") if isinstance(active_state.get("installed"), list) else None
    try:
        installed_names = _apply_env_site_dir(env_dir, site, prev_installed=prev_installed)
    except (OSError, ValueError):
        return False
    _env_pool_set_active(env_pool, key, installed=installed_names)
    _env_pool_touch(env_dir, key)
    _log(f"切换本机多工作流 Python 依赖环境 {key}")
    return True


def _env_pool_restore(
    env_pool: Path, key: str, root: Path, site: Path, commit: str, custom_nodes: list[dict]
) -> bool:
    if not _env_pool_has(env_pool, key):
        return False
    comfy = root / "ComfyUI"
    try:
        _copy_tree(env_pool / key / "ComfyUI", comfy)
        if not _activate_env_site(env_pool, key, site):
            shutil.rmtree(comfy, ignore_errors=True)
            return False
        _verify_checkout(comfy, commit)
        _verify_custom_nodes(comfy, custom_nodes)
        return True
    except Exception:  # noqa: BLE001 - broken local pool entry falls back to Drive/install
        shutil.rmtree(comfy, ignore_errors=True)
        return False


def _warm_fingerprint(commit: str, custom_nodes: list[dict], weights: list[dict]) -> str:
    """What a restored ComfyUI tree must match for the next job on this runtime to reuse it as-is."""
    body = {
        "v": WARM_VERSION,
        "commit": commit,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "nodes": sorted(f"{n['repo']}@{n['commit']}" for n in custom_nodes),
        "weights": sorted(
            (w["target"], w["sha256"], w.get("size"), w.get("source", "huggingface")) for w in weights
        ),
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _warm_pool_evict(warm_pool: Path, keep_fp: str | None = None) -> None:
    if not warm_pool.is_dir():
        return
    entries: list[tuple[float, str, Path]] = []
    for sub in warm_pool.iterdir():
        if not sub.is_dir() or sub.name.startswith("."):
            continue
        marker = sub / "state.json"
        if not marker.is_file():
            shutil.rmtree(sub, ignore_errors=True)
            continue
        try:
            saved_at = float(json.loads(marker.read_text("utf-8")).get("saved_at", 0))
        except (OSError, ValueError, TypeError):
            try:
                saved_at = marker.stat().st_mtime
            except OSError:
                saved_at = 0.0
        entries.append((saved_at, sub.name, sub))
    entries.sort(key=lambda item: item[0], reverse=True)
    keep_present = any(fp == keep_fp for _t, fp, _p in entries)
    other_limit = max(0, WARM_POOL_MAX_ENTRIES - (1 if keep_present else 0))
    other_kept = 0
    for _saved_at, fp, path in entries:
        if fp == keep_fp:
            continue
        if other_kept < other_limit:
            other_kept += 1
            continue
        shutil.rmtree(path, ignore_errors=True)
    _pool_evict(warm_pool.parent / ".model-cache")


def _warm_take(
    root: Path,
    fingerprint: str,
    custom_nodes: list[dict],
    weights: list[dict],
    *,
    allow_missing: bool = False,
    meta_out: dict | None = None,
) -> bool:
    """Move a matching ComfyUI tree from `.warm` or `.warm-pool` and activate its Python env.

    The marker is dropped while the tree is in use, so a job that dies mid-run can never leave a
    marker that points at a tree that has moved or half changed.
    """
    env_pool = root.parent / ".env-pool"

    def try_take_slot(slot: Path) -> bool:
        marker = slot / "state.json"
        try:
            state = json.loads(marker.read_text("utf-8"))
        except (OSError, ValueError):
            return False
        tree = slot / "ComfyUI"
        if not isinstance(state, dict) or state.get("fingerprint") != fingerprint or not tree.is_dir():
            return False
        models = tree / "models"
        for item in weights:
            path = models / item["target"]
            if allow_missing and not path.exists():
                continue  # another variant on this runtime may not have downloaded this file yet
            if not path.is_file() or (item.get("size") and path.stat().st_size != item["size"]):
                return False
        for node in custom_nodes:
            if not (tree / "custom_nodes" / node["dir"]).is_dir():
                return False
        slot_env_key = state.get("env_key")
        if isinstance(slot_env_key, str) and slot_env_key:
            active_key = _env_pool_active_key(env_pool)
            if active_key != slot_env_key and not _activate_env_site(env_pool, slot_env_key, _site_dir()):
                return False
        marker.unlink(missing_ok=True)
        shutil.rmtree(root / "ComfyUI", ignore_errors=True)
        tree.rename(root / "ComfyUI")
        # Per-job leftovers: reference images, previous outputs and the owner's own LoRAs.
        for leftover in _WARM_LEFTOVERS:
            shutil.rmtree(root / "ComfyUI" / leftover, ignore_errors=True)
        if slot.parent.name == ".warm-pool":
            shutil.rmtree(slot, ignore_errors=True)
        if meta_out is not None and isinstance(slot_env_key, str) and slot_env_key:
            meta_out["env_key"] = slot_env_key
        return True

    if try_take_slot(root.parent / ".warm"):
        return True
    if SHA256.fullmatch(fingerprint):
        return try_take_slot(root.parent / ".warm-pool" / fingerprint)
    return False


def _warm_put(root: Path, fingerprint: str, *, env_key: str | None = None) -> None:
    """Park the restored tree into `.warm`, archiving any displaced workflow into `.warm-pool`."""
    tree = root / "ComfyUI"
    if not tree.is_dir():
        return
    for leftover in _WARM_LEFTOVERS:
        shutil.rmtree(tree / leftover, ignore_errors=True)
    warm = root.parent / ".warm"
    warm_pool = root.parent / ".warm-pool"
    try:
        warm.mkdir(mode=0o700, exist_ok=True)
        # Drop any duplicate copy of the incoming fingerprint in the pool before re-parking.
        if SHA256.fullmatch(fingerprint) and (warm_pool / fingerprint).exists():
            shutil.rmtree(warm_pool / fingerprint, ignore_errors=True)
        old_marker = warm / "state.json"
        old_tree = warm / "ComfyUI"
        if old_marker.is_file() and old_tree.is_dir():
            try:
                old_state = json.loads(old_marker.read_text("utf-8"))
            except (OSError, ValueError, TypeError):
                old_state = None
            old_fp = old_state.get("fingerprint") if isinstance(old_state, dict) else None
            if (
                isinstance(old_fp, str)
                and SHA256.fullmatch(old_fp)
                and old_fp != fingerprint
                and WARM_POOL_MAX_ENTRIES > 0
            ):
                archive_slot = warm_pool / old_fp
                try:
                    warm_pool.mkdir(mode=0o700, exist_ok=True)
                    shutil.rmtree(archive_slot, ignore_errors=True)
                    archive_slot.mkdir(mode=0o700, exist_ok=True)
                    old_tree.rename(archive_slot / "ComfyUI")
                    archived_state = dict(old_state)
                    archived_state.setdefault("saved_at", time.time())
                    _atomic_json(archive_slot / "state.json", archived_state)
                    old_marker.unlink(missing_ok=True)
                    _warm_pool_evict(warm_pool, keep_fp=old_fp)
                except OSError:
                    shutil.rmtree(archive_slot, ignore_errors=True)
        old_marker.unlink(missing_ok=True)
        shutil.rmtree(old_tree, ignore_errors=True)
        tree.rename(old_tree)
        state: dict[str, Any] = {"fingerprint": fingerprint, "saved_at": time.time()}
        if isinstance(env_key, str) and _ENV_POOL_KEY_RE.fullmatch(env_key):
            state["env_key"] = env_key
        _atomic_json(old_marker, state)
    except OSError:  # the next job simply restores from the cache again
        shutil.rmtree(warm / "ComfyUI", ignore_errors=True)


def _restore_env(
    root: Path, commit: str, timeout: float, cache: "DriveCache | None", build: bool, custom_nodes: list[dict] | None = None
) -> dict:
    """ComfyUI + pip deps: from local env pool or Drive cache when possible, otherwise installed fresh.

    ``build`` (CPU prep jobs only) packs a fresh install and uploads it; GPU jobs never upload,
    so the GPU is never kept alive for cache work.
    """
    comfy = root / "ComfyUI"
    site = _site_dir()
    started = time.time()
    record: dict[str, Any] = {}
    key = target = None
    env_pool = root.parent / ".env-pool"
    if cache is not None:
        try:
            req_hash = _requirements_hash(commit, timeout)
            key = _env_key(commit, timeout, custom_nodes, req_hash=req_hash)
            target = f"env/{key}.tar.gz"
            record["key"] = key
            if not build and _env_pool_restore(env_pool, key, root, site, commit, custom_nodes or []):
                _log(f"命中本机多工作流环境池 {key}（免 Drive 下载与解压）")
                record.update(source="local_env_pool", seconds=round(time.time() - started, 1))
                return record
            entry = cache.lookup(target, None, None)
            used_key = key
            if not entry:
                legacy_key = _legacy_env_key(commit, timeout, custom_nodes, req_hash=req_hash)
                if not build and _env_pool_restore(env_pool, legacy_key, root, site, commit, custom_nodes or []):
                    _log(f"命中本机多工作流环境池 {legacy_key}（免 Drive 下载与解压）")
                    record["key"] = legacy_key
                    record.update(source="local_env_pool", seconds=round(time.time() - started, 1))
                    return record
                entry = cache.lookup(f"env/{legacy_key}.tar.gz", None, None)
                if entry:
                    used_key = legacy_key
                    record["key"] = legacy_key
            if entry:
                _log("从 Drive 内网恢复环境缓存")
                archive = root / "env.tar.gz"
                cache.fetch(entry, archive, sha256=entry["appProperties"]["sha256"])
                _unpack_env(
                    archive,
                    root,
                    site,
                    env_pool_dir=(None if build else env_pool),
                    env_key=(None if build else used_key),
                )
                _log("环境缓存解包完成，正在校验")
                archive.unlink(missing_ok=True)
                _verify_checkout(comfy, commit)
                _verify_custom_nodes(comfy, custom_nodes or [])
                record.update(source="drive", seconds=round(time.time() - started, 1))
                return record
            _log(f"当前运行时未命中环境缓存 {key}")
        except Exception as exc:  # noqa: BLE001 - a broken cache falls back to a normal install
            record["cache_error"] = _safe_error(exc)[:200]
            _log(f"环境缓存恢复失败，开始重新安装 {_safe_error(exc)[:200]}")
            shutil.rmtree(comfy, ignore_errors=True)
    else:
        _log("未配置 Drive 环境缓存，开始安装运行环境")
    _resolve_uv_cmd(min(timeout, 90.0))
    before = _site_state(site)
    _checkout_comfy(comfy, commit, timeout)
    _verify_checkout(comfy, commit)
    _pip_install(comfy, timeout)
    _install_custom_nodes(comfy, custom_nodes or [], timeout)
    importlib.invalidate_caches()
    record.update(source="install", seconds=round(time.time() - started, 1))
    if not build:
        try:
            (env_pool / "active.json").unlink(missing_ok=True)
        except OSError:
            pass
        record.pop("key", None)
    if build and cache is not None and key:
        try:
            archive = root / "env.tar.gz"
            _log("打包环境缓存")
            record.update(_pack_env(comfy, site, before, key, archive))
            sha256, md5 = _hash_file(archive)
            cache.store(target, archive, sha256, md5, archive.stat().st_size)
            record.update(cache_stored=True, cache_bytes=archive.stat().st_size)
            archive.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001 - the prep job still succeeded in installing
            record.update(cache_stored=False, cache_error=_safe_error(exc)[:200])
    return record


def _link_or_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        destination.unlink()
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


def _pool_evict(pool: Path | None, *, keep_shas: set[str] | None = None) -> None:
    """Reclaim orphaned weights (and overflow blobs) so .model-cache stays under disk budget."""
    if pool is None or not pool.is_dir():
        return
    keep = {s.lower() for s in (keep_shas or ())}
    entries: list[tuple[int, float, int, Path, Path]] = []
    total_bytes = 0
    for blob in pool.iterdir():
        name = blob.name
        if not SHA256.fullmatch(name) or not blob.is_file() or blob.is_symlink():
            continue
        marker = pool / f"{name}.ok"
        try:
            st = blob.stat()
        except OSError:
            continue
        total_bytes += st.st_size
        saved_at = st.st_mtime
        if marker.is_file():
            try:
                saved_at = float(json.loads(marker.read_text("utf-8")).get("saved_at", saved_at))
            except (OSError, ValueError, TypeError):
                pass
        entries.append((st.st_nlink, saved_at, st.st_size, blob, marker))

    def free_bytes() -> int:
        try:
            return shutil.disk_usage(pool).free
        except OSError:
            return MODEL_CACHE_MIN_FREE_BYTES

    def drop(blob: Path, marker: Path, sz: int) -> None:
        nonlocal total_bytes
        blob.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        total_bytes = max(0, total_bytes - sz)

    # First pass: reclaim unreferenced orphaned weights (nlink <= 1) whenever over cap or low free space.
    # Second pass: if still over hard limits, evict oldest entries (even if linked into a warm slot).
    for unreferenced_only in (True, False):
        if total_bytes <= MODEL_CACHE_MAX_BYTES and free_bytes() >= MODEL_CACHE_MIN_FREE_BYTES:
            break
        candidates = [
            item
            for item in entries
            if item[3].exists()
            and item[3].name not in keep
            and (not unreferenced_only or item[0] <= 1)
        ]
        candidates.sort(key=lambda item: item[1])
        for _nlink, _saved_at, sz, blob, marker in candidates:
            if total_bytes <= MODEL_CACHE_MAX_BYTES and free_bytes() >= MODEL_CACHE_MIN_FREE_BYTES:
                break
            drop(blob, marker, sz)


def _pool_lookup(pool: Path | None, sha256: str, size: int | None) -> Path | None:
    if pool is None or not isinstance(sha256, str) or not SHA256.fullmatch(sha256):
        return None
    digest_name = sha256.lower()
    marker = pool / f"{digest_name}.ok"
    candidate = pool / digest_name
    if not marker.is_file() or not candidate.is_file() or candidate.is_symlink():
        return None
    actual_size = candidate.stat().st_size
    if size is not None and actual_size != size:
        return None
    try:
        _atomic_json(marker, {"sha256": digest_name, "size": actual_size, "saved_at": time.time()})
    except OSError:
        pass
    return candidate


def _pool_store(pool: Path | None, sha256: str, source: Path) -> None:
    if pool is None or not isinstance(sha256, str) or not SHA256.fullmatch(sha256) or not source.is_file():
        return
    digest_name = sha256.lower()
    candidate = pool / digest_name
    marker = pool / f"{digest_name}.ok"
    try:
        if marker.is_file() and candidate.is_file() and candidate.stat().st_size == source.stat().st_size:
            return
        pool.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = pool / f"{digest_name}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            try:
                os.link(source, tmp)
            except OSError:
                shutil.copy2(source, tmp)
            os.replace(tmp, candidate)
            _atomic_json(marker, {"sha256": digest_name, "size": candidate.stat().st_size, "saved_at": time.time()})
        finally:
            tmp.unlink(missing_ok=True)
        _pool_evict(pool, keep_shas={digest_name})
    except OSError:
        pass  # local SSD pool is a best-effort acceleration


def _verify_file_hashes(
    path: Path, expected_size: int | None, expected_md5: str | None, expected_sha256: str | None
) -> int:
    md5 = hashlib.md5(usedforsecurity=False) if expected_md5 else None
    sha = hashlib.sha256() if expected_sha256 is not None else None
    total = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            total += len(block)
            if md5 is not None:
                md5.update(block)
            if sha is not None:
                sha.update(block)
    if expected_size is not None and total != expected_size:
        raise WorkerError("drive cached file failed size/md5 check")
    if md5 is not None and md5.hexdigest() != expected_md5:
        raise WorkerError("drive cached file failed size/md5 check")
    if sha is not None and sha.hexdigest() != expected_sha256:
        raise WorkerError("env cache sha256 mismatch")
    return total


def _hash_file(path: Path) -> tuple[str, str]:
    """Return (sha256, md5) from one pass; md5 is only for comparing with Drive's checksum."""
    sha, md5 = hashlib.sha256(), hashlib.md5(usedforsecurity=False)
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            sha.update(block)
            md5.update(block)
    return sha.hexdigest(), md5.hexdigest()


class DriveCache:
    """Model cache in the user's Drive, reached with a short-lived drive.file token.

    drive.file only exposes files this app created, so the cache can never read
    anything else in the user's Drive.  A cached file is trusted when its stored
    sha256/size marker matches the reviewed manifest and the md5 computed while
    downloading matches the checksum Drive reports.  The sha256 marker is only
    written after a full sha256 verification of the Hugging Face download.
    """

    def __init__(self, token: str, folder_id: str):
        if not isinstance(token, str) or not DRIVE_TOKEN.fullmatch(token):
            raise WorkerError("drive cache token is invalid")
        if not isinstance(folder_id, str) or not DRIVE_ID.fullmatch(folder_id):
            raise WorkerError("drive cache folder id is invalid")
        self._token = token
        self.folder_id = folder_id
        self._folders: dict[tuple[str, str], str] = {}
        self._local = threading.local()
        self._ssl_ctx = ssl.create_default_context()

    def _get_conn(self, key: tuple[str, int], timeout: float) -> tuple[http.client.HTTPSConnection, bool]:
        pool = getattr(self._local, "conns", None)
        if pool is not None:
            conn = pool.pop(key, None)
            if conn is not None:
                if conn.sock is not None:
                    conn.timeout = timeout
                    if hasattr(conn.sock, "settimeout"):
                        conn.sock.settimeout(timeout)
                    return conn, True
                try:
                    conn.close()
                except Exception:
                    pass
        host, port = key
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx), False

    def _put_conn(self, key: tuple[str, int], conn: http.client.HTTPSConnection) -> None:
        if conn.sock is None:
            try:
                conn.close()
            except Exception:
                pass
            return
        pool = getattr(self._local, "conns", None)
        if pool is None:
            pool = {}
            self._local.conns = pool
        old = pool.get(key)
        if old is not None and old is not conn:
            try:
                old.close()
            except Exception:
                pass
        pool[key] = conn

    def _finish_control_response(
        self, conn: http.client.HTTPSConnection, resp: http.client.HTTPResponse, key: tuple[str, int]
    ) -> None:
        try:
            length = getattr(resp, "length", None)
            if length is None or length <= 65536:
                resp.read(65536)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return
        if (
            resp.isclosed()
            and not resp.will_close
            and str(resp.headers.get("Connection", "")).lower() != "close"
        ):
            self._put_conn(key, conn)
        else:
            try:
                conn.close()
            except Exception:
                pass

    def _open(
        self, method: str, url: str, *, body: bytes | None = None, headers: dict | None = None, timeout=120
    ):
        for _ in range(4):
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            if parsed.scheme != "https" or not (
                host == "www.googleapis.com" or host.endswith(".googleusercontent.com")
            ):
                raise WorkerError("drive cache refuses a non-Google URL")
            target_path = parsed.path or "/"
            if parsed.query:
                target_path = f"{target_path}?{parsed.query}"
            conn_key = (host, parsed.port or 443)
            req_headers = {"Connection": "keep-alive"}
            # Never send OAuth Bearer tokens to googleusercontent redirect targets.
            if host == "www.googleapis.com":
                req_headers["Authorization"] = "Bearer " + self._token
            req_headers.update(headers or {})
            conn = None
            resp = None
            for net_try in range(2):
                conn, reused = self._get_conn(conn_key, timeout)
                try:
                    conn.request(method, target_path, body=body, headers=req_headers)
                    resp = conn.getresponse()
                    break
                except (
                    http.client.RemoteDisconnected,
                    http.client.BadStatusLine,
                    http.client.CannotSendRequest,
                    BrokenPipeError,
                    ConnectionResetError,
                    ssl.SSLError,
                ):
                    try:
                        conn.close()
                    except Exception:
                        pass
                    if not reused or net_try == 1:
                        raise
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    raise
            assert conn is not None and resp is not None
            if resp.status in {301, 302, 303, 307}:
                location = resp.getheader("Location")
                status_code = resp.status
                self._finish_control_response(conn, resp, conn_key)
                if not location:
                    raise HTTPError(url, resp.status, resp.reason, resp.headers, None)
                if status_code == 303:
                    method = "GET"
                    body = None
                url = urljoin(url, location)  # Drive may hand media downloads to a googleusercontent host
                continue
            if resp.status >= 300:
                self._finish_control_response(conn, resp, conn_key)
                raise HTTPError(url, resp.status, resp.reason, resp.headers, None)
            return _KeepAliveResponse(conn, resp, self, conn_key)
        raise WorkerError("drive cache redirected too many times")

    def _json(self, method: str, url: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json; charset=UTF-8"} if data is not None else {}
        opener = self._open_with_retry if method.upper() == "GET" else self._open
        with opener(method, url, body=data, headers=headers, timeout=60) as response:
            raw = response.read(1024 * 1024)
        value = json.loads(raw.decode("utf-8")) if raw else {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _q(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "\\'")

    def _list(self, name: str, parent: str, folder: bool) -> list[dict]:
        op = "=" if folder else "!="
        query = f"name = '{self._q(name)}' and mimeType {op} '{FOLDER_MIME}' and trashed = false and '{parent}' in parents"
        params = urlencode(
            {"q": query, "pageSize": "20", "fields": "files(id,name,size,md5Checksum,appProperties)"}
        )
        return self._json("GET", f"{DRIVE_API}/files?{params}").get("files") or []

    def _folder(self, name: str, parent: str, create: bool) -> str | None:
        cached = self._folders.get((parent, name))
        if cached:
            return cached
        found = self._list(name, parent, True)
        if found:
            folder_id = found[0]["id"]
        elif create:
            made = self._json(
                "POST",
                f"{DRIVE_API}/files?fields=id",
                {"name": name, "mimeType": FOLDER_MIME, "parents": [parent]},
            )
            folder_id = made.get("id")
            if not isinstance(folder_id, str):
                raise WorkerError("drive cache folder creation failed")
        else:
            return None
        self._folders[(parent, name)] = folder_id
        return folder_id

    def _parent(self, target: str, create: bool) -> tuple[str | None, str]:
        parts = Path(target).parts
        parent = self.folder_id
        for part in parts[:-1]:
            parent = self._folder(part, parent, create)
            if parent is None:
                return None, parts[-1]
        return parent, parts[-1]

    def lookup(self, target: str, sha256: str | None, size: int | None) -> dict | None:
        """Entry whose stored sha256/size marker matches; with sha256=None any marked entry (env archives)."""
        parent, name = self._parent(target, create=False)
        if parent is None:
            return None
        for entry in self._list(name, parent, False):
            props = entry.get("appProperties") or {}
            stored_size = int(entry.get("size") or 0)
            if not props.get("sha256") or (sha256 is not None and props["sha256"] != sha256) or stored_size <= 0:
                continue
            if size is not None and stored_size != size:
                continue
            if props.get("size") not in (None, str(stored_size)):
                continue
            return entry
        return None

    def _open_with_retry(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict | None = None,
        timeout: float = 180,
        retries: int = DRIVE_FETCH_RETRIES,
    ):
        for attempt in range(max(1, retries)):
            try:
                return self._open(method, url, body=body, headers=headers, timeout=timeout)
            except HTTPError as exc:
                if exc.code not in DRIVE_RETRYABLE_CODES or attempt + 1 >= retries:
                    raise
            except (URLError, OSError, TimeoutError, http.client.HTTPException):
                if attempt + 1 >= retries:
                    raise
            time.sleep(min(8, 2**attempt))
        raise WorkerError("drive request retries exhausted")

    def _fetch_single_stream(
        self,
        url: str,
        temporary: Path,
        expected_size: int | None,
        name: str,
        *,
        expected_md5: str | None = None,
        expected_sha256: str | None = None,
    ) -> tuple[int, str | None, str | None]:
        for attempt in range(DRIVE_FETCH_RETRIES):
            written = 0
            last_report = time.monotonic()
            md5 = hashlib.md5(usedforsecurity=False) if expected_md5 else None
            sha = hashlib.sha256() if expected_sha256 is not None else None
            try:
                with self._open("GET", url, timeout=300) as response, temporary.open("wb") as out:
                    for block in iter(lambda: response.read(8 * 1024 * 1024), b""):
                        out.write(block)
                        if md5 is not None:
                            md5.update(block)
                        if sha is not None:
                            sha.update(block)
                        written += len(block)
                        if time.monotonic() - last_report >= 10:
                            size_text = str(expected_size) if expected_size else "未知"
                            _log(f"Drive 内网恢复 {name}，{written}/{size_text} 字节")
                            last_report = time.monotonic()
                if expected_size and written != expected_size:
                    raise OSError(f"short read {written}/{expected_size}")
                return written, (md5.hexdigest() if md5 else None), (sha.hexdigest() if sha else None)
            except HTTPError as exc:
                if exc.code not in DRIVE_RETRYABLE_CODES or attempt + 1 >= DRIVE_FETCH_RETRIES:
                    raise
            except (URLError, OSError, TimeoutError, http.client.HTTPException):
                if attempt + 1 >= DRIVE_FETCH_RETRIES:
                    raise
            time.sleep(min(8, 2**attempt))
        raise WorkerError("drive single-stream fetch failed")

    def _fetch_parallel_ranges(
        self,
        url: str,
        temporary: Path,
        total_size: int,
        name: str,
        *,
        expected_md5: str | None = None,
        expected_sha256: str | None = None,
    ) -> tuple[int, str | None, str | None]:
        chunk_size = DRIVE_RANGE_CHUNK_SIZE
        first_end = min(chunk_size - 1, total_size - 1)
        expected_first = first_end + 1
        started = time.monotonic()
        md5 = hashlib.md5(usedforsecurity=False) if expected_md5 else None
        sha = hashlib.sha256() if expected_sha256 is not None else None
        first_chunks: list[bytes] = []
        first_len = 0
        for probe_attempt in range(DRIVE_FETCH_RETRIES):
            md5 = hashlib.md5(usedforsecurity=False) if expected_md5 else None
            sha = hashlib.sha256() if expected_sha256 is not None else None
            first_chunks = []
            first_len = 0
            try:
                with self._open("GET", url, headers={"Range": f"bytes=0-{first_end}"}, timeout=180) as first_resp:
                    status = getattr(first_resp, "status", 200)
                    if status != 206:
                        # Server ignored Range header (e.g. small/mock endpoint): consume full 200 stream cleanly.
                        written = 0
                        last_report = time.monotonic()
                        with temporary.open("wb") as out:
                            for block in iter(lambda: first_resp.read(8 * 1024 * 1024), b""):
                                out.write(block)
                                if md5 is not None:
                                    md5.update(block)
                                if sha is not None:
                                    sha.update(block)
                                written += len(block)
                                if time.monotonic() - last_report >= 10:
                                    _log(f"Drive 内网恢复 {name}，{written}/{total_size} 字节")
                                    last_report = time.monotonic()
                        return written, (md5.hexdigest() if md5 else None), (sha.hexdigest() if sha else None)
                    for block in iter(lambda: first_resp.read(4 * 1024 * 1024), b""):
                        if first_len + len(block) > expected_first:
                            raise OSError(f"oversized range probe > {expected_first}")
                        first_chunks.append(block)
                        first_len += len(block)
                if first_len != expected_first:
                    raise OSError(f"drive range probe returned {first_len}/{expected_first} bytes")
                break
            except HTTPError as exc:
                if exc.code not in DRIVE_RETRYABLE_CODES or probe_attempt + 1 >= DRIVE_FETCH_RETRIES:
                    raise
            except (URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
                if probe_attempt + 1 >= DRIVE_FETCH_RETRIES:
                    if first_len and first_len != expected_first:
                        raise WorkerError(f"drive range probe returned {first_len}/{expected_first} bytes") from exc
                    raise
            time.sleep(min(8, 2**probe_attempt))

        ranges = [
            (start, min(start + chunk_size - 1, total_size - 1))
            for start in range(first_end + 1, total_size, chunk_size)
        ]
        workers = min(DRIVE_RANGE_WORKERS, max(1, len(ranges)))
        _log(
            f"从 Drive 内网并发恢复 {name}（{len(ranges) + 1} 分片 / {workers} 并发流，"
            f"共 {total_size / (1024 * 1024):.1f} MB）"
        )

        progress_lock = threading.Lock()
        write_lock = threading.Lock()
        ram_lock = threading.Lock()
        state = {"written": first_len, "last_report": time.monotonic()}
        ram_used = [0]
        need_hash = md5 is not None or sha is not None
        use_pwrite = hasattr(os, "pwrite")
        use_pread = hasattr(os, "pread")

        with temporary.open("wb+") as out:
            out.truncate(total_size)
            out.seek(0)
            for part in first_chunks:
                out.write(part)
                if md5 is not None:
                    md5.update(part)
                if sha is not None:
                    sha.update(part)
            first_chunks.clear()
            out.flush()
            fd = out.fileno()

            def write_at(offset: int, data: bytes) -> None:
                if use_pwrite:
                    view = memoryview(data)
                    pos = 0
                    while pos < len(view):
                        n = os.pwrite(fd, view[pos:], offset + pos)
                        if n <= 0:
                            raise OSError("short pwrite")
                        pos += n
                else:
                    with write_lock:
                        out.seek(offset)
                        out.write(data)

            def read_at(offset: int, length: int) -> bytes:
                if use_pread:
                    chunks: list[bytes] = []
                    rem = length
                    pos = offset
                    while rem > 0:
                        blk = os.pread(fd, rem, pos)
                        if not blk:
                            break
                        chunks.append(blk)
                        pos += len(blk)
                        rem -= len(blk)
                    return b"".join(chunks)
                with write_lock:
                    out.seek(offset)
                    return out.read(length)

            def download_range(idx: int, span: tuple[int, int]) -> tuple[int, tuple[int, int], list[bytes] | None]:
                start, end = span
                expected = end - start + 1
                reserved = 0
                if need_hash:
                    with ram_lock:
                        if ram_used[0] + expected <= DRIVE_HASH_RAM_BUDGET:
                            ram_used[0] += expected
                            reserved = expected
                try:
                    for attempt in range(DRIVE_FETCH_RETRIES):
                        chunk_written = 0
                        buf: list[bytes] | None = [] if reserved else None
                        try:
                            with self._open(
                                "GET", url, headers={"Range": f"bytes={start}-{end}"}, timeout=180
                            ) as response:
                                if getattr(response, "status", 200) != 206:
                                    raise OSError(f"expected 206 for range {start}-{end}")
                                for block in iter(lambda: response.read(4 * 1024 * 1024), b""):
                                    if chunk_written + len(block) > expected:
                                        raise OSError(f"oversized range read > {expected}")
                                    write_at(start + chunk_written, block)
                                    if buf is not None:
                                        buf.append(block)
                                    chunk_written += len(block)
                                    with progress_lock:
                                        state["written"] += len(block)
                                        now = time.monotonic()
                                        if now - state["last_report"] >= 10:
                                            elapsed = max(0.1, now - started)
                                            speed = state["written"] / (1024 * 1024) / elapsed
                                            _log(
                                                f"Drive 内网恢复 {name}，{state['written']}/{total_size} 字节"
                                                f"（{speed:.0f} MB/s）"
                                            )
                                            state["last_report"] = now
                            if chunk_written != expected:
                                raise OSError(f"short range read {chunk_written}/{expected}")
                            return idx, span, buf
                        except HTTPError as exc:
                            if exc.code not in DRIVE_RETRYABLE_CODES or attempt + 1 >= DRIVE_FETCH_RETRIES:
                                raise
                        except (URLError, OSError, TimeoutError, http.client.HTTPException):
                            if attempt + 1 >= DRIVE_FETCH_RETRIES:
                                raise
                        with progress_lock:
                            state["written"] = max(first_len, state["written"] - chunk_written)
                        time.sleep(min(8, 2**attempt))
                    raise WorkerError(f"drive range {start}-{end} retries exhausted")
                except BaseException:
                    if reserved:
                        with ram_lock:
                            ram_used[0] = max(0, ram_used[0] - reserved)
                    raise

            completed: dict[int, tuple[tuple[int, int], list[bytes] | None]] = {}
            next_hash_idx = 0
            done_bytes = 0
            if ranges:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(download_range, idx, span) for idx, span in enumerate(ranges)]
                    try:
                        for fut in as_completed(futures):
                            idx, span, buf = fut.result()
                            completed[idx] = (span, buf)
                            done_bytes += span[1] - span[0] + 1
                            while next_hash_idx in completed:
                                c_span, c_buf = completed.pop(next_hash_idx)
                                c_start, c_end = c_span
                                c_len = c_end - c_start + 1
                                if need_hash:
                                    if c_buf is not None:
                                        for part in c_buf:
                                            if md5 is not None:
                                                md5.update(part)
                                            if sha is not None:
                                                sha.update(part)
                                        with ram_lock:
                                            ram_used[0] = max(0, ram_used[0] - c_len)
                                    else:
                                        pos = c_start
                                        rem = c_len
                                        while rem > 0:
                                            piece = read_at(pos, min(8 * 1024 * 1024, rem))
                                            if not piece:
                                                raise OSError(f"short read hashing range {c_start}-{c_end}")
                                            if md5 is not None:
                                                md5.update(piece)
                                            if sha is not None:
                                                sha.update(piece)
                                            pos += len(piece)
                                            rem -= len(piece)
                                next_hash_idx += 1
                    except BaseException:
                        for fut in futures:
                            fut.cancel()
                        raise
            out.flush()
        return first_len + done_bytes, (md5.hexdigest() if md5 else None), (sha.hexdigest() if sha else None)

    def fetch(self, entry: dict, destination: Path, *, sha256: str | None = None) -> None:
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".part")
        total_size = int(entry.get("size") or 0) or None
        expected_md5 = entry.get("md5Checksum")
        started = time.monotonic()
        url = f"{DRIVE_API}/files/{quote(entry['id'])}?alt=media"
        try:
            if total_size is not None and total_size > DRIVE_CHUNK_THRESHOLD:
                written, actual_md5, actual_sha256 = self._fetch_parallel_ranges(
                    url, temporary, total_size, destination.name,
                    expected_md5=expected_md5, expected_sha256=sha256,
                )
            else:
                _log(f"从 Drive 内网恢复 {destination.name}，共 {entry.get('size', '未知')} 字节")
                written, actual_md5, actual_sha256 = self._fetch_single_stream(
                    url, temporary, total_size, destination.name,
                    expected_md5=expected_md5, expected_sha256=sha256,
                )
            if total_size is not None and written != total_size:
                raise WorkerError("drive cached file failed size/md5 check")
            if expected_md5 and actual_md5 != expected_md5:
                raise WorkerError("drive cached file failed size/md5 check")
            if sha256 is not None and actual_sha256 != sha256:
                raise WorkerError("env cache sha256 mismatch")
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        elapsed = max(0.05, time.monotonic() - started)
        speed_mbs = (written / (1024 * 1024)) / elapsed
        _log(
            f"Drive 内网恢复完成 {destination.name}，{written / (1024 * 1024):.1f} MB，"
            f"耗时 {elapsed:.1f}s（{speed_mbs:.0f} MB/s）"
        )

    def _query_upload_offset(self, location: str, size: int) -> tuple[int, dict | None]:
        """Ask Google Drive how many bytes of a resumable upload session have already committed."""
        try:
            with self._open(
                "PUT",
                location,
                body=b"",
                headers={"Content-Range": f"bytes */{size}", "Content-Length": "0"},
                timeout=60,
            ) as response:
                raw = response.read(1024 * 1024)
            return size, json.loads(raw.decode("utf-8")) if raw else {}
        except HTTPError as exc:
            if exc.code == 308:
                header = (exc.headers or {}).get("Range", "") if exc.headers else ""
                match = _RANGE_END_RE.search(header)
                return (int(match.group(1)) + 1 if match else 0), None
            raise

    def store(self, target: str, source: Path, sha256: str, md5: str, size: int) -> None:
        _log(f"上传 Drive 缓存 {target}，共 {size} 字节")
        parent, name = self._parent(target, create=True)
        stale = self._list(name, parent, False)
        metadata = {
            "name": name,
            "parents": [parent],
            "appProperties": {"sha256": sha256, "size": str(size)},
        }
        init = self._open_with_retry(
            "POST",
            f"{DRIVE_UPLOAD}/files?uploadType=resumable&fields=id,size,md5Checksum",
            body=json.dumps(metadata).encode(),
            headers={
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(size),
                "X-Upload-Content-Type": "application/octet-stream",
            },
            timeout=60,
            retries=DRIVE_FETCH_RETRIES,
        )
        with init:
            location = init.headers.get("Location", "")
        if urlsplit(location).hostname != "www.googleapis.com":
            raise WorkerError("drive upload session location is invalid")
        result: dict = {}
        last_report = time.monotonic()
        with source.open("rb") as stream:
            offset = 0
            while offset < size:
                stream.seek(offset)
                chunk = stream.read(min(UPLOAD_CHUNK, size - offset))
                if not chunk:
                    raise WorkerError("unexpected EOF reading weight file for Drive upload")
                end = offset + len(chunk) - 1
                headers = {
                    "Content-Range": f"bytes {offset}-{end}/{size}",
                    "Content-Type": "application/octet-stream",
                }
                advanced = False
                for attempt in range(DRIVE_UPLOAD_RETRIES):
                    try:
                        with self._open(
                            "PUT", location, body=chunk, headers=headers, timeout=300
                        ) as response:
                            raw = response.read(1024 * 1024)
                        if raw:
                            result = json.loads(raw.decode("utf-8"))
                        offset = end + 1
                        advanced = True
                        break
                    except HTTPError as exc:
                        if exc.code == 308:  # chunk accepted (or 0-byte 308 if Range absent)
                            rng = (exc.headers or {}).get("Range", "") if exc.headers else ""
                            match = _RANGE_END_RE.search(rng)
                            if match:
                                offset = int(match.group(1)) + 1
                                advanced = True
                                break
                            # 308 with no Range means 0 bytes committed; fall through to backoff & retry.
                        elif exc.code not in DRIVE_RETRYABLE_CODES or attempt + 1 >= DRIVE_UPLOAD_RETRIES:
                            raise
                    except (URLError, OSError, TimeoutError, http.client.HTTPException):
                        if attempt + 1 >= DRIVE_UPLOAD_RETRIES:
                            raise
                    time.sleep(min(16, 2 ** (attempt + 1)))
                    try:
                        committed, final_payload = self._query_upload_offset(location, size)
                        if final_payload is not None:
                            result = final_payload
                            offset = size
                            advanced = True
                            break
                        if committed > offset:
                            offset = committed
                            advanced = True
                            break
                    except (HTTPError, URLError, OSError, TimeoutError, http.client.HTTPException):
                        pass
                if not advanced:
                    raise WorkerError(f"drive upload stalled at offset {offset}/{size}")
                if time.monotonic() - last_report >= 10:
                    _log(f"Drive 上传 {target}，{offset}/{size} 字节")
                    last_report = time.monotonic()
        if int(result.get("size") or 0) != size or result.get("md5Checksum") != md5:
            raise WorkerError("drive upload verification failed")
        for old in stale:  # replace a stale copy only after the new one is verified
            self._json("PATCH", f"{DRIVE_API}/files/{quote(old['id'])}", {"trashed": True})
        _log(f"Drive 缓存上传完成 {target}")


def _drive_cache(payload: dict, folder_key: str = "folder_id") -> DriveCache | None:
    """Model cache (``folder_id``) or runtime/env cache (``runtime_folder_id``) from the in-memory payload."""
    config = payload.get("drive_cache")
    if config is None:
        return None
    if not isinstance(config, dict):
        raise WorkerError("drive_cache must be an object")
    return DriveCache(config.get("access_token"), config.get(folder_key))


def _check_loras(graph: dict, manifest: dict, user_files: list[dict]) -> None:
    """Fail before any download if every referenced LoRA is not in this job."""
    have = {w.get("target", "").removeprefix("loras/") for w in manifest.get("weight_files") or []}
    have |= {f.get("target") for f in user_files}
    for node in graph.values():
        if isinstance(node, dict) and node.get("class_type") == "LoraLoaderModelOnly":
            name = node.get("inputs", {}).get("lora_name")
            if name not in have:
                raise WorkerError(f"LoRA 文件没有随任务下发：{name}")


def _restore_user_loras(comfy: Path, files: list[dict], cache: DriveCache | None) -> None:
    """The owner's own LoRAs from Drive (``loras/h3``) into models/loras/user/."""
    if cache is None:
        raise WorkerError("自定义 LoRA 需要 Drive 存储")
    loras = (comfy / "models" / "loras").resolve()
    for item in files:
        target = (loras / item["target"]).resolve()
        if loras not in target.parents or not target.name.endswith(".safetensors"):
            raise WorkerError("LoRA target is invalid")
        cache.fetch({"id": item["id"], "size": item["size"], "md5Checksum": item.get("md5Checksum")}, target)


class _DiskBudget:
    """Gate parallel CPU prep downloads against live free disk space to maximize speed without ENOSPC."""

    def __init__(self, path: Path, *, min_free_bytes: int = PREP_MIN_FREE_BYTES):
        self._path = path
        self._min_free = min_free_bytes
        self._cond = threading.Condition()
        self._reserved = 0
        self._active = 0

    @contextlib.contextmanager
    def reserve(self, size_bytes: int | None):
        need = int((size_bytes or 0) * 1.15)
        with self._cond:
            while self._active > 0 and need > 0:
                try:
                    free = shutil.disk_usage(self._path).free
                except OSError:
                    break
                if free - self._reserved >= need + self._min_free:
                    break
                self._cond.wait(timeout=2.0)
            self._active += 1
            self._reserved += need
        try:
            yield
        finally:
            with self._cond:
                self._active = max(0, self._active - 1)
                self._reserved = max(0, self._reserved - need)
                self._cond.notify_all()


def _restore_weights(
    comfy: Path, manifest: dict, timeout: float, cache: DriveCache | None, prep: bool,
    *, wait_for_env: Callable[[], Any] | None = None, pool_dir: Path | None = None,
) -> list[dict]:
    """Bring every reviewed weight file in, four at a time."""
    checked = _validate_weights(manifest)
    models = (comfy / "models").resolve()
    models.mkdir(mode=0o700, parents=True, exist_ok=True)
    if prep and cache is not None:
        for item in checked:
            cache._parent(item["target"], create=True)  # noqa: SLF001

    def drive_entry(item: dict) -> dict:
        if cache is None:
            raise WorkerError("Drive weight import is unavailable: Drive cache is not configured")
        try:
            fields = urlencode({"fields": "id,size,md5Checksum,mimeType,trashed"})
            entry = cache._json("GET", f"{DRIVE_API}/files/{quote(item['drive_file_id'])}?{fields}")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001 - make Drive failures explicit and safe
            raise WorkerError(f"Drive weight metadata unavailable: {_safe_error(exc)[:200]}") from exc
        if (
            entry.get("id") != item["drive_file_id"]
            or entry.get("trashed") is not False
            or not isinstance(entry.get("mimeType"), str)
            or entry.get("mimeType") == FOLDER_MIME
            or int(entry.get("size") or 0) != item["size"]
            or not isinstance(entry.get("md5Checksum"), str)
        ):
            raise WorkerError("Drive weight metadata failed id/trashed/type/size/md5 checks")
        return entry

    def verify_file(path: Path, item: dict) -> tuple[str, str, int]:
        if not path.is_file():
            raise WorkerError("Drive weight download produced no file")
        sha256, md5 = _hash_file(path)
        size = path.stat().st_size
        if sha256 != item["sha256"] or size != item["size"]:
            path.unlink(missing_ok=True)
            raise WorkerError("Drive weight sha256 or size mismatch")
        return sha256, md5, size

    def restore(item: dict, scratch: Path) -> dict:
        started = time.time()
        _log(f"准备模型 {item['target']}，大小 {item.get('size') or '未知'} 字节")
        target = (models / item["target"]).resolve()
        if models not in target.parents:
            raise WorkerError("model target escaped Comfy models directory")
        is_drive = item.get("source") == "drive"
        record = {"target": item["target"], "sha256": item["sha256"]}
        if is_drive:
            record.update(source="drive", drive_file_id=item["drive_file_id"])
        if not prep and pool_dir is not None:
            pooled = _pool_lookup(pool_dir, item["sha256"], item.get("size"))
            if pooled is not None:
                _link_or_copy(pooled, target)
                _log(f"命中本机 SSD 共享权重池 {item['target']}（0 秒硬链接复用）")
                return {**record, "source": "local_ssd", "seconds": 0.0}
        if cache is not None:
            try:
                entry = cache.lookup(item["target"], item["sha256"], item["size"])
                if entry and not is_drive:
                    if prep:
                        _log(f"模型已缓存 {item['target']}")
                        return {**record, "source": "drive", "seconds": round(time.time() - started, 1)}
                    cache.fetch(entry, target)
                    _pool_store(pool_dir, item["sha256"], target)
                    _log(f"模型恢复完成 {item['target']}")
                    return {**record, "source": "drive", "seconds": round(time.time() - started, 1)}
                if entry and is_drive:
                    cache.fetch(entry, target)
                    verify_file(target, item)
                    if prep:
                        target.unlink(missing_ok=True)
                    else:
                        _pool_store(pool_dir, item["sha256"], target)
                    return {**record, "seconds": round(time.time() - started, 1)}
            except Exception as exc:  # noqa: BLE001 - Drive sources never fall back to Hugging Face
                if is_drive:
                    raise WorkerError(f"Drive weight import failed: {_safe_error(exc)[:200]}") from exc
                record["cache_error"] = _safe_error(exc)[:200]
                _log(f"Drive 缓存恢复失败，回退 Hugging Face：{item['target']} ({record['cache_error']})")
                target.unlink(missing_ok=True)
        if is_drive:
            entry = drive_entry(item)
            try:
                cache.fetch(entry, target)  # type: ignore[union-attr]
                sha256, md5, size = verify_file(target, item)
                if prep:
                    cache.store(item["target"], target, sha256, md5, size)  # type: ignore[union-attr]
                    target.unlink(missing_ok=True)
                    record["cache_stored"] = True
                else:
                    _pool_store(pool_dir, item["sha256"], target)
                record["seconds"] = round(time.time() - started, 1)
                return record
            except WorkerError:
                target.unlink(missing_ok=True)
                raise
            except Exception as exc:  # noqa: BLE001 - preserve explicit Drive failure
                target.unlink(missing_ok=True)
                raise WorkerError(f"Drive weight import failed: {_safe_error(exc)[:200]}") from exc
        if wait_for_env is not None:
            wait_for_env()
        try:
            from huggingface_hub import hf_hub_download
        except Exception as exc:
            raise WorkerError("Hugging Face client is unavailable") from exc
        budget_ctx = disk_budget.reserve(item.get("size")) if (prep and disk_budget is not None) else contextlib.nullcontext()
        with budget_ctx:
            item_scratch_cm = (
                tempfile.TemporaryDirectory(prefix="ai-studio-weight-")
                if prep
                else contextlib.nullcontext(str(scratch))
            )
            with item_scratch_cm as work_dir:
                work_path = Path(work_dir)
                try:
                    _log(f"从 Hugging Face 下载 {item['repo_id']}/{item['filename']}")
                    source = Path(
                        hf_hub_download(
                            item["repo_id"], item["filename"], revision=item["revision"], local_dir=str(work_path)
                        )
                    )
                except Exception as exc:
                    raise WorkerError(f"reviewed model download failed: {_safe_error(exc)[:200]}") from exc
                if not source.is_file():
                    raise WorkerError("reviewed model download produced no file")
                _log(f"模型下载完成，校验文件 {item['target']}")
                sha256, md5 = _hash_file(source)
                if sha256 != item["sha256"] or (item["size"] is not None and source.stat().st_size != item["size"]):
                    raise WorkerError("downloaded model sha256 mismatch")
                record.update(source="huggingface")
                if prep:
                    if cache is not None:
                        try:
                            cache.store(item["target"], source, sha256, md5, source.stat().st_size)
                            record["cache_stored"] = True
                        except Exception as exc:  # noqa: BLE001 - reported; the prep job is marked incomplete below
                            err = _safe_error(exc)[:200]
                            _log(f"上传 Drive 缓存失败 {item['target']}：{err}")
                            record.update(cache_stored=False, cache_error=err)
                    source.unlink(missing_ok=True)
                    shutil.rmtree(work_path / ".cache", ignore_errors=True)
                else:
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    shutil.move(str(source), str(target))
                    _pool_store(pool_dir, item["sha256"], target)
        record["seconds"] = round(time.time() - started, 1)
        _log(f"模型准备完成 {item['target']}，耗时 {record['seconds']} 秒")
        return record

    disk_budget = _DiskBudget(models) if prep else None
    if prep:
        # Run up to PREP_MAX_WORKERS concurrently (largest-first LPT order) gated by live disk headroom.
        indexed = sorted(enumerate(checked), key=lambda pair: int(pair[1].get("size") or 0), reverse=True)
        ordered_results: list[dict | None] = [None] * len(checked)
        with ThreadPoolExecutor(max_workers=min(PREP_MAX_WORKERS, max(1, len(indexed)))) as pool:
            futures = [(idx, pool.submit(restore, item, models)) for idx, item in indexed]
            for idx, fut in futures:
                ordered_results[idx] = fut.result()
        return [r for r in ordered_results if r is not None]

    outer_workers = 2 if cache is not None else 4
    indexed = sorted(enumerate(checked), key=lambda pair: int(pair[1].get("size") or 0), reverse=True)
    ordered_results: list[dict | None] = [None] * len(checked)
    with tempfile.TemporaryDirectory(prefix="ai-studio-weight-") as scratch:
        with ThreadPoolExecutor(max_workers=outer_workers) as pool:
            futures = [(idx, pool.submit(restore, item, Path(scratch))) for idx, item in indexed]
            for idx, fut in futures:
                ordered_results[idx] = fut.result()
    return [r for r in ordered_results if r is not None]


def _http_json(url: str, method: str = "GET", body: dict | None = None, timeout: float = 30) -> dict:
    request = Request(
        url, method=method, headers={"Accept": "application/json", "Content-Type": "application/json"}
    )
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urlopen(request, data=data, timeout=timeout) as response:
            raw = response.read(MAX_OUTPUT_BYTES + 1)
    except (HTTPError, URLError, OSError, TimeoutError) as exc:
        raise WorkerError("Comfy local API request failed") from exc
    if len(raw) > MAX_OUTPUT_BYTES:
        raise WorkerError("Comfy API response exceeds output bound")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise WorkerError("Comfy local API returned invalid JSON") from exc
    if not isinstance(value, dict):
        raise WorkerError("Comfy local API returned invalid object")
    return value


_OUTPUT_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif",
    ".mp4": "video/mp4", ".webm": "video/webm",
}
_INPUT_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}$")
MAX_INPUT_BYTES = 20 * 1024 * 1024


def _write_input_files(comfy: Path, snapshot: dict) -> None:
    """Reference images the job ships with go into ComfyUI/input, where LoadImage reads them."""
    folder = comfy / "input"
    folder.mkdir(exist_ok=True)
    for item in snapshot.get("input_files") or []:
        name = item.get("filename") if isinstance(item, dict) else None
        if not isinstance(name, str) or not _INPUT_NAME.fullmatch(name):
            raise WorkerError("input file name is not allowed")
        data = base64.b64decode(item.get("content_b64", ""), validate=True)
        if not data or len(data) > MAX_INPUT_BYTES:
            raise WorkerError("input file is empty or too large")
        (folder / name).write_bytes(data)


def _stream_output(response, target: Path, limit: int) -> int:
    total = 0
    partial = target.with_suffix(target.suffix + '.partial')
    try:
        with partial.open('wb') as output:
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > limit:
                    raise WorkerError('outputs exceed configured bound')
                output.write(chunk)
        partial.replace(target)
        return total
    finally:
        partial.unlink(missing_ok=True)


_LEGACY_GPU_RE = re.compile(r"\b(T4|V100|P100|K80|P4|M60)\b")


def _gpu_supports_fast_attention(gpu_diagnostics: dict | None) -> bool:
    """Return True only when the runtime GPU supports Ampere+ fast attention kernels cleanly."""
    devices = (gpu_diagnostics or {}).get("devices") or []
    names = [str(d.get("name") or "").upper() for d in devices if isinstance(d, dict)]
    for name in names:
        if any(hint in name for hint in _FAST_ATTN_GPU_HINTS):
            return True
    if names and any(_LEGACY_GPU_RE.search(name) for name in names):
        return False
    torch_mod = sys.modules.get("torch")
    if torch_mod is not None:
        try:
            if torch_mod.cuda.is_available():
                major, _minor = torch_mod.cuda.get_device_capability(0)
                return major >= 8
        except Exception:
            return False
    return False


def _detect_comfy_flags(comfy: Path, gpu_diagnostics: dict | None = None) -> list[str]:
    """Choose safe acceleration CLI flags matching GPU VRAM/arch and ComfyUI cli_args support."""
    cli_args = comfy / "comfy" / "cli_args.py"
    if not cli_args.is_file():
        return []
    try:
        cli_text = cli_args.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    def supports(flag: str) -> bool:
        return f'"{flag}"' in cli_text or f"'{flag}'" in cli_text

    devices = (gpu_diagnostics or {}).get("devices") or []
    vram_mib = max((int(d.get("memory_mib") or 0) for d in devices if isinstance(d, dict)), default=0)
    flags: list[str] = []
    if vram_mib >= COMFY_HIGHVRAM_THRESHOLD_MIB and supports("--highvram"):
        flags.append("--highvram")
    if _gpu_supports_fast_attention(gpu_diagnostics):
        if supports("--use-sage-attention") and importlib.util.find_spec("sageattention") is not None:
            flags.append("--use-sage-attention")
        elif supports("--use-ck-attention") and importlib.util.find_spec("comfy_kitchen") is not None:
            flags.append("--use-ck-attention")
    return flags


def _bump_dir_mtimes(root_dir: Path) -> None:
    """Advance directory mtimes so prestarted ComfyUI folder_paths caches notice new files."""
    if not root_dir.is_dir():
        return
    now_ns = time.time_ns()
    for dirpath, _dirnames, _filenames in os.walk(root_dir):
        try:
            st = os.stat(dirpath)
            target_mtime = max(now_ns, st.st_mtime_ns + 1_000_000)
            os.utime(dirpath, ns=(st.st_atime_ns, target_mtime))
        except OSError:
            pass


def _terminate_process_tree(proc: Any, *, timeout: float = 10.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    pid = getattr(proc, "pid", None)
    pgid = None
    if os.name == "posix" and isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and hasattr(os, "killpg"):
        try:
            pgid = os.getpgid(pid)
        except OSError:
            pgid = None
    try:
        if pgid is not None and pgid > 0:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            if pgid is not None and pgid > 0:
                os.killpg(pgid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            proc.kill()


def _stop_prestarted(prestarted: dict[str, Any] | None) -> None:
    if not prestarted:
        return
    _terminate_process_tree(prestarted.get("process"), timeout=5.0)
    log_handle = prestarted.get("log")
    if log_handle is not None:
        try:
            log_handle.close()
        except Exception:
            pass


def _restore_comfy(
    root: Path, payload: dict, manifest: dict, commit: str, nodes: list[dict], timeout: float, stages: _Stages,
) -> tuple[dict, list[dict], dict[str, Any] | None]:
    comfy = root / "ComfyUI"
    pool_dir = root.parent / ".model-cache"
    model_cache = _drive_cache(payload)
    env_cache = _drive_cache(payload, "runtime_folder_id")
    if model_cache is None:
        stages.start("restore_env")
        env = _restore_env(root, commit, timeout, env_cache, build=False, custom_nodes=nodes)
        stages.start("restore_weights")
        return env, _restore_weights(comfy, manifest, timeout, None, prep=False, pool_dir=pool_dir), None

    stages.start("restore_runtime")
    gpu_diagnostics = payload.get("_gpu_diagnostics")
    weights_done = threading.Event()
    prestarted: dict[str, Any] = {}

    def env_and_prestart() -> dict:
        env = _restore_env(root, commit, timeout, env_cache, build=False, custom_nodes=nodes)
        if not weights_done.is_set() and (comfy / "main.py").is_file():
            try:
                (comfy / "models").mkdir(mode=0o700, parents=True, exist_ok=True)
                extra_flags = _detect_comfy_flags(comfy, gpu_diagnostics)
                if extra_flags:
                    _log(f"启用 ComfyUI GPU 加速参数：{' '.join(extra_flags)}")
                _log("环境已就绪，后台并行预启动 ComfyUI（同时继续恢复模型权重）")
                log_handle = (root / "comfy.log").open("ab", buffering=0)
                try:
                    proc = subprocess.Popen(
                        [sys.executable, "-u", "main.py", "--listen", "127.0.0.1", "--port", "8188", *extra_flags],
                        cwd=comfy,
                        stdout=log_handle,
                        stderr=subprocess.STDOUT,
                        shell=False,
                        start_new_session=True,
                    )
                    prestarted.update(process=proc, log=log_handle, extra_flags=extra_flags)
                except Exception:
                    log_handle.close()
                    raise
            except Exception as exc:  # noqa: BLE001 - fall back cleanly to foreground comfy_start
                _log(f"后台预启动 ComfyUI 跳过，稍后正常启动：{_safe_error(exc)[:160]}")
        return env

    # The environment can replace ComfyUI. Keep downloads outside it until both are ready.
    with tempfile.TemporaryDirectory(prefix=".weights-", dir=root) as staging:
        staged = Path(staging)
        with ThreadPoolExecutor(max_workers=1) as pool:
            env_ready = pool.submit(env_and_prestart)
            try:
                weights = _restore_weights(
                    staged, manifest, timeout, model_cache, prep=False, wait_for_env=env_ready.result, pool_dir=pool_dir,
                )
                weights_done.set()
                env = env_ready.result()
                # Both directories are on the same filesystem. Install the files without copying them again.
                shutil.copytree(staged / "models", comfy / "models", dirs_exist_ok=True, copy_function=os.replace)
                _bump_dir_mtimes(comfy / "models")
            except BaseException:
                weights_done.set()
                try:
                    env_ready.result()
                except BaseException:
                    pass
                _stop_prestarted(prestarted)
                raise
    return env, weights, (prestarted or None)


def _run_comfy(root: Path, payload: dict, manifest: dict, graph: dict, stages: _Stages) -> list[dict]:
    commit = manifest.get("comfy_commit", manifest.get("comfy_version"))
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise WorkerError("Comfy workflow must lock a 40-character commit")
    allowlist = manifest.get("node_allowlist")
    if not isinstance(allowlist, list) or not allowlist:
        raise WorkerError("Comfy node allowlist is missing")
    for node in graph.values():
        if not isinstance(node, dict) or node.get("class_type") not in allowlist:
            raise WorkerError("bound graph contains an unreviewed node")
    comfy = root / "ComfyUI"
    user_loras = (payload.get("snapshot") or {}).get("lora_files") or []
    _check_loras(graph, manifest, user_loras)
    timeout = min(float(payload.get("download_timeout_seconds", 600)), 600)
    nodes = _reviewed_custom_nodes(manifest.get("custom_nodes"))
    checked = _validate_weights(manifest)
    h3 = commit.lower() == _H3_REF2V_COMMIT and manifest.get("workflow_key") == "minimax-h3-ref2v"
    selected = _h3_job_weights(graph, checked, user_loras) if h3 else checked
    if len(selected) < len(checked):
        saved_bytes = sum(w["size"] or 0 for w in checked) - sum(w["size"] or 0 for w in selected)
        _log(f"本任务恢复 {len(selected)}/{len(checked)} 个模型文件，跳过 {saved_bytes} 字节")
        manifest = {**manifest, "weight_files": selected}
    # Use the full lock for a warm tree so other modes can reuse shared files safely.
    fingerprint = _warm_fingerprint(commit, nodes, checked)
    prestarted: dict[str, Any] | None = None
    warm_meta: dict[str, Any] = {}
    if _warm_take(root, fingerprint, nodes, selected, allow_missing=h3, meta_out=warm_meta):
        env = {"source": "warm", **({"key": warm_meta["env_key"]} if warm_meta.get("env_key") else {})}
        weights, missing = [], []
        for item in selected:
            if (comfy / "models" / item["target"]).is_file():
                weights.append({"target": item["target"], "sha256": item["sha256"], "source": "warm", "seconds": 0.0})
            else:
                missing.append(item)
    else:
        missing = []
        env, weights, prestarted = _restore_comfy(root, payload, manifest, commit, nodes, timeout, stages)
    try:
        if env.get("source") == "warm":
            if missing:
                _log(f"复用已有环境和 {len(weights)} 个模型文件，补齐 {len(missing)} 个模型文件")
                stages.start("restore_weights")
                weights.extend(_restore_weights(
                    comfy, {**manifest, "weight_files": missing}, timeout, _drive_cache(payload), prep=False,
                    pool_dir=root.parent / ".model-cache",
                ))
            else:
                stages.start("warm_reuse")
        try:
            if user_loras:
                stages.start("restore_loras")
                _restore_user_loras(comfy, user_loras, _drive_cache(payload))
            _write_input_files(comfy, payload.get("snapshot") or {})
            if prestarted:
                _bump_dir_mtimes(comfy / "models")
                _bump_dir_mtimes(comfy / "input")
        except BaseException:
            _stop_prestarted(prestarted)
            raise
        stages.start("comfy_start")

        def _spawn_comfy(flags: list[str], log_handle) -> subprocess.Popen:
            return subprocess.Popen(
                [sys.executable, "-u", "main.py", "--listen", "127.0.0.1", "--port", "8188", *flags],
                cwd=comfy,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                shell=False,
                start_new_session=True,
            )

        process = None
        if prestarted is not None:
            process = prestarted["process"]
            log = prestarted["log"]
            extra_flags = list(prestarted.get("extra_flags") or [])
            prestarted = None
        else:
            log_path = root / "comfy.log"
            log = log_path.open("ab", buffering=0)
            extra_flags = _detect_comfy_flags(comfy, payload.get("_gpu_diagnostics"))
            if extra_flags:
                _log(f"启用 ComfyUI GPU 加速参数：{' '.join(extra_flags)}")
        try:
            if process is None:
                process = _spawn_comfy(extra_flags, log)
            deadline = time.time() + min(float(payload.get("max_runtime_minutes", 10)) * 60, 600 * 60)
            api = "http://127.0.0.1:8188"
            while time.time() < deadline:
                try:
                    _http_json(api + "/system_stats", timeout=5)
                    break
                except WorkerError:
                    if process.poll() is not None:
                        if extra_flags:
                            _log("加速参数启动 ComfyUI 失败，自动回退标准参数重试")
                            extra_flags = []
                            process = _spawn_comfy([], log)
                            continue
                        raise WorkerError("Comfy worker exited during startup")
                    time.sleep(1)
            else:
                raise WorkerError("Comfy worker startup timed out")
            stages.start("sampling")
            queued = _http_json(api + "/prompt", "POST", {"prompt": graph}, timeout=30)
            prompt_id = queued.get("prompt_id")
            if not isinstance(prompt_id, str) or not prompt_id:
                raise WorkerError("Comfy queue did not return a prompt id")
            while time.time() < deadline:
                history = _http_json(api + "/history/" + prompt_id, timeout=30)
                item = history.get(prompt_id)
                if not isinstance(item, dict):
                    time.sleep(2)
                    continue
                status = item.get("status") or {}
                if status.get("status_str") in {"error", "failed"}:
                    detail = ""
                    for message in status.get("messages") or []:
                        if isinstance(message, list) and message and message[0] == "execution_error":
                            data = message[1] if len(message) > 1 and isinstance(message[1], dict) else {}
                            detail = f"{data.get('node_type')}: {data.get('exception_message')}"
                    raise WorkerError(f"Comfy workflow failed: {detail}"[:500])
                if status.get("completed") is not True and not item.get("outputs"):
                    time.sleep(2)
                    continue
                stages.end()
                outputs = []
                total = 0
                output_dir = root / "outputs"
                output_dir.mkdir(mode=0o700, exist_ok=True)
                for node_output in (item.get("outputs") or {}).values():
                    if not isinstance(node_output, dict):
                        continue
                    for category in ("images", "gifs", "videos"):
                        for entry in node_output.get(category, []) or []:
                            if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
                                continue
                            filename = Path(entry["filename"]).name
                            mime = _OUTPUT_MIME.get(Path(filename).suffix.lower())
                            if mime is None:  # SaveVideo reports videos under "images"; judge by extension
                                continue
                            query = urlencode({'filename':filename,'subfolder':entry.get('subfolder',''),'type':entry.get('type','output')})
                            request = Request(
                                api + "/view?" + query, headers={"Accept": "application/octet-stream"}
                            )
                            target = output_dir / filename
                            output_limit = payload.get('_local_artifact_limit', MAX_OUTPUT_BYTES)
                            with urlopen(request, timeout=30) as response:
                                size = _stream_output(response, target, output_limit - total)
                            total += size
                            outputs.append(
                                {
                                    "filename": filename,
                                    "mime": mime,
                                    "path": str(target.relative_to(root)),
                                    "size": size,
                                    "metadata": {
                                        "comfy_commit": commit,
                                        "weights": weights,
                                        "env": env,
                                        "stage_seconds": stages.timings,
                                    },
                                }
                            )
                return outputs
            raise WorkerError("Comfy execution timed out")
        finally:
            _terminate_process_tree(process, timeout=10.0)
            log.close()
    finally:
        active_env_key = env.get("key") if isinstance(env, dict) else None
        _warm_put(root, fingerprint, env_key=active_env_key)  # restore succeeded above, so the tree is reusable even if this job failed later


def _run_prep(root: Path, payload: dict, manifest: dict, stages: _Stages) -> list[dict]:
    """CPU-only cache fill: build the env archive and put every missing weight into Drive. No sampling."""
    commit = manifest.get("comfy_commit", manifest.get("comfy_version"))
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise WorkerError("Comfy workflow must lock a 40-character commit")
    if _drive_cache(payload) is None:
        raise WorkerError("prep needs the Drive cache")
    timeout = min(float(payload.get("download_timeout_seconds", 600)), 600)
    stages.start("prep_env")
    env = _restore_env(root, commit, timeout, _drive_cache(payload, "runtime_folder_id"), build=True,
                       custom_nodes=_reviewed_custom_nodes(manifest.get("custom_nodes")))
    stages.start("prep_weights")
    weights = _restore_weights(root / "ComfyUI", manifest, timeout, _drive_cache(payload), prep=True)
    stages.end()
    failed = [
        f"{item['target']} ({item['cache_error']})" if item.get("cache_error") else item["target"]
        for item in weights
        if item.get("cache_stored") is False
    ]
    if env.get("source") != "drive" and env.get("cache_stored") is not True:
        env_err = env.get("cache_error")
        failed.append(f"env ({env_err})" if env_err else "env")
    if failed:
        raise WorkerError("cache fill incomplete: " + ", ".join(failed))
    report = {
        "env": env,
        "weights": weights,
        "stage_seconds": stages.timings,
        "python": sys.version.split()[0],
        "torch": importlib.metadata.version("torch"),
    }
    path = root / "outputs" / "prep-report.json"
    _atomic_json(path, report)
    return [
        {
            "filename": "prep-report.json",
            "mime": "application/json",
            "path": str(path.relative_to(root)),
            "size": path.stat().st_size,
            "metadata": report,
        }
    ]


def run_job(payload: dict, root: Path, *, artifact_store=None) -> None:
    stages = _Stages(root)
    try:
        _status(root, "running")
        snapshot, manifest, graph = _snapshot(payload)
        diagnostics = None
        if snapshot.get("prep") is not True:
            diagnostics = _probe_gpu()
            if diagnostics:
                _status(root, "running", gpu_diagnostics=diagnostics)
        if snapshot.get("system_smoke") is True:
            if manifest.get("executor") != "cuda-smoke":
                raise WorkerError("system smoke requires the cuda-smoke executor manifest")
            outputs = [run_cuda_smoke(root)]
        elif snapshot.get("prep") is True:
            outputs = _run_prep(root, payload, manifest, stages)
        else:
            local_payload = (
                {
                    **payload,
                    "_gpu_diagnostics": diagnostics,
                    "_local_artifact_limit": min(artifact_store.max_size, 2 * 1024**3),
                }
                if artifact_store is not None
                else {
                    **{k: v for k, v in payload.items() if k != "_local_artifact_limit"},
                    "_gpu_diagnostics": diagnostics,
                }
            )
            outputs = _run_comfy(root, local_payload, manifest, graph, stages)
        if artifact_store is not None:
            artifacts = []
            for item in outputs:
                source = root / item['path']
                if source.is_symlink() or root.resolve() not in source.resolve().parents:
                    raise WorkerError('worker output escaped execution directory')
                artifacts.append(artifact_store.publish_file(
                    payload['owner_id'], payload['execution_id'], source, item['mime']))
            _atomic_json(root / 'meta.json', {'execution_id': payload['execution_id'], 'artifacts': artifacts})
            _status(root, 'completed', artifacts=artifacts, timings=stages.timings)
        else:
            _atomic_json(root / "meta.json", {"execution_id": payload.get("execution_id"), "outputs": outputs})
            _status(root, "completed", outputs=outputs, timings=stages.timings)
    except Exception as exc:  # noqa: BLE001 - worker must persist every failure
        stages.end()
        message = _safe_error(exc)
        log = root / "comfy.log"
        if log.is_file():
            message = (message + " | comfy.log: " + log.read_text("utf-8", "replace")[-500:])[:1400]
        _status(root, "failed", error_code="gpu_worker_failed", error_message=message, timings=stages.timings)


class _MCPManifestStore:
    """Worker-side descriptor writer; media stays on disk for bounded MCP reads."""
    max_size = 2 * 1024**3

    def __init__(self, root):
        self.root = root.resolve()

    def publish_file(self, owner, execution, source, mime):
        import hashlib

        if not owner or not execution or source.is_symlink() or self.root not in source.resolve().parents:
            raise WorkerError('invalid artifact identity or path')
        size = source.stat().st_size
        if not 0 < size <= self.max_size:
            raise WorkerError('artifact size invalid')
        digest = hashlib.sha256()
        with source.open('rb') as file:
            while chunk := file.read(1024**2):
                digest.update(chunk)
        return {'filename': source.name, 'path': str(source.relative_to(self.root)),
            'mime': mime, 'size_bytes': size, 'sha256': digest.hexdigest()}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] == "workbench":
        return _main_workbench_action(argv[1])
    if len(argv) != 1:
        return 2
    payload_path = Path(argv[0]).resolve()
    try:
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise WorkerError("payload must be an object")
        root = Path(payload["execution_dir"]).resolve()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if "drive_cache" in payload:  # keep the Drive token out of files that outlive the worker's read
            payload_path.chmod(0o600)
            _atomic_json(payload_path, {k: v for k, v in payload.items() if k != "drive_cache"})
            payload_path.chmod(0o600)
        artifacts = _MCPManifestStore(root) if payload.get('output_transport') == 'mcp-chunks-v1' else None
        run_job(payload, root, artifact_store=artifacts)
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary is fail-closed
        try:
            root = (
                Path(payload.get("execution_dir", payload_path.parent)).resolve()
                if isinstance(payload, dict)
                else payload_path.parent
            )
            _status(root, "failed", error_code="gpu_worker_bootstrap_failed", error_message=_safe_error(exc))
        except Exception:  # noqa: BLE001 - status persistence must not mask exit code
            return 1
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
