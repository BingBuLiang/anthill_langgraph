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
from anthill.verification.objects import BgpRouteIdentity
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


def route_claim(*, selection: str = "selected", negative: bool = False) -> AtomicClaim:
    return AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_ROUTE, identity=IDENTITY.model_dump(mode="json")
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
        subject_key=IDENTITY.domain,
        fact={"prefix": str(IDENTITY.prefix), "present": True},
        coverage=Coverage(
            domain=IDENTITY.domain,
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
        "scope": IDENTITY.model_dump(mode="json"),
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
        claim, EVALUATION, case_id=CASE_ID, evidence=ledger.find(CASE_ID, IDENTITY.domain)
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

    assert plan.positive_proof_needs == plan.negative_proof_needs == plan.missing_needs
    assert len(plan.missing_needs) == 1
    assert not plan.query_options
    assert plan.unimplemented is True
    assert plan.unresolved_reason and "UNIMPLEMENTED" in plan.unresolved_reason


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
