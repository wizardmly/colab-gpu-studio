"""Persistent short-tick scheduler for independent Colab GPU Studio API."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import time
import uuid
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable

from . import TERMINAL_STATES
from . import managed as _managed
from .colab import ColabAllocationError
from .compute import (
    ComputeError,
    DisabledProvider,
    GpuConfig,
    ProviderUnavailable,
    _job_account_id,
    default_executor_factory,
    default_provider_factory,
)
from .google import GoogleError
from .inline_outputs import MAX_INLINE_OUTPUT_BYTES, inline_content
from .instances import BudgetError, InstanceConflict, InstanceServiceError, RetainedLeasePending
from .mcp import (
    MCPError,
    MCPGPUExecutor,
    MCPPollStopped,
    MCPRateLimited,
    MCPTransient,
    MCPTruncated,
    guard_poll,
)
from .newgpu.executor_plugins import TrustedExecutorAdapter
from .prep import PREP_SPEC_KEY, cache_key, create_prep_job, prep_idempotency_key, prep_jobs_for
from .rates import rolling_usage_units
from .runtime_logs import public_runtime_logs, runtime_log_text
from .shared_scheduler import SharedScheduler
from .sharing import evaluate_shared_access, shared_candidates

ACTIVE_STATES = {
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
MCP_POLL_INTERVAL = 10
MCP_MIN_COOLDOWN = 30
MCP_MAX_COOLDOWN = 300


def _inline_output(item: dict, remaining: int) -> bytes | bytearray:
    try:
        content = inline_content(item.get("content", b""), remaining, encoded=item.get("content_encoding") == "base64")
    except ValueError as exc:
        raise ComputeError("GPU inline output is invalid or exceeds 16 MiB. Use chunked artifacts for large files.") from exc
    if not content:
        raise ComputeError("GPU output is empty")
    return content


# Stage markers written by runtime_worker.py into status.json while a job is running.
_STAGE_TEXT = {
    "restore_env": "正在恢复运行环境",
    "restore_weights": "正在恢复模型文件",
    "restore_runtime": "正在并行恢复运行环境和模型文件",
    "warm_reuse": "同一台机器已有模型，直接复用",
    "comfy_start": "正在启动 ComfyUI",
    "sampling": "采样中",
    "prep_env": "正在构建环境缓存",
    "prep_weights": "正在补齐模型缓存",
}


_PREP_TEXT = {
    "GPU job validating": "正在校验缓存准备任务",
    "GPU job validated": "缓存准备任务已校验",
    "GPU capacity available": "CPU 运行时可用",
    "GPU runtime allocated": "CPU 运行时已分配",
    "GPU runtime is ready": "CPU 运行时已就绪",
    "GPU execution started": "开始构建缓存",
    "GPU execution completed": "缓存构建完成",
    "GPU outputs persisted": "缓存已保存到 Drive",
    "GPU cleanup completed": "CPU 运行时已关闭（缓存保留在 Drive）",
    "GPU cleanup is pending": "正在关闭 CPU 运行时",
}


class SchedulerError(RuntimeError):
    pass


class Scheduler(SharedScheduler):
    """Advance one persisted phase per tick; never hold the lock over adapter I/O."""

    def __init__(
        self,
        store,
        provider_factory: Callable | None = None,
        executor_factory: Callable | None = None,
        storage_factory: Callable | None = None,
        config: GpuConfig | None = None,
        clock: Callable[[], float] | None = None,
        instance_service: Any | None = None,
        instance_service_factory: Callable | None = None,
    ):
        # Accept either the base Store or the GPU Repository wrapped around it.
        from .instances import InstanceService
        from .repository import Repository

        self.store = store if isinstance(store, Repository) else Repository(store)
        self.db_store = self.store.store
        self.config = config or GpuConfig.from_env()
        self.clock = clock or time.time
        if instance_service is not None:
            self.instance_service = instance_service
        elif instance_service_factory is not None:
            self.instance_service = self._factory(instance_service_factory, {})
        else:
            self.instance_service = InstanceService(self.store, self.clock, self.config)
        self.instances = self.instance_service
        self.provider_factory = provider_factory or (
            lambda job: default_provider_factory(
                job, self.config, store=self.store, owner_id=job.get("owner_id")
            )
        )
        self.executor_factory = executor_factory or (
            lambda job: default_executor_factory(
                job, self.config, store=self.store, owner_id=job.get("owner_id")
            )
        )
        self.storage_factory = storage_factory

    def _instance_call(self, method: str, *args, **kwargs):
        service = self.instance_service
        if service is None:
            return None
        # Callers may replace ``clock`` after construction; deadlines must share it.
        service.clock = self.clock
        return getattr(service, method)(*args, **kwargs)

    @staticmethod
    def _instance_id(instance: dict | None) -> str | None:
        if not isinstance(instance, dict):
            return None
        value = instance.get("instance_id") or instance.get("id")
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _job_sort_stamp(job: dict) -> float:
        """Return a comparable numeric timestamp so mixed created_epoch/created_at never TypeError."""
        epoch = job.get("created_epoch")
        if isinstance(epoch, (int, float)) and not isinstance(epoch, bool):
            return float(epoch)
        raw = job.get("created_at")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        if isinstance(raw, str) and raw.strip():
            try:
                from datetime import datetime
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return 0.0
        return 0.0

    @staticmethod
    def _instance_epoch(value: Any) -> float | None:
        return None if value is None else float(value)

    def _instance_patch(self, instance: dict | None) -> dict:
        if not isinstance(instance, dict):
            return {}
        patch = {}
        instance_id = self._instance_id(instance)
        if instance_id:
            patch["instance_id"] = instance_id
        for key in (
            "account_id",
            "drive_account_id",
            "account_alias_snapshot",
            "instance_label",
            "gpu_reported",
            "retention_mode",
            "retained_until",
            "idle_deadline_at",
            "hard_deadline_at",
            "selection_reason",
        ):
            if key in instance and instance[key] is not None:
                patch[key] = instance[key]
        if instance.get("state") is not None:
            patch["instance_state"] = instance["state"]
        hard_deadline = self._instance_epoch(instance.get("hard_deadline_at"))
        if hard_deadline is not None and not instance.get("is_shared"):
            patch["deadline_epoch"] = hard_deadline
        return patch

    def _merge_instance(self, job: dict, instance: dict | None) -> dict:
        patch = self._instance_patch(instance)
        if not patch:
            return job
        return self._update("jobs", job["id"], patch, job.get("owner_id"))

    @staticmethod
    def _extract_spec_dict(raw: Any) -> dict | None:
        if not isinstance(raw, Mapping):
            return None
        key = raw.get("key") if isinstance(raw.get("key"), Mapping) else raw
        if not isinstance(key, Mapping) or not (key.get("accelerator") or key.get("variant")):
            return None
        return {k: key[k] for k in ("variant", "accelerator", "shape") if k in key and key[k] is not None} or None

    def _job_requested_spec(self, job: dict) -> dict | None:
        if self._provider_name(job) != "colab":
            return None
        policy = job.get("execution_policy") or {}
        if policy.get("gpu_selection") == "auto" and not job.get("requested_spec") and not policy.get("requested_spec"):
            return None
        raw = (
            job.get("requested_spec")
            or policy.get("requested_spec")
            or ((job.get("snapshot") or {}).get("manifest") or {}).get("compute_spec")
        )
        return self._extract_spec_dict(raw)

    def _job_gpu_label(self, job: dict) -> str:
        if self._provider_name(job) == "mock":
            return "MOCK"
        policy = job.get("execution_policy") or {}
        if policy.get("gpu_selection") == "auto" and not job.get("requested_spec") and not policy.get("requested_spec"):
            return "GPU"
        spec = self._job_requested_spec(job)
        accel = str((spec or {}).get("accelerator") or "").upper()
        return accel or "GPU"

    def _instance_spec_dict(self, instance: dict | None, lease: dict | None = None) -> dict | None:
        raw = None
        if isinstance(instance, Mapping):
            raw = instance.get("runtime_spec_requested") or instance.get("runtime_spec_reported")
        if not raw and isinstance(lease, Mapping):
            raw = lease.get("selected_spec")
        return self._extract_spec_dict(raw)

    @staticmethod
    def _normalized_spec_tuple(raw: Any) -> tuple[str, str, str] | None:
        if not isinstance(raw, Mapping):
            return None
        key = raw.get("key") if isinstance(raw.get("key"), Mapping) else raw
        if not isinstance(key, Mapping) or not (key.get("accelerator") or key.get("variant")):
            return None
        variant = str(key.get("variant") or "VARIANT_GPU").upper()
        if variant == "GPU":
            variant = "VARIANT_GPU"
        elif variant == "CPU":
            variant = "VARIANT_CPU"
        elif variant == "TPU":
            variant = "VARIANT_TPU"
        accel = str(key.get("accelerator") or "").upper()
        shape = str(key.get("shape") or "SHAPE_STANDARD").upper()
        if shape in {"", "STANDARD"}:
            shape = "SHAPE_STANDARD"
        elif shape in {"HIGHMEM", "HIGH_RAM"}:
            shape = "SHAPE_HIGHMEM"
        return (variant, accel, shape)

    def _spec_can_run_job(self, actual_spec: dict | None, job: dict, provider_name: str) -> bool:
        if provider_name == "mock":
            return True
        policy = job.get("execution_policy") or {}
        req = self._job_requested_spec(job)
        if req is None:
            if policy.get("gpu_selection") == "auto":
                return bool(actual_spec and str(actual_spec.get("variant") or "").upper() in {"GPU", "VARIANT_GPU"})
            return True if actual_spec is None else bool(str(actual_spec.get("variant") or "").upper() in {"GPU", "VARIANT_GPU"})
        if actual_spec is None:
            return False
        actual_tuple = self._normalized_spec_tuple(actual_spec)
        req_tuple = self._normalized_spec_tuple(req)
        if not actual_tuple or not req_tuple:
            return False
        if actual_tuple[0] != req_tuple[0] or actual_tuple[1] != req_tuple[1]:
            return False
        if req_tuple[2] == "SHAPE_HIGHMEM":
            return actual_tuple[2] == "SHAPE_HIGHMEM"
        if req_tuple[2] == "SHAPE_STANDARD" and actual_tuple[2] in {"SHAPE_STANDARD", "SHAPE_HIGHMEM"}:
            return True
        return actual_tuple[2] == req_tuple[2]

    @staticmethod
    def _account_allows_job(account: Mapping, project_id: str | None, provider_name: str) -> bool:
        status = str(account.get("auth_status") or account.get("status") or account.get("connection_status") or "connected").lower()
        connected = account.get("connected", status == "connected")
        if connected is not True or account.get("enabled", True) is not True or account.get("disabled", False) is True:
            return False
        if account.get("allow_allocation", True) is not True:
            return False
        if status in {"disabled", "needs_reauth", "error", "revoked"}:
            return False
        allowed = account.get("allowed_projects") or account.get("allowed_project_ids") or account.get("project_ids") or account.get("projects")
        if allowed and project_id not in set(allowed):
            return False
        acct_provider = account.get("provider")
        if provider_name != "mock" and acct_provider not in {None, provider_name, "colab", "google"}:
            return False
        return True

    def _capacity_wait_info(
        self,
        job: dict,
        *,
        instances: list[dict] | None = None,
        leases: list[dict] | None = None,
        accounts: list[dict] | None = None,
    ) -> dict | None:
        if job.get("state") != "waiting_for_capacity" or job.get("awaiting_prep"):
            return None
        snapshot = job.get("snapshot") or {}
        if job.get("prep") or snapshot.get("prep") or snapshot.get("system_smoke"):
            return None
        if job.get("instance_id") or job.get("lease_id"):
            return None
        policy = job.get("execution_policy") or {}
        if not self._is_v020_job(job):
            return None
        owner_id = job.get("owner_id")
        if not owner_id:
            return None
        provider_name = self._provider_name(job)
        if instances is None:
            list_fn = getattr(self.instance_service, "list", None)
            if not callable(list_fn):
                return None
            owner_instances = list_fn(owner_id)
        else:
            owner_instances = instances
        from app.users import effective_compute_policy

        owner_instances = [i for i in owner_instances if not i.get("is_shared")]
        max_conc = effective_compute_policy(self.store, owner_id, self.config).get("max_concurrent_instances")
        idle, waiting = shared_candidates(self.store, job, self.clock(), self.config)
        if max_conc is not None and provider_name != "mock" and owner_id != "owner":
            shared_in_use = sum(
                i.get("active_job_owner_id") == owner_id and i.get("provider") != "mock" and i["state"] != "deleted"
                for i in self.store.list("instances", "owner") if i.get("is_shared")
            )
            personal = sum(i.get("provider") != "mock" and i["state"] != "deleted" for i in owner_instances)
            if (shared_in_use or idle) and shared_in_use + personal >= max_conc:
                return dict(queue_state="waiting_user_concurrency", queue_gpu=self._job_gpu_label(job),
                            queue_message=f"已达到并发实例上限（{max_conc} 台），正在排队等待")
        if policy.get("queue_mode") == "new_instance" or idle:
            return None
        if waiting:
            target = waiting[0]
            own_hot = any(
                i.get("state") in {"ready", "retained_idle"} and not i.get("current_job_id")
                and i.get("provider") == provider_name and policy.get("account_id") in {None, i.get("account_id")}
                and self._spec_can_run_job(self._instance_spec_dict(i), job, provider_name)
                for i in owner_instances
            )
            if job.get("requested_instance_id") or not own_hot:
                return dict(queue_state="waiting_shared_instance", queue_gpu=self._job_gpu_label(job),
                            preferred_instance_id=None if job.get("requested_instance_id") else target["id"],
                            queue_message=f"等待共享热机，排队 {target['queue_depth']} 个任务")
        owner_leases = self._leases_for(owner_id) if leases is None else leases
        owner_leases = [lease for lease in owner_leases if not lease.get("shared_keepalive")]
        leases_by_id = {row["id"]: row for row in owner_leases if row.get("id")}
        gpu_label = self._job_gpu_label(job)

        req_instance = job.get("requested_instance_id") or policy.get("instance_id")
        if req_instance:
            target = next((inst for inst in owner_instances if self._instance_id(inst) == req_instance), None)
            if not target:
                return None
            target_state = str(target.get("state") or "").lower()
            if (
                target_state in {"deleted", "released", "releasing", "unknown", "cleanup_pending", "quarantined"}
                or target.get("manual_stop_requested")
                or target.get("runtime_deleted")
            ):
                return None
            if target_state in {"retained_idle", "ready"} and target.get("current_job_id") in {None, job["id"]}:
                return None
            return {
                "queue_state": "waiting_instance",
                "queue_gpu": None if provider_name == "mock" else gpu_label,
                "queue_message": (
                    f"正在排队等待指定热机完成前序任务（{gpu_label} 队列）"
                    if provider_name == "colab"
                    else "正在排队等待指定热机完成前序任务"
                ),
            }

        req_acct = job.get("requested_account_id") or policy.get("account_id")
        for inst in owner_instances:
            if inst.get("provider", provider_name) != provider_name:
                continue
            if req_acct and inst.get("account_id") != req_acct:
                continue
            inst_state = str(inst.get("state") or "").lower()
            if inst_state not in {"ready", "retained_idle"} or inst.get("current_job_id") is not None:
                continue
            if inst.get("manual_stop_requested") or inst.get("runtime_deleted"):
                continue
            sig = job.get("compatibility_signature")
            if sig and inst.get("compatibility_signature") != sig:
                continue
            inst_spec = self._instance_spec_dict(inst, leases_by_id.get(inst.get("lease_id")))
            if self._spec_can_run_job(inst_spec, job, provider_name):
                return None

        active_instance_states = {"requested", "allocating", "preparing", "loading", "ready", "busy", "releasing", "cleanup_pending"}
        busy_instances = [
            inst
            for inst in owner_instances
            if inst.get("provider", provider_name) == provider_name
            and str(inst.get("state") or "").lower() in active_instance_states
            and not (str(inst.get("state") or "").lower() == "ready" and inst.get("current_job_id") is None)
        ]
        active_leases = [
            row
            for row in owner_leases
            if row.get("provider", provider_name) == provider_name
            and self._lease_blocks(row)
            and row.get("state") != "idle"
            and row.get("owner_job_id") != job["id"]
        ]

        if req_acct:
            candidate_accounts = [req_acct]
        else:
            if accounts is None:
                from app.users import accessible_accounts

                acct_rows = accessible_accounts(self.store, owner_id)
            else:
                acct_rows = accounts
            usable = [
                a.get("account_id") or a["id"]
                for a in acct_rows
                if self._account_allows_job(a, job.get("project_id"), provider_name)
            ]
            candidate_accounts = usable

        if max_conc is not None and provider_name != "mock":
            live_user_instances = [
                inst
                for inst in owner_instances
                if inst.get("provider", provider_name) != "mock"
                and str(inst.get("state") or "").lower()
                in {"requested", "allocating", "ready", "busy", "retained_idle", "releasing", "cleanup_pending", "unknown", "quarantined"}
            ]
            if len(live_user_instances) >= int(max_conc):
                return {
                    "queue_state": "waiting_capacity",
                    "queue_gpu": gpu_label,
                    "queue_message": f"已达到当前用户的并发实例上限（{int(max_conc)} 台），正在排队等待前序任务完成",
                }

        if candidate_accounts:
            busy_accounts = {
                acct
                for row in (*busy_instances, *active_leases)
                if (acct := row.get("account_id")) is not None
            }
            if any(acct not in busy_accounts for acct in candidate_accounts):
                return None
            relevant_instances = [inst for inst in busy_instances if inst.get("account_id") in set(candidate_accounts)]
            relevant_leases = [row for row in active_leases if row.get("account_id") in {None, *candidate_accounts}]
        else:
            relevant_instances = busy_instances
            relevant_leases = active_leases

        if not relevant_instances and not relevant_leases:
            return None

        same_spec_live = any(
            self._spec_can_run_job(
                self._instance_spec_dict(inst, leases_by_id.get(inst.get("lease_id"))),
                job,
                provider_name,
            )
            for inst in relevant_instances
        )
        if provider_name == "colab":
            if same_spec_live:
                message = f"正在排队等待前序 {gpu_label} 任务完成，完成后自动接力热机"
            else:
                message = f"当前账号有任务运行中，已排入 {gpu_label} 队列等待前序任务完成"
        else:
            message = "正在排队等待前序任务完成，完成后自动运行"
        return {
            "queue_state": "waiting_capacity",
            "queue_gpu": None if provider_name == "mock" else gpu_label,
            "queue_message": message,
        }

    def _service_instances(self) -> list[dict]:
        if self.instance_service is None:
            return []
        return self.instance_service.list(None)

    def _service_instance_for_job(self, job: dict) -> dict | None:
        instance_id = job.get("instance_id")
        if not instance_id or self.instance_service is None:
            return None
        return self.instance_service.get("owner" if job.get("shared_instance") else job.get("owner_id"), instance_id)

    def _lifecycle(self, job: dict) -> str:
        policy = job.get("execution_policy") or {}
        lifecycle = policy.get("lifecycle") or policy.get("mode")
        if lifecycle == "ephemeral":
            return "save"
        if lifecycle in {"save", "batch", "smart", "retain"}:
            return lifecycle
        if policy.get("retention") in {True, "retain"} or job.get("retention_requested"):
            return "retain"
        return "save"

    def _instance_job(self, job: dict) -> dict:
        """Give InstanceService the legacy batch mode as an explicit lifecycle.

        Batch jobs created before v0.2 store ``mode=smart`` in their policy,
        while InstanceService deliberately reads ``lifecycle``.  Translate
        only the service-facing copy so the persisted legacy request remains
        unchanged and the instance service stays authoritative for retention.
        """
        lifecycle = self._lifecycle(job)
        policy = job.get("execution_policy") or {}
        if policy.get("lifecycle") == lifecycle:
            return job
        return {**job, "execution_policy": {**policy, "lifecycle": lifecycle}}

    def _is_v020_job(self, job: dict) -> bool:
        return self.instance_service is not None and not job.get("legacy_scheduler_only")

    def _allocate_instance(self, job: dict) -> dict:
        if not self._is_v020_job(job):
            return job
        if job.get("instance_id"):
            existing = self._service_instance_for_job(job)
            if (
                existing is None
                or existing.get("state") in {"deleted", "unknown", "releasing", "cleanup_pending", "quarantined"}
            ) and not self._lease(job):
                job = self._update(
                    "jobs",
                    job["id"],
                    {"instance_id": None, "instance_state": None, "instance_bound": False},
                    job.get("owner_id"),
                )
            else:
                return job
        try:
            kwargs = {}
            if self._provider_name(job) == "colab" and not _job_account_id(job):
                from app.users import accessible_accounts, is_registered_user

                from .google import GoogleService

                owner = job["owner_id"]
                if is_registered_user(self.store, owner):
                    eligible = set()
                    for account in accessible_accounts(self.store, owner):
                        if self._account_allows_job(account, job.get("project_id"), "colab"):
                            account_id = account.get("account_id") or account["id"]
                            with GoogleService(self.store, account["owner_id"], account_id=account_id) as google:
                                if google.status()["colab"]["connected"]:
                                    eligible.add(account_id)
                    kwargs["verified_account_ids"] = eligible
            instance = self._instance_call("allocate", self._instance_job(job), **kwargs)
        except RetainedLeasePending:
            return job
        except InstanceConflict as exc:
            if str(exc) == "shared operation pending" or self._capacity_wait_info(job):
                return job
            return self._begin_failure(job, "gpu_instance_allocation_failed", self._safe_error(exc))
        except Exception as exc:
            return self._begin_failure(job, "gpu_instance_allocation_failed", self._safe_error(exc))
        if instance is None:
            return job
        if instance.get("is_shared"):
            job = self._get("jobs", job["id"], job["owner_id"])
            return self._merge_instance(job, instance)
        # Retarget a legacy idle lease before merging the instance metadata so
        # the lease handoff and job mirror cannot briefly disagree.
        job = self._reuse_instance_lease(job, instance)
        return self._merge_instance(job, instance)

    def _reuse_instance_lease(self, job: dict, instance: dict | None) -> dict:
        """Retarget a retained lease under the same admission fence as claim/allocate."""
        with self.db_store.admission_lock(timeout=1.0) as acquired:
            if not acquired:
                return job
            return self._reuse_instance_lease_locked(job, instance)

    def _reuse_instance_lease_locked(self, job: dict, instance: dict | None) -> dict:
        """Retarget the retained instance's lease instead of creating a second runtime."""
        if not self._is_v020_job(job) or not isinstance(instance, dict):
            return job
        lease_id = instance.get("lease_id")
        if not isinstance(lease_id, str) or not lease_id:
            return job
        lease = self._get("leases", lease_id, job.get("owner_id"))
        if not lease or lease.get("shared_keepalive") or lease.get("state") != "idle":
            return job
        deadline = lease.get("deadline_epoch")
        idle_deadline = lease.get("idle_deadline_at")
        if idle_deadline is not None and self.clock() >= float(idle_deadline):
            return job
        if deadline is not None and self.clock() >= float(deadline):
            return job
        handle = lease.get("handle")
        lease_patch = {
            "state": "active",
            "owner_job_id": job["id"],
            "current_job_id": job["id"],
            "idle_deadline_at": None,
            "last_active_at": self.clock(),
        }
        if isinstance(handle, dict):
            lease_patch["handle"] = {
                **handle,
                "job_id": job["id"],
                "owner_job_id": job["id"],
            }
        self._update("leases", lease_id, lease_patch, job.get("owner_id"))
        job_patch = {"lease_id": lease_id}
        if deadline is not None:
            job_patch["deadline_epoch"] = deadline
        return self._update("jobs", job["id"], job_patch, job.get("owner_id"))

    def _bind_instance_lease(self, job: dict, lease: dict) -> tuple[dict, dict]:
        if not self._is_v020_job(job) or not job.get("instance_id"):
            return job, lease
        if lease.get("instance_id") == job.get("instance_id") and lease.get("instance_bound"):
            return job, lease
        try:
            instance = self._instance_call("bind_lease", self._instance_job(job), lease)
        except Exception as exc:
            raise SchedulerError(f"实例租约绑定冲突：{self._safe_error(exc)}") from exc
        patch = {"instance_id": job["instance_id"], "instance_bound": True}
        if job.get("account_id"):
            patch["account_id"] = job["account_id"]
        lease = self._update("leases", lease["id"], patch, lease.get("owner_id"))
        if instance:
            job = self._merge_instance(job, instance)
        return job, lease

    def _mark_instance(self, method: str, job: dict, **kwargs) -> dict:
        if not self._is_v020_job(job) or not job.get("instance_id"):
            return job
        try:
            instance = self._instance_call(method, self._instance_job(job), **kwargs)
        except Exception as exc:
            logging.getLogger(__name__).warning("instance %s failed: %s", method, self._safe_error(exc))
            return job
        return self._merge_instance(job, instance)

    def _complete_instance(self, job: dict, success: bool) -> tuple[dict, dict | None]:
        """Let InstanceService decide whether a completed job is retained or released."""
        if not self._is_v020_job(job) or not job.get("instance_id"):
            return job, None
        if job.get("instance_completion_recorded"):
            return job, self._service_instance_for_job(job)
        try:
            instance = self._instance_call("complete", self._instance_job(job), success=success)
        except Exception as exc:
            raise SchedulerError(f"instance completion failed: {self._safe_error(exc)}") from exc
        if isinstance(instance, dict) and instance.get("state") == "retained_idle":
            policy = job.get("execution_policy") or {}
            idle_seconds = policy.get("idle_seconds") if policy.get("mode") == "smart" else None
            if idle_seconds is not None:
                # Batch smart mode specifies seconds; apply it through the service's CAS path.
                instance = self._instance_call(
                    "retention",
                    job.get("owner_id"),
                    self._instance_id(instance),
                    "smart",
                    float(idle_seconds) / 60.0,
                    f"scheduler-smart:{job['id']}",
                )
        live = self._get("jobs", job["id"], job.get("owner_id"))
        if (
            live is None
            or live.get("state") not in self._CLEANUP_STATES
            or live.get("attempt_id") != job.get("attempt_id")
        ):
            return live or job, instance if isinstance(instance, dict) else self._service_instance_for_job(job)
        job = self._merge_instance(job, instance)
        job = self._update(
            "jobs", job["id"], {"instance_completion_recorded": True}, job.get("owner_id")
        )
        return job, instance if isinstance(instance, dict) else self._service_instance_for_job(job)

    def _record_instance_usage(self, job: dict, instance: dict | None, ended_at: float) -> None:
        """Close one idempotent instance-lifetime segment after remote deletion."""
        if not self._is_v020_job(job):
            return
        instance_id = job.get("instance_id") or self._instance_id(instance)
        if not instance_id:
            return
        instance = instance if isinstance(instance, dict) else {}
        started_at = (
            instance.get("allocation_requested_at")
            or job.get("started_epoch")
            or job.get("started_at")
        )
        confirmed_at = instance.get("deletion_confirmed_at") or ended_at
        started_epoch = self._instance_epoch(started_at)
        confirmed_epoch = self._instance_epoch(confirmed_at) or float(ended_at)
        elapsed_minutes = (
            max(0.0, confirmed_epoch - started_epoch) / 60.0
            if started_epoch is not None
            else 0.0
        )
        is_mock = self._provider_name(job) == "mock"
        rate = float(job.get("unit_rate") or self.config.unit_rate or 0.0)
        payload = {
            "instance_id": instance_id,
            "job_id": job.get("id"),
            "segment_key": f"instance-lifetime:{instance_id}",
            "allocation_requested_at": started_at,
            "deletion_confirmed_at": confirmed_at,
            "started_at": started_at,
            "ended_at": confirmed_at,
            "estimated_units": 0.0 if is_mock else elapsed_minutes * rate,
            # Provider billing is not available at deletion time; never invent CU.
            "actual_units": None,
        }
        self.instance_service.record_usage(job.get("owner_id"), payload)

    def _mark_instance_deleted(self, job: dict) -> dict:
        """Record deletion only after the provider has explicitly confirmed it."""
        if not self._is_v020_job(job) or not job.get("instance_id"):
            return job
        try:
            instance = self._instance_call(
                "mark_deleted", job.get("owner_id"), job["instance_id"],
                remote_deleted=True, expected_version=job.get("_cleanup_instance_version"),
            )
            self._record_instance_usage(job, instance, self.clock())
        except Exception as exc:
            raise SchedulerError(f"instance deletion confirmation failed: {self._safe_error(exc)}") from exc
        # Watchdog orphan cleanup has no job row to mirror; the ledger still
        # closes against the instance service and the lease can be finalized.
        live = self._get("jobs", job["id"], job.get("owner_id"))
        if live is None:
            return job
        # Never resurrect a deleted instance onto a job that was already requeued or rebound.
        if live.get("instance_id") != job.get("instance_id"):
            return live
        return self._merge_instance(job, instance)

    def _close_unstarted_instance(self, job: dict, lease: dict) -> dict:
        """任务在创建运行时之前就失败时，远端没有机器可删，实例直接收尾。

        否则实例会一直停在「释放中」，看起来像失败后还在继续跑。
        """
        if not self._is_v020_job(job) or not job.get("instance_id"):
            return job
        if lease.get("handle") or int(lease.get("create_attempts") or 0):
            return job
        instance = self._service_instance_for_job(job)
        if (
            not instance
            or instance.get("state") != "releasing"
            or instance.get("lease_id") not in (None, lease["id"])
            or instance.get("current_job_id") not in (None, job["id"])
        ):
            return job
        instance = self._instance_call("mark_deleted", job.get("owner_id"), job["instance_id"], confirmed=True)
        live = self._get("jobs", job["id"], job.get("owner_id"))
        if live is None or live.get("instance_id") != job.get("instance_id"):
            return live or job
        return self._merge_instance(job, instance)

    def _factory(self, factory: Callable, job: dict):
        """Injected adapters take ``job`` and optionally the base Store."""
        import inspect

        parameters = inspect.signature(factory).parameters.values()
        positional = [p for p in parameters if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        if any(p.kind == p.VAR_POSITIONAL for p in parameters) or len(positional) >= 2:
            return factory(job, self.db_store)
        return factory(job)

    def _provider(self, job: dict):
        if job.get("shared_instance") and job.get("lease_id"):
            job = dict(job, owner_id="owner")
        return self._factory(self.provider_factory, job)

    def _executor(self, job: dict):
        if job.get("shared_instance") and job.get("lease_id"):
            job = dict(job, owner_id="owner")
        return self._factory(self.executor_factory, job)

    def _trusted_plugin_cleanup(self, job: dict, lease: dict | None) -> dict:
        """Run trusted-plugin lifecycle hooks without taking ownership from the provider.

        The provider remains authoritative for runtime deletion.  Plugin hook
        failures are therefore recorded as bounded internal status and never
        change the cleanup path or expose plugin exception text to the caller.
        """
        if not lease or not lease.get("handle") or not job.get("execution_id"):
            return job
        try:
            executor = self._executor(job)
        except Exception as exc:  # noqa: BLE001 - plugin discovery must not block provider cleanup
            logging.getLogger(__name__).warning(
                "trusted plugin executor unavailable during cleanup: %s", type(exc).__name__
            )
            return job
        with _managed(executor):
            if not isinstance(executor, TrustedExecutorAdapter):
                return job

            handle = self._lease_handle(lease)
            cancel_requested = bool(job.get("cancel_requested")) or job.get("requested_outcome") == "cancelled"
            if cancel_requested and job.get("trusted_plugin_cancel_succeeded") is not True:
                try:
                    executor.cancel(handle, job)
                    patch = {"trusted_plugin_cancel_succeeded": True, "trusted_plugin_cancel_error": None}
                except Exception as exc:  # noqa: BLE001 - provider cleanup remains authoritative
                    logging.getLogger(__name__).warning("trusted plugin cancel failed: %s", type(exc).__name__)
                    patch = {"trusted_plugin_cancel_error": "trusted_plugin_cancel_failed"}
                job = self._update("jobs", job["id"], patch, job.get("owner_id"))

            if job.get("trusted_plugin_cleanup_succeeded") is True:
                return job
            try:
                executor.cleanup(handle, job)
                patch = {"trusted_plugin_cleanup_succeeded": True, "trusted_plugin_cleanup_error": None}
            except Exception as exc:  # noqa: BLE001 - provider cleanup remains authoritative
                logging.getLogger(__name__).warning("trusted plugin cleanup failed: %s", type(exc).__name__)
                patch = {"trusted_plugin_cleanup_error": "trusted_plugin_cleanup_failed"}
            return self._update("jobs", job["id"], patch, job.get("owner_id"))

    def _list(self, kind: str, owner_id: str | None = None) -> list[dict]:
        return list(self.store.list(kind, owner_id=owner_id))

    def _get(self, kind: str, record_id: str, owner_id: str | None = None) -> dict | None:
        return self.store.get(kind, record_id, owner_id=owner_id)

    def _create(self, kind: str, owner_id: str, data: dict, record_id: str | None = None) -> dict:
        return self.store.create(kind, owner_id, data, record_id=record_id)

    def _update(self, kind: str, record_id: str, patch: dict, owner_id: str | None = None) -> dict:
        return self.store.update(kind, record_id, patch, owner_id=owner_id)

    def _event(self, job: dict, state: str, message: str, progress: float | None = None) -> None:
        self.store.event(job["id"], job.get("owner_id"), state, message, progress)

    def _set_state(self, job: dict, state: str, message: str, **patch) -> dict:
        if state in TERMINAL_STATES:
            # Worker and watchdog can both finish the same cleanup; only the first one records it.
            current = self.store.get("jobs", job["id"], job.get("owner_id")) or job
            if current.get("state") == state:
                return current
        if job.get("prep"):
            message = _PREP_TEXT.get(message, message.replace("GPU", "CPU"))
        return self.store.transition_job(
            job["id"], job.get("owner_id"), state, message, patch, self.clock(),
            expected_state=job.get("state"),
            expected_execution_id=job.get("execution_id"),
            expected_attempt_id=job.get("attempt_id"),
        )

    def _provider_name(self, job: dict) -> str:
        return job.get("provider") or (job.get("execution_policy") or {}).get("provider", "mock")

    def _compute_allowed(self, job: dict, account_id: str | None = None) -> bool:
        if self._provider_name(job) != "colab":
            return True
        from app.users import accessible_accounts, effective_compute_policy, resolve_account_for_user

        owner = job["owner_id"]
        limits = effective_compute_policy(self.store, owner, self.config)
        if not limits["is_registered"]:
            return True
        if not limits["allow_real_gpu"]:
            return False
        if job.get("shared_instance") and job.get("lease_id"):
            return self._lease(job) is not None
        if not account_id and any(shared_candidates(self.store, job, self.clock(), self.config)):
            return True
        account_id = account_id or _job_account_id(job)
        if account_id:
            account = resolve_account_for_user(self.store, owner, account_id)
            return bool(account and self._account_allows_job(account, job.get("project_id"), "colab"))
        if owner == "owner":
            # Legacy owner-wide OAuth can be materialized as a default account on demand.
            return True
        return any(
            self._account_allows_job(account, job.get("project_id"), "colab")
            for account in accessible_accounts(self.store, owner)
        )

    def _effective_runtime(self, job: dict) -> int:
        from app.users import effective_compute_policy

        user_policy = effective_compute_policy(self.store, job.get("owner_id"), self.config)
        cap = min(int(self.config.max_runtime_minutes), int(user_policy.get("max_runtime_minutes") or self.config.max_runtime_minutes))
        requested = job.get("max_runtime_minutes")
        if requested is None:
            requested = (job.get("execution_policy") or {}).get("max_runtime_minutes")
        requested = cap if requested is None else int(requested)
        if requested <= 0:
            raise SchedulerError("max runtime must be positive")
        return min(requested, cap)

    def _usage_totals(self, owner_id: str, *, exclude_job_id: str | None = None, releasing_job_id=None) -> tuple[float, float]:
        now = self.clock()
        daily = monthly = 0.0
        for row in self._list("usage", owner_id):
            units = float(row.get("units") or 0)
            day, month = rolling_usage_units(row, units, now)
            daily += day
            monthly += month
        for row in self.store.list("jobs", owner_id, states=ACTIVE_STATES, include_snapshot=False):
            if row.get("id") in (exclude_job_id, releasing_job_id):
                continue
            if row.get("budget_reserved"):
                units = float(row["budget_reserved"])
                daily += units
                monthly += units
        return daily, monthly

    def _reserve_budget(self, job: dict, provider: Any, *, releasing_job_id=None) -> tuple[bool, str | None, dict]:
        # The requested provider remains authoritative even when a test double
        # is injected for a colab job.
        is_mock = self._provider_name(job) == "mock"
        raw_units = job.get("budget_units", job.get("estimated_units"))
        if raw_units is None and self.config.unit_rate is not None:
            raw_units = self._effective_runtime(job) * self.config.unit_rate
        if raw_units is None:
            if is_mock:
                raw_units = 0.0
            else:
                return False, "gpu_budget_unknown", {"error_message": "real GPU task has no unit estimate"}
        try:
            units = float(raw_units)
        except (TypeError, ValueError):
            return False, "gpu_budget_invalid", {"error_message": "estimated units are invalid"}
        from app.users import effective_compute_policy

        user_policy = effective_compute_policy(self.store, job.get("owner_id"), self.config)
        max_job_cap = float(user_policy.get("max_job_units") if user_policy.get("is_registered") else self.config.max_job_units)
        if not math.isfinite(units) or units < 0 or units > max_job_cap:
            return False, "gpu_budget_exceeded", {"error_message": "单任务算力预算不足"}
        if is_mock:
            return True, None, {"simulated_units": units}
        reason = self.period_budget_error(job["owner_id"], units, job.get("id"), releasing_job_id)
        if reason:
            return False, "gpu_budget_exceeded", {"error_message": reason}
        return True, None, {"budget_reserved": units}

    def within_period_budget(self, owner_id, units, job_id=None, releasing_job_id=None):
        return not self.period_budget_error(owner_id, units, job_id, releasing_job_id)

    def period_budget_error(self, owner_id, units, job_id=None, releasing_job_id=None):
        from app.users import effective_compute_policy

        from .budgets import global_limits

        limits = effective_compute_policy(self.store, owner_id, self.config)
        scopes = [(None, *global_limits(self.store, self.config.daily_units, self.config.monthly_units)),
                  (owner_id, limits["daily_units"], limits["monthly_units"])]
        for scope, day, month in scopes:
            daily, monthly = self._usage_totals(scope, exclude_job_id=job_id, releasing_job_id=releasing_job_id)
            layer = "全局" if scope is None else "个人"
            if day is not None and daily + units > day:
                return f"{layer}日预算不足（近 24 小时，含预留）"
            if month is not None and monthly + units > month:
                return f"{layer}月预算不足（近 31 天，含预留）"
        return None

    def _validate(self, job: dict) -> dict:
        if not self.config.enabled:
            return self._set_state(
                job,
                "failed",
                "GPU scheduler is disabled",
                error_code="gpu_disabled",
                error_message="GPU is disabled",
            )
        if not self._compute_allowed(job):
            return self._begin_failure(job, "gpu_account_unavailable", "当前用户的真实算力权限或账号分配已变更")
        try:
            runtime = self._effective_runtime(job)
            with _managed(self._provider(job)) as provider:
                from app.users import is_registered_user

                choose_account_first = (
                    self._is_v020_job(job) and not _job_account_id(job)
                    and is_registered_user(self.store, job["owner_id"])
                )
                if self._provider_name(job) != "mock" and job.get("requested_spec") and not choose_account_first and not job.get("shared_instance"):
                    try:
                        self._select_spec(job, provider)
                    except ProviderUnavailable as exc:
                        return self._begin_failure(job, "gpu_provider_unavailable", self._safe_error(exc))
                    except Exception as exc:
                        return self._begin_failure(job, "gpu_spec_invalid", self._safe_error(exc))
                ok, code, patch = self._reserve_budget(job, provider)
        except Exception as exc:
            return self._set_state(
                job,
                "failed",
                "GPU provider unavailable",
                error_code="gpu_provider_unavailable",
                error_message=self._safe_error(exc),
            )
        if not ok:
            if job.get("lease_id") or job.get("instance_id"):
                return self._begin_failure(
                    job,
                    code or "gpu_budget_exceeded",
                    str(patch.get("error_message") or "GPU budget rejected"),
                )
            return self._set_state(job, "failed", "GPU budget rejected", error_code=code, **patch)
        patch.update({"max_runtime_minutes": runtime, "validated_epoch": self.clock()})
        return self._set_state(job, "waiting_for_capacity", "GPU job validated", **patch)

    def _leases_for(self, owner_id: str | None = None) -> list[dict]:
        return self._list("leases", owner_id)

    @staticmethod
    def _lease_blocks(lease: dict) -> bool:
        return lease.get("state") in {"creating", "active", "busy", "idle", "cleanup_pending", "quarantined", "releasing", "deleting"}

    def _has_capacity_blocker(self, job: dict) -> bool:
        return any(self._lease_blocks(x) and x.get("owner_job_id") != job["id"] for x in self._leases_for())

    def _await_prep(self, job: dict) -> bool:
        """A GPU job waits for its workflow's CPU cache prep; the prep job is created on the first miss.

        One failed or cancelled prep stops the waiting (the job then runs uncached); it is never retried here.
        """
        if job.get("shared_instance") or (self._provider_name(job) == "colab" and any(shared_candidates(self.store, job, self.clock(), self.config))):
            return False
        snapshot = job.get("snapshot") or {}
        sha = snapshot.get("workflow_sha256")
        if (
            self._provider_name(job) != "colab"
            or snapshot.get("prep")
            or snapshot.get("system_smoke")
            or not sha
            or not (snapshot.get("manifest") or {}).get("weight_files")
            or os.getenv("GPU_PREP", "on").strip().lower() == "off"
        ):
            return False
        drive_account_id = job.get("drive_account_id")
        from app.users import CATALOG_OWNER_ID, credential_owner_for_account, is_registered_user

        compute_account_id = _job_account_id(job)
        acct_owner = credential_owner_for_account(self.store, job["owner_id"], compute_account_id) or job["owner_id"]
        if not drive_account_id and compute_account_id:
            from .accounts import AccountService

            drive_account_id = AccountService(self.store, acct_owner).resolve_drive_account_id(compute_account_id)
        if not drive_account_id and job["owner_id"] != CATALOG_OWNER_ID and is_registered_user(self.store, job["owner_id"]):
            # The provider will restore through the selected account once allocation binds it.
            return False
        preps = prep_jobs_for(self.store, job["owner_id"], snapshot, drive_account_id=drive_account_id)
        # Reuse shared completed/in-flight cache preps from the shared catalog/pool owner without exposing their job IDs.
        shared_preps = (
            prep_jobs_for(self.store, None, snapshot, drive_account_id=drive_account_id, exact_account=True)
            if drive_account_id and acct_owner == CATALOG_OWNER_ID
            else []
        )
        done = next((p for p in preps if p["state"] == "completed"), None)
        if done:
            if done["id"] == job.get("prep_job_id") and job.get("prep_seconds") is None:
                # The prep ran for this job: show it as this job's first stage.
                spent = round(sum((done.get("worker_timings") or {}).values()), 1)
                self._update("jobs", job["id"], {"prep_seconds": spent}, job.get("owner_id"))
            return False
        if any(p["state"] == "completed" for p in shared_preps):
            return False
        active = next((p for p in preps if p["state"] in ACTIVE_STATES), None)
        if active:
            if job.get("prep_job_id") != active["id"]:
                self._update("jobs", job["id"], {"prep_job_id": active["id"]}, job.get("owner_id"))
            return True
        if any(p["state"] in ACTIVE_STATES for p in shared_preps):
            return True
        if preps:
            return False
        with self.db_store.dispatch_lock() as acquired:
            if not acquired:
                return True
            meta = {
                "workflow_sha256": sha,
                "model_id": job.get("model_id"),
                "workflow_key": job.get("workflow_key"),
                "workflow_version": job.get("workflow_version"),
                "account_id": job.get("account_id") or job.get("requested_account_id"),
                "drive_account_id": drive_account_id,
            }
            prep = create_prep_job(
                self.store, job["owner_id"], job.get("project_id"), snapshot, meta,
                prep_idempotency_key(cache_key(snapshot), drive_account_id or ""), for_job_id=job["id"],
            )
        self._update("jobs", job["id"], {"prep_job_id": prep["id"]}, job.get("owner_id"))
        self._event(job, "waiting_for_capacity", "准备缓存（CPU）：为这个任务自动准备环境和模型缓存，完成后自动开始", None)
        return True

    def _lease(self, job: dict) -> dict | None:
        if job.get("lease_id"):
            if job.get("shared_instance"):
                lease = self._get("leases", job["lease_id"], "owner")
                if (lease and lease.get("shared_keepalive") is True and lease.get("owner_job_id") == job["id"]
                        and lease.get("active_job_owner_id") == job["owner_id"]
                        and lease.get("instance_id") == job.get("instance_id")):
                    return lease
                return None
            lease=self._get("leases", job["lease_id"], job.get("owner_id"))
            return lease if lease and lease.get('owner_job_id')==job['id'] else None
        return next(
            (x for x in self._leases_for(job.get("owner_id")) if x.get("owner_job_id") == job["id"]
             and not (job.get('attempt_retry_keys') and x.get('state')=='deleted')), None
        )

    def _ensure_lease(self, job: dict) -> dict:
        current = self._lease(job)
        if current:
            return current
        request_id, runtime_id = str(uuid.uuid4()), f"studio-{uuid.uuid4().hex}"
        now = self.clock()
        deadline = job.get("deadline_epoch")
        if deadline is None:
            deadline = now + self._effective_runtime(job) * 60
        payload = {
            "owner_job_id": job["id"],
            "provider": self._provider_name(job),
            "state": "creating",
            "request_id": request_id,
            "runtime_id": runtime_id,
            "created_epoch": now,
            "last_seen": now,
            "delete_attempts": 0,
            "create_attempts": 0,
            "deadline_epoch": deadline,
        }
        for key in ("instance_id", "account_id"):
            if job.get(key) is not None:
                payload[key] = job[key]
        return self._create("leases", job["owner_id"], payload)

    _INSTANCE_ERROR_ZH = {
        "instance is owned by another job": "该实例已被其他任务占用",
        "unknown instance cannot be advanced": "实例处于未知状态，无法继续推进",
        "job already belongs to another instance": "当前任务已绑定到其他实例",
        "job has no instance": "当前任务未关联到有效实例",
        "instance version conflict": "实例状态发生并发更新冲突",
        "instance can no longer be retained": "当前实例已不可继续保留",
        "idempotency key was used with a different body": "相同幂等键被用于不同请求参数",
    }

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        """Expose only messages from deliberately safe adapter/domain exception classes."""
        if not isinstance(exc, (ComputeError, GoogleError, MCPError, InstanceServiceError)):
            logging.getLogger(__name__).warning("unexpected GPU error: %s: %s", type(exc).__name__, str(exc)[:300])
            return f"GPU operation failed ({type(exc).__name__})"
        raw = str(exc).strip()
        if isinstance(exc, InstanceServiceError):
            raw = Scheduler._INSTANCE_ERROR_ZH.get(raw, raw)
        message = raw.replace("token", "[redacted]").replace("secret", "[redacted]")
        return message[:1400] or "GPU operation failed"

    @staticmethod
    def _runtime_id(provider: str, runtime_id: str) -> str:
        if provider == "colab":
            return f"runtimes/{runtime_id}"
        return f"mock-runtime-{runtime_id}"

    def _lease_handle(self, lease: dict) -> dict | None:
        """The lease's runtime handle, always owned by the lease's current owner job.

        Lease reuse (handoff / idle attach) moves owner_job_id; providers verify the handle against it,
        so a handle that still names an earlier job is re-owned (and persisted) before any provider call.
        """
        handle = lease.get("handle")
        owner = lease.get("owner_job_id")
        if not isinstance(handle, dict) or not isinstance(owner, str):
            return handle
        if handle.get("job_id") == owner and handle.get("owner_job_id") == owner:
            return handle
        fixed = {**handle, "job_id": owner, "owner_job_id": owner}
        self._update("leases", lease["id"], {"handle": fixed}, lease.get("owner_id"))
        return fixed

    def _intent_handle(self, job: dict, lease: dict) -> dict | None:
        """Build only a lease-owned handle; never infer a platform runtime name."""
        runtime_id = lease.get("runtime_id")
        if not (
            isinstance(runtime_id, str)
            and lease.get("owner_job_id") == job.get("id")
            and isinstance(lease.get("request_id"), str)
            and lease.get("request_id")
        ):
            return None
        handle = {
            "runtime_name": self._runtime_id(self._provider_name(job), runtime_id),
            "runtime_id": runtime_id,
            "request_id": lease["request_id"],
            "job_id": job["id"],
            "owner_job_id": job["id"],
            "owner_id": job.get("owner_id"),
            "intent": "gpu-studio",
        }
        if lease.get("operation_name"):
            handle["operation_name"] = lease["operation_name"]
        if self._provider_name(job) == "mock":
            handle["mock"] = True
        return handle

    @staticmethod
    def _spec_key(spec: dict) -> str | None:
        """Colab runtimespecs are identified by their ``key`` (variant/accelerator/shape)."""
        value = spec.get("key")
        if isinstance(value, dict):
            return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return value or None

    @staticmethod
    def _has_gpu(spec: dict) -> bool:
        key = spec.get("key")
        return isinstance(key, dict) and key.get("variant") in {"GPU", "VARIANT_GPU"}

    def _spec_fallback_enabled(self, job: dict) -> bool:
        snapshot = job.get("snapshot") or {}
        policy = job.get("execution_policy") or {}
        selection = policy.get("gpu_selection")
        unspecified = not (
            job.get("requested_spec") or policy.get("requested_spec")
            or (snapshot.get("manifest") or {}).get("compute_spec")
        )
        return (
            self._provider_name(job) == "colab"
            and not (job.get("prep") or snapshot.get("prep") or snapshot.get("system_smoke"))
            and not (job.get("requested_instance_id") or policy.get("instance_id") or policy.get("allocation") == "existing")
            and (selection == "auto" or (selection is None and unspecified))
        )

    def _candidate_specs(self, job: dict, specs: list[dict]) -> list[dict]:
        """Visit eligible GPU configurations once, in the machine list's order."""
        exhausted = set(job.get("exhausted_spec_keys") or [])
        ranked: list[dict] = []
        for spec in specs:
            key = self._spec_key(spec)
            if spec.get("eligible") is True and self._has_gpu(spec) and key not in exhausted:
                ranked.append(spec)
                exhausted.add(key)
        return ranked

    def _select_spec(self, job: dict, provider: Any) -> dict:
        try:
            specs = provider.list_specs()
        except Exception as exc:
            raise ComputeError(self._safe_error(exc)) from exc
        policy = job.get("execution_policy") or {}
        requested = job.get("requested_spec") or policy.get("requested_spec")
        requested_tuple: tuple[str, str, str] | None = None
        if isinstance(requested, str):
            requested_key = requested
        elif isinstance(requested, Mapping):
            if "key" in requested:
                requested_key = self._spec_key(dict(requested))
            else:
                extracted = self._extract_spec_dict(requested)
                requested_key = self._spec_key({"key": extracted}) if extracted else None
            requested_tuple = self._normalized_spec_tuple(requested)
        else:
            requested_key = None
        snapshot = job.get("snapshot") or {}
        smoke = snapshot.get("system_smoke") is True
        prep = snapshot.get("prep") is True
        if self._spec_fallback_enabled(job):
            candidates = self._candidate_specs(job, specs)
            if candidates:
                return candidates[0]
            raise ComputeError("机器列表中的可申请 GPU 规格已全部尝试")
        # 官方 runtimespecs 只返回 key(variant/accelerator/shape)。经审查的工作流在
        # manifest.compute_spec 写明已验证过的规格；用户也可以通过 gpu_selection=specific
        # 显式指定 GPU 规格；管理员冒烟按其请求的规格运行，缓存准备只用固定的 CPU 规格。
        manifest_spec = (snapshot.get("manifest") or {}).get("compute_spec")
        reviewed_key = self._spec_key({"key": manifest_spec})
        if prep:
            requested_key = reviewed_key = self._spec_key({"key": PREP_SPEC_KEY})
            requested_tuple = self._normalized_spec_tuple(PREP_SPEC_KEY)
        if requested_key is None:
            requested_key = reviewed_key
            requested_tuple = self._normalized_spec_tuple(manifest_spec)
        if not (smoke or snapshot.get("workflow_smoke") is True or reviewed_key is not None or requested_key is not None):
            raise ComputeError("没有符合工作流runtime的GPU规格")
        if smoke and requested_key is None:
            raise ComputeError("system smoke必须绑定已选择的GPU规格")
        for spec in specs:
            if spec.get("eligible") is not True or self._has_gpu(spec) == prep:
                continue
            if (
                requested_key is None
                or self._spec_key(spec) == requested_key
                or (requested_tuple is not None and self._normalized_spec_tuple(spec) == requested_tuple)
            ):
                return spec
        if policy.get("gpu_selection") == "specific" and requested_tuple is not None:
            shape_label = "高内存" if requested_tuple[2] == "SHAPE_HIGHMEM" else "标准内存"
            raise ComputeError(f"当前账号没有申请指定 GPU 规格 {requested_tuple[1]} ({shape_label}) 的资格")
        raise ComputeError("没有符合工作流runtime的GPU规格")

    def _recover_unknown_create(self, job: dict, lease: dict, provider: Any) -> str | bool:
        """Reconcile a create that may have succeeded before its response was lost."""
        handle = self._intent_handle(job, lease)
        if handle is None:
            return False
        try:
            if hasattr(provider, "recover_handle"):
                handle = provider.recover_handle(handle)
            status = provider.inspect(handle)
        except Exception as exc:
            self._update(
                "leases",
                lease["id"],
                {"last_error": self._safe_error(exc), "last_seen": self.clock()},
                job.get("owner_id"),
            )
            return False
        if status.get("deleted"):
            self._update("leases", lease["id"], {"last_seen": self.clock()}, job.get("owner_id"))
            return "absent"
        self._update(
            "leases",
            lease["id"],
            {"handle": handle, "state": "cleanup_pending", "last_seen": self.clock()},
            job.get("owner_id"),
        )
        try:
            response = provider.delete(handle)
            confirmed = response is True or (isinstance(response, dict) and response.get("deleted") is True)
        except Exception as exc:
            confirmed = False
            error = self._safe_error(exc)
        else:
            error = None
        if confirmed:
            now = self.clock()
            self._update("leases", lease["id"], {
                "state": "deleted", "last_seen": now, "remote_deleted": True, "remote_deleted_at": now,
                "remote_delete_source": "cleanup_provider_confirmation",
            }, job.get("owner_id"))
            try:
                self._mark_instance_deleted(job)
            except SchedulerError:
                # Durable confirmation lets cleanup/watchdog retry the local transition.
                logging.getLogger(__name__).warning("deferred instance deletion for lease %s", lease["id"])
            return "cleaned"
        self._update(
            "leases",
            lease["id"],
            {"last_error": error or "delete not confirmed", "last_seen": self.clock()},
            job.get("owner_id"),
        )
        return False

    def _allocation(self, job: dict) -> dict:
        # Persist intent under the short lock, then release it before provider I/O.
        with self.db_store.dispatch_lock() as acquired:
            if not acquired:
                return job
            if job.get("shared_instance") and not self._lease(job):
                return self._begin_failure(job, "gpu_lease_missing", "共享租约已失效")
            lease = self._ensure_lease(job)
        if job.get("lease_id") != lease["id"]:
            job = self._update("jobs", job["id"], {"lease_id": lease["id"]}, job.get("owner_id"))
        if lease.get("state") in {"cleanup_pending", "releasing", "deleting", "quarantined", "deleted"}:
            return self._begin_failure(job, "gpu_allocation_aborted", "GPU allocation entered cleanup before execution; retry after release")
        try:
            job, lease = self._bind_instance_lease(job, lease)
        except SchedulerError as exc:
            return self._begin_failure(job, "gpu_instance_conflict", str(exc))
        try:
            provider = self._provider(job)
        except Exception as exc:
            return self._begin_failure(job, "gpu_provider_unavailable", self._safe_error(exc))
        with _managed(provider):
            return self._allocate_runtime(job, lease, provider)

    def _allocate_runtime(self, job, lease, provider):
        # Only now is the account known for automatic allocation. Do not sample
        # while queued, validating a draft, or holding the dispatch lock.
        aid = job.get("account_id")
        if (aid and self._provider_name(job) == "colab" and not job.get("shared_instance")
                and job.get("ccu_baseline_lease") != lease.get("id")):
            from . import ccu

            # A sibling already active now can finish before our closing sample.
            overlap = ccu.active_lease_count(self.store, job["owner_id"], aid, exclude_lease_id=lease["id"]) > 0
            baseline = ccu.maybe_sample_balance(self.store, job["owner_id"], aid) or {}
            job = self._update("jobs", job["id"], {
                "ccu_baseline_lease": lease["id"],
                "ccu_before": baseline.get("balance"),
                "ccu_before_at": baseline.get("at"),
                "ccu_overlap": overlap or (bool(baseline.get("assignments")) and not lease.get("handle")),
            }, job["owner_id"])
        if lease.get("handle"):
            patch: dict[str, Any] = {
                "queue_state": None,
                "queue_gpu": None,
                "queue_message": None,
            }
            if lease.get("request_id") and not job.get("request_id"):
                patch["request_id"] = lease["request_id"]
            if lease.get("runtime_id") and not job.get("runtime_id"):
                patch["runtime_id"] = lease["runtime_id"]
            if lease.get("deadline_epoch") is not None and not job.get("deadline_epoch"):
                patch["deadline_epoch"] = lease["deadline_epoch"]
            if not job.get("started_epoch"):
                patch["started_epoch"] = self.clock()
            if not job.get("started_at"):
                patch["started_at"] = self.clock()
            return self._set_state(job, "preparing", "GPU runtime allocation recovered", **patch)
        try:
            if isinstance(provider, DisabledProvider):
                raise ProviderUnavailable(provider.reason)
            spec = lease.get("selected_spec") if lease.get("create_attempts") else None
            if spec is None:
                spec = (
                    {"provider": self._provider_name(job)}
                    if self._provider_name(job) == "mock"
                    else self._select_spec(job, provider)
                )
        except ProviderUnavailable as exc:
            return self._begin_failure(job, "gpu_provider_unavailable", self._safe_error(exc))
        except Exception as exc:
            return self._begin_failure(job, "gpu_spec_invalid", self._safe_error(exc))
        if (
            self._spec_fallback_enabled(job)
            and isinstance(spec, dict)
            and spec.get("key")
            and self._spec_key(job.get("requested_spec") or {}) != self._spec_key(spec)
        ):
            job = self._update(
                "jobs", job["id"],
                {"requested_spec": spec, "execution_policy": {**(job.get("execution_policy") or {}), "gpu_selection": "auto"}},
                job.get("owner_id"),
            )
        attempts = int(lease.get("create_attempts") or 0)
        if attempts > self.config.create_retries:
            return self._begin_failure(job, "gpu_create_failed", "GPU runtime allocation failed")
        # Serialize the first create intent with account/global budget edits.
        # A previous attempt may already own a remote VM and must keep its recovery path.
        first_create = attempts == 0 and self._provider_name(job) == "colab" and not job.get("shared_instance")
        with self.db_store.admission_lock() if first_create else nullcontext(True) as acquired:
            if not acquired:
                return job
            if first_create:
                try:
                    if self._is_v020_job(job) and job.get("instance_id"):
                        self._instance_call("recheck_create_budget", job)
                    reason = self.period_budget_error(job["owner_id"], float(job.get("budget_reserved") or 0), job["id"])
                    if reason:
                        raise BudgetError(reason)
                except BudgetError as exc:
                    return self._begin_failure(job, "gpu_budget_exceeded", str(exc))
                except InstanceConflict as exc:
                    return self._begin_failure(job, "gpu_instance_conflict", str(exc))
            attempts += 1
            lease = self._update("leases", lease["id"], {
                "create_attempts": attempts,
                "create_started": self.clock(),
                "selected_spec": spec,
                "last_seen": self.clock(),
            }, job.get("owner_id"))
        try:
            handle = provider.create(spec, lease["request_id"], job["id"], lease["runtime_id"])
            if not isinstance(handle, dict) or not handle.get("runtime_name"):
                raise ComputeError("provider returned an unknown runtime handle")
            if hasattr(provider, "bind_owner"):
                handle = provider.bind_owner(handle, job.get("owner_id"))
            handle = {
                **handle,
                "runtime_id": lease["runtime_id"],
                "request_id": lease["request_id"],
                "job_id": job["id"],
                "owner_job_id": job["id"],
                "owner_id": job.get("owner_id"),
            }
        except ProviderUnavailable as exc:
            return self._begin_failure(job, "gpu_provider_unavailable", self._safe_error(exc))
        except ColabAllocationError as exc:
            return self._allocation_failed(job, exc)
        except Exception:
            recovered = self._recover_unknown_create(job, lease, provider)
            if recovered == "cleaned":
                return self._begin_failure(job, "gpu_create_failed", "GPU runtime allocation failed")
            if recovered is False and attempts > self.config.create_retries:
                return self._begin_failure(job, "gpu_create_failed", "GPU runtime allocation failed")
            return job
        self._update(
            "leases",
            lease["id"],
            {"state": "active", "handle": handle, "last_seen": self.clock()},
            job.get("owner_id"),
        )
        return self._set_state(
            job,
            "preparing",
            "GPU runtime allocated",
            request_id=lease["request_id"],
            runtime_id=lease["runtime_id"],
            deadline_epoch=lease["deadline_epoch"],
            started_epoch=self.clock(),
            started_at=self.clock(),
        )

    def _begin_failure(self, job: dict, code: str, message: str) -> dict:
        current = self.store.get("jobs", job["id"], job.get("owner_id"))
        if current and current.get("state") in TERMINAL_STATES | {"cleaning_up", "cleanup_pending"}:
            return current
        lease = self._lease(job)
        # No provider create was attempted, so a lease without a handle cannot
        # refer to an external runtime. Mark it reconciled without an API call.
        if lease and not lease.get("handle") and not int(lease.get("create_attempts") or 0):
            self._update(
                "leases", lease["id"], {"state": "deleted", "last_seen": self.clock()}, job.get("owner_id")
            )
        if lease:
            return self._set_state(
                job,
                "cleaning_up",
                message,
                requested_outcome="failed",
                error_code=code,
                error_message=message,
                cleanup_final_state="failed",
            )
        return self._set_state(
            job, "failed", message, requested_outcome="failed", error_code=code, error_message=message
        )

    def _allocation_failed(self, job: dict, exc: ColabAllocationError) -> dict:
        if exc.reason in {"DENYLISTED", "QUOTA_EXCEEDED_USAGE_TIME"}:
            return self._begin_failure(job, "gpu_account_quota_denied", str(exc))
        unavailable = exc.reason in {
            "NO_RUNTIMES",
            "CAPACITY_UNAVAILABLE",
            "ACCELERATOR_UNAVAILABLE",
            "QUOTA_DENIED",
            "QUOTA_DENIED_REQUESTED_VARIANTS",
            "GCE_QUOTA_EXCEEDED",
        }
        code = "gpu_capacity_unavailable" if unavailable else "gpu_allocation_failed"
        return self._begin_failure(job, code, str(exc))

    def _expired(self, job: dict) -> bool:
        lease = self._lease(job)
        deadline = job.get("deadline_epoch") or (lease or {}).get("deadline_epoch")
        return deadline is not None and self.clock() > float(deadline)

    def _prepare(self, job: dict) -> dict:
        lease = self._lease(job)
        if not lease or not lease.get("handle"):
            return self._begin_failure(job, "gpu_lease_missing", "GPU lease is missing")
        try:
            with _managed(self._provider(job)) as provider:
                status = provider.inspect(self._lease_handle(lease))
        except Exception as exc:
            return self._begin_failure(job, "gpu_runtime_inspect_failed", self._safe_error(exc))
        if status.get("allocation_failed"):
            return self._allocation_failed(job, ColabAllocationError(
                status.get("allocation_error_code"), status.get("allocation_failure_reason")))
        if status.get("deleted"):
            return self._begin_failure(job, "gpu_runtime_missing", "GPU runtime disappeared")
        if status.get("ready"):
            job = self._mark_instance("mark_ready", job)
            return self._set_state(job, "loading", "GPU runtime is ready")
        return job

    def _load(self, job: dict) -> dict:
        if float(job.get("poll_retry_at") or 0) > self.clock():
            return job
        lease = self._lease(job)
        if not lease:
            return self._begin_failure(job, "gpu_lease_missing", "GPU lease is missing")
        execution_id = job.get("execution_id")
        if execution_id:
            execution=self._get('executions',execution_id,job.get('owner_id'))
            if not execution or execution.get('state')!='starting':
                return self._set_state(job, "running", "GPU execution recovered")
        try:
            job = self.store.prepare_execution(job["id"], job["owner_id"], lease["id"], self.clock())
        except (KeyError, ValueError) as exc:
            # prepare_execution raises these only with its own fixed identity-check messages.
            # The lease is owned by this job (see _lease), so cleaning it up here is safe.
            return self._begin_failure(job, "gpu_execution_prepare_failed", f"Execution registration refused: {exc}")
        execution_id = job["execution_id"]
        try:
            with _managed(self._executor(job)) as executor:
                waiting = self._wait_for_mcp_cooldown(job, executor)
                if waiting is not None:
                    return waiting
                # The Drive token is attached to an in-memory copy only; it is never persisted.
                executor_job = {
                    **job,
                    "drive_cache": self._model_cache(job),
                    "deadline_epoch": job.get("deadline_epoch")
                    if job.get("deadline_epoch") is not None
                    else lease.get("deadline_epoch"),
                }
                result = executor.start(
                    self._lease_handle(lease), executor_job, execution_id
                )
        except MCPRateLimited as exc:
            return self._defer_rate_limited_job(job, exc)
        except MCPTruncated as exc:
            return self._begin_failure(job, "gpu_transfer_truncated", "start: " + self._safe_error(exc))
        except Exception as exc:
            return self._begin_failure(job, "gpu_start_failed", self._safe_error(exc))
        if isinstance(result, dict) and result.get("execution_id") not in {None, execution_id}:
            return self._begin_failure(job, "gpu_execution_id_mismatch", "executor changed execution ID")
        job = self._mark_instance("job_busy", job)
        return self._set_state(
            job, "running", "GPU execution started", poll_retry_at=0, poll_last_error=None,
            mcp_rate_limited=False,
        )

    def _note_restored(self, job: dict, lease: dict, timings: dict) -> dict:
        """Remember on the lease which environment the runtime now has, and whether this job reused it."""
        signature = job.get("compatibility_signature")
        skipped = "warm_reuse" in timings
        if signature and lease.get("restored_signature") != signature:
            self._update("leases", lease["id"], {"restored_signature": signature}, lease["owner_id"])
        return self._update("jobs", job["id"], {"restore_skipped": skipped}, job.get("owner_id"))

    def _model_cache(self, job: dict) -> dict | None:
        """Drive cache for reviewed model weights; None means download from Hugging Face."""
        if os.getenv("GPU_MODEL_CACHE", "drive").strip().lower() != "drive":
            return None
        if self._provider_name(job) != "colab":
            return None
        manifest = (job.get("snapshot") or {}).get("manifest") or {}
        if not manifest.get("weight_files"):
            return None
        try:
            from .drive import DriveStorage

            with _managed(DriveStorage(job, self.store)) as drive:
                return drive.model_cache()
        except Exception as exc:  # noqa: BLE001 - the cache is an optimisation, not a requirement
            logging.getLogger(__name__).warning("model cache unavailable: %s", self._safe_error(exc))
            return None

    def _wait_for_mcp_cooldown(self, job: dict, executor: Any) -> dict | None:
        if not isinstance(executor, MCPGPUExecutor):
            return None
        from app.users import credential_owner_for_account

        acct = _job_account_id(job)
        cooldown_owner = "owner" if job.get("shared_instance") else (
            credential_owner_for_account(self.store, job["owner_id"], acct) or job["owner_id"]
        )
        retry_at = self.store.mcp_cooldown_until(cooldown_owner, acct)
        if retry_at <= self.clock():
            return None
        return self._update("jobs", job["id"], {
            "poll_retry_at": retry_at, "mcp_rate_limited": True,
            "poll_last_error": "此 Google 账号的 Colab 请求处于限流冷却期",
        }, job["owner_id"])

    def _defer_rate_limited_job(self, job: dict, exc: MCPRateLimited) -> dict:
        from app.users import credential_owner_for_account

        previous_interval = job.get("mcp_poll_interval") or MCP_POLL_INTERVAL
        interval = min(MCP_MAX_COOLDOWN, max(MCP_MIN_COOLDOWN, 2 * previous_interval))
        # The local backoff is capped, but a longer server delay takes precedence.
        retry_at = self.clock() + max(interval, exc.retry_after)
        owner = job["owner_id"]
        account = _job_account_id(job)
        cooldown_owner = "owner" if job.get("shared_instance") else (
            credential_owner_for_account(self.store, owner, account) or owner
        )
        self.store.extend_mcp_cooldown(cooldown_owner, account, retry_at)
        retry_at = self.store.mcp_cooldown_until(cooldown_owner, account)
        seconds = max(0, math.ceil(retry_at - self.clock()))
        reason = runtime_log_text(str(exc))[:500]
        return self._set_state(
            job, job["state"], f"{reason}，等待 {seconds} 秒后再试",
            poll_retry_at=retry_at, poll_last_error=reason, mcp_rate_limited=True, mcp_poll_interval=interval,
        )

    def _check_transfer(self, job, lease, handle):
        # Project only control fields. Snapshots can contain large inputs.
        binding = ("attempt_id", "claim_token", "execution_id", "lease_id", "instance_id", "account_id")
        rows = self.store.list("jobs", job["owner_id"], job_ids=[job["id"]],
                               job_fields=(*binding, "cancel_requested", "deadline_epoch"))
        if (not rows or rows[0]["state"] != "running"
                or any(rows[0].get(k) != job.get(k) for k in binding)):
            raise MCPPollStopped("stale")
        current = self._lease(job)
        if (not current or current["state"] not in {"active", "busy"} or current.get("handle") != handle
                or any(current.get(k) != lease.get(k) for k in (
                    "id", "account_id", "instance_id", "owner_job_id", "current_job_id",
                    "active_job_owner_id", "request_id", "runtime_id", "tunnel_endpoint",
                ))):
            raise MCPPollStopped("unbound")
        if rows[0].get("cancel_requested"):
            raise MCPPollStopped("cancelled")
        deadlines = [job.get("deadline_epoch"), rows[0].get("deadline_epoch")]
        # Shared keepalive expiry drains the VM. An already bound job keeps
        # its own deadline, with the lease as a fallback for legacy rows.
        shared = job.get("shared_instance") and current.get("shared_keepalive")
        if not shared or rows[0].get("deadline_epoch") is None:
            deadlines.append(current.get("deadline_epoch"))
        deadline = min((float(d) for d in deadlines if d is not None), default=None)
        if deadline is not None:
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise MCPPollStopped("timeout")
            return remaining

    def _run(self, job: dict) -> dict:
        if max(float(job.get("poll_retry_at") or 0), float(job.get("poll_next_at") or 0)) > self.clock():
            return job
        lease = self._lease(job)
        if not lease:
            return self._begin_failure(job, "gpu_lease_missing", "GPU lease is missing")
        try:
            with _managed(self._executor(job)) as executor:
                waiting = self._wait_for_mcp_cooldown(job, executor)
                if waiting is not None:
                    return waiting
                executor_job = {
                    **job,
                    "deadline_epoch": job.get("deadline_epoch")
                    if job.get("deadline_epoch") is not None
                    else lease.get("deadline_epoch"),
                }
                handle = self._lease_handle(lease)
                if isinstance(executor, MCPGPUExecutor):
                    with guard_poll(lambda: self._check_transfer(job, lease, handle)):
                        result = executor.poll(handle, executor_job)
                else:
                    result = executor.poll(handle, executor_job)
        except MCPPollStopped as exc:
            live = self._get("jobs", job["id"], job["owner_id"])
            if (not live or live["state"] != "running"
                    or any(job.get(k) != live.get(k) for k in (
                        "claim_token", "attempt_id", "execution_id", "lease_id", "instance_id", "account_id",
                    ))):
                return live or job
            if str(exc) == "cancelled":
                return self._set_state(live, "cleaning_up", "GPU cancellation requested",
                                       requested_outcome="cancelled", cleanup_final_state="cancelled")
            if str(exc) == "timeout":
                return self._begin_failure(live, "gpu_timeout", "GPU 产物传输已到运行截止时间，正在清理运行时")
            if str(exc) == "unbound" and not self._lease(live):
                return self._begin_failure(live, "gpu_lease_missing", "GPU lease is missing")
            return live
        except MCPRateLimited as exc:
            return self._defer_rate_limited_job(job, exc)
        except MCPTruncated as exc:
            return self._begin_failure(job, "gpu_transfer_truncated", "poll: " + self._safe_error(exc))
        except Exception as exc:
            retries = int(job.get('poll_retry_count') or 0) + 1
            if isinstance(exc, MCPTransient) and retries <= 5:
                delay = min(2**retries, 30)
                reason = runtime_log_text(str(exc))[:500]
                return self._set_state(
                    job, 'running', f'GPU 状态查询暂时失败，{delay} 秒后重试（{retries}/5）：{reason}',
                    poll_retry_count=retries, poll_retry_at=self.clock() + delay, poll_last_error=reason,
                    mcp_rate_limited=False,
                )
            return self._begin_failure(job, "gpu_poll_failed", self._safe_error(exc))
        if job.get('poll_retry_count') or job.get('poll_retry_at'):
            job = self._set_state(
                job, 'running', 'GPU 状态查询已恢复',
                poll_retry_count=0, poll_retry_at=0, poll_last_error=None, mcp_rate_limited=False,
            )
        if result.get('execution_id') not in {None,job.get('execution_id')}:
            return self._begin_failure(job,'gpu_execution_id_mismatch','poll execution identity mismatch')
        if result.get("deleted"):
            return self._begin_failure(job, "gpu_runtime_missing", "GPU runtime disappeared")
        runtime_logs = public_runtime_logs(result.get("runtime_logs"))
        if runtime_logs:
            job = self._update("jobs", job["id"], {"runtime_logs": runtime_logs}, job.get("owner_id"))
        if result.get("gpu_diagnostics") and not job.get("gpu_reported"):
            job = self.store.record_gpu_diagnostics(job, result["gpu_diagnostics"]) or job
        state = result.get("state")
        timings = result.get("timings") if isinstance(result.get("timings"), dict) else None
        if state == "completed":
            job = self._note_restored(job, lease, timings or {})
        if state == "running":
            if isinstance(executor, MCPGPUExecutor):
                interval = max(MCP_POLL_INTERVAL, (job.get("mcp_poll_interval") or MCP_POLL_INTERVAL) - 5)
                job = self._update("jobs", job["id"], {
                    "poll_next_at": self.clock() + interval, "mcp_poll_interval": interval,
                }, job["owner_id"])
            stage = result.get("stage")
            if stage in _STAGE_TEXT and stage != job.get("stage"):
                updated = self._update(
                    "jobs", job["id"], {"stage": stage, "worker_timings": timings or {}}, job.get("owner_id")
                )
                self._event(updated, "running", _STAGE_TEXT[stage], None)
                return updated
            return job
        if state == "failed":
            detail = str(result.get("message") or "")[:1400]
            if timings:
                job = self._update("jobs", job["id"], {"worker_timings": timings}, job.get("owner_id"))
            return self._begin_failure(
                job,
                result.get("error_code", "gpu_execution_failed"),
                "GPU execution failed" + (": " + detail if detail else ""),
            )
        if state != "completed":
            return self._begin_failure(job, "gpu_invalid_poll", "invalid GPU poll state")
        if 'artifacts' in result:
            from .output_protocol import verify_output
            try:
                manifest=result['artifacts']
                if not isinstance(manifest,list) or not 1 <= len(manifest) <= 100:
                    raise ComputeError('invalid artifact manifest count')
                if result.get('execution_id') != job.get('execution_id'):
                    raise ComputeError('artifact execution mismatch')
                verified=[verify_output(job,item)[0] for item in manifest]
                return self._set_state(job,'uploading','GPU execution completed',outputs=verified,
                                       output_bytes=sum(item['size_bytes'] for item in verified),
                                       worker_timings=timings or {})
            except Exception as exc:
                return self._begin_failure(job,'gpu_output_invalid',self._safe_error(exc))
        raw_outputs = result.get("outputs")
        if not isinstance(raw_outputs, list) or not raw_outputs:
            return self._begin_failure(job, "gpu_empty_outputs", "GPU execution produced no outputs")
        # Legacy inline bytes are stored in JSON. Large media must use artifacts above.
        outputs, total = [], 0
        try:
            for output in raw_outputs:
                if not isinstance(output, dict):
                    raise ComputeError("GPU output format invalid")
                item = dict(output)
                content = _inline_output(item, MAX_INLINE_OUTPUT_BYTES - total)
                total += len(content)
                item["content"] = base64.b64encode(content).decode("ascii")
                item["content_encoding"] = "base64"
                outputs.append(item)
        except (ValueError, TypeError, ComputeError) as exc:
            return self._begin_failure(job, "gpu_output_invalid", self._safe_error(exc))
        return self._set_state(
            job,
            "uploading",
            "GPU execution completed",
            outputs=outputs,
            output_bytes=total,
            worker_timings=timings or {},
        )

    def _result_metadata(self, job: dict) -> dict:
        snapshot = job.get("snapshot") if isinstance(job.get("snapshot"), dict) else {}
        raw = json.dumps(
            snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
        ).encode()
        return {
            "job_id": job["id"],
            "snapshot_sha256": snapshot.get("workflow_sha256") or hashlib.sha256(raw).hexdigest(),
            "workflow_key": job.get("workflow_key"),
            "workflow_version": job.get("workflow_version"),
            "model_id": job.get("model_id"),
            "model_revision": snapshot.get("model_revision"),
            "resolved_params": snapshot.get("resolved_params", {}),
            "system_smoke": snapshot.get("system_smoke") is True,
            "gpu_reported": job.get("gpu_reported"),
            "gpu_diagnostics": job.get("gpu_diagnostics"),
        }

    def _write_local_metadata(self, job: dict, metadata: dict) -> dict:
        from app.config import settings

        root = Path(settings.data_dir) / "gpu-results" / job["owner_id"] / job["id"]
        root.mkdir(parents=True, exist_ok=True)
        target = root / "metadata.json"
        content = json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        tmp = target.with_suffix(".partial")
        tmp.write_bytes(content)
        tmp.replace(target)
        return {
            "filename": "metadata.json",
            "storage_key": str(target),
            "sha256": hashlib.sha256(content).hexdigest(),
            "mime": "application/json",
            "metadata": metadata,
        }

    def _upload(self, job: dict) -> dict:
        if self.storage_factory:
            storage = self._factory(self.storage_factory, job)
        elif os.getenv("GPU_STORAGE", "local").strip().lower() == "drive":
            from .drive import DriveStorage

            storage = DriveStorage(job, self.store)
        else:
            storage = None
        with _managed(storage):
            return self._persist_outputs(job, storage)

    def _persist_outputs(self, job, storage):
        from app.storage import save_asset

        from .output_protocol import commit_output, output_storage_metadata, read_diagnostic_report

        outputs, assets = job.get("outputs") or [], []
        report = None
        result_metadata = self._result_metadata(job)
        metadata_record = None
        try:
            if job.get('prep'):
                for output in outputs:
                    if 'storage' in output:
                        report=read_diagnostic_report(job,output)
                    elif isinstance(output.get('metadata'),dict):
                        report=output['metadata']
                if not isinstance(report,dict):
                    raise ComputeError('prep output missing verified diagnostic report')
                outputs=[]
                result_metadata['prep_report']=report
            remaining = MAX_INLINE_OUTPUT_BYTES
            for index, output in enumerate(outputs):
                if 'storage' in output:
                    assets.append(commit_output(self.db_store,job,output,result_metadata,storage=storage))
                    continue
                content = _inline_output(output, remaining)
                remaining -= len(content)
                metadata = {**result_metadata, **dict(output.get("metadata") or {})}
                mock = self._provider_name(job) == "mock"
                if mock:
                    metadata["mock"] = True
                else:
                    metadata.pop("mock", None)
                cloud_record = None
                if storage is not None:
                    key = f"outputs/{job['id']}/{index}-{output.get('filename', 'output')}"
                    cloud_record = storage.put(
                        key, bytes(content), output.get("mime", "application/octet-stream")
                    )
                    if not storage.verify(cloud_record, bytes(content)):
                        raise ComputeError("stored GPU output failed verification")
                assets.append(save_asset(
                    self.db_store,
                    job["owner_id"],
                    job.get("project_id"),
                    bytes(content),
                    output.get("filename", "output"),
                    job["id"],
                    output_storage_metadata(metadata, cloud_record, mock=mock),
                ))
            metadata_content = json.dumps(
                result_metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
            if storage is not None:
                metadata_record = storage.put(
                    f"outputs/{job['id']}/metadata.json", metadata_content, "application/json"
                )
                if not storage.verify(metadata_record, metadata_content):
                    raise ComputeError("stored GPU metadata failed verification")
            else:
                metadata_record = self._write_local_metadata(job, result_metadata)
        except Exception as exc:
            attempts = int(job.get("upload_attempts") or 0) + 1
            if attempts >= 3:
                return self._begin_failure(job, "gpu_upload_failed", self._safe_error(exc))
            return self._update("jobs", job["id"], {"upload_attempts": attempts}, job.get("owner_id"))
        # Drive metadata file IDs are not authenticated application asset IDs.
        output_asset_ids = [a.get("id") for a in assets if a.get("id")]
        if metadata_record:
            assets.append(metadata_record)
        return self._set_state(
            job,
            "cleaning_up",
            "GPU outputs persisted",
            output_asset_ids=output_asset_ids,
            persisted_outputs=assets,
            **({'prep_report':report} if report is not None else {}),
            cleanup_final_state="completed",
        )

    def _measure_spend(self, job: dict, lease: dict | None) -> dict:
        """Measure the real Google spend for this job when the balance is observable.

        Attribution is only exclusive when no other lease on the same account was
        active, otherwise the delta may include a sibling job and is flagged.
        """
        if self._provider_name(job) == "mock" or not job.get("account_id"):
            return {}
        owner_id = job.get("owner_id")
        if not owner_id:
            return {}
        from . import ccu

        before = job.get("ccu_before")
        after = ccu.maybe_sample_balance(self.store, owner_id, job.get("account_id"))
        # Another lease may have completed before this one.
        since = job.get("ccu_before_at")
        other_started = since is not None and any(
            row.get("account_id") == job["account_id"] and row["id"] != (lease or {}).get("id")
            and float(row.get("created_epoch") or 0) >= since
            for row in self.store.list("leases")
        )
        contended = other_started or job.get("ccu_overlap") or ccu.active_lease_count(
            self.store,
            owner_id,
            job.get("account_id"),
            exclude_lease_id=(lease or {}).get("id"),
        ) > 0
        patch: dict = {"ccu_measured_at": self.clock()}
        if after:
            patch["ccu_after"] = after["balance"]
            patch["ccu_after_at"] = after["at"]
        measured = ccu.reconcile(before, patch.get("ccu_after"))
        if measured is not None:
            if not contended:
                patch["actual_units"] = measured
            patch["ccu_attribution"] = "contended" if contended else "exclusive"
            patch["ccu_source"] = "google_balance"
        elif after and before is not None:
            patch["ccu_source"] = "balance_increased"
        elif before is None:
            patch["ccu_source"] = "baseline_missing"
        else:
            patch["ccu_source"] = "after_missing"
        return patch

    def _record_usage(self, job: dict, lease: dict, stopped_at: float, *, runtime_deleted: bool = True) -> None:
        if any(row.get("job_id") == job.get("id") and row.get("execution_id") == job.get("execution_id")
               for row in self._list("usage", job.get("owner_id"))):
            return
        started = float(job.get("started_epoch") or lease.get("created_epoch") or stopped_at)
        elapsed_minutes = max(0.0, stopped_at - started) / 60.0
        is_mock = self._provider_name(job) == "mock"
        rate = float(job.get("unit_rate") or self.config.unit_rate or 0)
        estimate = 0.0 if is_mock else elapsed_minutes * rate
        spend: dict = {}
        if not is_mock:
            try:
                spend = self._measure_spend(job, lease)
            except Exception as exc:  # noqa: BLE001 - never fail a finished job on accounting
                logging.getLogger(__name__).warning("ccu reconciliation failed: %s", type(exc).__name__)
                spend = {}
        measured = spend.get("actual_units")
        payload = {
            "job_id": job["id"],
            "execution_id": job.get('execution_id'),
            "provider": self._provider_name(job),
            "mock": is_mock,
            "units": estimate,
            "units_estimate": estimate,
            "units_actual": measured if not is_mock else 0.0,
            "ccu_before": job.get("ccu_before"),
            "ccu_after": spend.get("ccu_after"),
            "ccu_attribution": spend.get("ccu_attribution"),
            "ccu_source": spend.get("ccu_source", "not_sampled" if not is_mock else "simulated"),
            "source": "google_balance" if measured is not None else ("simulated" if is_mock else "administrator_estimate"),
            "unit_rate": rate,
            "elapsed_minutes": elapsed_minutes,
            "started_at": started,
            "stopped_at": stopped_at,
            "created_epoch": stopped_at,
            "simulated": is_mock,
            "simulated_units": float(job.get("simulated_units") or 0),
        }
        self.store.record_usage_once(job["owner_id"], payload)
        live = self._get("jobs", job["id"], job.get("owner_id"))
        if live is None or live.get("attempt_id") != job.get("attempt_id"):
            return
        if job.get("state") in self._CLEANUP_STATES and live.get("state") not in self._CLEANUP_STATES | TERMINAL_STATES:
            return
        self._update(
            "jobs",
            job["id"],
            {
                "actual_units": 0.0 if is_mock else measured,
                "stopped_at": stopped_at,
                "runtime_deleted": runtime_deleted,
                **{key: value for key, value in spend.items() if key.startswith("ccu_")},
            },
            job.get("owner_id"),
        )

    def _try_spec_fallback(self, job: dict, state: str) -> dict | None:
        if not self._spec_fallback_enabled(job) or state != "failed":
            return None
        if job.get("error_code") != "gpu_capacity_unavailable" or self._provider_name(job) != "colab":
            return None
        if job.get("cancel_requested"):
            return None
        requeue = getattr(self.store, "requeue_spec_fallback", None)
        if not callable(requeue):
            return None
        lease = self._lease(job)
        failed_spec = (lease or {}).get("selected_spec") or job.get("requested_spec") or {}
        failed_key = self._spec_key(failed_spec) if isinstance(failed_spec, dict) else None
        raw_key = failed_spec.get("key") if isinstance(failed_spec, dict) and isinstance(failed_spec.get("key"), dict) else failed_spec
        failed_accel = str(raw_key.get("accelerator") or "GPU").upper() if isinstance(raw_key, dict) else "GPU"
        try:
            with _managed(self._provider(job)) as provider:
                specs = provider.list_specs()
        except Exception:
            return None
        exhausted = list(job.get("exhausted_spec_keys") or [])
        if failed_key and failed_key not in exhausted:
            exhausted.append(failed_key)
        candidates = self._candidate_specs({**job, "exhausted_spec_keys": exhausted}, specs)
        if not candidates:
            return None
        next_spec = candidates[0]
        next_accel = str((next_spec.get("key") or {}).get("accelerator") or "GPU").upper()
        note = f"{failed_accel} 申请失败，按机器列表切换至 {next_accel} 重试"
        return requeue(
            job["id"],
            job["owner_id"],
            exhausted,
            next_spec,
            note,
            expected_attempt_id=job.get("attempt_id"),
        )

    _RETRYABLE_ALLOC_ERRORS = frozenset({
        "gpu_capacity_unavailable",
        "gpu_allocation_failed",
        "gpu_create_failed",
        "gpu_runtime_inspect_failed",
        "gpu_runtime_missing",
        "gpu_instance_conflict",
    })
    _RETRYABLE_RUNTIME_ERRORS = frozenset({
        "gpu_start_failed",
        "gpu_poll_failed",
        "gpu_execution_failed",
        "gpu_upload_failed",
        "gpu_execution_prepare_failed",
    })

    def _job_retry_policy(self, job: dict) -> tuple[str, int]:
        """Return (mode, max_retries); max_retries == -1 means unlimited, 0 means disabled."""
        policy = job.get("execution_policy") or {}
        mode = policy.get("failure_retry")
        raw_max = policy.get("failure_retry_max")
        if mode is None and raw_max is None:
            return "alloc", max(0, int(getattr(self.config, "capacity_retries", 0) or 0))
        if mode == "none" or (raw_max is not None and int(raw_max) == 0):
            return "none", 0
        resolved_mode = mode if mode in {"alloc", "all"} else "alloc"
        if raw_max is not None and int(raw_max) < 0:
            return resolved_mode, -1
        default_max = max(1, int(getattr(self.config, "capacity_retries", 0) or 5))
        resolved_max = default_max if raw_max is None else max(1, min(1000, int(raw_max)))
        return resolved_mode, resolved_max

    def _try_allocation_retry(self, job: dict, state: str) -> dict | None:
        if state != "failed" or self._provider_name(job) != "colab" or job.get("cancel_requested"):
            return None
        retry_mode, max_retries = self._job_retry_policy(job)
        if retry_mode == "none" or max_retries == 0:
            return None
        snapshot = job.get("snapshot") or {}
        if snapshot.get("system_smoke") is True or snapshot.get("workflow_smoke") is True:
            return None
        error_code = job.get("error_code")
        allowed_errors = (
            self._RETRYABLE_ALLOC_ERRORS | self._RETRYABLE_RUNTIME_ERRORS
            if retry_mode == "all"
            else self._RETRYABLE_ALLOC_ERRORS
        )
        if error_code not in allowed_errors:
            return None
        current_retries = int(job.get("alloc_retry_count") or 0)
        unlimited = max_retries < 0
        if not unlimited and current_retries >= max_retries:
            return None
        requeue = getattr(self.store, "requeue_allocation_retry", None)
        if not callable(requeue):
            return None
        next_retry = current_retries + 1
        base = max(0.0, float(getattr(self.config, "capacity_retry_base_seconds", 15.0)))
        cap = max(base, float(getattr(self.config, "capacity_retry_max_seconds", 60.0)))
        # Clamp exponent so unlimited retries (e.g. attempt #500) never overflow float(2 ** n).
        delay = min(cap, base * (2 ** min(10, max(0, next_retry - 1))))
        if error_code == "gpu_instance_conflict":
            delay = min(delay, 5.0)
        retry_at = self.clock() + delay
        gpu_label = "CPU" if (job.get("prep") or snapshot.get("prep")) else self._job_gpu_label(job)
        delay_text = f"{int(round(delay))} 秒" if delay >= 1 else "稍候"
        is_runtime_err = error_code in self._RETRYABLE_RUNTIME_ERRORS
        if error_code == "gpu_capacity_unavailable":
            reason = "暂时无空闲算力"
        elif error_code == "gpu_instance_conflict":
            detail = str(job.get("error_message") or "").removeprefix("实例租约绑定冲突：").strip()
            reason = f"实例绑定冲突（{detail}）" if detail else "实例绑定冲突"
        elif is_runtime_err:
            reason = "运行异常"
        else:
            reason = "申请过程异常"
        action_prefix = "自动解绑旧实例并" if error_code == "gpu_instance_conflict" else "自动"
        if unlimited:
            note = f"{gpu_label} {reason}，{delay_text}后{action_prefix}第 {next_retry} 次重试（无限重试，可随时取消）"
        else:
            note = f"{gpu_label} {reason}，{delay_text}后{action_prefix}第 {next_retry}/{max_retries} 次重试"
        return requeue(
            job["id"],
            job["owner_id"],
            retry_count=next_retry,
            retry_at=retry_at,
            queue_gpu=gpu_label,
            queue_state="runtime_retry" if is_runtime_err else "allocation_retry",
            message=note,
            reset_exhausted=self._spec_fallback_enabled(job),
            avoid_instance_id=job.get("instance_id") if error_code == "gpu_instance_conflict" else None,
            expected_attempt_id=job.get("attempt_id"),
        )

    _CLEANUP_STATES = frozenset({"cleaning_up", "cleanup_pending"})

    def _cleanup_still_current(self, job: dict, attempt_id: Any) -> dict | None:
        """Return the fresh job row only if it is still cleaning up the same attempt."""
        live = self._get("jobs", job["id"], job.get("owner_id"))
        if not live or live.get("state") not in self._CLEANUP_STATES:
            return None
        if live.get("attempt_id") != attempt_id or any(
            job.get(k) != live.get(k) for k in ("claim_token", "execution_id", "lease_id")
        ):
            return None
        return live

    def _finish_cleanup(self, job: dict, state: str, message: str, **patch) -> dict:
        attempt_id = patch.pop("_cleanup_attempt_id", job.get("attempt_id"))
        live = self._cleanup_still_current(job, attempt_id)
        if live is None:
            return self._get("jobs", job["id"], job.get("owner_id")) or job
        job = live
        retried = self._try_spec_fallback(job, state)
        if retried is not None:
            return retried
        alloc_retried = self._try_allocation_retry(job, state)
        if alloc_retried is not None:
            return alloc_retried
        # Re-read right before final terminal transition so a sibling worker/watchdog
        # that already requeued or finalized this cleanup can never be overwritten.
        live = self._cleanup_still_current(job, attempt_id)
        if live is None:
            return self._get("jobs", job["id"], job.get("owner_id")) or job
        job = live
        if (
            state == "failed"
            and int(job.get("alloc_retry_count") or 0) > 0
            and job.get("error_code") in (self._RETRYABLE_ALLOC_ERRORS | self._RETRYABLE_RUNTIME_ERRORS)
        ):
            existing_msg = str(patch.get("error_message") or job.get("error_message") or "")
            retry_count = int(job["alloc_retry_count"])
            suffix = f"（已自动重试 {retry_count} 次）"
            if existing_msg and suffix not in existing_msg:
                patch["error_message"] = f"{existing_msg}{suffix}"
        if state in {"completed", "cancelled"} and job.get("error_code") in {
            "gpu_cleanup_pending", "gpu_instance_completion_pending",
        }:
            patch.update(error_code=None, error_message=None)
        return self._set_state(job, state, message, cleanup_next_epoch=0, **patch)

    def _handoff_validation(self, candidate: dict) -> dict | None:
        try:
            runtime = self._effective_runtime(candidate)
            with _managed(self._provider(candidate)) as provider:
                ok, _, budget = self._reserve_budget(candidate, provider)
        except Exception:
            return None
        if not ok or self._await_prep(candidate):
            return None
        patch = {}
        if candidate.get("budget_reserved") is None or candidate.get("validated_epoch") is None:
            patch = {**budget, "max_runtime_minutes": runtime, "validated_epoch": candidate.get("validated_epoch") or self.clock()}
        if candidate.get("alloc_retry_at") is not None:
            patch["alloc_retry_at"] = None
        return patch

    def _handoff_in_progress(self, candidate, lease):
        """Under dispatch_lock, distinguish a busy successor from an incompatible one."""
        current = self._get("jobs", candidate["id"], candidate["owner_id"])
        if (not current or not current.get("claim_token") or current.get("cancel_requested")
                or current["state"] not in {"queued", "validating", "waiting_for_capacity"}
                or current.get("lease_id") or current.get("instance_id")):
            return False
        now = self.clock()
        if now >= float(lease.get("deadline_epoch") or 0):
            return False
        # Wait one tick at a time, bounded by the lease deadline. For an
        # expired claim hold the phase lock through CAS so a delayed worker
        # cannot begin its phase between checking and revoking its claim.
        if float(current.get("claim_until") or 0) > now:
            return True
        with self.db_store.upload_lock("gpu-phase:" + current["id"]) as free:
            if not free:
                return True
            self._release_claim(current["id"], current["claim_token"], current["owner_id"])
        return False

    def _try_queue_handoff(self, job: dict, lease: dict) -> dict | None:
        if lease and lease.get("shared_keepalive"):
            return self._shared_handoff(job, lease)
        if not lease or job.get("cleanup_final_state") != "completed":
            return None
        snapshot = job.get("snapshot") or {}
        if job.get("prep") or snapshot.get("prep") or snapshot.get("system_smoke"):
            return None
        owner_id = job.get("owner_id")
        if not owner_id:
            return None

        # 1. Existing same-batch sibling handoff preserves legacy/unit-test contracts.
        if job.get("batch_id"):
            waiting = [
                j
                for j in self.store.list("jobs", owner_id, states=ACTIVE_STATES)
                if j.get("batch_id") == job["batch_id"]
                and j["state"] not in TERMINAL_STATES
                and j["id"] != job["id"]
                and not j.get("cancel_requested")
            ]
            waiting.sort(key=lambda j: j.get("queue_order", 0))
            next_job = waiting[0] if waiting else None
            validate_patch = (
                self._handoff_validation(next_job)
                if next_job and self._compute_allowed(next_job, lease.get("account_id")) else None
            )
            if validate_patch is not None:
                with self.db_store.dispatch_lock() as acquired:
                    if not acquired:
                        return job
                    if self._handoff_in_progress(next_job, lease):
                        return job
                    transferred = self.store.handoff_lease(
                        owner_id, job["id"], next_job["id"], lease["id"], self.clock(),
                        validate_patch=validate_patch,
                        **({"budget_config": self.config} if self._provider_name(job) == "colab" else {}),
                    )
                if transferred:
                    self._record_usage(job, lease, self.clock(), runtime_deleted=False)
                    label = "Colab" if self._provider_name(job) == "colab" else "Mock"
                    self._event(job, "completed", f"{label} outputs verified; lease reused")
                    return self._get("jobs", job["id"], owner_id)

        # 2. General spec-aware warm handoff across queued jobs (even under lifecycle="save").
        if not self._is_v020_job(job):
            return None
        provider_name = self._provider_name(job)
        job_instance_id = job.get("instance_id")
        sql_instance = self._get("instances", job_instance_id, owner_id) if job_instance_id else None
        if job_instance_id and sql_instance is None:
            # Test doubles without durable SQL instance rows (e.g. FakeInstanceService) keep mock lifecycle path.
            return None
        if sql_instance is not None:
            if (
                sql_instance.get("manual_stop_requested")
                or sql_instance.get("runtime_deleted")
                or sql_instance.get("state") in {"deleted", "releasing", "cleanup_pending", "quarantined", "unknown"}
            ):
                return None
            hard = sql_instance.get("hard_deadline_at")
            hard_src = sql_instance.get("hard_deadline_source")
            if hard is not None and hard_src != "lease_deadline" and self.clock() >= float(hard):
                return None
        if lease.get("state") not in {"active", "busy"} or self.clock() >= float(lease.get("deadline_epoch") or 0):
            return None

        inst_acct = (sql_instance or {}).get("account_id") or lease.get("account_id") or job.get("account_id")
        actual_spec = self._instance_spec_dict(sql_instance, lease)
        from app.users import accessible_accounts

        accounts = accessible_accounts(self.store, owner_id)
        eligible: list[tuple[tuple, dict, dict]] = []
        for cand in self.store.list("jobs", owner_id, states={"queued", "validating", "waiting_for_capacity"}):
            if cand.get("id") == job["id"]:
                continue
            if cand.get("state") not in {"queued", "validating", "waiting_for_capacity"}:
                continue
            if cand.get("cancel_requested") or cand.get("awaiting_prep"):
                continue
            if cand.get("lease_id") is not None or cand.get("instance_id") is not None:
                continue
            cand_snap = cand.get("snapshot") or {}
            if cand.get("prep") or cand_snap.get("prep") or cand_snap.get("system_smoke"):
                continue
            if self._provider_name(cand) != provider_name:
                continue
            cand_policy = cand.get("execution_policy") or {}
            if cand_policy.get("queue_mode") == "new_instance":
                continue
            cand_req_inst = cand.get("requested_instance_id") or cand_policy.get("instance_id")
            if (
                provider_name != "colab"
                and cand_policy.get("queue_mode") != "queue"
                and not cand_req_inst
            ):
                continue
            if (
                job.get("compatibility_signature")
                and cand.get("compatibility_signature")
                and job.get("compatibility_signature") != cand.get("compatibility_signature")
                and (provider_name == "mock" or (job.get("batch_id") and cand.get("batch_id") == job.get("batch_id")))
            ):
                continue
            if cand_req_inst and cand_req_inst != job_instance_id:
                continue
            cand_req_acct = cand.get("requested_account_id") or cand_policy.get("account_id")
            cand_acct = cand.get("account_id")
            if inst_acct:
                if cand_req_acct not in {None, "", inst_acct} or cand_acct not in {None, "", inst_acct}:
                    continue
                acct_row = next((a for a in accounts if (a.get("account_id") or a.get("id")) == inst_acct), None)
                if acct_row is not None and not self._account_allows_job(acct_row, cand.get("project_id"), provider_name):
                    continue
            if not self._spec_can_run_job(actual_spec, cand, provider_name):
                continue
            if not self._compute_allowed(cand, inst_acct):
                continue
            validate_patch = self._handoff_validation(cand)
            if validate_patch is None:
                continue
            rank = (
                0 if (cand_req_inst and cand_req_inst == job_instance_id) else 1,
                self._job_sort_stamp(cand),
                int(cand.get("queue_order") or 0),
            )
            eligible.append((rank, cand, validate_patch))

        if not eligible:
            return None
        eligible.sort(key=lambda item: item[0])
        _, next_job, validate_patch = eligible[0]
        next_deadline = self.clock() + self._effective_runtime(next_job) * 60
        with self.db_store.dispatch_lock() as acquired:
            if not acquired:
                return job
            if self._handoff_in_progress(next_job, lease):
                return job
            transferred = self.store.handoff_lease(
                owner_id,
                job["id"],
                next_job["id"],
                lease["id"],
                self.clock(),
                allow_spec_handoff=True,
                validate_patch=validate_patch,
                next_deadline_epoch=next_deadline,
                **({"budget_config": self.config} if provider_name == "colab" else {}),
            )
        if not transferred:
            return None
        self._record_usage(job, lease, self.clock(), runtime_deleted=False)
        gpu_label = self._job_gpu_label(next_job)
        if provider_name == "colab":
            self._event(job, "completed", f"任务完成；当前 {gpu_label} 热机已自动交接给下一个排队任务")
            self._event(next_job, "waiting_for_capacity", f"前序任务已完成，直接接力当前 {gpu_label} 热机开始运行")
        else:
            self._event(job, "completed", "任务完成；热机已无缝交接给下一个排队任务")
            self._event(next_job, "waiting_for_capacity", "前序任务已完成，直接接力运行")
        return self._get("jobs", job["id"], owner_id)

    def _owns_cleanup_lease(self, job, lease):
        live = self._cleanup_still_current(job, job.get("attempt_id"))
        current = self._lease(live) if live else None
        if (not current or current.get("shared_keepalive") or current.get("state") == "deleted"
                or current.get("current_job_id") not in (None, job["id"])
                or any(current.get(k) != lease.get(k) for k in (
                    "id", "instance_id", "account_id", "request_id", "runtime_id", "owner_job_id",
                ))):
            return False
        inst = self._service_instance_for_job(live)
        return not inst or (
            not inst.get("is_shared") and inst.get("current_job_id") in (None, job["id"])
            and inst.get("lease_id") in (None, lease["id"])
        )

    def _cleanup(self, job: dict) -> dict:
        attempt_id = job.get("attempt_id")
        live = self._cleanup_still_current(job, attempt_id)
        if live is None:
            return self._get("jobs", job["id"], job.get("owner_id")) or job
        job = live
        lease = self._lease(job)
        if job.get("shared_instance") and job.get("instance_id"):
            return self._cleanup_shared(job, lease)
        job = self._trusted_plugin_cleanup(job, lease)
        live = self._cleanup_still_current(job, attempt_id)
        if live is None:
            return self._get("jobs", job["id"], job.get("owner_id")) or job
        job = live
        handed_off = self._try_queue_handoff(job, lease)
        if handed_off is not None:
            return handed_off
        final_state = job.get("cleanup_final_state") or job.get("requested_outcome") or "failed"
        skip_instance_complete = False
        if (
            self._is_v020_job(job)
            and job.get("instance_id")
            and job.get("error_code") == "gpu_instance_conflict"
            and (not lease or (not lease.get("handle") and not int(lease.get("create_attempts") or 0)))
        ):
            existing_inst = self._service_instance_for_job(job)
            if (
                existing_inst is None
                or existing_inst.get("state") in {"deleted", "unknown", "cleanup_pending", "quarantined"}
                or existing_inst.get("current_job_id") not in {None, job["id"]}
            ):
                # Never touch another job's live instance or resurrect a deleted/fenced instance.
                skip_instance_complete = True
        if self._is_v020_job(job) and job.get("instance_id") and not skip_instance_complete:
            try:
                job, instance = self._complete_instance(job, final_state == "completed" and self._compute_allowed(job))
            except SchedulerError as exc:
                live = self._cleanup_still_current(job, attempt_id)
                if live is None:
                    return self._get("jobs", job["id"], job.get("owner_id")) or job
                return self._set_state(
                    live,
                    "cleanup_pending",
                    "GPU instance completion is pending",
                    error_code=live.get("error_code") or "gpu_instance_completion_pending",
                    error_message=live.get("error_message") or str(exc),
                )
            live = self._cleanup_still_current(job, attempt_id)
            if live is None:
                return self._get("jobs", job["id"], job.get("owner_id")) or job
            job = live
            if isinstance(instance, dict) and instance.get("state") == "retained_idle":
                if lease:
                    lease_patch = {"state": "idle", "current_job_id": None, "last_seen": self.clock()}
                    if instance.get("idle_deadline_at") is not None:
                        lease_patch["idle_deadline_at"] = instance["idle_deadline_at"]
                    if instance.get("hard_deadline_at") is not None:
                        lease_patch["deadline_epoch"] = instance["hard_deadline_at"]
                    self._update("leases", lease["id"], lease_patch, job.get("owner_id"))
                if job.get("execution_id"):
                    self._update(
                        "executions",
                        job["execution_id"],
                        {"state": "completed", "finished_at": self.clock()},
                        job.get("owner_id"),
                    )
                return self._finish_cleanup(
                    job,
                    final_state,
                    "GPU cleanup completed; instance retained",
                    runtime_deleted=False,
                    _cleanup_attempt_id=attempt_id,
                )
        policy=job.get('execution_policy') or {}
        if (lease and job.get('batch_id') and final_state=='completed'
                and policy.get('mode')=='smart' and self._provider_name(job)=='mock'
                and not self._is_v020_job(job)
                and self.clock()<float(lease.get('deadline_epoch') or 0)):
            with self.db_store.dispatch_lock() as acquired:
                if not acquired:
                    return job
                self._update('leases',lease['id'],{'state':'idle','current_job_id':None,
                    'compatibility_signature':job.get('compatibility_signature'),
                    'idle_deadline_at':min(self.clock()+int(policy.get('idle_seconds',120)),lease['deadline_epoch']),
                    'last_active_at':self.clock()},job['owner_id'])
                if job.get('execution_id'):
                    self._update('executions',job['execution_id'],{'state':'completed','finished_at':self.clock()},job['owner_id'])
                return self._set_state(job,'completed','Mock outputs verified; idle lease retained')
        if not lease:
            return self._finish_cleanup(
                job, final_state, "GPU cleanup completed", _cleanup_attempt_id=attempt_id
            )
        if lease.get("state") == "deleted":
            if lease.get("remote_deleted") is True and lease.get("remote_delete_source") == "cleanup_provider_confirmation":
                instance = self._service_instance_for_job(job)
                if (instance and instance.get("state") in {"releasing", "cleanup_pending"}
                        and instance.get("lease_id") == lease["id"] and instance.get("current_job_id") in (None, job["id"])):
                    try:
                        job = self._mark_instance_deleted({**job, "_cleanup_instance_version": instance.get("version")})
                    except SchedulerError:
                        return job
            else:
                job = self._close_unstarted_instance(job, lease)
            live = self._cleanup_still_current(job, attempt_id)
            if live is None:
                return self._get("jobs", job["id"], job.get("owner_id")) or job
            job = live
            if lease.get("handle") or int(lease.get("create_attempts") or 0):
                self._record_usage(job, lease, self.clock())
            return self._finish_cleanup(
                job, final_state, "GPU cleanup completed", _cleanup_attempt_id=attempt_id
            )
        next_epoch = float(lease.get("cleanup_next_epoch") or 0)
        if self.clock() < next_epoch:
            return job
        if not self._owns_cleanup_lease(job, lease):
            return self._get("jobs", job["id"], job.get("owner_id")) or job
        handle = self._lease_handle(lease) or self._intent_handle(job, lease)
        if handle is None:
            live = self._cleanup_still_current(job, attempt_id)
            if live is None:
                return self._get("jobs", job["id"], job.get("owner_id")) or job
            self._update(
                "leases",
                lease["id"],
                {
                    "state": "quarantined",
                    "last_error": "lease intent is incomplete",
                    "last_seen": self.clock(),
                },
                job.get("owner_id"),
            )
            return self._set_state(live, "failed", "GPU cleanup was refused", error_code="gpu_cleanup_refused")
        try:
            with _managed(self._provider(job)) as provider:
                status = provider.inspect(handle)
                confirmed = bool(status.get("deleted"))
                if not confirmed:
                    if not self._owns_cleanup_lease(job, lease):
                        return self._get("jobs", job["id"], job.get("owner_id")) or job
                    response = provider.delete(handle)
                    # A truthy response is not enough: providers may return an
                    # accepted/pending response before the remote runtime is gone.
                    confirmed = response is True or (
                        isinstance(response, dict) and response.get("deleted") is True
                    )
                error = None
        except Exception as exc:
            confirmed, error = False, self._safe_error(exc)
        if not self._owns_cleanup_lease(job, lease):
            return self._get("jobs", job["id"], job.get("owner_id")) or job
        attempts = int(lease.get("delete_attempts") or 0) + 1
        if confirmed:
            try:
                job = self._mark_instance_deleted(job)
            except SchedulerError as exc:
                confirmed = False
                error = str(exc)
        live = self._cleanup_still_current(job, attempt_id)
        if live is None:
            return self._get("jobs", job["id"], job.get("owner_id")) or job
        job = live
        if not confirmed:
            live_lease = self._get("leases", lease["id"], job.get("owner_id"))
            if live_lease and live_lease.get("state") == "deleted":
                return self._get("jobs", job["id"], job.get("owner_id")) or job
            delay = min(
                self.config.cleanup_retry_max_seconds,
                self.config.cleanup_retry_base_seconds * (2 ** max(0, attempts - 1)),
            )
            self._update(
                "leases",
                lease["id"],
                {
                    "state": "cleanup_pending",
                    "delete_attempts": attempts,
                    "cleanup_next_epoch": self.clock() + delay,
                    "last_error": error or "delete not confirmed",
                    "last_seen": self.clock(),
                },
                job.get("owner_id"),
            )
            return self._set_state(
                job,
                "cleanup_pending",
                "GPU cleanup is pending",
                cleanup_attempts=attempts,
                cleanup_next_epoch=self.clock() + delay,
                error_code=job.get("error_code") or "gpu_cleanup_pending",
            )
        self._update(
            "leases",
            lease["id"],
            {"state": "deleted", "delete_attempts": attempts, "last_seen": self.clock(),
             "remote_deleted": True, "remote_deleted_at": self.clock(),
             "remote_delete_source": "cleanup_provider_confirmation"},
            job.get("owner_id"),
        )
        self._record_usage(job, lease, self.clock())
        return self._finish_cleanup(
            job, final_state, "GPU cleanup completed", _cleanup_attempt_id=attempt_id
        )

    def _advance(self, job: dict) -> dict:
        state = job.get("state")
        if state in {"queued", "validating", "waiting_for_capacity"} and not job.get("lease_id") and not job.get("cancel_requested"):
            locked = job.get("requested_instance_id")
            target = locked or job.get("preferred_instance_id")
            if target:
                inst = self._get("instances", target, "owner")
                if inst and inst.get("is_shared"):
                    allowed = evaluate_shared_access(self.store, job["owner_id"], inst).can_use
                    if not allowed or inst["state"] not in {"ready", "busy", "warming", "retained_idle"}:
                        if locked:
                            code = "SHARED_INSTANCE_DRAINING" if allowed else "SHARED_INSTANCE_ACCESS_REVOKED"
                            return self._begin_failure(job, code, "指定共享实例已不可用")
                        patch = dict(preferred_instance_id=None, shared_instance=False, billing_kind="standard",
                                     drive_account_id=None, shared_instance_owner_id=None)
                        if (self._provider_name(job) == "colab" and self._lifecycle(job) in {"smart", "retain"}
                                and os.getenv("GPU_REAL_RETENTION_VERIFIED") != "1"
                                and os.getenv("GPU_REAL_RETENTION_TEST_ENABLED") != "1"):
                            patch["execution_policy"] = dict(job["execution_policy"], lifecycle="ephemeral",
                                                             shutdown_after_job=True, idle_grace_minutes=0)
                        job = self._update("jobs", job["id"], patch, job["owner_id"])
        if state in {"waiting_for_capacity", "allocating"} and not self._compute_allowed(job):
            return self._begin_failure(job, "gpu_account_unavailable", "当前用户的真实算力权限或账号分配已变更")
        if state in TERMINAL_STATES:
            return job
        if job.get("cancel_requested") and state not in {"cleaning_up", "cleanup_pending"}:
            if self._lease(job):
                job = self._set_state(
                    job,
                    "cleaning_up",
                    "GPU cancellation requested",
                    requested_outcome="cancelled",
                    cleanup_final_state="cancelled",
                )
            else:
                return self._set_state(job, "cancelled", "GPU job cancelled", requested_outcome="cancelled")
        if job.get("state") == "cleanup_pending":
            return self._cleanup(job)
        if self._expired(job) and job.get("state") not in {
            "queued",
            "validating",
            "waiting_for_capacity",
            "cleaning_up",
            "cleanup_pending",
        }:
            return self._begin_failure(
                job, "gpu_timeout",
                f"任务已到运行截止时间（任务上限 {self._effective_runtime(job)} 分钟，也受实例到期时间限制）。正在释放运行时。",
            )
        state = job.get("state")
        if state == "queued":
            return self._set_state(job, "validating", "GPU job validating")
        if state == "validating":
            return self._validate(job)
        if state == "waiting_for_capacity":
            # Backoff cooldown after a transient GPU allocation failure (e.g. NO_RUNTIMES).
            if job.get("alloc_retry_at") is not None:
                if float(job.get("alloc_retry_at") or 0) > self.clock():
                    return job
                job = self._update(
                    "jobs",
                    job["id"],
                    {"alloc_retry_at": None, "queue_state": None, "queue_message": None},
                    job.get("owner_id"),
                )
                return self._set_state(job, "validating", "冷却结束，自动重试申请 GPU")
            # CPU cache preparation owns the first wait.  Do not allocate a
            # durable/runtime instance until the prep decision is settled.
            if self._await_prep(job):
                return job if job.get("awaiting_prep") else self._update("jobs", job["id"], {"awaiting_prep": True}, job.get("owner_id"))
            if job.get("awaiting_prep"):
                job = self._update("jobs", job["id"], {"awaiting_prep": False}, job.get("owner_id"))
            wait_info = self._capacity_wait_info(job)
            if wait_info is not None:
                if any(job.get(k) != wait_info.get(k) for k in ("queue_state", "queue_gpu", "queue_message", "preferred_instance_id")):
                    job = self._update("jobs", job["id"], wait_info, job.get("owner_id"))
                    self._event(job, "waiting_for_capacity", wait_info["queue_message"])
                return job
            if job.get("queue_state") or job.get("queue_gpu") or job.get("queue_message"):
                job = self._update(
                    "jobs",
                    job["id"],
                    {"queue_state": None, "queue_gpu": None, "queue_message": None},
                    job.get("owner_id"),
                )
            if self._is_v020_job(job):
                allocated = self._allocate_instance(job)
                if allocated.get("state") in TERMINAL_STATES | {"cleaning_up", "cleanup_pending"}:
                    return allocated
                job = allocated
                if not job.get("instance_id"):
                    return job
            elif job.get('compatibility_signature'):
                with self.db_store.dispatch_lock() as acquired:
                    if not acquired:
                        return job
                    for idle in self._leases_for(job['owner_id']):
                        if self.store.attach_idle_lease(job['owner_id'],job['id'],idle['id'],self.clock()):
                            job=self._get('jobs',job['id'],job['owner_id'])
                            break
            if not self._is_v020_job(job) and self._has_capacity_blocker(job):
                return job
            return self._set_state(job, "allocating", "GPU capacity available", awaiting_prep=False)
        if state == "allocating":
            return self._allocation(job)
        if state == "preparing":
            return self._prepare(job)
        if state == "loading":
            return self._load(job)
        if state == "running":
            return self._run(job)
        if state == "uploading":
            return self._upload(job)
        if state == "cleaning_up":
            return self._cleanup(job)
        return self._begin_failure(job, "gpu_invalid_state", f"unknown GPU state: {state}")

    def _claim_live(self, job, now):
        if not job.get("claim_token"):
            return False
        if float(job.get("claim_until") or 0) > now:
            return True
        # Long transfers can outlast a claim. This nonblocking, database-scoped
        # lock survives the TTL and is released by the OS on process death.
        with self.db_store.upload_lock("gpu-phase:" + job["id"]) as free:
            return not free

    def _advance_claimed(self, job, token):
        with self.db_store.upload_lock("gpu-phase:" + job["id"]) as acquired:
            if not acquired:
                return job
            live = self._get("jobs", job["id"], job["owner_id"])
            if not live or live.get("claim_token") != token:
                return job
            return self._advance(live)

    def _claim_next_job(self) -> tuple[dict | None, str | None]:
        now = self.clock()
        jobs = self.store.list(
            "jobs", states=ACTIVE_STATES, include_snapshot=False,
            snapshot_fields=("prep", "system_smoke", "manifest.compute_spec", "resource_profile"),
        )
        owners = {x.get("owner_id") for x in jobs if x.get("state") == "waiting_for_capacity" and x.get("owner_id")}
        list_fn = getattr(self.instance_service, "list", None) if self.instance_service is not None else None
        instances_by_owner = (
            {o: list_fn(o) for o in owners}
            if callable(list_fn)
            else None
        )
        from app.users import accessible_accounts

        leases_by_owner = {o: self._leases_for(o) for o in owners}
        accounts_by_owner = {o: accessible_accounts(self.store, o) for o in owners}

        def _priority(x: dict) -> tuple:
            st = x.get("state")
            if st in {"cleanup_pending", "cleaning_up"}:
                bucket = 0
            elif x.get("awaiting_prep"):
                bucket = 2
            elif st == "waiting_for_capacity":
                if x.get("alloc_retry_at") is not None and float(x.get("alloc_retry_at") or 0) > now:
                    bucket = 2
                else:
                    owner = x.get("owner_id")
                    blocked = (
                        self._capacity_wait_info(
                            x,
                            instances=instances_by_owner.get(owner) if instances_by_owner is not None else None,
                            leases=leases_by_owner.get(owner),
                            accounts=accounts_by_owner.get(owner),
                        )
                        is not None
                    )
                    bucket = 2 if blocked else 1
            else:
                bucket = 1
            return (bucket, self._job_sort_stamp(x), int(x.get("queue_order") or 0))

        jobs.sort(key=_priority)
        # One capacity decision at a time: a second lane must see the first
        # reservation before deciding whether another VM may be provisioned.
        reserving = any(j["state"] == "waiting_for_capacity" and self._claim_live(j, now) for j in jobs)
        for job in jobs:
            if job.get("state") not in ACTIVE_STATES:
                continue
            if reserving and job["state"] == "waiting_for_capacity":
                continue
            if self._claim_live(job, now):
                continue
            if (
                job.get("state") == "cleanup_pending"
                and float(job.get("cleanup_next_epoch") or 0) > now
            ):
                continue
            if (
                job.get("state") == "waiting_for_capacity"
                and job.get("alloc_retry_at") is not None
                and float(job.get("alloc_retry_at") or 0) > now
                and not job.get("cancel_requested")
            ):
                continue
            if (
                job.get("state") in {"loading", "running"}
                and max(float(job.get("poll_retry_at") or 0), float(job.get("poll_next_at") or 0)) > now
                and not job.get("cancel_requested") and not self._expired(job)
            ):
                continue
            token = uuid.uuid4().hex
            claimed = self._update(
                "jobs",
                job["id"],
                {"claim_token": token, "claim_until": now + self.config.claim_ttl_seconds},
                job.get("owner_id"),
            )
            return claimed, token
        return None, None

    def _release_claim(self, job_id: str, token: str | None, owner_id: str | None = None) -> None:
        if not token:
            return
        # Recheck the token on every CAS retry, including a late watchdog release.
        self.store.update("jobs", job_id, {"claim_token": None, "claim_until": None},
                          owner_id, expected_claim=token)

    def tick(self) -> dict:
        if not self.config.enabled:
            return {"acquired": True, "advanced": False, "reason": "disabled"}
        self._tick_shared_instances()
        return self.tick_jobs()

    def tick_jobs(self) -> dict:
        """Advance one job without duplicating the worker's maintenance work."""
        if not self.config.enabled:
            return {"acquired": True, "advanced": False, "reason": "disabled"}
        with self.db_store.dispatch_lock() as acquired:
            if not acquired:
                return {"acquired": False, "advanced": False, "reason": "busy"}
            job, claim = self._claim_next_job()
        if job is None:
            return {"acquired": True, "advanced": False}
        before = job.get("state")
        try:
            after = self._advance_claimed(job, claim)
        finally:
            self._release_claim(job["id"], claim, job.get("owner_id"))
        return {
            "acquired": True,
            "advanced": before != after.get("state"),
            "job_id": job["id"],
            "state": after.get("state"),
        }

    def _cleanup_orphan_lease(self, lease: dict) -> bool:
        owner_job_id = lease.get("owner_job_id")
        owner_id = lease.get("owner_id")
        instance_id = lease.get("instance_id")
        if not instance_id:
            instance_id = (lease.get("data") or {}).get("instance_id")
        if not (
            isinstance(owner_job_id, str)
            and isinstance(owner_id, str)
            and lease.get("request_id")
            and lease.get("runtime_id")
        ):
            return False
        job = {
            "id": owner_job_id,
            "owner_id": owner_id,
            "provider": lease.get("provider", "mock"),
            "account_id": lease.get("account_id"),
            "instance_id": instance_id,
            "lease_id": lease["id"],
        }
        handle = self._lease_handle(lease) or self._intent_handle(job, lease)
        if handle is None:
            return False
        if self.clock() < float(lease.get("cleanup_next_epoch") or 0):
            return False
        if instance_id and any(
            other.get("id") != lease.get("id")
            and other.get("instance_id") == instance_id
            and self._lease_blocks(other)
            for other in self._leases_for(owner_id)
        ):
            return False

        token = uuid.uuid4().hex
        durable_instance = self._get("instances", instance_id, owner_id) if instance_id else None
        if durable_instance is not None and (
            durable_instance.get("current_job_id")
            or durable_instance.get("state") in {"allocating", "ready", "busy"}
        ):
            return False
        # Retained-idle cleanup is a normal lease-expiry path, not an orphan
        # claim.  claim_orphan_lease deliberately rejects retained_idle so a
        # concurrent allocation cannot be mistaken for an orphan.
        use_claim = durable_instance is not None and lease.get("state") != "idle"
        claimed = self.store.claim_orphan_lease(owner_id, lease["id"], instance_id, token, self.clock()) if use_claim else None
        if use_claim and not claimed:
            return False
        if claimed:
            lease = claimed[0]
            instance = claimed[1]
            job["instance_id"] = instance_id
            if instance and instance.get("version") is not None:
                job["_cleanup_instance_version"] = instance["version"]
            handle = self._lease_handle(lease) or self._intent_handle(job, lease)

        def finish(confirmed, error=None, attempts=0):
            if confirmed:
                if claimed:
                    return bool(self.store.finish_orphan_lease(
                        owner_id, lease["id"], instance_id, token, self.clock(),
                        confirmed=True, error=error, attempts=attempts,
                    ))
                self._update("leases", lease["id"], {"state": "deleted", "last_seen": self.clock()}, owner_id)
                return True
            delay = min(
                self.config.cleanup_retry_max_seconds,
                self.config.cleanup_retry_base_seconds * (2 ** max(0, attempts - 1)),
            )
            message = error or "delete not confirmed"
            finish_error = {"message": message, "retry_after": delay}
            if claimed:
                return bool(self.store.finish_orphan_lease(
                    owner_id, lease["id"], instance_id, token, self.clock(),
                    confirmed=False, error=finish_error, attempts=attempts,
                ))
            self._update("leases", lease["id"], {
                "state": "cleanup_pending", "delete_attempts": attempts,
                "cleanup_next_epoch": self.clock() + delay, "last_error": message,
                "last_seen": self.clock(),
            }, owner_id)
            return False

        # A creating row without a provider handle is only a durable placeholder;
        # claim/fence it, release the local reservation, and never call a provider.
        if lease.get("state") == "creating" and not lease.get("handle") and not int(lease.get("create_attempts") or 0):
            try:
                self._mark_instance_deleted(job)
            except SchedulerError:
                finish(False, "instance deletion confirmation failed")
                return False
            return finish(True)

        try:
            with _managed(self._provider(job)) as provider:
                if hasattr(provider, "recover_handle"):
                    handle = provider.recover_handle(handle)
                status = provider.inspect(handle)
                confirmed = bool(status.get("deleted"))
                # Without a durable instance claim nothing fences a new lease on the
                # same instance, so recheck right before the remote delete.
                if not confirmed and not claimed and instance_id and any(
                    other.get("id") != lease.get("id")
                    and other.get("instance_id") == instance_id
                    and self._lease_blocks(other)
                    for other in self._leases_for(owner_id)
                ):
                    finish(False, "same instance acquired by another live lease")
                    return False
                if not confirmed:
                    response = provider.delete(handle)
                    confirmed = response is True or (
                        isinstance(response, dict) and response.get("deleted") is True
                    )
                error = None
        except Exception as exc:
            confirmed, error = False, self._safe_error(exc)

        attempts = int(lease.get("delete_attempts") or 0) + 1
        if confirmed:
            try:
                self._mark_instance_deleted(job)
            except SchedulerError as exc:
                confirmed = False
                error = str(exc)
        if confirmed:
            return finish(True, attempts=attempts)
        finish(False, error or "delete not confirmed", attempts)
        return False

    def _historical_orphan_evidence(self, instance: dict, lease: dict, leases: list[dict], jobs: list[dict]):
        """Return a lease-owned inspection job only for an unambiguous old handoff."""
        owner = instance.get("owner_id")
        instance_id = self._instance_id(instance)
        if (
            not isinstance(owner, str)
            or not owner
            or not instance_id
            or instance.get("state") not in {"releasing", "cleanup_pending"}
            or lease.get("state") != "deleted"
            or lease.get("owner_id") != owner
            or lease.get("remote_delete_source") not in (None, "")
        ):
            return None
        account = instance.get("account_id")
        if not account or lease.get("account_id") != account:
            return None
        provider = lease.get("provider")
        if provider not in {"mock", "colab"} or instance.get("provider") not in {None, provider}:
            return None
        runtime_id = lease.get("runtime_id")
        if not isinstance(runtime_id, str) or not runtime_id or not lease.get("request_id"):
            return None
        if instance.get("runtime_id") not in (None, runtime_id):
            return None
        current_job_id = instance.get("current_job_id")
        owner_job_id = lease.get("owner_job_id")
        by_id = {row.get("id"): row for row in jobs}
        if not owner_job_id or not by_id.get(owner_job_id):
            return None
        if by_id[owner_job_id].get("owner_id") != owner or by_id[owner_job_id].get("state") not in TERMINAL_STATES:
            return None
        if current_job_id:
            current = by_id.get(current_job_id)
            if not current or current.get("owner_id") != owner or current.get("state") not in TERMINAL_STATES:
                return None
        lease_instance_id = lease.get("instance_id")
        if lease_instance_id in ("",):
            lease_instance_id = None
        lease_rebound = lease_instance_id not in (None, instance_id)
        owner_job = by_id[owner_job_id]
        if lease_rebound:
            successor_instance_id = owner_job.get("instance_id")
            if successor_instance_id != lease_instance_id or successor_instance_id == instance_id:
                return None
        related = [
            row for row in jobs
            if row.get("instance_id") == instance_id or row.get("id") in {current_job_id, owner_job_id}
        ]
        if any(row.get("owner_id") != owner or row.get("state") not in TERMINAL_STATES for row in related):
            return None
        for row in related:
            row_provider = row.get("provider") or (row.get("execution_policy") or {}).get("provider")
            allowed_instances = {None, instance_id}
            if row.get("id") == owner_job_id and lease_rebound:
                allowed_instances.add(lease_instance_id)
            if (
                row.get("account_id") not in (None, account)
                or row.get("instance_id") not in allowed_instances
                or row_provider not in (None, provider)
            ):
                return None
        for row in leases:
            if row.get("id") == lease.get("id") or row.get("state") == "deleted":
                continue
            if row.get("instance_id") == instance_id or row.get("runtime_id") == runtime_id:
                return None
        job = {
            "id": owner_job_id,
            "owner_id": owner,
            "provider": provider,
            "account_id": account,
            "instance_id": instance_id,
            "lease_id": lease["id"],
        }
        handle = self._intent_handle(job, lease)
        if not handle:
            return None
        if isinstance(lease.get("handle"), dict):
            handle = {**lease["handle"], **handle}
        return job, handle

    def _cleanup_historical_orphan_instance(self, instance: dict, lease: dict, leases: list[dict], jobs: list[dict]) -> bool:
        """Inspect, then persist deletion, for a legacy lease missing provenance."""
        now = self.clock()
        if any(now < float(row.get("cleanup_next_epoch") or 0) for row in (instance, lease)):
            return False
        evidence = self._historical_orphan_evidence(instance, lease, leases, jobs)
        if evidence is None:
            return False
        token = uuid.uuid4().hex
        claimed = self.store.claim_orphan_instance(instance["owner_id"], self._instance_id(instance), lease["id"], token, self.clock())
        if not claimed:
            return False
        claim_instance, claim_lease = claimed
        job, handle = evidence
        try:
            with _managed(self._provider(job)) as provider:
                if hasattr(provider, "recover_handle"):
                    handle = provider.recover_handle(handle)
                status = provider.inspect(handle)
                confirmed = (
                    status.get("deleted") is True
                    and not any(status.get(key) for key in ("allocation_unknown", "operation_pending", "ambiguous", "pending"))
                )
                error = None if confirmed else "remote deletion not unambiguously confirmed"
        except Exception as exc:
            confirmed, error = False, self._safe_error(exc)
        return bool(self.store.finish_orphan_instance(
            instance["owner_id"], self._instance_id(instance), lease["id"], token, self.clock(),
            confirmed=confirmed, error=error, expected_version=claim_instance.get("version"),
            expected_lease_version=claim_lease.get("version"),
        )) and confirmed

    def _reconcile_deleted_lease_instances(self, leases: list[dict], service_instances: list[dict] | None = None) -> int:
        """Converge old releasing rows only with durable remote-delete evidence."""
        if self.instance_service is None:
            return 0
        by_lease = {row.get("id"): row for row in leases if row.get("id")}
        recovered = 0
        if service_instances is None:
            service_instances = self._service_instances()
        for instance in service_instances:
            if instance.get("is_shared"):
                continue
            idle = instance.get("state") == "retained_idle" and not instance.get("current_job_id")
            if not idle and instance.get("state") not in {"releasing", "cleanup_pending"}:
                continue
            lease_id = instance.get("lease_id")
            lease = by_lease.get(lease_id)
            if not lease or lease.get("state") != "deleted":
                continue
            source = lease.get("remote_delete_source")
            if source == "keepalive_reclaimed" and instance.get("current_job_id"):
                continue
            if idle and source != "keepalive_reclaimed":
                continue
            if source in (None, ""):
                jobs = self.store.related_jobs(
                    self._instance_id(instance), instance.get("current_job_id"), lease.get("owner_job_id"),
                )
                if self._cleanup_historical_orphan_instance(instance, lease, leases, jobs):
                    recovered += 1
                continue
            if lease.get("remote_deleted") is not True or source not in {
                "cleanup_provider_confirmation", "orphan_cleanup_provider_confirmation", "keepalive_reclaimed",
            }:
                continue
            if lease.get("owner_id") != instance.get("owner_id"):
                continue
            current_instance_id = self._instance_id(instance)
            lease_instance_json = (lease.get("data") or {}).get("instance_id")
            lease_instance_typed = lease.get("instance_id")
            if (
                lease_instance_json not in (None, "")
                and lease_instance_typed not in (None, "")
                and lease_instance_json != lease_instance_typed
            ):
                continue
            lease_instance_id = lease_instance_json or lease_instance_typed
            if not current_instance_id or lease_instance_id != current_instance_id:
                continue
            lease_account = lease.get("account_id")
            instance_account = instance.get("account_id")
            if (not lease_account or not instance_account or lease_account != instance_account):
                continue
            job = {
                "id": lease.get("owner_job_id") or f"orphan-instance:{instance.get('id')}",
                "owner_id": instance.get("owner_id"),
                "provider": lease.get("provider", "mock"),
                "instance_id": instance.get("id"),
                "_cleanup_instance_version": instance.get("version"),
            }
            try:
                self._mark_instance_deleted(job)
            except SchedulerError:
                continue
            recovered += 1
        return recovered

    def watchdog(self) -> dict:
        """Independent process entrypoint for timeout, orphan, and cleanup compensation."""
        self._tick_shared_instances(boot=False)
        claimed_jobs: list[tuple[dict, str]] = []
        with self.db_store.dispatch_lock() as acquired:
            if not acquired:
                return {"acquired": False, "recovered": 0, "reason": "busy"}
            now = self.clock()
            all_jobs = self.store.list("jobs", states=ACTIVE_STATES, include_snapshot=False)
            jobs = [
                x
                for x in all_jobs
                if x.get("state") in ACTIVE_STATES
                and (x.get("state") in {"cleanup_pending", "cleaning_up"} or self._expired(x))
                and not self._claim_live(x, now)
            ]
            # Claim selected jobs before releasing dispatch_lock so worker.tick()
            # cannot concurrently run _cleanup() on the exact same job.
            for job in jobs:
                token = uuid.uuid4().hex
                claimed = self._update(
                    "jobs",
                    job["id"],
                    {"claim_token": token, "claim_until": now + self.config.claim_ttl_seconds},
                    job.get("owner_id"),
                )
                claimed_jobs.append((claimed, token))
            job_by_id = {x["id"]: x for x in all_jobs}
            all_leases = self._leases_for()
            missing = {
                row["owner_job_id"] for row in all_leases
                if row.get("state") != "deleted" and row.get("owner_job_id") and row["owner_job_id"] not in job_by_id
            }
            if missing:
                owners = self.store.list("jobs", job_ids=missing, include_snapshot=False)
                job_by_id.update((row["id"], row) for row in owners)
            leases = [
                x
                for x in all_leases
                if x.get("state") != "deleted" and not x.get("shared_keepalive")
                and (
                    x.get("owner_job_id") not in job_by_id
                    or (
                        job_by_id.get(x.get("owner_job_id"), {}).get("state") in TERMINAL_STATES
                        and x.get("owner_id") == job_by_id.get(x.get("owner_job_id"), {}).get("owner_id")
                    )
                )
            ]
        recovered = 0
        try:
            for job, claim in claimed_jobs:
                try:
                    before = job.get("state")
                    self._advance_claimed(job, claim)
                    current = self._get("jobs", job["id"], job.get("owner_id"))
                    if current and current.get("state") != before:
                        recovered += 1
                finally:
                    self._release_claim(job["id"], claim, job.get("owner_id"))
        except Exception:
            for job, claim in claimed_jobs:
                self._release_claim(job["id"], claim, job.get("owner_id"))
            raise
        service_instances = self._service_instances()
        instances = {self._instance_id(row): row for row in service_instances}
        for lease in leases:
            instance = instances.get(lease.get("instance_id"))
            stopping = bool(instance and (instance.get("manual_stop_requested") or instance.get("state") in {"releasing", "cleanup_pending"}))
            if lease.get('state')=='idle' and not stopping and self.clock()<min(
                    float(lease.get('idle_deadline_at') or 0),float(lease.get('deadline_epoch') or 0)):
                continue
            associated = job_by_id.get(lease.get("owner_job_id"))
            expired = float(lease.get("deadline_epoch") or 0) < self.clock()
            if (
                associated is None and expired
            ) or (
                associated
                and associated.get("state") in TERMINAL_STATES
                and lease.get("owner_id") == associated.get("owner_id")
            ):
                if self._cleanup_orphan_lease(lease):
                    recovered += 1
        recovered += self._reconcile_deleted_lease_instances(all_leases, service_instances)
        return {"acquired": True, "recovered": recovered}

    def keepalive_retained_instances(self, *, interval_seconds: float = 120.0) -> dict:
        """Keep retained-idle Colab warm VMs alive and detect early upstream reclamation.

        Fail-soft by design: transient keep-alive errors never kill a retained VM.
        """
        if self.instance_service is None:
            return {"checked": 0, "kept_alive": 0, "reclaimed": 0}
        now = self.clock()
        shared = self._tick_shared_instances(boot=False, interval=interval_seconds)
        checked, kept_alive, reclaimed = shared["checked"], shared["kept_alive"], shared["reclaimed"]
        for instance in self._service_instances():
            if instance.get("is_shared") or instance.get("state") != "retained_idle" or instance.get("provider") != "colab":
                continue
            if instance.get("manual_stop_requested") or instance.get("runtime_deleted"):
                continue
            if instance.get("current_job_id"):
                continue
            idle_deadline = instance.get("idle_deadline_at")
            hard_deadline = instance.get("hard_deadline_at")
            if idle_deadline is not None and now >= float(idle_deadline):
                continue
            if hard_deadline is not None and now >= float(hard_deadline):
                continue
            owner_id = instance.get("owner_id")
            lease_id = instance.get("lease_id")
            if not owner_id or not lease_id:
                continue
            lease = self._get("leases", lease_id, owner_id)
            if not lease or lease.get("state") != "idle":
                continue
            handle = self._lease_handle(lease)
            if not handle:
                continue
            job_stub = {
                "id": lease.get("owner_job_id") or f"keepalive:{self._instance_id(instance)}",
                "owner_id": owner_id,
                "project_id": instance.get("project_id"),
                "provider": "colab",
                "account_id": instance.get("account_id") or lease.get("account_id"),
                "instance_id": self._instance_id(instance),
                "lease_id": lease_id,
            }
            if not self._compute_allowed(job_stub):
                try:
                    self.instance_service.stop(owner_id, job_stub["instance_id"], f"revoked:{lease_id}")
                except Exception as exc:  # noqa: BLE001 - concurrent allocate/delete must not abort keepalive loop
                    logging.getLogger(__name__).warning("revoked retained stop skipped: %s", type(exc).__name__)
                continue
            last_ping = float(lease.get("last_keepalive_at") or lease.get("last_active_at") or 0)
            if interval_seconds > 0 and (now - last_ping) < interval_seconds:
                continue
            checked += 1
            try:
                with _managed(self._provider(job_stub)) as provider:
                    keep_fn = getattr(provider, "keep_alive", None)
                    if not callable(keep_fn):
                        continue
                    res = keep_fn(handle)
            except Exception as exc:  # noqa: BLE001 - keepalive is best-effort
                logging.getLogger(__name__).warning("retained keepalive skipped: %s", type(exc).__name__)
                continue
            if isinstance(res, dict) and res.get("deleted") is True:
                with self.db_store.dispatch_lock() as acquired:
                    if not acquired:
                        continue
                    # Allocate uses the admission lock. Fence it until the lease is no longer reusable.
                    with self.db_store.admission_lock(timeout=1.0) as admitted:
                        if not admitted:
                            continue
                        current = self._get("leases", lease_id, owner_id)
                        fresh = self._service_instance_for_job(job_stub)
                        if (
                            not current or current.get("state") != "idle"
                            or current.get("owner_job_id") != lease.get("owner_job_id")
                            or current.get("request_id") != lease.get("request_id")
                            or current.get("instance_id") not in (None, job_stub["instance_id"])
                            or not fresh or fresh.get("state") != "retained_idle"
                            or fresh.get("current_job_id") or fresh.get("lease_id") != lease_id
                            or fresh.get("version") != instance.get("version")
                        ):
                            continue
                        self._update("leases", lease_id, {
                            "state": "deleted", "last_seen": now, "remote_deleted": True,
                            "remote_deleted_at": now, "remote_delete_source": "keepalive_reclaimed",
                            "instance_id": job_stub["instance_id"],
                        }, owner_id)
                    reclaimed += 1
                    try:
                        self._mark_instance_deleted({**job_stub, "_cleanup_instance_version": fresh["version"]})
                    except SchedulerError:
                        pass
            elif isinstance(res, dict) and res.get("alive") is True:
                kept_alive += 1
        return {"checked": checked, "kept_alive": kept_alive, "reclaimed": reclaimed}

    def cancel(self, owner_id: str, job_id: str) -> dict:
        job = self._get("jobs", job_id, owner_id)
        if not job:
            raise KeyError(job_id)
        if job.get("state") in TERMINAL_STATES:
            return job
        if job.get("state") in {"queued", "waiting_for_capacity"} and not self._lease(job) and not job.get("instance_id"):
            return self._set_state(
                job,
                "cancelled",
                "GPU job cancelled",
                cancel_requested=True,
                requested_outcome="cancelled",
                alloc_retry_at=None,
                queue_state=None,
                queue_gpu=None,
                queue_message=None,
            )
        return self._update(
            "jobs", job_id, {"cancel_requested": True, "requested_outcome": "cancelled"}, owner_id
        )

    def stop(self, owner_id: str) -> dict:
        count = 0
        for job in self.store.list("jobs", owner_id, states=ACTIVE_STATES, include_snapshot=False):
            self.cancel(owner_id, job["id"])
            count += 1
        stopping = 0
        if self.instance_service is not None:
            for instance in self.instance_service.list(owner_id):
                if not instance.get("is_shared") and instance.get("state") in {"ready", "retained_idle"} and not instance.get("current_job_id"):
                    instance_id = self._instance_id(instance)
                    self.instance_service.stop(owner_id, instance_id, f"stop-compute:{instance.get('version', 0)}")
                    stopping += 1
        return {"owner_id": owner_id, "cancelled": count, "instances_stopping": stopping}


__all__ = ["Scheduler", "SchedulerError", "TERMINAL_STATES", "ACTIVE_STATES"]
