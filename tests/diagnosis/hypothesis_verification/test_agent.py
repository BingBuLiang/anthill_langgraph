from asyncio import CancelledError
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import issue_verification_assignment
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.enums import BudgetResource, NegativeProofStatus, TruthValue
from anthill.contracts.errors import PermissionDenied
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.goals import (
    DiscoverBindingAction,
    EvaluateAction,
    GoalResolutionStatus,
    VerificationGoal,
    VerificationTurnProposal,
)
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.diagnosis.hypothesis_verification import (
    FakeVerificationPlanner,
    HypothesisVerificationAgent,
)
from anthill.diagnosis.hypothesis_verification.tool import VerificationWork, VerifyHypothesisTool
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


@pytest.mark.asyncio
async def test_cleanup_preserves_interruption_and_attempts_both_closes():
    host = Mock()
    host.close.side_effect = ValueError("host close")
    close_evidence = Mock(side_effect=RuntimeError("evidence close"))
    agent = HypothesisVerificationAgent(
        planner=Mock(), host=host, gateway=Mock(), interpreter=Mock(),
        close_evidence=close_evidence,
    )
    original = AssertionError("planner failure")
    agent._run = AsyncMock(side_effect=original)
    assignment = Mock()

    with pytest.raises(AssertionError) as caught:
        await agent.run(assignment)

    assert caught.value is original
    assert len(original.__notes__) == 2
    close_evidence.assert_called_once_with()
    host.close.assert_called_once_with(assignment)
    host.receive_report.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_failure_propagates_after_success_and_closes_host():
    host = Mock()
    close_evidence = Mock(side_effect=RuntimeError("evidence close"))
    agent = HypothesisVerificationAgent(
        planner=Mock(), host=host, gateway=Mock(), interpreter=Mock(),
        close_evidence=close_evidence,
    )
    agent._run = AsyncMock(return_value=Mock())
    assignment = Mock()

    with pytest.raises(RuntimeError, match="evidence close"):
        await agent.run(assignment)

    host.close.assert_called_once_with(assignment)
    host.receive_report.assert_not_called()


@pytest.mark.asyncio
async def test_cancellation_closes_resources_and_records_interruption():
    host = Mock()
    close_evidence = Mock()
    agent = HypothesisVerificationAgent(
        planner=Mock(), host=host, gateway=Mock(), interpreter=Mock(),
        close_evidence=close_evidence,
    )
    cancellation = CancelledError("cancelled")
    agent._run = AsyncMock(side_effect=cancellation)
    assignment = Mock()
    commit = Mock()
    started = Mock()
    tool = VerifyHypothesisTool(lambda _: VerificationWork(assignment, agent, commit, started))

    with pytest.raises(CancelledError) as caught:
        await tool(Mock())
    assert caught.value is cancellation
    started.assert_called_once_with()
    close_evidence.assert_called_once_with()
    host.close.assert_called_once_with(assignment)
    host.receive_report.assert_not_called()
    commit.assert_called_once_with(None, "CancelledError")


@pytest.mark.asyncio
@pytest.mark.parametrize("commit_fails", [False, True])
async def test_interruption_commit_preserves_worker_exception(commit_fails):
    original = AssertionError("worker failed")
    worker = Mock()
    worker.run = AsyncMock(side_effect=original)
    commit_error = OSError("checkpoint unavailable")
    commit = Mock(side_effect=commit_error if commit_fails else None)
    assignment = Mock()
    tool = VerifyHypothesisTool(lambda _: VerificationWork(assignment, worker, commit))

    with pytest.raises(OSError if commit_fails else AssertionError) as caught:
        await tool(Mock())

    assert caught.value is (commit_error if commit_fails else original)
    if commit_fails:
        assert caught.value.__cause__ is original
        assert "Failed to persist" in caught.value.__notes__[0]
    commit.assert_called_once_with(None, "AssertionError")


@pytest.mark.asyncio
async def test_report_commit_failure_propagates_without_interruption_commit():
    worker = Mock()
    report = Mock()
    worker.run = AsyncMock(return_value=report)
    commit = Mock(side_effect=OSError("report transaction failed"))
    tool = VerifyHypothesisTool(lambda _: VerificationWork(Mock(), worker, commit))

    with pytest.raises(OSError, match="report transaction failed"):
        await tool(Mock())
    commit.assert_called_once_with(report, None)


def proposal(*, prefix: str = PREFIX, device: str = "CE") -> VerificationTurnProposal:
    return VerificationTurnProposal.model_validate(
        {"action": {
            "kind": "EVALUATE",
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
        }}
    )


def evaluation(turn: VerificationTurnProposal) -> EvaluateAction:
    assert isinstance(turn.action, EvaluateAction)
    return turn.action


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
    goal_id="goal",
    retry_rejected_claims=False,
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
            "goal_id": goal_id,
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
        retry_rejected_claims=retry_rejected_claims,
    )
    return host, agent, adapter, store, interpreter, assignment, observations


@pytest.mark.parametrize("corrected", [False, True])
async def test_invalid_claim_may_be_corrected_but_repetition_stops(corrected) -> None:
    invalid = proposal(prefix="10.10.10.10/24")
    assert isinstance(invalid.action, EvaluateAction)
    reworded = VerificationTurnProposal(action=EvaluateAction(kind="EVALUATE", claims=[
        invalid.action.claims[0].model_copy(
            update={"relevance": "Check the reported route again."},
        ),
    ]))
    next_plan = proposal() if corrected else reworded
    host, agent, adapter, _, _, assignment, _ = setup(
        [invalid, next_plan, proposal()], response=payload(),
        retry_rejected_claims=True,
    )

    report = await host.delegate(assignment.assignment_ref, agent)

    assert report.rounds == 2
    if corrected:
        assert report.stop_reason == "GOAL_ANSWERED"
        assert len(adapter.calls) == 1
    else:
        assert report.stop_reason == "CLAIMS_REJECTED"
        assert any("INVALID_CLAIM" in gap for gap in report.unresolved_conditions)
        assert not report.obligations
        assert not adapter.calls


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
    discovery = VerificationTurnProposal(action=DiscoverBindingAction(
        kind="DISCOVER_BINDING", token="Read the approved target",
    ))
    host, agent, adapter, _, _, _, _ = setup(
        [discovery],
        discovery=approved,
        response=payload(present=True),
    )

    report = await host.delegate("assignment", agent)

    assert len(adapter.calls) == int(approved)
    assert report.stop_reason == ("PLANNER_EXHAUSTED" if approved else "DISCOVERY_UNAVAILABLE")
    assert ("DISCOVERY_UNAVAILABLE" in report.unresolved_conditions) is not approved
    assert not report.finding_refs


async def test_discovery_keeps_the_current_assignment_obligation() -> None:
    host, _, _, _, _, assignment, _ = setup([], discovery=True)
    host.begin(assignment)
    try:
        turn = proposal()
        assert isinstance(turn.action, EvaluateAction)
        host.admit(assignment, turn.action)
        before = host.obligations(assignment)
        assert len(before) == 1
        request, issue = host.discover_binding(assignment, DiscoverBindingAction(
            kind="DISCOVER_BINDING", token="Read the approved target",
        ))
        assert request is not None and issue is None
        assert host.obligations(assignment) == before
        assert not host.read_claims(assignment, request)
        assert host.refresh(assignment).accepted
        assert host.obligations(assignment) == before
    finally:
        host.close(assignment)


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


def two_claim_plan() -> VerificationTurnProposal:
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
    return VerificationTurnProposal.model_validate(
        {"action": {
            "kind": "EVALUATE",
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
        }}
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

    admission = host.admit(assignment, evaluation(two_claim_plan()))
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
    admission = host.admit(assignment, evaluation(proposal()))
    (item,) = admission.accepted
    finding = host.verify(assignment, item)

    assert finding.assertion_truth is TruthValue.UNKNOWN
    assert host.goal_answered(assignment, (finding,)) is False


async def test_only_decisive_claims_are_required() -> None:
    r"""`DEPENDENCY` / `AUXILIARY` 是支撑材料：它们出结果不构成“已回答”。"""
    plan = VerificationTurnProposal.model_validate(
        {"action": {
            "kind": "EVALUATE",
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
        }}
    )
    host, _, _, _, _, assignment, _ = setup([plan])
    host.begin(assignment)
    admission = host.admit(assignment, evaluation(plan))

    assert len(admission.accepted) == 1
    assert host.required_claim_ids(assignment) == frozenset()
    assert host.goal_answered(assignment, ()) is False


async def test_model_planner_repairs_references_and_recovers_authorized_timeout() -> None:
    from typing import cast

    from pydantic import BaseModel

    from anthill.case.context_pack import ContextPack
    from anthill.contracts.enums import ObservationStatus
    from anthill.contracts.goals import ObligationStatus
    from anthill.diagnosis.hypothesis_verification.planner import ModelVerificationPlanner
    from anthill.network.adapters.fake import FakeResponse

    class FirstReadTimesOut(FakeReadGateway):
        async def read(self, request):
            key = (request.device, request.operation)
            self._responses[key] = (
                FakeResponse(status=ObservationStatus.TIMED_OUT, error_code="TIMEOUT")
                if not self.calls else payload(present=True)
            )
            return await super().read(request)

    host, _, _, _, interpreter, assignment, observations = setup([])
    adapter = FirstReadTimesOut({})
    progress_history = []
    recorded = []

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            assert isinstance(payload, dict)
            inputs = payload
            assert role == "diagnosis.verifier"
            assert "For this experiment" not in instructions
            capabilities = {
                entry["predicate"]: entry for entry in inputs["verification_capabilities"]
            }
            assert set(capabilities) == {
                "EXISTS", "EQUALS", "POLICY_EVALUATES_TO", "IN_SET", "RELATION_EXISTS", "COMPARE",
            }
            # Pilot-B：EXISTS 现在注册两个对象类型（BGP_ROUTE 与 IP_ROUTE），各自申报
            # 自己的只读操作；本测试批复只授予 READ_BGP_ROUTE（尚无 READ_IP_ROUTE 能力）。
            exists_entries = [
                entry for entry in inputs["verification_capabilities"]
                if entry["predicate"] == "EXISTS"
            ]
            assert {entry["object_type"] for entry in exists_entries} == {
                "BGP_ROUTE", "IP_ROUTE",
            }
            assert {
                entry["object_type"]: entry["authorized_operations"]
                for entry in exists_entries
            } == {"BGP_ROUTE": [READ_BGP_ROUTE], "IP_ROUTE": []}
            assert capabilities["POLICY_EVALUATES_TO"]["checker_installed"]
            assert not capabilities["POLICY_EVALUATES_TO"]["authorized_operations"]
            progress = inputs["progress"]
            progress_history.append(progress)
            raw = proposal().model_dump(mode="json")
            if len(progress_history) == 1:
                raw["action"]["claims"][0]["addresses_refs"] = ["forged-finding"]
                proposal_template = proposal().model_dump(mode="json")["action"]["claims"][0]
                for status in ("WAIVED", "DISCHARGED"):
                    raw["action"]["claims"].append({**proposal_template, "status": status})
                invalid_claim = proposal_template["claim"]
                raw["action"]["claims"].append({
                    **proposal_template, "claim": {**invalid_claim, "args": {"selection": "bad"}},
                })
                raw["action"]["claims"].append({
                    **proposal_template, "claim": {**invalid_claim, "predicate": "SET_CONTAINS"},
                })
                with pytest.raises(ValueError):
                    schema.model_validate(raw)
                return schema.model_validate({
                    "action": {**raw["action"], "claims": raw["action"]["claims"][:1]},
                })
            elif len(progress_history) == 2:
                assert progress.reference_issues[0].invalid_refs == ("forged-finding",)
            else:
                (blocked,) = progress.obligations
                assert blocked.status is ObligationStatus.BLOCKED
                assert any(event.reason_code == "TIMEOUT" for event in blocked.transitions)
                raw = {"action": {
                    "kind": "RETRY_OBLIGATION", "obligation_refs": [blocked.obligation_id],
                }}
            return schema.model_validate(raw)

    context = Mock(spec=ContextPack)
    context.model_dump.return_value = {}
    planner = ModelVerificationPlanner(
        Model(), assignment, host.runtime, cast(ContextPack, context),
        record=lambda event, value: recorded.append((event, value)),
    )
    agent = HypothesisVerificationAgent(
        planner=planner,
        host=host,
        gateway=GatekeepingReadGateway(
            adapter, case=host.case, capabilities=host.runtime.resolver.capabilities,
            observations=observations, permissions=host.permissions,
        ),
        interpreter=interpreter,
        retry_rejected_claims=True,
    )
    report = await host.delegate(assignment.assignment_ref, agent)

    assert report.status is GoalResolutionStatus.ANSWERED
    assert len(recorded) == 3
    assert host.budget.used[BudgetResource.NETWORK_READ] == 2
    assert [obs.status for obs in observations.all_for_case("case")] == [
        ObservationStatus.TIMED_OUT, ObservationStatus.SUCCEEDED,
    ]
    (completed,) = report.obligations
    assert completed.obligation_id == progress_history[-1].obligations[0].obligation_id
    assert completed.finding_ref in report.current_finding_refs
    assert completed.status is ObligationStatus.DISCHARGED
    assert {"ADMITTED", "TIMEOUT", "RETRY_STARTED", "CURRENT_FINDING"} <= {
        event.reason_code for event in completed.transitions
    }
    assert not report.unresolved_conditions


async def test_obligation_dependencies_require_current_true_and_survive_plan_omission() -> None:
    from anthill.contracts.goals import ObligationStatus
    from anthill.evidence.ledger import InvalidationKind

    plan = two_claim_plan()
    assert isinstance(plan.action, EvaluateAction)
    initial, downstream = plan.action.claims
    host, _, _, _, interpreter, assignment, _ = setup([])
    host.begin(assignment)

    bad = downstream.model_copy(update={"requires_true": ("forged-obligation",)})
    rejected = host.admit(assignment, EvaluateAction(kind="EVALUATE", claims=[bad]))
    assert not rejected.accepted
    assert rejected.rejected[0].reference_issue is not None
    assert rejected.rejected[0].reference_issue.invalid_refs == ("forged-obligation",)

    first_plan = EvaluateAction(kind="EVALUATE", claims=[initial])
    (first,) = host.admit(assignment, first_plan).accepted
    (predecessor,) = host.obligations(assignment)
    downstream = downstream.model_copy(update={"requires_true": (predecessor.obligation_id,)})
    second_plan = EvaluateAction(kind="EVALUATE", claims=[downstream])
    (dependent,) = host.admit(assignment, second_plan).accepted
    assert not host.ready_to_verify(assignment, dependent)
    assert any(item.reason_code == "DEPENDENCY_PENDING" for item in host.obligations(assignment))

    request = ReadRequest(
        request_id="absent", case_id="case", device="CE", operation=READ_BGP_ROUTE,
        scope=READ_SCOPE, args={"prefix": PREFIX},
    )
    seed = FakeReadGateway({("CE", READ_BGP_ROUTE): payload()})
    observation = await seed.read(request)
    (witness,) = interpreter.interpret(request, observation)
    host.record_observation(observation, (witness,))
    (first,) = host.admit(assignment, first_plan).accepted
    negative = host.verify(assignment, first)
    assert negative.assertion_truth is TruthValue.FALSE
    assert not host.ready_to_verify(assignment, dependent)
    with pytest.raises(PermissionDenied, match="OBLIGATION_NOT_READY"):
        host.verify(assignment, dependent)
    assert not host.goal_answered(assignment, (negative,))
    states = {item.claim_id: item for item in host.obligations(assignment)}
    assert len(states) == 2
    assert states[first.claim_id].obligation_id == predecessor.obligation_id
    assert states[first.claim_id].status is ObligationStatus.DISCHARGED
    assert states[dependent.claim_id].reason_code == "DEPENDENCY_NOT_TRUE"
    assert states[dependent.claim_id].transitions[-1].basis_ref == negative.finding_id
    assert host.verify(assignment, first) == negative
    assert host.remaining_budget(assignment)["VERIFY_STEP"] == 4

    host.runtime.ledger.mark_invalid(
        witness.evidence_id, "fixture corrected", kind=InvalidationKind.RELIABILITY,
    )
    positive_request = request.model_copy(update={"request_id": "present"})
    positive_seed = FakeReadGateway({("CE", READ_BGP_ROUTE): payload(present=True)})
    observation = await positive_seed.read(positive_request)
    host.record_observation(observation, interpreter.interpret(positive_request, observation))
    (first,) = host.admit(assignment, first_plan).accepted
    positive = host.verify(assignment, first)
    (dependent,) = host.admit(assignment, second_plan).accepted
    assert host.ready_to_verify(assignment, dependent)
    downstream_result = host.verify(assignment, dependent)
    assert downstream_result.assertion_truth is TruthValue.FALSE
    assert host.goal_answered(assignment, (positive, downstream_result))
    assert any(
        event.reason_code == "DEPENDENCY_SATISFIED"
        for item in host.obligations(assignment) if item.claim_id == dependent.claim_id
        for event in item.transitions
    )

    host.revise_scope(host.active_scope.model_copy(update={"revision": 2}))
    states = {item.claim_id: item for item in host.obligations(assignment)}
    assert states[first.claim_id].status is ObligationStatus.INVALIDATED
    with pytest.raises(PermissionDenied, match="ASSIGNMENT_REVOKED"):
        host.goal_answered(assignment, (positive, downstream_result))


def test_same_atomic_claim_has_a_separate_obligation_under_another_goal() -> None:
    first_host, _, _, _, _, first_assignment, _ = setup([])
    second_host, _, _, _, _, second_assignment, _ = setup([], goal_id="second-goal")
    for host, assignment in ((first_host, first_assignment), (second_host, second_assignment)):
        host.begin(assignment)
        plan = proposal()
        host.admit(assignment, evaluation(plan))
        host.admit(assignment, evaluation(plan))
    (first,) = first_host.obligations(first_assignment)
    (second,) = second_host.obligations(second_assignment)
    assert first.claim_id == second.claim_id
    assert first.obligation_id != second.obligation_id
    assert len(first.transitions) == len(second.transitions) == 1


async def test_physical_read_can_repeat_after_trusted_epoch_change() -> None:
    host, _, adapter, _, _, assignment, _ = setup([])
    host.begin(assignment)
    plan = proposal()
    admission = host.admit(assignment, evaluation(plan))
    request, reason = host.next_authorized_read(assignment, admission.accepted)
    assert request is not None, reason
    assert request.scope.afi_safi == "ipv4"
    host.finish_read(assignment, request, await adapter.read(request))
    duplicate, reason = host.next_authorized_read(assignment, admission.accepted)
    assert duplicate is None and reason == "REPEATED_READ"

    host.evaluation_for = lambda _: CONTEXT.model_copy(update={"state_epoch": "S2"})
    revised = host.refresh(assignment)
    next_request, reason = host.next_authorized_read(assignment, revised.accepted)
    assert next_request is not None, reason
    assert next_request.request_id != request.request_id
    assert next_request.args == request.args
    assert host.remaining_budget(assignment)["NETWORK_READ"] == 3


async def test_identical_plan_with_no_executable_read_stops_with_open_obligation() -> None:
    host, agent, adapter, _, _, assignment, _ = setup(
        [proposal() for _ in range(10)], response=payload(complete=False),
        retry_rejected_claims=True,
    )
    report = await host.delegate(assignment.assignment_ref, agent)

    assert report.rounds == 3
    assert len(adapter.calls) == 1
    assert report.obligations
    assert "Planner repeated a plan with no executable next read." in report.unresolved_conditions
    assert report.stop_reason != "GOAL_ANSWERED"
