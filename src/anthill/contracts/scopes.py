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

**为什么足迹也可以是空的**

“内部某个业务系统无法访问外部服务，请排查原因”是合法的诊断任务，却没有任何
可以绑定的设备名。此时只有两种选择：拒绝建 Case，或把足迹放宽成“全部可读设备”。
后者更糟——它把一个**未知**的调查对象伪装成**已知**的授权集合，让后续每一条
设备级结论都建立在“反正都能读”的假设上。

因此 `observation_targets` 允许为空，但必须由 `readiness` 说明原因：空足迹的范围
是 `DISCOVERY_REQUIRED`，表示“有合法诊断目标，还缺可定位的对象”，此时
`admits()` 对任何目标都返回 `False`，空范围**不能**成为读取设备的旁路。

**为什么足迹非空也可能不就绪**

足迹回答“对象是谁”，不就绪回答“还能不能继续查”。两者不是一回事：已经定位到
Core_SW_01，但所有已装配能力都不支持该设备、预算耗尽、授权也不允许扩域时，
足迹依然非空，却没有任何合法的下一步。若契约要求“足迹非空 ⇒ `READY`”，这种
情况就无法表达，Host 只能要么假装可调查，要么伪造一个空足迹。

因此状态约束是**单向**的：`READY` 必须有对象，非空足迹不要求 `READY`。

"""

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Self

from pydantic import Field, field_validator, model_validator

from anthill.contracts.base import StrictModel


class ScopeReadiness(StrEnum):
    r"""范围是否已经可以开展设备级调查。

    **为什么状态必须显式**

    空足迹本身没有歧义，歧义在于“空的下一步是什么”。把这件事写成状态，
    Host 才能拒绝“状态是空的、却当成可执行”的调用：

    | 状态 | 含义 | 下一步 |
    | --- | --- | --- |
    | `READY` | 已经有具体调查对象，且当前存在可用的调查手段 | 可以进入 General Diagnosis |
    | `DISCOVERY_REQUIRED` | 有合法诊断目标，缺可定位对象或调查上下文 | 先做对象发现或上下文调查 |
    | `BLOCKED` | 当前授权 / 能力 / 预算下没有合法的下一步 | 报告阻塞，必要时请求补充信息 |

    **状态不由足迹单独决定**

    只有 `READY` 受足迹约束（不能为空）；足迹非空**不**意味着 `READY`：已定位到
    设备却缺少可用能力、预算或合法发现路径时，状态应为 `BLOCKED`。因此本枚举
    表达的是“能不能继续查”，而不是“有没有对象”。

    `BLOCKED` 与 `DISCOVERY_REQUIRED` 的区别是**能不能推进**：前者表示当前授权与
    能力下没有合法路径，后者表示只是还没有定位到对象。空足迹首先应是
    `DISCOVERY_REQUIRED`；只有进一步确认无法合法完成发现时，才转为 `BLOCKED`。
    两者都必须说明原因（`InvestigationScope.readiness_detail`），否则就只是给
    范围换了个名字。`BLOCKED` 只描述范围受阻，**不**等于整个 Case 必须 `ABSTAIN`。
    """

    READY = "READY"
    DISCOVERY_REQUIRED = "DISCOVERY_REQUIRED"
    BLOCKED = "BLOCKED"


class InvestigationTarget(StrictModel):
    r"""一个具体的“打算查看哪里”的精确目标；`None` 表示**未指定**，不是“任意”。

    精确授权使用 `matches_exactly()` 比较设备与各维度。读取时由 Host
    按受支持的操作校验参数，比较实际读取范围及委派范围。

    """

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
        r"""与身份模型使用同一套地址族归一化规则。

        身份侧的 `IPFamily` 会把 `IPv4`、`ipv4-unicast` 等都归一成 `ipv4`/`ipv6`。
        目标侧若照抄原始字面量，同一条 VRRP 实例会出现 `"IPv4" != "ipv4"` 的
        假不匹配——精确匹配本身没错，错的是两边没走同一套规范化。
        """
        if value is None:
            return None
        normalized = value.strip().lower().replace("-", "_")
        if normalized in ("ipv4_unicast", "ipv6_unicast"):
            return normalized[:4]
        return normalized

    def matches_exactly(self, target: "InvestigationTarget") -> bool:
        """Match each selector dimension. An unspecified dimension matches only itself."""
        return all(
            getattr(self, field) == getattr(target, field)
            for field in InvestigationTarget.model_fields
        )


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
    r,
    \sigma_{\rho}),
    \]

    其中：

    - $v_{\mathrm{contract}}$ 是构建该范围所依据的任务契约版本；
    - $D_{\mathrm{obs}}$ 是当前调查足迹（`observation_targets`），可以为空；
    - $D_{\mathrm{fault}}\subseteq D_{\mathrm{obs}}$ 是允许作为故障归因的设备
      （`fault_search_targets`），已扣除 `excluded_fault_targets`；
    - $\Pi$ 是相关协议 / 功能域（`protocol_domains`），可以为空；
    - $F$ 是有关联但尚未纳入调查的对象（`frontier_targets`）；
    - $T$ 是精确目标集合（`targets`），可以为空；
    - $r$ 是范围修订号；
    - $\sigma_{\rho}$ 是范围就绪状态（`readiness`）。

    **不变量**

    1. **READY 必须有对象**：

       \[
       \sigma_{\rho}=\mathrm{READY}\Rightarrow D_{\mathrm{obs}}\neq\varnothing .
       \]

       反向**不成立**：足迹非空也可以处于 `BLOCKED`（对象已知，但当前授权、能力
       与预算下没有合法的下一步）。契约只禁止“可调查却没有对象”，不强制
       “有对象就必须可调查”，否则 Host 无法表达“走不下去”。
    2. **非就绪状态必须说明原因**：$\sigma_{\rho}\neq\mathrm{READY}$ 时
       `readiness_detail` 非空；$\sigma_{\rho}=\mathrm{READY}$ 时不携带说明。
    3. **故障目标受足迹约束**：$D_{\mathrm{fault}}\subseteq D_{\mathrm{obs}}$。
    4. **精确目标受足迹约束**：
       $\forall t\in T:\ t.\mathrm{device}\in D_{\mathrm{obs}}$。
    5. **精确目标唯一**：$T$ 中不存在完全相同的两个目标。
    6. **版本单调**：同一 Case 的新范围 $r'=r+1$，旧版本不被原地修改。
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

    判定也**不**表示“还能继续查”：`BLOCKED` 的范围可以保留非空足迹，此时
    `admits()` 仍为 `True`，但 Host 不应据此外发查询或签发精确目标——
    签发前必须检查 `ready`。

    空足迹因此天然拒绝一切目标：

    \[
    D_{\mathrm{obs}}=\varnothing\Rightarrow
    \forall t:\ \neg\operatorname{Admits}(\rho,t).
    \]

    **特别不能混同的事**

    - `observation_targets` 不是读取白名单：设备可观测不等于 `CanRead`。
    - 空 `observation_targets` 不是“全部可读设备”：它是“还不知道查哪里”。
    - `fault_search_targets` 不是“疑似故障设备”：它只表示“允许把故障归因到这里”。
    - `protocol_domains` 不是能力声明：它不声明可执行的只读能力。
    - 空 `protocol_domains` 不是缺口：协议未知是合法的认知状态，它不阻止范围 `READY`。
    - `targets` 不是诊断结论：精确目标只说明“这一处值得看”，不说明它有问题。

    Attributes:
        scope_id: 范围标识；同一 Case 的不同版本可以有不同标识。
        case_id: 所属 Case。
        revision: 范围修订号 $r$，从 0 开始。
        targets: 精确目标集合 $T$；为空表示只声明设备级足迹。
        path_refs: 范围引用的路径集合；目标引用的路径必须在此声明。
        observation_targets: 调查足迹 $D_{\mathrm{obs}}$；为空表示尚未定位到对象。
        fault_search_targets: 允许故障归因的设备 $D_{\mathrm{fault}}$。
        protocol_domains: 相关协议 / 功能域 $\Pi$；可以为空。
        frontier_targets: 有关联但尚未纳入调查的对象 $F$。
        rationale: 为什么是这个范围；用于审计初始化与扩域理由。
        readiness: 就绪状态 $\sigma_{\rho}$；默认 `READY`。空足迹必须显式声明
            `DISCOVERY_REQUIRED` 或 `BLOCKED`，非空足迹也可以是 `BLOCKED`。
        readiness_detail: 非就绪状态的下一步 / 阻塞原因；`READY` 时为空。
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
        r"""状态与说明必须一致（见类文档的不变量 1、2）。

        只做单向约束：`READY` 必须有对象且不携带说明，非 `READY` 必须说明原因。
        足迹与状态之间没有反向等价——`BLOCKED` 完全可以保留一个非空足迹。
        """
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
    r"""Agent 请求修订调查范围 $\rho_t\to\rho_{t+1}$；Host 决定是否接受。

    **显式基线版本**

    `base_revision` 必须等于 Host 当前范围的 `revision`。只比较 `scope_id` 不够：
    同一 Case 的各版本共用一个 `scope_id`，两份基于同一版本的请求若都按“当前版本”
    处理，后一份会悄悄覆盖前一份的足迹。基线不匹配时 Host 拒绝整份请求
    （`SCOPE_REVISION_MISMATCH`），由 Agent 重新读取当前范围后再提议。

    **它不是授权**

    请求中的设备须通过现行读取授权检查。

    Attributes:
        request_id: 请求身份。
        goal_id: 关联的诊断目标。
        case_id: 所属 Case；必须与当前范围一致。
        current_scope_ref: 提议所依据的范围标识。
        base_revision: 提议所依据的范围修订号；必须与当前版本相等。
        proposed_targets: 建议纳入足迹的非空设备级目标。
        rationale: 为什么需要修订；非空，用于审计。
        supporting_evidence_refs: 支持这次修订的材料引用。
    """

    request_id: str = Field(min_length=1)
    goal_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    current_scope_ref: str = Field(min_length=1)
    base_revision: int = Field(strict=True, ge=0)
