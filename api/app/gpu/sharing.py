"""Shared GPU eligibility. Callers may supply a policy read in their own transaction."""

from dataclasses import dataclass
from math import inf
from time import time

from app.users import SUPER_ADMIN_ID, accessible_accounts, effective_compute_policy, get_user_row


@dataclass(frozen=True)
class SharedAccessResult:
    can_use: bool = False
    can_manage: bool = False


def evaluate_shared_access(repo, user_id, instance, *, policy=None):
    if instance.get("is_shared") is not True or instance.get("owner_id") != SUPER_ADMIN_ID:
        return SharedAccessResult()
    if user_id == SUPER_ADMIN_ID:
        return SharedAccessResult(True, True)
    if policy is None:
        user = get_user_row(repo, user_id)
        if not user or user.get("enabled") is not True:
            return SharedAccessResult()
        policy = effective_compute_policy(repo, user_id)
    elif not policy.get("enabled"):
        return SharedAccessResult()
    if instance.get("provider") != "mock" and policy.get("allow_real_gpu") is not True:
        return SharedAccessResult()
    scope = instance.get("sharing_scope")
    allowed = scope == "all_enabled"
    if scope == "selected_users":
        allowed = user_id in (instance.get("shared_user_ids") or [])
    if scope == "account_assigned":
        accounts = policy.get("accessible_ids")
        if accounts is None:
            accounts = {a.get("account_id") or a["id"] for a in accessible_accounts(repo, user_id)}
        allowed = instance.get("account_id") in accounts
    return SharedAccessResult(allowed)


# tier, usable GPU memory and host memory in GiB
GPU_CAPABILITY_TABLE = {
    "T4:SHAPE_STANDARD": (1, 15, 12.7),
    "T4:SHAPE_HIGHMEM": (2, 15, 51),
    "L4:SHAPE_STANDARD": (3, 22.5, 53),
    "A100:SHAPE_STANDARD": (4, 40, 83),
    "A100:SHAPE_HIGHMEM": (5, 80, 167),
    "G4:SHAPE_STANDARD": (5, 96, 160),
    "H100:SHAPE_STANDARD": (6, 80, 167),
}


def spec_key(spec):
    spec = (spec or {}).get("key", spec or {})
    shape = str(spec.get("shape") or "STANDARD").upper().removeprefix("SHAPE_")
    return f"{str(spec.get('accelerator') or '').upper()}:SHAPE_{shape}"


def actual_spec(instance):
    return instance.get("runtime_spec_reported") or instance.get("runtime_spec_requested") or {}


def spec_compatible_for_shared(instance, job_spec, resource_profile=None, gpu_selection="workflow"):
    key = spec_key(actual_spec(instance))
    required = spec_key(job_spec)
    if key not in GPU_CAPABILITY_TABLE:
        return False
    tier, vram, ram = GPU_CAPABILITY_TABLE[key]
    profile = resource_profile or {}
    accel = key.split(":")[0]
    if job_spec and required not in GPU_CAPABILITY_TABLE:
        return False
    if gpu_selection == "specific" and accel != required.split(":")[0]:
        return False
    if job_spec and tier < GPU_CAPABILITY_TABLE[required][0]:
        if (
            gpu_selection == "specific"
            or accel not in (profile.get("compatible_accelerators") or [])
            or "HIGHMEM" in required
            or required.split(":")[0] == accel
        ):
            return False
    hw = instance.get("hardware_profile") or {}
    mb = float(hw.get("vram_total_mb", vram * 1024))
    # A nominal 24 GB L4 reports 23034 MiB.
    if (
        mb < float(profile.get("min_vram_mb", 0))
        or round(mb / 1024, 1) < float(profile.get("min_vram_gb", 0)) - 1.5
    ):
        return False
    if float(hw.get("ram_total_mb", ram * 1024)) < float(profile.get("min_ram_gb", 0)) * 1024:
        return False
    warmed = (instance.get("warmup") or {}).get("warmed_workflows", [])
    return profile.get("workflow_key") in warmed or float(hw.get("disk_free_gb", inf)) >= float(
        profile.get("disk_gb", 0)
    )


def healthy_account(account):
    return (
        account.get("enabled", True)
        and not account.get("disconnecting")
        and not account.get("removed")
        and account.get("connected", True)
        and account.get("allow_allocation", True)
        and not any(
            str(account.get(k)).lower() in {"revoked", "needs_reauth", "denylisted", "disabled", "error"}
            for k in ("status", "auth_status", "state")
        )
    )


def colab_connected(repo, account_id):
    from .google import GoogleService

    with GoogleService(repo, SUPER_ADMIN_ID, account_id=account_id) as google:
        return google.status()["colab"]["connected"]


def ccu_depleted(spec, sample, minimum):
    sample = sample or {}
    amount = sample.get("paid_balance")
    if amount is None:
        amount = sample.get("balance")
    return spec_key(spec) != "T4:SHAPE_STANDARD" and amount is not None and float(amount) <= minimum


def warm_catalog(workflows, models, provider):
    """Use the same reviewed, active versions for provisioning and warmup."""
    models = {m["model_id"]: m for m in models if m.get("enabled")}
    selected = {}
    for row in workflows:
        if row["state"] != "published" or row.get("model_id") not in models:
            continue
        if provider == "colab" and (not row.get("review_approved") or row.get("smoke_test_kind") != "real"):
            continue
        key = row["workflow_key"]
        if key not in selected or row.get("active") is True:
            selected[key] = row
    return {
        key: (row, models[row["model_id"]].get("resource_profile") or {}) for key, row in selected.items()
    }


def warm_compatible(inst, row, profile):
    manifest = row.get("manifest") or {}
    profile = dict(profile, workflow_key=row["workflow_key"])
    if manifest.get("compatible_accelerators"):
        profile["compatible_accelerators"] = manifest["compatible_accelerators"]
    return spec_compatible_for_shared(inst, manifest.get("compute_spec"), profile)


def remaining(instance, now):
    deadline = (instance.get("keepalive_policy") or {}).get("deadline_at")
    return inf if deadline is None else max(0, deadline - now)


def compatible_job(instance, job):
    policy = job.get("execution_policy") or {}
    snapshot = job.get("snapshot") or {}
    manifest = snapshot.get("manifest") or {}
    if (
        job.get("prep")
        or snapshot.get("prep")
        or snapshot.get("system_smoke")
        or snapshot.get("workflow_smoke")
    ):
        return False
    if instance.get("provider") != (job.get("provider") or policy.get("provider", "mock")):
        return False
    if (job.get("requested_account_id") or policy.get("account_id")) not in (
        None,
        instance.get("account_id"),
    ):
        return False
    if (job.get("requested_instance_id") or policy.get("instance_id")) not in (None, instance["id"]):
        return False
    if policy.get("queue_mode") == "new_instance" or policy.get("allocation") == "new_instance":
        return False
    profile = dict(snapshot.get("resource_profile") or manifest.get("resource_profile") or {})
    profile.update(workflow_key=job.get("workflow_key"))
    if manifest.get("compatible_accelerators"):
        profile["compatible_accelerators"] = manifest["compatible_accelerators"]
    base = manifest.get("compute_spec")
    requested = policy.get("requested_spec") or job.get("requested_spec") or base
    return spec_compatible_for_shared(instance, base, profile) and spec_compatible_for_shared(
        instance, requested, profile, policy.get("gpu_selection", "workflow")
    )


def rank_shared_instances(instances, job, now=None):
    now = time() if now is None else now

    def score(row):
        warm = row.get("warmup") or {}
        env = job.get("env_key") or job.get("compatibility_signature")
        return (
            job.get("workflow_key") in warm.get("warmed_workflows", []),
            env in warm.get("warmed_env_keys", []),
            -GPU_CAPABILITY_TABLE[spec_key(actual_spec(row))][0],
            remaining(row, now),
        )

    return sorted((i for i in instances if compatible_job(i, job)), key=score, reverse=True)


def queue_depth(jobs, instance_id, exclude=None):
    return sum(
        j["id"] != exclude
        and j["state"] in {"queued", "validating", "waiting_for_capacity"}
        and not j.get("instance_id")
        and not j.get("cancel_requested")
        and (j.get("requested_instance_id") or j.get("preferred_instance_id")) == instance_id
        for j in jobs
    )


def shared_candidates(repo, job, now, config, *, rows=None):
    policy = job.get("execution_policy") or {}
    locked = job.get("requested_instance_id") or policy.get("instance_id")
    idle, waiting = [], []
    jobs = None
    for inst in rows if rows is not None else repo.list("instances", SUPER_ADMIN_ID):
        if inst.get("state") not in {"ready", "retained_idle", "busy", "warming"} or inst.get("dirty_state"):
            continue
        if not inst.get("is_shared") or not compatible_job(inst, job):
            continue
        if not evaluate_shared_access(repo, job["owner_id"], inst).can_use or remaining(inst, now) <= 0:
            continue
        minutes = job.get("estimated_minutes") or 10
        if (
            inst["state"] in {"ready", "retained_idle"}
            and not inst.get("current_job_id")
            and not (inst.get("io_token") and inst.get("io_until", 0) > now)
        ):
            if locked or remaining(inst, now) >= max(600, minutes * 60):
                idle.append(inst)
        else:
            if jobs is None:
                jobs = repo.list(
                    "jobs", states={"queued", "validating", "waiting_for_capacity"}, include_snapshot=False
                )
            depth = queue_depth(jobs, inst["id"], job.get("id"))
            if locked or (
                depth < config.shared_max_queue_depth
                and remaining(inst, now) >= max(900, (depth + 1) * minutes * 60)
            ):
                waiting.append({**inst, "queue_depth": depth})
    return rank_shared_instances(idle, job, now), rank_shared_instances(waiting, job, now)
