"""Persistent instance allocation and lifecycle domain service.

The service is deliberately repository-facing rather than provider-facing.  It
makes the short, durable admission decision (account + instance + budget),
then leaves provider I/O to the scheduler.  Every state change increments the
row version and uses a conditional SQL UPDATE, so a process restart or a
second scheduler cannot silently steal an instance.
"""

from __future__ import annotations

import copy
import math
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Mapping

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.db import utc_isoformat

from .manifest import digest
from .rates import minute_rate, rolling_usage_units
from .sharing import (
    GPU_CAPABILITY_TABLE,
    actual_spec,
    ccu_depleted,
    compatible_job,
    evaluate_shared_access,
    healthy_account,
    rank_shared_instances,
    remaining,
    spec_key,
    warm_catalog,
    warm_compatible,
)

MAX_BOOT_RETRIES = 1000  # As in failure_retry_max, -1 means unlimited.
BOOT_TIMEOUT_SECONDS = 45 * 60
TRANSIENT_CAPACITY = {"NO_RUNTIMES", "CAPACITY_UNAVAILABLE"}
ALLOCATION_REASONS = TRANSIENT_CAPACITY | {
    "ACCELERATOR_UNAVAILABLE", "QUOTA_DENIED", "QUOTA_DENIED_REQUESTED_VARIANTS",
    "GCE_QUOTA_EXCEEDED", "QUOTA_EXCEEDED_USAGE_TIME", "DENYLISTED",
}
SHARED_REASONS = ALLOCATION_REASONS | {
    "manual_stop", "boot_failed", "boot_timeout", "ccu_depleted", "budget_exhausted",
    "account_revoked", "keepalive_expired", "remote_reclaimed", "heartbeat_failed",
    "lost_job", "purge_failed", "allocation_failed", "allocation_unknown", "warmup_failed",
    "probe_failed", "real_disabled", "credentials_invalid",
}


class InstanceServiceError(RuntimeError):
    """Base class for safe, domain-level allocation errors."""


class AllocationError(InstanceServiceError):
    """The requested account/instance cannot legally be allocated."""


class InstanceConflict(InstanceServiceError):
    """The resource changed state or is owned by another active operation."""


class RetainedLeasePending(InstanceConflict):
    """The previous job published an idle instance but still owns its active lease."""


class BudgetError(InstanceServiceError):
    """Allocation or retention has no safe, configured budget."""


class InstanceService:
    """Persistent instance state machine used by both API and Scheduler.

    ``repo`` is the GPU ``Repository``.  The implementation only relies on
    its public store/session shape plus the model registry, which lets a
    migration register the v0.2 tables without changing this domain service.
    """

    _INSTANCE_STATES = {"requested", "allocating", "warming", "draining", "ready", "busy", "retained_idle", "releasing", "deleted", "unknown", "cleanup_pending", "quarantined"}
    _IDLE_STATES = {"ready", "retained_idle"}
    _SENSITIVE = {"token", "access_token", "refresh_token", "connectioninfo", "connection_info", "handle", "secret", "password", "authorization", "signed_url"}
    _PUBLIC = {
        "is_shared", "shared_mode", "sharing_scope", "shared_user_ids", "active_job_owner_id", "warmup",
        "shared_history_hidden",
        "keepalive_policy", "hardware_profile", "drain_reason", "release_reason", "dirty_state", "error_code",
        "provision_spec", "boot", "billing_cursor", "drain_requested_at", "shared_created_by", "hard_deadline_source",
        "id", "owner_id", "project_id", "state", "version", "account_id", "account_alias_snapshot", "provider",
        "instance_label", "runtime_spec_requested", "runtime_spec_reported", "gpu_reported", "current_job_id",
        "lease_id", "hard_deadline_at", "idle_deadline_at", "retention_mode", "manual_stop_requested",
        "created_at", "updated_at", "last_seen_at", "generation", "selection_reason", "runtime_deleted",
        "allocation_key", "budget_reserved", "retention_reserved", "allocation_requested_at", "deletion_confirmed_at",
    }

    def __init__(self, repo, clock=time.time, config=None):
        self.repo = repo
        self.store = repo.store
        self.clock = clock
        self.config = config

    # ---- repository/model plumbing -------------------------------------------------
    def _model(self, kind):
        return self.repo._model(kind)

    @contextmanager
    def _tx(self):
        with self.store.db_lock(), self.store.Session.begin() as session:
            yield session

    @contextmanager
    def _admission(self):
        with self.store.admission_lock(timeout=float(self._cfg("admission_timeout_seconds", 1.0))) as acquired:
            if not acquired:
                raise InstanceConflict("资源分配正在进行，请稍后重试")
            yield

    @staticmethod
    def _data(row) -> dict:
        return copy.deepcopy(getattr(row, "data", None) or {})

    def _dict(self, row) -> dict:
        data = self._data(row)
        result = {"id": row.id, "owner_id": row.owner_id, "project_id": row.project_id}
        result.update(data)
        result.update(
            state=row.state,
            version=row.version,
            created_at=utc_isoformat(row.created_at),
            updated_at=utc_isoformat(row.updated_at),
        )
        return result

    def _cfg(self, name, default=None):
        cfg = self.config
        if cfg is None:
            return default
        if isinstance(cfg, Mapping):
            return cfg.get(name, default)
        return getattr(cfg, name, default)

    def _utcnow(self):
        return datetime.now(timezone.utc)

    def _set(self, row, payload: dict, *, state: str | None = None, expected_version: int | None = None, session=None):
        """CAS a row and update its JSON/state/version in one SQL statement."""
        expected = row.version if expected_version is None else expected_version
        values = {"data": copy.deepcopy(payload), "version": expected + 1, "updated_at": self._utcnow()}
        if state is not None:
            values["state"] = state
        for field in ("account_id", "instance_id", "current_job_id"):
            if hasattr(type(row), field) and field in payload:
                values[field] = payload[field]
        stmt = update(type(row)).where(type(row).id == row.id, type(row).version == expected).values(**values)
        result = session.execute(stmt)
        if result.rowcount != 1:
            raise InstanceConflict("实例状态已被其他调度器更新")
        row.data = copy.deepcopy(payload)
        row.version = expected + 1
        row.updated_at = values["updated_at"]
        if state is not None:
            row.state = state
        return row

    def _find(self, session, kind, record_id, owner_id=None):
        model = self._model(kind)
        stmt = select(model).where(model.id == record_id)
        if owner_id is not None:
            stmt = stmt.where(model.owner_id == owner_id)
        return session.scalar(stmt)

    def _rows(self, session, kind, owner_id=None):
        model = self._model(kind)
        stmt = select(model)
        if owner_id is not None:
            stmt = stmt.where(model.owner_id == owner_id)
        return list(session.scalars(stmt).all())

    @staticmethod
    def _value(data, *names, default=None):
        for name in names:
            if name in data:
                return data[name]
        return default

    def _job_policy(self, job):
        return job.get("execution_policy") if isinstance(job.get("execution_policy"), Mapping) else {}

    def _provider(self, job):
        return str(job.get("provider") or self._job_policy(job).get("provider") or "mock")

    def _requested(self, job, name):
        policy = self._job_policy(job)
        return job.get(f"requested_{name}") or job.get(name) or policy.get(f"requested_{name}") or policy.get(name)

    def _attempt_key(self, job):
        job_id = job.get("id")
        if not isinstance(job_id, str) or not job_id:
            raise AllocationError("job id is required for persistent allocation")
        attempt = job.get("attempt_id") or job.get("attempt_number") or job.get("attempt") or 1
        return f"{job_id}:{attempt}", str(uuid.uuid5(uuid.NAMESPACE_URL, f"colab-gpu-instance:{job_id}:{attempt}"))

    # ---- account, budget and selection --------------------------------------------
    def _account_id(self, row):
        return self._value(self._data(row), "account_id", default=row.id)

    def _account_legal(self, row, owner_id, project_id, provider, *, allow_pool: bool = False):
        if row.owner_id != owner_id and not allow_pool:
            return False
        data = self._data(row)
        if data.get("removed"):
            return False
        status = self._value(data, "auth_status", "status", "connection_status", default="connected")
        connected = self._value(data, "connected", default=status == "connected")
        if connected is not True or data.get("enabled", True) is not True or data.get("allow_allocation", True) is not True:
            return False
        allowed = self._value(data, "allowed_projects", "allowed_project_ids", "project_ids", "projects")
        if allowed and project_id not in set(allowed):
            return False
        account_provider = data.get("provider")
        if provider != "mock" and account_provider not in {None, provider, "colab", "google"}:
            return False
        return True

    def _user_row(self, session, owner_id):
        if not owner_id:
            return None
        from app.db import UserRow

        row = session.scalar(select(UserRow).where(UserRow.id == owner_id))
        return None if row is None else self._dict(row)

    def _user_policy(self, session, owner_id):
        from app.users import SUPER_ADMIN_ID, normalize_compute_policy

        cfg_max_job = self._cfg("max_job_units")
        cfg_max_rt = self._cfg("max_runtime_minutes", 30)
        row = self._user_row(session, owner_id)
        if row is None:
            is_super = owner_id == SUPER_ADMIN_ID
            return {
                "is_registered": False,
                "is_super_admin": is_super,
                "allow_real_gpu": True,
                "account_access": "all" if is_super else "assigned",
                "allowed_account_ids": [],
                "daily_units": None,
                "monthly_units": None,
                "max_job_units": cfg_max_job,
                "max_runtime_minutes": cfg_max_rt,
                "max_concurrent_instances": None,
            }
        is_super = row.get("id") == SUPER_ADMIN_ID
        policy = normalize_compute_policy(row.get("compute_policy"), is_super_admin=is_super)
        max_job = cfg_max_job if policy["max_job_units"] is None else (
            float(policy["max_job_units"]) if cfg_max_job is None else min(float(policy["max_job_units"]), float(cfg_max_job))
        )
        max_rt = cfg_max_rt if policy["max_runtime_minutes"] is None else min(int(policy["max_runtime_minutes"]), int(cfg_max_rt))
        return {
            "is_registered": True,
            "is_super_admin": is_super,
            "allow_real_gpu": bool(policy["allow_real_gpu"] and row.get("enabled") is not False),
            "account_access": policy["account_access"],
            "allowed_account_ids": list(policy["allowed_account_ids"]),
            # _check_budget enforces global limits separately, across all users.
            "daily_units": policy["daily_units"],
            "monthly_units": policy["monthly_units"],
            "max_job_units": max_job,
            "max_runtime_minutes": max_rt,
            "max_concurrent_instances": policy["max_concurrent_instances"],
        }

    def _pool_account_rows(self, session, owner_id):
        from app.users import SUPER_ADMIN_ID

        own = [r for r in self._rows(session, "accounts", owner_id) if not self._data(r).get("removed")]
        if owner_id == SUPER_ADMIN_ID:
            return own
        policy = self._user_policy(session, owner_id)
        if not policy["is_registered"]:
            return own
        if not policy["allow_real_gpu"] or policy["account_access"] == "none":
            return []
        pool = [
            row for row in self._rows(session, "accounts", SUPER_ADMIN_ID)
            if not self._data(row).get("removed") and self._data(row).get("provider") != "mock"
            and not self._data(row).get("is_mock")
        ]
        if policy["account_access"] == "all":
            return pool
        allowed = set(policy["allowed_account_ids"])
        return [row for row in pool if self._account_id(row) in allowed or row.id in allowed]

    def _make_mock_account(self, session, owner_id):
        model = self._model("accounts")
        account_id = f"mock-{uuid.uuid5(uuid.NAMESPACE_URL, f'colab-gpu-mock-account:{owner_id}').hex}"
        existing = session.scalar(select(model).where(model.id == account_id))
        if existing:
            return existing
        now = self._utcnow()
        payload = {
            "account_id": account_id,
            "alias": "Mock account",
            "provider": "mock",
            "connected": True,
            "auth_status": "connected",
            "enabled": True,
            "allow_allocation": True,
            "is_mock": True,
        }
        row = model(id=account_id, owner_id=owner_id, project_id=None, state="connected", data=payload, version=0, created_at=now, updated_at=now)
        session.add(row)
        session.flush()
        return row

    def _legal_accounts(self, session, owner_id, project_id, provider, requested, verified_ids=None):
        if provider == "mock":
            rows = self._rows(session, "accounts", owner_id)
            allow_pool = False
        else:
            rows = self._pool_account_rows(session, owner_id)
            allow_pool = True
        if verified_ids is not None:
            rows = [row for row in rows if self._account_id(row) in verified_ids]
        if requested:
            row = next((r for r in rows if self._account_id(r) == requested or r.id == requested), None)
            if row is None:
                raise AllocationError("指定账号不存在")
            if not self._account_legal(row, owner_id, project_id, provider, allow_pool=allow_pool):
                raise AllocationError("指定账号未连接、已禁用或不允许该项目")
            return [row]
        legal = [r for r in rows if self._account_legal(r, owner_id, project_id, provider, allow_pool=allow_pool)]
        if not legal and provider == "mock":
            legal = [self._make_mock_account(session, owner_id)]
        if not legal:
            raise AllocationError("没有可分配的授权账号")
        return sorted(legal, key=lambda row: self._account_id(row))

    def _estimate_units(self, job, provider, *, session=None):
        if provider == "mock":
            return 0.0
        rate = self._cfg("unit_rate")
        if rate is None:
            raise BudgetError("real GPU allocation requires an explicit unit_rate")
        try:
            rate = float(rate)
        except (TypeError, ValueError) as exc:
            raise BudgetError("GPU unit_rate is invalid") from exc
        if not math.isfinite(rate) or rate <= 0:
            raise BudgetError("GPU unit_rate must be finite and positive")
        raw = job.get("budget_units", job.get("estimated_units"))
        if raw is None:
            minutes = job.get("max_runtime_minutes") or self._job_policy(job).get("max_runtime_minutes") or self._cfg("max_runtime_minutes", 0)
            raw = float(minutes) * rate
        try:
            units = float(raw)
        except (TypeError, ValueError) as exc:
            raise BudgetError("GPU budget estimate is invalid") from exc
        if not math.isfinite(units) or units < 0:
            raise BudgetError("GPU budget estimate is invalid")
        maximum = self._cfg("max_job_units")
        if session is not None:
            user_policy = self._user_policy(session, job.get("owner_id"))
            if user_policy.get("is_registered") and user_policy.get("max_job_units") is not None:
                maximum = user_policy["max_job_units"] if maximum is None else min(float(maximum), float(user_policy["max_job_units"]))
        if maximum is not None and units > float(maximum):
            raise BudgetError("单任务算力预算不足")
        return units

    def _account_budget_limits(self, account):
        """Read the account-directory budget shape and fail closed when absent."""
        account_data = self._data(account)
        nested = account_data.get("budget")
        nested = nested if isinstance(nested, Mapping) else {}
        # The UI/API stores budget.daily/monthly.  The flat names remain a
        # narrow migration compatibility path, but global config is never used
        # as a substitute for an unconfigured real account.
        daily = self._value(nested, "daily", "daily_units", "daily_budget_units")
        monthly = self._value(nested, "monthly", "monthly_units", "monthly_budget_units")
        if daily is None:
            daily = self._value(account_data, "daily_units", "daily_budget_units", "budget_units")
        if monthly is None:
            monthly = self._value(account_data, "monthly_units", "monthly_budget_units")
        if daily is None:
            raise BudgetError("未设置账号日预算")
        try:
            daily = None if daily == "unlimited" else float(daily)
            monthly = None if monthly in (None, "unlimited") else float(monthly)
        except (TypeError, ValueError) as exc:
            raise BudgetError("账号预算无效") from exc
        if (daily is not None and (not math.isfinite(daily) or daily < 0)) or (monthly is not None and (not math.isfinite(monthly) or monthly < 0)):
            raise BudgetError("账号预算无效")
        return daily, monthly

    def _budget_totals(self, session, owner_id, account_id=None, *, legacy_account_owner=None, pool_rows=None):
        """Return billed usage plus every still-live instance reservation."""
        now = float(self.clock())
        daily = monthly = 0.0
        segments, instances = pool_rows or (
            self._rows(session, "instance_usage_segments", owner_id), self._rows(session, "instances")
        )
        for row in segments:
            data = self._data(row)
            if account_id is not None and data.get("account_id") != account_id and not (
                data.get("account_id") is None and row.owner_id == legacy_account_owner
            ):
                continue
            value = data.get("actual_units") if data.get("actual_units") is not None else data.get("estimated_units")
            if value is None:
                continue
            day, month = rolling_usage_units(data, float(value), now)
            daily += day
            monthly += month

        for row in instances:
            data = self._data(row)
            if owner_id is not None and row.owner_id != owner_id:
                if data.get("is_shared") and data.get("active_job_owner_id") == owner_id:
                    daily += float(data.get("budget_reserved") or 0)
                    monthly += float(data.get("budget_reserved") or 0)
                continue
            if account_id is not None and data.get("account_id") != account_id:
                continue
            # retained_idle and releasing are billable until remote deletion is
            # confirmed.  Unknown/cleanup states are also fail-closed here.
            if row.state == "deleted":
                continue
            reserved = float(data.get("budget_reserved") or 0) + float(data.get("retention_reserved") or 0)
            if data.get("is_shared"):
                task = float(data.get("budget_reserved") or 0)
                if owner_id and data.get("active_job_owner_id") != owner_id:
                    task = 0
                retention = float(data.get("retention_reserved") or 0)
                if (not retention and row.state in {"draining", "quarantined", "releasing"}
                        and data.get("lease_id") and data.get("provider") == "colab"):
                    # Pre-upgrade job completion could zero a live machine's
                    # reservation. Account for that lease until cleanup wins.
                    minutes = min(60, (data.get("keepalive_policy") or {}).get("max_minutes") or 60)
                    retention = round(minutes * self._shared_rate("colab", actual_spec(data)), 4)
                reserved = max(task, retention)
            daily += reserved
            monthly += reserved
        return daily, monthly

    def _check_budget(self, session, account, additional_units, *, job_owner_id=None, reserved_slice=0,
                      global_slice=None, reservation_owner_id=None):
        account_daily, account_monthly = self._account_budget_limits(account)
        # A shared job consumes time already reserved for this machine.
        incremental = max(0, additional_units-reserved_slice)
        from .budgets import global_limits, overrides

        global_daily, global_monthly = global_limits(session, self._cfg("daily_units"), self._cfg("monthly_units"))
        if global_daily is None and overrides(session).get("daily") != "unlimited":
            raise BudgetError("未设置全局日预算")

        account_id = self._account_id(account)
        # Account-level spend sums across every user sharing this Google account.
        account_daily_used, account_monthly_used = self._budget_totals(
            session, None, account_id, legacy_account_owner=account.owner_id
        )
        if account_daily is not None and account_daily_used + incremental > account_daily:
            raise BudgetError("账号日预算不足（近 24 小时，含预留） · GPU account budget exceeded")
        if account_monthly is not None and account_monthly_used + incremental > account_monthly:
            raise BudgetError("账号月预算不足（近 31 天，含预留）")

        # User-level quota applies independently to each registered user.
        if job_owner_id:
            user_policy = self._user_policy(session, job_owner_id)
            if user_policy.get("daily_units") is not None or user_policy.get("monthly_units") is not None:
                user_daily_used, user_monthly_used = self._budget_totals(session, job_owner_id)
                # Only the machine owner already carries the keepalive reservation.
                user_increment = incremental if reservation_owner_id == job_owner_id else additional_units
                user_daily_cap = user_policy.get("daily_units")
                user_monthly_cap = user_policy.get("monthly_units")
                if user_daily_cap is not None and user_daily_used + user_increment > float(user_daily_cap):
                    raise BudgetError("用户每日算力配额已满")
                if user_monthly_cap is not None and user_monthly_used + user_increment > float(user_monthly_cap):
                    raise BudgetError("用户每月算力配额已满")

        global_daily_used, global_monthly_used = self._budget_totals(session, None)
        if global_slice is not None:
            incremental = max(0, additional_units - global_slice)
        if global_daily is not None and global_daily_used + incremental > global_daily:
            raise BudgetError("全局日预算不足（近 24 小时，含预留） · GPU global budget exceeded")
        if global_monthly is not None and global_monthly_used + incremental > global_monthly:
            raise BudgetError("全局月预算不足（近 31 天，含预留）")

    def recheck_create_budget(self, job):
        """Called under the scheduler's admission lock before the first create intent."""
        with self._tx() as session:
            instance = self._instance_for_job(session, job)
            if (instance is None or instance.state != "allocating" or instance.current_job_id != job["id"]
                    or instance.data.get("lease_id") != job["lease_id"]):
                raise InstanceConflict("实例预留已变更")
            account = self._account_row(session, instance.data["account_id"], job["owner_id"])
            if account is None:
                raise BudgetError("GPU account is not configured")
            # All three totals already include this live instance's reservation.
            self._check_budget(session, account, 0, job_owner_id=job["owner_id"])

    def _reserve_budget(self, session, job, account, provider):
        units = self._estimate_units(job, provider, session=session)
        if provider == "mock":
            return 0.0
        self._check_budget(session, account, units, job_owner_id=job.get("owner_id"))
        return units

    def _retention_units(self, provider, minutes):
        if provider == "mock":
            return 0.0
        rate = self._cfg("unit_rate")
        if not rate or rate <= 0:
            raise BudgetError("real GPU retention requires a positive unit_rate")
        return float(minutes) * rate

    def _cursor_id(self, owner_id, project_id):
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"colab-gpu-allocation-cursor:{owner_id}:{project_id or ''}"))

    def _choose_account(self, session, accounts, owner_id, project_id):
        if len(accounts) == 1:
            return accounts[0]
        # Prefer pool accounts not currently running an active instance for any user.
        active_account_ids = {
            self._value(self._data(r), "account_id")
            for r in self._rows(session, "instances")
            if r.state in self._INSTANCE_STATES - {"deleted"}
        }
        pool = [a for a in accounts if self._account_id(a) not in active_account_ids] or accounts
        model = self._model("allocation_cursors")
        cursor_id = self._cursor_id(owner_id, project_id)
        cursor = session.scalar(select(model).where(model.id == cursor_id))
        if cursor is None:
            now = self._utcnow()
            cursor = model(id=cursor_id, owner_id=owner_id, project_id=project_id, state="active", version=0, data={"next_index": 0}, created_at=now, updated_at=now)
            session.add(cursor)
            session.flush()
        data = self._data(cursor)
        index = int(data.get("next_index", 0)) % len(pool)
        selected = pool[index]
        data.update(next_index=(index + 1) % len(pool), last_account_id=self._account_id(selected))
        self._set(cursor, data, state="active", session=session)
        return selected

    @staticmethod
    def _spec_satisfies(actual_key: Mapping, requested_key: Mapping) -> bool:
        actual_variant = str(actual_key.get("variant") or "").upper()
        req_variant = str(requested_key.get("variant") or "").upper()
        if actual_variant == "GPU":
            actual_variant = "VARIANT_GPU"
        if req_variant == "GPU":
            req_variant = "VARIANT_GPU"
        actual_accel = str(actual_key.get("accelerator") or "").upper()
        req_accel = str(requested_key.get("accelerator") or "").upper()
        if actual_variant != req_variant or actual_accel != req_accel:
            return False
        actual_shape = str(actual_key.get("shape") or "SHAPE_STANDARD").upper()
        req_shape = str(requested_key.get("shape") or "SHAPE_STANDARD").upper()
        if actual_shape in {"", "STANDARD"}:
            actual_shape = "SHAPE_STANDARD"
        elif actual_shape in {"HIGHMEM", "HIGH_RAM"}:
            actual_shape = "SHAPE_HIGHMEM"
        if req_shape in {"", "STANDARD"}:
            req_shape = "SHAPE_STANDARD"
        elif req_shape in {"HIGHMEM", "HIGH_RAM"}:
            req_shape = "SHAPE_HIGHMEM"
        if req_shape == "SHAPE_HIGHMEM":
            return actual_shape == "SHAPE_HIGHMEM"
        if actual_shape in {"SHAPE_STANDARD", "SHAPE_HIGHMEM"} and req_shape == "SHAPE_STANDARD":
            return True
        return actual_shape == req_shape

    def _compatible(self, instance, job, account_id, session):
        data = self._data(instance)
        if instance.id in set(job.get("avoid_instance_ids") or []):
            return False
        if self._value(data, "account_id") != account_id:
            return False
        if data.get("current_job_id") is not None:
            return False
        if instance.state not in self._IDLE_STATES:
            return False
        if data.get("manual_stop_requested") or data.get("runtime_deleted") or data.get("cleanup_claim_token"):
            return False
        now = self.clock()
        if data.get("hard_deadline_at") is not None and now >= float(data["hard_deadline_at"]):
            return False
        if data.get("idle_deadline_at") is not None and now >= float(data["idle_deadline_at"]):
            return False
        policy = self._job_policy(job)
        requested = (
            job.get("requested_spec") or policy.get("requested_spec")
            or ((job.get("snapshot") or {}).get("manifest") or {}).get("compute_spec")
        )
        if (
            self._provider(job) == "colab" and policy.get("gpu_selection") != "auto"
            and requested and not self._requested(job, "instance_id")
        ):
            actual = data.get("runtime_spec_requested")
            if not actual and data.get("lease_id"):
                lease = self._find(session, "leases", data["lease_id"], instance.owner_id)
                actual = self._data(lease).get("selected_spec")
            requested_key = requested.get("key", requested) if isinstance(requested, Mapping) else requested
            actual_key = actual.get("key", actual) if isinstance(actual, Mapping) else actual
            if isinstance(requested_key, Mapping) and isinstance(actual_key, Mapping):
                if not self._spec_satisfies(actual_key, requested_key):
                    return False
            elif requested_key != actual_key:
                return False
        signature = job.get("compatibility_signature")
        if signature and data.get("compatibility_signature") != signature:
            return False
        if data.get("lease_id"):
            lease = self._find(session, "leases", data["lease_id"], instance.owner_id)
            if (instance.state == "retained_idle" and lease is not None
                    and lease.state in {"active", "busy"} and lease.instance_id == instance.id):
                # Completion publishes the idle lease after the instance. A
                # queue request must wait, not fall through to a paid create.
                raise RetainedLeasePending("retained lease pending")
            if lease is None or lease.state != "idle":
                return False
            lease_data = self._data(lease)
            for field in ("idle_deadline_at", "deadline_epoch"):
                if lease_data.get(field) is not None and now >= float(lease_data[field]):
                    return False
        return True

    # Shared instances always belong to the administrator. The lease's idle
    # owner_job_id is the provisioning identity required by the Colab adapter.
    def _shared_scope(self, session, body):
        scope = body.get("sharing_scope", "all_enabled")
        users = sorted(set(body.get("shared_user_ids") or [])) if scope == "selected_users" else []
        if scope not in {"all_enabled", "account_assigned", "selected_users"} or (
            scope == "selected_users" and (not users or any(not self._user_row(session, uid) for uid in users))
        ):
            raise AllocationError("请选择有效的共享用户")
        return dict(sharing_scope=scope, shared_user_ids=users)

    def _warmup(self, session, body, previous=None):
        mode = body.get("warmup_mode", "all_published")
        published = {row.workflow_key for row in self._rows(session, "workflows", "owner")
                     if row.state == "published"}
        keys = sorted(published) if mode == "all_published" else []
        if mode == "selected":
            keys = list(dict.fromkeys(body.get("warmup_workflows") or []))
            if not keys or not set(keys) <= published:
                raise AllocationError("请选择已发布的工作流")
        previous = previous or {}
        return dict(mode=mode, requested_workflows=keys, state="pending" if keys else "none",
                    progress=0, items=[], execution_id=None,
                    cache_slots=max(previous.get("cache_slots", 0), len(set(keys) | set(previous.get("warmed_workflows", [])))),
                    warmed_workflows=previous.get("warmed_workflows", []),
                    warmed_env_keys=previous.get("warmed_env_keys", []))

    def _keepalive(self, body, old=None):
        old = old or {}
        mode = body.get("keepalive_mode", "timed")
        minutes = body.get("keepalive_minutes")
        extend = body.get("extend_minutes")
        if extend is not None:
            if not old.get("max_minutes") or minutes is not None or mode != "timed" or not 30 <= extend <= 360:
                raise AllocationError("不能延长该保活策略")
            minutes = old["max_minutes"] + extend
        if mode == "timed" and minutes is None:
            minutes = 240
        if (mode == "timed" and not 30 <= minutes <= 720) or (mode == "unlimited" and minutes is not None):
            raise AllocationError("保活时长须为 30–720 分钟或不限时")
        start = old.get("started_at")
        return dict(old, mode=mode, max_minutes=minutes, started_at=start,
                    deadline_at=start + minutes*60 if start is not None and minutes else None,
                    boot_hard_deadline_at=old.get("boot_hard_deadline_at", self.clock() + BOOT_TIMEOUT_SECONDS),
                    ping_failures=old.get("ping_failures", 0))

    def _shared_accounts(self, session, provider, requested):
        if provider == "mock" and not requested:
            return [self._make_mock_account(session, "owner")]
        rows = self._legal_accounts(session, "owner", None, provider, requested)
        return [r for r in rows if healthy_account(self._dict(r)) and
                (r.data.get("provider") == "mock") == (provider == "mock")]

    def _fallback_specs(self, session, provider, warm):
        catalog = warm_catalog(
            [self._dict(r) for r in self._rows(session, "workflows", "owner")],
            [self._dict(r) for r in self._rows(session, "models", "owner")], provider,
        )
        targets = [catalog[k] for k in warm["requested_workflows"] if k in catalog]
        specs = []
        for card, shape in (("L4", "STANDARD"), ("T4", "HIGHMEM"), ("T4", "STANDARD"),
                            ("A100", "STANDARD"), ("A100", "HIGHMEM")):
            spec = dict(variant="VARIANT_GPU", accelerator=card, shape="SHAPE_" + shape)
            if not targets or all(warm_compatible({"runtime_spec_requested": spec}, *t) for t in targets):
                specs.append(spec)
            if card == "T4" and shape == "STANDARD" and len(specs) == 3:
                break
        if not specs:
            raise AllocationError("没有满足预热工作流资源要求的 GPU 规格")
        return specs

    def _select_shared_pair(self, session, provider, specs, accounts, policy):
        from . import ccu

        balances = ccu.read_state().get("snapshots", {}) if provider != "mock" else {}
        minimum = self._cfg("shared_min_ccu_balance", 0.5)
        budget_error = None
        for index, spec in enumerate(specs):
            reserved = self._shared_rate(provider, spec) * min(60, policy["max_minutes"] or 60)
            for account in accounts:
                if provider != "mock":
                    if ccu_depleted(spec, balances.get(self._account_id(account)), minimum):
                        continue
                    try:
                        self._check_budget(session, account, reserved)
                    except BudgetError as exc:
                        budget_error = exc
                        continue
                return account, specs[index:], reserved
        if budget_error:
            raise budget_error
        raise AllocationError("无可用管理员算力账号")

    @staticmethod
    def _shared_release_confirmed(state, data):
        # Older schedulers wrote runtime_deleted even when a failed REST
        # operation had never been checked. Require affirmative new evidence.
        boot = data.get("boot") or {}
        evidence = boot.get("release_evidence")
        # Older provider_delete could also mean initial REST 404 before
        # visibility, or a legacy tunnel done flag with no endpoint.
        verified = evidence in {"no_outstanding_lease", "provider_delete_confirmed", "keepalive_reclaimed"}
        if evidence == "provider_delete" and (data.get("keepalive_policy") or {}).get("started_at") is not None:
            verified = True
        return bool(
            state == "deleted" and data.get("runtime_deleted") and data.get("deletion_confirmed_at") is not None
            and verified
        )

    @classmethod
    def _can_retry_shared(cls, state, data):
        boot = data.get("boot") or {}
        return bool(
            cls._shared_release_confirmed(state, data)
            and not boot.get("retried_by") and data.get("release_reason") not in {"manual_stop", "keepalive_expired"}
            and (data.get("keepalive_policy") or {}).get("started_at") is None
        )

    def hide_shared_history(self, owner, instance_ids):
        """Only change list visibility. Never infer release from a dismissal."""
        if owner != "owner":
            raise AllocationError("仅管理员可清理共享机器历史")
        ids = set(instance_ids)
        model = self._model("instances")
        with self._tx() as session:
            rows = session.scalars(select(model).where(
                model.owner_id == owner, model.id.in_(ids)
            ).order_by(model.id)).all()
            if len(rows) != len(ids) or any(not row.data.get("is_shared") for row in rows):
                raise KeyError("shared history")
            if any(row.state != "deleted" or row.current_job_id for row in rows):
                raise InstanceConflict("只能移除已结束的共享机器历史")
            for row in rows:
                if not row.data.get("shared_history_hidden"):
                    self._set(row, dict(row.data, shared_history_hidden=True), session=session)
        return len(ids)

    def create_shared(self, owner, key, *, verified_accounts=None, **body):
        if owner != "owner" or not key:
            raise AllocationError("仅管理员可创建共享机，须提供幂等键")
        provider = body.get("provider", "colab")
        retries = body.get("boot_retries", 0)
        if type(retries) is not int or not -1 <= retries <= MAX_BOOT_RETRIES:
            raise AllocationError(f"开机额外重试次数须为 0–{MAX_BOOT_RETRIES} 的整数或 -1（无限重试）")
        # Keep the digest of requests issued before these optional fields existed.
        if not retries:
            body.pop("boot_retries", None)
        if body.get("retry_of") is None:
            body.pop("retry_of", None)
        if provider != "mock" and (not self._cfg("real_enabled") or not self._cfg("unit_rate")):
            raise AllocationError("未启用真实 GPU 或未设置算力费率")
        with self._admission(), self._tx() as session:
            op, result, done = self._operation(session, owner, None, "shared", key, body)
            if done:
                return result
            previous = None
            if "retry_of" in body:
                previous = self._find(session, "instances", body["retry_of"], owner)
                if not previous or not previous.data.get("is_shared"):
                    raise KeyError(body["retry_of"])
                if (previous.data.get("provider") != provider
                        or not self._can_retry_shared(previous.state, previous.data)):
                    raise InstanceConflict("原申请尚未确认释放或已重新申请，请刷新列表")
            live = [r for r in self._rows(session, "instances") if r.state != "deleted"]
            limit = self._cfg("max_concurrent_instances") or self._user_policy(session, owner)["max_concurrent_instances"]
            if (sum(bool(r.data.get("is_shared")) for r in live) >= self._cfg("max_shared_instances", 2)
                    or (limit and len(live) >= limit)):
                raise InstanceConflict("SHARED_INSTANCE_LIMIT_REACHED")
            warm = self._warmup(session, body)
            policy = self._keepalive(body)
            requested = body.get("requested_spec")
            if body.get("gpu_selection") == "specific" and not requested:
                raise AllocationError("指定 GPU 需要 requested_spec")
            if requested and spec_key(requested) not in GPU_CAPABILITY_TABLE:
                raise AllocationError("不支持该 GPU 规格")
            specs = [requested] if requested else self._fallback_specs(session, provider, warm)
            aid = body.get("account_id")
            accounts = self._shared_accounts(session, provider, aid)
            if verified_accounts is not None:
                accounts = [a for a in accounts if self._account_id(a) in verified_accounts]
            occupied = {r.account_id for r in live}
            accounts.sort(key=lambda a: self._account_id(a) in occupied)
            account, specs, reserved = self._select_shared_pair(session, provider, specs, accounts, policy)
            data = dict(is_shared=True, shared_mode="keepalive", shared_created_by=owner, provider=provider,
                        account_id=self._account_id(account), account_alias_snapshot=account.data.get("alias"),
                        instance_label=body.get("instance_label") or "共享保活机器", active_job_owner_id=None,
                        current_job_id=None, keepalive_policy=policy, warmup=warm,
                        boot=dict(max_retries=retries, retries_used=0, attempts=0, release_evidence=None),
                        provision_spec=dict(account_selection="specific" if aid else "auto",
                                            requested_account_id=aid, verified_accounts=verified_accounts, gpu_selection="specific" if requested else "auto",
                                            requested_spec=requested, fallback_specs=specs, attempted_pairs=[]),
                        runtime_spec_requested=specs[0], retention_reserved=round(reserved, 4),
                        budget_reserved=0, dirty_state=False, hardware_profile={}, billing_cursor={},
                        hard_deadline_source="shared_keepalive", **self._shared_scope(session, body))
            row = self._model("instances")(id=str(uuid.uuid4()), owner_id=owner, account_id=data["account_id"],
                                           data=data, state="requested", version=1)
            session.add(row)
            session.flush()
            if previous:
                prior_data = self._data(previous)
                prior_data.setdefault("boot", {})["retried_by"] = row.id
                self._set(previous, prior_data, session=session)
            result = self._dict(row)
            self._emit(session, owner, None, row.id, None, row.state, "shared instance requested")
            self._finish_operation(op, result, session)
            return result

    def _edit_shared(self, owner, id, key, kind, body):
        if owner != "owner" or not key:
            raise KeyError(id)
        with self._admission(), self._tx() as session:
            op, result, done = self._operation(session, owner, id, kind, key, body)
            if done:
                return result
            row = self._find(session, "instances", id, owner)
            if not row or not row.data.get("is_shared"):
                raise KeyError(id)
            if row.state not in {"requested", "allocating", "warming", "ready", "retained_idle", "busy"}:
                raise InstanceConflict("SHARED_INSTANCE_DRAINING")
            data, state = self._data(row), row.state
            if kind == "sharing":
                data.update(self._shared_scope(session, body))
            elif kind == "warmup":
                if state not in self._IDLE_STATES or row.current_job_id or data.get("io_token"):
                    raise InstanceConflict("实例忙碌中")
                data["warmup"] = self._warmup(session, body, data["warmup"])
                data["keepalive_policy"]["boot_hard_deadline_at"] = self.clock() + BOOT_TIMEOUT_SECONDS
                state = "warming"
            else:
                data["keepalive_policy"] = self._keepalive(body, data["keepalive_policy"])
                data["hard_deadline_at"] = data["keepalive_policy"]["deadline_at"]
                previous = data.get("retention_reserved") or 0
                self._reserve_slice(data)
                if data["provider"] != "mock" and data["retention_reserved"] > previous:
                    account = self._account_row(session, data["account_id"], owner)
                    self._check_budget(session, account, data["retention_reserved"], reserved_slice=previous)
            if data.get("lease_id") and kind != "sharing":
                lease = self._find(session, "leases", data["lease_id"], owner)
                self._set(lease, dict(lease.data, **self.lease_policy(data)),
                          state="active" if state == "warming" else lease.state, session=session)
            self._set(row, data, state=state, expected_version=body.get("expected_version"), session=session)
            result = self._dict(row)
            self._emit(session, owner, None, id, None, state, f"shared {kind} updated")
            self._finish_operation(op, result, session)
            return result

    def update_keepalive(self, owner, id, key, **body):
        return self._edit_shared(owner, id, key, "keepalive", body)

    def update_sharing(self, owner, id, key, **body):
        return self._edit_shared(owner, id, key, "sharing", body)

    def trigger_warmup(self, owner, id, key, **body):
        return self._edit_shared(owner, id, key, "warmup", body)

    def enter_draining(self, owner, id, reason, expected_version=None):
        with self._admission(), self._tx() as session:
            row = self._find(session, "instances", id, owner)
            if owner != "owner" or not row or not row.data.get("is_shared"):
                raise KeyError(id)
            if row.state in {"deleted", "draining", "releasing", "quarantined"}:
                return self._dict(row)
            state = "draining" if row.current_job_id else "releasing"
            data = dict(row.data, drain_reason=reason, release_reason=reason, drain_requested_at=self.clock())
            data.get("boot", {}).pop("next_retry_at", None)
            self._set(row, data, state=state, expected_version=expected_version, session=session)
            self._emit(session, owner, None, id, None, state, reason)
            return self._dict(row)

    def lease_policy(self, data):
        policy = data["keepalive_policy"]
        deadline = policy["deadline_at"]
        horizon = self.clock()+43200 if policy["mode"] == "unlimited" else None
        return dict(keepalive_mode=policy["mode"], keepalive_deadline_at=deadline,
                    deadline_epoch=deadline or horizon or policy["boot_hard_deadline_at"], rolling_horizon_at=horizon)

    @staticmethod
    def _shared_rate(provider, spec):
        return 0 if provider == "mock" else minute_rate(spec)

    def _reserve_slice(self, data):
        minutes = min(60, remaining(data, self.clock())/60, data["keepalive_policy"]["max_minutes"] or 60)
        if minutes <= 0:
            # Expiration requests release. The last slice still protects
            # capacity while shutdown or an in-flight ping completes.
            return
        data["retention_reserved"] = round(minutes*self._shared_rate(data["provider"], actual_spec(data)), 4)

    def public_for_viewer(self, instance, viewer, *, queue_depth=0):
        uid = viewer["id"] if isinstance(viewer, Mapping) else viewer
        row = self.public(instance)
        if not instance.get("is_shared"):
            if instance.get("owner_id") != uid:
                raise KeyError(instance["id"])
            return dict(row, can_manage=True, is_shared=False)
        access = evaluate_shared_access(self.repo, uid, instance)
        if not access.can_use:
            raise KeyError(instance["id"])
        mine = instance.get("active_job_owner_id") == uid
        row.update(can_manage=access.can_manage, busy=bool(instance.get("current_job_id")),
                   active_job_is_mine=mine, queue_depth=queue_depth)
        left = remaining(instance, self.clock())
        row["keepalive_policy"]["remaining_seconds"] = int(left) if math.isfinite(left) else None
        if access.can_manage:
            row["release_confirmed"] = self._shared_release_confirmed(row["state"], row)
            row["can_retry"] = self._can_retry_shared(row["state"], row)
            return row

        def only(data, keys):
            return {k: data[k] for k in keys.split() if k in data}

        safe = only(row, "id state provider instance_label is_shared shared_mode can_manage gpu_reported queue_depth busy active_job_is_mine")
        for field in ("runtime_spec_requested", "runtime_spec_reported"):
            spec = row.get(field) or {}
            safe[field] = only(spec.get("key", spec), "variant accelerator shape")
        safe["hardware_profile"] = only(row.get("hardware_profile") or {}, "vram_total_mb ram_total_mb gpu_name")
        safe["keepalive_policy"] = only(row["keepalive_policy"], "mode deadline_at remaining_seconds")
        warm = row["warmup"]
        safe["warmup"] = only(warm, "mode state progress current_workflow_key warmed_workflows")
        safe["warmup"]["items"] = [only(item, "workflow_key state") for item in warm.get("items", [])]
        safe.update(account_id=None, account_alias_snapshot=None, current_job_id=row.get("current_job_id") if mine else None)
        return safe

    def _claim_shared(self, session, instance, job):
        from . import ccu

        data, owner = self._data(instance), job["owner_id"]
        queued = self._find(session, "jobs", job["id"], owner)
        if (not queued or queued.state not in {"queued", "validating", "waiting_for_capacity"}
                or queued.data.get("cancel_requested") or queued.data.get("lease_id")):
            raise InstanceConflict("共享机任务已变更")
        if data.get("io_token") and (data.get("io_until") or 0) > self.clock():
            raise InstanceConflict("shared operation pending")
        if (instance.owner_id != "owner" or not data.get("is_shared") or instance.state not in self._IDLE_STATES
                or instance.current_job_id or data.get("dirty_state") or remaining(data, self.clock()) <= 0):
            raise InstanceConflict("共享实例不可用")
        policy = self._user_policy(session, owner)
        policy["enabled"] = (self._user_row(session, owner) or {}).get("enabled") is True
        if data["sharing_scope"] == "account_assigned":
            policy["accessible_ids"] = {self._account_id(r) for r in self._pool_account_rows(session, owner)
                                        if r.data.get("enabled", True)}
        inst = self._dict(instance)
        if not evaluate_shared_access(self.repo, owner, inst, policy=policy).can_use:
            raise AllocationError("SHARED_INSTANCE_ACCESS_REVOKED")
        if not compatible_job(inst, job):
            raise AllocationError("INSTANCE_SPEC_INCOMPATIBLE")
        lease = self._find(session, "leases", data["lease_id"], "owner")
        if (not lease or lease.state != "idle" or not lease.data.get("shared_keepalive")
                or lease.instance_id != instance.id or lease.account_id != instance.account_id
                or lease.data.get("active_job_owner_id") or not lease.data.get("handle")):
            raise InstanceConflict("共享租约已失效")
        if lease.data.get("tunnel_endpoint") and self.repo.tunnel_conflict(
            session, lease.id, lease.account_id, lease.data["tunnel_endpoint"]
        ):
            raise InstanceConflict("共享隧道归属待核实")
        account = self._account_row(session, data["account_id"], "owner")
        if not account or not healthy_account(self._dict(account)):
            raise AllocationError("管理员账号已停用")
        if data["provider"] != "mock" and ccu_depleted(
            actual_spec(data), ccu.read_state().get("snapshots", {}).get(data["account_id"]),
            self._cfg("shared_min_ccu_balance", 0.5),
        ):
            raise AllocationError("共享机算力不足")
        maximum = policy.get("max_concurrent_instances")
        if maximum and owner != "owner" and data["provider"] != "mock":
            count = sum(r.state != "deleted" and r.data.get("provider") != "mock" and
                        (r.owner_id == owner or r.data.get("active_job_owner_id") == owner)
                        for r in self._rows(session, "instances"))
            if count >= maximum:
                raise InstanceConflict("已达到当前用户并发实例上限")
        now = self.clock()
        minutes = min(int(job.get("max_runtime_minutes") or 30), policy["max_runtime_minutes"])
        rate = self._shared_rate(data["provider"], actual_spec(data))
        units = self._estimate_units(dict(job, budget_units=minutes*rate), data["provider"], session=session)
        if data["provider"] != "mock":
            self._check_budget(session, account, units, job_owner_id=owner,
                               reserved_slice=data["retention_reserved"], reservation_owner_id=instance.owner_id)
        data.update(current_job_id=job["id"], active_job_owner_id=owner, job_started_at=now,
                    last_seen_at=now, selection_reason="shared_reuse", budget_reserved=units)
        self._set(instance, data, state="busy", session=session)
        handle = dict(lease.data["handle"], owner_id="owner", job_id=job["id"], owner_job_id=job["id"])
        self._set(lease, dict(lease.data, owner_job_id=job["id"], current_job_id=job["id"],
                             active_job_owner_id=owner, handle=handle, last_active_at=now),
                  state="active", session=session)
        self._bind_job_rows(session, dict(job, lease_id=lease.id, max_runtime_minutes=minutes,
                                          deadline_epoch=now+minutes*60, unit_rate=rate), instance, account, units)
        self._emit(session, "owner", None, instance.id, job["id"], "busy", "shared job bound")
        return self._dict(instance)

    def _shared_usage(self, session, instance, data, now, job=None):
        cursor = data["billing_cursor"]
        boot = cursor.get("boot_started_at")
        if boot is None:
            return
        if job:
            start = data["job_started_at"]
            key = f"shared-job:{instance.id}:{job['id']}:{job.get('execution_id') or job.get('attempt_id') or start}"
            minutes = max(0, now - start) / 60
            if self._write_shared_segment(session, instance, data, key, start, now, minutes, job):
                cursor["billed_job_minutes"] = cursor.get("billed_job_minutes", 0) + minutes
            return

        # Charge only the new idle interval. Split even a missed checkpoint
        # across successive hourly buckets anchored to this VM's boot.
        end = data["job_started_at"] if data.get("current_job_id") else now
        billed = cursor.get("billed_overhead_minutes", 0)
        total = max(billed, (end - boot) / 60 - cursor.get("billed_job_minutes", 0))
        start = end - (total - billed) * 60
        while end - start > 1e-6:
            bucket = max(0, int((start - boot + 1e-6) // 3600))
            boundary = min(end, boot + (bucket + 1) * 3600)
            # A failed boot may have consumed time on a different VM, GPU
            # or account. Keep its hourly buckets independent of later boots.
            identity = cursor.get("lease_id") or instance.id
            key = f"shared-overhead:{identity}:{bucket}"
            self._write_shared_segment(session, instance, data, key, start, boundary, (boundary - start) / 60)
            start = boundary
        cursor.update(billed_overhead_minutes=total, last_checkpoint_at=now)

    def _write_shared_segment(self, session, instance, data, key, start, end, minutes, job=None):
        owner = job["owner_id"] if job else "owner"
        kind = "shared_job" if job else "shared_overhead"
        rate = self._shared_rate(data["provider"], actual_spec(data))
        rid = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
        segment = self._find(session, "instance_usage_segments", rid, owner)
        intervals = []
        if segment:
            if job:
                return False
            previous = segment.data
            intervals = copy.deepcopy(previous.get("idle_intervals")) or [[previous["started_at"], previous["ended_at"]]]
            if start > previous["ended_at"] + 1e-6:
                intervals.append([start, end])
            else:
                intervals[-1][1] = end
            start = previous["started_at"]
            minutes += previous["minutes"]
        payload = dict(segment_key=key, segment_kind=kind, billing_kind=kind if job else "shared_keepalive_overhead",
                       instance_id=instance.id, account_id=data["account_id"], provider=data["provider"],
                       job_id=(job or {}).get("id"), execution_id=(job or {}).get("execution_id"),
                       started_at=start, ended_at=end, created_epoch=end if job else start, minutes=minutes,
                       total_duration_minutes=minutes, total_duration_seconds=minutes*60, unit_rate=rate,
                       units=round(minutes*rate, 8), estimated_units=round(minutes*rate, 8), actual_units=None)
        if len(intervals) > 1:
            payload["idle_intervals"] = intervals
        for table in ("instance_usage_segments", "usage"):
            row = segment if table == "instance_usage_segments" else self._find(session, table, rid, owner)
            entry = dict(payload, account_id=None) if table == "usage" and owner != "owner" else payload
            if row:
                self._set(row, entry, session=session)
            else:
                row = self._model(table)(id=rid, owner_id=owner, project_id=(job or {}).get("project_id"),
                                         data=entry, state="closed")
                if table == "instance_usage_segments":
                    row.instance_id, row.account_id = instance.id, data["account_id"]
                session.add(row)
        return True

    def _complete_shared(self, session, instance, job, *, clean, remote=False):
        data = self._data(instance)
        lease = self._find(session, "leases", data["lease_id"], "owner")
        bound = self._find(session, "jobs", job["id"], job["owner_id"])
        if (not lease or lease.data.get("shared_keepalive") is not True or lease.instance_id != instance.id
                or not bound or bound.data.get("lease_id") != lease.id or job.get("lease_id") not in (None, lease.id)
                or bound.data.get("execution_id") != job.get("execution_id")
                or lease.data.get("current_job_id") != job["id"]
                or lease.data.get("owner_job_id") != job["id"] or lease.data.get("active_job_owner_id") != job["owner_id"]
                or instance.current_job_id != job["id"] or data.get("active_job_owner_id") != job["owner_id"]):
            raise InstanceConflict("共享租约绑定冲突")
        now = self.clock()
        self._shared_usage(session, instance, data, now)
        self._shared_usage(session, instance, data, now, job)
        data.update(current_job_id=None, active_job_owner_id=None, last_job_owner_id=job["owner_id"],
                    last_seen_at=now, budget_reserved=0, dirty_state=not clean)
        state = "retained_idle"
        if remote:
            state = "deleted"
            data.update(release_reason="remote_reclaimed", runtime_deleted=True, deletion_confirmed_at=now)
            if "release_evidence" in data.get("boot", {}):
                data["boot"]["release_evidence"] = "keepalive_reclaimed"
        elif not clean:
            state = "quarantined"
            data["release_reason"] = "purge_failed"
        elif instance.state in {"draining", "releasing"} or remaining(data, now) <= 0:
            state = "releasing"
            data["release_reason"] = data.get("drain_reason") or "keepalive_expired"
        self._shared_usage(session, instance, data, now)
        # While draining or quarantined the VM may still be billable. Keep
        # its last reservation even when the timed policy has just expired.
        if state == "retained_idle":
            self._reserve_slice(data)
        elif state == "deleted":
            data["retention_reserved"] = 0
        handle = dict(lease.data["handle"], owner_job_id=instance.id, job_id=instance.id)
        patch = dict(lease.data, owner_job_id=instance.id, current_job_id=None, active_job_owner_id=None,
                     last_seen=now, handle=handle, **self.lease_policy(data))
        if remote:
            patch.update(remote_deleted=True, remote_delete_source="remote_reclaimed")
        self._set(lease, patch, state="idle" if state == "retained_idle" else state, session=session)
        self._set(instance, data, state=state, session=session)
        self._emit(session, "owner", None, instance.id, job["id"], state, "shared job finished")
        return self._dict(instance)

    def _claim_existing(self, session, instance, job, account, key, stable_id, reason, units):
        data = self._data(instance)
        if data.get("current_job_id") not in {None, job.get("id")}:
            raise InstanceConflict("实例已被其他任务占用")
        prior_reserved = float(data.get("budget_reserved") or 0.0) if self._provider(job) != "mock" else 0.0
        total_reserved = prior_reserved + float(units or 0.0)
        data.update(
            current_job_id=job["id"], account_id=self._account_id(account), allocation_key=key,
            selection_reason=reason, budget_reserved=total_reserved, retention_reserved=0.0,
            allocation_requested_at=data.get("allocation_requested_at") or self.clock(), last_seen_at=self.clock(),
            manual_stop_requested=False, runtime_deleted=False, idle_deadline_at=None,
        )
        self._set(instance, data, state="allocating", expected_version=instance.version, session=session)
        self._bind_job_rows(session, job, instance, account, units)
        self._emit(session, job["owner_id"], instance.project_id, instance.id, job["id"], "allocating", "instance allocated")
        return self._dict(instance)

    def _create_instance(self, session, job, account, key, stable_id, units, reason):
        model = self._model("instances")
        now = self._utcnow()
        policy = self._job_policy(job)
        effective_spec = (
            job.get("requested_spec")
            or policy.get("requested_spec")
            or (
                None
                if policy.get("gpu_selection") == "auto"
                else ((job.get("snapshot") or {}).get("manifest") or {}).get("compute_spec")
            )
        )
        payload = {
            "account_id": self._account_id(account), "provider": self._provider(job), "current_job_id": job["id"],
            "allocation_key": key, "compatibility_signature": job.get("compatibility_signature"),
            "runtime_spec_requested": effective_spec,
            "retention_mode": job.get("lifecycle") or policy.get("lifecycle") or "save",
            "selection_reason": reason, "budget_reserved": units, "retention_reserved": 0.0,
            "allocation_requested_at": self.clock(), "generation": 0,
            "manual_stop_requested": False, "runtime_deleted": False, "last_seen_at": self.clock(),
        }
        if job.get("hard_deadline_at") is not None:
            payload["hard_deadline_at"] = float(job["hard_deadline_at"])
            payload["hard_deadline_source"] = "explicit"
        row = model(id=stable_id, owner_id=job["owner_id"], project_id=job.get("project_id"), state="allocating", data=payload, version=0, created_at=now, updated_at=now)
        session.add(row)
        try:
            session.flush()
        except IntegrityError as exc:
            raise InstanceConflict("实例分配发生竞争，请重试") from exc
        self._bind_job_rows(session, job, row, account, units)
        self._emit(session, job["owner_id"], row.project_id, row.id, job["id"], "allocating", "instance allocated")
        return self._dict(row)

    def _bind_job_rows(self, session, job, instance, account, units=None):
        account_id = self._account_id(account) if account is not None else self._value(self._data(instance), "account_id")
        account_data = self._data(account) if account is not None else {}
        account_alias = self._value(account_data, "alias", "label", default=None) if account is not None else None
        drive_account_id = self._value(account_data, "drive_account_id", default=None) or account_id
        try:
            job_row = self._find(session, "jobs", job["id"], job["owner_id"])
        except ValueError:
            job_row = None
        if job_row is not None:
            data = self._data(job_row)
            existing = data.get("instance_id")
            if existing not in {None, instance.id}:
                prior = self._find(session, "instances", existing)
                if prior is not None and prior.state not in {
                    "deleted", "unknown", "releasing", "cleanup_pending", "quarantined",
                }:
                    raise InstanceConflict("job already belongs to another instance")
            data.update(account_id=account_id, instance_id=instance.id, account_alias_snapshot=account_alias)
            if instance.data.get("is_shared"):
                if drive_account_id != account_id and not self._find(session, "accounts", drive_account_id, "owner"):
                    drive_account_id = account_id
                data.update(shared_instance=True, shared_instance_owner_id="owner", billing_kind="shared_job",
                            preferred_instance_id=None, drive_account_id=drive_account_id,
                            shared_warm_slots=instance.data["warmup"].get("cache_slots", 0),
                            max_runtime_minutes=job["max_runtime_minutes"], deadline_epoch=job["deadline_epoch"],
                            unit_rate=job["unit_rate"], budget_units=units, started_epoch=instance.data["job_started_at"],
                            started_at=instance.data["job_started_at"], queue_state=None, queue_message=None)
            elif data.get("shared_instance"):
                data.update(shared_instance=False, shared_instance_owner_id=None, billing_kind="standard",
                            preferred_instance_id=None, drive_account_id=drive_account_id)
            if units is not None:
                data["budget_reserved"] = units
            elif data.get("budget_reserved") is None and job.get("budget_reserved") is not None:
                data["budget_reserved"] = job["budget_reserved"]
            if not data.get("drive_account_id") and drive_account_id:
                data["drive_account_id"] = drive_account_id
            if job.get("lease_id") is not None:
                data["lease_id"] = job["lease_id"]
            self._set(job_row, data, state=job_row.state, session=session)
        execution_id = job.get("execution_id")
        if execution_id:
            try:
                execution = self._find(session, "executions", execution_id, job["owner_id"])
            except ValueError:
                execution = None
            if execution is not None:
                data = self._data(execution)
                data.update(instance_id=instance.id, account_id=self._account_id(account))
                self._set(execution, data, state=execution.state, session=session)

    def allocate(self, job, *, verified_account_ids=None) -> dict:
        if not isinstance(job, Mapping):
            raise AllocationError("job must be an object")
        owner_id = job.get("owner_id")
        project_id = job.get("project_id")
        if not owner_id:
            raise AllocationError("job owner is required")
        key, stable_id = self._attempt_key(job)
        requested_instance = self._requested(job, "instance_id")
        requested_account = self._requested(job, "account_id")
        provider = self._provider(job)
        with self._admission(), self._tx() as session:
            if provider != "mock" and not self._user_policy(session, owner_id)["allow_real_gpu"]:
                raise AllocationError("管理员未向当前用户开放真实 GPU 算力权限")
            shared = [r for r in self._rows(session, "instances", "owner") if r.data.get("is_shared")]
            for r in shared:
                if r.current_job_id == job["id"] and r.data.get("active_job_owner_id") == owner_id:
                    return self._dict(r)
            idle_shared = [self._dict(r) for r in shared if r.state in self._IDLE_STATES and
                           (requested_instance or remaining(r.data, self.clock()) >= max(600, (job.get("estimated_minutes") or 10)*60))]
            candidates = rank_shared_instances(idle_shared, job, self.clock())
            # Admission may have a fresher balance sample than the periodic monitor.
            if job.get("preferred_instance_id"):
                candidates.sort(key=lambda i: i["id"] != job["preferred_instance_id"])
            for inst in candidates:
                try:
                    return self._claim_shared(session, self._find(session, "instances", inst["id"], "owner"), job)
                except (AllocationError, BudgetError):
                    if requested_instance:
                        raise
            if any(r.id == requested_instance for r in shared):
                raise InstanceConflict("指定共享实例不可用")
            accounts = self._legal_accounts(session, owner_id, project_id, provider, requested_account, verified_account_ids)
            model = self._model("instances")
            existing = session.scalar(select(model).where(model.owner_id == owner_id, model.id == stable_id))
            if (
                existing is not None
                and self._data(existing).get("allocation_key") == key
                and any(self._account_id(account) == self._data(existing).get("account_id") for account in accounts)
                and existing.state not in {"deleted", "unknown", "releasing", "cleanup_pending", "quarantined"}
            ):
                return self._dict(existing)
            if existing is not None:
                stable_id = str(uuid.uuid4())
            account_id = self._account_id(accounts[0]) if requested_account else None

            if requested_instance:
                instance = session.scalar(select(model).where(model.id == requested_instance, model.owner_id == owner_id))
                if instance is None:
                    raise AllocationError("指定实例不存在")
                data = self._data(instance)
                if instance.state in {"unknown", "cleanup_pending", "deleted", "releasing", "quarantined"}:
                    raise AllocationError("指定实例当前不可用")
                if requested_account and data.get("account_id") != account_id:
                    raise AllocationError("指定实例与账号冲突")
                account = next((a for a in accounts if self._account_id(a) == data.get("account_id")), None)
                if account is None or not self._compatible(instance, job, self._account_id(account), session):
                    raise InstanceConflict("指定实例不兼容或已被占用")
                units = self._reserve_budget(session, job, account, provider)
                return self._claim_existing(session, instance, job, account, key, stable_id, "requested_instance", units)

            # Reuse is deliberately attempted before advancing the persistent RR cursor,
            # unless the caller explicitly requested opening a fresh instance.
            queue_mode = self._job_policy(job).get("queue_mode")
            idle = (
                []
                if queue_mode == "new_instance"
                else [r for r in self._rows(session, "instances", owner_id) if not r.data.get("is_shared") and r.id != stable_id and r.state not in {"unknown", "cleanup_pending"}]
            )
            candidates, pending = [], False
            for row in idle:
                try:
                    if any(self._compatible(row, job, self._account_id(a), session) for a in accounts):
                        candidates.append(row)
                except RetainedLeasePending:
                    pending = True
            if candidates:
                instance = candidates[0] if requested_account else max(candidates, key=lambda r: r.updated_at or r.created_at)
                account = next(a for a in accounts if self._account_id(a) == self._data(instance).get("account_id"))
                units = self._reserve_budget(session, job, account, provider)
                return self._claim_existing(session, instance, job, account, key, stable_id, "reuse_idle", units)
            if pending:
                raise RetainedLeasePending("retained lease pending")

            user_policy = self._user_policy(session, owner_id)
            max_conc = user_policy.get("max_concurrent_instances")
            if max_conc is not None and provider != "mock":
                live_user_instances = [
                    r for r in self._rows(session, "instances")
                    if (r.owner_id == owner_id or r.data.get("active_job_owner_id") == owner_id) and r.id != stable_id
                    and self._data(r).get("provider", provider) != "mock"
                    and r.state in {"requested", "allocating", "warming", "draining", "ready", "busy", "retained_idle", "releasing", "cleanup_pending", "unknown", "quarantined"}
                ]
                if len(live_user_instances) >= int(max_conc):
                    raise InstanceConflict(f"已达到当前用户的并发实例上限（{int(max_conc)} 台）")

            account = accounts[0] if requested_account else self._choose_account(session, accounts, owner_id, project_id)
            units = self._reserve_budget(session, job, account, provider)
            return self._create_instance(session, job, account, key, stable_id, units, "requested_account" if requested_account else "round_robin")

    # ---- scheduler lifecycle -------------------------------------------------------
    def _instance_for_job(self, session, job, owner_id=None):
        owner_id = owner_id or job.get("owner_id")
        instance_id = job.get("instance_id")
        if instance_id:
            row = self._find(session, "instances", instance_id)
            if row and row.data.get("is_shared"):
                if row.owner_id == "owner" and row.current_job_id == job["id"] and row.data.get("active_job_owner_id") == owner_id:
                    return row
                return None
            return row if row and row.owner_id == owner_id else None
        rows = self._rows(session, "instances", owner_id)
        return next((row for row in rows if self._data(row).get("current_job_id") == job.get("id") or self._data(row).get("allocation_key", "").startswith(f"{job.get('id')}:")), None)

    def _transition(self, job, state, message):
        with self._admission(), self._tx() as session:
            instance = self._instance_for_job(session, job)
            if instance is None:
                raise AllocationError("job has no instance")
            if instance.data.get("is_shared"):
                return self._dict(instance)
            if instance.state == "unknown":
                raise InstanceConflict("unknown instance cannot be advanced")
            data = self._data(instance)
            if data.get("current_job_id") not in {None, job.get("id")}:
                raise InstanceConflict("instance is owned by another job")
            data["current_job_id"] = job.get("id")
            data["last_seen_at"] = self.clock()
            if state == "ready":
                lease = self._find(session, "leases", data["lease_id"], instance.owner_id) if data.get("lease_id") else None
                data["runtime_spec_requested"] = (
                    self._data(lease).get("selected_spec") or job.get("requested_spec")
                    or ((job.get("snapshot") or {}).get("manifest") or {}).get("compute_spec")
                )
            self._set(instance, data, state=state, session=session)
            self._emit(session, instance.owner_id, instance.project_id, instance.id, job.get("id"), state, message)
            return self._dict(instance)

    def mark_ready(self, job):
        return self._transition(job, "ready", "instance ready")

    def job_busy(self, job):
        return self._transition(job, "busy", "job started")

    def complete(self, job, success=True, *, purged=False, remote=False):
        with self._admission(), self._tx() as session:
            instance = self._instance_for_job(session, job)
            if instance is None:
                raise AllocationError("job has no instance")
            if instance.state == "deleted":
                return self._dict(instance)
            data = self._data(instance)
            if data.get("current_job_id") not in {None, job.get("id")}:
                raise InstanceConflict("instance is owned by another job")
            if data.get("is_shared"):
                return self._complete_shared(session, instance, job, clean=purged, remote=remote)
            policy = self._job_policy(job)
            # The instance override is authoritative: a later job payload must
            # not turn an explicitly retained instance back into a release.
            mode = data.get("retention_mode") or job.get("lifecycle") or policy.get("lifecycle") or "save"
            hard = data.get("hard_deadline_at")
            retain = success and mode in {"retain", "smart"} and not data.get("manual_stop_requested") and (hard is None or self.clock() < float(hard))
            data.update(current_job_id=None, last_seen_at=self.clock(), retention_mode=mode)
            state = "retained_idle" if retain else "releasing"
            if retain:
                minutes = (
                    policy.get("retain_idle_minutes")
                    or data.get("retain_idle_minutes")
                    or self._cfg("default_idle_minutes", self._cfg("max_idle_minutes", 15))
                )
                minutes = min(30.0, max(1.0, float(minutes)))
                data["retain_idle_minutes"] = minutes
                data["idle_deadline_at"] = min(self.clock() + float(minutes) * 60, float(hard)) if hard is not None else self.clock() + float(minutes) * 60
            self._set(instance, data, state=state, session=session)
            self._emit(session, instance.owner_id, instance.project_id, instance.id, job.get("id"), state, "job completed" if success else "job failed")
            return self._dict(instance)

    def bind_lease(self, job, lease):
        lease_data = lease if isinstance(lease, Mapping) else {}
        lease_id = lease_data.get("id") or lease_data.get("lease_id")
        instance_id = job.get("instance_id") or lease_data.get("instance_id")
        if not lease_id:
            raise AllocationError("lease id is required")
        with self._admission(), self._tx() as session:
            instance = self._instance_for_job(session, dict(job, instance_id=instance_id))
            if instance and instance.data.get("is_shared"):
                if lease_id != instance.data["lease_id"] or lease.get("active_job_owner_id") != job["owner_id"]:
                    raise InstanceConflict("共享租约不匹配")
                return self._dict(instance)
            if instance is None:
                raise AllocationError("job has no instance")
            data = self._data(instance)
            if instance.state in {"deleted", "unknown", "releasing", "cleanup_pending", "quarantined"}:
                raise InstanceConflict(f"实例正在清理，不能接管租约（实例 {instance.id[:8]}，状态 {instance.state}）")
            if data.get("cleanup_claim_token"):
                raise InstanceConflict(f"实例已被清理流程围栏（实例 {instance.id[:8]}，状态 {instance.state}）")
            if data.get("current_job_id") not in {None, job.get("id")}:
                raise InstanceConflict("instance is owned by another job")
            explicit_hard = lease_data.get("hard_deadline_at") or job.get("hard_deadline_at")
            deadline = explicit_hard or lease_data.get("deadline_epoch")
            current = data.get("hard_deadline_at")
            if deadline is not None:
                deadline = float(deadline)
                if explicit_hard is not None:
                    data["hard_deadline_at"] = min(float(current), deadline) if current is not None else deadline
                    data["hard_deadline_source"] = "explicit"
                elif current is None or data.get("hard_deadline_source") == "lease_deadline":
                    data["hard_deadline_at"] = deadline
                    data["hard_deadline_source"] = "lease_deadline"
                else:
                    data["hard_deadline_at"] = min(float(current), deadline)
            data.update(lease_id=lease_id, current_job_id=job.get("id"), last_seen_at=self.clock())
            self._set(instance, data, state=instance.state, session=session)
            account = self._account_row(session, data.get("account_id"), instance.owner_id)
            # Never overwrite the single job's budget_reserved with the instance's cumulative total.
            self._bind_job_rows(session, {**dict(job), "lease_id": lease_id}, instance, account, units=None)
            try:
                lease_row = self._find(session, "leases", lease_id, instance.owner_id)
            except ValueError:
                lease_row = None
            if lease_row is not None:
                lease_payload = self._data(lease_row)
                lease_payload.update(instance_id=instance.id, account_id=data.get("account_id"))
                self._set(lease_row, lease_payload, state=lease_row.state, session=session)
                if hasattr(lease_row, "instance_id"):
                    lease_row.instance_id = instance.id
                if hasattr(lease_row, "account_id"):
                    lease_row.account_id = data.get("account_id")
            return self._dict(instance)

    def _account_row(self, session, account_id, owner_id):
        rows = self._pool_account_rows(session, owner_id)
        return next((r for r in rows if self._account_id(r) == account_id or r.id == account_id), None)

    # ---- retention, stop and deletion ---------------------------------------------
    def _operation(self, session, owner_id, instance_id, kind, key, body):
        model = self._model("operations")
        op_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"colab-gpu-operation:{owner_id}:{instance_id}:{kind}:{key}"))
        body_hash = digest(body)
        row = session.scalar(select(model).where(model.id == op_id))
        if row is not None:
            data = self._data(row)
            if data.get("body_hash") != body_hash:
                raise InstanceConflict("idempotency key was used with a different body")
            return row, data.get("result"), True
        now = self._utcnow()
        row = model(id=op_id, owner_id=owner_id, project_id=None, state="started", version=0, data={"kind": kind, "idempotency_key": key, "body_hash": body_hash}, created_at=now, updated_at=now)
        session.add(row)
        session.flush()
        return row, None, False

    def _finish_operation(self, row, result, session):
        data = self._data(row)
        data.update(result=copy.deepcopy(result), state="completed")
        self._set(row, data, state="completed", session=session)

    def retention(self, owner, id, mode, idle_minutes, key, expected_version=None):
        if mode not in {"save", "smart", "retain"}:
            raise AllocationError("invalid retention mode")
        if not isinstance(key, str) or not key:
            raise AllocationError("idempotency key is required")
        try:
            minutes = float(idle_minutes)
        except (TypeError, ValueError) as exc:
            raise AllocationError("idle_minutes is invalid") from exc
        if minutes < 0 or minutes > float(self._cfg("max_idle_minutes", 30)):
            raise AllocationError("idle retention exceeds configured limit")
        body = {"mode": mode, "idle_minutes": minutes, "expected_version": expected_version}
        with self._admission(), self._tx() as session:
            operation, prior, done = self._operation(session, owner, id, "retention", key, body)
            if done:
                return prior
            instance = self._find(session, "instances", id, owner)
            if instance is None:
                raise KeyError(id)
            if instance.data.get("is_shared"):
                raise InstanceConflict("USE_SHARED_KEEPALIVE_API")
            if expected_version is not None and int(instance.version) != int(expected_version):
                raise InstanceConflict("instance version conflict")
            if instance.state in {"releasing", "deleted", "unknown", "cleanup_pending", "quarantined"}:
                raise InstanceConflict("instance can no longer be retained")
            data = self._data(instance)
            provider = data.get("provider", "mock")
            hard = data.get("hard_deadline_at")
            if mode in {"retain", "smart"}:
                retention_units = self._retention_units(provider, minutes)
                if provider != "mock":
                    account = self._account_row(session, data.get("account_id"), owner)
                    if account is None or not self._account_legal(account, owner, instance.project_id, provider, allow_pool=True):
                        raise BudgetError("GPU account is not configured")
                    previous = float(data.get("retention_reserved") or 0.0)
                    self._check_budget(session, account, max(0.0, retention_units - previous), job_owner_id=owner)
                data["retention_reserved"] = retention_units
                data["retain_idle_minutes"] = minutes
                deadline = self.clock() + minutes * 60
                data["idle_deadline_at"] = min(deadline, float(hard)) if hard is not None else deadline
                data["retained_until"] = data["idle_deadline_at"]
                data["retention_mode"] = mode
                data["retention_overridden"] = True
                # Retention is an explicit lifecycle transition.  The
                # scheduler may still finish the current job afterwards, but
                # the durable instance policy is already retained_idle.
                state = "retained_idle"
            else:
                has_jobs_table = False
                try:
                    has_jobs_table = sa_inspect(session.connection()).has_table(self._model("jobs").__tablename__)
                except (ValueError, Exception):
                    has_jobs_table = False
                current_job_id = data.get("current_job_id") or instance.current_job_id
                if current_job_id and has_jobs_table:
                    current_job = self._find(session, "jobs", current_job_id, owner)
                    if current_job is not None and current_job.state in {"completed", "failed", "cancelled"}:
                        data["current_job_id"] = None
                data.update(
                    retention_mode="save",
                    retention_overridden=False,
                    idle_deadline_at=None,
                    retained_until=None,
                    retention_reserved=0.0,
                )
                if data.get("current_job_id") is None:
                    state = "releasing"
                else:
                    state = "busy" if instance.state == "retained_idle" else instance.state
            self._set(instance, data, state=state, session=session)
            try:
                has_jobs_sync = sa_inspect(session.connection()).has_table(self._model("jobs").__tablename__)
            except (ValueError, Exception):
                has_jobs_sync = False
            if has_jobs_sync:
                for job_row in self._rows(session, "jobs", owner):
                    j_data = self._data(job_row)
                    if j_data.get("instance_id") != id and getattr(job_row, "instance_id", None) != id:
                        continue
                    if mode in {"retain", "smart"}:
                        j_data.update(
                            retention_mode=mode,
                            retained_until=data.get("idle_deadline_at"),
                            idle_deadline_at=data.get("idle_deadline_at"),
                            instance_state=state,
                        )
                    else:
                        j_data.update(
                            retention_mode="save",
                            retained_until=None,
                            idle_deadline_at=None,
                            instance_state=state,
                        )
                    self._set(job_row, j_data, state=job_row.state, session=session)
            try:
                has_leases_sync = sa_inspect(session.connection()).has_table(self._model("leases").__tablename__)
            except (ValueError, Exception):
                has_leases_sync = False
            if has_leases_sync:
                target_lease_id = data.get("lease_id") or getattr(instance, "lease_id", None)
                for lease_row in self._rows(session, "leases", owner):
                    if lease_row.state == "deleted":
                        continue
                    l_data = self._data(lease_row)
                    if (
                        lease_row.id != target_lease_id
                        and l_data.get("instance_id") != id
                        and getattr(lease_row, "instance_id", None) != id
                    ):
                        continue
                    if mode in {"retain", "smart"}:
                        l_data.update(
                            idle_deadline_at=data.get("idle_deadline_at"),
                            retention_mode=mode,
                        )
                    else:
                        l_data.update(
                            idle_deadline_at=None,
                            retention_mode="save",
                        )
                    self._set(lease_row, l_data, state=lease_row.state, session=session)
            result = self.public(self._dict(instance))
            self._finish_operation(operation, result, session)
            self._emit(session, owner, instance.project_id, id, data.get("current_job_id"), state, "retention updated")
            return result

    def stop(self, owner, id, key, *, stop_mode="graceful", force_interrupt_active_job=False):
        if not isinstance(key, str) or not key:
            raise AllocationError("idempotency key is required")
        body = dict(action="stop", stop_mode=stop_mode, force_interrupt_active_job=force_interrupt_active_job)
        with self._admission(), self._tx() as session:
            operation, prior, done = self._operation(session, owner, id, "stop", key, body)
            if done:
                return prior
            instance = self._find(session, "instances", id, owner)
            if instance is None:
                raise KeyError(id)
            if instance.state == "deleted":
                result = self._dict(instance)
            else:
                # Unknown instances can request release too. The watchdog must
                # reconcile the owned lease and confirm remote deletion.
                data = self._data(instance)
                current_job_id = data.get("current_job_id") or instance.current_job_id
                job_owner = owner
                if data.get("is_shared"):
                    if owner != "owner":
                        raise KeyError(id)
                    job_owner = data.get("active_job_owner_id") or owner
                    data.update(drain_requested_at=self.clock(), drain_reason="manual_stop", release_reason="manual_stop")
                    data.get("boot", {}).pop("next_retry_at", None)
                    if current_job_id and stop_mode == "graceful":
                        self._set(instance, data, state="draining", session=session)
                        result = self._dict(instance)
                        self._emit(session, owner, None, id, current_job_id, "draining", "manual stop requested")
                        self._finish_operation(operation, result, session)
                        return result
                    if current_job_id and not force_interrupt_active_job:
                        raise InstanceConflict("SHARED_INSTANCE_BUSY_CONFIRM_REQUIRED")
                current_job = self._find(session, "jobs", current_job_id, job_owner) if current_job_id else None
                if current_job is not None:
                    if current_job.state in {"completed", "failed", "cancelled"}:
                        # Shared job and lease associations must be detached
                        # together, after verifying the terminal execution.
                        if not data.get("is_shared"):
                            data["current_job_id"] = None
                    else:
                        job_data = self._data(current_job)
                        bound_instance = job_data.get("instance_id") or current_job.instance_id
                        if bound_instance not in {None, id}:
                            raise InstanceConflict("实例与当前任务绑定不一致，请先核查关联记录")
                        job_data.update(cancel_requested=True, requested_outcome="cancelled")
                        if data.get("is_shared"):
                            job_data.update(error_code="SHARED_INSTANCE_STOPPED_BY_ADMIN", cleanup_final_state="cancelled")
                        self._set(current_job, job_data, state=current_job.state, session=session)
                data.update(
                    manual_stop_requested=True, retention_mode="save", idle_deadline_at=None,
                    retention_reserved=data.get("retention_reserved", 0) if data.get("is_shared") else 0.0,
                    last_seen_at=self.clock(),
                )
                self._set(instance, data, state="releasing", session=session)
                result = self._dict(instance)
                self._emit(session, owner, instance.project_id, id, data.get("current_job_id"), "releasing", "manual stop requested")
            self._finish_operation(operation, self.public(result), session)
            return result

    def mark_deleted(self, owner, id, expected_version=None, confirmed=False, remote_deleted=False):
        with self._admission(), self._tx() as session:
            instance = self._find(session, "instances", id, owner)
            if instance is None:
                raise KeyError(id)
            if instance.state == "deleted":
                return self._dict(instance)
            if expected_version is not None and instance.version != expected_version:
                raise InstanceConflict("instance version conflict")
            if confirmed is not True and remote_deleted is not True:
                raise InstanceConflict("remote deletion must be confirmed before marking deleted")
            data = self._data(instance)
            confirmed_at = self.clock()
            data.update(
                current_job_id=None, runtime_deleted=True, remote_deleted=True,
                retention_reserved=0.0, deleted_at=confirmed_at, deletion_confirmed_at=confirmed_at,
                last_seen_at=confirmed_at,
            )
            self._set(instance, data, state="deleted", session=session)
            self._emit(session, owner, instance.project_id, id, None, "deleted", "remote deletion confirmed")
            return self._dict(instance)

    # ---- accounting, events and safe reads ----------------------------------------
    def record_usage(self, owner, payload, *, instance_owner_id=None):
        if not isinstance(payload, Mapping):
            raise ValueError("usage payload must be an object")
        instance_id = payload.get("instance_id")
        if not instance_id:
            raise ValueError("instance_id is required")
        segment_key = payload.get("segment_key") or payload.get("idempotency_key")
        if not segment_key:
            segment_key = digest({k: payload.get(k) for k in ("job_id", "started_at", "ended_at", "kind")})
        segment_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"colab-gpu-usage:{owner}:{instance_id}:{segment_key}"))
        with self._tx() as session:
            instance = self._find(session, "instances", instance_id, instance_owner_id or owner)
            if instance and instance.data.get("is_shared"):
                data = self._data(instance)
                job = None
                if payload.get("job_id"):
                    job = self._find(session, "jobs", payload["job_id"], owner)
                    if not job or instance.current_job_id != job.id or data.get("active_job_owner_id") != owner:
                        raise KeyError(instance_id)
                elif owner != "owner":
                    raise KeyError(instance_id)
                if instance.state == "deleted":
                    return data["billing_cursor"]
                self._shared_usage(session, instance, data, self.clock(), self._dict(job) if job else None)
                if instance.state not in {"draining", "quarantined", "releasing"}:
                    self._reserve_slice(data)
                self._set(instance, data, session=session)
                return data["billing_cursor"]
            if instance is None:
                raise KeyError(instance_id)
            model = self._model("instance_usage_segments")
            existing = session.scalar(select(model).where(model.id == segment_id))
            if existing is not None:
                return self._public_usage(self._dict(existing))
            instance_data = self._data(instance)
            data = {k: copy.deepcopy(v) for k, v in dict(payload).items() if k not in self._SENSITIVE}
            data.update(instance_id=instance_id, account_id=instance_data.get("account_id"), segment_key=str(segment_key))
            requested_at = next(
                (payload.get(name) for name in ("allocation_requested_at", "request_started_at", "requested_at") if payload.get(name) is not None),
                instance_data.get("allocation_requested_at"),
            )
            confirmed_at = next(
                (payload.get(name) for name in ("deletion_confirmed_at", "confirmed_deleted_at", "remote_deleted_at") if payload.get(name) is not None),
                instance_data.get("deletion_confirmed_at") or instance_data.get("deleted_at"),
            )

            def timestamp(value):
                if value is None:
                    return None
                if isinstance(value, datetime):
                    return value.timestamp()
                try:
                    return float(value)
                except (TypeError, ValueError):
                    try:
                        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
                    except (TypeError, ValueError):
                        return None

            requested_epoch = timestamp(requested_at)
            confirmed_epoch = timestamp(confirmed_at)
            if requested_epoch is not None:
                data["allocation_requested_at"] = requested_at
            if confirmed_epoch is not None:
                data["deletion_confirmed_at"] = confirmed_at
            if requested_epoch is not None and confirmed_epoch is not None:
                total_seconds = max(0.0, confirmed_epoch - requested_epoch)
                data["total_duration_seconds"] = total_seconds
                data["total_duration_minutes"] = total_seconds / 60.0
            # None means not supplied by the platform; it is intentionally not
            # coerced to zero, which would present an actual bill as known.
            data.setdefault("actual_units", None)
            now = self._utcnow()
            row = model(id=segment_id, owner_id=owner, project_id=instance.project_id, state="closed" if data.get("ended_at") is not None else "open", data=data, version=0, created_at=now, updated_at=now)
            session.add(row)
            session.flush()
            return self._public_usage(self._dict(row))

    record_usage_segment = record_usage
    record_usage_once = record_usage

    def _emit(self, session, owner, project_id, instance_id, job_id, state, message):
        try:
            model = self._model("events")
        except ValueError:
            return
        data = {"instance_id": instance_id, "job_id": job_id, "state": state, "message": str(message)[:500]}
        now = self._utcnow()
        session.add(model(id=str(uuid.uuid4()), owner_id=owner, project_id=project_id, state=state, version=0, data=data, created_at=now, updated_at=now))

    @classmethod
    def _redact(cls, value):
        if isinstance(value, Mapping):
            return {k: cls._redact(v) for k, v in value.items() if str(k).lower() not in cls._SENSITIVE}
        if isinstance(value, list):
            return [cls._redact(v) for v in value]
        return value

    def _public_usage(self, row):
        allowed = {
            "id", "owner_id", "project_id", "instance_id", "account_id", "job_id", "segment_key",
            "started_at", "ended_at", "allocation_requested_at", "deletion_confirmed_at",
            "total_duration_seconds", "total_duration_minutes", "estimated_units", "actual_units",
            "state", "version", "created_at", "updated_at",
        }
        return {k: self._redact(v) for k, v in row.items() if k in allowed}

    def public(self, instance):
        source = dict(instance) if isinstance(instance, Mapping) else self._dict(instance)
        if source.get("is_shared"):
            # Legacy rows can contain arbitrary provider ErrorInfo.reason values.
            for key in ("release_reason", "error_code", "drain_reason"):
                if source.get(key) and (not isinstance(source[key], str) or source[key] not in SHARED_REASONS):
                    source[key] = "boot_failed"
        return {k: self._redact(copy.deepcopy(source[k])) for k in self._PUBLIC if k in source}

    def get(self, owner, id):
        with self._tx() as session:
            row = self._find(session, "instances", id, owner)
            return None if row is None else self.public(self._dict(row))

    def list(self, owner, state=None):
        with self._tx() as session:
            rows = self._rows(session, "instances", owner)
            return [self.public(self._dict(row)) for row in rows if state is None or row.state == state]

    def events(self, owner, id):
        with self._tx() as session:
            rows = self._rows(session, "events", owner)
            events = [self._redact(self._dict(row)) for row in rows if self._data(row).get("instance_id") == id]
            instance = self._find(session, "instances", id, owner)
            if instance and instance.data.get("is_shared"):
                # Older schedulers copied the provider's reason into the deletion event.
                for event in events:
                    if event["state"] == "deleted" and event.get("message") not in SHARED_REASONS:
                        event["message"] = "deleted"
            return events

    def usage(self, owner, id=None):
        with self._tx() as session:
            rows = self._rows(session, "instance_usage_segments", owner)
            return [self._public_usage(self._dict(row)) for row in rows if id is None or self._data(row).get("instance_id") == id]

    # Friendly aliases used by API adapters.
    instance = get
    instances = list
    usage_segments = usage
