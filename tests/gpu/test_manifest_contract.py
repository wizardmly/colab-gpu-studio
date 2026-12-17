import copy
import json
import math
from pathlib import Path

import pytest
from app.admission import validate_retry_compute
from app.common import APIError
from app.db import Store
from app.gpu import builtin
from app.gpu.inputs import resolve_input_images
from app.gpu.manifest import bind_parameters, digest, resolve_parameters, validate_manifest
from app.gpu.repository import Repository

OBJECT_INFO = {
    "DemoNode": {
        "input": {
            "required": {
                "text": ["STRING"],
                "steps": ["INT", {"default": 20, "min": 1, "max": 50}],
                "seed": ["INT", {"default": 1, "min": 0, "max": 2**31 - 1}],
            },
            "optional": {"image": ["IMAGE"]},
        },
        "output": ["IMAGE"],
    }
}
API_GRAPH = {"1": {"class_type": "DemoNode", "inputs": {"text": "hello", "steps": 20, "seed": 1}}}
MANIFEST = {
    "model_id": "demo",
    "parameters": {
        "prompt": {"type": "string", "default": "hello", "binding": {"node": "1", "input": "text"}},
        "steps": {
            "type": "integer",
            "default": 20,
            "min": 1,
            "max": 50,
            "binding": {"node": "1", "input": "steps"},
        },
        "seed": {
            "type": "integer",
            "default": 1,
            "min": -1,
            "max": 2**31 - 1,
            "binding": {"node": "1", "input": "seed"},
        },
    },
}


def test_validate_manifest_binds_only_real_object_info_inputs():
    result = validate_manifest(MANIFEST, API_GRAPH, OBJECT_INFO)
    assert result["parameters"]["prompt"]["binding"] == {"node": "1", "input": "text"}
    assert result["parameters"]["steps"]["type"] == "integer"


def test_validate_manifest_rejects_unknown_node_and_connected_input():
    with pytest.raises(ValueError, match="未知|unknown"):
        validate_manifest(
            {
                **MANIFEST,
                "parameters": {
                    **MANIFEST["parameters"],
                    "x": {"type": "string", "binding": {"node": "404", "input": "text"}},
                },
            },
            API_GRAPH,
            OBJECT_INFO,
        )
    graph = copy.deepcopy(API_GRAPH)
    graph["1"]["inputs"]["image"] = ["2", 0]
    with pytest.raises(ValueError, match="connected|连接"):
        validate_manifest(
            {
                **MANIFEST,
                "parameters": {
                    **MANIFEST["parameters"],
                    "image": {"type": "image", "binding": {"node": "1", "input": "image"}},
                },
            },
            graph,
            OBJECT_INFO,
        )


def test_resolve_parameters_applies_preset_and_rejects_unknown_or_invalid_values():
    resolved = resolve_parameters(MANIFEST, {"prompt": "world", "seed": -1}, {"steps": 30})
    assert resolved["prompt"] == "world" and resolved["steps"] == 30
    assert isinstance(resolved["seed"], int) and 0 <= resolved["seed"] <= 2**31 - 1
    with pytest.raises(ValueError, match="未知|unknown"):
        resolve_parameters(MANIFEST, {"nope": 1})
    with pytest.raises(ValueError, match="范围|range|类型|type"):
        resolve_parameters(MANIFEST, {"steps": 99})
    with pytest.raises(ValueError, match="类型|type"):
        resolve_parameters(MANIFEST, {"steps": "20"})


def test_bind_parameters_deep_copies_graph_and_writes_resolved_values():
    graph = copy.deepcopy(API_GRAPH)
    bound = bind_parameters(MANIFEST, graph, {"prompt": "bound", "steps": 33, "seed": -1})
    assert bound["1"]["inputs"]["text"] == "bound" and bound["1"]["inputs"]["steps"] == 33
    assert graph == API_GRAPH


def test_digest_is_canonical():
    assert digest({"b": 2, "a": 1}) == digest({"a": 1, "b": 2})
    assert len(digest({})) == 64


def test_validate_manifest_accepts_canonical_parameter_and_path_bindings():
    manifest = {
        "version": "1.2.3",
        "parameters": [
            {"name": "prompt", "type": "string", "default": "hello"},
            {"name": "steps", "type": "integer", "default": 20},
        ],
        "bindings": [
            {"parameter": "prompt", "node": "1", "path": "inputs.text"},
            {"parameter": "steps", "node": "1", "path": "inputs.steps"},
        ],
    }
    result = validate_manifest(manifest, API_GRAPH, OBJECT_INFO)
    assert isinstance(result["parameters"], dict)
    assert result["parameters"]["prompt"]["binding"] == {"node": "1", "input": "text"}
    assert resolve_parameters(result, {"prompt": "world", "steps": 21})["steps"] == 21


def test_validate_manifest_checks_every_node_and_link_type():
    graph = {
        "1": {"class_type": "DemoNode", "inputs": {"text": "hello", "steps": 20, "seed": 1}},
        "2": {"class_type": "MissingNode", "inputs": {}},
    }
    with pytest.raises(ValueError, match="节点类型|未知"):
        validate_manifest(MANIFEST, graph, OBJECT_INFO)

    graph = copy.deepcopy(API_GRAPH)
    graph["1"]["inputs"]["image"] = ["404", 0]
    with pytest.raises(ValueError, match="源节点|unknown|未知"):
        validate_manifest(MANIFEST, graph, OBJECT_INFO)

    graph = {
        "1": {"class_type": "DemoNode", "inputs": {"text": "hello", "steps": 20, "seed": 1}},
        "2": {"class_type": "DemoNode", "inputs": {"text": ["1", 0], "steps": 20, "seed": 1}},
    }
    with pytest.raises(ValueError, match="类型|输出"):
        validate_manifest(MANIFEST, graph, OBJECT_INFO)


def test_object_info_bounds_apply_when_manifest_omits_bounds_and_reject_nonfinite():
    manifest = copy.deepcopy(MANIFEST)
    manifest["parameters"]["steps"].pop("min")
    manifest["parameters"]["steps"].pop("max")
    normalized = validate_manifest(manifest, API_GRAPH, OBJECT_INFO)
    with pytest.raises(ValueError, match="范围"):
        resolve_parameters(normalized, {"steps": 0})
    with pytest.raises(ValueError, match="有限|finite|类型"):
        resolve_parameters(normalized, {"prompt": "x", "steps": math.inf, "seed": 1})


def test_seed_minus_one_is_resolved_to_a_real_integer(monkeypatch):
    monkeypatch.setattr("app.gpu.manifest.secrets.randbelow", lambda size: size - 1)
    normalized = validate_manifest(MANIFEST, API_GRAPH, OBJECT_INFO)
    resolved = resolve_parameters(normalized, {"prompt": "x", "steps": 20, "seed": -1})
    assert resolved["seed"] == 2**31 - 1
    assert isinstance(resolved["seed"], int)


def _builtin_bundle(filename: str) -> dict:
    root = Path(builtin.__file__).with_name("templates") / "builtin"
    return json.loads((root / filename).read_text(encoding="utf-8"))


def test_required_image_rejects_blank_and_optional_image_drops_load_node():
    ref_bundle = _builtin_bundle("minimax-h3-ref2v-1.4.0.json")
    i2v_bundle = _builtin_bundle("minimax-h3-i2v-1.1.0.json")

    for blank in ({}, {"ref_1": ""}, {"ref_1": "   "}):
        with pytest.raises(ValueError, match=r"请先选择或上传必填图片.*参考图 1"):
            resolve_parameters(ref_bundle["manifest"], blank)

    with pytest.raises(ValueError, match=r"请先选择或上传必填图片.*首帧图"):
        resolve_parameters(i2v_bundle["manifest"], {"first_frame": ""})

    resolved = resolve_parameters(
        ref_bundle["manifest"],
        {"ref_1": "input_ref_1.jpg", "ref_2": "", "ref_3": "   ", "seed": 42},
    )
    assert resolved["ref_1"] == "input_ref_1.jpg"
    for optional_key in ("ref_2", "ref_3", "ref_4", "ref_5", "ref_6"):
        assert optional_key not in resolved

    bound = bind_parameters(ref_bundle["manifest"], ref_bundle["api_graph"], resolved)
    assert bound["1"]["inputs"]["image"] == "input_ref_1.jpg"
    for node_id in ("2", "3", "4", "5", "6"):
        assert node_id not in bound


def test_bind_parameters_rejects_blank_load_image_input():
    img_info = {
        **OBJECT_INFO,
        "LoadImage": {"input": {"required": {"image": [["sample.png"]]}}, "output": ["IMAGE", "MASK"]},
    }
    img_graph = {
        **API_GRAPH,
        "2": {"class_type": "LoadImage", "inputs": {"image": "sample.png"}},
    }
    img_manifest = {
        **MANIFEST,
        "parameters": {
            **MANIFEST["parameters"],
            "image": {"type": "image", "label": "首帧图", "required": True, "binding": {"node": "2", "input": "image"}},
        },
    }
    normalized = validate_manifest(img_manifest, img_graph, img_info)
    with pytest.raises(ValueError, match=r"请先选择或上传必填图片.*首帧图"):
        bind_parameters(normalized, img_graph, {"prompt": "hello", "steps": 20, "seed": 1, "image": "   "})

    unbound_blank_graph = {
        **API_GRAPH,
        "2": {"class_type": "LoadImage", "inputs": {"image": ""}},
    }
    with pytest.raises(ValueError, match=r"LoadImage.*缺少有效的参考图文件"):
        bind_parameters(MANIFEST, unbound_blank_graph, {"prompt": "hello", "steps": 20, "seed": 1})


def test_resolve_input_images_and_retry_reject_blank_required_image(tmp_path):
    ref_bundle = _builtin_bundle("minimax-h3-ref2v-1.4.0.json")

    for blank_val in ("", "   "):
        with pytest.raises(APIError) as exc_info:
            resolve_input_images(
                lambda _aid: pytest.fail("should not resolve asset for blank id"),
                "proj-1",
                ref_bundle["manifest"],
                {"ref_1": blank_val, "ref_2": ""},
            )
        assert exc_info.value.status == 422
        assert exc_info.value.code == "VALIDATION_ERROR"
        assert "参考图 1" in exc_info.value.message

    store = Store(f"sqlite:///{tmp_path / 'retry_guard.db'}")
    repo = Repository(store)
    original = {
        "id": "job-empty-loadimage",
        "provider": "colab",
        "snapshot": {
            "bound_graph": {
                "1": {"class_type": "LoadImage", "inputs": {"image": ""}},
            }
        },
    }
    with pytest.raises(APIError) as retry_exc:
        validate_retry_compute(repo, {"id": "owner", "role": "admin"}, original)
    assert retry_exc.value.status == 409
    assert retry_exc.value.code == "INVALID_INPUT_IMAGE"
