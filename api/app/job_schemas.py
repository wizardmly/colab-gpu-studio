"""Validated job admission HTTP schemas shared by job and batch routes."""
from __future__ import annotations

import re
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .gpu import loras as lora_registry

_ACCEL_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,31}$")
_VARIANT_MAP = {"GPU": "VARIANT_GPU", "VARIANT_GPU": "VARIANT_GPU"}
_SHAPE_MAP = {
    "STANDARD": "SHAPE_STANDARD",
    "SHAPE_STANDARD": "SHAPE_STANDARD",
    "HIGHMEM": "SHAPE_HIGHMEM",
    "HIGH_RAM": "SHAPE_HIGHMEM",
    "SHAPE_HIGHMEM": "SHAPE_HIGHMEM",
}

_NEW_POLICY_FIELDS = {
    "allocation",
    "account_id",
    "instance_id",
    "lifecycle",
    "retain_idle_minutes",
    "gpu_selection",
    "requested_spec",
    "queue_mode",
    "failure_retry",
    "failure_retry_max",
}


def _legacy_lifecycle(policy: "Policy") -> str:
    """Translate explicitly supplied v0.1 lifecycle flags without guessing defaults."""
    if not policy.shutdown_after_job:
        return "retain"
    if policy.idle_grace_minutes:
        return "smart"
    return "save"


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["mock", "colab"] = "mock"
    # Kept for wire compatibility with v0.1 clients.
    shutdown_after_job: bool = True
    max_runtime_minutes: int = Field(default=60, ge=1, le=1440)
    idle_grace_minutes: int = Field(default=0, ge=0, le=30)

    allocation: Literal["auto", "existing", "reuse_instance", "new_instance"] = "auto"
    account_id: str | None = None
    instance_id: str | None = None
    lifecycle: Literal["save", "batch", "smart", "retain"] | None = None
    retain_idle_minutes: int = Field(default=15, ge=1, le=30)
    gpu_selection: Literal["workflow", "auto", "specific"] = "workflow"
    requested_spec: dict | None = None
    queue_mode: Literal["queue", "new_instance"] = "queue"
    failure_retry: Literal["none", "alloc", "all"] = "alloc"
    failure_retry_max: int = Field(default=5, ge=-1, le=1000)

    @field_validator("requested_spec")
    @classmethod
    def _normalize_requested_spec(cls, value: dict | None) -> dict | None:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("requested_spec 必须是 GPU 规格对象")
        raw = value.get("key") if isinstance(value.get("key"), dict) else value
        if not isinstance(raw, dict):
            raise ValueError("requested_spec 必须是 GPU 规格对象")
        raw_variant = str(raw.get("variant") or "VARIANT_GPU").strip().upper()
        variant = _VARIANT_MAP.get(raw_variant)
        if variant is None:
            raise ValueError("requested_spec 仅支持 GPU 规格")
        accel = str(raw.get("accelerator") or "").strip().upper()
        if not accel or accel == "NONE" or not _ACCEL_RE.match(accel):
            raise ValueError("requested_spec 必须提供有效的 GPU 型号（例如 L4、T4、A100、G4、H100）")
        raw_shape = str(raw.get("shape") or "SHAPE_STANDARD").strip().upper()
        shape = _SHAPE_MAP.get(raw_shape)
        if shape is None:
            raise ValueError("requested_spec 的内存规格无效")
        return {"variant": variant, "accelerator": accel, "shape": shape}

    @field_validator("account_id", "instance_id")
    @classmethod
    def _uuid_or_none(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        if info.field_name == "account_id" and info.data.get("provider") == "mock" and value.startswith("mock-"):
            uuid.UUID(value[5:])
            return value
        try:
            parsed = uuid.UUID(str(value))
        except (AttributeError, ValueError, TypeError) as exc:
            raise ValueError("account_id/instance_id必须是UUID或null") from exc
        return str(parsed)

    @model_validator(mode="after")
    def _validate_compatibility(self) -> "Policy":
        if self.allocation == "reuse_instance":
            self.allocation = "existing"
        if self.allocation == "new_instance":
            if self.instance_id:
                raise ValueError("新开机器不能指定实例")
            self.queue_mode = "new_instance"
            self.allocation = "auto"
        if self.allocation == "existing" and self.instance_id is None:
            raise ValueError("allocation=existing必须提供instance_id")
        # Supplying an instance is an unambiguous request to reuse it.  This is
        # intentionally normalized before admission so every caller sees the
        # same allocation invariant.
        if self.instance_id is not None and self.allocation == "auto":
            self.allocation = "existing"

        if self.gpu_selection == "specific" and self.requested_spec is None:
            raise ValueError("指定 GPU 模式必须提供 requested_spec")
        if self.requested_spec is not None and "gpu_selection" not in self.model_fields_set:
            self.gpu_selection = "specific"
        if self.gpu_selection != "specific":
            self.requested_spec = None

        if "failure_retry_max" in self.model_fields_set and self.failure_retry_max == 0:
            self.failure_retry = "none"
        if self.failure_retry == "none":
            self.failure_retry_max = 0

        if "lifecycle" in self.model_fields_set and self.lifecycle is not None:
            legacy_fields = self.model_fields_set & {"shutdown_after_job", "idle_grace_minutes"}
            if legacy_fields and self.lifecycle != _legacy_lifecycle(self):
                raise ValueError("新旧生命周期字段冲突")
        return self

    def model_dump(self, *args, **kwargs):  # noqa: ANN002, ANN003
        """Preserve wire compatibility without reintroducing default conflicts."""
        data = super().model_dump(*args, **kwargs)
        for field in _NEW_POLICY_FIELDS - self.model_fields_set:
            data.pop(field, None)
        if self.gpu_selection == "specific" and self.requested_spec is not None:
            data["gpu_selection"] = "specific"
            data["requested_spec"] = dict(self.requested_spec)
        else:
            data.pop("requested_spec", None)
        if "failure_retry" in self.model_fields_set or "failure_retry_max" in self.model_fields_set:
            data["failure_retry"] = self.failure_retry
            data["failure_retry_max"] = self.failure_retry_max
        # Pydantic materializes legacy defaults during model_dump().  When a
        # v0.2 lifecycle was the only lifecycle input, those defaults were not
        # part of the request and must not become explicit on a second parse.
        if "lifecycle" in self.model_fields_set:
            for field in {"shutdown_after_job", "idle_grace_minutes"} - self.model_fields_set:
                data.pop(field, None)
        return data


def normalize_policy(policy: Policy | dict) -> dict:
    """Return the complete internal policy while preserving the raw request separately."""
    parsed = policy if isinstance(policy, Policy) else Policy.model_validate(policy)
    data = parsed.model_dump()
    lifecycle = parsed.lifecycle if parsed.lifecycle is not None else _legacy_lifecycle(parsed)
    allocation = "existing" if parsed.instance_id is not None else parsed.allocation
    if "queue_mode" in parsed.model_fields_set:
        data["queue_mode"] = parsed.queue_mode
        if parsed.queue_mode == "new_instance" and parsed.instance_id is None:
            allocation = "auto"
    if parsed.gpu_selection == "specific" and parsed.requested_spec is not None:
        data["gpu_selection"] = "specific"
        data["requested_spec"] = dict(parsed.requested_spec)
    else:
        data.pop("requested_spec", None)
    if "failure_retry" in parsed.model_fields_set or "failure_retry_max" in parsed.model_fields_set:
        data["failure_retry"] = parsed.failure_retry
        data["failure_retry_max"] = parsed.failure_retry_max
    data.update(
        allocation=allocation,
        account_id=parsed.account_id,
        instance_id=parsed.instance_id,
        lifecycle=lifecycle,
        retain_idle_minutes=parsed.retain_idle_minutes,
    )
    return data


class JobInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str
    model_id: str
    workflow_key: str
    workflow_version: int | str
    params: dict = Field(default_factory=dict)
    asset_ids: list[str] = Field(default_factory=list, max_length=10)
    loras: list[dict] = Field(default_factory=list, max_length=lora_registry.MAX_LORAS)
    preset_id: str | None = None
    execution_policy: Policy = Field(default_factory=Policy)

    def model_dump(self, *args, **kwargs):  # noqa: ANN002, ANN003
        """Use Policy's compatibility serializer for nested HTTP payloads."""
        data = super().model_dump(*args, **kwargs)
        policy_kwargs = {
            key: value
            for key, value in kwargs.items()
            if key
            in {
                "by_alias",
                "exclude_unset",
                "exclude_defaults",
                "exclude_none",
                "round_trip",
                "warnings",
                "fallback",
                "serialize_as_any",
            }
        }
        if "execution_policy" in data:
            data["execution_policy"] = self.execution_policy.model_dump(*args, **policy_kwargs)
        return data
