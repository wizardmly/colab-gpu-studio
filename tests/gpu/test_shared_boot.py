"""Shared boot requests, retries and reconciliation. All provider I/O is simulated."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from app.gpu.colab import ColabAllocationError
from app.gpu.instances import AllocationError, InstanceConflict
from app.gpu.scheduler import Scheduler
from test_shared_keepalive import BASE, Rig, spec


@pytest.fixture
def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path)


def request(rig, key="create", **extra):
    body = dict(
        provider="colab",
        account_id=rig.account,
        gpu_selection="specific",
        requested_spec=spec("G4"),
        warmup_mode="none",
        keepalive_mode="unlimited",
    )
    return rig.client.post(BASE + "/shared", headers={"Idempotency-Key": key}, json={**body, **extra})


def reject(rig, reason="NO_RUNTIMES", times=10):
    rig.provider.fail_create_times = times
    rig.provider.create_error = ColabAllocationError(8, reason)


def test_default_no_duplicate_and_visible_terminal_record(rig):
    reject(rig)
    result = request(rig)
    assert result.status_code == 202, result.text
    rig.id = result.json()["data"]["id"]
    assert request(rig, boot_retries=0).json()["data"]["id"] == rig.id
    assert request(rig, boot_retries=1).status_code == 409
    for _ in range(3):
        rig.s.tick()
    assert rig.provider.create_calls == 1
    (row,) = rig.client.get(BASE + "?state=deleted").json()["data"]
    assert row["id"] == rig.id and row["error_code"] == "NO_RUNTIMES"
    assert row["runtime_deleted"] and row["retention_reserved"] == 0
    assert row["boot"]["attempts"] == 1 and not row["boot"]["max_retries"]
    assert not rig.service.usage("owner")
    assert all(lease["state"] == "deleted" for lease in rig.repo.list("leases"))
    rig.viewer = "a"
    assert request(rig, "retry", retry_of=rig.id).status_code == 403
    for item in [rig.client.get(BASE).json()["data"][0], rig.client.get(f"{BASE}/{rig.id}").json()["data"]]:
        assert not {"boot", "release_reason", "error_code", "provision_spec"} & item.keys()
        assert rig.account not in str(item) and not item["can_manage"]


@pytest.mark.parametrize("value", [-2, 1001, True, 0.5, "1", None])
def test_retry_bounds(rig, value):
    assert request(rig, boot_retries=value).status_code == 422
    with pytest.raises(AllocationError):
        rig.service.create_shared("owner", "invalid", provider="mock", boot_retries=value)
    assert not rig.repo.list("instances")


def test_backoff_until_exhaustion_and_single_manual_successor(rig):
    reject(rig, "CAPACITY_UNAVAILABLE")
    rig.id = request(rig, boot_retries=7).json()["data"]["id"]
    rig.s.tick()
    for count, delay in enumerate([10, 20, 40, 80, 120, 120, 120], start=1):
        row = rig.inst()
        assert row["state"] == "requested" and row["retention_reserved"] > 0
        assert row["boot"]["next_retry_at"] == rig.now + delay
        assert row["boot"]["retries_used"] == count - 1
        assert request(rig, "too-early", retry_of=rig.id).status_code == 409
        rig.now += delay - 1
        rig.s.tick()
        assert rig.provider.create_calls == count
        rig.now += 1
        rig.s.tick()
    rig.now += 3600
    rig.s.tick()
    assert rig.inst()["state"] == "deleted" and rig.inst()["boot"]["attempts"] == 8
    assert rig.provider.create_calls == 8 and rig.inst()["boot"]["retries_used"] == 7
    assert len({row["request_id"] for row in rig.repo.list("leases")}) == 8
    assert not rig.service.usage("owner")
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda key: request(rig, key, retry_of=rig.id), ["one", "two"]))
    assert sorted(r.status_code for r in responses) == [202, 409]
    assert len(rig.repo.list("instances")) == 2
    winner = next(r for r in responses if r.status_code == 202)
    successor = rig.inst()["boot"]["retried_by"]
    assert winner.json()["data"]["id"] == successor
    assert (
        request(rig, winner.request.headers["Idempotency-Key"], retry_of=rig.id).json()["data"]["id"]
        == successor
    )


@pytest.mark.parametrize("limit,stop", [(-1, False), (-1, True), (1000, False)])
def test_long_capacity_wait_survives_restart(rig, limit, stop):
    reject(rig, times=8)
    rig.id = request(rig, boot_retries=limit, keepalive_mode="timed", keepalive_minutes=30).json()["data"]["id"]
    start = rig.now
    for _ in range(8):
        rig.s._tick_shared_instances()
        rig.now = rig.inst()["boot"]["next_retry_at"]
    rig.now += 3600
    boot = rig.client.get(f"{BASE}/{rig.id}").json()["data"]["boot"]
    assert boot["max_retries"] == limit and boot["retries_used"] == 7
    restarted = Scheduler(rig.repo, config=rig.s.config, provider_factory=lambda _: rig.provider,
                          executor_factory=lambda _: rig.executor, clock=lambda: rig.now)
    if stop:
        rig.service.stop("owner", rig.id, "stop")
    restarted.tick()
    row = rig.inst()
    assert rig.now - start > 2700 and not row["boot"].get("next_retry_at")
    if stop:
        assert row["state"] == "deleted" and row["release_reason"] == "manual_stop"
        assert rig.provider.create_calls == 8 and not row["retention_reserved"]
    else:
        assert row["state"] == "retained_idle" and row["keepalive_policy"]["deadline_at"] == rig.now + 1800
        assert rig.provider.create_calls == 9 and row["boot"]["retries_used"] == 8


def test_unlimited_backoff_stays_capped(rig):
    data = dict(boot=dict(max_retries=-1, retries_used=10**9, failed_at=rig.now),
                keepalive_policy=dict(boot_hard_deadline_at=rig.now + 1))
    rig.s._end_or_retry(data, "NO_RUNTIMES")
    assert data["boot"]["next_retry_at"] == rig.now + 120


def test_retry_success_is_same_instance_and_one_reservation(rig):
    reject(rig, times=1)
    row = rig.create("colab", account_id=rig.account, requested_spec=spec("G4"), boot_retries=2)
    rig.now += 10
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: rig.s._tick_shared_instances(), range(2)))
    rig.s.tick()
    assert rig.provider.create_calls == 2
    assert rig.inst()["state"] == "retained_idle"
    assert rig.inst()["retention_reserved"] == row["retention_reserved"]
    assert rig.inst()["boot"]["retries_used"] == 1
    assert len(rig.repo.list("instances")) == 1
    assert len([r for r in rig.repo.list("leases") if r["state"] != "deleted"]) == 1
    assert not rig.service.usage("owner")


def test_auto_candidates_before_one_extra_attempt(rig):
    reject(rig)
    rig.create(boot_retries=1)
    for _ in range(4):
        rig.s.tick()
    assert rig.provider.create_calls == 3 and rig.inst()["boot"]["next_retry_at"] == rig.now + 10
    rig.now += 10
    rig.s.tick()
    assert rig.provider.create_calls == 4 and rig.inst()["state"] == "deleted"


@pytest.mark.parametrize(
    "reason", ["QUOTA_DENIED", "DENYLISTED", "ACCELERATOR_UNAVAILABLE", "private-secret"]
)
def test_permanent_or_untrusted_codes_never_repeat(rig, reason):
    reject(rig, reason)
    rig.create("colab", account_id=rig.account, requested_spec=spec("G4"), boot_retries=-1)
    rig.now += 500
    rig.s.tick()
    assert rig.provider.create_calls == 1 and rig.inst()["state"] == "deleted"
    assert "private-secret" not in rig.client.get(BASE + "?detail=true").text
    assert rig.inst()["error_code"] == ("allocation_failed" if reason == "private-secret" else reason)


@pytest.mark.parametrize("change", ["stop", "ccu", "budget", "revoked", "timeout"])
def test_revalidate_before_retry(rig, change):
    reject(rig)
    rig.create("colab", account_id=rig.account, requested_spec=spec("G4"), boot_retries=-1)
    if change == "stop":
        rig.service.stop("owner", rig.id, "stop")
    elif change == "ccu":
        rig.balances[rig.account] = {"balance": 0}
    elif change == "budget":
        rig.repo.update("accounts", rig.account, {"budget": {"daily": 0.1}}, "owner")
    elif change == "revoked":
        rig.repo.update("accounts", rig.account, {"allow_allocation": False}, "owner")
    else:
        rig.repo.extend_mcp_cooldown("owner", rig.account, rig.now + 3600)
        rig.now += 10
        rig.s.tick()
        assert rig.inst()["state"] == "allocating"
        rig.now += 2700
    rig.now += 10
    rig.s.tick()
    assert rig.provider.create_calls == 1
    assert rig.inst()["state"] == "deleted" and not rig.inst()["retention_reserved"]
    assert not rig.inst()["boot"].get("next_retry_at")
    assert (
        rig.inst()["release_reason"]
        == dict(
            stop="manual_stop",
            ccu="ccu_depleted",
            budget="budget_exhausted",
            revoked="account_revoked",
            timeout="boot_timeout",
        )[change]
    )


def test_uncertain_create_and_pending_delete_never_reissue(rig, monkeypatch):
    rig.provider.fail_create_times = 1
    rig.provider.create_error = TimeoutError("private-secret")
    delete = Mock(side_effect=[False, True])
    monkeypatch.setattr(rig.provider, "delete", delete)
    rig.create(boot_retries=5)
    assert rig.inst()["error_code"] == "allocation_unknown"
    assert "private-secret" not in rig.client.get(BASE + "?detail=true").text
    rig.s.tick()
    assert rig.inst()["state"] == "releasing" and rig.lease()["state"] != "deleted"
    with pytest.raises(InstanceConflict):
        rig.service.create_shared("owner", "retry", retry_of=rig.id, provider="mock")
    rig.s.tick()
    assert rig.provider.create_calls == 1 and rig.inst()["state"] == "deleted"
    assert delete.call_args_list[0] == delete.call_args_list[1]


def test_expired_claim_reconciles_without_another_create(rig):
    rig.id = rig.service.create_shared("owner", "test", provider="mock", boot_retries=5)["id"]
    rig.s._new_shared_lease(rig.inst(), {})
    rig.s._claim_shared_io(rig.inst())
    assert rig.lease()["create_attempts"] == 1
    rig.now += 181
    rig.s.tick()
    rig.s.tick()
    assert rig.inst()["state"] == "deleted" and rig.provider.create_calls == 0
    assert rig.provider.delete_calls == 1


def test_stop_during_create_wins(rig, monkeypatch):
    original = rig.provider.create

    def stop(*args):
        rig.service.stop("owner", rig.id, "stop")
        return original(*args)

    monkeypatch.setattr(rig.provider, "create", stop)
    rig.create(boot_retries=5)
    rig.s.tick()
    assert rig.inst()["state"] == "deleted" and rig.inst()["release_reason"] == "manual_stop"
    assert rig.provider.create_calls == rig.provider.delete_calls == 1


def test_cancel_retry_while_waiting_for_provider_cooldown_is_free(rig):
    reject(rig)
    rig.create("colab", account_id=rig.account, requested_spec=spec("G4"), boot_retries=2)
    rig.repo.extend_mcp_cooldown("owner", rig.account, rig.now + 120)
    rig.now += 10
    rig.s.tick()
    assert rig.inst()["state"] == "allocating" and not rig.lease()["create_attempts"]
    rig.now += 60
    rig.service.stop("owner", rig.id, "cancel")
    rig.s.tick()
    assert rig.inst()["state"] == "deleted" and rig.inst()["boot"]["retries_used"] == 0
    assert not rig.service.usage("owner") and rig.provider.create_calls == 1


@pytest.mark.parametrize("confirmed", [True, False])
def test_rest_error_requires_confirmed_cleanup_before_new_intent(rig, monkeypatch, confirmed):
    def reject_operation(*args):
        rig.repo.update("leases", rig.lease()["id"], {"operation_name": "operations/test"}, "owner")
        raise ColabAllocationError(8, "NO_RUNTIMES")

    create = Mock(side_effect=reject_operation)
    delete = Mock(return_value=confirmed)
    monkeypatch.setattr(rig.provider, "create", create)
    monkeypatch.setattr(rig.provider, "delete", delete)
    rig.create("colab", account_id=rig.account, requested_spec=spec("G4"), boot_retries=1)
    assert delete.call_args.args[0]["operation_name"] == "operations/test"
    assert rig.inst()["state"] == ("requested" if confirmed else "releasing")
    rig.now += 10
    rig.s.tick()
    assert create.call_count == (2 if confirmed else 1)
    assert rig.inst()["state"] == ("deleted" if confirmed else "releasing")


def test_pending_inspect_polls_same_lease_and_only_retries_when_absent(rig, monkeypatch):
    inspect = Mock(
        side_effect=[
            {"ready": False, "operation_pending": True},
            {
                "ready": False,
                "allocation_failed": True,
                "deleted": True,
                "allocation_failure_reason": "NO_RUNTIMES",
            },
            {"ready": True},
        ]
    )
    monkeypatch.setattr(rig.provider, "inspect", inspect)
    rig.create("colab", account_id=rig.account, requested_spec=spec("G4"), boot_retries=1)
    assert rig.inst()["state"] == "allocating"
    rig.s.tick()
    assert rig.inst()["state"] == "requested" and rig.provider.create_calls == 1
    assert inspect.call_args_list[0] == inspect.call_args_list[1]
    rig.now += 10
    rig.s.tick()
    assert rig.inst()["state"] == "retained_idle" and rig.provider.create_calls == 2


def test_probe_failure_releases_without_reallocation_or_raw_error(rig, monkeypatch):
    monkeypatch.setattr(
        rig.executor, "probe_hardware", Mock(side_effect=RuntimeError("private-secret")), raising=False
    )
    rig.create("colab", boot_retries=5)
    assert rig.inst()["state"] == "releasing" and rig.inst()["error_code"] == "probe_failed"
    rig.s.tick()
    assert rig.inst()["state"] == "deleted" and rig.provider.create_calls == rig.provider.delete_calls == 1
    assert "private-secret" not in rig.client.get(BASE + "?detail=true").text


def test_legacy_untrusted_deletion_reason_hidden_in_history_and_events(rig):
    reject(rig)
    rig.create("colab", account_id=rig.account, requested_spec=spec("G4"))
    rig.repo.update(
        "instances", rig.id, dict(release_reason="private-secret", error_code="private-secret"), "owner"
    )
    event = next(e for e in rig.service.events("owner", rig.id) if e["state"] == "deleted")
    rig.repo.update("events", event["id"], {"message": "private-secret"}, "owner")
    result = rig.client.get(BASE + "?detail=true")
    assert result.status_code == 200 and "private-secret" not in result.text
