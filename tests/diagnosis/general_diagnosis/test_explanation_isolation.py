r"""SDO-P0.3（审计 R-02 / R-05 / R-06）：E–C–H 投影的认识隔离。

**缺陷背景**：`build_explanation_graph()` 原来只判断 `supported in finding_ids`，
即"某条 Finding 存在"就给 `SUPPORTS` 边。而同一个函数后半段（`diagnosis.py`）
单独算 `terminal_refs`，结案准入（`decision_admission.finding_refs`）又是第三套
判据。三处不一致的直接后果是：**投影图上可以出现指向 `UNKNOWN` Finding 的确定性
支撑边**，下游（报告 / UI / 未来的结案预览）若以图为据，就把"候选支持"读成了
"Claim 为真"。

本文件按"节点可见、边可采纳"两个层面钉住修复：

| 层面 | 规则 | 用例 |
| --- | --- | --- |
| **节点** | 所有 Finding 都建节点（含 UNKNOWN / 不适用 / 失效） | `..._stays_visible...` |
| **边** | 只有"当前适用且终结"的 Finding 才产生 SUPPORTS / WEAKENS | `..._loses_support_edge` |
| **溯源** | 运行时边带 Checker 版本，Agent 边带声明 revision | `..._carry_the_checker_version` |

四个条件缺一不可（`finding_is_decisive`）：真值终结、epoch 匹配、无失效证据引用、
证据引用非空。少任何一条都不是"确定性支撑"。
"""

from __future__ import annotations

from anthill.case.orchestration.explanation_graph import (
    build_explanation_graph,
    decisive_finding_ids,
    finding_is_decisive,
)
from anthill.contracts.explanation import ExplanationEdgeKind

_CASE = "case:p0-3"
_REV = 7
_H = {
    "ref": "H1",
    "assessment": "SUPPORTED",
    "supports": ({"meaning": "Declared basis", "basis_ids": ("f:yes", "f:unknown", "f:stale", "f:unsupported", "f:bare")},),
    "conflicts": ({"meaning": "Declared basis", "basis_ids": ("f:no", "f:unknown")},),
    "alternative_to": (),
    "unresolved_preconditions": (),
    "last_revision": 4,
}
_EVIDENCE = [
    {"evidence_id": "ev:a", "observation_id": "obs:1", "subject_key": "rtr-1 / bgp-route"},
]


def _finding(
    fid: str,
    truth: str,
    *,
    evidence_refs: tuple[str, ...] = ("ev:a",),
    epoch_match: str = "MATCH",
    unavailable: tuple[str, ...] = (),
    checker_id: str | None = "core.exists.v1",
    checker_version: str = "1.0",
) -> dict:
    return {
        "finding_id": fid,
        "assertion_truth": truth,
        "evidence_refs": list(evidence_refs),
        "epoch_match": epoch_match,
        "unavailable_evidence_refs": list(unavailable),
        "checker_id": checker_id,
        "checker_version": checker_version,
    }


_FINDINGS = [
    _finding("f:yes", "TRUE"),
    _finding("f:no", "FALSE"),
    _finding("f:unknown", "UNKNOWN"),
    _finding("f:stale", "TRUE", epoch_match="MISMATCH"),
    _finding("f:unsupported", "TRUE", unavailable=("ev:a",)),
    _finding("f:bare", "TRUE", evidence_refs=()),
]


def _graph():
    return build_explanation_graph(
        case_id=_CASE,
        revision=_REV,
        evidence_version="ev:1",
        hypotheses=(_H,),
        critical_unknowns=(),
        findings=_FINDINGS,
        evidence=_EVIDENCE,
    )


def _support_targets(graph) -> set[str]:
    return {
        edge.source
        for edge in graph.edges
        if edge.kind is ExplanationEdgeKind.SUPPORTS
    }


def _weaken_sources(graph) -> set[str]:
    return {
        edge.source
        for edge in graph.edges
        if edge.kind is ExplanationEdgeKind.WEAKENS
    }


# --------------------------------------------------------------------------- #
# 1. 节点可见性：非终结/不适用 Finding 不许从图里消失
# --------------------------------------------------------------------------- #
def test_non_decisive_findings_stay_visible_as_nodes() -> None:
    """删节点是最坏的认识泄漏：必须保留，只取消其支撑效力。"""
    graph = _graph()
    finding_nodes = {node.id: node for node in graph.nodes if node.kind == "finding"}

    assert set(finding_nodes) == {item["finding_id"] for item in _FINDINGS}
    assert finding_nodes["f:unknown"].status == "UNKNOWN"
    assert finding_nodes["f:unknown"].payload["terminal"] is False
    assert finding_nodes["f:yes"].payload["terminal"] is True


def test_epoch_mismatch_is_marked_on_the_node() -> None:
    """不适用原因要留在节点上，便于报告解释"为什么它不算数"。"""
    graph = _graph()
    node = next(node for node in graph.nodes if node.id == "f:stale")
    assert node.payload["terminal"] is False
    assert node.payload["epoch_match"] == "MISMATCH"


# --------------------------------------------------------------------------- #
# 2. 边可采纳性：只有"当前适用且终结"才产生确定性支撑
# --------------------------------------------------------------------------- #
def test_unknown_finding_cannot_back_a_support_edge() -> None:
    assert "f:unknown" not in _support_targets(_graph())


def test_unknown_finding_cannot_weaken_a_hypothesis() -> None:
    """UNKNOWN 同样不能反向发力：它既不能支持也不能反驳。"""
    assert "f:unknown" not in _weaken_sources(_graph())


def test_epoch_mismatched_finding_cannot_back_a_support_edge() -> None:
    assert "f:stale" not in _support_targets(_graph())


def test_finding_with_invalidated_evidence_cannot_back_a_support_edge() -> None:
    assert "f:unsupported" not in _support_targets(_graph())


def test_finding_without_evidence_cannot_back_a_support_edge() -> None:
    """空引用不是证明——真值为 TRUE 但没有依据，不算确定性支撑。"""
    assert "f:bare" not in _support_targets(_graph())


def test_terminal_applicable_findings_keep_their_edges() -> None:
    """正向对照：合格 Finding 的 SUPPORTS / WEAKENS 边必须仍然存在。"""
    graph = _graph()
    supports = _support_targets(graph)
    # `f:yes` 是 H1 的 supported；`f:no` 是 H1 的 conflicting（走 WEAKENS，不走 SUPPORTS）。
    assert supports == {"f:yes"}
    assert _weaken_sources(graph) == {"f:no"}
    (support,) = [
        edge for edge in graph.edges
        if edge.kind is ExplanationEdgeKind.SUPPORTS and edge.source == "f:yes"
    ]
    assert support.authority == "agent"
    assert support.basis_refs == ("f:yes",)


# --------------------------------------------------------------------------- #
# 3. 溯源：producer_ref / produced_at_revision（R-05）
# --------------------------------------------------------------------------- #
def test_runtime_edges_carry_the_checker_version() -> None:
    """`GROUNDED_IN` 是运行时事实，必须能追到具体 Checker 版本。"""
    graph = _graph()
    (edge,) = [
        item for item in graph.edges
        if item.kind is ExplanationEdgeKind.GROUNDED_IN and item.source == "f:yes"
    ]
    assert edge.authority == "runtime"
    assert edge.producer_ref == "runtime:core.exists.v1@1.0"
    assert edge.produced_at_revision == _REV


def test_finding_without_checker_identity_gets_bare_runtime_producer() -> None:
    """无 Checker（SDO-P0.2 的 UNKNOWN）不得伪造版本号，只记裸 `runtime`。"""
    graph = build_explanation_graph(
        case_id=_CASE,
        revision=_REV,
        evidence_version="ev:1",
        hypotheses=(),
        critical_unknowns=(),
        findings=(
            _finding(
                "f:no-checker",
                "UNKNOWN",
                evidence_refs=("ev:a",),
                checker_id=None,
                checker_version="no-checker-installed",
            ),
        ),
        evidence=_EVIDENCE,
    )
    (edge,) = [item for item in graph.edges if item.kind is ExplanationEdgeKind.GROUNDED_IN]
    assert edge.producer_ref == "runtime"


def test_agent_edges_carry_the_declaring_revision() -> None:
    graph = _graph()
    (edge,) = [
        item for item in graph.edges
        if item.kind is ExplanationEdgeKind.SUPPORTS and item.source == "f:yes"
    ]
    # `last_revision` 来自宿主侧 EpistemicState 快照，不是 Agent 自述。
    assert edge.producer_ref == "agent:H1@4"
    assert edge.produced_at_revision == _REV


def test_agent_cannot_declare_a_runtime_producer() -> None:
    """Agent 侧字段无法把自己标成 runtime 生产者（R-05 / I19）。"""
    hostile = dict(_H)
    hostile["producer_ref"] = "runtime:core.exists.v1@9.9"
    hostile["authority"] = "runtime"
    graph = build_explanation_graph(
        case_id=_CASE,
        revision=_REV,
        evidence_version="ev:1",
        hypotheses=(hostile,),
        critical_unknowns=(),
        findings=(_finding("f:yes", "TRUE"),),
        evidence=_EVIDENCE,
    )
    (edge,) = [item for item in graph.edges if item.kind is ExplanationEdgeKind.SUPPORTS]
    assert edge.authority == "agent"
    assert edge.producer_ref == "agent:H1@4"


def test_dependency_edges_carry_the_unknown_declaration_revision() -> None:
    graph = build_explanation_graph(
        case_id=_CASE,
        revision=_REV,
        evidence_version="ev:1",
        hypotheses=(_H,),
        critical_unknowns=(
            {
                "ref": "CU1",
                "question": "does the policy filter the prefix?",
                "status": "BLOCKED",
                "blocked_reason": "CHECKER_UNAVAILABLE",
                "hypothesis_refs": ("H1",),
                "last_revision": 5,
            },
        ),
        findings=(_finding("f:yes", "TRUE"),),
        evidence=_EVIDENCE,
    )
    (edge,) = [item for item in graph.edges if item.kind is ExplanationEdgeKind.DEPENDS_ON]
    assert edge.producer_ref == "agent:H1@5"
    node = next(item for item in graph.nodes if item.id == "CU1")
    assert node.status == "OPEN"
    assert node.payload["blocked_reason"] == "CHECKER_UNAVAILABLE"


# --------------------------------------------------------------------------- #
# 4. 判据本身：四个条件缺一不可
# --------------------------------------------------------------------------- #
def test_deciding_predicate_requires_all_four_conditions() -> None:
    base = {
        "assertion_truth": "TRUE",
        "epoch_match": "MATCH",
        "unavailable_evidence_refs": (),
        "evidence_refs": ("ev:a",),
    }
    assert finding_is_decisive(**base) is True
    assert finding_is_decisive(**{**base, "assertion_truth": "UNKNOWN"}) is False
    assert finding_is_decisive(**{**base, "assertion_truth": "INCONSISTENT"}) is False
    assert finding_is_decisive(**{**base, "epoch_match": "MISMATCH"}) is False
    assert finding_is_decisive(**{**base, "epoch_match": "UNKNOWN"}) is False
    assert finding_is_decisive(**{**base, "unavailable_evidence_refs": ("ev:a",)}) is False
    assert finding_is_decisive(**{**base, "evidence_refs": ()}) is False


def test_decisive_finding_ids_matches_the_graph_edges() -> None:
    """`decisive_finding_ids()` 与投影内部判据同源：结果集必须一致。"""
    from anthill.contracts.claims import AtomicClaim
    from anthill.contracts.context_pack import EpochMatch, FindingSummary
    from anthill.contracts.enums import AssertionPolarity, PredicateName, TruthValue
    from anthill.contracts.findings import VerificationFinding

    def row(fid: str, truth: TruthValue, epoch: EpochMatch) -> FindingSummary:
        claim = AtomicClaim(
            predicate=PredicateName.EXISTS,
            subject={
                "object_type": "BGP_ROUTE",
                "identity": {
                    "device": "rtr-1",
                    "vrf": "default",
                    "afi_safi": "ipv4_unicast",
                    "table": "loc-rib",
                    "prefix": "198.51.100.0/24",
                },
            },
            args={},
            scope={"device": "rtr-1"},
            polarity=AssertionPolarity.POSITIVE,
        )
        return FindingSummary(
            claim=claim,
            finding=VerificationFinding(
                finding_id=fid,
                claim_id="claim:1",
                evaluation={
                    "config_epoch": "c1",
                    "state_epoch": "s1",
                    "checker_model_version": "route-v1",
                },
                predicate_truth=truth,
                assertion_truth=truth,
                evidence_refs=["ev:a"],
                checker_id="core.exists.v1",
                checker_version="1.0",
            ),
            epoch_match=epoch,
        )

    rows = (
        row("f:yes", TruthValue.TRUE, EpochMatch.MATCH),
        row("f:unknown", TruthValue.UNKNOWN, EpochMatch.MATCH),
        row("f:stale", TruthValue.TRUE, EpochMatch.MISMATCH),
    )
    assert decisive_finding_ids(rows) == frozenset({"f:yes"})

    graph = build_explanation_graph(
        case_id=_CASE,
        revision=_REV,
        evidence_version="ev:1",
        hypotheses=(
            {
                "ref": "H1",
                "supports": ({"meaning": "Declared basis", "basis_ids": tuple(item.finding.finding_id for item in rows)},),
                "conflicts": ({"meaning": "Declared basis", "basis_ids": ()},),
                "alternative_to": (),
                "last_revision": 1,
            },
        ),
        critical_unknowns=(),
        findings=tuple(
            {
                "finding_id": item.finding.finding_id,
                "assertion_truth": item.finding.assertion_truth.value,
                "evidence_refs": list(item.finding.evidence_refs),
                "epoch_match": item.epoch_match.value,
                "unavailable_evidence_refs": list(item.unavailable_evidence_refs),
                "checker_id": item.finding.checker_id,
                "checker_version": item.finding.checker_version,
            }
            for item in rows
        ),
        evidence=_EVIDENCE,
    )
    assert _support_targets(graph) == decisive_finding_ids(rows)
