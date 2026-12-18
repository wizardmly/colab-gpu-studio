"""Recoverable executor for the official Google Colab MCP endpoint.

The adapter has no in-memory execution registry.  Colab's execution directory
(status.json, meta.json and output files) is the source of truth, so a process
restart or a lost JSON-RPC response cannot cause a second worker launch.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import re
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from app.security import decrypt_secret

from .colab import _GoogleAdapter
from .google import GoogleService
from .inline_outputs import MAX_INLINE_OUTPUT_BYTES, inline_content
from .runtime_logs import MAX_LOG_BYTES

log = logging.getLogger("studio.mcp")
MCP_ENDPOINT = "https://colaboratory.googleapis.com/mcp"
_RUNTIME = re.compile(r"^runtimes/[a-zA-Z0-9][a-zA-Z0-9._~-]{0,127}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


_NETWORK_ATTEMPTS = 3
_CHUNK = 1024**2
_MIN_CHUNK = 1024
# Legacy inline outputs are base64, plus a bounded allowance for metadata.
_MAX_PROBE = 4 * ((MAX_INLINE_OUTPUT_BYTES + 2) // 3) + 2 * _CHUNK


class MCPError(RuntimeError):
    """Safe Colab MCP adapter failure; upstream bodies are never exposed."""


class MCPPollStopped(MCPError):
    """The current read has lost its claim, binding or time budget."""


# Retries occur below the poll API (including session recovery and tunnel
# transport). Scope the check to this call, never to a reusable executor.
_poll_guard = ContextVar("mcp_poll_guard", default=None)


@contextmanager
def guard_poll(check):
    token = _poll_guard.set(check)
    try:
        check()
        yield
        check()
    finally:
        _poll_guard.reset(token)


def _check_poll(limit=None):
    """Revalidate the binding and cap a blocking wait to the remaining budget."""
    check = _poll_guard.get()
    remaining = check() if check is not None else None
    if remaining is None:
        return limit
    return min(limit, remaining) if limit is not None else remaining


def _poll_http_options(timeout):
    if _poll_guard.get() is None:
        return {}
    return {"timeout": _check_poll(timeout)}


def _retry_wait(seconds):
    time.sleep(_check_poll(seconds))
    _check_poll()


class MCPTruncated(MCPError):
    """Only explicit truncation permits shrinking a read. Never replay inference."""


class MCPTransient(MCPError):
    """Colab answered "unavailable"; every call made here is idempotent, so it is retried."""


class MCPRateLimited(MCPTransient):
    def __init__(self, message: str, headers: Any = None):
        super().__init__(message)
        self.retry_after = 0
        value = (headers or {}).get("retry-after", "").strip()
        try:
            if re.fullmatch(r"[0-9]+", value):
                seconds = float(value)
            else:
                retry_at = parsedate_to_datetime(value)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                seconds = retry_at.timestamp() - time.time()
            if math.isfinite(seconds):
                self.retry_after = max(0, math.ceil(seconds))
        except (ValueError, OverflowError, TypeError, OSError):
            pass


class MCPSessionMissing(MCPError):
    """The remote session must be recreated on its existing runtime."""


_SESSION_MISSING = re.compile(r"session[^\n]{0,100}(?:not found|does not exist|expired)", re.I)
_TRANSIENT = re.compile(r"unavailable|\b503\b|deadline|timed? ?out|temporar", re.I)
_SECRET = re.compile(r"(ya29\.[\w.-]+|Bearer\s+\S+|[A-Za-z0-9_-]{40,})")


def _error_detail(result: dict) -> str:
    """Secret-redacted, truncated reason from a failed tool result; goes to the backend log only."""
    parts = [result.get("executionError")]
    parts += [c.get("text") for c in result.get("content", []) if isinstance(c, dict)]
    text = " ".join(p if isinstance(p, str) else json.dumps(p) for p in parts if p)
    return _SECRET.sub("***", text).strip()[:300]


def _uuid4(value: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise MCPError("execution_id必须是UUID4") from exc
    if parsed.version != 4:
        raise MCPError("execution_id必须是UUID4")
    return str(parsed)


def _b64_json(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return base64.b64encode(raw).decode("ascii")


def build_bootstrap_code(execution_id: str, payload: dict, worker_source: str | None = None) -> str:
    """Return the one trusted code string accepted by ``execute_code``.

    Caller data is transported as base64 JSON, never interpolated as Python.
    The worker source is the checked-in runtime_worker.py, not user supplied
    code.  The O_EXCL lock and marker make repeated starts harmless.
    """
    execution_id = _uuid4(execution_id)
    if not isinstance(payload, dict):
        raise MCPError("worker payload必须是对象")
    if worker_source is None:
        worker_source = Path(__file__).with_name("runtime_worker.py").read_text(encoding="utf-8")
    if not isinstance(worker_source, str) or not worker_source:
        raise MCPError("trusted worker source is unavailable")
    source_b64 = base64.b64encode(worker_source.encode("utf-8")).decode("ascii")
    payload_b64 = _b64_json(payload)
    execution_literal = repr(execution_id)
    return f"""# Colab GPU Studio fixed trusted bootstrap; no caller Python is executed.
import base64 as _base64
import json as _json
import os as _os
from pathlib import Path as _Path
import subprocess as _subprocess
import sys as _sys

_execution_id = {execution_literal}
_root = _Path("/content/ai-studio")
_dir = _root / _execution_id
if _dir.resolve() != _dir.absolute() or (_root / (".retired-" + _execution_id)).exists():
    raise ValueError("unsafe or retired execution")
_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
_lock = _dir / ".worker.lock"
_marker = _dir / "marker.json"
_status = _dir / "status.json"
_worker = _dir / "runtime_worker.py"
_payload = _dir / "payload.json"
_log = _dir / "worker.log"
_result = {{"execution_id": _execution_id, "directory": str(_dir), "started": False, "existing": False}}
if _marker.exists():
    _result["existing"] = True
elif _status.exists() or _lock.exists():
    _result["existing"] = True
else:
    try:
        # mode=x maps to an O_EXCL|O_CREAT exclusive lock.
        _lock.open("x").close()
    except FileExistsError:
        _result["existing"] = True
    else:
        _worker.write_bytes(_base64.b64decode({source_b64!r}))
        _payload.touch(mode=0o600, exist_ok=False)
        _payload.write_bytes(_base64.b64decode({payload_b64!r}))
        _marker.write_text(_json.dumps({{"execution_id": _execution_id, "state": "reserved"}}, sort_keys=True), encoding="utf-8")
        _tmp = _dir / "tmp"
        _tmp.mkdir(mode=0o700)
        _log_handle = _log.open("ab")
        _proc = _subprocess.Popen([_sys.executable, "-u", str(_worker), str(_payload)], cwd=str(_dir),
                                  stdin=_subprocess.DEVNULL, stdout=_log_handle, stderr=_subprocess.STDOUT,
                                  env=dict(_os.environ, AI_STUDIO_EXECUTION=_execution_id, TMPDIR=str(_tmp)),
                                  shell=False, start_new_session=True)
        _log_handle.close()
        _marker.write_text(_json.dumps({{"execution_id": _execution_id, "state": "launched", "pid": _proc.pid}}, sort_keys=True), encoding="utf-8")
        _result.update({{"started": True, "pid": _proc.pid}})
print(_json.dumps(_result, separators=(",", ":")))
"""


def _cleanup_scope(execution_id: str) -> str:
    eid = _uuid4(execution_id)
    return f"""import json, os, signal, time, shutil
from pathlib import Path
_eid = {eid!r}
_base = Path('/content/ai-studio')
_dir = _base / _eid
if _dir.resolve() != _dir.absolute():
    raise ValueError('unsafe execution path')
_marker = _dir / 'marker.json'
if _marker.is_symlink() or (_marker.exists() and json.loads(_marker.read_text()).get('execution_id') != _eid):
    raise ValueError('wrong execution')
# Fence delayed bootstrap replays even after removing the execution directory.
_base.mkdir(mode=0o700, parents=True, exist_ok=True)
_retired = _base / ('.retired-' + _eid)
if _retired.is_symlink():
    raise ValueError('unsafe retirement marker')
_retired.touch(mode=0o600)
_tag = ('AI_STUDIO_EXECUTION=' + _eid).encode()
def _owned(p):
    try:
        return _tag in (p / 'environ').read_bytes().split(bytes([0]))
    except (ProcessLookupError, FileNotFoundError):
        return False
    except PermissionError:
        if p.exists() and p.stat().st_uid == os.getuid():
            raise
        return False
def _members():
    return [p for p in Path('/proc').glob('[0-9]*') if _owned(p)]
"""


def build_cancel_code(execution_id: str) -> str:
    """Signal tagged descendants only. Never interrupt a shared HTTP endpoint."""
    return _cleanup_scope(execution_id) + """
for _sig in (signal.SIGTERM, signal.SIGKILL):
    for _p in _members():
        try:
            _fd = os.pidfd_open(int(_p.name))
            try:
                if _owned(_p):
                    signal.pidfd_send_signal(_fd, _sig)
            finally:
                os.close(_fd)
        except ProcessLookupError:
            pass
    for _ in range(30):
        if not _members():
            break
        time.sleep(.1)
print(json.dumps({'execution_id': _eid, 'cancelled': not _members()}))
"""


def build_purge_code(execution_id: str) -> str:
    return _cleanup_scope(execution_id) + """
_ok = not _members()
if _ok and _dir.exists():
    try:
        shutil.rmtree(_dir)
    except OSError:
        _ok = False
print(json.dumps({'execution_id': _eid, 'purged': _ok and not os.path.lexists(_dir) and not _members()}))
"""


def build_poll_code(execution_id: str, *, logs: bool = True, window: tuple[int, int] | None = None) -> str:
    """Return a read-only status reader with a separate bound for legacy inline outputs."""
    execution_id = _uuid4(execution_id)
    encoded = base64.b64encode(execution_id.encode()).decode("ascii")
    code = f"""# Colab GPU Studio fixed read-only recovery probe.
import base64 as _base64
import json as _json
import time as _time
from pathlib import Path as _Path

_execution_id = _base64.b64decode({encoded!r}).decode("ascii")
_dir = _Path(r"/content/ai-studio") / _execution_id
_status_path = _dir / "status.json"
_meta_path = _dir / "meta.json"
if _dir.resolve() != _dir.absolute() or any(p.is_symlink() for p in (
        _status_path, _meta_path, _dir / "marker.json", _dir / "result.json")):
    raise ValueError("unsafe status path")
_limit = {MAX_INLINE_OUTPUT_BYTES}
_result = {{"execution_id": _execution_id, "state": "running", "outputs": []}}
_status = _json.loads(_status_path.read_text(encoding="utf-8")) if _status_path.exists() else {{}}
if not isinstance(_status, dict):
    _status = {{}}
if not _status:
    _result["marker"] = (_dir / "marker.json").exists()
if _status.get("state", "running") in ("running", "starting", "reserved"):
    _marker_path = _dir / 'marker.json'
    if _marker_path.is_file():
        _pid = _json.loads(_marker_path.read_text()).get('pid')
        if type(_pid) is int and _pid > 0:
            import os as _os
            try:
                if _os.name == "nt":  # os.kill(pid, 0) terminates a process on Windows.
                    import _winapi
                    _process = _winapi.OpenProcess(0x00100000, False, _pid)
                    try:
                        _dead = _winapi.WaitForSingleObject(_process, 0) == _winapi.WAIT_OBJECT_0
                    finally:
                        _winapi.CloseHandle(_process)
                else:
                    _os.kill(_pid, 0)
                    _proc = _Path('/proc')
                    _stat = _proc / str(_pid) / 'stat'
                    _dead = _proc.is_dir() and _stat.read_text().rsplit(')', 1)[1].split()[0] == 'Z'
            except (FileNotFoundError, ProcessLookupError):
                _dead = True
            except OSError as _error:
                _dead = getattr(_error, 'winerror', None) == 87
            if _dead:
                # The worker can publish its terminal status between the first read and exit.
                for _path in (_status_path, _dir / "result.json"):
                    if _path.is_file():
                        _latest = _json.loads(_path.read_text(encoding="utf-8"))
                        if isinstance(_latest, dict) and _latest.get("state") in ("completed", "failed", "cancelled"):
                            _status = _latest
                            break
                else:
                    _status.update({{'state':'failed', 'error_code':'gpu_worker_exited',
                        'error_message':'Worker process exited before completion'}})
if _status:
    _result.update({{key: _status.get(key) for key in ("state", "error_code", "error_message", "stage", "timings", "stage_started", "gpu_diagnostics", "warmup") if key in _status}})
if _result.get("state") == "completed" and _meta_path.exists():
    _meta = _json.loads(_meta_path.read_text(encoding="utf-8"))
    if not isinstance(_meta, dict) or _meta.get("execution_id", _execution_id) != _execution_id:
        raise ValueError("metadata identity mismatch")
    _artifacts = _meta.get("artifacts") if isinstance(_meta, dict) else None
    if isinstance(_artifacts, list):
        if len(_artifacts) > 100 or len(_json.dumps(_artifacts)) > 1048576:
            raise ValueError("artifact metadata exceeds limit")
        _result["artifacts"] = _artifacts
    _total = 0
    for _item in (_meta.get("outputs", []) if isinstance(_meta, dict) and _artifacts is None else []):
        if not isinstance(_item, dict):
            continue
        _relative = _item.get("path")
        if not isinstance(_relative, str):
            continue
        _file = (_dir / _relative).resolve()
        if _dir.resolve() not in _file.parents or not _file.is_file():
            continue
        _size = _file.stat().st_size
        if _size > _limit or _total + _size > _limit:
            _result = {{"execution_id": _execution_id, "state": "failed", "error_code": "gpu_output_too_large", "error_message": "inline output exceeds 16 MiB"}}
            break
        with _file.open("rb") as _stream:
            _content = _stream.read(_size + 1)
        if len(_content) != _size:
            raise ValueError("inline output size changed")
        _total += len(_content)
        _result.setdefault("outputs", []).append({{**_item, "content": _base64.b64encode(_content).decode("ascii"), "content_encoding": "base64"}})
"""
    if logs and window is None:
        code += f"""_logs = {{"collected_at": _time.time()}}
for _name, _filename in (("worker", "worker.log"), ("comfyui", "comfy.log")):
    _log_path = _dir / _filename
    try:
        if _log_path.is_symlink():
            continue
        with _log_path.open("rb") as _stream:
            _size = _stream.seek(0, 2)
            _stream.seek(max(0, _size - {MAX_LOG_BYTES}))
            _raw = _stream.read({MAX_LOG_BYTES})
        if _size > {MAX_LOG_BYTES}:
            _raw = _raw.partition(b"\\n")[2]
        _logs[_name] = _raw.decode("utf-8", "replace")
    except OSError:
        pass
_result["runtime_logs"] = _logs
"""
    if window is None:
        return code + 'print(_json.dumps(_result, separators=(",", ":")))'
    offset, size = window
    if type(offset) is not int or not 0 <= offset < _MAX_PROBE or type(size) is not int or not 0 < size <= _CHUNK:
        raise MCPError("invalid status window")
    return code + f"""import hashlib as _hashlib
_raw = _json.dumps(_result, sort_keys=True, separators=(",", ":")).encode()
if len(_raw) > {_MAX_PROBE}:
    raise ValueError("status exceeds limit")
print(_json.dumps(dict(execution_id=_execution_id, offset={offset}, total=len(_raw),
    sha256=_hashlib.sha256(_raw).hexdigest(),
    content=_base64.b64encode(_raw[{offset}:{offset+size}]).decode())))
"""


def build_chunk_code(execution_id: str, index: int, offset: int, size: int = _CHUNK) -> str:
    execution_id = _uuid4(execution_id)
    if (type(index) is not int or not 0 <= index < 100 or type(offset) is not int
            or not 0 <= offset <= 2*1024**3 or type(size) is not int or not 0 < size <= _CHUNK):
        raise MCPError('invalid chunk request')
    return f"""# Trusted bounded artifact reader; no caller paths.
import base64 as _b
import json as _j
from pathlib import Path as _P
_e = {execution_id!r}
_root = _P('/content/ai-studio') / _e
if _root.resolve() != _root.absolute() or (_root / 'meta.json').is_symlink():
    raise ValueError('unsafe manifest path')
_meta = _j.loads((_root / 'meta.json').read_text())
if _meta.get('execution_id') != _e:
    raise ValueError('execution mismatch')
_item = _meta['artifacts'][{index}]
_path = (_root / _item['path']).resolve()
if _root not in _path.parents or not _path.is_file():
    raise ValueError('artifact path escaped')
if 'size_bytes' in _item and _path.stat().st_size != _item['size_bytes']:
    raise ValueError('artifact length changed')
with _path.open('rb') as _f:
    _f.seek({offset})
    _chunk = _f.read({size})
print(_j.dumps({{'execution_id': _e, 'offset': {offset}, 'content': _b.b64encode(_chunk).decode()}}))
"""


def _read_window(read, stage, eid, offset, size, total=None):
    while True:
        try:
            reply = read(size)
            break
        except MCPTruncated:
            log.warning("Colab truncated stage=%s offset=%d bytes=%d", stage, offset, size)
            if total is not None:
                size = min(size, total - offset)
            if size <= _MIN_CHUNK:
                raise MCPTruncated(f"Colab {stage} truncated at minimum window") from None
            size = max(_MIN_CHUNK, size // 2)
    if (not isinstance(reply, dict) or reply.get("execution_id") != eid
            or type(reply.get("offset")) is not int or reply["offset"] != offset):
        raise MCPError(f"{stage} chunk identity mismatch")
    if total is None:
        total = reply.get("total")
        if type(total) is not int or not 0 < total <= _MAX_PROBE:
            raise MCPError("invalid status size")
    length = min(size, total - offset)
    content = reply.get("content")
    if length <= 0 or not isinstance(content, str) or len(content) != 4 * ((length + 2) // 3):
        raise MCPError(f"{stage} chunk size invalid")
    try:
        chunk = base64.b64decode(content, validate=True)
    except ValueError as exc:
        raise MCPError(f"{stage} chunk encoding invalid") from exc
    if len(chunk) != length:
        raise MCPError(f"{stage} chunk size invalid")
    return chunk, size, reply


def _walk(value: Any):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


class MCPGPUExecutor(_GoogleAdapter):
    is_mock = False

    def __init__(
        self,
        store,
        owner_id: str,
        *,
        account_id: str | None = None,
        google: GoogleService | None = None,
        client: httpx.Client | None = None,
        endpoint: str = MCP_ENDPOINT,
        timeout: float = 30.0,
        artifact_store=None,
    ):
        if store is None or not owner_id:
            raise MCPError("MCPGPUExecutor需要Repository和owner_id")
        self.artifact_store = artifact_store
        self.store = store
        self.lease_owner_id = owner_id
        self.owner_id, self.account_id = owner_id, account_id
        cred_owner = None
        if google is None:
            from app.users import credential_owner_for_account

            cred_owner = credential_owner_for_account(store, owner_id, account_id)
        super().__init__(client, timeout, google, cred_owner)
        self.endpoint = endpoint.rstrip("/")
        if self.endpoint != MCP_ENDPOINT:
            # Tests may inject a MockTransport endpoint, but production code must
            # not turn this adapter into an arbitrary outbound proxy.
            parsed = httpx.URL(self.endpoint)
            if parsed.scheme != "https" or not parsed.host:
                raise MCPError("Colab MCP endpoint未验证")

    @classmethod
    def from_environment(cls, store=None, owner_id=None, **kwargs):
        return cls(store, owner_id, **kwargs)

    def _rpc(self, method: str, params: dict) -> Any:
        token = self.google.access_token("colab")
        request_id = str(uuid.uuid4())
        body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/json,text/event-stream",
            "Content-Type": "application/json",
        }
        # Every call made here is safe to repeat (create_session has a fixed session id,
        # execute_code has an execution id, status probes only read), so a dropped or
        # timed-out connection is retried a few times instead of killing a running job.
        for attempt in range(_NETWORK_ATTEMPTS):
            try:
                response = self.client.post(
                    self.endpoint, json=body, headers=headers, **_poll_http_options(self.timeout)
                )
                break
            except httpx.TransportError as exc:
                if attempt == _NETWORK_ATTEMPTS - 1:
                    raise MCPTransient(f"Colab MCP网络请求失败（{type(exc).__name__}，已重试{attempt}次）") from exc
                _retry_wait(2 * (attempt + 1))
            except httpx.HTTPError as exc:
                raise MCPError(f"Colab MCP网络请求失败（{type(exc).__name__}）") from exc
        tool = params.get("name")
        if response.status_code == 429:
            raise MCPRateLimited("Colab MCP 请求限流（HTTP 429）", response.headers)
        if response.status_code == 404 and tool == "execute_code":
            raise MCPSessionMissing("Colab MCP 会话不可用")
        if response.status_code in {408, 500, 502, 503, 504}:
            raise MCPTransient(f'Colab MCP temporarily unavailable (HTTP {response.status_code})')
        if response.status_code < 200 or response.status_code >= 300:
            raise MCPError(f"Colab MCP请求失败（HTTP {response.status_code}）")
        envelope = self._parse_response(response)
        if not isinstance(envelope, dict):
            raise MCPError("Colab MCP响应格式无效")
        if envelope.get("error"):
            error = envelope['error']
            message = error.get('message', '') if isinstance(error, dict) else ''
            code = error.get('code') if isinstance(error, dict) else None
            if type(code) is int and code == 429:
                raise MCPRateLimited("Colab MCP 请求限流（RPC 429）", response.headers)
            # Protocol/authorization failures are permanent, even if text happens
            # to contain a transient phrase. Never echo upstream messages.
            if code not in (-32700, -32600, -32601, -32602, 401, 403) and isinstance(message, str):
                permanent = re.search(r'permission|unauthori|forbidden|invalid|denied', message, re.I)
                if not permanent and tool == "execute_code" and (code == 404 or _SESSION_MISSING.search(message)):
                    raise MCPSessionMissing("Colab MCP 会话不可用")
                if not permanent and _TRANSIENT.search(message):
                    raise MCPTransient('Colab MCP temporary RPC failure')
            raise MCPError("Colab MCP工具调用失败")
        return envelope.get("result")

    @staticmethod
    def _parse_response(response: httpx.Response) -> dict:
        content_type = response.headers.get("content-type", "").lower()
        if "text/event-stream" not in content_type:
            try:
                value = response.json()
            except (ValueError, json.JSONDecodeError) as exc:
                raise MCPError("Colab MCP JSON响应无效") from exc
            if isinstance(value, dict):
                return value
            raise MCPError("Colab MCP JSON响应不是对象")
        found = None
        for line in response.text.splitlines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                candidate = json.loads(data)
            except json.JSONDecodeError as exc:
                raise MCPError("Colab MCP SSE响应无效") from exc
            if isinstance(candidate, dict) and ("result" in candidate or "error" in candidate):
                found = candidate
        if found is None:
            raise MCPError("Colab MCP SSE响应为空")
        return found

    @staticmethod
    def _tool_value(result: Any) -> Any:
        if not isinstance(result, dict):
            raise MCPError("Colab MCP工具返回无效结构")
        nested = result.get("structuredContent")
        if isinstance(nested, dict) and (nested.get("executionError") or nested.get("isError")):
            return MCPGPUExecutor._tool_value(nested)
        if result.get("isError") or result.get("executionError"):
            detail = _error_detail(result)
            if result.get("isError") and not result.get("executionError") and _SESSION_MISSING.search(detail):
                raise MCPSessionMissing("Colab MCP 会话不可用")
            error = MCPTransient if _TRANSIENT.search(detail) else MCPError
            log.warning("Colab tool failure category=%s", error.__name__)
            raise error("Colab fixed execution failed")
        flag = result.get("outputTruncated", False)
        if isinstance(flag, str):
            flag = flag.strip().lower()
        if type(flag) not in (str, bool, int) or flag not in (False, True, "false", "true", "0", "1"):
            raise MCPError("invalid Colab truncation flag")
        if flag in (True, "true", "1"):
            raise MCPTruncated("Colab text transfer truncated")
        if isinstance(result.get("structuredContent"), dict):
            return MCPGPUExecutor._tool_value(result["structuredContent"])
        if "stdout" in result:
            text = result.get("stdout", "")
            if not isinstance(text, str):
                raise MCPError("Colab stdout结构无效")
            try:
                value = json.loads(text.rstrip().rsplit("\n", 1)[-1])
            except json.JSONDecodeError as exc:
                raise MCPError("固定执行程序没有返回完整JSON状态") from exc
            if isinstance(value, dict):
                return value
            raise MCPError("固定执行程序没有返回完整JSON状态")
        if isinstance(result.get("content"), list):
            for item in result.get("content", []):
                if (
                    isinstance(item, dict)
                    and item.get("type") == "text"
                    and isinstance(item.get("text"), str)
                ):
                    try:
                        return MCPGPUExecutor._tool_value(json.loads(item["text"]))
                    except json.JSONDecodeError:
                        continue
            raise MCPError("MCP工具没有返回可校验的JSON内容")
        return result

    def _tool(self, name: str, arguments: dict) -> Any:
        for attempt in range(_NETWORK_ATTEMPTS):
            try:
                return self._tool_value(self._rpc("tools/call", {"name": name, "arguments": arguments}))
            except MCPRateLimited:
                raise  # The scheduler owns the cooldown, including Retry-After.
            except MCPTransient:
                if attempt == _NETWORK_ATTEMPTS - 1:
                    raise
                _retry_wait(3 * (attempt + 1))

    def _runtime_lease(self, handle: dict) -> dict | None:
        if not isinstance(handle, dict) or handle.get("owner_id") != self.owner_id:
            return None
        runtime_id = handle.get("runtime_id")
        if not runtime_id and isinstance(handle.get("runtime_name"), str) and handle["runtime_name"].startswith("runtimes/"):
            runtime_id = handle["runtime_name"].split("/", 1)[1]
        if not runtime_id or not hasattr(self.store, "list"):
            return None
        req_id = handle.get("request_id")
        job_id = handle.get("owner_job_id") or handle.get("job_id")
        for lease in self.store.list("leases", self.owner_id):
            if lease.get("runtime_id") != runtime_id:
                continue
            if req_id and lease.get("request_id") != req_id:
                continue
            if job_id and lease.get("owner_job_id") != job_id:
                continue
            if self.account_id is not None and lease.get("account_id") not in (None, self.account_id):
                continue
            if lease.get("state") == "deleted":
                continue
            if lease.get("shared_keepalive") and (
                lease.get("handle") != handle or lease.get("account_id") != self.account_id
                or handle.get("runtime_name") != "runtimes/" + runtime_id
            ):
                raise MCPError("Colab shared lease mismatch")
            return lease
        if req_id and job_id:
            raise MCPError("Colab lease no longer bound")
        return None

    @staticmethod
    def _ws_pack_default(msg: dict) -> bytes:
        body = json.dumps(msg, default=str).encode("utf-8")
        # Jupyter's default protocol needs at least two buffers (json + zero-length
        # padding), otherwise strict servers reject the frame before reading it.
        buffers = [body, b""]
        nbufs = len(buffers)
        offsets = [4 * (nbufs + 1)]
        for index in range(nbufs - 1):
            offsets.append(offsets[-1] + len(buffers[index]))
        frame = bytearray(offsets[-1] + len(buffers[-1]))
        frame[0:4] = nbufs.to_bytes(4, "big")
        for index, offset in enumerate(offsets):
            start = 4 * (index + 1)
            frame[start : start + 4] = offset.to_bytes(4, "big")
        for index, buffer in enumerate(buffers):
            start = offsets[index]
            frame[start : start + len(buffer)] = buffer
        return bytes(frame)

    @staticmethod
    def _ws_unpack_default(raw: str | bytes) -> dict:
        if isinstance(raw, str):
            return json.loads(raw)
        nbufs = int.from_bytes(raw[:4], "big")
        if nbufs < 1:
            raise ValueError("invalid jupyter ws frame")
        offsets = [int.from_bytes(raw[4 * (i + 1) : 4 * (i + 2)], "big") for i in range(nbufs)]
        json_stop = offsets[1] if nbufs > 1 else len(raw)
        return json.loads(raw[offsets[0] : json_stop].decode("utf-8"))

    def _refresh_tunnel_proxy(self, lease: dict) -> tuple[str, str]:
        from .colab import GoogleColabProvider

        if lease.get("shared_keepalive"):
            # A valid cached token says nothing about the current tenant.
            # Revalidate the binding before any kernel or WebSocket request.
            with GoogleColabProvider(
                self.store, self.owner_id, account_id=self.account_id or lease.get("account_id"),
                client=self.client, google=self.google,
            ) as provider:
                info = provider.connection_info(lease["handle"])
            return info["url"], info["token"]
        lease = self.store.get("leases", lease["id"], self.owner_id) or lease
        url = lease.get("proxy_url")
        enc_tok = lease.get("encrypted_proxy_token")
        exp = float(lease.get("proxy_token_expires_at") or 0)
        if url and enc_tok and (exp == 0 or exp > time.time() + 120):
            return str(url).rstrip("/"), decrypt_secret(enc_tok)
        with GoogleColabProvider(
            self.store,
            self.owner_id,
            account_id=self.account_id or lease.get("account_id"),
            client=self.client,
            google=self.google,
        ) as provider:
            matched = provider._sync_tunnel_lease(lease)
        if matched is None:
            raise MCPError("Colab 隧道运行时已释放或不存在")
        fresh = self.store.get("leases", lease["id"], self.owner_id) or lease
        url = fresh.get("proxy_url")
        enc_tok = fresh.get("encrypted_proxy_token")
        if not url or not enc_tok:
            raise MCPError("Colab 隧道代理凭据缺失")
        return str(url).rstrip("/"), decrypt_secret(enc_tok)

    def _execute_tunnel_code(self, lease: dict, code: str) -> dict:
        from websockets.sync.client import connect as ws_connect

        proxy_url, proxy_token = self._refresh_tunnel_proxy(lease)
        auth_params = {"colab-runtime-proxy-token": proxy_token, "authuser": "0"}
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Colab-Client-Agent": "colab-cli",
            "X-Colab-Runtime-Proxy-Token": proxy_token,
        }
        kernel_id = lease.get("kernel_id")
        try:
            if kernel_id:
                r = self.client.get(
                    f"{proxy_url}/api/kernels/{kernel_id}", headers=headers, params=auth_params,
                    **_poll_http_options(self.timeout),
                )
                if r.status_code == 404:
                    kernel_id = None
                elif r.status_code >= 400:
                    if r.status_code == 429:
                        raise MCPRateLimited("Colab Kernel 状态查询限流（HTTP 429）", r.headers)
                    if r.status_code in (401, 403):
                        self.store.update("leases", lease["id"], {"proxy_token_expires_at": 1}, self.owner_id)
                    raise MCPTransient(f"Colab kernel inspect HTTP {r.status_code}")
            if not kernel_id:
                rk = self.client.get(
                    f"{proxy_url}/api/kernels", headers=headers, params=auth_params,
                    **_poll_http_options(self.timeout),
                )
                if rk.status_code >= 400:
                    if rk.status_code == 429:
                        raise MCPRateLimited("Colab Kernel 列表查询限流（HTTP 429）", rk.headers)
                    if rk.status_code in (401, 403):
                        self.store.update("leases", lease["id"], {"proxy_token_expires_at": 1}, self.owner_id)
                    raise MCPTransient(f"Colab kernel list HTTP {rk.status_code}")
                existing = rk.json()
                if isinstance(existing, list) and existing:
                    kernel_id = existing[0].get("id")
                else:
                    rc = self.client.post(
                        f"{proxy_url}/api/kernels", json={"name": "python3"}, headers=headers, params=auth_params,
                        **_poll_http_options(self.timeout),
                    )
                    if rc.status_code >= 400:
                        if rc.status_code == 429:
                            raise MCPRateLimited("Colab Kernel 启动限流（HTTP 429）", rc.headers)
                        if rc.status_code in (401, 403):
                            self.store.update("leases", lease["id"], {"proxy_token_expires_at": 1}, self.owner_id)
                        raise MCPTransient(f"Colab kernel start HTTP {rc.status_code}")
                    kernel_id = rc.json().get("id")
                if not isinstance(kernel_id, str) or not kernel_id:
                    raise MCPError("Colab 隧道未能创建 Jupyter Kernel")
                _check_poll()
                self.store.update("leases", lease["id"], {"kernel_id": kernel_id}, self.owner_id)
        except httpx.HTTPError as exc:
            raise MCPTransient(f"Colab kernel HTTP error ({type(exc).__name__})") from exc

        ws_base = re.sub(r"^http", "ws", proxy_url, count=1)
        session_id = uuid.uuid4().hex
        msg_id = uuid.uuid4().hex
        query = urlencode({**auth_params, "session_id": session_id})
        ws_url = f"{ws_base}/api/kernels/{kernel_id}/channels?{query}"
        req_msg = {
            "header": {
                "msg_id": msg_id,
                "username": "studio",
                "session": session_id,
                "date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "msg_type": "execute_request",
                "version": "5.3",
            },
            "parent_header": {},
            "metadata": {},
            "content": {
                "code": code,
                "silent": False,
                "store_history": False,
                "user_expressions": {},
                "allow_stdin": False,
                "stop_on_error": True,
            },
            "channel": "shell",
        }
        stdout_parts: list[str] = []
        error_info: dict | None = None
        reply_seen = False
        idle_seen = False
        deadline = time.monotonic() + _check_poll(self.timeout)
        try:
            with ws_connect(
                ws_url,
                additional_headers={
                    "X-Colab-Client-Agent": "colab-cli",
                    "X-Colab-Runtime-Proxy-Token": proxy_token,
                },
                open_timeout=_check_poll(min(15.0, self.timeout)),
                close_timeout=5.0,
                max_size=32 * 1024 * 1024,
            ) as ws:
                _check_poll()
                ws.send(self._ws_pack_default(req_msg))
                while time.monotonic() < deadline:
                    remaining = max(0.5, deadline - time.monotonic())
                    raw = ws.recv(timeout=remaining)
                    msg = self._ws_unpack_default(raw)
                    if (msg.get("parent_header") or {}).get("msg_id") != msg_id:
                        continue
                    mtype = (msg.get("header") or {}).get("msg_type") or msg.get("msg_type")
                    content = msg.get("content") or {}
                    if mtype == "stream":
                        if content.get("name") == "stdout":
                            stdout_parts.append(str(content.get("text") or ""))
                    elif mtype in ("execute_result", "display_data"):
                        plain = (content.get("data") or {}).get("text/plain")
                        if isinstance(plain, str):
                            stdout_parts.append(plain + "\n")
                    elif mtype == "error":
                        error_info = {
                            "name": content.get("ename") or "ExecutionError",
                            "value": content.get("evalue") or "",
                        }
                    elif mtype == "execute_reply":
                        reply_seen = True
                        if content.get("status") == "error" and error_info is None:
                            error_info = {
                                "name": content.get("ename") or "ExecutionError",
                                "value": content.get("evalue") or "",
                            }
                    elif mtype == "status" and content.get("execution_state") == "idle":
                        idle_seen = True
                    if reply_seen and idle_seen:
                        break
        except TimeoutError as exc:
            raise MCPTransient("Colab 隧道 Kernel 执行超时") from exc
        except Exception as exc:
            if isinstance(exc, (MCPError, MCPTransient)):
                raise
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 429:
                raise MCPRateLimited("Colab 隧道连接限流（HTTP 429）", exc.response.headers) from exc
            if type(status) is int:
                if status in (401, 403):
                    self.store.update("leases", lease["id"], {"proxy_token_expires_at": 1}, self.owner_id)
                raise MCPTransient(f"Colab 隧道 WebSocket 建立失败（HTTP {status}）") from exc
            raise MCPTransient(f"Colab 隧道 WebSocket 异常（{type(exc).__name__}）") from exc
        if error_info is not None:
            return {"isError": True, "executionError": error_info, "stdout": "".join(stdout_parts)}
        return {"stdout": "".join(stdout_parts)}

    @staticmethod
    def _cached_session(lease: dict, parent: str, job_id: str) -> str | None:
        session = lease.get("mcp_session")
        if (lease.get("owner_job_id") == job_id == lease.get("mcp_session_job_id")
                and isinstance(session, str)
                and re.fullmatch(re.escape(parent) + r"/sessions/[a-z][a-z0-9-]{0,62}", session)):
            return session
        return None

    def _session(self, handle: dict, job_id: str) -> str:
        if not isinstance(handle, dict) or handle.get("owner_id") != self.owner_id:
            raise MCPError("拒绝使用不属于当前owner的Colab租约")
        parent = handle.get("runtime_name")
        if not isinstance(parent, str) or not _RUNTIME.fullmatch(parent):
            raise MCPError("Colab runtime句柄未验证")
        if not isinstance(job_id, str) or not _SAFE_ID.fullmatch(job_id):
            raise MCPError("job id不适合作为稳定MCP sessionId")
        session_id = "studio-" + hashlib.sha256(job_id.encode()).hexdigest()[:32]
        lease = self._runtime_lease(handle)
        if lease and lease.get("tunnel_endpoint"):
            return f"{parent}/sessions/{session_id}"
        session_pattern = re.escape(parent) + r"/sessions/[a-z][a-z0-9-]{0,62}"
        if lease:
            cached = self._cached_session(lease, parent, job_id)
            if cached:
                return cached
        result = self._tool("create_session", {"parent": parent, "sessionId": session_id})
        session = next(
            (
                value.get("name") or value.get("session")
                for value in _walk(result)
                if isinstance(value, dict)
                and isinstance(value.get("name") or value.get("session"), str)
                and (value.get("name") or value.get("session")).startswith(parent + "/sessions/")
            ),
            None,
        )
        if not session or not re.fullmatch(session_pattern, session):
            raise MCPError("Colab MCP create_session未返回合法完整session资源名")
        if lease and lease.get("owner_job_id") == job_id:
            _check_poll()
            self.store.update("leases", lease["id"], {"mcp_session": session, "mcp_session_job_id": job_id}, self.owner_id)
        return session

    @staticmethod
    def _payload(job: dict, execution_id: str, root: str) -> dict:
        snapshot = job.get("snapshot")
        if not isinstance(snapshot, dict):
            raise MCPError("job缺少不可变snapshot")
        # Explicit allow-list prevents credentials or arbitrary caller fields from
        # crossing into the remote runtime.
        payload = {
            "execution_id": execution_id,
            "owner_id": job.get("owner_id"),
            "output_transport": "mcp-chunks-v1",
            "job_id": job.get("id"),
            "execution_dir": root,
            "max_runtime_minutes": job.get("max_runtime_minutes", 10),
            "download_timeout_seconds": min(float(job.get("download_timeout_seconds", 600)), 600),
            "system_smoke": snapshot.get("system_smoke") is True,
            "snapshot": snapshot,
        }
        if job.get("shared_instance"):
            payload.update(shared_instance=True, shared_warm_slots=job.get("shared_warm_slots", 0))
        cache = job.get("drive_cache")
        if isinstance(cache, dict):
            payload["drive_cache"] = {
                "folder_id": cache.get("folder_id"),
                "runtime_folder_id": cache.get("runtime_folder_id"),
                "access_token": cache.get("access_token"),
            }
        return payload

    def _exec_code_on_handle(self, handle: dict, session: str, execution_id: str, code: str) -> Any:
        lease = self._runtime_lease(handle)
        if lease and lease.get("tunnel_endpoint"):
            for attempt in range(_NETWORK_ATTEMPTS):
                try:
                    return self._tool_value(self._execute_tunnel_code(lease, code))
                except MCPRateLimited:
                    raise
                except MCPTransient:
                    if attempt == _NETWORK_ATTEMPTS - 1:
                        raise
                    _retry_wait(2 * (attempt + 1))
        job_id = handle.get("owner_job_id") or handle.get("job_id")
        if lease and job_id:
            # An earlier chunk in this poll may have refreshed the session.
            session = self._cached_session(lease, handle["runtime_name"], job_id) or session
        arguments = {"session": session, "executionId": execution_id, "code": code}
        try:
            return self._tool("execute_code", arguments)
        except MCPSessionMissing:
            if not lease or not job_id or lease.get("owner_job_id") != job_id:
                raise
            # Discard the stale session even if recreation has to wait due to a 429.
            _check_poll()
            self.store.update("leases", lease["id"], {"mcp_session": None}, self.owner_id)
            arguments["session"] = self._session(handle, job_id)
            return self._tool("execute_code", arguments)

    def _control(self, handle, code):
        session = self._session(handle, handle["owner_job_id"])
        return self._exec_code_on_handle(handle, session, str(uuid.uuid4()), code)

    def probe_hardware(self, handle):
        result = self._control(handle, """import json, os, shutil, subprocess
_gpu = subprocess.check_output(['nvidia-smi','--query-gpu=name,memory.total','--format=csv,noheader,nounits'],
                               text=True, timeout=10).splitlines()[0].rsplit(',',1)
_disk = shutil.disk_usage('/content')
print(json.dumps(dict(gpu_name=_gpu[0], vram_total_mb=int(_gpu[1]),
    ram_total_mb=os.sysconf('SC_PAGE_SIZE')*os.sysconf('SC_PHYS_PAGES')//1048576,
    disk_total_gb=_disk.total/2**30, disk_free_gb=_disk.free/2**30)))
""")
        if not isinstance(result, dict) or not result.get("vram_total_mb"):
            raise MCPError("invalid hardware response")
        return result

    def start_warmup(self, handle, payload, execution_id):
        payload = dict(payload, mode="warmup", execution_id=execution_id,
                       execution_dir="/content/ai-studio/"+_uuid4(execution_id))
        return self._control(handle, build_bootstrap_code(execution_id, payload))

    def _poll_read(self, handle, session, code):
        _check_poll()
        try:
            return self._exec_code_on_handle(handle, session, str(uuid.uuid4()), code)
        finally:
            # Include truncated responses and the last successful chunk. Never
            # append bytes from an execution that changed while I/O was pending.
            _check_poll()

    def _probe(self, handle, session, eid):
        def read(**kwargs):
            return self._poll_read(handle, session, build_poll_code(eid, **kwargs))

        try:
            return read()
        except MCPTruncated:
            log.warning("Colab truncated stage=status retry=without_logs")
        try:
            return read(logs=False)
        except MCPTruncated:
            log.warning("Colab truncated stage=metadata retry=windowed")
        raw = bytearray()
        size, total, digest = _CHUNK, None, None
        while total is None or len(raw) < total:
            chunk, size, reply = _read_window(
                lambda n: read(window=(len(raw), n)), "metadata", eid, len(raw), size,
            )
            if total is None:
                total, digest = reply["total"], reply.get("sha256")
            if total != reply["total"] or digest != reply.get("sha256"):
                raise MCPError("status changed during transfer")
            raw.extend(chunk)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise MCPError("status checksum mismatch")
        try:
            result = json.loads(raw)
        except ValueError as exc:
            raise MCPError("invalid reconstructed status") from exc
        if not isinstance(result, dict) or result.get("execution_id") != eid:
            raise MCPError("status identity mismatch")
        return result

    def poll_warmup(self, handle, execution_id):
        result = self._probe(handle, self._session(handle, handle["owner_job_id"]), execution_id)
        if not isinstance(result, dict) or result.get("execution_id") != execution_id:
            raise MCPError("invalid warmup response")
        return result

    def _cleanup_control(self, handle, eid, action, code):
        lease = self._runtime_lease(handle)
        if (not lease or not handle.get("request_id") or not handle.get("owner_job_id")
                or handle.get("runtime_name") != "runtimes/" + lease["runtime_id"]
                or lease.get("handle") != handle or lease.get("state") == "deleted"):
            raise MCPError("cleanup lease mismatch")
        if not lease.get("shared_keepalive"):
            job = self.store.get("jobs", handle["owner_job_id"], self.owner_id)
            if not job or job.get("execution_id") != eid or job.get("lease_id") != lease["id"]:
                raise MCPError("cleanup binding mismatch")
        else:
            inst = self.store.get("instances", lease["instance_id"], self.owner_id)
            if not inst or inst.get("lease_id") != lease["id"] or inst.get("account_id") != lease.get("account_id"):
                raise MCPError("cleanup instance mismatch")
            owner = lease.get("active_job_owner_id")
            jid = handle["owner_job_id"]
            if owner:
                job = self.store.get("jobs", jid, owner)
                if (not job or job.get("execution_id") != eid or job.get("lease_id") != lease["id"]
                        or job.get("state") not in {"cleaning_up", "cleanup_pending"}
                        or inst.get("current_job_id") != jid or inst.get("active_job_owner_id") != owner
                        or lease.get("current_job_id") != jid):
                    raise MCPError("cleanup binding mismatch")
            elif (inst["id"] != jid or inst.get("current_job_id") or inst["state"] != "warming"
                  or inst["warmup"].get("execution_id") != eid):
                raise MCPError("cleanup warmup mismatch")
        result = self._control(handle, code)
        if not isinstance(result, dict) or result.get("execution_id") != eid:
            raise MCPError("cleanup execution mismatch")
        return result.get(action) is True

    def purge_execution(self, handle, execution_id):
        return self._cleanup_control(handle, execution_id, "purged", build_purge_code(execution_id))

    def cancel_and_purge(self, handle, execution_id):
        if not self._cleanup_control(handle, execution_id, "cancelled", build_cancel_code(execution_id)):
            return False
        return self.purge_execution(handle, execution_id)

    def start(self, handle: dict, job: dict, execution_id: str) -> dict:
        execution_id = _uuid4(execution_id)
        if not isinstance(job, dict) or not isinstance(job.get("id"), str):
            raise MCPError("job无效")
        session = self._session(handle, job["id"])
        root = "/content/ai-studio/" + execution_id
        payload = self._payload(job, execution_id, root)
        files = payload["snapshot"].get("lora_files")
        if job.get("shared_instance") and files:
            from .lora_tickets import grant

            payload["snapshot"] = dict(payload["snapshot"], lora_files=grant(self.store, job, execution_id, files))
        code = build_bootstrap_code(execution_id, payload)
        result = self._exec_code_on_handle(handle, session, execution_id, code)
        return {
            "execution_id": execution_id,
            "session": session,
            "idempotent": bool(isinstance(result, dict) and result.get("existing")),
            "remote": result if isinstance(result, dict) else {},
        }

    def poll(self, handle: dict, job: dict) -> dict:
        if not isinstance(job, dict) or not isinstance(job.get("id"), str):
            raise MCPError("job无效")
        execution_id = _uuid4(job.get("execution_id"))
        session = self._session(handle, job["id"])
        result = self._probe(handle, session, execution_id)
        if not isinstance(result, dict):
            raise MCPError("Colab状态响应无效")
        if result.get("execution_id") not in {None, execution_id}:
            raise MCPError("Colab状态执行标识不匹配")
        if result.get("deleted") is True:
            return {"state": "failed", "deleted": True, "execution_id": execution_id}
        state = result.get("state", "running")
        # The scheduler cleans gpu_diagnostics before saving it.
        evidence = {
            "execution_id": execution_id,
            "gpu_diagnostics": result.get("gpu_diagnostics"),
            "runtime_logs": result.get("runtime_logs"),
        }
        if state in {"reserved", "starting", "running", None}:
            stage = result.get("stage")
            return {
                **evidence,
                "state": "running",
                "outputs": [],
                "stage": stage if isinstance(stage, str) else None,
                "timings": result.get("timings") if isinstance(result.get("timings"), dict) else {},
            }
        if state == "failed":
            return {
                **evidence,
                "state": "failed",
                "outputs": [],
                "error_code": result.get("error_code", "gpu_worker_failed"),
                "message": str(result.get("error_message", "GPU worker failed"))[:1400],
                "timings": result.get("timings") if isinstance(result.get("timings"), dict) else {},
            }
        if state != "completed":
            raise MCPError("Colab状态值无效")
        if 'artifacts' in result:
            artifacts=result['artifacts']
            if (not isinstance(artifacts,list) or not 1 <= len(artifacts) <= 100
                    or result.get('execution_id')!=execution_id
                    or len(json.dumps(artifacts))>1048576):
                raise MCPError('invalid artifact manifest')
            if any('storage' not in item for item in artifacts):
                from app.config import settings

                from .artifacts import LocalArtifactStore
                objects = self.artifact_store or LocalArtifactStore(settings.data_dir / 'assets' / 'artifacts')
                artifact_owner_id = job.get("owner_id") or self.owner_id
                local = []
                size = _CHUNK
                for index, item in enumerate(artifacts):
                    value = objects.begin(artifact_owner_id, execution_id, item['filename'], item['mime'],
                        item['size_bytes'], item['sha256'])
                    key = value['artifact_id']
                    offset = objects.offset(key, artifact_owner_id, execution_id)
                    while offset < item['size_bytes']:
                        chunk, size, _ = _read_window(
                            lambda n: self._poll_read(
                                handle, session, build_chunk_code(execution_id, index, offset, n)
                            ),
                            "artifact", execution_id, offset, size, item["size_bytes"],
                        )
                        offset = objects.append(key, artifact_owner_id, execution_id, offset, chunk)
                    verified = objects.verify(key, artifact_owner_id, execution_id)
                    if verified["mime"].startswith("audio/"):
                        verified["metadata"] = item.get("metadata", {})
                    local.append(verified)
                artifacts = local
            return {**evidence, 'state':'completed','artifacts':artifacts,
                    'timings':result.get('timings') or {}}
        outputs = []
        total = 0
        for item in result.get("outputs", []):
            if not isinstance(item, dict) or not isinstance(item.get("content"), str):
                continue
            try:
                content = inline_content(item["content"], MAX_INLINE_OUTPUT_BYTES - total, encoded=True)
            except ValueError as exc:
                raise MCPError("Colab内联输出编码无效或超过16 MiB上限") from exc
            total += len(content)
            outputs.append(
                {
                    "filename": str(item.get("filename", "output.bin")),
                    "content": content,
                    "mime": str(item.get("mime", "application/octet-stream")),
                    "metadata": item.get("metadata") if isinstance(item.get("metadata"), dict) else {},
                }
            )
        timings = result.get("timings") if isinstance(result.get("timings"), dict) else {}
        return {**evidence, "state": "completed", "outputs": outputs, "timings": timings}


__all__ = ["MCP_ENDPOINT", "MCPError", "MCPGPUExecutor", "build_bootstrap_code", "build_poll_code"]
