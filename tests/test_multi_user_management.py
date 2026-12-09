"""End-to-end tests for multi-user authentication, super-admin governance,
strict cross-user isolation, shared model/workflow catalog, and pooled compute allocation.
"""

from __future__ import annotations

import io
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from app import account_routes, history_routes, instance_routes, main, storage, user_routes
from app.admission import admit_job
from app.common import APIError, current_user
from app.config import settings
from app.db import Store
from app.gpu import ccu
from app.gpu.accounts import AccountService
from app.gpu.colab import GoogleColabProvider
from app.gpu.compute import GpuConfig
from app.gpu.drive import DriveStorage
from app.gpu.instances import BudgetError, InstanceConflict, InstanceService
from app.gpu.legacy_migration import upgrade_legacy_identity
from app.gpu.mcp import MCPGPUExecutor
from app.gpu.registry import Registry
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from app.gpu.workbench import WorkbenchService
from app.job_schemas import JobInput
from app.security import encrypt_secret, sign_session
from app.users import SUPER_ADMIN_ID, UserService, credential_owner_for_account
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from PIL import Image


def _png_bytes(color=(20, 40, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_request(store: Store, *, token: str = "", cookie: str = "", method: str = "GET", headers: dict | None = None):
    repo = Repository(store)
    inst_service = InstanceService(repo, config=GpuConfig.from_env())

    def admit_wb(owner, body, key, *, instance=None):
        parsed = JobInput.model_validate(body)
        return admit_job(store, {"id": owner}, parsed.model_dump(), key)

    wb_service = WorkbenchService(repo=repo, registry=Registry(repo), admit_job=admit_wb)
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    cookies = {"studio_session": cookie} if cookie else {}
    return SimpleNamespace(
        method=method,
        headers=hdrs,
        cookies=cookies,
        client=SimpleNamespace(host="127.0.0.1"),
        url=SimpleNamespace(scheme="http", netloc="localhost:8788", path="/api/gpu/test"),
        state=SimpleNamespace(request_id="req-multi-user"),
        app=SimpleNamespace(
            state=SimpleNamespace(
                store=store,
                repo=repo,
                instance_service=inst_service,
                workbench_service=wb_service,
            )
        ),
    )


def _body(resp) -> dict:
    return json.loads(resp.body)


def _setup_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "session_secret", "multi-user-test-session-secret-key")
    monkeypatch.setattr(settings, "studio_password", "AdminSecret!123")
    monkeypatch.setattr(settings, "studio_admin_username", "superadmin")
    monkeypatch.setattr(settings, "site_url", "http://localhost:8788")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(main, "_login_limits", {})
    store = Store(f"sqlite:///{tmp_path / 'multi_user.db'}")
    UserService(store).ensure_super_admin()
    return store


def _connect_pool_account(repo: Repository, alias: str, *, allow_allocation: bool = True, daily_budget: float = 20.0, drive_connected: bool = True, drive_account_id: str | None = None) -> dict:
    svc = AccountService(repo, SUPER_ADMIN_ID)
    acct = svc.create(
        {
            "alias": alias,
            "enabled": True,
            "allow_allocation": allow_allocation,
            "budget": {"daily": daily_budget, "monthly": daily_budget * 10},
            **({"drive_account_id": drive_account_id} if drive_account_id else {}),
        },
        idempotency_key=f"create-{alias}",
    )
    aid = acct["account_id"]
    repo.create(
        "credentials",
        SUPER_ADMIN_ID,
        {
            "provider": "google",
            "purpose": "colab",
            "account_id": aid,
            "encrypted_access_token": encrypt_secret(f"colab-access-{alias}"),
            "encrypted_refresh_token": encrypt_secret(f"colab-refresh-{alias}"),
            "expires_at": time.time() + 3600,
        },
    )
    if drive_connected:
        repo.create(
            "credentials",
            SUPER_ADMIN_ID,
            {
                "provider": "google",
                "purpose": "drive",
                "account_id": aid,
                "encrypted_access_token": encrypt_secret(f"drive-access-{alias}"),
                "encrypted_refresh_token": encrypt_secret(f"drive-refresh-{alias}"),
                "expires_at": time.time() + 3600,
            },
        )
    return acct


def _publish_shared_real_workflow(repo: Repository) -> tuple[dict, dict]:
    reg = Registry(repo)
    reg.bootstrap(SUPER_ADMIN_ID)
    model = repo.create(
        "models",
        SUPER_ADMIN_ID,
        {
            "model_id": "shared-flux",
            "display_name": "Shared Flux",
            "revision": "a" * 40,
            "source": "https://huggingface.co/example/shared-flux",
            "license": "apache-2.0",
            "enabled": True,
            "is_mock": False,
            "review_approved": True,
            "license_accepted": True,
            "license_review_approved": True,
        },
    )
    manifest = {
        "title": "Shared Flux T2I",
        "version": "1.0.0",
        "model_id": "shared-flux",
        "workflow_key": "shared-flux-t2i",
        "modality": "image",
        "max_runtime_minutes": 10,
        "compute_spec": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"},
        "weight_files": [
            {
                "repo_id": "example/shared-flux",
                "filename": "model.safetensors",
                "revision": "a" * 40,
                "sha256": "c" * 64,
                "target": "checkpoints/model.safetensors",
                "size": 1024,
            }
        ],
        "dependencies": {
            "comfyui_commit": "b" * 40,
            "weight_files": [
                {
                    "repo_id": "example/shared-flux",
                    "filename": "model.safetensors",
                    "revision": "a" * 40,
                    "sha256": "c" * 64,
                    "target": "checkpoints/model.safetensors",
                    "size": 1024,
                }
            ],
        },
        "parameters": {
            "prompt": {"type": "string", "default": "a cat", "binding": {"node": "1", "input": "text"}},
        },
    }
    graph = {
        "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "a cat"}},
        "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}},
    }
    object_info = {
        "CLIPTextEncode": {"input": {"required": {"text": ["STRING"]}}, "output": ["IMAGE"]},
        "SaveImage": {"input": {"required": {"images": ["IMAGE"]}}, "output": []},
    }
    wf = reg.import_workflow(
        SUPER_ADMIN_ID,
        {
            "workflow_key": "shared-flux-t2i",
            "model_id": "shared-flux",
            "manifest": manifest,
            "api_graph": graph,
            "object_info": object_info,
        },
    )
    wf = reg.validate(SUPER_ADMIN_ID, wf["id"])
    wf = repo.update(
        "workflows",
        wf["id"],
        {
            "state": "published",
            "active": True,
            "review_approved": True,
            "smoke_test_passed": True,
            "smoke_test_kind": "real",
        },
        SUPER_ADMIN_ID,
    )
    # Also create an unpublished draft workflow to test non-admin draft invisibility.
    draft = reg.import_workflow(
        SUPER_ADMIN_ID,
        {
            "workflow_key": "admin-secret-draft",
            "model_id": "shared-flux",
            "manifest": {**manifest, "workflow_key": "admin-secret-draft", "version": "0.1.0"},
            "api_graph": graph,
            "object_info": object_info,
        },
    )
    return model, wf, draft


def test_independent_username_password_auth_and_session_revocation(tmp_path, monkeypatch):
    store = _setup_env(monkeypatch, tmp_path)
    try:
        # 1. Super admin logs in with configured username + password.
        req = _make_request(store, method="POST")
        admin_login = _body(main.login(main.Login(username="superadmin", password="AdminSecret!123"), req, st=store))
        assert admin_login["access_token"]
        assert admin_login["user"]["id"] == SUPER_ADMIN_ID
        assert admin_login["user"]["is_super_admin"] is True
        assert "password_hash" not in json.dumps(admin_login)

        # Legacy password-only login still authenticates super admin.
        legacy_login = _body(main.login(main.Login(password="AdminSecret!123"), req, st=store))
        assert legacy_login["user"]["id"] == SUPER_ADMIN_ID

        admin_user = current_user(_make_request(store, token=admin_login["access_token"]))
        assert admin_user["role"] == "admin"

        # 2. Super admin creates Alice & Bob with independent usernames + passwords.
        alice_resp = user_routes.create_user(
            {"username": "alice", "display_name": "Alice", "password": "AlicePass!123"},
            _make_request(store, token=admin_login["access_token"], method="POST"),
            user=admin_user,
            st=store,
        )
        assert alice_resp.status_code == 201
        alice_data = _body(alice_resp)["data"]
        assert alice_data["username"] == "alice"
        assert alice_data["role"] == "user"
        assert alice_data["is_super_admin"] is False
        assert "password_hash" not in json.dumps(alice_data)

        # Duplicate username (case-insensitive) is rejected with 409.
        with pytest.raises(APIError) as dup_exc:
            user_routes.create_user(
                {"username": "ALICE", "password": "OtherPass!123"},
                _make_request(store, token=admin_login["access_token"], method="POST"),
                user=admin_user,
                st=store,
            )
        assert dup_exc.value.status == 409

        # Wrong password rejected with 401.
        with pytest.raises(APIError) as bad_pw:
            main.login(main.Login(username="alice", password="WrongPassword"), req, st=store)
        assert bad_pw.value.status == 401

        # Alice logs in with her own credentials.
        alice_login = _body(main.login(main.Login(username="alice", password="AlicePass!123"), req, st=store))
        alice_token = alice_login["access_token"]
        alice_me = current_user(_make_request(store, token=alice_token))
        assert alice_me["id"] == alice_data["id"]
        assert alice_me["role"] == "user"

        # 3. Alice changes her own password -> old token is immediately revoked, new token works.
        changed = _body(
            user_routes.change_password(
                user_routes.ChangePasswordInput(current_password="AlicePass!123", new_password="AliceNewPass!456"),
                _make_request(store, token=alice_token, method="POST"),
                user=alice_me,
                st=store,
            )
        )["data"]
        new_token = changed["access_token"]
        with pytest.raises(APIError) as revoked_exc:
            current_user(_make_request(store, token=alice_token))
        assert revoked_exc.value.status == 401
        assert revoked_exc.value.code == "SESSION_REVOKED"
        assert current_user(_make_request(store, token=new_token))["id"] == alice_data["id"]

        # 4. Super admin disables Alice -> active token immediately rejected with 403 and login fails.
        user_routes.update_user(
            alice_data["id"],
            {"enabled": False},
            _make_request(store, token=admin_login["access_token"], method="PATCH"),
            user=admin_user,
            st=store,
        )
        with pytest.raises(APIError) as disabled_exc:
            current_user(_make_request(store, token=new_token))
        assert disabled_exc.value.status == 403
        with pytest.raises(APIError) as disabled_login:
            main.login(main.Login(username="alice", password="AliceNewPass!456"), req, st=store)
        assert disabled_login.value.status == 403

        # 5. Super admin re-enables and resets password -> old token stays revoked, new password logs in.
        user_routes.update_user(alice_data["id"], {"enabled": True}, _make_request(store), user=admin_user, st=store)
        user_routes.reset_user_password(
            alice_data["id"],
            user_routes.ResetPasswordInput(new_password="ResetByAdmin!789"),
            _make_request(store),
            user=admin_user,
            st=store,
        )
        with pytest.raises(APIError) as after_reset_old:
            current_user(_make_request(store, token=new_token))
        assert after_reset_old.value.status == 401
        relogin = _body(main.login(main.Login(username="alice", password="ResetByAdmin!789"), req, st=store))
        assert relogin["user"]["username"] == "alice"

        # 6. Logout clears session cookie.
        logout_resp = user_routes.logout(_make_request(store, method="POST"))
        assert "studio_session" in logout_resp.headers.get("set-cookie", "")
    finally:
        store.engine.dispose()


def test_http_logout_revokes_only_its_session_and_asset_cookie_checks_owner(tmp_path, monkeypatch):
    store = _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(main.app.state, "store", store, raising=False)
    service = UserService(store)
    alice = service.create_user({"username": "alice", "password": "alice-pass"}, created_by=SUPER_ADMIN_ID)
    bob = service.create_user({"username": "bob", "password": "bob-pass"}, created_by=SUPER_ADMIN_ID)
    project_id = store.list("projects", alice["id"])[0]["id"]

    def bearer(token):
        return {"Authorization": f"Bearer {token}"}

    with TestClient(main.app) as client:
        def login(username, password):
            result = client.post("/api/auth/login", json={"username": username, "password": password})
            assert result.status_code == 200, result.text
            return result.json()["access_token"]

        alice_token = login("alice", "alice-pass")
        alternate_token = login("alice", "alice-pass")
        assert alternate_token != alice_token
        uploaded = client.post(
            "/api/assets", data={"project_id": project_id},
            files={"file": ("private.png", _png_bytes(), "image/png")}, headers=bearer(alice_token),
        )
        assert uploaded.status_code == 201
        asset = uploaded.json()["data"]
        thumbnail_url = f"/api/assets/{asset['id']}/thumbnail"
        thumbnail = client.get(thumbnail_url)
        assert thumbnail.status_code == 200
        assert thumbnail.headers["cache-control"] == "private, no-cache"

        bob_token = login("bob", "bob-pass")
        assert client.get(thumbnail_url, headers={"If-None-Match": thumbnail.headers["etag"]}).status_code == 404
        assert client.get(f"/api/assets/{asset['id']}/download").status_code == 404
        assert client.get("/api/gpu/auth/google/config", headers=bearer(bob_token)).status_code == 403
        for tool in ("model.register_draft", "workflow.import_draft", "workflow.validate"):
            assert client.post("/api/gpu/agent/invoke", json={"tool": tool}, headers=bearer(bob_token)).status_code == 403

        assert client.post("/api/auth/logout", headers=bearer(alice_token)).status_code == 200
        assert client.get("/api/me").json()["id"] == bob["id"]
        assert client.get("/api/me", headers=bearer(alice_token)).status_code == 401
        assert client.get("/api/me", headers=bearer(alternate_token)).status_code == 200

        legacy_admin = sign_session({"uid": SUPER_ADMIN_ID, "role": "admin", "exp": time.time() + 60})
        assert client.get("/api/me", headers=bearer(legacy_admin)).status_code == 200
        changed = client.post(
            "/api/auth/change-password", headers=bearer(legacy_admin),
            json={"current_password": "AdminSecret!123", "new_password": "updated-admin-pass"},
        )
        assert changed.status_code == 200
        assert client.get("/api/me", headers=bearer(legacy_admin)).status_code == 401
        assert client.get("/api/me").json()["id"] == bob["id"]
    store.engine.dispose()


def test_pool_grant_revocation_rechecks_attempt_and_keeps_cleanup_identity(tmp_path, monkeypatch):
    store = _setup_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GPU_REAL_ENABLED", "1")
    repo = Repository(store)
    service = UserService(store)
    account_id = _connect_pool_account(repo, "retry-pool")["account_id"]
    member = service.create_user({
        "username": "runner", "password": "runner-pass",
        "compute_policy": {"allowed_account_ids": [account_id]},
    }, created_by=SUPER_ADMIN_ID, repo=repo)
    owner = member["id"]
    job = repo.create("jobs", owner, {
        "provider": "colab", "state": "failed", "requested_account_id": account_id,
        "execution_policy": {"provider": "colab", "account_id": account_id},
    })
    lease = repo.create("leases", owner, {"provider": "colab", "account_id": account_id, "state": "active"})
    request = _make_request(store, method="POST", headers={"Idempotency-Key": "new-attempt"})
    service.update_user(owner, {"compute_policy": {"allowed_account_ids": []}}, repo=repo)
    with pytest.raises(APIError) as revoked:
        main.retry_attempt(job["id"], request, user=member, st=store)
    assert revoked.value.code == "ACCOUNT_NOT_FOUND"
    assert repo.get("jobs", job["id"], owner)["state"] == "failed"
    assert credential_owner_for_account(repo, owner, account_id) == owner
    assert credential_owner_for_account(repo, owner, account_id, lease_id=lease["id"]) == SUPER_ADMIN_ID
    assert credential_owner_for_account(repo, "foreign", account_id, lease_id=lease["id"]) == "foreign"

    service.update_user(owner, {"compute_policy": {"allow_real_gpu": False}}, repo=repo)
    with pytest.raises(APIError) as forbidden:
        main.retry_attempt(job["id"], request, user=member, st=store)
    assert forbidden.value.code == "REAL_GPU_FORBIDDEN"
    store.engine.dispose()


def test_owner_allocations_count_member_reservations_for_account_and_global_budgets(tmp_path, monkeypatch):
    store = _setup_env(monkeypatch, tmp_path)
    repo = Repository(store)
    account_a = _connect_pool_account(repo, "shared-a", daily_budget=6)["account_id"]
    account_b = _connect_pool_account(repo, "shared-b", daily_budget=30)["account_id"]
    member = UserService(store).create_user({
        "username": "runner", "password": "runner-pass",
        "compute_policy": {"allowed_account_ids": [account_a]},
    }, created_by=SUPER_ADMIN_ID, repo=repo)
    instances = InstanceService(repo, config=GpuConfig(unit_rate=1, daily_units=8, monthly_units=100, max_job_units=8))

    def job(job_id, owner, account, units):
        return {"id": job_id, "owner_id": owner, "account_id": account, "provider": "colab", "budget_units": units}

    instances.allocate(job("member-job", member["id"], account_a, 5))
    with pytest.raises(BudgetError, match="account budget exceeded"):
        instances.allocate(job("owner-job-a", SUPER_ADMIN_ID, account_a, 2))
    with pytest.raises(BudgetError, match="global budget exceeded"):
        instances.allocate(job("owner-job-b", SUPER_ADMIN_ID, account_b, 4))
    store.engine.dispose()


def test_super_admin_exclusive_permissions_and_self_protection(tmp_path, monkeypatch):
    store = _setup_env(monkeypatch, tmp_path)
    try:
        repo = Repository(store)
        svc = UserService(store)
        admin_user = current_user(
            _make_request(store, token=user_routes.issue_session_token(svc.get(SUPER_ADMIN_ID)))
        )
        alice_row = svc.create_user({"username": "alice", "password": "AlicePass!123"}, created_by=SUPER_ADMIN_ID, repo=repo)
        alice_user = current_user(_make_request(store, token=user_routes.issue_session_token(alice_row)))

        # Regular user cannot access admin user management or compute overview.
        for fn, args in [
            (user_routes.list_users, (_make_request(store),)),
            (user_routes.create_user, ({"username": "bob", "password": "BobPass!123"}, _make_request(store))),
            (user_routes.update_user, (alice_row["id"], {"display_name": "Hacked"}, _make_request(store))),
            (user_routes.delete_user, (alice_row["id"], _make_request(store))),
            (user_routes.compute_overview, (_make_request(store),)),
        ]:
            with pytest.raises(APIError) as exc:
                fn(*args, user=alice_user, st=store)
            assert exc.value.status == 403

        # Regular user cannot create, mutate, authorize, disconnect, or inspect runtimes of Google accounts.
        acct = _connect_pool_account(repo, "Pool-A")
        for resp in [
            account_routes.create_account(
                {"alias": "Sneaky"},
                _make_request(store, method="POST", headers={"Idempotency-Key": "k1"}),
                user=alice_user,
            ),
            account_routes.update_account(
                acct["account_id"],
                {"alias": "Renamed"},
                _make_request(store, method="PATCH", headers={"Idempotency-Key": "k2"}),
                user=alice_user,
            ),
            account_routes.start_account_auth(
                acct["account_id"],
                "colab",
                {"purpose": "colab"},
                _make_request(store, method="POST", headers={"Idempotency-Key": "k3"}),
                user=alice_user,
            ),
            account_routes.disconnect_account(
                acct["account_id"],
                {},
                _make_request(store, method="POST", headers={"Idempotency-Key": "k4"}),
                user=alice_user,
            ),
            account_routes.account_runtimes(acct["account_id"], _make_request(store), user=alice_user),
        ]:
            assert resp.status_code == 403

        # Regular user cannot invoke legacy Google OAuth start/disconnect or billing subscription.
        with pytest.raises(APIError) as g_start:
            main.google_start({"purpose": "colab"}, _make_request(store), user=alice_user, st=store)
        assert g_start.value.status == 403
        with pytest.raises(APIError) as g_disc:
            main.google_disconnect({"purpose": "colab"}, _make_request(store), user=alice_user, st=store)
        assert g_disc.value.status == 403
        with pytest.raises(APIError) as sub_exc:
            main.subscription(_make_request(store), account_id=acct["account_id"], user=alice_user, st=store)
        assert sub_exc.value.status == 403

        # Regular user cannot register models or validate/import/publish workflows.
        with pytest.raises(APIError) as reg_exc:
            main.register_model({"model_id": "bad"}, _make_request(store), user=alice_user, st=store)
        assert reg_exc.value.status == 403
        with pytest.raises(APIError) as val_exc:
            main.validate_workflow("any-id", _make_request(store), user=alice_user, st=store)
        assert val_exc.value.status == 403

        # Super admin cannot disable or delete themselves.
        with pytest.raises(APIError) as dis_self:
            user_routes.update_user(SUPER_ADMIN_ID, {"enabled": False}, _make_request(store), user=admin_user, st=store)
        assert dis_self.value.status == 409
        with pytest.raises(APIError) as del_self:
            user_routes.delete_user(SUPER_ADMIN_ID, _make_request(store), user=admin_user, st=store)
        assert del_self.value.status == 409
    finally:
        store.engine.dispose()


def test_strict_cross_user_isolation_and_mutual_exclusion(tmp_path, monkeypatch):
    store = _setup_env(monkeypatch, tmp_path)
    try:
        repo = Repository(store)
        svc = UserService(store)
        admin_user = current_user(_make_request(store, token=user_routes.issue_session_token(svc.get(SUPER_ADMIN_ID))))
        alice_row = svc.create_user({"username": "alice", "password": "AlicePass!123"}, created_by=SUPER_ADMIN_ID, repo=repo)
        bob_row = svc.create_user({"username": "bob", "password": "BobPass!123"}, created_by=SUPER_ADMIN_ID, repo=repo)
        alice = current_user(_make_request(store, token=user_routes.issue_session_token(alice_row)))
        bob = current_user(_make_request(store, token=user_routes.issue_session_token(bob_row)))

        # Each user has their own isolated project; cannot see or mutate each other's projects.
        alice_projects = _body(main.projects(_make_request(store), user=alice, st=store))["data"]
        bob_projects = _body(main.projects(_make_request(store), user=bob, st=store))["data"]
        assert len(alice_projects) == 1 and len(bob_projects) == 1
        alice_proj_id = alice_projects[0]["id"]
        bob_proj_id = bob_projects[0]["id"]
        assert alice_proj_id != bob_proj_id

        with pytest.raises(APIError) as patch_proj:
            main.update_project(alice_proj_id, {"title": "Stolen"}, _make_request(store), user=bob, st=store)
        assert patch_proj.value.status == 404

        # Alice saves an asset and runs a mock job; Bob cannot see/download/rename/delete/inspect any of them.
        alice_asset = storage.save_asset(store, alice["id"], alice_proj_id, _png_bytes((255, 0, 0)), "alice-secret.png")
        with pytest.raises(APIError) as ref_exc:
            main.reference_assets(_make_request(store), project_id=alice_proj_id, user=bob, st=store)
        assert ref_exc.value.status == 404
        with pytest.raises(APIError) as dl_exc:
            main.download_asset(alice_asset["id"], _make_request(store), user=bob, st=store)
        assert dl_exc.value.status == 404
        with pytest.raises(APIError) as del_exc:
            main.delete_asset(alice_asset["id"], _make_request(store), user=bob, st=store)
        assert del_exc.value.status == 404

        # Alice submits a mock job using the shared demo-mock workflow; Bob submits his own mock job.
        alice_job = admit_job(
            store,
            alice,
            JobInput(
                project_id=alice_proj_id,
                model_id="demo-mock",
                workflow_key="demo-mock",
                workflow_version=1,
                params={"prompt": "alice private prompt"},
                asset_ids=[alice_asset["id"]],
                execution_policy={"provider": "mock", "lifecycle": "retain", "retain_idle_minutes": 10},
            ).model_dump(),
            "alice-mock-job-1",
        )
        # Bob cannot submit a job into Alice's project or referencing Alice's asset.
        with pytest.raises(APIError) as cross_proj:
            admit_job(
                store,
                bob,
                JobInput(
                    project_id=alice_proj_id,
                    model_id="demo-mock",
                    workflow_key="demo-mock",
                    workflow_version=1,
                    params={"prompt": "intruder"},
                    execution_policy={"provider": "mock"},
                ).model_dump(),
                "bob-cross-proj",
            )
        assert cross_proj.value.status == 404

        with pytest.raises(APIError) as cross_asset:
            admit_job(
                store,
                bob,
                JobInput(
                    project_id=bob_proj_id,
                    model_id="demo-mock",
                    workflow_key="demo-mock",
                    workflow_version=1,
                    params={"prompt": "intruder"},
                    asset_ids=[alice_asset["id"]],
                    execution_policy={"provider": "mock"},
                ).model_dump(),
                "bob-cross-asset",
            )
        assert cross_asset.value.status == 404

        # Advance Alice's job to completion (retained_idle instance).
        scheduler = Scheduler(store)
        for _ in range(12):
            scheduler.tick()
            cur = repo.get("jobs", alice_job["id"], alice["id"])
            if cur["state"] == "completed":
                break
        alice_done = repo.get("jobs", alice_job["id"], alice["id"])
        assert alice_done["state"] == "completed"
        alice_inst_id = alice_done["instance_id"]
        assert alice_inst_id

        # Bob and even Super Admin's personal workspace endpoints do NOT see Alice's jobs, gallery, or instances.
        assert _body(main.jobs(_make_request(store), user=bob, st=store))["data"] == []
        assert _body(main.jobs(_make_request(store), user=admin_user, st=store))["data"] == []
        assert _body(main.gallery(_make_request(store), user=bob, st=store))["data"] == []
        assert _body(main.gallery(_make_request(store), user=admin_user, st=store))["data"] == []
        assert _body(instance_routes.instances(_make_request(store), user=bob))["data"] == []
        assert _body(instance_routes.instances(_make_request(store), user=admin_user))["data"] == []

        with pytest.raises(APIError) as get_job_exc:
            main.get_job(alice_job["id"], _make_request(store), user=bob, st=store)
        assert get_job_exc.value.status == 404
        with pytest.raises(APIError) as inst_detail_exc:
            instance_routes.instance_detail(alice_inst_id, _make_request(store), user=bob)
        assert inst_detail_exc.value.status == 404
        with pytest.raises(APIError) as hist_exc:
            history_routes.instance_history(alice_inst_id, _make_request(store), user=bob, st=store)
        assert hist_exc.value.status == 404

        # Alice creates a preset; Bob cannot see or use it.
        wfs = _body(main.workflows(_make_request(store), user=alice, st=store))["data"]
        demo_wf = next(w for w in wfs if w["workflow_key"] == "demo-mock")
        alice_preset = _body(
            main.save_preset(
                {"name": "Alice Preset", "workflow_version_id": demo_wf["id"], "overrides": {"prompt": "secret"}},
                _make_request(store),
                user=alice,
                st=store,
            )
        )["data"]
        assert _body(main.presets(_make_request(store), user=bob, st=store))["data"] == []
        with pytest.raises(APIError) as cross_preset:
            admit_job(
                store,
                bob,
                JobInput(
                    project_id=bob_proj_id,
                    model_id="demo-mock",
                    workflow_key="demo-mock",
                    workflow_version=1,
                    preset_id=alice_preset["id"],
                    params={},
                    execution_policy={"provider": "mock"},
                ).model_dump(),
                "bob-cross-preset",
            )
        assert cross_preset.value.status == 404

        # Admin overview only returns aggregate counts, never Alice's private prompt or filename.
        overview = _body(user_routes.compute_overview(_make_request(store), user=admin_user, st=store))["data"]
        users_list = _body(user_routes.list_users(_make_request(store), user=admin_user, st=store))["data"]
        serialized = json.dumps({"overview": overview, "users": users_list}, ensure_ascii=False)
        assert "alice private prompt" not in serialized
        assert "alice-secret.png" not in serialized
    finally:
        store.engine.dispose()


def test_shared_models_workflows_pool_compute_quotas_and_drive_cache_sharing(tmp_path, monkeypatch):
    store = _setup_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GPU_REAL_ENABLED", "1")
    monkeypatch.setenv("GPU_UNIT_RATE", "1.0")
    monkeypatch.setenv("GPU_DAILY_UNITS", "50")
    monkeypatch.setenv("GPU_MONTHLY_UNITS", "500")
    monkeypatch.setenv("GPU_MAX_JOB_UNITS", "20")
    monkeypatch.setenv("GPU_MAX_RUNTIME_MINUTES", "30")
    try:
        repo = Repository(store)
        svc = UserService(store)
        acct1 = _connect_pool_account(repo, "Pool-GPU-1", daily_budget=25.0)
        acct2 = _connect_pool_account(repo, "Pool-GPU-2", daily_budget=25.0, drive_connected=False, drive_account_id=acct1["account_id"])
        _model, published_wf, draft_wf = _publish_shared_real_workflow(repo)

        # Create Alice (assigned ONLY acct1, daily_units=10, max_concurrent_instances=1)
        # and Bob (assigned BOTH acct1 and acct2, daily_units=20).
        alice_row = svc.create_user(
            {
                "username": "alice",
                "password": "AlicePass!123",
                "compute_policy": {
                    "allow_real_gpu": True,
                    "account_access": "assigned",
                    "allowed_account_ids": [acct1["account_id"]],
                    "daily_units": 10.0,
                    "max_job_units": 10.0,
                    "max_runtime_minutes": 10,
                    "max_concurrent_instances": 1,
                },
            },
            created_by=SUPER_ADMIN_ID,
            repo=repo,
        )
        bob_row = svc.create_user(
            {
                "username": "bob",
                "password": "BobPass!123",
                "compute_policy": {
                    "allow_real_gpu": True,
                    "account_access": "assigned",
                    "allowed_account_ids": [acct1["account_id"], acct2["account_id"]],
                    "daily_units": 20.0,
                    "max_job_units": 15.0,
                },
            },
            created_by=SUPER_ADMIN_ID,
            repo=repo,
        )
        alice = current_user(_make_request(store, token=user_routes.issue_session_token(alice_row)))
        bob = current_user(_make_request(store, token=user_routes.issue_session_token(bob_row)))
        admin_user = current_user(_make_request(store, token=user_routes.issue_session_token(svc.get(SUPER_ADMIN_ID))))

        # 1. Shared models & published workflows are visible to both Alice and Bob; drafts are hidden.
        alice_models = _body(main.models(_make_request(store), user=alice, st=store))["data"]
        assert any(m["model_id"] == "shared-flux" and m["enabled"] for m in alice_models)
        alice_wfs = _body(main.workflows(_make_request(store), user=alice, st=store))["data"]
        assert any(w["id"] == published_wf["id"] for w in alice_wfs)
        assert not any(w["id"] == draft_wf["id"] for w in alice_wfs)

        # Alice can fetch schema & preview for published shared workflow, but NOT draft.
        assert main.workflow_schema(published_wf["id"], _make_request(store), user=alice, st=store).status_code == 200
        with pytest.raises(APIError) as draft_schema:
            main.workflow_schema(draft_wf["id"], _make_request(store), user=alice, st=store)
        assert draft_schema.value.status == 404
        with pytest.raises(APIError) as draft_preview:
            instance_routes.workflow_graph_preview(
                draft_wf["workflow_key"], _make_request(store), version="0.1.0", draft=True, user=alice
            )
        assert draft_preview.value.status == 403
        pub_preview = instance_routes.workflow_graph_preview(
            published_wf["workflow_key"], _make_request(store), version="1.0.0", draft=False, user=alice
        )
        assert pub_preview.status_code == 200

        # 2. Sanitized account visibility: Alice only sees acct1 (no admin budget leaked); Bob sees acct1 + acct2.
        alice_accts = _body(account_routes.list_accounts(_make_request(store), user=alice))["data"]
        bob_accts = _body(account_routes.list_accounts(_make_request(store), user=bob))["data"]
        assert [a["account_id"] for a in alice_accts] == [acct1["account_id"]]
        assert "budget" not in alice_accts[0]
        assert {a["account_id"] for a in bob_accts} == {acct1["account_id"], acct2["account_id"]}

        # Alice cannot submit a job requesting unassigned acct2.
        alice_proj = store.list("projects", alice["id"])[0]["id"]
        bob_proj = store.list("projects", bob["id"])[0]["id"]
        with pytest.raises(APIError) as unauth_acct:
            admit_job(
                store,
                alice,
                JobInput(
                    project_id=alice_proj,
                    model_id="shared-flux",
                    workflow_key="shared-flux-t2i",
                    workflow_version="1.0.0",
                    params={"prompt": "hi"},
                    execution_policy={"provider": "colab", "account_id": acct2["account_id"], "max_runtime_minutes": 5},
                ).model_dump(),
                "alice-unauth-acct2",
            )
        assert unauth_acct.value.status == 404

        # 3. Alice and Bob independently allocate Colab instances from the shared Google account pool.
        alice_job = admit_job(
            store,
            alice,
            JobInput(
                project_id=alice_proj,
                model_id="shared-flux",
                workflow_key="shared-flux-t2i",
                workflow_version="1.0.0",
                params={"prompt": "alice skyline"},
                execution_policy={"provider": "colab", "account_id": acct1["account_id"], "max_runtime_minutes": 6},
            ).model_dump(),
            "alice-real-1",
        )
        bob_job = admit_job(
            store,
            bob,
            JobInput(
                project_id=bob_proj,
                model_id="shared-flux",
                workflow_key="shared-flux-t2i",
                workflow_version="1.0.0",
                params={"prompt": "bob mountain"},
                execution_policy={"provider": "colab", "max_runtime_minutes": 6},
            ).model_dump(),
            "bob-real-1",
        )

        inst_svc = InstanceService(repo, config=GpuConfig.from_env())
        alice_inst = inst_svc.allocate(alice_job)
        assert alice_inst["owner_id"] == alice["id"]
        assert alice_inst["account_id"] == acct1["account_id"]

        # Bob's auto-allocation sees acct1 is busy with Alice and automatically selects idle acct2!
        bob_inst = inst_svc.allocate(bob_job)
        assert bob_inst["owner_id"] == bob["id"]
        assert bob_inst["account_id"] == acct2["account_id"]
        assert bob_inst["id"] != alice_inst["id"]

        # Even if Alice's instance becomes retained_idle, Bob requesting acct1 MUST NOT reuse Alice's instance.
        inst_svc.complete(alice_job, success=True)
        repo.update("instances", alice_inst["id"], {"state": "retained_idle", "current_job_id": None}, alice["id"])
        bob_job2 = admit_job(
            store,
            bob,
            JobInput(
                project_id=bob_proj,
                model_id="shared-flux",
                workflow_key="shared-flux-t2i",
                workflow_version="1.0.0",
                params={"prompt": "bob on acct1"},
                execution_policy={"provider": "colab", "account_id": acct1["account_id"], "max_runtime_minutes": 5},
            ).model_dump(),
            "bob-real-2",
        )
        bob_inst2 = inst_svc.allocate(bob_job2)
        assert bob_inst2["owner_id"] == bob["id"]
        assert bob_inst2["account_id"] == acct1["account_id"]
        assert bob_inst2["id"] != alice_inst["id"]

        # 4. Alice's max_concurrent_instances=1 and daily_units=10 quota are strictly enforced!
        alice_job2 = admit_job(
            store,
            alice,
            JobInput(
                project_id=alice_proj,
                model_id="shared-flux",
                workflow_key="shared-flux-t2i",
                workflow_version="1.0.0",
                params={"prompt": "alice second"},
                execution_policy={"provider": "colab", "account_id": acct1["account_id"], "queue_mode": "new_instance", "max_runtime_minutes": 3},
            ).model_dump(),
            "alice-real-2",
        )
        with pytest.raises(InstanceConflict, match="并发实例上限"):
            inst_svc.allocate(alice_job2)

        # Exceeding Alice's personal daily_units=10 (6 already reserved + 5 > 10) is rejected with BudgetError!
        alice_job3 = admit_job(
            store,
            alice,
            JobInput(
                project_id=alice_proj,
                model_id="shared-flux",
                workflow_key="shared-flux-t2i",
                workflow_version="1.0.0",
                params={"prompt": "alice over budget"},
                execution_policy={"provider": "colab", "account_id": acct1["account_id"], "max_runtime_minutes": 5},
            ).model_dump(),
            "alice-real-3",
        )
        with pytest.raises(BudgetError, match="每日算力配额"):
            inst_svc.allocate(alice_job3)

        # 5. Super admin cannot disconnect acct1 while Alice/Bob have active instances on it!
        disc_resp = account_routes.disconnect_account(
            acct1["account_id"],
            {},
            _make_request(store, method="POST", headers={"Idempotency-Key": "disc-acct1"}),
            user=admin_user,
        )
        assert disc_resp.status_code == 409

        # 6. Credential resolution works transparently for Colab, MCP, and delegated Drive (acct2 -> acct1)!
        assert credential_owner_for_account(repo, alice["id"], acct1["account_id"]) == SUPER_ADMIN_ID
        assert credential_owner_for_account(repo, bob["id"], acct2["account_id"]) == SUPER_ADMIN_ID
        colab_alice = GoogleColabProvider(repo, alice["id"], account_id=acct1["account_id"])
        assert colab_alice.google.access_token("colab") == "colab-access-Pool-GPU-1"
        mcp_bob = MCPGPUExecutor(repo, bob["id"], account_id=acct2["account_id"])
        assert mcp_bob.owner_id == bob["id"]
        assert mcp_bob.google.access_token("colab") == "colab-access-Pool-GPU-2"

        # 7. DriveStorage shares model_cache under AI-Studio/owner/models while isolating user outputs/LoRAs!
        created_folders: list[tuple[str, str]] = []

        def fake_drive(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json={"files": []})
            payload = json.loads(request.content.decode())
            name = payload["name"]
            parent = (payload.get("parents") or ["root"])[0]
            created_folders.append((parent, name))
            return httpx.Response(200, json={"id": f"dir:{parent}/{name}", "name": name, "mimeType": "application/vnd.google-apps.folder"})

        client = httpx.Client(transport=httpx.MockTransport(fake_drive))
        drive_alice = DriveStorage({"id": "j-a", "owner_id": alice["id"], "account_id": acct1["account_id"]}, repo, client=client)
        drive_bob = DriveStorage({"id": "j-b", "owner_id": bob["id"], "account_id": acct2["account_id"]}, repo, client=client)
        # Bob's acct2 delegates Drive to acct1 seamlessly!
        assert drive_bob.account_id == acct1["account_id"]
        assert drive_bob.credential_owner_id == SUPER_ADMIN_ID
        cache_alice = drive_alice.model_cache()
        cache_bob = drive_bob.model_cache()
        assert cache_alice["folder_id"] == cache_bob["folder_id"]
        assert cache_alice["runtime_folder_id"] == cache_bob["runtime_folder_id"]
        assert SUPER_ADMIN_ID in cache_alice["folder_id"]
        # Private LoRA folders stay strictly isolated by user ID!
        assert drive_alice.lora_folder() != drive_bob.lora_folder()
        assert alice["id"] in drive_alice.lora_folder()
        assert bob["id"] in drive_bob.lora_folder()

        # 8. CCU active count sees multi-user active jobs on shared pool accounts (no false orphan alert).
        assert ccu.active_job_count(repo, SUPER_ADMIN_ID, acct1["account_id"]) >= 2

        # 9. Non-admin usage endpoint hides admin Google CCU balances while showing user's own limits.
        alice_usage = _body(main.get_usage(_make_request(store), user=alice, st=store))["data"]
        assert alice_usage["daily_limit"] == 10.0
        assert alice_usage["max_concurrent_instances"] == 1
        assert alice_usage["ccu"]["snapshots"] == {}

        # 10. Database restart / legacy identity repair handles pool accounts referenced by multi-user rows safely!
        with store.engine.begin() as conn:
            upgrade_legacy_identity(conn)
    finally:
        store.engine.dispose()


def test_concurrent_owner_and_member_allocation_and_handoff_budget_accumulation(tmp_path, monkeypatch):
    import concurrent.futures

    from app import review_routes

    store = _setup_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GPU_REAL_ENABLED", "1")
    monkeypatch.setenv("GPU_UNIT_RATE", "1.0")
    monkeypatch.setenv("GPU_DAILY_UNITS", "10")
    monkeypatch.setenv("GPU_MONTHLY_UNITS", "100")
    monkeypatch.setenv("GPU_MAX_JOB_UNITS", "10")
    try:
        repo = Repository(store)
        svc = UserService(store)
        acct = _connect_pool_account(repo, "Contended-Pool", daily_budget=7.0)
        aid = acct["account_id"]
        alice_row = svc.create_user(
            {
                "username": "alice",
                "password": "AlicePass!123",
                "compute_policy": {
                    "allow_real_gpu": True,
                    "account_access": "assigned",
                    "allowed_account_ids": [aid],
                    "daily_units": 10.0,
                    "max_job_units": 10.0,
                },
            },
            created_by=SUPER_ADMIN_ID,
            repo=repo,
        )
        cfg = GpuConfig(real_enabled=True, unit_rate=1.0, daily_units=10.0, monthly_units=100.0, max_job_units=10.0)
        inst_svc = InstanceService(repo, config=cfg)

        # 1. Concurrent allocation race: Alice (4 units) vs Owner (4 units) on account with daily_budget=7.0.
        # Exactly one MUST succeed and the other MUST fail with BudgetError (never over-allocated).
        def _alloc(job_id: str, owner_id: str):
            return inst_svc.allocate(
                {"id": job_id, "owner_id": owner_id, "account_id": aid, "provider": "colab", "budget_units": 4.0}
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_alloc, "race-alice", alice_row["id"])
            f2 = pool.submit(_alloc, "race-owner", SUPER_ADMIN_ID)
            outcomes = []
            for fut in (f1, f2):
                try:
                    outcomes.append(("ok", fut.result()))
                except BudgetError as exc:
                    outcomes.append(("budget_error", str(exc)))
        assert sum(1 for kind, _ in outcomes if kind == "ok") == 1
        assert sum(1 for kind, _ in outcomes if kind == "budget_error") == 1

        # Clean up race instance before testing handoff accumulation.
        winner_inst = next(val for kind, val in outcomes if kind == "ok")
        inst_svc.mark_deleted(winner_inst["owner_id"], winner_inst["id"], remote_deleted=True)

        # 2. Warm handoff accumulates budget_reserved on the live instance so owner/next handoff cannot bypass daily_budget=7.0.
        acct2 = _connect_pool_account(repo, "Handoff-Pool", daily_budget=7.0)
        aid2 = acct2["account_id"]
        svc.update_user(alice_row["id"], {"compute_policy": {"allowed_account_ids": [aid, aid2]}}, repo=repo)
        alice_proj = store.list("projects", alice_row["id"])[0]["id"]
        job1 = repo.create(
            "jobs",
            alice_row["id"],
            {
                "project_id": alice_proj,
                "provider": "colab",
                "state": "cleaning_up",
                "cleanup_final_state": "completed",
                "account_id": aid2,
                "budget_units": 3.0,
                "budget_reserved": 3.0,
                "compatibility_signature": "sig-handoff",
                "execution_policy": {"provider": "colab", "account_id": aid2, "lifecycle": "save"},
            },
        )
        job2 = repo.create(
            "jobs",
            alice_row["id"],
            {
                "project_id": alice_proj,
                "provider": "colab",
                "state": "waiting_for_capacity",
                "budget_units": 3.0,
                "budget_reserved": 3.0,
                "compatibility_signature": "sig-handoff",
                "execution_policy": {"provider": "colab", "account_id": aid2, "lifecycle": "save"},
            },
        )
        inst = repo.create(
            "instances",
            alice_row["id"],
            {
                "project_id": alice_proj,
                "provider": "colab",
                "state": "busy",
                "account_id": aid2,
                "current_job_id": job1["id"],
                "budget_reserved": 3.0,
            },
        )
        lease = repo.create(
            "leases",
            alice_row["id"],
            {
                "provider": "colab",
                "state": "active",
                "owner_job_id": job1["id"],
                "instance_id": inst["id"],
                "account_id": aid2,
                "deadline_epoch": time.time() + 600,
                "handle": {"runtime_id": "rt-h", "job_id": job1["id"], "owner_job_id": job1["id"], "owner_id": alice_row["id"]},
            },
        )
        repo.update("jobs", job1["id"], {"instance_id": inst["id"], "lease_id": lease["id"]}, alice_row["id"])
        repo.update("instances", inst["id"], {"lease_id": lease["id"]}, alice_row["id"])

        assert repo.handoff_lease(
            alice_row["id"], job1["id"], job2["id"], lease["id"], time.time(), budget_config=cfg
        ) is True
        updated_inst = repo.get("instances", inst["id"], alice_row["id"])
        # Accumulated 3.0 + 3.0 = 6.0 (NOT overwritten back to 3.0!)
        assert updated_inst["budget_reserved"] == pytest.approx(6.0)
        # Owner requesting 2.0 on the same account (6.0 + 2.0 = 8.0 > 7.0) MUST be rejected!
        with pytest.raises(BudgetError, match="account budget exceeded"):
            inst_svc.allocate({"id": "owner-over", "owner_id": SUPER_ADMIN_ID, "account_id": aid2, "provider": "colab", "budget_units": 2.0})

        # 3. Scheduler._reserve_budget and review_routes._budget_check count member usage in global budget.
        repo.record_usage_once(
            alice_row["id"],
            {"job_id": "alice-billed", "execution_id": "e1", "provider": "colab", "units": 8.0, "created_epoch": time.time()},
        )
        sched = Scheduler(store, config=cfg)
        ok_flag, err_code, _ = sched._reserve_budget(
            {"id": "owner-validate-global", "owner_id": SUPER_ADMIN_ID, "provider": "colab", "budget_units": 3.0},
            None,
        )
        assert ok_flag is False and err_code == "gpu_budget_exceeded"
        with pytest.raises(APIError) as smoke_exc:
            review_routes._budget_check(store, SUPER_ADMIN_ID, cfg, 3.0)
        assert smoke_exc.value.code == "GPU_BUDGET_EXCEEDED"
    finally:
        store.engine.dispose()


def test_revocation_blocks_retry_batch_and_safely_releases_existing_lease(tmp_path, monkeypatch):
    store = _setup_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GPU_REAL_ENABLED", "1")
    monkeypatch.setenv("GPU_UNIT_RATE", "1.0")
    monkeypatch.setenv("GPU_DAILY_UNITS", "50")
    monkeypatch.setenv("GPU_MONTHLY_UNITS", "500")
    monkeypatch.setenv("GPU_MAX_JOB_UNITS", "20")
    try:
        repo = Repository(store)
        svc = UserService(store)
        acct = _connect_pool_account(repo, "Revoke-Pool", daily_budget=30.0)
        aid = acct["account_id"]
        model, wf, _draft = _publish_shared_real_workflow(repo)
        alice_row = svc.create_user(
            {
                "username": "alice",
                "password": "AlicePass!123",
                "compute_policy": {"allow_real_gpu": True, "account_access": "assigned", "allowed_account_ids": [aid]},
            },
            created_by=SUPER_ADMIN_ID,
            repo=repo,
        )
        alice = current_user(_make_request(store, token=user_routes.issue_session_token(alice_row)))
        alice_proj = store.list("projects", alice["id"])[0]["id"]

        # Admit a real Colab job while authorized, then mark it failed.
        job = admit_job(
            store,
            alice,
            JobInput(
                project_id=alice_proj,
                model_id="shared-flux",
                workflow_key="shared-flux-t2i",
                workflow_version="1.0.0",
                params={"prompt": "before revoke"},
                execution_policy={"provider": "colab", "account_id": aid, "max_runtime_minutes": 5},
            ).model_dump(),
            "alice-before-revoke",
        )
        repo.update("jobs", job["id"], {"state": "failed"}, alice["id"])

        # 1. Disabling the model rejects in-place retry (/attempts).
        repo.update("models", model["id"], {"enabled": False}, SUPER_ADMIN_ID)
        with pytest.raises(APIError) as model_exc:
            main.retry_attempt(
                job["id"], _make_request(store, method="POST", headers={"Idempotency-Key": "retry-model-off"}), user=alice, st=store
            )
        assert model_exc.value.code == "MODEL_UNAVAILABLE"
        repo.update("models", model["id"], {"enabled": True}, SUPER_ADMIN_ID)

        # 2. Create a retained_idle instance + idle lease for Alice, and a sibling lease for Owner on the same pool account.
        now = time.time()
        alice_inst = repo.create(
            "instances",
            alice["id"],
            {
                "project_id": alice_proj,
                "provider": "colab",
                "state": "retained_idle",
                "account_id": aid,
                "current_job_id": None,
                "idle_deadline_at": now + 900,
                "hard_deadline_at": now + 1800,
            },
        )
        alice_lease = repo.create(
            "leases",
            alice["id"],
            {
                "provider": "colab",
                "state": "idle",
                "owner_job_id": job["id"],
                "instance_id": alice_inst["id"],
                "account_id": aid,
                "request_id": "11111111-1111-4111-8111-111111111111",
                "runtime_id": "studio-alice-rt",
                "deadline_epoch": now + 1800,
                "idle_deadline_at": now + 900,
                "last_keepalive_at": now - 5,  # recently pinged (within 120s interval!)
                "handle": {
                    "runtime_name": "runtimes/studio-alice-rt",
                    "runtime_id": "studio-alice-rt",
                    "request_id": "11111111-1111-4111-8111-111111111111",
                    "owner_job_id": job["id"],
                    "job_id": job["id"],
                    "owner_id": alice["id"],
                },
            },
        )
        repo.update("instances", alice_inst["id"], {"lease_id": alice_lease["id"]}, alice["id"])

        owner_lease = repo.create(
            "leases",
            SUPER_ADMIN_ID,
            {
                "provider": "colab",
                "state": "active",
                "owner_job_id": "owner-job-1",
                "account_id": aid,
                "request_id": "22222222-2222-4222-8222-222222222222",
                "runtime_id": "studio-owner-rt",
                "deadline_epoch": now + 1800,
            },
        )

        # Revoke Alice's account access.
        svc.update_user(alice["id"], {"compute_policy": {"allowed_account_ids": []}}, repo=repo)

        # 3. keepalive_retained_instances IMMEDIATELY stops Alice's retained_idle instance (does not wait 120s).
        deleted_runtimes: list[str] = []

        def fake_colab_transport(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "GET" and path.endswith("/studio-alice-rt"):
                if "studio-alice-rt" in deleted_runtimes:
                    return httpx.Response(404, json={})
                return httpx.Response(200, json={"name": "runtimes/studio-alice-rt"})
            if request.method == "DELETE" and path.endswith("/studio-alice-rt"):
                deleted_runtimes.append("studio-alice-rt")
                return httpx.Response(200, json={})
            raise AssertionError(f"Unexpected remote call: {request.method} {request.url}")

        mock_client = httpx.Client(transport=httpx.MockTransport(fake_colab_transport))
        cfg = GpuConfig(real_enabled=True, unit_rate=1.0, daily_units=50.0, monthly_units=500.0, max_job_units=20.0)
        sched = Scheduler(
            store,
            config=cfg,
            provider_factory=lambda j: GoogleColabProvider(
                repo, j["owner_id"], account_id=j.get("account_id"), lease_id=j.get("lease_id"), client=mock_client
            ),
        )
        sched.keepalive_retained_instances(interval_seconds=120.0)
        assert repo.get("instances", alice_inst["id"], alice["id"])["state"] == "releasing"

        # 4. Watchdog safely releases Alice's lease using owner's OAuth credentials, and NEVER touches owner's lease!
        sched.watchdog()
        assert deleted_runtimes == ["studio-alice-rt"]
        assert repo.get("leases", alice_lease["id"], alice["id"])["state"] == "deleted"
        assert repo.get("instances", alice_inst["id"], alice["id"])["state"] == "deleted"
        assert repo.get("leases", owner_lease["id"], SUPER_ADMIN_ID)["state"] == "active"

        # 5. Even with lease_id credential resolution, Alice's provider strictly refuses to touch Owner's handle!
        alice_provider = GoogleColabProvider(
            repo, alice["id"], account_id=aid, lease_id=alice_lease["id"], client=mock_client
        )
        with pytest.raises(Exception, match="归属无效"):
            alice_provider.delete(
                {
                    "runtime_name": "runtimes/studio-owner-rt",
                    "runtime_id": "studio-owner-rt",
                    "request_id": "22222222-2222-4222-8222-222222222222",
                    "owner_job_id": "owner-job-1",
                    "owner_id": SUPER_ADMIN_ID,
                }
            )
    finally:
        store.engine.dispose()


def test_shared_prep_and_cache_status_never_leak_private_inputs_loras_or_foreign_ids(tmp_path, monkeypatch):
    from app import review_routes
    from app.gpu.prep import create_prep_job

    store = _setup_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GPU_REAL_ENABLED", "1")
    monkeypatch.setenv("GPU_UNIT_RATE", "1.0")
    try:
        repo = Repository(store)
        svc = UserService(store)
        acct_drive = _connect_pool_account(repo, "Shared-Drive-Host", daily_budget=30.0, drive_connected=True)
        acct_compute = _connect_pool_account(
            repo, "Member-Compute", daily_budget=30.0, drive_connected=False, drive_account_id=acct_drive["account_id"]
        )
        _model, wf, _draft = _publish_shared_real_workflow(repo)
        bob_row = svc.create_user(
            {
                "username": "bob",
                "password": "BobPass!123",
                "compute_policy": {
                    "allow_real_gpu": True,
                    "account_access": "assigned",
                    "allowed_account_ids": [acct_compute["account_id"]],
                },
            },
            created_by=SUPER_ADMIN_ID,
            repo=repo,
        )
        bob = current_user(_make_request(store, token=user_routes.issue_session_token(bob_row)))
        owner_proj = store.create("projects", SUPER_ADMIN_ID, {"title": "Owner Private"})["id"]

        # 1. Prep job strips private input_files, lora_files, loras, resolved_params, bound_graph.
        prep = create_prep_job(
            repo,
            SUPER_ADMIN_ID,
            owner_proj,
            {
                "manifest": wf["manifest"],
                "api_graph": wf["api_graph"],
                "object_info": wf["object_info"],
                "resolved_params": {"prompt": "TOP_SECRET_OWNER_PROMPT"},
                "bound_graph": {"1": {"inputs": {"text": "TOP_SECRET_OWNER_PROMPT"}}},
                "input_files": [{"filename": "owner-face.png", "storage_key": "secret/path"}],
                "lora_files": [{"id": "drive-lora-secret", "name": "owner-private.safetensors"}],
                "loras": [{"id": "drive-lora-secret", "strength": 0.9}],
            },
            {
                "workflow_sha256": wf["sha256"],
                "model_id": wf["model_id"],
                "workflow_key": wf["workflow_key"],
                "workflow_version": wf["workflow_version"],
                "account_id": acct_drive["account_id"],
                "drive_account_id": acct_drive["account_id"],
            },
            "owner-prep-key-1",
        )
        prep_json = json.dumps(prep, ensure_ascii=False)
        assert "TOP_SECRET_OWNER_PROMPT" not in prep_json
        assert "owner-face.png" not in prep_json
        assert "owner-private.safetensors" not in prep_json
        assert "drive-lora-secret" not in prep_json

        # 2. Bob's waiting GPU job reuses Owner's in-flight shared prep WITHOUT exposing Owner's prep_job_id!
        bob_proj = store.list("projects", bob["id"])[0]["id"]
        bob_job = admit_job(
            store,
            bob,
            JobInput(
                project_id=bob_proj,
                model_id="shared-flux",
                workflow_key="shared-flux-t2i",
                workflow_version="1.0.0",
                params={"prompt": "bob prompt"},
                execution_policy={"provider": "colab", "account_id": acct_compute["account_id"], "max_runtime_minutes": 5},
            ).model_dump(),
            "bob-shared-prep-job",
        )
        sched = Scheduler(store, config=GpuConfig(real_enabled=True, unit_rate=1.0))
        assert sched._await_prep(bob_job) is True
        refreshed_bob_job = repo.get("jobs", bob_job["id"], bob["id"])
        assert refreshed_bob_job.get("prep_job_id") is None

        # 3. Bob's cache-status hides Owner's prep_job_id, unassigned drive_account_id, and drive_file_id.
        def fake_drive_get(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"files": []})

        monkeypatch.setattr(
            DriveStorage,
            "inspect_model_cache",
            lambda self, weights, comfy_commit=None: {
                "drive_account_id": acct_drive["account_id"],
                "env_cached": True,
                "env_portable": True,
                "env_archive_count": 1,
                "cached_count": 1,
                "total_count": 1,
                "cached_bytes": 1024,
                "total_bytes": 1024,
                "all_cached": True,
                "items": [{"target": "checkpoints/model.safetensors", "cached": True, "drive_file_id": "secret-drive-file-id"}],
            },
        )
        cache_resp = _body(
            review_routes.workflow_cache_status(wf["id"], _make_request(store), account_id=acct_compute["account_id"], user=bob, st=store)
        )["data"]
        assert cache_resp["latest_prep"] is None
        assert cache_resp["drive_account_id"] is None
        assert "secret-drive-file-id" not in json.dumps(cache_resp)
        assert prep["id"] not in json.dumps(cache_resp)
        assert acct_drive["account_id"] not in json.dumps(cache_resp)
    finally:
        store.engine.dispose()


def test_keepalive_respects_project_whitelist_and_survives_stop_conflict(tmp_path, monkeypatch):
    store = _setup_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GPU_REAL_ENABLED", "1")
    monkeypatch.setenv("GPU_UNIT_RATE", "1.0")
    try:
        repo = Repository(store)
        svc = UserService(store)
        alice_row = svc.create_user({"username": "alice", "password": "AlicePass!123"}, created_by=SUPER_ADMIN_ID, repo=repo)
        bob_row = svc.create_user({"username": "bob", "password": "BobPass!123"}, created_by=SUPER_ADMIN_ID, repo=repo)
        alice_proj = store.list("projects", alice_row["id"])[0]["id"]
        bob_proj = store.list("projects", bob_row["id"])[0]["id"]

        acct_svc = AccountService(repo, SUPER_ADMIN_ID)
        acct = acct_svc.create(
            {
                "alias": "Project-Scoped-Pool",
                "enabled": True,
                "allow_allocation": True,
                "projects": [alice_proj, bob_proj],
                "budget": {"daily": 30.0, "monthly": 300.0},
            },
            idempotency_key="proj-scoped-acct",
        )
        aid = acct["account_id"]
        repo.create(
            "credentials",
            SUPER_ADMIN_ID,
            {
                "provider": "google",
                "purpose": "colab",
                "account_id": aid,
                "encrypted_access_token": encrypt_secret("tok"),
                "encrypted_refresh_token": encrypt_secret("ref"),
                "expires_at": time.time() + 3600,
            },
        )
        svc.update_user(alice_row["id"], {"compute_policy": {"allow_real_gpu": True, "allowed_account_ids": [aid]}}, repo=repo)
        svc.update_user(bob_row["id"], {"compute_policy": {"allow_real_gpu": True, "allowed_account_ids": [aid]}}, repo=repo)

        now = time.time()

        def make_retained(owner_id: str, project_id: str, suffix: str):
            inst = repo.create(
                "instances",
                owner_id,
                {
                    "project_id": project_id,
                    "provider": "colab",
                    "state": "retained_idle",
                    "account_id": aid,
                    "current_job_id": None,
                    "idle_deadline_at": now + 900,
                    "hard_deadline_at": now + 1800,
                },
            )
            lease = repo.create(
                "leases",
                owner_id,
                {
                    "provider": "colab",
                    "state": "idle",
                    "owner_job_id": f"job-{suffix}",
                    "instance_id": inst["id"],
                    "account_id": aid,
                    "request_id": f"11111111-1111-4111-8111-11111111111{suffix}",
                    "runtime_id": f"studio-rt-{suffix}",
                    "deadline_epoch": now + 1800,
                    "idle_deadline_at": now + 900,
                    "last_keepalive_at": now - 300,
                    "handle": {
                        "runtime_name": f"runtimes/studio-rt-{suffix}",
                        "runtime_id": f"studio-rt-{suffix}",
                        "request_id": f"11111111-1111-4111-8111-11111111111{suffix}",
                        "owner_job_id": f"job-{suffix}",
                        "job_id": f"job-{suffix}",
                        "owner_id": owner_id,
                    },
                },
            )
            repo.update("instances", inst["id"], {"lease_id": lease["id"]}, owner_id)
            return inst, lease

        alice_inst, _ = make_retained(alice_row["id"], alice_proj, "1")
        bob_inst, _ = make_retained(bob_row["id"], bob_proj, "2")

        pinged: list[str] = []

        class StubProvider:
            def __init__(self, j):
                self.job = j

            def keep_alive(self, handle):
                pinged.append(handle["runtime_id"])
                return {"alive": True, "deleted": False}

        cfg = GpuConfig(real_enabled=True, unit_rate=1.0)
        sched = Scheduler(store, config=cfg, provider_factory=StubProvider)

        # 1. Both instances are in project whitelist -> keepalive MUST NOT stop either one!
        res = sched.keepalive_retained_instances(interval_seconds=120.0)
        assert res["kept_alive"] == 2
        assert repo.get("instances", alice_inst["id"], alice_row["id"])["state"] == "retained_idle"
        assert repo.get("instances", bob_inst["id"], bob_row["id"])["state"] == "retained_idle"
        assert set(pinged) == {"studio-rt-1", "studio-rt-2"}

        # 2. Remove alice_proj from account whitelist -> Alice's instance stops immediately while Bob stays alive.
        acct_svc.update(aid, {"projects": [bob_proj]}, idempotency_key="shrink-projects")
        pinged.clear()
        sched.keepalive_retained_instances(interval_seconds=0.0)
        assert repo.get("instances", alice_inst["id"], alice_row["id"])["state"] == "releasing"
        assert repo.get("instances", bob_inst["id"], bob_row["id"])["state"] == "retained_idle"
        assert pinged == ["studio-rt-2"]

        # 3. If stop() raises InstanceConflict for a revoked instance, keepalive MUST NOT abort sibling instances!
        repo.update("instances", alice_inst["id"], {"state": "retained_idle"}, alice_row["id"])
        real_stop = sched.instance_service.stop

        def flaky_stop(owner, iid, key):
            if iid == alice_inst["id"]:
                raise InstanceConflict("concurrent allocate")
            return real_stop(owner, iid, key)

        monkeypatch.setattr(sched.instance_service, "stop", flaky_stop)
        pinged.clear()
        res2 = sched.keepalive_retained_instances(interval_seconds=0.0)
        assert res2["kept_alive"] == 1
        assert pinged == ["studio-rt-2"]
    finally:
        store.engine.dispose()


def test_retry_attempt_cold_bootstrap_missing_workflow_special_job_and_idempotent_replay(tmp_path, monkeypatch):
    store = _setup_env(monkeypatch, tmp_path)
    try:
        repo = Repository(store)
        svc = UserService(store)
        alice_row = svc.create_user({"username": "alice", "password": "AlicePass!123"}, created_by=SUPER_ADMIN_ID, repo=repo)
        alice = current_user(_make_request(store, token=user_routes.issue_session_token(alice_row)))
        alice_proj = store.list("projects", alice["id"])[0]["id"]

        # 1. Cold DB (Registry.bootstrap NOT called yet): failed demo-mock job retries cleanly -> 202 (not 404).
        demo_job = repo.create(
            "jobs",
            alice["id"],
            {
                "project_id": alice_proj,
                "provider": "mock",
                "state": "failed",
                "model_id": "demo-mock",
                "workflow_key": "demo-mock",
                "workflow_version": 1,
                "execution_policy": {"provider": "mock"},
            },
        )
        req1 = _make_request(store, method="POST", headers={"Idempotency-Key": "cold-demo-retry-1"})
        resp1 = main.retry_attempt(demo_job["id"], req1, user=alice, st=store)
        assert resp1.status_code == 202
        assert _body(resp1)["data"]["state"] == "queued"

        # 2. Idempotent replay with same key succeeds even if job is now queued/modified!
        resp1_replay = main.retry_attempt(demo_job["id"], req1, user=alice, st=store)
        assert resp1_replay.status_code == 202
        assert _body(resp1_replay)["data"]["id"] == demo_job["id"]

        # 3. Missing/deleted workflow returns 409 WORKFLOW_UNPUBLISHED (NOT 404 KeyError).
        missing_wf_job = repo.create(
            "jobs",
            alice["id"],
            {
                "project_id": alice_proj,
                "provider": "mock",
                "state": "failed",
                "model_id": "demo-mock",
                "workflow_key": "deleted-workflow",
                "workflow_version": "9.9.9",
                "execution_policy": {"provider": "mock"},
            },
        )
        with pytest.raises(APIError) as missing_exc:
            main.retry_attempt(
                missing_wf_job["id"],
                _make_request(store, method="POST", headers={"Idempotency-Key": "retry-missing-wf"}),
                user=alice,
                st=store,
            )
        assert missing_exc.value.status == 409
        assert missing_exc.value.code == "WORKFLOW_UNPUBLISHED"

        # 4. Special job (system-cuda-smoke) returns 409 ATTEMPT_RETRY_REJECTED (NOT 404).
        smoke_job = repo.create(
            "jobs",
            alice["id"],
            {
                "project_id": alice_proj,
                "provider": "colab",
                "state": "failed",
                "model_id": "system-cuda-smoke",
                "workflow_key": "system/cuda-smoke",
                "workflow_version": 1,
                "snapshot": {"system_smoke": True},
                "request_body": {"kind": "system-cuda-smoke"},
                "execution_policy": {"provider": "colab"},
            },
        )
        with pytest.raises(APIError) as smoke_exc:
            main.retry_attempt(
                smoke_job["id"],
                _make_request(store, method="POST", headers={"Idempotency-Key": "retry-smoke"}),
                user=alice,
                st=store,
            )
        assert smoke_exc.value.status == 409
        assert smoke_exc.value.code == "ATTEMPT_RETRY_REJECTED"
    finally:
        store.engine.dispose()


def test_bind_lease_preserves_single_job_budget_and_same_batch_handoff_records_usage_without_double_count(tmp_path, monkeypatch):
    store = _setup_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GPU_REAL_ENABLED", "1")
    monkeypatch.setenv("GPU_UNIT_RATE", "1.0")
    try:
        repo = Repository(store)
        svc = UserService(store)
        acct = _connect_pool_account(repo, "Batch-Handoff-Pool", daily_budget=20.0)
        aid = acct["account_id"]
        alice_row = svc.create_user(
            {
                "username": "alice",
                "password": "AlicePass!123",
                "compute_policy": {
                    "allow_real_gpu": True,
                    "account_access": "assigned",
                    "allowed_account_ids": [aid],
                    "daily_units": 20.0,
                    "max_job_units": 10.0,
                },
            },
            created_by=SUPER_ADMIN_ID,
            repo=repo,
        )
        alice_id = alice_row["id"]
        alice_proj = store.list("projects", alice_id)[0]["id"]
        now = 1_700_000_000.0
        cfg = GpuConfig(real_enabled=True, unit_rate=1.0, daily_units=20.0, monthly_units=200.0, max_job_units=10.0)

        # Create a 2-job Colab batch for Alice (each job = 3.0 budget_units).
        child = {
            "project_id": alice_proj,
            "provider": "colab",
            "budget_units": 3.0,
            "estimated_units": 3.0,
            "unit_rate": 1.0,
            "snapshot": {"manifest": {"mock": False}},
            "execution_policy": {"provider": "colab", "account_id": aid, "lifecycle": "save"},
        }
        repo.create_batch(alice_id, [child, child], "colab-batch-handoff", {"mode": "batch"})
        job1, job2 = sorted(repo.list("jobs", alice_id), key=lambda r: r["queue_order"])

        inst_svc = InstanceService(repo, clock=lambda: now, config=cfg)
        inst = inst_svc.allocate(job1)
        assert inst["budget_reserved"] == pytest.approx(3.0)
        lease = repo.create(
            "leases",
            alice_id,
            {
                "provider": "colab",
                "state": "active",
                "owner_job_id": job1["id"],
                "instance_id": inst["id"],
                "account_id": aid,
                "created_epoch": now - 180.0,  # 3 minutes elapsed -> 3.0 units usage
                "deadline_epoch": now + 600.0,
                "handle": {"runtime_id": "rt-b1", "job_id": job1["id"], "owner_job_id": job1["id"], "owner_id": alice_id},
            },
        )
        inst_svc.bind_lease({**job1, "instance_id": inst["id"]}, lease)
        job1 = repo.update(
            "jobs",
            job1["id"],
            {
                "state": "cleaning_up",
                "cleanup_final_state": "completed",
                "instance_id": inst["id"],
                "lease_id": lease["id"],
                "started_epoch": now - 180.0,
                "execution_id": "exec-1",
            },
            alice_id,
        )
        job2 = repo.update("jobs", job2["id"], {"state": "waiting_for_capacity"}, alice_id)

        sched = Scheduler(store, config=cfg, clock=lambda: now, instance_service=inst_svc)
        sched._cleanup(job1)

        # Same-batch handoff transferred lease, recorded job1 usage once, and accumulated instance budget_reserved to 6.0.
        moved_job2 = repo.get("jobs", job2["id"], alice_id)
        moved_inst = repo.get("instances", inst["id"], alice_id)
        moved_lease = repo.get("leases", lease["id"], alice_id)
        assert moved_inst["budget_reserved"] == pytest.approx(6.0)
        assert moved_job2["budget_reserved"] == pytest.approx(3.0)
        usage_rows = repo.list("usage", alice_id)
        assert len(usage_rows) == 1
        assert usage_rows[0]["units"] == pytest.approx(3.0)

        # Triggering bind_lease on the accumulated instance MUST NOT overwrite job2's single-job budget_reserved!
        inst_svc.bind_lease(moved_job2, moved_lease)
        after_bind_job2 = repo.get("jobs", job2["id"], alice_id)
        assert after_bind_job2["budget_reserved"] == pytest.approx(3.0)

        # Scheduler._usage_totals counts 3.0 (job1 usage) + 3.0 (job2 budget_reserved) = 6.0 (NO double counting!).
        daily, monthly = sched._usage_totals(alice_id)
        assert daily == pytest.approx(6.0)
        assert monthly == pytest.approx(6.0)
    finally:
        store.engine.dispose()


def test_public_job_hides_drive_account_id_for_members_and_login_error_is_uniform(tmp_path, monkeypatch):
    from app.presenters import public_job

    store = _setup_env(monkeypatch, tmp_path)
    try:
        repo = Repository(store)
        svc = UserService(store)
        alice_row = svc.create_user({"username": "alice", "password": "AlicePass!123"}, created_by=SUPER_ADMIN_ID, repo=repo)

        # 1. public_job strips drive_account_id for non-admin members while keeping it for super admin 'owner'.
        member_pub = public_job(
            {"id": "j-mem", "owner_id": alice_row["id"], "account_id": "acct-compute", "drive_account_id": "acct-drive-hidden"}
        )
        owner_pub = public_job(
            {"id": "j-own", "owner_id": SUPER_ADMIN_ID, "account_id": "acct-compute", "drive_account_id": "acct-drive-main"}
        )
        assert "drive_account_id" not in member_pub
        assert owner_pub["drive_account_id"] == "acct-drive-main"

        # 2. Non-existent username and existing username with wrong password return identical error code & message.
        req = _make_request(store, method="POST")
        with pytest.raises(APIError) as missing_user_exc:
            main.login(main.Login(username="no-such-user", password="WrongPassword!"), req, st=store)
        with pytest.raises(APIError) as bad_pass_exc:
            main.login(main.Login(username="alice", password="WrongPassword!"), req, st=store)
        assert missing_user_exc.value.status == bad_pass_exc.value.status == 401
        assert missing_user_exc.value.code == bad_pass_exc.value.code == "INVALID_CREDENTIALS"
        assert missing_user_exc.value.message == bad_pass_exc.value.message == "用户名或密码不正确"
    finally:
        store.engine.dispose()
