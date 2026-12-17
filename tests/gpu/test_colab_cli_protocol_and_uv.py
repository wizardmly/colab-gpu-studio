"""Tests for google-colab-cli protocol alignment, retained VM keep-alive, and uv package acceleration."""

from __future__ import annotations

import json
import tarfile
import uuid
from types import SimpleNamespace

import httpx
import pytest
from app.db import Store
from app.gpu import runtime_worker as worker
from app.gpu.colab import ColabAllocationError, ColabError, GoogleColabProvider
from app.gpu.compute import GpuConfig, MockGPUExecutor
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from app.security import encrypt_secret


def _cli_provider(repo: Repository, handler, *, owner_id: str = "owner-1") -> GoogleColabProvider:
    google = SimpleNamespace(
        access_token=lambda purpose: "private-access-token",
        _credential=lambda purpose, **kwargs: {"client_id": "764086051850-6qr4p6gpi6hn506pt8ejuq83di341hur.apps.googleusercontent.com"},
    )
    return GoogleColabProvider(
        repo,
        owner_id,
        google=google,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _xssi(payload: dict) -> str:
    return ")]}'\n" + json.dumps(payload)


def test_tunnel_list_specs_and_assign_treat_g4_and_h100_as_high_mem_only():
    repo = Repository(Store("sqlite:///:memory:"))
    seen_assign_params: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tun/m/ccu-info":
            return httpx.Response(200, text=_xssi({"eligibleGpus": ["T4", "L4", "A100", "G4", "H100"]}))
        if request.url.path == "/tun/m/assign":
            seen_assign_params.append(dict(request.url.params))
            if request.method == "GET":
                return httpx.Response(200, text=_xssi({"token": "xsrf-1"}))
            return httpx.Response(
                200,
                text=_xssi({
                    "endpoint": "m-s-g4-test",
                    "runtimeProxyInfo": {"url": "https://proxy.example", "token": "ptok-1", "tokenExpiresInSeconds": 3600},
                }),
            )
        return httpx.Response(404)

    provider = _cli_provider(repo, handler)
    specs = provider.list_specs()
    gpu_pairs = {
        (s["key"]["accelerator"], s["key"]["shape"])
        for s in specs
        if s["key"]["variant"] == "VARIANT_GPU"
    }
    assert ("G4", "SHAPE_STANDARD") in gpu_pairs
    assert ("G4", "SHAPE_HIGHMEM") not in gpu_pairs
    assert ("H100", "SHAPE_STANDARD") in gpu_pairs
    assert ("H100", "SHAPE_HIGHMEM") not in gpu_pairs
    assert ("L4", "SHAPE_HIGHMEM") not in gpu_pairs
    assert ("A100", "SHAPE_HIGHMEM") in gpu_pairs
    assert ("T4", "SHAPE_HIGHMEM") in gpu_pairs

    req_id = str(uuid.uuid4())
    lease = repo.create(
        "leases",
        "owner-1",
        {"owner_job_id": "job-1", "provider": "colab", "runtime_id": "studio-g4", "request_id": req_id, "create_attempts": 1},
    )
    assert lease["id"]
    provider.create(
        {"key": {"variant": "VARIANT_GPU", "accelerator": "G4", "shape": "SHAPE_HIGHMEM"}, "eligible": True},
        req_id,
        "job-1",
        "studio-g4",
    )
    assert seen_assign_params
    assert all("shape" not in p for p in seen_assign_params)
    assert all(p.get("accelerator") == "G4" for p in seen_assign_params)
    provider.client.close()


@pytest.mark.parametrize(
    "outcome,expected_reason,expected_code,should_retry",
    [
        (1, "QUOTA_DENIED", "gpu_capacity_unavailable", True),
        ("QUOTA_DENIED_REQUESTED_VARIANTS", "QUOTA_DENIED_REQUESTED_VARIANTS", "gpu_capacity_unavailable", True),
        (3, "GCE_QUOTA_EXCEEDED", "gpu_capacity_unavailable", True),
        (2, "QUOTA_EXCEEDED_USAGE_TIME", "gpu_account_quota_denied", False),
        (5, "DENYLISTED", "gpu_account_quota_denied", False),
    ],
)
def test_tunnel_assign_outcome_classification_and_retry_gating(outcome, expected_reason, expected_code, should_retry):
    repo = Repository(Store("sqlite:///:memory:"))
    cfg = GpuConfig(
        enabled=True,
        real_enabled=True,
        unit_rate=0.1,
        daily_units=100.0,
        monthly_units=500.0,
        max_job_units=50.0,
        max_runtime_minutes=60,
        capacity_retries=3,
        capacity_retry_base_seconds=15.0,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tun/m/assign":
            if request.method == "GET":
                return httpx.Response(200, text=_xssi({"token": "xsrf-tok"}))
            return httpx.Response(200, text=_xssi({"outcome": outcome}))
        if request.url.path == "/tun/m/assignments":
            return httpx.Response(200, text=_xssi({"assignments": []}))
        return httpx.Response(404)

    provider = _cli_provider(repo, handler)
    provider.list_specs = lambda: [
        {"key": {"variant": "VARIANT_GPU", "accelerator": "A100", "shape": "SHAPE_STANDARD"}, "eligible": True}
    ]
    job = repo.create(
        "jobs",
        "owner-1",
        {
            "state": "allocating",
            "provider": "colab",
            "max_runtime_minutes": 30,
            "snapshot": {"manifest": {"compute_spec": {"variant": "VARIANT_GPU", "accelerator": "A100", "shape": "SHAPE_STANDARD"}}},
            "execution_policy": {"provider": "colab", "gpu_selection": "workflow"},
        },
    )
    scheduler = Scheduler(
        repo,
        config=cfg,
        provider_factory=lambda j: provider,
        executor_factory=lambda j: MockGPUExecutor(),
        clock=lambda: 5000.0,
    )
    failed = scheduler._allocation(job)
    assert failed["error_code"] == expected_code
    lease = repo.get("leases", failed["lease_id"], "owner-1")
    assert lease["operation_done"] is True
    assert expected_reason in (failed.get("error_message") or "")

    after_cleanup = scheduler._cleanup(failed)
    if should_retry:
        assert after_cleanup["state"] == "waiting_for_capacity"
        assert after_cleanup["queue_state"] == "allocation_retry"
    else:
        assert after_cleanup["state"] == "failed"
        assert after_cleanup["error_code"] == "gpu_account_quota_denied"
    provider.client.close()


def test_tunnel_assign_get_503_maps_to_capacity_unavailable():
    repo = Repository(Store("sqlite:///:memory:"))
    req_id = str(uuid.uuid4())
    repo.create(
        "leases",
        "owner-1",
        {"owner_job_id": "job-503", "provider": "colab", "runtime_id": "studio-503", "request_id": req_id, "create_attempts": 1},
    )
    provider = _cli_provider(repo, lambda req: httpx.Response(503))
    with pytest.raises(ColabAllocationError) as exc_info:
        provider.create(
            {"key": {"variant": "VARIANT_GPU", "accelerator": "H100", "shape": "SHAPE_STANDARD"}, "eligible": True},
            req_id,
            "job-503",
            "studio-503",
        )
    assert exc_info.value.reason == "CAPACITY_UNAVAILABLE"
    provider.client.close()


def test_retained_idle_keepalive_pings_tunnel_refreshes_token_and_detects_reclaimed_vm():
    repo = Repository(Store("sqlite:///:memory:"))
    now = [10000.0]
    keepalive_calls: list[tuple[str, str | None]] = []
    assignments_alive = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tun/m/m-s-warm-1/keep-alive/":
            keepalive_calls.append((request.url.path, request.headers.get("X-Colab-Tunnel")))
            return httpx.Response(200 if assignments_alive[0] else 404, text="")
        if request.url.path == "/tun/m/assignments":
            rows = (
                [{
                    "endpoint": "m-s-warm-1",
                    "runtimeProxyInfo": {"url": "https://proxy.new", "token": "fresh-tok", "tokenExpiresInSeconds": 3600},
                }]
                if assignments_alive[0]
                else []
            )
            return httpx.Response(200, text=_xssi({"assignments": rows}))
        return httpx.Response(404)

    provider = _cli_provider(repo, handler)
    req_id = str(uuid.uuid4())
    lease = repo.create(
        "leases",
        "owner-1",
        {
            "state": "idle",
            "owner_job_id": "job-done",
            "provider": "colab",
            "account_id": "acct-1",
            "runtime_id": "studio-warm",
            "request_id": req_id,
            "tunnel_endpoint": "m-s-warm-1",
            "proxy_url": "https://proxy.old",
            "encrypted_proxy_token": encrypt_secret("old-tok"),
            "proxy_token_expires_at": 10100.0,  # within 300s -> should proactively refresh
            "last_active_at": 9800.0,
            "handle": {
                "runtime_name": "runtimes/studio-warm",
                "runtime_id": "studio-warm",
                "request_id": req_id,
                "owner_job_id": "job-done",
                "owner_id": "owner-1",
            },
        },
    )
    inst = repo.create(
        "instances",
        "owner-1",
        {
            "state": "retained_idle",
            "provider": "colab",
            "account_id": "acct-1",
            "lease_id": lease["id"],
            "current_job_id": None,
            "idle_deadline_at": 10900.0,
            "hard_deadline_at": 12000.0,
        },
    )
    repo.create("jobs", "owner-1", {"state": "completed", "provider": "colab", "instance_id": inst["id"]})

    scheduler = Scheduler(
        repo,
        config=GpuConfig(enabled=True, real_enabled=True, unit_rate=0.1),
        provider_factory=lambda j: provider,
        executor_factory=lambda j: MockGPUExecutor(),
        clock=lambda: now[0],
    )

    # 1. Sends GET /tun/m/m-s-warm-1/keep-alive/ with X-Colab-Tunnel: Google and refreshes expiring proxy token.
    res1 = scheduler.keepalive_retained_instances(interval_seconds=120.0)
    assert res1 == {"checked": 1, "kept_alive": 1, "reclaimed": 0}
    assert keepalive_calls == [("/tun/m/m-s-warm-1/keep-alive/", "Google")]
    refreshed_lease = repo.get("leases", lease["id"], "owner-1")
    assert refreshed_lease["proxy_url"] == "https://proxy.new"
    assert refreshed_lease["last_keepalive_at"] is not None

    # 2. Calling again immediately is throttled by interval_seconds (no spam).
    now[0] += 30.0
    res2 = scheduler.keepalive_retained_instances(interval_seconds=120.0)
    assert res2 == {"checked": 0, "kept_alive": 0, "reclaimed": 0}

    # 3. If Google reclaims the VM early (404 + absent from /tun/m/assignments), lease & instance close cleanly.
    assignments_alive[0] = False
    now[0] += 200.0
    repo.update("leases", lease["id"], {"last_keepalive_at": now[0] - 200.0}, "owner-1")
    res3 = scheduler.keepalive_retained_instances(interval_seconds=120.0)
    assert res3 == {"checked": 1, "kept_alive": 0, "reclaimed": 1}
    assert repo.get("leases", lease["id"], "owner-1")["state"] == "deleted"
    assert repo.get("instances", inst["id"], "owner-1")["state"] == "deleted"
    provider.client.close()


def test_runtime_worker_uses_uv_with_pip_fallback_and_excludes_uv_from_env_archive(tmp_path, monkeypatch):
    comfy = tmp_path / "ComfyUI"
    comfy.mkdir()
    (comfy / "requirements.txt").write_text("einops\n", encoding="utf-8")

    # 1. Uses uv in a single merged call when available.
    commands: list[list[str]] = []
    monkeypatch.setattr(worker, "_UV_CMD", ["/usr/local/bin/uv"])
    monkeypatch.delenv("STUDIO_DISABLE_UV", raising=False)

    def fake_run(cmd, *, cwd, timeout, capture=True):
        commands.append(list(cmd))
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(worker, "_run", fake_run)
    worker._pip_install(comfy, timeout=60.0)
    assert len(commands) == 1
    assert commands[0][0] == "/usr/local/bin/uv"
    assert commands[0][1:3] == ["pip", "install"]
    assert "-r" in commands[0] and "huggingface_hub" in commands[0]

    # 2. Falls back transparently to pip if uv raises WorkerError.
    commands.clear()

    def flaky_run(cmd, *, cwd, timeout, capture=True):
        commands.append(list(cmd))
        if cmd[0] == "/usr/local/bin/uv":
            raise worker.WorkerError("uv failed on legacy sdist")
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(worker, "_run", flaky_run)
    installer = worker._install_python_packages(["some-node-pkg"], cwd=comfy, timeout=60.0)
    assert installer == "pip"
    assert len(commands) == 2
    assert commands[0][0] == "/usr/local/bin/uv"
    assert commands[1][2:5] == ["-m", "pip", "install"]

    # 3. _pack_env excludes uv binaries/metadata from Drive env tarballs.
    site = tmp_path / "site"
    site.mkdir()
    before = worker._site_state(site)
    (site / "uv").mkdir()
    (site / "uv" / "__init__.py").write_text("", encoding="utf-8")
    (site / "uv-0.7.0.dist-info").mkdir()
    (site / "my_node_dep").mkdir()
    (site / "my_node_dep" / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    archive = tmp_path / "env.tar.gz"
    worker._pack_env(comfy, site, before, "test-key", archive)
    with tarfile.open(archive, "r:gz") as tar:
        names = tar.getnames()
    assert any("site/my_node_dep" in n for n in names)
    assert not any("site/uv" in n for n in names)

@pytest.mark.parametrize("mode", ["inspect", "legacy-delete", "absent", "ambiguous"])
def test_lost_tunnel_post_is_reconciled_by_owned_nbh_without_reassigning(mode):
    repo = Repository(Store("sqlite://"))
    request_id = str(uuid.uuid4())
    nbh = request_id.replace("-", "_") + "." * 8
    spec = {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_HIGHMEM"}
    job = repo.create("jobs", "owner-1", {"provider": "colab", "state": "cleanup_pending"})
    lease = repo.create("leases", "owner-1", {
        "owner_job_id": job["id"], "provider": "colab", "runtime_id": "studio-lost",
        "request_id": request_id, "state": "cleanup_pending", "create_attempts": 1, "selected_spec": spec,
    })
    calls = []
    assigned = {"endpoint": "m-s-owned", "runtimeProxyInfo": {"url": "https://proxy.example", "token": "private-proxy"}}

    def handler(request):
        path = request.url.path
        calls.append((request.method, path))
        if path == "/tun/m/assign":
            assert dict(request.url.params) == {
                "authuser": "0", "nbh": nbh, "variant": "GPU", "accelerator": "T4", "shape": "hm",
            }
            if request.method == "POST":
                saved = repo.get("leases", lease["id"])
                assert saved["tunnel_nbh"] == nbh and saved["requested_spec"] == spec
                raise httpx.ReadTimeout("lost response", request=request)
            if len(calls) == 1 or mode == "absent":
                return httpx.Response(200, text=_xssi({"token": "xsrf"}))
            if mode == "ambiguous":
                return httpx.Response(200, text=_xssi({"token": "xsrf", "outcome": "UNKNOWN"}))
            return httpx.Response(200, text=_xssi(assigned))
        if path == "/tun/m/assignments":
            released = ("POST", "/tun/m/unassign/m-s-owned") in calls
            return httpx.Response(200, text=_xssi({"assignments": [] if released else [assigned]}))
        assert path == "/tun/m/unassign/m-s-owned"
        if request.method == "GET":
            return httpx.Response(200, text=_xssi({"token": "release-xsrf"}))
        assert request.headers["X-Goog-Colab-Token"] == "release-xsrf"
        return httpx.Response(200)

    provider = _cli_provider(repo, handler)
    scheduler = Scheduler(repo, provider_factory=lambda _: provider)
    handle = scheduler._intent_handle(job, lease)
    with pytest.raises(ColabError):
        provider.create(spec, request_id, job["id"], lease["runtime_id"])
    if mode == "legacy-delete":
        repo.update("leases", lease["id"], {"tunnel_nbh": None, "requested_spec": None})
        assert provider.delete(handle) is True
    elif mode == "absent":
        assert scheduler._cleanup(job)["state"] == "failed"
        assert repo.get("leases", lease["id"])["remote_deleted"] is True
        assert provider.delete(handle) is True
    elif mode == "ambiguous":
        assert provider.inspect(handle)["allocation_unknown"] is True
        assert provider.delete(handle) is False
        assert not repo.get("leases", lease["id"]).get("operation_done")
    else:
        assert provider.inspect(handle)["ready"] is True
        saved = repo.get("leases", lease["id"])
        assert saved["tunnel_endpoint"] == "m-s-owned" and saved["tunnel_nbh"] == nbh
        assert saved["encrypted_proxy_token"] and "private-proxy" not in str(saved)
        assert provider.delete(handle) is True
    assert calls.count(("POST", "/tun/m/assign")) == 1
    assert calls.count(("POST", "/tun/m/unassign/m-s-owned")) == int(mode in {"inspect", "legacy-delete"})
    provider.client.close()
