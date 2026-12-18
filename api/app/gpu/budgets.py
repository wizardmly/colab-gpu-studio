"""Durable period limits. Only explicit 'unlimited' removes a ceiling."""
import math

from app.common import APIError
from app.db import SettingRow

KEY = "gpu-global-cu"
PERIODS = ("daily", "monthly")
UNLIMITED = "unlimited"


def validate_budget(body, *, global_scope=False):
    if not isinstance(body, dict):
        raise APIError("VALIDATION_ERROR", "预算格式不正确", 422)
    allowed = set(PERIODS)
    if global_scope:
        if set(body) != allowed:
            raise APIError("VALIDATION_ERROR", "请分别指定全局日、月预算", 422)
    else:
        allowed.update(p + suffix for p in PERIODS for suffix in ("_units", "_budget_units"))
    if body.keys() - allowed:
        raise APIError("VALIDATION_ERROR", "未知预算字段", 422)
    result = {}
    for key, value in body.items():
        period = key.split("_")[0]
        if global_scope and value is None:
            continue
        if value != UNLIMITED and not (
            type(value) in (float, int) and 0 <= value <= 1e308 and math.isfinite(value)
        ):
            raise APIError("VALIDATION_ERROR", "预算须为非负有限数值或明确不限额", 422)
        if period in result and result[period] != value:
            raise APIError("VALIDATION_ERROR", "同一周期的预算冲突", 422)
        result[period] = value
    return result


def overrides(source):
    # Reuse the allocation transaction when available. Never cache in a worker.
    from sqlalchemy.orm import Session

    if isinstance(source, Session):
        row = source.get(SettingRow, KEY)
        return row.data if row else {}
    store = getattr(source, "store", source)
    if not hasattr(store, "Session"):
        return {}
    with store.db_lock(), store.Session() as session:
        return overrides(session)


def save_global(store, body):
    values = validate_budget(body, global_scope=True)
    with store.admission_lock() as acquired:
        if not acquired:
            raise APIError("BUSY", "正在分配资源，请稍后重试", 409)
        with store.db_lock(), store.Session.begin() as session:
            row = session.get(SettingRow, KEY)
            if row is None:
                row = SettingRow(id=KEY, owner_id="owner")
                session.add(row)
            row.data = values
    return values


def global_limits(source, daily, monthly):
    values = overrides(source)
    return tuple(None if v == UNLIMITED else v for v in
                 (values.get("daily", daily), values.get("monthly", monthly)))


def user_limit(personal, ceiling):
    if personal is None:
        return ceiling
    return personal if ceiling is None else min(personal, ceiling)
