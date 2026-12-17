"""Offline checks for the asset/Drive contract shared by commit, eviction and delivery."""

import base64
import hashlib
import os
import time
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app import storage
from app.config import Settings, settings
from app.db import Store
from app.gpu.artifacts import ArtifactError, LocalArtifactStore
from app.gpu.drive import DriveStorage
from app.gpu.output_protocol import commit_output
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from app.gpu.workbench import WorkbenchService
from app.presenters import public_asset
from app.storage import DriveBinding, resolve_asset_drive_binding
from PIL import Image


@pytest.fixture
def repo():
    return Repository(Store("sqlite://"))


@pytest.fixture
def manifest(tmp_path):
    source = tmp_path / "result.png"
    Image.new("RGB", (960, 640), "green").save(source)
    objects = LocalArtifactStore(tmp_path / "assets" / "artifacts")
    return objects.publish_file("member", "exec", source, "image/png")


JOB = {"id": "job", "owner_id": "member", "execution_id": "exec", "provider": "colab", "project_id": "p"}
SHA = hashlib.sha256(b"data").hexdigest()
LEGACY = {
    "owner_id": "member",
    "storage_key": "artifacts/old.data",
    "mime": "video/mp4",
    "size": 4,
    "sha256": SHA,
    "cloud_record": {"id": "remote", "verified": True, "sha256": SHA, "size": "4"},
}
FILE = {"kind": "drive_file", "state": "verified", "sha256": SHA, "remote_id": "remote"}


def test_defaults_env_and_clamps(monkeypatch):
    for name in Settings.model_fields:
        if name.startswith("local_"):
            monkeypatch.delenv(name.upper(), raising=False)
    config = Settings(_env_file=None)
    assert config.local_artifact_cache_max_mb == config.effective_local_artifact_cache_target_mb == 0
    assert config.local_artifact_cache_target_mb is None
    assert config.local_artifact_cache_evict_interval_s == config.local_artifact_cache_touch_throttle_s == 60
    assert config.local_artifact_cache_min_age_s == 300
    assert config.local_artifact_orphan_grace_s == 3600
    assert config.local_drive_stream_max_concurrency == 8
    assert config.local_artifact_cache_backfill_max_mb == 0
    monkeypatch.setenv("LOCAL_ARTIFACT_CACHE_MAX_MB", "4096")
    assert Settings(_env_file=None).effective_local_artifact_cache_target_mb == 3276
    for target, expected in [(-1, 3276), (0, 3276), (123, 123), (4097, 4096)]:
        monkeypatch.setenv("LOCAL_ARTIFACT_CACHE_TARGET_MB", str(target))
        assert Settings(_env_file=None).effective_local_artifact_cache_target_mb == expected
    assert (
        Settings(
            _env_file=None, local_artifact_cache_max_mb=1, local_artifact_cache_target_mb=0
        ).effective_local_artifact_cache_target_mb
        == 1
    )
    config = Settings(_env_file=None, **{k: -1 for k in Settings.model_fields if k.startswith("local_")})
    assert config.local_artifact_cache_max_mb == config.effective_local_artifact_cache_target_mb == 0
    assert config.local_artifact_cache_evict_interval_s == 5
    assert config.local_artifact_cache_min_age_s == config.local_artifact_orphan_grace_s == 0
    assert config.local_artifact_cache_touch_throttle_s == config.local_artifact_cache_backfill_max_mb == 0
    assert config.local_drive_stream_max_concurrency == 1


def test_drive_chunked_and_inline_commit_use_actual_shared_drive_after_delegation(
    repo, manifest, monkeypatch
):
    monkeypatch.setenv("GPU_STORAGE", "drive")
    repo.store.create(
        "users", "member", {"compute_policy": {"allowed_account_ids": ["compute"]}}, record_id="member"
    )
    repo.create("accounts", "owner", {"drive_account_id": "disk"}, record_id="compute")
    repo.create("accounts", "owner", {}, record_id="disk")
    raw = (settings.data_dir / "result.png").read_bytes()
    inline = {
        "filename": "inline.png",
        "mime": "image/png",
        "content": base64.b64encode(raw).decode(),
        "content_encoding": "base64",
        "metadata": {"drive_account_id": "forged", "local_state": "evicted"},
    }
    job = repo.create(
        "jobs",
        "member",
        {
            **JOB,
            "state": "uploading",
            "account_id": "compute",
            "outputs": [manifest, inline],
        },
        record_id="job",
    )
    # Use the real Drive adapter and its verified gpu_files rows, with only remote I/O stubbed.
    remote = {"result.png": raw}

    def find_existing(self, name, *args):
        if name in remote:
            return {"id": name, "size": str(len(remote[name]))}

    def upload(self, name, content, *args):
        remote[name] = content
        return {"id": name, "size": len(content)}

    def download(self, file_id, limit):
        content = remote[file_id]
        assert len(content) == limit
        return len(content), hashlib.sha256(content).hexdigest()

    monkeypatch.setattr(DriveStorage, "_job_parent", lambda self, key: "folder")
    monkeypatch.setattr(DriveStorage, "_find_existing_file", find_existing)
    monkeypatch.setattr(DriveStorage, "_upload", upload)
    monkeypatch.setattr(DriveStorage, "_media_download", download)
    start = time.time()
    result = Scheduler(repo)._upload(job)
    assert result["state"] == "cleaning_up"
    assert len(result["output_asset_ids"]) == 2
    drive = DriveStorage(job, repo)
    repo.store.update("users", "member", {"compute_policy": {"account_access": "none"}})
    repo.update("accounts", "compute", {"drive_account_id": "another-disk"}, "owner")
    for aid, name, key in zip(
        result["output_asset_ids"],
        ["result.png", "1-inline.png"],
        ["outputs/job/exec/result.png", "outputs/job/1-inline.png"],
        strict=True,
    ):
        asset = repo.store.get("assets", aid, "member")
        cloud = asset["cloud_record"]
        assert cloud["id"] == asset["drive_file_id"] == name
        assert cloud["provider"] == asset["storage_provider"] == "drive"
        assert cloud["storage_key"] == key != asset["storage_key"]
        assert cloud["account_id"] == asset["drive_account_id"] == "disk"
        assert cloud["credential_owner_id"] == asset["drive_credential_owner_id"] == "owner"
        assert asset["drive_binding_version"] == 1
        assert cloud["verified"] is asset["drive_verified"] is True
        assert isinstance(cloud["uploaded_at"], float)
        assert start <= cloud["uploaded_at"] == asset["drive_uploaded_at"] <= time.time()
        assert asset["local_state"] == "cached"
        assert asset["local_evicted_at"] is None and asset["eviction_protected"] is False
        assert resolve_asset_drive_binding(repo, asset) == DriveBinding(
            name,
            "disk",
            "owner",
            manifest["sha256"],
            len(raw),
            "image/png",
            asset["storage_key"],
        )
        # A local match on either upload API must retain the same resolved identity.
        repeated = (
            drive.put_file(key, storage.asset_path(asset), "image/png")
            if name == "result.png"
            else drive.put(key, raw, "image/png")
        )
        assert repeated["provider"] == "drive" and repeated["storage_key"] == key
        assert repeated["account_id"] == "disk" and repeated["id"] == name
        assert repeated["credential_owner_id"] == "owner"
        assert isinstance(repeated["uploaded_at"], float)


def test_commit_prewarms_and_deletes_only_artifact_siblings(repo, manifest):
    asset = commit_output(repo.store, JOB, manifest, {})
    assert asset["storage_provider"] == "local" and asset["local_state"] == "local_only"
    thumb = storage.thumbnail_path(asset)
    with Image.open(thumb) as image:
        assert image.format == "WEBP" and image.size == (480, 320)
    path = storage.asset_path(asset)
    assert path.name == manifest["artifact_id"] + ".data"
    path.with_suffix(".tmp").touch()
    other = path.with_name("f" * 32 + ".json")
    other.touch()
    files = [path, path.with_suffix(".json"), path.with_suffix(".tmp"), thumb]
    assert all(file.is_file() for file in files)
    storage.delete_asset_file(asset)
    storage.delete_asset_file(asset)
    assert not any(file.exists() for file in files)
    assert other.is_file()


def test_thumbnail_failure_is_nonfatal_and_video_skips_prewarm(repo, manifest, tmp_path, monkeypatch):
    generate = Mock(side_effect=OSError("disk full"))
    monkeypatch.setattr(storage, "ensure_thumbnail", generate)
    asset = commit_output(repo.store, JOB, manifest, {})
    generate.assert_called_once_with(asset)
    assert repo.store.get("assets", asset["id"], "member") == asset
    source = tmp_path / "result.mp4"
    source.write_bytes(b"0000ftypisom")
    item = LocalArtifactStore(tmp_path / "assets" / "artifacts").publish_file(
        "member", "exec", source, "video/mp4"
    )
    video = commit_output(repo.store, JOB, item, {})
    assert video["mime"] == "video/mp4" and generate.call_count == 1


def test_unverified_cloud_file_never_commits(repo, manifest):
    cloud = {
        "id": "bad",
        "provider": "drive",
        "verified": False,
        "size": manifest["size_bytes"],
        "sha256": manifest["sha256"],
    }
    with pytest.raises(ArtifactError, match="cloud file"):
        commit_output(repo.store, JOB, manifest, {}, SimpleNamespace(put_file=lambda *args: cloud))
    assert not repo.store.list("assets", "member")


def test_inline_rejects_failed_readback_and_ignores_executor_binding_when_local(repo, manifest, monkeypatch):
    forged = {
        **LEGACY,
        "drive_binding_version": 1,
        "drive_account_id": "disk",
        "drive_verified": True,
        "storage_provider": "drive",
        "local_state": "cached",
    }
    raw = (settings.data_dir / "result.png").read_bytes()
    output = {
        "filename": "out.png",
        "mime": manifest["mime"],
        "metadata": forged,
        "content": base64.b64encode(raw).decode(),
        "content_encoding": "base64",
    }
    job = repo.create("jobs", "member", {**JOB, "state": "uploading", "outputs": [output]}, record_id="job")
    monkeypatch.setenv("GPU_STORAGE", "drive")
    monkeypatch.setattr(DriveStorage, "put", lambda *args: forged["cloud_record"])
    monkeypatch.setattr(DriveStorage, "verify", lambda *args: False)
    scheduler = Scheduler(repo)
    attempt = scheduler._upload(job)
    assert attempt["upload_attempts"] == 1 and not repo.store.list("assets", "member")
    monkeypatch.setenv("GPU_STORAGE", "local")
    result = scheduler._upload(attempt)
    asset = repo.store.get("assets", result["output_asset_ids"][0], "member")
    assert asset["storage_provider"] == "local" and asset["local_state"] == "local_only"
    assert "cloud_record" not in asset and "drive_verified" not in asset
    assert resolve_asset_drive_binding(repo, asset) is None


def test_manual_upload_and_mock_cannot_acquire_drive_binding(repo, manifest, monkeypatch):
    monkeypatch.setenv("GPU_STORAGE", "drive")
    raw = (settings.data_dir / "result.png").read_bytes()
    manual = storage.save_asset(repo.store, "member", "p", raw, "upload.png")
    forged = {
        **LEGACY,
        "drive_binding_version": 1,
        "drive_file_id": "forged",
        "drive_verified": True,
        "storage_provider": "drive",
        "local_state": "cached",
    }
    mock = commit_output(repo.store, {**JOB, "provider": "mock"}, manifest, forged)
    for asset in (manual, mock):
        assert asset["storage_provider"] == "local" and asset["local_state"] == "local_only"
        assert "cloud_record" not in asset and "drive_binding_version" not in asset
        assert resolve_asset_drive_binding(repo, asset) is None


@pytest.mark.parametrize("account", [None, "own"])
def test_legacy_unique_account_including_default_slot(repo, account):
    repo.create("accounts", "member", {}, record_id="own")
    row = {**FILE, "account_id": account} if account else FILE
    repo.create("files", "member", row)
    repo.create("files", "member", {**row, "remote_id": None, "remote_file_id": "remote"})
    assert resolve_asset_drive_binding(repo, LEGACY) == DriveBinding(
        "remote",
        account,
        "member",
        SHA,
        4,
        "video/mp4",
        LEGACY["storage_key"],
    )
    repo.create("files", "member", {**FILE, "account_id": "other"})
    assert resolve_asset_drive_binding(repo, LEGACY) is None


def test_legacy_requires_matching_owner_kind_state_remote_and_digest(repo):
    repo.create("files", "other", FILE)
    for change in (
        {"kind": "drive_upload_session"},
        {"state": "uploading"},
        {"remote_id": "other"},
        {"sha256": "b" * 64},
    ):
        repo.create("files", "member", {**FILE, **change})
    assert resolve_asset_drive_binding(repo, LEGACY) is None
    repo.create("files", "member", {**FILE, "remote_id": None, "remote_file_id": "remote"})
    assert resolve_asset_drive_binding(repo, LEGACY).drive_account_id is None


@pytest.mark.parametrize("owner", ["member", "owner"])
@pytest.mark.parametrize("flag", ["removed", "disconnecting"])
def test_inactive_account_and_synthetic_tenant_cannot_use_shared_credentials(repo, owner, flag):
    repo.create("accounts", owner, {}, record_id="disk")
    repo.create("files", "member", {**FILE, "account_id": "disk"})
    asset = {
        **LEGACY,
        "drive_binding_version": 1,
        "drive_account_id": "disk",
        "drive_credential_owner_id": "owner",
    }
    for candidate in (asset, LEGACY):
        binding = resolve_asset_drive_binding(repo, candidate)
        if owner == "owner":
            assert binding is None
        else:
            assert binding.credential_owner_id == "member"
    repo.store.create("users", "member", {"compute_policy": {"account_access": "none"}}, record_id="member")
    for candidate in (asset, LEGACY):
        assert resolve_asset_drive_binding(repo, candidate).credential_owner_id == owner
    repo.update("accounts", "disk", {flag: True}, owner)
    for candidate in (asset, LEGACY):
        assert resolve_asset_drive_binding(repo, candidate) is None


def test_explicit_default_slot_does_not_guess_from_file_rows(repo):
    repo.create("files", "member", {**FILE, "account_id": "wrong"})
    asset = {
        **LEGACY,
        "drive_binding_version": 1,
        "drive_account_id": None,
        "drive_verified": True,
        "cloud_record": {**LEGACY["cloud_record"], "verified": False},
    }
    binding = resolve_asset_drive_binding(repo, asset)
    assert binding.drive_account_id is None and binding.credential_owner_id == "member"
    assert resolve_asset_drive_binding(repo, {**asset, "drive_binding_version": 2}) is None
    assert resolve_asset_drive_binding(repo, {**asset, "drive_file_id": "different"}) is None
    assert resolve_asset_drive_binding(repo, {**asset, "drive_account_id": "missing"}) is None


@pytest.mark.parametrize(
    "patch",
    [
        {"verified": 1},
        {"id": " "},
        {"id": 1},
        {"sha256": None},
        {"sha256": "b" * 64},
        {"size": "5"},
        {"size": True},
        {"size": 4.5},
        {"size": "invalid"},
        {"account_id": "wrong"},
    ],
)
def test_binding_rejects_unverified_or_inconsistent_remote_metadata(repo, patch):
    asset = {
        **LEGACY,
        "drive_binding_version": 1,
        "drive_account_id": None,
        "cloud_record": {**LEGACY["cloud_record"], **patch},
    }
    assert resolve_asset_drive_binding(repo, asset) is None


def test_public_asset_is_stat_free_and_leaves_input_unchanged(monkeypatch):
    asset = {
        **LEGACY,
        "drive_account_id": "disk",
        "drive_credential_owner_id": "owner",
        "drive_binding_version": 1,
        "cloud_record": {
            **LEGACY["cloud_record"],
            "account_id": "disk",
            "credential_owner_id": "owner",
            "storage_key": "hidden",
        },
    }
    before = deepcopy(asset)
    with monkeypatch.context() as patch:
        patch.setattr(storage.Path, "stat", Mock(side_effect=AssertionError("unexpected disk access")))
        public = public_asset(asset)
    assert asset == before
    assert not {
        "drive_account_id",
        "drive_credential_owner_id",
        "drive_binding_version",
        "owner_id",
        "storage_key",
    }.intersection(public)
    assert public["cloud_record"] == LEGACY["cloud_record"]
    assert public["local_cached"] is True and public["storage_location"] == "drive_cached"
    evicted = public_asset({**asset, "local_state": "evicted"})
    assert evicted["local_cached"] is False and evicted["storage_location"] == "drive_only"
    assert public_asset({"drive_verified": True})["storage_location"] == "drive_cached"
    assert public_asset({"cloud_record": {"verified": 1}})["storage_location"] == "local"
    assert public_asset({}) == {"storage_location": "local", "local_cached": True}


def test_preview_artifacts_strips_shared_drive_identity_and_storage_keys(repo):
    private = {"account_id": "disk", "credential_owner_id": "owner", "storage_key": "private"}
    asset = repo.store.create("assets", "member", {
        **private, "drive_account_id": "disk", "drive_credential_owner_id": "owner",
        "drive_binding_version": 1, "drive_file_id": "remote", "drive_verified": True,
        "cloud_record": {**LEGACY["cloud_record"], **private},
    })
    instance = {"id": "mock", "provider": "mock"}
    job = repo.create("jobs", "member", {"instance_id": instance["id"], "output_asset_ids": [asset["id"]]})
    result = WorkbenchService(repo).execute("member", instance, "preview_artifacts", {"job_id": job["id"]})
    preview, = result["artifacts"]
    assert preview["id"] == asset["id"] and preview["storage_location"] == "drive_cached"
    assert not (set(private) | {"owner_id"}).intersection(preview)
    assert not any(key.startswith("drive_") for key in preview)
    assert preview["cloud_record"] == LEGACY["cloud_record"]


def test_shared_workflow_cannot_publish_new_drive_identity_fields(repo, monkeypatch):
    from app.gpu.google import GoogleService
    from app.main import cloud_sync_workflow

    monkeypatch.setenv("GPU_STORAGE", "drive")
    monkeypatch.setattr(GoogleService, "status", lambda self: {"drive": {"connected": True}})
    record = {"id": "file", "account_id": "disk", "credential_owner_id": "owner", "storage_key": "private"}
    monkeypatch.setattr(DriveStorage, "put", lambda *args: record)
    monkeypatch.setattr(DriveStorage, "verify", lambda *args: True)
    workflow = repo.create("workflows", "owner", {"workflow_key": "test", "workflow_version": 1})
    synced = cloud_sync_workflow(repo.store, "owner", workflow)
    assert list(synced["drive_files"].values()) == [{"id": "file"}] * 4


def test_delete_rejects_traversal_and_ignores_lookalike_sidecars(tmp_path):
    path = tmp_path / "assets" / "owner" / ("a" * 32 + ".data")
    path.parent.mkdir(parents=True)
    path.touch()
    path.with_suffix(".json").touch()
    for key in [str(path), "../outside", f"artifacts/../owner/{path.name}"]:
        with pytest.raises(ValueError):
            storage.delete_asset_file({"storage_key": key})
    assert path.is_file()
    storage.delete_asset_file({"storage_key": f"owner/{path.name}"})
    assert not path.exists() and path.with_suffix(".json").exists()


def test_touch_lru_throttles_at_exact_boundary_and_ignores_io_errors(tmp_path, monkeypatch):
    path = tmp_path / "local"
    path.touch()
    now = 1_700_000_000
    os.utime(path, (now, now))
    monkeypatch.setattr(settings, "local_artifact_cache_touch_throttle_s", 60)
    monkeypatch.setattr(storage, "time", SimpleNamespace(time=lambda: now))
    now += 59
    assert not storage.touch_asset_lru(path) and path.stat().st_mtime == now - 59
    now += 1
    assert storage.touch_asset_lru(path) and path.stat().st_mtime == now
    assert not storage.touch_asset_lru(path)
    now += 61
    assert storage.touch_asset_lru(path) and path.stat().st_mtime == now
    assert storage.touch_asset_lru(path, throttle_s=0)
    with monkeypatch.context() as patch:
        patch.setattr(os, "utime", Mock(side_effect=PermissionError))
        assert not storage.touch_asset_lru(path, throttle_s=0)
    path.unlink()
    assert not storage.touch_asset_lru(path)
