"""Compute-unit reconciliation against Google's live balance.

Google exposes no per-job billing ledger: the only authoritative number is the
account balance from ``GET /tun/m/ccu-info`` (CLI tunnel accounts) or the REST
subscription payload (Web-OAuth accounts).  Per-job cost therefore has to be
measured as a before/after balance delta around the job, and only attributed
when the account was not serving another job at the same time.

Everything here is fail-soft: a failed sample must never fail a job.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from collections import Counter
from pathlib import Path
from typing import Any

from app.config import settings

from .scheduler import ACTIVE_STATES

log = logging.getLogger(__name__)

STATE_FILE = "ccu_state.json"
MAX_ANOMALIES = 20
REFRESH_SECONDS = 45
STALE_SECONDS = 180
ACTIVE_LEASE_STATES = frozenset(
    {"creating", "active", "busy", "idle", "cleanup_pending", "quarantined", "releasing"}
)
_BALANCE_KEYS = (
    "paidComputeUnitsBalance",
    "paid_compute_units_balance",
    "currentBalance",
    "current_balance",
    "computeUnitsBalance",
    "balance",
)
_RATE_KEYS = ("consumptionRateHourly", "consumption_rate_hourly", "rateHourly", "usageRateHourly")
_ASSIGNMENT_KEYS = ("assignmentsCount", "assignments_count", "activeAssignments", "active_assignments")


def _number(payload: Any, keys: tuple[str, ...], depth: int = 0) -> float | None:
    """Find the first numeric value for any key, peeking one level into dicts."""
    if not isinstance(payload, dict) or depth > 2:
        return None
    for key in keys:
        value = payload.get(key)
        if isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(number):
            return number
    for value in payload.values():
        if isinstance(value, dict):
            found = _number(value, keys, depth + 1)
            if found is not None:
                return found
    return None


def normalize_subscription(payload: Any) -> dict[str, Any]:
    """Normalize tunnel and REST subscription payloads to one shape."""
    balance = _number(payload, _BALANCE_KEYS)
    rate = _number(payload, _RATE_KEYS)
    assignments = _number(payload, _ASSIGNMENT_KEYS)
    return {
        "balance": balance,
        "rate": rate,
        "assignments": int(assignments) if assignments is not None else None,
    }


def sampling_enabled() -> bool:
    if os.getenv("GPU_CCU_SAMPLING", "1") != "1":
        return False
    # Tests must never reach Google: the sampler is monkeypatched when exercised.
    if os.getenv("PYTEST_CURRENT_TEST"):
        return False
    if os.getenv("STUDIO_OFFLINE_TEST") == "1":
        return False
    return True


def sample_account_balance(repo, owner_id: str, account_id: str | None, *, timeout: float = 8.0) -> dict | None:
    """Read one account's live compute-unit balance. Returns None on any failure."""
    if not account_id or not owner_id:
        return None
    provider = None
    try:
        from app.users import credential_owner_for_account

        from .colab import GoogleColabProvider

        cred_owner = credential_owner_for_account(repo, owner_id, account_id)
        provider = GoogleColabProvider(repo, cred_owner, account_id=account_id, timeout=timeout)
        payload = provider.subscription()
        sample = normalize_subscription(payload)
        if sample["balance"] is None:
            return None
        sample["at"] = time.time()
        return sample
    except Exception as exc:  # noqa: BLE001 - sampling is best-effort by contract
        log.warning("ccu sample failed for account %s: %s", account_id[:8], type(exc).__name__)
        return None
    finally:
        if provider is not None:
            try:
                provider.close()
            except Exception:  # noqa: BLE001
                pass


def maybe_sample_balance(repo, owner_id: str, account_id: str | None) -> dict | None:
    """Sampler used by admission/cleanup; honours the environment guards."""
    if not sampling_enabled():
        return None
    return sample_account_balance(repo, owner_id, account_id)


def active_lease_count(repo, owner_id: str, account_id: str | None, *, exclude_lease_id: str | None = None) -> int:
    if not account_id:
        return 0
    total = 0
    # Scan across all owners because a shared pool Google account can serve multiple users.
    for lease in repo.list("leases"):
        if lease.get("account_id") != account_id:
            continue
        if lease.get("state") not in ACTIVE_LEASE_STATES:
            continue
        if exclude_lease_id and lease.get("id") == exclude_lease_id:
            continue
        total += 1
    return total


def _active_job_counts(repo):
    return Counter(
        row.get("account_id") for row in repo.list("jobs", states=ACTIVE_STATES, include_snapshot=False)
    )


def active_job_count(repo, owner_id: str, account_id: str | None) -> int:
    return _active_job_counts(repo)[account_id] if account_id else 0


def reconcile(before: Any, after: Any) -> float | None:
    """Measured spend = before - after, never negative, never invented."""
    try:
        delta = float(before) - float(after)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(delta) or delta < 0:
        return None
    return round(delta, 6)


def _state_path() -> Path:
    return Path(settings.data_dir) / STATE_FILE


def read_state() -> dict[str, Any]:
    path = _state_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return {"snapshots": {}, "anomalies": [], "updated_at": None}
        payload.setdefault("snapshots", {})
        payload.setdefault("anomalies", [])
        return payload
    except (OSError, ValueError):
        return {"snapshots": {}, "anomalies": [], "updated_at": None}


def _write_state(state: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _detect(snapshots: dict[str, dict], previous: list[dict], now: float) -> list[dict]:
    """An assignment with no job behind it is a leaked runtime, i.e. money on fire."""
    known = {item.get("account_id"): item for item in previous if isinstance(item, dict)}
    anomalies: list[dict] = []
    for account_id, snapshot in snapshots.items():
        assignments = snapshot.get("assignments") or 0
        leaked = (
            assignments > 0
            and not snapshot.get("active_jobs")
            and not snapshot.get("active_leases")
        )
        if not leaked:
            continue
        previous_item = known.get(account_id) or {}
        anomalies.append(
            {
                "account_id": account_id,
                "alias": snapshot.get("alias"),
                "assignments": assignments,
                "balance": snapshot.get("balance"),
                "rate": snapshot.get("rate"),
                "first_seen": previous_item.get("first_seen") or now,
                "last_seen": now,
                "resolved_at": None,
            }
        )
    active_accounts = {item["account_id"] for item in anomalies}
    for account_id, previous_item in known.items():
        if account_id in active_accounts or previous_item.get("resolved_at"):
            continue
        anomalies.append({**previous_item, "resolved_at": now})
    anomalies.sort(key=lambda item: item.get("last_seen") or 0, reverse=True)
    return anomalies[:MAX_ANOMALIES]


def tick_ccu(repo, owner_id=None, *, sampler=None, now=None, target=None):
    if sampler is None and not sampling_enabled():
        return read_state()
    # API refresh and all workers share the same snapshot file and DB lock.
    with repo.store.upload_lock("ccu-state") as acquired:
        if not acquired:
            return {**read_state(), "busy": True}
        return _poll(repo, sampler, now, target)


def _poll(repo, sampler, now, target):
    """Refresh eligible accounts, preserving other snapshots on targeted requests."""
    sample = sampler or maybe_sample_balance
    moment = time.time() if now is None else now
    state = read_state()
    previous = state.get("anomalies") or []
    snapshots: dict[str, dict] = {}

    # Legacy Google accounts predate the provider field. Mock accounts are always explicit.
    accounts = [
        dict(account, account_id=account.get("account_id") or account["id"]) for account in repo.list("accounts")
        if account.get("owner_id") and account.get("provider") in (None, "google", "colab")
        and not account.get("is_mock") and not account.get("disabled") and not account.get("disconnecting")
        and account.get("enabled") is not False and not account.get("removed")
    ]
    if not accounts and not state.get("snapshots") and not any(
        isinstance(item, dict) and not item.get("resolved_at") for item in previous
    ):
        return state
    # A shared pool account may be busy on behalf of a different owner.
    jobs = _active_job_counts(repo) if accounts else Counter()
    leases = Counter(
        row.get("account_id") for row in repo.list("leases", states=ACTIVE_LEASE_STATES)
    ) if accounts else Counter()
    for account in accounts:
        owner_id, account_id = account["owner_id"], account["account_id"]
        last = state.get("snapshots", {}).get(account_id)
        elapsed = moment - float((last or {}).get("attempted_at") or 0)
        if (target and account_id != target) or (last and 0 <= elapsed < REFRESH_SECONDS):
            if last:
                snapshots[account_id] = last
            continue
        try:
            sample_value = sample(repo, owner_id, account_id)
        except Exception:
            sample_value = None
        if sample_value is None and last:
            # A failed poll is not evidence that a previously idle assignment stopped.
            snapshots[account_id] = {**last, "attempted_at": moment, "error": "sample_failed"}
            continue
        snapshot = {
            "alias": account.get("alias"),
            "balance": (sample_value or {}).get("balance"),
            "rate": (sample_value or {}).get("rate"),
            "assignments": (sample_value or {}).get("assignments"),
            "sampled_at": sample_value.get("at", moment) if sample_value else None,
            "attempted_at": moment,
            "active_jobs": jobs[account_id],
            "active_leases": leases[account_id],
        }
        if sample_value is None:
            snapshot["error"] = "sample_failed"
        snapshots[account_id] = snapshot

    if snapshots == state.get("snapshots") and accounts:
        return {**state, "cooldown": True}
    anomalies = _detect(snapshots, previous, moment)
    new_state = {"snapshots": snapshots, "anomalies": anomalies, "updated_at": moment}
    try:
        _write_state(new_state)
    except OSError as exc:
        log.warning("ccu state write failed: %s", type(exc).__name__)
        return {**state, "write_failed": True}
    return new_state


def snapshot_view(snapshot, now):
    at = snapshot.get("sampled_at")
    failed = bool(snapshot.get("error"))
    status = "failed" if failed else "never" if not at else "stale" if now - at > STALE_SECONDS else "fresh"
    return {
        **{key: snapshot.get(key) for key in (
            "balance", "rate", "assignments", "sampled_at", "attempted_at", "active_jobs", "active_leases"
        )},
        "status": status,
        "stale": status != "fresh",
        **({"error": "sample_failed"} if failed else {}),
    }


def summarize(snapshots: dict[str, dict]) -> dict[str, Any]:
    """Totals across accounts for the usage endpoint."""
    balances = [s["balance"] for s in snapshots.values() if not s.get("stale") and isinstance(s.get("balance"), (int, float))]
    assignments = sum(int(s.get("assignments") or 0) for s in snapshots.values())
    return {
        "accounts": len(snapshots),
        "total_balance": round(sum(balances), 6) if balances and len(balances) == len(snapshots) else None,
        "assignments": assignments,
    }
