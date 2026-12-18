"""Job admission domain service: validate, freeze inputs, estimate and persist."""
import copy
import os
import time

from pydantic import ValidationError

from .common import APIError, own
from .config import settings
from .gpu import ccu
from .gpu import loras as lora_registry
from .gpu.compute import GpuConfig
from .gpu.inputs import resolve_input_images
from .gpu.manifest import bind_parameters, digest, resolve_parameters, validate_manifest
from .gpu.rates import estimate as estimate_units
from .gpu.rates import length_factor, mode_param
from .gpu.registry import Registry
from .gpu.repository import Repository
from .gpu.sharing import (
    actual_spec,
    ccu_depleted,
    compatible_job,
    evaluate_shared_access,
    healthy_account,
    remaining,
    shared_candidates,
)
from .job_schemas import Policy, normalize_policy
from .users import (
    accessible_accounts,
    catalog_owner_for_user,
    credential_owner_for_account,
    drive_account_for_user,
    effective_compute_policy,
    get_user_row,
    resolve_account_for_user,
)


def repo_registry(st, user):
    repo = Repository(st)
    registry = Registry(repo)
    catalog_owner = catalog_owner_for_user(repo, user["id"])
    registry.bootstrap(catalog_owner)
    return repo, registry


def _job_estimate(repo, owner, workflow, policy, cfg, params, *, max_runtime_cap: int | None = None) -> dict:
    """Shown estimate is realistic; budget_units keeps reserving the max-runtime worst case."""
    if policy["provider"] == "mock":
        return {"estimated_units": 0.0, "unit_rate": cfg.unit_rate}
    runtime_limit = cfg.max_runtime_minutes if max_runtime_cap is None else min(max_runtime_cap, cfg.max_runtime_minutes)
    cap = min(policy["max_runtime_minutes"], runtime_limit)
    manifest = workflow["manifest"]
    picked = mode_param(manifest)
    mode = params.get(picked[0]) if picked else None
    effective_spec = policy.get("requested_spec") or manifest.get("compute_spec")
    units, rate = estimate_units(repo, owner, workflow["workflow_key"], manifest, effective_spec, cap, mode=mode)
    units = round(min(units * length_factor(manifest, params), cap * rate), 3)
    return {"estimated_units": units, "unit_rate": rate, "budget_units": cap * cfg.unit_rate}


def _resource(repo, kind, resource_id, user, code, message):
    """Read a v0.2 resource through the owner-scoped Repository boundary."""
    value = repo.get(kind, resource_id, user["id"])
    if not value:
        raise APIError(code, message, 404)
    return value


def _account_is_usable(account: dict, *, provider: str = "colab") -> bool:
    status = str(account.get("status", account.get("state", "connected"))).lower()
    return (
        (provider == "mock" or (account.get("provider") != "mock" and not account.get("is_mock")))
        and account.get("enabled", True) is not False
        and account.get("disabled", False) is not True
        and account.get("allow_allocation", True) is not False
        and status not in {"disabled", "needs_reauth", "error", "revoked"}
        and account.get("authorized", account.get("connected", True)) is not False
    )


def _candidate(user, policy, job):
    return dict(job or {}, owner_id=user["id"], execution_policy=policy, provider=policy["provider"],
                requested_instance_id=policy.get("instance_id"), requested_account_id=policy.get("account_id"),
                requested_spec=policy.get("requested_spec"))


def sample_shared_balances(repo, user, policy, job):
    """Do all best-effort network sampling before taking the admission lock."""
    cfg = GpuConfig.from_env()
    if (policy.get("provider") != "colab" or not cfg.real_enabled
            or not effective_compute_policy(repo, user["id"], cfg)["allow_real_gpu"]):
        return {}
    idle, waiting = shared_candidates(repo, _candidate(user, policy, job), time.time(), cfg)
    samples = {}
    for inst in idle + waiting:
        aid = inst["account_id"]
        if aid not in samples and _google_status(repo, "owner", aid)["colab"]["connected"]:
            samples[aid] = ccu.maybe_sample_balance(repo, "owner", aid)
    return samples


def _check_lora_origin(shared, snapshot):
    if shared and snapshot.get("lora_files") and not settings.site_url.startswith("https://"):
        raise APIError("SHARED_LORA_HTTPS_REQUIRED", "共享机加载自定义 LoRA 需要管理员配置 HTTPS SITE_URL", 409)


def _validate_allocation(repo, user, policy: dict, *, job=None, shared=None, samples=None) -> dict:
    """Validate explicit account/instance requests without cross-identity fallback."""
    checked = dict(policy)
    user_policy = effective_compute_policy(repo, user["id"])
    if checked["provider"] == "colab" and not user_policy["allow_real_gpu"]:
        raise APIError("REAL_GPU_FORBIDDEN", "管理员未向当前用户开放真实 GPU 算力权限", 403)
    account = None
    if checked.get("account_id"):
        account = (
            repo.get("accounts", checked["account_id"], user["id"])
            if checked["provider"] == "mock"
            else resolve_account_for_user(repo, user["id"], checked["account_id"])
        )
        if not account:
            raise APIError("ACCOUNT_NOT_FOUND", "指定的 Google 账号不存在或未分配给当前用户", 404)
        if not _account_is_usable(account, provider=checked["provider"]):
            raise APIError("ACCOUNT_UNAVAILABLE", "指定账号已停用、未授权或不允许自动分配", 409)

    candidate = _candidate(user, checked, job)
    cfg = GpuConfig.from_env()
    targets = []
    if checked.get("instance_id"):
        instance = repo.get("instances", checked["instance_id"], "owner")
        if instance and instance.get("is_shared"):
            if not evaluate_shared_access(repo, user["id"], instance).can_use:
                raise APIError("NOT_FOUND", "实例不存在", 404)
            if instance["state"] == "draining" or remaining(instance, time.time()) <= 0:
                raise APIError("SHARED_INSTANCE_DRAINING", "共享实例正在排空", 409)
            if instance["state"] not in {"ready", "retained_idle", "busy", "warming"} or instance.get("dirty_state"):
                raise APIError("INSTANCE_UNAVAILABLE", "共享实例不可用", 409)
            if not compatible_job(instance, candidate):
                raise APIError("INSTANCE_SPEC_INCOMPATIBLE", "共享实例规格不满足工作流要求", 422)
            targets = [instance]
    else:
        idle, waiting = shared_candidates(repo, candidate, time.time(), cfg)
        targets = idle + waiting

    balances = ccu.read_state().get("snapshots", {}) if targets and checked["provider"] == "colab" else {}
    over_budget = False
    for target in targets:
        aid = target["account_id"]
        source = repo.get("accounts", aid, "owner")
        error = None
        fields = {}
        if not source or not healthy_account(source):
            error = APIError("ACCOUNT_UNAVAILABLE", "共享机账号不可用", 409)
        elif checked["provider"] == "colab":
            from .gpu.rates import minute_rate
            from .gpu.scheduler import Scheduler

            sample = (samples or {}).get(aid) or balances.get(aid)
            if not _google_status(repo, "owner", aid)["colab"]["connected"]:
                error = APIError("GOOGLE_NOT_CONNECTED", "共享机需要重新授权", 409)
            elif ccu_depleted(actual_spec(target), sample, cfg.shared_min_ccu_balance):
                error = APIError("ACCOUNT_UNAVAILABLE", "共享机算力不足", 409)
            else:
                rate = minute_rate(actual_spec(target))
                cap = min(checked.get("max_runtime_minutes") or 30, user_policy["max_runtime_minutes"])
                fields.update(unit_rate=rate, budget_units=rate * cap)
                allowed, _, _ = Scheduler(repo, config=cfg)._reserve_budget(dict(candidate, **fields), None)
                if not allowed:
                    over_budget = True
                    error = APIError("GPU_BUDGET_EXCEEDED", "共享机任务超过算力配额", 409)
        if error:
            if checked.get("instance_id"):
                raise error
            continue
        _check_lora_origin(True, candidate.get("snapshot") or {})
        if shared is not None:
            shared.update(**fields, shared_instance=True, shared_instance_owner_id="owner", billing_kind="shared_job",
                          preferred_instance_id=None if checked.get("instance_id") else target["id"],
                          drive_account_id=_resolve_drive_account_id(repo, "owner", aid))
        return checked

    if checked.get("instance_id"):
        instance = _resource(repo, "instances", checked["instance_id"], user,
                             "INSTANCE_NOT_FOUND", "指定 GPU 实例不存在或不属于当前用户")
        state = str(instance.get("state", "")).lower()
        if state in {"released", "deleted", "releasing", "unknown", "cleanup_pending", "quarantined"} or instance.get("manual_stop_requested") or instance.get("runtime_deleted"):
            raise APIError("INSTANCE_UNAVAILABLE", "指定 GPU 实例已释放或当前不可复用", 409)
        instance_account = instance.get("account_id")
        if instance_account and checked.get("account_id") and instance_account != checked["account_id"]:
            raise APIError("ACCOUNT_INSTANCE_CONFLICT", "指定账号与实例不属于同一身份", 422)
        if instance_account and not checked.get("account_id"):
            checked["account_id"] = instance_account
            account = (
                repo.get("accounts", instance_account, user["id"])
                if checked["provider"] == "mock"
                else resolve_account_for_user(repo, user["id"], instance_account)
            )
            if not account:
                raise APIError("ACCOUNT_NOT_FOUND", "实例所属账号不存在或未分配给当前用户", 404)
            if not _account_is_usable(account, provider=checked["provider"]):
                raise APIError("ACCOUNT_UNAVAILABLE", "实例所属账号已停用或未授权", 409)
        if instance.get("provider") and instance["provider"] != checked["provider"]:
            raise APIError("PROVIDER_INVALID", "指定实例与请求 Provider 不匹配", 422)
        if instance.get("current_job_id") or state in {"busy", "running", "allocating", "preparing", "loading"}:
            if checked.get("queue_mode") == "new_instance":
                raise APIError("INSTANCE_BUSY", "新开机器模式下不能锁定正在运行的实例", 409)

    # Automatic account selection is only allowed to inspect eligible accounts;
    # it must never silently fail over from one identity to another.
    if checked["provider"] == "colab" and not checked.get("account_id"):
        accounts = accessible_accounts(repo, user["id"])
        usable = [item.get("account_id") or item["id"] for item in accounts if _account_is_usable(item)]
        if over_budget and not usable:
            raise APIError("GPU_BUDGET_EXCEEDED", "共享机任务超过算力配额", 409)
        if (accounts or user_policy["is_registered"] and not user_policy["is_super_admin"]) and not usable:
            if not accounts:
                raise APIError("NO_COMPATIBLE_SHARED_INSTANCE", "暂无兼容共享机，且未分配独立算力账号", 409)
            raise APIError("ACCOUNT_UNAVAILABLE", "没有已分配且允许自动分配的 Google 算力账号，请联系超级管理员", 409)
        # #24: bind the only Colab-connected account before its OAuth status is checked;
        # with several connected accounts the instance service keeps choosing.
        connected = [aid for aid in usable if _google_status(repo, user["id"], aid)["colab"]["connected"]]
        if len(connected) == 1:
            checked["account_id"] = connected[0]
        elif user_policy.get("is_registered") and not connected and not _google_status(repo, user["id"], None)["colab"]["connected"]:
            raise APIError("GOOGLE_NOT_CONNECTED", "当前已分配的 Google 账号尚未完成 Colab 授权，请联系超级管理员", 409)
    if (targets and checked.get("lifecycle") in {"smart", "retain"}
            and os.getenv("GPU_REAL_RETENTION_VERIFIED") != "1"
            and os.getenv("GPU_REAL_RETENTION_TEST_ENABLED") != "1"):
        checked.update(lifecycle="save", shutdown_after_job=True, idle_grace_minutes=0)
    return checked


def _google_status(repo, owner_id, account_id):
    from .gpu.google import GoogleService

    cred_owner = credential_owner_for_account(repo, owner_id, account_id) or owner_id
    with GoogleService(repo, cred_owner, account_id=account_id) as google:
        return google.status()


def _resolve_drive_account_id(repo, owner_id, account_id):
    from .gpu.accounts import AccountService

    cred_owner = credential_owner_for_account(repo, owner_id, account_id) or owner_id
    return AccountService(repo, cred_owner).resolve_drive_account_id(account_id)


def merge_retry_policy(original: dict, override: dict) -> dict:
    """Merge user-edited cloud runtime policy fields onto an original job policy."""
    if not isinstance(override, dict):
        raise APIError("VALIDATION_ERROR", "execution_policy 必须是对象", 422)
    orig_policy = original.get("execution_policy") or {}
    orig_provider = original.get("provider") or orig_policy.get("provider") or "mock"
    if "provider" in override and override["provider"] != orig_provider:
        raise APIError("PROVIDER_INVALID", "重试不能切换模拟与真实 Colab 运行方式", 422)
    merged = {
        k: copy.deepcopy(v)
        for k, v in orig_policy.items()
        if k in Policy.model_fields and k not in {"shutdown_after_job", "idle_grace_minutes"}
    }
    if merged.get("lifecycle") == "ephemeral":
        merged["lifecycle"] = "save"
    merged.update(copy.deepcopy(override))
    merged["provider"] = orig_provider
    if "lifecycle" in merged and merged["lifecycle"] is not None:
        merged.pop("shutdown_after_job", None)
        merged.pop("idle_grace_minutes", None)
    if override.get("gpu_selection") in {"workflow", "auto"} and "requested_spec" not in override:
        merged.pop("requested_spec", None)
    if override.get("allocation") == "auto" and "instance_id" not in override:
        merged["instance_id"] = None
    if "instance_id" in override and override["instance_id"] is None and override.get("allocation") != "existing":
        merged["allocation"] = "auto"
    try:
        return normalize_policy(merged)
    except (ValidationError, ValueError) as exc:
        raise APIError("VALIDATION_ERROR", str(exc)[:300], 422) from exc


def validate_retry_compute(repo, user, original, *, execution_policy: dict | None = None, samples=None) -> dict | None:
    """Validate retry policy against the current, already bootstrapped catalog."""
    user_row = get_user_row(repo, user["id"])
    if user_row is not None and user_row.get("enabled") is False:
        raise APIError("USER_DISABLED", "该账号已被管理员停用", 403)
    snapshot = original.get("snapshot") or {}
    if (
        original.get("prep")
        or any(snapshot.get(k) or original.get(k) for k in ("system_smoke", "workflow_smoke", "prep"))
        or (original.get("request_body") or {}).get("kind")
    ):
        raise APIError("ATTEMPT_RETRY_REJECTED", "special job requires its confirmation entry", 409)
    bound_graph = snapshot.get("bound_graph")
    if isinstance(bound_graph, dict):
        for node in bound_graph.values():
            if isinstance(node, dict) and node.get("class_type") == "LoadImage":
                img = (node.get("inputs") or {}).get("image")
                is_link = isinstance(img, (list, tuple)) and len(img) == 2
                if not is_link and (not isinstance(img, str) or not img.strip()):
                    raise APIError("INVALID_INPUT_IMAGE", "原任务缺少必填参考图，请回到创作页重新选择参考图后再生成", 409)
    catalog_owner = catalog_owner_for_user(repo, user["id"])
    registry = Registry(repo)
    workflow = None
    if original.get("workflow_key") and original.get("workflow_version") is not None:
        try:
            workflow = registry.get_workflow(catalog_owner, original["workflow_key"], original["workflow_version"])
        except KeyError:
            pass
        if workflow is None or workflow.get("state") != "published":
            raise APIError("WORKFLOW_UNPUBLISHED", "工作流未发布或已停用，不能重试", 409)
    if original.get("model_id"):
        model = next((m for m in registry.models(catalog_owner) if m["model_id"] == original["model_id"]), None)
        if not model or not model.get("enabled"):
            raise APIError("MODEL_UNAVAILABLE", "模型未启用或已停用，不能重试", 409)
    policy = original.get("execution_policy") or {}
    if execution_policy is None:
        if (original.get("provider") or policy.get("provider")) != "colab":
            return None
        cfg = GpuConfig.from_env()
        if not cfg.real_enabled or os.getenv("STUDIO_OFFLINE_TEST") == "1":
            raise APIError("REAL_GPU_DISABLED", "真实 GPU 未启用，不能重试真实任务", 403)
        # Same-job retry drops the old instance, but keeps its explicit account binding.
        account_id = original.get("requested_account_id") or policy.get("account_id") or policy.get("requested_account_id")
        _validate_allocation(repo, user, {"provider": "colab", "account_id": account_id}, job=original, samples=samples)
        if account_id and not _google_status(repo, user["id"], account_id)["colab"]["connected"]:
            raise APIError("GOOGLE_NOT_CONNECTED", "指定 Google Colab 账号需要重新授权", 409)
        limits = effective_compute_policy(repo, user["id"], cfg)
        units = original.get("budget_units", original.get("estimated_units"))
        if units is not None and float(units) > limits["max_job_units"]:
            raise APIError("GPU_BUDGET_EXCEEDED", "任务预估消耗超过当前用户单任务算力上限", 409)
        return None

    checked_policy = merge_retry_policy(original, execution_policy)
    shared = {}
    if checked_policy["provider"] != "colab":
        _validate_allocation(repo, user, checked_policy, job=original, shared=shared, samples=samples)
        return {
            **shared,
            "execution_policy": checked_policy,
            "requested_account_id": checked_policy.get("account_id"),
            "requested_instance_id": checked_policy.get("instance_id"),
            "max_runtime_minutes": checked_policy["max_runtime_minutes"],
        }
    cfg = GpuConfig.from_env()
    if not cfg.real_enabled or os.getenv("STUDIO_OFFLINE_TEST") == "1":
        raise APIError("REAL_GPU_DISABLED", "真实 GPU 未启用，不能重试真实任务", 403)
    checked_policy = _validate_allocation(repo, user, checked_policy, job=original, shared=shared, samples=samples)
    if not shared and checked_policy["lifecycle"] in {"smart", "retain"}:
        if os.getenv("GPU_REAL_RETENTION_VERIFIED") != "1" and os.getenv("GPU_REAL_RETENTION_TEST_ENABLED") != "1":
            raise APIError("REAL_LIFECYCLE_UNVERIFIED", "真实 GPU 的智能/保留生命周期尚未完成真机验证", 503)
    account_id = checked_policy.get("account_id")
    if account_id and not _google_status(repo, user["id"], account_id)["colab"]["connected"]:
        raise APIError("GOOGLE_NOT_CONNECTED", "指定 Google Colab 账号需要重新授权", 409)
    limits = effective_compute_policy(repo, user["id"], cfg)
    max_runtime_cap = min(int(limits["max_runtime_minutes"]), int(cfg.max_runtime_minutes))
    effective_max_runtime = min(int(checked_policy["max_runtime_minutes"]), max_runtime_cap)
    checked_policy["max_runtime_minutes"] = effective_max_runtime
    if cfg.unit_rate is None or cfg.unit_rate <= 0:
        raise APIError("RATE_UNKNOWN", "未设置可信的估算费率，不能重试真实任务", 503)
    if workflow is not None:
        params = snapshot.get("resolved_params") or original.get("params") or {}
        estimate_fields = _job_estimate(
            repo, user["id"], workflow, checked_policy, cfg, params, max_runtime_cap=max_runtime_cap
        )
    else:
        estimate_fields = {}
    estimate_fields.update(shared)
    units = estimate_fields.get(
        "budget_units",
        estimate_fields.get("estimated_units", original.get("budget_units", original.get("estimated_units"))),
    )
    if units is not None and float(units) > limits["max_job_units"]:
        raise APIError("GPU_BUDGET_EXCEEDED", "任务预估消耗超过当前用户单任务算力上限", 409)
    drive_account_id = _resolve_drive_account_id(repo, user["id"], account_id) if account_id else None
    return {
        "execution_policy": checked_policy,
        "requested_account_id": account_id,
        "requested_instance_id": checked_policy.get("instance_id"),
        **({"drive_account_id": drive_account_id} if drive_account_id else {}),
        **shared,
        "max_runtime_minutes": effective_max_runtime,
        **estimate_fields,
    }


def admit_job(st, user, body, key, *, validate_only=False):
    repo, registry = repo_registry(st, user)
    if not key or len(key) > 200:
        raise APIError("IDEMPOTENCY_REQUIRED", "必须提供 Idempotency-Key，重试必须沿用原值")
    existing = next((j for j in repo.list("jobs", user["id"]) if j.get("idempotency_key") == key), None)
    if existing:
        if existing.get("body_hash") != digest(body):
            raise APIError("IDEMPOTENCY_CONFLICT", "相同幂等键不能用于不同参数", 409)
        return existing
    project = own(st, "projects", body["project_id"], user)
    cfg = GpuConfig.from_env()
    user_policy = effective_compute_policy(repo, user["id"], cfg)
    max_runtime_cap = min(int(user_policy["max_runtime_minutes"]), int(cfg.max_runtime_minutes))
    policy = normalize_policy(body["execution_policy"])
    if policy["provider"] not in {"mock", "colab"}:
        raise APIError("PROVIDER_INVALID", "仅允许已配置的 mock 或 colab Provider")
    if policy["provider"] == "colab" and not user_policy["allow_real_gpu"]:
        raise APIError("REAL_GPU_FORBIDDEN", "管理员未开放真实算力", 403)
    if policy["provider"] == "colab" and (not cfg.real_enabled or os.getenv("STUDIO_OFFLINE_TEST") == "1"):
        raise APIError("REAL_GPU_DISABLED", "真实 GPU 默认关闭：请先配置 OAuth、费率预算并完成模型审查")
    catalog_owner = catalog_owner_for_user(repo, user["id"])
    workflow = registry.get_workflow(catalog_owner, body["workflow_key"], body["workflow_version"])
    if workflow is None:
        raise APIError("WORKFLOW_UNPUBLISHED", "工作流未发布或与模型不匹配", 404)
    if workflow.get("state") != "published" or workflow["model_id"] != body["model_id"]:
        raise APIError("WORKFLOW_UNPUBLISHED", "工作流未发布或与模型不匹配")
    model = next((m for m in registry.models(catalog_owner) if m["model_id"] == body["model_id"]), None)
    if not model or not model.get("enabled"):
        raise APIError("MODEL_UNAVAILABLE", "模型尚未通过许可、权重与硬件验证")
    shared = {}
    profile = model.get("resource_profile") or {}
    candidate = {"workflow_key": workflow["workflow_key"],
                 "snapshot": {"manifest": workflow["manifest"], "resource_profile": profile}}
    samples = sample_shared_balances(repo, user, policy, candidate)
    policy = _validate_allocation(repo, user, policy, shared=shared, job=candidate, samples=samples)
    if not shared and policy["provider"] == "colab" and policy["lifecycle"] in {"smart", "retain"}:
        if os.getenv("GPU_REAL_RETENTION_VERIFIED") != "1" and os.getenv("GPU_REAL_RETENTION_TEST_ENABLED") != "1":
            raise APIError("REAL_LIFECYCLE_UNVERIFIED", "真实 GPU 的智能/保留生命周期尚未完成真机验证", 503)
    if bool(model.get("is_mock")) != (policy["provider"] == "mock"):
        raise APIError("EXECUTOR_MISMATCH", "模拟模板只能使用 Mock，真实模型不能伪装模拟成功")
    validate_manifest(workflow["manifest"], workflow["api_graph"], workflow["object_info"])
    preset = own(repo, "presets", body["preset_id"], user) if body.get("preset_id") else None
    if preset and preset["workflow_version_id"] != workflow["id"]:
        raise APIError("PRESET_INCOMPATIBLE", "预设属于不同工作流版本，请先迁移预设")
    params = resolve_parameters(
        workflow["manifest"], body["params"], preset.get("overrides") if preset else None
    )
    bind_params, input_files = resolve_input_images(
        lambda aid: st.get("assets", aid, user["id"]), project["id"], workflow["manifest"], params, repo
    )
    bound = bind_parameters(workflow["manifest"], workflow["api_graph"], bind_params)
    for asset_id in body["asset_ids"]:
        asset = own(st, "assets", asset_id, user)
        if asset["project_id"] != project["id"]:
            raise APIError("ASSET_PROJECT_MISMATCH", "参考素材不属于当前项目")
    snapshot = {
        "manifest": workflow["manifest"],
        "resource_profile": profile,
        "api_graph": workflow["api_graph"],
        "object_info": workflow["object_info"],
        "resolved_params": params,
        "bound_graph": bound,
        "input_files": input_files,
        "workflow_sha256": workflow["sha256"],
        "model_revision": model.get("revision"),
        "dependency_lock": workflow["manifest"].get("dependencies", {}),
    }
    baseline = None
    if policy["provider"] == "colab":
        if not workflow.get("review_approved") or workflow.get("smoke_test_kind") != "real":
            raise APIError("REVIEW_REQUIRED", "真实工作流尚未通过后台审核及真实冒烟")
        snapshot["manifest"] = {**snapshot["manifest"], "state": "published", "reviewed": True}
        if cfg.unit_rate is None:
            raise APIError("RATE_UNKNOWN", "未设置可信的估算费率，拒绝开机")
        if not shared and policy.get("account_id"):
            status = _google_status(repo, user["id"], policy.get("account_id"))
            if not status["colab"]["connected"]:
                raise APIError("GOOGLE_NOT_CONNECTED", "请先授权对应 Google Colab 账户")
        elif not shared:
            usable_connected = [
                a
                for a in accessible_accounts(repo, user["id"])
                if _account_is_usable(a)
                and _google_status(repo, user["id"], a.get("account_id") or a["id"])["colab"]["connected"]
            ]
            if not usable_connected and not _google_status(repo, user["id"], None)["colab"]["connected"]:
                raise APIError("GOOGLE_NOT_CONNECTED", "请先授权对应 Google Colab 账户")
        # Baseline balance so the cleanup stage can measure the real spend. Best effort:
        # a failed sample must never block admission.
        if not shared:
            baseline = ccu.maybe_sample_balance(repo, user["id"], policy.get("account_id"))
    baseline_fields: dict = {}
    if policy["provider"] == "colab" and baseline:
        baseline_fields = {
            "ccu_before": baseline["balance"],
            "ccu_before_at": baseline["at"],
            "ccu_before_source": "google_balance",
        }
    # After the published stamp, so the curated LoRA weight files stay in the manifest the runtime restores.
    if body.get("loras"):
        _apply_loras(repo, user, workflow, body["loras"], snapshot, policy["provider"], account_id=policy.get("account_id"))
    estimate_fields = _job_estimate(repo, user["id"], workflow, policy, cfg, params, max_runtime_cap=max_runtime_cap)
    if shared and policy["provider"] == "colab":
        _check_lora_origin(shared, snapshot)
        estimate_fields.update(shared)
    if policy["provider"] == "colab" and user_policy.get("is_registered"):
        budget_needed = float(estimate_fields.get("budget_units") or estimate_fields.get("estimated_units") or 0)
        if budget_needed > float(user_policy["max_job_units"]):
            raise APIError("GPU_BUDGET_EXCEEDED", "任务预估消耗超过当前用户单任务算力上限", 409)
    if validate_only:
        return {**body, "execution_policy": policy,
                "requested_account_id": policy.get("account_id"),
                "requested_instance_id": policy.get("instance_id"),
                **({"drive_account_id": _resolve_drive_account_id(repo, user["id"], policy.get("account_id"))} if policy.get("account_id") else {}),
                **shared,
                "snapshot": snapshot, "params": params,
                "resolved_seed": params.get("seed"),
                "max_runtime_minutes": min(policy["max_runtime_minutes"], max_runtime_cap),
                **estimate_fields}
    # A worker cannot observe a queued record without its immutable snapshot.
    with st.admission_lock() as acquired:
        if not acquired:
            raise APIError("SCHEDULER_BUSY", "队列正在同步，请用相同幂等键稍后重试", 503, True)
        job, created = repo.create_job(user["id"], body, key, admitted={
            "execution_policy": policy,
            "requested_account_id": policy.get("account_id"),
            "requested_instance_id": policy.get("instance_id"),
            **(baseline_fields),
            **({"drive_account_id": _resolve_drive_account_id(repo, user["id"], policy.get("account_id"))} if policy.get("account_id") else {}),
            **shared,
            "snapshot": snapshot,
            "params": params,
            "resolved_seed": params.get("seed"),
            "atelier_project_id": project.get("atelier_project_id"),
            "max_runtime_minutes": min(policy["max_runtime_minutes"], max_runtime_cap),
            **estimate_fields,
        })
        if created:
            repo.event(job["id"], user["id"], "queued", "任务已持久化；手机关闭不会中断队列")
    return job


def _apply_loras(repo, user, workflow, picks, snapshot, provider, *, account_id: str | None = None):
    """Curated picks become extra weight files; own picks are Drive files the runtime fetches."""
    if workflow["workflow_key"] not in lora_registry.H3_WORKFLOWS:
        raise APIError("LORA_UNSUPPORTED", "这个工作流不支持自定义 LoRA")
    curated = {c["id"]: c for c in lora_registry.CURATED if workflow["workflow_key"] in c["workflows"]}
    own_files = None
    chain, weights, user_files = [], [], []
    for pick in picks:
        ref, strength = str(pick.get("id") or ""), pick.get("strength", 0.8)
        if not isinstance(strength, int | float) or not -3.0 <= strength <= 3.0:
            raise APIError("VALIDATION_ERROR", "LoRA 强度需在 -3.0 到 3.0 之间")
        if ref in curated:
            weight = lora_registry.curated_weight(curated[ref])
            weights.append(weight)
            chain.append((weight["target"].removeprefix("loras/"), float(strength)))
            continue
        if own_files is None:
            own_files = {}
            if provider != "mock":
                with _drive(repo, user, account_id=account_id) as drive:
                    lora_account = drive.account_id
                    own_files = {f["id"]: f for f in drive.list_loras()}
        found = own_files.get(ref)
        if (not found or "/" in found["name"] or "\\" in found["name"]
                or not lora_registry.is_lora_file(found["name"], found["size"])):
            raise APIError("LORA_NOT_FOUND", "LoRA 文件不在 Drive 的 loras/h3 文件夹里，或不是 1.5GB 以内的 .safetensors")
        name = f"user/{found['id']}_{found['name']}"
        user_files.append({"lora_drive_account_id": lora_account, "id": found["id"], "name": found["name"], "size": found["size"], "md5Checksum": found["md5"], "target": name})
        chain.append((name, float(strength)))
    snapshot["bound_graph"] = lora_registry.insert_loras(snapshot["bound_graph"], chain)
    manifest = copy.deepcopy(snapshot["manifest"])
    manifest["weight_files"] = [*(manifest.get("weight_files") or []), *weights]
    allow = manifest.get("node_allowlist")
    if isinstance(allow, list) and "LoraLoaderModelOnly" not in allow:
        allow.append("LoraLoaderModelOnly")
    snapshot["manifest"] = manifest
    snapshot["lora_files"] = user_files
    snapshot["loras"] = [{"id": p.get("id"), "strength": p.get("strength", 0.8)} for p in picks]


def _drive(repo, user, *, account_id: str | None = None):
    from .gpu.drive import DriveStorage

    drive_id, _ = drive_account_for_user(repo, user["id"], account_id)
    return DriveStorage({"owner_id": user["id"], **({"drive_account_id": drive_id} if drive_id else {})}, repo, account_id=drive_id)
