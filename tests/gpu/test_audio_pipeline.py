"""Offline audio transport, codec and gallery contracts."""

import base64
import hashlib
import importlib.util
import io
import json
import struct
import sys
import tracemalloc
import uuid
import wave
from contextlib import asynccontextmanager, redirect_stdout
from types import SimpleNamespace

import httpx
import pytest
from app import main, storage
from app.config import settings
from app.db import Store
from app.gpu import drive, mcp, output_protocol, rates, scheduler
from app.gpu import runtime_worker as worker
from app.gpu.artifacts import ArtifactError, LocalArtifactStore
from app.gpu.compute import MockGPUExecutor, _mock_audio_output
from app.gpu.manifest import bind_parameters, resolve_parameters, validate_manifest
from app.gpu.mcp import MCPGPUExecutor, build_poll_code
from app.gpu.newgpu import executor_plugins
from app.gpu.registry import Registry
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from fastapi.testclient import TestClient
from PIL import Image

MIMES = {"mp3": "audio/mpeg", "wav": "audio/wav", "flac": "audio/flac"}
META = {"duration_seconds": 1.2, "sample_rate": 48000, "channels": 2}


@pytest.mark.parametrize("size", [16 * 1024**2 + 1, 256 * 1024**2 + 1])
def test_legacy_limits_and_oversized_mcp_rejection(tmp_path, size):
    limit = 256 * 1024 * 1024
    assert settings.max_upload_bytes == worker.MAX_OUTPUT_BYTES == limit
    assert scheduler.MAX_INLINE_OUTPUT_BYTES == executor_plugins.MAX_INLINE_OUTPUT_BYTES == 16 * 1024**2
    assert mcp.MAX_INLINE_OUTPUT_BYTES == scheduler.MAX_INLINE_OUTPUT_BYTES
    assert LocalArtifactStore.max_size == 2 * 1024**3
    execution = str(uuid.uuid4())
    root = tmp_path / execution
    root.mkdir()
    (root / "status.json").write_text(json.dumps({"state": "completed"}))
    (root / "meta.json").write_text(json.dumps({"outputs": [{"path": "large.wav"}]}))
    with (root / "large.wav").open("wb") as audio:
        audio.truncate(size)
    code = build_poll_code(execution).replace("/content/ai-studio", tmp_path.as_posix())
    output = io.StringIO()
    with redirect_stdout(output):
        exec(compile(code, "offline-size-check", "exec"), {})
    assert json.loads(output.getvalue())["error_code"] == "gpu_output_too_large"


@pytest.fixture
def site(monkeypatch):
    repo = Repository(Store("sqlite://"))
    repo.store.create("projects", "owner", {"name": "music"}, record_id="project")
    monkeypatch.setitem(main.app.dependency_overrides, main.get_store, lambda: repo.store)
    monkeypatch.setitem(main.app.dependency_overrides, main.current_user, lambda: {"id": "owner", "role": "admin"})
    client = TestClient(main.app)
    try:
        yield repo, client
    finally:
        client.close()
        repo.store.engine.dispose()


@pytest.mark.parametrize("header", [b"ID3\x04", b"\xff\xfb", b"\xff\xfa", b"\xff\xf3", b"\xff\xf2", b"\xff\xe3"])
def test_mpeg_frame_sync(header):
    assert storage.validate_audio_magic("audio/mpeg", header)


@pytest.mark.parametrize(("fmt", "bad"), [
    ("mp3", b"\xff\xe0"), ("mp3", b"\xff\xeb"), ("mp3", b"\xff"), ("mp3", b"ID"),
    ("wav", b"RIFF....WAV"), ("wav", b"RIFF....AVI "), ("wav", b"junk....WAVE"),
    ("flac", b"fLa"), ("flac", b"FLAC"), ("flac", b"ID3"),
])
def test_forged_audio_rejected_on_upload_and_commit(tmp_path, fmt, bad):
    name = "song." + fmt
    with pytest.raises(ValueError, match="音频"):
        storage.save_asset(None, "owner", "project", bad, name)
    source = tmp_path / name
    source.write_bytes(bad)
    item = LocalArtifactStore(settings.data_dir / "assets/artifacts").publish_file("owner", "e", source, MIMES[fmt])
    with pytest.raises(ArtifactError, match="artifact header"):
        output_protocol.commit_output(None, {"owner_id": "owner", "execution_id": "e"}, item, {})


def test_oversized_inline_outputs_rejected_before_base64_decode(site, monkeypatch):
    repo, _ = site
    execution = str(uuid.uuid4())
    encoded = "AAAA" * (scheduler.MAX_INLINE_OUTPUT_BYTES // 3) + "AAA="  # One decoded byte over.
    result = {"state": "completed", "outputs": [{"content": encoded, "content_encoding": "base64"}]}
    monkeypatch.setattr(base64, "b64decode", lambda *a, **kw: pytest.fail("oversized payload decoded"))
    executor = object.__new__(MCPGPUExecutor)
    executor._session = lambda *_: "session"
    executor._exec_code_on_handle = lambda *_: result
    with pytest.raises(mcp.MCPError, match="16 MiB"):
        executor.poll({}, {"id": "job", "execution_id": execution})

    identity = {"execution_id": execution, "cache": {}}
    plugin_output = {
        **identity, "schema": executor_plugins.PLUGIN_OUTPUT_SCHEMA,
        "contract_version": executor_plugins.PLUGIN_CONTRACT_VERSION, "state": "completed",
        "outputs": [{"filename": "a.wav", "mime": "audio/wav", "content_base64": encoded}],
    }
    with pytest.raises(executor_plugins.TrustedExecutorError, match="16 MiB"):
        executor_plugins._validate_plugin_result(identity, plugin_output)

    job = repo.create("jobs", "owner", {"state": "running", "provider": "mock", "execution_id": execution})
    repo.create("leases", "owner", {"owner_job_id": job["id"], "state": "active", "handle": {}})
    engine = Scheduler(repo, executor_factory=lambda _: SimpleNamespace(poll=lambda *_: result))
    rejected = engine._run(job)
    assert rejected["error_code"] == "gpu_output_invalid" and not rejected.get("outputs")
    pending = repo.create("jobs", "owner", {"state": "uploading", "provider": "mock", "upload_attempts": 2})
    retry = engine._persist_outputs({**pending, "outputs": result["outputs"]}, None)
    assert retry["error_code"] == "gpu_upload_failed" and not repo.store.list("assets")


@pytest.mark.parametrize("encoded", [True, False])
def test_inline_limit_counts_decoded_bytes_including_padding_and_utf8(encoded):
    content = "中文".encode()
    value = base64.b64encode(content) if encoded else content.decode()
    assert scheduler.inline_content(value, len(content), encoded=encoded) == content
    with pytest.raises(ValueError, match="16 MiB"):
        scheduler.inline_content(value, len(content) - 1, encoded=encoded)


@pytest.mark.parametrize("fmt", [*MIMES, "png"])
def test_stream_upload_stores_verified_file(site, fmt, tmp_path, monkeypatch):
    repo, client = site
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    if fmt == "png":
        image = io.BytesIO()
        Image.new("RGB", (12, 9)).save(image, "PNG")
        data = image.getvalue()
    else:
        data = _mock_audio_output(fmt)["content"]
    monkeypatch.setattr(settings, "max_upload_bytes", len(data))
    response = client.post("/api/assets", data={"project_id": "project"}, files={"file": ("media." + fmt, data)})
    assert response.status_code == 201, response.text
    asset = repo.store.get("assets", response.json()["data"]["id"], "owner")
    assert asset["mime"] == MIMES.get(fmt, "image/png") and asset["size"] == len(data)
    assert asset["sha256"] == hashlib.sha256(data).hexdigest() and storage.asset_path(asset).read_bytes() == data
    if fmt == "png":
        assert (asset["width"], asset["height"]) == (12, 9)
    assert not list(tmp_path.rglob("*.partial"))


@pytest.mark.parametrize(("name", "data", "status"), [
    ("large.mp3", b"ID3" + bytes(1024**2 + 123), 413),
    ("fake.mp3", b"\xff\xe0", 422), ("fake.wav", b"RIFF....AVI ", 422),
    ("fake.flac", b"FLAC", 422), ("fake.mp4", b"no movie", 422),
    ("fake.png", b"not png", 422), ("empty.wav", b"", 422),
])
def test_stream_upload_failure_rolls_back(site, monkeypatch, tmp_path, name, data, status):
    repo, client = site
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "max_upload_bytes", 1024**2)
    response = client.post("/api/assets", data={"project_id": "project"}, files={"file": (name, data)})
    assert response.status_code == status, response.text
    assert not repo.store.list("assets")
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


def test_ten_minute_wav_bounded_stream_and_chunked_output(site, tmp_path, monkeypatch):
    repo, _ = site
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    source = tmp_path / "input.wav"
    with wave.open(str(source), "wb") as wav:
        wav.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
        second = bytes(48000 * 2 * 2)
        for _ in range(600):
            wav.writeframesraw(second)
    with source.open("rb") as stream:
        tracemalloc.start()
        try:
            asset = storage.save_asset_stream(repo.store, "owner", "project", stream, source.name)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert peak <= 8 * 1024**2
    assert asset["size"] == 115_200_044 == source.stat().st_size
    item = LocalArtifactStore(tmp_path / "chunks").publish_file("owner", "exec", source, "audio/wav")
    assert item["upload_state"] == "verified" and item["size_bytes"] == asset["size"]
    assert item["sha256"] == asset["sha256"] and not list(tmp_path.rglob("*.partial"))


@pytest.mark.parametrize("guess", ["audio/x-flac", None])
def test_flac_upload_rename_and_download(site, monkeypatch, guess):
    repo, client = site
    monkeypatch.setattr(storage.mimetypes, "guess_type", lambda _: (guess, None))
    data = _mock_audio_output("flac")["content"]
    response = client.post("/api/assets", data={"project_id": "project"}, files={"file": ("sample.FLAC", data)})
    assert response.status_code == 201, response.text
    asset = response.json()["data"]
    assert asset["mime"] == "audio/flac"
    path = storage.asset_path(repo.store.get("assets", asset["id"], "owner"))
    assert path.read_bytes() == data
    url = f"/api/assets/{asset['id']}"
    for name in ("新歌.flac", "新歌"):
        assert client.patch(url, json={"filename": name}).json()["data"]["filename"] == "新歌.flac"
    assert client.patch(url, json={"filename": "fake.wav"}).status_code >= 400
    assert client.get(url + "/download").headers["content-type"] == "audio/flac"
    if guess:
        assert storage.guess_media_mime("other.extension") == "audio/flac"


@pytest.mark.parametrize("fmt", MIMES)
def test_audio_commit_and_seek_local_and_drive(site, tmp_path, monkeypatch, fmt):
    repo, client = site
    data = _mock_audio_output(fmt)["content"]
    source = tmp_path / f"track.{fmt}"
    source.write_bytes(data)
    store = LocalArtifactStore(settings.data_dir / "assets/artifacts")
    item = store.publish_file("owner", "e", source, MIMES[fmt])
    item["metadata"] = {**META, "drive_account_id": "forged", "owner_id": "other", "extra": "ignored"}
    job = {"owner_id": "owner", "execution_id": "e", "id": "job", "project_id": "project", "provider": "colab"}
    cloud = {"provider": "drive", "id": "remote", "verified": True,
             "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    monkeypatch.setattr(output_protocol, "prewarm_thumbnail", lambda _: pytest.fail("not an image"))
    asset = output_protocol.commit_output(repo.store, job, item, {}, SimpleNamespace(put_file=lambda *_: cloud))
    assert asset["cloud_record"] == cloud and asset["drive_verified"] and asset["local_state"] == "cached"
    assert asset["owner_id"] == "owner" and asset["drive_account_id"] is None and "extra" not in asset
    assert META.items() <= asset.items()
    url = f"/api/assets/{asset['id']}"
    assert client.get(url + "/thumbnail").status_code == 404

    @asynccontextmanager
    async def remote(repo, binding, byte_range):
        assert binding.drive_file_id == "remote" and binding.mime == MIMES[fmt]
        assert byte_range == (7, 31)
        headers = {"content-range": f"bytes 7-31/{len(data)}"}
        yield httpx.Response(206, headers=headers, content=data[7:32]), 25

    monkeypatch.setattr(drive, "open_drive_media", remote)
    for origin in ("local", "drive"):
        if origin == "drive":
            repo.store.update("assets", asset["id"], {"local_state": "evicted"}, "owner")
        response = client.get(url + "/content", headers={"Range": "bytes=7-31"})
        assert response.status_code == 206 and response.content == data[7:32]
        assert response.headers["accept-ranges"] == "bytes"
        assert response.headers["content-range"] == f"bytes 7-31/{len(data)}"
        assert response.headers["x-asset-source"] == origin
        assert response.headers["content-type"] == MIMES[fmt]
        assert response.headers["etag"] == f'"{asset["sha256"]}"'
        assert "private" in response.headers["cache-control"] and "vary" in response.headers


@pytest.mark.parametrize("fmt", MIMES)
def test_mock_executor_to_asset(site, fmt):
    repo, _ = site
    execution = str(uuid.uuid4())
    handle = {"runtime_name": execution}
    snapshot = {"manifest": {"modality": "audio"}, "resolved_params": {} if fmt == "mp3" else {"output_format": fmt}}
    job = repo.create("jobs", "owner", {"state": "running", "provider": "mock", "execution_id": execution,
                                       "snapshot": snapshot})
    repo.create("leases", "owner", {"owner_job_id": job["id"], "state": "active", "handle": handle})
    executor = MockGPUExecutor()
    executor.start(handle, job, execution)
    scheduler = Scheduler(repo, executor_factory=lambda _: executor)
    completed = scheduler._upload(scheduler._run(job))
    asset = repo.store.get("assets", completed["output_asset_ids"][0], "owner")
    assert asset["mock"] and asset["mime"] == MIMES[fmt]
    assert META.items() <= asset.items()
    assert storage.validate_audio_magic(asset["mime"], executor.outputs[0]["content"])


@pytest.mark.parametrize("fmt", MIMES)
def test_mock_audio_decodes_and_probes(tmp_path, fmt):
    av = pytest.importorskip("av")
    path = tmp_path / ("mock." + fmt)
    path.write_bytes(_mock_audio_output(fmt)["content"])
    with av.open(str(path)) as audio:
        assert sum(f.samples for f in audio.decode(audio=0)) == 57600
    assert worker._probe_audio_meta(path) == META


def test_probe_without_av(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "av", None)
    wav = tmp_path / "track.wav"
    wav.write_bytes(_mock_audio_output("wav")["content"])
    assert worker._probe_audio_meta(wav) == META
    wav.write_bytes(b"RIFF")
    assert worker._probe_audio_meta(wav) == {}
    assert worker._probe_audio_meta(tmp_path / "unknown.mp3") == {}


def test_real_flac_pcm_roundtrip_and_bound(tmp_path):
    av = pytest.importorskip("av")
    source = tmp_path / "song.flac"
    # Distinct channels and a non-aligned last frame detect planar/padding mistakes.
    pcm = b"".join(struct.pack("<hh", n, -n) for n in range(12345))
    with av.open(str(source), "w", format="flac") as out:
        stream = out.add_stream("flac", rate=48000)
        stream.layout = "stereo"
        frame = av.AudioFrame(format="s16", layout="stereo", samples=len(pcm) // 4)
        frame.sample_rate = 48000
        frame.planes[0].update(pcm)
        for packet in stream.encode(frame) + stream.encode(None):
            out.mux(packet)
    assert worker._probe_audio_meta(source)["duration_seconds"] == 0.3
    limit = 44 + len(pcm)
    with pytest.raises(worker.WorkerError, match="bound"):
        worker._transcode_flac_to_wav(source, limit - 1)
    assert list(tmp_path.iterdir()) == [source]
    target, size = worker._transcode_flac_to_wav(source, limit)
    assert list(tmp_path.iterdir()) == [target]
    assert size == limit == target.stat().st_size
    with wave.open(str(target), "rb") as wav:
        assert (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) == (48000, 2, 2)
        assert wav.readframes(wav.getnframes()) == pcm


def test_bad_flac_leaves_only_source(tmp_path):
    source = tmp_path / "broken.flac"
    source.write_bytes(b"fLaC")
    with pytest.raises(worker.WorkerError):
        worker._transcode_flac_to_wav(source, worker.MAX_OUTPUT_BYTES)
    assert list(tmp_path.iterdir()) == [source]


def test_truncated_flac_at_complete_frame_boundary_is_not_published(tmp_path):
    pytest.importorskip("av")
    source = tmp_path / "truncated.flac"
    # Drop the last complete constant frame but leave the STREAMINFO sample count intact.
    source.write_bytes(_mock_audio_output("flac")["content"][:-14])
    with pytest.raises(worker.WorkerError):
        worker._transcode_flac_to_wav(source, worker.MAX_OUTPUT_BYTES)
    assert list(tmp_path.iterdir()) == [source]


def _offline_comfy(monkeypatch, root, content, filename):
    (root / "ComfyUI").mkdir()
    monkeypatch.setattr(worker, "_probe_gpu", lambda: None)
    monkeypatch.setattr(worker, "_warm_take", lambda *a, **kw: False)
    monkeypatch.setattr(worker, "_warm_put", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_restore_comfy", lambda *a: ({}, [], None))
    monkeypatch.setattr(worker, "_detect_comfy_flags", lambda *a: [])
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **kw: object())
    monkeypatch.setattr(worker, "_terminate_process_tree", lambda *a, **kw: None)
    entry = {"filename": filename, "subfolder": "audio", "type": "output"}
    history = {"p": {"status": {"completed": True}, "outputs": {"8": {"audio": [entry, entry]}}}}
    responses = {"system_stats": {}, "prompt": {"prompt_id": "p"}, "history/p": history}
    monkeypatch.setattr(worker, "_http_json", lambda url, *a, **kw: responses[url.split("8188/")[1]])

    def view(request, timeout):
        assert request.full_url.endswith(f"/view?filename={filename}&subfolder=audio&type=output")
        return io.BytesIO(content)

    monkeypatch.setattr(worker, "urlopen", view)


@pytest.mark.parametrize("fmt", MIMES)
def test_history_to_chunked_mcp_to_gallery(site, tmp_path, monkeypatch, fmt):
    if fmt == "wav":
        pytest.importorskip("av")
    repo, client = site
    execution = str(uuid.uuid4())
    root = tmp_path / "remote" / execution
    root.mkdir(parents=True)
    src_fmt = "flac" if fmt == "wav" else fmt
    content = _mock_audio_output(src_fmt)["content"]
    _offline_comfy(monkeypatch, root, content, "track." + src_fmt)
    manifest = {
        "state": "published", "reviewed": True, "comfy_commit": "a" * 40, "modality": "audio",
        "node_allowlist": ["SaveAudioAdvanced"], "custom_nodes": [],
        "weight_files": [{"source": "drive", "drive_file_id": "offline-model", "sha256": "b" * 64,
                          "size": 20, "target": "checkpoints/audio.safetensors"}],
    }
    snapshot = {"manifest": manifest, "bound_graph": {"8": {"class_type": "SaveAudioAdvanced"}},
                "resolved_params": {"output_format": fmt}}
    job = repo.create("jobs", "owner", {"state": "running", "provider": "mock", "execution_id": execution,
                                        "snapshot": snapshot})
    repo.create("leases", "owner", {"owner_job_id": job["id"], "state": "active", "handle": {}})
    payload = MCPGPUExecutor._payload(job, execution, str(root))
    remote = worker._MCPManifestStore(root)
    # Exact final-size budget for both outputs. Counting the intermediate FLAC would overflow.
    final = _mock_audio_output(fmt)["content"]
    remote.max_size = 2 * len(final)
    worker.run_job(payload, root, artifact_store=remote)
    status = json.loads((root / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "completed", status
    assert sorted(p.name for p in (root / "outputs").iterdir()) == [f"track-2.{fmt}", f"track.{fmt}"]
    assert all(item["size_bytes"] == len(final) and item["mime"] == MIMES[fmt] for item in status["artifacts"])

    def tool(name, args):
        output = io.StringIO()
        code = args["code"].replace("/content/ai-studio", root.parent.as_posix())
        with redirect_stdout(output):
            exec(compile(code, "offline-mcp", "exec"), {})
        return json.loads(output.getvalue())

    executor = object.__new__(MCPGPUExecutor)
    executor.owner_id = "owner"
    executor.artifact_store = LocalArtifactStore(settings.data_dir / "assets/artifacts")
    executor._session = lambda *_: "session"
    executor._tool = tool
    scheduler = Scheduler(repo, executor_factory=lambda _: executor)
    uploading = scheduler._run(job)
    assert uploading["state"] == "uploading" and uploading["output_bytes"] == 2 * len(final)
    completed = scheduler._upload(uploading)
    assert len(completed["output_asset_ids"]) == 2
    for aid in completed["output_asset_ids"]:
        asset = repo.store.get("assets", aid, "owner")
        assert asset["resolved_params"]["output_format"] == fmt
        assert asset["mime"] == MIMES[fmt] and asset["size"] == len(final)
        assert client.get(f"/api/assets/{aid}/content").content == final
        if importlib.util.find_spec("av") is not None:
            assert META.items() <= asset.items()


@pytest.fixture
def music_bundle():
    quality = ["COMBO", {"options": ["V0", "128k", "320k"]}]
    fmt = ["COMFY_DYNAMICCOMBO_V3", {"options": [
        {"key": "mp3", "inputs": {"required": {"quality": quality}}},
        {"key": "flac", "inputs": {"required": {}}},
    ]}]
    spec = {"type": "enum", "default": "mp3", "variants": {
        "mp3": {"drop": ["9"]}, "flac": {"drop": ["8"]}, "wav": {"drop": ["8"]},
    }}
    return {
        "workflow_key": "test-music", "model_id": "test-audio",
        "manifest": {
            "version": "1.0.0", "modality": "audio", "parameters": {"output_format": spec},
            "attribution": {"text": "Powered by ACE Music", "url": "https://acemusic.ai", "notice": "Credit"},
        },
        "api_graph": {
            "7": {"class_type": "VAEDecodeAudio", "inputs": {}},
            "8": {"class_type": "SaveAudioAdvanced", "inputs": {
                "audio": ["7", 0], "format": "mp3", "format.quality": "V0",
            }},
            "9": {"class_type": "SaveAudioAdvanced", "inputs": {"audio": ["7", 0], "format": "flac"}},
        },
        "object_info": {
            "VAEDecodeAudio": {"output": ["AUDIO"]},
            "SaveAudioAdvanced": {"input": {"required": {"audio": ["AUDIO"], "format": fmt}}},
        },
    }


def test_variants_and_read_only_attribution_api(site, music_bundle):
    repo, client = site
    registry = Registry(repo)
    row = registry.import_workflow("owner", music_bundle)
    normalized = registry.validate("owner", row["id"])["manifest"]
    credit = music_bundle["manifest"]["attribution"]
    rows = client.get("/api/gpu/workflows?model_id=test-audio").json()["data"]
    assert rows[0]["manifest"]["attribution"] == credit
    schema = client.get(f"/api/gpu/workflows/{row['id']}/schema").json()["data"]
    assert schema["attribution"] == credit and "estimates" not in schema
    with pytest.raises(ValueError, match="未知参数"):
        resolve_parameters(normalized, {"attribution": {}})
    for fmt in MIMES:
        params = resolve_parameters(normalized, {"output_format": fmt})
        bound = bind_parameters(normalized, music_bundle["api_graph"], params)
        assert set(bound) == {"7", "8" if fmt == "mp3" else "9"}
    normalized["attribution"]["url"] = "javascript:alert(1)"
    with pytest.raises(ValueError, match="attribution"):
        validate_manifest(normalized, music_bundle["api_graph"], music_bundle["object_info"])


@pytest.mark.parametrize("inputs", [
    {"format": "mp3", "format.invalid": "V0"},
    {"format": "mp3", "format.quality": "64k"},
    {"format": "mp3", "format.quality": False},
    {"format": "mp3", "format.quality": ["7", 0]},
    {"format": "flac", "format.quality": "V0"},
    {"format": "wav"}, {"format": 42}, {"format.quality": "V0"},
])
def test_dynamic_combo_rejects_invalid_branch_child_or_type(music_bundle, inputs):
    graph = music_bundle["api_graph"]
    graph["8"]["inputs"] = inputs
    with pytest.raises(ValueError):
        validate_manifest(music_bundle["manifest"], graph, music_bundle["object_info"])


@pytest.mark.parametrize("node", ["8", "9"])
def test_dynamic_combo_binding_rejects_incompatible_dotted_inputs(music_bundle, node):
    graph = music_bundle["api_graph"]
    manifest = {"parameters": {"fmt": {
        "type": "enum", "binding": [node, "format"], "default": graph[node]["inputs"]["format"],
    }}}
    with pytest.raises(ValueError, match="variants"):
        validate_manifest(manifest, graph, music_bundle["object_info"])
    fmt = manifest["parameters"]["fmt"]
    fmt["choices"] = [fmt["default"]]
    assert validate_manifest(manifest, graph, music_bundle["object_info"])["parameters"]["fmt"]["choices"] == fmt["choices"]


@pytest.mark.parametrize("value", [0, 11])
def test_dynamic_combo_checks_dotted_numeric_bounds(music_bundle, value):
    info = music_bundle["object_info"]
    required = info["SaveAudioAdvanced"]["input"]["required"]["format"][1]["options"][0]["inputs"]["required"]
    required["quality"] = ["INT", {"min": 1, "max": 10}]
    graph = music_bundle["api_graph"]
    graph["8"]["inputs"]["format.quality"] = value
    with pytest.raises(ValueError, match="超出范围"):
        validate_manifest(music_bundle["manifest"], graph, info)


@pytest.mark.parametrize("url", ["https://a.b\r\nX: 1", " \thttps://a.b", "https://a.b\t", "https://a.b\u00a0"])
def test_attribution_rejects_whitespace_before_url_parsing(music_bundle, url):
    music_bundle["manifest"]["attribution"]["url"] = url
    with pytest.raises(ValueError, match="attribution.url"):
        validate_manifest(music_bundle["manifest"], music_bundle["api_graph"], music_bundle["object_info"])


def test_nested_combo_asset_link_and_audio_binding(music_bundle):
    info, graph = music_bundle["object_info"], music_bundle["api_graph"]
    inputs = info["SaveAudioAdvanced"]["input"]["required"]
    inputs["audio"] = ["ASSET"]
    options = inputs["format"][1]["options"]
    options[0]["inputs"] = {"optional": {"quality": ["COMFY_DYNAMICCOMBO_V3", {"options": [
        {"key": "V0", "inputs": {"required": {"level": ["INT"]}}},
    ]}]}}
    graph["8"]["inputs"]["format.quality.level"] = 1
    graph["7"]["inputs"]["source"] = "example.flac"
    info["VAEDecodeAudio"]["input"] = {"required": {"source": ["AUDIO"]}}
    manifest = {"parameters": {
        "source": {"type": "audio", "binding": ["7", "source"], "default": "example.flac"},
        "format": {"type": "enum", "binding": ["9", "format"], "default": "flac"},
    }}
    normalized = validate_manifest(manifest, graph, info)
    assert normalized["parameters"]["format"]["choices"] == ["mp3", "flac"]
    with pytest.raises(ValueError):
        resolve_parameters(normalized, {"source": 2})
    graph["8"]["inputs"]["format.quality.level"] = "loud"
    with pytest.raises(ValueError, match="类型"):
        validate_manifest(manifest, graph, info)
    inputs["format"] = ["STRING"]
    with pytest.raises(ValueError, match="不存在输入"):
        validate_manifest(manifest, graph, info)


def test_audio_duration_and_output_format_do_not_split_estimates():
    params = {"output_format": {"variants": {"mp3": {}, "wav": {}}}, "duration": {"default": 120}}
    manifest = {"parameters": params, "typical_minutes": 3}
    assert rates.mode_param(manifest) is None
    assert rates.expected_minutes(SimpleNamespace(list=lambda *_a, **_kw: []), "owner", "music", manifest, 60) == 3
    assert rates.length_factor(manifest, {"duration": 120}) == 1
    assert rates.length_factor(manifest, {"duration": 600}) == pytest.approx(0.65 + 0.35 * 5**1.15)
    history = {
        "jobs": [{"id": "j", "state": "completed", "workflow_key": "music",
                  "snapshot": {"resolved_params": {"output_format": "wav", "duration": 600}}}],
        "usage": [{"job_id": "j", "elapsed_minutes": 12}],
    }
    repo = SimpleNamespace(list=lambda kind, *_a, **_kw: history[kind])
    assert rates.expected_minutes(repo, "owner", "music", manifest, 60, mode="mp3") == pytest.approx(
        12 / rates.length_factor(manifest, {"duration": 600})
    )
    params["mode"] = {"variants": {"fast": {}}, "typical_minutes": {"fast": 1}}
    assert rates.mode_param(manifest) == ("mode", params["mode"])
