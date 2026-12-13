"""Verifier correction uses structured issues and preserves Host execution boundaries."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from native_tool_fixture import native_call, native_feedback, native_payload
from pydantic import JsonValue

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.session import RoleSession
from anthill.host.budget import BudgetLedger
from anthill.workbench.views import ContextPack
from anthill.host.grants import issue_verification_assignment
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.evidence.status import NegativeProofStatus
from anthill.host.resources import BudgetResource
from anthill.agents.hypothesis_verification.actions import VerificationAction
from anthill.host.assignments import VerificationAssignment
from anthill.communication.messages import VerificationRequestPayload
from anthill.network.reads import ReadScope
from anthill.host.scopes import InvestigationScope, InvestigationTarget
from anthill.host.exceptions import ModelCallFailed
from anthill.host.native_tools import tool_failure
from anthill.host.validation import schema_issue
from anthill.agents.hypothesis_verification.planner import (
    ModelVerificationPlanner,
    VerificationProgress,
)
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry

NOW = datetime(2026, 11, 21, tzinfo=UTC)
PREFIX = "10.10.10.0/24"
READ_SCOPE = ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib")


def harness() -> tuple[VerificationAssignment, ContextPack]:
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
    goal = VerificationRequestPayload.model_validate(
        {
            "request_ref": "goal",
            "case_id": case.case_id,
            "diagnosis_revision": 1,
            "question": case.task.question,
            "purpose": "DISCOVER_DEPENDENCY",
            "requested_scope_ref": "scope",
            "expected_decision_impact": "Resolve the exact target route.",
        }
    )
    route_capability = BgpRouteCapability(
        parser_version="parser",
        semantic_model_version="route-v1",
        negative_proof=NegativeProofStatus.CLOSED_WORLD,
    )
    registry = CapabilityRegistry([route_capability])
    limits = {BudgetResource.NETWORK_READ: 5}
    budget = BudgetLedger(limits)
    assignment = issue_verification_assignment(
        goal=goal,
        case=case,
        requested_scope=scope,
        active_scope=scope,
        granted_scope=scope,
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
    context = Mock(spec=ContextPack)
    context.model_dump.return_value = {}
    return assignment, context


class RecordingPlanner(ModelVerificationPlanner):
    events: list[tuple[str, dict[str, JsonValue]]]


def build_planner(
    model, assignment, context, *, structured_retries=1, **kwargs,
) -> RecordingPlanner:
    recorded: list[tuple[str, dict[str, JsonValue]]] = []
    planner = RecordingPlanner(
        model, assignment, context,
        roles=AgentRoleRegistry.from_package(),
        role_session=RoleSession(),
        record=lambda event, value: recorded.append((event, value)),
        structured_retries=structured_retries, **kwargs,
    )
    planner.events = recorded
    return planner


async def _propose_once(planner: ModelVerificationPlanner) -> VerificationAction:
    goal = VerificationRequestPayload.model_validate(
        {
            "request_ref": "goal",
            "case_id": "case",
            "diagnosis_revision": 1,
            "question": "question",
            "purpose": "DISCOVER_DEPENDENCY",
            "requested_scope_ref": "scope",
            "expected_decision_impact": "Resolve the exact target route.",
        }
    )
    progress = VerificationProgress(rounds=0, gaps=())
    return await planner.propose_next(goal, progress)


class SuccessOnSecondAttempt:
    """第一次返回结构化错误，第二次返回合法计划。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.records = []

    async def propose_tools(self, role, instructions, messages, tools):
        self.calls.append((instructions, messages))
        arguments = {"status": None, "rationale": "The route remains unverified."}
        if len(self.calls) == 1:
            arguments.pop("rationale")
        return native_call("report", arguments)


async def test_first_attempt_schema_failure_then_correction_succeeds() -> None:
    assignment, context = harness()
    model = SuccessOnSecondAttempt()
    planner = build_planner(model, assignment, context)

    proposal = await _propose_once(planner)

    assert proposal.kind == "REPORT_VERIFICATION"
    # Packaged system prompt stays stable; schema repair belongs in the payload.
    assert len(model.calls) == 2
    first_instructions, first_payload = model.calls[0]
    second_instructions, second_payload = model.calls[1]
    assert first_instructions == second_instructions
    assert not native_feedback(first_payload)
    issue = native_feedback(second_payload)
    assert issue["code"] == "INVALID_TOOL_ARGUMENTS"
    assert issue["detail"][0]["field_path"] == "rationale"
    assert second_payload[-2]["tool_call_id"] == "fixture-call"
    (failure_event, failure), (plan_event, plan) = [
        row for row in planner.events
        if row[0] in {"verification_model_failure", "verification_action_proposed"}
    ]
    [rejected_batch] = [payload for event, payload in planner.events if event == "native_tool_batch"]
    assert rejected_batch["invocation"] == failure["call_id"]
    assert rejected_batch["results"] == [{"call_id": "fixture-call", "status": "REJECTED"}]
    assert failure_event == "verification_model_failure"
    assert failure["decision"] == "CORRECT_SCHEMA"
    assert plan_event == "verification_action_proposed"
    assert plan["attempt"] == 2 and plan["call_id"] != failure["call_id"]


async def test_retry_rebuilds_payload_without_widening_permissions() -> None:
    assignment, context = harness()
    model = SuccessOnSecondAttempt()
    planner = build_planner(model, assignment, context)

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

    assignment, context = harness()
    model = AlwaysFails()
    planner = build_planner(model, assignment, context)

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

    assignment, context = harness()
    model = FailOnce()
    planner = build_planner(model, assignment, context, structured_retries=0)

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

    assignment, context = harness()
    model = Terminal()
    planner = build_planner(model, assignment, context)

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
                else native_call("report", {"status": None, "rationale": "Finished."})
            )

    model = InvalidArguments()
    planner = build_planner(model, *harness())
    assert (await _propose_once(planner)).kind == "REPORT_VERIFICATION"
    assert model.calls == 2
    assert next(row for kind, row in planner.events if kind == "verification_model_failure")["detail"][0]["error_type"] == "duplicate_json_key"


async def test_identical_failure_event_is_not_deduplicated_forever() -> None:
    """同一失败事件不重复纠正：即使配置了多次纠正，遇到同一错误码就停。"""

    assignment, context = harness()

    class StableFailure:
        def __init__(self) -> None:
            self.calls = 0

        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            return native_call("report", "{")

    model = StableFailure()
    planner = build_planner(model, assignment, context, structured_retries=3)

    with pytest.raises(ModelCallFailed, match="INVALID_MODEL_OUTPUT"):
        await _propose_once(planner)

    # 去重：同一失败事件只纠正一次；第 2 次调用抛出，不进入第 3/4 次。
    assert model.calls == 2


def test_negative_retries_are_rejected() -> None:
    assignment, context = harness()
    with pytest.raises(ValueError, match="structured_retries"):
        build_planner(Mock(), assignment, context, structured_retries=-1)


@pytest.mark.parametrize(("responses", "decisions"), [
    (
        [
            {"action": {"kind": "REPORT", "unknown_field": "invalid"}},
            {"action": {"kind": "REPORT", "status": "invalid", "rationale": "Check the route."}},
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
            return native_call(name, args)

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


def test_model_context_compacts_capabilities_without_losing_data():
    from copy import deepcopy

    from anthill.workbench.projection import project_workbench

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
    context = project_workbench(deepcopy(original))
    parameters = context["available_capabilities"][0]["parameters"]
    assert parameters["required"] == ["table"]
    assert parameters["properties"]["table"]["enum"] == ["loc-rib"]
    assert parameters["properties"]["title"] == {"type": "string"}
    assert parameters["properties"]["examples"]["default"] == [{"title": "literal"}]
    assert parameters["additionalProperties"] is False
    assert "description" not in parameters and "title" not in parameters
    assert original["available_capabilities"][0]["parameters"] == schema


async def test_verifier_wire_receives_compacted_progress_and_context():
    assignment, context = harness()
    context.model_dump.return_value = {"available_capabilities": [{
        "operation": READ_BGP_ROUTE, "parameters": {
            "title": "Route", "description": "x" * 300,
            "type": "object", "required": ["prefix"],
            "properties": {"prefix": {"type": "string", "minLength": 1}},
        },
    }]}
    payloads = []

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            payloads.append(native_payload(messages))
            return native_call("report", {"status": None, "rationale": "Finished."})

    planner = build_planner(Model(), assignment, context)
    progress = VerificationProgress(rounds=1, gaps=("A related route needs investigation.",))
    await planner.propose_next(VerificationRequestPayload(request_ref=assignment.request_ref, case_id=assignment.granted_scope.case_id, diagnosis_revision=1, question="Test route", purpose="DISCOVER_DEPENDENCY", requested_scope_ref="scope", expected_decision_impact="Verify route."), progress)
    payload = payloads[0]
    parameters = payload["context"]["available_capabilities"][0]["parameters"]
    assert "description" not in parameters
    assert parameters["properties"]["prefix"]["minLength"] == 1
    assert payload["progress"]["rounds"] == 1
    assert payload["progress"]["gaps"] == ["A related route needs investigation."]
    assert payload["allowed_operations"] == sorted(assignment.observation_operations)
