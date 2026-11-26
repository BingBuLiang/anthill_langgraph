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

纪律：

- **Host 只核稿，不判因**：C1 / C5 的核心是 Agent 的结构化判断，宿主以
  `AGENT_JUDGMENT` 标记、不填 `passed`；C2/C3/C4 的**可检查部分**（引用有效
  性、锚点存在性、反证是否被点名）由宿主填确定性布尔。
- **不伪造结论**：`decision_category` 是本次收口的实际类别（本阶段恒为
  `ABSTAIN`——主循环强制末轮弃权）；`conclude_eligible` 才是“按当前状态 L5
  是否有资格考虑 CONCLUDE”的保守推断，二者分开，绝不把未完成的假设升级成
  根因。
"""

from enum import StrEnum
from typing import Literal

from pydantic import JsonValue

from anthill.contracts.base import StrictModel


class ExplanationEdgeKind(StrEnum):
    SUPPORTS = "SUPPORTS"
    WEAKENS = "WEAKENS"
    ALTERNATIVE_TO = "ALTERNATIVE_TO"
    REVISED_FROM = "REVISED_FROM"
    GROUNDED_IN = "GROUNDED_IN"
    DEPENDS_ON = "DEPENDS_ON"


class ExplanationNode(StrictModel):
    kind: Literal["hypothesis", "finding", "evidence", "critical_unknown"]
    id: str = ""
    label: str = ""
    status: str | None = None
    payload: dict[str, JsonValue] = {}


class ExplanationEdge(StrictModel):
    kind: ExplanationEdgeKind
    source_kind: Literal["hypothesis", "finding", "evidence", "critical_unknown"]
    source: str
    target_kind: Literal["hypothesis", "finding", "evidence", "critical_unknown"]
    target: str
    authority: Literal["runtime", "agent"] = "agent"
    basis_refs: tuple[str, ...] = ()
    unresolved_conditions: tuple[str, ...] = ()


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


class HypothesisDecisionView(StrictModel):
    r"""L4 对单个候选解释的折影（$\mathcal A_t(h,g)$ 的宿主可投影部分）。"""

    ref: str
    assessment: str
    explanation_status: str | None = None
    most_specific_localization: str | None = None
    supported_findings: tuple[str, ...] = ()
    conflicting_findings: tuple[str, ...] = ()
    unresolved_preconditions: tuple[str, ...] = ()
    alternative_to: tuple[str, ...] = ()


class CriticalUnknownDecisionView(StrictModel):
    ref: str
    question: str = ""
    status: Literal["OPEN", "RESOLVED", "SUPERSEDED"] = "OPEN"
    hypothesis_refs: tuple[str, ...] = ()
    resolution_count: int = 0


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

    `decision_category` 是这次收口的**实际**类别（本阶段主循环强制末轮弃权 →
    恒为 `ABSTAIN`）；`conclude_eligible` 才是按当前状态“L5 是否有资格考虑
    CONCLUDE”的保守推断。二者分离，避免把未完成假设升级成根因。
    """

    case_id: str
    scope_revision: int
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
