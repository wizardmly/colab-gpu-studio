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


class InstanceServiceError(RuntimeError):
    """Base class for safe, domain-level allocation errors."""


class AllocationError(InstanceServiceError):
    """The requested account/instance cannot legally be allocated."""


class InstanceConflict(InstanceServiceError):
    """The resource changed state or is owned by another active operation."""


class BudgetError(InstanceServiceError):
    """Allocation or retention has no safe, configured budget."""


class InstanceService:
    """Persistent instance state machine used by both API and Scheduler.

    ``repo`` is the GPU ``Repository``.  The implementation only relies on
    its public store/session shape plus the model registry, which lets a
    migration register the v0.2 tables without changing this domain service.
    """

    _INSTANCE_STATES = {"requested", "allocating", "ready", "busy", "retained_idle", "releasing", "deleted", "unknown", "cleanup_pending", "quarantined"}
    _IDLE_STATES = {"ready", "retained_idle"}
    _SENSITIVE = {"token", "access_token", "refresh_token", "connectioninfo", "connection_info", "handle", "secret", "password", "authorization", "signed_url"}
    _PUBLIC = {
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

        cfg_daily = self._cfg("daily_units")
        cfg_monthly = self._cfg("monthly_units")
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
                "daily_units": cfg_daily,
                "monthly_units": cfg_monthly,
                "max_job_units": cfg_max_job,
                "max_runtime_minutes": cfg_max_rt,
                "max_concurrent_instances": None,
            }
        is_super = row.get("id") == SUPER_ADMIN_ID
        policy = normalize_compute_policy(row.get("compute_policy"), is_super_admin=is_super)
        daily = cfg_daily if policy["daily_units"] is None else (
            float(policy["daily_units"]) if cfg_daily is None else min(float(policy["daily_units"]), float(cfg_daily))
        )
        monthly = cfg_monthly if policy["monthly_units"] is None else (
            float(policy["monthly_units"]) if cfg_monthly is None else min(float(policy["monthly_units"]), float(cfg_monthly))
        )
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
            "daily_units": daily,
            "monthly_units": monthly,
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
            raise BudgetError("GPU budget exceeded")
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
            raise BudgetError("GPU account budget is not configured")
        try:
            daily = float(daily)
            monthly = None if monthly is None else float(monthly)
        except (TypeError, ValueError) as exc:
            raise BudgetError("GPU account budget is invalid") from exc
        if not math.isfinite(daily) or daily < 0 or (monthly is not None and (not math.isfinite(monthly) or monthly < 0)):
            raise BudgetError("GPU account budget is invalid")
        return daily, monthly

    def _budget_totals(self, session, owner_id, account_id=None, *, legacy_account_owner=None):
        """Return billed usage plus every still-live instance reservation."""
        now = float(self.clock())
        daily = monthly = 0.0
        for row in self._rows(session, "instance_usage_segments", owner_id):
            data = self._data(row)
            if account_id is not None and data.get("account_id") != account_id and not (
                data.get("account_id") is None and row.owner_id == legacy_account_owner
            ):
                continue
            value = data.get("actual_units") if data.get("actual_units") is not None else data.get("estimated_units")
            if value is None:
                continue
            value = float(value)
            stamp = data.get("created_epoch", data.get("epoch", data.get("started_at")))
            stamp = float(stamp) if stamp is not None else None
            if stamp is None or stamp >= now - 31 * 86400:
                monthly += value
            if stamp is None or stamp >= now - 86400:
                daily += value

        for row in self._rows(session, "instances", owner_id):
            data = self._data(row)
            if account_id is not None and data.get("account_id") != account_id:
                continue
            # retained_idle and releasing are billable until remote deletion is
            # confirmed.  Unknown/cleanup states are also fail-closed here.
            if row.state == "deleted":
                continue
            reserved = float(data.get("budget_reserved") or 0) + float(data.get("retention_reserved") or 0)
            daily += reserved
            monthly += reserved
        return daily, monthly

    def _check_budget(self, session, account, additional_units, *, job_owner_id=None):
        account_daily, account_monthly = self._account_budget_limits(account)
        global_daily = self._cfg("daily_units")
        global_monthly = self._cfg("monthly_units")
        if global_daily is None:
            raise BudgetError("GPU global budget is not configured")

        account_id = self._account_id(account)
        # Account-level spend sums across every user sharing this Google account.
        account_daily_used, account_monthly_used = self._budget_totals(
            session, None, account_id, legacy_account_owner=account.owner_id
        )
        if account_daily_used + additional_units > account_daily or (account_monthly is not None and account_monthly_used + additional_units > account_monthly):
            raise BudgetError("GPU account budget exceeded")

        # User-level quota applies independently to each registered user.
        if job_owner_id:
            user_policy = self._user_policy(session, job_owner_id)
            if user_policy.get("is_registered"):
                user_daily_used, user_monthly_used = self._budget_totals(session, job_owner_id)
                user_daily_cap = user_policy.get("daily_units")
                user_monthly_cap = user_policy.get("monthly_units")
                if user_daily_cap is not None and user_daily_used + additional_units > float(user_daily_cap):
                    raise BudgetError("用户每日算力配额已满")
                if user_monthly_cap is not None and user_monthly_used + additional_units > float(user_monthly_cap):
                    raise BudgetError("用户每月算力配额已满")

        global_daily_used, global_monthly_used = self._budget_totals(session, None)
        if global_daily_used + additional_units > global_daily or (global_monthly is not None and global_monthly_used + additional_units > global_monthly):
            raise BudgetError("GPU global budget exceeded")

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
            if r.state in {"requested", "allocating", "ready", "busy", "retained_idle", "releasing", "cleanup_pending", "unknown", "quarantined"}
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
        if data.get("lease_id"):
            lease = self._find(session, "leases", data["lease_id"], instance.owner_id)
            if lease is None or lease.state != "idle":
                return False
            lease_data = self._data(lease)
            for field in ("idle_deadline_at", "deadline_epoch"):
                if lease_data.get(field) is not None and now >= float(lease_data[field]):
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
        return not signature or data.get("compatibility_signature") == signature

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
                prior = self._find(session, "instances", existing, job["owner_id"])
                if prior is not None and prior.state not in {
                    "deleted", "unknown", "releasing", "cleanup_pending", "quarantined",
                }:
                    raise InstanceConflict("job already belongs to another instance")
            data.update(account_id=account_id, instance_id=instance.id, account_alias_snapshot=account_alias)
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
                else [r for r in self._rows(session, "instances", owner_id) if r.id != stable_id and r.state not in {"unknown", "cleanup_pending"}]
            )
            if requested_account:
                account = accounts[0]
                candidates = [r for r in idle if self._compatible(r, job, self._account_id(account), session)]
            else:
                candidates = [r for r in idle if any(self._compatible(r, job, self._account_id(a), session) for a in accounts)]
                account = None
                if candidates:
                    selected = sorted(candidates, key=lambda r: r.updated_at or r.created_at, reverse=True)[0]
                    account = next(a for a in accounts if self._account_id(a) == self._data(selected).get("account_id"))
                    candidates = [selected]
            if candidates:
                instance = candidates[0]
                units = self._reserve_budget(session, job, account, provider)
                return self._claim_existing(session, instance, job, account, key, stable_id, "reuse_idle", units)

            user_policy = self._user_policy(session, owner_id)
            max_conc = user_policy.get("max_concurrent_instances")
            if max_conc is not None and provider != "mock":
                live_user_instances = [
                    r for r in self._rows(session, "instances", owner_id)
                    if r.id != stable_id
                    and self._data(r).get("provider", provider) != "mock"
                    and r.state in {"requested", "allocating", "ready", "busy", "retained_idle", "releasing", "cleanup_pending", "unknown", "quarantined"}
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
            return self._find(session, "instances", instance_id, owner_id)
        rows = self._rows(session, "instances", owner_id)
        return next((row for row in rows if self._data(row).get("current_job_id") == job.get("id") or self._data(row).get("allocation_key", "").startswith(f"{job.get('id')}:")), None)

    def _transition(self, job, state, message):
        with self._admission(), self._tx() as session:
            instance = self._instance_for_job(session, job)
            if instance is None:
                raise AllocationError("job has no instance")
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

    def complete(self, job, success=True):
        with self._admission(), self._tx() as session:
            instance = self._instance_for_job(session, job)
            if instance is None:
                raise AllocationError("job has no instance")
            if instance.state == "deleted":
                return self._dict(instance)
            data = self._data(instance)
            if data.get("current_job_id") not in {None, job.get("id")}:
                raise InstanceConflict("instance is owned by another job")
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
            instance = self._find(session, "instances", instance_id, job.get("owner_id")) if instance_id else self._instance_for_job(session, job)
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

    def stop(self, owner, id, key):
        if not isinstance(key, str) or not key:
            raise AllocationError("idempotency key is required")
        body = {"action": "stop"}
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
                current_job = self._find(session, "jobs", current_job_id, owner) if current_job_id else None
                if current_job is not None:
                    if current_job.state in {"completed", "failed", "cancelled"}:
                        data["current_job_id"] = None
                    else:
                        job_data = self._data(current_job)
                        bound_instance = job_data.get("instance_id") or current_job.instance_id
                        if bound_instance not in {None, id}:
                            raise InstanceConflict("实例与当前任务绑定不一致，请先核查关联记录")
                        job_data.update(cancel_requested=True, requested_outcome="cancelled")
                        self._set(current_job, job_data, state=current_job.state, session=session)
                data.update(
                    manual_stop_requested=True, retention_mode="save", idle_deadline_at=None,
                    retention_reserved=0.0, last_seen_at=self.clock(),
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
    def record_usage(self, owner, payload):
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
            instance = self._find(session, "instances", instance_id, owner)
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
            return [self._redact(self._dict(row)) for row in rows if self._data(row).get("instance_id") == id]

    def usage(self, owner, id=None):
        with self._tx() as session:
            rows = self._rows(session, "instance_usage_segments", owner)
            return [self._public_usage(self._dict(row)) for row in rows if id is None or self._data(row).get("instance_id") == id]

    # Friendly aliases used by API adapters.
    instance = get
    instances = list
    usage_segments = usage
