"""Independent personal AI Studio API."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import secrets
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock

from fastapi import APIRouter, Body, Depends, FastAPI, File, Form, Header, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import __version__, share_guard
from .account_routes import router as account_router
from .admission import (
    _drive,
    admit_job,
    merge_retry_policy,
    repo_registry,
    sample_shared_balances,
    validate_retry_compute,
)
from .asset_delivery import asset_cache_headers, deliver_asset, etag_matches
from .atelier_routes import router as atelier_router
from .batch_routes import build_batch_router
from .common import APIError, admin, current_user, envelope, get_store, ok, own
from .compute_routes import _require_account
from .compute_routes import router as compute_router
from .config import settings
from .db import Store
from .gpu import loras as lora_registry
from .gpu import managed
from .gpu.compute import GpuConfig, MockColabProvider
from .gpu.google import GoogleError
from .gpu.manifest import bind_parameters, resolve_parameters, validate_manifest
from .gpu.rates import estimate as estimate_units
from .gpu.rates import mode_param, rolling_usage_units
from .gpu.registry import Registry
from .gpu.repository import Repository
from .gpu.scheduler import Scheduler
from .history_routes import router as history_router
from .instance_routes import router as instance_router
from .job_history import job_timing_details, job_timings
from .job_schemas import JobInput
from .oauth_config_routes import router as oauth_config_router
from .presenters import PUBLIC_JOB_SNAPSHOT_FIELDS, public_asset, public_cloud_record, public_job
from .review_routes import router as review_router
from .share_routes import router as share_router
from .storage import delete_asset_file, ensure_thumbnail, sanitize_asset_filename, save_asset_stream
from .user_routes import issue_session_token, set_session_cookie
from .user_routes import router as user_router
from .users import (
    UserService,
    accessible_accounts,
    catalog_owner_for_user,
    effective_compute_policy,
    get_user_row,
    public_user,
)


def _admin_budget_view(repo, owner, cfg, state, now):
    from .gpu import budgets, ccu
    from .gpu.instances import BudgetError, InstanceService

    if not hasattr(repo, "store"):
        return {"ccu": {"snapshots": {}, "anomalies": []}}
    snapshots = {}
    service = InstanceService(repo, clock=lambda: now, config=cfg)
    with service._tx() as session:
        values = budgets.overrides(session)
        day, month = budgets.global_limits(session, cfg.daily_units, cfg.monthly_units)
        rows = (service._rows(session, "instance_usage_segments"), service._rows(session, "instances"))
        global_usage = service._budget_totals(session, None, pool_rows=rows)
        for row in service._rows(session, "accounts", owner):
            data = row.data
            if data.get("removed") or data.get("is_mock") or data.get("provider") == "mock":
                continue
            aid = data.get("account_id") or row.id
            view = ccu.snapshot_view((state.get("snapshots") or {}).get(aid, {}), now)
            try:
                daily, monthly = service._account_budget_limits(row)
                configured = True
            except BudgetError:
                daily = monthly = None
                configured = False
            used = service._budget_totals(session, None, aid, legacy_account_owner=owner, pool_rows=rows)
            snapshots[aid] = {
                **view, "alias": data.get("alias"), "configured": configured,
                "daily": daily, "monthly": monthly, "daily_committed": used[0], "monthly_committed": used[1],
            }
    scheduler = Scheduler(repo, config=cfg)
    jobs = scheduler._usage_totals(None)
    return {
        "global_budget": {
            "overrides": values, "daily": day, "monthly": month,
            "daily_committed": global_usage[0], "monthly_committed": global_usage[1],
            "daily_jobs": jobs[0], "monthly_jobs": jobs[1],
        },
        "ccu": {
            **ccu.summarize(snapshots), "sampled_at": state.get("updated_at"),
            "snapshots": snapshots,
            "anomalies": [a for a in state.get("anomalies", []) if a.get("account_id") in snapshots],
        },
    }


def usage(st, owner, *, is_admin: bool | None = None):
    repo = Repository(st)
    cfg = GpuConfig.from_env()
    user_policy = effective_compute_policy(st, owner, cfg)
    if is_admin is None:
        row = get_user_row(st, owner)
        is_admin = True if row is None else (row.get("role") == "admin")
    now = time.time()
    rows = repo.list("usage", owner)
    real = [r for r in rows if not r.get("mock") and not r.get("simulated") and r.get("provider") != "mock"]
    estimate = sum(float(r.get("units_estimate", r.get("units", 0)) or 0) for r in real)
    daily = monthly = 0.0
    for entry in real:
        units = float(entry.get("units_estimate", entry.get("units", 0)) or 0)
        day, month = rolling_usage_units(entry, units, now)
        daily += day
        monthly += month
    leases = [r for r in repo.list("leases", owner) if r.get("state") != "deleted"]
    measured = [r for r in real if r.get("units_actual") is not None and r.get("ccu_attribution") != "contended"]
    measured_actual = sum(float(r.get("units_actual") or 0) for r in measured)
    measured_estimate = sum(float(r.get("units_estimate", r.get("units", 0)) or 0) for r in measured)
    from .gpu import ccu

    ccu_state = ccu.read_state() if is_admin else {"snapshots": {}, "anomalies": [], "updated_at": None}
    if not is_admin:
        allowed = {account.get("account_id") or account["id"] for account in accessible_accounts(repo, owner)}
        for entry in rows:
            for key in ("ccu_before", "ccu_after", "drive_account_id", "segment_key"):
                entry.pop(key, None)
            if entry.get("billing_kind") == "shared_job" or entry.get("account_id") not in allowed:
                entry.pop("account_id", None)
    from .gpu import TERMINAL_STATES

    recent = []
    jobs_sorted = sorted(
        repo.list("jobs", owner), key=lambda item: str(item.get("updated_at") or ""), reverse=True
    )
    for job in jobs_sorted[:12]:
        if job.get("provider") == "mock":
            continue
        recent.append(
            {
                "job_id": job.get("id"),
                "state": job.get("state"),
                "finished_at": job.get("stopped_at"),
                "pending": job.get("state") not in TERMINAL_STATES and not job.get("stopped_at"),
                "estimated_units": job.get("estimated_units"),
                "actual_units": None if job.get("ccu_attribution") == "contended" else job.get("actual_units"),
                "ccu_before": job.get("ccu_before") if is_admin else None,
                "ccu_after": job.get("ccu_after") if is_admin else None,
                "ccu_attribution": job.get("ccu_attribution"),
                "ccu_source": job.get("ccu_source"),
            }
        )
    personal = Scheduler(repo, config=cfg)._usage_totals(owner) if hasattr(repo, "store") else (daily, monthly)
    return {
        "personal_committed": {"daily": personal[0], "monthly": personal[1]},
        "estimated_units": estimate if cfg.unit_rate is not None else None,
        "actual_units": measured_actual if measured else None,
        "daily_estimated_units": daily if cfg.unit_rate is not None else None,
        "monthly_estimated_units": monthly if cfg.unit_rate is not None else None,
        "unit_rate": cfg.unit_rate,
        "rate_unit": "compute_units_per_minute",
        "rate_source": "administrator_estimate" if cfg.unit_rate is not None else "unknown",
        "daily_limit": user_policy["daily_units"],
        "monthly_limit": user_policy["monthly_units"],
        "max_job_units": user_policy["max_job_units"],
        "max_runtime_minutes": user_policy["max_runtime_minutes"],
        "max_concurrent_instances": user_policy["max_concurrent_instances"],
        "active_runtimes": len(leases),
        "ledger": rows,
        **(_admin_budget_view(repo, owner, cfg, ccu_state, now) if is_admin else
           {"ccu": {"snapshots": {}, "anomalies": []}}),
        "reconciliation": {
            "measured_jobs": len(measured),
            "unmeasured_jobs": len(real) - len(measured),
            "measured_actual_units": round(measured_actual, 6) if measured else None,
            "measured_estimated_units": round(measured_estimate, 6) if measured else None,
            "variance_units": round(measured_actual - measured_estimate, 6) if measured else None,
            "recent": recent,
        },
        "notice": (
            "月费/实扣以 Google 账户为准：实测值取任务前后余额差；"
            "估算值按管理员费率推算，可能与实际不一致。Mock 不创建 GPU，不产生真实点数消费。"
        ),
    }


@asynccontextmanager
async def lifespan(app):
    if not getattr(app.state, "store", None):
        app.state.store = Store(settings.database_url)
    UserService(app.state.store).ensure_super_admin()
    from .gpu.instances import InstanceService
    from .gpu.workbench import WorkbenchService

    app.state.repo = Repository(app.state.store)
    app.state.instance_service = InstanceService(app.state.repo, config=GpuConfig.from_env())

    def admit_workbench(owner, body, key, *, instance=None):
        parsed = JobInput.model_validate(body)
        return admit_job(app.state.store, {"id": owner}, parsed.model_dump(), key)

    app.state.workbench_service = WorkbenchService(
        repo=app.state.repo, registry=Registry(app.state.repo), admit_job=admit_workbench
    )
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    yield


class _SkipMediaGZipMiddleware(GZipMiddleware):
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and re.fullmatch(
            r"/api/(?:assets/[^/]+/(download|preview|content|thumbnail)|public/shares/[^/]+/media)", scope["path"]
        ):
            return await self.app(scope, receive, send)
        await super().__call__(scope, receive, send)


app = FastAPI(title="Colab GPU Studio", version=__version__, lifespan=lifespan)
app.add_middleware(_SkipMediaGZipMiddleware, minimum_size=1024)
router = APIRouter()
_login_limits = {}
_login_limits_lock = Lock()


@app.middleware("http")
async def security_context(request, call_next):
    request.state.request_id = str(uuid.uuid4())
    public = request.url.path.startswith(("/s/", "/api/public/shares/"))
    try:
        if public:
            share_guard.guard.visit(request.client.host if request.client else "unknown")
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("Origin")
            if origin and origin.rstrip("/") != settings.site_url.rstrip("/"):
                from urllib.parse import urlsplit

                if urlsplit(origin).netloc != request.url.netloc:
                    raise APIError("CSRF_ORIGIN", "跨站写入被拒绝", 403)
        length = request.headers.get("Content-Length", "0")
        try:
            if not length.isascii() or not length.isdecimal():
                raise ValueError
            content_length = int(length)
        except ValueError as exc:
            raise APIError("INVALID_CONTENT_LENGTH", "Content-Length 无效", 400) from exc
        if content_length > settings.max_upload_bytes + 1048576:
            raise APIError("PAYLOAD_TOO_LARGE", "请求超过上传限制", 413)
        response = await call_next(request)
    except APIError as exc:
        if request.url.path.startswith("/s/") and exc.code == "PUBLIC_RATE_LIMITED":
            response = HTMLResponse(
                '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>访问过于频繁</title><main style="text-align:center;margin-top:32vh">'
                '<p>访问过于频繁，请稍后重试</p><form><button>重试</button></form></main></html>',
                status_code=429, headers={"Retry-After": str(exc.retry_after)},
            )
        else:
            response = error_response(request, exc)
    response.headers["X-Request-ID"] = request.state.request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer" if public else "same-origin"
    if public:
        response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        response.headers.setdefault("Cache-Control", "private, no-store")
    response.headers["X-Frame-Options"] = "DENY"
    if request.url.path.startswith("/api/") and "cache-control" not in response.headers:
        response.headers["Cache-Control"] = "private, no-store"
    return response


def error_response(request, exc):
    error = {"code": exc.code, "message": exc.message, "retryable": exc.retryable}
    result = envelope(error=error, request_id=getattr(request.state, "request_id", None))
    result.update(code=exc.code, message=exc.message)
    headers = {"Retry-After": str(exc.retry_after)} if getattr(exc, "retry_after", None) else {}
    return JSONResponse(result, status_code=exc.status, headers=headers)


@app.exception_handler(APIError)
async def api_error(request, exc):
    return error_response(request, exc)


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # Do not return rejected input values (they may contain secrets).
    return error_response(
        request, APIError("VALIDATION_ERROR", "请求格式错误，请检查参数类型与必填字段", 422)
    )


@app.exception_handler(ValueError)
async def value_error(request, exc):
    return error_response(request, APIError("VALIDATION_ERROR", str(exc)[:300], 422))


@app.exception_handler(KeyError)
async def key_error(request, exc):
    return error_response(request, APIError("NOT_FOUND", "资源不存在", 404))


@app.exception_handler(Exception)
async def internal_error(request, exc):
    # Upstream exception messages and request URLs may contain credentials.
    logging.getLogger("studio.api").exception(
        "Unhandled %s request_id=%s", type(exc).__name__, getattr(request.state, "request_id", None),
        exc_info=False,
    )
    return error_response(request, APIError("INTERNAL_ERROR", "后台操作失败，请查看已脱敏的任务事件", 500))


@app.get("/api/health")
def health(st=Depends(get_store)):
    from sqlalchemy import text

    with st.engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    return {"status": "ok", "version": __version__, "application": "colab-gpu-studio", "independent": True}


class Login(BaseModel):
    username: str | None = Field(default=None, max_length=128)
    password: str = Field(min_length=1, max_length=1024)


@app.post("/api/auth/login")
def login(body: Login, request: Request, st=Depends(get_store)):
    client_host = request.client.host if request.client else "unknown"
    with _login_limits_lock:
        now = time.monotonic()
        for host in list(_login_limits):
            if _login_limits[host][-1] <= now - 60:
                del _login_limits[host]
        if client_host not in _login_limits and len(_login_limits) >= 4096:
            raise APIError("RATE_LIMITED", "登录尝试过于频繁，请稍后重试", 429)
        attempts = _login_limits.setdefault(client_host, deque())
        while attempts and attempts[0] <= now - 60:
            attempts.popleft()
        if len(attempts) >= 10:
            raise APIError("RATE_LIMITED", "登录尝试过于频繁，请稍后重试", 429)
        attempts.append(now)
    user_row = UserService(st).authenticate(body.username, body.password)
    token = issue_session_token(user_row)
    response = JSONResponse(
        {
            "access_token": token,
            "token_type": "bearer",
            "expires_in": 43200,
            "user": {**public_user(user_row), "effective_limits": effective_compute_policy(st, user_row["id"])},
        }
    )
    set_session_cookie(response, token)
    return response


@app.get("/api/me")
def me(user=Depends(current_user), st=Depends(get_store)):
    return {**user, "effective_limits": effective_compute_policy(st, user["id"], GpuConfig.from_env())}


@router.get("/projects")
def projects(request: Request, user=Depends(current_user), st=Depends(get_store)):
    return ok(st.list("projects", user["id"]), request)


@router.post("/projects")
def create_project(body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    title = str(body.get("title", "")).strip()[:200]
    if not title:
        raise APIError("VALIDATION_ERROR", "项目名称不能为空")
    return ok(
        st.create(
            "projects",
            user["id"],
            {"title": title, "atelier_project_id": str(body.get("atelier_project_id", ""))[:128]},
        ),
        request,
        201,
    )


@router.patch("/projects/{project_id}")
def update_project(project_id: str, body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    own(st, "projects", project_id, user)
    if "title" not in body:
        raise APIError("PROJECT_INVALID", "仅支持修改本地项目名称")
    title = str(body["title"]).strip()[:200]
    if not title:
        raise APIError("PROJECT_INVALID", "项目名不能为空")
    patch = {"title": title}
    if "atelier_project_id" in body:
        patch["atelier_project_id"] = str(body["atelier_project_id"] or "")[:128]
    return ok(st.update("projects", project_id, patch, user["id"]), request)


@router.get("/models")
def models(request: Request, user=Depends(current_user), st=Depends(get_store)):
    repo, registry = repo_registry(st, user)
    catalog_owner = catalog_owner_for_user(repo, user["id"])
    return ok(
        [
            {
                **r,
                "display_name": r.get("display_name", r.get("name", r["model_id"])),
                "reason": r.get("disabled_reason"),
            }
            for r in registry.models(catalog_owner)
            if user.get("role") == "admin" or r.get("enabled")
        ],
        request,
    )


@router.post("/models/register")
def register_model(body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    admin(user)
    repo, _ = repo_registry(st, user)
    model_id = str(body.get("model_id", "")).strip()
    if (
        not model_id
        or len(model_id) > 100
        or any(x.get("model_id") == model_id for x in repo.list("models", user["id"]))
    ):
        raise APIError("MODEL_INVALID", "模型 ID 无效或已存在")
    allowed = {
        "model_id",
        "display_name",
        "revision",
        "source",
        "license",
        "modality",
        "resource_profile",
        "variants",
    }
    payload = {k: v for k, v in body.items() if k in allowed}
    payload.update(
        enabled=False, is_mock=False, disabled_reason="待管理员来源审查、许可验证和真实 GPU 冒烟测试"
    )
    return ok(repo.create("models", user["id"], payload), request, 201)


@router.get("/workflows")
def workflows(
    request: Request, model_id: str | None = None, user=Depends(current_user), st=Depends(get_store)
):
    repo, registry = repo_registry(st, user)
    catalog_owner = catalog_owner_for_user(repo, user["id"])
    rows = registry.workflows(catalog_owner, model_id)
    if user.get("role") != "admin" and catalog_owner != user["id"]:
        rows = [row for row in rows if row.get("state") == "published"]
    return ok(rows, request)


@router.get("/workflows/{workflow_id}/schema")
def workflow_schema(workflow_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    repo = Repository(st)
    catalog_owner = catalog_owner_for_user(repo, user["id"])
    row = repo.get("workflows", workflow_id, catalog_owner)
    if not row or (user.get("role") != "admin" and catalog_owner != user["id"] and row.get("state") != "published"):
        raise APIError("NOT_FOUND", "工作流不存在或尚未发布", 404)
    manifest = row["manifest"]
    cfg = GpuConfig.from_env()
    user_policy = effective_compute_policy(repo, user["id"], cfg)
    cap = min(manifest.get("max_runtime_minutes", 30), user_policy["max_runtime_minutes"], cfg.max_runtime_minutes)
    spec = manifest.get("compute_spec")
    picked = mode_param(manifest)
    if picked:
        estimates = {m: estimate_units(repo, user["id"], row["workflow_key"], manifest, spec, cap, mode=m)[0] for m in picked[1]["variants"]}
        return ok({**manifest, "estimated_units": estimates[picked[1]["default"]], "estimates": estimates}, request)
    units, _ = estimate_units(repo, user["id"], row["workflow_key"], manifest, spec, cap)
    return ok({**manifest, "estimated_units": units}, request)




def cloud_sync_workflow(st, owner, row):
    if os.getenv("GPU_STORAGE", "local") != "drive":
        return row
    from .gpu.accounts import AccountService
    from .gpu.drive import DriveStorage
    from .gpu.google import GoogleService

    repo = Repository(st)
    storage_job = {"owner_id": owner, "id": row["id"]}
    with managed(GoogleService(repo, owner)) as google:
        drive_connected = google.status()["drive"]["connected"]
    if not drive_connected:
        service = AccountService(repo, owner)
        accounts = [
            account for account in service.list()
            if account.get("enabled", True)
            and account.get("authorization", {}).get("drive", {}).get("connected")
        ]
        drive_ids = {service.resolve_drive_account_id(account["account_id"]) for account in accounts}
        if len(drive_ids) != 1:
            raise APIError("DRIVE_ACCOUNT_REQUIRED", "工作流同步需要唯一的已连接 Drive 账号", 409)
        account_id = next(iter(drive_ids))
        storage_job.update(account_id=account_id, drive_account_id=account_id)
    with managed(DriveStorage(storage_job, repo)) as storage:
        folder = f"workflows/{row['workflow_key']}/{row['workflow_version']}"
        records = {}
        for name, field in [
            ("manifest.json", "manifest"),
            ("workflow.api.json", "api_graph"),
            ("workflow.editable.json", "editable_graph"),
            ("object_info.json", "object_info"),
        ]:
            content = json.dumps(row.get(field, {}), ensure_ascii=False, sort_keys=True).encode()
            record = storage.put(folder + "/" + name, content, "application/json")
            if not storage.verify(record, content):
                raise APIError("DRIVE_VERIFY_FAILED", "工作流保存后校验失败")
            records[field] = public_cloud_record(record)
    return Repository(st).update("workflows", row["id"], {"drive_files": records}, owner)


@router.post("/workflows/import")
def import_workflow(body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    admin(user)
    if len(json.dumps(body)) > 5 * 1024 * 1024:
        raise APIError("WORKFLOW_TOO_LARGE", "工作流 JSON 过大", 413)
    repo, registry = repo_registry(st, user)
    manifest = body.get("manifest") or {}
    body = {
        **body,
        "workflow_key": body.get("workflow_key", manifest.get("workflow_key")),
        "model_id": body.get("model_id", manifest.get("model_id")),
    }
    row = registry.import_workflow(user["id"], body)
    row = cloud_sync_workflow(st, user["id"], row)
    return ok(row, request, 201)


@router.post("/workflows/{workflow_id}/validate")
def validate_workflow(workflow_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    admin(user)
    _, registry = repo_registry(st, user)
    return ok(registry.validate(user["id"], workflow_id), request)


@router.post("/workflows/{workflow_id}/smoke-test")
def smoke_workflow(workflow_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    admin(user)
    repo, registry = repo_registry(st, user)
    row = own(repo, "workflows", workflow_id, user)
    model = next((m for m in registry.models(user["id"]) if m["model_id"] == row["model_id"]), None)
    if not model or not model.get("is_mock"):
        raise APIError(
            "REAL_SMOKE_REQUIRES_REVIEW",
            "真实工作流须先通过来源审查并完成受预算保护的 GPU 冒烟；不能提交客户端伪造证据",
        )
    validate_manifest(row["manifest"], row["api_graph"], row["object_info"])
    params = resolve_parameters(row["manifest"], {})
    graph = bind_parameters(row["manifest"], row["api_graph"], params)
    from .gpu.compute import MockGPUExecutor

    test_job = {
        "id": str(uuid.uuid4()),
        "provider": "mock",
        "snapshot": {"resolved_params": params, "bound_graph": graph},
        "execution_id": str(uuid.uuid4()),
    }
    executor = MockGPUExecutor()
    executor.start({"runtime_name": "mock-static-smoke"}, test_job, test_job["execution_id"])
    result = executor.poll({"runtime_name": "mock-static-smoke"}, test_job)
    if result.get("state") != "completed" or not result.get("outputs"):
        raise APIError("SMOKE_FAILED", "模拟执行冒烟未通过")
    return ok(
        repo.update(
            "workflows", workflow_id, {"smoke_test_passed": True, "smoke_test_kind": "mock"}, user["id"]
        ),
        request,
    )


@router.post("/workflows/{workflow_id}/publish")
def publish_workflow(
    workflow_id: str, body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)
):
    admin(user)
    _, registry = repo_registry(st, user)
    return ok(registry.publish(user["id"], workflow_id, confirmed=body.get("confirmed") is True), request)


@router.post("/workflows/rollback")
def rollback_workflow(body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    admin(user)
    _, registry = repo_registry(st, user)
    return ok(registry.rollback(user["id"], body.get("workflow_key"), body.get("version")), request)


@router.post("/workflows/{workflow_id}/deactivate")
def deactivate_workflow(
    workflow_id: str, body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)
):
    admin(user)
    if not isinstance(body, dict) or body.get("confirmed") is not True:
        raise APIError("CONFIRMATION_REQUIRED", "停用必须明确confirmed")
    _, registry = repo_registry(st, user)
    return ok(registry.deactivate(user["id"], workflow_id), request)


@router.get("/presets")
def presets(
    request: Request,
    workflow_version_id: str | None = None,
    user=Depends(current_user),
    st=Depends(get_store),
):
    rows = Repository(st).list("presets", user["id"])
    return ok(
        [r for r in rows if not workflow_version_id or r.get("workflow_version_id") == workflow_version_id],
        request,
    )


@router.post("/presets")
def save_preset(body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    repo = Repository(st)
    catalog_owner = catalog_owner_for_user(repo, user["id"])
    workflow = repo.get("workflows", body.get("workflow_version_id"), catalog_owner)
    if not workflow or (user.get("role") != "admin" and catalog_owner != user["id"] and workflow.get("state") != "published"):
        raise APIError("NOT_FOUND", "工作流不存在或尚未发布", 404)
    overrides = body.get("overrides", {})
    resolve_parameters(workflow["manifest"], overrides)
    row = repo.create(
        "presets",
        user["id"],
        {
            "name": str(body.get("name", "未命名预设"))[:100],
            "workflow_version_id": workflow["id"],
            "overrides": overrides,
        },
    )
    return ok(row, request, 201)








@router.get("/loras")
def list_loras(request: Request, workflow_key: str | None = None, user=Depends(current_user), st=Depends(get_store)):
    # LoRAs always live in Drive (like the model cache), whatever GPU_STORAGE says about results.
    files, error = [], None
    try:
        with _drive(Repository(st), user) as drive:
            files = drive.list_loras()
    except Exception:  # noqa: BLE001 - Drive down must not hide the curated list
        error = "暂时读不到 Drive 里的 LoRA 文件夹"
    return ok({"curated": lora_registry.curated_for(workflow_key), "files": files, "folder": "AI-Studio/我的文件夹/loras/h3",
               "max_bytes": lora_registry.MAX_BYTES, "error": error}, request)


@router.post("/loras/upload")
def lora_upload(body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    name, size = str(body.get("name") or "").strip(), body.get("size")
    if "/" in name or not lora_registry.is_lora_file(name, size if isinstance(size, int) else None):
        raise APIError("VALIDATION_ERROR", "只接受 1.5GB 以内的 .safetensors 文件")
    origin = request.headers.get("origin") or f"{request.url.scheme}://{request.url.netloc}"
    with _drive(Repository(st), user) as drive:
        return ok({"upload_url": drive.lora_upload_session(name, size, origin)}, request)


@router.post("/jobs", status_code=202)
def create_job(
    body: JobInput,
    request: Request,
    idempotency_key: str | None = Header(default=None),
    user=Depends(current_user),
    st=Depends(get_store),
):
    return ok(public_job(admit_job(st, user, body.model_dump(), idempotency_key)), request, 202)


@router.get("/jobs")
def jobs(request: Request, project_id: str | None = None, user=Depends(current_user), st=Depends(get_store)):
    if project_id:
        own(st, "projects", project_id, user)
    repo = Repository(st)
    rows = repo.list(
        "jobs", user["id"], project_id, include_snapshot=False,
        snapshot_fields=PUBLIC_JOB_SNAPSHOT_FIELDS,
    )
    blocked = repo.protected_archived_jobs(user["id"], rows)
    result = [public_job(j) for j in rows]
    for job in result:
        if job["id"] in blocked:
            job["deletion_blocked"] = True
    return ok(result, request)


def _job_detail(repo, job: dict, owner_id: str, now: float) -> dict:
    job_id = job["id"]
    result = public_job(job, include_runtime_logs=True)
    result["events"] = repo.list("events", owner_id, job_ids=[job_id])[::-1]
    result["logs"] = result["events"]
    result["timings"] = job_timings(job, result["events"], now=now)
    result["timing_details"] = job_timing_details(job, result["events"], now=now)
    allowed={'id','state','attempt','started_at','finished_at','error_code'}
    result['attempts']=sorted([{k:v for k,v in row.items() if k in allowed}
        for row in repo.list("executions", owner_id, job_ids=[job_id])],key=lambda row:row.get('attempt',0))
    return result


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    repo = Repository(st)
    job = own(repo, "jobs", job_id, user)
    now = time.time()
    result = _job_detail(repo, job, user["id"], now)
    prep_id = job.get("prep_job_id")
    if prep_id and prep_id != job_id and not job.get("prep"):
        prep = repo.get("jobs", prep_id, user["id"])
        if prep and (prep.get("prep") or (prep.get("snapshot") or {}).get("prep")):
            result["cache_prep"] = _job_detail(repo, prep, user["id"], now)
    return ok(result, request)


@router.get("/jobs/{job_id}/events")
def job_events(job_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    repo = Repository(st)
    own(repo, "jobs", job_id, user)
    return ok(repo.list("events", user["id"], job_ids=[job_id])[::-1], request)


class BatchDeleteJobsInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    job_ids: list[str] = Field(min_length=1, max_length=200)
    delete_outputs: bool = False

    @field_validator("job_ids")
    @classmethod
    def unique_job_ids(cls, values):
        ids = [value.strip() for value in values]
        if not all(ids) or len(set(ids)) != len(ids):
            raise ValueError("任务 ID 不可为空或重复")
        return ids


def _delete_jobs(repo, owner_id, job_ids, delete_outputs):
    assets = repo.delete_jobs(owner_id, job_ids, delete_outputs=delete_outputs)
    for asset in assets:
        try:
            delete_asset_file(asset)
        except (OSError, ValueError, RuntimeError) as exc:
            # The transaction is committed. One unavailable cache file must not
            # stop cleanup of the rest or prompt the user to resubmit the delete.
            logging.getLogger("studio.api").warning(
                "Local asset cleanup failed asset_id=%s error=%s", asset["id"], type(exc).__name__,
            )
    return {"deleted_output_ids": [asset["id"] for asset in assets], "deleted_output_count": len(assets)}


@router.delete("/jobs/{job_id}")
def delete_job(
    job_id: str, request: Request, delete_outputs: bool = False, user=Depends(current_user), st=Depends(get_store),
):
    repo = Repository(st)
    outputs = _delete_jobs(repo, user["id"], [job_id], delete_outputs)
    return ok({"deleted": True, "job_id": job_id, **outputs}, request)


@router.post("/jobs/batch-delete")
def batch_delete_jobs(
    body: BatchDeleteJobsInput, request: Request, user=Depends(current_user), st=Depends(get_store),
):
    outputs = _delete_jobs(Repository(st), user["id"], body.job_ids, body.delete_outputs)
    return ok({"deleted_ids": body.job_ids, "deleted_count": len(body.job_ids), **outputs}, request)


class JobArchiveInput(BaseModel):
    archived: bool = Field(strict=True)


@router.patch("/jobs/{job_id}/archive")
def archive_job(job_id: str, body: JobArchiveInput, request: Request, user=Depends(current_user), st=Depends(get_store)):
    repo = Repository(st)
    own(repo, "jobs", job_id, user)
    try:
        job = repo.set_job_archived(job_id, user["id"], body.archived)
    except KeyError as exc:
        raise APIError("NOT_FOUND", "任务不存在或不属于当前用户", 404) from exc
    except ValueError as exc:
        raise APIError("JOB_ACTIVE", str(exc), 409) from exc
    return ok(public_job(job), request)


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    own(Repository(st), "jobs", job_id, user)
    return ok(public_job(Scheduler(st).cancel(user["id"], job_id)), request)


@router.post("/jobs/{job_id}/retry")
def retry_job(
    job_id: str,
    request: Request,
    body: dict | None = Body(default=None),
    user=Depends(current_user),
    st=Depends(get_store),
):
    original = own(Repository(st), "jobs", job_id, user)
    if original["state"] not in {"failed", "cancelled", "completed"}:
        raise APIError("JOB_ACTIVE", "原任务尚未结束，不能重复提交")
    key = request.headers.get("Idempotency-Key")
    if not key:
        raise APIError("IDEMPOTENCY_REQUIRED", "再次生成需提供新的幂等键")
    raw=copy.deepcopy(original.get('request_body') or {})
    if raw.get('kind') or any((original.get('snapshot') or {}).get(flag) or original.get(flag) for flag in ('system_smoke','workflow_smoke','prep')):
        raise APIError('SPECIAL_JOB_RETRY_REQUIRED','诊断或预热任务需回到对应入口重新确认',409)
    if original.get('resolved_seed') is not None:
        raw.setdefault('params',{})['seed']=original['resolved_seed']
    if isinstance(body, dict) and "execution_policy" in body and body["execution_policy"] is not None:
        raw['execution_policy'] = merge_retry_policy(original, body["execution_policy"])
    raw['retry_of']=original['id']
    return ok(public_job(admit_job(st, user, raw, key)), request, 202)


@router.post('/jobs/{job_id}/attempts')
def retry_attempt(
    job_id: str,
    request: Request,
    body: dict | None = Body(default=None),
    user=Depends(current_user),
    st=Depends(get_store),
):
    repo = Repository(st)
    key = request.headers.get("Idempotency-Key")
    override_policy = (
        body["execution_policy"]
        if isinstance(body, dict) and "execution_policy" in body and body["execution_policy"] is not None
        else None
    )
    original = own(repo, "jobs", job_id, user)
    if key and key in (original.get("attempt_retry_keys") or []):
        return ok(public_job(original), request, 202)
    try:
        prepared_inputs = repo.prepare_retry_attempt(original, key)
        # Bootstrap shared catalog before acquiring admission_lock to preserve dispatch->admission lock order.
        Registry(repo).bootstrap(catalog_owner_for_user(repo, user["id"]))
        policy = merge_retry_policy(original, override_policy) if override_policy is not None else {
            "provider": original.get("provider"), "account_id": original.get("requested_account_id")
        }
        samples = sample_shared_balances(repo, user, policy, original)
        with st.admission_lock() as acquired:
            if not acquired:
                raise APIError("SCHEDULER_BUSY", "请沿用幂等键稍后重试", 503, True)
            original = own(repo, "jobs", job_id, user)
            if key in (original.get("attempt_retry_keys") or []):
                return ok(public_job(original), request, 202)
            policy_update = validate_retry_compute(repo, user, original, execution_policy=override_policy, samples=samples)
            job = repo.retry_attempt(
                job_id, user["id"], key, policy_update=policy_update, prepared_inputs=prepared_inputs,
            )
    except ValueError as exc:
        raise APIError("ATTEMPT_RETRY_REJECTED", str(exc), 409) from exc
    return ok(public_job(job), request, 202)


@router.get('/jobs/{job_id}/attempts')
def job_attempts(job_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    repo=Repository(st)
    own(repo,'jobs',job_id,user)
    allowed={'id','job_id','state','attempt','started_at','finished_at','error_code','created_at'}
    rows=[{k:v for k,v in row.items() if k in allowed} for row in repo.list("executions", user["id"], job_ids=[job_id])]
    return ok(sorted(rows,key=lambda row:row.get('attempt',0)),request)


@router.get("/jobs/{job_id}/outputs")
def outputs(job_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    job = own(Repository(st), "jobs", job_id, user)
    rows = (st.get("assets", aid, user["id"]) for aid in job.get("output_asset_ids", []))
    return ok([public_asset(a) for a in rows if a is not None], request)


@router.get("/gallery")
def gallery(
    request: Request, project_id: str | None = None, user=Depends(current_user), st=Depends(get_store)
):
    if project_id:
        own(st, "projects", project_id, user)
    return ok(
        [
            public_asset(a)
            for a in st.list("assets", user["id"], project_id)
            if a.get("source_job_id") or a.get("gpu_job_id")
        ],
        request,
    )


@app.get("/api/assets")
def reference_assets(request: Request, project_id: str, user=Depends(current_user), st=Depends(get_store)):
    own(st, "projects", project_id, user)
    rows = [
        public_asset(a)
        for a in st.list("assets", user["id"], project_id)
        if not a.get("mock")
        and not (a.get("metadata") or {}).get("mock")
        and str(a.get("mime", "")).startswith(("image/", "video/", "audio/"))
    ]
    return ok(rows, request)


@app.post("/api/assets")
async def upload_asset(
    request: Request,
    project_id: str = Form(...),
    file: UploadFile = File(...),
    user=Depends(current_user),
    st=Depends(get_store),
):
    await run_in_threadpool(own, st, "projects", project_id, user)
    asset = await run_in_threadpool(
        save_asset_stream, st, user["id"], project_id, file.file, file.filename or "upload.bin"
    )
    return ok(public_asset(asset), request, 201)


@app.head("/api/assets/{asset_id}/download")
@app.head("/api/assets/{asset_id}/preview")
@app.head("/api/assets/{asset_id}/content")
@app.get("/api/assets/{asset_id}/content")
@app.get("/api/assets/{asset_id}/download")
@app.get("/api/assets/{asset_id}/preview")
def download_asset(asset_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    return deliver_asset(st, own(st, "assets", asset_id, user), request)


@app.get("/api/assets/{asset_id}/thumbnail")
def thumbnail(asset_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    asset = own(st, "assets", asset_id, user)
    if not asset["mime"].startswith("image/"):
        raise APIError("THUMBNAIL_UNAVAILABLE", "非图片素材不提供图片缩略图", 404)
    etag = f'"{asset.get("sha256") or asset["id"]}-480"'
    headers = asset_cache_headers(etag)
    if etag_matches(request, etag):
        return Response(status_code=304, headers=headers)
    return FileResponse(ensure_thumbnail(asset, repo=Repository(st)), media_type="image/webp", headers=headers)


@app.patch("/api/assets/{asset_id}")
def favorite_asset(
    asset_id: str, body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)
):
    asset = own(st, "assets", asset_id, user)
    if not isinstance(body, dict):
        raise APIError("VALIDATION_ERROR", "请求体无效")
    patch: dict = {}
    if "favorite" in body:
        if not isinstance(body.get("favorite"), bool):
            raise APIError("VALIDATION_ERROR", "favorite必须为布尔值")
        patch["favorite"] = body["favorite"]
    if "filename" in body:
        if not isinstance(body.get("filename"), str):
            raise APIError("VALIDATION_ERROR", "filename必须为字符串")
        try:
            patch["filename"] = sanitize_asset_filename(
                body["filename"], str(asset.get("filename") or ""), str(asset.get("mime") or "")
            )
        except ValueError as exc:
            raise APIError("VALIDATION_ERROR", str(exc)) from exc
    if not patch:
        raise APIError("VALIDATION_ERROR", "favorite必须为布尔值")
    return ok(public_asset(st.update("assets", asset_id, patch, user["id"])), request)


@app.post("/api/assets/batch-delete")
def batch_delete_assets(
    body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)
):
    raw_ids = body.get("asset_ids") if isinstance(body, dict) else None
    if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 200:
        raise APIError("VALIDATION_ERROR", "请提供 1 到 200 个待删除素材 ID")
    unique_ids: list[str] = []
    seen: set[str] = set()
    for item in raw_ids:
        if not isinstance(item, str) or not item.strip():
            raise APIError("VALIDATION_ERROR", "素材 ID 无效")
        aid = item.strip()
        if aid not in seen:
            seen.add(aid)
            unique_ids.append(aid)
    assets = [own(st, "assets", aid, user) for aid in unique_ids]
    for asset in assets:
        delete_asset_file(asset)
        st.delete("assets", asset["id"], user["id"])
    return ok({"deleted_ids": unique_ids, "deleted_count": len(unique_ids)}, request)


@app.delete("/api/assets/{asset_id}")
def delete_asset(asset_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    asset = own(st, "assets", asset_id, user)
    delete_asset_file(asset)
    st.delete("assets", asset_id, user["id"])
    return ok({"deleted": True}, request)


@router.patch("/admin/compute/budget")
def set_global_budget(body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    admin(user)
    from .gpu.budgets import save_global

    return ok(save_global(st, body), request)


@router.post("/accounts/{account_id}/balance")
def refresh_balance(account_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    admin(user)
    from .gpu import ccu
    from .gpu.accounts import AccountService

    repo = Repository(st)
    account = AccountService(repo, user["id"]).require(account_id)
    if (account.get("provider") not in (None, "colab", "google") or account.get("is_mock")
            or account.get("enabled") is False or account.get("disabled") or account.get("disconnecting")):
        raise APIError("ACCOUNT_UNAVAILABLE", "账号当前不可采集", 409)
    if not ccu.sampling_enabled():
        raise APIError("SAMPLING_DISABLED", "余额采集已关闭或处于离线模式", 409)
    state = ccu.tick_ccu(repo, target=account_id)
    if state.get("busy") or state.get("cooldown"):
        raise APIError("RATE_LIMITED", "采集中或刚刚采集过，请在 45 秒后重试", 429)
    if state.get("write_failed"):
        raise APIError("CCU_WRITE_FAILED", "余额保存失败", 503)
    return ok(ccu.snapshot_view(state["snapshots"].get(account_id, {}), time.time()), request)


@router.get("/usage")
def get_usage(request: Request, user=Depends(current_user), st=Depends(get_store)):
    return ok(usage(st, user["id"], is_admin=(user.get("role") == "admin")), request)


@router.get("/settings")
def get_settings(request: Request, user=Depends(current_user), st=Depends(get_store)):
    from .gpu.accounts import AccountService
    from .gpu.cache_gc import read_storage_status
    from .gpu.google import GoogleService

    cfg = GpuConfig.from_env()
    repo = Repository(st)
    is_admin_user = user.get("role") == "admin"
    user_policy = effective_compute_policy(st, user["id"], cfg)
    if is_admin_user:
        with GoogleService(repo, user["id"]) as google:
            google_status = google.status()
    else:
        assigned = AccountService.list_for_member(repo, user["id"])
        google_status = {
            "colab": {
                "connected": any(a.get("authorization", {}).get("colab", {}).get("connected") for a in assigned),
                "configured": bool(assigned),
            },
            "drive": {
                "connected": any(a.get("authorization", {}).get("drive", {}).get("connected") for a in assigned),
                "configured": bool(assigned),
            },
        }
    return ok(
        {
            "offline_mode": os.getenv("STUDIO_OFFLINE_TEST") == "1",
            "provider_default": "mock",
            "real_enabled": bool(cfg.real_enabled and user_policy["allow_real_gpu"]),
            "server_real_enabled": cfg.real_enabled,
            "allow_real_gpu": user_policy["allow_real_gpu"],
            "role": user.get("role", "user"),
            "is_super_admin": is_admin_user,
            "effective_limits": user_policy,
            "google": google_status,
            "budget": usage(st, user["id"], is_admin=is_admin_user),
            "storage": os.getenv("GPU_STORAGE", "local"),
            "storage_status": read_storage_status(is_admin=is_admin_user and user_policy["is_super_admin"]),
            "independent": True,
        },
        request,
    )


@router.get("/compute/specs")
def compute_specs(
    request: Request,
    provider: str = "mock",
    account_id: str | None = None,
    user=Depends(current_user),
    st=Depends(get_store),
):
    if provider == "mock":
        return ok(MockColabProvider().list_specs(), request)
    if provider != "colab":
        raise APIError("PROVIDER_INVALID", "不支持该 Provider")
    if os.getenv("STUDIO_OFFLINE_TEST") == "1":
        raise APIError("OFFLINE_MODE", "站点处于离线测试模式，不能连接 Colab。可改查模拟 GPU。", status=409)
    cfg = GpuConfig.from_env()
    if not cfg.real_enabled:
        raise APIError("REAL_GPU_DISABLED", "真实 GPU 未启用，不能连接 Colab。可改查模拟 GPU。", status=409)
    repo = Repository(st)
    user_policy = effective_compute_policy(repo, user["id"], cfg)
    if not user_policy["allow_real_gpu"]:
        raise APIError("REAL_GPU_FORBIDDEN", "管理员未向当前用户开放真实 GPU 算力权限", status=403)
    target_account_id = account_id or None
    if target_account_id:
        _require_account(repo, user["id"], target_account_id, require_allocation=False)
    elif user_policy["is_registered"] and not user_policy["is_super_admin"]:
        from .gpu.accounts import AccountService

        assigned = [
            a for a in AccountService.list_for_member(repo, user["id"])
            if a.get("authorization", {}).get("colab", {}).get("connected")
        ]
        if not assigned:
            raise APIError("ACCOUNT_UNAVAILABLE", "当前用户尚未分配已连接的 Google Colab 账号", status=409)
        target_account_id = assigned[0]["account_id"]
    from .gpu.colab import GoogleColabProvider

    try:
        with managed(GoogleColabProvider(repo, user["id"], account_id=target_account_id)) as provider:
            return ok(provider.list_specs(), request)
    except APIError:
        raise
    except Exception as exc:
        raise APIError("COLAB_CHECK_FAILED", f"检查 Colab GPU 失败：{str(exc)[:160]}", status=502, retryable=True) from exc


@router.get("/compute/subscription")
def subscription(
    request: Request,
    account_id: str | None = None,
    user=Depends(current_user),
    st=Depends(get_store),
):
    admin(user)
    from .gpu.colab import GoogleColabProvider

    repo = Repository(st)
    _require_account(repo, user["id"], account_id, require_allocation=False)
    with managed(GoogleColabProvider(repo, user["id"], account_id=account_id or None)) as provider:
        return ok(provider.subscription(), request)


@router.post("/compute/stop")
def stop_own_compute(request: Request, user=Depends(current_user), st=Depends(get_store)):
    return ok(Scheduler(st).stop(user["id"]), request)


@router.post("/admin/compute/stop")
def emergency_stop(
    request: Request,
    body: dict | None = None,
    user=Depends(current_user),
    st=Depends(get_store),
):
    admin(user)
    scheduler = Scheduler(st)
    if isinstance(body, dict) and body.get("all_users") is True:
        repo = Repository(st)
        owners = {row["owner_id"] for kind in ("jobs", "instances") for row in repo.list(kind) if row.get("owner_id")}
        results = [scheduler.stop(owner) for owner in sorted(owners)]
        return ok({
            "scope": "all_users",
            "cancelled": sum(row["cancelled"] for row in results),
            "instances_stopping": sum(row["instances_stopping"] for row in results),
        }, request)
    return ok(scheduler.stop(user["id"]), request)


@router.post("/auth/google/start")
def google_start(body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    admin(user)
    from .gpu.google import GoogleService

    with GoogleService(Repository(st), user["id"]) as google:
        result = google.start(body.get("purpose"))
    return ok({"authorization_url": result["authorization_url"]}, request)


@router.get("/auth/google/callback")
def google_callback(code: str, state: str, st=Depends(get_store)):
    from .gpu.google import GoogleService

    with GoogleService(Repository(st), None) as google:
        google.callback(code, state)
    return RedirectResponse("/?google=connected#google-accounts", status_code=303)


@router.post("/auth/google/disconnect")
def google_disconnect(body: dict, request: Request, user=Depends(current_user), st=Depends(get_store)):
    admin(user)
    from .gpu.accounts import AccountService
    from .gpu.google import GoogleService

    repo = Repository(st)
    owner = user["id"]
    with st.admission_lock() as acquired:
        if not acquired:
            raise APIError("ACCOUNT_BUSY", "算力账号正在更新，请稍后重试", 503, True)
        AccountService(repo, owner).require_no_active_resources(AccountService.default_account_id(owner), include_unscoped=True)
        with GoogleService(repo, owner) as google:
            return ok(google.disconnect(body.get("purpose")), request)


# White-listed Agent API: it is not a shell and has no budget or compute-create tool.
AGENT_TOOLS = {
    "workflow.list",
    "workflow.import_draft",
    "workflow.validate",
    "model.list",
    "model.inspect",
    "model.register_draft",
    "job.create",
    "job.get",
    "job.cancel",
    "job.list_logs_redacted",
    "storage.list_project_files",
    "usage.inspect",
}
_CATALOG_AGENT_TOOLS = {"model.register_draft", "workflow.import_draft", "workflow.validate"}


def allowed_agent_tools(user):
    if user["id"] == "owner" and user["role"] in {"admin", "agent"}:
        return AGENT_TOOLS
    return AGENT_TOOLS - _CATALOG_AGENT_TOOLS


def agent_user(request):
    supplied = request.headers.get("Authorization", "").removeprefix("Bearer ")
    expected = os.getenv("GPU_AGENT_TOKEN", "")
    owner = os.getenv("GPU_AGENT_OWNER_ID", "")
    if expected and owner and supplied and secrets.compare_digest(supplied, expected):
        row = get_user_row(get_store(request), owner)
        if (row and row.get("enabled") is False) or (not row and owner.startswith("user-")):
            raise APIError("FORBIDDEN", "Agent 所绑定的用户不可用", 403)
        return {"id": owner, "role": "agent"}
    return current_user(request)


@router.get("/agent/tools")
def agent_tools(request: Request):
    return ok(sorted(allowed_agent_tools(agent_user(request))), request)


@router.post("/agent/invoke")
def agent_invoke(body: dict, request: Request, st=Depends(get_store)):
    user = agent_user(request)
    tool, args = body.get("tool"), body.get("arguments", {})
    if tool not in allowed_agent_tools(user) or not isinstance(args, dict):
        raise APIError("TOOL_FORBIDDEN", "Agent 不具备该工具权限；预算、发布与直接开机不可绕过", 403)
    repo, registry = repo_registry(st, user)
    if tool == "usage.inspect":
        result = usage(st, user["id"], is_admin=(user.get("role") == "admin"))
    elif tool in {"workflow.list", "model.list"}:
        catalog_owner = catalog_owner_for_user(repo, user["id"])
        result = registry.workflows(catalog_owner) if tool == "workflow.list" else registry.models(catalog_owner)
        if user["id"] != "owner":
            result = [row for row in result if row.get("state") == "published"] if tool == "workflow.list" else [
                row for row in result if row.get("enabled")
            ]
    elif tool == "model.inspect":
        catalog_owner = catalog_owner_for_user(repo, user["id"])
        result = next(
            (m for m in registry.models(catalog_owner)
             if m["model_id"] == args.get("model_id") and (user["id"] == "owner" or m.get("enabled"))),
            None,
        )
    elif tool == "model.register_draft":
        if not args.get("model_id"):
            raise APIError("MODEL_INVALID", "缺少模型 ID")
        result = repo.create(
            "models",
            user["id"],
            {
                k: v
                for k, v in args.items()
                if k in {"model_id", "display_name", "source", "revision", "license", "resource_profile"}
            }
            | {"enabled": False, "is_mock": False, "disabled_reason": "待管理员审查"},
        )
    elif tool == "workflow.import_draft":
        result = registry.import_workflow(user["id"], args)
    elif tool == "workflow.validate":
        result = registry.validate(user["id"], args.get("id"))
    elif tool == "job.create":
        key = args.pop("idempotency_key", None)
        result = public_job(admit_job(st, user, JobInput(**args).model_dump(), key))
    elif tool in {"job.get", "job.cancel", "job.list_logs_redacted"}:
        job = own(repo, "jobs", args.get("id"), user)
        if tool == "job.cancel":
            job = Scheduler(st).cancel(user["id"], job["id"])
        result = (
            repo.list("events", user["id"], job_ids=[job["id"]])
            if tool.endswith("redacted")
            else public_job(job)
        )
    elif tool == "storage.list_project_files":
        own(st, "projects", args.get("project_id"), user)
        result = [public_asset(a) for a in st.list("assets", user["id"], args["project_id"])]
    else:
        raise APIError("TOOL_FORBIDDEN", "工具不可用", 403)
    return ok(result, request)


if os.getenv("STUDIO_ATELIER_ENABLED", "0").strip().lower() in {"1", "true"}:
    app.include_router(atelier_router)
app.include_router(share_router)
app.include_router(user_router)
app.include_router(account_router)
app.include_router(instance_router)
app.include_router(history_router)
app.include_router(compute_router)
app.include_router(review_router)
app.include_router(oauth_config_router)


@app.exception_handler(GoogleError)
async def google_error(request, exc):
    return error_response(request, APIError("GOOGLE_REQUEST_FAILED", str(exc)[:250], 422))


router.include_router(build_batch_router(JobInput, admit_job, public_job))
app.include_router(router, prefix="/api/gpu")
# Keep /api/jobs stable across provider changes.
app.include_router(router, prefix="/api", include_in_schema=False)

# Same-origin production PWA. The API always registers before the SPA fallback.

_static_root = Path(__file__).resolve().parents[2] / "web" / "dist"
if not _static_root.exists():
    _static_root = Path(__file__).resolve().parents[3] / "web" / "dist"
app.state.web_root = _static_root
if _static_root.exists():
    if (_static_root / "assets").exists():
        app.mount("/assets", StaticFiles(directory=_static_root / "assets"), name="web-assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        if path.startswith("api/"):
            raise APIError("NOT_FOUND", "接口不存在", 404)
        target = (_static_root / path).resolve()
        if path and target.is_relative_to(_static_root.resolve()) and target.is_file():
            return FileResponse(target)
        return FileResponse(_static_root / "index.html", headers={"Cache-Control": "no-cache"})
