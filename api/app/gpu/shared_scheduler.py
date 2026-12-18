"""Provision and supervise administrator leases independently of job lifecycles."""

import logging
import uuid
from contextlib import contextmanager

from . import TERMINAL_STATES, managed
from .colab import ColabAllocationError
from .instances import BudgetError, InstanceConflict, InstanceServiceError
from .rates import minute_rate
from .sharing import (
    actual_spec,
    compatible_job,
    evaluate_shared_access,
    healthy_account,
    remaining,
    shared_candidates,
    spec_compatible_for_shared,
    spec_key,
)

IDLE = {"retained_idle", "ready"}
BOOT = {"requested", "allocating", "warming"}
RELEASE = {"quarantined", "releasing"}
WAITING = {"queued", "validating", "waiting_for_capacity"}


class SharedScheduler:
    @contextmanager
    def _shared_tx(self, inst, *, token=None):
        # A stop or policy update may win during provider I/O. Re-read and
        # merge into that row only if we still own this particular operation.
        service = self.instance_service
        service.clock = self.clock
        with self.db_store.dispatch_lock() as acquired:
            if not acquired:
                raise InstanceConflict("dispatch busy")
            with service._admission(), service._tx() as session:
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
                if lease and (lease.instance_id != row.id or lease.data.get("shared_keepalive") is not True):
                    raise InstanceConflict("invalid shared lease")
                if token:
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
        with self._shared_tx(inst) as (_, _, data, _):
            data.update(io_token=token, io_until=now + 180)
        return token

    def _shared_limit(self, inst, balances):
        if remaining(inst, self.clock()) <= 0:
            return "keepalive_expired"
        if (
            inst["state"] in {"requested", "allocating"}
            and self.clock() >= inst["keepalive_policy"]["boot_hard_deadline_at"]
        ):
            return "boot_timeout"
        if inst["provider"] == "mock":
            return None
        aid = inst["account_id"]
        account = self._get("accounts", aid, "owner")
        if not account or not healthy_account(account):
            return "account_revoked"
        snap = balances.get(aid) or {}
        amount = snap.get("paid_balance", snap.get("balance"))
        if (
            amount is not None
            and spec_key(actual_spec(inst)) != "T4:SHAPE_STANDARD"
            and float(amount) <= self.config.shared_min_ccu_balance
        ):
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
            for account_id, day, month in (
                (aid, daily, monthly),
                (None, self.config.daily_units, self.config.monthly_units),
            ):
                used_day = used_month = 0
                for row in usage:
                    item = row.data
                    if account_id and item.get("account_id") != account_id:
                        continue
                    units = item.get("actual_units")
                    value = float(units if units is not None else item.get("estimated_units") or 0)
                    stamp = float(item.get("created_epoch") or now)
                    if stamp >= now - 86400:
                        used_day += value
                    if stamp >= now - 31 * 86400:
                        used_month += value
                for row in active:
                    if account_id and row.account_id != account_id or row.data.get("provider") == "mock":
                        continue
                    cursor = row.data.get("billing_cursor") or {}
                    live = (now - cursor.get("boot_started_at", now)) / 60
                    unbilled = (
                        live - cursor.get("billed_job_minutes", 0) - cursor.get("billed_overhead_minutes", 0)
                    )
                    delta = max(0, unbilled) * minute_rate(actual_spec(row.data))
                    used_day += delta
                    used_month += delta
                if used_day >= day or (month is not None and used_month >= month):
                    return "budget_exhausted"
        return None

    def _new_shared_lease(self, inst):
        service = self.instance_service
        with self._shared_tx(inst) as (session, row, data, _):
            provision = data["provision_spec"]
            accounts = service._shared_accounts(session, data["provider"], provision["requested_account_id"])
            verified = provision.get("verified_accounts")
            if verified is not None:
                accounts = [a for a in accounts if service._account_id(a) in verified]
            accounts.sort(key=lambda a: service._account_id(a) != data["account_id"])
            for spec in provision["fallback_specs"]:
                for account in accounts:
                    aid = service._account_id(account)
                    if [aid, spec_key(spec)] in provision["attempted_pairs"]:
                        continue
                    if data["provider"] != "mock":
                        try:
                            reserve = minute_rate(spec) * min(
                                60, data["keepalive_policy"]["max_minutes"] or 60
                            )
                            prior = data["retention_reserved"] if data["account_id"] == aid else 0
                            service._check_budget(session, account, reserve, reserved_slice=prior)
                        except BudgetError:
                            continue
                    now = self.clock()
                    lid = str(uuid.uuid4())
                    data.update(
                        state="allocating",
                        account_id=aid,
                        account_alias_snapshot=account.data.get("alias"),
                        runtime_spec_requested=spec,
                        allocation_requested_at=now,
                        lease_id=lid,
                    )
                    data["billing_cursor"] = dict(
                        boot_started_at=now, billed_job_minutes=0, billed_overhead_minutes=0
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
            data.update(
                state="deleted",
                error_code="NO_RUNTIMES",
                release_reason="NO_RUNTIMES",
                runtime_deleted=True,
                retention_reserved=0,
            )

    def _provision_shared(self, inst, lease, token):
        service = self.instance_service
        handle = lease.get("handle")
        try:
            with managed(self._provider(inst)) as provider:
                if not handle:
                    self._update("leases", lease["id"], {"create_attempts": 1}, "owner")
                    handle = provider.create(
                        lease["selected_spec"], lease["request_id"], inst["id"], lease["runtime_id"]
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
                    self._update("leases", lease["id"], {"handle": handle, "state": "active"}, "owner")
                status = provider.inspect(handle)
                if status.get("allocation_failed") and status.get("deleted"):
                    raise ColabAllocationError(
                        status.get("allocation_error_code"), status.get("allocation_failure_reason")
                    )
                if status.get("deleted") or status.get("allocation_failed"):
                    with self._shared_tx(inst, token=token) as (_, _, data, _):
                        data.update(state="releasing", release_reason="remote_reclaimed")
                    return
                hardware = status.get("hardware_profile") or {}
                if status.get("ready") and not hardware and inst["provider"] == "colab":
                    with managed(self._executor(inst)) as executor:
                        if hasattr(executor, "probe_hardware"):
                            hardware = executor.probe_hardware(handle)
        except ColabAllocationError as exc:
            with self._shared_tx(inst, token=token) as (session, _, data, current):
                data["provision_spec"]["attempted_pairs"].append(
                    [data["account_id"], spec_key(lease["selected_spec"])]
                )
                data.update(lease_id=None, billing_cursor={})
                service._set(
                    current,
                    dict(current.data, remote_deleted=True, error_code=exc.reason),
                    state="deleted",
                    session=session,
                )
                if data["state"] == "allocating":
                    data["state"] = "requested"
                    if exc.reason not in {"NO_RUNTIMES", "CAPACITY_UNAVAILABLE", "ACCELERATOR_UNAVAILABLE"}:
                        if data["provision_spec"]["account_selection"] == "specific":
                            data.update(
                                state="deleted",
                                error_code=exc.reason,
                                release_reason=exc.reason,
                                retention_reserved=0,
                            )
                        else:
                            data["provision_spec"]["attempted_pairs"].extend(
                                [data["account_id"], spec_key(s)]
                                for s in data["provision_spec"]["fallback_specs"]
                            )
            return
        with self._shared_tx(inst, token=token) as (session, _, data, current):
            if data["state"] != "allocating" or not status.get("ready"):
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

    def _shared_ready(self, session, lease, data):
        service = self.instance_service
        policy = data["keepalive_policy"]
        if policy["started_at"] is None:
            policy["started_at"] = self.clock()
            if policy["max_minutes"]:
                policy["deadline_at"] = self.clock() + policy["max_minutes"] * 60
        data.update(state="retained_idle", hard_deadline_at=policy["deadline_at"])
        service._set(lease, dict(lease.data, **service.lease_policy(data)), state="idle", session=session)

    def _warm_targets(self, inst):
        models = {m["model_id"]: m for m in self._list("models", "owner") if m.get("enabled")}
        workflows = {}
        for row in self._list("workflows", "owner"):
            if row["state"] != "published" or row.get("model_id") not in models:
                continue
            if inst["provider"] == "colab" and (
                not row.get("review_approved") or row.get("smoke_test_kind") != "real"
            ):
                continue
            workflows.setdefault(row["workflow_key"], row)
        targets = []
        for key in inst["warmup"]["requested_workflows"]:
            row = workflows.get(key)
            manifest = (row or {}).get("manifest", {})
            profile = models[row["model_id"]].get("resource_profile") or {} if row else {}
            ok = row and spec_compatible_for_shared(
                inst, manifest.get("compute_spec"), dict(profile, workflow_key=key)
            )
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
        warm = inst["warmup"]
        eid = warm.get("execution_id")
        handle = lease["handle"]
        expired = self.clock() >= inst["keepalive_policy"]["boot_hard_deadline_at"]
        done = False
        with managed(self._executor(inst)) as executor:
            if not eid and not expired:
                targets = self._warm_targets(inst)
                if any(t["state"] == "pending" for t in targets):
                    eid = str(uuid.uuid4())
                    cache = self._model_cache(dict(inst, snapshot=dict(manifest={"weight_files": True})))
                    executor.start_warmup(handle, dict(targets=targets, drive_cache=cache), eid)
                    warm.update(execution_id=eid, state="warming", started_at=self.clock())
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
                    state="failed" if not count else "ready" if count == len(warm["items"]) else "partial",
                    execution_id=None,
                    completed_at=self.clock(),
                    progress=1,
                    current_workflow_key=None,
                )
        warm["next_poll"] = self.clock() + (0 if inst["provider"] == "mock" else 5)
        with self._shared_tx(inst, token=token) as (session, _, data, current):
            data["warmup"] = warm
            if (done or expired) and data["state"] == "warming":
                self._shared_ready(session, current, data)

    def _delete_shared(self, inst, lease, token, *, reclaimed=False):
        if lease and not reclaimed and (lease.get("handle") or lease.get("create_attempts")):
            handle = lease.get("handle") or self._intent_handle(inst, lease)
            with managed(self._provider(inst)) as provider:
                if hasattr(provider, "recover_handle"):
                    handle = provider.recover_handle(handle)
                if not handle or not provider.delete(handle):
                    raise InstanceConflict("delete pending")
        service = self.instance_service
        with self._shared_tx(inst, token=token) as (session, row, data, current):
            if row.current_job_id:
                raise InstanceConflict("instance in use")
            now = self.clock()
            service._shared_usage(session, row, data, now)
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
            if current:
                source = "keepalive_reclaimed" if reclaimed else "provider_delete"
                service._set(
                    current,
                    dict(current.data, remote_deleted=True, remote_delete_source=source, deleted_at=now),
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
            data["keepalive_policy"].update(last_ping_at=now, ping_failures=0)
            service._shared_usage(session, row, data, now)
            service._reserve_slice(data)
            service._set(
                current,
                dict(current.data, last_keepalive_at=now, **service.lease_policy(data)),
                session=session,
            )
        return "kept_alive"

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
                        and reason in {"budget_exhausted", "account_revoked"}
                    ):
                        service.enter_draining("owner", inst["id"], reason, inst.get("version", 0))
                        inst = self._get("instances", inst["id"], "owner")
                        state = inst["state"]
                if inst.get("current_job_id"):
                    active = self._get("jobs", inst["current_job_id"], inst.get("active_job_owner_id"))
                    if active and active["state"] not in TERMINAL_STATES:
                        continue
                    # Never reuse a VM after losing the execution association.
                    with self._shared_tx(inst) as (_, _, data, _):
                        data.update(
                            current_job_id=None,
                            active_job_owner_id=None,
                            state="quarantined",
                            dirty_state=True,
                            release_reason="lost_job",
                        )
                    continue
                if state == "requested" and boot:
                    self._new_shared_lease(inst)
                    inst = self._get("instances", inst["id"], "owner")
                    state = inst["state"]
                if state in IDLE:
                    last = policy.get("last_ping_at")
                    if interval is None or (last is not None and self.clock() - last < interval):
                        continue
                elif state == "warming" and (inst["warmup"].get("next_poll") or 0) > self.clock():
                    continue
                elif state not in RELEASE and (not boot or state not in {"allocating", "warming"}):
                    continue
                token = self._claim_shared_io(inst)
                lease = self._get("leases", inst["lease_id"], "owner") if inst.get("lease_id") else None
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
            except Exception as exc:
                if not isinstance(exc, InstanceConflict):
                    logging.getLogger(__name__).warning("shared operation failed: %s", type(exc).__name__)
                if token:
                    try:
                        with self._shared_tx(inst, token=token) as (_, _, data, _):
                            if data["state"] in IDLE:
                                data["keepalive_policy"]["ping_failures"] += 1
                            elif data["state"] in {"allocating", "warming"}:
                                data.update(
                                    state="releasing",
                                    release_reason="boot_failed",
                                    error_code=type(exc).__name__,
                                )
                    except InstanceConflict:
                        pass
        return counts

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
            ok, _, _ = self._reserve_budget(dict(candidate, budget_units=rate * runtime), None)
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
            try:
                with managed(self._executor(job)) as executor:
                    clean = executor.cancel_and_purge(self._lease_handle(lease), eid) is True
            except Exception:
                clean = False
        live = self._cleanup_still_current(job, job.get("attempt_id"))
        if not live or live.get("claim_token") != job.get("claim_token"):
            return self._get("jobs", job["id"], job["owner_id"])
        job = live
        if clean and eid and not remote:
            job = self._update("jobs", job["id"], {"purged_execution_id": eid}, job["owner_id"])
            handed = self._try_queue_handoff(job, lease)
            if handed:
                return handed
        with self.db_store.dispatch_lock() as acquired:
            if not acquired:
                return job
            inst = self._instance_call("complete", job, purged=clean, remote=remote)
            return self._finish_shared_job(job, inst["state"])
