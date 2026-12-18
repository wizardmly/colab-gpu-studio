"""Offline interleavings at shared lease admission, authorization and release."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from urllib.parse import parse_qs

import httpx
import pytest
from app.common import APIError
from app.gpu.colab import GoogleColabProvider
from app.gpu.google import GoogleOAuthError, GoogleService
from app.security import decrypt_secret
from test_shared_boot import request
from test_shared_boot_fences import ok
from test_shared_boot_review import boot, operation, transport
from test_shared_keepalive import BASE, Rig


@pytest.fixture
def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path)


@contextmanager
def ready_machine(rig):
    methods = []

    def handler(req):
        methods.append(req.method)
        if req.method == "POST" or req.url.path.startswith("/v1/operations/"):
            return ok(name="operations/one", done=True, response={})
        if req.method == "DELETE":
            return httpx.Response(204)
        if "DELETE" in methods:
            return httpx.Response(404)
        return ok(connectionInfo={"token": "offline"})

    with transport(rig, handler, cli=False):
        boot(rig)
        provider = rig.s.provider_factory
        rig.s.provider_factory = lambda job: provider(job) if job.get("account_id") else rig.provider
        assert rig.inst()["state"] == "retained_idle"
        yield methods


@pytest.mark.parametrize("order", ["cancel_first", "between_commits", "after_transition", "stop_first"])
def test_cancel_and_shared_dispatch_release_once(rig, monkeypatch, order):
    with ready_machine(rig) as calls:
        jid = rig.job(lock=True)
        rig.run(jid, "waiting_for_capacity")
        original = rig.repo.transition_job
        cancelling, bound, finished = Event(), Event(), Event()

        def interleave(job_id, owner_id, state, *args, **kwargs):
            def commit():
                return original(job_id, owner_id, state, *args, **kwargs)

            if state == "cancelled" and kwargs.get("expected_state") == "waiting_for_capacity":
                cancelling.set()
                assert bound.wait(5)
                try:
                    return commit()
                finally:
                    finished.set()
            if state == "allocating":
                assert rig.lease()["current_job_id"] == jid
                if order == "stop_first":
                    rig.service.stop("owner", rig.id, "stop")
                if order == "after_transition":
                    result = commit()
                bound.set()
                assert finished.wait(5)
                if order == "after_transition":
                    return result
            return commit()

        monkeypatch.setattr(rig.repo, "transition_job", interleave)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(rig.s.cancel, "a", jid)
            assert cancelling.wait(5)
            if order == "cancel_first":
                bound.set()
                assert future.result(timeout=5)["state"] == "cancelled"
                rig.s.tick()
                assert not rig.lease().get("current_job_id")
            else:
                assert rig.s.tick()["state"] == "allocating"
                cancelled = future.result(timeout=5)
                assert cancelled["cancel_requested"] and cancelled["state"] != "cancelled"
                assert rig.lease()["current_job_id"] == jid == rig.inst()["current_job_id"]
                assert "DELETE" not in calls
                rig.run(jid, "cancelled")
            assert not rig.inst().get("current_job_id") and not rig.lease().get("current_job_id")
            assert rig.lease()["owner_job_id"] == rig.id
        rig.service.stop("owner", rig.id, "stop")
        for _ in range(3):
            rig.now += 1800
            rig.s.watchdog()
        assert calls.count("DELETE") == 1
        assert rig.inst()["state"] == "deleted" and not rig.inst()["retention_reserved"]


@pytest.mark.parametrize("phase", ["terminal", "quarantined", "stopped", "force", "legacy_force"])
def test_recover_already_terminal_cancel_with_stale_binding(rig, phase):
    with ready_machine(rig) as calls:
        jid = rig.job(lock=True)
        rig.run(jid, "allocating")
        # Recreate a pre-upgrade terminal job that skipped normal cleanup.
        rig.repo.update("jobs", jid, dict(state="cancelled", cancel_requested=True), "a")
        if phase in {"quarantined", "stopped", "legacy_force"}:
            old = dict(state="quarantined", release_reason="lost_job", current_job_id=None,
                       active_job_owner_id=None, dirty_state=True)
            if phase == "legacy_force":
                old.update(state="releasing", manual_stop_requested=True, active_job_owner_id="a")
            rig.repo.update("instances", rig.id, old, "owner")
        if phase in {"stopped", "force"}:
            rig.service.stop("owner", rig.id, "stop", stop_mode="force", force_interrupt_active_job=True)
        for _ in range(3):
            rig.now += 60
            rig.s._tick_shared_instances()
        row = rig.inst()
        assert row["state"] == "deleted" and row["retention_reserved"] == 0
        assert not row["current_job_id"] and not rig.lease()["current_job_id"]
        assert rig.lease()["owner_job_id"] == rig.id and not rig.repo.get("jobs", jid)["lease_id"]
        assert calls.count("DELETE") == 1
        assert sum(x["total_duration_seconds"] for x in rig.service.usage("owner")) == pytest.approx(120)
        assert not rig.service.usage("a")


@pytest.mark.parametrize(
    "conflict", ["active_job", "active_execution", "wrong_owner", "wrong_lease", "claim", "missing_execution", "other_job"]
)
def test_recovery_never_detaches_an_active_or_conflicting_job(rig, conflict):
    rig.create()
    jid = rig.job(lock=True)
    job = rig.run(jid, "running" if conflict == "active_execution" else "allocating")
    rig.service.stop("owner", rig.id, "stop")
    if conflict != "active_job":
        rig.repo.update("jobs", jid, dict(state="cancelled"), "a")
    if conflict == "active_execution":
        assert rig.repo.get("executions", job["execution_id"], "a")["state"] == "running"
    elif conflict == "wrong_owner":
        rig.repo.update("leases", rig.lease()["id"], dict(active_job_owner_id="b"), "owner")
    elif conflict == "wrong_lease":
        rig.repo.update("jobs", jid, dict(lease_id="unrelated"), "a")
    elif conflict == "claim":
        rig.repo.update("jobs", jid, dict(claim_token="pending", claim_until=rig.now + 60), "a")
    elif conflict == "missing_execution":
        rig.repo.update("jobs", jid, dict(execution_id="unconfirmed"), "a")
    elif conflict == "other_job":
        other = rig.job("b")
        rig.repo.update("jobs", other, dict(instance_id=rig.id, state="running"), "b")
    for _ in range(2):
        rig.s._tick_shared_instances()
    assert rig.inst()["current_job_id"] == jid == rig.lease()["current_job_id"]
    assert rig.provider.delete_calls == 0
    if conflict == "active_job":
        rig.run(jid, "completed")
        rig.s._tick_shared_instances()
        assert rig.inst()["state"] == "deleted" and rig.provider.delete_calls == 1


@pytest.mark.parametrize("timing", ["before_exchange", "during_exchange", "releasing"])
def test_active_slot_cannot_change_google_principal(rig, monkeypatch, timing):
    monkeypatch.setenv("GPU_GOOGLE_CLIENT_ID", "offline")
    monkeypatch.setenv("GPU_GOOGLE_SECRET", "offline")
    calls, live = [], set()
    principal = "A"
    exchange_count = 0

    def handler(req):
        nonlocal exchange_count
        if req.url.path == "/token":
            exchange_count += 1
            fields = parse_qs(req.content.decode())
            if fields["grant_type"] == ["refresh_token"]:
                assert fields["refresh_token"] == ["refresh-A"]
                return ok(access_token="access-A-new", refresh_token="refresh-A-new", expires_in=3600)
            if timing == "during_exchange" and exchange_count == 2:
                boot(rig)
            return ok(access_token="access-" + principal, refresh_token="refresh-" + principal, expires_in=3600)
        who = req.headers["Authorization"].split("-")[1]
        calls.append((who, req.method))
        if req.method == "POST":
            live.add(who)
            return ok(name="operations/one", done=True, response={"name": "runtimes/" + req.url.params["runtimeId"]})
        if req.url.path == "/v1beta/runtimes":
            return ok(runtimes=[{"name": "runtimes/" + rig.lease()["runtime_id"]}] if who in live else [])
        if who not in live:
            return httpx.Response(404)
        if req.url.path == "/v1/operations/one":
            return ok(name="operations/one", done=True, response={})
        if req.method == "DELETE":
            live.remove(who)
            return httpx.Response(204)
        return ok(name="runtimes/" + rig.lease()["runtime_id"], connectionInfo={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        google = GoogleService(rig.repo, "owner", account_id=rig.account, client=client)

        def authorize():
            state = google.start("colab")["state"]
            return GoogleService(rig.repo, None, client=client).callback("offline", state)

        assert authorize()["connected"]
        old = google._credential("colab", account_id=rig.account)
        rig.s.provider_factory = lambda _: GoogleColabProvider(
            rig.repo, "owner", client=client, account_id=rig.account
        )
        if timing != "during_exchange":
            boot(rig)
        if timing == "releasing":
            rig.service.stop("owner", rig.id, "stop")
        principal = "B"
        with pytest.raises(APIError) as exc:
            authorize()
        assert exc.value.code == "ACCOUNT_HAS_ACTIVE_RESOURCES"
        assert exchange_count == (2 if timing == "during_exchange" else 1)
        assert google._credential("colab", account_id=rig.account) == old
        assert rig.lease()["runtime_observed"] and live == {"A"}
        row = rig.client.get(BASE).json()["data"][0]
        assert not row["can_retry"] and not row["release_confirmed"] and row["retention_reserved"] == 9.8
        assert request(rig, "retry", retry_of=rig.id).status_code == 409
        assert "access-A" not in str(row) and "refresh-A" not in str(exc.value)

        # Refresh and rotation of the existing grant remain allowed while active.
        assert google.access_token("colab", rejected_token="access-A") == "access-A-new"
        fresh = google._credential("colab", account_id=rig.account)
        assert decrypt_secret(fresh["encrypted_refresh_token"]) == "refresh-A-new"
        assert "refresh-A-new" not in str(fresh)
        rig.service.stop("owner", rig.id, "stop")
        for _ in range(3):
            rig.s._tick_shared_instances()
        assert rig.inst()["state"] == "deleted" and not rig.inst()["retention_reserved"]
        assert not live and calls.count(("A", "DELETE")) == calls.count(("A", "POST")) == 1
        assert all(who == "A" for who, _ in calls)
        assert authorize()["connected"] and google.access_token("colab") == "access-B"


def test_late_refresh_cannot_overwrite_a_new_grant(rig, monkeypatch):
    monkeypatch.setenv("GPU_GOOGLE_CLIENT_ID", "offline")
    monkeypatch.setenv("GPU_GOOGLE_SECRET", "offline")
    principal = "A"

    def handler(req):
        nonlocal principal
        assert req.url.path == "/token"
        if parse_qs(req.content.decode())["grant_type"] == ["refresh_token"]:
            principal = "B"
            assert authorize()["connected"]
            return ok(access_token="stale-A", refresh_token="rotated-A")
        if principal == "missing":
            return ok(access_token="unknown")
        return ok(access_token="access-" + principal, refresh_token="refresh-" + principal)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        google = GoogleService(rig.repo, "owner", account_id=rig.account, client=client)

        def authorize():
            return google.callback("offline", google.start("colab")["state"])

        assert authorize()["connected"]
        with pytest.raises(GoogleOAuthError):
            google.access_token("colab", rejected_token="access-A")
        assert google.access_token("colab") == "access-B"
        principal = "missing"
        with pytest.raises(GoogleOAuthError):
            authorize()
        assert google.access_token("colab") == "access-B"
        assert decrypt_secret(rig.repo.get("credentials", rig.credential["id"])["encrypted_refresh_token"]) == "refresh-B"


@pytest.mark.parametrize("origin", ["sync", "async", "observed"])
@pytest.mark.parametrize("listing", ["present", "partial", "malformed", "timeout", "404", "operation", "second_page"])
def test_failed_operation_does_not_override_ambiguous_absence(rig, origin, listing):
    posts, lists, deletes = [], [], []
    phase = "seen" if origin == "observed" else "missing"

    def handler(req):
        path = req.url.path
        if req.method == "POST":
            posts.append("runtimes/" + req.url.params["runtimeId"])
            if len(posts) > 1:
                return ok(name="operations/two", done=False)
            return ok(**operation("NO_RUNTIMES")) if origin == "sync" else ok(name="operations/one", done=False)
        if req.method == "DELETE":
            deletes.append(path)
            return httpx.Response(204)
        if path == "/v1/operations/two":
            return ok(name="operations/two", done=False)
        if path == "/v1/operations/one":
            return httpx.Response(404) if phase == "seen" else ok(**operation("NO_RUNTIMES"))
        if path == "/v1beta/runtimes":
            lists.append(phase)
            if phase == "gone":
                return ok(runtimes=[])
            if listing == "present":
                return ok(runtimes=[dict(name=posts[0])])
            if listing == "second_page":
                if req.url.params.get("pageToken") == "more":
                    return ok(runtimes=[dict(name=posts[0])])
                return ok(runtimes=[], nextPageToken="more")
            if listing == "partial":
                return ok(runtimes=[], nextPageToken="more")
            if listing == "malformed":
                return ok(runtimes=[{}])
            if listing == "timeout":
                raise httpx.ReadTimeout("private upstream message", request=req)
            if listing == "operation":
                return ok(**operation("NO_RUNTIMES"))
            return httpx.Response(404)
        assert path == "/v1beta/" + posts[0]
        if phase == "seen":
            return ok(name=posts[0], connectionInfo={})
        if phase == "visible" and not deletes:
            return ok(name=posts[0], connectionInfo={"token": "private"})
        return httpx.Response(404)

    with transport(rig, handler, cli=False):
        boot(rig)
        if phase == "seen":
            assert rig.lease()["runtime_observed"] and rig.inst()["state"] == "allocating"
            phase = "missing"
        for delay in (1, 10, 181):
            rig.now += delay
            rig.s._tick_shared_instances()
        row = rig.client.get(BASE + "?detail=true").json()["data"][0]
        assert row["state"] == "releasing" and row["retention_reserved"] == 9.8
        assert row["error_code"] == "NO_RUNTIMES" and "private" not in str(row["events"])
        assert not row["can_retry"] and not row["release_confirmed"] and not row["boot"]["retries_used"]
        assert request(rig, "blocked", retry_of=rig.id).status_code == 409
        assert len(posts) == 1 and not deletes and lists.count("missing") >= 2
        phase = "visible" if listing in {"present", "second_page"} else "gone"
        for _ in range(2):
            rig.s._tick_shared_instances()
        row = rig.client.get(BASE).json()["data"][0]
        assert row["state"] == "deleted" and row["release_confirmed"] and row["can_retry"]
        assert row["retention_reserved"] == 0 and len(posts) == 1
        assert deletes == (["/v1beta/" + posts[0]] if phase == "visible" else [])
        assert request(rig, "safe", retry_of=rig.id).status_code == 202
        assert request(rig, "duplicate", retry_of=rig.id).status_code == 409
        rig.s._tick_shared_instances()
        assert len(set(posts)) == 2 and len(posts) == 2
        seconds = sum(item["total_duration_seconds"] for item in rig.service.usage("owner"))
        assert seconds == pytest.approx(192 if origin == "observed" or phase == "visible" else 0)


@pytest.mark.parametrize("origin", ["sync", "async", "observed"])
def test_failed_operation_with_complete_negative_list_allows_backoff(rig, origin):
    posts, lists = [], []
    observed = origin == "observed"

    def handler(req):
        if req.method == "POST":
            posts.append(req.url.params["runtimeId"])
            if len(posts) > 1:
                return ok(name="operations/two", done=False)
            return ok(**operation("NO_RUNTIMES")) if origin == "sync" else ok(name="operations/one", done=False)
        if req.url.path == "/v1/operations/two":
            return ok(name="operations/two", done=False)
        if req.url.path == "/v1/operations/one":
            return httpx.Response(404) if observed else ok(**operation("NO_RUNTIMES"))
        if req.url.path == "/v1beta/runtimes":
            lists.append(req.url.params.get("pageToken"))
            if len(lists) == 1:
                return ok(runtimes=[], nextPageToken="two")
            return ok(runtimes=[{"name": "runtimes/another-machine"}])
        assert req.method == "GET"
        return ok(connectionInfo={}) if observed else httpx.Response(404)

    with transport(rig, handler, cli=False):
        boot(rig)
        if observed:
            observed = False
            rig.s._tick_shared_instances()
        assert lists == [None, "two"] and rig.inst()["boot"]["next_retry_at"] == rig.now + 10
        rig.now += 9
        rig.s._tick_shared_instances()
        assert len(posts) == 1
        rig.now += 1
        rig.s._tick_shared_instances()
    assert len(set(posts)) == 2 and rig.inst()["boot"]["retries_used"] == 1
