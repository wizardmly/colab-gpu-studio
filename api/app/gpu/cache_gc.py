"""Bounded local output cache. No provider I/O or scheduler locks during collection."""

import json
import logging
import math
import os
import re
import shutil
import stat
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from app.config import settings
from app.filelocks import file_lock
from app.storage import asset_path, ensure_thumbnail, resolve_asset_drive_binding, thumbnail_path

from . import TERMINAL_STATES
from .accounts import AccountService
from .google import GoogleService
from .repository import Repository
from .scheduler import ACTIVE_STATES

log = logging.getLogger(__name__)
_MIB = 1024**2
_ARTIFACT = re.compile(r"([0-9a-f]{32})\.(data|json|tmp)")
_STATE = ".cache-gc.state.json"
_EMPTY = {
    "cache_used_bytes": 0,
    "cached_artifact_count": 0,
    "evicted_artifact_count": 0,
    "last_run_at": None,
    "last_evicted_at": None,
    "evicted_bytes_last_run": 0,
}


def _enabled() -> bool:
    return settings.gpu_storage == "drive" and settings.local_artifact_cache_max_mb > 0


def _read_state() -> dict:
    state = _EMPTY.copy()
    path = settings.data_dir.resolve() / "assets" / _STATE
    try:
        if path.resolve() != path or not path.is_file() or path.stat().st_size > 4096:
            return state
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key in state:
                value = data.get(key)
                if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                    state[key] = value
    except (OSError, ValueError, OverflowError, RuntimeError):
        pass
    return state


def _write_state(root: Path, state: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=root, prefix=_STATE, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(tmp, root / _STATE)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise


def cache_gc_stale() -> bool:
    last = _read_state()["last_run_at"]
    return last is None or time.time() - last > max(180, 3 * settings.local_artifact_cache_evict_interval_s)


def read_storage_status(*, is_admin: bool) -> dict:
    """Only the periodic collector scans files. Members cannot inspect host capacity."""
    enabled = _enabled()
    mode = (
        "drive_hot_cache" if enabled else "drive_keep_local" if settings.gpu_storage == "drive" else "local"
    )
    status = {"mode": mode, "eviction_enabled": enabled}
    if not is_admin:
        return status
    try:
        total, used, free = shutil.disk_usage(settings.data_dir)
        low = free < 2 * 1024**3 or used > total * 0.85
    except OSError:
        total = used = free = low = None
    return {
        **status,
        **_read_state(),
        "cache_max_bytes": settings.local_artifact_cache_max_mb * _MIB,
        "cache_target_bytes": settings.effective_local_artifact_cache_target_mb * _MIB,
        "disk_total_bytes": total,
        "disk_used_bytes": used,
        "disk_free_bytes": free,
        "disk_low_warning": low,
    }


@contextmanager
def _try_lock(path: Path, *, timeout=0.0):
    if path.resolve() != path:
        yield False
        return
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a+b") as handle:
        deadline = time.monotonic() + timeout if timeout else None
        while True:
            with file_lock(handle, blocking=False) as acquired:
                if acquired:
                    yield True
                    return
            if deadline is None or time.monotonic() >= deadline:
                yield False
                return
            time.sleep(0.025)


INPUT_FIELDS = ("snapshot.input_files", "request_body.asset_ids")
SOURCE_FIELDS = (
    "provider", "workflow_smoke", "snapshot.workflow_smoke", "smoke_accepted",
    "atelier_project_id", "atelier_exported", "atelier_export_attempts",
)


def input_asset_ids(job):
    yield from job["request_body.asset_ids"] or []
    for item in job["snapshot.input_files"] or []:
        if isinstance(item, dict):
            yield item.get("asset_id")


def _active_input(repo, owner, aid) -> bool:
    jobs = repo.list("jobs", owner, states=ACTIVE_STATES, job_fields=INPUT_FIELDS)
    return any(aid in input_asset_ids(job) for job in jobs)


def _active_executions(repo) -> set:
    active = {row["id"] for row in repo.list("executions", states=ACTIVE_STATES | {"starting"})}
    for job in repo.list("jobs", states=ACTIVE_STATES, job_fields=("execution_id",)):
        if job["execution_id"]:
            active.add(job["execution_id"])
    return active


def _artifact_group(folder, aid, active):
    """Assess siblings together so a fresh chunk or a pending manifest protects the whole upload."""
    paths = []
    newest = size = 0
    for suffix in (".data", ".tmp", ".json"):
        path = folder / (aid + suffix)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or path.resolve() != path:
            return None
        paths.append(path)
        newest = max(newest, info.st_mtime)
        if suffix == ".data":
            size = info.st_size
        elif active:
            if info.st_size > 64 * 1024:
                return None
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                return None
            if not isinstance(manifest, dict) or not isinstance(manifest.get("execution_id", ""), str):
                return None
            if manifest.get("execution_id") in active:
                return None
    return newest, size, paths


def _orphan_bytes(repo, root, known, cutoff):
    folder = root / "artifacts"
    if not folder.is_dir() or folder.resolve() != folder:
        return 0
    ids = {m[1] for path in folder.iterdir() if (m := _ARTIFACT.fullmatch(path.name)) and m[1] not in known}
    if not ids:
        return 0
    active = _active_executions(repo)
    pending = {}
    total = 0
    for aid in ids:
        try:
            group = _artifact_group(folder, aid, active)
            if group:
                newest, size, _ = group
                total += size
                if cutoff is not None and newest < cutoff:
                    pending[aid] = size
        except OSError:
            continue
    if not pending:
        return total
    with _try_lock(folder / ".artifact.lock") as acquired:
        if not acquired:
            return total
        active = _active_executions(repo)
        for aid, size in pending.items():
            try:
                group = _artifact_group(folder, aid, active)
                if not group or group[0] >= cutoff or repo.store.get("assets", aid) is not None:
                    continue
                for path in group[2]:
                    path.unlink(missing_ok=True)
                total -= size
            except OSError:
                continue
    return total


def _clean_partials(root, cutoff):
    for folder, dirs, files in os.walk(root, followlinks=False):
        directory = Path(folder)
        if directory == root:
            dirs[:] = [name for name in dirs if name not in {"artifacts", ".thumbs"}]
        elif directory.parent != root:
            dirs.clear()
            for name in files:
                if not name.endswith(".partial"):
                    continue
                path = directory / name
                try:
                    info = path.lstat()
                    if stat.S_ISREG(info.st_mode) and path.resolve() == path and info.st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                except (OSError, RuntimeError):
                    continue


def _source_ready(repo, asset) -> bool:
    owner = asset["owner_id"]
    job_id = asset.get("source_job_id") or asset.get("gpu_job_id")
    jobs = repo.list(
        "jobs",
        owner,
        states=TERMINAL_STATES,
        job_ids={job_id},
        job_fields=SOURCE_FIELDS,
    )
    if not jobs:
        return asset.get("source_job_eviction_ready") is True
    return source_job_ready(jobs[0], repo.store)


def source_job_ready(job, store, *, session=None) -> bool:
    """Apply the same eligibility rules during GC and before deleting a source job."""
    if job["provider"] == "mock":
        return False
    if (job["workflow_smoke"] or job["snapshot.workflow_smoke"]) and job["smoke_accepted"] is not True:
        return False
    if (
        os.getenv("STUDIO_ATELIER_ENABLED", "0").strip().lower() in {"1", "true"}
        and job["atelier_project_id"]
        and job["atelier_exported"] is not True
        and int(job["atelier_export_attempts"] or 0) < 3
    ):
        from app.atelier_routes import config_id, load_config
        from app.db import ProviderCredentialRow

        owner = job["owner_id"]
        if session is None:
            config = load_config(store, owner)
        else:
            # Never start a second transaction on SQLite's shared connection.
            row = session.get(ProviderCredentialRow, config_id(owner))
            config = row.data if row and row.owner_id == owner else None
        if (config or {}).get("auto_export"):
            return False
    return True


def _connected(repo, binding, checked) -> bool:
    owner, account = binding.credential_owner_id, binding.drive_account_id
    # Recheck the disconnect fence after potentially expensive thumbnail work.
    row = repo.get("accounts", account or AccountService.default_account_id(owner), owner)
    if (account is not None and not row) or (row and (row.get("removed") or row.get("disconnecting"))):
        return False
    key = (owner, account)
    if key not in checked:
        try:
            # status() inspects local credentials only. Never refresh credentials under the GC lock.
            with closing(GoogleService(repo, owner, account_id=account)) as google:
                checked[key] = google.status()["drive"]["connected"] is True
        except Exception as exc:
            log.warning("Drive status unavailable: %s", type(exc).__name__)
            checked[key] = False
    return checked[key]


def _thumbnail_ready(asset):
    try:
        thumb = thumbnail_path(asset)
        if not thumb.is_file() or not thumb.stat().st_size:
            ensure_thumbnail(asset)
        return thumb.is_file() and thumb.stat().st_size > 0
    except Exception:
        return False


def _evict(repo, asset, path, info, now, checked) -> bool:
    store = repo.store
    aid, owner = asset["id"], asset["owner_id"]
    binding = resolve_asset_drive_binding(repo, asset)
    if not binding or binding.size != info.st_size or asset["cloud_record"].get("size") is None:
        return False
    if binding.mime.startswith("image/") and not _thumbnail_ready(asset):
        return False
    if (
        not _connected(repo, binding, checked)
        or not _source_ready(repo, asset)
        or _active_input(repo, owner, aid)
    ):
        return False
    # A read, protection change or concurrent deletion since the scan cancels this candidate.
    current = path.lstat()
    if (
        current.st_mtime_ns != info.st_mtime_ns
        or current.st_size != info.st_size
        or not os.path.samestat(current, info)
        or path.resolve() != path
        or store.get("assets", aid, owner) != asset
    ):
        return False
    try:
        store.update("assets", aid, {"local_state": "evicted", "local_evicted_at": now}, owner)
        try:
            # Keep the original until both sidecar operations succeed, so rollback always has a file.
            if path.parent == settings.data_dir.resolve() / "assets" / "artifacts" and _ARTIFACT.fullmatch(
                path.name
            ):
                for suffix in (".tmp", ".json"):
                    path.with_suffix(suffix).unlink(missing_ok=True)
            path.unlink(missing_ok=True)
        except OSError:
            store.update("assets", aid, {"local_state": "cached", "local_evicted_at": None}, owner)
            return False
    except KeyError:  # Concurrent user deletion wins.
        return False
    return True


def _pending_backfills(root, now):
    """Reservations age out independently of user-configurable orphan cleanup."""
    cutoff = now - max(3600, 2 * settings.public_share_drive_stream_max_seconds)
    pending = 0
    for path in root.glob(".rehydrate-*.partial"):
        try:
            info = path.lstat()
            if info.st_mtime < cutoff:
                try:
                    path.unlink()
                    continue
                except OSError:
                    pass  # Still count a reservation we could not reclaim.
            pending += info.st_size
        except FileNotFoundError:
            continue  # Failed downloads discard their scratch file outside the lock.
    return pending


def _collect(repo, root, now, *, fresh_id=None, reserve_bytes: int = 0):
    state = {**_EMPTY, "last_run_at": now, "last_evicted_at": _read_state()["last_evicted_at"]}
    candidates = []
    known = set()
    for asset in repo.store.list("assets"):
        known.add(asset["id"])
        try:
            path = asset_path(asset)
            if path.parent == root / "artifacts":
                known.add(path.stem)
                if path.suffix != ".data":
                    continue
            local_state = asset.get("local_state")
            cloud = asset.get("cloud_record")
            if (
                not (asset.get("source_job_id") or asset.get("gpu_job_id"))
                or asset.get("mock")
                or local_state == "local_only"
                or (
                    local_state is None
                    and asset.get("drive_verified") is not True
                    and not (isinstance(cloud, dict) and cloud.get("verified") is True)
                )
                or path.relative_to(root).parts[0].startswith(".")
            ):
                continue
            if local_state == "evicted":
                state["evicted_artifact_count"] += 1
                continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                continue
            state["cache_used_bytes"] += info.st_size
            state["cached_artifact_count"] += 1
            if (
                asset["id"] != fresh_id
                and asset.get("eviction_protected") is not True
                and local_state in (None, "cached")
                and now - info.st_mtime >= settings.local_artifact_cache_min_age_s
            ):
                candidates.append((info, asset, path))
        except (OSError, ValueError, RuntimeError):
            continue

    grace = settings.local_artifact_orphan_grace_s
    cutoff = now - grace if grace > 0 else None
    state["cache_used_bytes"] += _orphan_bytes(repo, root, known, cutoff)
    if cutoff is not None:
        _clean_partials(root, cutoff)
    target = settings.effective_local_artifact_cache_target_mb * _MIB
    trigger = target if fresh_id else settings.local_artifact_cache_max_mb * _MIB
    if not _enabled() or state["cache_used_bytes"] + reserve_bytes <= trigger:
        return state

    checked = {}
    candidates.sort(key=lambda item: (item[0].st_mtime_ns, item[1]["created_at"], item[1]["id"]))
    for info, asset, path in candidates:
        if state["cache_used_bytes"] + reserve_bytes <= target:
            break
        try:
            if not _evict(repo, asset, path, info, now, checked):
                continue
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            log.warning("Cache candidate skipped: %s", type(exc).__name__)
            continue
        state["cache_used_bytes"] -= info.st_size
        state["cached_artifact_count"] -= 1
        state["evicted_artifact_count"] += 1
        state["last_evicted_at"] = now
        state["evicted_bytes_last_run"] += info.st_size
    return state


def reserve_backfill(repo, size):
    """Reserve a full-size scratch file under the GC lock. No network I/O under this lock."""
    root = settings.data_dir.resolve() / "assets"
    if not _enabled() or root.resolve() != root or size > settings.local_artifact_cache_max_mb * _MIB:
        return None
    root.mkdir(parents=True, exist_ok=True)
    with _try_lock(root / ".cache-gc.lock") as acquired:
        if not acquired:
            return None
        now = time.time()
        pending = _pending_backfills(root, now)
        maximum = settings.local_artifact_cache_max_mb * _MIB
        if pending + size > maximum or shutil.disk_usage(root).free < pending + size + 64 * _MIB:
            return None
        state = _collect(repo, root, now, reserve_bytes=pending + size)
        if state["cache_used_bytes"] + pending + size > maximum:
            return None
        with tempfile.NamedTemporaryFile(dir=root, prefix=".rehydrate-", suffix=".partial", delete=False) as f:
            path = Path(f.name)
            try:
                f.truncate(size)
            except OSError:
                f.close()
                path.unlink(missing_ok=True)
                raise
        return path


def run_cache_gc(store, *, fresh_id=None) -> dict | None:
    root = settings.data_dir.resolve() / "assets"
    if root.resolve() != root:
        return None
    root.mkdir(parents=True, exist_ok=True)
    with _try_lock(root / ".cache-gc.lock") as acquired:
        if not acquired:
            return None
        now = time.time()
        _pending_backfills(root, now)
        state = _collect(Repository(store), root, now, fresh_id=fresh_id)
        _write_state(root, state)
        return state
