"""Offline cache safety, on-disk ordering and worker integration."""

import hashlib
import io
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app import worker
from app.atelier_routes import config_id
from app.config import settings
from app.db import AssetRow, Store
from app.filelocks import file_lock
from app.gpu import cache_gc as gc
from app.gpu.accounts import AccountService
from app.gpu.google import GoogleService
from app.gpu.repository import Repository
from app.storage import asset_path, thumbnail_path
from PIL import Image
from sqlalchemy import update

NOW = 1_800_000_000
MB = 1024**2


@pytest.fixture
def repo(monkeypatch):
    monkeypatch.setenv("GPU_STORAGE", "drive")
    monkeypatch.setenv("STUDIO_ATELIER_ENABLED", "0")
    monkeypatch.setattr(settings, "local_artifact_cache_max_mb", 1)
    monkeypatch.setattr(settings, "local_artifact_cache_target_mb", None)
    monkeypatch.setattr(settings, "local_artifact_cache_min_age_s", 300)
    monkeypatch.setattr(settings, "local_artifact_orphan_grace_s", 3600)
    monkeypatch.setattr(gc, "time", SimpleNamespace(time=lambda: NOW))
    repo = Repository(Store("sqlite://"))
    repo.create("accounts", "owner", {}, record_id="disk")
    repo.create(
        "credentials",
        "owner",
        {
            "purpose": "drive",
            "account_id": "disk",
            "encrypted_refresh_token": "offline",
        },
        record_id="credential",
    )
    return repo


def _write(path, data=b"test", age=7200):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (NOW - age, NOW - age))
    return path


def _asset(
    repo, name="a", *, size=MB + 1, age=600, inline=False, image=False, owner="owner", job=None, **patch
):
    aid = name * 32
    key = f"{owner}/project/{name}.mp4" if inline else f"artifacts/{aid}.data"
    job_id = f"job-{name}"
    repo.create("jobs", owner, {"state": "completed", "provider": "colab", **(job or {})}, record_id=job_id)
    data = b"v" * size
    if image:
        buf = io.BytesIO()
        Image.new("RGB", (800, 400), "blue").save(buf, "PNG")
        data = buf.getvalue().ljust(size, b" ")
    sha = hashlib.sha256(data).hexdigest()
    record = {
        "storage_key": key,
        "source_job_id": job_id,
        "sha256": sha,
        "size": len(data),
        "mime": "image/png" if image else "video/mp4",
        "local_state": "cached",
        "drive_binding_version": 1,
        "drive_account_id": "disk",
        "drive_file_id": name,
        "drive_verified": True,
        "cloud_record": {"verified": True, "id": name, "sha256": sha, "size": len(data)},
        **patch,
    }
    asset = repo.store.create("assets", owner, record, record_id=aid)
    path = _write(asset_path(asset), data, age)
    if not inline:
        _write(path.with_suffix(".json"), b'{"execution_id":"done"}')
        _write(path.with_suffix(".tmp"), b'{"execution_id":"done"}')
    return asset


def _row(repo, asset):
    return repo.store.get("assets", asset["id"], asset["owner_id"])


@pytest.mark.parametrize("min_age,can_evict", [(0, True), (900, False)])
def test_backfill_reserves_space_before_high_watermark(repo, monkeypatch, min_age, can_evict):
    monkeypatch.setattr(settings, "local_artifact_cache_max_mb", 2)
    monkeypatch.setattr(settings, "local_artifact_cache_min_age_s", min_age)
    old = _asset(repo, size=3 * MB // 2)
    upload = _asset(repo, "b", size=MB, image=True, inline=True, source_job_id=None, age=3600)
    tmp = gc.reserve_backfill(repo, MB)
    assert (tmp is not None) == can_evict
    assert asset_path(old).exists() != can_evict
    assert _row(repo, old)["local_state"] == ("evicted" if can_evict else "cached")
    assert _row(repo, upload) == upload and asset_path(upload).is_file()
    if tmp:
        assert tmp.stat().st_size == MB
        tmp.unlink()


def test_reservations_expire_even_with_orphan_cleanup_disabled(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "local_artifact_orphan_grace_s", 0)
    root = tmp_path / "assets"
    stale = _write(root / ".rehydrate-stale.partial", b"a" * MB)
    live = _write(root / ".rehydrate-live.partial", age=120)
    upload = _write(root / "owner/project/image.partial")
    gc.run_cache_gc(repo.store)
    assert not stale.exists() and live.exists() and upload.exists()
    assert gc.reserve_backfill(repo, MB) is None
    live.unlink()
    _write(stale, b"a" * MB)
    tmp = gc.reserve_backfill(repo, MB)
    assert tmp and not stale.exists() and upload.exists()
    tmp.unlink()


def test_reserve_tolerates_disappearing_scratch_file(repo, tmp_path, monkeypatch):
    raced = _write(tmp_path / "assets/.rehydrate-race.partial", age=30)
    original = Path.lstat

    def check(path):
        if path == raced:
            raced.unlink()
        return original(path)

    monkeypatch.setattr(Path, "lstat", check)
    tmp = gc.reserve_backfill(repo, MB)
    assert tmp and not raced.exists()
    tmp.unlink()


def test_legacy_local_outputs_cannot_consume_or_displace_the_drive_cache(repo, monkeypatch):
    # Scale the quota down to 1 MiB so historical local content alone exceeds it.
    legacy = repo.store.create("assets", "owner", {
        "source_job_id": "old", "storage_key": "owner/project/old.mp4", "mime": "video/mp4",
    })
    path = _write(asset_path(legacy), b"v" * (MB + 1))
    cached = _asset(repo, size=MB)
    state = gc.run_cache_gc(repo.store)
    assert state["cache_used_bytes"] == MB and state["cached_artifact_count"] == 1
    assert state["evicted_artifact_count"] == 0 and asset_path(cached).is_file()
    assert _row(repo, cached)["local_state"] == "cached"

    # Under real pressure, only the verified output should reach binding resolution.
    resolve = Mock(wraps=gc.resolve_asset_drive_binding)
    monkeypatch.setattr(gc, "resolve_asset_drive_binding", resolve)
    _asset(repo, "b", size=1, age=0)
    assert gc.run_cache_gc(repo.store)["evicted_bytes_last_run"] == MB
    assert [call.args[1]["id"] for call in resolve.call_args_list] == [cached["id"]]
    assert path.is_file() and _row(repo, legacy) == legacy


@pytest.mark.parametrize("drive_verified,cloud_verified", [(True, False), (False, True), (1, 1)])
def test_legacy_cache_requires_a_boolean_verification_flag(repo, drive_verified, cloud_verified):
    _asset(repo, size=MB, local_state=None, drive_verified=drive_verified, cloud_record={"verified": cloud_verified})
    state = gc.run_cache_gc(repo.store)
    assert state["cache_used_bytes"] == (MB if drive_verified is True or cloud_verified is True else 0)


def test_lru_hysteresis_inline_sidecars_one_credential_check_and_no_scheduler_locks(repo, monkeypatch):
    monkeypatch.setattr(settings, "local_artifact_cache_max_mb", 5)
    newest = _asset(repo, "d", size=3 * MB, age=300)
    middle = _asset(repo, "c", size=MB, age=600)
    old = _asset(repo, "a", size=MB, age=600)
    oldest = _asset(repo, "b", size=MB, age=900, inline=True, source_job_id=None, gpu_job_id="job-b")
    # Make the ID tiebreaker independent of insertion order.
    with repo.store.Session.begin() as session:
        session.execute(update(AssetRow).values(created_at=datetime(2025, 1, 1, tzinfo=timezone.utc)))
    seen = []
    close = Mock()
    monkeypatch.setattr(GoogleService, "close", close)
    real_status = GoogleService.status

    def status(google):
        seen.append((google.owner_id, google.account_id))
        return real_status(google)

    monkeypatch.setattr(GoogleService, "status", status)
    monkeypatch.setattr(repo.store, "dispatch_lock", lambda: pytest.fail("nested dispatch lock"))
    monkeypatch.setattr(repo.store, "admission_lock", lambda: pytest.fail("nested admission lock"))
    state = gc.run_cache_gc(repo.store)
    assert state == {
        "cache_used_bytes": 4 * MB,
        "cached_artifact_count": 2,
        "evicted_artifact_count": 2,
        "last_run_at": NOW,
        "last_evicted_at": NOW,
        "evicted_bytes_last_run": 2 * MB,
    }
    assert seen == [("owner", "disk")] and close.call_count == 1
    for asset in (old, oldest):
        assert _row(repo, asset)["local_state"] == "evicted"
        assert _row(repo, asset)["local_evicted_at"] == NOW
        assert not asset_path(asset).exists()
    assert not asset_path(old).with_suffix(".json").exists()
    assert not asset_path(old).with_suffix(".tmp").exists()
    for asset in (middle, newest):
        assert asset_path(asset).is_file()
    _asset(repo, "e", size=MB)
    later = gc.run_cache_gc(repo.store)
    assert later["cache_used_bytes"] == 5 * MB and later["evicted_bytes_last_run"] == 0
    assert later["last_evicted_at"] == NOW and later["evicted_artifact_count"] == 2
    assert close.call_count == 1


@pytest.mark.parametrize(
    "patch",
    [
        {"source_job_id": None},
        {"source_job_id": "missing"},
        {"mock": True},
        {"job": {"provider": "mock"}},
        {"eviction_protected": True},
        {"local_state": "local_only"},
        {"local_state": "evicted"},
        {"drive_verified": False, "cloud_record": {}},
        {"cloud_record": None},
        {
            "drive_verified": False,
            "cloud_record": {
                "sha256": hashlib.sha256(b"v" * (MB + 1)).hexdigest(),
                "id": "a",
                "verified": False,
                "size": MB + 1,
            },
        },
        {"sha256": "0" * 64},
        {"size": MB},
        {"age": 299},
        {"drive_account_id": "absent"},
        {"job": {"state": "running"}},
        {"job": {"state": "uploading"}},
        {"job": {"state": "cleaning_up"}},
        {"job": {"workflow_smoke": True}},
        {"job": {"snapshot": {"workflow_smoke": True}}},
        {"storage_key": ".thumbs/ab/protected.webp", "inline": True},
    ],
)
def test_ineligible_assets_are_never_removed(repo, patch):
    asset = _asset(repo, **patch)
    assert gc.run_cache_gc(repo.store)["evicted_bytes_last_run"] == 0
    assert asset_path(asset).exists() and _row(repo, asset) == asset


@pytest.mark.parametrize("change", ["disconnected", "removed", "disconnecting", "error", "legacy_removed"])
def test_account_safety_and_close_on_status_exception(repo, monkeypatch, change):
    if change == "legacy_removed":
        repo.create(
            "accounts", "owner", {"removed": True}, record_id=AccountService.default_account_id("owner")
        )
        repo.update("credentials", "credential", {"account_id": None})
    elif change == "disconnected":
        repo.update("credentials", "credential", {"revoked": True})
    elif change == "error":
        monkeypatch.setattr(GoogleService, "status", Mock(side_effect=ValueError("denied")))
    else:
        repo.update("accounts", "disk", {change: True})
    close = Mock()
    monkeypatch.setattr(GoogleService, "close", close)
    asset = _asset(repo, drive_account_id=None if change == "legacy_removed" else "disk")
    gc.run_cache_gc(repo.store)
    assert _row(repo, asset)["local_state"] == "cached" and asset_path(asset).is_file()
    assert close.call_count == int(change in {"disconnected", "error"})


def test_shared_account_and_synthetic_tenant_stay_isolated(repo):
    repo.store.create("users", "member", {"compute_policy": {"account_access": "none"}}, record_id="member")
    registered = _asset(repo, "a", owner="member")
    synthetic = _asset(repo, "b", owner="synthetic")
    gc.run_cache_gc(repo.store)
    assert not asset_path(registered).exists() and asset_path(synthetic).exists()


@pytest.mark.parametrize("mode,maximum,expected", [("local", 1, "local"), ("drive", 0, "drive_keep_local")])
def test_escape_valve_allows_independent_orphan_gc(repo, monkeypatch, mode, maximum, expected):
    monkeypatch.setenv("GPU_STORAGE", mode)
    monkeypatch.setattr(settings, "local_artifact_cache_max_mb", maximum)
    monkeypatch.setattr(gc, "resolve_asset_drive_binding", lambda *_: pytest.fail("eviction disabled"))
    asset = _asset(repo)
    orphan = _write(asset_path(asset).with_name("f" * 32 + ".data"))
    gc.run_cache_gc(repo.store)
    assert asset_path(asset).exists() and not orphan.exists()
    assert gc.read_storage_status(is_admin=False) == {"mode": expected, "eviction_enabled": False}


@pytest.mark.parametrize("cached", [False, True])
def test_missing_or_empty_image_thumbnail_is_rebuilt_and_retained(repo, cached):
    asset = _asset(repo, image=True)
    thumb = thumbnail_path(asset)
    if cached:
        _write(thumb, b"")
    gc.run_cache_gc(repo.store)
    assert not asset_path(asset).exists()
    with Image.open(thumb) as image:
        assert image.format == "WEBP" and image.size == (480, 240)


def test_thumbnail_failure_preserves_original_and_does_not_block_next_candidate(repo):
    invalid = _asset(repo, "a", mime="image/png", age=900)
    valid = _asset(repo, "b")
    state = gc.run_cache_gc(repo.store)
    assert asset_path(invalid).exists() and _row(repo, invalid)["local_state"] == "cached"
    assert not asset_path(valid).exists() and state["evicted_artifact_count"] == 1


@pytest.mark.parametrize("state", ["queued", "running", "uploading"])
def test_active_job_references_and_projected_reads(repo, state, monkeypatch):
    a, b = _asset(repo, "a"), _asset(repo, "b")
    consumer = repo.create(
        "jobs",
        "owner",
        {
            "state": state,
            "snapshot": {"input_files": [{"asset_id": a["id"]}], "graph": "large"},
            "request_body": {"asset_ids": [b["id"]]},
            "outputs": [{"content": "large"}],
        },
    )
    original = Repository.list

    def checked_list(self, kind, *args, **kwargs):
        if kind == "jobs":
            assert kwargs.get("states") and kwargs.get("job_fields")
            assert kwargs.get("job_ids") or kwargs["states"] == gc.ACTIVE_STATES
        rows = original(self, kind, *args, **kwargs)
        if kind == "jobs":
            assert all(not {"snapshot", "request_body", "outputs"}.intersection(row) for row in rows)
        return rows

    monkeypatch.setattr(Repository, "list", checked_list)
    assert gc.run_cache_gc(repo.store)["evicted_artifact_count"] == 0
    repo.update("jobs", consumer["id"], {"state": "completed"})
    assert gc.run_cache_gc(repo.store)["evicted_artifact_count"] == 2


def test_smoke_acceptance_and_pending_atelier_export_gate(repo, monkeypatch):
    monkeypatch.setenv("STUDIO_ATELIER_ENABLED", "1")
    repo.store.create("provider_credentials", "owner", {"auto_export": True}, record_id=config_id("owner"))
    smoke = _asset(repo, "a", job={"snapshot": {"workflow_smoke": True}})
    exported = _asset(repo, "b", job={"atelier_project_id": "p"})
    exhausted = _asset(repo, "c", job={"atelier_project_id": "p", "atelier_export_attempts": 2})
    assert gc.run_cache_gc(repo.store)["evicted_artifact_count"] == 0
    repo.update("jobs", smoke["source_job_id"], {"smoke_accepted": True})
    repo.update("jobs", exported["source_job_id"], {"atelier_exported": True})
    repo.update("jobs", exhausted["source_job_id"], {"atelier_export_attempts": 3})
    assert gc.run_cache_gc(repo.store)["evicted_artifact_count"] == 3


@pytest.mark.parametrize("suffix", [".data", ".json", ".tmp"])
def test_mark_before_unlink_and_rollback_on_disk_error(repo, monkeypatch, suffix):
    asset = _asset(repo)
    path = asset_path(asset)
    original = Path.unlink
    seen = []

    def fail_unlink(file, **kwargs):
        if file == path.with_suffix(suffix):
            seen.append(_row(repo, asset)["local_state"])
            raise PermissionError("open download")
        return original(file, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    state = gc.run_cache_gc(repo.store)
    assert seen == ["evicted"] and path.is_file()
    assert state["evicted_bytes_last_run"] == 0 and state["cache_used_bytes"] == MB + 1
    assert _row(repo, asset)["local_state"] == "cached" and _row(repo, asset)["local_evicted_at"] is None


def test_open_download_is_not_truncated(repo):
    asset = _asset(repo)
    path = asset_path(asset)
    with path.open("rb") as reader:
        before = reader.read(1024)
        gc.run_cache_gc(repo.store)
        assert hashlib.sha256(before + reader.read()).hexdigest() == asset["sha256"]
        assert _row(repo, asset)["local_state"] == ("cached" if path.exists() else "evicted")
    gc.run_cache_gc(repo.store)
    assert not path.exists() and _row(repo, asset)["local_state"] == "evicted"


def test_concurrent_delete_does_not_unlink_or_resurrect_asset(repo, monkeypatch):
    asset = _asset(repo)
    original = repo.store.update

    def delete_first(kind, aid, patch, owner):
        repo.store.delete(kind, aid, owner)
        return original(kind, aid, patch, owner)

    monkeypatch.setattr(repo.store, "update", delete_first)
    assert gc.run_cache_gc(repo.store)["evicted_artifact_count"] == 0
    assert _row(repo, asset) is None and asset_path(asset).exists()


def test_recent_touch_after_scan_cancels_eviction(repo, monkeypatch):
    asset = _asset(repo)
    original = GoogleService.status

    def touch(google):
        os.utime(asset_path(asset), (NOW, NOW))
        return original(google)

    monkeypatch.setattr(GoogleService, "status", touch)
    assert gc.run_cache_gc(repo.store)["evicted_artifact_count"] == 0
    assert asset_path(asset).exists()


@pytest.mark.parametrize("change", ["consumer", "disconnect", "protect", "retry"])
def test_change_during_thumbnail_generation_cancels_eviction(repo, monkeypatch, change):
    asset = _asset(repo, image=True)
    original = gc.ensure_thumbnail

    def changed(row):
        thumb = original(row)
        if change == "consumer":
            repo.create("jobs", "owner", {"state": "queued", "request_body": {"asset_ids": [row["id"]]}})
        elif change == "disconnect":
            repo.update("accounts", "disk", {"disconnecting": True})
        elif change == "protect":
            repo.store.update("assets", row["id"], {"eviction_protected": True})
        else:
            repo.update("jobs", row["source_job_id"], {"state": "queued"})
        return thumb

    monkeypatch.setattr(gc, "ensure_thumbnail", changed)
    assert gc.run_cache_gc(repo.store)["evicted_artifact_count"] == 0
    assert thumbnail_path(asset).exists() and asset_path(asset).exists()


def test_nonblocking_contended_gc_and_artifact_locks(repo, tmp_path):
    root = tmp_path / "assets"
    orphan = _write(root / "artifacts" / ("f" * 32 + ".data"))
    with (root / ".cache-gc.lock").open("a+b") as handle, file_lock(handle):
        assert gc.run_cache_gc(repo.store) is None
        assert not (root / ".cache-gc.state.json").exists()
    with (root / "artifacts" / ".artifact.lock").open("a+b") as handle, file_lock(handle):
        state = gc.run_cache_gc(repo.store)
        assert orphan.exists() and state["cache_used_bytes"] == orphan.stat().st_size
    assert gc.run_cache_gc(repo.store)["cache_used_bytes"] == 0
    assert not orphan.exists()


def _orphan(root, name, execution, age=7200):
    data = _write(root / "artifacts" / (name * 32 + ".data"), age=age)
    manifest = json.dumps({"execution_id": execution}).encode()
    return [
        data,
        _write(data.with_suffix(".json"), manifest, age),
        _write(data.with_suffix(".tmp"), manifest, age),
    ]


def test_orphans_respect_whole_group_age_active_executions_and_partial_scope(repo, tmp_path, monkeypatch):
    root = tmp_path / "assets"
    repo.create("jobs", "owner", {"execution_id": "running", "state": "uploading"})
    repo.create("executions", "owner", {"state": "starting"}, record_id="starting")
    repo.create("jobs", "owner", {"execution_id": "prep", "state": "completed", "prep": True})
    stale = _orphan(root, "a", "failed") + _orphan(root, "b", "prep")
    stale.append(_write(root / "owner" / "project" / "upload.png.partial"))
    stale.append(_write(root / "artifacts" / ("1" * 32 + ".tmp"), b"{}"))
    kept = _orphan(root, "c", "running") + _orphan(root, "d", "starting")
    kept.extend(_orphan(root, "e", "recent", age=3600))
    hot = _orphan(root, "f", "upload")
    os.utime(hot[2], (NOW, NOW))
    kept.extend(hot)
    kept.extend(
        [
            _write(root / "owner" / "project" / "recent.partial", age=3600),
            _write(root / "owner" / "shallow.partial"),
            _write(root / "owner" / "project" / "other" / "nested.partial"),
            _write(root / ".thumbs" / "ab" / "test.partial"),
            _write(root / "artifacts" / "other.data"),
            _write(root / "artifacts" / ("2" * 32 + ".other")),
        ]
    )
    monkeypatch.setattr(settings, "local_artifact_orphan_grace_s", 0)
    gc.run_cache_gc(repo.store)
    assert all(path.exists() for path in stale + kept)
    monkeypatch.setattr(settings, "local_artifact_orphan_grace_s", 3600)
    state = gc.run_cache_gc(repo.store)
    assert not any(path.exists() for path in stale)
    assert all(path.exists() for path in kept)
    assert state["cache_used_bytes"] == 2 * len(b"test")


@pytest.mark.parametrize("race", ["touch", "commit", "activate", "new_sibling"])
def test_orphan_recheck_after_acquiring_artifact_lock(repo, tmp_path, monkeypatch, race):
    root = tmp_path / "assets"
    group = _orphan(root, "a", "racing")
    if race == "new_sibling":
        group[2].unlink()
    original = gc._try_lock

    @contextmanager
    def raced(path):
        if path.name == ".artifact.lock":
            if race == "commit":
                repo.store.create(
                    "assets", "owner", {"storage_key": "artifacts/" + group[0].name}, record_id=group[0].stem
                )
            elif race == "activate":
                repo.create("jobs", "owner", {"state": "running", "execution_id": "racing"})
            elif race == "new_sibling":
                _write(group[2], age=0)
            else:
                os.utime(group[0], (NOW, NOW))
        with original(path) as acquired:
            yield acquired

    monkeypatch.setattr(gc, "_try_lock", raced)
    gc.run_cache_gc(repo.store)
    assert all(path.exists() for path in group)


def test_nonregular_missing_empty_and_unsafe_paths_are_skipped(repo, tmp_path):
    empty = _asset(repo, "a", size=0)
    directory = _asset(repo, "b")
    path = asset_path(directory)
    path.unlink()
    path.mkdir()
    missing = _asset(repo, "c")
    asset_path(missing).unlink()
    outside = _write(tmp_path / "outside", b"v" * (MB + 1))
    unsafe = _asset(repo, "d")
    repo.store.update("assets", unsafe["id"], {"storage_key": "../outside"})
    state = gc.run_cache_gc(repo.store)
    assert state["evicted_artifact_count"] == 0
    assert asset_path(empty).exists() and path.is_dir() and outside.exists()


def test_symlink_metadata_does_not_pass_regular_file_gate(repo, monkeypatch):
    import stat

    asset = _asset(repo)
    path = asset_path(asset)
    original = Path.lstat

    def symlink(file):
        if file == path:
            return SimpleNamespace(st_mode=stat.S_IFLNK, st_size=MB + 1)
        return original(file)

    monkeypatch.setattr(Path, "lstat", symlink)
    assert gc.run_cache_gc(repo.store)["cached_artifact_count"] == 0
    assert path.exists()


def test_snapshot_is_atomic_and_settings_only_reveal_capacity_to_super_admin(repo, tmp_path, monkeypatch):
    from app.main import app, current_user, get_store
    from fastapi.testclient import TestClient

    _asset(repo)
    state = gc.run_cache_gc(repo.store)
    path = tmp_path / "assets" / ".cache-gc.state.json"
    assert json.loads(path.read_text()) == state
    assert not list(path.parent.glob("*.tmp"))
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", Mock(side_effect=PermissionError))
        with pytest.raises(PermissionError):
            gc.run_cache_gc(repo.store)
    assert json.loads(path.read_text()) == state
    assert not list(path.parent.glob("*.tmp"))
    user = {"id": "owner", "role": "admin"}
    monkeypatch.setitem(app.dependency_overrides, get_store, lambda: repo.store)
    monkeypatch.setitem(app.dependency_overrides, current_user, lambda: dict(user))
    disk_usage = Mock(return_value=(20 * 1024**3, 18 * 1024**3, 2 * 1024**3))
    monkeypatch.setattr(gc.shutil, "disk_usage", disk_usage)
    monkeypatch.setattr(Path, "iterdir", lambda *_: pytest.fail("settings scanned a directory"))
    monkeypatch.setattr(Path, "glob", lambda *_: pytest.fail("settings scanned a directory"))
    client = TestClient(app)
    admin = client.get("/api/gpu/settings").json()["data"]["storage_status"]
    common = {"mode": "drive_hot_cache", "eviction_enabled": True}
    assert admin == {
        **common,
        **state,
        "cache_max_bytes": MB,
        "cache_target_bytes": MB,
        "disk_total_bytes": 20 * 1024**3,
        "disk_used_bytes": 18 * 1024**3,
        "disk_free_bytes": 2 * 1024**3,
        "disk_low_warning": True,
    }
    for role in ("user", "admin"):
        user.update(id="member", role=role)
        assert client.get("/api/gpu/settings").json()["data"]["storage_status"] == common
    assert disk_usage.call_count == 1


@pytest.mark.parametrize("total,used,free,low", [(20, 17, 3, False), (5, 4, 1, True), (20, 18, 2, True)])
def test_disk_warning_thresholds_and_bad_state_fallback(repo, tmp_path, monkeypatch, total, used, free, low):
    _write(tmp_path / "assets" / ".cache-gc.state.json", b"{invalid")
    monkeypatch.setattr(gc.shutil, "disk_usage", lambda _: (total * 1024**3, used * 1024**3, free * 1024**3))
    status = gc.read_storage_status(is_admin=True)
    assert status["disk_low_warning"] is low and status["last_run_at"] is None
    assert gc.cache_gc_stale()


@pytest.mark.parametrize("interval,threshold", [(5, 180), (120, 360)])
def test_worker_fallback_threshold(repo, monkeypatch, interval, threshold):
    monkeypatch.setattr(settings, "local_artifact_cache_evict_interval_s", interval)
    assert gc.cache_gc_stale()
    gc.run_cache_gc(repo.store)
    monkeypatch.setattr(gc.time, "time", lambda: NOW + threshold)
    assert not gc.cache_gc_stale()
    monkeypatch.setattr(gc.time, "time", lambda: NOW + threshold + 1)
    assert gc.cache_gc_stale()


@pytest.mark.parametrize(
    "mode,stale,runs", [("watchdog", False, 2), ("worker", False, 0), ("worker", True, 2)]
)
def test_worker_loop_interval_and_failure_isolation(repo, monkeypatch, mode, stale, runs):
    from app.gpu import ccu

    ticks = iter([0, 4, 5])
    now = 0
    scheduler = Mock()
    scheduler.tick.return_value = scheduler.watchdog.return_value = {}

    def sleep(_):
        nonlocal now
        now = next(ticks, None)
        if now is None:
            worker.running = False

    monkeypatch.setattr(worker, "running", True)
    monkeypatch.setattr(worker, "time", SimpleNamespace(time=lambda: NOW, monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(worker, "Store", lambda _: repo.store)
    monkeypatch.setattr(worker, "Scheduler", lambda _: scheduler)
    monkeypatch.setattr(worker.signal, "signal", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["worker", mode])
    monkeypatch.setattr(ccu, "tick_ccu", lambda _: None)
    monkeypatch.setattr(settings, "local_artifact_cache_evict_interval_s", 5)
    monkeypatch.setattr(worker, "cache_gc_stale", lambda: stale)
    collect = Mock(side_effect=OSError("unavailable"))
    monkeypatch.setattr(worker, "run_cache_gc", collect)
    worker.main()
    assert collect.call_count == runs
    assert (scheduler.watchdog if mode == "watchdog" else scheduler.tick).call_count == 4
