"""Owner-only share management and anonymous, allowlisted representations."""

import hashlib
import html
import logging
import math
import re
import secrets
from datetime import timedelta, timezone
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, or_, select, text

from .asset_delivery import asset_cache_headers, etag_matches
from .common import APIError, current_user, get_store, ok, own
from .db import AssetRow, AssetShareRow, UserRow, utc_isoformat, utcnow
from .gpu.repository import Repository
from .security import decrypt_secret, encrypt_secret
from .share_guard import PublicError, missing
from .share_media import PublicMedia
from .storage import ALLOWED

router = APIRouter()
_TTL = {"24h": 1, "7d": 7, "30d": 30, "never": None}
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")


def _omit_share_paths(record):
    # Access loggers receive the raw path before any application-level redaction.
    message = record.getMessage()
    return "/s/" not in message and "/api/public/shares/" not in message


for logger in ("uvicorn.access", "uvicorn.asgi", "httpx", "httpcore.http11", "httpcore.http2"):
    logging.getLogger(logger).addFilter(_omit_share_paths)


class ShareConfig(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    ttl: Literal["24h", "7d", "30d", "never"] = "7d"
    allow_download: bool = False
    show_prompt: bool = False
    regenerate: bool = False


def _valid():
    return or_(AssetShareRow.expires_at.is_(None), AssetShareRow.expires_at > utcnow())


def _summary(row):
    return {
        "asset_id": row.asset_id,
        "ttl": row.ttl,
        "allow_download": row.allow_download,
        "show_prompt": row.show_prompt,
        "created_at": utc_isoformat(row.created_at),
        "expires_at": utc_isoformat(row.expires_at),
    }


def _owner_view(row):
    try:
        token = decrypt_secret(row.encrypted_token)
    except (RuntimeError, ValueError):
        raise APIError(
            "SHARE_KEY_UNAVAILABLE", "无法解密分享链接，请检查 ENCRYPTION_KEY 或重置链接", 503
        ) from None
    return {**_summary(row), "url": f"/s/{token}"}


@router.get("/api/shares")
def list_shares(request: Request, user=Depends(current_user), st=Depends(get_store)):
    with st.db_lock(), st.Session() as session:
        rows = session.scalars(select(AssetShareRow).where(AssetShareRow.owner_id == user["id"], _valid()))
        return ok([_summary(row) for row in rows], request)


def _owned(asset_id, user):
    return (AssetShareRow.asset_id == asset_id) & (AssetShareRow.owner_id == user["id"])


@router.get("/api/assets/{asset_id}/share")
def get_share(asset_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    own(st, "assets", asset_id, user)
    with st.db_lock(), st.Session() as session:
        row = session.scalar(select(AssetShareRow).where(_owned(asset_id, user), _valid()))
        return ok({"active": bool(row), "share": _owner_view(row) if row else None}, request)


@router.post("/api/assets/{asset_id}/share")
def save_share(
    asset_id: str, body: ShareConfig, request: Request, user=Depends(current_user), st=Depends(get_store)
):
    asset = own(st, "assets", asset_id, user)
    if asset.get("mime") not in ALLOWED:
        raise APIError("UNSUPPORTED_SHARE_TYPE", "仅支持分享图片、视频和音频作品", 422)
    with st.db_lock(), st.Session.begin() as session:
        if st.engine.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        locked = session.scalar(
            select(AssetRow).where(AssetRow.id == asset_id, AssetRow.owner_id == user["id"]).with_for_update()
        )
        if not locked:
            raise APIError("NOT_FOUND", "素材不存在", 404)
        row = session.scalar(select(AssetShareRow).where(_owned(asset_id, user)).with_for_update())
        now = utcnow()
        if not row:
            row = AssetShareRow(asset_id=asset_id, owner_id=user["id"])
            session.add(row)
        expires = row.expires_at
        if expires is not None:
            # SQLite returns naive UTC, PostgreSQL may use a non-UTC session zone.
            expires = (
                expires.astimezone(timezone.utc) if expires.tzinfo else expires.replace(tzinfo=timezone.utc)
            )
        if not row.id or body.regenerate or (expires is not None and expires <= now):
            token = secrets.token_urlsafe(24)
            row.id = hashlib.sha256(token.encode()).hexdigest()
            try:
                row.encrypted_token = encrypt_secret(token)
            except (ValueError, RuntimeError):
                raise APIError(
                    "SHARE_KEY_UNAVAILABLE", "分享需要有效的 ENCRYPTION_KEY，请联系管理员配置", 503
                ) from None
            row.created_at = now
        row.ttl, row.allow_download, row.show_prompt = body.ttl, body.allow_download, body.show_prompt
        row.expires_at = now + timedelta(days=_TTL[body.ttl]) if body.ttl != "never" else None
        session.flush()
        result = _owner_view(row)
    return ok(result, request)


@router.delete("/api/assets/{asset_id}/share")
def revoke(asset_id: str, request: Request, user=Depends(current_user), st=Depends(get_store)):
    own(st, "assets", asset_id, user)
    with st.db_lock(), st.Session.begin() as session:
        session.execute(delete(AssetShareRow).where(_owned(asset_id, user)))
    return ok({"active": False, "share": None}, request)


def _resolve(st, token):
    if not _TOKEN.fullmatch(token):
        raise missing()
    digest = hashlib.sha256(token.encode()).hexdigest()
    with st.db_lock(), st.Session() as session:
        found = session.execute(
            select(AssetShareRow, AssetRow, UserRow.data["enabled"].as_boolean())
            .join(AssetRow, AssetShareRow.asset_id == AssetRow.id)
            .join(UserRow, UserRow.id == AssetShareRow.owner_id)
            .where(AssetShareRow.id == digest, AssetRow.owner_id == AssetShareRow.owner_id, _valid())
        ).first()
        if not found or found[2] is False or found[1].data.get("mime") not in ALLOWED:
            raise missing()
        return found[0], st._row(found[1])


def _title(asset):
    return re.split(r"[/\\]", asset.get("filename") or "")[-1].strip()[:140] or "分享作品"


def _source_text(st, asset, audio, show_prompt):
    job_id = asset.get("source_job_id") or asset.get("gpu_job_id")
    if not job_id or not (audio or show_prompt):
        return {}
    fields = ["workflow_key", "model_id", "snapshot.manifest.attribution.text"]
    keys = (["lyrics"] if audio else []) + (["prompt", "caption", "positive_prompt"] if show_prompt else [])
    fields.extend(f"{source}.{key}" for source in ("snapshot.resolved_params", "params") for key in keys)
    jobs = Repository(st).list("jobs", asset["owner_id"], job_ids={job_id}, job_fields=fields)
    job = jobs[0] if jobs else {}
    # Retained outputs keep their original workflow identity after history deletion.
    stored = asset.get("resolved_params") or {}

    def value(key):
        raw = job.get(f"snapshot.resolved_params.{key}")
        if raw is None:
            raw = job.get(f"params.{key}")
        if raw is None and isinstance(stored, dict):
            raw = stored.get(key)
        return raw.strip() if isinstance(raw, str) else ""

    result = {}
    if audio:
        lyrics = value("lyrics")
        if lyrics and lyrics.casefold() != "[instrumental]":
            result["lyrics"] = lyrics
        if (
            any(
                re.match(r"ace[-_]?music", str(job.get(k) or asset.get(k)), re.I)
                for k in ("workflow_key", "model_id")
            )
            or job.get("snapshot.manifest.attribution.text") == "Powered by ACE Music"
        ):
            result["credit"] = "Powered by ACE Music"
    if show_prompt:
        result["prompt"] = value("prompt") or value("caption") or value("positive_prompt") or None
    return result


@router.get("/api/public/shares/{token}")
def metadata(token: str, request: Request, st=Depends(get_store)):
    row, asset = _resolve(st, token)
    url = f"/api/public/shares/{token}/media"
    media_type = asset["mime"].split("/")[0]
    data = {
        "title": _title(asset),
        "media_type": media_type,
        "mime": asset["mime"],
        "allow_download": row.allow_download,
        "show_prompt": row.show_prompt,
        "created_at": utc_isoformat(row.created_at),
        "expires_at": utc_isoformat(row.expires_at),
        "media_url": url,
        **_source_text(st, asset, media_type == "audio", row.show_prompt),
    }
    meta = asset.get("metadata")
    for key in ("size", "width", "height", "duration_seconds", "sample_rate"):
        number = asset.get(key)
        if number is None and isinstance(meta, dict):
            number = meta.get(key)
        data[key] = number if type(number) in (int, float) and 0 <= number < math.inf else None
    if row.allow_download:
        data["download_url"] = url + "?download=1"
    return ok(data, request)


@router.get("/api/public/shares/{token}/media")
@router.head("/api/public/shares/{token}/media")
def media(token: str, request: Request, st=Depends(get_store)):
    download = "1" in request.query_params.getlist("download")

    def authorize():
        row, asset = _resolve(st, token)
        if download and not row.allow_download:
            raise PublicError("DOWNLOAD_DISABLED", "该作品未开放下载", 403)
        return row, asset

    row, asset = authorize()
    etag = '"' + hashlib.sha256((row.id + str(asset.get("sha256"))).encode()).hexdigest() + '"'
    headers = asset_cache_headers(etag)
    name = re.sub(r"[^\w.() -]+", "_", _title(asset)).strip(" .") or "media"
    headers["Content-Disposition"] = (
        "attachment; filename*=UTF-8''" + quote(name, safe="") if download else "inline"
    )
    if etag_matches(request, etag):
        return Response(status_code=304, headers=headers)
    return PublicMedia(st, asset, request, headers, row.id, authorize)


@router.get("/s/{token}", include_in_schema=False)
@router.get("/s/{token}/", include_in_schema=False)
def page(token: str, request: Request, st=Depends(get_store)):
    title = "分享作品"
    try:
        _, asset = _resolve(st, token)
        title = html.escape(_title(asset))
    except APIError:
        pass
    index = request.app.state.web_root / "index.html"
    source = (
        index.read_text(encoding="utf-8") if index.is_file() else "<html><head><title></title></head></html>"
    )
    tags = (
        f'<title>{title}</title><meta property="og:title" content="{title}">'
        '<meta property="og:description" content="在浏览器中查看或播放分享作品">'
    )
    return HTMLResponse(re.sub(r"<title>.*?</title>", lambda _: tags, source, count=1, flags=re.S))
