"""HTTP boundary for owner-scoped GPU instances and the controlled workbench."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .common import APIError, current_user, ok, super_admin
from .gpu.instances import (
    MAX_BOOT_RETRIES,
    AllocationError,
    BudgetError,
    InstanceConflict,
    InstanceServiceError,
)
from .gpu.sharing import evaluate_shared_access, queue_depth
from .gpu.workbench import WorkbenchError
from .presenters import public_job

router = APIRouter(prefix="/api/gpu")


class RetentionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # ``retention_mode`` is the v0.2 client spelling; ``mode`` remains a
    # compatibility alias used by the first offline API clients.
    mode: Literal["save", "smart", "retain"] | None = None
    retention_mode: Literal["save", "smart", "retain"] | None = None
    idle_minutes: int = Field(default=0, ge=0, le=30)
    key: str | None = Field(default=None, min_length=1, max_length=200)
    expected_version: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def has_mode(self):
        if not self.mode and not self.retention_mode:
            raise ValueError("retention_mode不能为空")
        if self.mode and self.retention_mode and self.mode != self.retention_mode:
            raise ValueError("mode与retention_mode不能冲突")
        return self


class StopInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str | None = Field(default=None, min_length=1, max_length=200)
    confirmed: bool = Field(strict=True)
    stop_mode: Literal["graceful", "force"] = "graceful"
    force_interrupt_active_job: bool = Field(False, strict=True)


class SharedInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str | None = Field(None, min_length=1, max_length=200)
    expected_version: int | None = Field(None, ge=0)


class SharingInput(SharedInput):
    sharing_scope: Literal["all_enabled", "account_assigned", "selected_users"]
    shared_user_ids: list[str] = Field(default_factory=list)


class WarmupInput(SharedInput):
    warmup_mode: Literal["all_published", "selected"] = "selected"
    warmup_workflows: list[str] = Field(default_factory=list)


class KeepaliveInput(SharedInput):
    keepalive_mode: Literal["timed", "unlimited"] = "timed"
    keepalive_minutes: int | None = Field(None, ge=30, le=720)
    extend_minutes: int | None = Field(None, ge=30, le=360)


class GpuSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    variant: Literal["VARIANT_GPU"] = "VARIANT_GPU"
    accelerator: Literal["T4", "L4", "A100", "G4", "H100"]
    shape: Literal["SHAPE_STANDARD", "SHAPE_HIGHMEM"] = "SHAPE_STANDARD"


class SharedCreateInput(SharingInput):
    boot_retries: int = Field(0, strict=True, ge=-1, le=MAX_BOOT_RETRIES)
    retry_of: str | None = Field(None, min_length=1, max_length=64)
    sharing_scope: Literal["all_enabled", "account_assigned", "selected_users"] = "all_enabled"
    provider: Literal["colab", "mock"] = "colab"
    account_id: str | None = Field(None, min_length=1, max_length=64)
    gpu_selection: Literal["auto", "specific"] = "auto"
    requested_spec: GpuSpec | None = None
    keepalive_mode: Literal["timed", "unlimited"] = "timed"
    keepalive_minutes: int | None = Field(None, ge=30, le=720)
    warmup_mode: Literal["all_published", "selected", "none"] = "all_published"
    warmup_workflows: list[str] = Field(default_factory=list)
    instance_label: str | None = Field(None, max_length=64)


class HideSharedHistoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instance_ids: list[str] = Field(min_length=1, max_length=500)
    confirmed: bool = Field(strict=True)


class WorkbenchActionInput(BaseModel):
    model_config = ConfigDict(extra="allow")
    action: str = Field(min_length=1, max_length=64)
    key: str | None = Field(default=None, max_length=200)


_PUBLIC_SECRET_NAMES = {
    "handle",
    "runtime_handle",
    "connectioninfo",
    "connection_info",
    "connection_token",
    "access_token",
    "refresh_token",
    "token",
    "secret",
    "password",
    "cookie",
    "authorization",
    "signed_url",
    "runtime_name",
}


def _safe_public(value: Any):
    """Remove credential-bearing fields even if a service.public implementation errs."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            normalized = str(key).lower()
            if normalized in _PUBLIC_SECRET_NAMES or any(
                marker in normalized for marker in ("token", "secret", "password", "authorization", "cookie")
            ):
                continue
            result[key] = _safe_public(item)
        return result
    if isinstance(value, list):
        return [_safe_public(item) for item in value]
    return value


def _service(request: Request):
    return request.app.state.instance_service


def _repo(request: Request):
    return request.app.state.repo


def _domain_error(exc):
    if isinstance(exc, InstanceConflict):
        if str(exc).startswith(("SHARED_INSTANCE_", "USE_SHARED_")):
            messages = {
                "SHARED_INSTANCE_LIMIT_REACHED": "已达到共享机器或并发实例上限，请先释放空闲机器。",
                "SHARED_INSTANCE_DRAINING": "共享机正在排空，暂时不能修改或接收新任务。",
                "SHARED_INSTANCE_BUSY_CONFIRM_REQUIRED": "共享机仍有任务运行，请明确确认是否中断任务。",
                "USE_SHARED_KEEPALIVE_API": "请通过共享机保活设置调整时长。",
            }
            return APIError(str(exc), messages.get(str(exc), "共享机状态已变化，请刷新后重试。"), 409)
        if "idempotency key" in str(exc):
            return APIError("IDEMPOTENCY_CONFLICT", "幂等键与已有请求冲突", 409)
        return APIError("INSTANCE_CONFLICT", str(exc), 409, True)
    if isinstance(exc, BudgetError):
        return APIError("BUDGET_REJECTED", str(exc), 409)
    if isinstance(exc, AllocationError):
        return APIError("INSTANCE_OPERATION_REJECTED", str(exc), 422)
    if isinstance(exc, KeyError):
        return APIError("NOT_FOUND", "实例不存在或不属于当前用户", 404)
    if isinstance(exc, InstanceServiceError):
        return APIError("INSTANCE_OPERATION_FAILED", str(exc), 503, True)
    return None


def _instance(service, instance_id: str, user, *, manage=True):
    owner = user["id"]
    try:
        row = service.get(owner, instance_id)
        if not row and owner != "owner":
            candidate = service.get("owner", instance_id)
            if candidate and candidate.get("is_shared") and evaluate_shared_access(service.repo, owner, candidate).can_use:
                row = candidate
    except (InstanceServiceError, KeyError) as exc:
        raise _domain_error(exc) from exc
    if not row:
        raise APIError("NOT_FOUND", "实例不存在或不属于当前用户", 404)
    if manage and row.get("is_shared"):
        super_admin(user)
    return row


def _public(service, row, viewer=None):
    if row.get("is_shared"):
        jobs = service.repo.list("jobs", states={"queued", "validating", "waiting_for_capacity"}, include_snapshot=False)
        try:
            return _safe_public(service.public_for_viewer(row, viewer or "owner", queue_depth=queue_depth(jobs, row["id"])))
        except KeyError as exc:
            raise _domain_error(exc) from exc
    return _safe_public(dict(service.public(row), is_shared=False, can_manage=True))


def _related(request: Request, instance_id: str, owner: str):
    instance = _service(request).get("owner", instance_id)
    shared = instance and instance.get("is_shared")
    scope = None if shared and owner == "owner" else owner
    jobs = [row for row in _repo(request).list("jobs", scope) if row.get("instance_id") == instance_id]
    if shared and owner != "owner":
        return jobs, []
    try:
        events = _service(request).events(owner, instance_id)
    except (InstanceServiceError, KeyError) as exc:
        raise _domain_error(exc) from exc
    return jobs, events


def _public_job_item(job: dict):
    return _safe_public(public_job(job))


def _manage(request, user, body, method, instance_id=None, status=202):
    service = _service(request)
    if instance_id:
        if not _instance(service, instance_id, user).get("is_shared"):
            raise APIError("NOT_FOUND", "共享机不存在", 404)
    else:
        super_admin(user)
    header = request.headers.get("Idempotency-Key")
    key = header or body.key
    if header and body.key and header != body.key:
        raise APIError("IDEMPOTENCY_CONFLICT", "幂等键冲突", 409)
    if not key or not key.strip() or len(key) > 200:
        raise APIError("IDEMPOTENCY_REQUIRED", "必须提供幂等键", 422)
    extra = {}
    if method == "create_shared":
        from .admission import _google_status
        from .gpu.registry import Registry

        if body.provider == "colab":
            if not service.config.real_enabled:
                raise APIError("REAL_GPU_DISABLED", "真实 GPU 未启用", 403)
            extra["verified_accounts"] = [
                aid for a in service.repo.list("accounts", "owner")
                if a.get("provider") != "mock" and not a.get("removed")
                and (aid := a.get("account_id") or a["id"])
                and body.account_id in (None, aid) and _google_status(service.repo, "owner", aid)["colab"]["connected"]
            ]

        Registry(service.repo).bootstrap("owner")
    try:
        args = [instance_id] if instance_id else []
        result = getattr(service, method)("owner", *args, key, **extra, **body.model_dump(exclude={"key"}))
    except (InstanceServiceError, KeyError) as exc:
        raise _domain_error(exc) from exc
    return ok(_public(service, result, user), request, status)


@router.post("/instances/shared", status_code=202)
def create_shared(body: SharedCreateInput, request: Request, user=Depends(current_user)):
    return _manage(request, user, body, "create_shared")


@router.post("/instances/shared/history/hide")
def hide_shared_history(body: HideSharedHistoryInput, request: Request, user=Depends(current_user)):
    super_admin(user)
    if not body.confirmed:
        raise APIError("CONFIRM_REQUIRED", "请确认移除共享机器历史", 422)
    try:
        count = _service(request).hide_shared_history(user["id"], body.instance_ids)
    except (InstanceServiceError, KeyError) as exc:
        raise _domain_error(exc) from exc
    return ok({"count": count}, request)


@router.patch("/instances/{instance_id}/sharing")
def sharing(instance_id: str, body: SharingInput, request: Request, user=Depends(current_user)):
    return _manage(request, user, body, "update_sharing", instance_id, 200)


@router.patch("/instances/{instance_id}/keepalive", status_code=202)
def keepalive(instance_id: str, body: KeepaliveInput, request: Request, user=Depends(current_user)):
    return _manage(request, user, body, "update_keepalive", instance_id)


@router.post("/instances/{instance_id}/warmup", status_code=202)
def warmup(instance_id: str, body: WarmupInput, request: Request, user=Depends(current_user)):
    return _manage(request, user, body, "trigger_warmup", instance_id)


@router.get("/lora-download/{execution_id}", include_in_schema=False)
def download_lora(execution_id: str, request: Request):
    from .gpu.drive import open_drive_media
    from .gpu.lora_tickets import redeem

    token = request.headers.get("Authorization", "").removeprefix("Bearer ")
    binding = redeem(_repo(request), execution_id, token) if token else None
    if not binding:
        raise APIError("NOT_FOUND", "下载授权不可用", 404)

    async def stream():
        async with open_drive_media(_repo(request), binding) as (response, _):
            async for chunk in response.aiter_bytes(256*1024):
                yield chunk
    return StreamingResponse(stream(), media_type=binding.mime,
                             headers={"Cache-Control": "no-store", "Content-Length": str(binding.size)})


@router.get("/instances")
def instances(
    request: Request,
    state: str | None = None,
    detail: bool = False,
    user=Depends(current_user),
):
    service = _service(request)
    rows = service.list(user["id"], state=state)
    if user["id"] != "owner":
        rows.extend(row for row in service.list("owner", state=state) if row.get("is_shared")
                    and evaluate_shared_access(service.repo, user["id"], row).can_use)
    result = []
    for row in rows:
        item = _public(service, row, user)
        if detail:
            jobs, events = _related(request, row["id"], user["id"])
            item["jobs"] = [_public_job_item(job) for job in jobs]
            item["events"] = [_safe_public(event) for event in events]
        result.append(item)
    return ok(result, request)


@router.get("/instances/{instance_id}")
def instance_detail(instance_id: str, request: Request, user=Depends(current_user)):
    service = _service(request)
    row = _instance(service, instance_id, user, manage=False)
    jobs, events = _related(request, instance_id, user["id"])
    item = _public(service, row, user)
    item["jobs"] = [_public_job_item(job) for job in jobs]
    item["events"] = [_safe_public(event) for event in events]
    return ok(item, request)


@router.get("/instances/{instance_id}/jobs")
def instance_jobs(instance_id: str, request: Request, user=Depends(current_user)):
    service = _service(request)
    _instance(service, instance_id, user, manage=False)
    jobs, _ = _related(request, instance_id, user["id"])
    return ok([_public_job_item(job) for job in jobs], request)


@router.get("/instances/{instance_id}/events")
def instance_events(instance_id: str, request: Request, user=Depends(current_user)):
    service = _service(request)
    _instance(service, instance_id, user)
    _, events = _related(request, instance_id, user["id"])
    return ok([_safe_public(event) for event in events], request)


@router.patch("/instances/{instance_id}/retention", status_code=202)
def retention(instance_id: str, body: RetentionInput, request: Request, user=Depends(current_user)):
    service = _service(request)
    row = _instance(service, instance_id, user)
    if row.get("is_shared"):
        raise APIError("USE_SHARED_KEEPALIVE_API", "共享机请使用保活接口", 409)
    if row.get("state") in {"deleted", "unknown", "cleanup_pending", "quarantined"}:
        raise APIError("INSTANCE_READ_ONLY", "实例已失效，不能修改保留策略", 409)
    mode = body.mode or body.retention_mode
    key = body.key or request.headers.get("Idempotency-Key")
    if not key:
        raise APIError("IDEMPOTENCY_REQUIRED", "保留策略更新必须提供固定幂等键")

    try:
        value = service.retention(
            user["id"], instance_id, mode, body.idle_minutes, key, expected_version=body.expected_version
        )
    except (InstanceServiceError, KeyError) as exc:
        raise _domain_error(exc) from exc
    return ok(_public(service, value), request, 202)


@router.post("/instances/{instance_id}/stop", status_code=202)
def stop_instance(instance_id: str, body: StopInput, request: Request, user=Depends(current_user)):
    service = _service(request)
    row = _instance(service, instance_id, user)
    if body.confirmed is not True:
        raise APIError("CONFIRMATION_REQUIRED", "停止实例必须明确 confirmed=true", 422)
    key = body.key or request.headers.get("Idempotency-Key")
    if not key:
        raise APIError("IDEMPOTENCY_REQUIRED", "停止实例必须提供固定幂等键")
    if row.get("state") == "deleted":
        return ok({"id": instance_id, "state": "deleted", "operation": "already_deleted"}, request, 202)
    try:
        options = dict(stop_mode=body.stop_mode, force_interrupt_active_job=body.force_interrupt_active_job) if row.get("is_shared") else {}
        value = service.stop(user["id"], instance_id, key, **options)
    except (InstanceServiceError, KeyError) as exc:
        raise _domain_error(exc) from exc
    return ok(_public(service, value), request, 202)


def _workbench(request: Request):
    return request.app.state.workbench_service


@router.get("/instances/{instance_id}/workbench")
def workbench_info(instance_id: str, request: Request, user=Depends(current_user)):
    service = _service(request)
    row = _instance(service, instance_id, user)
    return ok(_workbench(request).describe(user["id"], row), request)


@router.post("/instances/{instance_id}/workbench/actions")
def workbench_action(instance_id: str, body: WorkbenchActionInput, request: Request, user=Depends(current_user)):
    service = _service(request)
    row = _instance(service, instance_id, user)
    payload = body.model_dump(exclude={"action", "key"})
    key = request.headers.get("Idempotency-Key") or body.key
    if body.key and request.headers.get("Idempotency-Key") and body.key != request.headers["Idempotency-Key"]:
        raise APIError("IDEMPOTENCY_CONFLICT", "请求头与正文幂等键不一致", 409)
    try:
        result = _workbench(request).execute(user["id"], row, body.action, payload, key)
    except WorkbenchError as exc:
        raise APIError(exc.code, str(exc), exc.status, exc.retryable) from exc
    return ok(_safe_public(result), request, 202 if body.action in {"set_reviewed_params", "queue_reviewed_workflow", "stop_current_job"} else 200)


@router.get("/workflows/{workflow_key}/preview")
def workflow_graph_preview(
    workflow_key: str,
    request: Request,
    version: str,
    draft: bool = False,
    user=Depends(current_user),
):
    """Owner-scoped offline graph preview; drafts are read-only and never executable."""
    if draft and user.get("role") != "admin":
        raise APIError("FORBIDDEN", "普通用户仅可预览已发布工作流", 403)
    wb = _workbench(request)
    try:
        result = wb.get_reviewed_graph(
            user["id"], {"workflow_key": workflow_key, "workflow_version": version, "allow_draft": draft}
        )
    except WorkbenchError as exc:
        raise APIError(exc.code, str(exc), exc.status, exc.retryable) from exc
    return ok(_safe_public(result), request)


__all__ = ["router", "RetentionInput", "StopInput", "WorkbenchActionInput"]
