r"""Case Context：上下文需求的权威记录与生命周期。

**为什么不能把它放回 $\rho_t$**

P1 把经 Host 核定的上下文需求提议（$N_0$）暂存在
`InvestigationScope.context_need_seeds` 里。那只是**初始提议快照**：没有身份，
没有状态，也不会再被修改。一旦 P2 开始回答这些问题，就会出现

\[
\text{need-3 已解决}\ \Rightarrow\ \rho_t\ \text{被改写},
\]

而这是错的：VRRP 实例身份被确认，并不代表调查足迹、协议域或就绪状态发生了变化。
正确的约束是

\[
\boxed{\operatorname{revision}(N_t)\ \text{与}\ \operatorname{revision}(\rho_t)\ \text{相互独立}}
\]

因此本模块把可变的 Need 状态放进 Case 级记录 `CaseContext`，范围对象只保留
不可变的初始提议。两者之间是**来源引用**关系，不是两份状态副本：

```text
InvestigationScope.context_need_seeds   # 不可变：N_0 的提议快照
        │  seed
        ▼
CaseContext.needs                       # 唯一权威：状态 / 版本 / 解析引用
```

**一次需求的生命周期**

\[
\mathrm{PENDING}\to\mathrm{ACTIVE}\to\{\mathrm{RESOLVED},\mathrm{BLOCKED}\},
\qquad
\mathrm{BLOCKED}\to\mathrm{ACTIVE},
\]

任何非终态都可以被 `SUPERSEDED` 替代（问题被更准确的问题取代），
`RESOLVED` 也可以被替代（换了口径重问），`SUPERSEDED` 是终态。
转移合法性由 `anthill.case.context` 强制，本模块只固定单条记录自身的一致性。

**特别不能混同的事**

- `RESOLVED` 不等于“故障确认”：它只说明这条上下文问题被回答了；
- `BLOCKED` 不等于 Case 失败：它只说明这条需求当前无法合法取得答案；
- Need 不是 Claim：它没有真值，只有“是否已有答案”；
- Need 不是 Gateway 请求：具体读什么、怎么读仍属 Context Discovery 的规划。

**与 `ContextNeedProposal` 的分工**

| 对象 | 位置 | 有身份？ | 有状态？ | 可修改？ |
| --- | --- | --- | --- | --- |
| `ContextNeedProposal` | Agent 提议 → 范围快照 | 否 | 否 | 否（构造即冻结） |
| `ContextNeed` | Case Context | 是（`need_id`） | 是 | 否（新版本替代旧版本） |

**本模块的边界**

只定义记录与聚合的一致性，不定义“怎么查”“查到什么算数”。状态转移的合法性、
身份分配与去重由 `anthill.case.context` 负责；发现路径与解析属于 P3。
"""

from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.scopes import ContextNeedKind, NeedAnswerTarget


class ContextNeedStatus(StrEnum):
    r"""一条上下文需求所处的阶段。

    | 状态 | 含义 | 是否终态 |
    | --- | --- | --- |
    | `PENDING` | 已被接受为调查需求，尚未开始处理 | 否 |
    | `ACTIVE` | 正在通过某条发现路径尝试回答 | 否 |
    | `RESOLVED` | 已经取得可信答案，带 `resolution_refs` | 否（可被替代） |
    | `BLOCKED` | 当前授权 / 能力 / 预算下无法合法回答 | 否（可回到 `ACTIVE`） |
    | `SUPERSEDED` | 被另一条需求取代，保留历史但不再活跃 | 是 |

    **为什么 `BLOCKED` 不是终态**

    阻塞是“现在不行”，不是“永远不行”。授权变更、能力注册或实验环境恢复之后，
    同一条需求可以重新进入 `ACTIVE`；把它做成终态会强迫系统新建一条重复记录，
    反而破坏“一条需求一个权威记录”。

    **为什么 `RESOLVED` 不是终态**

    答案可能建立在错误的对象身份上（例如把 `Vlanif120` 认成了另一台设备的接口）。
    重新提问时用 `SUPERSEDED` 保留旧记录与它的解析引用，历史因此可审计。
    """

    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    RESOLVED = "RESOLVED"
    BLOCKED = "BLOCKED"
    SUPERSEDED = "SUPERSEDED"


class ContextBlockReason(StrEnum):
    """Host 判定当前无法推进需求时使用的原因码。"""

    NO_SUPPORTED_CAPABILITY = "NO_SUPPORTED_CAPABILITY"
    UNAUTHORIZED_TARGET = "UNAUTHORIZED_TARGET"
    OUT_OF_SCOPE_TARGET = "OUT_OF_SCOPE_TARGET"
    MISSING_OBJECT_IDENTITY = "MISSING_OBJECT_IDENTITY"
    MISSING_PARAMETERS = "MISSING_PARAMETERS"
    UNSUPPORTED_SEMANTICS = "UNSUPPORTED_SEMANTICS"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    NO_ACTIONABLE_DISCOVERY = "NO_ACTIONABLE_DISCOVERY"
    NO_PROGRESS = "NO_PROGRESS"


class ContextNeedOrigin(StrEnum):
    r"""需求从哪来；只用于审计，不影响状态机。

    - `INITIAL_SCOPE`：由 $\rho_0$ 的提议快照播种；
    - `SCOPE_REVISION`：随一次扩域一并加入；
    - `DISCOVERY`：在回答其他需求时新发现的缺口。

    来源不决定可信度：三种来源产生的都是“待回答的问题”，不是事实。
    """

    INITIAL_SCOPE = "INITIAL_SCOPE"
    SCOPE_REVISION = "SCOPE_REVISION"
    DISCOVERY = "DISCOVERY"


class ContextNeed(StrictModel):
    r"""一条上下文需求的权威记录 $n=(\mathrm{id},\kappa,q,\sigma,\nu,\text{refs})$。

    **不变量**

    1. **身份稳定**：`need_id` 在同一个 `CaseContext` 内唯一，状态变化不改变它。
    2. **状态与证据一致**：

       \[
       \sigma=\mathrm{RESOLVED}\Rightarrow \mathrm{resolution\_refs}\neq\varnothing,
       \]

       且只有 `RESOLVED` 与 `SUPERSEDED` 可以携带解析引用：
       `SUPERSEDED` 保留“被替代之前曾经被回答过”的痕迹，
       `PENDING` / `ACTIVE` / `BLOCKED` 一律不能声称已答复。
    3. **阻塞必须说明原因**：$\sigma=\mathrm{BLOCKED}\Rightarrow$
       `blocked_reason` 非空；其他状态不携带原因。
    4. **替代必须指向后继**：$\sigma=\mathrm{SUPERSEDED}\iff$
       `superseded_by` 指向另一条记录；其他状态为空。
    5. **来源可追溯**：`source_refs` 记录它从哪份提议 / 哪次修订来；
       为空只允许出现在 `DISCOVERY`（运行时新发现，没有上游工件）。

    **刻意没有的字段**

    - 没有 `verified` / `confidence`：Need 没有真值，只有“是否已有答案”；
    - 没有 `tool_operation`：具体读什么属于 Context Discovery；
    - 没有 `scope_revision` 回指：让 Need 版本与 Scope 版本解耦，正是本模块的目的。

    Attributes:
        need_id: 需求身份；格式约定为 `need:<case_id>:<序号>`。
        case_id: 所属 Case；必须与所属 `CaseContext` 一致。
        kind: 缺口类型，沿用 `ContextNeedKind`。
        question: 需要回答的问题；开放式提问，不能写成“确认某故障成立”。
        purpose: 这个问题对当前 RCA 的价值。
        related_object_hints: 相关对象线索；对象身份本身可能就是缺口。
        related_symptom_indices: 关联的报告症状下标。
        origin: 需求来源。
        source_refs: 上游工件引用（范围提议、扩域请求等）。
        status: 生命周期状态 $\sigma$。
        revision: 该需求自身的修订号 $\nu$，每次状态变化加一。
        resolution_refs: 回答这条需求时产出的可信材料引用。
        blocked_reason: 阻塞原因；只在 `BLOCKED` 时非空。
        block_code: 自动判定的原因码；既有或人工阻塞记录可以省略。
        superseded_by: 取代它的 `need_id`；只在 `SUPERSEDED` 时非空。
        answer_target: 精确回答目标；`None` 表示按 `kind` 的默认判据回答。
            "有一条邻居线索" 与 "邻居清单完整" 是同一类缺口下的两个问题，
            判据不同，因此需要这个受控枚举把问题写清楚。
    """

    need_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    kind: ContextNeedKind
    question: str = Field(min_length=1)
    purpose: str = Field(min_length=1)
    related_object_hints: tuple[str, ...] = ()
    related_symptom_indices: tuple[int, ...] = ()
    answer_target: NeedAnswerTarget | None = None
    origin: ContextNeedOrigin = ContextNeedOrigin.DISCOVERY
    source_refs: tuple[str, ...] = ()
    status: ContextNeedStatus = ContextNeedStatus.PENDING
    revision: int = Field(default=0, ge=0)
    resolution_refs: tuple[str, ...] = ()
    answer_summary: str | None = None
    answer_refs: tuple[str, ...] = ()
    blocked_reason: str = ""
    block_code: ContextBlockReason | None = None
    superseded_by: str | None = None

    @model_validator(mode="after")
    def lifecycle_consistency(self) -> Self:
        r"""状态与它携带的字段必须互相一致（见类文档不变量 2–5）。"""
        if self.status is ContextNeedStatus.RESOLVED:
            if not self.resolution_refs:
                raise ValueError("a RESOLVED context need must carry resolution_refs")
        elif (
            self.resolution_refs
            and self.status is not ContextNeedStatus.SUPERSEDED
        ):
            raise ValueError(
                "only a RESOLVED or SUPERSEDED context need may carry resolution_refs"
            )

        if self.status is ContextNeedStatus.BLOCKED:
            if not self.blocked_reason.strip():
                raise ValueError("a BLOCKED context need needs a blocked_reason")
        elif self.blocked_reason.strip() or self.block_code is not None:
            raise ValueError("only a BLOCKED context need carries a blocked_reason")

        if self.status is ContextNeedStatus.SUPERSEDED:
            if self.superseded_by is None:
                raise ValueError("a SUPERSEDED context need needs superseded_by")
            if self.superseded_by == self.need_id:
                raise ValueError("a context need cannot supersede itself")
        elif self.superseded_by is not None:
            raise ValueError("only a SUPERSEDED context need carries superseded_by")

        if self.origin is not ContextNeedOrigin.DISCOVERY and not self.source_refs:
            raise ValueError("a seeded context need needs source_refs")
        if any(not ref.strip() for ref in self.source_refs) or len(
            set(self.source_refs)
        ) != len(self.source_refs):
            raise ValueError("source_refs must be unique nonempty refs")
        if any(not ref.strip() for ref in self.resolution_refs) or len(
            set(self.resolution_refs)
        ) != len(self.resolution_refs):
            raise ValueError("resolution_refs must be unique nonempty refs")
        if any(not hint.strip() for hint in self.related_object_hints):
            raise ValueError("related_object_hints must not be blank")
        if len(set(self.related_object_hints)) != len(self.related_object_hints):
            raise ValueError("related_object_hints must be unique")
        if any(index < 0 for index in self.related_symptom_indices):
            raise ValueError("related_symptom_indices must be non-negative")
        if len(set(self.related_symptom_indices)) != len(self.related_symptom_indices):
            raise ValueError("related_symptom_indices must be unique")
        return self

    @property
    def dedup_key(self) -> tuple[ContextNeedKind, str]:
        r"""去重键 $(\kappa,\ \operatorname{norm}(q))$。

        同一 Case 里同一个缺口类型下的同一个问题只需要一条记录。
        规范化只做大小写折叠与首尾空白，避免把“语气不同”误当成“新问题”。
        """
        return (self.kind, self.question.strip().casefold())

    @property
    def terminal(self) -> bool:
        r"""$\sigma\in\{\mathrm{RESOLVED},\mathrm{SUPERSEDED}\}$：不再需要主动推进。"""
        return self.status in (ContextNeedStatus.RESOLVED, ContextNeedStatus.SUPERSEDED)


class CaseLead(StrictModel):
    id: str
    statement: str = Field(min_length=1, max_length=600)
    objects: tuple[ObjectRef, ...] = ()
    basis_refs: tuple[str, ...] = ()
    status: Literal["OPEN", "CLOSED"] = "OPEN"


class CaseContext(StrictModel):
    r"""一个 Case 的上下文需求集合 $N_t=(\mathrm{id},\nu,\{n_i\})$，Case 级权威记录。

    **它不保存什么**

    - 不保存网络事实：物理 / 逻辑 / 配置依赖关系属于 Topology Pool；
    - 不保存诊断结论：Need 被回答不等于故障被定位；
    - 不保存 Scope 字段：范围仍是 `InvestigationScope`，两者靠 `source_refs` 关联。

    **不变量**

    1. **身份唯一**：`needs` 中 `need_id` 不重复。
    2. **同 Case**：每条记录的 `case_id` 都等于 `context.case_id`。
    3. **活跃问题唯一**：未被 `SUPERSEDED` 的记录之间，`dedup_key` 不重复——
       同一问题不会因为反复发现而长出两条并行记录。
    4. **版本单调**：聚合修订号 $\nu$ 只在提交时加一；单条记录的修订号不超过它。
    5. **与 $\rho_t$ 解耦**：本对象没有任何指向 `InvestigationScope` 的可变字段，
       因此回答一条需求**不需要**、也**不应该**产生新的 Scope 版本。

    Attributes:
        case_id: Case 身份。
        revision: 聚合修订号 $\nu$；每次成功提交加一，删除或重置记录同样算提交。
        needs: 需求记录集合；按加入顺序保存，历史记录不会被删除。
    """

    case_id: str = Field(min_length=1)
    revision: int = Field(default=0, ge=0)
    needs: tuple[ContextNeed, ...] = ()
    leads: tuple[CaseLead, ...] = ()

    @model_validator(mode="after")
    def single_authoritative_record(self) -> Self:
        r"""身份唯一、同 Case、活跃问题唯一（见类文档不变量 1–4）。"""
        if len({lead.id for lead in self.leads}) != len(self.leads):
            raise ValueError("Case Lead ids must be unique")
        ids = [need.need_id for need in self.needs]
        if len(set(ids)) != len(ids):
            raise ValueError("context need ids must be unique")
        foreign = sorted({need.case_id for need in self.needs} - {self.case_id})
        if foreign:
            raise ValueError("context needs must belong to the same case")
        keys = [
            need.dedup_key
            for need in self.needs
            if need.status is not ContextNeedStatus.SUPERSEDED
        ]
        if len(set(keys)) != len(keys):
            raise ValueError("an active context need question must be unique")
        if any(need.revision > self.revision for need in self.needs):
            raise ValueError("a context need revision cannot exceed the context revision")
        return self

    def need(self, need_id: str) -> ContextNeed | None:
        """按身份查找一条需求；不存在时返回 ``None``。"""
        for need in self.needs:
            if need.need_id == need_id:
                return need
        return None

    def by_status(self, status: ContextNeedStatus) -> tuple[ContextNeed, ...]:
        """按状态筛选需求。"""
        return tuple(need for need in self.needs if need.status is status)

    @property
    def open_needs(self) -> tuple[ContextNeed, ...]:
        r"""仍需推进的需求：$\sigma\in\{\mathrm{PENDING},\mathrm{ACTIVE},\mathrm{BLOCKED}\}$。"""
        return tuple(need for need in self.needs if not need.terminal)
