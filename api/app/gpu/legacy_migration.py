"""Idempotent, local repair for pre-account GPU databases.

The repair is deliberately transport-free.  It only repairs missing identity
bindings and typed/JSON drift; it never exchanges credentials or copies token
contents into account/instance rows.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from typing import Any

from sqlalchemy import inspect, text

from . import TERMINAL_STATES

_LEGACY_NAMESPACE = uuid.NAMESPACE_URL
_LEGACY_ACCOUNT_PREFIX = "colab-gpu-studio:v0.2.0:legacy-account:"
_LEGACY_INSTANCE_PREFIX = "colab-gpu-studio:v0.2.0:legacy-instance:"
_GOOGLE_PURPOSES = {"colab", "drive"}
_IDENTITY_FIELDS = {
    "gpu_credentials": ("account_id",),
    "gpu_jobs": ("account_id", "instance_id"),
    "gpu_executions": ("account_id", "instance_id"),
    "gpu_leases": ("account_id", "instance_id"),
    "gpu_instances": ("account_id", "current_job_id"),
}
_UNSET = object()
_SharedRefs = set[tuple[str, str, str, str]]


def legacy_account_id(owner_id: str) -> str:
    return str(uuid.uuid5(_LEGACY_NAMESPACE, _LEGACY_ACCOUNT_PREFIX + owner_id))


def legacy_instance_id(owner_id: str, lease_id: str) -> str:
    return str(uuid.uuid5(_LEGACY_NAMESPACE, f"{_LEGACY_INSTANCE_PREFIX}{owner_id}:{lease_id}"))


def _json(value: Any) -> dict:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def _tables(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def _columns(bind, table: str) -> set[str]:
    if table not in _tables(bind):
        return set()
    return {column["name"] for column in inspect(bind).get_columns(table)}


def _rows(bind, table: str) -> list[dict]:
    if table not in _tables(bind):
        return []
    return [dict(row) for row in bind.execute(text(f"SELECT * FROM {table}")).mappings()]


def _identity_from_row(row: dict, field: str) -> str | None:
    typed = row.get(field, _UNSET)
    if typed not in (_UNSET, None, ""):
        return str(typed)
    value = _json(row.get("data")).get(field)
    return str(value) if value not in (None, "") else None


def _is_registered_multi_user(bind, owner_id: str | None) -> bool:
    if not owner_id or "users" not in _tables(bind):
        return False
    return (
        bind.execute(text("SELECT id FROM users WHERE id=:id"), {"id": owner_id}).first()
        is not None
    )


def _owner_account(bind, account_id: str | None, owner_id: str | None, *, allow_pool: bool = False) -> str | None:
    if not account_id or not owner_id or "gpu_accounts" not in _tables(bind):
        return None
    row = bind.execute(
        text("SELECT id, owner_id FROM gpu_accounts WHERE id=:id"), {"id": account_id}
    ).mappings().first()
    if row is None:
        return None
    if row["owner_id"] != owner_id:
        if allow_pool and row["owner_id"] == "owner" and _is_registered_multi_user(bind, owner_id):
            return str(row["id"])
        raise ValueError("legacy account owner mismatch")
    return str(row["id"])


def _owner_instance(bind, instance_id: str | None, owner_id: str | None) -> str | None:
    if not instance_id or not owner_id or "gpu_instances" not in _tables(bind):
        return None
    row = bind.execute(
        text("SELECT id, owner_id FROM gpu_instances WHERE id=:id"), {"id": instance_id}
    ).mappings().first()
    if row is None:
        return None
    if row["owner_id"] != owner_id:
        raise ValueError("legacy instance owner mismatch")
    return str(row["id"])


def _owned_row(bind, table, key, owner):
    if not isinstance(key, str) or not key:
        return {}
    return bind.execute(
        text(f"SELECT * FROM {table} WHERE id=:id AND owner_id=:owner"), {"id": key, "owner": owner}
    ).mappings().first() or {}


def _matches(row, data, field, expected):
    """Allow one missing copy, never two different identities."""
    typed, stored = row.get(field), data.get(field)
    return expected in (typed, stored) and all(v in (None, "", expected) for v in (typed, stored))


def _closed_segment(bind, job, data, instance_id, account_id):
    # _complete_shared commits this independent owner record when it unbinds,
    # even on cancellation before prepare_execution. Keep its key in sync with
    # InstanceService._shared_usage.
    attempt = data.get("execution_id") or data.get("attempt_id") or data.get("started_epoch")
    key = f"shared-job:{instance_id}:{job['id']}:{attempt}"
    if "gpu_instance_usage_segments" not in _tables(bind):
        return False
    segment = _owned_row(
        bind, "gpu_instance_usage_segments", str(uuid.uuid5(uuid.NAMESPACE_URL, key)), job["owner_id"]
    )
    usage = _json(segment.get("data"))
    return (
        segment.get("state") == "closed" and usage.get("segment_kind") == "shared_job"
        and usage.get("segment_key") == key and usage.get("job_id") == job["id"]
        and usage.get("execution_id") == data.get("execution_id")
        and _matches(segment, usage, "instance_id", instance_id)
        and _matches(segment, usage, "account_id", account_id)
    )


def _execution_matches(state, execution_state):
    # prepare_execution writes "starting" during loading; cleanup leaves the
    # execution at its last phase until transition_job commits both outcomes.
    if state == "loading":
        return execution_state == "starting"
    if state in {"cleaning_up", "cleanup_pending"}:
        return execution_state in {"starting", "running", "uploading"}
    return state in TERMINAL_STATES | {"running", "uploading"} and execution_state == state


def _active_binding(instance, inst, lease, binding, jid, owner):
    handle = binding.get("handle")
    return (
        instance["state"] in {"busy", "draining", "releasing"}
        and not inst.get("runtime_deleted")
        and inst.get("current_job_id") in (None, "", jid) and inst.get("active_job_owner_id") == owner
        and lease["state"] == "active" and not binding.get("remote_deleted")
        and binding.get("owner_job_id") == jid and binding.get("current_job_id") == jid
        and binding.get("active_job_owner_id") == owner and isinstance(handle, dict)
        and handle.get("owner_id") == "owner" and handle.get("owner_job_id") == jid
        and handle.get("job_id") == jid
        and all(binding.get(k) and handle.get(k) == binding[k] for k in ("runtime_id", "request_id"))
    )


def _shared_refs(bind, job, data, *, previous=False) -> _SharedRefs:
    """Prove exact cross-owner edges before typed/JSON repair can hide conflicts."""
    owner, jid = job["owner_id"], job["id"]
    if (not owner or owner == "owner" or data.get("shared_instance") is not True
            or data.get("shared_instance_owner_id") != "owner" or data.get("billing_kind") != "shared_job"):
        return set()
    source = {} if previous else job
    iid = source.get("instance_id") or data.get("instance_id")
    aid = source.get("account_id") or data.get("account_id")
    if (not iid or not aid or not _matches(source, data, "instance_id", iid)
            or not _matches(source, data, "account_id", aid) or not _is_registered_multi_user(bind, owner)):
        return set()
    instance = _owned_row(bind, "gpu_instances", iid, "owner")
    inst = _json(instance.get("data"))
    if (inst.get("is_shared") is not True or inst.get("shared_mode") != "keepalive"
            or inst.get("shared_created_by") != "owner" or not _matches(instance, inst, "account_id", aid)):
        return set()
    account = _owned_row(bind, "gpu_accounts", aid, "owner")
    lid = inst.get("lease_id")
    lease = _owned_row(bind, "gpu_leases", lid, "owner")
    binding = _json(lease.get("data"))
    if (not account or _json(account["data"]).get("account_id", aid) != aid
            or binding.get("shared_keepalive") is not True or binding.get("instance_bound") is not True
            or binding.get("provider") != inst.get("provider")
            or (instance["state"] == "deleted") != (lease["state"] == "deleted")
            or any(not binding.get(k) or data.get(k) not in (None, binding[k]) for k in ("runtime_id", "request_id"))
            or not _matches(lease, binding, "instance_id", iid)
            or not _matches(lease, binding, "account_id", aid)):
        return set()

    state = data.get("state") if previous else job["state"]
    eid = data.get("execution_id")
    refs = set()
    if eid is not None:
        execution = _owned_row(bind, "gpu_executions", eid, owner)
        attempt = _json(execution.get("data"))
        if (attempt.get("job_id") != jid or attempt.get("lease_id") != lid or attempt.get("worker_session_id") != lid
                or execution.get("project_id") != job.get("project_id")
                or not _matches(execution, attempt, "instance_id", iid)
                or not _matches(execution, attempt, "account_id", aid)
                or not _execution_matches(state, execution.get("state"))):
            return set()
        refs.add(("gpu_executions", eid, owner, iid))
    if not previous and instance.get("current_job_id") == jid:
        if data.get("lease_id") != lid or not _active_binding(instance, inst, lease, binding, jid, owner):
            return set()
        if not eid and state not in {
            "queued", "validating", "waiting_for_capacity", "allocating", "preparing", "loading",
            "cleaning_up", "cleanup_pending", "cancelled", "failed",
        }:
            return set()
        refs.add(("gpu_instances", iid, "owner", jid))
    else:
        # The same lease may already serve another member or a newer attempt.
        if not _closed_segment(bind, job, data, iid, aid):
            return set()
        if previous:
            # retry_attempt keeps the old execution but replaces the live job identity.
            return refs if state in {"failed", "cancelled"} and data.get("lease_id") is None else set()
        if jid in (inst.get("current_job_id"), binding.get("current_job_id"), binding.get("owner_job_id")):
            return set()
        if state in TERMINAL_STATES:
            if data.get("lease_id") is not None or (not eid and state == "completed"):
                return set()
        elif state not in {"cleaning_up", "cleanup_pending"} or data.get("lease_id") != lid:
            return set()
    refs.add(("gpu_jobs", jid, owner, iid))
    return refs


def _legacy_lease(row: dict) -> bool:
    """Recognize the old lease shape, not a freshly-created modern lease."""
    payload = _json(row.get("data"))
    return bool(
        (payload.get("owner_job_id") or payload.get("current_job_id"))
        and not payload.get("request_id")
        and payload.get("created_epoch") is None
    )


def _legacy_owner_needs_default(bind) -> dict[str, bool]:
    needs: dict[str, bool] = defaultdict(bool)
    for row in _rows(bind, "gpu_credentials"):
        payload = _json(row.get("data"))
        if (
            row.get("owner_id") not in (None, "")
            and payload.get("provider", "google") == "google"
            and payload.get("purpose") in _GOOGLE_PURPOSES
            and _identity_from_row(row, "account_id") is None
        ):
            needs[row["owner_id"]] = True
    for row in _rows(bind, "gpu_leases"):
        if (
            row.get("owner_id") not in (None, "")
            and _legacy_lease(row)
            and _identity_from_row(row, "account_id") is None
            and _identity_from_row(row, "instance_id") is None
        ):
            needs[row["owner_id"]] = True
    return needs


def _default_accounts(bind, legacy_rows: dict[str, bool]) -> dict[str, str]:
    if "gpu_accounts" not in _tables(bind):
        return {}
    accounts: dict[str, str] = {}
    for owner_id, needed in sorted(legacy_rows.items()):
        if not needed or owner_id in (None, ""):
            continue
        account_id = legacy_account_id(owner_id)
        payload = json.dumps(
            {
                "account_id": account_id,
                "alias": "Google账号",
                "enabled": True,
                "allow_allocation": False,
                "projects": [],
                "workflows": [],
                "budget": {},
                "strategy": "manual",
                "legacy_default": True,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        # This is valid on both supported server dialects.  Do not catch an
        # IntegrityError: on PostgreSQL that would leave the outer transaction
        # aborted and make subsequent repair statements unsafe.
        bind.execute(
            text(
                "INSERT INTO gpu_accounts "
                "(id, owner_id, project_id, state, version, data, created_at, updated_at) "
                "VALUES (:id, :owner_id, NULL, 'connected', 0, :data, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {"id": account_id, "owner_id": owner_id, "data": payload},
        )
        actual = bind.execute(
            text("SELECT id, owner_id FROM gpu_accounts WHERE id=:id"), {"id": account_id}
        ).mappings().one()
        if actual["owner_id"] != owner_id:
            raise ValueError("legacy default account owner mismatch")
        accounts[owner_id] = account_id
    return accounts


def _sync_row(bind, table: str, row: dict, *, shared=(), **values: object) -> dict:
    """Synchronize only changed identity fields; never rewrite modern rows."""
    columns = _columns(bind, table)
    original_payload = _json(row.get("data"))
    payload = dict(original_payload)
    updates: dict[str, object] = {}
    for field, value in values.items():
        if field not in columns or value is _UNSET:
            continue
        _validate_identity_owner(bind, table, row, field, value, shared)
        if value is None:
            if row.get(field, _UNSET) not in (_UNSET, None):
                updates[field] = None
            if field in payload:
                payload.pop(field)
        else:
            text_value = str(value)
            if row.get(field, _UNSET) != text_value:
                updates[field] = text_value
            if payload.get(field) != text_value:
                payload[field] = text_value
    if "data" in columns and payload != original_payload:
        updates["data"] = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if not updates:
        return row
    assignments = ", ".join(f"{field}=:{field}" for field in updates)
    bind.execute(
        text(f"UPDATE {table} SET {assignments} WHERE id=:__id"),
        {**updates, "__id": row["id"]},
    )
    row.update(updates)
    row["data"] = updates.get("data", row.get("data"))
    return row


def _same_owner_job(bind, owner_id: str, job_id: str | None) -> bool:
    if not job_id or "gpu_jobs" not in _tables(bind):
        return False
    return (
        bind.execute(
            text("SELECT id FROM gpu_jobs WHERE id=:id AND owner_id=:owner"),
            {"id": job_id, "owner": owner_id},
        ).first()
        is not None
    )


def _instance_for_job(bind, owner_id: str, job_id: str) -> str | None:
    row = bind.execute(
        text(
            "SELECT id, owner_id FROM gpu_instances "
            "WHERE owner_id=:owner AND current_job_id=:job LIMIT 1"
        ),
        {"owner": owner_id, "job": job_id},
    ).mappings().first()
    if row is None:
        return None
    if row["owner_id"] != owner_id:
        raise ValueError("legacy instance owner mismatch")
    return str(row["id"])


def _owner_job(bind, job_id: str | None, owner_id: str | None) -> str | None:
    if not job_id or not owner_id or "gpu_jobs" not in _tables(bind):
        return None
    row = bind.execute(
        text("SELECT id, owner_id FROM gpu_jobs WHERE id=:id"), {"id": job_id}
    ).mappings().first()
    if row is None:
        return None
    if row["owner_id"] != owner_id:
        raise ValueError("legacy job owner mismatch")
    return str(row["id"])


def _validate_identity_owner(bind, table, row, field, value, shared) -> str | None:
    owner_id = row.get("owner_id")
    if value in (None, "") or owner_id in (None, ""):
        return
    if field == "account_id":
        allow_pool = table in {"gpu_jobs", "gpu_executions", "gpu_leases", "gpu_instances"}
        return _owner_account(bind, str(value), owner_id, allow_pool=allow_pool)
    if (table, row["id"], owner_id, str(value)) in shared:
        return str(value)
    validators = {
        "instance_id": _owner_instance,
        "current_job_id": _owner_job,
    }
    return validators[field](bind, str(value), owner_id)


def _repair_typed_json_drift(bind, table: str, shared: _SharedRefs) -> None:
    for row in _rows(bind, table):
        values: dict[str, object] = {}
        payload = _json(row.get("data"))
        if table == "gpu_jobs":
            shared.update(_shared_refs(bind, row, payload))
            history = payload.get("attempt_history")
            for previous in history if isinstance(history, list) else []:
                if isinstance(previous, dict) and previous.get("execution_id"):
                    shared.update(_shared_refs(bind, row, previous, previous=True))
        for field in _IDENTITY_FIELDS[table]:
            if field not in row:
                continue
            typed = row.get(field)
            json_value = payload.get(field)
            _validate_identity_owner(bind, table, row, field, typed, shared)
            _validate_identity_owner(bind, table, row, field, json_value, shared)
            if typed not in (None, ""):
                if str(json_value) != str(typed):
                    values[field] = typed
            elif json_value not in (None, ""):
                # A NULL current_job_id is an explicit unbind.  For the other
                # identity columns the old JSON value is the only binding.
                values[field] = None if field == "current_job_id" else json_value
        if values:
            _sync_row(bind, table, row, shared=shared, **values)


def repair_legacy_identity(bind) -> None:
    """Backfill only legacy/missing bindings and keep ownership isolated."""
    if "gpu_accounts" not in _tables(bind):
        return

    accounts = _default_accounts(bind, _legacy_owner_needs_default(bind))
    # Validate both representations before any legacy pass can overwrite JSON
    # with a typed value from the same row.
    shared: _SharedRefs = set()
    for table in ("gpu_credentials", "gpu_jobs", "gpu_executions", "gpu_leases", "gpu_instances"):
        _repair_typed_json_drift(bind, table, shared)
    credential_rows = _rows(bind, "gpu_credentials")
    job_rows = _rows(bind, "gpu_jobs")
    lease_rows = _rows(bind, "gpu_leases")
    execution_rows = _rows(bind, "gpu_executions")
    jobs_by_owner: dict[str, set[str]] = defaultdict(set)
    for row in job_rows:
        if row.get("owner_id") not in (None, ""):
            jobs_by_owner[row["owner_id"]].add(row["id"])

    for row in credential_rows:
        payload = _json(row.get("data"))
        if payload.get("provider", "google") != "google" or payload.get("purpose") not in _GOOGLE_PURPOSES:
            continue
        owner = row.get("owner_id")
        raw_account = _identity_from_row(row, "account_id")
        account_id = _owner_account(bind, raw_account, owner) or accounts.get(owner)
        if account_id:
            _sync_row(bind, "gpu_credentials", row, account_id=account_id)

    lease_to_instance: dict[tuple[str, str], str] = {}
    lease_account: dict[tuple[str, str], str | None] = {}
    job_to_instance: dict[tuple[str, str], str] = {}

    for row in lease_rows:
        owner = row.get("owner_id")
        lease_id = row["id"]
        if owner in (None, ""):
            continue
        payload = _json(row.get("data"))
        legacy = _legacy_lease(row)
        raw_account = _identity_from_row(row, "account_id")
        raw_instance = _identity_from_row(row, "instance_id")
        account_id = _owner_account(bind, raw_account, owner, allow_pool=True) if raw_account else accounts.get(owner)
        legacy_job_id = payload.get("owner_job_id") or payload.get("current_job_id")

        # A new lease is intentionally left alone until InstanceService binds it.
        if not legacy and raw_account is None and raw_instance is None:
            continue
        if account_id is None and not legacy:
            continue

        instance_id = _owner_instance(bind, raw_instance, owner) if raw_instance else None
        if instance_id is None and legacy:
            if legacy_job_id and _same_owner_job(bind, owner, legacy_job_id):
                instance_id = job_to_instance.get((owner, legacy_job_id)) or _instance_for_job(bind, owner, legacy_job_id)
            if instance_id is None:
                instance_id = legacy_instance_id(owner, lease_id)

        existing = None
        if instance_id:
            existing = bind.execute(
                text(
                    "SELECT id, owner_id, state, data, account_id, current_job_id "
                    "FROM gpu_instances WHERE id=:id"
                ),
                {"id": instance_id},
            ).mappings().first()
            if existing is not None and existing["owner_id"] != owner:
                raise ValueError("legacy instance owner mismatch")

        current_job_id = None
        if existing is not None:
            # The typed NULL is authoritative for an already-upgraded instance:
            # an explicit unbind must never be reconstructed from stale lease JSON.
            current_job_id = existing["current_job_id"]
            existing_account = _identity_from_row(dict(existing), "account_id")
            if existing_account:
                account_id = _owner_account(bind, existing_account, owner, allow_pool=True) or account_id
            instance_values: dict[str, object] = {}
            if account_id:
                instance_values["account_id"] = account_id
            if current_job_id is not None:
                instance_values["current_job_id"] = current_job_id
            if instance_values:
                _sync_row(bind, "gpu_instances", dict(existing), shared=shared, **instance_values)
        elif instance_id is not None and legacy:
            if legacy_job_id and _same_owner_job(bind, owner, legacy_job_id):
                current_job_id = None if row.get("state") == "deleted" else legacy_job_id
            if current_job_id:
                occupied = _instance_for_job(bind, owner, current_job_id)
                if occupied and occupied != instance_id:
                    instance_id = occupied
                    existing = bind.execute(
                        text(
                            "SELECT id, owner_id, state, data, account_id, current_job_id "
                            "FROM gpu_instances WHERE id=:id"
                        ),
                        {"id": instance_id},
                    ).mappings().one()
                else:
                    existing = None
            if existing is None:
                safe_data = {
                    "legacy_lease_id": lease_id,
                    "legacy_owner_job_id": legacy_job_id,
                }
                if account_id:
                    safe_data["account_id"] = account_id
                if current_job_id:
                    safe_data["current_job_id"] = current_job_id
                bind.execute(
                    text(
                        "INSERT INTO gpu_instances "
                        "(id, owner_id, project_id, state, version, data, created_at, updated_at, account_id, current_job_id) "
                        "VALUES (:id, :owner_id, NULL, :state, 0, :data, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, :account_id, :current_job_id)"
                    ),
                    {
                        "id": instance_id,
                        "owner_id": owner,
                        "state": "deleted" if row.get("state") == "deleted" else "unknown",
                        "data": json.dumps(safe_data, ensure_ascii=False, separators=(",", ":")),
                        "account_id": account_id,
                        "current_job_id": current_job_id,
                    },
                )

        if account_id and instance_id:
            _sync_row(bind, "gpu_leases", row, account_id=account_id, instance_id=instance_id)
            lease_to_instance[(owner, lease_id)] = instance_id
            lease_account[(owner, lease_id)] = account_id
            if legacy_job_id and _same_owner_job(bind, owner, legacy_job_id):
                job_to_instance.setdefault((owner, legacy_job_id), instance_id)

    for row in job_rows:
        owner = row.get("owner_id")
        if owner in (None, ""):
            continue
        payload = _json(row.get("data"))
        lease_key = (owner, payload.get("lease_id")) if payload.get("lease_id") else None
        raw_instance = _identity_from_row(row, "instance_id")
        instance_id = _validate_identity_owner(bind, "gpu_jobs", row, "instance_id", raw_instance, shared)
        if instance_id is None and lease_key:
            instance_id = lease_to_instance.get(lease_key)
        if instance_id is None:
            instance_id = job_to_instance.get((owner, row["id"]))
        raw_account = _identity_from_row(row, "account_id")
        account_id = _owner_account(bind, raw_account, owner, allow_pool=True) if raw_account else None
        if account_id is None and lease_key:
            account_id = lease_account.get(lease_key)
        if account_id is None:
            account_id = accounts.get(owner)
        values = {}
        if account_id:
            values["account_id"] = account_id
        if instance_id:
            values["instance_id"] = instance_id
        if values:
            _sync_row(bind, "gpu_jobs", row, shared=shared, **values)

    for row in execution_rows:
        owner = row.get("owner_id")
        if owner in (None, ""):
            continue
        payload = _json(row.get("data"))
        lease_key = (owner, payload.get("lease_id")) if payload.get("lease_id") else None
        raw_instance = _identity_from_row(row, "instance_id")
        instance_id = _validate_identity_owner(bind, "gpu_executions", row, "instance_id", raw_instance, shared)
        if instance_id is None and lease_key:
            instance_id = lease_to_instance.get(lease_key)
        if instance_id is None and payload.get("job_id"):
            instance_id = job_to_instance.get((owner, payload["job_id"]))
        raw_account = _identity_from_row(row, "account_id")
        account_id = _owner_account(bind, raw_account, owner, allow_pool=True) if raw_account else None
        if account_id is None and lease_key:
            account_id = lease_account.get(lease_key)
        if account_id is None:
            account_id = accounts.get(owner)
        values = {}
        if account_id:
            values["account_id"] = account_id
        if instance_id:
            values["instance_id"] = instance_id
        if values:
            _sync_row(bind, "gpu_executions", row, shared=shared, **values)

def upgrade_legacy_identity(bind) -> None:
    repair_legacy_identity(bind)
