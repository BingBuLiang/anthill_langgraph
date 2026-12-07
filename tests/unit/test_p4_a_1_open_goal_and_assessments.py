"""Unit tests for SDO-P4-A.1: Open Verification Goal and Dual-path Admission."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import TypeVar

import pytest
from pydantic import BaseModel

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import (
    issue_verification_assignment,
)
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord, DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.contracts.context_pack import (
    ContextEpochs,
)
from anthill.contracts.enums import (
    BudgetResource,
    CaseStatus,
)
from anthill.contracts.errors import PermissionDenied
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.goals import (
    VerificationGoal,
    VerificationGoalProposal,
    VerificationPurpose,
)
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.diagnosis.hypothesis_verification.planner import (
    ModelVerificationPlanner,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger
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
    perms = ReadPermissionPolicy.for_task(case.task)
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
    )
    return host, assignment, budget, perms


# --------------------------------------------------------------------------- #
# A. Goal & Assignment
# --------------------------------------------------------------------------- #


def test_open_goal_without_cu_and_without_requested_operation() -> None:
    case, scope = _case_and_scope()
    goal = _open_goal(case.case_id, scope.scope_id)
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




# --------------------------------------------------------------------------- #
# C. Assessment References & Field Evidence Grounding
# --------------------------------------------------------------------------- #


















# --------------------------------------------------------------------------- #
# D & E. Two Gaps Decoupling, Agent Loop, and Report Isolation
# --------------------------------------------------------------------------- #






# --------------------------------------------------------------------------- #
# F. Production Model Prompt & StructuredModel Integration
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_model_verification_planner_receives_direct_report_prompt_and_schema() -> None:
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
            return native_call("report", {
                "status": "SUPPORTED", "basis_refs": ["span:ce-mtu"],
                "rationale": "Grounded in the delivered span.",
            })

    from anthill.case.context import initial_case_context
    from anthill.case.context_pack import build_context_pack
    from anthill.network.context import TopologyPool

    context = build_context_pack(
        case=case,
        scope=scope,
        context=initial_case_context(case_id=case.case_id, scope=scope),
        network_view=TopologyPool(case_id=case.case_id),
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
    assert action.kind == "REPORT_VERIFICATION"
    assert action.status == "SUPPORTED" and action.basis_refs == ("span:ce-mtu",)
    prompt_text = seen_instructions[0]
    assert "hidden assumptions" in prompt_text and "counterexample" in prompt_text
    assert all(field not in prompt_text for field in ("assessment_refs", "claims_causal_effect"))
    assert all(status in prompt_text for status in ("SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"))
    schemas = {row["name"]: row["parameters"] for row in seen_schemas}
    assert "evaluate" not in schemas and "submit_verification_update" not in schemas
    assert set(schemas["report"]["properties"]) == {
        "status", "basis_refs", "rationale", "unresolved", "incomplete", "reviewed_report_refs",
    }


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
