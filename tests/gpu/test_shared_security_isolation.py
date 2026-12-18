"""Exercise the public API and the remote execution boundary without network I/O."""

import base64
import hashlib
import json
import uuid
from types import SimpleNamespace

import pytest
from app import admission
from app.common import APIError
from app.config import settings
from app.gpu import lora_tickets, runtime_worker
from app.gpu.artifacts import LocalArtifactStore
from app.gpu.drive import DriveStorage
from app.gpu.mcp import MCPGPUExecutor, build_cancel_code, build_purge_code
from app.gpu.registry import Registry
from app.gpu.sharing import evaluate_shared_access
from app.job_schemas import normalize_policy
from app.presenters import public_job
from test_shared_keepalive import BASE, Rig


@pytest.fixture
def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path)


@pytest.mark.parametrize("viewer,status", [("a", 403), ("b", 404)])
def test_t01_rbac_all_subpaths(rig, viewer, status):
    rig.create(sharing_scope="selected_users", shared_user_ids=["a"])
    rig.viewer = viewer
    url = BASE + "/" + rig.id
    for verb, suffix, body in [
        ("post", "stop", dict(confirmed=True)),
        ("patch", "keepalive", dict(keepalive_minutes=120)),
        ("patch", "sharing", dict(sharing_scope="all_enabled")),
        ("patch", "retention", dict(mode="save")),
        ("post", "warmup", dict(warmup_workflows=["demo-mock"])),
        ("get", "events", None),
        ("get", "workbench", None),
        ("post", "workbench/actions", dict(action="stop_current_job")),
    ]:
        resp = rig.client.request(verb, url + "/" + suffix, json=body, headers={"Idempotency-Key": "op"})
        assert resp.status_code == status, resp.text
    assert rig.client.get(url).status_code == (200 if viewer == "a" else 404)
    assert rig.client.get(url + "/jobs").status_code == (200 if viewer == "a" else 404)
    assert rig.client.post(BASE + "/shared", json={"provider": "mock"}).status_code == 403
    rig.viewer = "owner"
    assert (
        rig.client.patch(url + "/retention", json={"mode": "retain", "key": "op"}).json()["error"]["code"]
        == "USE_SHARED_KEEPALIVE_API"
    )


def test_t02_whitelist_and_real_admission(rig):
    rig.create()
    project = rig.store.create("projects", "a", {"name": "private"})
    policy = dict(provider="mock", allocation="reuse_instance", instance_id=rig.id, account_id=None)
    assert normalize_policy(policy)["allocation"] == "existing"
    job = admission.admit_job(
        rig.store,
        {"id": "a"},
        dict(
            project_id=project["id"],
            execution_policy=policy,
            model_id="demo-mock",
            workflow_key="demo-mock",
            workflow_version=1,
            params={},
            asset_ids=[],
        ),
        "job",
    )
    job = rig.run(job["id"], "running")
    assert job["shared_instance"] and job["account_id"] and rig.lease()["owner_id"] == "owner"
    assert not {"account_id", "account_alias_snapshot", "requested_account_id"} & public_job(job).keys()
    assert "account_id" not in public_job(job)["execution_policy"]
    rig.viewer = "b"
    url = BASE + "/" + rig.id
    detail = rig.client.get(url).json()["data"]
    for item in (detail, rig.client.get(BASE + "?detail=true").json()["data"][0]):
        assert item["busy"] and not item["active_job_is_mine"] and not item["can_manage"]
        assert item.get("current_job_id") is None and not item.get("account_id")
        assert (
            not {"shared_user_ids", "budget_reserved", "lease_id", "billing_cursor", "sharing_scope"}
            & item.keys()
        )
        assert job["id"] not in json.dumps(item) and job["account_id"] not in json.dumps(item)
    assert not rig.client.get(url + "/jobs").json()["data"]
    rig.viewer = "a"
    assert rig.client.get(url).json()["data"]["current_job_id"] == job["id"]
    assert len(rig.client.get(url + "/jobs").json()["data"]) == 1


def test_t03_real_gpu_disabled_and_account_scope(rig):
    inst = rig.create(provider="colab")
    for target in (None, rig.id):
        with pytest.raises(APIError) as err:
            admission._validate_allocation(rig.repo, {"id": "c"}, dict(provider="colab", instance_id=target))
        assert err.value.status == 403
    assert not evaluate_shared_access(rig.repo, "c", inst).can_use
    assigned = dict(inst, sharing_scope="account_assigned")
    assert not evaluate_shared_access(rig.repo, "a", assigned).can_use
    rig.store.update("users", "a", dict(compute_policy=dict(allowed_account_ids=[rig.account])))
    assert evaluate_shared_access(rig.repo, "a", assigned).can_use
    rig.store.update("users", "a", dict(enabled=False))
    assert not evaluate_shared_access(rig.repo, "a", inst).can_use


def test_t04_wipe_even_on_failure(tmp_path, monkeypatch, capsys):
    eid = str(uuid.uuid4())
    root = tmp_path / eid
    root.mkdir()
    payload = root / "payload.json"
    payload.write_text(
        json.dumps(
            dict(
                execution_id=eid,
                execution_dir=str(root),
                drive_cache={"access_token": "private"},
                snapshot=dict(
                    input_files=["private"], bound_graph={}, resolved_params={}, lora_files=["private"]
                ),
            )
        )
    )
    monkeypatch.setattr(runtime_worker, "_snapshot", lambda p: (p["snapshot"], {}, {}))
    monkeypatch.setattr(runtime_worker, "_probe_gpu", lambda: None)

    def fail(*args):
        assert json.loads(payload.read_text()) == {"execution_id": eid}
        for name in runtime_worker._WARM_LEFTOVERS:
            folder = root / "ComfyUI" / name
            folder.mkdir(parents=True)
            (folder / "private").touch()
        raise RuntimeError("stop")

    monkeypatch.setattr(runtime_worker, "_execute_comfy", fail)
    assert runtime_worker.main([str(payload)]) == 0
    assert json.loads((root / "status.json").read_text())["state"] == "failed"
    assert all(not (root / "ComfyUI" / name).exists() for name in runtime_worker._WARM_LEFTOVERS)
    compile(build_cancel_code(eid), "cancel", "exec")
    code = (
        build_purge_code(eid)
        .replace("/content/ai-studio", tmp_path.as_posix())
        .replace("/content/ComfyUI", (tmp_path / "tree").as_posix())
    )
    code = code.replace("'/tmp'", repr(tmp_path.as_posix())).replace(
        "'/proc'", repr((tmp_path / "proc").as_posix())
    )
    exec(compile(code, "purge", "exec"), {})
    assert not root.exists() and json.loads(capsys.readouterr().out.splitlines()[-1])["purged"]


@pytest.mark.parametrize("failure", [False, True])
def test_t04_purge_before_handoff(rig, monkeypatch, failure):
    rig.create()
    first = rig.job()
    active = rig.run(first, "running")
    second = rig.job("b", lock=True)
    checks = []

    def purge(handle, eid):
        assert eid == active["execution_id"]
        checks.append(rig.inst()["current_job_id"])
        if failure:
            raise TimeoutError
        return True

    monkeypatch.setattr(rig.executor, "cancel_and_purge", purge)
    rig.run(first, "completed")
    assert checks == [first] * (3 if failure else 1)
    if failure:
        assert rig.inst()["state"] == "quarantined" and rig.inst()["dirty_state"]
        rig.s.watchdog()
        assert rig.inst()["state"] == "deleted" and rig.repo.get("jobs", second).get("lease_id") is None
    else:
        assert rig.inst()["current_job_id"] == second


def test_t05_drive_identity_and_asset_ownership(rig, monkeypatch):
    target = str(uuid.uuid4())
    rig.repo.create(
        "accounts", "owner", dict(account_id=target, connected=True, allow_allocation=False), record_id=target
    )
    rig.repo.update("accounts", rig.account, dict(drive_account_id=target), "owner")
    rig.create(provider="colab")
    monkeypatch.setattr(
        admission,
        "_google_status",
        lambda repo, uid, aid: {"colab": {"connected": uid == "owner" and aid == rig.account}},
    )
    monkeypatch.setattr("app.gpu.ccu.maybe_sample_balance", lambda *_: None)
    shared = {}
    admission._validate_allocation(rig.repo, {"id": "a"}, {"provider": "colab"}, shared=shared)
    assert shared["drive_account_id"] == target
    jid = rig.job()
    job = rig.run(jid, "running")
    with DriveStorage(job, rig.repo) as drive:
        assert drive.owner_id == "a" and drive.credential_owner_id == "owner" and drive.account_id == target
        monkeypatch.setattr(drive, "_root_folder", lambda: "AI-Studio")
        monkeypatch.setattr(drive, "_folder", lambda name, parent: parent + "/" + name)
        assert drive._job_parent("outputs/job/exec/image.png") == "AI-Studio/a/outputs/job/exec"
    asset_id = rig.run(jid, "completed")["output_asset_ids"][0]
    assert rig.store.get("assets", asset_id, "a")["owner_id"] == "a"
    assert rig.store.get("assets", asset_id, "b") is None
    from app.main import download_asset

    rig.client.app.state.store = rig.store
    rig.client.app.add_api_route("/preview/{asset_id}", download_asset)
    rig.viewer = "a"
    assert rig.client.get("/preview/" + asset_id).content == rig.executor.output
    rig.viewer = "b"
    assert rig.client.get("/preview/" + asset_id).status_code == 404


def test_t05_mcp_artifact_owner(tmp_path):
    value = object.__new__(MCPGPUExecutor)
    value.owner_id = "owner"
    value.artifact_store = LocalArtifactStore(tmp_path)
    value._session = lambda *_: "session"
    eid = str(uuid.uuid4())
    content = b"one"
    manifest = dict(
        filename="out.mp4", mime="video/mp4", size_bytes=3, sha256=hashlib.sha256(content).hexdigest()
    )
    replies = iter(
        [
            dict(execution_id=eid, state="completed", artifacts=[manifest]),
            dict(execution_id=eid, offset=0, content=base64.b64encode(content).decode()),
        ]
    )
    value._exec_code_on_handle = lambda *_: next(replies)
    result = value.poll({}, dict(id="job", owner_id="a", execution_id=eid))
    _, path = value.artifact_store.verify_manifest(result["artifacts"][0], "a", eid)
    assert path.read_bytes() == content


def test_t05_single_read_lora(rig, monkeypatch):
    rig.create()
    jid = rig.job()
    item = dict(id="file-id", size=12, lora_drive_account_id=None)
    rig.repo.update("jobs", jid, {"snapshot": {"lora_files": [item]}}, "a")
    job = rig.run(jid, "running")
    monkeypatch.setattr(settings, "site_url", "https://example.org")
    eid = job["execution_id"]
    token = lora_tickets.grant(rig.repo, job, eid, [item])[0]["read_token"]
    assert token not in json.dumps(rig.repo.get("executions", eid))
    assert lora_tickets.redeem(rig.repo, eid, token).drive_file_id == "file-id"
    assert lora_tickets.redeem(rig.repo, eid, token) is None


def test_t12_partial_warmup_with_disk_guard(rig, tmp_path, monkeypatch):
    Registry(rig.repo).bootstrap("owner")
    rig.create(warmup_mode="all_published")
    worker = runtime_worker
    monkeypatch.setattr(worker, "_probe_gpu", lambda: None)
    monkeypatch.setattr(
        worker, "_validate_weights", lambda m: [dict(target="item", size=m["size"], sha256="0" * 64)]
    )
    monkeypatch.setattr(worker, "_warm_take", lambda *a, **kw: False)
    monkeypatch.setattr(worker, "_pool_lookup", lambda *a: None)
    monkeypatch.setattr(
        worker.shutil, "disk_usage", lambda *_: SimpleNamespace(total=112 * 2**30, free=12 * 2**30)
    )
    monkeypatch.setattr(worker, "MODEL_CACHE_MAX_BYTES", 70 * 2**30)
    monkeypatch.setattr(worker, "WARM_POOL_MAX_ENTRIES", 3)

    def restore(root, payload, manifest, *args, prestart):
        assert not prestart
        if manifest["size"] == 2:
            raise RuntimeError("HF 502")
        (root / "ComfyUI").mkdir()
        return {"key": "env"}, [], None

    monkeypatch.setattr(worker, "_restore_comfy", restore)
    targets = [
        dict(workflow_key=str(size), state="pending", manifest=dict(comfy_commit="a" * 40, size=size))
        for size in (1, 2, 3 * 2**30)
    ]
    root = tmp_path / "warm"
    root.mkdir()
    worker.run_job(dict(mode="warmup", targets=targets), root)
    result = json.loads((root / "status.json").read_text())
    assert [i["state"] for i in result["warmup"]["items"]] == ["ready", "failed", "skipped_disk_limit"]
    monkeypatch.setattr(rig.executor, "poll_warmup", lambda *_: result)
    rig.s.tick()
    rig.s.tick()
    assert rig.inst()["warmup"]["state"] == "partial" and rig.inst()["state"] == "retained_idle"
    assert rig.inst()["warmup"]["warmed_workflows"] == ["1"]


def test_t04_lora_cannot_escape_tenant_folder(tmp_path):
    with pytest.raises(runtime_worker.WorkerError, match="target is invalid"):
        runtime_worker._restore_user_loras(
            tmp_path, [{"target": "user/../outside.safetensors"}], None
        )


def test_t05_expired_lora_grant(rig, monkeypatch):
    rig.create()
    jid = rig.job()
    item = dict(id="item", size=1)
    rig.repo.update("jobs", jid, {"snapshot": {"lora_files": [item]}}, "a")
    job = rig.run(jid, "running")
    monkeypatch.setattr(settings, "site_url", "https://example.org")
    eid = job["execution_id"]
    token = lora_tickets.grant(rig.repo, job, eid, [item])[0]["read_token"]
    monkeypatch.setattr(lora_tickets, "time", SimpleNamespace(time=lambda: rig.now+3601))
    assert lora_tickets.redeem(rig.repo, eid, token) is None
