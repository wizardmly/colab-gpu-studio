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


def _save_grants(session, execution, grants, consumed):
    # SQLite ignores FOR UPDATE. Compare versions on issue as well as on redemption
    # so a late retry cannot overwrite a concurrent consumption.
    data = dict(execution.data, lora_grants=grants, consumed_lora_indexes=sorted(consumed))
    result = session.execute(
        update(GpuExecutionRow)
        .where(GpuExecutionRow.id == execution.id, GpuExecutionRow.version == execution.version)
        .values(data=data, version=execution.version + 1)
    )
    return result.rowcount == 1


def grant(repo, job, eid, files):
    origin = settings.site_url.rstrip("/")
    if not origin.startswith("https://"):
        raise ValueError("共享 LoRA 下载需要 HTTPS SITE_URL")
    for _ in range(3):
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
            now = time.time()
            ttl = max(900, min(3600, (job.get("deadline_epoch") or now) - now))
            consumed = set(execution.data.get("consumed_lora_indexes", []))
            grants = {
                k: v
                for k, v in execution.data.get("lora_grants", {}).items()
                if v["expires"] > now and v["index"] not in consumed
            }
            result = []
            for index, item in enumerate(files):
                if index in consumed:
                    continue
                token = secrets.token_urlsafe(32)
                grants[_digest(token)] = dict(index=index, expires=now + ttl)
                result.append(
                    dict(item, download_url=f"{origin}/api/gpu/lora-download/{eid}", read_token=token)
                )
            if _save_grants(session, execution, grants, consumed):
                return result
    raise ValueError("LoRA 票据状态已变更，请重试")


def redeem(repo, eid, token):
    # Compare-and-swap prevents parallel redemptions on SQLite too.
    with repo.store.db_lock(), repo.store.Session.begin() as session:
        execution = session.scalar(select(GpuExecutionRow).where(GpuExecutionRow.id == eid).with_for_update())
        if not execution or execution.state not in {"starting", "running"}:
            return None
        now = time.time()
        consumed = set(execution.data.get("consumed_lora_indexes", []))
        prior = execution.data.get("lora_grants", {})
        grants = {k: v for k, v in prior.items() if v["expires"] > now and v["index"] not in consumed}
        ticket = grants.get(_digest(token))
        if not ticket:
            if len(grants) != len(prior):
                _save_grants(session, execution, grants, consumed)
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
        consumed.add(ticket["index"])
        grants = {k: v for k, v in grants.items() if v["index"] != ticket["index"]}
        if not _save_grants(session, execution, grants, consumed):
            return None
    account = item.get("lora_drive_account_id")
    cred = credential_owner_for_account(repo, owner, account, drive=True)
    return DriveBinding(item["id"], account, cred, "", int(item["size"]), "application/octet-stream", "")
