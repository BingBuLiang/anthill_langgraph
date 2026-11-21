r"""T04：Goal 完成判据 —— 多 Claim Goal 不得“一条出结果就停”。

判据被抽成纯函数 `goal_is_answered()`，这样可以直接钉住真值表，而不必为了
测一句判据去装配整个 Host。

覆盖：

- 必需 Claim 全部终局裁决 → 已回答；
- 只回答了一部分 → **未回答**（这正是旧 `bool(items)` 的错处）；
- `UNKNOWN` / `INCONSISTENT` → 未回答；
- 空 Finding 集合 → 未回答；
- 没有任何决定性 Claim → 未回答（辅助证据不能回答问题）；
- 不在必需集合里的多余 Finding 不能顶替。

端到端的“不会提前结束”由
`tests/diagnosis/hypothesis_verification/test_agent.py` 里的两轮用例覆盖。
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from anthill.case.orchestration.verification_host import goal_is_answered
from anthill.contracts.enums import TruthValue


@dataclass(frozen=True)
class _Finding:
    """只承载判据用到的两个字段。

    `goal_is_answered()` 只读 `claim_id` 与 `assertion_truth`，因此这里不需要
    构造完整的 `VerificationFinding`（它的其它字段与本次判据无关）。
    """

    claim_id: str
    assertion_truth: TruthValue


def finding(claim_id: str, truth: TruthValue) -> _Finding:
    return _Finding(claim_id, truth)


def test_all_required_claims_answered() -> None:
    assert goal_is_answered(
        {"c1", "c2"},
        (finding("c1", TruthValue.TRUE), finding("c2", TruthValue.FALSE)),
    )


def test_one_answered_claim_is_not_enough_for_a_two_claim_goal() -> None:
    r"""旧行为：`bool(items)` 在这里就返回 True，Goal 提前结束。

    新行为：另一条决定性命题还没有裁决，Goal 仍未回答。
    """
    assert not goal_is_answered({"c1", "c2"}, (finding("c1", TruthValue.TRUE),))


def test_unknown_is_not_an_answer() -> None:
    r"""`UNKNOWN` 表示“没查清”，不是“查清后是否定”。"""
    assert not goal_is_answered(
        {"c1", "c2"},
        (finding("c1", TruthValue.TRUE), finding("c2", TruthValue.UNKNOWN)),
    )


def test_inconsistent_is_not_a_decisive_answer() -> None:
    r"""冲突是“有检查结果但结论相左”，由报告状态 `CONTRADICTORY` 表达。"""
    assert not goal_is_answered({"c1"}, (finding("c1", TruthValue.INCONSISTENT),))


def test_empty_findings_are_not_an_answer() -> None:
    assert not goal_is_answered({"c1"}, ())


def test_a_goal_without_decisive_claims_is_never_answered() -> None:
    r"""只有 `DEPENDENCY` / `AUXILIARY` 时必需集合为空：辅助材料不能回答问题。"""
    assert not goal_is_answered(set(), (finding("c1", TruthValue.TRUE),))


def test_extra_findings_do_not_substitute_for_a_missing_required_claim() -> None:
    assert not goal_is_answered(
        {"c1", "c2"},
        (
            finding("c1", TruthValue.TRUE),
            finding("c9", TruthValue.TRUE),
            finding("c10", TruthValue.FALSE),
        ),
    )


@pytest.mark.parametrize(
    ("truth", "expected"),
    [
        (TruthValue.TRUE, True),
        (TruthValue.FALSE, True),
        (TruthValue.UNKNOWN, False),
        (TruthValue.INCONSISTENT, False),
    ],
)
def test_single_claim_goal_keeps_the_legacy_behaviour(
    truth: TruthValue, expected: bool
) -> None:
    r"""一 Goal 一 Claim 的旧场景必须继续通过（回归保护）。"""
    assert goal_is_answered({"c1"}, (finding("c1", truth),)) is expected
