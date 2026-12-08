r"""L1 任务层契约：$K_t=(K^{\mathrm{core}},\rho_t)$ 中 $K^{\mathrm{core}}$ 的可执行实现。

本模块只定义任务本身的记录，不执行任何诊断：

- `ReportedSymptom` / `DiagnosisGoal`：用户报告的异常（$g$ 的组成部分），
  含症状语义标签 `SymptomType`（标签只描述“观察到什么”，不是根因）；
- `OutputSpec`：最终结果如何对外表达（$\omega$）；
- `ReportedContextItem`：用户报告的拓扑、设计意图与根因线索（$\eta$）；
- `TaskContract`：$K^{\mathrm{core}}=(g,\pi,\omega,\eta)$ 加上原始 Question $u$；
- `CaseRecord`：Case 的权威外壳（身份、生命周期、契约、修订号）。

动态调查范围 $\rho_t$ 不在本模块：它由 `anthill.contracts.scopes.InvestigationScope`
承载，会随 Scoping 与诊断结果持续演化。

**为什么 $g$ 不等于 Question**

`question` 保留用户原文，用于审计与复核；`goal` 只保留“要解释什么异常”。
同一段 Question 往往还包含输出格式、设备限制与背景描述，这些分别属于
$\omega$、$\pi$、$\eta$。把整段自然语言当成 $g$，会让 General Diagnosis
把输出格式要求误当成诊断目标。

**为什么 $\eta$ 不是 Evidence，也不是 Hypothesis**

$\eta$ 只是用户报告的上下文：它没有经过 L2 采集，也没有经过 L3 验证。
用户说“防火墙不计划部署 NAT”，这既不是网络事实（$\mathcal E_t$），
也不是 General Diagnosis 生成的候选假设（$\mathcal H_t$）。后续若真实观测
与之冲突，应表现为 Evidence 与报告前提之间的差异，而不是改写 $\eta$。
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.diagnosis import DiagnosisResult
from anthill.contracts.enums import CaseStatus

Identifier = Annotated[str, StringConstraints(min_length=1)]


class SymptomType(StrEnum):
    r"""症状的语义标签；只描述“观察到什么异常”，不描述“为什么”。

    **为什么是症状标签而不是根因标签**

    \[
    \text{symptom\_type}\in g
    \quad\wedge\quad
    \text{symptom\_type}\notin\mathcal H_t.
    \]

    `REACHABILITY_FAILURE` 只表示“某处不可达”，它既不证明涉及 BGP，
    也不证明是导入策略错误。把它当成协议事实或故障类别，会让 L1 越过
    General Diagnosis 直接下结论。

    因此本枚举刻意**不**包含 `BGP_IMPORT_POLICY_ERROR`、`VLAN_MISCONFIGURATION`
    这类取值：它们是候选故障原因，属于 $\mathcal H_t$。

    **开放分类**

    枚举只覆盖当前稳定、明确的症状类型；规则与 Agent 都无法可靠归类的输入
    落到 `UNCLASSIFIED`。`UNCLASSIFIED` 是合法结果，不是初始化失败，
    也不影响范围就绪。

    Attributes:
        UNCLASSIFIED: 无法可靠归入已有类型。
        REACHABILITY_FAILURE: 端到端访问或转发不可达。
        ROUTE_ABSENCE: 报告某个路由表中不存在目标路由。
        NEIGHBORSHIP_FAILURE: 报告某个协议邻接未建立或断开。
        VRRP_DUAL_MASTER: 报告同一预期冗余实例出现双主。
        INTERFACE_DOWN: 报告某接口处于异常 Down 状态。
    """

    UNCLASSIFIED = "UNCLASSIFIED"
    REACHABILITY_FAILURE = "REACHABILITY_FAILURE"
    ROUTE_ABSENCE = "ROUTE_ABSENCE"
    NEIGHBORSHIP_FAILURE = "NEIGHBORSHIP_FAILURE"
    VRRP_DUAL_MASTER = "VRRP_DUAL_MASTER"
    INTERFACE_DOWN = "INTERFACE_DOWN"


class ReportedSymptom(StrictModel):
    r"""用户报告的一个异常症状，是诊断目标 $g$ 的组成单元。

    **定位**

    症状描述“用户观察到什么不对”，不描述“原因是什么”。因此：

    \[
    \text{symptom}\in g
    \quad\wedge\quad
    \text{symptom}\notin\mathcal E_t
    \quad\wedge\quad
    \text{symptom}\notin\mathcal H_t.
    \]

    症状尚未被网络观测验证；它是否成立，需要后续 Evidence 支持。

    **不变量**

    1. **症状必须有描述**：$\mathrm{description}\in\Sigma^{+}$。
    2. **来源只能是用户报告**：$source=\mathrm{USER\_REPORTED}$。
       L1 不产生“系统自己发现”的症状；那属于 Evidence 驱动的假设。
    3. **对象线索不是身份**：`object_hints` 是从原文抽出的候选对象名
       （设备、地址、接口），可能无法绑定到真实对象。绑定由 Scoping 完成，
       失败时进入范围边界（frontier），不得静默丢弃。
    4. **分类不是结论**：`symptom_type` 只是辅助 Scoping 的标签；
       即使它是 `VRRP_DUAL_MASTER`，也只说明“用户报告了双主”，
       不代表 L2 已观测到双主状态，更不代表根因已确定。
    5. **一个症状一个主要类型**：多个独立异常用多个 `ReportedSymptom` 表达。

    Attributes:
        symptom_id: 症状标识，在同一 `DiagnosisGoal` 内唯一。
        description: 原文症状的规范化描述；保留用户语义，不做因果推断。
        object_hints: 从原文提取的对象线索；只是候选名，不保证可绑定。
        symptom_type: 症状的语义标签；默认 `UNCLASSIFIED`。
        source: 固定为 `USER_REPORTED`，表示这是报告而不是观测。
    """

    symptom_id: Identifier
    description: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    object_hints: tuple[Identifier, ...] = ()
    symptom_type: SymptomType = SymptomType.UNCLASSIFIED
    source: Literal["USER_REPORTED"] = "USER_REPORTED"

    @model_validator(mode="after")
    def unique_hints(self) -> Self:
        if len(set(self.object_hints)) != len(self.object_hints):
            raise ValueError("object_hints must be unique")
        return self


class DiagnosisGoal(StrictModel):
    r"""诊断目标 $g$：要解释哪些异常，以及系统希望解释到什么粒度。

    **两个不同的问题**

    - `symptoms` 回答“用户到底遇到了什么问题”；
    - `objective` / `target_granularity` 回答“anthill 希望把这个问题解到什么程度”。

    后者是**系统默认目标**，不是用户必须声明的字段。系统默认追求配置级定位，
    但这是偏好而不是硬约束：

    \[
    \text{target\_granularity}=\mathrm{CONFIGURATION\_LEVEL}
    \;\not\Rightarrow\;
    \text{root cause is a configuration error}.
    \]

    若证据指向硬件故障，结论应定位到该硬件故障，而不是为了让结果符合
    `CONFIGURATION_LEVEL` 而虚构一条配置问题。

    **不变量**

    1. **至少一个症状**：$|symptoms|\ge1$。没有任何可识别异常的输入不是诊断任务，
       应由 `InterpretTask` 拒绝并提示补充症状，而不是凭空构造 $g$。
    2. **症状标识唯一**：$\mathrm{symptom\_id}$ 在目标内不重复。

    Attributes:
        symptoms: 用户报告的异常症状；至少一个。
        objective: 诊断目的；当前只有根因分析。
        target_granularity: 定位粒度偏好；不是对根因类型的强制假设。
    """

    symptoms: tuple[ReportedSymptom, ...] = Field(min_length=1)
    objective: Literal["ROOT_CAUSE_ANALYSIS"] = "ROOT_CAUSE_ANALYSIS"
    target_granularity: Literal["CONFIGURATION_LEVEL"] = "CONFIGURATION_LEVEL"

    @model_validator(mode="after")
    def unique_symptom_ids(self) -> Self:
        ids = [symptom.symptom_id for symptom in self.symptoms]
        if len(set(ids)) != len(ids):
            raise ValueError("symptom_id must be unique inside a goal")
        return self

    @classmethod
    def single_symptom(
        cls,
        description: str,
        *,
        object_hints: Sequence[str] = (),
        symptom_id: str = "symptom-1",
        symptom_type: SymptomType = SymptomType.UNCLASSIFIED,
    ) -> DiagnosisGoal:
        """构造只含一个报告症状的目标（解释器与测试的便捷入口）。"""
        return cls(
            symptoms=(
                ReportedSymptom(
                    symptom_id=symptom_id,
                    description=description,
                    object_hints=tuple(object_hints),
                    symptom_type=symptom_type,
                ),
            )
        )


class OutputSpec(StrictModel):
    r"""输出规格 $\omega$：最终结果如何对外表达。

    $\omega$ 是**展示契约**，不是诊断契约：

    \[
    \omega\ \text{决定答案长什么样},
    \qquad
    \omega\ \text{不决定诊断必须查到多深}.
    \]

    最终答案可能只有一行 `CE;10.10.10.10;import-policy`，但内部
    `DiagnosisResult` 仍必须包含配置锚点、策略绑定依据、受影响的网络行为、
    Evidence/REPORT 引用与未解决的因果前提。展示层按 $\omega$ 投影，
    内部结论不因输出格式而缩水。

    **不变量**

    1. **字段非空且唯一**：至少一个字段名，且不重复。
    2. **备用字段集不重复主字段集**：`alternate_field_sets` 用于“路由故障用一种
       字段、端口故障用另一种字段”这类多类别输出；它与 `fields` 必须互不相同。
    3. **不得凭空发明类别**：`allowed_fault_reasons` 为空表示用户没有给出闭集；
       此时系统不得为了凑格式而编造一个类别。若只能 `ABSTAIN`，就必须如实返回
       无法按该格式给出可信结论，而不是填一个看似合法的原因。

    Attributes:
        format: 输出形状标识，例如 `LINE_RECORDS`。
        fields: 主字段序列，例如 `("fault-node", "destination-IP", "fault-reason")`。
        delimiter: 字段分隔符；`None` 表示未指定。
        allowed_fault_reasons: 用户允许的原因闭集；空元组表示未限定。
        one_fault_per_line: 是否每个故障输出一行。
        formatting_constraints: 语言、空白、换行等格式约束标识。
        alternate_field_sets: 其他故障类别的字段序列。
    """

    format: Identifier
    fields: tuple[Identifier, ...] = Field(min_length=1)
    delimiter: Identifier | None = None
    allowed_fault_reasons: tuple[Identifier, ...] = ()
    one_fault_per_line: bool = False
    formatting_constraints: tuple[Identifier, ...] = ()
    alternate_field_sets: tuple[tuple[Identifier, ...], ...] = ()
    fault_reasons_by_locator: dict[Literal["destination-IP", "fault-port"], tuple[Identifier, ...]] = Field(
        default_factory=dict,
        description="When supplied by a scoring adapter, complete requires a listed reason and its matching locator.",
    )

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        if len(set(self.fields)) != len(self.fields):
            raise ValueError("fields must be unique")
        if len(set(self.allowed_fault_reasons)) != len(self.allowed_fault_reasons):
            raise ValueError("allowed_fault_reasons must be unique")
        if len(set(self.formatting_constraints)) != len(self.formatting_constraints):
            raise ValueError("formatting_constraints must be unique")
        seen = {self.fields}
        for field_set in self.alternate_field_sets:
            if not field_set:
                raise ValueError("alternate field sets must be nonempty")
            if len(set(field_set)) != len(field_set):
                raise ValueError("alternate field sets must not repeat a field")
            if field_set in seen:
                raise ValueError("alternate field sets must differ from the primary fields")
            seen.add(field_set)
        return self


class ReportedContextKind(StrEnum):
    """用户报告上下文的类别；类别只描述“用户说了什么”，不描述可信度。"""

    TOPOLOGY_HINT = "TOPOLOGY_HINT"
    """用户描述的连接关系，例如“CE、ISP、ORIGIN 依次连接”。"""

    OBJECT_HINT = "OBJECT_HINT"
    """用户提到的对象线索，例如接口名、地址、协议实例。"""

    INTENT_ASSUMPTION = "INTENT_ASSUMPTION"
    """用户报告的设计意图，例如“不计划部署 NAT”。"""

    ROOT_CAUSE_HINT = "ROOT_CAUSE_HINT"
    """用户提出的可能原因；只是线索，不是已验证假设。"""

    ENVIRONMENT_DESCRIPTION = "ENVIRONMENT_DESCRIPTION"
    """用户对运行环境的描述，例如主机类型、平台限制。"""


class ReportedContextItem(StrictModel):
    r"""报告上下文 $\eta$ 的一条记录。

    **与 Evidence、Hypothesis 的边界**

    \[
    \eta\neq\mathcal E_t,
    \qquad
    \eta\neq\mathcal H_t.
    \]

    - 通过 Pydantic 校验只证明结构合法，不证明用户描述与真实网络一致；
    - 用户提出的原因（`ROOT_CAUSE_HINT`）与 General Diagnosis 生成的
      Hypothesis 是两个不同来源。前者进入 $\eta$，后者进入推理状态 $\mathcal H_t$；
    - 后续若真实配置与报告前提冲突，应作为 Evidence 与 $\eta$ 的差异呈现，
      而不是修改或删除原始 $\eta$。

    Attributes:
        kind: 上下文类别。
        statement: 规范化后的陈述；保持用户语义，不做事实化改写。
        source: 固定为 `USER_REPORT`。
        source_text: 对应的原始 Question 片段，供人工审查抽取是否失真。
    """

    kind: ReportedContextKind
    statement: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    source: Literal["USER_REPORT"] = "USER_REPORT"
    source_text: Annotated[str, StringConstraints(min_length=1, max_length=2000)]


class TaskContract(StrictModel):
    r"""Case 初始化时冻结的任务核心契约 $K^{\mathrm{core}}=(g,\pi,\omega,\eta)$。

    **形式化定义**

    设 $u$ 为用户 Question，$\mathcal D$ 为设备标识全集，$O$ 为只读能力标识全集，
    $\Sigma^{+}$ 为非空字符串集合。任务初始化按固定顺序执行三个操作：

    \[
    u\xrightarrow{\operatorname{InterpretTask}}
    (\hat g,\hat\pi_u,\hat\omega,\hat\eta),
    \qquad
    \pi=\operatorname{ResolvePolicy}(\pi_{\mathrm{host}},\hat\pi_u,\mathcal C_t),
    \]

    \[
    K^{\mathrm{core}}=(g,\pi,\omega,\eta),
    \qquad
    \rho_0=\operatorname{InitializeScope}(g,\eta,\pi,\widehat T_0),
    \qquad
    K_t=(K^{\mathrm{core},v},\rho_t).
    \]

    其中 $\mathcal C_t$ 是当前已注册且可执行的只读能力。

    **InterpretTask 只产出候选**

    帽号表示这些结论来自用户自然语言，尚未被 Host 接受。特别是 $\hat\pi_u$：
    用户可以在 Question 中声明“不要在某设备上查找故障”，但不能凭 Question
    获得不属于自己的设备读取权限。真正生效的 $\pi$ 只由 `ResolvePolicy`
    在可信环境清单、Host 策略与用户限制上算出。

    因此本类只接受**已核定**的 $\pi$；构造一个 `TaskContract` 并不能证明
    调用方有权读取其中的设备，权威授权仍由 Host 在运行时持有。

    **字段映射**

    | 数学符号 | 含义 | 字段 | 是否必填 | 是否动态 |
    | --- | --- | --- | --- | --- |
    | $u$ | 用户问题原文 | `question` | 是 | 保留原文，不修改 |
    | $g$ | 诊断目标 | `goal` | 是 | 核心目标不变 |
    | $\pi$ | 调查策略 | 五个字段（见下） | 是 | 变更需重新核定 |
    | $\omega$ | 输出规格 | `output_spec` | 可选 | 通常不变 |
    | $\eta$ | 报告上下文 | `reported_context` | 可为空 | 原始报告不变 |
    | $\rho_t$ | 动态调查范围 | 不在本对象内 | 是 | 持续更新 |

    $\pi$ 由五个字段共同实现：

    - `readable_devices`（$R$）：最终允许读取的设备，Host 核定；
    - `denied_read_devices`（$D_{\mathrm{read}}$）：明确禁止读取的设备；
    - `excluded_fault_targets`（$E$）：不允许认定为故障根因的设备；
    - `allowed_operations`（$O_{\mathrm{allow}}$）：当前允许执行的只读能力；
    - `denied_operations`（$O_{\mathrm{deny}}$）：明确禁止执行的操作。

    **不变量**

    1. **问题叙述非空**：$u\in\Sigma^{+}$。
    2. **可读集合非空**：$R\neq\varnothing$。没有任何可读设备的任务不可执行，
       应由上层在初始化阶段拒绝并记录阻塞原因，而不是构造空授权契约。
    3. **读取策略无冲突**：
       $R\cap D_{\mathrm{read}}=\varnothing$，由校验器强制。
    4. **操作策略无冲突**：
       $O_{\mathrm{allow}}\cap O_{\mathrm{deny}}=\varnothing$。
    5. **诊断目标非空**：$|g.symptoms|\ge1$；没有症状的输入不是诊断任务。
    6. **读取许可**：

       \[
       \operatorname{CanRead}(d,K)\iff d\in R\ \land\ d\notin D_{\mathrm{read}}.
       \]

       实际查询仍需满足工具能力、操作授权与当前范围：
       $d\in R$、$d\notin D_{\mathrm{read}}$、$o\in O_{\mathrm{allow}}$、
       $o\notin O_{\mathrm{deny}}$，且目标位于 $\rho_t$。

    7. **故障目标资格**：

       \[
       \operatorname{FaultTargetAllowed}(t,K)\iff t\notin E.
       \]

       这是必要条件而不是充分条件；它不表示 $t$ 已故障，也不表示其他设备正常。

    8. **冻结性**：当前版本不被原地修改。用户改变限制（例如允许调查原本禁止的
       设备）时，应创建新版本 $K^{\mathrm{core},v+1}$ 并重新核定 Scope 与工具权限；
       正常调查中只扩展 $\rho_t$，不需要重新解析 `question`。

    **特别不能混同的事**

    - `excluded_fault_targets` 与 `denied_read_devices` 是两个维度：

      \[
      t\in E\not\Rightarrow t\in D_{\mathrm{read}},
      \qquad
      t\in D_{\mathrm{read}}\not\Rightarrow t\in E.
      \]

      “不要在该设备上找故障”不等于“禁止读取该设备”。被排除的设备仍可读取
      作为对照；反过来，禁止读取也不自动等于排除其故障可能。

    - `scope_seeds` 是派生索引，不是第二个事实来源。它等于
      $\operatorname{ExtractSeeds}(g,\eta)$，由任务解释阶段一次性生成，
      只用于初始化 Scoping，不得与 $g,\eta$ 相互矛盾。

    - `readable_devices` 约束设备范围，`allowed_operations` 约束只读操作。

    - `output_spec` 不是诊断深度；`reported_context` 不是 Evidence，
      也不是 Hypothesis。

    **当前实现边界**

    本类强制字段类型、非空约束与两组不相交约束。以下关系属于运行时或设计契约，
    不由 Pydantic 自动强制：

    - $\operatorname{Set}(S_0)\subseteq\rho_0$；
    - 查询级授权与工具能力的实际可用性；
    - `excluded_fault_targets` 在假设提议与结案时的拒绝；
    - 契约版本在 Case 生命周期外的替换审计。

    此外 `frozen=True` 是浅冻结：嵌套容器仍可能被原地修改。权威存储必须做
    防御性拷贝，不能把同一实例共享给不可信调用方。

    Attributes:
        question: 用户故障叙述 $u$；保留原文，属于报告线索而不是已验证事实。
        goal: 诊断目标 $g$；只描述要解释哪些异常。
        readable_devices: Host 核定后可读的设备 $R$，至少一个。
        denied_read_devices: 明确禁止读取的设备 $D_{\mathrm{read}}$，与 $R$ 不相交。
        excluded_fault_targets: 不允许认定为故障根因的设备 $E$；不禁止读取。
        allowed_operations: 当前允许执行的只读能力 $O_{\mathrm{allow}}$；
            为空表示没有可执行操作，Host 不应据此启动任务。
        denied_operations: 明确禁止执行的操作 $O_{\mathrm{deny}}$。
        output_spec: 输出规格 $\omega$；`None` 表示用户未提出格式要求。
        reported_context: 报告上下文 $\eta$；可以为空。
        scope_seeds: 从 $g$ 与 $\eta$ 派生的种子对象索引，仅用于初始化 Scoping。
        revision: 契约版本号 $v$；新建为 0，修订契约时递增。
    """

    question: str = Field(min_length=1)
    goal: DiagnosisGoal

    readable_devices: frozenset[str] = Field(min_length=1)
    denied_read_devices: frozenset[str] = frozenset()
    excluded_fault_targets: frozenset[str] = frozenset()
    allowed_operations: frozenset[str] = frozenset()
    denied_operations: frozenset[str] = frozenset()
    allowed_config_sections: frozenset[str] = frozenset()
    denied_config_sections: frozenset[str] = frozenset()

    output_spec: OutputSpec | None = None
    reported_context: tuple[ReportedContextItem, ...] = ()

    scope_seeds: tuple[str, ...] = ()
    revision: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def check_authority(self) -> TaskContract:
        if self.readable_devices & self.denied_read_devices:
            raise ValueError("readable_devices overlaps denied_read_devices")
        if self.allowed_operations & self.denied_operations:
            raise ValueError("allowed_operations overlaps denied_operations")
        if self.allowed_config_sections & self.denied_config_sections:
            raise ValueError("allowed_config_sections overlaps denied_config_sections")
        if any(
            not device.strip()
            for device in (
                self.readable_devices | self.denied_read_devices | self.excluded_fault_targets
            )
        ):
            raise ValueError("device identifiers must not be blank")
        if len(set(self.scope_seeds)) != len(self.scope_seeds) or any(
            not seed.strip() for seed in self.scope_seeds
        ):
            raise ValueError("scope_seeds must be unique nonempty hints")
        return self

    def can_read(self, device: str) -> bool:
        r"""读取许可判定 $\operatorname{CanRead}(d,K)$；仍需查询级授权与范围约束。"""
        return device in self.readable_devices and device not in self.denied_read_devices

    def allows_fault_target(self, device: str) -> bool:
        r"""故障归因资格：$\operatorname{FaultTargetAllowed}(d,K)$。"""
        return device not in self.excluded_fault_targets

class CaseRecord(StrictModel):
    r"""根因分析任务（Case）的权威状态记录。

    **形式化定义**

    设：

    - $\mathcal I_{\mathrm{case}}\subseteq\Sigma^{+}$ 为 Case 标识符空间；
    - $\mathcal S_{\mathrm{case}}
      =\{\mathrm{CREATED},\mathrm{RUNNING},\mathrm{COMPLETED},
      \mathrm{ABSTAINED},\mathrm{FAILED}\}$ 为 Case 状态空间；
    - $\mathcal K$ 为 `TaskContract` 的取值空间；
    - $\mathcal C$ 为所有合法 Case 记录的集合；
    - $\mathbb N_0=\{0,1,2,\dots\}$ 为非负整数集合。

    一个 Case 记录是四元组

    \[
    C=(c,\sigma,K,n)\in
    \mathcal I_{\mathrm{case}}
    \times\mathcal S_{\mathrm{case}}
    \times\mathcal K
    \times\mathbb N_0,
    \]

    其中：

    - $c$ 是 Case 身份；
    - $\sigma$ 是 Case 级生命周期状态；
    - $K$ 是冻结的任务契约；
    - $n$ 是权威状态修订号。

    初始记录为

    \[
    C_0=(c,\mathrm{CREATED},K,0).
    \]

    一次权威状态提交是部分函数

    \[
    \operatorname{Commit}:\mathcal C\times\Delta\rightharpoonup\mathcal C,
    \qquad
    \operatorname{Commit}(C,\delta)=C',
    \]

    满足

    \[
    C'=(c,\sigma',K',n+1),
    \qquad
    (\sigma,\sigma')\in T,
    \qquad
    K'=K,
    \]

    其中 $\Delta$ 是权威状态变更事件空间，$T$ 是允许的状态转移关系。记

    \[
    C\to C'
    \iff
    \exists\delta\in\Delta:\ \operatorname{Commit}(C,\delta)=C'.
    \]

    **状态转移**

    \[
    T=
    \{(\mathrm{CREATED},\mathrm{RUNNING}),
    (\mathrm{CREATED},\mathrm{FAILED}),
    (\mathrm{RUNNING},\mathrm{COMPLETED}),
    (\mathrm{RUNNING},\mathrm{ABSTAINED}),
    (\mathrm{RUNNING},\mathrm{FAILED})\}
    \cup
    \{(\sigma,\sigma)\mid\sigma\in\mathcal S_{\mathrm{case}}\}.
    \]

    自反边表示“状态不变、但其他权威内容被提交”的修订。终态集合为

    \[
    \mathcal S_{\mathrm{final}}
    =\{\mathrm{COMPLETED},\mathrm{ABSTAINED},\mathrm{FAILED}\}.
    \]

    终态没有非自反出边：

    \[
    \sigma\in\mathcal S_{\mathrm{final}}
    \Rightarrow
    \nexists\sigma'\in\mathcal S_{\mathrm{case}}:\
    \sigma'\neq\sigma\ \land\ (\sigma,\sigma')\in T.
    \]

    该转移关系是设计约定；当前 Pydantic 模型只校验枚举取值，
    不自动执行转移合法性。其中 $\mathrm{CREATED}\to\mathrm{FAILED}$
    表示初始化或框架故障，不表示任何诊断假设被证伪。

    **不变量**

    1. **身份稳定**：同一 Case 的所有修订共享 $c$。

        \[
        C=(c,\dots)\ \land\ C'=(c',\dots)\ \land\ C\to C'
        \Rightarrow c'=c.
        \]

    2. **修订严格递增**：每次权威提交使修订号加一。

        \[
        C\to C'\Rightarrow n'=n+1.
        \]

        没有权威提交时 $n'=n$。$n$ 不是物理时间，也不是网络状态版本。

    3. **任务冻结**：

        \[
        C\to C'\Rightarrow K'=K.
        \]

        运行期不得静默扩大授权、读取范围或故障排除范围。

    4. **状态合法**：

        \[
        \sigma\in\mathcal S_{\mathrm{case}},
        \qquad
        (\sigma,\sigma')\in T.
        \]

    5. **终态稳定**：终态不允许再迁移到其他状态。

    6. **Case 状态与假设状态分离**：记 $\mathcal S_{\mathrm{hyp}}$ 为
        `HypothesisStatus` 的状态集合，$\mathcal H$ 为当前 Case 的假设集合。
        Case 状态空间与 Hypothesis 状态空间不同：

        \[
        \mathcal S_{\mathrm{case}}\cap\mathcal S_{\mathrm{hyp}}=\varnothing.
        \]

        特别地，失败状态本身不构成证伪：

        \[
        \forall h\in\mathcal H:\
        \neg\operatorname{Refutes}(\mathrm{FAILED},h),
        \]

        其中 $\operatorname{Refutes}(s,h)$ 表示“状态 $s$ 本身构成对假设 $h$ 的证伪依据”。
        因此：

        - `FAILED` 只表示任务执行遭遇不可恢复异常，不表示任何假设被证伪；
        - `COMPLETED` 只表示已提交诊断结论，不表示所有假设为 `TRUE`；
        - `ABSTAINED` 只表示没有形成足够可信的最终结论，不表示所有假设为 `FALSE`。

    **与诊断状态 $D_t$ 的关系**

    本记录是 Case 的**权威外壳**，不是完整诊断状态。设计文档中的逻辑状态

    \[
    D_t=(\mathcal H_t,\mathcal P_t,\mathcal E_t,\mathcal F_t,
    \mathcal U_t,G_t^D,\rho_t,B_t)
    \]

    由 Reasoning State、Evidence Ledger、图投影等分别维护；$C$ 不复制这些内容，
    也不成为第二个真值库。Case 状态只回答“这个任务处于什么生命周期、
    以什么契约运行、当前权威修订号是多少”。

    **当前实现边界**

    本类只强制字段类型、`case_id` 非空、`revision >= 0` 与状态枚举取值。
    以下关系属于 Host/Case Runtime 的设计契约，不由 Pydantic 模型自动强制：

    - 状态转移 $T$ 的合法性；
    - 同一 $c$ 的修订号单调性；
    - 任务契约 $K$ 在运行期不被替换；
    - 任务契约及其嵌套容器的深度不可变；
    - 终态之后不再接受新的权威提交。

    因此，直接构造一个 `CaseRecord` 并不能证明该 Case 的生命周期是合法的；
    权威提交必须经过 Case Runtime。

    Attributes:
        case_id: Case 身份 $c$，非空；在运行时内唯一标识该 Case，
            同一 Case 的不同修订共享该值。
        status: Case 生命周期状态 $\sigma$，默认 $\mathrm{CREATED}$。
        task: 冻结的任务契约 $K$。
        revision: 权威状态修订号 $n$，默认 $0$；每次权威提交严格加一。
    """

    case_id: str = Field(min_length=1)
    status: CaseStatus = CaseStatus.CREATED
    task: TaskContract
    revision: int = Field(default=0, ge=0)
    diagnosis_result: DiagnosisResult | None = None

    def advance(
        self, status: CaseStatus, *, result: DiagnosisResult | None = None
    ) -> Self:
        return self.model_copy(update={
            "status": status, "revision": self.revision + 1, "diagnosis_result": result,
        })
