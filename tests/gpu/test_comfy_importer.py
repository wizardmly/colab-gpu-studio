"""Tests for guided ComfyUI API JSON import, HF weight resolution, and safe allowlist/custom-node publishing."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import httpx
import pytest
from app import review_routes
from app.db import Store
from app.gpu import comfy_importer
from app.gpu import runtime_worker as worker
from app.gpu.registry import _PUBLISH_NODE_ALLOWLIST, Registry
from app.gpu.repository import Repository


def _req() -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(request_id="req-comfy-import"))


def _flux_api_graph() -> dict:
    return {
        "1": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": r"flux\flux1-dev.safetensors", "weight_dtype": "fp8_e4m3fn"},
        },
        "2": {
            "class_type": "DualCLIPLoader",
            "inputs": {
                "clip_name1": "clip_l.safetensors",
                "clip_name2": "t5xxl_fp8_e4m3fn.safetensors",
                "type": "flux",
            },
        },
        "3": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "ae.safetensors"},
        },
        "4": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "a sunlit wooden cabin", "clip": ["2", 0]},
        },
        "5": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "blurry, lowres", "clip": ["2", 0]},
        },
        "6": {
            "class_type": "FluxGuidance",
            "inputs": {"guidance": 3.5, "conditioning": ["4", 0]},
        },
        "7": {
            "class_type": "EmptySD3LatentImage",
            "inputs": {"width": 1024, "height": 1024, "batch_size": 1},
        },
        "8": {
            "class_type": "LoadImage",
            "inputs": {"image": "sample.png"},
            "_meta": {"title": "风格参考图"},
        },
        "9": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "positive": ["6", 0],
                "negative": ["5", 0],
                "latent_image": ["7", 0],
                "seed": 42,
                "steps": 20,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
            },
        },
        "10": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["9", 0], "vae": ["3", 0]},
        },
        "11": {
            "class_type": "MyCustomPostProcessor",
            "inputs": {"images": ["10", 0], "ref_image": ["8", 0]},
        },
        "12": {
            "class_type": "SaveImage",
            "inputs": {"images": ["11", 0], "filename_prefix": "flux_out"},
        },
    }


def test_ace_music_api_import_and_reviewed_snapshot():
    graph = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "ace_music.safetensors"}},
        "2": {"class_type": "SeedNode", "inputs": {"seed": 42}},
        "3": {"class_type": "TextEncodeAceMusicFlash", "inputs": {
            "clip": ["1", 1], "caption": "Jazz", "lyrics": "", "seed": ["2", 0],
            "duration": 120, "use_abc": False, "loop_depth": 2,
        }},
        "4": {"class_type": "EmptyAceMusicFlashLatentAudio", "inputs": {"seconds": ["3", 1], "batch_size": 1}},
        "5": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["4", 0], "vae": ["1", 2]}},
        "6": {"class_type": "SaveAudioAdvanced", "inputs": {
            "audio": ["5", 0], "format": "mp3", "format.quality": "V0",
        }},
        "7": {"class_type": "SaveAudioAdvanced", "inputs": {"audio": ["5", 0], "format": "flac"}},
    }
    analysis = comfy_importer.analyze_comfy_api_graph({"prompt": graph})
    assert analysis["modality"] == "audio" and analysis["suggested_key"].endswith("-t2m")
    assert analysis["default_gpu"]["accelerator"] == "L4" and "音乐生成" in analysis["suggested_title"]
    assert set(analysis["node_types"]) | {"SaveAudio", "SaveAudioMP3", "AceMusicFlashGenerateABC",
                                         "PrimitiveFloat"} <= _PUBLISH_NODE_ALLOWLIST
    assert "SampleAceMusicFlash" not in _PUBLISH_NODE_ALLOWLIST
    analysis["weights"][0].update(repo_id="example/music", revision="a" * 40, sha256="b" * 64, size=100)
    model, bundle = comfy_importer.build_comfy_bundle({**analysis, "workflow_key": analysis["suggested_key"]})
    snapshot = review_routes._reviewed_snapshot(bundle)
    manifest = snapshot["manifest"]
    assert model["modality"] == manifest["modality"] == "audio"
    assert manifest["max_runtime_minutes"] == 60 and manifest["compute_spec"]["accelerator"] == "L4"
    assert manifest["comfy_commit"] == "eb65f84b8e01960a441a43ddd6b695ff02c5c2b8"
    assert "音乐工作流" in manifest["description"] and manifest["custom_nodes"] == []
    specs = manifest["parameters"]
    assert set(specs) == {"caption", "lyrics", "duration", "use_abc", "loop_depth", "seed"}
    assert specs["duration"]["type"] == "number" and specs["duration"]["max"] == 600
    assert specs["loop_depth"]["max"] == 20 and specs["use_abc"]["type"] == "boolean"
    assert specs["seed"]["binding"] == {"node": "2", "input": "seed"}
    req = bundle["object_info"]["SaveAudioAdvanced"]["input"]["required"]
    assert req["format"][0] == "COMFY_DYNAMICCOMBO_V3" and req["audio"] == ["AUDIO"]
    assert "format.quality" not in req
    graph["6"]["inputs"]["format.quality"] = "64k"
    with pytest.raises(comfy_importer.ComfyImportError, match="选项"):
        comfy_importer.build_comfy_bundle({**analysis, "workflow_key": "music", "api_graph": graph})


def test_music_primitive_bindings_and_video_precedence():
    graph = {
        "1": {"class_type": "PrimitiveStringMultiline", "inputs": {"value": "Folk"}},
        "2": {"class_type": "PrimitiveFloat", "inputs": {"value": 60.0}},
        "3": {"class_type": "TextEncodeAceMusicFlash", "inputs": {
            "caption": ["1", 0], "duration": ["2", 0], "plan_mode": "generate", "plan_mode.plan_top_k": 30,
        }},
    }
    result = comfy_importer.analyze_comfy_api_graph(graph)
    assert {p["key"]: p["binding"]["node"] for p in result["parameters"]} == {"caption": "1", "duration": "2"}
    info = comfy_importer.synthesize_object_info(graph, {})
    plan = info["TextEncodeAceMusicFlash"]["input"]["required"]["plan_mode"]
    assert plan[0] == "COMFY_DYNAMICCOMBO_V3"
    assert plan[1]["options"][0]["inputs"]["required"]["plan_top_k"] == ["INT"]
    graph["4"] = {"class_type": "SaveVideo", "inputs": {}}
    assert comfy_importer.analyze_comfy_api_graph(graph)["modality"] == "video"


def test_analyze_comfy_api_graph_detects_flux_weights_params_nested_subdirs_and_negative_prompt():
    analyzed = comfy_importer.analyze_comfy_api_graph(_flux_api_graph())

    assert analyzed["node_count"] == 12
    assert analyzed["modality"] == "image"
    assert analyzed["default_gpu"]["accelerator"] == "L4"

    targets = {w["target"] for w in analyzed["weights"]}
    assert targets == {
        "diffusion_models/flux/flux1-dev.safetensors",
        "text_encoders/clip_l.safetensors",
        "text_encoders/t5xxl_fp8_e4m3fn.safetensors",
        "vae/ae.safetensors",
    }

    params_by_key = {p["key"]: p for p in analyzed["parameters"]}
    assert params_by_key["prompt"]["binding"] == {"node": "4", "input": "text"}
    assert params_by_key["negative_prompt"]["binding"] == {"node": "5", "input": "text"}
    assert params_by_key["image"]["type"] == "image"
    assert params_by_key["image"]["label"] == "风格参考图"
    assert params_by_key["width"]["default"] == 1024
    assert params_by_key["height"]["default"] == 1024
    assert params_by_key["steps"]["default"] == 20
    assert params_by_key["guidance"]["default"] == 3.5
    assert params_by_key["seed"]["binding"] == {"node": "9", "input": "seed"}


def test_analyze_rejects_ui_workflow_with_helpful_hint_and_blocks_dangerous_nodes():
    with pytest.raises(comfy_importer.ComfyImportError, match=r"Save \(API Format\)"):
        comfy_importer.analyze_comfy_api_graph({"nodes": [{"id": 1, "type": "KSampler"}], "links": []})

    bad_graph = {
        "1": {"class_type": "PythonExecNode", "inputs": {"code": "print(1)"}},
    }
    with pytest.raises(comfy_importer.ComfyImportError, match="危险节点"):
        comfy_importer.analyze_comfy_api_graph(bad_graph)


def test_resolve_hf_weight_parses_blob_and_resolve_urls_and_fetches_sha256():
    commit = "1" * 40
    sha = "a" * 64

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/models/black-forest-labs/FLUX.1-dev/revision/main":
            return httpx.Response(
                200,
                json={"sha": commit, "cardData": {"license": "other"}, "tags": ["license:flux-1-dev"]},
            )
        if request.method == "POST" and request.url.path == f"/api/models/black-forest-labs/FLUX.1-dev/paths-info/{commit}":
            return httpx.Response(
                200,
                json=[{"path": "split/flux1-dev.safetensors", "lfs": {"oid": sha, "size": 12_345_678}}],
            )
        return httpx.Response(404, json={"error": "not found"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = comfy_importer.resolve_hf_weight(
            "https://huggingface.co/black-forest-labs/FLUX.1-dev/blob/main/split/flux1-dev.safetensors?download=true",
            client=client,
        )
        assert res["repo_id"] == "black-forest-labs/FLUX.1-dev"
        assert res["filename"] == "split/flux1-dev.safetensors"
        assert res["revision"] == commit
        assert res["sha256"] == sha
        assert res["size"] == 12_345_678
        assert res["license"] == "other"
        assert res["source_url"] == "https://huggingface.co/black-forest-labs/FLUX.1-dev"

        mirror_res = comfy_importer.resolve_hf_weight(
            "https://hf-mirror.com/black-forest-labs/FLUX.1-dev/resolve/main/split/flux1-dev.safetensors",
            client=client,
        )
        assert mirror_res["sha256"] == sha

    with pytest.raises(comfy_importer.ComfyImportError, match="huggingface.co"):
        comfy_importer.parse_hf_url("https://evil.example.com/a/b/blob/main/x.safetensors")


def test_import_comfy_workflow_auto_registers_model_validates_reviews_and_publishes_with_custom_nodes(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    repo = Repository(store)
    admin = {"id": "owner-1", "role": "admin"}
    req = _req()

    analyzed = comfy_importer.analyze_comfy_api_graph(_flux_api_graph())
    commit = "2" * 40
    custom_commit = "3" * 40
    weights_payload = [
        {
            "source": "huggingface",
            "target": w["target"],
            "repo_id": "example-org/flux-pack",
            "filename": w["filename"],
            "revision": commit,
            "sha256": f"{idx:064x}",
            "size": 1024 * 1024 * (idx + 1),
        }
        for idx, w in enumerate(analyzed["weights"], start=1)
    ]
    custom_nodes_payload = [
        {
            "repo": "https://github.com/example-org/ComfyUI-PostPack",
            "commit": custom_commit,
            "dir": "ComfyUI-PostPack",
            "install_requirements": True,
        }
    ]

    resp = review_routes.import_comfy_workflow(
        {
            "api_graph": analyzed["api_graph"],
            "workflow_key": "flux-custom-pack",
            "title": "Flux 自定义工作流",
            "version": "1.0.0",
            "modality": "image",
            "comfyui_commit": comfy_importer.DEFAULT_COMFYUI_COMMIT,
            "compute_spec": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"},
            "max_runtime_minutes": 45,
            "license": "apache-2.0",
            "weights": weights_payload,
            "custom_nodes": custom_nodes_payload,
            "parameters": analyzed["parameters"],
        },
        req,
        user=admin,
        st=store,
    )
    assert resp.status_code == 201
    import json

    body = json.loads(resp.body)["data"]
    wf = body["workflow"]
    model = body["model"]

    assert wf["state"] == "validated"
    assert wf["workflow_key"] == "flux-custom-pack"
    assert model["model_id"] == "flux-custom-pack"
    assert model["enabled"] is False
    assert model["is_mock"] is False

    # Review model + review workflow (stamps node_allowlist and reviewed=True on custom_nodes)
    review_routes.review_model(
        model["model_id"],
        {"confirmed": True, "license_accepted": True},
        req,
        user=admin,
        st=store,
    )
    review_resp = review_routes.review_workflow(
        wf["id"],
        {"confirmed": True},
        req,
        user=admin,
        st=store,
    )
    reviewed_wf = json.loads(review_resp.body)["data"]
    assert "DualCLIPLoader" in reviewed_wf["manifest"]["node_allowlist"]
    assert "FluxGuidance" in reviewed_wf["manifest"]["node_allowlist"]
    assert "MyCustomPostProcessor" in reviewed_wf["manifest"]["node_allowlist"]
    assert reviewed_wf["manifest"]["custom_nodes"][0]["reviewed"] is True
    assert reviewed_wf["manifest"]["custom_nodes"][0]["install_requirements"] is True

    # Worker security check accepts reviewed GitHub-pinned custom nodes, rejects unreviewed/unpinned ones
    accepted = worker._reviewed_custom_nodes(reviewed_wf["manifest"]["custom_nodes"])
    assert len(accepted) == 1
    with pytest.raises(worker.WorkerError):
        worker._reviewed_custom_nodes(
            [{"repo": "https://github.com/example-org/ComfyUI-PostPack", "commit": custom_commit, "dir": "ComfyUI-PostPack"}]
        )
    with pytest.raises(worker.WorkerError):
        worker._reviewed_custom_nodes(
            [
                {
                    "repo": "https://evil.example.com/org/repo",
                    "commit": custom_commit,
                    "dir": "repo",
                    "reviewed": True,
                }
            ]
        )

    # Simulate an accepted real smoke job and publish (must succeed even with non-hardcoded nodes!)
    model_row = repo.get("models", model["id"], admin["id"])
    sigs = review_routes._smoke_signatures(wf["id"], reviewed_wf, model_row)
    smoke_job = repo.create(
        "jobs",
        admin["id"],
        {
            "state": "completed",
            "provider": "colab",
            "workflow_smoke": True,
            "smoke_accepted": True,
            "acceptance_state": "accepted",
            "target_workflow_id": wf["id"],
            "workflow_key": wf["workflow_key"],
            "workflow_version": wf["workflow_version"],
            "model_id": model["model_id"],
            "smoke_compatibility_signature": sigs[0],
            "snapshot": {"smoke_compatibility_signature": sigs[0], "workflow_smoke": True},
        },
    )
    repo.update("models", model["id"], {"enabled": True}, admin["id"])
    repo.update(
        "workflows",
        wf["id"],
        {"smoke_test_passed": True, "smoke_test_kind": "real", "smoke_job_id": smoke_job["id"]},
        admin["id"],
    )
    published = Registry(repo).publish(admin["id"], wf["id"], confirmed=True)
    assert published["state"] == "published"
    assert published["active"] is True

    # Safety guard: a dangerous node cannot pass publish even on a validated draft
    poisoned_graph = copy.deepcopy(reviewed_wf["api_graph"])
    poisoned_graph["99"] = {"class_type": "ShellExecNode", "inputs": {}}
    poisoned_info = copy.deepcopy(reviewed_wf["object_info"])
    poisoned_info["ShellExecNode"] = {"input": {"required": {}}, "output": ["*"]}
    poisoned_wf = repo.create(
        "workflows",
        admin["id"],
        {
            "workflow_key": "flux-custom-pack",
            "workflow_version": "1.0.1",
            "model_id": model["model_id"],
            "state": "validated",
            "active": False,
            "manifest": copy.deepcopy(reviewed_wf["manifest"]),
            "api_graph": poisoned_graph,
            "object_info": poisoned_info,
            "review_approved": True,
            "smoke_test_passed": True,
            "smoke_test_kind": "real",
            "smoke_job_id": smoke_job["id"],
        },
    )
    with pytest.raises(ValueError, match="禁止|危险|dangerous"):
        Registry(repo).publish(admin["id"], poisoned_wf["id"], confirmed=True)
