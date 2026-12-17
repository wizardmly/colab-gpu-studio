"""Tests for scoped account disconnect without collateral Google OAuth grant revocation."""

from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest
from app.common import APIError
from app.db import Store
from app.gpu.accounts import AccountService
from app.gpu.google import GoogleService
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from app.security import encrypt_secret
from app.users import UserService


def _seed_two_accounts_sharing_client(repo: Repository, owner: str, *, client_id: str = "123-shared.apps.googleusercontent.com"):
    repo.create(
        "credentials",
        owner,
        {
            "provider": "google",
            "purpose": "oauth_client_config",
            "account_id": None,
            "client_id": client_id,
            "encrypted_client_secret": encrypt_secret("shared-client-secret"),
        },
    )
    default_id = AccountService.default_account_id(owner)
    repo.create(
        "accounts",
        owner,
        {
            "account_id": default_id,
            "alias": "Google账号",
            "enabled": True,
            "allow_allocation": False,
            "projects": [],
            "workflows": [],
            "budget": {},
            "strategy": "manual",
            "legacy_default": True,
        },
        record_id=default_id,
    )
    service = AccountService(repo, owner)
    secondary = service.create({"alias": "Studio-Ultra", "enabled": True, "allow_allocation": True}, "create-secondary")
    secondary_id = secondary["account_id"]

    for account_id, prefix in ((default_id, "legacy"), (secondary_id, "secondary")):
        for purpose in ("colab", "drive"):
            repo.create(
                "credentials",
                owner,
                {
                    "provider": "google",
                    "purpose": purpose,
                    "account_id": account_id,
                    "encrypted_access_token": encrypt_secret(f"{prefix}-{purpose}-access"),
                    "encrypted_refresh_token": encrypt_secret(f"{prefix}-{purpose}-refresh"),
                    "expires_at": 9_999_999_999,
                },
            )
    return service, default_id, secondary_id


def _patch_google_client(monkeypatch, revoke_calls: list[dict], respond=None):
    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        revoke_calls.append({"url": str(request.url), "form": form})
        return httpx.Response(200) if respond is None else respond(form["token"][0])

    transport = httpx.MockTransport(handler)

    class SpyGoogleService(GoogleService):
        def __init__(self, store, owner_id, *, account_id=None, **kwargs):
            kwargs.setdefault("client", httpx.Client(transport=transport))
            super().__init__(store, owner_id, account_id=account_id, **kwargs)

    monkeypatch.setattr("app.gpu.google.GoogleService", SpyGoogleService)
    return SpyGoogleService


def test_disconnecting_duplicate_slot_skips_google_revoke_and_preserves_remaining_account(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_OFFLINE_TEST", raising=False)
    monkeypatch.delenv("GPU_GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GPU_GOOGLE_CLIENT_SECRET", raising=False)
    revoke_calls: list[dict] = []
    spy_cls = _patch_google_client(monkeypatch, revoke_calls)

    repo = Repository(Store("sqlite:///" + str(tmp_path / "scoped_disconnect.db")))
    owner = "owner-1"
    service, default_id, secondary_id = _seed_two_accounts_sharing_client(repo, owner)

    result = service.disconnect(default_id, "disc-1")
    assert result["disconnected"] is True
    assert result["remote_confirmed"] is False
    assert result["status"] == "local_only_shared_client"
    assert revoke_calls == []

    creds = repo.list("credentials", owner)
    default_creds = [c for c in creds if c.get("account_id") == default_id and c.get("purpose") in {"colab", "drive"}]
    assert len(default_creds) == 2
    assert all(c["revoked"] is True and c["encrypted_refresh_token"] is None and c["encrypted_access_token"] is None for c in default_creds)
    assert all(c["disconnect_status"] == "local_only_shared_client" for c in default_creds)

    # Disconnected default slot stays hidden across subsequent list() calls and is not resurrected by _ensure_default.
    listed = AccountService(repo, owner).list()
    assert [acc["account_id"] for acc in listed] == [secondary_id]
    assert [acc["account_id"] for acc in AccountService(repo, owner).list()] == [secondary_id]
    with pytest.raises(APIError) as not_found:
        AccountService(repo, owner).require(default_id)
    assert not_found.value.status == 404

    secondary_status = spy_cls(repo, owner, account_id=secondary_id).status()
    assert secondary_status["colab"]["connected"] is True
    assert secondary_status["drive"]["connected"] is True


def test_disconnecting_last_remaining_account_confirms_revoked_sibling_token(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_OFFLINE_TEST", raising=False)
    monkeypatch.delenv("GPU_GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GPU_GOOGLE_CLIENT_SECRET", raising=False)
    revoke_calls: list[dict] = []
    responses = iter([
        httpx.Response(200),
        httpx.Response(400, json={"error": "invalid_token", "error_description": "Token expired or revoked"}),
    ])
    _patch_google_client(monkeypatch, revoke_calls, lambda _: next(responses))

    repo = Repository(Store("sqlite:///" + str(tmp_path / "scoped_disconnect_last.db")))
    owner = "owner-1"
    service, default_id, secondary_id = _seed_two_accounts_sharing_client(repo, owner)

    service.disconnect(default_id, "disc-1")
    assert revoke_calls == []

    result = service.disconnect(secondary_id, "disc-2")
    assert result["remote_confirmed"] is True
    assert result["status"] == "confirmed"
    assert sorted(call["form"]["token"][0] for call in revoke_calls) == ["secondary-colab-refresh", "secondary-drive-refresh"]
    assert all(call["url"] == "https://oauth2.googleapis.com/revoke" for call in revoke_calls)
    assert AccountService(repo, owner).list() == []


def test_disconnect_blocked_when_other_account_delegates_drive(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_OFFLINE_TEST", raising=False)
    revoke_calls: list[dict] = []
    _patch_google_client(monkeypatch, revoke_calls)

    repo = Repository(Store("sqlite:///" + str(tmp_path / "delegated_disconnect.db")))
    owner = "owner-1"
    service = AccountService(repo, owner)
    acc_a = service.create({"alias": "Drive主号"}, "create-a")
    repo.create(
        "credentials",
        owner,
        {
            "provider": "google",
            "purpose": "drive",
            "account_id": acc_a["account_id"],
            "encrypted_access_token": encrypt_secret("a-access"),
            "encrypted_refresh_token": encrypt_secret("a-refresh"),
            "expires_at": 9_999_999_999,
        },
    )
    acc_b = service.create({"alias": "算力副号", "drive_account_id": acc_a["account_id"]}, "create-b")

    with pytest.raises(APIError) as exc_info:
        service.disconnect(acc_a["account_id"], "disc-a")
    assert exc_info.value.status == 409
    assert exc_info.value.code == "ACCOUNT_IN_USE_AS_DRIVE"
    assert revoke_calls == []

    service.disconnect(acc_b["account_id"], "disc-b")
    assert [acc["account_id"] for acc in service.list()] == [acc_a["account_id"]]


def test_account_list_does_not_hijack_modern_queued_job_with_removed_default_slot(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_OFFLINE_TEST", raising=False)
    monkeypatch.delenv("GPU_GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GPU_GOOGLE_CLIENT_SECRET", raising=False)
    revoke_calls: list[dict] = []
    _patch_google_client(monkeypatch, revoke_calls)

    store = Store("sqlite:///" + str(tmp_path / "hijack_removed.db"))
    UserService(store).ensure_super_admin()
    repo = Repository(store)
    service, default_id, secondary_id = _seed_two_accounts_sharing_client(repo, "owner")
    service.disconnect(default_id, "disc-owner")

    policy = {
        "provider": "colab",
        "account_id": secondary_id,
        "allocation": "auto",
        "lifecycle": "save",
        "queue_mode": "queue",
    }
    job, created = repo.create_job(
        "owner",
        {
            "project_id": "proj-1",
            "model_id": "minimax-h3-ref2v",
            "workflow_key": "minimax-h3-ref2v",
            "workflow_version": "1.4.0",
            "params": {},
            "execution_policy": policy,
        },
        "idem-1",
        admitted={"execution_policy": policy, "requested_account_id": secondary_id},
    )
    assert created is True

    listed = AccountService(repo, "owner").list()
    assert [acc["account_id"] for acc in listed] == [secondary_id]

    reloaded = repo.get("jobs", job["id"], "owner")
    assert reloaded is not None
    assert reloaded.get("account_id") is None
    assert reloaded.get("requested_account_id") == secondary_id
    assert Scheduler(repo)._compute_allowed(reloaded) is True


def test_account_list_does_not_materialize_phantom_default_for_fresh_modern_account_and_retry(tmp_path):
    store = Store("sqlite:///" + str(tmp_path / "hijack_fresh.db"))
    UserService(store).ensure_super_admin()
    repo = Repository(store)

    main_account = AccountService(repo, "owner").create(
        {"alias": "主账号", "enabled": True, "allow_allocation": True},
        "create-main",
    )
    main_id = main_account["account_id"]
    default_id = AccountService.default_account_id("owner")

    policy = {
        "provider": "colab",
        "account_id": main_id,
        "allocation": "auto",
        "lifecycle": "save",
        "queue_mode": "queue",
    }
    job, created = repo.create_job(
        "owner",
        {
            "project_id": "proj-1",
            "model_id": "minimax-h3-ref2v",
            "workflow_key": "minimax-h3-ref2v",
            "workflow_version": "1.4.0",
            "params": {},
            "execution_policy": policy,
        },
        "idem-fresh-1",
        admitted={"execution_policy": policy, "requested_account_id": main_id},
    )
    assert created is True

    listed = AccountService(repo, "owner").list()
    assert [acc["account_id"] for acc in listed] == [main_id]
    assert repo.get("accounts", default_id, "owner") is None

    reloaded = repo.get("jobs", job["id"], "owner")
    assert reloaded is not None
    assert reloaded.get("account_id") is None
    assert Scheduler(repo)._compute_allowed(reloaded) is True

    # Simulate an existing job previously corrupted with default_id before retrying it.
    repo.update("jobs", job["id"], {"state": "failed", "account_id": default_id}, "owner")
    retried = repo.retry_attempt(job["id"], "owner", "retry-1")
    assert retried.get("state") == "queued"
    assert retried.get("account_id") is None

    AccountService(repo, "owner").list()
    retried_reloaded = repo.get("jobs", job["id"], "owner")
    assert retried_reloaded is not None
    assert retried_reloaded.get("account_id") is None
    assert retried_reloaded.get("requested_account_id") == main_id
    assert Scheduler(repo)._compute_allowed(retried_reloaded) is True


@pytest.mark.parametrize("same_token", [True, False], ids=["shared-token", "independent-grants"])
@pytest.mark.parametrize("drive_status", [200, 500])
def test_account_disconnect_reports_real_revoke_result(tmp_path, monkeypatch, same_token, drive_status):
    monkeypatch.delenv("STUDIO_OFFLINE_TEST", raising=False)
    tokens = {"colab": "drive-refresh" if same_token else "colab-refresh", "drive": "drive-refresh"}
    upstream_status = {tokens["colab"]: 200, tokens["drive"]: drive_status}
    calls = []
    _patch_google_client(monkeypatch, calls, lambda token: httpx.Response(upstream_status[token]))
    repo = Repository(Store("sqlite:///" + str(tmp_path / "revoke.db")))
    service = AccountService(repo, "owner")
    aid = service.create({"alias": "test"}, "new")["account_id"]
    for purpose, token in tokens.items():
        repo.create("credentials", "owner", {
            "account_id": aid, "purpose": purpose, "provider": "google",
            "client_id": "shared.apps.googleusercontent.com", "email": f"{token}@example.test",
            "encrypted_refresh_token": encrypt_secret(token),
            "encrypted_access_token": encrypt_secret(f"{purpose}-access"),
        })
    result = service.disconnect(aid, "once")
    confirmed = drive_status == 200
    assert result["disconnected"] is True
    assert result["remote_confirmed"] is confirmed
    assert result["status"] == ("confirmed" if confirmed else "remote_unconfirmed")
    assert result == service.disconnect(aid, "once")
    assert sorted(call["form"]["token"][0] for call in calls) == sorted(upstream_status)
    for row in repo.list("credentials", "owner"):
        assert row["revoked"] is True
        assert row["encrypted_refresh_token"] is None and row["encrypted_access_token"] is None
        assert row["disconnect_remote_confirmed"] is (upstream_status[tokens[row["purpose"]]] == 200)


@pytest.mark.parametrize("entry", ["purpose", "account"])
@pytest.mark.parametrize(("status_code", "body", "confirmed"), [
    pytest.param(400, '{"error":"invalid_token"}', True, id="already-revoked"),
    pytest.param(400, '{"error":"invalid_request"}', False, id="invalid-request"),
    pytest.param(400, "not JSON", False, id="malformed-json"),
    pytest.param(400, '["invalid_token"]', False, id="non-object-json"),
    *(pytest.param(code, '{"error":"invalid_token"}', False, id=f"http-{code}") for code in (401, 403, 429, 500, 503)),
    pytest.param(None, "", False, id="http-error"),
])
def test_single_credential_disconnect_reports_google_result(monkeypatch, entry, status_code, body, confirmed):
    monkeypatch.delenv("STUDIO_OFFLINE_TEST", raising=False)
    repo = Repository(Store("sqlite://"))
    account_service = AccountService(repo, "owner")
    account_id = account_service.create({"alias": "test"}, "new")["account_id"]
    credential = repo.create("credentials", "owner", {
        "account_id": account_id, "purpose": "colab", "provider": "google",
        "encrypted_refresh_token": encrypt_secret("test-refresh"),
    })
    calls = []

    def respond(_):
        if status_code is None:
            raise httpx.ConnectError("upstream unavailable")
        return httpx.Response(status_code, content=body)

    google_service = _patch_google_client(monkeypatch, calls, respond)
    if entry == "purpose":
        with google_service(repo, "owner", account_id=account_id) as google:
            result = google.disconnect("colab")
        status = result["disconnect_status"]
    else:
        result = account_service.disconnect(account_id, "once")
        status = result["status"]

    assert result["remote_confirmed"] is confirmed
    assert status == ("confirmed" if confirmed else "remote_unconfirmed")
    assert [call["form"]["token"] for call in calls] == [["test-refresh"]]
    row = repo.get("credentials", credential["id"], "owner")
    assert row["revoked"] and row["encrypted_refresh_token"] is None
    assert row["disconnect_remote_confirmed"] is confirmed
