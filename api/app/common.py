"""Shared authenticated API primitives; no import of the application composition root."""

import secrets
import uuid
from hashlib import sha256

from fastapi import Request
from fastapi.responses import JSONResponse

from .config import settings
from .db import RevokedSessionRow
from .security import read_session


class APIError(Exception):
    def __init__(self, code, message, status=422, retryable=False):
        self.code, self.message, self.status, self.retryable = code, message, status, retryable


def envelope(data=None, error=None, request_id=None):
    return {"data": data, "error": error, "request_id": request_id or str(uuid.uuid4())}


def ok(data, request=None, status=200):
    return JSONResponse(
        envelope(data, request_id=getattr(getattr(request, "state", None), "request_id", None)),
        status_code=status,
    )


def get_store(request: Request):
    return request.app.state.store


def request_session(request: Request, *, cookie=False) -> str:
    authorization = request.headers.get("Authorization", "")
    if authorization:
        return authorization[7:] if authorization.startswith("Bearer ") else ""
    return request.cookies.get("studio_session", "") if cookie else ""


def session_id(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def current_user(request: Request):
    raw = request_session(request, cookie=request.method in {"GET", "HEAD"})
    if raw and settings.studio_api_token and secrets.compare_digest(raw, settings.studio_api_token):
        return {
            "id": "owner",
            "username": settings.studio_admin_username or "admin",
            "display_name": "超级管理员",
            "role": "admin",
            "is_super_admin": True,
            "api_client": True,
        }
    payload = read_session(raw)
    if not payload or not payload.get("uid"):
        raise APIError("UNAUTHENTICATED", "请先登录独立 GPU 工作台", 401)
    uid = str(payload["uid"])
    from .users import SUPER_ADMIN_ID, public_user

    store = get_store(request)
    user_row = store.get("users", uid)
    if user_row is None:
        raise APIError("UNAUTHENTICATED", "用户不存在或登录已失效，请重新登录", 401)
    if user_row.get("enabled") is False:
        raise APIError("USER_DISABLED", "该账号已被管理员停用", 403)
    version = int(user_row.get("token_version") or 1)
    legacy = (
        "tv" not in payload and uid == SUPER_ADMIN_ID and payload.get("role") == "admin"
        and user_row.get("password_source") == "env" and bool(user_row.get("password_hash")) and version == 1
    )
    with store.db_lock(), store.Session() as session:
        revoked = session.get(RevokedSessionRow, session_id(raw)) is not None
    if revoked or (not legacy and payload.get("tv") != version):
        raise APIError("SESSION_REVOKED", "登录状态已失效，请重新登录", 401)
    return public_user(user_row)


def own(st, kind, record_id, user):
    value = st.get(kind, record_id, user["id"])
    if not value:
        raise APIError("NOT_FOUND", "资源不存在或不属于当前用户", 404)
    return value


def admin(user):
    if user.get("role") != "admin":
        raise APIError("FORBIDDEN", "此操作需要管理员确认", 403)


def super_admin(user):
    if user.get("id") != "owner" or user.get("role") != "admin":
        raise APIError("FORBIDDEN", "此操作仅限超级管理员", 403)
