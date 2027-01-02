"""Run real DSH admission against a local, scripted Messages transport."""

import json
from types import SimpleNamespace

import httpx
import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.agents.scoping.merge import TaskInterpretationProposal, merge_interpretation
from anthill.case.records import OutputSpec
from anthill.entrypoints.input import StartDiagnosisCommand, freeze_task
from anthill.entrypoints.interpretation import TaskInterpretationError, draft_interpretation
from anthill.entrypoints.task_admission import interpret_request
from anthill.host.budget import BudgetLedger, BudgetResource
from anthill.host.harness import assignment
from anthill.host.history import GENERAL, SCOPING
from anthill.infrastructure.agent_backends.deepseek_live import LiveHarness
from anthill.infrastructure.agent_backends.messages_mock import completion

SLOW = (
    "Access from EMPLOYEE_WIFI_CLIENT02 to GoogleWebServer01(114.114.114.114) "
    "is slow or may even fail"
)
QUESTION = (
    "Route fault examples:\nExample01;192.168.1.1;blackhole route\n"
    + SLOW
    + ", based on the current configuration framework, provide a minimal set "
    "of fault root causes."
)
REPORT = dict(
    description="访问缓慢，甚至可能失败",
    source_quote=SLOW,
    object_hints=["EMPLOYEE_WIFI_CLIENT02", "GoogleWebServer01", "114.114.114.114"],
)


@pytest.fixture
def intake(tmp_path, monkeypatch):
    binary = tmp_path / "bin" / "dsh"
    binary.parent.mkdir()
    binary.touch()
    (tmp_path / "package.json").write_text('{"name":"@deepseek-ai/dsh","version":"0.4.0-rc.2"}')
    calls, replies = [], []

    async def post(client, url, *, headers, content):
        body = json.loads(content)
        calls.append(body)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        action = ("interpret_task", reply) if isinstance(reply, dict) else reply
        data = "".join(completion(len(calls), action, 31))
        if reply == "missing usage":
            data = data.replace('"input_tokens": 31', '"unknown": 31')
        return httpx.Response(200, text=data, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    model = LiveHarness(binary, "dummy", tmp_path, roles=AgentRoleRegistry.from_package())
    budget = BudgetLedger({BudgetResource.LLM_CALL: 2, BudgetResource.LLM_TOKEN: None})

    async def run(question=QUESTION, *, output_spec=None):
        command = StartDiagnosisCommand(case_id="case", question=question, output_spec=output_spec)
        policy, result, _, seeds = await interpret_request(
            command,
            session=SimpleNamespace(directory=SimpleNamespace(devices=("R1", "R2", "R3"))),
            model=model,
            budget=budget,
        )
        return freeze_task(command=command, interpretation=result, policy=policy, seed_hints=seeds)

    return run, replies, calls, budget


async def test_q45_full_question_and_grounded_hints(intake, tmp_path, monkeypatch):
    run, replies, calls, budget = intake
    replies.append(dict(symptoms=[REPORT]))

    def forbidden(*args, **kwargs):
        pytest.fail("DSH must not derive symptoms or leads from text patterns")

    monkeypatch.setattr("anthill.entrypoints.interpretation._symptoms", forbidden)
    monkeypatch.setattr("anthill.entrypoints.interpretation.object_hints", forbidden)
    monkeypatch.setattr("anthill.entrypoints.task_admission.extract_seeds", forbidden)
    spec = OutputSpec(format="lines", fields=("node", "reason"))
    task = await run(output_spec=spec)
    assert task.output_spec == spec
    assert len(calls) == 1
    body = calls[0]
    assert [t["name"] for t in body["tools"]] == ["interpret_task"]
    schema = body["tools"][0]["input_schema"]
    assert set(schema["properties"]) == {
        "symptoms",
        "requested_constraints",
        "constraint_source_quotes",
        "unresolved_constraint_quotes",
    }
    assert schema["required"] == ["symptoms"]
    assert schema["additionalProperties"] is False
    for field in ("seed_hints", "output_spec", "confidence_notes"):
        assert field not in body["system"] and field not in json.dumps(schema)
    assert json.loads(body["messages"][0]["content"]) == {
        "question": QUESTION,
        "readable_devices": ["R1", "R2", "R3"],
    }
    assert budget.used == {BudgetResource.LLM_CALL: 1, BudgetResource.LLM_TOKEN: 51}
    assert len(list((tmp_path / "sdk").glob("*.response.sse"))) == 1
    assert task.scope_seeds == tuple(REPORT["object_hints"])
    assert task == type(task).model_validate_json(task.model_dump_json())
    assert task.goal.symptoms[0].source_quote == SLOW
    for role in (SCOPING, GENERAL):
        prompt = assignment(task, role, [], True)
        assert prompt["question"] == QUESTION
        assert prompt["symptoms"] == [REPORT["description"]]


async def test_known_wording_still_uses_scoping_and_preserves_authority(intake):
    run, replies, calls, _ = intake
    first = "R1 is unreachable"
    second = "切换后吞吐量下降"
    text = f"{first}. {second}。Do not read R2. Do not look for faults on R3."
    replies.append(
        dict(
            symptoms=[
                dict(description=first, source_quote=first, object_hints=["R1"]),
                dict(description=second, source_quote=second),
            ]
        )
    )
    task = await run(text)
    assert len(calls) == 1
    assert [s.description for s in task.goal.symptoms] == [first, second]
    assert task.readable_devices == {"R1", "R3"}
    assert task.excluded_fault_targets == {"R3"}
    assert task.scope_seeds == ("R1",)


async def test_invalid_sources_corrected_once_and_metered(intake):
    run, replies, calls, budget = intake
    replies.extend(
        [
            dict(
                symptoms=[dict(REPORT, source_quote="invented", object_hints=["ghost"])],
                constraint_source_quotes=["other"],
            ),
            dict(symptoms=[REPORT]),
        ]
    )
    task = await run()
    assert task.scope_seeds == tuple(REPORT["object_hints"])
    feedback = json.loads(calls[1]["messages"][0]["content"])["feedback"]
    for field in (
        "symptoms[0].source_quote",
        "symptoms[0].object_hints[0]",
        "constraint_source_quotes[0]",
    ):
        assert field in feedback
    assert budget.used == {BudgetResource.LLM_CALL: 2, BudgetResource.LLM_TOKEN: 102}


@pytest.mark.parametrize(
    ("responses", "message"),
    [
        ([dict(symptoms=[])], "NO_SYMPTOM"),
        ([httpx.ConnectError("offline")], "PROVIDER_ERROR"),
        (["prose", "prose"], "INVALID_MODEL_OUTPUT"),
        (["missing usage"], "USAGE_UNCERTAIN"),
        ([("bash", {"command": "pwd"})] * 2, "INVALID_MODEL_OUTPUT"),
        ([dict(symptoms=["R1 is unreachable."])] * 2, "INVALID_MODEL_OUTPUT"),
        ([dict(symptoms=[dict(REPORT, source_quote="invented")])] * 2, "source_quote"),
    ],
)
async def test_no_fallback_on_failure(intake, responses, message):
    run, replies, calls, _ = intake
    replies.extend(responses)
    with pytest.raises(TaskInterpretationError, match=message):
        await run("R1 is unreachable.")
    assert len(calls) == len(responses)


async def test_correction_cannot_exceed_case_budget(intake):
    run, replies, calls, budget = intake
    budget.limits[BudgetResource.LLM_CALL] = 1
    replies.append("invalid")
    with pytest.raises(TaskInterpretationError, match="LLM_CALL exhausted"):
        await run()
    assert len(calls) == 1
    assert budget.used[BudgetResource.LLM_CALL] == 1


async def test_scoping_can_narrow_reads_but_hints_grant_no_access(intake):
    run, replies, _, _ = intake
    restriction = "Keep R2 out of the observation set"
    replies.append(
        dict(
            symptoms=[dict(REPORT, object_hints=[*REPORT["object_hints"], "R2"])],
            requested_constraints=dict(denied_read_devices=["R2"]),
            constraint_source_quotes=[restriction],
        )
    )
    task = await run(QUESTION + "\nThe path includes R2. " + restriction)
    assert task.readable_devices == {"R1", "R3"}
    assert "R2" in task.scope_seeds
    assert task.denied_read_devices == {"R2"}
    assert not task.excluded_fault_targets


async def test_unsupported_constraint_never_frozen(intake):
    run, replies, _, _ = intake
    replies.extend(
        [
            dict(
                symptoms=[REPORT],
                requested_constraints=dict(denied_read_devices=["R1"]),
            )
        ]
        * 2
    )
    with pytest.raises(TaskInterpretationError, match="constraint_source_quotes"):
        await run()


async def test_context_hints_are_deduplicated_in_first_seen_order(intake):
    run, replies, _, _ = intake
    a, b = "A cannot reach B.", "C is slow."
    replies.append(
        dict(
            symptoms=[
                dict(description=a, source_quote=a, object_hints=["A", "B", "SW1", "A"]),
                dict(description=b, source_quote=b, object_hints=["C", "SW1", "SW2"]),
            ]
        )
    )
    task = await run(f"{a} {b} A and C share SW1. C also connects to SW2.")
    assert task.goal.symptoms[0].object_hints == ("A", "B", "SW1")
    assert task.goal.symptoms[1].object_hints == ("C", "SW1", "SW2")
    assert task.scope_seeds == ("A", "B", "SW1", "C", "SW2")


async def test_removed_fields_rejected_together_before_retry(intake):
    run, replies, calls, budget = intake
    removed = dict(output_spec=None, confidence_notes=["unsupported"], seed_hints=["R1"])
    replies.extend([dict(symptoms=[REPORT], **removed), dict(symptoms=[REPORT])])
    task = await run()
    assert len(calls) == 2
    feedback = json.loads(calls[1]["messages"][0]["content"])["feedback"]
    for name in removed:
        assert name in feedback
    assert task.scope_seeds == tuple(REPORT["object_hints"])
    assert budget.used[BudgetResource.LLM_TOKEN] == 102


def test_legacy_proposal_keeps_output_notes_and_seeds():
    spec = OutputSpec(format="lines", fields=("device", "reason"))
    proposal = TaskInterpretationProposal(
        symptoms=("R1 is down",),
        seed_hints=("R1",),
        confidence_notes=("uncertain",),
        output_spec=spec,
    )
    result = merge_interpretation(draft_interpretation("Check R1"), proposal)
    assert result.output_spec == spec
    assert "scoping agent: uncertain" in result.notes
    assert proposal.seed_hints == ("R1",)
