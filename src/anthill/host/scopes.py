"""Host 管理的调查范围，记录本身不授予权限。"""

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.network.read_types import InvestigationTarget


class ScopeReadiness(StrEnum):
    """范围是否已经可以开展设备级调查。"""

    READY = "READY"
    DISCOVERY_REQUIRED = "DISCOVERY_REQUIRED"
    BLOCKED = "BLOCKED"


class InvestigationScope(StrictModel):
    """Host 核定的调查足迹和精确目标。可读取的设备可包含仅供对照、禁止定位故障的设备。"""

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

    def contains_exact_target(self, target: InvestigationTarget) -> bool:
        """Whether the exact target is enumerated in this scope (no wildcard semantics)."""
        return any(granted.matches_exactly(target) for granted in self.targets)

    def observes(self, device: str) -> bool:
        r"""设备是否在调查足迹内：$d\in D_{\mathrm{obs}}$。"""
        return device in self.observation_targets

    def admits(self, target: InvestigationTarget) -> bool:
        r"""判定 $\operatorname{Admits}(\rho,t)$：目标是否落在当前观察范围内。"""
        if target.device not in self.observation_targets:
            return False
        if not self.targets:
            return True
        return self.contains_exact_target(target)

    def permits_fault_target(self, device: str) -> bool:
        r"""设备是否允许作为故障归因目标：$d\in D_{\mathrm{fault}}$。"""
        return device in self.fault_search_targets

    @property
    def ready(self) -> bool:
        r"""$\sigma_{\rho}=\mathrm{READY}$：已经可以开展设备级调查。"""
        return self.readiness is ScopeReadiness.READY

    @property
    def devices(self) -> frozenset[str]:
        """Exact-target devices (empty for a device-level footprint)."""
        return frozenset(target.device for target in self.targets)


class ScopeExpansionProposal(StrictModel):
    """Investigative suggestions only; trusted task/revision binding is a Host concern."""
    proposed_targets: tuple[InvestigationTarget, ...] = Field(min_length=1)
    rationale: str = Field(min_length=1)
    supporting_evidence_refs: tuple[str, ...] = ()


class ScopeExpansionRequest(ScopeExpansionProposal):
    """Agent 提议的范围修订，须经 Host 授权。"""

    request_id: str = Field(min_length=1)
    goal_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    current_scope_ref: str = Field(min_length=1)
    base_revision: int = Field(strict=True, ge=0)
