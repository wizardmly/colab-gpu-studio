"""Spec-aware serial queueing, automatic warm handoff (even under save), and parallel new-instance override."""
from __future__ import annotations

import pytest
from app.admission import _validate_allocation
from app.common import APIError
from app.db import Store
from app.gpu.compute import GpuConfig, MockColabProvider, MockGPUExecutor
from app.gpu.repository import Repository
from app.gpu.scheduler import Scheduler
from app.job_schemas import Policy, normalize_policy

OWNER = {"id": "owner-1", "role": "admin"}

L4_SPEC = {"key": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"}, "eligible": True}
T4_STD_SPEC = {"key": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"}, "eligible": True}
T4_HIGH_SPEC = {"key": {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_HIGHMEM"}, "eligible": True}
A100_SPEC = {"key": {"variant": "VARIANT_GPU", "accelerator": "A100", "shape": "SHAPE_STANDARD"}, "eligible": True}


class MultiSpecProvider(MockColabProvider):
    def __init__(self, specs=None, **kwargs):
        super().__init__(**kwargs)
        self.specs = list(specs or [L4_SPEC, T4_STD_SPEC, T4_HIGH_SPEC, A100_SPEC])
        self.created_specs = []

    def list_specs(self):
        return list(self.specs)

    def create(self, spec, request_id, job_id, runtime_id):
        self.created_specs.append(spec)
        return super().create(spec, request_id, job_id, runtime_id)


def _setup_account(repo: Repository, account_id: str = "acct-1", *, provider: str = "colab") -> dict:
    return repo.create(
        "accounts",
        OWNER["id"],
        {
            "account_id": account_id,
            "alias": account_id,
            "provider": provider,
            "connected": True,
            "enabled": True,
            "allow_allocation": True,
            "allowed_projects": ["project-1"],
            "budget": {"daily": 100.0, "monthly": 500.0},
        },
        record_id=account_id,
    )


def _create_colab_job(
    repo: Repository,
    key: str,
    *,
    accel: str = "L4",
    shape: str = "SHAPE_STANDARD",
    workflow_key: str = "minimax-h3-ref2v",
    lifecycle: str = "save",
    queue_mode: str = "queue",
    account_id: str = "acct-1",
    instance_id: str | None = None,
    max_runtime_minutes: int = 30,
) -> dict:
    spec_key = {"variant": "VARIANT_GPU", "accelerator": accel, "shape": shape}
    policy = {
        "provider": "colab",
        "lifecycle": lifecycle,
        "account_id": account_id,
        "queue_mode": queue_mode,
        "max_runtime_minutes": max_runtime_minutes,
        **({"allocation": "existing", "instance_id": instance_id} if instance_id else {"allocation": "auto"}),
    }
    snapshot = {"manifest": {"compute_spec": spec_key}}
    return repo.create_job(
        OWNER["id"],
        {
            "project_id": "project-1",
            "model_id": workflow_key,
            "workflow_key": workflow_key,
            "workflow_version": "1.0.0",
            "provider": "colab",
            "requested_account_id": account_id,
            **({"requested_instance_id": instance_id} if instance_id else {}),
            "max_runtime_minutes": max_runtime_minutes,
            "budget_units": max_runtime_minutes * 0.1,
            "estimated_units": 1.0,
            "snapshot": snapshot,
            "execution_policy": policy,
        },
        key,
        admitted={"snapshot": snapshot},
    )[0]


def _make_scheduler(repo: Repository, provider, executor, clock_box=None):
    clock = (lambda: clock_box[0]) if clock_box is not None else (lambda: 1000.0)
    cfg = GpuConfig(
        enabled=True,
        real_enabled=True,
        unit_rate=0.1,
        daily_units=100.0,
        monthly_units=500.0,
        max_job_units=50.0,
        max_runtime_minutes=120,
    )
    return Scheduler(
        repo,
        config=cfg,
        provider_factory=lambda _: provider,
        executor_factory=lambda _: executor,
        clock=clock,
    )


def test_policy_queue_mode_preserves_legacy_wire_contract_when_omitted():
    legacy = Policy()
    assert "queue_mode" not in legacy.model_dump()
    assert "queue_mode" not in normalize_policy(legacy)

    explicit = Policy(provider="colab", queue_mode="new_instance")
    dumped = explicit.model_dump()
    assert dumped["queue_mode"] == "new_instance"
    normalized = normalize_policy(explicit)
    assert normalized["queue_mode"] == "new_instance"
    assert normalized["allocation"] == "auto"


def test_admission_allows_busy_instance_for_queue_and_blocks_for_new_instance_or_deleted():
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, "acct-1", provider="colab")
    busy_inst = repo.create(
        "instances",
        OWNER["id"],
        {
            "account_id": "acct-1",
            "provider": "colab",
            "state": "busy",
            "current_job_id": "job-running",
        },
        record_id="11111111-1111-1111-1111-111111111111",
    )
    queued_policy = normalize_policy({"provider": "colab", "instance_id": busy_inst["id"], "queue_mode": "queue"})
    checked = _validate_allocation(repo, OWNER, queued_policy)
    assert checked["instance_id"] == busy_inst["id"]
    assert checked["account_id"] == "acct-1"

    new_inst_policy = normalize_policy({"provider": "colab", "instance_id": busy_inst["id"], "queue_mode": "new_instance"})
    with pytest.raises(APIError) as exc_info:
        _validate_allocation(repo, OWNER, new_inst_policy)
    assert exc_info.value.code == "INSTANCE_BUSY"

    dead_inst = repo.create(
        "instances",
        OWNER["id"],
        {"account_id": "acct-1", "provider": "colab", "state": "releasing"},
        record_id="22222222-2222-2222-2222-222222222222",
    )
    with pytest.raises(APIError) as dead_exc:
        _validate_allocation(repo, OWNER, normalize_policy({"provider": "colab", "instance_id": dead_inst["id"]}))
    assert dead_exc.value.code == "INSTANCE_UNAVAILABLE"


def test_same_spec_l4_queues_and_seamlessly_hands_off_even_under_save_lifecycle():
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, "acct-1", provider="colab")
    now = [1000.0]
    provider = MultiSpecProvider()
    executor = MockGPUExecutor(polls_before_complete=2)
    scheduler = _make_scheduler(repo, provider, executor, clock_box=now)

    job1 = _create_colab_job(repo, "l4-1", accel="L4", lifecycle="save", max_runtime_minutes=30)
    # Drive job1 until it is actively running on an L4 instance.
    for _ in range(12):
        scheduler.tick()
        if repo.get("jobs", job1["id"], OWNER["id"])["state"] == "running":
            break
    j1_running = repo.get("jobs", job1["id"], OWNER["id"])
    assert j1_running["state"] == "running"
    inst1_id = j1_running["instance_id"]
    lease1_id = j1_running["lease_id"]
    assert provider.create_calls == 1

    # Advance clock halfway through job1, then submit job2 (also L4 + save).
    now[0] = 2200.0
    job2 = _create_colab_job(repo, "l4-2", accel="L4", lifecycle="save", max_runtime_minutes=30)

    # Tick until job2 parks in waiting_for_capacity and job1 finishes.
    for _ in range(40):
        now[0] += 5.0
        scheduler.tick()
        j2 = repo.get("jobs", job2["id"], OWNER["id"])
        j1 = repo.get("jobs", job1["id"], OWNER["id"])
        if j1["state"] == "running" and j2["state"] == "waiting_for_capacity":
            assert j2.get("queue_state") == "waiting_capacity"
            assert j2.get("queue_gpu") == "L4"
            assert "L4" in (j2.get("queue_message") or "")
        if j1["state"] == "completed":
            break

    j1_done = repo.get("jobs", job1["id"], OWNER["id"])
    j2_handed = repo.get("jobs", job2["id"], OWNER["id"])
    assert j1_done["state"] == "completed"
    # Critical: even though lifecycle="save", warm VM was NOT deleted; it was handed directly to job2.
    assert j1_done.get("runtime_deleted") is False
    assert provider.delete_calls == 0
    assert provider.create_calls == 1
    assert j2_handed["instance_id"] == inst1_id
    assert j2_handed["lease_id"] == lease1_id
    # Extended deadline gives job2 its full 30m runtime instead of dying at job1's original deadline (1000+1800=2800).
    assert float(j2_handed["deadline_epoch"]) > 2800.0

    # Drive job2 to completion; once queue is empty, save lifecycle deletes the VM.
    for _ in range(40):
        now[0] += 5.0
        scheduler.tick()
        if repo.get("jobs", job2["id"], OWNER["id"])["state"] == "completed":
            break

    j2_done = repo.get("jobs", job2["id"], OWNER["id"])
    assert j2_done["state"] == "completed"
    assert provider.create_calls == 1
    assert provider.delete_calls == 1
    assert repo.get("instances", inst1_id, OWNER["id"])["state"] == "deleted"


def test_spec_aware_queue_l4_jumps_ahead_of_older_t4_then_t4_runs_after_l4_releases():
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, "acct-1", provider="colab")
    now = [1000.0]
    provider = MultiSpecProvider()
    executor = MockGPUExecutor(polls_before_complete=2)
    scheduler = _make_scheduler(repo, provider, executor, clock_box=now)

    # Start L4 job1 on the single Google account.
    job1_l4 = _create_colab_job(repo, "l4-1", accel="L4", lifecycle="save")
    for _ in range(12):
        scheduler.tick()
        if repo.get("jobs", job1_l4["id"], OWNER["id"])["state"] == "running":
            break
    assert repo.get("jobs", job1_l4["id"], OWNER["id"])["state"] == "running"
    assert len(provider.created_specs) == 1
    assert provider.created_specs[0]["key"]["accelerator"] == "L4"

    # Submit T4 job FIRST, then another L4 job SECOND while L4 job1 is running.
    now[0] = 1010.0
    job2_t4 = _create_colab_job(repo, "t4-1", accel="T4", workflow_key="moss-image-sft-t2i", lifecycle="save")
    now[0] = 1020.0
    job3_l4 = _create_colab_job(repo, "l4-2", accel="L4", lifecycle="save")

    # Advance ticks until job1_l4 completes: neither job2_t4 nor job3_l4 should open a 2nd VM prematurely.
    for _ in range(40):
        now[0] += 1.0
        scheduler.tick()
        j2_mid = repo.get("jobs", job2_t4["id"], OWNER["id"])
        j3_mid = repo.get("jobs", job3_l4["id"], OWNER["id"])
        if j2_mid["state"] == "waiting_for_capacity":
            assert j2_mid.get("queue_gpu") == "T4"
        if j3_mid["state"] == "waiting_for_capacity":
            assert j3_mid.get("queue_gpu") == "L4"
        if repo.get("jobs", job1_l4["id"], OWNER["id"])["state"] == "completed":
            break

    assert repo.get("jobs", job1_l4["id"], OWNER["id"])["state"] == "completed"
    # L4 warm machine must be handed to job3_l4 (matching L4 queue), even though job2_t4 is older.
    j3_after_handoff = repo.get("jobs", job3_l4["id"], OWNER["id"])
    j2_after_handoff = repo.get("jobs", job2_t4["id"], OWNER["id"])
    assert j3_after_handoff["instance_id"] == repo.get("jobs", job1_l4["id"], OWNER["id"])["instance_id"]
    assert j2_after_handoff.get("instance_id") is None
    assert len(provider.created_specs) == 1
    assert provider.delete_calls == 0

    # Now drive job3_l4 (never starved by older waiting job2_t4!) and then job2_t4 to completion.
    for _ in range(80):
        now[0] += 1.0
        scheduler.tick()
        if (
            repo.get("jobs", job3_l4["id"], OWNER["id"])["state"] == "completed"
            and repo.get("jobs", job2_t4["id"], OWNER["id"])["state"] == "completed"
        ):
            break

    j3_done = repo.get("jobs", job3_l4["id"], OWNER["id"])
    j2_done = repo.get("jobs", job2_t4["id"], OWNER["id"])
    assert j3_done["state"] == "completed"
    assert j2_done["state"] == "completed"
    assert j3_done["instance_id"] == repo.get("jobs", job1_l4["id"], OWNER["id"])["instance_id"]
    assert j2_done["instance_id"] != j3_done["instance_id"]
    assert [s["key"]["accelerator"] for s in provider.created_specs] == ["L4", "T4"]
    assert provider.delete_calls == 2


def test_t4_standard_does_not_handoff_to_t4_highmem_but_highmem_hands_off_to_standard():
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, "acct-1", provider="colab")
    now = [1000.0]
    provider = MultiSpecProvider()
    executor = MockGPUExecutor(polls_before_complete=1)
    scheduler = _make_scheduler(repo, provider, executor, clock_box=now)

    # T4 SHAPE_STANDARD must NOT hand off to T4 SHAPE_HIGHMEM (prevents OOM).
    j_std = _create_colab_job(repo, "t4-std", accel="T4", shape="SHAPE_STANDARD", workflow_key="moss-image-sft-t2i")
    for _ in range(12):
        scheduler.tick()
        if repo.get("jobs", j_std["id"], OWNER["id"])["state"] == "running":
            break
    now[0] += 10.0
    j_high = _create_colab_job(repo, "t4-high", accel="T4", shape="SHAPE_HIGHMEM", workflow_key="krea2-moss-dual-t2i")
    for _ in range(60):
        now[0] += 1.0
        scheduler.tick()
        if repo.get("jobs", j_high["id"], OWNER["id"])["state"] == "completed":
            break

    j_std_done = repo.get("jobs", j_std["id"], OWNER["id"])
    j_high_done = repo.get("jobs", j_high["id"], OWNER["id"])
    assert j_std_done["state"] == "completed" and j_high_done["state"] == "completed"
    assert j_std_done["instance_id"] != j_high_done["instance_id"]
    assert provider.delete_calls == 2
    assert len(provider.created_specs) == 2

    # Conversely, an active T4 SHAPE_HIGHMEM can safely hand off to a waiting T4 SHAPE_STANDARD.
    now[0] += 10.0
    j_high2 = _create_colab_job(repo, "t4-high-2", accel="T4", shape="SHAPE_HIGHMEM", workflow_key="krea2-moss-dual-t2i")
    for _ in range(12):
        scheduler.tick()
        if repo.get("jobs", j_high2["id"], OWNER["id"])["state"] == "running":
            break
    now[0] += 10.0
    j_std2 = _create_colab_job(repo, "t4-std-2", accel="T4", shape="SHAPE_STANDARD", workflow_key="moss-image-sft-t2i")
    for _ in range(60):
        now[0] += 1.0
        scheduler.tick()
        if repo.get("jobs", j_std2["id"], OWNER["id"])["state"] == "completed":
            break

    j_high2_done = repo.get("jobs", j_high2["id"], OWNER["id"])
    j_std2_done = repo.get("jobs", j_std2["id"], OWNER["id"])
    assert j_high2_done["instance_id"] == j_std2_done["instance_id"]
    assert len(provider.created_specs) == 3
    assert provider.delete_calls == 3


def test_new_instance_queue_mode_allocates_second_machine_in_parallel():
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, "acct-1", provider="colab")
    now = [1000.0]
    provider = MultiSpecProvider()
    executor = MockGPUExecutor(polls_before_complete=4)
    scheduler = _make_scheduler(repo, provider, executor, clock_box=now)

    job1 = _create_colab_job(repo, "l4-running", accel="L4", lifecycle="save", queue_mode="queue")
    for _ in range(12):
        scheduler.tick()
        if repo.get("jobs", job1["id"], OWNER["id"])["state"] == "running":
            break
    assert repo.get("jobs", job1["id"], OWNER["id"])["state"] == "running"

    now[0] = 1005.0
    job2 = _create_colab_job(repo, "l4-parallel", accel="L4", lifecycle="save", queue_mode="new_instance")
    for _ in range(12):
        scheduler.tick()
        j2_cur = repo.get("jobs", job2["id"], OWNER["id"])
        if j2_cur["state"] in {"preparing", "loading", "running"}:
            break

    j1_cur = repo.get("jobs", job1["id"], OWNER["id"])
    j2_cur = repo.get("jobs", job2["id"], OWNER["id"])
    assert j2_cur.get("instance_id") is not None
    assert j2_cur["instance_id"] != j1_cur["instance_id"]
    assert provider.create_calls == 2
    assert len(repo.list("instances", OWNER["id"])) == 2


def test_cancel_retention_while_running_restores_busy_and_releases_on_complete_and_idle_unretain_releases():
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, "acct-1", provider="colab")
    now = [1000.0]
    provider = MultiSpecProvider()
    executor = MockGPUExecutor(polls_before_complete=3)
    scheduler = _make_scheduler(repo, provider, executor, clock_box=now)

    # 1. Start a running L4 job with lifecycle="save", retain it mid-run, then cancel retention mid-run.
    job1 = _create_colab_job(repo, "ret-run-1", accel="L4", lifecycle="save", max_runtime_minutes=30)
    for _ in range(12):
        scheduler.tick()
        if repo.get("jobs", job1["id"], OWNER["id"])["state"] == "running":
            break
    j1_running = repo.get("jobs", job1["id"], OWNER["id"])
    assert j1_running["state"] == "running"
    inst1_id = j1_running["instance_id"]

    retained = scheduler.instances.retention(OWNER["id"], inst1_id, "retain", 15, "mid-run-retain")
    assert retained["state"] == "retained_idle"
    assert retained["retention_mode"] == "retain"
    assert repo.get("jobs", job1["id"], OWNER["id"])["retention_mode"] == "retain"
    assert repo.get("jobs", job1["id"], OWNER["id"])["retained_until"] is not None

    unretained = scheduler.instances.retention(OWNER["id"], inst1_id, "save", 0, "mid-run-unretain")
    assert unretained["state"] == "busy"
    assert unretained["retention_mode"] == "save"
    assert unretained["idle_deadline_at"] is None
    j1_unretained = repo.get("jobs", job1["id"], OWNER["id"])
    assert j1_unretained["retention_mode"] == "save"
    assert j1_unretained["retained_until"] is None
    assert j1_unretained["instance_state"] == "busy"

    # Finishing job1 must now release the runtime instead of retaining it idle.
    for _ in range(30):
        now[0] += 2.0
        scheduler.tick()
        if repo.get("jobs", job1["id"], OWNER["id"])["state"] == "completed":
            break
    assert repo.get("jobs", job1["id"], OWNER["id"])["state"] == "completed"
    assert provider.delete_calls == 1
    assert repo.get("instances", inst1_id, OWNER["id"])["state"] == "deleted"

    # 2. If a job already finished into retained_idle, cancelling retention moves it to releasing and watchdog deletes it.
    now[0] += 10.0
    job2 = _create_colab_job(repo, "ret-idle-2", accel="L4", lifecycle="save", max_runtime_minutes=30)
    for _ in range(12):
        scheduler.tick()
        if repo.get("jobs", job2["id"], OWNER["id"])["state"] == "running":
            break
    inst2_id = repo.get("jobs", job2["id"], OWNER["id"])["instance_id"]
    scheduler.instances.retention(OWNER["id"], inst2_id, "retain", 15, "keep-idle")
    for _ in range(30):
        now[0] += 2.0
        scheduler.tick()
        if repo.get("jobs", job2["id"], OWNER["id"])["state"] == "completed":
            break
    assert repo.get("instances", inst2_id, OWNER["id"])["state"] == "retained_idle"
    assert provider.delete_calls == 1

    cancelled_idle = scheduler.instances.retention(OWNER["id"], inst2_id, "save", 0, "cancel-idle-retain")
    assert cancelled_idle["state"] == "releasing"
    assert cancelled_idle["retention_mode"] == "save"
    assert repo.get("jobs", job2["id"], OWNER["id"])["retained_until"] is None

    scheduler.watchdog()
    assert provider.delete_calls == 2
    assert repo.get("instances", inst2_id, OWNER["id"])["state"] == "deleted"


def test_specific_gpu_policy_validation_and_rates():
    from app.gpu.rates import A100_HIGHMEM, HOURLY, T4_HIGHMEM, minute_rate
    from app.job_schemas import JobInput
    from pydantic import ValidationError

    # Empty Policy stays wire-compatible (no unexpected v0.2 defaults).
    assert "requested_spec" not in Policy().model_dump()
    assert "requested_spec" not in normalize_policy(Policy())

    # Specific GPU normalizes shorthand / wrapped specs and round-trips through JobInput.
    job = JobInput(
        project_id="p",
        model_id="m",
        workflow_key="w",
        workflow_version=1,
        execution_policy=Policy(
            provider="colab",
            gpu_selection="specific",
            requested_spec={"accelerator": "g4", "shape": "standard"},
        ),
    )
    raw = job.model_dump()["execution_policy"]
    assert raw["gpu_selection"] == "specific"
    assert raw["requested_spec"] == {
        "variant": "VARIANT_GPU",
        "accelerator": "G4",
        "shape": "SHAPE_STANDARD",
    }
    norm = normalize_policy(raw)
    assert norm["gpu_selection"] == "specific"
    assert norm["requested_spec"] == raw["requested_spec"]

    # Providing requested_spec without gpu_selection infers specific mode.
    inferred = Policy(
        provider="colab",
        requested_spec={"key": {"variant": "GPU", "accelerator": "a100", "shape": "HIGHMEM"}},
    )
    assert inferred.gpu_selection == "specific"
    assert inferred.requested_spec == {
        "variant": "VARIANT_GPU",
        "accelerator": "A100",
        "shape": "SHAPE_HIGHMEM",
    }
    assert normalize_policy(inferred)["gpu_selection"] == "specific"

    # Switching back to workflow/auto drops requested_spec.
    cleared = Policy(provider="colab", gpu_selection="workflow", requested_spec={"accelerator": "G4"})
    assert cleared.requested_spec is None
    assert "requested_spec" not in cleared.model_dump()

    # Specific mode without requested_spec or with non-GPU spec is rejected.
    with pytest.raises(ValidationError):
        Policy(provider="colab", gpu_selection="specific")
    with pytest.raises(ValidationError):
        Policy(provider="colab", gpu_selection="specific", requested_spec={"variant": "VARIANT_CPU", "accelerator": "NONE"})

    # CU rates cover G4, H100, and A100 high-memory specs.
    assert minute_rate({"accelerator": "G4", "shape": "SHAPE_STANDARD"}) == pytest.approx(HOURLY["G4"] / 60)
    assert minute_rate({"accelerator": "H100", "shape": "SHAPE_STANDARD"}) == pytest.approx(HOURLY["H100"] / 60)
    assert minute_rate({"accelerator": "A100", "shape": "SHAPE_HIGHMEM"}) == pytest.approx(A100_HIGHMEM / 60)
    assert minute_rate({"accelerator": "T4", "shape": "SHAPE_HIGHMEM"}) == pytest.approx(T4_HIGHMEM / 60)


def test_specific_gpu_overrides_workflow_spec_without_fallback_and_routes_queue():
    import uuid

    from app.gpu.compute import ComputeError

    acct_id = str(uuid.uuid4())
    g4_spec = {"key": {"variant": "VARIANT_GPU", "accelerator": "G4", "shape": "SHAPE_STANDARD"}, "eligible": True}
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, acct_id, provider="colab")
    now = [2000.0]
    provider = MultiSpecProvider(specs=[L4_SPEC, g4_spec, A100_SPEC])
    executor = MockGPUExecutor(polls_before_complete=2)
    scheduler = _make_scheduler(repo, provider, executor, clock_box=now)

    def _create_specific(key: str, accel: str, shape: str = "SHAPE_STANDARD") -> dict:
        manifest_spec = {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"}
        requested = {"variant": "VARIANT_GPU", "accelerator": accel, "shape": shape}
        policy = normalize_policy(
            Policy(
                provider="colab",
                lifecycle="save",
                account_id=acct_id,
                gpu_selection="specific",
                requested_spec=requested,
                queue_mode="queue",
            )
        )
        snapshot = {"manifest": {"compute_spec": manifest_spec}}
        return repo.create_job(
            OWNER["id"],
            {
                "project_id": "project-1",
                "model_id": "minimax-h3-ref2v",
                "workflow_key": "minimax-h3-ref2v",
                "workflow_version": "1.0.0",
                "provider": "colab",
                "requested_account_id": acct_id,
                "max_runtime_minutes": 30,
                "budget_units": 3.0,
                "estimated_units": 1.0,
                "snapshot": snapshot,
                "execution_policy": policy,
            },
            key,
            admitted={"snapshot": snapshot},
        )[0]

    # Workflow manifest says L4, but user explicitly chose G4 -> must allocate G4 and disable auto-fallback.
    job1 = _create_specific("spec-g4-1", "G4")
    assert scheduler._spec_fallback_enabled(job1) is False
    for _ in range(12):
        scheduler.tick()
        if repo.get("jobs", job1["id"], OWNER["id"])["state"] == "running":
            break
    j1_running = repo.get("jobs", job1["id"], OWNER["id"])
    assert j1_running["state"] == "running"
    assert len(provider.created_specs) == 1
    assert provider.created_specs[0]["key"]["accelerator"] == "G4"

    # A second G4-specific job queues on G4 and seamlessly reuses the warm G4 machine.
    now[0] += 5.0
    job2 = _create_specific("spec-g4-2", "G4")
    for _ in range(5):
        now[0] += 1.0
        scheduler.tick()
        j2_mid = repo.get("jobs", job2["id"], OWNER["id"])
        if j2_mid["state"] == "waiting_for_capacity":
            assert j2_mid.get("queue_gpu") == "G4"
            break
    for _ in range(50):
        now[0] += 1.0
        scheduler.tick()
        if repo.get("jobs", job2["id"], OWNER["id"])["state"] == "completed":
            break
    j2_done = repo.get("jobs", job2["id"], OWNER["id"])
    assert j2_done["state"] == "completed"
    assert j2_done["instance_id"] == j1_running["instance_id"]
    assert len(provider.created_specs) == 1
    assert provider.delete_calls == 1

    # Requesting an ineligible GPU (H100 not in provider specs) fails explicitly without silent fallback.
    ineligible_job = _create_specific("spec-h100-missing", "H100")
    with pytest.raises(ComputeError, match="H100"):
        scheduler._select_spec(ineligible_job, provider)


def test_failed_colab_job_retries_in_place_on_same_record_preserving_specific_gpu():
    import uuid

    from app.gpu.colab import ColabAllocationError

    acct_id = str(uuid.uuid4())
    h100_spec = {"key": {"variant": "VARIANT_GPU", "accelerator": "H100", "shape": "SHAPE_STANDARD"}, "eligible": True}

    class FlakyH100Provider(MultiSpecProvider):
        def __init__(self):
            super().__init__(specs=[h100_spec, L4_SPEC])
            self.fail_next = 1

        def create(self, spec, request_id, job_id, runtime_id):
            if self.fail_next > 0:
                self.fail_next -= 1
                self.created_specs.append(spec)
                raise ColabAllocationError(9, "NO_RUNTIMES")
            return super().create(spec, request_id, job_id, runtime_id)

        def inspect(self, handle):
            if not handle or handle.get("runtime_name", "").startswith("runtimes/"):
                return {"deleted": True, "allocation_failed": True}
            return super().inspect(handle)

    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, acct_id, provider="colab")
    now = [3000.0]
    provider = FlakyH100Provider()
    executor = MockGPUExecutor(polls_before_complete=1)
    scheduler = _make_scheduler(repo, provider, executor, clock_box=now)

    requested = {"variant": "VARIANT_GPU", "accelerator": "H100", "shape": "SHAPE_STANDARD"}
    policy = normalize_policy(
        Policy(
            provider="colab",
            lifecycle="save",
            account_id=acct_id,
            gpu_selection="specific",
            requested_spec=requested,
            queue_mode="queue",
        )
    )
    snapshot = {"manifest": {"compute_spec": L4_SPEC["key"]}}
    job, _ = repo.create_job(
        OWNER["id"],
        {
            "project_id": "project-1",
            "model_id": "minimax-h3-ref2v",
            "workflow_key": "minimax-h3-ref2v",
            "workflow_version": "1.0.0",
            "provider": "colab",
            "requested_account_id": acct_id,
            "max_runtime_minutes": 30,
            "budget_units": 3.0,
            "estimated_units": 1.0,
            "snapshot": snapshot,
            "execution_policy": policy,
        },
        "colab-inplace-1",
        admitted={"snapshot": snapshot},
    )

    for _ in range(15):
        now[0] += 1.0
        scheduler.tick()
        if repo.get("jobs", job["id"], OWNER["id"])["state"] == "failed":
            break
    failed = repo.get("jobs", job["id"], OWNER["id"])
    assert failed["state"] == "failed"
    assert failed["error_code"] == "gpu_capacity_unavailable"

    # Manual retry reuses the exact same job record (no duplicate job created) and keeps H100 spec.
    retried = repo.retry_attempt(job["id"], OWNER["id"], "manual-retry-1")
    assert retried["id"] == job["id"]
    assert retried["state"] == "queued"
    assert retried.get("error_code") is None
    assert retried.get("instance_id") is None
    assert retried["execution_policy"]["gpu_selection"] == "specific"
    assert retried["execution_policy"]["requested_spec"] == requested
    assert len(retried["attempt_history"]) == 1
    assert retried["attempt_history"][0]["error_code"] == "gpu_capacity_unavailable"
    assert len(repo.list("jobs", OWNER["id"])) == 1

    # Second attempt now succeeds on H100 on the same job record.
    for _ in range(30):
        now[0] += 1.0
        scheduler.tick()
        if repo.get("jobs", job["id"], OWNER["id"])["state"] == "completed":
            break
    done = repo.get("jobs", job["id"], OWNER["id"])
    assert done["state"] == "completed"
    assert done["id"] == job["id"]
    assert len(repo.list("jobs", OWNER["id"])) == 1
    assert [s["key"]["accelerator"] for s in provider.created_specs] == ["H100", "H100"]


def test_colab_allocation_no_runtimes_auto_retries_with_backoff_then_succeeds_or_fails():
    import uuid

    from app.gpu.colab import ColabAllocationError

    acct_id = str(uuid.uuid4())
    h100_spec = {"key": {"variant": "VARIANT_GPU", "accelerator": "H100", "shape": "SHAPE_STANDARD"}, "eligible": True}

    class CapacityFlakyProvider(MultiSpecProvider):
        def __init__(self, fail_times: int):
            super().__init__(specs=[h100_spec, L4_SPEC])
            self.fail_times = fail_times
            self.attempts = 0

        def create(self, spec, request_id, job_id, runtime_id):
            self.attempts += 1
            self.created_specs.append(spec)
            if self.attempts <= self.fail_times:
                raise ColabAllocationError(9, "NO_RUNTIMES")
            return super().create(spec, request_id, job_id, runtime_id)

        def inspect(self, handle):
            if not handle or handle.get("runtime_name", "").startswith("runtimes/"):
                return {"deleted": True, "allocation_failed": True}
            return super().inspect(handle)

    def _new_h100_job(repo: Repository, key: str) -> dict:
        requested = {"variant": "VARIANT_GPU", "accelerator": "H100", "shape": "SHAPE_STANDARD"}
        policy = normalize_policy(
            Policy(
                provider="colab",
                lifecycle="save",
                account_id=acct_id,
                gpu_selection="specific",
                requested_spec=requested,
                queue_mode="queue",
            )
        )
        snapshot = {"manifest": {"compute_spec": L4_SPEC["key"]}}
        return repo.create_job(
            OWNER["id"],
            {
                "project_id": "project-1",
                "model_id": "minimax-h3-ref2v",
                "workflow_key": "minimax-h3-ref2v",
                "workflow_version": "1.0.0",
                "provider": "colab",
                "requested_account_id": acct_id,
                "max_runtime_minutes": 30,
                "budget_units": 3.0,
                "estimated_units": 1.0,
                "snapshot": snapshot,
                "execution_policy": policy,
            },
            key,
            admitted={"snapshot": snapshot},
        )[0]

    # Scenario A: fails twice with NO_RUNTIMES, auto-retries after 15s and 30s, then succeeds on 3rd attempt.
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, acct_id, provider="colab")
    now = [4000.0]
    provider = CapacityFlakyProvider(fail_times=2)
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
        capacity_retry_max_seconds=60.0,
    )
    scheduler = Scheduler(
        repo,
        config=cfg,
        provider_factory=lambda job: provider,
        executor_factory=lambda job: MockGPUExecutor(polls_before_complete=1),
        clock=lambda: now[0],
    )
    job = _new_h100_job(repo, "auto-retry-ok")

    for _ in range(10):
        scheduler.tick()
        cur = repo.get("jobs", job["id"], OWNER["id"])
        if cur.get("queue_state") == "allocation_retry":
            break
    wait1 = repo.get("jobs", job["id"], OWNER["id"])
    assert wait1["state"] == "waiting_for_capacity"
    assert wait1["queue_state"] == "allocation_retry"
    assert wait1["queue_gpu"] == "H100"
    assert wait1["alloc_retry_count"] == 1
    assert wait1["alloc_retry_at"] == pytest.approx(4015.0)
    assert "1/3" in (wait1.get("queue_message") or "")
    assert provider.attempts == 1

    # Before cooldown expires, ticks do NOT spam Colab create().
    now[0] = 4010.0
    for _ in range(4):
        scheduler.tick()
    assert provider.attempts == 1

    # After 15s cooldown, 2nd attempt hits NO_RUNTIMES -> exponential backoff to 30s.
    now[0] = 4015.0
    for _ in range(12):
        scheduler.tick()
        cur = repo.get("jobs", job["id"], OWNER["id"])
        if cur.get("alloc_retry_count") == 2:
            break
    wait2 = repo.get("jobs", job["id"], OWNER["id"])
    assert wait2["state"] == "waiting_for_capacity"
    assert wait2["alloc_retry_count"] == 2
    assert wait2["alloc_retry_at"] == pytest.approx(4045.0)
    assert provider.attempts == 2

    # After 30s cooldown, 3rd attempt succeeds on the exact same job record.
    now[0] = 4045.0
    for _ in range(25):
        now[0] += 1.0
        scheduler.tick()
        if repo.get("jobs", job["id"], OWNER["id"])["state"] == "completed":
            break
    done = repo.get("jobs", job["id"], OWNER["id"])
    assert done["state"] == "completed"
    assert provider.attempts == 3
    assert len(repo.list("jobs", OWNER["id"])) == 1

    # Scenario B: persistent NO_RUNTIMES exhausts configured retries and fails with retry summary.
    repo2 = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo2, acct_id, provider="colab")
    now2 = [5000.0]
    provider2 = CapacityFlakyProvider(fail_times=10)
    cfg2 = GpuConfig(
        enabled=True,
        real_enabled=True,
        unit_rate=0.1,
        daily_units=100.0,
        monthly_units=500.0,
        max_job_units=50.0,
        max_runtime_minutes=60,
        capacity_retries=2,
        capacity_retry_base_seconds=10.0,
        capacity_retry_max_seconds=30.0,
    )
    scheduler2 = Scheduler(
        repo2,
        config=cfg2,
        provider_factory=lambda job: provider2,
        executor_factory=lambda job: MockGPUExecutor(polls_before_complete=1),
        clock=lambda: now2[0],
    )
    job2 = _new_h100_job(repo2, "auto-retry-exhaust")
    for _ in range(40):
        now2[0] += 10.0
        scheduler2.tick()
        if repo2.get("jobs", job2["id"], OWNER["id"])["state"] == "failed":
            break
    exhausted = repo2.get("jobs", job2["id"], OWNER["id"])
    assert exhausted["state"] == "failed"
    assert exhausted["error_code"] == "gpu_capacity_unavailable"
    assert provider2.attempts == 3  # 1 initial + 2 automatic retries
    assert "已自动重试 2 次" in (exhausted.get("error_message") or "")

    # Scenario C: cancelling a job during retry cooldown cancels immediately without waiting.
    now2[0] = 6000.0
    job3 = _new_h100_job(repo2, "auto-retry-cancel")
    for _ in range(10):
        scheduler2.tick()
        if repo2.get("jobs", job3["id"], OWNER["id"]).get("queue_state") == "allocation_retry":
            break
    assert repo2.get("jobs", job3["id"], OWNER["id"])["state"] == "waiting_for_capacity"
    cancelled = scheduler2.cancel(OWNER["id"], job3["id"])
    assert cancelled["state"] == "cancelled"


def test_policy_failure_retry_controls_none_alloc_and_all_runtime_retries():
    import uuid

    from app.gpu.colab import ColabAllocationError
    from pydantic import ValidationError

    # Legacy wire compatibility: omitting failure_retry emits no new fields.
    assert "failure_retry" not in Policy().model_dump()
    assert "failure_retry_max" not in normalize_policy(Policy())

    # Validation bounds & normalization: 0 disables auto-retry, -1 means unlimited, >1000 / <-1 rejected.
    p_none = normalize_policy(Policy(provider="colab", failure_retry="none"))
    assert p_none["failure_retry"] == "none"
    assert p_none["failure_retry_max"] == 0
    p_zero = normalize_policy(Policy(provider="colab", failure_retry="alloc", failure_retry_max=0))
    assert p_zero["failure_retry"] == "none"
    assert p_zero["failure_retry_max"] == 0
    p_high = normalize_policy(Policy(provider="colab", failure_retry="alloc", failure_retry_max=100))
    assert p_high["failure_retry"] == "alloc"
    assert p_high["failure_retry_max"] == 100
    p_unlim = normalize_policy(Policy(provider="colab", failure_retry="alloc", failure_retry_max=-1))
    assert p_unlim["failure_retry"] == "alloc"
    assert p_unlim["failure_retry_max"] == -1
    with pytest.raises(ValidationError):
        Policy(provider="colab", failure_retry="alloc", failure_retry_max=-2)
    with pytest.raises(ValidationError):
        Policy(provider="colab", failure_retry="all", failure_retry_max=1001)

    acct_id = str(uuid.uuid4())
    h100_spec = {"key": {"variant": "VARIANT_GPU", "accelerator": "H100", "shape": "SHAPE_STANDARD"}, "eligible": True}

    def _make_job(repo: Repository, key: str, failure_retry: str, failure_retry_max: int) -> dict:
        policy = normalize_policy(
            Policy(
                provider="colab",
                lifecycle="save",
                account_id=acct_id,
                gpu_selection="specific",
                requested_spec={"variant": "VARIANT_GPU", "accelerator": "H100", "shape": "SHAPE_STANDARD"},
                failure_retry=failure_retry,
                failure_retry_max=failure_retry_max,
            )
        )
        snapshot = {"manifest": {"compute_spec": L4_SPEC["key"]}}
        return repo.create_job(
            OWNER["id"],
            {
                "project_id": "project-1",
                "model_id": "minimax-h3-ref2v",
                "workflow_key": "minimax-h3-ref2v",
                "workflow_version": "1.0.0",
                "provider": "colab",
                "requested_account_id": acct_id,
                "max_runtime_minutes": 30,
                "budget_units": 3.0,
                "estimated_units": 1.0,
                "snapshot": snapshot,
                "execution_policy": policy,
            },
            key,
            admitted={"snapshot": snapshot},
        )[0]

    # 1. failure_retry="none" disables auto-retry even when server config has capacity_retries=5.
    class AlwaysNoRuntimes(MultiSpecProvider):
        def __init__(self):
            super().__init__(specs=[h100_spec])
            self.attempts = 0

        def create(self, spec, request_id, job_id, runtime_id):
            self.attempts += 1
            raise ColabAllocationError(9, "NO_RUNTIMES")

        def inspect(self, handle):
            return {"deleted": True, "allocation_failed": True}

    repo1 = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo1, acct_id, provider="colab")
    now1 = [7000.0]
    prov1 = AlwaysNoRuntimes()
    cfg = GpuConfig(
        enabled=True,
        real_enabled=True,
        unit_rate=0.1,
        daily_units=100.0,
        monthly_units=500.0,
        max_job_units=50.0,
        max_runtime_minutes=60,
        capacity_retries=5,
        capacity_retry_base_seconds=5.0,
        capacity_retry_max_seconds=20.0,
    )
    sched1 = Scheduler(
        repo1, config=cfg, provider_factory=lambda j: prov1,
        executor_factory=lambda j: MockGPUExecutor(polls_before_complete=1), clock=lambda: now1[0],
    )
    job_none = _make_job(repo1, "retry-none", "none", 0)
    for _ in range(15):
        now1[0] += 1.0
        sched1.tick()
        if repo1.get("jobs", job_none["id"], OWNER["id"])["state"] == "failed":
            break
    assert repo1.get("jobs", job_none["id"], OWNER["id"])["state"] == "failed"
    assert prov1.attempts == 1

    # 2. failure_retry="alloc" does NOT auto-retry runtime start errors, while failure_retry="all" DOES.
    repo2 = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo2, acct_id, provider="colab")
    now2 = [8000.0]
    prov2 = MultiSpecProvider(specs=[h100_spec])

    class FlakyStartExecutor(MockGPUExecutor):
        def __init__(self, fail_first: int = 1):
            super().__init__(polls_before_complete=1)
            self.fail_first = fail_first
            self.attempts = 0

        def start(self, handle, job, execution_id):
            self.attempts += 1
            if self.attempts <= self.fail_first:
                raise RuntimeError("transient comfy start failure")
            return super().start(handle, job, execution_id)

    exec_alloc = FlakyStartExecutor(fail_first=1)
    sched2 = Scheduler(
        repo2, config=cfg, provider_factory=lambda j: prov2,
        executor_factory=lambda j: exec_alloc, clock=lambda: now2[0],
    )
    job_alloc = _make_job(repo2, "retry-alloc-only", "alloc", 3)
    for _ in range(20):
        now2[0] += 1.0
        sched2.tick()
        if repo2.get("jobs", job_alloc["id"], OWNER["id"])["state"] == "failed":
            break
    assert repo2.get("jobs", job_alloc["id"], OWNER["id"])["state"] == "failed"
    assert repo2.get("jobs", job_alloc["id"], OWNER["id"])["error_code"] == "gpu_start_failed"
    assert exec_alloc.attempts == 1

    # Submit with failure_retry="all", max=2 -> retries runtime failure once and completes!
    exec_all = FlakyStartExecutor(fail_first=1)
    sched3 = Scheduler(
        repo2, config=cfg, provider_factory=lambda j: prov2,
        executor_factory=lambda j: exec_all, clock=lambda: now2[0],
    )
    job_all = _make_job(repo2, "retry-all", "all", 2)
    saw_runtime_retry = False
    for _ in range(40):
        now2[0] += 5.0
        sched3.tick()
        cur = repo2.get("jobs", job_all["id"], OWNER["id"])
        if cur.get("queue_state") == "runtime_retry":
            saw_runtime_retry = True
        if cur["state"] == "completed":
            break
    assert saw_runtime_retry is True
    assert repo2.get("jobs", job_all["id"], OWNER["id"])["state"] == "completed"
    assert exec_all.attempts == 2

    # 3. failure_retry_max=-1 (unlimited) retries indefinitely past default caps until it succeeds.
    class FailSevenTimesProvider(MultiSpecProvider):
        def __init__(self):
            super().__init__(specs=[h100_spec])
            self.attempts = 0

        def create(self, spec, request_id, job_id, runtime_id):
            self.attempts += 1
            if self.attempts <= 7:
                raise ColabAllocationError(9, "NO_RUNTIMES")
            return super().create(spec, request_id, job_id, runtime_id)

        def inspect(self, handle):
            if not handle or handle.get("runtime_name", "").startswith("runtimes/"):
                return {"deleted": True, "allocation_failed": True}
            return super().inspect(handle)

    repo3 = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo3, acct_id, provider="colab")
    now3 = [9000.0]
    prov3 = FailSevenTimesProvider()
    sched4 = Scheduler(
        repo3, config=cfg, provider_factory=lambda j: prov3,
        executor_factory=lambda j: MockGPUExecutor(polls_before_complete=1), clock=lambda: now3[0],
    )
    job_unlim = _make_job(repo3, "retry-unlimited", "alloc", -1)
    saw_unlimited_msg = False
    for _ in range(120):
        now3[0] += 20.0
        sched4.tick()
        cur = repo3.get("jobs", job_unlim["id"], OWNER["id"])
        if "无限重试" in (cur.get("queue_message") or ""):
            saw_unlimited_msg = True
        if cur["state"] == "completed":
            break
    assert saw_unlimited_msg is True
    assert repo3.get("jobs", job_unlim["id"], OWNER["id"])["state"] == "completed"
    assert prov3.attempts == 8


def test_instance_conflict_exposes_chinese_reason_and_auto_unbinds_and_retries():
    import uuid

    from app.gpu.instances import InstanceConflict

    acct_id = str(uuid.uuid4())
    a100_spec = {"key": {"variant": "VARIANT_GPU", "accelerator": "A100", "shape": "SHAPE_STANDARD"}, "eligible": True}

    def _create_a100(repo: Repository, key: str, failure_retry: str, failure_retry_max: int) -> dict:
        policy = normalize_policy(
            Policy(
                provider="colab",
                lifecycle="save",
                account_id=acct_id,
                gpu_selection="specific",
                requested_spec={"variant": "VARIANT_GPU", "accelerator": "A100", "shape": "SHAPE_STANDARD"},
                failure_retry=failure_retry,
                failure_retry_max=failure_retry_max,
            )
        )
        snapshot = {"manifest": {"compute_spec": L4_SPEC["key"]}}
        return repo.create_job(
            OWNER["id"],
            {
                "project_id": "project-1",
                "model_id": "minimax-h3-ref2v",
                "workflow_key": "minimax-h3-ref2v",
                "workflow_version": "1.0.0",
                "provider": "colab",
                "requested_account_id": acct_id,
                "max_runtime_minutes": 30,
                "budget_units": 3.0,
                "estimated_units": 1.0,
                "snapshot": snapshot,
                "execution_policy": policy,
            },
            key,
            admitted={"snapshot": snapshot},
        )[0]

    # 1. With failure_retry="none", InstanceConflict surfaces readable Chinese reason instead of raw class name.
    repo1 = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo1, acct_id, provider="colab")
    now1 = [10000.0]
    prov1 = MultiSpecProvider(specs=[a100_spec])
    cfg = GpuConfig(
        enabled=True,
        real_enabled=True,
        unit_rate=0.1,
        daily_units=100.0,
        monthly_units=500.0,
        max_job_units=50.0,
        max_runtime_minutes=60,
        capacity_retries=5,
        capacity_retry_base_seconds=15.0,
        capacity_retry_max_seconds=60.0,
    )
    sched1 = Scheduler(
        repo1, config=cfg, provider_factory=lambda j: prov1,
        executor_factory=lambda j: MockGPUExecutor(polls_before_complete=1), clock=lambda: now1[0],
    )
    sched1.instances.bind_lease = lambda *_a, **_kw: (_ for _ in ()).throw(
        InstanceConflict("实例正在清理，不能接管租约")
    )
    job_fail = _create_a100(repo1, "conflict-msg", "none", 0)
    for _ in range(15):
        now1[0] += 1.0
        sched1.tick()
        if repo1.get("jobs", job_fail["id"], OWNER["id"])["state"] == "failed":
            break
    failed = repo1.get("jobs", job_fail["id"], OWNER["id"])
    assert failed["state"] == "failed"
    assert failed["error_code"] == "gpu_instance_conflict"
    assert "实例正在清理，不能接管租约" in (failed.get("error_message") or "")
    assert "GPU operation failed" not in (failed.get("error_message") or "")

    # 2A. Exact reproduction of pre-startup conflict when the instance enters releasing/cleanup
    #     before bind_lease: auto-unbinds old instance, allocates a fresh one, and completes.
    repo2 = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo2, acct_id, provider="colab")
    now2 = [11000.0]
    prov2 = MultiSpecProvider(specs=[a100_spec])
    sched2 = Scheduler(
        repo2, config=cfg, provider_factory=lambda j: prov2,
        executor_factory=lambda j: MockGPUExecutor(polls_before_complete=1), clock=lambda: now2[0],
    )
    real_bind2 = sched2.instances.bind_lease
    stale_id = [None]

    def _mark_releasing_once(job_arg, lease_arg):
        if stale_id[0] is None:
            stale_id[0] = job_arg["instance_id"]
            repo2.update("instances", stale_id[0], {"state": "releasing"}, OWNER["id"])
        return real_bind2(job_arg, lease_arg)

    sched2.instances.bind_lease = _mark_releasing_once
    job_ok = _create_a100(repo2, "conflict-recover-releasing", "alloc", 3)

    saw_retry_msg = ""
    for _ in range(40):
        now2[0] += 2.0
        sched2.tick()
        cur = repo2.get("jobs", job_ok["id"], OWNER["id"])
        if cur.get("queue_state") == "allocation_retry" and not saw_retry_msg:
            saw_retry_msg = cur.get("queue_message") or ""
        if cur["state"] == "completed":
            break

    done = repo2.get("jobs", job_ok["id"], OWNER["id"])
    assert done["state"] == "completed"
    assert "实例正在清理，不能接管租约" in saw_retry_msg
    assert "自动解绑旧实例" in saw_retry_msg
    assert done["instance_id"] != stale_id[0]
    assert repo2.get("instances", stale_id[0], OWNER["id"])["state"] == "deleted"

    # 2B. If another job owns the instance, auto-unbind leaves the other job's busy instance
    #     untouched, shows the localized Chinese reason, waits for capacity, then completes once free.
    repo3 = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo3, acct_id, provider="colab")
    now3 = [12000.0]
    prov3 = MultiSpecProvider(specs=[a100_spec])
    sched3 = Scheduler(
        repo3, config=cfg, provider_factory=lambda j: prov3,
        executor_factory=lambda j: MockGPUExecutor(polls_before_complete=1), clock=lambda: now3[0],
    )
    real_bind3 = sched3.instances.bind_lease
    hijacked_id = [None]

    def _hijack_once(job_arg, lease_arg):
        if hijacked_id[0] is None:
            hijacked_id[0] = job_arg["instance_id"]
            repo3.update("instances", hijacked_id[0], {"current_job_id": "other-job-999", "state": "busy"}, OWNER["id"])
        return real_bind3(job_arg, lease_arg)

    sched3.instances.bind_lease = _hijack_once
    job_busy = _create_a100(repo3, "conflict-recover-busy", "alloc", 3)
    saw_busy_msg = ""
    for _ in range(15):
        now3[0] += 1.0
        sched3.tick()
        cur = repo3.get("jobs", job_busy["id"], OWNER["id"])
        if cur.get("queue_state") == "allocation_retry" and not saw_busy_msg:
            saw_busy_msg = cur.get("queue_message") or ""
            break
    assert "该实例已被其他任务占用" in saw_busy_msg
    assert "自动解绑旧实例" in saw_busy_msg
    other_inst = repo3.get("instances", hijacked_id[0], OWNER["id"])
    assert other_inst["state"] == "busy"
    assert other_inst["current_job_id"] == "other-job-999"

    # Once the other job releases its instance, our retried job immediately allocates a fresh one and finishes.
    repo3.update("instances", hijacked_id[0], {"current_job_id": None, "state": "deleted", "runtime_deleted": True}, OWNER["id"])
    for _ in range(30):
        now3[0] += 2.0
        sched3.tick()
        if repo3.get("jobs", job_busy["id"], OWNER["id"])["state"] == "completed":
            break
    done_busy = repo3.get("jobs", job_busy["id"], OWNER["id"])
    assert done_busy["state"] == "completed"
    assert done_busy["instance_id"] != hijacked_id[0]


def test_allocate_skips_expired_idle_and_deleted_stable_id_and_retry_clears_hard_deadline():
    import uuid

    from app.gpu.instances import InstanceService

    acct_id = str(uuid.uuid4())
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, acct_id, provider="colab")
    a100_key = {"variant": "VARIANT_GPU", "accelerator": "A100", "shape": "SHAPE_STANDARD"}

    # 1. Expired retained_idle instance (expired idle_deadline_at or expired idle lease) is NEVER reused.
    expired_lease = repo.create(
        "leases",
        OWNER["id"],
        {"state": "idle", "selected_spec": {"key": a100_key}, "idle_deadline_at": 1000.0, "deadline_epoch": 2000.0},
    )
    expired_inst = repo.create(
        "instances",
        OWNER["id"],
        {
            "account_id": acct_id,
            "provider": "colab",
            "state": "retained_idle",
            "current_job_id": None,
            "lease_id": expired_lease["id"],
            "runtime_spec_requested": a100_key,
            "idle_deadline_at": 1000.0,
        },
    )
    service = InstanceService(repo, clock=lambda: 1500.0, config={"unit_rate": 0.1, "daily_units": 100.0})
    job = repo.create_job(
        OWNER["id"],
        {
            "project_id": "project-1",
            "model_id": "minimax-h3-ref2v",
            "workflow_key": "minimax-h3-ref2v",
            "workflow_version": "1.0.0",
            "provider": "colab",
            "requested_account_id": acct_id,
            "budget_units": 1.0,
            "execution_policy": {"provider": "colab", "account_id": acct_id, "gpu_selection": "specific", "requested_spec": a100_key},
        },
        "skip-expired-idle",
        admitted={"snapshot": {"manifest": {"compute_spec": a100_key}}},
    )[0]
    fresh = service.allocate(job)
    assert fresh["id"] != expired_inst["id"]
    assert fresh["state"] == "allocating"

    # 2. If an instance matching deterministic stable_id is already deleted, allocate mints a fresh id.
    service.mark_deleted(OWNER["id"], fresh["id"], confirmed=True)
    fresh2 = service.allocate(job)
    assert fresh2["id"] != fresh["id"]
    assert fresh2["state"] == "allocating"

    # 3. Manual retry_attempt clears stale hard_deadline_at / idle_deadline_at / retained_until.
    repo.update(
        "jobs",
        job["id"],
        {"state": "failed", "hard_deadline_at": 500.0, "idle_deadline_at": 400.0, "retained_until": 400.0},
        OWNER["id"],
    )
    retried = repo.retry_attempt(job["id"], OWNER["id"], "clear-stale-deadlines")
    assert retried.get("hard_deadline_at") is None
    assert retried.get("idle_deadline_at") is None
    assert retried.get("retained_until") is None


def test_claim_next_job_handles_mixed_timestamps_cooling_cleanup_and_clears_claim_on_requeue():
    import uuid

    acct_id = str(uuid.uuid4())
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, acct_id, provider="colab")
    now = [20000.0]
    a100_key = {"variant": "VARIANT_GPU", "accelerator": "A100", "shape": "SHAPE_STANDARD"}
    provider = MultiSpecProvider(specs=[{"key": a100_key, "eligible": True}])
    scheduler = _make_scheduler(repo, provider, MockGPUExecutor(polls_before_complete=1), clock_box=now)

    # Job 1: cooling down in cleanup_pending (bucket=0) with numeric created_epoch.
    j_clean = repo.create(
        "jobs",
        OWNER["id"],
        {
            "state": "cleanup_pending",
            "provider": "colab",
            "created_epoch": 19000.0,
            "cleanup_next_epoch": 20300.0,
        },
    )
    # Job 2: retried job with ISO string created_at (no created_epoch) and stale claim_token before requeue.
    j_retry = repo.create_job(
        OWNER["id"],
        {
            "project_id": "project-1",
            "model_id": "minimax-h3-ref2v",
            "workflow_key": "minimax-h3-ref2v",
            "workflow_version": "1.0.0",
            "provider": "colab",
            "requested_account_id": acct_id,
            "max_runtime_minutes": 30,
            "budget_units": 3.0,
            "estimated_units": 1.0,
            "execution_policy": {"provider": "colab", "account_id": acct_id, "gpu_selection": "specific", "requested_spec": a100_key},
        },
        "requeue-wakeup-test",
        admitted={"snapshot": {"manifest": {"compute_spec": a100_key}}},
    )[0]
    repo.update(
        "jobs",
        j_retry["id"],
        {"state": "cleaning_up", "claim_token": "stale-tok", "claim_until": 20120.0},
        OWNER["id"],
    )
    requeued = repo.requeue_allocation_retry(
        j_retry["id"],
        OWNER["id"],
        retry_count=1,
        retry_at=20015.0,
        queue_gpu="A100",
        message="A100 暂时无空闲算力，15 秒后自动第 1/5 次重试",
    )
    assert requeued is not None
    assert requeued.get("claim_token") is None
    assert requeued.get("claim_until") is None

    # Before cooldown expires: neither the cooling cleanup_pending nor the cooling retry job is claimed.
    claimed_early, _ = scheduler._claim_next_job()
    assert claimed_early is None

    # Right after 15s cooldown: mixed timestamps sort cleanly without TypeError, and cooling cleanup_pending
    # does NOT starve j_retry from advancing to validating!
    now[0] = 20015.0
    tick = scheduler.tick()
    assert tick["advanced"] is True
    assert tick["job_id"] == j_retry["id"]
    assert tick["state"] == "validating"
    assert repo.get("jobs", j_clean["id"], OWNER["id"])["state"] == "cleanup_pending"


def test_watchdog_claims_cleaning_up_job_to_prevent_worker_double_cleanup():
    import uuid

    acct_id = str(uuid.uuid4())
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, acct_id, provider="colab")
    now = [30000.0]
    a100_key = {"variant": "VARIANT_GPU", "accelerator": "A100", "shape": "SHAPE_STANDARD"}
    observed: dict = {}

    class InspectClaimProvider(MultiSpecProvider):
        def inspect(self, handle):
            return {"ready": False, "allocation_failed": True, "allocation_error_code": "NO_RUNTIMES"}

        def delete(self, handle):
            live = repo.get("jobs", job["id"], OWNER["id"])
            observed["claim_token_during_watchdog"] = live.get("claim_token")
            observed["worker_claim_during_watchdog"] = scheduler._claim_next_job()[0]
            return {"deleted": True}

    provider = InspectClaimProvider(specs=[{"key": a100_key, "eligible": True}])
    scheduler = _make_scheduler(repo, provider, MockGPUExecutor(polls_before_complete=1), clock_box=now)

    job = repo.create_job(
        OWNER["id"],
        {
            "project_id": "project-1",
            "model_id": "minimax-h3-ref2v",
            "workflow_key": "minimax-h3-ref2v",
            "workflow_version": "1.0.0",
            "provider": "colab",
            "requested_account_id": acct_id,
            "max_runtime_minutes": 30,
            "budget_units": 3.0,
            "estimated_units": 1.0,
            "execution_policy": {
                "provider": "colab",
                "account_id": acct_id,
                "gpu_selection": "specific",
                "requested_spec": a100_key,
                "failure_retry": "alloc",
                "failure_retry_max": -1,
            },
        },
        "watchdog-claim-mutex",
        admitted={"snapshot": {"manifest": {"compute_spec": a100_key}}},
    )[0]

    # Advance through validating -> waiting_for_capacity -> allocating -> preparing -> NO_RUNTIMES -> cleaning_up.
    for _ in range(10):
        cur = repo.get("jobs", job["id"], OWNER["id"])
        if cur["state"] == "cleaning_up":
            break
        scheduler.tick()
    assert repo.get("jobs", job["id"], OWNER["id"])["state"] == "cleaning_up"

    # Watchdog must hold a live claim_token while advancing _cleanup so worker._claim_next_job() cannot double-enter.
    res = scheduler.watchdog()
    assert res["acquired"] is True
    assert res["recovered"] == 1
    assert observed.get("claim_token_during_watchdog") is not None
    assert observed.get("worker_claim_during_watchdog") is None

    after = repo.get("jobs", job["id"], OWNER["id"])
    assert after["state"] == "waiting_for_capacity"
    assert after["alloc_retry_count"] == 1
    assert after.get("claim_token") is None


def test_concurrent_cleanup_never_overwrites_requeued_unlimited_retry():
    """Reproduce the worker-vs-watchdog 154ms overlap where Process A requeues retry #5
    while Process B still finishes delete -> _mark_instance_deleted -> _finish_cleanup."""
    import copy
    import uuid

    acct_id = str(uuid.uuid4())
    repo = Repository(Store("sqlite:///:memory:"))
    _setup_account(repo, acct_id, provider="colab")
    now = [40000.0]
    a100_key = {"variant": "VARIANT_GPU", "accelerator": "A100", "shape": "SHAPE_STANDARD"}
    delete_calls = {"n": 0, "fail_second": False}
    stale_snapshot: dict = {}

    class OverlappingDeleteProvider(MultiSpecProvider):
        def inspect(self, handle):
            return {"ready": False, "allocation_failed": True, "allocation_error_code": "NO_RUNTIMES"}

        def delete(self, handle):
            delete_calls["n"] += 1
            if delete_calls["n"] == 1:
                # Simulate Process A winning cleanup and requeuing retry #5 while Process B is in provider.delete().
                live_before_requeue = repo.get("jobs", job["id"], OWNER["id"])
                lease_id = live_before_requeue["lease_id"]
                scheduler._mark_instance_deleted(copy.deepcopy(live_before_requeue))
                repo.update(
                    "leases",
                    lease_id,
                    {"state": "deleted", "remote_deleted": True, "remote_delete_source": "cleanup_provider_confirmation"},
                    OWNER["id"],
                )
                expected_retry = int(live_before_requeue.get("alloc_retry_count") or 0) + 1
                requeued = scheduler._finish_cleanup(
                    copy.deepcopy(live_before_requeue),
                    "failed",
                    "GPU cleanup completed",
                    _cleanup_attempt_id=live_before_requeue.get("attempt_id"),
                )
                assert requeued["state"] == "waiting_for_capacity"
                assert requeued["alloc_retry_count"] == expected_retry
                if delete_calls["fail_second"]:
                    return {"deleted": False}
            return {"deleted": True}

    provider = OverlappingDeleteProvider(specs=[{"key": a100_key, "eligible": True}])
    scheduler = _make_scheduler(repo, provider, MockGPUExecutor(polls_before_complete=1), clock_box=now)

    job = repo.create_job(
        OWNER["id"],
        {
            "project_id": "project-1",
            "model_id": "minimax-h3-ref2v",
            "workflow_key": "minimax-h3-ref2v",
            "workflow_version": "1.0.0",
            "provider": "colab",
            "requested_account_id": acct_id,
            "max_runtime_minutes": 30,
            "budget_units": 3.0,
            "estimated_units": 1.0,
            "execution_policy": {
                "provider": "colab",
                "account_id": acct_id,
                "gpu_selection": "specific",
                "requested_spec": a100_key,
                "failure_retry": "alloc",
                "failure_retry_max": -1,
            },
        },
        "concurrent-cleanup-unlimited-retry",
        admitted={"snapshot": {"manifest": {"compute_spec": a100_key}}},
    )[0]

    for _ in range(10):
        cur = repo.get("jobs", job["id"], OWNER["id"])
        if cur["state"] == "cleaning_up":
            break
        scheduler.tick()

    # Fast-forward counter to simulate retry #4 failing and about to enter unlimited retry #5.
    repo.update(
        "jobs",
        job["id"],
        {"alloc_retry_count": 4, "attempt_id": "alloc-retry-4-prev"},
        OWNER["id"],
    )
    stale_snapshot.update(copy.deepcopy(repo.get("jobs", job["id"], OWNER["id"])))
    lease_id = stale_snapshot["lease_id"]

    # Process B runs _cleanup() while Process A commits retry #5 mid-delete.
    result = scheduler._cleanup(copy.deepcopy(stale_snapshot))
    assert result["state"] == "waiting_for_capacity"
    assert result["alloc_retry_count"] == 5
    assert result.get("instance_id") is None
    assert result.get("error_code") is None
    assert result.get("stopped_at") is None

    # A stale direct _finish_cleanup or transition_job from the superseded attempt must also be rejected.
    still = scheduler._finish_cleanup(copy.deepcopy(stale_snapshot), "failed", "GPU cleanup completed")
    assert still["state"] == "waiting_for_capacity"
    still2 = repo.transition_job(
        job["id"],
        OWNER["id"],
        "failed",
        "stale transition",
        {},
        now[0],
        expected_state="waiting_for_capacity",
        expected_attempt_id="alloc-retry-4-prev",
    )
    assert still2["state"] == "waiting_for_capacity"

    # Confirm no spurious "GPU cleanup completed" event was written after retry #5.
    events = [ev for ev in repo.list("events", OWNER["id"]) if ev.get("job_id") == job["id"]]
    assert not any(ev.get("message") == "GPU cleanup completed" for ev in events)
    assert any("第 5 次重试（无限重试，可随时取消）" in str(ev.get("message") or "") for ev in events)
    assert repo.get("leases", lease_id, OWNER["id"])["state"] == "deleted"

    # Cooldown elapses -> retry #5 wakes cleanly into validating and can keep retrying indefinitely.
    now[0] = float(result["alloc_retry_at"]) + 1.0
    tick = scheduler.tick()
    assert tick["advanced"] is True
    assert tick["state"] == "validating"

    # Variant 2: Process B receives confirmed=False AFTER Process A already deleted lease & requeued retry #6.
    for _ in range(10):
        cur = repo.get("jobs", job["id"], OWNER["id"])
        if cur["state"] == "cleaning_up":
            break
        scheduler.tick()
    cleaning6 = copy.deepcopy(repo.get("jobs", job["id"], OWNER["id"]))
    lease6_id = cleaning6["lease_id"]
    delete_calls["n"] = 0
    delete_calls["fail_second"] = True
    res2 = scheduler._cleanup(cleaning6)
    assert res2["state"] == "waiting_for_capacity"
    assert res2["alloc_retry_count"] == 6
    assert repo.get("leases", lease6_id, OWNER["id"])["state"] == "deleted"

def test_keepalive_cannot_delete_a_concurrently_allocated_instance(monkeypatch):
    repo = Repository(Store("sqlite://"))
    _setup_account(repo)
    provider = MultiSpecProvider()
    scheduler = _make_scheduler(repo, provider, MockGPUExecutor())
    owner = OWNER["id"]
    candidate = _create_colab_job(repo, "new-owner", instance_id="warm-vm")
    lease = repo.create("leases", owner, {
        "state": "idle", "provider": "colab", "instance_id": "warm-vm", "account_id": "acct-1",
        "owner_job_id": "previous", "request_id": "request", "runtime_id": "runtime",
        "deadline_epoch": 3000, "idle_deadline_at": 2000, "handle": {"runtime_id": "runtime"},
    })
    repo.create("instances", owner, {
        "state": "retained_idle", "provider": "colab", "lease_id": lease["id"], "account_id": "acct-1",
        "compatibility_signature": candidate.get("compatibility_signature"),
    }, record_id="warm-vm")
    closed = []

    def delayed_ping(handle):
        allocated = scheduler._allocate_instance(candidate)
        assert allocated.get("instance_id") == "warm-vm"
        return {"deleted": True}

    monkeypatch.setattr(provider, "keep_alive", delayed_ping, raising=False)
    monkeypatch.setattr(provider, "close", lambda: closed.append(True), raising=False)
    assert scheduler.keepalive_retained_instances(interval_seconds=0)["reclaimed"] == 0
    assert closed == [True]
    assert repo.get("instances", "warm-vm")["current_job_id"] == candidate["id"]
    fresh = repo.get("leases", lease["id"])
    assert fresh["state"] == "active" and fresh["owner_job_id"] == candidate["id"]
    assert not fresh.get("remote_deleted")


def test_keepalive_crash_after_lease_confirmation_is_reconciled_with_version(monkeypatch):
    from app.gpu.scheduler import SchedulerError

    repo = Repository(Store("sqlite://"))
    owner = OWNER["id"]
    provider = MultiSpecProvider()
    scheduler = _make_scheduler(repo, provider, MockGPUExecutor())
    lease = repo.create("leases", owner, {
        "state": "idle", "provider": "colab", "instance_id": "vm", "account_id": "acct-1",
        "owner_job_id": "previous", "handle": {"runtime_id": "runtime"},
    })
    repo.create("instances", owner, {
        "state": "retained_idle", "provider": "colab", "lease_id": lease["id"], "account_id": "acct-1",
    }, record_id="vm")
    versions = []

    def interrupt(job):
        versions.append(job["_cleanup_instance_version"])
        raise SchedulerError("interrupted after durable confirmation")

    with monkeypatch.context() as patch:
        patch.setattr(provider, "keep_alive", lambda _: {"deleted": True}, raising=False)
        patch.setattr(scheduler, "_mark_instance_deleted", interrupt)
        assert scheduler.keepalive_retained_instances(interval_seconds=0)["reclaimed"] == 1
    assert versions == [0]
    assert repo.get("leases", lease["id"])["remote_delete_source"] == "keepalive_reclaimed"
    repo.update("instances", "vm", {"current_job_id": "new-owner"})
    assert scheduler.watchdog()["recovered"] == 0
    repo.update("instances", "vm", {"current_job_id": None})
    assert scheduler.watchdog()["recovered"] == 1
    assert repo.get("instances", "vm")["state"] == "deleted"


@pytest.mark.parametrize("failure", ["budget", "busy", "handoff"])
def test_unsuccessful_handoff_never_leaves_a_budget_reservation(monkeypatch, failure):
    repo = Repository(Store("sqlite://"))
    _setup_account(repo)
    scheduler = _make_scheduler(repo, MultiSpecProvider(), MockGPUExecutor())
    current = _create_colab_job(repo, "current")
    current = repo.update("jobs", current["id"], {"state": "cleaning_up", "cleanup_final_state": "completed"})
    candidate = _create_colab_job(repo, "candidate")
    lease = repo.create("leases", OWNER["id"], {
        "state": "active", "provider": "colab", "owner_job_id": current["id"], "account_id": "acct-1",
        "deadline_epoch": 2000, "selected_spec": L4_SPEC,
    })
    preps = []
    monkeypatch.setattr(scheduler, "_await_prep", lambda row: preps.append(row["id"]) or False)
    if failure == "budget":
        repo.update("jobs", candidate["id"], {"budget_units": 99999})
    if failure == "busy":
        with repo.dispatch_lock() as acquired:
            assert acquired
            assert scheduler._try_queue_handoff(current, lease) == current
    else:
        monkeypatch.setattr(repo, "handoff_lease", lambda *args, **kwargs: False)
        assert scheduler._try_queue_handoff(current, lease) is None
    assert preps == ([] if failure == "budget" else [candidate["id"]])
    fresh = repo.get("jobs", candidate["id"])
    assert not fresh.get("budget_reserved") and not fresh.get("validated_epoch")
