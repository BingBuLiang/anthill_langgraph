from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import (
    admit_verification_plan,
    issue_verification_assignment,
)
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import (
    BudgetResource,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    PrefixQuerySemantics,
)
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.goals import EvaluateAction, VerificationGoal
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.verification.checkers.policy import FRR_PREFIX_MODEL
from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
from anthill.verification.objects import BgpRouteIdentity
from anthill.verification.requirements import EvidenceRequirementResolver, RequirementRuleRegistry

NOW = datetime(2026, 11, 21, tzinfo=UTC)
PREFIX = "10.10.10.0/24"
CE = InvestigationTarget(
    device="CE", vrf="default", afi_safi="ipv4", table="loc_rib", prefix=PREFIX
)
POLICY = InvestigationTarget(
    device="CE",
    vrf="default",
    afi_safi="ipv4",
    stage="bgp_import",
    prefix=PREFIX,
    policy_name="FROM-ISP",
)


def route(*, role="DECISIVE", device="CE", args=None, scope=None, refs=None) -> dict:
    return {
        "role": role,
        "relevance": "Check whether CE has the target route.",
        "addresses_refs": ["h-policy", "h-advertisement"] if refs is None else refs,
        "claim": {
            "predicate": "EXISTS",
            "subject": {
                "object_type": "BGP_ROUTE",
                "identity": {
                    "device": device,
                    "vrf": "default",
                    "afi_safi": "ipv4_unicast",
                    "table": "loc-rib",
                    "prefix": PREFIX,
                },
            },
            "args": {} if args is None else args,
            "scope": {"device": device} if scope is None else scope,
        },
    }


def peer() -> dict:
    return {
        "role": "DEPENDENCY",
        "relevance": "Establish peer state.",
        "claim": {
            "predicate": "EQUALS",
            "subject": {
                "object_type": "BGP_PEER",
                "identity": {
                    "device": "CE",
                    "vrf": "default",
                    "afi_safi": "ipv4",
                },
            },
            "args": {"attribute": "session_state", "expected": "Established"},
            "scope": {"device": "CE"},
        },
    }


def policy() -> dict:
    return {
        "role": "DECISIVE",
        "relevance": "Evaluate the complete inbound policy against the target prefix.",
        "addresses_refs": ["h-policy"],
        "claim": {
            "predicate": "POLICY_EVALUATES_TO",
            "subject": {
                "object_type": "ROUTING_POLICY",
                "identity": {
                    "device": "CE",
                    "vrf": "default",
                    "afi_safi": "ipv4",
                    "stage": "bgp_import",
                    "policy_name": "FROM-ISP",
                },
            },
            "scope": {"device": "CE"},
            "args": {"expected_action": "DENY", "input_prefix": PREFIX, "policy_name": "FROM-ISP"},
        },
    }


@pytest.fixture
def host() -> dict[str, Any]:
    case = CaseRecord(
        case_id="case-f1",
        task=TaskContract(
            question="CE is missing the target route.",
            goal=DiagnosisGoal.single_symptom("CE is missing the target route"),
            readable_devices=frozenset({"CE", "ISP"}),
        ),
    )
    scope = InvestigationScope(
        scope_id="scope-f1", case_id=case.case_id, revision=3, targets=(CE, POLICY)
    )
    goal = VerificationGoal.model_validate(
        {
            "goal_id": "goal-f1",
            "case_id": case.case_id,
            "diagnosis_revision": 7,
            "question": "Distinguish filtering from lack of advertisement.",
            "purpose": "DISTINGUISH_HYPOTHESES",
            "requested_scope_ref": scope.scope_id,
            "evaluation_context_ref": "evaluation",
            "hypothesis_refs": ["h-policy", "h-advertisement"],
            "expected_decision_impact": "Test competing, potentially coexisting explanations.",
        }
    )
    caps = CapabilityRegistry(
        [
            BgpRouteCapability(parser_version="route-parser", semantic_model_version="bgp-v1"),
        ]
    )
    quotas = {BudgetResource.VERIFY_STEP: 2, BudgetResource.NETWORK_READ: 2}
    ledger = BudgetLedger(limits=quotas)
    assignment = issue_verification_assignment(
        goal=goal,
        case=case,
        requested_scope=scope,
        active_scope=scope,
        granted_scope=scope,
        requested_operations=caps.operations,
        host_authorized_operations=caps.operations,
        installed_operations=caps.operations,
        case_budget=ledger,
        quotas=quotas,
        assignment_ref="assignment",
        authorization_ref="auth",
        budget_lease_ref="lease",
        now=NOW,
        deadline=NOW + timedelta(minutes=1),
        wall_time_seconds=60,
    )
    resolver = EvidenceRequirementResolver(caps)

    def evaluation_for(claim: AtomicClaim) -> EvaluationContext:
        model = (
            FRR_PREFIX_MODEL.model_version
            if claim.predicate.value == "POLICY_EVALUATES_TO"
            else "bgp-v1"
        )
        return EvaluationContext(config_epoch="C1", state_epoch="S1", checker_model_version=model)

    return dict(
        assignment_ref="assignment",
        assignments={"assignment": assignment},
        revoked_assignment_refs=(),
        case=case,
        diagnosis_revision=7,
        active_scope=scope,
        now=NOW,
        case_budget=ledger,
        permissions=ReadPermissionPolicy(set(caps.operations)),
        checker_ids={"core.exists.v1", "core.equals.v1", FRR_PREFIX_MODEL.evaluator_id},
        resolver=resolver,
        evaluation_for=evaluation_for,
    )


def evaluation(*claims) -> EvaluateAction:
    return EvaluateAction.model_validate({"kind": "EVALUATE", "claims": list(claims)})


@pytest.mark.parametrize(("delivered", "completeness", "direct", "present", "expected"), [
    (True, CoverageCompleteness.COMPLETE, False, False, None),
    (True, CoverageCompleteness.COMPLETE, True, False, None),
    (False, CoverageCompleteness.COMPLETE, True, False, "EVIDENCE_NOT_DELIVERED"),
    (None, CoverageCompleteness.COMPLETE, True, False, "EVIDENCE_NOT_DELIVERED"),
    (True, CoverageCompleteness.PARTIAL, True, False, "ASSESSMENT_ABSENCE_NOT_COVERED"),
    (True, CoverageCompleteness.COMPLETE, True, True, "ASSESSMENT_ABSENCE_NOT_COVERED"),
])
def test_absence_reuses_only_a_delivered_closed_domain(
    host, delivered, completeness, direct, present, expected,
) -> None:
    evidence = EvidenceRecord(
        evidence_id="ev:route", observation_id="obs:route", case_id=host["case"].case_id,
        subject_key="route-domain", fact={"present": present, "prefix": PREFIX},
        coverage=Coverage(
            domain="route-domain", completeness=completeness,
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        ),
        version=VersionAnchor(observed_at=NOW, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.OBSERVED_STATE, parser_version="frr",
        semantic_model_version="bgp-v1",
    )
    statement = "The target prefix is absent from the observed route view."
    judgment = {
        "assessment": "SUPPORTED", "explanation": "Test the scoped observation.",
        "absence_domain": "route-domain",
    }
    if direct:
        assignment = host["assignments"]["assignment"]
        goal = assignment.goal.model_copy(update={
            "question": statement, "assessment_scope": "CE target route",
        })
        host["assignments"] = {"assignment": assignment.model_copy(update={"goal": goal})}
        judgment["basis_refs"] = [evidence.evidence_id]
    else:
        judgment.update(statement=statement, conclusion_scope="CE target route",
                        evidence_refs=[evidence.evidence_id])
    # Use the typed evidence field in the undelivered case to test that admission boundary.
    if not delivered:
        judgment = {
            "statement": statement, "assessment": "SUPPORTED",
            "conclusion_scope": "CE target route", "evidence_refs": [evidence.evidence_id],
            "explanation": "The scoped route observation reports absence.",
        }
    proposal = EvaluateAction.model_validate({"kind": "EVALUATE", "assessments": [judgment]})
    result = admit_verification_plan(
        proposal, **host, available_evidence=(evidence,),
        delivered_evidence_refs=(evidence.evidence_id,) if delivered else None if delivered is None else (),
    )
    if expected:
        assert not result.accepted_assessments
        assert [issue.code for issue in result.rejected_assessments] == [expected]
    else:
        (accepted,) = result.accepted_assessments
        assert accepted.direct_goal_answer is direct
        assert accepted.proposal.absence_domain == "route-domain"



def test_post_policy_formal_absence_reuses_evidence_and_rejects_wrong_selection(host):
    target = CE.model_copy(update={"table": "adj_rib_in_post_policy", "peer": "192.0.2.6"})
    active_scope = host["active_scope"].model_copy(update={"targets": (target,)})
    assignment = host["assignments"]["assignment"].model_copy(
        update={"granted_scope": active_scope},
    )
    host.update(active_scope=active_scope, assignments={"assignment": assignment})
    proposal = route()
    proposal["claim"]["subject"]["identity"] = target.model_dump(mode="json", exclude_none=True)
    proposal["claim"]["polarity"] = "NEGATIVE"
    identity = BgpRouteIdentity.model_validate(proposal["claim"]["subject"]["identity"])
    domain = identity.proof_domain(PrefixQuerySemantics.EXACT_PREFIX)
    evidence = EvidenceRecord(
        evidence_id="ev:post-policy", observation_id="obs:post-policy", case_id=host["case"].case_id,
        subject_key=domain, fact={"present": False, "prefix": PREFIX},
        coverage=Coverage(
            domain=domain, completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        ),
        version=VersionAnchor(observed_at=NOW, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.OBSERVED_STATE, parser_version="route-parser",
        semantic_model_version="bgp-v1", capability=READ_BGP_ROUTE,
    )
    wrong = {**proposal, "claim": {**proposal["claim"], "args": {"selection": "any"}}}
    result = admit_verification_plan(
        evaluation(wrong, proposal), **host, available_evidence=(evidence,),
    )
    (issue,) = result.rejected
    assert issue.code == "ROUTE_SELECTION_UNSUPPORTED"
    assert issue.reference_issue.field == "action.claims[0].claim.args.selection"
    (admitted,) = result.accepted
    assert admitted.proposal.claim.args == {"selection": "selected"}
    assert admitted.evidence_plan.has_proof_inputs
    assert not admitted.evidence_plan.query_options

    ledger = InMemoryEvidenceLedger()
    ledger.append_once(evidence)
    runtime = VerificationRuntime(
        resolver=host["resolver"], ledger=ledger, store=MemoryFindingStore(),
        parser_versions=frozenset({"route-parser"}),
    )
    finding = runtime.verify(
        admitted.proposal.claim, admitted.evaluation, case_id=evidence.case_id,
        claim_id=admitted.claim_id, requirements=admitted.evidence_plan,
    )
    assert finding.checker_id == "core.exists.v1"
    assert finding.predicate_truth == "FALSE"
    assert finding.assertion_truth == "TRUE"
    assert finding.evidence_refs == [evidence.evidence_id]


def test_f1_semantic_candidates_are_admitted_independently(host) -> None:
    resolver = host["resolver"]
    resolver.resolve = Mock(wraps=resolver.resolve)
    duplicate = route(role="AUXILIARY", args={"selection": "selected"}, refs=["h-advertisement"])
    wrong_type = route()
    wrong_type["claim"]["predicate"] = "EQUALS"
    result = admit_verification_plan(
        evaluation(route(), duplicate, policy(), peer(), wrong_type, route(device="ISP")),
        **host,
    )

    (accepted,) = result.accepted
    assert accepted.index == 0
    assert accepted.proposal.role == "DECISIVE"
    assert accepted.proposal.claim.scope.table == "loc_rib"
    assert accepted.proposal.claim.args == {"selection": "selected"}
    assert [option.operation for option in accepted.evidence_plan.query_options] == [READ_BGP_ROUTE]
    assert [(issue.index, issue.code) for issue in result.rejected] == [
        (3, "INCOMPLETE_OBJECT_IDENTITY"), (4, "INVALID_CLAIM"),
    ]
    assert result.rejected[0].missing_keys == ("peer",)
    assert [(issue.index, issue.code) for issue in result.blocked] == [
        (2, "SEMANTIC_PROFILE_UNAVAILABLE"), (5, "OUT_OF_GRANTED_SCOPE"),
    ]
    (duplicate_feedback,) = result.deduplicated
    assert (duplicate_feedback.index, duplicate_feedback.first_index) == (1, 0)
    assert duplicate_feedback.claim_id == accepted.claim_id
    assert duplicate_feedback.proposal.role == "AUXILIARY"
    assert duplicate_feedback.proposal.addresses_refs == ("h-advertisement",)
    resolver.resolve.assert_called_once()
    assert resolver.resolve.call_args.args[0] == accepted.proposal.claim
    assert host["case_budget"].used == {}
    assert host["case"].revision == 0


def test_structured_admission_reuses_case_identity_across_evaluations(host) -> None:
    plan = evaluation(route())
    first = admit_verification_plan(plan, **host)
    host["evaluation_for"] = lambda _: EvaluationContext(
        config_epoch="C2", state_epoch="S2", checker_model_version="bgp-v1"
    )
    second = admit_verification_plan(plan, **host)
    assert first.accepted[0].evaluation != second.accepted[0].evaluation
    assert first.accepted[0].claim_id == second.accepted[0].claim_id
    host["known_claim_ids"] = {first.accepted[0].claim_id: "existing-case-claim"}
    assert admit_verification_plan(plan, **host).accepted[0].claim_id == "existing-case-claim"


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"assignments": {}}, "ASSIGNMENT_NOT_FOUND"),
        ({"revoked_assignment_refs": ("assignment",)}, "ASSIGNMENT_REVOKED"),
        ({"now": NOW + timedelta(minutes=1)}, "ASSIGNMENT_INACTIVE"),
        ({"diagnosis_revision": 8}, "STALE_DIAGNOSIS_REVISION"),
        (
            {
                "case": CaseRecord(
                    case_id="other",
                    task=TaskContract(
                        question="different case",
                        goal=DiagnosisGoal.single_symptom("different symptom"),
                        readable_devices=frozenset({"CE"}),
                    ),
                )
            },
            "CASE_MISMATCH",
        ),
    ],
)
def test_whole_plan_errors_do_not_admit_any_claim(host, changes, expected) -> None:
    result = admit_verification_plan(evaluation(route()), **(host | changes))
    assert result.plan_error is not None
    assert result.plan_error.code == expected
    assert not result.accepted


def test_contract_errors_and_unknown_goal_refs_are_local(host) -> None:
    result = admit_verification_plan(
        evaluation(
            route(args={"command": "illegal"}),
            route(scope={"device": "CE", "vrf": "blue"}),
            route(refs=["unrelated-hypothesis"]),
            route(),
        ),
        **host,
    )
    assert [issue.code for issue in result.rejected] == [
        "INVALID_CLAIM",
        "INVALID_CLAIM",
        "INVALID_GOAL_REFERENCE",
    ]
    assert [claim.index for claim in result.accepted] == [3]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("checker", "CHECKER_UNAVAILABLE"),
        ("requirements", "REQUIREMENT_RULE_UNAVAILABLE"),
        ("capability", "CAPABILITY_UNAVAILABLE"),
        ("permission", "READ_NOT_AUTHORIZED"),
        ("budget", "BUDGET_EXCEEDED"),
        ("broader_scope", "OUT_OF_GRANTED_SCOPE"),
    ],
)
def test_preflight_blocks_without_calling_resolver_entrypoint(host, change, expected) -> None:
    if change == "checker":
        host["checker_ids"] = set()
    if change == "requirements":
        host["resolver"] = EvidenceRequirementResolver(
            host["resolver"].capabilities, rules=RequirementRuleRegistry()
        )
    if change == "capability":
        host["resolver"] = EvidenceRequirementResolver(CapabilityRegistry([]))
    if change == "permission":
        host["permissions"] = ReadPermissionPolicy({READ_BGP_ROUTE}, {READ_BGP_ROUTE})
    if change == "budget":
        host["case_budget"].release("lease")
    if change == "broader_scope":
        active = host["active_scope"]
        # An unspecified prefix cannot authorize the actual prefix.
        host["active_scope"] = InvestigationScope(
            scope_id=active.scope_id,
            case_id=active.case_id,
            revision=active.revision,
            targets=(
                InvestigationTarget(device="CE", vrf="default", afi_safi="ipv4", table="loc_rib"),
            ),
        )

    resolver = host["resolver"]
    resolver.resolve = Mock(wraps=resolver.resolve)
    result = admit_verification_plan(evaluation(route()), **host)
    assert not result.accepted
    assert result.blocked[0].code == expected
    resolver.resolve.assert_not_called()


def test_stale_scope_revision_rejects_the_entire_evaluation(host) -> None:
    active = host["active_scope"]
    host["active_scope"] = active.model_copy(update={"revision": active.revision + 1})
    result = admit_verification_plan(evaluation(route()), **host)
    assert result.plan_error is not None
    assert result.plan_error.code == "STALE_ASSIGNMENT_SCOPE"
    assert not result.accepted


def test_policy_with_existing_snapshot_is_admitted_with_a_profile_pin(host) -> None:
    from pathlib import Path

    from fixtures.config_evidence import produce_sample_records

    from anthill.network.frr import CONFIG_PARSER_VERSION
    from anthill.verification.semantics import SemanticsProfileRegistry

    profiles = SemanticsProfileRegistry.load_directory(
        Path(__file__).resolve().parents[2] / "config/semantics"
    )
    host["profiles"] = profiles
    host["approved_parsers"] = frozenset({CONFIG_PARSER_VERSION})
    host["available_evidence"] = produce_sample_records(case_id=host["case"].case_id)
    host["permissions"] = ReadPermissionPolicy(set())

    result = admit_verification_plan(evaluation(policy()), **host)

    (accepted,) = result.accepted
    assert not accepted.semantic_confirmation_pending
    assert accepted.evidence_plan.satisfied_needs["routing_policy.complete_snapshot"]
    assert not accepted.evidence_plan.query_options
    assert accepted.evaluation.checker_model_version == FRR_PREFIX_MODEL.model_version
    (profile,) = profiles.all_profiles()
    assert accepted.evaluation.semantics_profile_id == profile.profile_id
    assert accepted.evaluation.semantics_profile_digest == profile.digest


@pytest.mark.parametrize("steps", [1, 2])
def test_batch_checks_minimum_lease_demand_without_charging_budget(host, steps) -> None:
    quotas = {BudgetResource.VERIFY_STEP: steps, BudgetResource.NETWORK_READ: steps}
    ledger = BudgetLedger(limits=quotas)
    ledger.reserve("lease", quotas)
    host["case_budget"] = ledger
    negative = route()
    negative["claim"]["polarity"] = "NEGATIVE"

    result = admit_verification_plan(
        evaluation(route(), route(args={"command": "illegal"}), negative), **host
    )

    assert [item.index for item in result.accepted] == ([0] if steps == 1 else [0, 2])
    assert [(issue.index, issue.code) for issue in result.rejected] == [(1, "INVALID_CLAIM")]
    assert [(issue.index, issue.code) for issue in result.blocked] == (
        [(2, "BUDGET_EXCEEDED")] if steps == 1 else []
    )
    assert ledger.used == {}
    assert ledger.reservations == {"lease": quotas}


def test_readmission_changes_profile_digest_and_preserves_claim_and_previous_finding(host) -> None:
    from pathlib import Path

    from fixtures.config_evidence import produce_sample_records

    from anthill.contracts.enums import TruthValue
    from anthill.contracts.findings import VerificationFinding
    from anthill.evidence.ledger import InMemoryEvidenceLedger
    from anthill.network.frr import CONFIG_PARSER_VERSION
    from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
    from anthill.verification.semantics import SemanticsProfileRegistry

    first_registry = SemanticsProfileRegistry.load_directory(
        Path(__file__).resolve().parents[2] / "config/semantics"
    )
    (profile,) = first_registry.all_profiles()
    next_registry = SemanticsProfileRegistry((profile.model_copy(update={"revision": "2"}),))
    case_id = host["case"].case_id
    evidence = produce_sample_records(case_id=case_id)
    ledger = InMemoryEvidenceLedger()
    for record in evidence:
        ledger.append_once(record)
    parsers = frozenset({CONFIG_PARSER_VERSION})
    host.update(available_evidence=evidence, approved_parsers=parsers, profiles=first_registry)
    proposal = evaluation(policy())
    (first,) = admit_verification_plan(proposal, **host).accepted
    store = MemoryFindingStore()
    runtime = VerificationRuntime(
        resolver=host["resolver"], ledger=ledger, store=store, parser_versions=parsers,
        profiles=first_registry,
    )

    def verify(admitted) -> VerificationFinding:
        return runtime.verify(
            admitted.proposal.claim, admitted.evaluation, case_id=case_id,
            claim_id=admitted.claim_id, requirements=admitted.evidence_plan,
        )

    historical = verify(first)
    assert historical.assertion_truth is TruthValue.TRUE
    runtime.profiles = next_registry
    host["profiles"] = next_registry
    drift = verify(first)
    assert drift.predicate_truth is TruthValue.UNKNOWN
    assert drift.reason_code == "PROFILE_PIN_MISMATCH"
    (refreshed,) = admit_verification_plan(proposal, **host).accepted
    current = verify(refreshed)
    assert current.assertion_truth is TruthValue.TRUE
    assert current.claim_id == historical.claim_id
    assert current.finding_id != historical.finding_id
    assert current.evaluation.semantics_profile_id == historical.evaluation.semantics_profile_id
    assert (
        current.evaluation.semantics_profile_digest
        != historical.evaluation.semantics_profile_digest
    )
    assert store.get(historical.finding_id) == historical

    legacy = historical.model_dump(mode="json", exclude={"checker_id", "reason_code"})
    legacy["checker_version"] = historical.checker_id
    for key in ("semantics_profile_id", "semantics_profile_digest", "semantic_model_version"):
        del legacy["evaluation"][key]
    restored = VerificationFinding.model_validate(legacy)
    assert restored.finding_id == historical.finding_id
    assert restored.checker_identity == historical.checker_id
    assert restored.checker_implementation_version is None
    assert restored.evaluation.semantics_profile_digest is None


@pytest.mark.parametrize(
    ("material", "activation", "missing", "proved"),
    [
        ("none", "UNKNOWN", "routing_policy.sequence_inventory", False),
        ("without-reference", "FALSE", None, True),
        ("complete", "TRUE", None, True),
        ("missing-list", "TRUE", "routing_policy.referenced_lists", False),
    ],
)
def test_policy_inventory_controls_conditional_prefix_list_need(
    host, material, activation, missing, proved,
) -> None:
    from fixtures.config_evidence import SAMPLE_BGP_RAW, produce_config_material

    from anthill.network.capabilities import READ_DEVICE_CONFIG, containerlab_capabilities

    raw = SAMPLE_BGP_RAW
    if material == "without-reference":
        raw = b"\n".join(
            line for line in raw.split(b"\n")
            if line not in {b" match ip address prefix-list P", b" match ip address prefix-list Q"}
        )
    claim = AtomicClaim.model_validate(policy()["claim"])
    evidence = () if material == "none" else produce_config_material(
        raw, host["case"].case_id, "obs:config", "CE",
    )[1]
    if material == "missing-list":
        evidence = tuple(record for record in evidence if record.fact.get("name") != "Q")
    resolver = EvidenceRequirementResolver(containerlab_capabilities())
    plan = resolver.resolve(
        claim, host["evaluation_for"](claim), case_id=host["case"].case_id, evidence=evidence,
    )
    conditional = next(
        need for need in plan.positive_proof_needs
        if need.need_id == "routing_policy.referenced_lists"
    )
    assert conditional.activation == activation
    assert plan.has_proof_inputs == proved
    ready = plan.ready_for_acquisition()
    assert [(q.operation, q.need_ids) for q in ready.query_options] == (
        [(READ_DEVICE_CONFIG, [missing])] if missing else []
    )
    if material == "missing-list":
        assert plan.unresolved_reason and "prefix-list:Q" in plan.unresolved_reason


async def test_model_planner_proposes_policy_while_frr_profile_awaits_attestation(host) -> None:
    from pathlib import Path
    from typing import cast

    from fixtures.config_evidence import sample_config_payload
    from native_tool_fixture import native_call, native_payload

    from anthill.case.context_pack import ContextPack
    from anthill.case.orchestration.verification_host import VerificationHost
    from anthill.contracts.enums import TruthValue
    from anthill.contracts.goals import GoalResolutionStatus, ObligationStatus
    from anthill.diagnosis.hypothesis_verification import HypothesisVerificationAgent
    from anthill.diagnosis.hypothesis_verification.planner import ModelVerificationPlanner
    from anthill.evidence.interpreter import ObservationInterpreter
    from anthill.evidence.ledger import InMemoryEvidenceLedger
    from anthill.evidence.observations import InMemoryObservationStore
    from anthill.network.adapters.fake import FakeReadGateway
    from anthill.network.capabilities import READ_DEVICE_CONFIG, containerlab_capabilities
    from anthill.network.frr import CONFIG_PARSER_VERSION
    from anthill.network.gateway import GatekeepingReadGateway
    from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
    from anthill.verification.semantics import SemanticsProfileRegistry

    case, scope = host["case"], host["active_scope"]
    goal = host["assignments"]["assignment"].goal
    caps = containerlab_capabilities()
    operations = {READ_DEVICE_CONFIG}
    case = case.model_copy(update={"task": case.task.model_copy(update={
        "allowed_config_sections": frozenset({"bgp"}),
    })})
    quotas = {BudgetResource.NETWORK_READ: 1, BudgetResource.VERIFY_STEP: 2}
    budget = BudgetLedger(quotas)
    assignment = issue_verification_assignment(
        goal=goal, case=case, requested_scope=scope, active_scope=scope, granted_scope=scope,
        requested_operations=operations, host_authorized_operations=operations,
        installed_operations=caps.operations, case_budget=budget, quotas=quotas,
        assignment_ref="model-assignment", authorization_ref="auth", budget_lease_ref="lease",
        now=NOW, deadline=NOW + timedelta(minutes=1), wall_time_seconds=60,
    )
    profiles = SemanticsProfileRegistry.load_directory(
        Path(__file__).resolve().parents[2] / "config/semantics"
    )
    store = MemoryFindingStore()
    runtime = VerificationRuntime(
        resolver=EvidenceRequirementResolver(caps), ledger=InMemoryEvidenceLedger(), store=store,
        parser_versions=frozenset({CONFIG_PARSER_VERSION}), profiles=profiles,
    )
    permissions = ReadPermissionPolicy(operations, allowed_config_sections={"bgp"})
    worker_host = VerificationHost(
        case=case, active_scope=scope, diagnosis_revision=goal.diagnosis_revision,
        assignments={assignment.assignment_ref: assignment}, budget=budget,
        permissions=permissions, runtime=runtime, evaluation_for=host["evaluation_for"],
        now=lambda: NOW,
    )
    snapshot = sample_config_payload() | {"config_epoch": "C1", "state_epoch": "S1"}
    adapter = FakeReadGateway({("CE", READ_DEVICE_CONFIG): snapshot})
    seen = []

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            payload = native_payload(messages)
            assert role == "diagnosis.verifier"
            assert "For this experiment" not in instructions
            (capability,) = [
                row for row in payload["verification_capabilities"]
                if row["predicate"] == "POLICY_EVALUATES_TO"
            ]
            assert capability["authorized_operations"] == [READ_DEVICE_CONFIG]
            semantics = capability["semantic_scope"]
            assert semantics["confirmation"] == "AWAITING_ATTESTATION"
            assert semantics["afi_safi"] == ["ipv4"]
            assert semantics["stages"] == ["bgp_import"]
            assert payload["progress"]["obligations"] == []
            return native_call("check_claims", {"claims": [policy()]})

    context = Mock(spec=ContextPack)
    context.model_dump.return_value = {}
    planner = ModelVerificationPlanner(
        Model(), assignment, runtime, cast(ContextPack, context),
        record=lambda event, value: seen.append((event, value)),
    )
    worker = HypothesisVerificationAgent(
        planner=planner, host=worker_host, interpreter=ObservationInterpreter(caps),
        gateway=GatekeepingReadGateway(
            adapter, case=case, capabilities=caps, observations=InMemoryObservationStore(),
            permissions=permissions,
        ),
    )
    report = await worker_host.delegate(assignment.assignment_ref, worker)

    assert sum(event == "verification_plan" for event, _ in seen) == len(adapter.calls) == 1
    assert report.status is GoalResolutionStatus.ANSWERED
    (obligation,) = report.obligations
    assert obligation.status is ObligationStatus.DISCHARGED
    assert obligation.evaluation.semantics_profile_digest
    assert obligation.finding_ref is not None
    finding = store.get(obligation.finding_ref)
    assert finding is not None and finding.assertion_truth is TruthValue.TRUE
    assert len(finding.evidence_refs) > 1


@pytest.mark.parametrize(
    ("variation", "reason"),
    [
        ("missing", "DEPENDENCY_UNRESOLVED"),
        ("name", "DEPENDENCY_UNRESOLVED"),
        ("peer", "DEPENDENCY_UNRESOLVED"),
        ("prefix", "OUT_OF_GRANTED_SCOPE"),
        ("device", "READ_NOT_AUTHORIZED"),
    ],
)
def test_policy_dependency_cannot_widen_the_peer_assignment(host, variation, reason) -> None:
    from fixtures.config_evidence import produce_sample_records

    from anthill.network.capabilities import READ_DEVICE_CONFIG, containerlab_capabilities
    from anthill.network.frr import CONFIG_PARSER_VERSION

    assignment = host["assignments"]["assignment"]
    anchor = POLICY.model_copy(update={
        "policy_name": None, "peer": "192.0.2.7" if variation == "peer" else "192.0.2.6",
    })
    scope = host["active_scope"].model_copy(update={"targets": (anchor,)})
    host["active_scope"] = scope
    host["assignments"]["assignment"] = assignment.model_copy(update={
        "granted_scope": scope, "allowed_operations": frozenset({READ_DEVICE_CONFIG}),
    })
    host["resolver"] = EvidenceRequirementResolver(containerlab_capabilities())
    host["approved_parsers"] = frozenset({CONFIG_PARSER_VERSION})
    if variation != "missing":
        host["available_evidence"] = produce_sample_records(case_id=host["case"].case_id)

    proposal = policy()
    claim = proposal["claim"]
    if variation == "name":
        claim["subject"]["identity"]["policy_name"] = claim["args"]["policy_name"] = "OTHER"
    elif variation == "prefix":
        claim["args"]["input_prefix"] = "10.20.20.0/24"
    elif variation == "device":
        claim["scope"]["device"] = claim["subject"]["identity"]["device"] = "OUTSIDE"
    result = admit_verification_plan(
        evaluation(proposal), **host,
    )

    assert not result.accepted
    assert [issue.code for issue in result.blocked] == [reason]
