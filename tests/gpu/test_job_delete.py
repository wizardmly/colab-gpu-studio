"""Permanent job deletion keeps accounting, credentials and user uploads independent."""

import hashlib
import io
import time
import uuid
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from app.atelier_routes import config_id
from app.common import current_user, get_store
from app.config import settings
from app.db import Store
from app.gpu.cache_gc import run_cache_gc
from app.gpu.output_protocol import output_storage_metadata
from app.gpu.repository import Repository
from app.main import app
from app.storage import asset_path, save_asset, thumbnail_path
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import event
from sqlalchemy.dialects import postgresql


@pytest.fixture
def context(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setenv("GPU_UNIT_RATE", "1")
    store = Store("sqlite://")
    repo = Repository(store)
    store.create("projects", "owner", {"title": "Test"}, record_id="project")
    monkeypatch.setitem(app.dependency_overrides, get_store, lambda: store)
    monkeypatch.setitem(app.dependency_overrides, current_user, lambda: {"id": "owner", "role": "admin"})
    client = TestClient(app)
    yield repo, client
    client.close()
    store.engine.dispose()


def job(repo, state="completed", owner="owner", **data):
    return repo.create("jobs", owner, {"state": state, "provider": "colab", **data}, project_id="project")["id"]


def output(repo, job_id, owner="owner", **data):
    aid = uuid.uuid4().hex
    asset = repo.store.create("assets", owner, {
        "source_job_id": job_id, "storage_key": f"artifacts/{aid}.data",
        "filename": "result.mp4", "mime": "video/mp4", "size": 6, **data,
    }, record_id=aid, project_id="project")
    path = asset_path(asset)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"result")
    path.with_suffix(".json").write_text("{}", encoding="utf-8")
    thumb = thumbnail_path(asset)
    thumb.parent.mkdir(parents=True, exist_ok=True)
    thumb.write_bytes(b"thumbnail")
    return asset


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
def test_default_removes_only_history_and_retains_both_ledgers(context, state):
    repo, client = context
    jid = job(repo, state)
    repo.event(jid, "owner", state, "history")
    repo.create("executions", "owner", {"job_id": jid, "state": state})
    asset = output(repo, jid)
    repo.record_usage_once("owner", {
        "job_id": jid, "units_estimate": 4.25, "units_actual": 4, "created_epoch": time.time(),
    })
    segment = repo.create("instance_usage_segments", "owner", {"job_id": jid, "actual_units": 4})
    workflow = repo.create("workflows", "owner", {
        "workflow_key": "delete-test", "workflow_version": 1, "state": "validated",
        "manifest": {}, "last_smoke_job_id": jid,
    })
    before = client.get("/api/gpu/usage").json()["data"]
    response = client.delete(f"/api/gpu/jobs/{jid}")
    assert response.status_code == 200
    assert response.json()["data"] == {
        "deleted": True, "job_id": jid, "deleted_output_ids": [], "deleted_output_count": 0,
    }
    assert client.get(f"/api/gpu/jobs/{jid}").status_code == 404
    assert not repo.list("events") and not repo.list("executions")
    assert client.get(f"/api/assets/{asset['id']}/download").content == b"result"
    assert repo.list("instance_usage_segments") == [segment]
    for path in ("/api/gpu/jobs", "/api/assets?project_id=project", "/api/gpu/usage", "/api/gpu/workflows",
                 f"/api/gpu/workflows/{workflow['id']}/activation"):
        assert client.get(path).status_code == 200
    after = client.get("/api/gpu/usage").json()["data"]
    for field in ("daily_estimated_units", "monthly_estimated_units", "estimated_units"):
        assert after[field] == before[field] == 4.25
    assert after["actual_units"] == before["actual_units"] == 4
    assert after["ledger"] == before["ledger"]
    assert after["reconciliation"]["measured_jobs"] == 1


def test_opt_in_deletes_local_artifacts_but_never_uploads_foreign_or_unrelated_assets(context):
    repo, client = context
    image = io.BytesIO()
    Image.new("RGB", (8, 8)).save(image, "PNG")
    ref = save_asset(repo.store, "owner", "project", image.getvalue(), "upload.png")
    jid = job(repo, asset_ids=[ref["id"]], output_asset_ids=[ref["id"]])
    repo.store.update("assets", ref["id"], {"gpu_job_id": jid}, "owner")
    other = output(repo, job(repo), gpu_job_id=jid)
    foreign = output(repo, jid, owner="someone")
    event_row = repo.create("events", "someone", {"job_id": jid})
    execution = repo.create("executions", "someone", {"job_id": jid})
    drive = repo.create("files", "owner", {"job_id": jid, "remote_id": "drive"})
    asset = output(repo, jid, drive_file_id="drive", drive_verified=True)
    missing = output(repo, jid, local_state="evicted")
    asset_path(missing).unlink()
    legacy = repo.store.create("assets", "owner", {
        "gpu_job_id": jid, "storage_key": "legacy/result.png", "mime": "image/png",
    }, project_id="project")
    response = client.delete(f"/api/gpu/jobs/{jid}?delete_outputs=true")
    assert response.status_code == 200
    result = response.json()["data"]
    assert result["deleted_output_count"] == 3
    assert set(result["deleted_output_ids"]) == {asset["id"], missing["id"], legacy["id"]}
    for deleted in (asset, missing, legacy):
        assert repo.store.get("assets", deleted["id"]) is None
        path = asset_path(deleted)
        assert not path.exists() and not path.with_suffix(".json").exists()
        assert not thumbnail_path(deleted).exists()
    for kept in (ref, other, foreign):
        assert repo.store.get("assets", kept["id"]) and asset_path(kept).exists()
    assert repo.list("events") == [event_row] and repo.list("executions") == [execution]
    assert repo.list("files") == [drive]


@pytest.mark.parametrize("state", ["queued", "running", "loading", "cleaning_up", "cleanup_pending", "unknown"])
def test_non_terminal_jobs_are_never_deleted(context, state):
    repo, client = context
    jid = job(repo, state)
    response = client.delete(f"/api/gpu/jobs/{jid}?delete_outputs=true")
    assert response.status_code == 409 and response.json()["code"] == "JOB_ACTIVE"
    assert jid[:8] in response.json()["message"]
    assert repo.get("jobs", jid)["state"] == state


@pytest.mark.parametrize("kind,field", [
    ("instances", "current_job_id"), ("leases", "current_job_id"), ("leases", "owner_job_id"),
    ("leases", "job_id"), ("leases", "lease_id"),
])
def test_live_binding_blocks_single_and_whole_batch(context, kind, field):
    repo, client = context
    first, jid = job(repo, archived_at="today"), job(repo, archived_at="today")
    if field == "lease_id":
        lease = repo.create(kind, "owner", {"state": "active"})
        repo.update("jobs", jid, {"lease_id": lease["id"]})
    else:
        repo.create(kind, "owner", {"state": "busy", field: jid})
    for response in (client.delete(f"/api/gpu/jobs/{jid}"),
                     client.post("/api/gpu/jobs/batch-delete", json={"job_ids": [first, jid]})):
        assert response.status_code == 409 and response.json()["code"] == "JOB_ACTIVE"
        assert jid[:8] in response.json()["message"]
    assert len(repo.list("jobs")) == 2
    listed = client.get("/api/gpu/jobs").json()["data"]
    assert [row["id"] for row in listed if row.get("deletion_blocked")] == [jid]


@pytest.mark.parametrize("invalid,status", [("running", 409), ("foreign", 404), ("missing", 404)])
def test_batch_is_atomic_and_owner_scoped(context, invalid, status):
    repo, client = context
    first = job(repo, archived_at="yesterday")
    asset = output(repo, first)
    repo.event(first, "owner", "completed", "keep")
    second = job(repo, owner="other") if invalid == "foreign" else job(repo, invalid) if invalid == "running" else "missing"
    before = repo.list("jobs")
    assert client.delete(f"/api/gpu/jobs/{second}?delete_outputs=true").status_code == status
    response = client.post("/api/gpu/jobs/batch-delete", json={"job_ids": [first, second], "delete_outputs": True})
    assert response.status_code == status
    assert repo.list("jobs") == before
    assert repo.list("events") and repo.store.list("assets") == [asset] and asset_path(asset).exists()


@pytest.mark.parametrize("bad", [
    {"job_ids": []}, {"job_ids": ["a", " a "]}, {"job_ids": ["  "]}, {"job_ids": [1]},
    {"job_ids": [str(i) for i in range(201)]}, {"job_ids": ["a"], "delete_outputs": "true"},
    {"job_ids": ["a"], "other": True},
])
def test_batch_rejects_invalid_input(context, bad):
    _, client = context
    assert client.post("/api/gpu/jobs/batch-delete", json=bad).status_code == 422


@pytest.mark.parametrize("cascade", [False, True])
def test_batch_success(context, cascade):
    repo, client = context
    ids = [job(repo, state, archived_at="today") for state in ("failed", "completed")]
    assets = [output(repo, jid) for jid in ids]
    body = {"job_ids": ids}
    if cascade:
        body["delete_outputs"] = True
    response = client.post("/api/gpu/jobs/batch-delete", json=body)
    assert response.status_code == 200
    assert response.json()["data"] == {
        "deleted_ids": ids, "deleted_count": 2, "deleted_output_count": 2 if cascade else 0,
        "deleted_output_ids": sorted(asset["id"] for asset in assets) if cascade else [],
    }
    assert not repo.list("jobs")
    assert all(asset_path(asset).exists() != cascade for asset in assets)


def test_rollback_leaves_files_and_rows_intact(context):
    repo, _ = context
    jid = job(repo)
    asset = output(repo, jid)
    repo.event(jid, "owner", "completed", "keep")

    @event.listens_for(repo.store.Session, "before_commit", once=True)
    def fail_commit(session):
        session.flush()
        raise RuntimeError("commit failed")

    with pytest.raises(RuntimeError, match="commit failed"):
        repo.delete_jobs("owner", [jid], delete_outputs=True)
    assert repo.get("jobs", jid) and repo.list("events") and repo.store.list("assets") == [asset]
    assert asset_path(asset).exists() and thumbnail_path(asset).exists()


def test_recheck_after_retry_and_protect_real_activation_evidence(context):
    repo, client = context
    jid = job(repo, "failed", provider="mock")
    original = repo.get("jobs", jid)
    prepared = repo.prepare_retry_attempt(original, "key")
    repo.retry_attempt(jid, "owner", "key", prepared_inputs=prepared)
    assert client.delete(f"/api/gpu/jobs/{jid}").status_code == 409
    smoke = job(repo, workflow_smoke=True, smoke_accepted=True)
    repo.create("workflows", "owner", {
        "workflow_key": "real", "workflow_version": 1, "state": "validated",
        "smoke_job_id": smoke, "smoke_test_kind": "real", "smoke_test_passed": True,
    })
    response = client.delete(f"/api/gpu/jobs/{smoke}")
    assert response.status_code == 409 and smoke[:8] in response.json()["message"]
    assert repo.get("jobs", smoke)


def test_retained_verified_drive_output_is_still_evictable(context, monkeypatch):
    repo, client = context
    monkeypatch.setenv("GPU_STORAGE", "drive")
    monkeypatch.setattr(settings, "local_artifact_cache_max_mb", 1)
    monkeypatch.setattr(settings, "local_artifact_cache_min_age_s", 0)
    repo.create("accounts", "owner", {}, record_id="disk")
    repo.create("credentials", "owner", {
        "account_id": "disk", "purpose": "drive", "encrypted_refresh_token": "offline",
    })
    jid = job(repo)
    content = b"v" * (1024**2 + 1)
    sha = hashlib.sha256(content).hexdigest()
    asset = output(repo, jid, size=len(content), sha256=sha, local_state="cached",
                   drive_account_id="disk", drive_file_id="remote", drive_binding_version=1,
                   cloud_record={"verified": True, "id": "remote", "sha256": sha, "size": len(content)})
    path = asset_path(asset)
    path.write_bytes(content)
    assert client.delete(f"/api/gpu/jobs/{jid}").status_code == 200
    assert path.exists() and repo.store.get("assets", asset["id"])["source_job_eviction_ready"] is True
    assert "source_job_eviction_ready" not in client.get("/api/gpu/gallery").json()["data"][0]
    state = run_cache_gc(repo.store)
    assert state["evicted_artifact_count"] == 1 and state["cache_used_bytes"] == 0
    assert repo.store.get("assets", asset["id"])["local_state"] == "evicted"
    assert not path.exists() and not path.with_suffix(".json").exists()


@pytest.mark.parametrize("fields", [
    {"provider": "mock"}, {"workflow_smoke": True}, {"snapshot": {"workflow_smoke": True}},
    {"atelier_project_id": "pending", "atelier_export_attempts": 2},
])
def test_source_gate_survives_deletion_and_untrusted_metadata(context, monkeypatch, fields):
    repo, client = context
    monkeypatch.setenv("STUDIO_ATELIER_ENABLED", "1")
    repo.store.create("provider_credentials", "owner", {"auto_export": True}, record_id=config_id("owner"))
    jid = job(repo, **fields)
    marker = {"source_job_eviction_ready": True}
    assert "source_job_eviction_ready" not in output_storage_metadata(marker, None, mock=False)
    asset = output(repo, jid, **marker)
    assert client.delete(f"/api/gpu/jobs/{jid}").status_code == 200
    assert "source_job_eviction_ready" not in repo.store.get("assets", asset["id"])


@pytest.mark.parametrize("snapshot", [True, False])
def test_cascade_rejects_inputs_of_live_jobs_atomically(context, snapshot):
    repo, client = context
    first, source = job(repo), job(repo)
    asset = output(repo, source)
    aid = asset["id"]
    data = {"snapshot": {"input_files": [{"asset_id": aid}]}} if snapshot else {"request_body": {"asset_ids": [aid]}}
    consumer = job(repo, "running", **data)
    job(repo, "queued", owner="foreign", **data)
    body = {"job_ids": [first, source], "delete_outputs": True}
    response = client.post("/api/gpu/jobs/batch-delete", json=body)
    assert response.status_code == 409 and response.json()["code"] == "ASSET_IN_USE"
    assert aid[:8] in response.json()["message"] and consumer[:8] in response.json()["message"]
    assert repo.get("jobs", first) and repo.get("jobs", source)
    assert repo.store.get("assets", aid) and asset_path(asset).exists()
    repo.update("jobs", consumer, {"state": "cancelled"})
    assert client.post("/api/gpu/jobs/batch-delete", json=body).status_code == 200
    assert not asset_path(asset).exists()


def test_empty_batch_keeps_completed_summary(context):
    repo, client = context
    batch, _ = repo.create_batch("owner", [{"project_id": "project"}], "one", {})
    jid, = batch["job_ids"]
    repo.update("jobs", jid, {"state": "completed"})
    assert client.delete(f"/api/gpu/jobs/{jid}").status_code == 200
    result = client.get(f"/api/gpu/batches/{batch['id']}").json()["data"]
    assert result["jobs"] == [] and result["state"] == "completed"
    assert result["finished_jobs"] == result["counts"]["completed"] == 1


def test_postgres_delete_statement_compilation(context, monkeypatch):
    repo, _ = context
    jid = job(repo)
    output(repo, jid)
    statements = []

    @event.listens_for(repo.store.engine, "before_execute")
    def compile_statement(conn, clauseelement, multiparams, params, execution_options):
        statements.append(str(clauseelement.compile(dialect=postgresql.dialect())))

    # Select PostgreSQL's JSON index expression, leaving the session bound to
    # SQLite (which also supports ->>) for a credential-free execution check.
    with monkeypatch.context() as patch:
        patch.setattr(repo.store, "admission_lock", lambda: nullcontext(True))
        patch.setattr(repo.store, "engine", SimpleNamespace(dialect=postgresql.dialect()))
        repo.delete_jobs("owner", [jid], delete_outputs=True)
    sql = "\n".join(statements)
    assert "FOR UPDATE" in sql and "(data ->> 'job_id')" in sql
    for table in ("gpu_jobs", "gpu_events", "gpu_executions", "assets"):
        assert f"DELETE FROM {table}" in sql
