"""Independent GPU repository backed by app.db; no Atelier imports."""

from __future__ import annotations

import copy
import threading
import time
import uuid
import weakref
from collections.abc import Collection, Mapping
from contextlib import nullcontext
from dataclasses import dataclass

from sqlalchemy import (
    JSON,
    String,
    UniqueConstraint,
    cast,
    delete,
    func,
    inspect,
    literal_column,
    select,
    text,
    type_coerce,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Mapped, mapped_column, with_expression

from app import db as db_module
from app.common import APIError
from app.db import AssetRow, Base, CommonMixin, Store, utc_isoformat, utcnow

from . import TERMINAL_STATES
from .inputs import compact_input_files, restore_input_files, validate_input_asset
from .manifest import digest


class GpuModelRow(CommonMixin, Base):
    __tablename__ = "gpu_models"


class GpuWorkflowRow(CommonMixin, Base):
    __tablename__ = "gpu_workflows"
    workflow_key: Mapped[str] = mapped_column(String(255), nullable=False)
    # Stored as text so both legacy integer versions and semver versions have
    # one database identity.  _row converts digit-only legacy values back to int.
    workflow_version: Mapped[str] = mapped_column(String(64), nullable=False)
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "workflow_key", "workflow_version", name="uq_gpu_workflows_owner_key_version"
        ),
    )


class GpuJobRow(CommonMixin, Base):
    __tablename__ = "gpu_jobs"
    account_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    instance_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    body_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    __table_args__ = (UniqueConstraint("owner_id", "idempotency_key", name="uq_gpu_jobs_owner_idempotency"),)


@dataclass(frozen=True)
class _RetryInputs:
    job_id: str
    owner_id: str
    project_id: str | None
    version: int
    files: list[dict] | None
    assets: dict[str, dict]


class GpuBatchRow(CommonMixin, Base):
    __tablename__ = "gpu_batches"
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    body_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    __table_args__ = (UniqueConstraint("owner_id", "idempotency_key", name="uq_gpu_batches_owner_key"),)


class GpuExecutionRow(CommonMixin, Base):
    __tablename__ = "gpu_executions"
    account_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    instance_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)


class GpuLeaseRow(CommonMixin, Base):
    __tablename__ = "gpu_leases"
    account_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    instance_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)


class GpuEventRow(CommonMixin, Base):
    __tablename__ = "gpu_events"


class GpuPresetRow(CommonMixin, Base):
    __tablename__ = "gpu_presets"


class GpuUsageRow(CommonMixin, Base):
    __tablename__ = "gpu_usage"


class GpuFileRow(CommonMixin, Base):
    __tablename__ = "gpu_files"


class GpuCredentialRow(CommonMixin, Base):
    __tablename__ = "gpu_credentials"
    account_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)


class GpuAccountRow(CommonMixin, Base):
    __tablename__ = "gpu_accounts"


class GpuInstanceRow(CommonMixin, Base):
    __tablename__ = "gpu_instances"
    account_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    current_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    __table_args__ = (
        UniqueConstraint("owner_id", "current_job_id", name="uq_gpu_instances_owner_current_job"),
    )


class GpuInstanceUsageSegmentRow(CommonMixin, Base):
    __tablename__ = "gpu_instance_usage_segments"
    account_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    instance_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)


class GpuAllocationCursorRow(CommonMixin, Base):
    __tablename__ = "gpu_allocation_cursors"
    account_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)


class GpuOperationRow(CommonMixin, Base):
    __tablename__ = "gpu_operations"
    account_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    instance_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)


_GPU_MODELS = {
    "batches": GpuBatchRow,
    "executions": GpuExecutionRow,
    "models": GpuModelRow,
    "workflows": GpuWorkflowRow,
    "jobs": GpuJobRow,
    "leases": GpuLeaseRow,
    "events": GpuEventRow,
    "presets": GpuPresetRow,
    "usage": GpuUsageRow,
    "files": GpuFileRow,
    "credentials": GpuCredentialRow,
    "accounts": GpuAccountRow,
    "instances": GpuInstanceRow,
    "instance_usage_segments": GpuInstanceUsageSegmentRow,
    "allocation_cursors": GpuAllocationCursorRow,
    "operations": GpuOperationRow,
}
_GPU_TABLES = [model.__table__ for model in _GPU_MODELS.values()]
for _kind, _model in _GPU_MODELS.items():
    db_module.MODELS.setdefault("gpu_" + _kind, _model)


_SCHEMA_LOCK = threading.Lock()
_ENSURED_ENGINES: weakref.WeakKeyDictionary[object, bool] = weakref.WeakKeyDictionary()


def ensure_schema(store: Store) -> None:
    if _ENSURED_ENGINES.get(store.engine):
        return
    with _SCHEMA_LOCK:
        if _ENSURED_ENGINES.get(store.engine):
            return
        lock_path = store._sqlite_dispatch_lock_path()
        if lock_path is not None:
            from app.filelocks import file_lock

            schema_lock = lock_path.with_name(lock_path.name.replace(".dispatch.lock", ".schema.lock"))
            with schema_lock.open("a+") as handle, file_lock(handle):
                _ensure_schema_once(store)
        else:
            _ensure_schema_once(store)
        _ENSURED_ENGINES[store.engine] = True


def _job_id_sql(dialect):
    # A bound JSON path cannot match a SQLite expression index.
    return "(data ->> 'job_id')" if dialect == "postgresql" else "json_extract(data, '$.job_id')"


def _project_jobs(stmt, fields):
    """Select named fields without loading historical graphs or base64 outputs."""
    columns = [GpuJobRow.id, GpuJobRow.owner_id, GpuJobRow.state]
    for field in fields:
        path = tuple(field.split("."))
        column = GpuJobRow.data[path]
        if path[-1] in {"workflow_smoke", "smoke_accepted", "atelier_exported"}:
            column = column.as_boolean()
        columns.append(column.label(field))
    return stmt.with_only_columns(*columns)


def _ensure_schema_once(store: Store) -> None:
    for attempt in range(6):
        try:
            with store.db_lock():
                Base.metadata.create_all(store.engine, tables=_GPU_TABLES, checkfirst=True)
                # create_all does not migrate a database made by an older
                # build.  Add the two identity columns and the unique index
                # idempotently before any workflow can be written.
                columns = {column["name"] for column in inspect(store.engine).get_columns("gpu_workflows")}
                with store.engine.begin() as connection:
                    if "workflow_key" not in columns:
                        connection.execute(
                            text("ALTER TABLE gpu_workflows ADD COLUMN workflow_key VARCHAR(255)")
                        )
                    if "workflow_version" not in columns:
                        connection.execute(
                            text("ALTER TABLE gpu_workflows ADD COLUMN workflow_version VARCHAR(64)")
                        )
                    if store.engine.dialect.name in {"sqlite", "postgresql"}:
                        connection.execute(
                            text(
                                "CREATE UNIQUE INDEX IF NOT EXISTS uq_gpu_workflows_owner_key_version ON gpu_workflows (owner_id, workflow_key, workflow_version)"
                            )
                        )
                        job_id = _job_id_sql(store.engine.dialect.name)
                        for table in ("gpu_events", "gpu_executions"):
                            connection.execute(text(
                                f"CREATE INDEX IF NOT EXISTS ix_{table}_owner_job ON {table} (owner_id, {job_id})"
                            ))
                    for table, column_specs in {
                        "gpu_jobs": {"account_id": "VARCHAR(64)", "instance_id": "VARCHAR(64)"},
                        "gpu_executions": {"account_id": "VARCHAR(64)", "instance_id": "VARCHAR(64)"},
                        "gpu_leases": {"account_id": "VARCHAR(64)", "instance_id": "VARCHAR(64)"},
                        "gpu_credentials": {"account_id": "VARCHAR(64)"},
                    }.items():
                        existing = {column["name"] for column in inspect(store.engine).get_columns(table)}
                        for column, column_type in column_specs.items():
                            if column not in existing:
                                connection.execute(
                                    text(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")
                                )
                        for column in column_specs:
                            connection.execute(
                                text(
                                    f"CREATE INDEX IF NOT EXISTS ix_{table}_{column}_v020 "
                                    f"ON {table} ({column})"
                                )
                            )
                    connection.execute(
                        text(
                            "CREATE UNIQUE INDEX IF NOT EXISTS uq_gpu_instances_owner_current_job "
                            "ON gpu_instances (owner_id, current_job_id)"
                        )
                    )
                    # DDL alone cannot reconstruct the v0.2 identity graph.
                    # Keep startup safe and local: this helper only repairs
                    # owner/account/instance identity metadata and never calls
                    # OAuth, Colab, or Drive.
                    from .legacy_migration import upgrade_legacy_identity

                    upgrade_legacy_identity(connection)
            return
        except OperationalError:
            if attempt == 5:
                raise
            time.sleep(0.03 * (attempt + 1))


def retarget_handle(handle, job_id):
    """Return the runtime handle re-owned by job_id (providers check handle ownership against the lease owner)."""
    return {**handle, 'job_id': job_id, 'owner_job_id': job_id}


class Repository:
    _CLEANUP_CLAIM_TTL_SECONDS = 300.0
    _CLEANUP_RETRY_BASE_SECONDS = 2.0
    _CLEANUP_RETRY_MAX_SECONDS = 300.0

    def __init__(self, store: Store):
        self.store = store
        ensure_schema(store)

    def dispatch_lock(self):
        """Expose the Store's cross-process tick lock to scheduler callers."""
        return self.store.dispatch_lock()

    @staticmethod
    def _model(kind):
        try:
            return _GPU_MODELS[kind]
        except KeyError as exc:
            raise ValueError(f"未知GPU实体类型: {kind}") from exc

    @staticmethod
    def _row(row):
        if row is None:
            return None
        reserved = {"id", "owner_id", "project_id", "state", "version", "created_at", "updated_at"}
        result = {
            "id": row.id,
            "owner_id": row.owner_id,
            "project_id": row.project_id,
            "created_at": utc_isoformat(row.created_at),
            "updated_at": utc_isoformat(row.updated_at),
        }
        result.update({k: copy.deepcopy(v) for k, v in (row.data or {}).items() if k not in reserved})
        # v0.2 stores identity in typed columns as well as JSON.  Old rows may
        # have only the typed value after Alembic 0003; expose and reconcile it
        # at the repository boundary instead of silently dropping ownership.
        for field in ("account_id", "instance_id", "current_job_id"):
            if hasattr(row, field):
                value = getattr(row, field)
                if value is not None:
                    result[field] = copy.deepcopy(value)
        if isinstance(row, GpuWorkflowRow):
            workflow_version = row.workflow_version
            if isinstance(workflow_version, str) and workflow_version.isdigit():
                workflow_version = int(workflow_version)
            result["workflow_key"] = row.workflow_key
            result["workflow_version"] = workflow_version
        if row.state is not None:
            result["state"] = row.state
        if row.version:
            result["version"] = row.version
        if isinstance(row, GpuJobRow):
            result.update(idempotency_key=row.idempotency_key, body_hash=row.body_hash)
        return result

    def create(self, kind, owner_id, data, project_id=None, record_id=None):
        model = self._model(kind)
        payload = copy.deepcopy(dict(data))
        rid = record_id or str(uuid.uuid4())
        effective_project = project_id if project_id is not None else payload.get("project_id")
        workflow_key = workflow_version = None
        if kind == "workflows":
            workflow_key = payload.get("workflow_key")
            workflow_version = payload.get("workflow_version")
            if not isinstance(workflow_key, str) or not workflow_key:
                raise ValueError("workflow_key必填")
            if not (
                (
                    isinstance(workflow_version, int)
                    and not isinstance(workflow_version, bool)
                    and workflow_version > 0
                )
                or (isinstance(workflow_version, str) and workflow_version)
            ):
                raise ValueError("workflow_version格式无效")
        if kind == "files" and effective_project is None:
            storage_key = payload.get("storage_key")
            parts = storage_key.split("/") if isinstance(storage_key, str) else []
            if len(parts) >= 2 and parts[0] == "gpu":
                source_job = self.get("jobs", parts[1], owner_id)
                effective_project = source_job.get("project_id") if source_job else None
        kwargs = {
            "id": rid,
            "owner_id": owner_id,
            "project_id": effective_project,
            "state": payload.get("state"),
            "data": payload,
            "version": 0,
            "created_at": utcnow(),
            "updated_at": utcnow(),
        }
        for field in ("account_id", "instance_id", "current_job_id"):
            if hasattr(model, field) and field in payload:
                kwargs[field] = payload[field]
        if model is GpuWorkflowRow:
            kwargs.update(workflow_key=workflow_key, workflow_version=str(workflow_version))
        if model is GpuJobRow:
            if payload.get("state") in TERMINAL_STATES:
                compact_input_files(payload.get("snapshot"))
            key = payload.get("idempotency_key") or f"__direct__:{rid}"
            kwargs.update(
                idempotency_key=key,
                body_hash=payload.get("body_hash") or digest(payload.get("request_body", payload)),
            )
        try:
            with self.store.db_lock(), self.store.Session.begin() as session:
                row = model(**kwargs)
                session.add(row)
                session.flush()
                return self._row(row)
        except IntegrityError as exc:
            raise ValueError("GPU记录已存在或违反唯一约束") from exc

    def get(self, kind, id, owner_id=None):
        model = self._model(kind)
        with self.store.db_lock(), self.store.Session() as session:
            stmt = select(model).where(model.id == id)
            if owner_id is not None:
                stmt = stmt.where(model.owner_id == owner_id)
            return self._row(session.scalar(stmt))

    def _light_jobs(self, stmt):
        # Project before ORM deserialization. Never materialize historical workflow graphs.
        if self.store.engine.dialect.name == "postgresql":
            data = cast(GpuJobRow.data, JSONB).op("-")("snapshot").op("-")("request_body")
        else:
            data = type_coerce(func.json_remove(GpuJobRow.data, "$.snapshot", "$.request_body"), JSON)
        return stmt.options(with_expression(GpuJobRow.data, data))

    @staticmethod
    def _related_jobs(instance_id, current_job_id, owner_job_id):
        return select(GpuJobRow).where(
            GpuJobRow.id.in_([current_job_id, owner_job_id])
            | (GpuJobRow.instance_id == instance_id)
            | (GpuJobRow.data["instance_id"].as_string() == instance_id)
        )

    def related_jobs(self, instance_id, current_job_id, owner_job_id):
        """Include legacy JSON-only bindings and cross-owner conflicts for orphan checks."""
        with self.store.db_lock(), self.store.Session() as session:
            stmt = self._related_jobs(instance_id, current_job_id, owner_job_id)
            return [self._row(row) for row in session.scalars(self._light_jobs(stmt))]

    def list(
        self, kind, owner_id=None, project_id=None, *,
        states: Collection[str] | None = None,
        include_snapshot: bool = True,
        job_ids: Collection[str] | None = None,
        snapshot_fields: Collection[str] = (),
        job_fields: Collection[str] = (),
    ):
        """job_fields projects only identity, state and the requested dotted JSON paths."""
        model = self._model(kind)
        with self.store.db_lock(), self.store.Session() as session:
            stmt = select(model).order_by(model.created_at.desc())
            if owner_id is not None:
                stmt = stmt.where(model.owner_id == owner_id)
            if project_id is not None:
                stmt = stmt.where(model.project_id == project_id)
            if states is not None:
                stmt = stmt.where(model.state.in_(states))
            if model is GpuJobRow and job_ids is not None:
                stmt = stmt.where(model.id.in_(job_ids))
            elif model in (GpuEventRow, GpuExecutionRow) and job_ids is not None:
                job_id = literal_column(_job_id_sql(self.store.engine.dialect.name), String())
                stmt = stmt.where(job_id.in_(job_ids))
            if model is GpuJobRow and job_fields:
                return [dict(row) for row in session.execute(_project_jobs(stmt, job_fields)).mappings()]
            if model is GpuJobRow and not include_snapshot:
                stmt = self._light_jobs(stmt)
                if snapshot_fields:
                    paths = [field.split(".") for field in snapshot_fields]
                    for path in paths:
                        column = model.data[("snapshot", *path)]
                        if path[0] in {"prep", "system_smoke", "workflow_smoke"}:
                            column = column.as_boolean()
                        stmt = stmt.add_columns(column)
                    results = []
                    for row, *values in session.execute(stmt):
                        result = self._row(row)
                        for path, value in zip(paths, values):
                            if value is None:
                                continue
                            node = result.setdefault("snapshot", {})
                            for key in path[:-1]:
                                node = node.setdefault(key, {})
                            node[path[-1]] = value
                        results.append(result)
                    return results
            return [self._row(row) for row in session.scalars(stmt)]

    @staticmethod
    def _job_resource(row, owner_id, job_id):
        data = row.data or {}
        if data.get("shared_keepalive") or data.get("is_shared"):
            return (row.owner_id == "owner" and data.get("active_job_owner_id") == owner_id
                    and data.get("current_job_id") == job_id
                    and (not isinstance(row, GpuLeaseRow) or
                         (data.get("shared_keepalive") is True and data.get("owner_job_id") == job_id)))
        return row.owner_id == owner_id

    def record_gpu_diagnostics(self, job, diagnostics):
        """Save worker-measured devices on the running job, its lease and instance."""
        from .diagnostics import gpu_diagnostics

        clean = gpu_diagnostics(diagnostics)
        if clean is None:
            return None
        patch = {"gpu_diagnostics": clean, "gpu_reported": ", ".join(d["name"] for d in clean["devices"])}
        owner_id = job["owner_id"]
        with self.store.db_lock(), self.store.Session.begin() as session:
            row = session.get(GpuJobRow, job["id"])
            if row is None or row.owner_id != owner_id or row.state != "running":
                return None
            rows = [row]
            for model, key in ((GpuLeaseRow, "lease_id"), (GpuInstanceRow, "instance_id")):
                related = session.get(model, job.get(key)) if job.get(key) else None
                if related is not None and self._job_resource(related, owner_id, job["id"]) and related.state != "deleted":
                    rows.append(related)
            for item in rows:
                item.data = {**(item.data or {}), **copy.deepcopy(patch)}
                item.version += 1
                item.updated_at = utcnow()
            session.flush()
            return self._row(row)

    def update(self, kind, id, patch, owner_id=None, *, expected_claim=None):
        model = self._model(kind)
        changes = copy.deepcopy(dict(patch))

        class _VersionConflict(Exception):
            pass

        for attempt in range(8):
            try:
                with self.store.db_lock(), self.store.Session.begin() as session:
                    stmt = select(model).where(model.id == id)
                    if owner_id is not None:
                        stmt = stmt.where(model.owner_id == owner_id)
                    row = session.scalar(stmt)
                    if row is None:
                        raise KeyError(id)
                    if kind == "workflows" and row.state == "published" and set(changes) - {"active"}:
                        raise ValueError("已发布workflow版本不可覆写")
                    if expected_claim is not None and row.data.get("claim_token") != expected_claim:
                        return self._row(row)
                    expected_version = row.version
                    merged_data = {**(row.data or {}), **changes}
                    if model is GpuJobRow and changes.get("state") in TERMINAL_STATES:
                        compact_input_files(merged_data.get("snapshot"))
                    values: dict = {
                        "data": merged_data,
                        "version": expected_version + 1,
                        "updated_at": utcnow(),
                    }
                    for field in ("account_id", "instance_id", "current_job_id"):
                        if hasattr(model, field) and field in changes:
                            values[field] = changes[field]
                    if "state" in changes:
                        values["state"] = changes["state"]
                    if "project_id" in changes:
                        values["project_id"] = changes["project_id"]
                    if kind == "workflows":
                        if "workflow_key" in changes:
                            if not isinstance(changes["workflow_key"], str) or not changes["workflow_key"]:
                                raise ValueError("workflow_key格式无效")
                            values["workflow_key"] = changes["workflow_key"]
                        if "workflow_version" in changes:
                            value = changes["workflow_version"]
                            if not (
                                (isinstance(value, int) and not isinstance(value, bool) and value > 0)
                                or (isinstance(value, str) and value)
                            ):
                                raise ValueError("workflow_version格式无效")
                            values["workflow_version"] = str(value)
                    res = session.execute(
                        update(model)
                        .where(model.id == row.id, model.version == expected_version)
                        .values(**values)
                    )
                    if res.rowcount != 1:
                        raise _VersionConflict
                    session.expire_all()
                    if kind == "jobs" and merged_data.get("batch_id"):
                        self._refresh_batch(session, merged_data["batch_id"], row.owner_id)
                    fresh = session.scalar(select(model).where(model.id == row.id))
                    return self._row(fresh)
            except (_VersionConflict, OperationalError):
                if attempt == 7:
                    raise
                time.sleep(0.02 * (attempt + 1))

    def create_job(self, owner_id, body, idempotency_key, *, admitted=None):
        raw = copy.deepcopy(dict(body))
        body_hash = digest(raw)
        for attempt in range(8):
            try:
                with self.store.db_lock(), self.store.Session.begin() as session:
                    existing = session.scalar(
                        select(GpuJobRow).where(
                            GpuJobRow.owner_id == owner_id, GpuJobRow.idempotency_key == idempotency_key
                        )
                    )
                    if existing:
                        if existing.body_hash != body_hash:
                            raise ValueError("同一owner的idempotency_key已用于不同body")
                        return self._row(existing), False
                    policy = raw.get("execution_policy") or {}
                    payload = {
                        **raw,
                        "request_body": raw,
                        "idempotency_key": idempotency_key,
                        "body_hash": body_hash,
                        "state": "queued",
                        "provider": policy.get("provider", "mock"),
                        "workflow_key": raw.get("workflow_key"),
                        "workflow_version": raw.get("workflow_version"),
                        "model_id": raw.get("model_id"),
                        "params": copy.deepcopy(raw.get("params", {})),
                        "resolved_seed": None,
                        "snapshot": None,
                        "max_runtime_minutes": policy.get("max_runtime_minutes"),
                        "estimated_units": None,
                        "unit_rate": None,
                        "requested_outcome": None,
                        "cancel_requested": False,
                        "output_asset_ids": [],
                    }
                    if admitted is not None:
                        payload.update(copy.deepcopy(admitted))
                    row = GpuJobRow(
                        id=str(uuid.uuid4()),
                        owner_id=owner_id,
                        project_id=raw.get("project_id"),
                        state="queued",
                        data=payload,
                        version=0,
                        idempotency_key=idempotency_key,
                        body_hash=body_hash,
                        created_at=utcnow(),
                        updated_at=utcnow(),
                    )
                    session.add(row)
                    session.flush()
                    return self._row(row), True
            except IntegrityError:
                if attempt == 7:
                    raise ValueError("GPU job创建竞争失败，请重试")
                time.sleep(0.01 * (attempt + 1))
            except OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 7:
                    raise
                time.sleep(0.02 * (attempt + 1))
        raise RuntimeError("GPU job创建未完成")

    def create_batch(self, owner_id, jobs, idempotency_key, policy, request_body=None):
        for attempt in range(8):
            try:
                return self._create_batch_once(owner_id,jobs,idempotency_key,policy,request_body)
            except IntegrityError:
                if attempt==7:
                    raise ValueError('batch creation contention; retry')
            except OperationalError as exc:
                if 'locked' not in str(exc).lower() or attempt==7:
                    raise
            time.sleep(0.02*(attempt+1))

    def _refresh_batch(self, session, batch_id, owner_id):
        session.flush()
        batch=session.get(GpuBatchRow,batch_id)
        if not batch or batch.owner_id!=owner_id:
            return
        jobs=list(session.scalars(select(GpuJobRow.state).where(
            GpuJobRow.owner_id==owner_id,GpuJobRow.id.in_(batch.data.get('job_ids',[])))))
        counts={state:jobs.count(state) for state in ('completed','failed','cancelled')}
        finished=sum(counts.values())
        if jobs and finished==len(jobs):
            state=next((name for name,count in counts.items() if count==len(jobs)),'partial')
        else:
            state='running' if any(state!='queued' for state in jobs) else 'queued'
        batch.state=state
        batch.data={**batch.data,'state':state,'finished_jobs':finished,'counts':counts}
        batch.version+=1
        batch.updated_at=utcnow()

    def _create_batch_once(self, owner_id, jobs, idempotency_key, policy, request_body=None):
        if not isinstance(jobs, list) or not 1 <= len(jobs) <= 100:
            raise ValueError("batch requires 1..100 jobs")
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 200:
            raise ValueError("invalid idempotency key")
        if policy.get("mode", "save") not in {"save", "smart", "batch"}:
            raise ValueError("invalid lifecycle mode")
        body_hash = digest(request_body if request_body is not None else {"jobs": jobs, "policy": policy})
        with self.store.db_lock(), self.store.Session.begin() as session:
            existing = session.scalar(select(GpuBatchRow).where(
                GpuBatchRow.owner_id == owner_id, GpuBatchRow.idempotency_key == idempotency_key))
            if existing:
                if existing.body_hash != body_hash:
                    raise ValueError("batch idempotency conflict")
                return self._row(existing), False
            batch_id = str(uuid.uuid4())
            payload = {"policy_snapshot": copy.deepcopy(policy), "total_jobs": len(jobs),
                       "finished_jobs": 0, "mode": policy.get("mode", "save"), "job_ids": [],
                       "request_key":idempotency_key,"request_hash":body_hash}
            for index, job in enumerate(jobs):
                job_id = str(uuid.uuid4())
                data = copy.deepcopy(job)
                raw_jobs=(request_body or {}).get('jobs',[])
                data['request_body']=copy.deepcopy(raw_jobs[index] if index<len(raw_jobs) else {
                    k:v for k,v in job.items() if k in {'project_id','model_id','workflow_key','workflow_version','params','asset_ids','execution_policy','preset_id','loras'}})
                data.update(batch_id=batch_id, queue_order=index, state="queued",
                            execution_policy={**data.get("execution_policy", {}), **policy},
                            provider=data.get("execution_policy", {}).get("provider", "mock"))
                if data['provider'] not in {'mock', 'colab'}:
                    raise ValueError('batch provider is not authorized')
                data['compatibility_signature'] = digest({
                    'provider':data['provider'],
                    'environment':{k:v for k,v in (data.get('snapshot') or {}).items()
                                   if k not in {'resolved_params','bound_graph','input_files'}},
                    'workflow_key':data.get('workflow_key'), 'workflow_version':data.get('workflow_version'),
                    'requested_spec':data.get('requested_spec')})
                row = GpuJobRow(id=job_id, owner_id=owner_id, project_id=data.get('project_id'),
                                state='queued', data=data, version=0,
                                idempotency_key=f'batch:{batch_id}:{index}', body_hash=digest(job),
                                created_at=utcnow(), updated_at=utcnow())
                session.add(row)
                payload['job_ids'].append(job_id)
            batch = GpuBatchRow(id=batch_id, owner_id=owner_id,
                                project_id=jobs[0].get('project_id'), state='queued', version=0,
                                data=payload, idempotency_key=idempotency_key, body_hash=body_hash,
                                created_at=utcnow(), updated_at=utcnow())
            session.add(batch)
            session.flush()
            return self._row(batch), True

    def attach_idle_lease(self, owner_id, job_id, lease_id, now):
        with self.store.db_lock(), self.store.Session.begin() as session:
            job=session.get(GpuJobRow,job_id)
            lease=session.get(GpuLeaseRow,lease_id)
            if not job or not lease or job.owner_id!=owner_id or lease.owner_id!=owner_id:
                return False
            if lease.data.get("shared_keepalive"):
                return False
            if (lease.state!='idle' or job.state!='waiting_for_capacity' or job.data.get('cancel_requested')
                    or not job.data.get('compatibility_signature')
                    or job.data['compatibility_signature']!=lease.data.get('compatibility_signature')
                    or now>=min(float(lease.data.get('idle_deadline_at') or 0),float(lease.data.get('deadline_epoch') or 0))):
                return False
            lease.state='active'
            lease.data={**lease.data,'state':'active','owner_job_id':job_id,'current_job_id':job_id,
                        'last_active_at':now,'idle_deadline_at':None,
                        **({'handle':retarget_handle(lease.data['handle'],job_id)} if isinstance(lease.data.get('handle'),dict) else {})}
            job.data={**job.data,'lease_id':lease_id,'deadline_epoch':lease.data['deadline_epoch']}
            for row in (lease,job):
                row.version+=1
                row.updated_at=utcnow()
            return True

    def handoff_lease(
        self,
        owner_id,
        job_id,
        next_job_id,
        lease_id,
        now,
        *,
        allow_spec_handoff: bool = False,
        next_deadline_epoch: float | None = None,
        budget_config=None,
        validate_patch=None,
    ):
        """Transfer a lease under the same admission fence as allocation/bind."""
        with self.store.admission_lock(timeout=1.0) as acquired:
            if not acquired:
                return False
            return self._handoff_lease_locked(
                owner_id,
                job_id,
                next_job_id,
                lease_id,
                now,
                allow_spec_handoff=allow_spec_handoff,
                next_deadline_epoch=next_deadline_epoch,
                budget_config=budget_config,
                validate_patch=validate_patch,
            )

    def _handoff_lease_locked(
        self,
        owner_id,
        job_id,
        next_job_id,
        lease_id,
        now,
        *,
        allow_spec_handoff: bool = False,
        next_deadline_epoch: float | None = None,
        budget_config=None,
        validate_patch=None,
    ):
        """Finish old job and transfer exclusive lease ownership in one DB transaction."""
        with self.store.db_lock(), self.store.Session.begin() as session:
            job=session.get(GpuJobRow,job_id)
            following=session.get(GpuJobRow,next_job_id)
            lease=session.get(GpuLeaseRow,lease_id)
            def association(row, key):
                data_value = (row.data or {}).get(key)
                typed_value = getattr(row, key, None)
                if data_value not in (None, '') and typed_value not in (None, '') and data_value != typed_value:
                    return False, None
                return True, data_value if data_value not in (None, '') else typed_value

            valid = True
            associations = {}
            for name, row in (("job", job), ("following", following), ("lease", lease)):
                for key in ("account_id", "instance_id"):
                    ok, value = association(row, key) if row is not None else (False, None)
                    valid = valid and ok
                    associations[f"{name}_{key}"] = value
            instance_id = associations.get('job_instance_id') or associations.get('lease_instance_id')
            instance = session.get(GpuInstanceRow, instance_id) if instance_id else None
            if instance is not None:
                for key in ("account_id", "current_job_id"):
                    ok, value = association(instance, key)
                    valid = valid and ok
                    associations[f"instance_{key}"] = value
            # A scheduler lane can be validating or reserving this candidate
            # outside the dispatch lock. Never change its binding mid-phase.
            if following and following.data.get("claim_token"):
                return False
            if lease and lease.data.get("shared_keepalive"):
                from .instances import InstanceService

                if (not valid or not instance or not instance.data.get("is_shared") or instance.state != "busy"
                        or not job or job.owner_id != owner_id or job.state != "cleaning_up"
                        or not self._job_resource(lease, owner_id, job_id)
                        or not self._job_resource(instance, owner_id, job_id)
                        or lease.id != instance.data.get("lease_id") or lease.state != "active"
                        or not job.data.get("purged_execution_id")
                        or job.data["purged_execution_id"] != job.data.get("execution_id")
                        or not following or following.state not in {"queued", "validating", "waiting_for_capacity"}
                        or following.data.get("cancel_requested") or following.data.get("lease_id")
                        or following.data.get("instance_id") or following.data.get("execution_id")
                        or float(following.data.get("claim_until") or 0) > now
                        or float(following.data.get("alloc_retry_at") or 0) > now or not budget_config):
                    return False
                service = InstanceService(self, clock=lambda: now, config=budget_config)
                service._complete_shared(session, instance, self._row(job), clean=True)
                candidate = self._row(following)
                candidate.update(validate_patch or {})
                service._claim_shared(session, instance, candidate)
                service._set(following, dict(following.data, state="allocating", validated_epoch=now),
                             state="allocating", session=session)
                return True
            if not valid or not all(row is not None and row.owner_id==owner_id for row in (job,following,lease)):
                raise ValueError('lease handoff association conflict')
            if instance_id and (instance is None or instance.owner_id != owner_id):
                raise ValueError('lease handoff instance ownership mismatch')
            if associations.get('job_instance_id') not in {None, instance_id} or associations.get('lease_instance_id') not in {None, instance_id}:
                raise ValueError('lease handoff instance mismatch')
            lease_account = associations.get('lease_account_id')
            if associations.get('job_account_id') not in {None, lease_account} or associations.get('following_account_id') not in {None, lease_account}:
                return False
            if instance is not None and (not associations.get('instance_account_id') or lease_account not in {None, associations['instance_account_id']}):
                return False
            if instance is not None and associations.get('instance_current_job_id') not in {None, job_id}:
                return False
            if job.state!='cleaning_up' or following.state not in {'queued','validating','waiting_for_capacity'}:
                return False
            if following.data.get('lease_id') not in {None,lease_id}:
                return False
            others=session.scalars(select(GpuLeaseRow).where(GpuLeaseRow.owner_id==owner_id)).all()
            if any(row.id!=lease_id and row.data.get('owner_job_id')==next_job_id and row.state!='deleted' for row in others):
                return False
            if following.data.get('cancel_requested') or lease.data.get('owner_job_id')!=job_id:
                return False
            lease_account = (lease.data or {}).get('account_id') or lease.account_id
            job_account = (job.data or {}).get('account_id') or job.account_id
            following_account = (following.data or {}).get('account_id') or following.account_id
            if any(value is not None and value != lease_account for value in (job_account, following_account)):
                return False
            instance_data = copy.deepcopy(instance.data or {}) if instance is not None else {}
            account_id = instance_data.get('account_id') or (instance.account_id if instance is not None else None)
            if instance is not None:
                lease_account = (lease.data or {}).get('account_id') or lease.account_id
                job_account = (job.data or {}).get('account_id') or job.account_id
                following_account = (following.data or {}).get('account_id') or following.account_id
                if not account_id or any(value not in {None, account_id} for value in (lease_account, job_account, following_account)):
                    return False
                if instance.current_job_id not in {None, job_id}:
                    return False
                if instance.state in {'deleted', 'unknown', 'releasing', 'cleanup_pending', 'quarantined'}:
                    return False
            target_account = account_id if instance is not None else lease_account
            handoff_reserved_units = None
            if budget_config is not None and lease.data.get("provider") == "colab":
                from .instances import InstanceService, InstanceServiceError

                service = InstanceService(self, clock=lambda: now, config=budget_config)
                user_policy = service._user_policy(session, owner_id)
                if user_policy["is_registered"]:
                    account = service._account_row(session, target_account, owner_id)
                    if not user_policy["allow_real_gpu"] or account is None or not service._account_legal(
                        account, owner_id, following.project_id, "colab", allow_pool=True
                    ):
                        return False
                    try:
                        handoff_reserved_units = service._reserve_budget(session, self._row(following), account, "colab")
                    except InstanceServiceError:
                        return False
            following_req_acct = (following.data or {}).get('requested_account_id') or ((following.data or {}).get('execution_policy') or {}).get('account_id')
            if following_req_acct not in {None, '', target_account}:
                return False
            following_req_inst = (following.data or {}).get('requested_instance_id') or ((following.data or {}).get('execution_policy') or {}).get('instance_id')
            if following_req_inst and (instance is None or following_req_inst != instance.id):
                return False
            if lease.state not in {'active', 'busy'} or now >= float(lease.data.get('deadline_epoch') or 0):
                return False
            if allow_spec_handoff:
                job_provider = (job.data or {}).get('provider') or ((job.data or {}).get('execution_policy') or {}).get('provider') or 'mock'
                next_provider = (following.data or {}).get('provider') or ((following.data or {}).get('execution_policy') or {}).get('provider') or 'mock'
                if job_provider != next_provider:
                    return False
                next_snap = (following.data or {}).get('snapshot') or {}
                if (following.data or {}).get('prep') or next_snap.get('prep') or next_snap.get('system_smoke'):
                    return False
                if instance is not None and (instance_data.get('manual_stop_requested') or instance_data.get('runtime_deleted')):
                    return False
                if ((following.data or {}).get('execution_policy') or {}).get('queue_mode') == 'new_instance':
                    return False
            elif (job.data.get('compatibility_signature') != following.data.get('compatibility_signature')
                    or not job.data.get('compatibility_signature')):
                return False
            hard_deadline = instance_data.get('hard_deadline_at') if instance is not None else None
            hard_source = instance_data.get('hard_deadline_source') if instance is not None else None
            fixed_hard = hard_deadline if (hard_deadline is not None and hard_source != 'lease_deadline') else None
            if fixed_hard is not None and now >= float(fixed_hard):
                return False
            new_deadline = lease.data.get('deadline_epoch')
            if next_deadline_epoch is not None:
                target_deadline = min(float(next_deadline_epoch), float(fixed_hard)) if fixed_hard is not None else float(next_deadline_epoch)
                new_deadline = max(float(new_deadline or 0), target_deadline)
            execution_id = job.data.get('execution_id')
            execution=session.get(GpuExecutionRow, execution_id) if execution_id else None
            next_execution_id = following.data.get('execution_id')
            next_execution = session.get(GpuExecutionRow, next_execution_id) if next_execution_id else None
            def execution_matches(execution, expected_job_id):
                if execution is None or execution.owner_id != owner_id:
                    return False
                data = execution.data or {}
                for key, expected in (("job_id", expected_job_id), ("lease_id", lease_id),
                                      ("instance_id", instance_id), ("account_id", associations.get('instance_account_id') or lease_account)):
                    json_value = data.get(key)
                    typed_value = getattr(execution, key, None)
                    if json_value not in (None, '') and typed_value not in (None, '') and json_value != typed_value:
                        return False
                    value = json_value if json_value not in (None, '') else typed_value
                    if value not in (None, '') and value != expected:
                        return False
                return True

            if execution is not None and not execution_matches(execution, job_id):
                return False
            if next_execution is not None and not execution_matches(next_execution, next_job_id):
                return False
            job.data={**job.data,'state':'completed','runtime_deleted':False,'stopped_at':now,
                      **({'instance_id':instance.id,'account_id':account_id} if instance is not None else {})}
            job.state='completed'
            compact_input_files(job.data.get('snapshot'))
            if instance is not None:
                job.instance_id = instance.id
                job.account_id = account_id
            following_patch = {
                **following.data,
                **{k: v for k, v in (validate_patch or {}).items()
                   if k in {"budget_reserved", "simulated_units", "max_runtime_minutes", "validated_epoch", "alloc_retry_at"}},
                'lease_id': lease_id,
                'deadline_epoch': new_deadline,
                'queue_state': None,
                'queue_gpu': None,
                'queue_message': None,
                **({'budget_reserved': float(handoff_reserved_units)} if handoff_reserved_units is not None else {}),
                **({'instance_id': instance.id, 'account_id': account_id} if instance is not None else {}),
            }
            if instance is not None:
                alias_snapshot = (following.data or {}).get('account_alias_snapshot') or instance_data.get('account_alias_snapshot') or (job.data or {}).get('account_alias_snapshot')
                if alias_snapshot and not following_patch.get('account_alias_snapshot'):
                    following_patch['account_alias_snapshot'] = alias_snapshot
                drive_acct = (following.data or {}).get('drive_account_id') or instance_data.get('drive_account_id') or (job.data or {}).get('drive_account_id')
                if drive_acct and not following_patch.get('drive_account_id'):
                    following_patch['drive_account_id'] = drive_acct
                if fixed_hard is not None or hard_source == 'lease_deadline':
                    following_patch['hard_deadline_at'] = new_deadline if hard_source == 'lease_deadline' else fixed_hard
            following.data = following_patch
            if instance is not None:
                following.instance_id = instance.id
                following.account_id = account_id
            handle=lease.data.get('handle')
            # Handle ownership must follow the lease owner for every provider (real ones verify it).
            lease.data={**lease.data,'owner_job_id':next_job_id,'current_job_id':next_job_id,
                        'deadline_epoch':new_deadline,
                        'last_active_at':now,'state':'active',
                        **({'instance_id':instance.id,'account_id':account_id} if instance is not None else {}),
                        **({'handle':retarget_handle(handle,next_job_id)} if isinstance(handle,dict) else {})}
            lease.state='active'
            if instance is not None:
                lease.instance_id = instance.id
                lease.account_id = account_id
                old_job_policy = (job.data or {}).get('execution_policy') or {}
                old_job_lifecycle = old_job_policy.get('lifecycle') or (job.data or {}).get('lifecycle') or 'save'
                explicit_override = bool(instance_data.get('retention_overridden')) or (
                    instance_data.get('retention_mode') in {'retain', 'smart'} and old_job_lifecycle == 'save'
                )
                next_policy = (following.data or {}).get('execution_policy') or {}
                next_lifecycle = next_policy.get('lifecycle') or (following.data or {}).get('lifecycle') or 'save'
                next_budget_reserved = (
                    float(instance_data.get('budget_reserved') or 0.0) + float(handoff_reserved_units)
                    if handoff_reserved_units is not None
                    else float((following.data or {}).get('budget_reserved') or instance_data.get('budget_reserved') or 0.0)
                )
                instance_data.update(
                    current_job_id=next_job_id,
                    instance_id=instance.id,
                    account_id=account_id,
                    lease_id=lease_id,
                    last_seen_at=now,
                    runtime_deleted=False,
                    state='allocating',
                    budget_reserved=next_budget_reserved,
                    **({} if explicit_override else {'retention_mode': next_lifecycle}),
                    **({'compatibility_signature': following.data['compatibility_signature']} if following.data.get('compatibility_signature') else {}),
                    **({'hard_deadline_at': new_deadline} if hard_source == 'lease_deadline' else {}),
                )
                instance.data = instance_data
                instance.current_job_id = next_job_id
                instance.account_id = account_id
                instance.state = 'allocating'
            execution_id = job.data.get('execution_id')
            execution=session.get(GpuExecutionRow, execution_id) if execution_id else None
            if execution is not None:
                execution.state='completed'
                execution.data={**execution.data,'state':'completed','job_id':job_id,'lease_id':lease_id,
                                'finished_at':now,
                                **({'instance_id':instance.id,'account_id':account_id} if instance is not None else {})}
                if instance is not None:
                    execution.instance_id=instance.id
                    execution.account_id=account_id
                execution.updated_at=utcnow()
                execution.version += 1
            next_execution_id = following.data.get('execution_id')
            next_execution = session.get(GpuExecutionRow, next_execution_id) if next_execution_id else None
            if next_execution is not None:
                next_execution.data={**next_execution.data,'job_id':next_job_id,'lease_id':lease_id,
                                     **({'instance_id':instance.id,'account_id':account_id} if instance is not None else {})}
                if instance is not None:
                    next_execution.instance_id=instance.id
                    next_execution.account_id=account_id
                next_execution.updated_at=utcnow()
                next_execution.version += 1
            for row in (job,following,lease):
                row.version+=1
                row.updated_at=utcnow()
            if instance is not None:
                instance.version += 1
                instance.updated_at=utcnow()
            if job.data.get('batch_id'):
                self._refresh_batch(session,job.data['batch_id'],owner_id)
            if following.data.get('batch_id') and following.data.get('batch_id') != job.data.get('batch_id'):
                self._refresh_batch(session,following.data['batch_id'],owner_id)
            return True

    @staticmethod
    def _cleanup_blocking(state):
        return state in {'creating', 'active', 'busy', 'idle', 'cleanup_pending', 'quarantined', 'releasing', 'deleting'}

    @classmethod
    def _claim_is_live(cls, data, now):
        claimed_at = data.get('cleanup_claimed_at')
        try:
            return claimed_at is not None and float(now) - float(claimed_at) < cls._CLEANUP_CLAIM_TTL_SECONDS
        except (TypeError, ValueError):
            return True

    @staticmethod
    def tunnel_conflict(session, lease_id, account_id, endpoint):
        """Pool users may own leases under other IDs. Never return their credentials."""
        query = select(GpuLeaseRow.id).where(
            GpuLeaseRow.id != lease_id,
            GpuLeaseRow.state != "deleted",
            (GpuLeaseRow.account_id == account_id)
            | (GpuLeaseRow.data["account_id"].as_string() == account_id),
            GpuLeaseRow.data["tunnel_endpoint"].as_string() == endpoint,
        )
        return session.scalar(query.limit(1)) is not None

    def bind_tunnel(self, lease, endpoint, patch):
        """Serialize adoption and refresh across pool users, including cache reads."""
        with self.store.admission_lock() as acquired:
            if not acquired:
                return None
            with self.store.db_lock(), self.store.Session.begin() as session:
                row = session.get(GpuLeaseRow, lease["id"])
                current = self._row(row)
                if (not current or row.state == "deleted"
                        or any(current.get(k) != lease.get(k) for k in (
                            "owner_id", "account_id", "instance_id", "runtime_id", "request_id",
                            "owner_job_id", "current_job_id", "shared_keepalive",
                        ))
                        or current.get("tunnel_endpoint") not in (None, endpoint)
                        or current.get("tunnel_nbh") not in (None, patch.get("tunnel_nbh", lease.get("tunnel_nbh")))
                        or self.tunnel_conflict(session, row.id, current.get("account_id"), endpoint)):
                    return None
                if current.get("shared_keepalive"):
                    instance = session.get(GpuInstanceRow, row.instance_id)
                    if (not instance or instance.state == "deleted" or not instance.data.get("is_shared")
                            or ("tunnel_endpoint" not in patch and current.get("tunnel_endpoint") != endpoint)
                            or ("tunnel_nbh" not in patch and current.get("tunnel_nbh") != lease.get("tunnel_nbh"))
                            or instance.owner_id != row.owner_id or instance.data.get("lease_id") != row.id
                            or instance.account_id != row.account_id
                            or instance.current_job_id != current.get("current_job_id")):
                        return None
                if patch:
                    result = session.execute(update(GpuLeaseRow).where(
                        GpuLeaseRow.id == row.id, GpuLeaseRow.version == row.version,
                    ).values(data={**row.data, **patch}, version=row.version + 1, updated_at=utcnow()))
                    if result.rowcount != 1:
                        return None
                return self._row(row)

    def claim_orphan_lease(self, owner_id, lease_id, instance_id, token, now):
        """Atomically fence an orphan lease and its instance before provider I/O.

        Admission is intentionally used here instead of dispatch: allocation and
        lease binding take the same short admission lock, while the provider call
        happens after this transaction commits.
        """
        with self.store.admission_lock(timeout=1.0) as acquired:
            if not acquired:
                return None
            with self.store.db_lock(), self.store.Session.begin() as session:
                lease = session.scalar(select(GpuLeaseRow).where(GpuLeaseRow.id == lease_id, GpuLeaseRow.owner_id == owner_id))
                lease_instance_json = (lease.data or {}).get('instance_id') if lease is not None else None
                lease_instance_typed = lease.instance_id if lease is not None else None
                if (lease_instance_json not in (None, '') and lease_instance_typed not in (None, '')
                        and lease_instance_json != lease_instance_typed):
                    return None
                lease_instance_id = lease_instance_json or lease_instance_typed
                if lease is None or lease.state == 'deleted' or lease_instance_id != instance_id:
                    return None
                lease_data = lease.data or {}
                if lease_data.get('cleanup_claim_token') not in {None, token} and self._claim_is_live(lease_data, now):
                    return None
                others = session.scalars(select(GpuLeaseRow).where(GpuLeaseRow.owner_id == owner_id)).all()
                if any(
                    row.id != lease_id
                    and ((row.data or {}).get('instance_id') or row.instance_id) == instance_id
                    and self._cleanup_blocking(row.state)
                    for row in others
                ):
                    return None
                instance = session.scalar(select(GpuInstanceRow).where(
                    GpuInstanceRow.id == instance_id, GpuInstanceRow.owner_id == owner_id
                ))
                if instance is None:
                    return None
                instance_data = copy.deepcopy(instance.data or {})
                instance_account_json = instance_data.get('account_id')
                instance_account_typed = instance.account_id
                lease_account_json = lease_data.get('account_id')
                lease_account_typed = lease.account_id
                if (instance_account_json in (None, '') or instance_account_typed in (None, '')
                        or lease_account_json in (None, '') or lease_account_typed in (None, '')
                        or instance_account_json != instance_account_typed
                        or lease_account_json != lease_account_typed
                        or lease_account_json != instance_account_json):
                    return None
                current_job = instance_data.get('current_job_id') or instance.current_job_id
                if current_job or instance.state in {'allocating', 'warming', 'draining', 'ready', 'busy', 'retained_idle', 'deleted', 'unknown'}:
                    return None
                if instance_data.get('cleanup_claim_token') not in {None, token} and self._claim_is_live(instance_data, now):
                    return None
                instance_data.update(
                    cleanup_claim_token=token,
                    cleanup_claimed_at=now,
                    runtime_deleted=False,
                )
                instance.state = 'cleanup_pending'
                instance.version += 1
                instance.updated_at = utcnow()
                instance.data = instance_data
                lease_data = copy.deepcopy(lease.data or {})
                lease_data.update(cleanup_claim_token=token, cleanup_claimed_at=now, state='deleting')
                lease.data = lease_data
                lease.state = 'deleting'
                lease.version += 1
                lease.updated_at = utcnow()
                session.flush()
                return self._row(lease), self._row(instance)

    def finish_orphan_lease(self, owner_id, lease_id, instance_id, token, now, *, confirmed, error=None, attempts=0):
        """Commit or release a previously fenced orphan cleanup claim."""
        with self.store.admission_lock(timeout=1.0) as acquired:
            if not acquired:
                return False
            with self.store.db_lock(), self.store.Session.begin() as session:
                lease = session.scalar(select(GpuLeaseRow).where(GpuLeaseRow.id == lease_id, GpuLeaseRow.owner_id == owner_id))
                lease_instance_id = (lease.data or {}).get('instance_id') if lease is not None else None
                lease_instance_id = lease_instance_id or (lease.instance_id if lease is not None else None)
                if lease is None or lease_instance_id != instance_id:
                    return False
                data = copy.deepcopy(lease.data or {})
                if data.get('cleanup_claim_token') != token or lease.state != 'deleting':
                    return False
                if confirmed:
                    others = session.scalars(select(GpuLeaseRow).where(GpuLeaseRow.owner_id == owner_id)).all()
                    if any(
                        row.id != lease_id
                        and ((row.data or {}).get('instance_id') or row.instance_id) == instance_id
                        and self._cleanup_blocking(row.state)
                        for row in others
                    ):
                        return False
                    data.update(
                        state='deleted', last_seen=now, cleanup_claim_token=None,
                        remote_deleted=True, remote_deleted_at=now,
                        remote_delete_source='orphan_cleanup_provider_confirmation',
                    )
                    lease.state = 'deleted'
                else:
                    if isinstance(error, dict):
                        try:
                            delay = max(0.0, float(error.get("retry_after")))
                        except (TypeError, ValueError):
                            delay = min(
                                self._CLEANUP_RETRY_MAX_SECONDS,
                                self._CLEANUP_RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)),
                            )
                        last_error = error.get("message") or error.get("error") or str(error)
                    else:
                        delay = min(
                            self._CLEANUP_RETRY_MAX_SECONDS,
                            self._CLEANUP_RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)),
                        )
                        last_error = error or "delete not confirmed"
                    data.update(
                        state="cleanup_pending", delete_attempts=attempts,
                        cleanup_next_epoch=now + delay, last_error=last_error,
                        last_seen=now, cleanup_claim_token=None,
                    )
                    lease.state = "cleanup_pending"
                    instance = session.scalar(select(GpuInstanceRow).where(
                        GpuInstanceRow.id == instance_id, GpuInstanceRow.owner_id == owner_id
                    ))
                    if instance is not None:
                        instance_data = copy.deepcopy(instance.data or {})
                        if instance_data.get("cleanup_claim_token") == token:
                            instance_data.update(cleanup_claim_token=None, cleanup_claimed_at=None)
                            instance.data = instance_data
                            instance.version += 1
                            instance.updated_at = utcnow()
                lease.data = data
                lease.version += 1
                lease.updated_at = utcnow()
                session.flush()
                return True

    def claim_orphan_instance(self, owner_id, instance_id, lease_id, token, now):
        """Fence a historical instance before checking a deleted lease remotely.

        Old handoff rows may have a deleted lease without the provenance marker
        written by newer cleanup code.  The short admission transaction only
        claims a fully owned, terminal, unambiguous instance; provider I/O is
        deliberately performed after it commits.
        """
        with self.store.admission_lock(timeout=1.0) as acquired:
            if not acquired:
                return None
            with self.store.db_lock(), self.store.Session.begin() as session:
                instance = session.scalar(select(GpuInstanceRow).where(
                    GpuInstanceRow.id == instance_id, GpuInstanceRow.owner_id == owner_id
                ))
                lease = session.scalar(select(GpuLeaseRow).where(
                    GpuLeaseRow.id == lease_id, GpuLeaseRow.owner_id == owner_id
                ))
                if instance is None or lease is None or instance.state not in {"releasing", "cleanup_pending"}:
                    return None
                if lease.state != "deleted":
                    return None
                instance_data = copy.deepcopy(instance.data or {})
                lease_data = copy.deepcopy(lease.data or {})

                def identity(row, data, key):
                    json_value = data.get(key)
                    typed_value = getattr(row, key, None)
                    if json_value not in (None, "") and typed_value not in (None, "") and json_value != typed_value:
                        return None, False
                    return (json_value if json_value not in (None, "") else typed_value), True

                instance_identity = {}
                lease_identity = {}
                for key in ("account_id", "instance_id", "current_job_id"):
                    value, valid = identity(instance, instance_data, key)
                    if not valid:
                        return None
                    instance_identity[key] = value
                for key in ("account_id", "instance_id"):
                    value, valid = identity(lease, lease_data, key)
                    if not valid:
                        return None
                    lease_identity[key] = value
                if (
                    not instance_identity["account_id"]
                    or instance_identity["account_id"] != lease_identity["account_id"]
                    or instance_identity["instance_id"] not in (None, instance_id)
                    or lease_data.get("provider") not in {"mock", "colab"}
                    or instance_data.get("provider") not in {None, lease_data.get("provider")}
                    or not lease_data.get("runtime_id")
                    or not lease_data.get("request_id")
                ):
                    return None
                if lease_data.get("remote_delete_source") not in (None, ""):
                    return None
                for row_data in (instance_data, lease_data):
                    retry_at = row_data.get("cleanup_next_epoch")
                    if retry_at is not None:
                        try:
                            if float(now) < float(retry_at):
                                return None
                        except (TypeError, ValueError):
                            return None
                current_job_id = instance_identity["current_job_id"]
                owner_job_id = lease_data.get("owner_job_id")
                if not owner_job_id:
                    return None
                stmt = self._related_jobs(instance_id, current_job_id, owner_job_id).where(GpuJobRow.owner_id == owner_id)
                jobs = session.scalars(self._light_jobs(stmt)).all()
                by_id = {row.id: row for row in jobs}
                related = [row for row in jobs if row.id in {current_job_id, owner_job_id}
                           or ((row.data or {}).get("instance_id") or row.instance_id) == instance_id]
                if any(row.state not in {"completed", "failed", "cancelled"} for row in related):
                    return None
                provider = lease_data.get("provider")
                owner_job = by_id.get(owner_job_id)
                if owner_job is None or owner_job.state not in {"completed", "failed", "cancelled"}:
                    return None
                lease_instance_id = lease_identity["instance_id"]
                owner_job_data = owner_job.data or {}
                owner_job_instance = owner_job_data.get("instance_id") or owner_job.instance_id
                if lease_instance_id not in (None, instance_id):
                    # A completed handoff may have rebound this lease to the
                    # successor instance.  Accept it only when the lease and
                    # its current owner job agree exactly on that successor.
                    if owner_job_instance != lease_instance_id or lease_instance_id == instance_id:
                        return None
                for row in related:
                    row_data = row.data or {}
                    row_account = row_data.get("account_id") or row.account_id
                    row_instance = row_data.get("instance_id") or row.instance_id
                    row_provider = row_data.get("provider") or (row_data.get("execution_policy") or {}).get("provider")
                    allowed_instances = {None, instance_id}
                    if row.id == owner_job_id and lease_instance_id not in (None, instance_id):
                        allowed_instances.add(lease_instance_id)
                    if (
                        row_account not in (None, instance_identity["account_id"])
                        or row_instance not in allowed_instances
                        or row_provider not in (None, provider)
                    ):
                        return None
                if current_job_id and current_job_id not in by_id:
                    return None
                leases = session.scalars(select(GpuLeaseRow).where(GpuLeaseRow.owner_id == owner_id)).all()
                runtime_id = lease_data.get("runtime_id")
                if any(
                    row.id != lease_id
                    and row.state != "deleted"
                    and (
                        ((row.data or {}).get("instance_id") or row.instance_id) == instance_id
                        or (row.data or {}).get("runtime_id") == runtime_id
                    )
                    for row in leases
                ):
                    return None
                claimed = instance_data.get("cleanup_claim_token")
                if claimed not in (None, token) and self._claim_is_live(instance_data, now):
                    return None
                instance_data.update(
                    cleanup_claim_token=token,
                    cleanup_claimed_at=now,
                    cleanup_claim_lease_id=lease_id,
                    cleanup_claim_instance_id=instance_id,
                    cleanup_claim_current_job_id=current_job_id,
                    runtime_deleted=False,
                )
                instance.state = "cleanup_pending"
                instance.data = instance_data
                instance.version += 1
                instance.updated_at = utcnow()
                lease_data.update(
                    cleanup_claim_token=token,
                    cleanup_claimed_at=now,
                    cleanup_claim_lease_id=lease_id,
                    cleanup_claim_instance_id=lease_identity["instance_id"],
                    cleanup_claim_owner_job_id=owner_job_id,
                    cleanup_claim_runtime_id=runtime_id,
                )
                lease.data = lease_data
                lease.version += 1
                lease.updated_at = utcnow()
                session.flush()
                return self._row(instance), self._row(lease)

    def finish_orphan_instance(
        self, owner_id, instance_id, lease_id, token, now, *, confirmed, error=None, expected_version=None,
        expected_lease_version=None
    ):
        """Persist or release a fenced historical-instance reconciliation."""
        with self.store.admission_lock(timeout=1.0) as acquired:
            if not acquired:
                return False
            with self.store.db_lock(), self.store.Session.begin() as session:
                instance = session.scalar(select(GpuInstanceRow).where(
                    GpuInstanceRow.id == instance_id, GpuInstanceRow.owner_id == owner_id
                ))
                lease = session.scalar(select(GpuLeaseRow).where(
                    GpuLeaseRow.id == lease_id, GpuLeaseRow.owner_id == owner_id
                ))
                if instance is None or lease is None or lease.state != "deleted":
                    return False
                if expected_lease_version is None or lease.version != expected_lease_version:
                    return False
                if expected_version is None or instance.version != expected_version or instance.state != "cleanup_pending":
                    return False
                data = copy.deepcopy(instance.data or {})
                if (
                    data.get("cleanup_claim_token") != token
                    or data.get("cleanup_claim_lease_id") != lease_id
                    or data.get("cleanup_claim_instance_id") != instance_id
                ):
                    return False
                lease_data = copy.deepcopy(lease.data or {})
                if (
                    lease_data.get("cleanup_claim_token") != token
                    or lease_data.get("cleanup_claim_lease_id") != lease_id
                    or lease_data.get("cleanup_claim_owner_job_id") != lease_data.get("owner_job_id")
                    or lease_data.get("cleanup_claim_runtime_id") != lease_data.get("runtime_id")
                ):
                    return False
                lease_instance_json = lease_data.get("instance_id")
                lease_instance_typed = lease.instance_id
                if (
                    lease_instance_json not in (None, "")
                    and lease_instance_typed not in (None, "")
                    and lease_instance_json != lease_instance_typed
                ):
                    return False
                if (lease_instance_json or lease_instance_typed) != lease_data.get("cleanup_claim_instance_id"):
                    return False
                owner_job_id = lease_data.get("owner_job_id")
                owner_job = session.scalar(select(GpuJobRow).where(
                    GpuJobRow.id == owner_job_id, GpuJobRow.owner_id == owner_id
                ))
                if owner_job is None or owner_job.state not in {"completed", "failed", "cancelled"}:
                    return False
                claimed_current_job = data.get("cleanup_claim_current_job_id")
                current_job_id = data.get("current_job_id")
                if current_job_id != claimed_current_job:
                    return False
                if current_job_id:
                    current_job = session.scalar(select(GpuJobRow).where(
                        GpuJobRow.id == current_job_id, GpuJobRow.owner_id == owner_id
                    ))
                    if current_job is None or current_job.state not in {"completed", "failed", "cancelled"}:
                        return False
                if confirmed:
                    leases = session.scalars(select(GpuLeaseRow).where(GpuLeaseRow.owner_id == owner_id)).all()
                    runtime_id = lease_data.get("runtime_id")
                    if any(
                        row.id != lease_id
                        and row.state != "deleted"
                        and (
                            ((row.data or {}).get("instance_id") or row.instance_id) == instance_id
                            or (row.data or {}).get("runtime_id") == runtime_id
                        )
                        for row in leases
                    ):
                        return False
                    data.update(
                        current_job_id=None,
                        runtime_deleted=True,
                        remote_deleted=True,
                        remote_deleted_at=now,
                        remote_delete_source="orphan_reconciliation_provider_confirmation",
                        retention_reserved=0.0,
                        deleted_at=now,
                        deletion_confirmed_at=now,
                        last_seen_at=now,
                        cleanup_claim_token=None,
                        cleanup_claimed_at=None,
                        cleanup_claim_lease_id=None,
                        cleanup_claim_instance_id=None,
                        cleanup_claim_current_job_id=None,
                    )
                    instance.state = "deleted"
                    instance.current_job_id = None
                else:
                    data.update(
                        cleanup_claim_token=None,
                        cleanup_claimed_at=None,
                        cleanup_next_epoch=now + self._CLEANUP_RETRY_BASE_SECONDS,
                        last_error=error or "remote deletion not confirmed",
                        last_seen_at=now,
                        cleanup_claim_lease_id=None,
                        cleanup_claim_instance_id=None,
                        cleanup_claim_current_job_id=None,
                    )
                    instance.state = "cleanup_pending"
                instance.data = data
                instance.version += 1
                instance.updated_at = utcnow()
                lease_data.pop("cleanup_claim_token", None)
                lease_data.pop("cleanup_claimed_at", None)
                lease_data.pop("cleanup_claim_lease_id", None)
                lease_data.pop("cleanup_claim_instance_id", None)
                lease_data.pop("cleanup_claim_owner_job_id", None)
                lease_data.pop("cleanup_claim_runtime_id", None)
                if confirmed:
                    lease_data.update(
                        remote_deleted=True,
                        remote_deleted_at=now,
                        remote_delete_source="orphan_reconciliation_provider_confirmation",
                    )
                lease.data = lease_data
                lease.version += 1
                lease.updated_at = utcnow()
                session.flush()
                return True

    def record_usage_once(self, owner_id, payload):
        # Deterministic primary key provides DB-enforced dedupe across processes.
        identity=digest([owner_id,payload['job_id'],payload.get('execution_id')])
        try:
            return self.create('usage',owner_id,payload,record_id=identity)
        except (IntegrityError, ValueError):
            existing=self.get('usage',identity,owner_id)
            if existing is None:
                raise
            return existing

    def accept_smoke_evidence(self, owner_id, workflow, model, job, assets, tested):
        """Recheck versions after external file I/O and publish all three changes atomically."""
        with self.store.db_lock(), self.store.Session.begin() as session:
            if self.store.engine.dialect.name == "sqlite":
                session.execute(text("BEGIN IMMEDIATE"))

            def checked(entity, original):
                row = session.get(entity, original["id"], with_for_update=True)
                if not row or row.owner_id != owner_id:
                    raise APIError("NOT_FOUND", "试跑记录或输出已不存在", 404)
                if row.version != original.get("version", 0):
                    raise APIError("SMOKE_CHANGED", "验收期间试跑记录发生变化，请刷新后重试", 409)
                return row

            smoke = checked(GpuJobRow, job)
            target = checked(GpuWorkflowRow, workflow)
            reviewed = checked(GpuModelRow, model)
            for asset in assets:
                checked(AssetRow, asset)
            smoke.data = {**smoke.data, "smoke_accepted": True, "acceptance_state": "accepted"}
            target.data = {
                **target.data, "smoke_test_passed": True, "smoke_test_kind": "real", "smoke_job_id": smoke.id,
            }
            reviewed.data = {
                **reviewed.data, "enabled": True, "disabled_reason": None,
                "tested_compute_specs": tested, "enabled_at": time.time(),
            }
            for row in (smoke, target, reviewed):
                row.version += 1
                row.updated_at = utcnow()
            session.flush()
            return self._row(target)

    def delete_jobs(self, owner_id: str, job_ids: list[str], *, delete_outputs: bool = False) -> list[dict]:
        """Delete history as one unit. Only return file snapshots after a successful commit."""
        from . import cache_gc

        job_id_set = set(job_ids)
        with self.store.admission_lock() as acquired:
            if not acquired:
                raise APIError("SCHEDULER_BUSY", "调度器繁忙，请稍后重试", 503, True)
            with self.store.db_lock(), self.store.Session.begin() as session:
                # SQLite ignores FOR UPDATE. Acquire its write lock before the first read.
                dialect = self.store.engine.dialect.name
                if dialect == "sqlite":
                    session.execute(text("BEGIN IMMEDIATE"))
                jobs = self._check_job_deletion(session, owner_id, job_ids)
                source = AssetRow.data["source_job_id"].as_string()
                legacy = AssetRow.data["gpu_job_id"].as_string()
                rows = session.scalars(
                    select(AssetRow).where(
                        AssetRow.owner_id == owner_id,
                        source.in_(job_ids) | legacy.in_(job_ids),
                    ).order_by(AssetRow.id).with_for_update()
                )
                assets = []
                for row in rows:
                    # An explicit null is an upload. Only legacy rows omit the key.
                    origin = row.data.get("source_job_id", row.data.get("gpu_job_id"))
                    if not isinstance(origin, str) or origin not in job_id_set:
                        continue
                    if delete_outputs:
                        assets.append(self.store._row(row))
                        session.delete(row)
                    else:
                        data = dict(row.data)
                        data.pop("source_job_eviction_ready", None)
                        if cache_gc.source_job_ready(jobs[origin], self.store, session=session):
                            data["source_job_eviction_ready"] = True
                        if data != row.data:
                            row.data = data
                            row.version += 1
                            row.updated_at = utcnow()
                if assets:
                    self._check_active_inputs(session, owner_id, {asset["id"] for asset in assets})

                # CU ledgers, reservations, leases and Drive bindings have independent lifetimes.
                job_id = literal_column(_job_id_sql(dialect), String())
                for model in (GpuEventRow, GpuExecutionRow):
                    session.execute(delete(model).where(
                        model.owner_id == owner_id, job_id.in_(job_ids),
                    ).execution_options(synchronize_session=False))
                result = session.execute(delete(GpuJobRow).where(
                    GpuJobRow.owner_id == owner_id, GpuJobRow.id.in_(job_ids),
                    GpuJobRow.state.in_(TERMINAL_STATES),
                ))
                if result.rowcount != len(job_ids):
                    raise APIError("JOB_ACTIVE", f"任务 {job_ids[0][:8]} 等状态已变化，请刷新后重试", 409)
        return assets

    @staticmethod
    def _check_active_inputs(session, owner_id, asset_ids):
        from .cache_gc import INPUT_FIELDS, input_asset_ids
        from .scheduler import ACTIVE_STATES

        stmt = select(GpuJobRow).where(GpuJobRow.owner_id == owner_id, GpuJobRow.state.in_(ACTIVE_STATES))
        for job in session.execute(_project_jobs(stmt, INPUT_FIELDS)).mappings():
            for aid in input_asset_ids(job):
                if isinstance(aid, str) and aid in asset_ids:
                    raise APIError(
                        "ASSET_IN_USE", f"作品 {aid[:8]} 正被进行中任务 {job['id'][:8]} 用作参考图，请保留作品", 409,
                    )

    def _check_job_deletion(self, session, owner_id, job_ids):
        from .cache_gc import SOURCE_FIELDS

        stmt = select(GpuJobRow).where(
            GpuJobRow.owner_id == owner_id, GpuJobRow.id.in_(job_ids),
        ).order_by(GpuJobRow.id).with_for_update()
        fields = ("lease_id", "claim_token", "claim_until", *SOURCE_FIELDS)
        jobs = {row["id"]: row for row in session.execute(_project_jobs(stmt, fields)).mappings()}
        if len(jobs) != len(job_ids):
            raise APIError("NOT_FOUND", "资源不存在或不属于当前用户", 404)
        conflicts = self._deletion_conflicts(session, owner_id, jobs, lock=True)
        for jid in job_ids:
            if jid in conflicts:
                raise APIError("JOB_ACTIVE", f"任务 {jid[:8]} {conflicts[jid]}", 409)
        return jobs

    def protected_archived_jobs(self, owner_id, rows):
        """Expose only a hint for archive selection. Deletion always rechecks under lock."""
        archived = [job for job in rows if job.get("archived_at")]
        blocked = set()
        if archived:
            with self.store.db_lock(), self.store.Session() as session:
                for start in range(0, len(archived), 200):
                    jobs = {job["id"]: job for job in archived[start:start + 200]}
                    blocked.update(self._deletion_conflicts(session, owner_id, jobs, lock=False))
        return blocked

    @staticmethod
    def _deletion_conflicts(session, owner_id, jobs, *, lock):
        def read(stmt):
            return session.execute(stmt.with_for_update() if lock else stmt)

        ids = set(jobs)
        conflicts = {}
        now = time.time()
        for jid, job in jobs.items():
            if job["state"] not in TERMINAL_STATES:
                conflicts[jid] = "尚未结束，请先取消后再删除"
            elif job.get("claim_token") and float(job.get("claim_until") or 0) > now:
                conflicts[jid] = "仍在收尾，请稍后再删除"

        active = "仍关联活跃实例或租约，请等待释放后再删除"
        instance = GpuInstanceRow
        current = instance.data["current_job_id"].as_string()
        for typed, legacy in read(select(instance.current_job_id, current).where(
            instance.state.is_distinct_from("deleted"),
            instance.current_job_id.in_(ids) | current.in_(ids),
        )):
            for jid in ids.intersection((typed, legacy)):
                conflicts.setdefault(jid, active)

        lease = GpuLeaseRow
        lease_ids = {job["lease_id"] for job in jobs.values() if job.get("lease_id")}
        owner_job = lease.data["owner_job_id"].as_string()
        current_job = lease.data["current_job_id"].as_string()
        legacy_job = lease.data["job_id"].as_string()
        live = set()
        for lid, *bindings in read(select(lease.id, owner_job, current_job, legacy_job).where(
            lease.state.is_distinct_from("deleted"),
            lease.id.in_(lease_ids) | owner_job.in_(ids) | current_job.in_(ids) | legacy_job.in_(ids),
        )):
            live.add(lid)
            for jid in ids.intersection(bindings):
                conflicts.setdefault(jid, active)
        for jid, job in jobs.items():
            if job.get("lease_id") in live:
                conflicts.setdefault(jid, active)

        # Issue #6: old handoffs can leave an unconfirmed "deleted" lease.
        # The watchdog must still verify its owner job before releasing the reservation.
        orphan = select(owner_job).select_from(lease).join(
            instance, instance.data["lease_id"].as_string() == lease.id,
        ).where(
            instance.state.is_distinct_from("deleted"), owner_job.in_(ids),
            func.coalesce(lease.data["remote_delete_source"].as_string(), "") == "",
        )
        for jid in read(orphan).scalars():
            conflicts.setdefault(jid, "仍用于核对历史实例的释放状态，请稍后再删除")

        smoke = GpuWorkflowRow.data["smoke_job_id"].as_string()
        evidence = select(smoke).where(
            GpuWorkflowRow.owner_id == owner_id,
            GpuWorkflowRow.data["smoke_test_kind"].as_string() == "real",
            GpuWorkflowRow.data["smoke_test_passed"].as_boolean().is_(True),
            smoke.in_(ids),
        )
        for jid in read(evidence).scalars():
            conflicts.setdefault(jid, "的试跑验收记录仍被工作流使用，无法删除")
        return conflicts

    def set_job_archived(self, job_id: str, owner_id: str, archived: bool):
        with self.store.db_lock(), self.store.Session.begin() as session:
            job = session.scalar(
                select(GpuJobRow).where(GpuJobRow.id == job_id, GpuJobRow.owner_id == owner_id).with_for_update()
            )
            if job is None:
                raise KeyError(job_id)
            if archived and job.state not in {"completed", "failed", "cancelled"}:
                raise ValueError("任务结束后才能归档")
            data = copy.deepcopy(job.data)
            if bool(data.get("archived_at")) == archived:
                return self._row(job)
            if archived:
                data["archived_at"] = utc_isoformat(utcnow())
            else:
                data.pop("archived_at", None)
            changed = session.execute(
                update(GpuJobRow).where(
                    GpuJobRow.id == job_id, GpuJobRow.owner_id == owner_id,
                    GpuJobRow.version == job.version, GpuJobRow.state == job.state,
                ).values(data=data, version=job.version + 1, updated_at=utcnow())
                .execution_options(synchronize_session=False)
            )
            if changed.rowcount != 1:
                raise ValueError("任务状态已变化，请刷新后重试")
            session.refresh(job)
            return self._row(job)

    @staticmethod
    def _mcp_cooldown_id(owner_id: str, account_id: str | None) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, digest(["colab-mcp-cooldown", owner_id, account_id])))

    def mcp_cooldown_until(self, owner_id: str, account_id: str | None) -> float:
        row = self.get("operations", self._mcp_cooldown_id(owner_id, account_id), owner_id)
        return float(row["retry_at"]) if row else 0

    def extend_mcp_cooldown(self, owner_id: str, account_id: str | None, retry_at: float) -> None:
        with self.store.db_lock(), self.store.Session.begin() as session:
            insert = postgres_insert if self.store.engine.dialect.name == "postgresql" else sqlite_insert
            now = utcnow()
            row = GpuOperationRow.__table__
            statement = insert(row).values(
                id=self._mcp_cooldown_id(owner_id, account_id), owner_id=owner_id, account_id=account_id,
                state="mcp_cooldown", data={"retry_at": retry_at}, created_at=now, updated_at=now, version=0,
            )
            session.execute(statement.on_conflict_do_update(
                index_elements=[row.c.id],
                set_={"data": statement.excluded.data, "updated_at": now, "version": row.c.version + 1},
                where=row.c.data["retry_at"].as_float() < retry_at,
            ))

    _RETRY_TRANSIENT_FIELDS = {
        "execution_id", "lease_id", "outputs", "output_asset_ids", "persisted_outputs", "error_code", "error_message",
        "cancel_requested", "requested_outcome", "cleanup_final_state", "cleanup_attempts", "cleanup_next_epoch",
        "upload_attempts", "started_epoch", "stopped_at", "deadline_epoch", "validated_epoch", "budget_reserved",
        "runtime_deleted", "actual_units", "prep_report", "progress", "awaiting_prep",
        "instance_completion_recorded", "instance_id", "instance_state", "instance_bound", "instance_label",
        "requested_instance_id", "account_alias_snapshot", "selection_reason", "allocation_key",
        "shared_instance", "shared_warm_slots", "preferred_instance_id", "shared_instance_owner_id", "billing_kind", "purged_execution_id",
        "hard_deadline_at", "idle_deadline_at", "retained_until", "retention_mode",
        "attempt_id", "runtime_id", "request_id", "stage", "worker_timings", "output_bytes",
        "started_at", "finished_at", "poll_retry_count", "poll_retry_at", "gpu_reported", "gpu_diagnostics",
        "poll_last_error", "runtime_logs", "poll_next_at", "mcp_poll_interval", "mcp_rate_limited",
        "queue_state", "queue_gpu", "queue_message",
        "claim_token", "claim_until",
        "ccu_after", "ccu_attribution", "ccu_source", "ccu_baseline_lease", "ccu_before", "ccu_before_at", "ccu_overlap",
    }

    def _prepare_retry_inputs(self, original: dict) -> _RetryInputs:
        snapshot = original.get("snapshot")
        files = copy.deepcopy(snapshot.get("input_files")) if isinstance(snapshot, dict) else None
        owner_id = original["owner_id"]
        assets = {}

        def own_asset(asset_id):
            if owner_id is None:
                return None
            if asset_id not in assets:
                assets[asset_id] = self.store.get("assets", asset_id, owner_id)
            return assets[asset_id]

        restore_input_files({"input_files": files}, original["project_id"], own_asset, self)
        return _RetryInputs(
            original["id"], owner_id, original["project_id"], original.get("version", 0), files, assets,
        )

    @staticmethod
    def _retry_attempt_provider(data, state):
        if state not in {"failed", "cancelled"}:
            raise ValueError("job must be failed or cancelled")
        provider = data.get("provider", (data.get("execution_policy") or {}).get("provider", "mock"))
        if provider not in {"mock", "colab"}:
            raise ValueError("unsupported provider for same-job retry")
        snapshot = data.get("snapshot") or {}
        if (
            data.get("prep")
            or any(snapshot.get(k) or data.get(k) for k in ("system_smoke", "workflow_smoke", "prep"))
            or (data.get("request_body") or {}).get("kind")
        ):
            raise ValueError("special job requires its confirmation entry")
        return provider

    def prepare_retry_attempt(self, original: dict, key: str | None) -> _RetryInputs:
        """Validate and encode compacted reference images before taking admission or write locks."""
        if not key or len(key) > 200:
            raise ValueError("idempotency key required")
        self._retry_attempt_provider(original, original.get("state"))
        return self._prepare_retry_inputs(original)

    @staticmethod
    def _auto_retry_allowed(data, state, expected_attempt_id):
        return (
            state in {"cleaning_up", "cleanup_pending", "failed"} and not data.get("cancel_requested")
            and (expected_attempt_id is ... or data.get("attempt_id") == expected_attempt_id)
        )

    def _prepare_auto_retry(self, job_id, owner_id, expected_attempt_id):
        original = self.get("jobs", job_id, owner_id)
        if original is None or original["owner_id"] != owner_id:
            raise KeyError(job_id)
        if not self._auto_retry_allowed(original, original.get("state"), expected_attempt_id):
            return None
        return self._prepare_retry_inputs(original)

    @staticmethod
    def _has_retry_lease(session, job_id, owner_id):
        return session.scalar(
            select(GpuLeaseRow.id).where(
                ((GpuLeaseRow.owner_id == owner_id) & ~GpuLeaseRow.data["shared_keepalive"].as_boolean().is_(True))
                | ((GpuLeaseRow.owner_id == "owner") & GpuLeaseRow.data["shared_keepalive"].as_boolean().is_(True)
                   & (GpuLeaseRow.data["active_job_owner_id"].as_string() == owner_id)),
                GpuLeaseRow.data["owner_job_id"].as_string() == job_id,
                GpuLeaseRow.state.is_distinct_from("deleted"),
            ).limit(1)
        ) is not None

    @staticmethod
    def _retry_data(job, prepared):
        if (job.id, job.owner_id, job.project_id, job.version) != (
            prepared.job_id, prepared.owner_id, prepared.project_id, prepared.version,
        ):
            raise ValueError("job changed while preparing retry")
        data = copy.deepcopy(job.data)
        if prepared.assets:
            data["snapshot"]["input_files"] = prepared.files
        return data

    def _recheck_retry_assets(self, session, job, prepared):
        for asset_id, original in prepared.assets.items():
            row = session.scalar(
                select(AssetRow).where(AssetRow.id == asset_id, AssetRow.owner_id == job.owner_id)
                .with_for_update(read=True)
            )
            asset = self.store._row(row)
            validate_input_asset(asset, job.project_id)
            if any(asset.get(field) != original.get(field) for field in ("storage_key", "mime", "sha256")):
                raise APIError("INPUT_ASSET_CHANGED", "参考图内容已变更，请重新选择参考图", 409)

    def retry_attempt(
        self, job_id, owner_id, key, *, policy_update: dict | None = None, prepared_inputs: _RetryInputs | None = None,
    ):
        """Requeue a cleaned failed/cancelled job in-place; immutable snapshot and executions survive."""
        if not key or len(key) > 200:
            raise ValueError("idempotency key required")
        if prepared_inputs is None:
            original = self.get("jobs", job_id, owner_id)
            if original is None or original["owner_id"] != owner_id:
                raise KeyError(job_id)
            if key in (original.get("attempt_retry_keys") or []):
                return original
            prepared_inputs = self.prepare_retry_attempt(original, key)
        with self.store.db_lock(), self.store.Session.begin() as session:
            job = session.scalar(
                select(GpuJobRow).where(GpuJobRow.id == job_id, GpuJobRow.owner_id == owner_id).with_for_update()
            )
            if not job:
                raise KeyError(job_id)
            data = job.data
            keys = data.get("attempt_retry_keys") or []
            if key in keys:
                return self._row(job)
            provider = self._retry_attempt_provider(data, job.state)
            data = self._retry_data(job, prepared_inputs)
            history = data.get("attempt_history") or []
            history.append(
                {k: copy.deepcopy(v) for k, v in data.items() if k not in {"snapshot", "request_body", "attempt_history", "attempt_retry_keys"}}
            )
            for k in self._RETRY_TRANSIENT_FIELDS | {
                "account_id", "archived_at", "exhausted_spec_keys", "alloc_retry_count", "alloc_retry_at",
                "requested_spec", "avoid_instance_ids", "drive_account_id", "prep_job_id", "prep_seconds",
            }:
                data.pop(k, None)
            if policy_update is not None:
                data["execution_policy"] = copy.deepcopy(policy_update["execution_policy"])
                data["requested_account_id"] = policy_update.get("requested_account_id")
                data["requested_instance_id"] = policy_update.get("requested_instance_id")
                if policy_update.get("drive_account_id"):
                    data["drive_account_id"] = policy_update["drive_account_id"]
                if policy_update.get("max_runtime_minutes") is not None:
                    data["max_runtime_minutes"] = int(policy_update["max_runtime_minutes"])
                for field in ("estimated_units", "unit_rate", "budget_units", "preferred_instance_id",
                              "shared_instance", "shared_instance_owner_id", "billing_kind"):
                    if field in policy_update:
                        data[field] = policy_update[field]
            else:
                policy = data.get("execution_policy")
                if isinstance(policy, Mapping) and (
                    "instance_id" in policy or "requested_instance_id" in policy or policy.get("allocation") == "existing"
                ):
                    data["execution_policy"] = {
                        **policy,
                        "instance_id": None,
                        "requested_instance_id": None,
                        **({"allocation": "auto"} if policy.get("allocation") == "existing" else {}),
                    }
            data.update(state="queued", attempt_history=history, attempt_retry_keys=[*keys, key], attempt_id=key)
            # SQLite ignores FOR UPDATE, so also fence concurrent writes by version.
            result = session.execute(
                update(GpuJobRow).where(GpuJobRow.id == job_id, GpuJobRow.version == job.version).values(
                    data=data, state="queued", instance_id=None, account_id=None,
                    version=job.version + 1, updated_at=utcnow(),
                )
            )
            if result.rowcount != 1:
                current = session.get(GpuJobRow, job_id, populate_existing=True)
                if current and key in (current.data.get("attempt_retry_keys") or []):
                    return self._row(current)
                raise ValueError("job changed while preparing retry")
            # Recheck against the same transaction that publishes the retry.
            if self._has_retry_lease(session, job_id, owner_id):
                raise ValueError("lease cleanup must be confirmed before retry")
            self._recheck_retry_assets(session, job, prepared_inputs)
            retry_msg = (
                "Mock retry attempt queued; previous evidence retained"
                if provider == "mock"
                else (
                    "已更新云参数并原地重新入队重试，保留上次失败记录"
                    if policy_update is not None
                    else "任务已原地重新入队重试，保留上次失败记录"
                )
            )
            session.add(
                GpuEventRow(
                    id=str(uuid.uuid4()),
                    owner_id=owner_id,
                    project_id=job.project_id,
                    state="queued",
                    version=0,
                    created_at=utcnow(),
                    updated_at=utcnow(),
                    data={"job_id": job_id, "state": "queued", "message": retry_msg},
                )
            )
            if data.get("batch_id"):
                self._refresh_batch(session, data["batch_id"], owner_id)
            session.flush()
            return self._row(job)

    def requeue_allocation_retry(
        self,
        job_id: str,
        owner_id: str,
        *,
        retry_count: int,
        retry_at: float,
        queue_gpu: str,
        message: str,
        queue_state: str = "allocation_retry",
        reset_exhausted: bool = False,
        avoid_instance_id: str | None = None,
        expected_attempt_id=...,
    ):
        """Atomically requeue a cleaned capacity/create-failed Colab job after a cooldown backoff."""
        retry_key = f"alloc-retry-{retry_count}-{uuid.uuid4().hex[:12]}"
        prepared = self._prepare_auto_retry(job_id, owner_id, expected_attempt_id)
        if prepared is None:
            return None
        with self.store.db_lock(), self.store.Session.begin() as session:
            job = session.scalar(
                select(GpuJobRow).where(GpuJobRow.id == job_id, GpuJobRow.owner_id == owner_id).with_for_update()
            )
            if not job:
                raise KeyError(job_id)
            if job.version != prepared.version or not self._auto_retry_allowed(job.data, job.state, expected_attempt_id):
                return None
            if self._has_retry_lease(session, job_id, owner_id):
                return None
            data = self._retry_data(job, prepared)
            policy = data.get("execution_policy")
            # Preserve an explicit user-pinned account, but clear any auto-selected
            # account so subsequent retries can fail over across the owner's pool.
            explicit_account = data.get("requested_account_id") or (
                policy.get("account_id") if isinstance(policy, Mapping) else None
            )
            account_id = explicit_account or None
            data["account_id"] = account_id
            keys = data.get("attempt_retry_keys") or []
            history = data.get("attempt_history") or []
            history.append(
                {k: copy.deepcopy(v) for k, v in data.items() if k not in {"snapshot", "request_body", "attempt_history", "attempt_retry_keys"}}
            )
            # Keep bounded audit tails so unlimited retries (-1) never bloat the SQLite JSON payload.
            if len(history) > 30:
                history = history[-30:]
            next_keys = [*keys, retry_key]
            if len(next_keys) > 50:
                next_keys = next_keys[-50:]
            for k in self._RETRY_TRANSIENT_FIELDS:
                data.pop(k, None)
            if avoid_instance_id:
                avoid = [item for item in (data.get("avoid_instance_ids") or []) if item != avoid_instance_id]
                avoid.append(avoid_instance_id)
                data["avoid_instance_ids"] = avoid[-20:]
            if reset_exhausted:
                data.pop("exhausted_spec_keys", None)
                data.pop("requested_spec", None)
            policy = data.get("execution_policy")
            if isinstance(policy, Mapping) and (
                "instance_id" in policy or "requested_instance_id" in policy or policy.get("allocation") == "existing"
            ):
                data["execution_policy"] = {
                    **policy,
                    "instance_id": None,
                    "requested_instance_id": None,
                    **({"allocation": "auto"} if policy.get("allocation") == "existing" else {}),
                }
            data.update(
                state="waiting_for_capacity",
                alloc_retry_count=retry_count,
                alloc_retry_at=retry_at,
                queue_state=queue_state,
                queue_gpu=queue_gpu,
                queue_message=message,
                attempt_history=history,
                attempt_retry_keys=next_keys,
                attempt_id=retry_key,
            )
            job.data = data
            job.state = "waiting_for_capacity"
            job.instance_id = None
            job.account_id = account_id
            job.version += 1
            job.updated_at = utcnow()
            self._recheck_retry_assets(session, job, prepared)
            session.add(
                GpuEventRow(
                    id=str(uuid.uuid4()),
                    owner_id=owner_id,
                    project_id=job.project_id,
                    state="waiting_for_capacity",
                    version=0,
                    created_at=utcnow(),
                    updated_at=utcnow(),
                    data={"job_id": job_id, "state": "waiting_for_capacity", "message": message},
                )
            )
            if data.get("batch_id"):
                self._refresh_batch(session, data["batch_id"], owner_id)
            session.flush()
            return self._row(job)

    def requeue_spec_fallback(
        self,
        job_id: str,
        owner_id: str,
        exhausted_spec_keys: list[str],
        next_spec: dict,
        message: str,
        *,
        expected_attempt_id=...,
    ):
        """Atomically requeue a cleaned capacity-failed Colab job onto a fallback GPU spec."""
        retry_key = f"spec-fallback-{len(exhausted_spec_keys)}-{uuid.uuid4().hex[:12]}"
        prepared = self._prepare_auto_retry(job_id, owner_id, expected_attempt_id)
        if prepared is None:
            return None
        with self.store.db_lock(), self.store.Session.begin() as session:
            job = session.scalar(
                select(GpuJobRow).where(GpuJobRow.id == job_id, GpuJobRow.owner_id == owner_id).with_for_update()
            )
            if not job:
                raise KeyError(job_id)
            if job.version != prepared.version or not self._auto_retry_allowed(job.data, job.state, expected_attempt_id):
                return None
            if self._has_retry_lease(session, job_id, owner_id):
                return None
            data = self._retry_data(job, prepared)
            # GPU fallback keeps the selected Google identity across validation
            # and the next instance allocation. Older rows may store it only in
            # the typed column.
            account_id = job.account_id or data.get("account_id")
            if account_id is not None:
                data["account_id"] = account_id
            keys = data.get("attempt_retry_keys") or []
            history = data.get("attempt_history") or []
            history.append(
                {k: copy.deepcopy(v) for k, v in data.items() if k not in {"snapshot", "request_body", "attempt_history", "attempt_retry_keys"}}
            )
            for k in self._RETRY_TRANSIENT_FIELDS:
                data.pop(k, None)
            policy = data.get("execution_policy")
            if isinstance(policy, Mapping) and ("instance_id" in policy or "requested_instance_id" in policy):
                data["execution_policy"] = {**policy, "instance_id": None, "requested_instance_id": None}
            data.update(
                state="queued",
                exhausted_spec_keys=list(exhausted_spec_keys),
                requested_spec=copy.deepcopy(next_spec),
                attempt_history=history,
                attempt_retry_keys=[*keys, retry_key],
                attempt_id=retry_key,
            )
            job.data = data
            job.state = "queued"
            job.instance_id = None
            job.account_id = account_id
            job.version += 1
            job.updated_at = utcnow()
            self._recheck_retry_assets(session, job, prepared)
            session.add(
                GpuEventRow(
                    id=str(uuid.uuid4()),
                    owner_id=owner_id,
                    project_id=job.project_id,
                    state="queued",
                    version=0,
                    created_at=utcnow(),
                    updated_at=utcnow(),
                    data={"job_id": job_id, "state": "queued", "message": message},
                )
            )
            if data.get("batch_id"):
                self._refresh_batch(session, data["batch_id"], owner_id)
            session.flush()
            return self._row(job)

    def prepare_execution(self, job_id, owner_id, lease_id, now):
        """Persist execution identity before start, atomically with its attempt record."""
        with self.store.db_lock(), self.store.Session.begin() as session:
            job=session.scalar(select(GpuJobRow).where(GpuJobRow.id==job_id,GpuJobRow.owner_id==owner_id).with_for_update())
            lease=session.get(GpuLeaseRow,lease_id)
            if not job or not lease or not self._job_resource(lease, owner_id, job_id):
                raise KeyError(job_id)
            if job.state!='loading':
                raise ValueError('job is not ready to start')
            lease_data = lease.data or {}
            lease_owner_job = lease_data.get('owner_job_id')
            if lease_owner_job is not None and lease_owner_job != job_id:
                raise ValueError('lease does not belong to job')
            if job.data.get('lease_id') not in {None, lease_id}:
                raise ValueError('job lease identity mismatch')
            if lease.state not in {'creating', 'active', 'busy'}:
                raise ValueError('lease is not active')
            job_account = job.data.get('account_id') or job.account_id
            lease_account = lease_data.get('account_id') or lease.account_id
            if job_account is not None and lease_account is not None and job_account != lease_account:
                raise ValueError('lease account mismatch')
            job_instance = job.data.get('instance_id') or job.instance_id
            lease_instance = lease_data.get('instance_id') or lease.instance_id
            if job_instance is not None and lease_instance is not None and job_instance != lease_instance:
                raise ValueError('lease instance mismatch')
            existing_execution_id = job.data.get('execution_id')
            if existing_execution_id:
                execution = session.get(GpuExecutionRow, existing_execution_id)
                if execution is None or execution.owner_id != owner_id:
                    raise ValueError('execution association mismatch')
                expected = {'job_id': job_id, 'lease_id': lease_id,
                            'instance_id': job_instance or lease_instance,
                            'account_id': job_account or lease_account}
                for key, expected_value in expected.items():
                    json_value = (execution.data or {}).get(key)
                    typed_value = getattr(execution, key, None)
                    if json_value not in (None, '') and typed_value not in (None, '') and json_value != typed_value:
                        raise ValueError('execution association conflict')
                    value = json_value if json_value not in (None, '') else typed_value
                    if expected_value not in (None, '') and value != expected_value:
                        raise ValueError('execution association mismatch')
                return self._row(job)
            execution_id=str(uuid.uuid4())
            attempt=int(job.data.get('attempt_number') or 0)+1
            job.data={**job.data,'execution_id':execution_id,'attempt_number':attempt}
            job.version+=1
            job.updated_at=utcnow()
            lease_data = lease.data or {}
            instance_id = job.data.get('instance_id') or lease_data.get('instance_id') or lease.instance_id
            account_id = job.data.get('account_id') or lease_data.get('account_id') or lease.account_id
            session.add(GpuExecutionRow(id=execution_id,owner_id=owner_id,project_id=job.project_id,
                account_id=account_id,instance_id=instance_id,
                state='starting',version=0,created_at=utcnow(),updated_at=utcnow(),
                data={'job_id':job_id,'lease_id':lease_id,'attempt':attempt,
                      'worker_session_id':lease_id,'started_at':now,'state':'starting',
                      'instance_id':instance_id,'account_id':account_id}))
            session.flush()
            return self._row(job)

    def transition_job(
        self,
        job_id,
        owner_id,
        state,
        message,
        patch,
        now,
        expected_state=None,
        expected_execution_id=...,
        expected_attempt_id=...,
    ):
        """Commit job, execution, batch aggregate and audit event together."""
        progress=patch.get('progress')
        if progress is not None and (isinstance(progress,bool) or not isinstance(progress,(int,float)) or not 0<=progress<=1):
            raise ValueError('progress必须在0到1之间')
        # Waiting -> cancelled is only a shortcut for a job with no binding.
        # Claim and handoff can attach a lease without changing the job state.
        quick_cancel = (
            state == "cancelled" and patch.get("cancel_requested")
            and expected_state in {"queued", "waiting_for_capacity"}
        )
        guard = self.store.admission_lock(timeout=2.0) if quick_cancel else nullcontext(True)
        with guard as acquired, self.store.db_lock(), self.store.Session.begin() as session:
            if not acquired:
                raise APIError("ACCOUNT_BUSY", "资源分配正在进行，请稍后重试取消", 503, True)
            job=session.scalar(select(GpuJobRow).where(GpuJobRow.id==job_id,GpuJobRow.owner_id==owner_id).with_for_update())
            if not job:
                raise KeyError(job_id)
            if (quick_cancel and job.state not in TERMINAL_STATES
                    and (expected_attempt_id is ... or job.data.get("attempt_id") == expected_attempt_id)
                    and (job.state != expected_state or job.instance_id or job.data.get("instance_id")
                         or job.data.get("lease_id") or job.data.get("execution_id"))):
                # Leave an in-flight claim or execution intact for normal purge
                # and accounting. Do not create a terminal event prematurely.
                job.data = dict(job.data, cancel_requested=True, requested_outcome="cancelled")
                job.version += 1
                job.updated_at = utcnow()
                return self._row(job)
            if expected_state is not None and job.state!=expected_state:
                return self._row(job)
            if expected_execution_id is not ... and job.data.get('execution_id')!=expected_execution_id:
                return self._row(job)
            if expected_attempt_id is not ... and job.data.get('attempt_id')!=expected_attempt_id:
                return self._row(job)
            if job.state in TERMINAL_STATES:
                return self._row(job)
            job.state=state
            job.data={**job.data,**copy.deepcopy(patch),'state':state}
            if state in TERMINAL_STATES:
                compact_input_files(job.data.get('snapshot'))
            for field in ("account_id", "instance_id"):
                if field in patch:
                    setattr(job, field, patch[field])
            job.version+=1
            job.updated_at=utcnow()
            execution_id=job.data.get('execution_id')
            if execution_id and state in TERMINAL_STATES|{'running','uploading'}:
                execution=session.get(GpuExecutionRow,execution_id)
                if execution and execution.owner_id!=owner_id:
                    raise ValueError('execution owner mismatch')
                if execution and execution.data.get('job_id') not in {None,job_id}:
                    raise ValueError('execution job identity mismatch')
                if execution:
                    changes={'state':state}
                    if state in TERMINAL_STATES:
                        changes.update(finished_at=now,error_code=job.data.get('error_code'))
                    execution.state=state
                    execution.data={**execution.data,**changes}
                    execution.version+=1
                    execution.updated_at=utcnow()
            data={'job_id':job_id,'state':state,'message':message}
            if progress is not None:
                data['progress']=progress
            session.add(GpuEventRow(id=str(uuid.uuid4()),owner_id=owner_id,
                project_id=job.project_id,state=state,data=data,version=0,
                created_at=utcnow(),updated_at=utcnow()))
            if job.data.get('batch_id'):
                self._refresh_batch(session,job.data['batch_id'],owner_id)
            session.flush()
            return self._row(job)

    def event(self, job_id, owner_id, state, message, progress=None):
        job = self.get("jobs", job_id, owner_id)
        if job is None:
            raise KeyError(job_id)
        if progress is not None and (
            isinstance(progress, bool) or not isinstance(progress, (int, float)) or not 0 <= progress <= 1
        ):
            raise ValueError("progress必须在0到1之间")
        data = {"job_id": job_id, "message": message, "state": state}
        if progress is not None:
            data["progress"] = progress
        return self.create("events", owner_id, data, project_id=job.get("project_id"))
