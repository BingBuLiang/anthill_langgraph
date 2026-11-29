from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Network
from typing import ClassVar

import pytest

from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.enums import (
    AssertionPolarity,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
    PredicateName,
)
from anthill.contracts.errors import ContractViolation, InvalidClaim
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.verification.objects import BgpRouteIdentity, default_route_query_semantics
from anthill.verification.requirements import (
    EvidenceNeed,
    EvidenceQueryOption,
    EvidenceRequirementPlan,
    EvidenceRequirementResolver,
    RequirementResolution,
    RequirementRole,
    RequirementRuleRegistry,
)

TIME = datetime(2026, 2, 1, tzinfo=UTC)
CASE_ID = "case-1"
IDENTITY = BgpRouteIdentity(
    device="CE",
    vrf="default",
    afi_safi="ipv4",
    table="loc_rib",
    prefix=IPv4Network("192.0.2.0/24"),
)
EVALUATION = EvaluationContext(config_epoch="C1", state_epoch="S1", checker_model_version="bgp-1")
WITNESS = "bgp_route.witness"
ABSENCE = "bgp_route.absence"
# 实时校验键 = 身份域 + 前缀查询语义（/24 → EXACT_PREFIX）。
PROOF = IDENTITY.proof_domain(default_route_query_semantics(IDENTITY.prefix))


def route_claim(*, selection: str = "selected", negative: bool = False) -> AtomicClaim:
    return AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_ROUTE,
            identity=IDENTITY.model_dump(mode="json", exclude_none=True),
        ),
        scope=ClaimScope(device=IDENTITY.device),
        args={"selection": selection},
        polarity=AssertionPolarity.NEGATIVE if negative else AssertionPolarity.POSITIVE,
    )


def capabilities(
    negative_proof: NegativeProofStatus = NegativeProofStatus.CLOSED_WORLD,
) -> CapabilityRegistry:
    return CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="fake-1",
                semantic_model_version="bgp-1",
                negative_proof=negative_proof,
            )
        ]
    )


def evidence_record() -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id="ev-1",
        observation_id="obs-1",
        case_id=CASE_ID,
        subject_key=PROOF,
        fact={"prefix": str(IDENTITY.prefix), "present": True},
        coverage=Coverage(
            domain=PROOF,
            completeness=CoverageCompleteness.PARTIAL,
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="fake-1",
        semantic_model_version="bgp-1",
    )


@pytest.mark.parametrize(
    ("present", "completeness", "expected_need"),
    [
        (True, CoverageCompleteness.PARTIAL, WITNESS),
        (False, CoverageCompleteness.PARTIAL, None),
        (False, CoverageCompleteness.COMPLETE, ABSENCE),
    ],
)
async def test_resolution_reuses_l2_evidence_and_only_reads_when_needed(
    present, completeness, expected_need
) -> None:
    catalog = capabilities()
    resolver = EvidenceRequirementResolver(catalog)
    ledger = InMemoryEvidenceLedger()
    claim = route_claim(negative=True)
    plan = resolver.resolve(claim, EVALUATION, case_id=CASE_ID)
    (option,) = plan.query_options
    assert option.need_ids == [WITNESS, ABSENCE]
    request = ReadRequest(
        request_id="route-check",
        case_id=CASE_ID,
        operation=option.operation,
        device=option.device,
        scope=option.scope,
        args=option.args,
    )
    catalog.get(option.operation).validate_request(request)

    payload = {
        "scope": IDENTITY.model_dump(mode="json", exclude_none=True),
        "routes": [{"prefix": str(IDENTITY.prefix)}] if present else [],
        "completeness": completeness,
        "config_epoch": "C1",
        "state_epoch": "S1",
    }
    fake = FakeReadGateway({(option.device, option.operation): FakeResponse(payload=payload)})
    observation = await fake.read(request)
    records = ObservationInterpreter(catalog).interpret(request, observation)
    for record in records:
        ledger.append_once(record)

    resolved = resolver.resolve(
        claim, EVALUATION, case_id=CASE_ID, evidence=ledger.find(CASE_ID, PROOF)
    )
    assert len(fake.calls) == 1
    assert [need.need_id for need in resolved.positive_proof_needs] == [WITNESS]
    assert [need.need_id for need in resolved.negative_proof_needs] == [ABSENCE]
    if expected_need is None:
        assert resolved.satisfied_needs == {}
        assert resolved.query_options == [option]
    else:
        (record,) = records
        assert resolved.satisfied_needs == {expected_need: [record.evidence_id]}
        assert [need.need_id for need in resolved.unmet_needs] == [
            ABSENCE if expected_need == WITNESS else WITNESS
        ]
        assert resolved.missing_needs == []
        assert resolved.query_options == []


@pytest.mark.parametrize(
    "negative_proof", [NegativeProofStatus.OPEN_WORLD, NegativeProofStatus.UNKNOWN]
)
def test_nonclosed_capability_only_offers_witness_query(negative_proof) -> None:
    resolver = EvidenceRequirementResolver(capabilities(negative_proof))

    plan = resolver.resolve(route_claim(), EVALUATION, case_id=CASE_ID)

    assert [need.need_id for need in plan.missing_needs] == [WITNESS, ABSENCE]
    (option,) = plan.query_options
    assert option.operation == READ_BGP_ROUTE
    assert option.need_ids == [WITNESS]


@pytest.mark.parametrize(
    "updates",
    [
        {"case_id": "another-case"},
        {"subject_key": "another-vrf"},
        {"parser_version": "old-parser"},
        {"semantic_model_version": "old-model"},
        {"origin": EvidenceOrigin.EXPLICIT_CONFIG},
        {"fact": {"prefix": "192.0.2.0/25", "present": True}},
        {"fact": {"prefix": "192.0.2.0/24", "present": 1}},
        {"fact": {"prefix": "192.0.2.0/24", "present": False}},
    ],
)
def test_inadmissible_records_leave_needs_open(updates) -> None:
    resolver = EvidenceRequirementResolver(capabilities())
    record = evidence_record().model_copy(update=updates)

    plan = resolver.resolve(route_claim(), EVALUATION, case_id=CASE_ID, evidence=[record])

    assert not plan.satisfied_needs
    assert len(plan.query_options) == 1


def test_wrong_epoch_and_coverage_domain_cannot_satisfy_a_need() -> None:
    resolver = EvidenceRequirementResolver(capabilities())
    record = evidence_record()
    wrong_epoch = record.model_copy(
        update={"version": record.version.model_copy(update={"state_epoch": "S2"})}
    )
    wrong_domain = record.model_copy(
        update={"coverage": record.coverage.model_copy(update={"domain": "another-vrf"})}
    )

    plan = resolver.resolve(
        route_claim(), EVALUATION, case_id=CASE_ID, evidence=[wrong_epoch, wrong_domain]
    )

    assert not plan.satisfied_needs
    assert len(plan.query_options) == 1


def test_unknown_target_epoch_is_a_prerequisite() -> None:
    resolver = EvidenceRequirementResolver(capabilities())
    evaluation = EVALUATION.model_copy(update={"state_epoch": None})

    plan = resolver.resolve(
        route_claim(), evaluation, case_id=CASE_ID, evidence=[evidence_record()]
    )

    (binding,) = plan.missing_needs
    assert binding.role is RequirementRole.UNRESOLVED_BINDING
    assert plan.positive_proof_needs[0].depends_on == [binding.need_id]
    assert plan.negative_proof_needs[0].depends_on == [binding.need_id]
    assert not plan.query_options
    assert not plan.satisfied_needs


def test_fixed_target_time_uses_matching_evidence_without_offering_a_live_read() -> None:
    resolver = EvidenceRequirementResolver(capabilities())
    record = evidence_record()
    exact = EVALUATION.model_copy(update={"target_time": TIME})
    later = EVALUATION.model_copy(update={"target_time": TIME + timedelta(seconds=1)})

    exact_plan = resolver.resolve(route_claim(), exact, case_id=CASE_ID, evidence=[record])
    later_plan = resolver.resolve(route_claim(), later, case_id=CASE_ID, evidence=[record])

    assert exact_plan.satisfied_needs == {WITNESS: [record.evidence_id]}
    assert not later_plan.satisfied_needs
    assert not later_plan.query_options
    assert later_plan.unresolved_reason and "target timestamp" in later_plan.unresolved_reason


def test_existing_evidence_does_not_require_a_query_capability() -> None:
    resolver = EvidenceRequirementResolver(CapabilityRegistry([]))
    claim = route_claim()
    record = evidence_record()

    missing = resolver.resolve(claim, EVALUATION, case_id=CASE_ID)
    resolved = resolver.resolve(
        claim, EVALUATION, case_id=CASE_ID, evidence=[record], parser_version="fake-1"
    )

    assert not missing.query_options
    assert missing.unresolved_reason
    assert resolved.satisfied_needs == {WITNESS: [record.evidence_id]}
    assert not resolved.missing_needs


def test_planner_does_not_substitute_selected_for_any_or_expose_unimplemented_predicates() -> None:
    resolver = EvidenceRequirementResolver(capabilities())
    any_plan = resolver.resolve(
        route_claim(selection="any"), EVALUATION, case_id=CASE_ID, evidence=[evidence_record()]
    )

    assert not any_plan.satisfied_needs
    assert not any_plan.query_options
    assert any_plan.unresolved_reason and "selection=any" in any_plan.unresolved_reason

    claim = route_claim().model_copy(update={"predicate": PredicateName.POLICY_EVALUATES_TO})
    # POLICY_EVALUATES_TO is registered for ROUTING_POLICY only, so the route
    # planner must reject it on object-type applicability rather than expose it.
    with pytest.raises(InvalidClaim, match="not applicable to object type"):
        resolver.resolve(claim, EVALUATION, case_id=CASE_ID)


def test_equals_declares_one_lookup_for_both_directions() -> None:
    resolver = EvidenceRequirementResolver(capabilities())
    claim = AtomicClaim(
        predicate=PredicateName.EQUALS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_PEER,
            identity={"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.1"},
        ),
        scope=ClaimScope(device="CE"),
        args={"attribute": "session_state", "expected": "Established"},
    )

    plan = resolver.resolve(claim, EVALUATION, case_id=CASE_ID)

    # 两个方向共享同一条观测需求：显式不等本身就是 FALSE 的证据。
    assert plan.positive_proof_needs == plan.negative_proof_needs == plan.missing_needs
    assert len(plan.missing_needs) == 1
    # 这台注册表里只有路由能力：不能拿路由读取去顶替单 Peer 会话读取。
    assert not plan.query_options
    assert plan.unimplemented is False
    assert plan.unresolved_reason and "single-peer state claim" in plan.unresolved_reason


class _StubRule:
    rule_id: ClassVar[str] = "test.stub"

    def supports(self, claim, subject, args) -> bool:
        return True

    def resolve(self, request: RequirementResolution) -> EvidenceRequirementPlan:
        return EvidenceRequirementPlan(unresolved_reason="stub rule selected")


def test_requirement_rules_are_registrable_without_changing_resolver() -> None:
    registry = RequirementRuleRegistry([_StubRule()])
    resolver = EvidenceRequirementResolver(capabilities(), rules=registry)

    plan = resolver.resolve(route_claim(), EVALUATION, case_id=CASE_ID)

    assert plan.unresolved_reason == "stub rule selected"


def test_duplicate_requirement_rule_id_is_rejected() -> None:
    with pytest.raises(ContractViolation, match="duplicate requirement rule"):
        RequirementRuleRegistry([_StubRule(), _StubRule()])


class _AlternateRouteCapability(BgpRouteCapability):
    operation: ClassVar[str] = "READ_BGP_ROUTE_ALTERNATE"


class _OtherDeviceRouteCapability(BgpRouteCapability):
    operation: ClassVar[str] = "READ_BGP_ROUTE_OTHER_DEVICE"

    def validate_request(self, request: ReadRequest) -> None:
        super().validate_request(request)
        if request.device != "PE":
            raise ContractViolation("capability only supports PE")


def test_route_options_are_alternatives_with_individual_proof_limits() -> None:
    primary = capabilities(NegativeProofStatus.OPEN_WORLD).get(READ_BGP_ROUTE)
    alternate = _AlternateRouteCapability(
        parser_version="alt-1",
        semantic_model_version="bgp-1",
        negative_proof=NegativeProofStatus.CLOSED_WORLD,
    )
    other_device = _OtherDeviceRouteCapability(
        parser_version="other-1", semantic_model_version="bgp-1"
    )
    resolver = EvidenceRequirementResolver(CapabilityRegistry([other_device, alternate, primary]))

    plan = resolver.resolve(route_claim(), EVALUATION, case_id=CASE_ID)
    assert {option.operation: option.need_ids for option in plan.query_options} == {
        READ_BGP_ROUTE: [WITNESS],
        alternate.operation: [WITNESS, ABSENCE],
    }
    assert plan.satisfied_needs == {}
    assert plan.unresolved_reason is None

    pinned = resolver.resolve(route_claim(), EVALUATION, case_id=CASE_ID, parser_version="fake-1")
    assert [option.operation for option in pinned.query_options] == [READ_BGP_ROUTE]

    alternate_record = evidence_record().model_copy(update={"parser_version": "alt-1"})
    resolved = resolver.resolve(
        route_claim(), EVALUATION, case_id=CASE_ID, evidence=[alternate_record]
    )
    assert resolved.satisfied_needs == {WITNESS: [alternate_record.evidence_id]}
    assert not resolved.query_options


class _StagedRule(_StubRule):
    def resolve(self, request: RequirementResolution) -> EvidenceRequirementPlan:
        binding = EvidenceNeed(
            need_id="binding",
            role=RequirementRole.UNRESOLVED_BINDING,
            evidence_kind="TEST_BINDING",
            reason="Discover the referenced object.",
        )
        referenced_object = EvidenceNeed(
            need_id="referenced-object",
            role=RequirementRole.CONDITIONAL,
            evidence_kind="TEST_REFERENCE",
            reason="Read the referenced object.",
            depends_on=[binding.need_id],
        )
        option = EvidenceQueryOption(
            operation=READ_BGP_ROUTE,
            device="CE",
            scope=ReadScope(vrf=IDENTITY.vrf, afi_safi=IDENTITY.afi_safi, table=IDENTITY.table),
            args={"prefix": str(IDENTITY.prefix)},
            need_ids=[referenced_object.need_id],
        )
        return EvidenceRequirementPlan(
            positive_proof_needs=[binding, referenced_object],
            missing_needs=[binding, referenced_object],
            satisfied_needs=(
                {binding.need_id: [request.evidence[0].evidence_id]} if request.evidence else {}
            ),
            query_options=[option],
        )


def test_rule_query_options_wait_for_their_declared_dependencies() -> None:
    resolver = EvidenceRequirementResolver(
        capabilities(), rules=RequirementRuleRegistry([_StagedRule()])
    )
    initial = resolver.resolve(route_claim(), EVALUATION, case_id=CASE_ID)
    after_binding = resolver.resolve(
        route_claim(), EVALUATION, case_id=CASE_ID, evidence=[evidence_record()]
    )

    assert [need.need_id for need in initial.unmet_needs] == ["binding", "referenced-object"]
    assert initial.query_options == []
    assert [need.need_id for need in after_binding.unmet_needs] == ["referenced-object"]
    assert after_binding.missing_needs == list(after_binding.unmet_needs)
    assert [option.need_ids for option in after_binding.query_options] == [["referenced-object"]]


# ------------------------------------- 断言方向：谓词级需求 + Claim 极性


def _direction_plan() -> EvidenceRequirementPlan:
    r"""一份最小计划：两个方向各一条需求，外加一个查询候选。"""
    return EvidenceRequirementPlan(
        positive_proof_needs=[
            EvidenceNeed(
                need_id=WITNESS,
                role=RequirementRole.MANDATORY,
                evidence_kind="BGP_ROUTE_WITNESS",
                reason="observe the exact route",
            )
        ],
        negative_proof_needs=[
            EvidenceNeed(
                need_id=ABSENCE,
                role=RequirementRole.MANDATORY,
                evidence_kind="BGP_ROUTE_ABSENCE",
                reason="prove no matching route in a closed-world domain",
            )
        ],
        query_options=[
            EvidenceQueryOption(
                operation=READ_BGP_ROUTE,
                device=IDENTITY.device,
                scope=ReadScope(vrf=IDENTITY.vrf, afi_safi=IDENTITY.afi_safi, table=IDENTITY.table),
                need_ids=[WITNESS, ABSENCE],
            )
        ],
    )


def test_positive_claim_support_maps_to_positive_proof() -> None:
    plan = _direction_plan()

    support = plan.assertion_support_needs(AssertionPolarity.POSITIVE)

    assert [need.need_id for need in support] == [WITNESS]


def test_negative_claim_support_maps_to_negative_proof() -> None:
    r"""`NOT EXISTS(route)` 由闭域缺失支持，而不是由一条正向见证支持。"""
    plan = _direction_plan()

    support = plan.assertion_support_needs(AssertionPolarity.NEGATIVE)

    assert [need.need_id for need in support] == [ABSENCE]


def test_negative_claim_refutation_maps_to_positive_proof() -> None:
    r"""反驳负极性断言恰好是正向见证：这是同一条规则的互补方向。"""
    plan = _direction_plan()

    refute = plan.assertion_refute_needs(AssertionPolarity.NEGATIVE)

    assert [need.need_id for need in refute] == [WITNESS]


def test_polarity_does_not_change_predicate_proof_needs() -> None:
    r"""派生视图不重写计划：两个谓词级集合与查询候选都不因极性变化。"""
    plan = _direction_plan()

    plan.assertion_support_needs(AssertionPolarity.NEGATIVE)
    plan.assertion_refute_needs(AssertionPolarity.POSITIVE)

    assert [need.need_id for need in plan.positive_proof_needs] == [WITNESS]
    assert [need.need_id for need in plan.negative_proof_needs] == [ABSENCE]
    assert [option.operation for option in plan.query_options] == [READ_BGP_ROUTE]


def test_polarity_does_not_force_query_order() -> None:
    r"""两个方向并列：不存在“先查支持方向”的隐式优先级。"""
    plan = _direction_plan()

    support = plan.assertion_support_needs(AssertionPolarity.POSITIVE)
    refute = plan.assertion_refute_needs(AssertionPolarity.POSITIVE)

    assert {need.need_id for need in (*support, *refute)} == {WITNESS, ABSENCE}
    # 查询候选仍按解析顺序给出，与极性无关。
    assert plan.query_options[0].need_ids == [WITNESS, ABSENCE]


def test_assertion_direction_is_derived_not_stored() -> None:
    r"""方向是派生结果，不是第二份可写真相。"""
    fields = EvidenceRequirementPlan.model_fields
    assert "assertion_support_needs" not in fields
    assert "assertion_refute_needs" not in fields

    plan = _direction_plan()
    first = plan.assertion_support_needs(AssertionPolarity.POSITIVE)
    second = plan.assertion_support_needs(AssertionPolarity.POSITIVE)
    # 每次派生都直接读取同一批需求对象，不复制内容。
    assert first == second
    assert first[0] is plan.positive_proof_needs[0]


# ------------------------------------------- 路由视图：可表达 ≠ 可验证


def per_peer_view_claim(view: str = "adj_rib_in_post_policy") -> AtomicClaim:
    r"""构造一条逐 Peer 视图上的存在性断言（身份合法、当前无能力可读）。"""
    return AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_ROUTE,
            identity=IDENTITY.model_dump(mode="json", exclude_none=True)
            | {"table": view, "peer": "192.0.2.1"},
        ),
        scope=ClaimScope(device=IDENTITY.device),
        args={"selection": "any" if view == "adj_rib_in_pre_policy" else "selected"},
    )


@pytest.mark.parametrize(
    "view", ["adj_rib_out", "adj_rib_in_pre_policy", "adj_rib_in_post_policy"]
)
@pytest.mark.parametrize("specify_selection", [True, False])
def test_per_peer_views_are_verifiable_with_exact_membership(view, specify_selection) -> None:
    r"""Pilot-B：`READ_BGP_ROUTE` 现在能读三种逐 Peer 视图。

    身份合法 + 提供 Peer 时，需求层生成指向 `READ_BGP_ROUTE` 的查询候选：
    读该邻居方向的**完整集合**做 `EXACT_PREFIX` 成员判定，Peer 进入 `args`，
    而不是像 Pilot-A 那样标 `unimplemented`。三种视图的 `negative_proof`
    契约（CLOSED_WORLD）都吃下 `absence` 需求。
    """
    claim = per_peer_view_claim(view)
    if not specify_selection:
        claim = claim.model_copy(update={"args": {}})
    plan = EvidenceRequirementResolver(capabilities()).resolve(
        claim, EVALUATION, case_id=CASE_ID, evidence=[],
    )

    assert plan.unimplemented is False
    assert plan.unresolved_reason is None
    (option,) = plan.query_options
    assert option.operation == READ_BGP_ROUTE
    assert option.scope.table == view
    assert option.args["peer"] == "192.0.2.1"
    assert option.args["semantics"] == "exact_prefix"
    # 需求仍然列出，说明"缺的是哪种证据"。
    assert {need.need_id for need in plan.missing_needs} == {WITNESS, ABSENCE}
    assert option.need_ids == [WITNESS, ABSENCE]
    # 关键：带 peer 的请求能通过能力校验，读该视图是真正可执行的意图。
    request = ReadRequest(
        request_id="per-peer",
        case_id=CASE_ID,
        operation=option.operation,
        device=option.device,
        scope=option.scope,
        args=option.args,
    )
    capabilities().get(option.operation).validate_request(request)


def test_per_peer_host_prefix_is_planned_as_covering_like_the_checker() -> None:
    r"""Pilot-B v4：逐 Peer 视图的宿主前缀（/32）与 Loc-RIB 一致按 COVERING 规划。

    三次真实 B 运行的教训：模型用 10.10.10.10/32 EXACT 查逐 Peer 视图，凭证
    “精确 /32 不在集合”误判“没人通告该地址”，而邻居实际通告的是 10.10.10.0/24。
    语义推导必须与 Checker `route_support_detail` 的 `default_route_query_semantics`
    一致（宿主前缀 → COVERING），否则“规划读取的查询语义”与“证据判定的证明域”
    对不上，/32 逐 Peer Claim 会再次走进“精确查询永远缺席”的死路（v3 前的
    静默死路：规划 EXACT、判定 COVERING、结论恒为 UNKNOWN）。
    """
    host_claim = AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_ROUTE,
            identity=IDENTITY.model_dump(mode="json", exclude_none=True)
            | {
                "prefix": "10.10.10.10/32",
                "table": "adj_rib_in_pre_policy",
                "peer": "192.0.2.1",
            },
        ),
        scope=ClaimScope(device=IDENTITY.device),
        args={"selection": "any"},
    )
    plan = EvidenceRequirementResolver(capabilities()).resolve(
        host_claim, EVALUATION, case_id=CASE_ID, evidence=[]
    )

    assert plan.unimplemented is False
    (option,) = plan.query_options
    assert option.operation == READ_BGP_ROUTE
    assert option.scope.table == "adj_rib_in_pre_policy"
    assert option.args["peer"] == "192.0.2.1"
    assert option.args["semantics"] == "covering_prefixes"
    # 规划的覆盖读取必须能通过能力校验（逐 Peer 视图 v4 支持 COVERING）。
    request = ReadRequest(
        request_id="per-peer-cover",
        case_id=CASE_ID,
        operation=option.operation,
        device=option.device,
        scope=option.scope,
        args=option.args,
    )
    capabilities().get(option.operation).validate_request(request)


def test_per_peer_view_never_reuses_a_loc_rib_query() -> None:
    r"""视图闸按“能力声明”收窄，不把逐 Peer 视图退化成 Loc-RIB 读取。

    逐 Peer 视图的候选 `scope.table` 必须是该视图本身、Peer 进 `args`；
    它绝不能复用 Loc-RIB 的证明计划（读错表会让证据 domain 对不上）。
    """
    plan = EvidenceRequirementResolver(capabilities()).resolve(
        per_peer_view_claim("adj_rib_in_pre_policy"), EVALUATION, case_id=CASE_ID, evidence=[]
    )

    assert plan.unimplemented is False
    (option,) = plan.query_options
    assert option.operation == READ_BGP_ROUTE
    assert option.scope.table == "adj_rib_in_pre_policy"
    assert option.args.get("peer") == "192.0.2.1"
    # 逐 Peer 视图必须走它自己的域，绝不能落在 loc_rib 的证明计划上。
    assert option.scope.table != "loc_rib"


def test_loc_rib_still_takes_the_verifiable_path() -> None:
    r"""既有 Loc-RIB 链路完全不受影响：无 Peer、语义按前缀性质推导。"""
    plan = EvidenceRequirementResolver(capabilities()).resolve(
        route_claim(), EVALUATION, case_id=CASE_ID, evidence=[]
    )

    assert plan.unimplemented is False
    assert plan.query_options != []
    (option,) = plan.query_options
    assert option.scope.table == "loc_rib"
    assert "peer" not in option.args


def test_evidence_from_another_route_view_never_satisfies_a_loc_rib_claim() -> None:
    r"""跨视图证据不复用：pre-policy 的记录不能当作 Loc-RIB 的存在见证。

    这条钉住的是“视图进 domain”的**用途**，而不只是格式：如果两个视图共享域，
    Loc-RIB 的断言就会被一条 pre-policy 的观测悄悄满足，反之亦然。Pilot-B 起
    pre-policy 视图可读，但那条证据仍落在另一个证明域（多了 Peer 段、语义
    EXACT），同一情况继续有效——这里直接构造该域的证据来钉住禁止复用契约。
    """
    record = evidence_record()
    other_identity = IDENTITY.model_copy(
        update={"table": "adj_rib_in_pre_policy", "peer": "192.0.2.1"}
    )
    other_view = other_identity.proof_domain(
        default_route_query_semantics(other_identity.prefix)
    )
    foreign = record.model_copy(
        update={
            "evidence_id": "ev-foreign",
            "subject_key": other_view,
            "coverage": record.coverage.model_copy(update={"domain": other_view}),
        }
    )

    plan = EvidenceRequirementResolver(capabilities()).resolve(
        route_claim(), EVALUATION, case_id=CASE_ID, evidence=[foreign, record]
    )

    # 只有同视图的那条生效；跨视图的 `ev-foreign` 被排除（它用的是另一个域）。
    assert plan.satisfied_needs == {WITNESS: ["ev-1"]}


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("duplicate", "duplicate need_id"),
        ("dangling", "unknown dependency"),
        ("self", "self dependency"),
        ("cycle", "dependency cycle"),
        ("option", "unknown need"),
        ("satisfaction", "invalid satisfied_needs"),
        ("forged-satisfaction", "unmet dependency"),
    ],
)
def test_plan_rejects_invalid_references(case: str, message: str) -> None:
    from pydantic import ValidationError

    first = EvidenceNeed(
        need_id="first", role=RequirementRole.MANDATORY, evidence_kind="proof", reason="First"
    )
    second = first.model_copy(update={"need_id": "second"})
    options = []
    satisfied = {}
    if case == "duplicate":
        second = first
    elif case == "dangling":
        second = second.model_copy(update={"depends_on": ["missing"]})
    elif case == "self":
        second = second.model_copy(update={"depends_on": ["second"]})
    elif case == "cycle":
        first = first.model_copy(update={"depends_on": ["second"]})
        second = second.model_copy(update={"depends_on": ["first"]})
    elif case == "option":
        options = [EvidenceQueryOption(
            operation=READ_BGP_ROUTE, device="CE", scope=ReadScope(), need_ids=["missing"]
        )]
    elif case == "satisfaction":
        satisfied = {"missing": ["ev"]}
    elif case == "forged-satisfaction":
        second = second.model_copy(update={"depends_on": ["first"]})
        satisfied = {"second": ["ev"]}

    with pytest.raises(ValidationError, match=message):
        EvidenceRequirementPlan(
            positive_proof_needs=[first, second], satisfied_needs=satisfied, query_options=options
        )


def test_active_evidence_rechecks_a_previously_satisfied_query_dependency() -> None:
    record = evidence_record()
    resolver = EvidenceRequirementResolver(
        capabilities(), rules=RequirementRuleRegistry([_StagedRule()])
    )
    plan = resolver.resolve(route_claim(), EVALUATION, case_id=CASE_ID, evidence=[record])
    assert plan.ready_for_acquisition({record.evidence_id}).query_options
    stale = plan.ready_for_acquisition(set())
    assert not stale.query_options
    assert not stale.satisfied_needs
    assert {need.need_id for need in stale.unmet_needs} == {"binding", "referenced-object"}


@pytest.mark.parametrize("activation", ["TRUE", "FALSE", "UNKNOWN"])
def test_conditional_activation_and_proof_alternatives(activation) -> None:
    base = EvidenceNeed(
        need_id="one", role=RequirementRole.ALTERNATIVE, alternative_group="path",
        evidence_kind="WITNESS", reason="First proof path",
    )
    other = base.model_copy(update={"need_id": "other"})
    optional = base.model_copy(update={
        "need_id": "optional", "role": RequirementRole.OPTIONAL, "alternative_group": None,
    })
    conditional = base.model_copy(update={
        "need_id": "conditional", "role": RequirementRole.CONDITIONAL,
        "alternative_group": None, "activation": activation, "depends_on": ["one"],
    })
    option = EvidenceQueryOption(
        operation=READ_BGP_ROUTE, device=IDENTITY.device, scope=ReadScope(),
        args={"prefix": str(IDENTITY.prefix)}, need_ids=["other", "optional", "conditional"],
    )
    plan = EvidenceRequirementPlan(
        positive_proof_needs=[base, other, optional, conditional],
        satisfied_needs={"one": ["confirmed"]}, missing_needs=[other, optional, conditional],
        query_options=[option],
    )
    ready = plan.ready_for_acquisition({"confirmed"})
    assert ready.has_proof_inputs == (activation == "FALSE")
    assert [q.need_ids for q in ready.query_options] == (
        [["conditional"]] if activation == "TRUE" else []
    )
    if activation == "UNKNOWN":
        assert conditional in ready.unmet_needs
    assert not plan.ready_for_acquisition(set()).has_proof_inputs
