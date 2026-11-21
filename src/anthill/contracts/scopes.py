r"""Host 管理的调查范围 $\rho_t$；这些记录不是授权凭证。

**两级范围模型**

动态调查范围回答“现在在查哪里”，它与“这一次查询被允许读什么”不是同一件事：

- 调查足迹 $\rho_t$：`InvestigationScope.observation_targets`，粒度为“设备 / 协议域”，
  由 Host 依据 $g,\eta,\pi$ 初始化，并随诊断扩域；
- 精确查询授权：`VerificationAssignment.granted_scope.targets`，粒度为
  “设备 + 选择器”，由 Host 针对单个 Goal 一次签发。

一个范围可以只声明“在 CE 上查 BGP”（精确目标为空），也可以枚举精确目标；
无论哪种形态，真正的读取许可仍要同时满足 `TaskContract` 与 Assignment。

**为什么精确目标可以是空的**

Symptom-Driven RCA 的起点是用户症状，而不是预设的 Claim Plan。初始化时通常只有
“哪些设备、哪些协议域值得看”，还谈不上“要验证哪一条 BGP 前缀”。因此
`targets=()` 表示该范围只声明了设备级足迹，Host 在签发 Goal 时才把精确目标
写进 `granted_scope`。这**不是**把 `None` 当通配符：`InvestigationTarget` 内部
的 `None` 仍然只匹配自身，精确比较规则不变。
"""

from collections.abc import Mapping
from typing import Any, Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel


class InvestigationTarget(StrictModel):
    """A concrete intended network location; None means UNSPECIFIED, not ANY."""

    device: str = Field(min_length=1)
    vrf: str | None = None
    afi_safi: str | None = None
    stage: str | None = None  # e.g. bgp_import, bgp_export
    table: str | None = None  # e.g. adj_rib_in_pre_policy
    peer: str | None = None
    prefix: str | None = None
    path_ref: str | None = None
    policy_name: str | None = Field(default=None, min_length=1)

    def matches_exactly(self, target: "InvestigationTarget") -> bool:
        """Match each selector dimension. An unspecified dimension matches only itself."""
        return all(
            getattr(self, field) == getattr(target, field)
            for field in InvestigationTarget.model_fields
        )


class ScopePrior(StrictModel):
    r"""Scoping Agent 给出的候选范围提示，不是范围，也不是授权。

    **位置**

    自然语言 Question 的完整解析不划算：确定性规则能覆盖的部分已经写进
    $(\hat g,\hat\pi_u,\hat\omega,\hat\eta)$，剩下的“这句话到底在说哪几台设备、
    哪个协议域”交给 Scoping Agent。Agent 返回的正是本对象：

    \[
    \text{prior}\ \neq\ \rho_0,
    \qquad
    \rho_0=\operatorname{InitializeScope}(g,\eta,\pi,\text{prior}).
    \]

    因此本对象只是**输入建议**：

    - 设备名仍要与可信节点清单绑定，并与 `CanRead` 求交；未授权设备只能进入
      `frontier_targets`，不能因此获得读取权限；
    - `fault_search_targets` 仍要扣除 `excluded_fault_targets`；
    - 协议域只是“先看哪里”的提示，不证明存在对应 Checker 或 Capability。

    **不变量**

    \[
    \mathrm{fault\_search\_targets}\subseteq\mathrm{observation\_targets},
    \]

    不允许“建议把从未建议观察的设备认定为故障根因”。

    Attributes:
        observation_targets: 建议纳入调查足迹的设备名候选。
        fault_search_targets: 建议允许故障归因的设备名候选；必须在观察候选内。
        protocol_domains: 建议优先关注的协议 / 功能域。
        rationale: Agent 为什么给出这个范围；用于审计，不参与判定。
    """

    observation_targets: tuple[str, ...] = ()
    fault_search_targets: tuple[str, ...] = ()
    protocol_domains: tuple[str, ...] = ()
    rationale: str = ""

    @model_validator(mode="after")
    def fault_targets_stay_inside_observation(self) -> Self:
        if not set(self.fault_search_targets) <= set(self.observation_targets):
            raise ValueError("fault_search_targets must be inside observation_targets")
        if any(
            not value.strip()
            for value in (
                *self.observation_targets,
                *self.fault_search_targets,
                *self.protocol_domains,
            )
        ):
            raise ValueError("scope prior values must not be blank")
        return self


class InvestigationScope(StrictModel):
    r"""带版本、有边界的调查范围 $\rho_t$，由 Host 持有并签发。

    **形式化定义**

    \[
    \rho_t=(v_{\mathrm{contract}},
    D_{\mathrm{obs}},
    D_{\mathrm{fault}},
    \Pi,
    F,
    T,
    r),
    \]

    其中：

    - $v_{\mathrm{contract}}$ 是构建该范围所依据的任务契约版本；
    - $D_{\mathrm{obs}}$ 是当前调查足迹（`observation_targets`），非空；
    - $D_{\mathrm{fault}}\subseteq D_{\mathrm{obs}}$ 是允许作为故障归因的设备
      （`fault_search_targets`），已扣除 `excluded_fault_targets`；
    - $\Pi$ 是相关协议 / 功能域（`protocol_domains`）；
    - $F$ 是有关联但尚未纳入调查的对象（`frontier_targets`）；
    - $T$ 是精确目标集合（`targets`），可以为空；
    - $r$ 是范围修订号。

    **不变量**

    1. **足迹非空**：$D_{\mathrm{obs}}\neq\varnothing$；没有观察对象的范围无法调查。
    2. **故障目标受足迹约束**：$D_{\mathrm{fault}}\subseteq D_{\mathrm{obs}}$。
    3. **精确目标受足迹约束**：
       $\forall t\in T:\ t.\mathrm{device}\in D_{\mathrm{obs}}$。
    4. **精确目标唯一**：$T$ 中不存在完全相同的两个目标。
    5. **版本单调**：同一 Case 的新范围 $r'=r+1$，旧版本不被原地修改。

    **判定 $\operatorname{Admits}(\rho,t)$**

    \[
    \operatorname{Admits}(\rho,t)\iff
    t.\mathrm{device}\in D_{\mathrm{obs}}
    \ \land\
    \bigl(T=\varnothing\ \lor\ \exists t'\in T:\ t'.\mathrm{matches\_exactly}(t)\bigr).
    \]

    也就是说：范围只声明足迹时，足迹内的对象都属于观察范围；一旦范围枚举了
    精确目标，精确比较就重新生效。该判定只是“是否在观察范围内”，
    不表示授权：读取还需 `TaskContract` 与 Assignment 同时允许。

    **特别不能混同的事**

    - `observation_targets` 不是读取白名单：设备可观测不等于 `CanRead`。
    - `fault_search_targets` 不是“疑似故障设备”：它只表示“允许把故障归因到这里”。
    - `protocol_domains` 不是能力声明：它不证明存在对应 Checker 或 Capability。
    - `targets` 不是诊断结论：精确目标只说明“这一处值得看”，不说明它有问题。

    Attributes:
        scope_id: 范围标识；同一 Case 的不同版本可以有不同标识。
        case_id: 所属 Case。
        revision: 范围修订号 $r$，从 0 开始。
        targets: 精确目标集合 $T$；为空表示只声明设备级足迹。
        path_refs: 范围引用的路径集合；目标引用的路径必须在此声明。
        observation_targets: 调查足迹 $D_{\mathrm{obs}}$，非空。
        fault_search_targets: 允许故障归因的设备 $D_{\mathrm{fault}}$。
        protocol_domains: 相关协议 / 功能域 $\Pi$。
        frontier_targets: 有关联但尚未纳入调查的对象 $F$。
        rationale: 为什么是这个范围；用于审计初始化与扩域理由。
        task_contract_revision: 构建该范围所依据的契约版本 $v$。
    """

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
        if not self.observation_targets:
            raise ValueError("observation footprint must not be empty")
        if any(not device.strip() for device in self.observation_targets):
            raise ValueError("observation targets must not be blank")
        if not self.fault_search_targets.issubset(self.observation_targets):
            raise ValueError("fault search targets must be inside the observation footprint")
        return self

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
    def devices(self) -> frozenset[str]:
        """Exact-target devices (empty for a device-level footprint)."""
        return frozenset(target.device for target in self.targets)


class ScopeExpansionRequest(StrictModel):
    """Agent request for new investigation objects; Host must decide and reissue a scope."""

    request_id: str = Field(min_length=1)
    goal_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    current_scope_ref: str = Field(min_length=1)
    proposed_targets: tuple[InvestigationTarget, ...] = Field(min_length=1)
    rationale: str = Field(min_length=1)
    supporting_evidence_refs: tuple[str, ...] = ()
