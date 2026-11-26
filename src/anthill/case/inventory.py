r"""Host 侧的实验设备目录：一份带来源的设备级材料。

**它是什么**

接入已部署实验时，Host 从运行时发现（Containerlab 节点标签）固定下来的设备清单。
它携带一个稳定来源引用 `source_ref`，因此“CE 是不是这台设备”这类**对象身份**问题
可以只靠它回答，而不必先生成一条网络关系：

\[
\operatorname{Sufficient}(n,\mathcal E)=
\mathrm{AnswerMatchesNeed}\land\mathrm{SourceAdmissible}\land\mathrm{ContextApplicable}.
\]

**它不是什么**

- **不是拓扑**：设备清单不说明谁与谁相连。P2-B2 已经冻结“节点清单不生成边”，
  本模块不提供任何邻接推断；
- **不是运行状态**：它没有 `state_epoch`，也不随设备重启变化；`config_epoch` 只在
  能够对齐一次部署标识时给出，表示“这份清单属于哪次部署”，不是设备侧配置版本；
- **不是对象注册表**：它只覆盖设备级身份。接口、VRRP 实例、BGP 邻居的身份仍然
  只能来自观测或配置解析，缺键的引用不能靠目录补齐。

**为什么单独成型而不是塞进 CaseContext**

目录是**输入材料**，不是需要推进的状态：它没有生命周期、不会被“回答”，
也不该因此产生新的 Case Context 版本。把它作为评估的一段只读输入，
Evaluation 仍然不写任何记录。
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Self

from pydantic import AwareDatetime, Field, model_validator

from anthill.contracts.base import StrictModel


class DeviceCapabilityApplicability(StrEnum):
    """Whether an operation is attested as supported, unsupported, or unknown on a device."""

    SUPPORTED = "SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    UNKNOWN = "UNKNOWN"


class EndpointAlias(StrictModel):
    """An inventory attestation for one observed remote endpoint."""

    observation_id: str = Field(min_length=1)
    reporter: str = Field(min_length=1)
    reported_device: str = Field(min_length=1)
    reported_interface: str = Field(min_length=1)
    device: str = Field(min_length=1)
    interface: str = Field(min_length=1)
    valid_from: AwareDatetime | None = None
    valid_until: AwareDatetime | None = None

    @model_validator(mode="after")
    def ordered_validity(self) -> Self:
        if self.valid_from and self.valid_until and self.valid_from >= self.valid_until:
            raise ValueError("endpoint alias validity must have a positive duration")
        return self


class AttestedInventory(StrictModel):
    r"""一份已核定的设备目录 $I=(\mathrm{ref},\mathrm{lab},\{d_i\})$。

    **不变量**

    1. **来源可追溯**：`source_ref` 非空，且是产生清单的那份工件标识
       （例如 `inventory:clab:<lab>`），不是自由文本描述；
    2. **设备标识规范化**：设备名非空、已大写，与 `ReadRequest.device` 的命名习惯一致；
    3. **非空**：空清单不是“没有设备”的证明，只是一次失败发现，不允许构造。

    Attributes:
        source_ref: 清单工件引用；写进 `resolution_refs` 的就是它。
        lab_name: 清单所属实验名。
        config_epoch: 该清单对应的部署标识；`None` 表示未对齐任何部署版本。
        devices: 设备标识集合（大写）。
    """

    source_ref: str = Field(min_length=1)
    lab_name: str = Field(min_length=1)
    config_epoch: str | None = Field(default=None, min_length=1)
    devices: frozenset[str] = Field(min_length=1)
    endpoint_aliases: tuple[EndpointAlias, ...] = ()
    device_capabilities: Mapping[str, Mapping[str, DeviceCapabilityApplicability]] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def canonical_device_names(self) -> Self:
        r"""设备名必须非空且已经大写；不做静默改名。"""
        if any(not device.strip() for device in self.devices):
            raise ValueError("an attested inventory needs non-blank device names")
        wrong_case = sorted(device for device in self.devices if device != device.upper())
        if wrong_case:
            raise ValueError(
                "attested inventory device names must be upper case: "
                + ", ".join(wrong_case)
            )
        for alias in self.endpoint_aliases:
            if self.config_epoch is None or {alias.reporter, alias.device} - self.devices:
                raise ValueError("endpoint aliases require a version and inventoried devices")
        return self

    def mentions(self, device: str) -> bool:
        r"""设备是否在清单内：$d\in\operatorname{dom}(I)$（大小写不敏感）。"""
        key = device.strip().upper()
        return any(key == candidate for candidate in self.devices)

    def capability_applicability(
        self, device: str, operation: str
    ) -> DeviceCapabilityApplicability:
        """Return attested capability applicability for a device/operation, or UNKNOWN."""
        key = device.strip().upper()
        ops = self.device_capabilities.get(key)
        if not ops:
            return DeviceCapabilityApplicability.UNKNOWN
        return ops.get(operation, DeviceCapabilityApplicability.UNKNOWN)


def attested_inventory(
    *,
    lab_name: str,
    devices: frozenset[str] | set[str] | tuple[str, ...],
    source_ref: str | None = None,
    config_epoch: str | None = None,
    endpoint_aliases: tuple[EndpointAlias, ...] = (),
    device_capabilities: Mapping[str, Mapping[str, DeviceCapabilityApplicability | str]]
    | None = None,
) -> AttestedInventory:
    r"""从已发现节点构造设备目录，统一大写并生成默认来源引用。

    Args:
        lab_name: 实验名（拓扑 YAML 顶层 `name`）。
        devices: 已发现的节点名，大小写不限。
        source_ref: 来源引用；省略时用 `inventory:clab:<lab>`。
        config_epoch: 该清单对应的部署标识；省略表示未对齐版本。
        device_capabilities: 可选的设备级能力适用性映射。

    Returns:
        规范化后的目录记录。

    Raises:
        ValueError: 设备名为空或清单为空时（由 `AttestedInventory` 强制）。
    """
    normalized_caps: dict[str, dict[str, DeviceCapabilityApplicability]] = {}
    if device_capabilities:
        for dev, ops in device_capabilities.items():
            normalized_caps[dev.strip().upper()] = {
                op: DeviceCapabilityApplicability(val) for op, val in ops.items()
            }
    return AttestedInventory(
        source_ref=source_ref or f"inventory:clab:{lab_name}",
        lab_name=lab_name,
        config_epoch=config_epoch,
        devices=frozenset(device.strip().upper() for device in devices),
        endpoint_aliases=endpoint_aliases,
        device_capabilities=normalized_caps,
    )


__all__ = [
    "AttestedInventory",
    "DeviceCapabilityApplicability",
    "EndpointAlias",
    "attested_inventory",
]
