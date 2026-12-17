"""Offline tests for multi-workflow local env pool (.env-pool) and warm tree pool (.warm-pool)."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import shutil
import tarfile
from pathlib import Path

import pytest
from app.gpu import runtime_worker as worker

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40


def _build_env_archive(
    archive_path: Path,
    key: str,
    commit: str,
    site_files: dict[str, bytes],
    *,
    removed: list[str] | None = None,
    custom_dirs: list[str] | None = None,
) -> str:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "w:gz") as tar:
        main_py = f"# comfy {commit}\n".encode("utf-8")
        info = tarfile.TarInfo("ComfyUI/main.py")
        info.size = len(main_py)
        tar.addfile(info, io.BytesIO(main_py))

        req_txt = b"einops\n"
        rinfo = tarfile.TarInfo("ComfyUI/requirements.txt")
        rinfo.size = len(req_txt)
        tar.addfile(rinfo, io.BytesIO(req_txt))

        for dname in custom_dirs or []:
            init_b = f"# node {dname}\n".encode("utf-8")
            ninfo = tarfile.TarInfo(f"ComfyUI/custom_nodes/{dname}/__init__.py")
            ninfo.size = len(init_b)
            tar.addfile(ninfo, io.BytesIO(init_b))

        for rel, content in site_files.items():
            sinfo = tarfile.TarInfo(f"site/{rel}")
            sinfo.size = len(content)
            tar.addfile(sinfo, io.BytesIO(content))

        meta = json.dumps({"key": key, "removed": list(removed or [])}).encode("utf-8")
        minfo = tarfile.TarInfo("env.json")
        minfo.size = len(meta)
        tar.addfile(minfo, io.BytesIO(meta))

    return hashlib.sha256(archive_path.read_bytes()).hexdigest()


class _FakeEnvDriveCache:
    def __init__(self):
        self.entries: dict[str, tuple[Path, str]] = {}
        self.fetch_calls: list[str] = []

    def register(self, key: str, archive_path: Path, sha256: str) -> None:
        self.entries[f"env/{key}.tar.gz"] = (archive_path, sha256)

    def lookup(self, target: str, sha256: str | None, size: int | None) -> dict | None:
        item = self.entries.get(target)
        if not item:
            return None
        path, sha = item
        return {
            "id": target,
            "size": str(path.stat().st_size),
            "appProperties": {"sha256": sha, "size": str(path.stat().st_size)},
        }

    def fetch(self, entry: dict, destination: Path, *, sha256: str | None = None) -> None:
        key = entry["id"]
        self.fetch_calls.append(key)
        src, _sha = self.entries[key]
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, destination)


def test_warm_pool_preserves_multiple_workflows_and_switches_site_packages_without_redownload(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ENV_POOL_MIN_FREE_BYTES", 0)
    site_dir = tmp_path / "site-packages"
    site_dir.mkdir()
    monkeypatch.setattr(worker, "_site_dir", lambda: site_dir)
    monkeypatch.setattr(worker, "_requirements_hash", lambda c, t: "reqa11111111" if c == COMMIT_A else "reqb22222222")
    monkeypatch.setattr(worker, "_verify_checkout", lambda comfy, commit: None)
    monkeypatch.setattr(worker, "_verify_custom_nodes", lambda comfy, nodes: None)

    key_a = worker._env_key(COMMIT_A, 10, [], req_hash="reqa11111111")
    key_b = worker._env_key(COMMIT_B, 10, [], req_hash="reqb22222222")

    arc_a = tmp_path / "archives" / "a.tar.gz"
    arc_b = tmp_path / "archives" / "b.tar.gz"
    sha_a = _build_env_archive(
        arc_a,
        key_a,
        COMMIT_A,
        {"pkg_shared/ver.py": b'VER = "A"', "pkg_a_only/ok.py": b'OK = "A"'},
    )
    sha_b = _build_env_archive(
        arc_b,
        key_b,
        COMMIT_B,
        {"pkg_shared/ver.py": b'VER = "B"'},
        removed=["pkg_a_only"],
    )

    cache = _FakeEnvDriveCache()
    cache.register(key_a, arc_a, sha_a)
    cache.register(key_b, arc_b, sha_b)

    w_a = [{"target": "checkpoints/a.safetensors", "sha256": "1" * 64, "size": 5, "source": "drive", "drive_file_id": "1" * 20}]
    w_b = [{"target": "checkpoints/b.safetensors", "sha256": "2" * 64, "size": 6, "source": "drive", "drive_file_id": "2" * 20}]
    fp_a = worker._warm_fingerprint(COMMIT_A, [], w_a)
    fp_b = worker._warm_fingerprint(COMMIT_B, [], w_b)

    # Run 1: Workflow A (cold Drive fetch)
    exec1 = tmp_path / "run" / "exec-1"
    exec1.mkdir(parents=True)
    assert not worker._warm_take(exec1, fp_a, [], w_a)
    env_a = worker._restore_env(exec1, COMMIT_A, 60, cache, build=False)
    assert env_a["source"] == "drive"
    (exec1 / "ComfyUI" / "models" / "checkpoints").mkdir(parents=True, exist_ok=True)
    (exec1 / "ComfyUI" / "models" / "checkpoints" / "a.safetensors").write_bytes(b"12345")
    worker._warm_put(exec1, fp_a, env_key=env_a["key"])
    assert (site_dir / "pkg_shared" / "ver.py").read_text() == 'VER = "A"'
    assert (site_dir / "pkg_a_only" / "ok.py").read_text() == 'OK = "A"'

    # Run 2: Switch to Workflow B (cold Drive fetch for B; A is archived into .warm-pool)
    exec2 = tmp_path / "run" / "exec-2"
    exec2.mkdir(parents=True)
    assert not worker._warm_take(exec2, fp_b, [], w_b)
    env_b = worker._restore_env(exec2, COMMIT_B, 60, cache, build=False)
    assert env_b["source"] == "drive"
    (exec2 / "ComfyUI" / "models" / "checkpoints").mkdir(parents=True, exist_ok=True)
    (exec2 / "ComfyUI" / "models" / "checkpoints" / "b.safetensors").write_bytes(b"123456")
    worker._warm_put(exec2, fp_b, env_key=env_b["key"])
    assert (site_dir / "pkg_shared" / "ver.py").read_text() == 'VER = "B"'
    assert not (site_dir / "pkg_a_only").exists()
    assert (tmp_path / "run" / ".warm-pool" / fp_a / "ComfyUI").is_dir()

    # Run 3: Switch BACK to Workflow A -> 0 Drive downloads + site-packages switched back to A!
    exec3 = tmp_path / "run" / "exec-3"
    exec3.mkdir(parents=True)
    meta_a: dict = {}
    assert worker._warm_take(exec3, fp_a, [], w_a, meta_out=meta_a) is True
    assert meta_a["env_key"] == key_a
    assert len(cache.fetch_calls) == 2
    assert (site_dir / "pkg_shared" / "ver.py").read_text() == 'VER = "A"'
    assert (site_dir / "pkg_a_only" / "ok.py").read_text() == 'OK = "A"'
    assert (exec3 / "ComfyUI" / "models" / "checkpoints" / "a.safetensors").is_file()
    worker._warm_put(exec3, fp_a, env_key=meta_a["env_key"])

    # Run 4: Switch BACK to Workflow B -> 0 Drive downloads + site-packages switched back to B!
    exec4 = tmp_path / "run" / "exec-4"
    exec4.mkdir(parents=True)
    meta_b: dict = {}
    assert worker._warm_take(exec4, fp_b, [], w_b, meta_out=meta_b) is True
    assert meta_b["env_key"] == key_b
    assert len(cache.fetch_calls) == 2
    assert (site_dir / "pkg_shared" / "ver.py").read_text() == 'VER = "B"'
    assert not (site_dir / "pkg_a_only").exists()
    assert (exec4 / "ComfyUI" / "models" / "checkpoints" / "b.safetensors").is_file()


def test_env_pool_local_hit_skips_drive_download_and_gzip_for_same_env_key(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ENV_POOL_MIN_FREE_BYTES", 0)
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    monkeypatch.setattr(worker, "_site_dir", lambda: site_dir)
    monkeypatch.setattr(worker, "_requirements_hash", lambda c, t: "req111111111")
    monkeypatch.setattr(worker, "_verify_checkout", lambda comfy, commit: None)
    monkeypatch.setattr(worker, "_verify_custom_nodes", lambda comfy, nodes: None)

    key = worker._env_key(COMMIT_A, 10, [], req_hash="req111111111")
    arc = tmp_path / "env.tar.gz"
    sha = _build_env_archive(arc, key, COMMIT_A, {"custom_dep/mod.py": b"ok = True"})

    cache = _FakeEnvDriveCache()
    cache.register(key, arc, sha)

    exec1 = tmp_path / "work" / "e1"
    exec1.mkdir(parents=True)
    r1 = worker._restore_env(exec1, COMMIT_A, 60, cache, build=False)
    assert r1["source"] == "drive"
    assert len(cache.fetch_calls) == 1

    # Second restore of the same env_key (even for a different variant/fingerprint) must NOT touch Drive.
    monkeypatch.setattr(
        cache,
        "fetch",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not download from Drive on local env pool hit")),
    )
    exec2 = tmp_path / "work" / "e2"
    exec2.mkdir(parents=True)
    r2 = worker._restore_env(exec2, COMMIT_A, 60, cache, build=False)
    assert r2["source"] == "local_env_pool"
    assert r2["key"] == key
    assert (exec2 / "ComfyUI" / "main.py").is_file()
    assert (site_dir / "custom_dep" / "mod.py").read_text() == "ok = True"


def test_warm_take_refuses_parked_tree_when_env_pool_snapshot_missing_and_site_differs(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ENV_POOL_MIN_FREE_BYTES", 0)
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    monkeypatch.setattr(worker, "_site_dir", lambda: site_dir)
    monkeypatch.setattr(worker, "_requirements_hash", lambda c, t: "reqa" if c == COMMIT_A else "reqb")
    monkeypatch.setattr(worker, "_verify_checkout", lambda comfy, commit: None)
    monkeypatch.setattr(worker, "_verify_custom_nodes", lambda comfy, nodes: None)

    key_a = worker._env_key(COMMIT_A, 10, [], req_hash="reqa")
    key_b = worker._env_key(COMMIT_B, 10, [], req_hash="reqb")
    w_a = [{"target": "checkpoints/a.safetensors", "sha256": "1" * 64, "size": 4, "source": "drive", "drive_file_id": "1" * 20}]
    fp_a = worker._warm_fingerprint(COMMIT_A, [], w_a)

    # Park tree A in .warm-pool with env_key=key_a while active site is key_b, and missing .env-pool/key_a
    exec_root = tmp_path / "run" / "e1"
    exec_root.mkdir(parents=True)
    slot = tmp_path / "run" / ".warm-pool" / fp_a
    (slot / "ComfyUI" / "models" / "checkpoints").mkdir(parents=True)
    (slot / "ComfyUI" / "models" / "checkpoints" / "a.safetensors").write_bytes(b"1234")
    worker._atomic_json(slot / "state.json", {"fingerprint": fp_a, "env_key": key_a, "saved_at": 100.0})
    worker._env_pool_set_active(tmp_path / "run" / ".env-pool", key_b)

    # Must refuse to run A with B's site-packages when .env-pool/key_a is unavailable
    assert worker._warm_take(exec_root, fp_a, [], w_a) is False


def test_warm_pool_and_env_pool_evict_lru_beyond_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ENV_POOL_MIN_FREE_BYTES", 0)
    monkeypatch.setattr(worker, "ENV_POOL_MAX_ENTRIES", 2)
    monkeypatch.setattr(worker, "WARM_POOL_MAX_ENTRIES", 2)

    clock = {"now": 1000.0}
    monkeypatch.setattr(worker.time, "time", lambda: (clock.update(now=clock["now"] + 10.0) or clock["now"]))

    env_pool = tmp_path / ".env-pool"
    for idx in range(4):
        stage = tmp_path / f"stage-{idx}"
        (stage / "ComfyUI").mkdir(parents=True)
        (stage / "ComfyUI" / "main.py").write_text(f"# {idx}", encoding="utf-8")
        (stage / "env.json").write_text(json.dumps({"key": f"comfy-env-{idx}", "removed": []}), encoding="utf-8")
        assert worker._env_pool_save(env_pool, f"comfy-env-{idx}", stage) is True

    remaining_envs = sorted(p.name for p in env_pool.iterdir() if p.is_dir())
    assert remaining_envs == ["comfy-env-2", "comfy-env-3"]

    # Park 4 distinct workflows in sequence via _warm_put -> .warm holds newest, .warm-pool keeps top 2 archived
    fps = [hashlib.sha256(f"wf-{idx}".encode()).hexdigest() for idx in range(4)]
    for idx, fp in enumerate(fps):
        exec_dir = tmp_path / f"exec-{idx}"
        (exec_dir / "ComfyUI").mkdir(parents=True)
        (exec_dir / "ComfyUI" / "main.py").write_text(f"# wf {idx}", encoding="utf-8")
        worker._warm_put(exec_dir, fp, env_key="comfy-env-3")

    warm_pool = tmp_path / ".warm-pool"
    pooled = {p.name for p in warm_pool.iterdir() if p.is_dir()}
    assert pooled == {fps[1], fps[2]}
    assert json.loads((tmp_path / ".warm" / "state.json").read_text())["fingerprint"] == fps[3]

def test_switching_workflows_restores_pristine_colab_package_and_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ENV_POOL_MIN_FREE_BYTES", 0)
    pool = tmp_path / "pool"
    site = tmp_path / "site"
    package = site / "preinstalled"
    package.mkdir(parents=True)
    (package / "version.py").write_text("base")
    (package / "base_only.py").write_text("original")
    metadata = site / "base.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("base metadata")
    for key, commit, files, removed in (
        ("workflow-a", COMMIT_A, {"preinstalled/version.py": b"upgraded", "only_a.py": b"a"}, ["base.dist-info"]),
        ("workflow-b", COMMIT_B, {"only_b.py": b"b"}, []),
    ):
        archive = tmp_path / f"{key}.tar.gz"
        _build_env_archive(archive, key, commit, files, removed=removed)
        root = tmp_path / key
        root.mkdir()
        worker._unpack_env(archive, root, site, env_pool_dir=pool, env_key=key)
        if key == "workflow-a":
            assert (package / "version.py").read_text() == "upgraded"
            assert not metadata.exists()
    assert (package / "version.py").read_text() == "base"
    assert (metadata / "METADATA").read_text() == "base metadata"
    (package / "version.py").write_text("live mutation")
    assert worker._activate_env_site(pool, "workflow-a", site)
    assert (package / "version.py").read_text() == "upgraded"
    assert not (package / "base_only.py").exists()
    assert not metadata.exists() and not (site / "only_b.py").exists()
    assert worker._activate_env_site(pool, "workflow-b", site)
    assert (package / "version.py").read_text() == "base"
    assert (package / "base_only.py").read_text() == "original"
    assert (metadata / "METADATA").read_text() == "base metadata"
    assert not (site / "only_a.py").exists()


@pytest.mark.parametrize("entry_kind", ["directory", "symlink"])
def test_env_activation_backs_up_and_restores_preinstalled_entries_across_devices(tmp_path, monkeypatch, entry_kind):
    pool = tmp_path / "pool"
    site = tmp_path / "site"
    site.mkdir()
    package = site / "preinstalled"
    if entry_kind == "directory":
        package.mkdir()
        (package / "version.py").write_text("base")
    else:
        (site / "base.py").write_text("base")
        try:
            package.symlink_to("base.py")
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            pytest.skip("Windows symlink creation requires Developer Mode or elevated privileges")

    for key in ("workflow-a", "workflow-b"):
        env = pool / key
        (env / "ComfyUI").mkdir(parents=True)
        (env / "ready.ok").write_text("{}")
        (env / "env.json").write_text('{"removed": []}')
    replacement = pool / "workflow-a" / "site" / package.name
    replacement.parent.mkdir()
    replacement.write_text("replacement")

    backup = pool / "_base_backup" / package.name
    rename = os.rename
    rejected = []

    def cross_device(src, dst, *args, **kwargs):
        if Path(src) == package and Path(dst) == backup:
            rejected.append((Path(src), Path(dst)))
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(Path, "rename", cross_device)
    monkeypatch.setattr(os, "rename", cross_device)
    assert worker._activate_env_site(pool, "workflow-a", site) is True
    assert rejected == [(package, backup)]
    assert package.read_text() == "replacement"
    assert worker._activate_env_site(pool, "workflow-b", site) is True
    if entry_kind == "directory":
        assert (backup / "version.py").read_text() == (package / "version.py").read_text() == "base"
    else:
        assert backup.readlink() == package.readlink() == Path("base.py")
        assert package.read_text() == "base"
