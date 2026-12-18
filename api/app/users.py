"""Multi-user authentication, super-admin user management, and shared pool resolution."""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import os
import re
import secrets
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .common import APIError
from .config import settings

SUPER_ADMIN_ID = "owner"
CATALOG_OWNER_ID = "owner"
DEFAULT_ADMIN_USERNAME = "admin"
_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_ACCOUNT_ACCESS_MODES = frozenset({"all", "assigned", "none"})
_ACTIVE_JOB_STATES = frozenset(
    {
        "queued",
        "validating",
        "waiting_for_capacity",
        "allocating",
        "preparing",
        "loading",
        "running",
        "uploading",
        "cleaning_up",
        "cleanup_pending",
    }
)
_ACTIVE_INSTANCE_STATES = frozenset(
    {
        "requested",
        "allocating",
        "ready",
        "busy",
        "retained_idle",
        "warming",
        "draining",
        "releasing",
        "unknown",
        "cleanup_pending",
        "quarantined",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_password(password: str) -> str:
    if not isinstance(password, str) or not password:
        raise ValueError("密码不能为空")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return (
        f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}$"
        f"{base64.urlsafe_b64encode(salt).decode('ascii')}$"
        f"{base64.urlsafe_b64encode(derived).decode('ascii')}"
    )


def verify_password(password: str, encoded: str | None) -> bool:
    if not isinstance(password, str) or not password or not isinstance(encoded, str) or not encoded:
        return False
    parts = encoded.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.urlsafe_b64decode(parts[4].encode("ascii"))
        expected = base64.urlsafe_b64decode(parts[5].encode("ascii"))
    except (ValueError, TypeError):
        return False
    if (n, r, p) != (_SCRYPT_N, _SCRYPT_R, _SCRYPT_P) or len(salt) != 16 or len(expected) != _SCRYPT_DKLEN:
        return False
    try:
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
    except ValueError:
        return False
    return hmac.compare_digest(actual, expected)


def normalize_username(raw: Any) -> tuple[str, str]:
    if not isinstance(raw, str):
        raise APIError("USERNAME_INVALID", "用户名必须是字符串", 422)
    cleaned = raw.strip()
    if not _USERNAME_RE.fullmatch(cleaned):
        raise APIError(
            "USERNAME_INVALID",
            "用户名需为 2-64 位字母、数字、点、下划线或连字符，且以字母或数字开头",
            422,
        )
    return cleaned, cleaned.lower()


def validate_new_password(raw: Any) -> str:
    if not isinstance(raw, str) or len(raw) < 6 or len(raw) > 1024:
        raise APIError("PASSWORD_INVALID", "密码长度需在 6 到 1024 个字符之间", 422)
    return raw


def _opt_non_negative_float(value: Any, field_name: str, *, allow_zero: bool = True) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise APIError("QUOTA_INVALID", f"{field_name} 必须是有效数字", 422)
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise APIError("QUOTA_INVALID", f"{field_name} 必须是有效数字", 422) from exc
    if not math.isfinite(num) or num < 0 or (not allow_zero and num <= 0):
        raise APIError("QUOTA_INVALID", f"{field_name} 数值超出允许范围", 422)
    return num


def _opt_positive_int(value: Any, field_name: str, *, maximum: int) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise APIError("QUOTA_INVALID", f"{field_name} 必须是正整数", 422)
    try:
        num = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise APIError("QUOTA_INVALID", f"{field_name} 必须是正整数", 422) from exc
    if (isinstance(value, float) and value != num) or num < 1 or num > maximum:
        raise APIError("QUOTA_INVALID", f"{field_name} 必须在 1 到 {maximum} 之间", 422)
    return num


def default_compute_policy(*, is_super_admin: bool = False) -> dict[str, Any]:
    return {
        "allow_real_gpu": True,
        "account_access": "all" if is_super_admin else "assigned",
        "allowed_account_ids": [],
        "daily_units": None,
        "monthly_units": None,
        "max_job_units": None,
        "max_runtime_minutes": None,
        "max_concurrent_instances": None,
    }


def normalize_compute_policy(
    raw: Mapping[str, Any] | None,
    *,
    is_super_admin: bool = False,
    existing: Mapping[str, Any] | None = None,
    valid_account_ids: set[str] | None = None,
) -> dict[str, Any]:
    base = default_compute_policy(is_super_admin=is_super_admin)
    if isinstance(existing, Mapping):
        for key in base:
            if key in existing:
                base[key] = existing[key]
    if raw is not None:
        if not isinstance(raw, Mapping):
            raise APIError("QUOTA_INVALID", "算力分配配置必须是对象", 422)
        if "allow_real_gpu" in raw:
            if not isinstance(raw["allow_real_gpu"], bool):
                raise APIError("QUOTA_INVALID", "allow_real_gpu 必须是布尔值", 422)
            base["allow_real_gpu"] = raw["allow_real_gpu"]
        if "account_access" in raw:
            mode = str(raw["account_access"] or "").strip().lower()
            if mode not in _ACCOUNT_ACCESS_MODES:
                raise APIError("QUOTA_INVALID", "account_access 只能是 all、assigned 或 none", 422)
            base["account_access"] = mode
        if "allowed_account_ids" in raw:
            ids_raw = raw["allowed_account_ids"]
            if ids_raw is None:
                ids: list[str] = []
            elif isinstance(ids_raw, list):
                ids = []
                seen: set[str] = set()
                for item in ids_raw:
                    if not isinstance(item, str) or not item.strip():
                        raise APIError("QUOTA_INVALID", "allowed_account_ids 包含无效账号 ID", 422)
                    aid = item.strip()
                    if aid not in seen:
                        seen.add(aid)
                        ids.append(aid)
            else:
                raise APIError("QUOTA_INVALID", "allowed_account_ids 必须是数组", 422)
            if valid_account_ids is not None:
                missing = [aid for aid in ids if aid not in valid_account_ids]
                if missing:
                    raise APIError("ACCOUNT_NOT_FOUND", f"分配的 Google 账号不存在：{', '.join(missing[:3])}", 422)
            base["allowed_account_ids"] = ids
        if "daily_units" in raw:
            base["daily_units"] = _opt_non_negative_float(raw["daily_units"], "daily_units", allow_zero=True)
        if "monthly_units" in raw:
            base["monthly_units"] = _opt_non_negative_float(raw["monthly_units"], "monthly_units", allow_zero=True)
        if "max_job_units" in raw:
            base["max_job_units"] = _opt_non_negative_float(raw["max_job_units"], "max_job_units", allow_zero=False)
        if "max_runtime_minutes" in raw:
            base["max_runtime_minutes"] = _opt_positive_int(raw["max_runtime_minutes"], "max_runtime_minutes", maximum=1440)
        if "max_concurrent_instances" in raw:
            base["max_concurrent_instances"] = _opt_positive_int(
                raw["max_concurrent_instances"], "max_concurrent_instances", maximum=100
            )
    if is_super_admin:
        base["allow_real_gpu"] = True
        base["account_access"] = "all"
    elif not base["allow_real_gpu"]:
        base["account_access"] = "none"
    return base


def public_user(row: Mapping[str, Any]) -> dict[str, Any]:
    is_super = row.get("id") == SUPER_ADMIN_ID
    policy = normalize_compute_policy(row.get("compute_policy"), is_super_admin=is_super)
    return {
        "id": row.get("id"),
        "username": row.get("username") or (settings.studio_admin_username if is_super else row.get("id")),
        "display_name": row.get("display_name") or row.get("username") or ("超级管理员" if is_super else row.get("id")),
        "role": "admin" if is_super else "user",
        "is_super_admin": is_super,
        "enabled": row.get("enabled", True) is not False,
        "compute_policy": policy,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "last_login_at": row.get("last_login_at"),
    }


def _extract_store(store_or_repo: Any):
    if store_or_repo is None:
        return None
    inner = getattr(store_or_repo, "store", None)
    if inner is not None and hasattr(inner, "get") and hasattr(inner, "MODELS") and "users" in getattr(inner, "MODELS", {}):
        return inner
    if hasattr(store_or_repo, "get") and hasattr(store_or_repo, "MODELS") and "users" in getattr(store_or_repo, "MODELS", {}):
        return store_or_repo
    return None


def get_user_row(store_or_repo: Any, user_id: str | None) -> dict[str, Any] | None:
    if not user_id or not isinstance(user_id, str):
        return None
    store = _extract_store(store_or_repo)
    if store is None:
        return None
    return store.get("users", user_id)


def is_registered_user(store_or_repo: Any, user_id: str | None) -> bool:
    return get_user_row(store_or_repo, user_id) is not None


def catalog_owner_for_user(store_or_repo: Any, user_id: str | None) -> str:
    """Resolve shared model/workflow catalog owner.

    Registered multi-user accounts share the super admin's catalog ("owner").
    Unregistered synthetic test owners retain their own isolated namespace so
    legacy unit tests keep full backwards compatibility.
    """
    if not user_id or user_id == CATALOG_OWNER_ID:
        return CATALOG_OWNER_ID
    if is_registered_user(store_or_repo, user_id):
        return CATALOG_OWNER_ID
    return user_id


def effective_compute_policy(store_or_repo: Any, user_id: str | None, cfg=None) -> dict[str, Any]:
    from .gpu.compute import GpuConfig

    cfg = cfg or GpuConfig.from_env()
    row = get_user_row(store_or_repo, user_id)
    if row is None:
        is_super = user_id == SUPER_ADMIN_ID
        return {
            "is_registered": False,
            "is_super_admin": is_super,
            "allow_real_gpu": True,
            "account_access": "all" if is_super else "assigned",
            "allowed_account_ids": [],
            "daily_units": cfg.daily_units,
            "monthly_units": cfg.monthly_units,
            "max_job_units": cfg.max_job_units,
            "max_runtime_minutes": cfg.max_runtime_minutes,
            "max_concurrent_instances": None,
        }
    is_super = row.get("id") == SUPER_ADMIN_ID
    policy = normalize_compute_policy(row.get("compute_policy"), is_super_admin=is_super)
    daily = cfg.daily_units if policy["daily_units"] is None else min(float(policy["daily_units"]), float(cfg.daily_units))
    monthly = cfg.monthly_units if policy["monthly_units"] is None else min(float(policy["monthly_units"]), float(cfg.monthly_units))
    max_job = cfg.max_job_units if policy["max_job_units"] is None else min(float(policy["max_job_units"]), float(cfg.max_job_units))
    max_rt = cfg.max_runtime_minutes if policy["max_runtime_minutes"] is None else min(int(policy["max_runtime_minutes"]), int(cfg.max_runtime_minutes))
    return {
        "is_registered": True,
        "is_super_admin": is_super,
        "allow_real_gpu": bool(policy["allow_real_gpu"] and row.get("enabled") is not False),
        "account_access": policy["account_access"],
        "allowed_account_ids": list(policy["allowed_account_ids"]),
        "daily_units": daily,
        "monthly_units": monthly,
        "max_job_units": max_job,
        "max_runtime_minutes": max_rt,
        "max_concurrent_instances": policy["max_concurrent_instances"],
    }


def _repo_list(repo: Any, kind: str, owner_id: str | None = None) -> list[dict]:
    if repo is None or not hasattr(repo, "list"):
        return []
    return list(repo.list(kind, owner_id))


def _repo_get(repo: Any, kind: str, record_id: str, owner_id: str | None = None) -> dict | None:
    if repo is None or not hasattr(repo, "get"):
        return None
    return repo.get(kind, record_id, owner_id)


def accessible_accounts(repo: Any, user_id: str | None) -> list[dict]:
    """Return raw Google account records usable by ``user_id`` (own + authorized pool)."""
    if not user_id:
        return []
    own_rows = [row for row in _repo_list(repo, "accounts", user_id) if not row.get("removed")]
    if user_id == SUPER_ADMIN_ID:
        return own_rows
    user_row = get_user_row(repo, user_id)
    if not user_row:
        return own_rows
    policy = normalize_compute_policy(user_row.get("compute_policy"))
    if user_row.get("enabled") is False or not policy["allow_real_gpu"] or policy["account_access"] == "none":
        return []
    pool_rows = [
        row for row in _repo_list(repo, "accounts", SUPER_ADMIN_ID)
        if not row.get("removed") and row.get("enabled", True) and row.get("provider") != "mock" and not row.get("is_mock")
    ]
    if policy["account_access"] == "all":
        shared = pool_rows
    else:
        allowed = set(policy["allowed_account_ids"])
        shared = [row for row in pool_rows if (row.get("account_id") or row.get("id")) in allowed]
    return shared


def resolve_account_for_user(repo: Any, user_id: str | None, account_id: str | None) -> dict | None:
    if not user_id or not account_id or not isinstance(account_id, str):
        return None
    for row in accessible_accounts(repo, user_id):
        if row.get("account_id") == account_id or row.get("id") == account_id:
            return row
    return None


def credential_owner_for_account(
    repo: Any, owner_id: str | None, account_id: str | None, *, lease_id: str | None = None, drive: bool = False
) -> str | None:
    """Resolve which owner holds the encrypted Google OAuth credentials for ``account_id``.

    Returns ``SUPER_ADMIN_ID`` ("owner") when ``owner_id`` is a registered user
    accessing an authorized pool account (or its delegated Drive storage account).
    """
    if not owner_id or not account_id or owner_id == SUPER_ADMIN_ID:
        return owner_id
    if repo is None or not hasattr(repo, "get"):
        return owner_id
    direct = _repo_get(repo, "accounts", account_id, owner_id)
    if direct and not direct.get("removed"):
        return owner_id
    resolved = resolve_account_for_user(repo, owner_id, account_id)
    if resolved and resolved.get("owner_id"):
        return str(resolved["owner_id"])
    # A durable owner-scoped lease still needs cleanup after an assignment is revoked.
    if lease_id and is_registered_user(repo, owner_id):
        lease = _repo_get(repo, "leases", lease_id, owner_id)
        if (lease and lease.get("account_id") == account_id and lease.get("provider") == "colab"
                and _repo_get(repo, "accounts", account_id, SUPER_ADMIN_ID)):
            return SUPER_ADMIN_ID
    if not drive:
        return owner_id
    # Delegation grants Drive access only.
    for acct in accessible_accounts(repo, owner_id):
        if acct.get("owner_id") == SUPER_ADMIN_ID and acct.get("drive_account_id") == account_id:
            target = _repo_get(repo, "accounts", account_id, SUPER_ADMIN_ID)
            if target and not target.get("removed"):
                return SUPER_ADMIN_ID
    return owner_id


def drive_account_for_user(repo: Any, user_id: str, preferred_account_id: str | None = None) -> tuple[str | None, str]:
    """Resolve ``(drive_account_id, credential_owner_id)`` for a user's Drive operations."""
    from .gpu.accounts import AccountService
    from .gpu.google import GoogleService

    if preferred_account_id:
        acct = resolve_account_for_user(repo, user_id, preferred_account_id)
        if acct:
            acct_owner = str(acct.get("owner_id") or user_id)
            drive_id = AccountService(repo, acct_owner).resolve_drive_account_id(
                str(acct.get("account_id") or acct["id"])
            )
            return drive_id, acct_owner
    # Direct legacy owner credentials first (single-user compatibility).
    with GoogleService(repo, user_id) as google:
        if google.status().get("drive", {}).get("connected"):
            return None, user_id
    for acct in accessible_accounts(repo, user_id):
        if acct.get("enabled", True) is False:
            continue
        acct_owner = str(acct.get("owner_id") or user_id)
        aid = str(acct.get("account_id") or acct["id"])
        drive_id = AccountService(repo, acct_owner).resolve_drive_account_id(aid)
        with GoogleService(repo, acct_owner, account_id=drive_id) as google:
            if google.status().get("drive", {}).get("connected"):
                return drive_id, acct_owner
    return None, user_id


class UserService:
    """Persistent user directory backed by Store('users')."""

    def __init__(self, store):
        if store is None:
            raise ValueError("UserService 需要 Store")
        self.store = store

    def _admin_username(self) -> str:
        raw = str(getattr(settings, "studio_admin_username", "") or os.getenv("STUDIO_ADMIN_USERNAME", "") or DEFAULT_ADMIN_USERNAME).strip()
        return raw if _USERNAME_RE.fullmatch(raw) else DEFAULT_ADMIN_USERNAME

    def ensure_super_admin(self) -> dict[str, Any]:
        """Ensure the canonical super admin (id='owner') exists in users table."""
        existing = self.store.get("users", SUPER_ADMIN_ID)
        env_password = str(getattr(settings, "studio_password", "") or "")
        if existing is not None:
            patch: dict[str, Any] = {}
            if existing.get("role") != "admin":
                patch["role"] = "admin"
            if existing.get("is_super_admin") is not True:
                patch["is_super_admin"] = True
            if existing.get("enabled") is False:
                patch["enabled"] = True
            if existing.get("token_version") is None:
                patch["token_version"] = 1
            if not existing.get("username"):
                username = self._admin_username()
                patch["username"] = username
                patch["username_normalized"] = username.lower()
            if existing.get("env_password_digest") is not None:
                patch["env_password_digest"] = None
            if existing.get("password_source", "env") == "env":
                old_hash = existing.get("password_hash")
                if (env_password and not verify_password(env_password, old_hash)) or (not env_password and old_hash):
                    patch["password_hash"] = hash_password(env_password) if env_password else ""
                    patch["token_version"] = int(existing.get("token_version") or 1) + 1
            if patch:
                return self.store.update("users", SUPER_ADMIN_ID, patch)
            return existing

        username = self._admin_username()
        data: dict[str, Any] = {
            "username": username,
            "username_normalized": username.lower(),
            "display_name": "超级管理员",
            "role": "admin",
            "is_super_admin": True,
            "enabled": True,
            "token_version": 1,
            "password_hash": hash_password(env_password) if env_password else "",
            "password_source": "env",
            "compute_policy": default_compute_policy(is_super_admin=True),
            "created_by": "system",
        }
        try:
            return self.store.create("users", SUPER_ADMIN_ID, data, record_id=SUPER_ADMIN_ID)
        except Exception:  # noqa: BLE001 - concurrent startup race
            row = self.store.get("users", SUPER_ADMIN_ID)
            if row is not None:
                return row
            raise

    def get(self, user_id: str) -> dict[str, Any] | None:
        row = self.store.get("users", user_id)
        return row if row and not row.get("deleted") else None

    def get_by_username(self, username: str) -> dict[str, Any] | None:
        cleaned = str(username or "").strip().lower()
        if not cleaned:
            return None
        for row in self.store.list("users"):
            if not row.get("deleted") and str(row.get("username_normalized") or row.get("username") or "").lower() == cleaned:
                return row
        return None

    def list_raw(self) -> list[dict[str, Any]]:
        rows = [row for row in self.store.list("users") if not row.get("deleted")]
        rows.sort(key=lambda r: (0 if r.get("id") == SUPER_ADMIN_ID else 1, str(r.get("created_at") or ""), str(r.get("username") or "")))
        return rows

    def authenticate(self, username: str | None, password: str) -> dict[str, Any]:
        admin_row = self.get(SUPER_ADMIN_ID) or self.ensure_super_admin()
        if not isinstance(password, str) or not password:
            raise APIError("INVALID_CREDENTIALS", "用户名或密码不正确", 401)
        if username is None or not str(username).strip():
            # Legacy single-user compatibility: password-only login targets super admin.
            user = admin_row
        else:
            user = self.get_by_username(str(username))
            if user is None:
                raise APIError("INVALID_CREDENTIALS", "用户名或密码不正确", 401)
        if not verify_password(password, user.get("password_hash")):
            raise APIError("INVALID_CREDENTIALS", "用户名或密码不正确", 401)
        if user.get("enabled") is False:
            raise APIError("USER_DISABLED", "该账号已被管理员停用", 403)
        with self.store.admission_lock() as acquired:
            if not acquired:
                raise APIError("USER_WRITE_BUSY", "用户配置正在更新，请稍后重试", 503, True)
            current = self.get(user["id"])
            if not current or current.get("token_version") != user.get("token_version"):
                raise APIError("INVALID_CREDENTIALS", "账号已更新，请重新登录", 401)
            return self.store.update("users", user["id"], {"last_login_at": _utc_now_iso()})

    def pool_account_ids(self, repo) -> set[str]:
        if repo is None:
            return set()
        return {
            str(row.get("account_id") or row.get("id"))
            for row in _repo_list(repo, "accounts", SUPER_ADMIN_ID)
            if not row.get("removed") and row.get("provider") != "mock" and not row.get("is_mock")
        }

    def create_user(self, body: Mapping[str, Any], *, created_by: str, repo=None) -> dict[str, Any]:
        self.ensure_super_admin()
        if not isinstance(body, Mapping):
            raise APIError("VALIDATION_ERROR", "请求体必须是对象", 422)
        username, normalized = normalize_username(body.get("username"))
        if self.get_by_username(normalized) is not None:
            raise APIError("USERNAME_EXISTS", f"用户名「{username}」已存在", 409)
        password = validate_new_password(body.get("password"))
        display_name = str(body.get("display_name") or "").strip()[:80] or username
        enabled = body.get("enabled", True)
        if not isinstance(enabled, bool):
            raise APIError("VALIDATION_ERROR", "enabled 必须是布尔值", 422)
        raw_policy = body.get("compute_policy")
        if raw_policy is None:
            raw_policy = {
                k: body[k]
                for k in (
                    "allow_real_gpu",
                    "account_access",
                    "allowed_account_ids",
                    "daily_units",
                    "monthly_units",
                    "max_job_units",
                    "max_runtime_minutes",
                    "max_concurrent_instances",
                )
                if k in body
            }
        valid_accounts = self.pool_account_ids(repo) if repo is not None else None
        policy = normalize_compute_policy(raw_policy, is_super_admin=False, valid_account_ids=valid_accounts)
        user_id = f"user-{uuid.uuid4().hex[:16]}"
        row = self.store.create(
            "users",
            user_id,
            {
                "username": username,
                "username_normalized": normalized,
                "display_name": display_name,
                "role": "user",
                "is_super_admin": False,
                "enabled": enabled,
                "token_version": 1,
                "password_hash": hash_password(password),
                "password_source": "db",
                "compute_policy": policy,
                "created_by": created_by,
                "last_login_at": None,
            },
            record_id=user_id,
        )
        # Provision an isolated default project so the new user can create immediately.
        if not self.store.list("projects", user_id):
            self.store.create("projects", user_id, {"title": "默认项目"})
        return row

    def update_user(self, user_id: str, body: Mapping[str, Any], *, repo=None) -> dict[str, Any]:
        if not isinstance(body, Mapping) or not body:
            raise APIError("VALIDATION_ERROR", "更新内容不能为空", 422)
        row = self.get(user_id)
        if row is None:
            raise APIError("USER_NOT_FOUND", "用户不存在", 404)
        is_super = user_id == SUPER_ADMIN_ID
        patch: dict[str, Any] = {}
        if "username" in body:
            username, normalized = normalize_username(body["username"])
            existing = self.get_by_username(normalized)
            if existing is not None and existing["id"] != user_id:
                raise APIError("USERNAME_EXISTS", f"用户名「{username}」已被占用", 409)
            patch["username"] = username
            patch["username_normalized"] = normalized
        if "display_name" in body:
            if not isinstance(body["display_name"], str):
                raise APIError("VALIDATION_ERROR", "display_name 必须是字符串", 422)
            cleaned = body["display_name"].strip()[:80]
            if not cleaned:
                raise APIError("VALIDATION_ERROR", "显示名称不能为空", 422)
            patch["display_name"] = cleaned
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                raise APIError("VALIDATION_ERROR", "enabled 必须是布尔值", 422)
            if is_super and body["enabled"] is False:
                raise APIError("SUPER_ADMIN_PROTECTED", "不能停用超级管理员账号", 409)
            patch["enabled"] = body["enabled"]
            if body["enabled"] is False:
                patch["token_version"] = int(row.get("token_version") or 1) + 1
        policy_keys = {
            "allow_real_gpu",
            "account_access",
            "allowed_account_ids",
            "daily_units",
            "monthly_units",
            "max_job_units",
            "max_runtime_minutes",
            "max_concurrent_instances",
        }
        raw_policy = body.get("compute_policy")
        if raw_policy is None and any(k in body for k in policy_keys):
            raw_policy = {k: body[k] for k in policy_keys if k in body}
        if raw_policy is not None:
            valid_accounts = self.pool_account_ids(repo) if repo is not None else None
            patch["compute_policy"] = normalize_compute_policy(
                raw_policy,
                is_super_admin=is_super,
                existing=row.get("compute_policy"),
                valid_account_ids=valid_accounts,
            )
        if not patch:
            raise APIError("VALIDATION_ERROR", "没有可更新的有效字段", 422)
        return self.store.update("users", user_id, patch)

    def reset_password(self, user_id: str, new_password: str) -> dict[str, Any]:
        row = self.get(user_id)
        if row is None:
            raise APIError("USER_NOT_FOUND", "用户不存在", 404)
        password = validate_new_password(new_password)
        return self.store.update(
            "users",
            user_id,
            {
                "password_hash": hash_password(password),
                "password_source": "db",
                "token_version": int(row.get("token_version") or 1) + 1,
            },
        )

    def change_own_password(self, user_id: str, current_password: str, new_password: str) -> dict[str, Any]:
        row = self.get(user_id)
        if row is None:
            raise APIError("USER_NOT_FOUND", "用户不存在", 404)
        if row.get("enabled") is False:
            raise APIError("USER_DISABLED", "该账号已被管理员停用", 403)
        if not verify_password(current_password, row.get("password_hash")):
            raise APIError("INVALID_CREDENTIALS", "当前密码不正确", 401)
        password = validate_new_password(new_password)
        return self.store.update(
            "users",
            user_id,
            {
                "password_hash": hash_password(password),
                "password_source": "db",
                "token_version": int(row.get("token_version") or 1) + 1,
            },
        )

    def delete_user(self, user_id: str, repo) -> dict[str, Any]:
        if user_id == SUPER_ADMIN_ID:
            raise APIError("SUPER_ADMIN_PROTECTED", "不能删除超级管理员账号", 409)
        row = self.get(user_id)
        if row is None:
            raise APIError("USER_NOT_FOUND", "用户不存在", 404)
        active_jobs = [j for j in _repo_list(repo, "jobs", user_id) if j.get("state") in _ACTIVE_JOB_STATES]
        active_instances = [i for i in _repo_list(repo, "instances", user_id) if i.get("state") in _ACTIVE_INSTANCE_STATES]
        active_leases = [
            lease
            for lease in _repo_list(repo, "leases", user_id)
            if lease.get("state") not in {None, "deleted", "released"}
        ]
        if active_jobs or active_instances or active_leases:
            raise APIError(
                "USER_HAS_ACTIVE_RESOURCES",
                "该用户仍有进行中的任务或活跃 GPU 实例，请先停止并等待释放后再删除",
                409,
            )
        # Preserve row identity so historical pool bindings and usage remain resolvable.
        self.store.update("users", user_id, {
            "deleted": True, "enabled": False, "password_hash": "",
            "token_version": int(row.get("token_version") or 1) + 1,
        })
        return {"id": user_id, "deleted": True}

    def user_stats(self, user_id: str, repo) -> dict[str, Any]:
        """Return strictly aggregate, privacy-preserving metrics for admin quota management."""
        now = time.time()
        jobs = _repo_list(repo, "jobs", user_id)
        instances = _repo_list(repo, "instances", user_id)
        usage_rows = _repo_list(repo, "usage", user_id)
        projects = self.store.list("projects", user_id)
        real_usage = [
            r for r in usage_rows if not r.get("mock") and not r.get("simulated") and r.get("provider") != "mock"
        ]
        daily = sum(
            float(r.get("units_estimate", r.get("units", 0)) or 0)
            for r in real_usage
            if float(r.get("created_epoch") or r.get("epoch") or 0) >= now - 86400
        )
        monthly = sum(
            float(r.get("units_estimate", r.get("units", 0)) or 0)
            for r in real_usage
            if float(r.get("created_epoch") or r.get("epoch") or 0) >= now - 31 * 86400
        )
        return {
            "project_count": len(projects),
            "total_jobs": len(jobs),
            "active_jobs": sum(1 for j in jobs if j.get("state") in _ACTIVE_JOB_STATES),
            "active_instances": sum(1 for i in instances if i.get("state") in _ACTIVE_INSTANCE_STATES),
            "daily_estimated_units": round(daily, 4),
            "monthly_estimated_units": round(monthly, 4),
        }


__all__ = [
    "CATALOG_OWNER_ID",
    "DEFAULT_ADMIN_USERNAME",
    "SUPER_ADMIN_ID",
    "UserService",
    "accessible_accounts",
    "catalog_owner_for_user",
    "credential_owner_for_account",
    "default_compute_policy",
    "drive_account_for_user",
    "effective_compute_policy",
    "get_user_row",
    "hash_password",
    "is_registered_user",
    "normalize_compute_policy",
    "normalize_username",
    "public_user",
    "resolve_account_for_user",
    "validate_new_password",
    "verify_password",
]
