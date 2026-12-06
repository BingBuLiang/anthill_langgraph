"""Unit tests for SDO-P4-A.1: Open Verification Goal and Dual-path Admission."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import TypeVar

import pytest
from pydantic import BaseModel, ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import (
    issue_verification_assignment,
)
from anthill.case.orchestration.verification_host import VerificationHost, goal_is_answered
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord, DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.contracts.context_pack import (
    ContextEpochs,
)
from anthill.contracts.enums import (
    BudgetResource,
    CaseStatus,
)
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.goals import (
    AssessmentPremise,
    AssessmentRecord,
    EvaluateAction,
    GoalResolutionStatus,
    VerificationGoal,
    VerificationGoalProposal,
    VerificationPurpose,
    VerificationTurnProposal,
)
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.diagnosis.hypothesis_verification.agent import HypothesisVerificationAgent
from anthill.diagnosis.hypothesis_verification.planner import (
    FakeVerificationPlanner,
    ModelVerificationPlanner,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.capabilities import containerlab_capabilities
from anthill.verification.checkers.runtime import VerificationRuntime
from anthill.verification.predicates import build_first_registry
from anthill.verification.requirements import EvidenceRequirementResolver

TModel = TypeVar("TModel", bound=BaseModel)
NOW = datetime(2026, 11, 27, tzinfo=UTC)


def _case_and_scope(case_id: str = "case:p4a1") -> tuple[CaseRecord, InvestigationScope]:
    task = TaskContract(
        question="Does CE-ISP MTU mismatch cause OSPF ExStart?",
        goal=DiagnosisGoal(
            symptoms=(
                ReportedSymptom(
                    symptom_id="sym-1",
                    description="OSPF ExStart between CE and ISP",
                    object_hints=("CE", "ISP"),
                ),
            )
        ),
        readable_devices=frozenset({"CE", "ISP"}),
        allowed_operations=frozenset({"READ_BGP_ROUTE", "READ_CLI"}),
    )
    case = CaseRecord(
        case_id=case_id,
        status=CaseStatus.RUNNING,
        task=task,
    )
    scope = InvestigationScope(
        scope_id=f"scope:{case_id}",
        case_id=case_id,
        targets=(
            InvestigationTarget(device="CE"),
            InvestigationTarget(device="ISP"),
        ),
        protocol_domains=frozenset({"ospf", "bgp"}),
        revision=0,
    )
    return case, scope


def _open_goal(case_id: str = "case:p4a1", scope_id: str = "scope:case:p4a1") -> VerificationGoal:
    return VerificationGoal(
        goal_id="goal:open-1",
        case_id=case_id,
        diagnosis_revision=0,
        question="Whether CE and ISP interface MTU mismatch causes OSPF ExStart?",
        purpose=VerificationPurpose.CONFIRM_MECHANISM,
        requested_scope_ref=scope_id,
        evaluation_context_ref=f"eval:{case_id}",
        hypothesis_refs=("h-mtu",),
        critical_unknown_refs=(),
        expected_decision_impact="Determine whether MTU mismatch holds on CE-ISP link.",
    )


def _host_env(
    *,
    case: CaseRecord,
    scope: InvestigationScope,
    goal: VerificationGoal,
    requested_operations: tuple[str, ...] = (),
    checker_ids: Collection[str] | None = None,
    has_span=None,
    available_knowledge_refs=None,
    available_interpretation_refs=None,
    grounded_interpretation_refs=None,
    collaborative=False,
    active_scope=None,
) -> tuple[VerificationHost, object, BudgetLedger, ReadPermissionPolicy]:
    caps = containerlab_capabilities()
    predicates = build_first_registry()
    resolver = EvidenceRequirementResolver(caps, predicates=predicates)
    ledger = InMemoryEvidenceLedger()
    from anthill.verification.checkers.runtime import MemoryFindingStore

    store = MemoryFindingStore()
    runtime = VerificationRuntime(
        resolver=resolver,
        ledger=ledger,
        store=store,
        parser_versions=frozenset({"containerlab-frr-v1"}),
        **({"checkers": checker_ids} if checker_ids is not None else {}),
    )
    budget = BudgetLedger(
        {
            BudgetResource.VERIFY_STEP: 5,
            BudgetResource.NETWORK_READ: 5,
            BudgetResource.LLM_CALL: 5,
            BudgetResource.EVIDENCE_ACCESS: 5,
        }
    )
    perms = ReadPermissionPolicy(
        set(case.task.allowed_operations), set(case.task.denied_operations)
    )
    assignment = issue_verification_assignment(
        goal=goal,
        case=case,
        requested_scope=scope,
        active_scope=active_scope or scope,
        granted_scope=scope,
        requested_operations=requested_operations,
        host_authorized_operations=case.task.allowed_operations,
        installed_operations=caps.operations,
        observation_operations=case.task.allowed_operations if collaborative else (),
        allow_decisive_claims=not collaborative,
        allow_normalized_config=collaborative,
        case_budget=budget,
        quotas={BudgetResource.VERIFY_STEP: 3, BudgetResource.NETWORK_READ: 3},
        assignment_ref="assign:1",
        authorization_ref="auth:1",
        budget_lease_ref="lease:1",
        now=NOW,
        deadline=NOW + timedelta(minutes=5),
        wall_time_seconds=300,
    )
    host = VerificationHost(
        case=case,
        active_scope=active_scope or scope,
        diagnosis_revision=0,
        assignments={assignment.assignment_ref: assignment},
        budget=budget,
        permissions=perms,
        runtime=runtime,
        evaluation_for=lambda _: EvaluationContext(
            config_epoch="cfg:1", state_epoch="st:1", checker_model_version="bgp-route-v1"
        ),
        now=lambda: NOW + timedelta(seconds=1),
        has_span=has_span,
        available_knowledge_refs=available_knowledge_refs,
        available_interpretation_refs=available_interpretation_refs,
        grounded_interpretation_refs=grounded_interpretation_refs,
    )
    return host, assignment, budget, perms


# --------------------------------------------------------------------------- #
# A. Goal & Assignment
# --------------------------------------------------------------------------- #


def test_open_goal_without_cu_and_without_requested_operation() -> None:
    case, scope = _case_and_scope()
    goal = _open_goal(case.case_id, scope.scope_id)
    assert goal.critical_unknown_refs == ()
    assert goal.hypothesis_refs == ("h-mtu",)

    call = VerificationGoalProposal(
        question=goal.question,
        purpose="CONFIRM_MECHANISM",
        hypothesis_refs=["h-mtu"],
        requested_operation=None,
        targets=[{"device": "CE"}],
    )
    assert call.requested_operation is None

    host, assignment, _, _ = _host_env(
        case=case, scope=scope, goal=goal, requested_operations=()
    )
    assert assignment.allowed_operations == frozenset()
    assert assignment.granted_scope.devices == frozenset({"CE", "ISP"})
    assert assignment.budget.quotas


# --------------------------------------------------------------------------- #
# B. Dual-path Contract & StrictModel Isolation
# --------------------------------------------------------------------------- #


def test_assessment_premise_forbids_authority_fields() -> None:
    for forbidden in (
        {"authority": "runtime"},
        {"producer_ref": "checker:x"},
        {"case_id": "case:other"},
        {"truth_value": "TRUE"},
        {"overall_assessment": "SUPPORTED"},
        {"conclude_eligible": True},
    ):
        with pytest.raises(ValidationError):
            AssessmentPremise.model_validate(
                {
                    "statement": "CE eth0 MTU is 1500.",
                    "assessment": "SUPPORTED",
                    "span_refs": ["span:1"],
                    "explanation": "Observed.",
                    **forbidden,
                }
            )


# --------------------------------------------------------------------------- #
# C. Assessment References & Field Evidence Grounding
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("reference_field", ["finding_refs", "basis_refs"])
@pytest.mark.parametrize("current", [True, False])
def test_delivered_finding_reference_requires_current_finding(reference_field, current):
    from anthill.contracts.claims import AtomicClaim

    case, scope = _case_and_scope()
    host, assignment, _, _ = _host_env(
        case=case, scope=scope, goal=_open_goal(case.case_id, scope.scope_id),
    )
    claim = AtomicClaim.model_validate({
        "predicate": "EXISTS",
        "subject": {"object_type": "BGP_PEER", "identity": {
            "device": "CE", "peer": "192.0.2.1", "vrf": "default",
        }},
        "scope": {"device": "CE"},
    })
    host.set_assessment_context(
        available_finding_ids=lambda: {"finding:current"} if current else set(),
        delivered_finding_claims=lambda: {"finding:current": claim},
        finding_check=lambda _: True,
    )
    host.begin(assignment)
    try:
        result = host.admit(assignment, EvaluateAction.model_validate({
            "kind": "EVALUATE",
            "assessments": [{
                "statement": "The CE peer exists.", "assessment": "SUPPORTED",
                reference_field: ["finding:current"],
                "finding_claim": claim.model_dump(mode="json"),
                "explanation": "The delivered Finding supports the peer.",
            }],
        }))
        if current:
            [record] = result.accepted_assessments
            assert record.proposal.finding_refs == ("finding:current",)
            assert record.proposal.basis_refs == ()
            assert not result.rejected_assessments
        else:
            assert not result.accepted_assessments
            assert result.rejected_assessments[0].code == "INVALID_FINDING_REFERENCE"
    finally:
        host.close(assignment)


@pytest.mark.parametrize("delivery_callback", [None, dict])
def test_current_finding_must_also_be_delivered_to_the_verifier(delivery_callback):
    case, scope = _case_and_scope()
    host, assignment, _, _ = _host_env(
        case=case, scope=scope, goal=_open_goal(case.case_id, scope.scope_id),
    )
    host.set_assessment_context(
        available_finding_ids=lambda: {"finding:current"},
        delivered_finding_claims=delivery_callback,
    )
    host.begin(assignment)
    try:
        admission = host.admit(assignment, EvaluateAction.model_validate({
            "kind": "EVALUATE",
            "assessments": [{
                "statement": "CE eth0 has MTU 1500.",
                "assessment": "SUPPORTED",
                "finding_refs": ["finding:current"],
                "explanation": "The assertion would need a delivered Finding.",
            }],
        }))
        assert not admission.accepted_assessments
        [issue] = admission.rejected_assessments
        assert issue.code == "FINDING_NOT_DELIVERED"
        assert issue.reference_issue.invalid_refs == ("finding:current",)
    finally:
        host.close(assignment)


@pytest.mark.parametrize("causal", [False, True])
@pytest.mark.parametrize("status", ["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"])
def test_compact_answer_uses_bound_proposition_for_simple_and_causal_goals(causal, status):
    case, scope = _case_and_scope()
    goal = _open_goal(case.case_id, scope.scope_id)
    if not causal:
        goal = goal.model_copy(update={
            "question": "Do the two interface values match?",
            "assessment_scope": "The two interfaces under investigation",
        })
    host, assignment, _, _ = _host_env(case=case, scope=scope, goal=goal)
    host.set_assessment_context(assessment_window=lambda _: "span:verified")
    host.begin(assignment)
    try:
        result = host.admit(assignment, EvaluateAction.model_validate({
            "kind": "EVALUATE",
            "assessments": [{
                "assessment": status, "basis_refs": ["actual-receipt"],
                "explanation": "Both current windows show 1500.",
            }],
        }))
        [record] = result.accepted_assessments
        assert record.direct_goal_answer
        assert record.proposal.statement == goal.question
        assert record.proposal.span_refs == ("span:verified",)
        assert record.proposal.basis_refs == ()
        assert record.proposal.assessment == status
        assert record.proposal.causal_scope == goal.causal_scope
    finally:
        host.close(assignment)


@pytest.mark.parametrize("direct", [False, True])
def test_window_relation_is_normalized_to_the_admitted_span(direct):
    case, scope = _case_and_scope()
    goal = _open_goal(case.case_id, scope.scope_id)
    host, assignment, _, _ = _host_env(case=case, scope=scope, goal=goal)

    def window(ref):
        if ref != "receipt:delivered":
            raise ContractViolation("ASSESSMENT_WINDOW_NOT_DELIVERED")
        return "span:verified"

    host.set_assessment_context(assessment_window=window)
    host.begin(assignment)
    try:
        def submit(ref):
            proposal = {
                "assessment": "SUPPORTED", "basis_refs": [ref],
                "basis_relations": [{"source_ref": ref, "relation": "WEAKENS",
                                     "explanation": "This observation limits the conclusion."}],
                "explanation": "The delivered observation is relevant.",
            }
            if not direct:
                proposal["statement"] = "A local observation."
            return host.admit(assignment, EvaluateAction.model_validate({
                "kind": "EVALUATE", "assessments": [proposal],
            }))
        admitted = submit("receipt:delivered").accepted_assessments[0]
        assert admitted.proposal.span_refs == ("span:verified",)
        assert admitted.proposal.basis_relations[0].source_ref == "span:verified"
        assert submit("receipt:foreign").rejected_assessments[0].code == "ASSESSMENT_WINDOW_NOT_DELIVERED"
    finally:
        host.close(assignment)


def test_explicit_causal_link_admission_and_authority():
    case, scope = _case_and_scope()
    goal = _open_goal(case.case_id, scope.scope_id)
    host, assignment, _, _ = _host_env(case=case, scope=scope, goal=goal,
                                        has_span=lambda ref: ref == "span:valid")
    host.set_assessment_context(span_basis=lambda ref: ref == "span:valid")
    host.begin(assignment)
    try:
        proposal = {
            "statement": "MTU mismatch causes ExStart", "assessment": "SUPPORTED",
            "addresses_refs": ["h-mtu"], "span_refs": ["span:valid"],
            "explanation": "Observed mismatch", "hypothesis_relations": [{
                "hypothesis_ref": "h-mtu", "relation": "SUPPORTS", "explanation": "mismatch supports hypothesis",
            }], "causal_link": {
                "source_ref": "h-mtu", "target_ref": "sym-1", "mechanism": "MTU mismatch blocks adjacency",
                "basis_relations": [{"source_ref": "span:valid", "relation": "SUPPORTS", "explanation": "Mismatch observed"}],
            },
        }
        def submit(item):
            return host.admit(assignment, EvaluateAction.model_validate({"kind": "EVALUATE", "assessments": [item]}))
        record = submit(proposal).accepted_assessments[0]
        restored = AssessmentRecord.model_validate_json(record.model_dump_json())
        assert restored.proposal.causal_link.mechanism == "MTU mismatch blocks adjacency"
        assert restored.proposal.hypothesis_relations[0].relation == "SUPPORTS"
        for field, value, expected in (("source_ref", "h-other", "INVALID_CAUSAL_ENDPOINT"),
                                       ("target_ref", "sym-foreign", "INVALID_CAUSAL_ENDPOINT")):
            item = {**proposal, "statement": f"invalid {field}", "causal_link": {**proposal["causal_link"], field: value}}
            assert submit(item).rejected_assessments[0].code == expected
        item = {**proposal, "causal_link": {**proposal["causal_link"], "basis_relations": [
            {"source_ref": "span:foreign", "relation": "SUPPORTS", "explanation": "forged"}]}}
        assert submit(item).rejected_assessments[0].code == "INVALID_CAUSAL_BASIS_SOURCE"
    finally:
        host.close(assignment)


@pytest.mark.parametrize("basis", [None, False, True])
def test_causal_span_requires_positive_field_basis_validation(basis):
    case, scope = _case_and_scope()
    host, assignment, _, _ = _host_env(
        case=case, scope=scope, goal=_open_goal(case.case_id, scope.scope_id),
        has_span=lambda ref: ref == "span:valid",
    )
    if basis is not None:
        host.set_assessment_context(span_basis=lambda ref: basis)
    host.begin(assignment)
    try:
        action = EvaluateAction.model_validate({"kind": "EVALUATE", "assessments": [{
            "statement": "cause", "assessment": "SUPPORTED", "addresses_refs": ["h-mtu"],
            "span_refs": ["span:valid"], "explanation": "observed", "causal_link": {
                "source_ref": "h-mtu", "target_ref": "sym-1", "mechanism": "mismatch",
                "basis_relations": [{"source_ref": "span:valid", "relation": "SUPPORTS", "explanation": "observed"}],
            },
        }]})
        result = host.admit(assignment, action)
        if basis is True:
            assert len(result.accepted_assessments) == 1
        else:
            assert not result.accepted_assessments
            assert result.rejected_assessments[0].code == "CAUSAL_SUPPORT_REQUIRED"
    finally:
        host.close(assignment)


def test_causal_link_requires_assignment_authority():
    case, scope = _case_and_scope()
    host, assignment, _, _ = _host_env(case=case, scope=scope, goal=_open_goal(),
                                        has_span=lambda ref: ref == "span:valid", collaborative=True)
    host.begin(assignment)
    try:
        action = EvaluateAction.model_validate({"kind": "EVALUATE", "assessments": [{
            "statement": "cause", "assessment": "SUPPORTED", "addresses_refs": ["h-mtu"],
            "span_refs": ["span:valid"], "explanation": "observed", "causal_link": {
                "source_ref": "h-mtu", "target_ref": "sym-1", "mechanism": "mismatch",
                "basis_relations": [{"source_ref": "span:valid", "relation": "SUPPORTS", "explanation": "observed"}],
            },
        }]})
        assert host.admit(assignment, action).rejected_assessments[0].code == "CAUSAL_LINK_NOT_AUTHORIZED"
    finally:
        host.close(assignment)


@pytest.mark.parametrize("status", ["SUPPORTED", "PROVISIONAL"])
def test_assessment_admission_rejects_invalid_refs_and_skill_only(status) -> None:
    case, scope = _case_and_scope()
    goal = _open_goal(case.case_id, scope.scope_id)
    host, assignment, _, _ = _host_env(
        case=case,
        scope=scope,
        goal=goal,
        has_span=lambda ref: ref == "span:valid",
        available_knowledge_refs=lambda: ("diagnostic.ospf:mtu@1#abc",),
        available_interpretation_refs=lambda: ("interp:grounded", "interp:ungrounded"),
        grounded_interpretation_refs=lambda: ("interp:grounded",),
    )
    host.begin(assignment)
    try:
        # 1. Skill-only directional judgment -> rejected (SKILL_ONLY_ASSESSMENT_REJECTED)
        res = host.admit(
            assignment,
            EvaluateAction.model_validate(
                {
                    "kind": "EVALUATE",
                    "assessments": [
                        {
                            "statement": "OSPF ExStart is caused by MTU mismatch.",
                            "assessment": status,
                            "knowledge_refs": ["diagnostic.ospf:mtu@1#abc"],
                            "explanation": "Skill says ExStart means MTU mismatch.",
                        }
                    ],
                }
            ),
        )
        assert not res.accepted_assessments
        assert len(res.rejected_assessments) == 1
        assert res.rejected_assessments[0].code == "SKILL_ONLY_ASSESSMENT_REJECTED"

        # 2. Non-existent span -> rejected (EVIDENCE_SPAN_NOT_FOUND)
        res2 = host.admit(
            assignment,
            EvaluateAction.model_validate(
                {
                    "kind": "EVALUATE",
                    "assessments": [
                        {
                            "statement": "CE eth0 MTU is 1500.",
                            "assessment": status,
                            "span_refs": ["span:forged"],
                            "explanation": "Forged span.",
                        }
                    ],
                }
            ),
        )
        assert not res2.accepted_assessments
        assert res2.rejected_assessments[0].code == "EVIDENCE_SPAN_NOT_FOUND"

        # 3. Valid span + valid knowledge -> accepted with Host-bound authority='agent'
        res3 = host.admit(
            assignment,
            EvaluateAction.model_validate(
                {
                    "kind": "EVALUATE",
                    "assessments": [
                        {
                            "statement": "CE eth0 MTU is 1500.",
                            "assessment": status,
                            "span_refs": ["span:valid"],
                            "knowledge_refs": ["diagnostic.ospf:mtu@1#abc"],
                            "addresses_refs": ["h-mtu"],
                            "explanation": "Observed mtu=1500 in committed span:valid.",
                        }
                    ],
                }
            ),
        )
        assert len(res3.accepted_assessments) == 1
        rec = res3.accepted_assessments[0]
        assert rec.authority == "agent"
        assert rec.producer_ref == assignment.assignment_ref
        assert rec.checker_id is None
        assert rec.case_id == case.case_id
        assert rec.goal_id == goal.goal_id
    finally:
        host.close(assignment)


# --------------------------------------------------------------------------- #
# D & E. Two Gaps Decoupling, Agent Loop, and Report Isolation
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_agent_handles_checker_unavailable_alongside_assessment() -> None:
    case, scope = _case_and_scope()
    scope = InvestigationScope(
        scope_id=scope.scope_id,
        case_id=case.case_id,
        targets=(
            InvestigationTarget(
                device="CE", vrf="default", afi_safi="ipv4", table="loc_rib", prefix="10.10.10.0/24"
            ),
            InvestigationTarget(device="ISP"),
        ),
        protocol_domains=frozenset({"ospf", "bgp"}),
        revision=0,
    )
    goal = _open_goal(case.case_id, scope.scope_id)
    host, assignment, _, _ = _host_env(
        case=case,
        scope=scope,
        goal=goal,
        requested_operations=("READ_BGP_ROUTE",),
        checker_ids=(),
        has_span=lambda ref: ref == "span:ce-mtu",
    )
    hybrid_plan = VerificationTurnProposal.model_validate(
        {"action": {
            "kind": "EVALUATE",
            "claims": [
                {
                    "role": "DECISIVE",
                    "relevance": "Check BGP route.",
                    "addresses_refs": ["h-mtu"],
                    "claim": {
                        "predicate": "EXISTS",
                        "subject": {
                            "object_type": "BGP_ROUTE",
                            "identity": {
                                "device": "CE",
                                "vrf": "default",
                                "afi_safi": "ipv4",
                                "table": "loc_rib",
                                "prefix": "10.10.10.0/24",
                            },
                        },
                        "scope": {"device": "CE"},
                    },
                }
            ],
            "assessments": [
                {
                    "statement": "CE eth0 MTU is 1500.",
                    "assessment": "SUPPORTED",
                    "span_refs": ["span:ce-mtu"],
                    "addresses_refs": ["h-mtu"],
                    "explanation": "Observed in span:ce-mtu.",
                }
            ],
        }}
    )
    agent = HypothesisVerificationAgent(
        planner=FakeVerificationPlanner([hybrid_plan]),
        host=host,
        gateway=FakeReadGateway({}),
        interpreter=ObservationInterpreter(containerlab_capabilities()),
        retry_rejected_claims=True,
    )
    report = await agent.run(assignment)

    assert "CHECKER_UNAVAILABLE" in report.reason_codes
    assert len(report.accepted_assessments) == 1
    assert report.accepted_assessments
    assert report.finding_refs == ()
    assert report.current_finding_refs == ()
    assert report.status is GoalResolutionStatus.UNRESOLVED
    assert not goal_is_answered(host.required_claim_ids(assignment), ())


@pytest.mark.asyncio
async def test_receive_report_rejects_spoofed_assessments() -> None:
    case, scope = _case_and_scope()
    goal = _open_goal(case.case_id, scope.scope_id)
    host, assignment, _, _ = _host_env(
        case=case, scope=scope, goal=goal, has_span=lambda ref: ref == "span:1"
    )
    agent = HypothesisVerificationAgent(
        planner=FakeVerificationPlanner(
            [
                VerificationTurnProposal.model_validate(
                    {"action": {
                        "kind": "EVALUATE",
                        "assessments": [
                            {
                                "statement": "CE eth0 MTU is 1500.",
                                "assessment": "SUPPORTED",
                                "span_refs": ["span:1"],
                                "explanation": "Observed.",
                            }
                        ],
                    }}
                )
            ]
        ),
        host=host,
        gateway=FakeReadGateway({}),
        interpreter=ObservationInterpreter(containerlab_capabilities()),
    )
    report = await agent.run(assignment)
    spoofed = report.model_copy(update={"accepted_assessments": ()})
    with pytest.raises(PermissionDenied, match="VERIFICATION_REPORT_MISMATCH"):
        host.receive_report(spoofed)


# --------------------------------------------------------------------------- #
# F. Production Model Prompt & StructuredModel Integration
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_model_verification_planner_receives_open_assessment_prompt_and_schema() -> None:
    case, scope = _case_and_scope()
    goal = _open_goal(case.case_id, scope.scope_id)
    host, assignment, _, _ = _host_env(
        case=case, scope=scope, goal=goal, has_span=lambda ref: ref == "span:ce-mtu"
    )
    seen_instructions: list[str] = []
    seen_schemas: list[dict] = []

    from native_tool_fixture import native_call

    class _CapturingModel:
        async def propose_tools(self, role, instructions, messages, tools):
            seen_instructions.append(instructions)
            seen_schemas.extend(tool["function"] for tool in tools)
            return native_call("submit_verification_update", {"assessments": [{
                "ref": "local:a",
                "judgment": "SUPPORTED", "basis_refs": ["span:ce-mtu"],
                "rationale": "Grounded in the delivered span.",
            }]})

    from anthill.case.context import initial_case_context
    from anthill.case.context_pack import build_context_pack
    from anthill.network.context import initial_network_context

    context = build_context_pack(
        case=case,
        scope=scope,
        context=initial_case_context(case_id=case.case_id, scope=scope),
        network_view=initial_network_context(case.case_id),
        epochs=ContextEpochs(),
        ledger=host.runtime.ledger,
        findings=(),
        capabilities=containerlab_capabilities(),
        budget=BudgetLedger({BudgetResource.VERIFY_STEP: 3}),
        budget_stage="VERIFICATION",
    )
    recorded = []
    planner = ModelVerificationPlanner(
        _CapturingModel(),
        assignment,
        host.runtime,
        context,
        record=lambda kind, prop: recorded.append((kind, prop)), formal_requested=False,
    )
    from anthill.diagnosis.hypothesis_verification.planner import VerificationProgress

    action = await planner.propose_next(
        assignment.goal, VerificationProgress(rounds=1, findings=(), gaps=()),
    )
    assert action.kind == "SUBMIT_VERIFICATION_UPDATE"
    assert action.assessments[0].subject is None
    prompt_text = seen_instructions[0]
    assert "hidden assumptions" in prompt_text and "counterexample" in prompt_text
    assert all(field not in prompt_text for field in (
        "basis_refs", "assessment_refs", "claims_causal_effect", "supersedes",
    ))
    assert all(status in prompt_text for status in ("SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"))
    schemas = {row["name"]: row["parameters"] for row in seen_schemas}
    assert "evaluate" not in schemas
    update = schemas["submit_verification_update"]["$defs"]
    assert "2048 UTF-8 bytes" in update["EvidenceQuote"]["description"]
    assert set(update["CurrentGoalJudgment"]["properties"]) == {"judgment", "rationale", "basis_refs"}
    effect = update["VerificationJudgment"]["properties"]["claims_causal_effect"]["description"]
    assert "SUPPORTED full mechanism" in effect
    assert set(schemas["report"]["properties"]) == {"summary", "assessment_refs", "stop_intent"}
    report = next(row for row in seen_schemas if row["name"] == "report")
    assert "An explicit [] selects none" in report["description"]


@pytest.mark.parametrize(
    ("mode", "denial"),
    [
        ("empty", "OBSERVATION_OUTSIDE_ASSIGNMENT"),
        ("expired", "ASSIGNMENT_INACTIVE"),
        ("revoked", "ASSIGNMENT_REVOKED"),
    ],
)
def test_observation_read_requires_a_live_grant(mode: str, denial: str) -> None:
    from anthill.contracts.network import ReadRequest

    case, scope = _case_and_scope()
    goal = _open_goal(case.case_id, scope.scope_id)
    host, assignment, budget, _ = _host_env(case=case, scope=scope, goal=goal)
    host.begin(assignment)
    if mode == "expired":
        host.now = lambda: assignment.expires_at
    elif mode == "revoked":
        host.revise_scope(scope.model_copy(update={"revision": scope.revision + 1}))
    try:
        with pytest.raises(PermissionDenied, match=denial):
            host.charge_read(assignment, ReadRequest(
                case_id=case.case_id, request_id="r1", task_ref=assignment.assignment_ref,
                device="CE", operation="READ_CLI", args={"command": "show ip ospf interface json"},
            ))
    finally:
        host.close(assignment)
    assert not budget.used.get(BudgetResource.NETWORK_READ, 0)
    assert assignment.budget.lease_ref not in budget.reservations


@pytest.mark.parametrize("parent_device_scope", [True, False])
def test_collaborative_acquisition_before_premises_is_bounded_and_preserves_scope(
    parent_device_scope,
):
    from anthill.contracts.goals import ReadNetworkAction
    from anthill.contracts.network import ReadRequest

    case, scope = _case_and_scope()
    case = case.model_copy(update={"task": case.task.model_copy(update={
        "allowed_operations": frozenset({"READ_DEVICE_CONFIG"}),
        "allowed_config_sections": frozenset({"bgp"}),
    })})
    scope = scope.model_copy(update={
        "targets": (InvestigationTarget(device="CE", vrf="default"),),
    })
    host, assignment, _, _ = _host_env(
        case=case, scope=scope, goal=_open_goal(case.case_id, scope.scope_id), collaborative=True,
        active_scope=scope.model_copy(update={"targets": ()}) if parent_device_scope else scope,
    )
    assert assignment.normalized_config_devices == ({"CE"} if parent_device_scope else set())
    action = ReadNetworkAction.model_validate({
        "kind": "READ_NETWORK",
        "request": {"device": "CE", "operation": "READ_DEVICE_CONFIG",
                    "args": {"section": "bgp"}, "purpose": "Check the relevant configuration binding."},
    })
    request = ReadRequest(
        case_id=case.case_id, request_id="read:r1", task_ref=assignment.assignment_ref,
        device="CE", operation=action.request.operation, args=action.request.args,
    )
    host.begin(assignment)
    try:
        assert host.permits_observation(assignment, request) is parent_device_scope
        assert not host.permits_observation(assignment, request.model_copy(update={"device": "ISP"}))
        assert not host.permits_observation(
            assignment, request.model_copy(update={"args": {"section": "unapproved"}}),
        )
        assert not assignment.granted_scope.contains_exact_target(InvestigationTarget(device="CE"))
        projected = host.executable_read_targets(assignment)
        if parent_device_scope:
            assert projected[action.request.operation][0]["device"] == "CE"
        else:
            assert action.request.operation not in projected
    finally:
        host.close(assignment)


@pytest.mark.parametrize(("operation", "grant", "scope_fields", "args", "forbidden"), [
    ("READ_BGP_PEER", {"vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.6",
                       "prefix": "10.10.10.0/24"}, {"vrf": "default", "afi_safi": "ipv4"},
     {"peer": "192.0.2.6"}, {"peer": "192.0.2.7"}),
    ("READ_BGP_ROUTE", {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib",
                        "prefix": "10.10.10.0/24", "policy_name": "INPUT"},
     {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"},
     {"prefix": "10.10.10.0/24"}, {"prefix": "10.10.20.0/24"}),
    ("READ_VRRP_STATUS", {}, {}, {}, {"vrid": "1"}),
])
def test_observation_scope_matches_operation_selectors(operation, grant, scope_fields, args, forbidden):
    from anthill.contracts.network import ReadRequest, ReadScope

    case, scope = _case_and_scope()
    case = case.model_copy(update={"task": case.task.model_copy(update={
        "allowed_operations": frozenset({operation}),
    })})
    scope = scope.model_copy(update={"targets": (InvestigationTarget(device="CE", **grant),)})
    host, assignment, _, _ = _host_env(
        case=case, scope=scope, goal=_open_goal(case.case_id, scope.scope_id), collaborative=True,
    )
    read = ReadRequest(case_id=case.case_id, request_id="read:1", task_ref=assignment.assignment_ref,
                       device="CE", operation=operation, scope=ReadScope(**scope_fields), args=args)
    assert host.permits_observation(assignment, read)
    if operation != "READ_VRRP_STATUS":
        assert not host.permits_observation(assignment, read.model_copy(update={
            "scope": read.scope.model_copy(update={"vrf": "other"}),
        }))
    else:
        # This capability reads the whole device instance table.
        narrowed = scope.model_copy(update={"targets": (
            InvestigationTarget(device="CE", interface="eth1", vrid=1, family="ipv4"),
        )})
        strict_host, strict_assignment, _, _ = _host_env(
            case=case, scope=narrowed, goal=_open_goal(case.case_id, scope.scope_id), collaborative=True,
        )
        assert not strict_host.permits_observation(strict_assignment, read)
    assert not host.permits_observation(assignment, read.model_copy(update={
        "args": forbidden,
    }))
    assert not host.permits_observation(assignment, read.model_copy(update={"device": "OTHER"}))
    host.revoked.add(assignment.assignment_ref)
    assert not host.permits_observation(assignment, read)
