import json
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
)
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.goals import VerificationGoal, VerificationPlanProposal
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.verification.checkers.policy import FRR_PREFIX_MODEL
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


def test_f1_raw_plan_is_processed_by_index_and_only_accepted_claim_reaches_resolver(host) -> None:
    resolver = host["resolver"]
    resolver.resolve = Mock(wraps=resolver.resolve)
    claim = route()
    duplicate = route(role="AUXILIARY", args={"selection": "selected"}, refs=["h-advertisement"])
    unknown_binding = route()
    unknown_binding["claim"]["predicate"] = "POLICY_BOUND_TO_PEER"
    wrong_type = route()
    wrong_type["claim"]["predicate"] = "EQUALS"
    result = admit_verification_plan(
        json.dumps(
            {
                "goal_id": "goal-f1",
                "claims": [
                    claim,
                    {"claim": []},
                    duplicate,
                    policy(),
                    peer(),
                    wrong_type,
                    unknown_binding,
                    route(device="ISP"),
                ],
                "discovery_intent": "Find a supported Peer binding and advertisement check.",
            }
        ),
        **host,
    )

    (accepted,) = result.accepted
    assert accepted.index == 0
    assert accepted.proposal.role == "DECISIVE"
    assert accepted.proposal.claim.scope.table == "loc_rib"
    assert accepted.proposal.claim.args == {"selection": "selected"}
    assert [option.operation for option in accepted.evidence_plan.query_options] == [READ_BGP_ROUTE]
    assert [(issue.index, issue.code) for issue in result.rejected] == [
        (1, "INVALID_CLAIM"),
        (4, "INCOMPLETE_OBJECT_IDENTITY"),
        (5, "INVALID_CLAIM"),
        (6, "INVALID_CLAIM"),
    ]
    assert result.rejected[1].missing_keys == ("peer",)
    assert [(issue.index, issue.code) for issue in result.blocked] == [
        (3, "CAPABILITY_UNAVAILABLE"),
        (7, "OUT_OF_GRANTED_SCOPE"),
    ]
    (duplicate_feedback,) = result.deduplicated
    assert (duplicate_feedback.index, duplicate_feedback.first_index) == (2, 0)
    assert duplicate_feedback.claim_id == accepted.claim_id
    assert duplicate_feedback.proposal.role == "AUXILIARY"
    assert duplicate_feedback.proposal.addresses_refs == ("h-advertisement",)
    resolver.resolve.assert_called_once()
    assert resolver.resolve.call_args.args[0] == accepted.proposal.claim
    assert result.discovery_intent
    assert host["case_budget"].used == {}
    assert host["case"].revision == 0


def test_structured_admission_reuses_case_identity_across_evaluations(host) -> None:
    plan = VerificationPlanProposal.model_validate({"goal_id": "goal-f1", "claims": [route()]})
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
    ("changes", "goal_id", "expected"),
    [
        ({}, "other-goal", "GOAL_MISMATCH"),
        ({"assignments": {}}, "goal-f1", "ASSIGNMENT_NOT_FOUND"),
        ({"revoked_assignment_refs": ("assignment",)}, "goal-f1", "ASSIGNMENT_REVOKED"),
        ({"now": NOW + timedelta(minutes=1)}, "goal-f1", "ASSIGNMENT_INACTIVE"),
        ({"diagnosis_revision": 8}, "goal-f1", "STALE_DIAGNOSIS_REVISION"),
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
            "goal-f1",
            "CASE_MISMATCH",
        ),
    ],
)
def test_whole_plan_errors_do_not_admit_any_claim(host, changes, goal_id, expected) -> None:
    result = admit_verification_plan({"goal_id": goal_id, "claims": [route()]}, **(host | changes))
    assert result.plan_error is not None
    assert result.plan_error.code == expected
    assert not result.accepted


@pytest.mark.parametrize("intent", ["discovery_intent", "stopping_rationale"])
def test_intents_are_returned_without_evaluating_or_resolving_claims(host, intent) -> None:
    host["evaluation_for"] = Mock(side_effect=AssertionError("unexpected evaluation"))
    result = admit_verification_plan(
        {"goal_id": "goal-f1", intent: "planner recommendation"}, **host
    )
    assert result.plan_error is None
    assert getattr(result, intent) == "planner recommendation"
    assert not result.accepted
    host["evaluation_for"].assert_not_called()
    assert host["case_budget"].used == {}


def test_contract_errors_and_unknown_goal_refs_are_local(host) -> None:
    result = admit_verification_plan(
        {
            "goal_id": "goal-f1",
            "claims": [
                route(args={"command": "illegal"}),
                route(scope={"device": "CE", "vrf": "blue"}),
                route(refs=["unrelated-hypothesis"]),
                route(),
            ],
        },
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
            revision=4,
            targets=(
                InvestigationTarget(device="CE", vrf="default", afi_safi="ipv4", table="loc_rib"),
            ),
        )

    resolver = host["resolver"]
    resolver.resolve = Mock(wraps=resolver.resolve)
    result = admit_verification_plan({"goal_id": "goal-f1", "claims": [route()]}, **host)
    assert not result.accepted
    assert result.blocked[0].code == expected
    resolver.resolve.assert_not_called()


def test_envelope_error_is_separate_from_invalid_claim(host) -> None:
    result = admit_verification_plan(
        {"goal_id": "goal-f1", "claims": [route()], "stopping_rationale": "stop"}, **host
    )
    assert result.plan_error is not None and result.plan_error.code == "INVALID_PLAN"
    assert not result.rejected


def test_policy_with_existing_snapshot_is_admitted_pending_semantic_confirmation(host) -> None:
    from anthill.network.frr import CONFIG_PARSER_VERSION, CONFIG_SEMANTIC_MODEL_VERSION

    domain = json.dumps(
        ["ROUTING_POLICY", "CE", "default", "ipv4", "bgp_import", "FROM-ISP"],
        separators=(",", ":"),
    )
    digest = "sha256:" + "a" * 64

    def seq(evidence_id, sequence, action, match_name) -> EvidenceRecord:
        return EvidenceRecord(
            evidence_id=evidence_id,
            observation_id="config-read",
            case_id=host["case"].case_id,
            subject_key=domain,
            fact={
                "kind": "route_map_sequence",
                "device": "CE",
                "route_map": "FROM-ISP",
                "sequence": sequence,
                "action": action,
                "match": {"kind": "PREFIX_LIST_REF", "name": match_name},
                "vrf": "default",
                "afi_safi": "ipv4",
                "stage": "bgp_import",
                "normalization_complete": True,
                "unsupported_features": [],
                "platform_version": "8.4_git",
            },
            coverage=Coverage(
                domain=domain,
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=NegativeProofStatus.OPEN_WORLD,
            ),
            version=VersionAnchor(observed_at=NOW, config_epoch="C1", state_epoch="S1"),
            origin=EvidenceOrigin.EXPLICIT_CONFIG,
            parser_version=CONFIG_PARSER_VERSION,
            semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
            source_config_digest=digest,
        )

    def plist(evidence_id, name) -> EvidenceRecord:
        return EvidenceRecord(
            evidence_id=evidence_id,
            observation_id="config-read",
            case_id=host["case"].case_id,
            subject_key=json.dumps(["PREFIX_LIST", "CE", name], separators=(",", ":")),
            fact={
                "kind": "prefix_list",
                "device": "CE",
                "name": name,
                "afi_safi": "ipv4",
                "entries": [{"sequence": 5, "action": "PERMIT", "prefix": PREFIX}],
                "normalization_complete": True,
                "unsupported_features": [],
                "platform_version": "8.4_git",
            },
            coverage=Coverage(
                domain=f"CE/default/prefix-list:{name}",
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=NegativeProofStatus.OPEN_WORLD,
            ),
            version=VersionAnchor(observed_at=NOW, config_epoch="C1", state_epoch="S1"),
            origin=EvidenceOrigin.EXPLICIT_CONFIG,
            parser_version=CONFIG_PARSER_VERSION,
            semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
            source_config_digest=digest,
        )

    # 一次配置观测切成逐对象 EXPLICIT_CONFIG 事实：3 条 route-map 序列 + 2 张 prefix-list。
    host["available_evidence"] = (
        seq("seq-5", 5, "DENY", "P"),
        seq("seq-10", 10, "PERMIT", "P"),
        seq("seq-20", 20, "PERMIT", "Q"),
        plist("plist-P", "P"),
        plist("plist-Q", "Q"),
    )
    host["permissions"] = ReadPermissionPolicy(set())

    result = admit_verification_plan({"goal_id": "goal-f1", "claims": [policy()]}, **host)

    (accepted,) = result.accepted
    assert accepted.semantic_confirmation_pending
    assert accepted.evidence_plan.satisfied_needs == {
        "routing_policy.complete_snapshot": [
            "plist-P",
            "plist-Q",
            "seq-10",
            "seq-20",
            "seq-5",
        ],
    }
    assert not accepted.evidence_plan.query_options
    assert accepted.evaluation.checker_model_version == FRR_PREFIX_MODEL.model_version


@pytest.mark.parametrize("steps", [1, 2])
def test_batch_checks_minimum_lease_demand_without_charging_budget(host, steps) -> None:
    quotas = {BudgetResource.VERIFY_STEP: steps, BudgetResource.NETWORK_READ: steps}
    ledger = BudgetLedger(limits=quotas)
    ledger.reserve("lease", quotas)
    host["case_budget"] = ledger
    negative = route()
    negative["claim"]["polarity"] = "NEGATIVE"

    result = admit_verification_plan(
        {"goal_id": "goal-f1", "claims": [route(), {}, negative]}, **host
    )

    assert [item.index for item in result.accepted] == ([0] if steps == 1 else [0, 2])
    assert [(issue.index, issue.code) for issue in result.rejected] == [(1, "INVALID_CLAIM")]
    assert [(issue.index, issue.code) for issue in result.blocked] == (
        [(2, "BUDGET_EXCEEDED")] if steps == 1 else []
    )
    assert ledger.used == {}
    assert ledger.reservations == {"lease": quotas}
