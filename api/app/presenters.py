"""Allowlisted public representations; never expose runtime connection handles."""

from .gpu.runtime_logs import public_runtime_logs, runtime_log_text

PUBLIC_JOB_SNAPSHOT_FIELDS = ("workflow_smoke", "resolved_params", "manifest.compute_spec")

_PUBLIC_POLICY_KEYS = (
    "provider",
    "max_runtime_minutes",
    "allocation",
    "account_id",
    "instance_id",
    "lifecycle",
    "retain_idle_minutes",
    "gpu_selection",
    "requested_spec",
    "queue_mode",
    "failure_retry",
    "failure_retry_max",
)


def public_cloud_record(record: dict) -> dict:
    return {k: v for k, v in record.items() if k not in {"account_id", "credential_owner_id", "storage_key"}}


def public_asset(asset):
    private = {
        "storage_key", "owner_id", "drive_account_id", "drive_credential_owner_id", "drive_binding_version",
        "source_job_eviction_ready",
    }
    result = {k: v for k, v in asset.items() if k not in private}
    cloud = asset.get("cloud_record")
    if isinstance(cloud, dict):
        result["cloud_record"] = public_cloud_record(cloud)
    verified = asset.get("drive_verified") is True or (isinstance(cloud, dict) and cloud.get("verified") is True)
    result["local_cached"] = asset.get("local_state") != "evicted"
    result["storage_location"] = "drive_only" if not result["local_cached"] else "drive_cached" if verified else "local"
    return result


def public_job(job, *, include_runtime_logs=False):
    # Only explicit business fields are exposed. Runtime handles/connectionInfo never leave the server.
    keys = {
        "id",
        "project_id",
        "model_id",
        "workflow_key",
        "workflow_version",
        "state",
        "provider",
        "params",
        "resolved_seed",
        "error_code",
        "error_message",
        "created_at",
        "updated_at",
        "archived_at",
        "started_at",
        "completed_at",
        "estimated_units",
        "actual_units",
        "ccu_before",
        "ccu_before_at",
        "ccu_after",
        "ccu_after_at",
        "ccu_attribution",
        "ccu_source",
        "ccu_measured_at",
        "simulated_units",
        "unit_rate",
        "max_runtime_minutes",
        "output_asset_ids",
        "cancel_requested",
        "progress",
        "runtime_deleted",
        "execution_id",
        "attempt_number",
        "batch_id",
        "queue_order",
        "stage",
        "prep",
        "for_job_id",
        "prep_job_id",
        "awaiting_prep",
        "requested_account_id",
        "requested_instance_id",
        "account_id",
        "drive_account_id",
        "account_alias_snapshot",
        "instance_id",
        "instance_label",
        "instance_state",
        "gpu_reported",
        "retained_until",
        "idle_deadline_at",
        "retention_mode",
        "selection_reason",
        "poll_retry_count",
        "mcp_rate_limited",
        "poll_retry_at",
        "alloc_retry_count",
        "alloc_retry_at",
        "queue_state",
        "queue_gpu",
        "queue_message",
    }
    keys.add("shared_instance")
    if job.get("owner_id") != "owner":
        if job.get("shared_instance"):
            keys -= {"account_id", "requested_account_id", "account_alias_snapshot"}
        keys -= {"ccu_before", "ccu_before_at", "ccu_after", "ccu_after_at", "drive_account_id"}
    result = {k: v for k, v in job.items() if k in keys}
    if isinstance(job.get("execution_policy"), dict):
        result["execution_policy"] = {
            k: v for k, v in job["execution_policy"].items() if k in _PUBLIC_POLICY_KEYS
        }
    if job.get("shared_instance") and job.get("owner_id") != "owner":
        result.get("execution_policy", {}).pop("account_id", None)
    if include_runtime_logs:
        result["runtime_logs"] = public_runtime_logs(job.get("runtime_logs"))
        if job.get("poll_last_error"):
            result["poll_last_error"] = runtime_log_text(str(job["poll_last_error"]))[:500]
    result["job_id"] = job["id"]
    result["mock"] = job.get("provider") == "mock"
    result["workflow_smoke"] = job.get("workflow_smoke") is True or (job.get("snapshot") or {}).get("workflow_smoke") is True
    result["resolved_params"] = (job.get("snapshot") or {}).get("resolved_params", {})
    # The requested Colab spec is shown separately from the GPU the worker actually measured.
    requested = (job.get("requested_spec") or (job.get("execution_policy") or {}).get("requested_spec")
                 or ((job.get("snapshot") or {}).get("manifest") or {}).get("compute_spec"))
    if isinstance(requested, dict):
        requested = requested.get("key", requested)
        result["runtime_spec_requested"] = {k: requested[k] for k in ("variant", "accelerator", "shape") if k in requested}
    return result


