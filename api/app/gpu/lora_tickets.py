"""Single-file bearer grants. Drive credentials stay on the API server."""

import hashlib
import secrets
import time

from sqlalchemy import select, update

from app.config import settings
from app.storage import DriveBinding
from app.users import credential_owner_for_account

from .repository import GpuExecutionRow, GpuJobRow


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def grant(repo, job, eid, files):
    origin = settings.site_url.rstrip("/")
    if not origin.startswith("https://"):
        raise ValueError("共享 LoRA 下载需要 HTTPS SITE_URL")
    now = time.time()
    ttl = max(900, min(3600, (job.get("deadline_epoch") or now) - now))
    result, grants = [], {}
    for index, item in enumerate(files):
        token = secrets.token_urlsafe(32)
        grants[_digest(token)] = dict(index=index, expires=now + ttl)
        result.append(dict(item, download_url=f"{origin}/api/gpu/lora-download/{eid}", read_token=token))
    # Serialize issue and redemption so a retry cannot resurrect a consumed grant.
    with repo.store.db_lock(), repo.store.Session.begin() as session:
        execution = session.scalar(
            select(GpuExecutionRow)
            .where(GpuExecutionRow.id == eid, GpuExecutionRow.owner_id == job["owner_id"])
            .with_for_update()
        )
        if (
            not execution
            or execution.data.get("job_id") != job["id"]
            or execution.state not in {"starting", "running"}
        ):
            raise ValueError("无效的 LoRA 任务绑定")
        prior = {k: v for k, v in execution.data.get("lora_grants", {}).items() if v["expires"] > now}
        execution.data = dict(execution.data, lora_grants={**prior, **grants})
        execution.version += 1
    return result


def redeem(repo, eid, token):
    # Compare-and-swap prevents parallel redemptions on SQLite too.
    with repo.store.db_lock(), repo.store.Session.begin() as session:
        execution = session.scalar(select(GpuExecutionRow).where(GpuExecutionRow.id == eid).with_for_update())
        if not execution or execution.state not in {"starting", "running"}:
            return None
        grants = dict(execution.data.get("lora_grants", {}))
        ticket = grants.pop(_digest(token), None)
        if not ticket or ticket["expires"] <= time.time():
            return None
        job = session.get(GpuJobRow, execution.data["job_id"])
        if (
            not job
            or job.owner_id != execution.owner_id
            or job.data.get("execution_id") != eid
            or job.state not in {"loading", "running"}
            or job.data.get("cancel_requested")
        ):
            return None
        item = job.data["snapshot"]["lora_files"][ticket["index"]]
        owner = job.owner_id
        result = session.execute(
            update(GpuExecutionRow)
            .where(GpuExecutionRow.id == eid, GpuExecutionRow.version == execution.version)
            .values(data=dict(execution.data, lora_grants=grants), version=execution.version + 1)
        )
        if result.rowcount != 1:
            return None
    account = item.get("lora_drive_account_id")
    cred = credential_owner_for_account(repo, owner, account, drive=True)
    return DriveBinding(item["id"], account, cred, "", int(item["size"]), "application/octet-stream", "")
