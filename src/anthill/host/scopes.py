"""Static Workbench presentation and network query selectors, never grants."""

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Self

from pydantic import Field, field_validator, model_validator

from anthill.contracts.base import StrictModel


class ScopeReadiness(StrEnum):
    """范围是否已经可以开展设备级调查。"""

    READY = "READY"
    DISCOVERY_REQUIRED = "DISCOVERY_REQUIRED"
    BLOCKED = "BLOCKED"


class InvestigationTarget(StrictModel):
    """A typed network query selector, not an authorization decision."""

    device: str = Field(min_length=1)
    vrf: str | None = None
    afi_safi: str | None = None
    stage: str | None = None  # e.g. bgp_import, bgp_export
    table: str | None = None  # e.g. adj_rib_in_pre_policy
    peer: str | None = None
    prefix: str | None = None
    path_ref: str | None = None
    policy_name: str | None = Field(default=None, min_length=1)
    # INTERFACE 对象的 identities.name，映射到本字段（唯一改名点）。
    interface: str | None = Field(default=None, min_length=1)
    # VRRP_INSTANCE 的整数身份键；取值约束与身份模型一致。
    vrid: int | None = Field(default=None, ge=1, le=255)
    # VRRP_INSTANCE 的地址族（"ipv4" / "ipv6"），与已注册身份一致。
    family: str | None = None
    # ROUTE_MAP_ENTRY 的整数身份键；取值约束与身份模型一致。
    sequence: int | None = Field(default=None, gt=0)

    @field_validator("family")
    @classmethod
    def _normalize_family(cls, value: str | None) -> str | None:
        """与身份模型使用同一套地址族归一化规则。"""
        if value is None:
            return None
        normalized = value.strip().lower().replace("-", "_")
        if normalized in ("ipv4_unicast", "ipv6_unicast"):
            return normalized[:4]
        return normalized


class InvestigationScope(StrictModel):
    """Frozen display data for the current Workbench. Not a read or evidence ACL."""

    scope_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    revision: int = Field(strict=True, ge=0)
    targets: tuple[InvestigationTarget, ...] = ()
    path_refs: tuple[str, ...] = ()

    observation_targets: frozenset[str] = frozenset()
    fault_search_targets: frozenset[str] = frozenset()
    protocol_domains: frozenset[str] = frozenset()
    frontier_targets: frozenset[str] = frozenset()
    rationale: str = ""
    readiness: ScopeReadiness = ScopeReadiness.READY
    readiness_detail: str = ""
    task_contract_revision: int = Field(default=0, ge=0)

    @model_validator(mode="before")
    @classmethod
    def derive_device_footprint(cls, data: Any) -> Any:
        """从精确目标补齐设备足迹；未显式给出故障范围时默认等于足迹。"""
        if not isinstance(data, Mapping):
            return data
        values = dict(data)
        targets = values.get("targets") or ()
        if not values.get("observation_targets") and targets:
            devices: set[str] = set()
            for target in targets:
                device = (
                    target.device
                    if isinstance(target, InvestigationTarget)
                    else target.get("device")
                    if isinstance(target, Mapping)
                    else None
                )
                if isinstance(device, str) and device:
                    devices.add(device)
            values["observation_targets"] = frozenset(devices)
        if "fault_search_targets" not in values:
            values["fault_search_targets"] = values.get("observation_targets") or frozenset()
        return values

    @model_validator(mode="after")
    def validate_footprint(self) -> Self:
        if len(set(self.targets)) != len(self.targets):
            raise ValueError("duplicate investigation targets")
        if any(not ref for ref in self.path_refs) or len(set(self.path_refs)) != len(
            self.path_refs
        ):
            raise ValueError("path_refs must be unique nonempty refs")
        for target in self.targets:
            if target.path_ref is not None and target.path_ref not in self.path_refs:
                raise ValueError("target.path_ref must be declared in scope.path_refs")
            if target.device not in self.observation_targets:
                raise ValueError("target device must be inside the observation footprint")
        if any(not device.strip() for device in self.observation_targets):
            raise ValueError("observation targets must not be blank")
        if not self.fault_search_targets.issubset(self.observation_targets):
            raise ValueError("fault search targets must be inside the observation footprint")
        self._validate_readiness()
        return self

    def _validate_readiness(self) -> None:
        """READY 必须有设备且无需说明。其他状态须说明原因，可以保留非空足迹。"""
        if self.readiness is ScopeReadiness.READY:
            if not self.observation_targets:
                raise ValueError("a READY scope must observe at least one device")
            if self.readiness_detail.strip():
                raise ValueError("a READY scope carries no readiness detail")
            return
        if self.readiness_detail.strip() == "":
            raise ValueError(f"{self.readiness.value} scope needs a readiness_detail")
