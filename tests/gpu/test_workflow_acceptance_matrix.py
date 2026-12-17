"""Offline binding acceptance for every shipped graph, plus an imported schema."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from app import review_routes
from app.db import Store
from app.gpu import builtin
from app.gpu import runtime_worker as worker
from app.gpu.manifest import bind_parameters, resolve_parameters, validate_manifest
from app.gpu.registry import Registry
from app.gpu.repository import Repository

ROOT = Path(builtin.__file__).with_name('templates') / 'builtin'
ENTRIES = json.loads((ROOT / 'catalog.json').read_text())['workflows']


@pytest.mark.parametrize('entry', ENTRIES, ids=lambda value: value['file'])
def test_each_builtin_binds_defaults_and_reference_fields_without_mutating_graph(entry):
    bundle = json.loads((ROOT / entry['file']).read_text())
    original = copy.deepcopy(bundle['api_graph'])
    manifest = validate_manifest(bundle['manifest'], original, bundle['object_info'])
    supplied = {key: 'offline-reference' for key, spec in manifest['parameters'].items()
                if spec.get('type') in {'image', 'video', 'asset'} and spec.get('required')}
    supplied['seed'] = 42
    resolved = resolve_parameters(manifest, supplied)
    bound = bind_parameters(manifest, original, resolved)
    assert bound and original == bundle['api_graph']
    assert resolved['seed'] == 42
    assert set(resolved).issubset(manifest['parameters'])


def test_imported_custom_parameter_names_are_schema_driven():
    manifest = {'model_id': 'offline-custom', 'version': '1.0.0', 'parameters': {
        'unfamiliar_caption': {'type': 'string', 'default': 'hello', 'binding': {'node':'1','input':'text'}},
        'unfamiliar_iterations': {'type':'integer','default':7,'min':1,'max':10,
                                 'binding':{'node':'1','input':'steps'}}}}
    graph = {'1': {'class_type':'CustomNode', 'inputs':{'text':'old','steps':1}}}
    info = {'CustomNode': {'input':{'required':{'text':['STRING'],'steps':['INT',{'min':1,'max':10}]}},'output':['IMAGE']}}
    checked = validate_manifest(manifest, graph, info)
    resolved = resolve_parameters(checked, {'unfamiliar_caption':'imported','unfamiliar_iterations':9})
    bound = bind_parameters(checked, graph, resolved)
    assert bound['1']['inputs'] == {'text':'imported','steps':9}
    assert graph['1']['inputs'] == {'text':'old','steps':1}


def test_krea2_moss_mj_130_variants_loras_custom_nodes_and_review_gate(tmp_path):
    builtin._bundles.cache_clear()
    bundles = builtin._bundles()
    bundle = next(
        (b for b in bundles if b["workflow_key"] == "krea2-moss-dual-t2i" and b["manifest"]["version"] == "1.3.0"),
        None,
    )
    assert bundle is not None

    manifest = bundle["manifest"]
    assert manifest["weight_files"] == manifest["dependencies"]["weight_files"]
    assert len(manifest["weight_files"]) == 12
    for weight in manifest["weight_files"]:
        assert weight.get("source") not in {"drive", "user-provided"}
        assert weight.get("repo_id") and weight.get("filename")
        assert len(weight["revision"]) == 40
        assert len(weight["sha256"]) == 64
        assert isinstance(weight["size"], int) and weight["size"] > 0

    assert manifest["custom_nodes"] == manifest["dependencies"]["custom_nodes"]
    assert len(manifest["custom_nodes"]) == 1
    assert len(worker._reviewed_custom_nodes(manifest["custom_nodes"])) == 1
    assert len(worker._validate_weights(manifest)) == 12

    allowlist = set(manifest["node_allowlist"])
    for preset in ("mj_cinema", "mj_portrait", "mj_film", "pure_dual", "custom"):
        resolved = resolve_parameters(manifest, {"prompt": "test", "style_preset": preset, "seed": 7})
        bound = bind_parameters(manifest, bundle["api_graph"], resolved)
        worker._check_loras(bound, manifest, [])
        assert {node["class_type"] for node in bound.values()} <= allowlist

    pure_resolved = resolve_parameters(manifest, {"prompt": "test", "style_preset": "pure_dual", "seed": 7})
    pure_bound = bind_parameters(manifest, bundle["api_graph"], pure_resolved)
    for node_id in ("102", "103", "104", "105", "106", "107"):
        assert node_id not in pure_bound
    assert pure_bound["15"]["inputs"]["model"] == ["10", 0]
    assert pure_bound["35"]["inputs"]["model"] == ["31", 0]
    assert pure_bound["18"]["inputs"]["preset"] == "subtle"

    custom_resolved = resolve_parameters(
        manifest,
        {
            "prompt": "test",
            "style_preset": "custom",
            "rebalance_preset": "detail",
            "lora_krea_mj_raw": 0.9,
            "lora_moss_realism": 0.8,
            "seed": 7,
        },
    )
    custom_bound = bind_parameters(manifest, bundle["api_graph"], custom_resolved)
    assert custom_bound["18"]["inputs"]["preset"] == "detail"
    assert custom_bound["106"]["inputs"]["strength_model"] == 0.9
    assert custom_bound["107"]["inputs"]["strength_model"] == 0.8

    store = Store(f"sqlite:///{tmp_path / 'krea_130_review.db'}")
    repo = Repository(store)
    registry = Registry(repo)
    registry.bootstrap("owner")
    wf_130 = registry.get_workflow("owner", "krea2-moss-dual-t2i", "1.3.0")
    validated = registry.validate("owner", wf_130["id"])
    assert validated["state"] == "validated"

    req = SimpleNamespace(state=SimpleNamespace(request_id="req-krea-130-review"))
    admin_user = {"id": "owner", "role": "admin"}
    model_resp = review_routes.review_model(
        "krea2-moss-dual",
        {"confirmed": True, "license_accepted": True},
        req,
        user=admin_user,
        st=store,
    )
    assert model_resp.status_code == 200
    review_resp = review_routes.review_workflow(
        wf_130["id"],
        {"confirmed": True},
        req,
        user=admin_user,
        st=store,
    )
    assert review_resp.status_code == 200
    reviewed = json.loads(review_resp.body)["data"]
    assert reviewed["review_approved"] is True
    assert "ConditioningKrea2Rebalance" in reviewed["manifest"]["node_allowlist"]
