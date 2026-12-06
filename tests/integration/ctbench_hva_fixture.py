"""Prepare the issued Q1 verification task in a fresh Case, using public captures."""

import json
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from test_hva_verification_update import prepare_independent_hva
from test_runtime_p01 import FIXTURE_QUOTAS

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.application import VerificationCaseApplication
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource
from anthill.contracts.goals import VerificationAssignment
from anthill.contracts.network import READ_CLI
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import Q1_COMMANDS, Q1_DEVICES
from anthill.network.capabilities import CapabilityRegistry

HVA_QUOTAS = {
    **FIXTURE_QUOTAS,
    BudgetResource.MODEL_RAW_BYTES: 192 * 1024,
    BudgetResource.ARCHIVE_SCAN_BYTES: 128 * 1024,
}


@dataclass(frozen=True)
class Q1Capture:
    device: str
    command: str
    digest: str
    size: int


@dataclass(frozen=True)
class Q1Inputs:
    source: Path
    public: CTBenchCase
    domains: frozenset[str]
    assignment: VerificationAssignment
    action: dict
    reasoning: dict
    captures: tuple[Q1Capture, ...]
    source_events: dict[str, int]

    @property
    def quotas(self):
        reads = HVA_QUOTAS[BudgetResource.NETWORK_READ] + len(self.captures)
        return {
            **HVA_QUOTAS,
            BudgetResource.NETWORK_READ: reads,
        }


def load_q1_inputs(directory: Path):
    public = CTBenchCase(**json.loads((directory / "public_question.json").read_text("utf-8")))
    source = SQLiteDomainStore(directory / "state.sqlite3", read_only=True)
    with source.transaction(write=False) as tx:
        [case_id] = tx.case_ids()
        case = tx.get(case_id)
        events = tx.diagnosis_events(case_id)
        scope = tx.scope(case_id)
        [inventory] = tx.inventories(case_id)
        evidence = {row.evidence_id: row for row in tx.evidence(case_id)}
    excluded = frozenset(item.upper() for item in public.excluded_fault_devices)
    started = next(row["payload"] for row in events if row["kind"] == "diagnosis_started")
    if (
        public.question_number != 1 or public.question != case.task.question
        or public.scenario_id != started["scenario_id"]
        or excluded != case.task.excluded_fault_targets
        or case.task.readable_devices != Q1_DEVICES
        or case.task.allowed_operations - case.task.denied_operations != {READ_CLI}
        or inventory.lab_name != "ctbench-q1" or inventory.devices != Q1_DEVICES
        or not inventory.config_epoch
    ):
        raise ValueError("Archived Q1 public task or authorized scope has changed")

    assigned_at, payload = [
        (index, row["payload"]) for index, row in enumerate(events)
        if row["kind"] == "verification_assignment"
    ][-1]
    issued = VerificationAssignment.model_validate(payload)
    goal_at, turn = next(
        (index, row["payload"]) for index, row in enumerate(events[:assigned_at])
        if row["kind"] == "diagnosis_turn"
        and row["payload"].get("verification_goal_id") == issued.goal.goal_id
    )
    action = turn["action"]
    [hypothesis_ref] = issued.goal.hypothesis_refs
    [question_ref] = issued.goal.critical_unknown_refs
    reasoning_at, hypothesis = next(
        (index, hypothesis)
        for index, row in reversed(list(enumerate(events[:goal_at])))
        if row["kind"] == "diagnosis_turn"
        for hypothesis in row["payload"].get("hypotheses", ())
        if hypothesis["ref"] == hypothesis_ref
    )
    question = next(
        question for row in reversed(events[:goal_at]) if row["kind"] == "diagnosis_turn"
        for question in row["payload"].get("critical_unknowns", ())
        if question["ref"] == question_ref
    )
    if (
        action["kind"] != "VERIFY_OPEN" or action["goal"]["mode"] != "full_mechanism"
        or action.get("parent_goal_ref") or action.get("object_refs")
        or action["goal"]["hypothesis"] != hypothesis_ref
        or action["question_ref"] != question_ref or issued.goal.case_id != case_id
        or tuple(action["evidence_refs"]) != issued.goal.evidence_refs
    ):
        raise ValueError("Archived Q1 parent turn does not match the issued verification task")
    reasoning = {
        "hypotheses": [{
            **{key: hypothesis[key] for key in (
                "mechanism", "rationale", "fault_targets", "investigation_priority",
            )},
            "ref": "local:h", "unknowns": hypothesis["unresolved_preconditions"],
        }],
        "questions": [{
            **{key: question[key] for key in ("question", "investigation_value", "target_objects")},
            "ref": "local:q", "hypothesis_refs": ["local:h"],
        }],
    }
    captures = []
    state_epoch = None
    for ref in issued.goal.evidence_refs:
        row = evidence[ref]
        observation, raw = source.authorized_raw_ref(case, row.observation_id, "stdout")
        command = observation.request.args["command"]
        if state_epoch is None:
            state_epoch = row.version.state_epoch
        if (
            observation.status.value != "SUCCEEDED" or observation.truncated
            or observation.payload.get("source") != "CTBENCH_STATIC_REPLAY"
            or row.fact.get("kind") != "raw_cli" or observation.device not in Q1_DEVICES
            or command not in Q1_COMMANDS or raw.capture_complete is not True
            or not state_epoch
            or (row.version.config_epoch, row.version.state_epoch)
            != (inventory.config_epoch, state_epoch)
            or observation.payload.get("config_epoch") != inventory.config_epoch
            or observation.payload.get("state_epoch") != state_epoch
        ):
            raise ValueError("Archived Q1 evidence is not a complete authorized CLI capture")
        source.raw_outputs(case_id).read_capture(
            raw.digest, raw.captured_bytes, account=lambda _: None,
        )
        captures.append(Q1Capture(observation.device, command, raw.digest, raw.captured_bytes))
    return Q1Inputs(directory, public, scope.protocol_domains, issued, action, reasoning, tuple(captures), {
        "reasoning": reasoning_at + 1, "goal": goal_at + 1, "assignment": assigned_at + 1,
    })


async def run_q1_hva(run_dir, monkeypatch, inputs, environment, model_factory):
    store = SQLiteDomainStore(run_dir / "p01.db")
    command = StartDiagnosisCommand(
        case_id=f"case:ctbench-q1-hva:{uuid4().hex}", scenario_id=inputs.public.scenario_id,
        question=inputs.public.question, requested_read_devices=Q1_DEVICES,
        protocol_domains=inputs.domains,
    )
    app = VerificationCaseApplication(
        environment=environment, capabilities=CapabilityRegistry(()),
        host_policy=HostPolicy(
            readable_devices=Q1_DEVICES, allowed_operations=frozenset({READ_CLI}),
            excluded_fault_targets=frozenset(
                item.upper() for item in inputs.public.excluded_fault_devices
            ),
        ),
        domain_store=store, allow_model_raw_output=True, scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=model_factory,
        quotas=inputs.quotas, first_action_batch=False,
    )

    def verification(refs):
        with store.transaction(write=False) as tx:
            case = tx.get(command.case_id)
            scope = tx.scope(command.case_id)
            observations = tx.observations(command.case_id)
            evidence = {
                row.observation_id: row.evidence_id for row in tx.evidence(command.case_id)
                if row.fact.get("kind") == "raw_cli"
            }
        if (
            scope.observation_targets != Q1_DEVICES
            or scope.fault_search_targets != Q1_DEVICES - case.task.excluded_fault_targets
        ):
            raise ValueError("Fresh Q1 Case has a different read or attribution boundary")
        observed = {
            (row.device, row.request.args["command"]): row for row in observations
            if row.request is not None and row.request.operation == READ_CLI
        }
        selected = []
        for capture in inputs.captures:
            row = observed[capture.device, capture.command]
            _, raw = store.authorized_raw_ref(case, row.observation_id, "stdout")
            if (raw.digest, raw.captured_bytes, raw.capture_complete) != (
                capture.digest, capture.size, True,
            ):
                raise ValueError(f"Q1 replay capture changed: {capture.device} {capture.command}")
            selected.append(evidence[row.observation_id])
        return {
            **{key: value for key, value in inputs.action.items() if key != "kind"},
            "goal": {**inputs.action["goal"], "hypothesis": refs["local:h"]},
            "question_ref": refs["local:q"], "evidence_refs": selected,
        }

    prepare_independent_hva(monkeypatch, inputs.reasoning, verification, cli_reads=[
        {"device": capture.device, "command": capture.command,
         "purpose": "Stage the archived Q1 input."}
        for capture in inputs.captures
    ])
    return await app.start(command), store


def check_q1_assignment(store, case_id, assignment_ref, inputs, call_limit):
    with store.transaction(write=False) as tx:
        issued = next(
            VerificationAssignment.model_validate(row["payload"])
            for row in tx.diagnosis_events(case_id)
            if row["kind"] == "verification_assignment"
            and row["payload"]["assignment_ref"] == assignment_ref
        )
    historical = inputs.assignment
    authority = {"allowed_operations", "observation_operations", "cli_capture_commands",
                 "normalized_config_devices", "allow_decisive_claims"}
    goal = {"question", "proposition", "purpose", "verification_scope", "causal_scope",
            "expected_decision_impact", "assessment_scope"}
    fresh_scope, archived_scope = issued.granted_scope, historical.granted_scope
    if (
        issued.model_dump(include=authority) != historical.model_dump(include=authority)
        or issued.goal.model_dump(include=goal) != historical.goal.model_dump(include=goal)
        or fresh_scope.targets != archived_scope.targets
        or fresh_scope.observation_targets != archived_scope.observation_targets
        or fresh_scope.fault_search_targets != archived_scope.fault_search_targets
        or len(issued.goal.evidence_refs) != len(inputs.captures)
        or len(issued.goal.critical_unknown_refs) != 1
        or set(issued.goal.evidence_refs) & set(historical.goal.evidence_refs)
        or issued.assignment_ref == historical.assignment_ref
    ):
        raise ValueError("Fresh Assignment differs from the archived Q1 authorization semantics")
    expected = {**HVA_QUOTAS, BudgetResource.LLM_CALL: call_limit}
    actual = {quota.resource: quota.limit for quota in issued.budget.quotas}
    if actual != expected:
        raise ValueError(f"Q1 HVA lease differs from the planned quotas: {actual}")
