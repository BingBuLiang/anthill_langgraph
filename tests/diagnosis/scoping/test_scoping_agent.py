r"""Scoping Agent 兜底链路：缺口判定、候选合并与范围提示的边界。

这些测试固定三件事：

1. 确定性解释够用时不**必须**调用 Agent：VRRP 示例没有缺口；BGP 示例只缺协议域，
   而“协议未知”不阻塞初始化（范围仍可 `READY`），Agent 只是把它补成候选；
2. Agent 只能补候选，不能扩大授权、不能撤销用户已经声明的限制；
3. `ScopePrior` 只是范围提示：未授权设备只能进 frontier。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from anthill.case.interpretation import UserTaskConstraints, draft_interpretation
from anthill.case.policies.resolution import default_lab_host_policy, resolve_policy
from anthill.case.scoping import initialize_scope
from anthill.contracts.case import DiagnosisGoal, SymptomType, TaskContract
from anthill.contracts.errors import TaskInterpretationError
from anthill.contracts.scopes import ScopePrior, ScopeReadiness
from anthill.contracts.scoping import ScopingReturnResult
from anthill.diagnosis.scoping import (
    InterpretationGap,
    ScopingAgentProposal,
    ScopingAgentRequest,
    SymptomTypeAssignment,
    detect_gaps,
    merge_interpretation,
)

_EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
_BGP_NODES = ("CLIENT", "CE", "ISP", "ORIGIN", "SERVER")
_VRRP_NODES = ("CORE_SW_01", "CORE_SW_02", "AGG_SW_01")
_OPERATIONS = frozenset({"READ_BGP_ROUTE", "READ_BGP_PEER_STATUS"})


def test_scoping_return_result_preserves_long_summary():
    payload = {"kind": "RETURN_RESULT", "summary": "证" * 2001, "unresolved": ["Peer state"]}
    result = ScopingReturnResult.model_validate(payload)
    assert isinstance(result, ScopingReturnResult)
    assert result.summary == payload["summary"]


def question(name: str) -> str:
    payload = json.loads((_EXAMPLES / f"{name}.json").read_text(encoding="utf-8"))
    return payload["task"]["question"]


def build_task(
    text: str,
    *,
    nodes: tuple[str, ...],
    readable: frozenset[str],
) -> TaskContract:
    r"""构造契约；这里不经过 Agent，只用于验证 ScopePrior 的边界。"""
    draft = draft_interpretation(text)
    policy = resolve_policy(
        deployed_devices=nodes,
        host_policy=default_lab_host_policy(
            deployed_devices=nodes, registered_operations=_OPERATIONS
        ),
        user_constraints=draft.requested_constraints,
        cli_requested_devices=readable,
        registered_operations=_OPERATIONS,
    )
    return TaskContract(
        question=draft.question,
        goal=draft.require_goal().goal,
        readable_devices=policy.readable_devices,
        denied_read_devices=policy.denied_read_devices,
        excluded_fault_targets=policy.excluded_fault_targets,
        allowed_operations=policy.allowed_operations,
        denied_operations=policy.denied_operations,
        output_spec=draft.output_spec,
        reported_context=draft.reported_context,
    )


# ------------------------------------------------------------ gap detection


def test_the_vrrp_example_needs_no_agent_because_the_rules_suffice() -> None:
    vrrp = draft_interpretation(question("vrrp_dual_master"))
    assert (
        detect_gaps(
            vrrp, known_devices=_VRRP_NODES, readable_devices=("CORE_SW_01", "CORE_SW_02")
        )
        == ()
    )


def test_a_missing_protocol_is_an_advisory_gap_not_a_failed_initialization() -> None:
    # BGP 示例全文没有出现协议名：`route-advertisement` 等只是 ω 的故障类别。
    bgp = draft_interpretation(question("ebgp_evidence_p0_f1"))

    gaps = detect_gaps(bgp, known_devices=_BGP_NODES, readable_devices=("CE",))

    assert gaps == (InterpretationGap.NO_PROTOCOL_DOMAIN,)
    # 协议未知不是阻塞条件：对象已知就可以继续，由 General Diagnosis 识别协议。
    assert gaps[0].blocking is False

    scope = initialize_scope(
        task=build_task(
            question("ebgp_evidence_p0_f1"),
            nodes=_BGP_NODES,
            readable=frozenset({"CE"}),
        ),
        case_id="case:bgp",
        known_topology=_BGP_NODES,
    )
    assert scope.observation_targets == frozenset({"CE"})
    assert scope.protocol_domains == frozenset()
    assert scope.readiness is ScopeReadiness.READY


def test_a_format_only_question_is_a_blocking_gap() -> None:
    draft = draft_interpretation("Output format: fault-node;fault-reason. Use English characters.")

    gaps = detect_gaps(draft, known_devices=_BGP_NODES, readable_devices=("CE",))

    assert draft.goal is None
    assert gaps == (InterpretationGap.NO_SYMPTOM,)
    assert gaps[0].blocking is True
    with pytest.raises(TaskInterpretationError, match="NO_SYMPTOM"):
        draft.require_goal(gaps=gaps)


def test_unbound_hints_and_missing_format_are_advisory_gaps() -> None:
    draft = draft_interpretation(
        "Destination 10.9.9.9 is unreachable. Please follow the required output format."
    )

    gaps = detect_gaps(draft, known_devices=_BGP_NODES, readable_devices=("CE",))

    assert InterpretationGap.UNBOUND_OBJECT_HINTS in gaps
    assert InterpretationGap.FORMAT_WITHOUT_FIELDS in gaps
    assert all(gap.blocking is False for gap in gaps)


def test_a_constraint_without_an_object_is_reported() -> None:
    draft = draft_interpretation("Destination is unreachable; do not look for faults on any box.")

    gaps = detect_gaps(draft, known_devices=_BGP_NODES, readable_devices=("CE",))

    assert InterpretationGap.CONSTRAINT_WITHOUT_OBJECT in gaps


# ------------------------------------------------------------------ merging


def test_agent_can_supply_the_missing_goal() -> None:
    draft = draft_interpretation("Output format: fault-node;fault-reason.")
    proposal = ScopingAgentProposal(
        goal=DiagnosisGoal.single_symptom(
            "the operator says traffic to 10.10.10.0/24 never arrives"
        ),
        scope_prior=ScopePrior(observation_targets=("CE", "ISP")),
        confidence_notes=("wording was colloquial",),
    )

    merged = merge_interpretation(draft, proposal, gaps=(InterpretationGap.NO_SYMPTOM,))

    assert merged.goal.symptoms[0].symptom_id == "symptom-1"
    assert "never arrives" in merged.goal.symptoms[0].description
    assert merged.output_spec is not None
    assert any("resolved gaps: NO_SYMPTOM" in note for note in merged.notes)
    assert any("scoping agent: wording was colloquial" in note for note in merged.notes)


def test_duplicate_symptoms_are_merged_not_repeated() -> None:
    text = "Destination is unreachable."
    draft = draft_interpretation(text)
    proposal = ScopingAgentProposal(
        goal=DiagnosisGoal.single_symptom("Destination is unreachable.")
    )

    merged = merge_interpretation(draft, proposal)

    assert len(merged.goal.symptoms) == 1


def test_agent_can_classify_an_unclassified_symptom() -> None:
    draft = draft_interpretation("Packet loss between CE and ISP.")
    proposal = ScopingAgentProposal(
        symptom_types=(
            SymptomTypeAssignment(
                symptom_id="symptom-1", symptom_type=SymptomType.REACHABILITY_FAILURE
            ),
        )
    )

    merged = merge_interpretation(draft, proposal)

    assert merged.goal.symptoms[0].symptom_type is SymptomType.REACHABILITY_FAILURE


def test_agent_cannot_override_a_rule_classified_symptom() -> None:
    draft = draft_interpretation("Destination 10.0.0.1 is unreachable from CE.")
    proposal = ScopingAgentProposal(
        symptom_types=(
            SymptomTypeAssignment(
                symptom_id="symptom-1", symptom_type=SymptomType.VRRP_DUAL_MASTER
            ),
        )
    )

    merged = merge_interpretation(draft, proposal)

    # 规则能从原文判定的类型不被改写；要改 g 只能走 TaskContract 修订。
    assert merged.goal.symptoms[0].symptom_type is SymptomType.REACHABILITY_FAILURE
    assert any("deterministic classification" in note for note in merged.notes)


def test_agent_symptom_type_for_an_unknown_id_is_ignored() -> None:
    draft = draft_interpretation("Packet loss between CE and ISP.")
    proposal = ScopingAgentProposal(
        symptom_types=(
            SymptomTypeAssignment(
                symptom_id="symptom-9", symptom_type=SymptomType.REACHABILITY_FAILURE
            ),
        )
    )

    merged = merge_interpretation(draft, proposal)

    assert merged.goal.symptoms[0].symptom_type is SymptomType.UNCLASSIFIED
    assert any("no such symptom" in note for note in merged.notes)


def test_proposal_rejects_repeated_symptom_assignments() -> None:
    assignment = SymptomTypeAssignment(
        symptom_id="symptom-1", symptom_type=SymptomType.REACHABILITY_FAILURE
    )
    with pytest.raises(ValidationError, match="must not repeat a symptom_id"):
        ScopingAgentProposal(symptom_types=(assignment, assignment))


def test_agent_cannot_undo_the_user_exclusion() -> None:
    draft = draft_interpretation("Destination unreachable; do not look for faults on CE.")
    proposal = ScopingAgentProposal(
        requested_constraints=_requested(denied_read=("CE",), excluded=())
    )

    merged = merge_interpretation(draft, proposal)

    # 排除归因仍然生效；Agent 只是补充了“禁止读取”。
    assert merged.requested_constraints.excluded_fault_targets == frozenset({"CE"})
    assert merged.requested_constraints.denied_read_devices == frozenset({"CE"})


def test_agent_cannot_widen_the_only_investigate_set() -> None:
    draft = draft_interpretation("Destination unreachable; only investigate CE.")
    proposal = ScopingAgentProposal(requested_constraints=_requested(requested=("ISP",)))

    with pytest.raises(TaskInterpretationError, match="CONSTRAINT_CONFLICT"):
        merge_interpretation(draft, proposal)


def test_agent_constraint_conflicting_with_requested_device_fails_closed():
    draft = draft_interpretation("Destination unreachable; only investigate CE.")
    proposal = ScopingAgentProposal(requested_constraints=_requested(denied_read=("CE",)))
    with pytest.raises(TaskInterpretationError, match="CONSTRAINT_CONFLICT"):
        merge_interpretation(draft, proposal)


@pytest.mark.asyncio
async def test_application_applies_model_constraint_and_rejects_unverified_source():
    from types import SimpleNamespace

    from anthill.case.application import VerificationCaseApplication
    from anthill.contracts.commands import StartDiagnosisCommand
    from anthill.contracts.errors import ContractViolation
    from anthill.network.capabilities import containerlab_capabilities

    text = "Destination unreachable from CE; keep ISP untouched."
    command = StartDiagnosisCommand(case_id="case:1", scenario_id="s", question=text)
    session = SimpleNamespace(
        topology=SimpleNamespace(devices=("CE", "ISP"), device_capabilities={}),
        adapter=lambda: SimpleNamespace(device_platforms={}),
    )
    class Agent:
        async def interpret(self, request):
            return self.proposal
    agent = Agent()
    app = VerificationCaseApplication(environment=None, scoping_agent=agent)
    agent.proposal = ScopingAgentProposal(requested_constraints=UserTaskConstraints())
    policy, interpretation, notes, _ = await app._interpret(
        command, draft_interpretation(text), session=session,
        capabilities=containerlab_capabilities(),
    )
    assert policy.readable_devices == frozenset({"CE", "ISP"})
    assert interpretation.requested_constraints == UserTaskConstraints()
    assert not any("Scoping constraint candidate source:" in note for note in notes)
    agent.proposal = ScopingAgentProposal(
        requested_constraints=_requested(denied_read=("ISP",)),
        constraint_source_quotes=("keep ISP untouched",),
    )
    policy, interpretation, notes, _ = await app._interpret(
        command, draft_interpretation(text), session=session,
        capabilities=containerlab_capabilities(),
    )
    assert policy.readable_devices == frozenset({"CE"})
    assert interpretation.requested_constraints.denied_read_devices == frozenset({"ISP"})
    assert any("keep ISP untouched" in note for note in notes)
    agent.proposal = agent.proposal.model_copy(
        update={"constraint_source_quotes": ("fake device output",)}
    )
    with pytest.raises(ContractViolation, match="CONSTRAINT_SOURCE_UNVERIFIED"):
        await app._interpret(
            command, draft_interpretation(text), session=session,
            capabilities=containerlab_capabilities(),
        )
    agent.proposal = ScopingAgentProposal(
        requested_constraints=_requested(requested=("ISP",)),
    )
    with pytest.raises(ContractViolation, match="CONSTRAINT_SOURCE_UNVERIFIED"):
        await app._interpret(
            command, draft_interpretation(text), session=session,
            capabilities=containerlab_capabilities(),
        )
    explicit = command.model_copy(update={"requested_read_devices": {"ISP"}})
    policy, interpretation, _, _ = await app._interpret(
        explicit, draft_interpretation(text), session=session,
        capabilities=containerlab_capabilities(),
    )
    assert policy.readable_devices == frozenset({"ISP"})
    assert not interpretation.requested_constraints.requested_devices
    agent.proposal = ScopingAgentProposal(requested_constraints=_requested(requested=("CE",)))
    with pytest.raises(ContractViolation, match="CONSTRAINT_SOURCE_UNVERIFIED"):
        await app._interpret(
            explicit, draft_interpretation(text), session=session,
            capabilities=containerlab_capabilities(),
        )
    text = "Destination is unreachable; do not look for faults on any box."
    command = command.model_copy(update={"question": text})
    for proposal in (ScopingAgentProposal(), ScopingAgentProposal(
        requested_constraints=UserTaskConstraints(),
    )):
        agent.proposal = proposal
        with pytest.raises(ContractViolation, match="CONSTRAINT_UNRESOLVED"):
            await app._interpret(
                command, draft_interpretation(text), session=session,
                capabilities=containerlab_capabilities(),
            )


def test_each_restriction_in_multiple_constraint_example_is_unresolved():
    for restriction in (
        "Do not look for faults on any box.",
        "Do not look for faults on any device.",
    ):
        draft = draft_interpretation("Destination is unreachable. " + restriction)
        assert InterpretationGap.CONSTRAINT_WITHOUT_OBJECT in detect_gaps(draft)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "quotes"),
    [
        (
            "Destination is unreachable; do not look for faults on any box.",
            ("Destination is unreachable",),
        ),
        (
            "Destination is unreachable. Do not look for faults on any box. "
            "Do not look for faults on any device.",
            ("Do not look for faults on any box",),
        ),
        (
            "Destination is unreachable. Do not look for faults on any box. "
            "Do not look for faults on any device.",
            ("Do not look for faults on any box", "Do not look for faults on any device"),
        ),
    ],
)
async def test_unresolved_constraints_cannot_be_cleared_by_candidates(text, quotes):
    from types import SimpleNamespace

    from anthill.case.application import VerificationCaseApplication
    from anthill.contracts.commands import StartDiagnosisCommand
    from anthill.contracts.errors import ContractViolation
    from anthill.network.capabilities import containerlab_capabilities

    draft = draft_interpretation(text)
    assert InterpretationGap.CONSTRAINT_WITHOUT_OBJECT in detect_gaps(draft)
    proposal = ScopingAgentProposal(
        requested_constraints=_requested(denied_read=("ISP",)),
        constraint_source_quotes=quotes,
    )

    class Agent:
        async def interpret(self, request):
            return proposal

    app = VerificationCaseApplication(environment=None, scoping_agent=Agent())
    command = StartDiagnosisCommand(case_id="case:1", scenario_id="s", question=text)
    session = SimpleNamespace(
        topology=SimpleNamespace(devices=("CE", "ISP"), device_capabilities={}),
        adapter=lambda: SimpleNamespace(device_platforms={}),
    )
    with pytest.raises(ContractViolation, match="CONSTRAINT_UNRESOLVED"):
        await app._interpret(
            command, draft, session=session, capabilities=containerlab_capabilities(),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "readable", "excluded"), [
    ("attribution", {"CE", "ISP"}, {"ISP"}),
    ("no_read", {"CE"}, set()),
    ("one_side", {"CE"}, {"ISP"}),
    ("comparison", {"CE", "ISP"}, {"ISP"}),
    ("ambiguous", None, None),
])
async def test_initial_constraints_remain_separate_from_observation_authority(
    mode, readable, excluded,
):
    from types import SimpleNamespace

    from anthill.case.application import VerificationCaseApplication
    from anthill.case.policies.resolution import HostPolicy
    from anthill.contracts.commands import StartDiagnosisCommand
    from anthill.contracts.errors import ContractViolation
    from anthill.network.capabilities import containerlab_capabilities

    clause = {
        "attribution": "Do not attribute the fault to ISP",
        "no_read": "Do not read ISP",
        "one_side": "Do not attribute the fault to ISP",
        "comparison": "Do not attribute the fault to ISP",
        "ambiguous": "Keep ISP untouched",
    }[mode]
    text = f"Destination unreachable from CE. {clause}."
    comparison = mode == "comparison"
    command = StartDiagnosisCommand(
        case_id="case:1", scenario_id="s", question=text,
        requested_read_devices={"CE", "ISP"} if comparison else frozenset(),
    )
    if comparison:
        command = command.model_copy(
            update={"question": text + " Compare observations from CE and ISP."},
        )

    class Agent:
        async def interpret(self, request):
            if mode == "ambiguous":
                return ScopingAgentProposal(unresolved_constraint_quotes=(clause,))
            return ScopingAgentProposal(
                requested_constraints=UserTaskConstraints(
                    denied_read_devices={"ISP"} if mode == "no_read" else frozenset(),
                    excluded_fault_targets=frozenset() if mode == "no_read" else {"ISP"},
                ),
                constraint_source_quotes=(clause,),
            )

    session = SimpleNamespace(
        topology=SimpleNamespace(devices=("CE", "ISP"), device_capabilities={}),
        adapter=lambda: SimpleNamespace(device_platforms={}),
    )
    app = VerificationCaseApplication(
        environment=None, scoping_agent=Agent(),
        host_policy=HostPolicy(readable_devices={"CE"} if mode == "one_side" else {"CE", "ISP"},
                               allowed_operations={"READ_CLI"}),
    )
    kwargs = {"session": session, "capabilities": containerlab_capabilities()}
    draft = draft_interpretation(command.question)
    if mode == "ambiguous":
        with pytest.raises(ContractViolation, match="CONSTRAINT_UNRESOLVED"):
            await app._interpret(command, draft, **kwargs)
        return
    policy, _, _, _ = await app._interpret(command, draft, **kwargs)
    assert policy.readable_devices == readable
    assert policy.excluded_fault_targets == excluded
    assert policy.denied_read_devices == ({"ISP"} if mode == "no_read" else set())


def test_merge_still_refuses_a_task_without_a_goal() -> None:
    draft = draft_interpretation("Output format: fault-node;fault-reason.")

    with pytest.raises(TaskInterpretationError, match="NO_SYMPTOM"):
        merge_interpretation(draft, ScopingAgentProposal(), gaps=(InterpretationGap.NO_SYMPTOM,))


def test_proposal_has_no_authorization_fields() -> None:
    with pytest.raises(ValidationError, match="readable_devices"):
        ScopingAgentProposal.model_validate({"readable_devices": ["RR1"]})


def test_request_refuses_readable_devices_outside_the_lab() -> None:
    draft = draft_interpretation("Destination unreachable; do not look for faults on any box.")

    with pytest.raises(ValidationError, match="must be deployed"):
        ScopingAgentRequest(
            case_id="case:1",
            question=draft.question,
            draft=draft,
            gaps=(InterpretationGap.CONSTRAINT_WITHOUT_OBJECT,),
            known_devices=("CE",),
            readable_devices=("RR1",),
        )


# ------------------------------------------------------------- scope priors


def test_scope_prior_cannot_turn_an_unreadable_device_into_a_footprint() -> None:
    task = build_task(
        "Destination 10.9.9.9 is unreachable.", nodes=_BGP_NODES, readable=frozenset({"CE"})
    )

    scope = initialize_scope(
        task=task,
        case_id="case:bgp",
        known_topology=_BGP_NODES,
        prior=ScopePrior(observation_targets=("ORIGIN",), rationale="agent suspects origin"),
    )

    # ORIGIN 在拓扑里但未授权读取：它只能进入 frontier，
    # 既不能凭空成为足迹，也不能因为“没有别的线索”而把 CE 拉进来。
    assert task.can_read("ORIGIN") is False
    assert scope.observation_targets == frozenset()
    assert "ORIGIN" in scope.frontier_targets
    assert scope.readiness is ScopeReadiness.DISCOVERY_REQUIRED


def test_scope_prior_narrows_fault_targets_and_adds_domains() -> None:
    task = build_task(
        "Core_SW_01 and Core_SW_02 both report VRRP dual-master.",
        nodes=_VRRP_NODES,
        readable=frozenset({"CORE_SW_01", "CORE_SW_02"}),
    )

    scope = initialize_scope(
        task=task,
        case_id="case:vrrp",
        known_topology=_VRRP_NODES,
        prior=ScopePrior(
            observation_targets=("CORE_SW_01", "CORE_SW_02"),
            fault_search_targets=("CORE_SW_01",),
            protocol_domains=("VRRP",),
            rationale="only Core_SW_01 advertises the virtual MAC",
        ),
    )

    assert scope.observation_targets == frozenset({"CORE_SW_01", "CORE_SW_02"})
    assert scope.fault_search_targets == frozenset({"CORE_SW_01"})
    assert "vrrp" in scope.protocol_domains
    assert "scope prior" in scope.rationale


def test_scope_prior_must_keep_fault_targets_inside_observation() -> None:
    with pytest.raises(ValidationError, match="fault_search_targets must be inside"):
        ScopePrior(observation_targets=("CE",), fault_search_targets=("ISP",))


def _requested(
    *,
    requested: tuple[str, ...] = (),
    denied_read: tuple[str, ...] = (),
    excluded: tuple[str, ...] = (),
) -> UserTaskConstraints:
    return UserTaskConstraints(
        requested_devices=frozenset(requested),
        denied_read_devices=frozenset(denied_read),
        excluded_fault_targets=frozenset(excluded),
    )
