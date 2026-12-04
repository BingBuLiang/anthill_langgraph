r"""L4-P3 的 E–C–H 投影 / 解释审计 / L5 决策输入准备契约。

这些视图全部由宿主从**既有权威来源**确定性投影（§5.8：$G_t^D$ 是逻辑投影，
不是第三套独立维护的真值数据库）：

- `ExplanationGraphSummary`：Evidence / Finding / Hypothesis(Claim) /
  CriticalUnknown 节点 + SUPPORTS / WEAKENS / ALTERNATIVE_TO / GROUNDED_IN /
  DEPENDS_ON 边，带 `basis_refs` 与 `unresolved_conditions`（§5.3 边的权威
  字段的最小化落地）；
- `DiagnosisDecisionInput`：给 L5 的**结构化输入骨架**（§5.9 / §6.2 / §6.5 的
  $\delta_t$ 前的准备）：每候选解释的 $\mathcal A_t(h,g)$ 关键折影、竞争对、
  未决关键未知、约束、预算，以及 C1–C5 的**宿主可核部分**检查。

宿主投影局部事实与可检查条件。C1 和 C5 所依赖的开放式判断来自 Diagnosis Agent。
"""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, JsonValue, StringConstraints

from anthill.contracts.base import StrictModel


class ExplanationEdgeKind(StrEnum):
    SUPPORTS = "SUPPORTS"
    WEAKENS = "WEAKENS"
    REFUTES = "REFUTES"
    REQUIRES = "REQUIRES"
    ASSESSED_AS = "ASSESSED_AS"
    CAUSES = "CAUSES"
    ALTERNATIVE_TO = "ALTERNATIVE_TO"
    REVISED_FROM = "REVISED_FROM"
    GROUNDED_IN = "GROUNDED_IN"
    DEPENDS_ON = "DEPENDS_ON"
    DERIVED_FROM = "DERIVED_FROM"
    INFORMED_BY = "INFORMED_BY"
    INDICATES = "INDICATES"
    COUNTERINDICATES = "COUNTERINDICATES"


ExplanationEntityKind = Literal[
    "hypothesis",
    "finding",
    "evidence",
    "evidence_span",
    "candidate_interpretation",
    "candidate_interpretation_revision",
    "knowledge_slice",
    "critical_unknown",
    "observation",
    "atomic_claim",
    "assessment_record",
    "verification_condition",
    "verification_claim",
    "verification_lead",
    "goal_assessment",
    "reported_symptom",
]


class ExplanationNode(StrictModel):
    kind: ExplanationEntityKind
    id: str = ""
    label: str = ""
    status: str | None = None
    payload: dict[str, JsonValue] = {}


class ExplanationEdge(StrictModel):
    r"""E–C–H 投影的一条边。

    `authority` 只区分"这条关系是**运行时**确定的还是 **Agent** 声明的"两档。
    它回答不了审计 R-05 追问的那一层："是哪一次 Agent 判断 / 哪个 Checker 版本
    生成了这条边"。因此补两个**可选**溯源字段（SDO-P0.3）：

    - `producer_ref`：生产者引用。运行时边为 `runtime:<checker_id>@<version>`
      （无 Checker 身份时为 `runtime`），Agent 边为 `agent:<hypothesis_ref>@<rev>`；
    - `produced_at_revision`：产生这条边时的投影 revision。

    **两条硬约束**：

    1. 两个字段都由**宿主在投影时赋值**，绝不来自 Agent 提交的字段——Agent 不能
       通过声明 `producer_ref` 把自己标成 runtime（见 R-05 / I19）。
    2. 它们**不参与任何裁决语义**：`authority` 仍是唯一的权威分档，`producer_ref`
       只用于审计与回放，不能作为可采纳性判据（否则又是一条"抄近路的真值来源"）。
    """

    kind: ExplanationEdgeKind
    source_kind: ExplanationEntityKind
    source: str
    target_kind: ExplanationEntityKind
    target: str
    authority: Literal["runtime", "agent"] = "agent"
    basis_refs: tuple[str, ...] = ()
    rationale: str | None = None
    unresolved_conditions: tuple[str, ...] = ()
    producer_ref: str | None = None
    produced_at_revision: int | None = None
    applicability: Literal["CURRENT", "HISTORICAL", "UNCHECKED"] = "UNCHECKED"


class ExplanationGraphSummary(StrictModel):
    r"""Case 级 E–C–H 投影（$G_t^D$ §5.8）的最小化落地。

    节点来自 ledger（Evidence）、提交的 Finding、受理后的持久假设/未知
    （`EpistemicState`），边来自它们的引用关系。`source_observation_count`
    沿用 `ledger.source_observation_ids()` 反同源（INV-10）：同一物理采样派生
    的多条 Evidence **不**互相独立，图里不把它当成多重印证。
    """

    case_id: str
    revision: int
    evidence_version: str = ""
    nodes: tuple[ExplanationNode, ...] = ()
    edges: tuple[ExplanationEdge, ...] = ()
    source_observation_count: int = 0
    note: str = ""


_BasisText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class HypothesisBasis(StrictModel):
    meaning: _BasisText = Field(max_length=600)
    basis_ids: tuple[_BasisText, ...] = Field(
        default=(), max_length=8,
        description=(
            "Cite current delivered Evidence, Findings, retained spans with delivered content, or grounded Claim IDs from the reasoning graph. "
            "Each source keeps its original scope and authority. An observation ID resolves only "
            "when it has a unique current delivered Evidence record. Omit IDs for an untested lead."
        ),
    )


    @property
    def identity(self) -> tuple[str, frozenset[str]]:
        return self.meaning.strip(), frozenset(self.basis_ids)


class HypothesisDecisionView(StrictModel):
    r"""L4 对单个候选解释的折影（$\mathcal A_t(h,g)$ 的宿主可投影部分）。"""

    ref: str
    assessment: str
    explanation_status: str | None = None
    most_specific_localization: str | None = None
    evidence_refs: tuple[str, ...] = ()
    supports: tuple[HypothesisBasis, ...] = ()
    conflicts: tuple[HypothesisBasis, ...] = ()
    unresolved_preconditions: tuple[str, ...] = ()
    necessary_unknown_refs: tuple[str, ...] = ()
    alternative_to: tuple[str, ...] = ()


class CriticalUnknownDecisionView(StrictModel):
    ref: str
    question: str = ""
    disposition: Literal["OPEN", "ANSWERED", "DROPPED"] = "OPEN"
    hypothesis_refs: tuple[str, ...] = ()


class DecisionReadyCheck(StrictModel):
    r"""DecisionReady 的一项检查（C1–C5，§6.2）。

    `authority` 区分宿主可检查的硬事实（C2 引用有效性 / C3 锚点存在性 /
    C4 反证是否点名）与 Agent 判断（C1 因果充分性 / C5 竞争解释比较）。
    `passed` 为 `None` 表示“宿主不替 Agent 下判断”。
    """

    code: str
    name: str
    authority: Literal["HOST_CHECKABLE", "AGENT_JUDGMENT", "MIXED"] = "AGENT_JUDGMENT"
    passed: bool | None = None
    detail: str = ""


class DiagnosisDecisionInput(StrictModel):
    r"""给 L5 的诊断决策输入骨架（§5.9/§6.5 的 $\delta_t$ 之前）。

    `conclude_eligible` 表示宿主预检快照。正式提交仍需审查结构化 Agent 判断和版本。
    """

    case_id: str
    scope_revision: int
    case_revision: int | None = None
    decision_category: Literal["CONTINUE", "CONCLUDE", "ABSTAIN"] = "ABSTAIN"
    conclude_eligible: bool = False
    hypotheses: tuple[HypothesisDecisionView, ...] = ()
    alternatives: tuple[tuple[str, str], ...] = ()
    unresolved_critical_unknowns: tuple[CriticalUnknownDecisionView, ...] = ()
    checks: tuple[DecisionReadyCheck, ...] = ()
    budget_used: dict[str, int] = {}
    budget_limits: dict[str, int] = {}
    constraints: tuple[str, ...] = ()
    evidence_version: str = ""
    note: str = ""
