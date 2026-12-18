"""Multi-user auth endpoints and super-admin user/compute allocation management."""

from __future__ import annotations

import secrets
import time
from contextlib import contextmanager
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from .common import APIError, current_user, envelope, get_store, ok, request_session, session_id, super_admin
from .config import settings
from .db import RevokedSessionRow
from .gpu.accounts import AccountService
from .gpu.compute import GpuConfig
from .gpu.repository import Repository
from .gpu.scheduler import Scheduler
from .security import read_session, sign_session
from .users import (
    SUPER_ADMIN_ID,
    UserService,
    effective_compute_policy,
    public_user,
)

router = APIRouter(tags=["users"])


class ChangePasswordInput(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=6, max_length=1024)


class ResetPasswordInput(BaseModel):
    new_password: str = Field(min_length=6, max_length=1024)


def issue_session_token(user_row: dict[str, Any], *, ttl_seconds: int = 43200) -> str:
    now = int(time.time())
    pub = public_user(user_row)
    return sign_session(
        {
            "uid": pub["id"],
            "username": pub["username"],
            "role": pub["role"],
            "tv": int(user_row.get("token_version") or 1),
            "jti": secrets.token_urlsafe(24),
            "iat": now,
            "exp": now + ttl_seconds,
        }
    )


def set_session_cookie(response: JSONResponse, token: str, *, max_age: int = 43200) -> None:
    response.set_cookie(
        "studio_session",
        token,
        httponly=True,
        secure=settings.site_url.startswith("https://"),
        samesite="lax",
        max_age=max_age,
    )


@router.post("/api/auth/logout")
def logout(request: Request, st=Depends(get_store)):
    token = request_session(request, cookie=True)
    payload = read_session(token)
    if payload:
        try:
            with st.db_lock(), st.Session.begin() as session:
                session.execute(delete(RevokedSessionRow).where(RevokedSessionRow.expires_at <= int(time.time())))
                key = session_id(token)
                if session.get(RevokedSessionRow, key) is None:
                    session.add(RevokedSessionRow(id=key, expires_at=int(payload["exp"])))
        except IntegrityError:
            # Another request already revoked this exact token.
            pass
    response = JSONResponse(
        envelope({"logged_out": True}, request_id=getattr(getattr(request, "state", None), "request_id", None))
    )
    if not request.cookies.get("studio_session") or token == request.cookies["studio_session"]:
        response.delete_cookie("studio_session")
    return response


@contextmanager
def _user_write(st):
    with st.admission_lock() as acquired:
        if not acquired:
            raise APIError("USER_WRITE_BUSY", "用户或算力配置正在更新，请稍后重试", 503, True)
        yield


@router.post("/api/auth/change-password")
def change_password(
    body: ChangePasswordInput,
    request: Request,
    user=Depends(current_user),
    st=Depends(get_store),
):
    if user.get("api_client"):
        raise APIError("FORBIDDEN", "API Token 客户端不能修改密码", 403)
    service = UserService(st)
    with _user_write(st):
        updated = service.change_own_password(user["id"], body.current_password, body.new_password)
    token = issue_session_token(updated)
    payload = {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": 43200,
        "user": {**public_user(updated), "effective_limits": effective_compute_policy(st, updated["id"])},
    }
    response = JSONResponse(
        envelope(payload, request_id=getattr(getattr(request, "state", None), "request_id", None))
    )
    # A different tab may have since signed in as another user in this browser.
    cookie = request.cookies.get("studio_session")
    if not cookie or cookie == request_session(request):
        set_session_cookie(response, token)
    return response


def _admin_user_view(service: UserService, repo: Repository, cfg: GpuConfig, row: dict[str, Any]) -> dict[str, Any]:
    pub = public_user(row)
    pub["stats"] = service.user_stats(row["id"], repo)
    pub["effective_limits"] = effective_compute_policy(service.store, row["id"], cfg)
    available = service.pool_account_ids(repo)
    for policy in (pub["compute_policy"], pub["effective_limits"]):
        policy["allowed_account_ids"] = [aid for aid in policy["allowed_account_ids"] if aid in available]
    return pub


@router.get("/api/admin/users")
def list_users(request: Request, user=Depends(current_user), st=Depends(get_store)):
    super_admin(user)
    service = UserService(st)
    repo = Repository(st)
    cfg = GpuConfig.from_env()
    rows = service.list_raw()
    return ok([_admin_user_view(service, repo, cfg, row) for row in rows], request)


@router.post("/api/admin/users", status_code=201)
def create_user(body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    super_admin(user)
    service = UserService(st)
    repo = Repository(st)
    cfg = GpuConfig.from_env()
    with _user_write(st):
        created = service.create_user(body, created_by=user["id"], repo=repo)
    return ok(_admin_user_view(service, repo, cfg, created), request, 201)


@router.patch("/api/admin/users/{user_id}")
def update_user(user_id: str, body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    super_admin(user)
    service = UserService(st)
    repo = Repository(st)
    cfg = GpuConfig.from_env()
    with _user_write(st):
        updated = service.update_user(user_id, body, repo=repo)
    return ok(_admin_user_view(service, repo, cfg, updated), request)


@router.post("/api/admin/users/{user_id}/reset-password")
def reset_user_password(
    user_id: str,
    body: ResetPasswordInput,
    request: Request,
    user=Depends(current_user),
    st=Depends(get_store),
):
    super_admin(user)
    service = UserService(st)
    repo = Repository(st)
    cfg = GpuConfig.from_env()
    with _user_write(st):
        updated = service.reset_password(user_id, body.new_password)
    return ok(_admin_user_view(service, repo, cfg, updated), request)


@router.post("/api/admin/users/{user_id}/stop-jobs")
def stop_user_jobs(user_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    super_admin(user)
    service = UserService(st)
    if service.get(user_id) is None:
        raise APIError("USER_NOT_FOUND", "用户不存在", 404)
    return ok(Scheduler(st).stop(user_id), request)


@router.delete("/api/admin/users/{user_id}")
def delete_user(user_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    super_admin(user)
    service = UserService(st)
    repo = Repository(st)
    with _user_write(st):
        removed = service.delete_user(user_id, repo)
    return ok(removed, request)


@router.get("/api/admin/compute/overview")
def compute_overview(request: Request, user=Depends(current_user), st=Depends(get_store)):
    """Privacy-preserving system compute overview for the super admin."""
    super_admin(user)
    service = UserService(st)
    repo = Repository(st)
    cfg = GpuConfig.from_env()
    from .gpu.budgets import global_limits

    daily, monthly = global_limits(st, cfg.daily_units, cfg.monthly_units)
    users = service.list_raw()
    accounts = AccountService(repo, SUPER_ADMIN_ID).list()
    all_instances = repo.list("instances")
    active_inst_states = AccountService.ACTIVE_INSTANCE_STATES
    active_job_states = {
        "queued",
        "validating",
        "waiting_for_capacity",
        "allocating",
        "preparing",
        "loading",
        "running",
        "uploading",
        "cleaning_up",
        "cleanup_pending",
    }
    all_jobs = repo.list("jobs", states=active_job_states, include_snapshot=False)
    account_usage: dict[str, dict[str, int]] = {}
    for acct in accounts:
        aid = acct["account_id"]
        assigned_count = sum(
            1
            for u in users
            if u.get("enabled", True) is not False
            and (
                u.get("id") == SUPER_ADMIN_ID
                or (u.get("compute_policy") or {}).get("account_access") == "all"
                or (
                    (u.get("compute_policy") or {}).get("account_access", "assigned") == "assigned"
                    and aid in ((u.get("compute_policy") or {}).get("allowed_account_ids") or [])
                )
            )
        )
        account_usage[aid] = {
            "assigned_users": assigned_count,
            "active_instances": sum(
                1 for i in all_instances if i.get("account_id") == aid and i.get("state") in active_inst_states
            ),
            "active_jobs": sum(
                1 for j in all_jobs if j.get("account_id") == aid and j.get("state") in active_job_states
            ),
        }
    return ok(
        {
            "total_users": len(users),
            "enabled_users": sum(1 for u in users if u.get("enabled", True) is not False),
            "total_accounts": len(accounts),
            "connected_accounts": sum(1 for a in accounts if a.get("status") == "connected"),
            "allocatable_accounts": sum(
                1
                for a in accounts
                if a.get("enabled", True) and a.get("allow_allocation") and a.get("authorization", {}).get("colab", {}).get("connected")
            ),
            "active_instances": sum(1 for i in all_instances if i.get("state") in active_inst_states),
            "active_jobs": sum(1 for j in all_jobs if j.get("state") in active_job_states),
            "global_limits": {
                "real_enabled": cfg.real_enabled,
                "daily_units": daily,
                "monthly_units": monthly,
                "max_job_units": cfg.max_job_units,
                "max_runtime_minutes": cfg.max_runtime_minutes,
                "unit_rate": cfg.unit_rate,
            },
            "account_usage": account_usage,
        },
        request,
    )


__all__ = ["router", "issue_session_token", "set_session_cookie"]
