"""Provision and supervise administrator leases independently of job lifecycles."""

import logging
import time
import uuid
from contextlib import contextmanager, nullcontext

from sqlalchemy import select

from . import TERMINAL_STATES, managed
from .colab import ColabAllocationError, GoogleColabProvider
from .google import GoogleConfigurationError, GoogleOAuthError, GoogleService
from .instances import (
    ALLOCATION_REASONS,
    BOOT_TIMEOUT_SECONDS,
    TRANSIENT_CAPACITY,
    AllocationError,
    BudgetError,
    InstanceConflict,
    InstanceServiceError,
)
from .mcp import MCPRateLimited, MCPTransient, MCPTruncated
from .rates import minute_rate, rolling_usage_units
from .sharing import (
    actual_spec,
    ccu_depleted,
    colab_connected,
    compatible_job,
    evaluate_shared_access,
    healthy_account,
    remaining,
    shared_candidates,
    spec_key,
    warm_catalog,
    warm_compatible,
)

IDLE = {"retained_idle", "ready"}
BOOT = {"requested", "allocating", "warming"}
RELEASE = {"quarantined", "releasing"}
WAITING = {"queued", "validating", "waiting_for_capacity"}
WARM_POLL_SECONDS = 10
MAX_TRANSIENT_FAILURES = 5
SHARED_IO_SECONDS = 180


class _SharedCommitPending(InstanceConflict):
    """The local writer did not get admission before losing its I/O claim."""


class SharedScheduler:
    @contextmanager
    def _shared_admission(self, inst, token):
        if not token:
            with self.instance_service._admission():
                yield
            return
        # A short admission timeout after remote I/O must not lose the
        # result. Retry only lock acquisition, within the original I/O TTL.
        until = time.monotonic() + SHARED_IO_SECONDS
        timeout = float(self.instance_service._cfg("admission_timeout_seconds", 1.0))
        for _ in range(2):
            with self.db_store.admission_lock(timeout=timeout) as acquired:
                if acquired:
                    yield
                    return
            current = self._get("instances", inst["id"], "owner")
            if not current or current.get("io_token") != token:
                raise _SharedCommitPending("shared I/O claim changed")
            timeout = min(until - time.monotonic(), (current.get("io_until") or 0) - self.clock())
            if timeout <= 0:
                break
        raise _SharedCommitPending("shared I/O claim expired")

    @contextmanager
    def _shared_tx(self, inst, *, token=None, finish=True):
        # A stop or policy update may win during provider I/O. Re-read and
        # merge into that row only if we still own this particular operation.
        service = self.instance_service
        service.clock = self.clock
        # New operations coordinate with the scheduler scan. Once claimed,
        # only the admission lock, the operation token and row CAS govern the
        # commit. A concurrent queue scan cannot invalidate a remote result.
        with (self.db_store.dispatch_lock() if not token else nullcontext(True)) as acquired:
            if not acquired:
                raise InstanceConflict("dispatch busy")
            with self._shared_admission(inst, token), service._tx() as session:
                row = service._find(session, "instances", inst["id"], "owner")
                if (
                    not row
                    or not row.data.get("is_shared")
                    or (token and row.data.get("io_token") != token)
                    or (not token and row.version != inst.get("version", 0))
                ):
                    raise InstanceConflict("stale shared operation")
                data = service._data(row)
                lease = (
                    service._find(session, "leases", data["lease_id"], "owner")
                    if data.get("lease_id")
                    else None
                )
                if data.get("lease_id") and (
                    not lease or lease.instance_id != row.id or lease.data.get("shared_keepalive") is not True
                ):
                    raise InstanceConflict("invalid shared lease")
                if token and finish:
                    data.update(io_token=None, io_until=None)
                data["state"] = row.state
                yield session, row, data, lease
                state = data.pop("state")
                if row.state != state:
                    service._emit(
                        session, "owner", None, row.id, None, state, data.get("release_reason") or state
                    )
                service._set(row, data, state=state, session=session)

    def _claim_shared_io(self, inst):
        now = self.clock()
        if inst.get("io_token") and (inst.get("io_until") or 0) > now:
            raise InstanceConflict("shared operation pending")
        token = uuid.uuid4().hex
        service = self.instance_service
        with self._shared_tx(inst) as (session, row, data, lease):
            data.update(io_token=token, io_until=now + SHARED_IO_SECONDS)
            snapshot = service._dict(lease) if lease else None
            if data["state"] in RELEASE and snapshot and not self._same_intent(data, lease, snapshot):
                raise InstanceConflict("shared lease still bound")
            if data["state"] == "allocating" and snapshot and not snapshot.get("handle"):
                if not snapshot.get("create_attempts"):
                    self._check_unclaimed(session, row, lease)
                    # The reservation can predate an MCP cooldown or a budget edit.
                    # Re-evaluate it inside the admission lock, before counting a try.
                    reason = self._dispatch_rejection(session, data)
                    if reason:
                        service._set(
                            lease,
                            dict(lease.data, remote_deleted=True, remote_delete_source="not_submitted"),
                            state="deleted",
                            session=session,
                        )
                        data.update(lease_id=None, io_token=None, io_until=None, billing_cursor={})
                        self._end_or_retry(data, reason)
                        return None, None
                    # Reserve the right to submit, not evidence of a submission.
                    # A crash before constructing the provider must leave the
                    # same proof as cancellation during OAuth/XSRF preparation.
                    intent = dict(lease.data, create_attempts=1)
                    if data["provider"] == "colab":
                        intent.update(submit_pending=False, unsubmitted_request_id=snapshot["request_id"])
                    service._set(lease, intent, session=session)
                    progress = data.setdefault("boot", {})
                    progress["attempts"] = progress.get("attempts", 0) + 1
                    if snapshot.get("boot_retry"):
                        progress["retries_used"] += 1
                    # A cooldown can leave an unsubmitted intent waiting for
                    # minutes. Keep its reservation but don't bill that wait.
                    data["billing_cursor"] = dict(
                        boot_started_at=now,
                        billed_job_minutes=0,
                        billed_overhead_minutes=0,
                        lease_id=lease.id,
                    )
        return token, snapshot

    def _dispatch_rejection(self, session, data):
        from . import ccu

        if self.clock() >= data["keepalive_policy"]["boot_hard_deadline_at"]:
            return "boot_timeout"
        if data["provider"] == "mock":
            return None
        if not self.config.real_enabled or not self.config.unit_rate or self.config.unit_rate <= 0:
            return "real_disabled"
        service = self.instance_service
        aid = data["account_id"]
        try:
            accounts = service._shared_accounts(session, data["provider"], aid)
        except AllocationError:
            return "account_revoked"
        if not accounts or service._account_id(accounts[0]) != aid:
            return "account_revoked"
        account = accounts[0]
        with GoogleService(self.store, "owner", account_id=aid) as google:
            model = service._model("credentials")
            rows = session.scalars(select(model).where(model.owner_id == "owner").order_by(model.created_at.desc()))
            credential = google.credential_from_rows(
                (service._dict(row) for row in rows), "colab", aid
            )
            if (not credential or not credential.get("encrypted_refresh_token")
                    or not google._scope_sufficient("colab", credential.get("scope"))):
                return "account_revoked"
        if ccu_depleted(actual_spec(data), ccu.read_state().get("snapshots", {}).get(aid),
                        self.config.shared_min_ccu_balance):
            return "ccu_depleted"
        reserved = data["retention_reserved"]
        try:
            # Both totals already include this instance's entire reservation.
            service._check_budget(session, account, reserved, reserved_slice=reserved, global_slice=reserved)
        except BudgetError:
            return "budget_exhausted"
        if self.clock() >= data["keepalive_policy"]["boot_hard_deadline_at"]:
            return "boot_timeout"
        return None

    @staticmethod
    def _same_intent(data, current, lease):
        return (
            current and current.id == lease["id"] and current.account_id == data["account_id"]
            and not current.data.get("current_job_id") and not data.get("current_job_id")
            and all(current.data.get(k) == lease.get(k) for k in (
                "account_id", "instance_id", "owner_job_id", "request_id", "runtime_id", "selected_spec",
            ))
        )

    def _before_shared_submit(self, inst, lease, token):
        # Called after OAuth/XSRF I/O and immediately before a billable POST.
        # Reconciliation may take over an expired token while the POST is in flight.
        with self._shared_tx(inst, token=token, finish=False) as (session, row, data, current):
            if (
                data["state"] != "allocating"
                or self.clock() >= data["io_until"]
                or not self._same_intent(data, current, lease)
                or not self._never_submitted(self.instance_service._dict(current))
            ):
                raise InstanceConflict("shared submission no longer owned")
            self._check_history(session, row, current)
            reason = self._dispatch_rejection(session, data)
            if self.clock() >= data["io_until"]:
                raise InstanceConflict("shared admission expired")
            if reason:
                data.update(state="releasing", release_reason=reason, error_code=reason)
            else:
                self.instance_service._set(
                    current, dict(current.data, submit_pending=True, unsubmitted_request_id=None), session=session
                )
        if reason:
            raise InstanceConflict("shared admission revoked")

    def _before_shared_delete(self, inst, lease, token):
        with self._shared_tx(inst, token=token, finish=False) as (session, _, data, current):
            if (data["state"] not in RELEASE | {"allocating"} or self.clock() >= data["io_until"]
                    or not self._same_intent(data, current, lease) or current.state == "deleted"):
                raise InstanceConflict("shared cleanup no longer owned")
            endpoint = current.data.get("tunnel_endpoint")
            if endpoint and self.store.tunnel_conflict(session, current.id, current.account_id, endpoint):
                raise InstanceConflict("shared endpoint changed")

    def _provider_delete(self, provider, handle, inst, lease, token):
        if isinstance(provider, GoogleColabProvider):
            return provider.delete(handle, before_delete=lambda: self._before_shared_delete(inst, lease, token))
        return provider.delete(handle)

    def _shared_limit(self, inst, balances):
        if remaining(inst, self.clock()) <= 0:
            return "keepalive_expired"
        if (
            inst["state"] in BOOT and inst["keepalive_policy"]["started_at"] is None
            and self.clock() >= inst["keepalive_policy"]["boot_hard_deadline_at"]
            # A confirmed rejection leaves no lease to time out during backoff.
            and not (inst["state"] == "requested" and not inst.get("lease_id")
                     and inst.get("boot", {}).get("next_retry_at") is not None)
        ):
            return "boot_timeout"
        if inst["provider"] == "mock":
            return None
        if inst["state"] in BOOT and (not self.config.real_enabled or not self.config.unit_rate):
            return "real_disabled"
        aid = inst["account_id"]
        account = self._get("accounts", aid, "owner")
        if not account or not healthy_account(account) or not colab_connected(self.store, aid):
            return "account_revoked"
        if ccu_depleted(actual_spec(inst), balances.get(aid), self.config.shared_min_ccu_balance):
            return "ccu_depleted"
        service = self.instance_service
        with service._tx() as session:
            try:
                daily, monthly = service._account_budget_limits(service._account_row(session, aid, "owner"))
            except BudgetError:
                return "budget_exhausted"
            now = self.clock()
            usage = service._rows(session, "instance_usage_segments")
            active = [
                r
                for r in service._rows(session, "instances", "owner")
                if r.state != "deleted" and r.data.get("is_shared")
            ]
            from .budgets import global_limits

            for account_id, day, month in (
                (aid, daily, monthly),
                (None, *global_limits(session, self.config.daily_units, self.config.monthly_units)),
            ):
                used_day = used_month = 0
                for row in usage:
                    item = row.data
                    if account_id and item.get("account_id") != account_id:
                        continue
                    units = item.get("actual_units")
                    value = float(units if units is not None else item.get("estimated_units") or 0)
                    daily_units, monthly_units = rolling_usage_units(item, value, now)
                    used_day += daily_units
                    used_month += monthly_units
                for row in active:
                    if account_id and row.account_id != account_id or row.data.get("provider") == "mock":
                        continue
                    cursor = row.data.get("billing_cursor") or {}
                    live = (now - cursor.get("boot_started_at", now)) / 60
                    unbilled = (
                        live - cursor.get("billed_job_minutes", 0) - cursor.get("billed_overhead_minutes", 0)
                    )
                    # An overdue checkpoint can itself span more than one window.
                    rate = minute_rate(actual_spec(row.data))
                    used_day += min(max(0, unbilled), 24 * 60) * rate
                    used_month += min(max(0, unbilled), 31 * 24 * 60) * rate
                if (day is not None and used_day >= day) or (month is not None and used_month >= month):
                    return "budget_exhausted"
        return None

    def _end_or_retry(self, data, reason):
        """Only called with no outstanding lease. Extra attempts repeat one pair."""
        progress = data.setdefault("boot", {})
        used = progress.get("retries_used", 0)
        limit = progress.get("max_retries", 0)
        if reason in TRANSIENT_CAPACITY and (limit == -1 or used < limit):
            if self.clock() < data["keepalive_policy"]["boot_hard_deadline_at"]:
                delay = min(120, 10 * 2 ** min(used, 4))
                progress["next_retry_at"] = progress["failed_at"] + delay
                data["state"] = "requested"
                return
            reason = "boot_timeout"
        progress.pop("next_retry_at", None)
        # Do not upgrade legacy candidate chains whose earlier leases
        # may have been discarded without checking the remote operation.
        if "release_evidence" in progress:
            progress["release_evidence"] = "no_outstanding_lease"
        data.update(
            state="deleted",
            error_code=reason,
            release_reason=reason,
            runtime_deleted=True,
            deletion_confirmed_at=self.clock(),
            retention_reserved=0,
        )

    def _new_shared_lease(self, inst, balances):
        service = self.instance_service
        if inst["provider"] != "mock":
            connected = {
                aid
                for a in self._list("accounts", "owner")
                if (aid := a.get("account_id") or a["id"]) and colab_connected(self.store, aid)
            }
        with self._shared_tx(inst) as (session, row, data, _):
            provision = data["provision_spec"]
            progress = data.setdefault("boot", {})
            retry = progress.get("next_retry_at") is not None
            try:
                accounts = service._shared_accounts(
                    session, data["provider"], provision["requested_account_id"]
                )
            except AllocationError:
                return self._end_or_retry(data, "account_revoked")
            verified = provision.get("verified_accounts")
            if verified is not None:
                accounts = [a for a in accounts if service._account_id(a) in verified]
            accounts.sort(key=lambda a: service._account_id(a) != data["account_id"])
            blocked = None if accounts else "account_revoked"
            for spec in provision["fallback_specs"]:
                for account in accounts:
                    aid = service._account_id(account)
                    if retry:
                        if aid != data["account_id"] or spec != data["runtime_spec_requested"]:
                            continue
                    elif [aid, spec_key(spec)] in provision["attempted_pairs"]:
                        continue
                    if data["provider"] != "mock":
                        if aid not in connected:
                            blocked = "account_revoked"
                            continue
                        if ccu_depleted(spec, balances.get(aid), self.config.shared_min_ccu_balance):
                            blocked = "ccu_depleted"
                            continue
                        try:
                            reserve = minute_rate(spec) * min(
                                60, data["keepalive_policy"]["max_minutes"] or 60
                            )
                            prior = data["retention_reserved"] if data["account_id"] == aid else 0
                            service._check_budget(
                                session,
                                account,
                                reserve,
                                reserved_slice=prior,
                                global_slice=data["retention_reserved"],
                            )
                        except BudgetError:
                            blocked = "budget_exhausted"
                            continue
                    now = self.clock()
                    if retry:
                        progress.pop("next_retry_at")
                        # Start one bounded allocation/probe/warmup window per extra lease.
                        data["keepalive_policy"]["boot_hard_deadline_at"] = now + BOOT_TIMEOUT_SECONDS
                    lid = str(uuid.uuid4())
                    data.update(
                        state="allocating",
                        account_id=aid,
                        account_alias_snapshot=account.data.get("alias"),
                        runtime_spec_requested=spec,
                        allocation_requested_at=now,
                        lease_id=lid,
                    )
                    service._reserve_slice(data)
                    intent = dict(
                        owner_job_id=row.id,
                        current_job_id=None,
                        active_job_owner_id=None,
                        account_id=aid,
                        instance_id=row.id,
                        shared_keepalive=True,
                        instance_bound=True,
                        provider=data["provider"],
                        request_id=str(uuid.uuid4()),
                        runtime_id=f"studio-{uuid.uuid4().hex}",
                        selected_spec=spec,
                        created_epoch=now,
                        create_attempts=0,
                        boot_retry=retry,
                        **service.lease_policy(data),
                    )
                    session.add(
                        service._model("leases")(
                            id=lid,
                            owner_id="owner",
                            account_id=aid,
                            instance_id=row.id,
                            state="creating",
                            data=intent,
                        )
                    )
                    return
            if retry:
                return self._end_or_retry(data, blocked or "account_revoked")
            self._end_or_retry(data, progress.get("last_error") or blocked or "allocation_failed")

    def _provision_shared(self, inst, lease, token):
        service = self.instance_service
        handle = lease.get("handle")
        status = {}
        try:
            with managed(self._provider(inst)) as provider:
                if not handle:
                    if lease.get("create_attempts"):
                        with self._shared_tx(inst, token=token) as (_, _, data, _):
                            if data["state"] == "allocating":
                                data.update(state="releasing", release_reason="allocation_unknown")
                        return
                    opts = {}
                    if isinstance(provider, GoogleColabProvider):
                        opts["before_submit"] = lambda: self._before_shared_submit(inst, lease, token)
                    elif inst["provider"] == "colab":
                        # An injected adapter without the Google callback may
                        # issue a create as soon as we enter its method.
                        self._before_shared_submit(inst, lease, token)
                    handle = provider.create(
                        lease["selected_spec"], lease["request_id"], inst["id"], lease["runtime_id"], **opts
                    )
                    if hasattr(provider, "bind_owner"):
                        handle = provider.bind_owner(handle, "owner")
                    handle = dict(
                        handle,
                        owner_id="owner",
                        job_id=inst["id"],
                        owner_job_id=inst["id"],
                        runtime_id=lease["runtime_id"],
                        request_id=lease["request_id"],
                        shared_keepalive=True,
                    )
                    with self._shared_tx(inst, token=token, finish=False) as (session, _, data, current):
                        if (data["state"] != "allocating" or not self._same_intent(data, current, lease)
                                or self.clock() >= data["io_until"]):
                            raise InstanceConflict("shared creation cancelled")
                        service._set(
                            current, dict(current.data, handle=handle, submit_pending=False,
                                          unsubmitted_request_id=None), state="active", session=session
                        )
                        if self._boot_timed_out(data):
                            data.update(io_token=None, io_until=None)
                            return
                status = provider.inspect(handle)
                if status.get("allocation_failed"):
                    raise ColabAllocationError(
                        status.get("allocation_error_code"), status.get("allocation_failure_reason")
                    )
                if status.get("deleted"):
                    with self._shared_tx(inst, token=token) as (_, _, data, _):
                        if data["state"] == "allocating":
                            data.update(state="releasing", release_reason="remote_reclaimed")
                    return
                hardware = status.get("hardware_profile") or {}
                if (status.get("ready") and not hardware and inst["provider"] == "colab"
                        and self.clock() < inst["keepalive_policy"]["boot_hard_deadline_at"]):
                    with managed(self._executor(inst)) as executor:
                        if hasattr(executor, "probe_hardware"):
                            hardware = executor.probe_hardware(handle)
        except ColabAllocationError as exc:
            # A failed REST Operation can still leave a runtime. Never move
            # on to another intent until the original is confirmed absent.
            if handle and not status.get("allocation_failed"):
                raise
            reason = (
                exc.reason
                if isinstance(exc.reason, str) and exc.reason in ALLOCATION_REASONS
                else "allocation_failed"
            )
            # Preserve the provider's sanitized decision before cleanup can
            # time out, fail or be taken over by a different scheduler.
            latest = self._get("leases", lease["id"], "owner")
            if not status.get("deleted") and (handle or latest.get("operation_name")):
                with self._shared_tx(inst, token=token, finish=False) as (_, _, data, _):
                    data.setdefault("boot", {}).update(last_error=reason, failed_at=self.clock())
                    data["error_code"] = reason
                if handle:
                    # Inspect found an actual VM. Release it through normal cleanup.
                    with self._shared_tx(inst, token=token) as (_, _, data, _):
                        if data["state"] == "allocating":
                            data.update(state="releasing", release_reason=reason)
                    return
                with managed(self._provider(inst)) as provider:
                    if not self._provider_delete(provider, self._intent_handle(inst, latest), inst, latest, token):
                        raise InstanceConflict("allocation cleanup pending")
            with self._shared_tx(inst, token=token) as (session, row, data, current):
                if not self._same_intent(data, current, lease):
                    raise InstanceConflict("shared allocation changed")
                provision = data["provision_spec"]
                pair = [data["account_id"], spec_key(lease["selected_spec"])]
                if pair not in provision["attempted_pairs"]:
                    provision["attempted_pairs"].append(pair)
                if current.data.get("runtime_observed"):
                    service._shared_usage(session, row, data, self.clock())
                data.update(lease_id=None, billing_cursor={})
                data.pop("error_code", None)
                service._set(
                    current,
                    dict(
                        current.data,
                        remote_deleted=True,
                        submit_pending=False,
                        unsubmitted_request_id=None,
                        error_code=reason,
                        deleted_at=self.clock(),
                        remote_delete_source="provider_delete"
                        if current.data.get("runtime_observed")
                        else "allocation_rejected",
                    ),
                    state="deleted",
                    session=session,
                )
                if data["state"] == "allocating":
                    progress = data.setdefault("boot", {})
                    progress.update(last_error=reason, failed_at=self.clock())
                    pinned = provision["account_selection"] == provision["gpu_selection"] == "specific"
                    if (
                        pinned
                        or progress.get("retries_used")
                        or reason not in TRANSIENT_CAPACITY | {"ACCELERATOR_UNAVAILABLE"}
                    ):
                        self._end_or_retry(data, reason)
                    else:
                        data["state"] = "requested"  # existing account / GPU fallback
            return
        with self._shared_tx(inst, token=token) as (session, _, data, current):
            data["warmup"].update(transient_failures=0, next_poll=None)
            if data["state"] != "allocating" or self._boot_timed_out(data) or not status.get("ready"):
                return
            spec = status.get("runtime_spec") or lease["selected_spec"]
            data.update(
                runtime_spec_reported=spec, hardware_profile=hardware, gpu_reported=hardware.get("gpu_name")
            )
            service._reserve_slice(data)
            if data["warmup"]["requested_workflows"]:
                data["state"] = "warming"
            else:
                self._shared_ready(session, current, data)

    def _boot_timed_out(self, data, now=None):
        policy = data["keepalive_policy"]
        now = self.clock() if now is None else now
        if policy["started_at"] is None and now >= policy["boot_hard_deadline_at"]:
            data.update(state="releasing", release_reason="boot_timeout", error_code="boot_timeout")
            return True
        return False

    def _shared_ready(self, session, lease, data):
        service = self.instance_service
        policy = data["keepalive_policy"]
        now = self.clock()
        if self._boot_timed_out(data, now):
            return
        if policy["started_at"] is None:
            policy["started_at"] = now
            if policy["max_minutes"]:
                policy["deadline_at"] = now + policy["max_minutes"] * 60
        data.update(state="retained_idle", hard_deadline_at=policy["deadline_at"])
        service._set(lease, dict(lease.data, **service.lease_policy(data)), state="idle", session=session)

    def _warm_targets(self, inst):
        catalog = warm_catalog(
            self._list("workflows", "owner"), self._list("models", "owner"), inst["provider"]
        )
        targets = []
        for key in inst["warmup"]["requested_workflows"]:
            row, profile = catalog.get(key, (None, {}))
            manifest = (row or {}).get("manifest", {})
            ok = row and warm_compatible(inst, row, profile)
            targets.append(
                dict(
                    workflow_key=key,
                    workflow_version=(row or {}).get("workflow_version"),
                    state="pending" if ok else "skipped_incompatible",
                    manifest=manifest if ok else {},
                    estimated_bytes=int((profile.get("weights_gb") or profile.get("disk_gb") or 0) * 1024**3),
                )
            )
        return sorted(targets, key=lambda t: t["estimated_bytes"])

    def _warm_shared(self, inst, lease, token):
        if lease.get("tunnel_endpoint") and not self.store.bind_tunnel(lease, lease["tunnel_endpoint"], {}):
            raise InstanceConflict("shared warmup tunnel changed")
        warm = inst["warmup"]
        eid = warm.get("execution_id")
        handle = lease["handle"]
        expired = self.clock() >= inst["keepalive_policy"]["boot_hard_deadline_at"]
        done = False
        with managed(self._executor(inst)) as executor:
            if (not eid or warm.get("launch_pending")) and not expired:
                targets = self._warm_targets(inst)
                if any(t["state"] == "pending" for t in targets):
                    # Reuse the same id after a lost launch response. The remote
                    # bootstrap is idempotent per execution, including retries.
                    eid = eid or str(uuid.uuid4())
                    warm.update(execution_id=eid, launch_pending=True)
                    # Persist the identity before the first remote side effect.
                    with self._shared_tx(inst, token=token, finish=False) as (_, _, data, current):
                        if data["state"] != "warming" or not self._same_intent(data, current, lease):
                            raise InstanceConflict("warmup binding changed")
                        data["warmup"] = dict(warm)
                    cache = self._model_cache(dict(inst, snapshot=dict(manifest={"weight_files": True})))
                    executor.start_warmup(
                        handle,
                        dict(
                            targets=targets, drive_cache=cache, shared_warm_slots=warm.get("cache_slots", 0)
                        ),
                        eid,
                    )
                    warm.update(launch_pending=False, state="warming", started_at=self.clock())
                else:
                    warm.update(items=[{k: v for k, v in t.items() if k != "manifest"} for t in targets])
                    done = True
            elif not expired:
                status = executor.poll_warmup(handle, eid)
                if status.get("deleted"):
                    self._delete_shared(inst, lease, token, reclaimed=True)
                    return
                result = status.get("warmup") or {}
                for key in ("items", "progress", "current_workflow_key", "current_stage"):
                    if key in result:
                        warm[key] = result[key]
                for key in ("warmed_workflows", "warmed_env_keys"):
                    warm[key] = list(dict.fromkeys(warm.get(key, []) + result.get(key, [])))
                done = status["state"] in {"completed", "failed"}
            if expired or done:
                if eid and not executor.cancel_and_purge(handle, eid):
                    raise InstanceConflict("warmup purge failed")
                count = sum(t.get("state") == "ready" for t in warm["items"])
                warm.update(
                    state=(
                        "ready"
                        if count and count == len(warm["items"]) and not expired
                        else "partial"
                        if count or warm.get("warmed_workflows")
                        else "failed"
                    ),
                    execution_id=None,
                    completed_at=self.clock(),
                    progress=1,
                    current_workflow_key=None,
                )
        warm["transient_failures"] = 0
        warm["next_poll"] = self.clock() + (0 if inst["provider"] == "mock" else WARM_POLL_SECONDS)
        with self._shared_tx(inst, token=token) as (session, _, data, current):
            data["warmup"] = warm
            if (done or expired) and data["state"] == "warming":
                self._shared_ready(session, current, data)

    @staticmethod
    def _never_submitted(lease):
        return bool(
            lease and lease.get("state") == "creating" and lease.get("create_attempts") == 1
            and lease.get("request_id") and lease.get("unsubmitted_request_id") == lease["request_id"]
            and lease.get("submit_pending") is False
            and not any(lease.get(k) for k in (
                "operation_name", "operation_done", "runtime_observed", "tunnel_endpoint", "handle",
                "rest_created", "rest_created_name", "rest_delete_operation", "rest_delete_ack",
            ))
        )

    def _check_history(self, session, row, current):
        # A new candidate's unsent intent does not settle an older, ambiguous POST.
        model = self.instance_service._model("leases")
        previous = session.scalars(select(model).where(
            model.id != current.id, model.owner_id == row.owner_id,
            (model.instance_id == row.id) | (model.data["instance_id"].as_string() == row.id),
        ))
        if any(
            old.state != "deleted" or not old.data.get("remote_deleted") or old.data.get("submit_pending")
            or old.data.get("remote_delete_source") not in {"allocation_rejected", "provider_delete", "not_submitted"}
            for old in previous
        ):
            raise InstanceConflict("earlier shared intent unresolved")

    def _check_unclaimed(self, session, row, current):
        if current.state != "creating" or "submit_pending" in current.data or any(current.data.get(key) for key in (
            "operation_name", "operation_done", "handle", "tunnel_endpoint",
            "tunnel_nbh", "runtime_observed", "rest_created", "rest_created_name", "rest_delete_operation",
            "rest_delete_ack",
        )):
            raise InstanceConflict("shared intent already in use")
        self._check_history(session, row, current)

    def _restore_allocation_error(self, data, lease):
        reason = lease and lease.data.get("allocation_error")
        if (isinstance(reason, str) and reason in ALLOCATION_REASONS | {"allocation_failed"}
                and data.get("release_reason") != "manual_stop"):
            data.update(error_code=reason, release_reason=reason)
            progress = data.setdefault("boot", {})
            progress["last_error"] = reason
            progress.setdefault("failed_at", self.clock())

    def _delete_shared(self, inst, lease, token, *, reclaimed=False):
        unsent = self._never_submitted(lease)
        if lease and not reclaimed and not unsent and (lease.get("handle") or lease.get("create_attempts")):
            handle = lease.get("handle") or self._intent_handle(inst, lease)
            with managed(self._provider(inst)) as provider:
                if hasattr(provider, "recover_handle"):
                    handle = provider.recover_handle(handle)
                if not handle or not self._provider_delete(provider, handle, inst, lease, token):
                    raise InstanceConflict("delete pending")
        service = self.instance_service
        with self._shared_tx(inst, token=token) as (session, row, data, current):
            if row.current_job_id or (lease and not self._same_intent(data, current, lease)):
                raise InstanceConflict("instance in use")
            now = self.clock()
            if current and not current.data.get("create_attempts") and not current.data.get("handle"):
                self._check_unclaimed(session, row, current)
            if unsent:
                if not self._never_submitted(service._dict(current)):
                    raise InstanceConflict("shared submission changed")
                self._check_history(session, row, current)
                progress = data["boot"]
                progress["attempts"] = max(0, progress.get("attempts", 0) - 1)
                if current.data.get("boot_retry"):
                    progress["retries_used"] = max(0, progress["retries_used"] - 1)
                data["billing_cursor"] = {}
            elif (
                not current
                or not current.data.get("confirmed_absent")
                or current.data.get("runtime_observed")
            ):
                service._shared_usage(session, row, data, now)
            self._restore_allocation_error(data, current)
            data.update(
                state="deleted",
                runtime_deleted=True,
                remote_deleted=True,
                deletion_confirmed_at=now,
                retention_reserved=0,
                budget_reserved=0,
            )
            if reclaimed:
                data.update(release_reason="remote_reclaimed")
            source = "keepalive_reclaimed" if reclaimed else "provider_delete"
            if unsent:
                source = "not_submitted"
            if "release_evidence" in data.get("boot", {}):
                if not current or unsent:
                    evidence = "no_outstanding_lease"
                else:
                    evidence = "keepalive_reclaimed" if reclaimed else "provider_delete_confirmed"
                data["boot"]["release_evidence"] = evidence
            if current:
                service._set(
                    current,
                    dict(current.data, remote_deleted=True, remote_delete_source=source, deleted_at=now,
                         **({"create_attempts": 0, "confirmed_absent": True} if unsent else {})),
                    state="deleted",
                    session=session,
                )

    def _ping_shared(self, inst, lease, token):
        handle = lease["handle"]
        with managed(self._provider(inst)) as provider:
            if hasattr(provider, "recover_handle"):
                handle = provider.recover_handle(handle)
            try:
                status = getattr(provider, "keep_alive", provider.inspect)(handle)
                if (
                    not status
                    or status.get("ok") is False
                    or (status.get("alive") is False and not status.get("deleted"))
                ):
                    raise RuntimeError("heartbeat failed")
            except Exception:
                if inst["keepalive_policy"].get("ping_failures", 0) < 2:
                    raise
                status = provider.inspect(handle)
                if not status.get("ready") and not status.get("deleted"):
                    with self._shared_tx(inst, token=token) as (_, _, data, _):
                        data.update(state="releasing", release_reason="heartbeat_failed")
                    return "checked"
        if status.get("deleted"):
            self._delete_shared(inst, lease, token, reclaimed=True)
            return "reclaimed"
        service = self.instance_service
        with self._shared_tx(inst, token=token) as (session, row, data, current):
            now = self.clock()
            data["keepalive_policy"].update(last_ping_at=now, ping_failures=0, next_ping_at=None)
            service._shared_usage(session, row, data, now)
            if data["state"] in IDLE:
                service._reserve_slice(data)
            service._set(
                current,
                dict(current.data, last_keepalive_at=now, **service.lease_policy(data)),
                session=session,
            )
        return "kept_alive"

    def _recover_terminal_binding(self, inst):
        """Quarantine an interrupted handoff only after proving that its job ended."""
        service = self.instance_service
        with self._shared_tx(inst) as (session, row, data, lease):
            if not lease or lease.state != "active" or lease.account_id != row.account_id:
                raise InstanceConflict("shared lease changed")
            binding = lease.data
            jid, owner = binding.get("current_job_id"), binding.get("active_job_owner_id")
            handle = binding.get("handle") or {}
            # Older lost_job handling cleared just the instance half, even
            # when the terminal job still referenced the lease.
            detached = row.state in RELEASE and not row.current_job_id and not data.get("current_job_id") and (
                data.get("dirty_state") and not data.get("active_job_owner_id")
                or data.get("manual_stop_requested") and data.get("active_job_owner_id") == owner
            )
            if (not jid or not owner or binding.get("owner_job_id") != jid
                    or binding.get("instance_id") != row.id or binding.get("account_id") != row.account_id
                    or data.get("account_id") != row.account_id or binding.get("remote_deleted")
                    or handle.get("owner_id") != row.owner_id or handle.get("owner_job_id") != jid
                    or handle.get("job_id") != jid or any(
                        not binding.get(k) or handle.get(k) != binding[k] for k in ("runtime_id", "request_id")
                    )
                    or not detached and (row.current_job_id != jid or data.get("current_job_id") != jid
                                         or data.get("active_job_owner_id") != owner)):
                raise InstanceConflict("inconsistent shared binding")
            job = service._find(session, "jobs", jid, owner)
            if (not job or job.state not in TERMINAL_STATES
                    or job.instance_id != row.id or job.account_id != row.account_id
                    or job.data.get("instance_id") != row.id or job.data.get("account_id") != row.account_id
                    or job.data.get("lease_id") != lease.id or not job.data.get("shared_instance")
                    or job.data.get("shared_instance_owner_id") != row.owner_id
                    or (job.data.get("claim_until") or 0) > self.clock()):
                raise InstanceConflict("shared job still in use")
            jobs = service._model("jobs")
            if session.scalar(select(jobs.id).where(
                jobs.state.not_in(TERMINAL_STATES),
                (jobs.instance_id == row.id) | (jobs.data["lease_id"].as_string() == lease.id),
            ).limit(1)):
                raise InstanceConflict("another shared job still in use")
            if job.data.get("execution_id"):
                attempt = service._find(session, "executions", job.data["execution_id"], owner)
                if (not attempt or attempt.state not in TERMINAL_STATES
                        or attempt.instance_id != row.id or attempt.account_id != row.account_id
                        or attempt.data.get("lease_id") != lease.id or attempt.data.get("job_id") != jid):
                    raise InstanceConflict("unverified shared execution")
            execution = service._model("executions")
            if session.scalar(select(execution.id).where(
                execution.state.not_in(TERMINAL_STATES),
                (execution.instance_id == row.id) | (execution.data["lease_id"].as_string() == lease.id)
                | (execution.data["job_id"].as_string() == jid),
            ).limit(1)):
                raise InstanceConflict("shared execution still in use")
            now = self.clock()
            # The job is already terminal. Charge any uncheckpointed time
            # to the retained VM, never the member's stale job reservation.
            data.update(current_job_id=None, active_job_owner_id=None, budget_reserved=0,
                        state="releasing", dirty_state=True, release_reason="lost_job")
            service._shared_usage(session, row, data, now)
            released = dict(job.data, lease_id=None, budget_reserved=0)
            if owner != row.owner_id and job.state == "cancelled" and job.data.get("execution_id") is None:
                # A legacy cancellation before execution has no member usage
                # segment to prove this cross-owner link after recovery. Detach
                # both copies with the lease, retaining the original bind event.
                released.update(instance_id=None, instance_state=None, instance_bound=False)
            service._set(job, released, session=session)
            service._set(lease, dict(
                binding, current_job_id=None, active_job_owner_id=None, owner_job_id=row.id,
                handle=dict(handle, job_id=row.id, owner_job_id=row.id),
            ), state="releasing", session=session)

    def _tick_shared_instances(self, *, boot=True, interval=None):
        from . import ccu

        counts = dict(checked=0, kept_alive=0, reclaimed=0)
        rows = [
            i
            for i in self.store.list(
                "instances", "owner", states=IDLE | BOOT | RELEASE | {"busy", "draining"}
            )
            if i.get("is_shared")
        ]
        if not rows:
            return counts
        balances = (
            ccu.read_state().get("snapshots", {}) if any(i["provider"] == "colab" for i in rows) else {}
        )
        service = self.instance_service
        service.clock = self.clock
        for inst in rows:
            token = None
            try:
                state = inst["state"]
                policy = inst["keepalive_policy"]
                if state not in RELEASE | {"draining"}:
                    reason = self._shared_limit(inst, balances)
                    if reason and not (
                        state == "requested"
                        and inst["provision_spec"]["account_selection"] == "auto"
                        and reason in {"budget_exhausted", "account_revoked", "ccu_depleted"}
                    ):
                        service.enter_draining("owner", inst["id"], reason, inst.get("version", 0))
                        inst = self._get("instances", inst["id"], "owner")
                        state = inst["state"]
                if inst.get("current_job_id"):
                    active = self._get("jobs", inst["current_job_id"], inst.get("active_job_owner_id"))
                    if active and active["state"] in TERMINAL_STATES:
                        self._recover_terminal_binding(inst)
                    continue
                if state in RELEASE and inst.get("lease_id") and (inst.get("dirty_state") or inst.get("active_job_owner_id")):
                    binding = self._get("leases", inst["lease_id"], "owner")
                    if binding and binding.get("current_job_id"):
                        self._recover_terminal_binding(inst)
                        continue
                if state == "requested" and boot:
                    if self.clock() < (inst.get("boot", {}).get("next_retry_at") or 0):
                        continue
                    self._new_shared_lease(inst, balances)
                    inst = self._get("instances", inst["id"], "owner")
                    state = inst["state"]
                if state in IDLE:
                    last = policy.get("last_ping_at")
                    if (
                        interval is None
                        or (last is not None and self.clock() - last < interval)
                        or self.clock() < (policy.get("next_ping_at") or 0)
                    ):
                        continue
                elif state in {"allocating", "warming"}:
                    if not boot:
                        continue
                    due = max(
                        inst["warmup"].get("next_poll") or 0,
                        self.store.mcp_cooldown_until("owner", inst["account_id"]),
                    )
                    if self.clock() < due:
                        continue
                elif state not in RELEASE:
                    continue
                token, lease = self._claim_shared_io(inst)
                if not token:
                    continue
                if state in RELEASE:
                    self._delete_shared(inst, lease, token)
                elif state == "allocating":
                    self._provision_shared(inst, lease, token)
                elif state == "warming":
                    self._warm_shared(inst, lease, token)
                else:
                    counts["checked"] += 1
                    result = self._ping_shared(inst, lease, token)
                    if result != "checked":
                        counts[result] += 1
            except _SharedCommitPending:
                # A changed/expired owner is handled by normal reconciliation.
                # Never purge or mark a healthy VM failed on a local timeout.
                logging.getLogger(__name__).warning("shared operation commit deferred: local contention")
            except Exception as exc:
                if not isinstance(exc, InstanceConflict):
                    logging.getLogger(__name__).warning("shared operation failed: %s", type(exc).__name__)
                if token:
                    try:
                        self._shared_io_failure(inst, token, exc)
                    except InstanceConflict:
                        pass
        return counts

    def _shared_io_failure(self, inst, token, exc):
        now = self.clock()
        warm = inst["warmup"]
        retry = False
        restore = False
        if inst["state"] in {"allocating", "warming"}:
            if isinstance(exc, MCPRateLimited):
                aid = inst["account_id"]
                self.store.extend_mcp_cooldown("owner", aid, now + max(30, exc.retry_after))
                warm["next_poll"] = self.store.mcp_cooldown_until("owner", aid)
                retry = True
            elif isinstance(exc, MCPTransient):
                failures = warm.get("transient_failures", 0) + 1
                warm.update(transient_failures=failures, next_poll=now + min(120, 10 * 2 ** (failures - 1)))
                retry = failures < MAX_TRANSIENT_FAILURES

            incremental = inst["keepalive_policy"].get("started_at") is not None or warm.get(
                "warmed_workflows"
            )
            if inst["state"] == "warming" and not retry and incremental:
                eid = warm.get("execution_id")
                restore = not eid
                if eid:
                    lease = self._get("leases", inst["lease_id"], "owner")
                    try:
                        with managed(self._executor(inst)) as executor:
                            restore = executor.cancel_and_purge(lease["handle"], eid) is True
                    except Exception:
                        restore = False
        with self._shared_tx(inst, token=token) as (session, _, data, lease):
            self._restore_allocation_error(data, lease)
            if data["state"] in IDLE:
                policy = data["keepalive_policy"]
                policy.update(ping_failures=policy["ping_failures"] + 1, next_ping_at=now + 30)
            elif data["state"] in {"allocating", "warming"}:
                if retry:
                    data["warmup"] = warm
                elif restore:
                    warm.update(
                        state="partial" if warm.get("warmed_workflows") else "failed",
                        execution_id=None,
                        launch_pending=False,
                        completed_at=now,
                        current_workflow_key=None,
                        error_code=type(exc).__name__,
                    )
                    data["warmup"] = warm
                    self._shared_ready(session, lease, data)
                else:
                    if isinstance(exc, (GoogleOAuthError, GoogleConfigurationError)):
                        reason = "credentials_invalid"
                    elif data["state"] == "warming":
                        reason = "warmup_failed"
                    elif lease and lease.data.get("handle"):
                        reason = "probe_failed"
                    else:
                        reason = "allocation_unknown"
                    known = data.get("error_code")
                    data.update(
                        state="releasing", release_reason=known or "boot_failed", error_code=known or reason
                    )

    def _shared_handoff(self, job, lease):
        from . import ccu

        inst = self._get("instances", lease["instance_id"], "owner")
        if inst["state"] != "busy":
            return None
        reason = self._shared_limit(inst, ccu.read_state().get("snapshots", {}))
        if reason:
            self.instance_service.enter_draining("owner", inst["id"], reason, inst["version"])
            return None
        now = self.clock()

        def priority(candidate):
            stamp = self._job_sort_stamp(candidate)
            rotate = candidate["owner_id"] != job["owner_id"] and now - stamp >= 60
            return (candidate.get("requested_instance_id") != inst["id"], not rotate, stamp)

        for candidate in sorted(self.store.list("jobs", states=WAITING), key=priority):
            if (
                not compatible_job(inst, candidate)
                or candidate.get("cancel_requested")
                or candidate.get("awaiting_prep")
            ):
                continue
            if not evaluate_shared_access(self.store, candidate["owner_id"], inst).can_use:
                continue
            if not candidate.get("requested_instance_id"):
                idle, _ = shared_candidates(self.store, candidate, now, self.config)
                if idle or remaining(inst, now) < max(600, (candidate.get("estimated_minutes") or 10) * 60):
                    continue
            runtime = self._effective_runtime(candidate)
            rate = self.instance_service._shared_rate(inst["provider"], actual_spec(inst))
            ok, _, _ = self._reserve_budget(
                dict(candidate, budget_units=rate * runtime), None, releasing_job_id=job["id"]
            )
            if not ok:
                continue
            try:
                with self.db_store.dispatch_lock() as acquired:
                    if not acquired:
                        return None
                    if self.store.handoff_lease(
                        job["owner_id"],
                        job["id"],
                        candidate["id"],
                        lease["id"],
                        now,
                        budget_config=self.config,
                        validate_patch=dict(max_runtime_minutes=runtime),
                    ):
                        return self._finish_shared_job(job, "busy")
            except InstanceServiceError:
                continue
        return None

    def _finish_shared_job(self, job, state):
        outcome = job.get("cleanup_final_state") or job.get("requested_outcome") or "failed"
        if job.get("cancel_requested"):
            outcome = "cancelled"
        return self._set_state(
            job,
            outcome,
            "共享实例任务已结束",
            stopped_at=self.clock(),
            completed_at=self.clock(),
            instance_state=state,
            runtime_deleted=state == "deleted",
            budget_reserved=0,
            lease_id=None,
            cleanup_next_epoch=0,
        )

    def _cleanup_binding(self, job, lease):
        live = self._cleanup_still_current(job, job.get("attempt_id"))
        if not live or any(live.get(k) != job.get(k) for k in (
            "claim_token", "execution_id", "lease_id", "instance_id", "account_id",
        )):
            return None
        current = self._lease(live)
        inst = self._get("instances", job["instance_id"], "owner")
        if (not current or not inst or current["state"] != "active" or not inst.get("is_shared")
                or inst.get("lease_id") != lease["id"] or inst.get("active_job_owner_id") != job["owner_id"]
                or inst.get("current_job_id") != job["id"] or current.get("current_job_id") != job["id"]
                or inst.get("account_id") != lease.get("account_id")
                or any(current.get(k) != lease.get(k) for k in (
                    "id", "request_id", "runtime_id", "account_id", "handle",
                ))):
            return None
        return live

    def _purge_bound_execution(self, job, lease):
        eid = job["execution_id"]
        execution = self._get("executions", eid, job["owner_id"])
        handle = lease.get("handle")
        if (not execution or execution.get("job_id") != job["id"]
                or any(execution.get(k) != job.get(k) for k in ("lease_id", "instance_id", "account_id"))
                or not isinstance(handle, dict) or handle.get("owner_job_id") != job["id"]
                or handle.get("job_id") != job["id"] or handle.get("owner_id") != "owner"
                or any(not lease.get(k) or handle.get(k) != lease[k] for k in ("runtime_id", "request_id"))):
            logging.getLogger(__name__).warning("shared cleanup stage=ownership refused")
            return False
        for attempt in range(3):
            if not self._cleanup_binding(job, lease):
                return False
            try:
                with managed(self._executor(job)) as executor:
                    if executor.cancel_and_purge(handle, eid) is True:
                        return True
                reason = "unconfirmed"
            except MCPRateLimited as exc:
                self.store.extend_mcp_cooldown("owner", lease["account_id"], self.clock() + max(30, exc.retry_after))
                return False
            except (MCPTransient, MCPTruncated, TimeoutError, ConnectionError) as exc:
                reason = type(exc).__name__
            except Exception as exc:
                logging.getLogger(__name__).warning("shared cleanup stage=purge failed=%s", type(exc).__name__)
                return False
            logging.getLogger(__name__).warning("shared cleanup stage=purge attempt=%d reason=%s", attempt + 1, reason)
            if attempt < 2:
                time.sleep(0.25 * (attempt + 1))
        return False

    def _cleanup_shared(self, job, lease):
        if not lease:
            # The transaction releasing the binding committed before a restart.
            inst = self._get("instances", job["instance_id"], "owner")
            if inst and inst.get("current_job_id") == job["id"]:
                raise InstanceConflict("missing shared lease")
            return self._finish_shared_job(job, (inst or {}).get("state", "deleted"))
        remote = job.get("error_code") == "gpu_runtime_missing"
        clean = True
        eid = job.get("execution_id")
        if eid and not remote:
            if job.get("purge_failed_execution_id") == eid:
                clean = False
            elif job.get("purged_execution_id") != eid:
                clean = self._purge_bound_execution(job, lease)
        live = self._cleanup_binding(job, lease)
        if not live:
            return self._get("jobs", job["id"], job["owner_id"])
        job = live
        if eid and not remote:
            # Dispatch contention must not restart an exhausted cleanup budget.
            field = "purged_execution_id" if clean else "purge_failed_execution_id"
            if job.get(field) != eid:
                job = self._update("jobs", job["id"], {field: eid}, job["owner_id"])
        if clean and eid and not remote:
            handed = self._try_queue_handoff(job, lease)
            if handed:
                return handed
        with self.db_store.dispatch_lock() as acquired:
            if not acquired:
                return job
            if not self._cleanup_binding(job, lease):
                return self._get("jobs", job["id"], job["owner_id"])
            inst = self._instance_call("complete", job, purged=clean, remote=remote)
            return self._finish_shared_job(job, inst["state"])
