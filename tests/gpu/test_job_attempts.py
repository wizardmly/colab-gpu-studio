import json
from types import SimpleNamespace

import pytest
from app import main as main_module
from app.admission import merge_retry_policy, validate_retry_compute
from app.common import APIError
from app.db import Store
from app.gpu.accounts import AccountService
from app.gpu.compute import MockColabProvider, MockGPUExecutor
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from app.presenters import public_job
from app.security import encrypt_secret
from app.users import UserService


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
