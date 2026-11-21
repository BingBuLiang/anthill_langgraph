r"""Host 侧核定 Scoping Agent 的范围提议。

**本模块的位置**

Agent 只能提议，Host 才决定“哪些提议可以写进 $\rho_0$”：

```text
ScopePrior (Agent 提议)
  -> review_scope_prior(prior, goal)     # 结构、身份、来源关联校验
  -> PriorReview(accepted, notes)        # 通过的部分 + 拒绝的理由
  -> initialize_scope(..., prior=accepted)
```

核定只做**可机械判定**的部分：字段合法性、症状下标是否越界、是否重复、
是否给了理由。语义层面的“这条提议是不是在预设故障成立”不能靠字符串校验，
只能靠 Agent 的说明与人工审查——本模块不会假装自己判断了这件事。

**三类提议的核定规则**

| 提议 | 接受条件 | 拒绝条件 |
| --- | --- | --- |
| `protocol_domains` | 非空、已规范化、附有 `rationale` | 没有理由（无法说明任务相关性） |
| `candidate_domains` | 下标在 `goal.symptoms` 范围内、领域不重复 | 下标越界、重复领域 |
| `context_need_proposals` | 下标在范围内、问句不重复 | 下标越界、重复问句 |

**核定之后仍然只是提议**

通过核定不表示故障成立：

\[
\text{accepted}\ \not\Rightarrow\ \text{verified}.
\]

进入 $\Phi_0$ 的仍是“值得调查的机制领域”，进入 $N_0$ 的仍是“还缺什么上下文”。
两者都不携带 `status`、`evidence_refs` 或工具操作——那是 P2/P3 的事。
"""

from __future__ import annotations

from dataclasses import dataclass

from anthill.contracts.case import DiagnosisGoal
from anthill.contracts.scopes import (
    CandidateDomainProposal,
    ContextNeedProposal,
    ScopePrior,
)


@dataclass(frozen=True, slots=True)
class PriorReview:
    r"""一次核定的结果：可用的提议，以及拒绝理由。

    Attributes:
        accepted: 通过核定的提议；设备准入仍然由 `initialize_scope()` 决定，
            因此它依旧只是“候选”，不是范围。
        notes: 被拒绝项与理由；写入范围 `rationale` 供审计。
    """

    accepted: ScopePrior
    notes: tuple[str, ...] = ()


def review_scope_prior(prior: ScopePrior, *, goal: DiagnosisGoal) -> PriorReview:
    r"""核定 Agent 提议，返回可用于初始化的提议与拒绝理由。

    Args:
        prior: Agent 给出的范围提议。
        goal: 已核定的诊断目标 $g$；用于校验 `related_symptom_indices` 是否越界。

    Returns:
        核定结果。设备候选、故障归因候选原样保留——它们是否真的进入足迹，
        仍由 `initialize_scope()` 依据拓扑与 `CanRead` 决定。
    """
    notes: list[str] = []
    count = len(goal.symptoms)

    protocols = _protocol_domains(prior, notes)
    domains = _candidate_domains(prior.candidate_domains, count, notes)
    needs = _context_needs(prior.context_need_proposals, count, notes)

    accepted = ScopePrior(
        observation_targets=prior.observation_targets,
        fault_search_targets=prior.fault_search_targets,
        protocol_domains=protocols,
        candidate_domains=domains,
        context_need_proposals=needs,
        rationale=prior.rationale,
    )
    return PriorReview(accepted=accepted, notes=tuple(notes))


def _protocol_domains(prior: ScopePrior, notes: list[str]) -> tuple[str, ...]:
    r"""规范化协议域；没有理由的提议一律拒绝。

    协议域只说明“值得先看哪个协议”，因此不要求它出现在 Question 原文里
    （Agent 正是为规则看不出的线索而生）。但必须能说明**任务相关性**：
    连一句理由都给不出的协议清单，与猜测没有区别。
    """
    domains = tuple(
        dict.fromkeys(
            domain.strip().casefold()
            for domain in prior.protocol_domains
            if domain.strip()
        )
    )
    if not domains:
        return ()
    if not prior.rationale.strip():
        notes.append(
            "scoping agent protocol domains dropped: no rationale explains why they relate "
            "to the reported symptoms"
        )
        return ()
    return domains


def _candidate_domains(
    proposals: tuple[CandidateDomainProposal, ...], symptom_count: int, notes: list[str]
) -> tuple[CandidateDomainProposal, ...]:
    r"""检查症状下标是否越界，并按领域去重（保留首次出现）。"""
    accepted: list[CandidateDomainProposal] = []
    seen: set[object] = set()
    for proposal in proposals:
        out_of_range = [
            index for index in proposal.related_symptom_indices if index >= symptom_count
        ]
        if out_of_range:
            notes.append(
                f"candidate domain {proposal.domain.value} dropped: symptom index "
                f"out of range {sorted(out_of_range)} (goal has {symptom_count} symptom(s))"
            )
            continue
        if proposal.domain in seen:
            notes.append(
                f"candidate domain {proposal.domain.value} dropped: duplicate proposal"
            )
            continue
        seen.add(proposal.domain)
        accepted.append(proposal)
    return tuple(accepted)


def _context_needs(
    proposals: tuple[ContextNeedProposal, ...], symptom_count: int, notes: list[str]
) -> tuple[ContextNeedProposal, ...]:
    r"""检查症状下标是否越界，并按 (kind, question) 去重。

    重复的上下文需求会让 P2 生成两条指向同一问题的记录，因此在这里先合并；
    对象线索为空是合法的——对象身份本身可能就是待解决的缺口。
    """
    accepted: list[ContextNeedProposal] = []
    seen: set[tuple[object, str]] = set()
    for proposal in proposals:
        out_of_range = [
            index for index in proposal.related_symptom_indices if index >= symptom_count
        ]
        if out_of_range:
            notes.append(
                f"context need {proposal.kind.value} dropped: symptom index out of range "
                f"{sorted(out_of_range)} (goal has {symptom_count} symptom(s))"
            )
            continue
        key = (proposal.kind, proposal.question.strip().casefold())
        if key in seen:
            notes.append(
                f"context need {proposal.kind.value} dropped: duplicate question"
            )
            continue
        seen.add(key)
        accepted.append(proposal)
    return tuple(accepted)
