r"""`parser_versions` 三种取值的边界行为（只刻画现状，不改验证语义）。

parser 白名单在同一个仓里有两种**不同**的约定，本模块把它们分别钉住：

1. `route_support(parser_versions: Set[str] | None)`：
   `None` = **不施加该维度约束**；空集 = **不许可任何 parser**（排除全部记录）。
2. `check_exists(parser_versions: Set[str])`：非可选，空集同样表示排除全部。
3. `anthill.verification.requirements` 在内部以 `parsers or None` 传参：
   当没有任何已注册路由能力时，它自己算出的空集会被降级成 `None`，
   也就是**不施加约束**——与 (1)(2) 的空集语义相反。

第 3 条是当前实现的已知不一致（见 `route_support` 的 Notes）。本模块只记录
这三种取值今天各自产生什么结果，为后续统一语义提供可执行的对照基线；
它不断言哪一种约定"正确"，也不改变任何判定代码。
"""

from datetime import UTC, datetime
from ipaddress import IPv4Network

import pytest

from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.enums import (
    AssertionPolarity,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
    PredicateName,
    TruthValue,
)
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.network.capabilities import BgpRouteCapability, CapabilityRegistry
from anthill.verification.args import ExistsArgs
from anthill.verification.checkers.core import EvidenceBundle, check_exists
from anthill.verification.objects import BgpRouteIdentity
from anthill.verification.requirements import EvidenceRequirementResolver
from anthill.verification.route_support import route_support

TIME = datetime(2026, 2, 1, tzinfo=UTC)
CASE_ID = "case"
SUBJECT = BgpRouteIdentity(
    device="CE",
    vrf="default",
    afi_safi="ipv4",
    table="loc_rib",
    prefix=IPv4Network("192.0.2.0/24"),
)
EVALUATION = EvaluationContext(config_epoch="C1", state_epoch="S1", checker_model_version="bgp-1")


def _record(*, present: bool) -> EvidenceRecord:
    label = "witness" if present else "absence"
    return EvidenceRecord(
        evidence_id=label,
        observation_id=f"obs-{label}",
        case_id=CASE_ID,
        subject_key=SUBJECT.domain,
        fact={"prefix": str(SUBJECT.prefix), "present": present},
        coverage=Coverage(
            domain=SUBJECT.domain,
            completeness=(
                CoverageCompleteness.PARTIAL if present else CoverageCompleteness.COMPLETE
            ),
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="parser-1",
        semantic_model_version="bgp-1",
    )


WITNESS = _record(present=True)
ABSENCE = _record(present=False)


def _support(record: EvidenceRecord, parsers: set[str] | frozenset[str] | None) -> bool | None:
    return route_support(
        record, SUBJECT, ExistsArgs(), EVALUATION, case_id=CASE_ID, parser_versions=parsers
    )


@pytest.mark.parametrize(
    ("parsers", "expected"),
    [
        (None, True),
        (set(), None),
        (frozenset(), None),
        ({"parser-1"}, True),
        (frozenset({"parser-1"}), True),
        ({"parser-2"}, None),
        ({"parser-1", "parser-2"}, True),
    ],
)
def test_a_witness_is_accepted_only_when_the_allowlist_permits_its_parser(
    parsers, expected
) -> None:
    r"""`None` 放行，空集拦下一切，非空集按成员判定。

    这三条语义差别极大，但类型上都是"合法入参"：调用方把空集当"未指定"传进来，
    得到的是"没有任何证据可用"，而不是"不设约束"。
    """
    assert _support(WITNESS, parsers) is expected


@pytest.mark.parametrize(
    ("parsers", "expected"),
    [
        (None, False),
        (frozenset(), None),
        ({"parser-1"}, False),
        ({"parser-2"}, None),
    ],
)
def test_the_absence_direction_obeys_the_same_allowlist(parsers, expected) -> None:
    r"""负向证明方向不因"是排除"而放宽 parser 白名单。"""
    assert _support(ABSENCE, parsers) is expected


def test_none_and_the_empty_set_are_opposite_under_the_same_record() -> None:
    r"""同一份证据：`None` 得到正向见证，空集得到"不参与判定"。

    这正是两处调用方最容易踩反的地方；把它写成一条对照断言，避免后续重构时
    被"空集与 None 等价"的直觉悄悄改掉。
    """
    assert _support(WITNESS, None) is True
    assert _support(WITNESS, frozenset()) is None


def test_check_exists_with_an_empty_allowlist_cannot_reuse_any_record() -> None:
    r"""`check_exists` 的白名单非可选：空集下所有记录进入排除集，结果是 UNKNOWN。

    `UNKNOWN` 而不是 `FALSE` 是关键：白名单拒绝只说明"这些材料不许用"，
    不构成"路由不存在"的证据。
    """
    result = check_exists(
        SUBJECT,
        ExistsArgs(),
        EvidenceBundle(CASE_ID, (WITNESS,)),
        EVALUATION,
        parser_versions=frozenset(),
    )

    assert result.predicate_truth is TruthValue.UNKNOWN
    assert result.excluded_evidence_refs == ("witness",)
    assert result.positive_evidence_refs == ()
    assert result.negative_evidence_refs == ()


def test_check_exists_with_a_matching_allowlist_uses_the_witness() -> None:
    r"""对照基线：白名单包含记录版本时，同一条证据支持 `TRUE`。"""
    result = check_exists(
        SUBJECT,
        ExistsArgs(),
        EvidenceBundle(CASE_ID, (WITNESS,)),
        EVALUATION,
        parser_versions=frozenset({"parser-1"}),
    )

    assert result.predicate_truth is TruthValue.TRUE
    assert result.positive_evidence_refs == ("witness",)


def _route_claim() -> AtomicClaim:
    return AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_ROUTE, identity=SUBJECT.model_dump(mode="json")
        ),
        scope=ClaimScope(device=SUBJECT.device),
        args={"selection": "selected"},
        polarity=AssertionPolarity.POSITIVE,
    )


def test_requirement_resolution_degrades_its_own_empty_set_to_no_constraint() -> None:
    r"""需求解析侧的空集被 `parsers or None` 降级为"不施加约束"。

    没有任何路由能力被注册时，规则自己算出的 `parsers` 是空集；若按
    `route_support` 的空集语义处理，任何证据都无法复用，计划会一直要求重读。
    当前实现选择降级为 `None`，于是已有见证仍被记为已满足。

    这是**已知不一致**，不是本测试要修正的行为：它记录的是"今天哪种情况会发生"。
    """
    plan = EvidenceRequirementResolver(CapabilityRegistry([])).resolve(
        _route_claim(), EVALUATION, case_id=CASE_ID, evidence=(WITNESS,)
    )

    assert plan.satisfied_needs == {"bgp_route.witness": ["witness"]}


def test_requirement_resolution_does_not_degrade_a_non_empty_allowlist() -> None:
    r"""只要存在路由能力，白名单就非空，不兼容的证据不再被复用。

    与上一条构成对照：差异不来自证据，而来自"注册表里有没有能力"改变了
    传参是空集还是 `None`。
    """
    catalog = CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="parser-9",
                semantic_model_version="bgp-1",
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            )
        ]
    )
    plan = EvidenceRequirementResolver(catalog).resolve(
        _route_claim(), EVALUATION, case_id=CASE_ID, evidence=(WITNESS,)
    )

    assert plan.satisfied_needs == {}
    # 已注册能力提供查询候选，因此计划会建议一次读取，而不是宣称已满足。
    assert [option.need_ids for option in plan.query_options] == [
        ["bgp_route.witness", "bgp_route.absence"]
    ]
