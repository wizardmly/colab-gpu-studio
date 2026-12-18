"""Administrator history dismissal is independent of resource cleanup."""

import pytest
from test_shared_boot import reject, request
from test_shared_keepalive import BASE, Rig


@pytest.fixture
def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path)


def hide(rig, *ids, confirmed=True):
    return rig.client.post(BASE + "/shared/history/hide", json=dict(instance_ids=ids, confirmed=confirmed))


def failed(rig, key):
    reject(rig)
    instance_id = request(rig, key, boot_retries=0).json()["data"]["id"]
    rig.s.tick()
    return instance_id


def test_hide_history_is_admin_only_atomic_and_terminal_only(rig):
    old = failed(rig, "old")
    waiting = request(rig, "waiting", boot_retries=-1).json()["data"]["id"]
    rig.s.tick()
    personal = rig.repo.create("instances", "owner", dict(state="deleted", is_shared=False))["id"]
    rig.viewer = "a"
    assert hide(rig, old).status_code == 403
    rig.viewer = "owner"
    assert hide(rig, old, confirmed=False).status_code == 422
    assert hide(rig).status_code == 422
    assert hide(rig, old, personal).status_code == 404
    assert hide(rig, old, waiting).status_code == 409
    assert all(not row.get("shared_history_hidden") for row in rig.service.list("owner"))
    assert rig.service.get("owner", waiting)["boot"]["next_retry_at"] == rig.now + 10
    assert hide(rig, old).status_code == 200
    rig.now += 10
    rig.s.tick()
    assert rig.service.get("owner", waiting)["boot"]["retries_used"] == 1


def test_batch_dismissal_persists_without_settling_release_or_rewriting_usage(rig):
    first, second = failed(rig, "first"), failed(rig, "second")
    rig.repo.update("instances", second, {"boot": {"attempts": 1}}, "owner")
    leases, usage, jobs = rig.repo.list("leases"), rig.service.usage("owner"), rig.repo.list("jobs")
    assert hide(rig, first, second).json()["data"]["count"] == 2
    before = rig.service.list("owner")
    assert hide(rig, second).status_code == 200 and rig.service.list("owner") == before
    rows = {r["id"]: r for r in rig.client.get(BASE + "?state=deleted").json()["data"]}
    assert rows[first]["shared_history_hidden"] and rows[first]["can_retry"]
    assert rows[second]["shared_history_hidden"] and not rows[second]["release_confirmed"]
    assert not rows[second]["can_retry"] and rows[second]["release_reason"] == "NO_RUNTIMES"
    assert rig.repo.list("leases") == leases and rig.service.usage("owner") == usage
    assert rig.repo.list("jobs") == jobs and rig.provider.create_calls == 2
    assert request(rig, "blocked", retry_of=second).status_code == 409
    assert request(rig, "allowed", retry_of=first).status_code == 202
    assert request(rig, "duplicate", retry_of=first).status_code == 409
    rig.viewer = "a"
    assert "shared_history_hidden" not in rig.client.get(BASE).text
