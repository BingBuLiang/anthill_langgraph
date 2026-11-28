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
| `protocol_domains` | 非空、已规范化、附有范围理由或已接受候选域的理由 | 没有理由（无法说明任务相关性） |
| `candidate_domains` | 下标在 `goal.symptoms` 范围内、领域不重复 | 下标越界、重复领域 |
| `context_need_proposals` | 下标在范围内、问句不重复 | 下标越界、重复问句 |

**初始化与修订共用同一套规则**

`review_scope_prior()` 用于 $\rho_0$；`review_candidate_domains()` 用于一次
范围修订中的 $\Delta\Phi$。后者额外拒绝已经存在于 $\Phi_t$ 的领域：第一版只做
增补，不实现移除、降权或“换一个理由重新提议”。重复提议不构成修订，
Host 会返回原范围、不涨版本。

**核定之后仍然只是提议**

通过核定不表示故障成立：

\[
\text{accepted}\ \not\Rightarrow\ \text{verified}.
\]

进入 $\Phi_0$ 的仍是“值得调查的机制领域”，进入 $N_0$ 的仍是“还缺什么上下文”。
两者都不携带 `status`、`evidence_refs` 或工具操作——那是 P2/P3 的事。
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from anthill.contracts.case import DiagnosisGoal
from anthill.contracts.scopes import (
    CandidateDomain,
    CandidateDomainProposal,
    ContextNeedProposal,
    ScopePrior,
)


@dataclass(frozen=True, slots=True)
class CandidateDomainReview:
    r"""一次 $\Delta\Phi$ 核定的结果：可增补的提议与被拒绝的理由。

    Attributes:
        accepted: 可以并入 $\Phi_t$ 的提议，保持请求中的顺序。
        notes: 被拒绝项与理由；Host 写入新版本 `rationale` 供审计。
    """

    accepted: tuple[CandidateDomainProposal, ...] = ()
    notes: tuple[str, ...] = ()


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


def review_candidate_domains(
    proposals: tuple[CandidateDomainProposal, ...],
    *,
    goal: DiagnosisGoal,
    existing: Collection[CandidateDomainProposal] = (),
) -> CandidateDomainReview:
    r"""核定一次候选机制领域增补 $\Delta\Phi$。

    **三条拒绝规则**

    1. **症状下标越界**：提议必须能指向 `goal.symptoms` 中真实存在的症状，
       否则“为什么查这个方向”没有依据；
    2. **请求内重复**：同一份请求重复同一个领域不是“更强的建议”，
       只会产生两条无法区分的调查方向；
    3. **已在范围内**：$\Phi_t$ 里已有该领域时不再接受——第一版只做**增补**，
       不实现候选域的移除、降权或替换理由。重复提议不是修订，Host 返回原范围。

    通过核定仍只是“值得查这类机制”：

    \[
    \text{accepted}\ \not\Rightarrow\ \text{hypothesis}.
    \]

    提议不会因为被接受就获得证据、状态或故障结论，那些属于 General Diagnosis。

    Args:
        proposals: 请求里的候选域提议；允许为空。
        goal: 已核定的诊断目标，用于检查症状下标。
        existing: 当前范围已接受的候选域，用于拒绝重复增补。

    Returns:
        核定结果；`accepted` 与 `notes` 可以同时非空（部分接受）。
    """
    notes: list[str] = []
    accepted = _candidate_domains(
        proposals, len(goal.symptoms), notes, existing=existing
    )
    return CandidateDomainReview(accepted=accepted, notes=tuple(notes))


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

    domains = _candidate_domains(prior.candidate_domains, count, notes)
    rationale = prior.rationale
    if not rationale.strip():
        rationale = " ".join(
            proposal.rationale.strip() for proposal in domains if proposal.rationale.strip()
        )
    protocols = _protocol_domains(prior, notes, rationale=rationale)
    needs = _context_needs(prior.context_need_proposals, count, notes)

    accepted = ScopePrior(
        observation_targets=prior.observation_targets,
        fault_search_targets=prior.fault_search_targets,
        protocol_domains=protocols,
        candidate_domains=domains,
        context_need_proposals=needs,
        rationale=rationale,
    )
    return PriorReview(accepted=accepted, notes=tuple(notes))


def _protocol_domains(
    prior: ScopePrior, notes: list[str], *, rationale: str
) -> tuple[str, ...]:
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
    if not rationale.strip():
        notes.append(
            "scoping agent protocol domains dropped: no rationale explains why they relate "
            "to the reported symptoms"
        )
        return ()
    return domains


def _candidate_domains(
    proposals: tuple[CandidateDomainProposal, ...],
    symptom_count: int,
    notes: list[str],
    *,
    existing: Collection[CandidateDomainProposal] = (),
) -> tuple[CandidateDomainProposal, ...]:
    r"""检查症状下标是否越界、是否重复，并按领域去重（保留首次出现）。"""
    accepted: list[CandidateDomainProposal] = []
    seen: set[CandidateDomain] = {proposal.domain for proposal in existing}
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
            reason = "already in scope" if proposal in existing else "duplicate proposal"
            notes.append(f"candidate domain {proposal.domain.value} dropped: {reason}")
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
