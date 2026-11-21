from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import issue_verification_assignment
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.enums import BudgetResource, NegativeProofStatus, TruthValue
from anthill.contracts.errors import PermissionDenied
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.goals import GoalResolutionStatus, VerificationGoal, VerificationPlanProposal
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.diagnosis.hypothesis_verification import (
    FakeVerificationPlanner,
    HypothesisVerificationAgent,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.network.gateway import GatekeepingReadGateway
from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
from anthill.verification.requirements import EvidenceQueryOption, EvidenceRequirementResolver

NOW = datetime(2026, 11, 21, tzinfo=UTC)
PREFIX = "10.10.10.0/24"
READ_SCOPE = ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib")
CONTEXT = EvaluationContext(config_epoch="C1", state_epoch="S1", checker_model_version="route-v1")


def proposal(*, prefix: str = PREFIX, device: str = "CE") -> VerificationPlanProposal:
    return VerificationPlanProposal.model_validate(
        {
            "goal_id": "goal",
            "claims": [
                {
                    "role": "DECISIVE",
                    "relevance": "Resolve the route's presence.",
                    "claim": {
                        "predicate": "EXISTS",
                        "subject": {
                            "object_type": "BGP_ROUTE",
                            "identity": {
                                "device": device,
                                "vrf": "default",
                                "afi_safi": "ipv4",
                                "table": "loc_rib",
                                "prefix": prefix,
                            },
                        },
                        "scope": {"device": device},
                    },
                }
            ],
        }
    )


def payload(*, present=False, complete=True) -> dict:
    return {
        "scope": {"device": "CE", "prefix": PREFIX, **READ_SCOPE.model_dump()},
        "routes": [{"prefix": PREFIX}] if present else [],
        "completeness": "COMPLETE" if complete else "PARTIAL",
        "config_epoch": "C1",
        "state_epoch": "S1",
    }


def setup(
    plans,
    *,
    response=None,
    capability=True,
    max_rounds=12,
    discovery=False,
):
    case = CaseRecord(
        case_id="case",
        task=TaskContract(
            question="Is the route present?",
            goal=DiagnosisGoal.single_symptom("route missing"),
            readable_devices=frozenset({"CE"}),
        ),
    )
    scope = InvestigationScope(
        scope_id="scope",
        case_id=case.case_id,
        revision=1,
        targets=(InvestigationTarget(device="CE", prefix=PREFIX, **READ_SCOPE.model_dump()),),
    )
    goal = VerificationGoal.model_validate(
        {
            "goal_id": "goal",
            "case_id": case.case_id,
            "diagnosis_revision": 1,
            "question": case.task.question,
            "purpose": "DISCOVER_DEPENDENCY",
            "requested_scope_ref": "scope",
            "evaluation_context_ref": "context",
            "expected_decision_impact": "Resolve the exact target route.",
        }
    )
    route_capability = BgpRouteCapability(
        parser_version="parser",
        semantic_model_version="route-v1",
        negative_proof=NegativeProofStatus.CLOSED_WORLD,
    )
    registry = CapabilityRegistry([route_capability] if capability else [])
    limits = {BudgetResource.VERIFY_STEP: 5, BudgetResource.NETWORK_READ: 5}
    budget = BudgetLedger(limits)
    assignment = issue_verification_assignment(
        goal=goal,
        case=case,
        requested_scope=scope,
        active_scope=scope,
        granted_scope=scope,
        requested_operations=registry.operations,
        host_authorized_operations=registry.operations,
        installed_operations=registry.operations,
        case_budget=budget,
        quotas=limits,
        assignment_ref="assignment",
        authorization_ref="auth",
        budget_lease_ref="lease",
        now=NOW,
        deadline=NOW + timedelta(minutes=1),
        wall_time_seconds=60,
    )
    ledger = InMemoryEvidenceLedger()
    store = MemoryFindingStore()
    resolver = EvidenceRequirementResolver(registry)
    runtime = VerificationRuntime(
        resolver=resolver,
        ledger=ledger,
        store=store,
        parser_versions=frozenset({"parser"}),
    )
    permissions = ReadPermissionPolicy(set(registry.operations))
    discovery_reads = (
        {
            "Read the approved target": EvidenceQueryOption(
                operation=READ_BGP_ROUTE,
                device="CE",
                scope=READ_SCOPE,
                args={"prefix": PREFIX},
                need_ids=["discovery"],
            )
        }
        if discovery
        else {}
    )
    host = VerificationHost(
        case=case,
        active_scope=scope,
        diagnosis_revision=1,
        assignments={"assignment": assignment},
        budget=budget,
        permissions=permissions,
        runtime=runtime,
        evaluation_for=lambda _: CONTEXT,
        discovery_reads=discovery_reads,
        now=lambda: NOW,
    )
    adapter = FakeReadGateway({("CE", READ_BGP_ROUTE): response or {}})
    observations = InMemoryObservationStore()
    gateway = GatekeepingReadGateway(
        adapter,
        case=case,
        capabilities=registry,
        observations=observations,
        permissions=permissions,
    )
    interpreter = ObservationInterpreter(registry)
    planner = FakeVerificationPlanner(plans)
    agent = HypothesisVerificationAgent(
        planner=planner,
        host=host,
        gateway=gateway,
        interpreter=interpreter,
        max_rounds=max_rounds,
    )
    return host, agent, adapter, store, interpreter, assignment, observations


async def test_existing_evidence_short_circuits_through_real_host_and_runtime(monkeypatch) -> None:
    host, agent, adapter, store, interpreter, assignment, _ = setup([proposal()])
    seed = FakeReadGateway({("CE", READ_BGP_ROUTE): payload(present=True)})
    request = ReadRequest(
        request_id="seed",
        case_id="case",
        device="CE",
        operation=READ_BGP_ROUTE,
        scope=READ_SCOPE,
        args={"prefix": PREFIX},
    )
    for record in interpreter.interpret(request, await seed.read(request)):
        host.runtime.ledger.append_once(record)
    admission = Mock(wraps=host.admit)
    runtime = Mock(wraps=host.runtime.verify)
    monkeypatch.setattr(host, "admit", admission)
    monkeypatch.setattr(host.runtime, "verify", runtime)

    report = await agent.run(assignment)

    assert report.status is GoalResolutionStatus.ANSWERED
    assert report.stop_reason == "GOAL_ANSWERED"
    assert adapter.calls == []
    admission.assert_called_once()
    runtime.assert_called_once()
    (ref,) = report.finding_refs
    finding = store.get(ref)
    assert finding is not None and finding.predicate_truth is TruthValue.TRUE
    assert host.reports["assignment"] == report
    assert host.budget.used == {BudgetResource.VERIFY_STEP: 1}


async def test_delegated_run_reads_once_and_commits_reverification(monkeypatch) -> None:
    host, agent, adapter, store, _, _, observations = setup([proposal()], response=payload())
    runtime = Mock(wraps=host.runtime.verify)
    monkeypatch.setattr(host.runtime, "verify", runtime)

    report = await host.delegate("assignment", agent)

    assert runtime.call_count == 2
    assert len(adapter.calls) == 1
    assert report.stop_reason == "GOAL_ANSWERED"
    initial, final = map(store.get, report.finding_refs)
    assert initial is not None and initial.predicate_truth is TruthValue.UNKNOWN
    assert final is not None and final.predicate_truth is TruthValue.FALSE
    assert final.negative_evidence_refs == list(report.evidence_refs)
    assert observations.get(report.observation_refs[0]) is not None
    assert host.budget.used == {BudgetResource.VERIFY_STEP: 2, BudgetResource.NETWORK_READ: 1}


@pytest.mark.parametrize(("rounds", "stop"), [(12, "REPEATED_READ"), (1, "ROUND_LIMIT")])
async def test_incomplete_observation_produces_no_absence_and_stops(rounds, stop) -> None:
    host, agent, adapter, store, _, _, _ = setup(
        [proposal(), proposal()],
        response=payload(complete=False),
        max_rounds=rounds,
    )

    report = await host.delegate("assignment", agent)

    assert report.stop_reason == stop
    assert len(adapter.calls) == 1
    assert report.read_statuses == ("INCOMPLETE",)
    assert report.read_coverages[0] is not None
    assert host.runtime.ledger.active_for_case("case") == ()
    (ref,) = report.finding_refs
    finding = store.get(ref)
    assert finding is not None and finding.predicate_truth is TruthValue.UNKNOWN
    assert report.unresolved_conditions


async def test_no_supported_path_retains_gap_and_does_not_create_finding() -> None:
    host, agent, adapter, _, _, _, _ = setup([proposal()], capability=False)
    report = await host.delegate("assignment", agent)

    assert report.status is GoalResolutionStatus.BLOCKED
    assert report.stop_reason == "NO_ELIGIBLE_NEXT_READ"
    assert any("CAPABILITY_UNAVAILABLE" in gap for gap in report.unresolved_conditions)
    assert not report.finding_refs and not adapter.calls and not host.budget.used


async def test_out_of_scope_and_forged_assignment_cannot_reach_tools() -> None:
    host, agent, adapter, _, _, assignment, _ = setup([proposal(prefix="10.20.20.0/24")])
    with pytest.raises(PermissionDenied, match="ASSIGNMENT_MISMATCH"):
        await agent.run(assignment.model_copy(update={"authorization_ref": "forged"}))
    report = await agent.run(assignment)
    assert any("OUT_OF_GRANTED_SCOPE" in gap for gap in report.unresolved_conditions)
    assert not report.finding_refs and not adapter.calls


@pytest.mark.parametrize("approved", [False, True])
async def test_discovery_intent_requires_host_mapping_and_never_creates_a_claim(approved) -> None:
    discovery = VerificationPlanProposal(
        goal_id="goal", discovery_intent="Read the approved target"
    )
    host, agent, adapter, _, _, _, _ = setup(
        [discovery],
        discovery=approved,
        response=payload(present=True),
    )

    report = await host.delegate("assignment", agent)

    assert len(adapter.calls) == int(approved)
    assert report.stop_reason == ("PLANNER_EXHAUSTED" if approved else "DISCOVERY_UNAVAILABLE")
    assert not report.finding_refs


async def test_incomplete_read_without_an_alternate_terminates_as_no_progress() -> None:
    host, agent, adapter, _, _, _, _ = setup(
        [proposal()],
        response=payload(complete=False),
    )

    report = await host.delegate("assignment", agent)

    assert report.stop_reason == "NO_PROGRESS"
    assert report.rounds == 1
    assert len(adapter.calls) == 1


async def test_revocation_during_planning_is_rechecked_before_admission(monkeypatch) -> None:
    host, agent, adapter, _, _, _, _ = setup([proposal()])

    async def revoke_and_propose(goal, progress):
        host.revoked.add("assignment")
        return proposal()

    monkeypatch.setattr(
        FakeVerificationPlanner, "propose_next", lambda _, g, p: revoke_and_propose(g, p)
    )

    report = await host.delegate("assignment", agent)

    assert report.stop_reason == "ASSIGNMENT_REVOKED"
    assert report.status is GoalResolutionStatus.BLOCKED
    assert not report.finding_refs and not adapter.calls
    assert host.budget.used == {}


def two_claim_plan() -> VerificationPlanProposal:
    r"""同一目标上的两条决定性命题：正向断言与反向断言。

    它们共享证据但**不可互换**——一条说“有”，一条说“没有”。旧判据
    `bool(items)` 只要有任意一条拿到 TRUE/FALSE 就宣布 Goal 已回答，
    这两条命题里任意一条出结果就足以让另一条永远不再被检查。
    """
    base = {
        "subject": {
            "object_type": "BGP_ROUTE",
            "identity": {
                "device": "CE",
                "vrf": "default",
                "afi_safi": "ipv4",
                "table": "loc_rib",
                "prefix": PREFIX,
            },
        },
        "scope": {"device": "CE"},
    }
    return VerificationPlanProposal.model_validate(
        {
            "goal_id": "goal",
            "claims": [
                {
                    "role": "DECISIVE",
                    "relevance": "The route is present in the Loc-RIB.",
                    "claim": {
                        "predicate": "EXISTS",
                        **base,
                        "polarity": "POSITIVE",
                    },
                },
                {
                    "role": "DECISIVE",
                    "relevance": "The route is absent from the Loc-RIB.",
                    "claim": {
                        "predicate": "EXISTS",
                        **base,
                        "polarity": "NEGATIVE",
                    },
                },
            ],
        }
    )


async def test_two_decisive_claims_must_both_be_final_before_the_goal_is_answered() -> None:
    r"""T04：一条决定性命题出结果，不等于多 Claim Goal 已回答。

    先用真实 Runtime 产出第一条 Finding，再断言 Host 仍然认为 Goal 未回答；
    两条都终局裁决后才算回答。旧实现在第一步就会返回 True。
    """
    host, _, _, _, interpreter, assignment, _ = setup([two_claim_plan()])
    host.begin(assignment)
    seed = FakeReadGateway({("CE", READ_BGP_ROUTE): payload(present=True)})
    request = ReadRequest(
        request_id="seed",
        case_id="case",
        device="CE",
        operation=READ_BGP_ROUTE,
        scope=READ_SCOPE,
        args={"prefix": PREFIX},
    )
    for record in interpreter.interpret(request, await seed.read(request)):
        host.runtime.ledger.append_once(record)

    admission = host.admit(assignment, two_claim_plan())
    assert len(admission.accepted) == 2
    # 两条 DECISIVE 都登记为必需；顺序不影响集合语义。
    assert host.required_claim_ids(assignment) == {item.claim_id for item in admission.accepted}

    first = host.verify(assignment, admission.accepted[0])
    assert first.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE}
    assert host.goal_answered(assignment, (first,)) is False

    second = host.verify(assignment, admission.accepted[1])
    assert second.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE}
    assert host.goal_answered(assignment, (first, second)) is True


async def test_an_unknown_finding_does_not_complete_the_goal() -> None:
    r"""`UNKNOWN` 是“没查清”，不能拿来关闭 Goal。"""
    host, _, _, _, _, assignment, _ = setup([proposal()])
    host.begin(assignment)
    admission = host.admit(assignment, proposal())
    (item,) = admission.accepted
    finding = host.verify(assignment, item)

    assert finding.assertion_truth is TruthValue.UNKNOWN
    assert host.goal_answered(assignment, (finding,)) is False


async def test_only_decisive_claims_are_required() -> None:
    r"""`DEPENDENCY` / `AUXILIARY` 是支撑材料：它们出结果不构成“已回答”。"""
    plan = VerificationPlanProposal.model_validate(
        {
            "goal_id": "goal",
            "claims": [
                {
                    "role": "AUXILIARY",
                    "relevance": "Context only.",
                    "claim": {
                        "predicate": "EXISTS",
                        "subject": {
                            "object_type": "BGP_ROUTE",
                            "identity": {
                                "device": "CE",
                                "vrf": "default",
                                "afi_safi": "ipv4",
                                "table": "loc_rib",
                                "prefix": PREFIX,
                            },
                        },
                        "scope": {"device": "CE"},
                    },
                }
            ],
        }
    )
    host, _, _, _, _, assignment, _ = setup([plan])
    host.begin(assignment)
    admission = host.admit(assignment, plan)

    assert len(admission.accepted) == 1
    assert host.required_claim_ids(assignment) == frozenset()
    assert host.goal_answered(assignment, ()) is False
