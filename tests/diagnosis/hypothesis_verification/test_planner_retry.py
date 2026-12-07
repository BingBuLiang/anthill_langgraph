"""Verifier correction uses structured issues and preserves Host execution boundaries."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from native_tool_fixture import native_call, native_feedback, native_payload
from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import ContextPack
from anthill.case.orchestration.verification_admission import issue_verification_assignment
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.enums import BudgetResource, NegativeProofStatus
from anthill.contracts.goals import (
    VerificationAction,
    VerificationAssignment,
    VerificationGoal,
)
from anthill.contracts.network import ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.native_tools import tool_failure
from anthill.diagnosis.agents.validation import schema_issue
from anthill.diagnosis.hypothesis_verification.planner import (
    ModelVerificationPlanner,
    VerificationProgress,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
from anthill.verification.requirements import EvidenceRequirementResolver

NOW = datetime(2026, 11, 21, tzinfo=UTC)
PREFIX = "10.10.10.0/24"
READ_SCOPE = ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib")


def proposal_dict() -> dict:
    return {
        "claims": [
            {
                "role": "DECISIVE",
                "relevance": "Resolve the route's presence.",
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


def harness() -> tuple[VerificationAssignment, VerificationRuntime, ContextPack]:
    """构造 `ModelVerificationPlanner` 所需的 assignment 与 runtime（最小自立环境）。"""
    case = CaseRecord(
        case_id="case",
        task=TaskContract(
            question="Is the route present?",
            goal=DiagnosisGoal.single_symptom("route missing"),
            readable_devices=frozenset({"CE"}),
            allowed_operations=frozenset({READ_BGP_ROUTE}),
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
    registry = CapabilityRegistry([route_capability])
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
        observation_operations=registry.operations,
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
    runtime = VerificationRuntime(
        resolver=EvidenceRequirementResolver(registry),
        ledger=InMemoryEvidenceLedger(),
        store=MemoryFindingStore(),
        parser_versions=frozenset({"parser"}),
    )
    context = Mock(spec=ContextPack)
    context.model_dump.return_value = {}
    return assignment, runtime, context


class RecordingPlanner(ModelVerificationPlanner):
    events: list[tuple[str, dict[str, JsonValue]]]


def build_planner(
    model, assignment, runtime, context, *, structured_retries=1, **kwargs,
) -> RecordingPlanner:
    recorded: list[tuple[str, dict[str, JsonValue]]] = []
    planner = RecordingPlanner(
        model, assignment, runtime, context,
        record=lambda event, value: recorded.append((event, value)),
        structured_retries=structured_retries, **kwargs,
    )
    planner.events = recorded
    return planner


async def _propose_once(planner: ModelVerificationPlanner) -> VerificationAction:
    goal = VerificationGoal.model_validate(
        {
            "goal_id": "goal",
            "case_id": "case",
            "diagnosis_revision": 1,
            "question": "question",
            "purpose": "DISCOVER_DEPENDENCY",
            "requested_scope_ref": "scope",
            "evaluation_context_ref": "context",
            "expected_decision_impact": "Resolve the exact target route.",
        }
    )
    progress = VerificationProgress(rounds=0, findings=(), gaps=())
    return await planner.propose_next(goal, progress)


class SuccessOnSecondAttempt:
    """第一次返回结构化错误，第二次返回合法计划。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.records = []

    async def propose_tools(self, role, instructions, messages, tools):
        self.calls.append((instructions, messages))
        arguments = proposal_dict()
        if len(self.calls) == 1:
            arguments["claims"][0].pop("claim")
        return native_call("check_claims", arguments)


async def test_first_attempt_schema_failure_then_correction_succeeds() -> None:
    assignment, runtime, context = harness()
    model = SuccessOnSecondAttempt()
    planner = build_planner(model, assignment, runtime, context)

    proposal = await _propose_once(planner)

    assert proposal.kind == "EVALUATE"
    # Packaged system prompt stays stable; schema repair belongs in the payload.
    assert len(model.calls) == 2
    first_instructions, first_payload = model.calls[0]
    second_instructions, second_payload = model.calls[1]
    assert first_instructions == second_instructions
    assert not native_feedback(first_payload)
    issue = native_feedback(second_payload)
    assert issue["code"] == "INVALID_TOOL_ARGUMENTS"
    assert issue["detail"][0]["field_path"] == "claims[0].claim"
    assert second_payload[-2]["tool_call_id"] == "fixture-call"
    (failure_event, failure), (plan_event, plan) = [row for row in planner.events if row[0] != "native_tool_arguments"]
    assert failure_event == "verification_model_failure"
    assert failure["decision"] == "CORRECT_SCHEMA"
    assert plan_event == "verification_plan"
    assert plan["attempt"] == 2 and plan["call_id"] != failure["call_id"]


async def test_retry_rebuilds_payload_without_widening_permissions() -> None:
    assignment, runtime, context = harness()
    model = SuccessOnSecondAttempt()
    planner = build_planner(model, assignment, runtime, context)

    await _propose_once(planner)

    assert len(model.calls) == 2
    first_payload, second_payload = (native_payload(messages) for _, messages in model.calls)
    assert isinstance(first_payload, dict) and isinstance(second_payload, dict)
    assert first_payload == second_payload
    assert first_payload["allowed_operations"] == [READ_BGP_ROUTE]
    assert first_payload["exact_targets"] == [
        {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib", "prefix": PREFIX}
    ]
    assert second_payload is not first_payload


async def test_persistent_failure_aborts_after_bounded_corrections() -> None:
    class AlwaysFails:
        def __init__(self) -> None:
            self.calls = 0
            self.records = []

        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            return native_call("report", "[]")

    assignment, runtime, context = harness()
    model = AlwaysFails()
    planner = build_planner(model, assignment, runtime, context)

    with pytest.raises(ModelCallFailed, match="INVALID_MODEL_OUTPUT"):
        await _propose_once(planner)

    # 默认“首次 + 1 次纠正”= 恰 2 次调用；不再无界。
    assert model.calls == 2
    assert [row["decision"] for kind, row in planner.events if kind == "verification_model_failure"] == [
        "CORRECT_SCHEMA", "REPEATED_SCHEMA_ERROR",
    ]


async def test_disabled_retries_fail_immmediately() -> None:
    class FailOnce:
        def __init__(self) -> None:
            self.calls = 0

        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            raise ModelCallFailed("INCOMPLETE_MODEL_RESPONSE")

    assignment, runtime, context = harness()
    model = FailOnce()
    planner = build_planner(model, assignment, runtime, context, structured_retries=0)

    with pytest.raises(ModelCallFailed, match="INCOMPLETE_MODEL_RESPONSE"):
        await _propose_once(planner)
    assert model.calls == 1


async def test_terminal_failure_is_not_retried() -> None:
    class Terminal:
        def __init__(self) -> None:
            self.calls = 0

        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            raise ModelCallFailed("LLM_CASE_DEADLINE")

    assignment, runtime, context = harness()
    model = Terminal()
    planner = build_planner(model, assignment, runtime, context)

    with pytest.raises(ModelCallFailed, match="LLM_CASE_DEADLINE"):
        await _propose_once(planner)
    # 终局性失败：即使配置了纠正，也不重试。
    assert model.calls == 1


async def test_invalid_function_arguments_are_retried() -> None:
    class InvalidArguments:
        calls = 0

        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            return (
                native_call("report", '{"reason":"a","reason":"b"}') if self.calls == 1
                else native_call("check_claims", proposal_dict())
            )

    model = InvalidArguments()
    planner = build_planner(model, *harness())
    assert (await _propose_once(planner)).kind == "EVALUATE"
    assert model.calls == 2
    assert next(row for kind, row in planner.events if kind == "verification_model_failure")["detail"][0]["error_type"] == "duplicate_json_key"


async def test_identical_failure_event_is_not_deduplicated_forever() -> None:
    """同一失败事件不重复纠正：即使配置了多次纠正，遇到同一错误码就停。"""

    assignment, runtime, context = harness()

    class StableFailure:
        def __init__(self) -> None:
            self.calls = 0

        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            return native_call("report", "{")

    model = StableFailure()
    planner = build_planner(model, assignment, runtime, context, structured_retries=3)

    with pytest.raises(ModelCallFailed, match="INVALID_MODEL_OUTPUT"):
        await _propose_once(planner)

    # 去重：同一失败事件只纠正一次；第 2 次调用抛出，不进入第 3/4 次。
    assert model.calls == 2


def test_negative_retries_are_rejected() -> None:
    assignment, runtime, context = harness()
    with pytest.raises(ValueError, match="structured_retries"):
        build_planner(Mock(), assignment, runtime, context, structured_retries=-1)


@pytest.mark.parametrize(("responses", "decisions"), [
    (
        [
            {"action": {"kind": "EVALUATE", "unknown_field": "invalid"}},
            {"action": {"kind": "EVALUATE", "claims": "invalid"}},
            {"action": {"kind": "STOP", "reason": "Legal stop."}},
        ],
        ["CORRECT_SCHEMA", "CORRECT_SCHEMA"],
    ),
    (
        [
            {"action": {"kind": "READ_NETWORK"}},
            {"action": {"kind": "READ_NETWORK", "purpose": "Observation"}},
            {"action": {"kind": "READ_NETWORK", "operation": "ABC"}},
            {"action": {"kind": "STOP", "reason": "Beyond hard bound."}},
        ],
        ["CORRECT_SCHEMA", "CORRECT_SCHEMA", "ATTEMPT_LIMIT"],
    ),
    (
        [
            {"action": {"kind": "private_value_one"}},
            {"action": {"kind": "private_value_two"}},
        ],
        ["CORRECT_SCHEMA", "REPEATED_SCHEMA_ERROR"],
    ),
    (
        [
            {"action": {"kind": "READ_NETWORK",
                "device": "CE", "operation": READ_BGP_ROUTE, "purpose": "Investigate.",
                "scope": {"unknown_scope_field": "value"}}},
            {"action": {"kind": "READ_NETWORK",
                "device": "CE", "operation": READ_BGP_ROUTE, "purpose": "Investigate.",
                "investigation_refs": ["premise:existing"]}},
            {"action": {"kind": "STOP", "reason": "Legal stop."}},
        ],
        ["CORRECT_SCHEMA", "CORRECT_SCHEMA"],
    ),
])
async def test_validator_identity_drives_real_planner_stop(responses, decisions):
    calls = []

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            calls.append(instructions)
            args = {**responses[len(calls) - 1]["action"]}
            name = args.pop("kind").lower()
            if name == "stop":
                return native_call("report", {"status": None, "rationale": args["reason"]})
            return native_call("check_claims" if name == "evaluate" else name, args)

    planner = build_planner(Model(), *harness(), structured_retries=2)
    if decisions[-1] == "CORRECT_SCHEMA":
        assert (await _propose_once(planner)).kind == "REPORT_VERIFICATION"
        assert len(calls) == 3
    else:
        with pytest.raises(ModelCallFailed, match="INVALID_MODEL_OUTPUT"):
            await _propose_once(planner)
        assert len(calls) == len(decisions)
    failures = [row for kind, row in planner.events if kind == "verification_model_failure"]
    assert [row["decision"] for row in failures] == decisions
    assert (failures[0]["signature"] == failures[1]["signature"]) is (
        decisions[-1] == "REPEATED_SCHEMA_ERROR"
    )
    assert "private_value" not in str(failures) + str(calls)


async def test_reordered_and_duplicated_issues_stop_as_the_same_failure():
    first = schema_issue("missing", "action.request.device", "Supply the device.")
    second = schema_issue("missing", "action.request.operation", "Supply the operation.")
    replies = iter([(first, second), (second, first, second)])

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            exc = tool_failure("INVALID_TOOL_ARGUMENTS", "$", "Check tool arguments.",
                               stage="TOOL_ARGUMENT_VALIDATION")
            exc.detail = tuple({**issue, "stage": exc.stage} for issue in next(replies))
            raise exc

    planner = build_planner(Model(), *harness(), structured_retries=2)
    with pytest.raises(ModelCallFailed):
        await _propose_once(planner)
    rows = [row for _, row in planner.events]
    assert rows[0]["signature"] == rows[1]["signature"]
    assert rows[1]["decision"] == "REPEATED_SCHEMA_ERROR"


def test_model_context_compacts_capabilities_and_assessments_without_losing_data():
    import json
    from copy import deepcopy

    from anthill.diagnosis.agents.native_tools import compact_model_context
    from anthill.diagnosis.hypothesis_verification.planner import _compact_assessment_records

    schema = {
        "title": "Read", "description": "detail " * 100, "type": "object",
        "properties": {
            "table": {"type": "string", "enum": ["loc-rib"]},
            "title": {"type": "string"},
            "examples": {"type": "array", "default": [{"title": "literal"}]},
        },
        "required": ["table"], "additionalProperties": False,
    }
    original = {"available_capabilities": [{"operation": "READ", "parameters": schema}]}
    context = compact_model_context(deepcopy(original))
    parameters = context["available_capabilities"][0]["parameters"]
    assert parameters["required"] == ["table"]
    assert parameters["properties"]["table"]["enum"] == ["loc-rib"]
    assert parameters["properties"]["title"] == {"type": "string"}
    assert parameters["properties"]["examples"]["default"] == [{"title": "literal"}]
    assert parameters["additionalProperties"] is False
    assert "description" not in parameters and "title" not in parameters
    assert original["available_capabilities"][0]["parameters"] == schema

    assessments = [
        {"assessment_id": f"a{i}", "case_id": "case", "goal_id": "goal",
         "assignment_ref": "assignment", "authority": "agent",
         "proposal": {"assessment": "SUPPORTED", "basis_refs": [f"ev{i}"]}}
        for i in range(12)
    ]
    before = deepcopy(assessments)
    projected = _compact_assessment_records(assessments)
    assert projected == [
        {"assessment_id": row["assessment_id"], "proposal": row["proposal"]} for row in before
    ]
    assert assessments == before
    assert len(json.dumps(projected)) < len(json.dumps(before))



async def test_verifier_wire_receives_compacted_progress_and_context():
    from anthill.contracts.goals import AssessmentPremise, AssessmentRecord

    assignment, runtime, context = harness()
    context.model_dump.return_value = {"available_capabilities": [{
        "operation": READ_BGP_ROUTE, "parameters": {
            "title": "Route", "description": "x" * 300,
            "type": "object", "required": ["prefix"],
            "properties": {"prefix": {"type": "string", "minLength": 1}},
        },
    }]}
    records = tuple(AssessmentRecord(
        assessment_id=f"assessment:{i}", case_id="case", goal_id="goal",
        assignment_ref="assignment", producer_ref="assignment", case_revision=1,
        scope_revision=1, admitted_at=NOW,
        proposal=AssessmentPremise(
            statement=f"premise {i}", premise_role="FACTUAL", assessment="SUPPORTED",
            conclusion_scope="scope", explanation="Supported by evidence.",
        ),
    ) for i in range(8))
    payloads = []

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            payloads.append(native_payload(messages))
            return native_call("report", {"status": None, "rationale": "Finished."})

    planner = build_planner(Model(), assignment, runtime, context)
    progress = VerificationProgress(rounds=1, findings=(), gaps=(), admitted_assessments=records)
    await planner.propose_next(assignment.goal, progress)
    payload = payloads[0]
    parameters = payload["context"]["available_capabilities"][0]["parameters"]
    assert "description" not in parameters
    assert parameters["properties"]["prefix"]["minLength"] == 1
    assert [row["assessment_id"] for row in payload["progress"]["admitted_assessments"]] == [
        row.assessment_id for row in records
    ]
    assert all("assignment_ref" not in row for row in payload["progress"]["admitted_assessments"])
    assert progress.admitted_assessments == records
    assert payload["allowed_operations"] == sorted(assignment.allowed_operations)


def test_general_feedback_projects_only_current_assessment_records():
    from anthill.contracts.goals import AssessmentPremise, AssessmentRecord, VerificationReport
    from anthill.diagnosis.general_diagnosis.supervisor import _compact_verification_feedback

    records = tuple(AssessmentRecord(
        assessment_id=f"a{i}", case_id="case", goal_id="goal", assignment_ref="assignment",
        producer_ref="assignment", case_revision=1, scope_revision=1, admitted_at=NOW,
        proposal=AssessmentPremise(
            statement=f"premise {i}", premise_role="FACTUAL", assessment="SUPPORTED",
            conclusion_scope="scope", explanation="Supported by evidence.",
        ),
    ) for i in range(8))
    report = VerificationReport(
        goal_id="goal", case_id="case", assignment_ref="assignment", status="UNRESOLVED",
        answer="Further evidence required", decision_impact="Continue", stop_reason="GAP",
        rounds=1, accepted_assessments=records, current_assessment_refs=("a0", "a1"),
    )
    before = report.model_dump(mode="json")
    projected = _compact_verification_feedback(report, directional=("a1",))
    assert [row["assessment_id"] for row in projected["accepted_assessments"]] == [
        row.assessment_id for row in records[:2]
    ]
    assert [row["proposal"] for row in projected["accepted_assessments"]] == [
        row.proposal.model_dump(mode="json", exclude_defaults=True) for row in records[:2]
    ]
    assert projected["current_assessment_refs"] == ["a0", "a1"]
    assert projected["directional_assessment_refs"] == ["a1"]
    assert "neutral basis" in projected["citation_guidance"]
    assert report.model_dump(mode="json") == before
