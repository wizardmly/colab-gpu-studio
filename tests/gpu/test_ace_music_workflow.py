"""Offline coverage of the built-in ACE Music graph and its complete output lifecycle."""

import hashlib
import json
import os
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from app import main, review_routes
from app.config import settings
from app.db import Store
from app.gpu import builtin, cache_gc, ccu, drive, rates
from app.gpu import runtime_worker as worker
from app.gpu.artifacts import LocalArtifactStore
from app.gpu.compute import GpuConfig, MockColabProvider, MockGPUExecutor
from app.gpu.manifest import _validate_graph, bind_parameters, resolve_parameters, validate_manifest
from app.gpu.registry import _PUBLISH_NODE_ALLOWLIST, Registry
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from app.security import encrypt_secret
from app.storage import asset_path, thumbnail_path, validate_audio_magic
from fastapi.testclient import TestClient

KEY = "ace-music-v1-flash"
VERSION = "1.0.0"
COMMIT = "eb65f84b8e01960a441a43ddd6b695ff02c5c2b8"
REVISION = "2af5ac7828712fb1cffb6aece3b57726e5cb9e3d"
CHECKPOINT = "ace_music_v1_flash_int8_convrot.safetensors"
CREDIT = {
    "text": "Powered by ACE Music",
    "url": "https://acemusic.ai",
    "notice": "ACE Music v1 Flash is licensed under the ACE Music v1 Flash Community License Agreement, "
              "Copyright © 2026 TimeDomain, Inc. All Rights Reserved.",
}
SPEC = {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"}
MIMES = {"mp3": "audio/mpeg", "wav": "audio/wav", "flac": "audio/flac"}
TEMPLATE = builtin._ROOT / f"{KEY}-{VERSION}.json"


@pytest.fixture
def site(monkeypatch):
    store = Store("sqlite://")
    repo = Repository(store)
    registry = Registry(repo)
    registry.bootstrap("owner")
    row = registry.get_workflow("owner", KEY, VERSION)
    store.create("projects", "owner", {"title": "Audio"}, record_id="project")
    monkeypatch.setitem(main.app.dependency_overrides, main.get_store, lambda: store)
    monkeypatch.setitem(main.app.dependency_overrides, main.current_user, lambda: {"id": "owner", "role": "admin"})
    client = TestClient(main.app)
    try:
        yield repo, client, row
    finally:
        client.close()
        store.engine.dispose()


def test_builtin_ace_credits_and_approval_gate(site):
    repo, client, row = site
    catalog = client.get("/api/gpu/workflows", params={"model_id": KEY}).json()["data"]
    assert len(catalog) == 1 and catalog[0]["manifest"]["attribution"] == CREDIT
    url = f"/api/gpu/workflows/{row['id']}"
    schema = client.get(url + "/schema").json()["data"]
    assert schema["attribution"] == CREDIT and schema["modality"] == "audio"
    assert schema["compute_spec"] == SPEC and schema["max_runtime_minutes"] == 30
    assert schema["typical_minutes"] == 3 and schema["prep_minutes"] == 4
    assert schema["estimated_units"] == round(3 * rates.minute_rate(SPEC), 3)
    assert "estimates" not in schema and rates.mode_param(schema) is None
    activation = client.get(url + "/activation").json()["data"]
    assert activation["workflow"]["state"] == "draft" and activation["workflow"]["active"] is False
    assert activation["model"]["license_accepted"] is False and activation["model"]["enabled"] is False
    assert activation["model"]["license"] == "ace-music-v1-flash-community-license-agreement"
    assert not repo.list("jobs") and not repo.list("leases")
    root = Path(__file__).resolve().parents[2]
    for path in (TEMPLATE, root / "NOTICE", root / "README.md", root / "README.en.md"):
        text = path.read_text(encoding="utf-8")
        assert CREDIT["url"] in text and CREDIT["notice"] in text
        if path.suffix == ".md":
            assert "Powered by [ACE Music](https://acemusic.ai)" in text


def test_native_graph_pins_and_parameter_contract(monkeypatch):
    bundle = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    manifest, graph, info = bundle["manifest"], bundle["api_graph"], bundle["object_info"]
    assert bundle["model"]["revision"] == REVISION
    assert bundle["model"]["modality"] == "audio" and manifest["executor"] == "comfyui"
    assert manifest["dependencies"]["comfyui_commit"] == manifest["comfy_commit"] == manifest["comfyui_commit"] == COMMIT
    assert manifest["dependencies"]["custom_nodes"] == manifest["custom_nodes"] == []
    assert manifest["dependencies"]["weight_files"] == manifest["weight_files"] == [{
        "repo_id": "Comfy-Org/ACE-Music-V1-Flash", "filename": f"checkpoints/{CHECKPOINT}",
        "target": f"checkpoints/{CHECKPOINT}", "size": 6916029163, "revision": REVISION,
        "sha256": "488199ccb20e60b094a89b4f0a1e3a1d490a474e82eafe81ccb7c8baaa7fa71f",
    }]
    assert len(graph) == 9 and graph["1"]["inputs"]["ckpt_name"] == CHECKPOINT
    assert {node["class_type"] for node in graph.values()} == set(info) == set(manifest["node_allowlist"])
    assert set(info) <= _PUBLISH_NODE_ALLOWLIST
    for node in graph.values():
        required = info[node["class_type"]]["input"]["required"]
        assert required.keys() <= node["inputs"].keys()
    sampler = info["KSampler"]["input"]["required"]
    assert "ab3" in sampler["sampler_name"][0] and "simple" in sampler["scheduler"][0]
    assert graph["6"]["inputs"] == {
        "model": ["1", 0], "seed": ["2", 0], "positive": ["3", 0], "negative": ["4", 0],
        "latent_image": ["5", 0], "steps": 15, "cfg": 1.0, "sampler_name": "ab3",
        "scheduler": "simple", "denoise": 1.0,
    }
    assert graph["7"]["inputs"] == {"samples": ["6", 0], "vae": ["1", 2]}
    normalized = validate_manifest(manifest, graph, info)
    specs = normalized["parameters"]
    assert {k for k, v in specs.items() if v.get("advanced")} == {"steps", "cfg", "seed", "use_abc", "loop_depth"}
    assert specs["caption"]["default"].strip()
    assert {k: v["default"] for k, v in specs.items() if k != "caption"} == {
        "lyrics": "", "duration": 120.0, "output_format": "mp3", "steps": 15,
        "cfg": 1.0, "use_abc": False, "loop_depth": 2, "seed": -1,
    }
    assert [o["value"] for o in specs["output_format"]["options"]] == list(MIMES)
    assert "typical_minutes" not in specs["output_format"]
    for bad in ({"batch_size": 2}, {"duration": 601}, {"duration": 9}, {"use_abc": "false"},
                {"seed": 2**32}, {"loop_depth": 9}, {"output_format": "opus"}, {"attribution": {}}):
        with pytest.raises(ValueError):
            resolve_parameters(normalized, bad)
    monkeypatch.setattr("app.gpu.manifest.secrets", SimpleNamespace(randbelow=lambda n: n - 1))
    assert resolve_parameters(normalized, {})["seed"] == 4294967295


@pytest.mark.parametrize("fmt", MIMES)
def test_reviewed_runtime_graph_for_each_format(fmt):
    bundle = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    snapshot = review_routes._reviewed_snapshot(bundle)
    manifest = snapshot["manifest"]
    params = resolve_parameters(manifest, {"output_format": fmt, "use_abc": True, "seed": 17})
    bound = bind_parameters(manifest, snapshot["api_graph"], params)
    snapshot.update(resolved_params=params, bound_graph=bound)
    submitted, runtime, graph = worker._snapshot({"snapshot": snapshot})
    assert submitted["resolved_params"]["output_format"] == fmt
    assert worker._validate_weights(runtime) == manifest["dependencies"]["weight_files"]
    assert worker._reviewed_custom_nodes(runtime["custom_nodes"]) == [] and runtime["comfy_commit"] == COMMIT
    assert set(runtime["node_allowlist"]) <= _PUBLISH_NODE_ALLOWLIST
    save = "8" if fmt == "mp3" else "9"
    assert _validate_graph(graph, snapshot["object_info"]) == {"1", "2", "3", "4", "5", "6", "7", save}
    assert graph["2"]["inputs"]["seed"] == 17
    assert graph["3"]["inputs"]["seed"] == graph["6"]["inputs"]["seed"] == ["2", 0]
    assert graph["3"]["inputs"]["use_abc"] is True
    assert graph["3"]["inputs"]["clip"] == ["1", 1] and graph["4"]["inputs"]["conditioning"] == ["3", 0]
    assert graph["5"]["inputs"] == {"seconds": ["3", 1], "batch_size": 1}
    assert [n for n, node in graph.items() if node["class_type"] == "SaveAudioAdvanced"] == [save]
    expected = {"format": "mp3", "format.quality": "V0"} if fmt == "mp3" else {"format": "flac"}
    assert graph[save]["inputs"] == {"audio": ["7", 0], "filename_prefix": "audio/ace_music_flash", **expected}


class ChunkedAudioExecutor(MockGPUExecutor):
    """Send the mock codec output through the same artifact protocol as the worker."""

    def poll(self, handle, job):
        result = super().poll(handle, job)
        if result["state"] != "completed":
            return result
        output, = result["outputs"]
        folder = settings.data_dir / "worker" / job["execution_id"]
        folder.mkdir(parents=True)
        source = folder / output["filename"]
        source.write_bytes(output["content"])
        store = LocalArtifactStore(settings.data_dir / "assets/artifacts")
        item = store.publish_file(job["owner_id"], job["execution_id"], source, output["mime"])
        source.unlink()
        item["metadata"] = output["metadata"]
        return {"state": "completed", "execution_id": job["execution_id"], "artifacts": [item]}


def _offline_drive(monkeypatch):
    """Replace only Drive I/O. Keep the adapter's readback, checksum and binding checks."""
    remote = {}

    def store_bytes(content):
        fid = f"file-{len(remote)}"
        remote[fid] = content
        return {"id": fid, "size": len(content)}

    def request(self, method, url, **kwargs):
        if method == "POST":
            return httpx.Response(200, headers={"location": self.upload_url + "/files?upload_id=offline"})
        assert method == "PUT"
        return httpx.Response(200, json=store_bytes(kwargs["content"]))

    def readback(self, fid, size):
        data = remote[fid]
        assert len(data) == size
        return size, hashlib.sha256(data).hexdigest()

    def stream(req):
        assert req.method == "GET" and req.headers["range"] == "bytes=8-63"
        data = remote[req.url.path.rsplit("/", 1)[1]]
        return httpx.Response(206, content=data[8:64], headers={"Content-Range": f"bytes 8-63/{len(data)}"})

    monkeypatch.setenv("GPU_STORAGE", "drive")
    monkeypatch.setattr(drive.DriveStorage, "_job_parent", lambda *_: "folder")
    monkeypatch.setattr(drive.DriveStorage, "_find_existing_file", lambda *_: None)
    monkeypatch.setattr(drive.DriveStorage, "_request", request)
    monkeypatch.setattr(drive.DriveStorage, "_upload", lambda self, name, content, *_: store_bytes(content))
    monkeypatch.setattr(drive.DriveStorage, "_media_download", readback)
    monkeypatch.setattr(drive, "open_drive_media", partial(drive.open_drive_media, async_transport=httpx.MockTransport(stream)))
    return remote


def _offline_scheduler(repo, row, monkeypatch):
    # In-memory approved fixture only. The colab policy is needed because the production
    # cache correctly excludes simulated jobs. Every I/O adapter is local to this test.
    model = next(m for m in repo.list("models", "owner") if m["model_id"] == KEY)
    repo.update("models", model["id"], {"enabled": True, "license_accepted": True, "review_approved": True}, "owner")
    repo.update("workflows", row["id"], {
        "state": "published", "active": True, "review_approved": True, "smoke_test_kind": "real",
        "manifest": review_routes._reviewed_snapshot(row)["manifest"],
    }, "owner")
    account = repo.create("accounts", "owner", {
        "enabled": True, "provider": "colab", "connected": True, "budget": {"daily": 10, "monthly": 100},
    })
    for purpose in ("drive", "colab"):
        repo.create("credentials", "owner", {
            "purpose": purpose, "account_id": account["id"], "expires_at": 9999999999,
            "encrypted_refresh_token": encrypt_secret("offline-refresh"),
            "encrypted_access_token": encrypt_secret("offline-access"),
            "client_id": "offline-client", "encrypted_client_secret": encrypt_secret("unused"),
        })
    cfg = GpuConfig(real_enabled=True, unit_rate=0.03)
    monkeypatch.setattr(GpuConfig, "from_env", lambda: cfg)
    monkeypatch.setattr(ccu, "maybe_sample_balance", lambda *_: None)
    monkeypatch.setenv("GPU_PREP", "off")
    monkeypatch.setenv("GPU_MODEL_CACHE", "off")
    provider, executor = MockColabProvider(), ChunkedAudioExecutor()
    monkeypatch.setattr(provider, "list_specs", lambda: [{"key": SPEC, "eligible": True}])
    scheduler = Scheduler(repo, provider_factory=lambda _: provider, executor_factory=lambda _: executor)
    return scheduler, executor


def _submit_batch(client, repo, scheduler, count, fmt, duration, lyrics):
    params = {"caption": "Piano trio", "lyrics": lyrics, "output_format": fmt, "duration": duration, "seed": -1}
    job = {
        "project_id": "project", "model_id": KEY, "workflow_key": KEY, "workflow_version": VERSION,
        "params": params, "execution_policy": {"provider": "colab", "max_runtime_minutes": 30},
    }
    response = client.post("/api/gpu/batches", json={"jobs": [job] * count, "mode": "batch"},
                           headers={"Idempotency-Key": f"music-{count}"})
    assert response.status_code == 202, response.text
    batch = response.json()["data"]
    assert len(batch["job_ids"]) == count
    for jid in batch["job_ids"]:
        snapshot = repo.get("jobs", jid, "owner")["snapshot"]
        resolved = snapshot["resolved_params"]
        assert resolved["output_format"] == fmt and 0 <= resolved["seed"] < 2**32
        graph = snapshot["bound_graph"]
        assert graph["2"]["inputs"]["seed"] == resolved["seed"]
        assert graph["3"]["inputs"]["lyrics"] == lyrics and graph["3"]["inputs"]["duration"] == duration
        assert graph["5"]["inputs"]["batch_size"] == 1
        assert set(graph) & {"8", "9"} == ({"8"} if fmt == "mp3" else {"9"})
    for _ in range(count * 16):
        scheduler.tick()
        jobs = repo.list("jobs", "owner", job_ids=batch["job_ids"], include_snapshot=False)
        if all(j["state"] in {"completed", "failed", "cancelled"} for j in jobs):
            break
    assert all(j["state"] == "completed" for j in jobs), [(j["state"], j.get("error_message")) for j in jobs]
    status = client.get(f"/api/gpu/batches/{batch['id']}").json()["data"]
    assert status["state"] == "completed" and status["finished_jobs"] == count
    return batch["job_ids"]


def test_batches_drive_eviction_stream_and_delete_retain_usage(site, monkeypatch):
    repo, client, row = site
    remote = _offline_drive(monkeypatch)
    scheduler, executor = _offline_scheduler(repo, row, monkeypatch)
    seeds = iter(range(10))
    monkeypatch.setattr("app.gpu.manifest.secrets", SimpleNamespace(randbelow=lambda n: next(seeds)))
    monkeypatch.setattr(cache_gc, "_thumbnail_ready", lambda _: pytest.fail("audio must not require a thumbnail"))
    assets, ids = [], []
    # Seven WAVs exceed the 1 MiB test cache. Make the four newest tracks fit together.
    for count, fmt, duration, lyrics in (
        (1, "mp3", 30, "[Verse]\nRain on the window"),
        (2, "flac", 120, "[Instrumental]"),
        (3, "wav", 600, "[Chorus]\n海风轻轻吹"),
        (4, "wav", 30, ""),
    ):
        for jid in _submit_batch(client, repo, scheduler, count, fmt, duration, lyrics):
            ids.append(jid)
            public, = client.get(f"/api/gpu/jobs/{jid}/outputs").json()["data"]
            assert public["mime"] == MIMES[fmt] and public["filename"].endswith("." + fmt)
            assert public["resolved_params"]["seed"] == len(assets)
            assert public["resolved_params"]["duration"] == duration
            assert (public["duration_seconds"], public["sample_rate"], public["channels"]) == (1.2, 48000, 2)
            asset = repo.store.get("assets", public["id"], "owner")
            assert asset["local_state"] == "cached" and asset["drive_verified"] is True
            cloud = asset["cloud_record"]
            assert cloud["verified"] and cloud["sha256"] == asset["sha256"] and cloud["size"] == asset["size"]
            path = asset_path(asset)
            assert path.read_bytes() == remote[cloud["id"]] and validate_audio_magic(asset["mime"], remote[cloud["id"]])
            assert path.with_suffix(".json").is_file() and not thumbnail_path(asset).exists()
            stamp = time.time() - 3600 + len(assets)
            os.utime(path, (stamp, stamp))
            assets.append(asset)
    assert len(executor.started) == 10 and executor.max_concurrent == 1
    monkeypatch.setattr(settings, "local_artifact_cache_max_mb", 1)
    monkeypatch.setattr(settings, "local_artifact_cache_target_mb", 1)
    monkeypatch.setattr(settings, "local_artifact_cache_min_age_s", 0)
    summary = cache_gc.run_cache_gc(repo.store)
    assert summary["evicted_artifact_count"] == 6 and summary["cached_artifact_count"] == 4
    for i, asset in enumerate(assets):
        current = repo.store.get("assets", asset["id"], "owner")
        path = asset_path(asset)
        assert path.exists() == path.with_suffix(".json").exists() == (i >= 6)
        assert current["local_state"] == ("evicted" if i < 6 else "cached")
        assert current["duration_seconds"] == 1.2 and current["cloud_record"] == asset["cloud_record"]
        response = client.get(f"/api/assets/{asset['id']}/content", headers={"Range": "bytes=8-63"})
        assert response.status_code == 206 and response.content == remote[asset["drive_file_id"]][8:64]
        assert response.headers["accept-ranges"] == "bytes"
        assert response.headers["content-range"] == f"bytes 8-63/{asset['size']}"
        assert response.headers["x-asset-source"] == ("drive" if i < 6 else "local")

    ledger = repo.list("usage", "owner")
    assert len(ledger) == len(ids) and {record["job_id"] for record in ledger} == set(ids)
    segments = repo.list("instance_usage_segments", "owner")
    files = repo.list("files", "owner")
    assert segments and {a["drive_file_id"] for a in assets} <= {
        file["remote_id"] for file in files if file["kind"] == "drive_file" and file["state"] == "verified"
    }
    response = client.post("/api/gpu/jobs/batch-delete", json={"job_ids": ids, "delete_outputs": True})
    assert response.status_code == 200, response.text
    assert set(response.json()["data"]["deleted_output_ids"]) == {a["id"] for a in assets}
    assert not repo.list("jobs") and not repo.store.list("assets")
    for asset in assets:
        path = asset_path(asset)
        assert not path.exists() and not path.with_suffix(".json").exists() and not thumbnail_path(asset).exists()
    assert repo.list("usage", "owner") == ledger
    assert repo.list("instance_usage_segments", "owner") == segments
    assert repo.list("files", "owner") == files
