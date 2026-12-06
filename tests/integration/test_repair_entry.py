"""Repair through the production diagnosis Case, SQLite handoff and CLI."""

import json
import sqlite3
from asyncio import CancelledError
from collections import deque
from types import SimpleNamespace

import pytest
from native_tool_fixture import ScriptedVerificationFixture
from test_direct_conclude_e2e import DirectConclusionModel
from test_p4_a_1_vertical_slices import ENDPOINT, LAB, _app, inspect_stdout

from anthill.case.diagnosis_graph_export import load_snapshot
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import CaseRunResult, StartDiagnosisCommand
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import READ_CLI
from anthill.entrypoints import cli
from anthill.network.capabilities import READ_DEVICE_CONFIG, containerlab_capabilities
from anthill.network.environment import LabEnvironment
from anthill.repair.contracts import RepairTask
from anthill.repair.reading import RepairReader
from anthill.repair.workflow import RAA, RSA, RepairLimits, read_repair_run, run_repair

CASE_ID = "case:repair-integration"
TASK = RepairTask(
    case_id=CASE_ID, goal="Restore the target route", change_devices={"ce"},
    known_requirements=("Preserve the other route.",),
)
CONFIG = "route-map IMPORT deny 10\n match ip address prefix-list BLOCKED\n"
NEIGHBOR_CAPTURE = json.dumps({"padding": "x" * 4200, "neighbor": "archived-peer"})


class ConfigDiagnosis(ScriptedVerificationFixture, DirectConclusionModel):
    inspect_call = 3
    verifier_calls = 0

    async def propose(self, role, instructions, payload, schema):
        if role == "diagnosis.verifier":
            self.verifier_calls += 1
            evidence = next(
                row for row in payload["context"]["evidence_summary"]
                if row["evidence_id"] == self.config_ref
            )
            if self.verifier_calls == 1:
                return schema.model_validate({
                    "action": inspect_stdout(evidence["observation_id"], "route-map"),
                })
            return schema.model_validate(
                {
                    "action": {
                        "kind": "STOP",
                        "reason": "Checked the CE import policy.",
                        "assessments": [
                            {
                                "assessment": "SUPPORTED",
                                "basis_refs": [
                                    {
                                        "source": self.config_ref,
                                        "quote": payload["evidence_working_set"][0]["text"],
                                    }
                                ],
                                "explanation": (
                                    "The configuration contains the matching deny entry."
                                ),
                                "hypothesis_relations": [
                                    {
                                        "hypothesis_ref": "H",
                                        "relation": "SUPPORTS",
                                        "explanation": (
                                            "The applied import policy accounts for the missing "
                                            "route."
                                        ),
                                    }
                                ],
                            }
                        ],
                    }
                }
            )
        if role == "diagnosis.general" and self.calls < 2:
            self.calls += 1
            if self.calls == 1:
                return schema.model_validate({"action": {"kind": "READ_CLI", "request": {
                    "device": "CE", "command": "show running-config bgpd",
                    "purpose": "Inspect the import policy",
                }}})
            self.config_ref = payload["context_pack"]["evidence_summary"][0]["evidence_id"]
            return schema.model_validate({"action": {"kind": "READ_CLI", "request": {
                "device": "ISP", "command": "show ip ospf neighbor json",
                "purpose": "Check a neighboring device",
            }}})
        if role == "diagnosis.general" and self.calls == 3:
            self.calls += 1
            return schema.model_validate(
                {
                    "hypotheses": [
                        {
                            "ref": "H",
                            "mechanism": "The CE import policy filters the missing route",
                            "rationale": "The CE configuration contains a deny entry",
                            "fault_targets": ["CE"],
                        }
                    ],
                    "action": {
                        "kind": "VERIFY_OPEN",
                        "goal": {
                            "mode": "full_mechanism",
                            "hypothesis": "H",
                            "investigation_focus": "Does the CE import policy deny the route?",
                        },
                        "targets": [{"device": "CE"}],
                    },
                }
            )
        if role == "diagnosis.general":
            # Keep the existing scripted conclusion helper focused on the RCA evidence.
            pack = payload["context_pack"]
            payload = {**payload, "context_pack": {
                **pack, "evidence_summary": [
                    row for row in pack["evidence_summary"] if row["evidence_id"] == self.config_ref
                ],
            }}
        proposal = await super().propose(role, instructions, payload, schema)
        if role != "diagnosis.general":
            return proposal
        if proposal.action.kind == "INSPECT_EVIDENCE":
            evidence = payload["context_pack"]["evidence_summary"][0]
            return schema.model_validate({"action": inspect_stdout(evidence["observation_id"], "route-map")})
        body = proposal.model_dump(mode="json")
        [claim] = payload["feedback"].agent_assessment.basis_assessment_refs
        body["hypotheses"] = [{
            "ref": "H", "rationale": "The independent CE assessment supports this mechanism",
            "supports": [{"meaning": "The CE import policy denies the route", "basis_ids": [claim]}],
        }]
        body["action"]["anchors"][0].update({
            "kind": "CONFIGURATION", "localization": "CE route-map IMPORT deny 10",
            "contribution": "Observed import policy",
        })
        return schema.model_validate(body)


@pytest.fixture
async def diagnosed(tmp_path):
    model = ConfigDiagnosis(cli=True)
    app, store = _app(tmp_path, model, host_policy=HostPolicy(
        readable_devices=frozenset({"CE", "ISP"}),
        allowed_operations=frozenset({READ_CLI, READ_DEVICE_CONFIG}),
        allowed_config_sections=frozenset({"bgp"}),
    ))
    docker = tmp_path / "fake_docker_p4a1.py"
    docker.write_text(docker.read_text().replace(
        "    if 'interface' in cli:",
        f"    if 'running-config' in cli:\n        sys.stdout.write({CONFIG!r})\n"
        f"    elif 'ospf neighbor' in cli:\n        sys.stdout.write({NEIGHBOR_CAPTURE!r})\n"
        "    elif 'interface' in cli:",
    ))
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE_ID, scenario_id="scenario:repair-test", question="Why is the route missing?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED, result.rendered_answer
    return store, result.diagnosis_result


def candidate(ref, *, command="route-map IMPORT permit 10", device="CE"):
    return {"action": {
        "kind": "CANDIDATE", "summary": "Adjust local import policy",
        "changes": [{
            "device": device, "context": "IMPORT", "commands": [command],
            "description": "Adjust target route import",
        }],
        "expected_effects": ["Accept the target route"], "rationale": "The archive shows a deny",
        "evidence_refs": [ref], "assumptions": ["The historical policy still applies"],
    }}


def acceptable(ref):
    return {
        "assessment": "ACCEPTABLE", "summary": "Historically supported proposal",
        "effects": [{"description": "Target route would be accepted", "evidence_refs": [ref]}],
    }


class ScriptedRepair:
    def __init__(self, *steps):
        self.steps = deque(steps)
        self.roles = []

    def factory(self, audit, roles):
        self.audit = audit
        assert roles.get(RSA).definition_id == RSA
        assert roles.get(RAA).definition_id == RAA
        return self

    async def propose(self, role, instructions, payload, schema):
        self.roles.append(role)
        assert instructions
        expected, response = self.steps.popleft()
        assert role == expected
        return schema.model_validate(response(payload) if callable(response) else response)


def rows(run, kind):
    return [row for row in run["events"] if row["kind"] == kind]


def diagnosis_state(store):
    with store.transaction(write=False) as tx:
        return (
            tx.get(CASE_ID), tx.evidence(CASE_ID), tx.observations(CASE_ID),
            tx.diagnosis_events(CASE_ID),
        )


async def test_advisory_persists_without_mutating_diagnosis(diagnosed):
    store, rca = diagnosed
    [ref] = rca.evidence_ids
    before = diagnosis_state(store)
    graph_before = load_snapshot(store.path, CASE_ID).view("fault_causal")
    assert graph_before["edges"] == []

    def synthesize(payload):
        assert payload["diagnosis"]["configuration_anchors"][0]["evidence_ref"] == ref
        assert payload["diagnosis"]["mechanisms"] == rca.mechanisms
        assert payload["operator"]["change_devices"] == ["CE"]
        assert payload["baseline"]["freshness"] == "HISTORICAL_ONLY"
        assert any(gap.get("kind") == "causal_gap" for gap in payload["knowledge_gaps"])
        assert payload["explanation_graph"]["edges"]
        [evidence] = payload["relevant_evidence"]
        assert evidence["configuration_source"] is None
        assert evidence["raw_window"]["text"] == CONFIG
        return candidate(ref)

    def analyze(payload):
        assert payload["candidate_revision"] == 1
        assert payload["candidate"]["changes"][0]["commands"] == ["route-map IMPORT permit 10"]
        return acceptable(ref)

    first = ScriptedRepair((RSA, synthesize), (RAA, analyze))
    run = await run_repair(store, TASK, first.factory)
    assert not first.steps
    assert run["state"] == "FINISHED"
    assert rows(run, "candidate")[0]["candidate_revision"] == 1
    analysis, = rows(run, "analysis")
    assert analysis["candidate_revision"] == 1
    assert analysis["payload"]["method"] == "HISTORICAL_EVIDENCE_AND_CONFIGURATION_SEMANTICS"
    stop, = rows(run, "stopped")
    assert stop["payload"] == {
        "status": "ADVISORY", "reason": "ANALYSIS_ACCEPTABLE",
        "summary": "Historically supported proposal", "model_calls_used": 2,
        "candidate_revisions": 1, "baseline_freshness": "HISTORICAL_ONLY",
        "mode": "ADVISORY_ONLY", "candidate_applied": False, "formal_verification": False,
    }
    assert "text" not in run["input"]["initial_evidence"][0]["raw_window"]
    second = ScriptedRepair((RSA, synthesize), (RAA, analyze))
    other = await run_repair(store, TASK, second.factory)
    assert other["run_id"] != run["run_id"]
    assert read_repair_run(store, run["run_id"]) == run
    assert diagnosis_state(store) == before
    assert load_snapshot(store.path, CASE_ID).view("fault_causal") == graph_before


@pytest.mark.parametrize("same_commands", [False, True])
async def test_investigate_then_revise_and_reject_stale_analysis(diagnosed, same_commands):
    store, rca = diagnosed
    [ref] = rca.evidence_ids
    with store.transaction(write=False) as tx:
        extra, = [row.evidence_id for row in tx.evidence(CASE_ID) if row.evidence_id != ref]

    def investigate(payload):
        assert payload["candidate_revision"] == 1
        assert extra in {row["evidence_ref"] for row in payload["evidence_index"]}
        assert extra not in {row["evidence_ref"] for row in payload["relevant_evidence"]}
        return {
            "assessment": "NEEDS_INVESTIGATION", "summary": "Inspect neighboring capture",
            "evidence_query": {"evidence_ref": extra},
        }

    def require_revision(payload):
        assert payload["candidate_revision"] == 1
        [observation] = payload["additional_historical_evidence"]
        assert observation["evidence_ref"] == extra and observation["raw_window"]["text"]
        return {
            "assessment": "NEEDS_REVISION", "summary": "Preserve the shared policy",
            "issues": [{
                "severity": "MATERIAL", "description": "The broad change affects another use.",
                "evidence_refs": [extra],
            }],
        }

    def revise(payload):
        assert payload["revision_feedback"]["issues"][0]["evidence_refs"] == [extra]
        if same_commands:
            return candidate(extra)
        return candidate(ref, command="route-map IMPORT permit 5")

    def analyze_revised(payload):
        assert payload["candidate_revision"] == 2
        assert payload["revision_feedback"] is None
        run_id = model.audit.run_id
        current = read_repair_run(store, run_id)
        with pytest.raises(ContractViolation, match="REPAIR_RUN_OR_CANDIDATE_CHANGED"):
            with store.transaction() as tx:
                tx.append_repair_event(
                    run_id, expected_sequence=len(current["events"]), candidate_revision=1,
                    kind="analysis", payload=acceptable(ref),
                )
        return acceptable(ref)

    model = ScriptedRepair(
        (RSA, candidate(ref)), (RAA, investigate), (RAA, require_revision),
        (RSA, revise), (RAA, analyze_revised),
    )
    run = await run_repair(store, TASK, model.factory)
    assert [event["candidate_revision"] for event in rows(run, "candidate")] == [1, 2]
    assert [event["candidate_revision"] for event in rows(run, "analysis")] == [1, 1, 2]
    assert rows(run, "evidence_lookup")[0]["payload"]["new_material"] is True
    assert rows(run, "stopped")[0]["candidate_revision"] == 2


async def test_invalid_proposals_get_feedback_and_can_be_corrected(diagnosed):
    store, rca = diagnosed
    [ref] = rca.evidence_ids
    empty = candidate(ref)
    empty["action"]["changes"] = []

    def invented_ref(payload):
        assert payload["host_feedback"].startswith("INVALID_PROPOSAL")
        return candidate("ev:invented")

    def wrong_device(payload):
        assert payload["host_feedback"].startswith("INVALID_EVIDENCE_REF")
        return candidate(ref, device="ISP")  # Readable for diagnosis, outside repair change scope.

    def corrected(payload):
        assert payload["host_feedback"].startswith("CHANGE_OUTSIDE_AUTHORIZED_DEVICES")
        return candidate(ref)

    def incorrect_analysis(payload):
        indexed = {row["evidence_ref"] for row in payload["evidence_index"]}
        undelivered, = indexed - {ref}
        observation_ref = payload["relevant_evidence"][0]["observation_id"]
        return {
            **acceptable(undelivered),
            "issues": [{"description": "A concern", "severity": "RISK",
                        "evidence_refs": [observation_ref]}],
        }

    def correct_analysis(payload):
        feedback = payload["host_feedback"]
        assert feedback.startswith("INVALID_EVIDENCE_REF")
        details = json.loads(feedback[feedback.index("{"):])
        assert len(details["invalid_refs"]) == 2
        assert payload["relevant_evidence"][0]["observation_id"] in details["invalid_refs"]
        assert details["allowed_refs"] == [ref]
        assert payload["candidate_revision"] == 1
        return acceptable(details["allowed_refs"][0])

    model = ScriptedRepair(
        (RSA, empty), (RSA, invented_ref), (RSA, wrong_device), (RSA, corrected),
        (RAA, incorrect_analysis), (RAA, correct_analysis),
    )
    run = await run_repair(
        store, TASK, model.factory, limits=RepairLimits(consecutive_no_progress=4),
    )
    rejections = rows(run, "proposal_rejected")
    assert len(rejections) == 4
    assert rejections[-1]["candidate_revision"] == 1
    rejection = rejections[-1]["payload"]
    indexed_but_undelivered, = [
        row.evidence_id for row in diagnosis_state(store)[1] if row.evidence_id != ref
    ]
    assert indexed_but_undelivered in rejection["invalid_refs"]
    assert len(rejection["invalid_refs"]) == 2
    assert rejection["allowed_refs"] == [ref]
    feedback = rejection["feedback"]
    assert json.loads(feedback[feedback.index("{"):]) == {
        "invalid_refs": rejection["invalid_refs"], "allowed_refs": rejection["allowed_refs"],
    }
    assert len(rows(run, "candidate")) == len(rows(run, "analysis")) == 1
    assert rows(run, "stopped")[0]["payload"]["status"] == "ADVISORY"


@pytest.mark.parametrize("repeat_after_feedback", [False, True])
async def test_cross_role_duplicate_page_reuses_archive(
    diagnosed, monkeypatch, repeat_after_feedback,
):
    store, rca = diagnosed
    [ref] = rca.evidence_ids
    [extra] = [row.evidence_id for row in diagnosis_state(store)[1] if row.evidence_id != ref]
    tail_reads = []
    read_raw = store.read_raw_output

    def count_tail_reads(*args, **kwargs):
        if kwargs.get("byte_range", (None,))[0] == 4096:
            tail_reads.append(kwargs["byte_range"])
        return read_raw(*args, **kwargs)

    monkeypatch.setattr(store, "read_raw_output", count_tail_reads)
    query = {"evidence_ref": extra, "byte_offset": 4096}
    investigate = {
        "assessment": "NEEDS_INVESTIGATION", "summary": "Look at the archived tail",
        "evidence_query": query,
    }

    def repeat_page(payload):
        assert payload["candidate_revision"] == 1
        [material] = payload["additional_historical_evidence"]
        assert material["evidence_ref"] == extra
        assert material["raw_window"]["text"] == NEIGHBOR_CAPTURE[4096:]
        return investigate

    def use_feedback(payload):
        assert payload["candidate_revision"] == 1
        feedback = payload["host_feedback"]
        assert "HISTORICAL_EVIDENCE_ALREADY_DELIVERED" in feedback
        assert f"{extra} bytes [4096, {len(NEIGHBOR_CAPTURE)})" in feedback
        return investigate if repeat_after_feedback else acceptable(extra)

    model = ScriptedRepair(
        (RSA, {"action": {"kind": "INSPECT_EVIDENCE", "query": query}}),
        (RSA, candidate(ref)), (RAA, repeat_page), (RAA, use_feedback),
    )
    run = await run_repair(store, TASK, model.factory)
    assert not model.steps
    assert tail_reads == [(4096, len(NEIGHBOR_CAPTURE))]
    lookups = rows(run, "evidence_lookup")
    assert [row["payload"]["new_material"] for row in lookups] == (
        [True, False, False] if repeat_after_feedback else [True, False]
    )
    assert [row["payload"]["already_delivered"] for row in lookups] == (
        [False, True, True] if repeat_after_feedback else [False, True]
    )
    expected = "NO_PROGRESS" if repeat_after_feedback else "ANALYSIS_ACCEPTABLE"
    assert rows(run, "stopped")[0]["payload"]["reason"] == expected


async def test_unavailable_historical_query_returns_unresolved(diagnosed):
    store, rca = diagnosed
    [ref] = rca.evidence_ids
    model = ScriptedRepair((RSA, candidate(ref)), (RAA, {
        "assessment": "NEEDS_INVESTIGATION", "summary": "Need another observation",
        "unresolved_questions": ["Has the policy drifted?"],
        "evidence_query": {"evidence_ref": "absent"},
    }))
    run = await run_repair(store, TASK, model.factory)
    assert not model.steps and model.roles == [RSA, RAA]
    lookup, = rows(run, "evidence_lookup")
    assert lookup["payload"]["new_material"] is False
    assert lookup["payload"]["already_delivered"] is False
    assert rows(run, "stopped")[0]["payload"]["reason"] == "HISTORICAL_EVIDENCE_GAP"


@pytest.mark.parametrize(
    ("limits", "reason", "expected_calls"),
    [
        (RepairLimits(model_calls=1), "MODEL_CALL_BUDGET_EXHAUSTED", 1),
        (RepairLimits(candidate_revisions=1), "CANDIDATE_REVISION_LIMIT", 2),
        (RepairLimits(), "NO_PROGRESS", 4),
    ],
)
async def test_budget_revision_limit_and_duplicate_changes(
    diagnosed, limits, reason, expected_calls,
):
    store, rca = diagnosed
    [ref] = rca.evidence_ids
    duplicate = candidate(ref)
    duplicate["action"]["rationale"] = "Different wording, same commands"
    model = ScriptedRepair(
        (RSA, candidate(ref)),
        (RAA, {
            "assessment": "NEEDS_REVISION", "summary": "Overbroad change",
            "issues": [{"severity": "MATERIAL", "description": "Rejects another requirement"}],
        }),
        (RSA, duplicate), (RSA, duplicate),
    )
    run = await run_repair(store, TASK, model.factory, limits=limits)
    stop = rows(run, "stopped")[0]["payload"]
    assert stop["reason"] == reason
    assert stop["model_calls_used"] == expected_calls
    assert stop["status"] == "UNRESOLVED"
    assert len(rows(run, "candidate")) == 1


@pytest.mark.parametrize("allow_raw", [True, False])
async def test_missing_terminal_graph_and_raw_are_visible_gaps(diagnosed, allow_raw):
    store, rca = diagnosed
    [ref] = rca.evidence_ids
    with sqlite3.connect(store.path) as db:
        db.execute(
            "DELETE FROM diagnosis_events WHERE case_id = ? AND "
            "json_extract(payload, '$.kind') = 'diagnosis_stopped'", (CASE_ID,),
        )

    def respond(payload):
        assert payload["explanation_graph"] is None
        assert payload["knowledge_gaps"][0]["code"] == "TERMINAL_GRAPH_UNAVAILABLE"
        if allow_raw:
            assert payload["relevant_evidence"][0]["raw_window"]["text"] == CONFIG
            return candidate(ref)
        assert payload["relevant_evidence"][0]["raw_gap"] == "RAW_OUTPUT_DISABLED"
        assert "raw_window" not in payload["relevant_evidence"][0]
        return {"action": {"kind": "UNRESOLVED", "reason": "Configuration text is missing."}}

    run = await run_repair(
        store, TASK, ScriptedRepair((RSA, respond), (RAA, acceptable(ref))).factory,
        allow_raw_output=allow_raw,
    )
    expected = "ANALYSIS_ACCEPTABLE" if allow_raw else "SYNTHESIS_UNRESOLVED"
    assert rows(run, "stopped")[0]["payload"]["reason"] == expected


async def test_interruption_preserves_candidate_and_can_be_read_through_cli(
    diagnosed, capsys,
):
    store, rca = diagnosed
    [ref] = rca.evidence_ids

    def interrupted(_payload):
        raise CancelledError

    model = ScriptedRepair((RSA, candidate(ref)), (RAA, interrupted))
    with pytest.raises(CancelledError):
        await run_repair(store, TASK, model.factory)
    run = read_repair_run(
        SQLiteDomainStore(store.path, read_only=True), model.audit.run_id,
    )
    assert run["state"] == "INCOMPLETE"
    assert len(rows(run, "candidate")) == 1
    assert not rows(run, "analysis") and not rows(run, "stopped")
    assert await cli._repair(cli.build_parser().parse_args([
        "repair", "--state-db", str(store.path), "--run-id", model.audit.run_id,
    ])) == 0
    assert json.loads(capsys.readouterr().out) == run


async def test_cli_requires_explicit_change_scope_and_runs_scripted_repair(
    diagnosed, monkeypatch, capsys,
):
    store, rca = diagnosed
    [ref] = rca.evidence_ids
    model = ScriptedRepair((RSA, candidate(ref)), (RAA, acceptable(ref)))
    monkeypatch.setattr(cli, "build_repair_model", lambda *args: (model.factory, True))
    argv = [
        "repair", "--state-db", str(store.path), "--case-id", CASE_ID, "--goal", TASK.goal,
    ]
    with pytest.raises(ValueError, match="at least one --change-device"):
        await cli._repair(cli.build_parser().parse_args(argv))
    assert model.roles == []
    assert await cli._repair(cli.build_parser().parse_args([*argv, "--change-device", "CE"])) == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert f"repair_run_id={result['run_id']}" in captured.err
    assert rows(result, "stopped")[0]["payload"]["status"] == "ADVISORY"


@pytest.mark.parametrize(("diagnose", "repair"), [(True, True), (True, False), (False, True)])
async def test_containerlab_pipeline_loads_dotenv_and_selects_stages(
    diagnosed, monkeypatch, capsys, tmp_path, diagnose, repair,
):
    store, rca = diagnosed
    case = diagnosis_state(store)[0]
    [ref] = rca.evidence_ids
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({
        "scenario_id": "scenario:repair-test",
        "task": {"question": case.task.question},
        "repair": {
            "change_devices": ["CE", "ISP"], "goal": TASK.goal,
            "known_requirements": list(TASK.known_requirements),
        },
    }))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANTHILL_DIAGNOSE", raising=False)
    monkeypatch.delenv("ANTHILL_REPAIR", raising=False)
    (tmp_path / ".env").write_text(f"ANTHILL_DIAGNOSE={diagnose}\nANTHILL_REPAIR={repair}\n")

    class Diagnosis:
        async def start(self, command):
            assert command.question == case.task.question
            return CaseRunResult(case_id=CASE_ID, status=CaseStatus.COMPLETED, diagnosis_result=rca)

    def build(**options):
        assert diagnose
        assert options["dotenv_path"].name == ".env"
        return Diagnosis()

    def synthesize(payload):
        assert payload["operator"]["change_devices"] == ["CE"]
        assert payload["operator"]["goal"] == TASK.goal
        assert payload["operator"]["known_requirements"] == list(TASK.known_requirements)
        assert payload["relevant_evidence"][0]["raw_window"]["text"] == CONFIG
        return candidate(ref)

    model = ScriptedRepair((RSA, synthesize), (RAA, acceptable(ref)))

    def build_repair(*_args):
        assert repair
        return model.factory, True

    monkeypatch.setattr(cli, "build_application", build)
    monkeypatch.setattr(cli, "build_repair_model", build_repair)
    argv = [
        "diagnose", "--execute", "--live-agents", "--input", str(scenario),
        "--state-db", str(store.path),
    ]
    assert await cli._diagnose(cli.build_parser().parse_args(argv)) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["case_id"] == CASE_ID
    if repair:
        run = output["repair"] if diagnose else output
        assert rows(run, "stopped")[0]["payload"]["status"] == "ADVISORY"
        assert model.roles == [RSA, RAA]
    else:
        assert output["status"] == "COMPLETED"
        assert "repair" not in output
        assert model.roles == []


def test_repair_config_sections_reflect_effective_permission():
    task = SimpleNamespace(
        allowed_operations=frozenset({READ_DEVICE_CONFIG}), denied_operations=frozenset(),
        allowed_config_sections=frozenset({"bgp", "all"}), denied_config_sections=frozenset(),
    )
    reader = RepairReader.__new__(RepairReader)
    reader.handoff = SimpleNamespace(case=SimpleNamespace(task=task))
    reader.capabilities = containerlab_capabilities()
    reader.permissions = ReadPermissionPolicy({READ_DEVICE_CONFIG}, allowed_config_sections={"bgp"})
    assert reader.config_sections == {"bgp"}
    task.denied_config_sections = frozenset({"bgp"})
    assert reader.config_sections == set()
    task.denied_config_sections = frozenset()
    task.denied_operations = frozenset({READ_DEVICE_CONFIG})
    assert reader.config_sections == set()


async def test_both_repair_roles_read_through_case_gateway(diagnosed, tmp_path):
    store, rca = diagnosed
    [ref] = rca.evidence_ids
    before_case, _, _, before_trace = diagnosis_state(store)
    connector = LabEnvironment(
        lab_name=LAB, docker_endpoint=ENDPOINT, engine_id="eng-p4a1",
        docker_cli=str(tmp_path / "fake_docker_p4a1.py"),
    ).connect
    allowed_read = {"device": "ISP", "command": "show ip ospf neighbor json"}
    denied_read = {"device": "CE", "command": "configure terminal"}
    ra_read = {
        "device": "CE", "operation": READ_DEVICE_CONFIG, "args": {"section": "bgp"},
    }

    def issue(payload):
        assert READ_DEVICE_CONFIG in payload["device_reads"]["operations"]
        assert payload["device_reads"]["config_sections"] == ["bgp"]
        assert payload["host_feedback"].startswith("REPAIR_READ_PERMISSION_DENIED")
        return {"action": {"kind": "READ_CLI", "request": allowed_read}}

    def propose_candidate(payload):
        [material] = payload["additional_historical_evidence"]
        assert material["device"] == "ISP"
        assert material["acquisition"] == "REPAIR_DEVICE_READ"
        return candidate(material["evidence_ref"])

    def analyze(payload):
        assert READ_DEVICE_CONFIG in payload["device_reads"]["operations"]
        assert payload["device_reads"]["config_sections"] == ["bgp"]
        feedback = payload["host_feedback"]
        assert feedback.startswith("REPAIR_READ_COMMAND_DENIED")
        assert '"device": "CE"' in feedback and denied_read["command"] in feedback
        assert "Do not retry this request" in feedback and "UNRESOLVED" in feedback
        assert payload["device_reads"]["denied_requests"] == [denied_read]
        return {
            "assessment": "NEEDS_INVESTIGATION", "summary": "Confirm CE configuration",
            "read_request": ra_read,
        }

    def repeat_read(payload):
        assert payload["device_reads"]["denied_requests"] == [denied_read]
        assert payload["additional_historical_evidence"][-1]["operation"] == READ_DEVICE_CONFIG
        return {
            "assessment": "NEEDS_INVESTIGATION", "summary": "Repeat the same read",
            "read_request": ra_read,
        }

    def accept(payload):
        assert payload["candidate_revision"] == 1
        feedback = payload["host_feedback"]
        assert feedback.startswith("REPAIR_READ_ALREADY_REQUESTED")
        assert '"device": "CE"' in feedback and READ_DEVICE_CONFIG in feedback
        rsa, *raa = payload["additional_historical_evidence"]
        assert rsa["evidence_ref"] != ref
        material = next(item for item in raa if item["raw_window"]["text"] == CONFIG)
        assert material["operation"] == READ_DEVICE_CONFIG and material["evidence_ref"] != ref
        assert material["evidence_ref"] in feedback
        return acceptable(material["evidence_ref"])

    model = ScriptedRepair(
        (RSA, {"action": {"kind": "READ_CLI", "request": {
            "device": "ORIGIN", "command": allowed_read["command"],
        }}}),
        (RSA, issue), (RSA, propose_candidate),
        (RAA, {
            "assessment": "NEEDS_INVESTIGATION", "summary": "Disallowed command",
            "read_request": denied_read,
        }),
        (RAA, analyze), (RAA, repeat_read), (RAA, accept),
    )
    run = await run_repair(
        store, TASK, model.factory, connect_reader=connector,
        limits=RepairLimits(network_reads=2),
    )
    readings = [event["payload"] for event in rows(run, "network_read")]
    assert [x["code"] for x in readings] == [
        "REPAIR_READ_PERMISSION_DENIED", "ACQUIRED", "REPAIR_READ_COMMAND_DENIED", "ACQUIRED",
        "REPAIR_READ_ALREADY_REQUESTED",
    ]
    assert readings[-1]["existing_evidence_refs"] == readings[3]["evidence_refs"]
    assert any(
        event["payload"].get("denied_request") == denied_read
        for event in rows(run, "proposal_rejected")
    )
    with store.transaction(write=False) as tx:
        assert tx.get(CASE_ID) == before_case
        assert tx.diagnosis_events(CASE_ID) == before_trace
        assert tx.observation(CASE_ID, readings[1]["observation_ref"]).initiator == RSA
        assert tx.observation(CASE_ID, readings[3]["observation_ref"]).initiator == RAA
        assert {ref for read in readings for ref in read["evidence_refs"]} <= {
            row.evidence_id for row in tx.evidence(CASE_ID)
        }
    stop = rows(run, "stopped")[0]["payload"]
    assert stop["network_reads_used"] == 2 and stop["status"] == "ADVISORY"
