import base64
import io
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from app import main as main_module
from app import storage
from app.admission import merge_retry_policy, validate_retry_compute
from app.common import APIError
from app.db import Store
from app.gpu import inputs, repository
from app.gpu.accounts import AccountService
from app.gpu.compute import MockColabProvider, MockGPUExecutor
from app.gpu.inputs import compact_input_files, resolve_input_images
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from app.presenters import public_job
from app.security import encrypt_secret
from app.users import UserService
from PIL import Image


def test_failed_mock_job_can_run_second_attempt_without_losing_evidence():
    repo=Repository(Store('sqlite://'))
    job,_=repo.create_job('u',{'provider':'mock'},'original')
    provider=MockColabProvider()
    failed=MockGPUExecutor(fail_on_start=True)
    scheduler=Scheduler(repo,provider_factory=lambda job:provider,executor_factory=lambda job:failed)
    for _ in range(20):
        scheduler.tick()
    original=repo.get('jobs',job['id'],'u')
    assert original['state']=='failed'
    old_instance_id=original.get('instance_id')
    assert old_instance_id
    execution=original['execution_id']
    retried=repo.retry_attempt(job['id'],'u','attempt-two')
    assert retried['state']=='queued'
    assert retried.get('attempt_id') == 'attempt-two'
    assert retried.get('instance_id') is None
    assert retried.get('account_id') is None
    assert not retried.get('instance_completion_recorded')
    assert retried['snapshot']==original['snapshot'] if 'snapshot' in original else 'snapshot' not in retried
    assert repo.retry_attempt(job['id'],'u','attempt-two')['id']==job['id']
    with pytest.raises(ValueError):
        repo.retry_attempt(job['id'],'u','other-key')
    healthy=MockGPUExecutor()
    scheduler=Scheduler(repo,provider_factory=lambda job:provider,executor_factory=lambda job:healthy)
    for _ in range(20):
        scheduler.tick()
    result=repo.get('jobs',job['id'],'u')
    assert result['state']=='completed'
    assert result['attempt_number']==2
    assert result['instance_id'] != old_instance_id
    assert result['execution_id']!=execution
    executions=repo.list('executions','u')
    assert len(executions)==2
    assert repo.get('executions',execution,'u')['state']=='failed'
    assert len(result['attempt_history'])==1


def test_failed_retry_does_not_rebind_to_the_old_requested_instance():
    repo=Repository(Store('sqlite://'))
    repo.create('accounts','u',{
        'account_id':'mock-account','provider':'mock','connected':True,
        'auth_status':'connected','enabled':True,'allow_allocation':True,
    },record_id='mock-account')
    old_instance=repo.create('instances','u',{
        'state':'ready','account_id':'mock-account','provider':'mock',
        'current_job_id':None,'runtime_deleted':False,
    },record_id='old-instance')
    body={
        'provider':'mock',
        'execution_policy':{'provider':'mock','instance_id':old_instance['id']},
    }
    job,_=repo.create_job('u',body,'original',admitted={
        'requested_instance_id':old_instance['id'],
    })
    provider=MockColabProvider()
    scheduler=Scheduler(repo,provider_factory=lambda job:provider,
                        executor_factory=lambda job:MockGPUExecutor(fail_on_start=True))
    for _ in range(20):
        scheduler.tick()
    original=repo.get('jobs',job['id'],'u')
    assert original['state']=='failed'
    assert original['instance_id']==old_instance['id']
    assert original['requested_instance_id']==old_instance['id']
    assert original['execution_policy']['instance_id']==old_instance['id']
    assert repo.get('instances',old_instance['id'],'u')['state'] in {'releasing','deleted'}

    retried=repo.retry_attempt(job['id'],'u','attempt-two')
    assert retried['state']=='queued'
    assert retried.get('instance_id') is None
    assert retried.get('requested_instance_id') is None
    assert retried['execution_policy'].get('instance_id') is None
    assert retried['request_body']==body
    assert retried['attempt_history'][0]['instance_id']==old_instance['id']
    assert retried['attempt_history'][0]['requested_instance_id']==old_instance['id']
    assert retried['attempt_history'][0]['execution_policy']['instance_id']==old_instance['id']

    healthy=MockGPUExecutor()
    scheduler=Scheduler(repo,provider_factory=lambda job:provider,
                        executor_factory=lambda job:healthy)
    for _ in range(20):
        scheduler.tick()
    result=repo.get('jobs',job['id'],'u')
    assert result['state']=='completed'
    assert result['instance_id'] != old_instance['id']


def test_retry_attempt_refuses_uncleaned_lease_and_wrong_owner():
    repo=Repository(Store('sqlite://'))
    job=repo.create('jobs','u',{'state':'failed','provider':'mock'})
    repo.create('leases','u',{'state':'cleanup_pending','owner_job_id':job['id']})
    with pytest.raises(ValueError,match='lease'):
        repo.retry_attempt(job['id'],'u','a')
    with pytest.raises(KeyError):
        repo.retry_attempt(job['id'],'other','a')


def test_public_job_exposes_sanitized_execution_policy():
    raw = {
        "id": "job-pub-policy",
        "owner_id": "owner",
        "provider": "colab",
        "state": "failed",
        "execution_policy": {
            "provider": "colab",
            "max_runtime_minutes": 45,
            "allocation": "auto",
            "account_id": "acct-1",
            "instance_id": None,
            "lifecycle": "smart",
            "retain_idle_minutes": 15,
            "gpu_selection": "specific",
            "requested_spec": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"},
            "queue_mode": "queue",
            "failure_retry": "alloc",
            "failure_retry_max": 5,
            "secret": "must-strip",
            "connectionInfo": {"token": "must-strip"},
        },
    }
    projected = public_job(raw)
    assert projected["execution_policy"]["gpu_selection"] == "specific"
    assert projected["execution_policy"]["requested_spec"]["accelerator"] == "L4"
    assert projected["execution_policy"]["max_runtime_minutes"] == 45
    assert "secret" not in projected["execution_policy"]
    assert "connectionInfo" not in projected["execution_policy"]


def test_retry_attempt_and_route_support_overriding_cloud_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("GPU_REAL_ENABLED", "1")
    monkeypatch.delenv("STUDIO_OFFLINE_TEST", raising=False)
    monkeypatch.setenv("GPU_REAL_RETENTION_VERIFIED", "1")
    monkeypatch.setenv("GPU_UNIT_RATE", "1.0")
    monkeypatch.setenv("GPU_MAX_JOB_UNITS", "50.0")

    store = Store(f"sqlite:///{tmp_path / 'retry_override.db'}")
    UserService(store).ensure_super_admin()
    repo = Repository(store)
    admin_user = {"id": "owner", "role": "admin"}

    acct_svc = AccountService(repo, "owner")
    acct_a = acct_svc.create({"alias": "主账号", "enabled": True, "allow_allocation": True}, "create-a")["account_id"]
    acct_b = acct_svc.create({"alias": "备用号", "enabled": True, "allow_allocation": True}, "create-b")["account_id"]
    for aid in (acct_a, acct_b):
        for purpose in ("colab", "drive"):
            repo.create(
                "credentials",
                "owner",
                {
                    "provider": "google",
                    "purpose": purpose,
                    "account_id": aid,
                    "encrypted_access_token": encrypt_secret(f"{aid}-{purpose}-access"),
                    "encrypted_refresh_token": encrypt_secret(f"{aid}-{purpose}-refresh"),
                    "expires_at": 9_999_999_999,
                },
            )

    orig_policy = {
        "provider": "colab",
        "max_runtime_minutes": 40,
        "allocation": "auto",
        "account_id": acct_a,
        "instance_id": None,
        "lifecycle": "save",
        "retain_idle_minutes": 15,
        "gpu_selection": "workflow",
        "queue_mode": "queue",
        "failure_retry": "alloc",
        "failure_retry_max": 5,
    }
    job, _ = repo.create_job(
        "owner",
        {
            "project_id": "proj-1",
            "model_id": "demo-mock",
            "workflow_key": "demo-mock",
            "workflow_version": 1,
            "params": {},
            "execution_policy": orig_policy,
        },
        "orig-key",
        admitted={
            "execution_policy": orig_policy,
            "requested_account_id": acct_a,
            "requested_spec": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_HIGHMEM"},
            "max_runtime_minutes": 40,
            "snapshot": {"bound_graph": {"1": {"class_type": "SaveImage", "inputs": {"filename_prefix": "ok"}}}},
        },
    )
    repo.update("jobs", job["id"], {"state": "failed"}, "owner")
    original = repo.get("jobs", job["id"], "owner")

    # Switching provider must be rejected.
    with pytest.raises(APIError) as provider_exc:
        merge_retry_policy(original, {"provider": "mock"})
    assert provider_exc.value.status == 422
    assert provider_exc.value.code == "PROVIDER_INVALID"

    # Switching to gpu_selection="auto" strips stale requested_spec.
    auto_merged = merge_retry_policy(original, {"gpu_selection": "auto", "account_id": acct_b})
    assert auto_merged["gpu_selection"] == "auto"
    assert "requested_spec" not in auto_merged

    with monkeypatch.context() as patch:
        patch.delenv("GPU_UNIT_RATE", raising=False)
        with pytest.raises(APIError) as unknown:
            main_module.retry_attempt(
                job["id"], SimpleNamespace(headers={"Idempotency-Key": "missing-rate"}),
                body={"execution_policy": {"account_id": acct_b}}, user=admin_user, st=store,
            )
        assert (unknown.value.status, unknown.value.code) == (503, "RATE_UNKNOWN")
        assert repo.get("jobs", job["id"], "owner")["state"] == "failed"

    # Disabled account or over-budget job is blocked before mutation.
    disabled_acct = acct_svc.create({"alias": "停用号", "enabled": False, "allow_allocation": False}, "create-dis")["account_id"]
    with pytest.raises(APIError) as acct_exc:
        validate_retry_compute(repo, admin_user, original, execution_policy={"account_id": disabled_acct})
    assert acct_exc.value.status == 409
    assert acct_exc.value.code == "ACCOUNT_UNAVAILABLE"

    monkeypatch.setenv("GPU_MAX_JOB_UNITS", "10.0")
    with pytest.raises(APIError) as budget_exc:
        validate_retry_compute(
            repo,
            admin_user,
            original,
            execution_policy={"account_id": acct_b, "max_runtime_minutes": 25},
        )
    assert budget_exc.value.code == "GPU_BUDGET_EXCEEDED"
    monkeypatch.setenv("GPU_MAX_JOB_UNITS", "200.0")

    # Valid override via retry_attempt route updates policy and clears top-level requested_spec.
    req = SimpleNamespace(
        headers={"Idempotency-Key": "override-retry-1"},
        state=SimpleNamespace(request_id="req-override-1"),
    )
    resp = main_module.retry_attempt(
        job["id"],
        req,
        body={
            "execution_policy": {
                "account_id": acct_b,
                "instance_id": None,
                "gpu_selection": "specific",
                "requested_spec": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"},
                "queue_mode": "new_instance",
                "lifecycle": "smart",
                "retain_idle_minutes": 20,
                "max_runtime_minutes": 25,
                "failure_retry": "all",
                "failure_retry_max": 10,
            }
        },
        user=admin_user,
        st=store,
    )
    assert resp.status_code == 202
    payload = json.loads(resp.body)["data"]
    assert payload["state"] == "queued"
    assert payload["requested_account_id"] == acct_b
    assert payload["max_runtime_minutes"] == 25
    assert payload["execution_policy"]["account_id"] == acct_b
    assert payload["execution_policy"]["gpu_selection"] == "specific"
    assert payload["execution_policy"]["requested_spec"] == {
        "variant": "VARIANT_GPU",
        "accelerator": "L4",
        "shape": "SHAPE_STANDARD",
    }
    assert payload["execution_policy"]["queue_mode"] == "new_instance"
    assert payload["execution_policy"]["lifecycle"] == "smart"
    assert payload["execution_policy"]["retain_idle_minutes"] == 20
    assert payload["execution_policy"]["failure_retry"] == "all"
    assert payload["execution_policy"]["failure_retry_max"] == 10

    stored = repo.get("jobs", job["id"], "owner")
    assert stored.get("requested_spec") is None
    events = [e for e in repo.list("events", "owner") if e.get("job_id") == job["id"]]
    assert any(e.get("message") == "已更新云参数并原地重新入队重试，保留上次失败记录" for e in events)


def test_retry_auto_clears_omitted_instance_id():
    original = {"execution_policy": {
        "provider": "colab", "allocation": "existing", "instance_id": "00000000-0000-4000-8000-000000000001",
    }}
    policy = merge_retry_policy(original, {"allocation": "auto"})
    assert policy["allocation"] == "auto"
    assert policy.get("instance_id") is None
    assert original["execution_policy"]["instance_id"]


@pytest.fixture
def image_job(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.settings, "data_dir", tmp_path)
    store = Store(f"sqlite:///{tmp_path / 'retry-image.db'}")
    owner = UserService(store).ensure_super_admin()
    repo = Repository(store)
    project = store.create("projects", owner["id"], {"title": "test"})
    source = io.BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (80, 40), "blue").save(source, "JPEG", exif=exif)
    asset = storage.save_asset(store, owner["id"], project["id"], source.getvalue(), "portrait.jpg")
    manifest = {"parameters": {"photo": {"type": "image", "max_edge": 32}}}
    params = {"photo": asset["id"]}
    bound, files = resolve_input_images(lambda aid: store.get("assets", aid, owner["id"]), project["id"], manifest, params)
    snapshot = {"manifest": manifest, "resolved_params": params, "input_files": files,
                "bound_graph": {"1": {"class_type": "LoadImage", "inputs": {"image": bound["photo"]}}}}
    job, _ = repo.create_job(owner["id"], {"project_id": project["id"]}, "new", admitted={"snapshot": snapshot})
    return repo, owner, job, asset


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
def test_terminal_images_compact_only_after_cleanup_and_restore_for_attempts(image_job, state):
    repo, user, job, asset = image_job
    jid, owner = job["id"], user["id"]
    original = job["snapshot"]["input_files"][0]
    with Image.open(io.BytesIO(base64.b64decode(original["content_b64"]))) as portrait:
        assert portrait.size == (16, 32)
    repo.transition_job(jid, owner, "cleanup_pending", "wait for cleanup", {}, 1)
    assert repo.get("jobs", jid, owner)["snapshot"] == job["snapshot"]
    repo.transition_job(jid, owner, state, "done", {}, 2)
    snapshot = repo.get("jobs", jid, owner)["snapshot"]
    compact_input_files(snapshot)
    assert snapshot == repo.get("jobs", jid, owner)["snapshot"]
    item, = snapshot["input_files"]
    assert item["compacted"] is True and "content_b64" not in item
    assert item["asset_id"] == asset["id"] and item["asset_sha256"] == asset["sha256"]
    assert item["filename"] == "input_photo.jpg" and item["bytes"] > 0
    if state == "completed":
        return
    req = SimpleNamespace(headers={"Idempotency-Key": "retry"}, state=SimpleNamespace(request_id="r"))
    response = main_module.retry_attempt(jid, req, body=None, user=user, st=repo.store)
    assert response.status_code == 202
    restored = repo.get("jobs", jid, owner)
    assert restored["state"] == "queued" and restored["snapshot"] == job["snapshot"]
    repo.transition_job(jid, owner, "failed", "done", {}, 3)
    assert repo.get("jobs", jid, owner)["snapshot"] == snapshot


@pytest.mark.parametrize("missing", ["row", "file", "foreign", "other_project", "changed", "mime", "oversize"])
def test_compacted_retry_refuses_missing_or_invalid_asset_without_requeue(image_job, monkeypatch, missing):
    repo, user, job, asset = image_job
    jid, owner = job["id"], user["id"]
    store = repo.store
    if missing == "row":
        store.delete("assets", asset["id"], owner)
    elif missing == "file":
        storage.delete_asset_file(asset)
    elif missing == "foreign":
        foreign = store.create("assets", "other", asset, project_id=job["project_id"])
        job["snapshot"]["input_files"][0]["asset_id"] = foreign["id"]
    elif missing == "other_project":
        store.update("assets", asset["id"], {"project_id": "other"}, owner)
    elif missing == "mime":
        store.update("assets", asset["id"], {"mime": "image/gif"}, owner)
    elif missing == "oversize":
        monkeypatch.setattr(inputs, "MAX_TOTAL_BYTES", 1)
    else:
        storage.asset_path(asset).write_bytes(b"changed")
    failed = repo.update("jobs", jid, {"state": "failed", "snapshot": job["snapshot"]}, owner)
    req = SimpleNamespace(headers={"Idempotency-Key": "retry"}, state=SimpleNamespace(request_id="r"))
    with pytest.raises(APIError) as exc:
        main_module.retry_attempt(jid, req, body=None, user=user, st=store)
    assert 400 <= exc.value.status < 500
    assert exc.value.code == {
        "other_project": "ASSET_PROJECT_MISMATCH", "changed": "INPUT_ASSET_CHANGED",
        "mime": "VALIDATION_ERROR", "oversize": "VALIDATION_ERROR",
    }.get(missing, "INPUT_ASSET_MISSING")
    assert repo.get("jobs", jid, owner) == failed


def test_inline_legacy_attempt_does_not_need_an_asset():
    repo = Repository(Store("sqlite://"))
    snapshot = {"input_files": [{"filename": "input_photo.jpg", "content_b64": "aW1hZ2U="}]}
    job, _ = repo.create_job("owner", {}, "legacy", admitted={"snapshot": snapshot})
    repo.transition_job(job["id"], "owner", "failed", "failure", {}, 1)
    assert repo.retry_attempt(job["id"], "owner", "retry")["snapshot"] == snapshot


@pytest.mark.parametrize("entry", ["route", "repository", "allocation", "spec_fallback"])
def test_retry_encodes_reference_images_before_admission_and_write_transaction(image_job, monkeypatch, entry):
    repo, user, job, _ = image_job
    jid, owner = job["id"], user["id"]
    repo.transition_job(jid, owner, "failed", "done", {}, 1)
    admission_lock = repo.store.admission_lock
    begin = repo.store.Session.begin
    held = set()
    calls = []

    @contextmanager
    def track_lock(lock, name):
        with lock() as value:
            held.add(name)
            try:
                yield value
            finally:
                held.remove(name)

    def track_encode(name, encode):
        def checked(*args):
            assert not held
            calls.append(name)
            return encode(*args)
        return checked

    monkeypatch.setattr(repo.store, "admission_lock", lambda: track_lock(admission_lock, "admission"))
    monkeypatch.setattr(repo.store.Session, "begin", lambda: track_lock(begin, "write"))
    monkeypatch.setattr(repository, "restore_input_files", track_encode("restore", repository.restore_input_files))
    monkeypatch.setattr(inputs, "_encode_image", track_encode("encode", inputs._encode_image))
    if entry == "route":
        req = SimpleNamespace(headers={"Idempotency-Key": "retry"}, state=SimpleNamespace(request_id="r"))
        assert main_module.retry_attempt(jid, req, body=None, user=user, st=repo.store).status_code == 202
    elif entry == "repository":
        repo.retry_attempt(jid, owner, "retry")
    elif entry == "allocation":
        repo.requeue_allocation_retry(jid, owner, retry_count=1, retry_at=5, queue_gpu="T4", message="retry")
    else:
        repo.requeue_spec_fallback(jid, owner, [], {"accelerator": "T4"}, "fallback")
    assert calls == ["restore", "encode"]
    assert repo.get("jobs", jid, owner)["snapshot"] == job["snapshot"]


@pytest.mark.parametrize(("change", "code"), [
    ("asset_deleted", "INPUT_ASSET_MISSING"),
    ("asset_moved", "ASSET_PROJECT_MISMATCH"),
    ("asset_replaced", "INPUT_ASSET_CHANGED"),
    ("lease_added", "ATTEMPT_RETRY_REJECTED"),
    ("job_changed", "ATTEMPT_RETRY_REJECTED"),
    ("same_key_submitted", None),
])
def test_retry_rechecks_current_job_lease_and_asset_after_encoding(image_job, monkeypatch, change, code):
    repo, user, job, asset = image_job
    jid, owner = job["id"], user["id"]
    failed = repo.transition_job(jid, owner, "failed", "done", {}, 1)
    admission_lock = repo.store.admission_lock

    @contextmanager
    def change_before_lock():
        if change == "asset_deleted":
            repo.store.delete("assets", asset["id"], owner)
        elif change == "asset_moved":
            repo.store.update("assets", asset["id"], {"project_id": "elsewhere"}, owner)
        elif change == "asset_replaced":
            repo.store.update("assets", asset["id"], {"sha256": "f" * 64}, owner)
        elif change == "lease_added":
            repo.create("leases", owner, {"owner_job_id": jid, "state": "cleanup_pending"})
        elif change == "job_changed":
            repo.update("jobs", jid, {"snapshot": {**failed["snapshot"], "input_files": []}}, owner)
        else:
            repo.retry_attempt(jid, owner, "retry")
        with admission_lock() as acquired:
            yield acquired

    monkeypatch.setattr(repo.store, "admission_lock", change_before_lock)
    req = SimpleNamespace(headers={"Idempotency-Key": "retry"}, state=SimpleNamespace(request_id="r"))
    if code is None:
        assert main_module.retry_attempt(jid, req, body=None, user=user, st=repo.store).status_code == 202
        fresh = repo.get("jobs", jid, owner)
        assert fresh["attempt_retry_keys"] == ["retry"]
        assert len(fresh["attempt_history"]) == 1
    else:
        with pytest.raises(APIError) as exc:
            main_module.retry_attempt(jid, req, body=None, user=user, st=repo.store)
        assert exc.value.code == code
        fresh = repo.get("jobs", jid, owner)
        assert fresh["state"] == "failed" and not fresh.get("attempt_retry_keys")
