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
from anthill.entrypoints.task_interpreter import QuestionProposal
from anthill.host.budget import BudgetLedger, BudgetResource
from anthill.host.exceptions import ModelCallFailed
from anthill.host.harness import assignment
from anthill.host.history import GENERAL, SCOPING, VERIFIER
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
    symptoms=[SLOW],
    object_hints=["EMPLOYEE_WIFI_CLIENT02", "GoogleWebServer01", "114.114.114.114"],
)


@pytest.fixture
def binary(tmp_path):
    binary = tmp_path / "bin" / "dsh"
    binary.parent.mkdir()
    binary.touch()
    (tmp_path / "package.json").write_text('{"name":"@deepseek-ai/dsh","version":"0.4.0-rc.2"}')
    return binary


@pytest.mark.parametrize(("base_url", "endpoint"), [
    ("https://api.deepseek.com/", "https://api.deepseek.com/anthropic/v1/messages"),
    ("https://api.deepseek.com/v1", "https://api.deepseek.com/anthropic/v1/messages"),
    ("https://proxy.test/anthropic/", "https://proxy.test/anthropic/v1/messages"),
    ("https://proxy.test/anthropic/v1/", "https://proxy.test/anthropic/v1/messages"),
])
async def test_messages_endpoint(binary, tmp_path, monkeypatch, base_url, endpoint):
    async def post(client, url, *, headers, content):
        assert url == endpoint
        assert headers["x-api-key"] == "test-key"
        data = "".join(completion(1, "done", 10))
        return httpx.Response(200, text=data, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    model = LiveHarness(binary, "test-key", tmp_path, base_url=base_url)
    await model.forward("test", {"max_tokens": 100}, False, None)


@pytest.fixture
def intake(tmp_path, monkeypatch, binary):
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
    monkeypatch.setattr(AgentRoleRegistry, "from_package", lambda: pytest.fail("role load"))
    model = LiveHarness(binary, "dummy", tmp_path)
    budget = BudgetLedger({BudgetResource.LLM_CALL: 2, BudgetResource.LLM_TOKEN: None})

    async def run(
        question=QUESTION,
        *,
        output_spec=None,
        devices=("R1", "R2", "R3"),
        ledger=budget,
        requested=(),
        excluded=(),
    ):
        command = StartDiagnosisCommand(
            case_id="case",
            question=question,
            output_spec=output_spec,
            requested_read_devices=set(requested),
            excluded_fault_targets=set(excluded),
        )
        policy, result, _, seeds = await interpret_request(
            command,
            session=SimpleNamespace(directory=SimpleNamespace(devices=devices)),
            model=model,
            budget=ledger,
        )
        return freeze_task(command=command, interpretation=result, policy=policy, seed_hints=seeds)

    return run, replies, calls, budget


async def test_q45_full_question_and_grounded_hints(intake, tmp_path, monkeypatch):
    run, replies, calls, budget = intake
    replies.append(REPORT)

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
    assert set(schema["properties"]) == {"symptoms", "conditions", "object_hints"}
    for prop in schema["properties"].values():
        assert prop["type"] == "array"
        assert prop["items"]["type"] == "string"
    assert schema["required"] == ["symptoms"]
    assert schema["additionalProperties"] is False
    for field in ("seed_hints", "output_spec", "confidence_notes"):
        assert field not in body["system"] and field not in json.dumps(schema)
    assert body["messages"] == [dict(role="user", content=QUESTION)]
    assert "Scoping" not in body["system"]
    assert "readable_devices" not in json.dumps(body)
    assert budget.used == {BudgetResource.LLM_CALL: 1, BudgetResource.LLM_TOKEN: 51}
    assert len(list((tmp_path / "sdk").glob("*.response.sse"))) == 1
    assert task.scope_seeds == tuple(REPORT["object_hints"])
    assert task == type(task).model_validate_json(task.model_dump_json())
    assert task.goal.symptoms[0].source_quote == SLOW
    for role in (SCOPING, GENERAL):
        prompt = assignment(task, role, [], True)
        if role == SCOPING:
            assert "question" not in prompt
        else:
            assert prompt["question"] == QUESTION
        assert prompt["symptoms"] == [SLOW]


async def test_q45_prompt_separates_conditions_from_delivery_goals(intake):
    run, replies, calls, _ = intake
    premise = "based on the current configuration framework"
    nat = "Do not consider deploying NAT functions on Huawei firewalls in this question."
    replies.append(dict(REPORT, conditions=[premise, nat]))
    task = await run(nat + "\n" + QUESTION)

    instructions = " ".join(calls[0]["system"].split())
    assert "delivery goals" in instructions
    assert "verbatim" in instructions
    assert task.readable_devices == {"R1", "R2", "R3"}
    assert not task.excluded_fault_targets
    assert task.diagnostic_conditions == (premise, nat)
    assert "provide a minimal set of fault root causes" in task.question


async def test_known_wording_still_uses_interpreter_and_preserves_authority(intake):
    run, replies, calls, _ = intake
    first = "R1 is unreachable"
    second = "切换后吞吐量下降"
    text = f"{first}. {second}。Do not read R2. Do not look for faults on R3."
    replies.append(dict(symptoms=[first, second], object_hints=["R1"]))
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
            dict(symptoms=["invented"], object_hints=["ghost"], conditions=["other"]),
            REPORT,
        ]
    )
    task = await run()
    assert task.scope_seeds == tuple(REPORT["object_hints"])
    feedback = calls[1]["messages"][-1]["content"]
    for field in (
        "symptoms[0]",
        "object_hints[0]",
        "conditions[0]",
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
        ([dict(symptoms=[dict(description="R1 is unreachable.")])] * 2, "INVALID_MODEL_OUTPUT"),
        ([dict(symptoms=["invented"])] * 2, "symptoms"),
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


async def test_restriction_can_narrow_reads_but_hints_grant_no_access(intake):
    run, replies, _, _ = intake
    restriction = "Keep R2 out of the observation set"
    replies.append(
        dict(REPORT, object_hints=[*REPORT["object_hints"], "R2"], conditions=[restriction])
    )
    task = await run(QUESTION + "\nThe path includes R2. " + restriction)
    assert task.readable_devices == {"R1", "R3"}
    assert "R2" in task.scope_seeds
    assert task.denied_read_devices == {"R2"}
    assert not task.excluded_fault_targets


async def test_unsupported_constraint_never_frozen(intake):
    run, replies, _, _ = intake
    replies.extend([dict(REPORT, restrictions=[dict(kind="deny_read", objects=["R1"])])] * 2)
    with pytest.raises(TaskInterpretationError, match="restrictions"):
        await run()


async def test_context_hints_are_deduplicated_in_first_seen_order(intake):
    run, replies, _, _ = intake
    a, b = "A cannot reach B.", "C is slow."
    replies.append(dict(symptoms=[a, b], object_hints=["A", "B", "SW1", "A", "C", "SW1", "SW2"]))
    task = await run(f"{a} {b} A and C share SW1. C also connects to SW2.")
    assert task.goal.symptoms[0].object_hints == ("A", "B")
    assert task.goal.symptoms[1].object_hints == ("C",)
    assert task.scope_seeds == ("A", "B", "SW1", "C", "SW2")


async def test_removed_fields_rejected_together_before_retry(intake):
    run, replies, calls, budget = intake
    removed = dict(
        output_spec=None,
        confidence_notes=["unsupported"],
        seed_hints=["R1"],
        restrictions=[],
        unresolved_restrictions=[],
        diagnostic_conditions=[],
    )
    replies.extend([dict(REPORT, **removed), REPORT])
    task = await run()
    assert len(calls) == 2
    feedback = calls[1]["messages"][-1]["content"]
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


async def test_directory_only_affects_host_binding(intake):
    run, replies, calls, budget = intake
    question = "  Router-A is slow. R2 is upstream.\n"
    item = dict(symptoms=["Router-A is slow"], object_hints=["ROUTER-A", "R2"])
    replies.extend([item] * 2)
    first = await run(question, devices=("Router-A", "R2"))
    second = await run(question, devices=("Router-A", "R3"), ledger=BudgetLedger(budget.limits))
    assert calls[0] == calls[1]
    assert calls[0]["messages"][0]["content"] == question
    assert first.goal.symptoms[0].object_hints == ("Router-A", "R2")
    assert first.scope_seeds == ("ROUTER-A", "R2")
    assert "R2" in second.scope_seeds and "R2" not in second.readable_devices


async def test_conditions_and_restrictions_are_independent(intake):
    run, replies, _, _ = intake
    condition = "Do not consider deploying NAT on R1"
    clauses = ["Only read R1 and r2", "Do not read r2", "Do not look for faults on R1"]
    replies.append(dict(REPORT, conditions=[condition, *clauses]))
    task = await run(". ".join([QUESTION, condition, *clauses]))
    assert task.readable_devices == {"R1"}
    assert task.excluded_fault_targets == {"R1"}
    assert task.diagnostic_conditions == (condition,)
    for role in (SCOPING, VERIFIER):
        assert assignment(task, role, [], True)["diagnostic_conditions"] == [condition]
    brief = dict(constraints=[condition])
    prompt = assignment(task, GENERAL, [], True, brief)
    assert prompt["question"] == task.question
    assert prompt["diagnostic_conditions"] == [condition]
    assert "constraints" not in prompt
    assert brief == dict(constraints=[condition])


@pytest.mark.parametrize("name", ["R9", "R1"])
async def test_unbound_or_ambiguous_restriction_blocks(intake, name):
    run, replies, calls, _ = intake
    clause = f"Keep {name} out of the observation set"
    replies.append(dict(REPORT, conditions=[clause]))
    with pytest.raises(TaskInterpretationError, match="CONSTRAINT_UNRESOLVED"):
        await run(QUESTION + clause, devices=("R1", "r1", "R2"))
    assert len(calls) == 1


async def test_object_boundaries_and_condition_quotes(intake):
    run, replies, calls, _ = intake
    replies.extend([dict(REPORT, object_hints=["R1", "114.114"], conditions=["R2 is down"])] * 2)
    with pytest.raises(TaskInterpretationError):
        await run(QUESTION + " R10 and R2.")
    feedback = calls[1]["messages"][-1]["content"]
    assert "conditions[0]" in feedback
    assert all(f"object_hints[{i}]" in feedback for i in range(2))


async def test_focus_does_not_narrow_reads(intake):
    run, replies, _, _ = intake
    focus = "Only investigate routing faults on R1"
    replies.append(dict(REPORT, conditions=[focus]))
    task = await run(QUESTION + focus)
    assert task.readable_devices == {"R1", "R2", "R3"}
    assert not task.excluded_fault_targets


async def test_correction_keeps_valid_restrictions_and_cli_policy(intake):
    run, replies, calls, _ = intake
    clause = "Keep R2 out of observations"
    first = dict(symptoms=["invented"], conditions=[clause])
    replies.extend([first, REPORT])
    task = await run(QUESTION + clause, requested=["R1", "R2"], excluded=["R1"])
    assert task.readable_devices == {"R1"}
    assert task.denied_read_devices == {"R2"}
    assert task.excluded_fault_targets == {"R1"}
    assert calls[1]["messages"][:1] == calls[0]["messages"]
    assert "R3" not in json.dumps(calls[1])


@pytest.mark.parametrize("clause", ["Only read R1 and R9", "不要读取设备R9", "Leave R2 untouched"])
async def test_omitted_unresolved_restriction_blocks(intake, clause):
    run, replies, calls, _ = intake
    replies.append(REPORT)
    with pytest.raises(TaskInterpretationError, match="CONSTRAINT_UNRESOLVED"):
        await run(QUESTION + "\n" + clause)
    assert len(calls) == 1


async def test_explicit_unresolved_restriction_never_retried(intake):
    run, replies, calls, _ = intake
    clause = "No BGP configuration dumps from R2"
    replies.append(dict(REPORT, conditions=[clause]))
    with pytest.raises(TaskInterpretationError, match="CONSTRAINT_UNRESOLVED"):
        await run(QUESTION + clause)
    assert len(calls) == 1


async def test_direct_commands_keep_device_lists_separate(intake):
    run, replies, _, _ = intake
    replies.append(REPORT)
    task = await run(
        QUESTION + " Only read R1, R2, and R3, do not read R2, "
        "and do not look for faults on device R3."
    )
    assert task.readable_devices == {"R1", "R3"}
    assert task.excluded_fault_targets == {"R3"}


async def test_no_access_symptom_is_not_a_device_ban(intake):
    run, replies, _, _ = intake
    text = "Users have no access to R2."
    replies.append(dict(symptoms=[text], object_hints=["R2"]))
    task = await run(text)
    assert task.goal.symptoms[0].source_quote == text
    assert task.readable_devices == {"R1", "R2", "R3"}


@pytest.mark.parametrize(
    "clause",
    [
        "Do not inspect BGP configuration on R2.",
        "Do not read Huawei firewalls.",
        "禁止查看R2的BGP配置。",
    ],
)
async def test_host_blocks_unrepresentable_limits_even_when_omitted(intake, clause):
    run, replies, calls, _ = intake
    replies.append(REPORT)
    with pytest.raises(TaskInterpretationError, match="CONSTRAINT_UNRESOLVED"):
        await run(QUESTION + "\n" + clause)
    assert len(calls) == 1


async def test_host_separates_attribution_from_technology_and_access(intake):
    run, replies, _, _ = intake
    condition = "Do not deploy NAT on R1."
    ban = "Do not attribute faults to R2."
    replies.append(dict(REPORT, conditions=[condition, ban]))
    task = await run(f"{QUESTION} {condition} {ban}")
    assert task.readable_devices == {"R1", "R2", "R3"}
    assert task.excluded_fault_targets == {"R2"}
    assert task.diagnostic_conditions == (condition,)


async def test_q45_incomplete_hints_do_not_replace_question_or_authority(intake):
    run, replies, calls, _ = intake
    nat = "Do not consider deploying NAT functions on Huawei firewalls in this question."
    goal = "provide a minimal set of fault root causes"
    question = f"  {nat}\n{QUESTION}\nDo not read R2.\n"
    replies.append(dict(REPORT, conditions=[goal]))
    task = await run(question)
    assert len(calls) == 1
    assert task.readable_devices == {"R1", "R3"}
    assert task.denied_read_devices == {"R2"}
    for initial in (True, False):
        prompt = assignment(task, GENERAL, [], initial, brief={"question": SLOW})
        assert prompt["question"] == question
        assert prompt["diagnostic_conditions"] == [goal]
        assert "incomplete" in prompt["hint_usage"]
        assert "evidence" in prompt["hint_usage"]
    assert "question" not in assignment(task, VERIFIER, [], True)


def chat_stream(deltas, finish="tool_calls", usage=None):
    chunks = [dict(choices=[dict(index=0, delta=d, finish_reason=None)]) for d in deltas]
    chunks.append(dict(choices=[dict(index=0, delta={}, finish_reason=finish)]))
    if usage is not None:
        chunks.append(dict(choices=[], usage=usage))
    return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"


@pytest.mark.parametrize(("base_url", "endpoint"), [
    ("http://localhost:8000", "http://localhost:8000/v1/chat/completions"),
    ("http://localhost:8000/v1/", "http://localhost:8000/v1/chat/completions"),
    ("https://proxy.test/api/v1/", "https://proxy.test/api/v1/chat/completions"),
])
async def test_chat_interpretation(binary, tmp_path, monkeypatch, base_url, endpoint):
    async def post(client, url, *, headers, content):
        assert url == endpoint
        assert headers["Authorization"] == "Bearer test-key"
        assert "x-api-key" not in headers
        body = json.loads(content)
        assert body["model"] == "custom"
        assert body["stream_options"]["include_usage"]
        assert body["messages"] == [
            {"role": "system", "content": "instructions"},
            {"role": "user", "content": QUESTION},
        ]
        assert body["tools"][0]["function"]["name"] == "interpret_task"
        assert "symptoms" in body["tools"][0]["function"]["parameters"]["properties"]
        raw = json.dumps(REPORT)
        data = chat_stream([
            dict(reasoning_content="internal"),
            dict(tool_calls=[dict(index=0, id="call1", function=dict(
                name="interpret_task", arguments=raw[:10]))]),
            dict(tool_calls=[dict(index=0, function=dict(arguments=raw[10:]))]),
        ], usage=dict(prompt_tokens=31, completion_tokens=20, prompt_cache_hit_tokens=12))
        return httpx.Response(200, text=data, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    model = LiveHarness(binary, "test-key", tmp_path, base_url=base_url, model="custom")
    result, tokens = await model.invoke_interpretation(
        "instructions", QUESTION, QuestionProposal, max_tokens=20000,
    )
    assert list(result.symptoms) == [SLOW]
    assert tokens == 51


async def test_chat_parallel_calls_and_results(binary, tmp_path, monkeypatch):
    from anthill.infrastructure.agent_backends.harness import tool_batch

    async def post(client, url, *, headers, content):
        body = json.loads(content)
        assistant, result, user = body["messages"]
        assert assistant["tool_calls"][0]["id"] == result["tool_call_id"] == "prev"
        assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"x": 1}
        assert result == dict(role="tool", tool_call_id="prev", content="Tool error: failed")
        assert user == dict(role="user", content="retry")
        data = chat_stream([
            dict(content="checking"),
            dict(tool_calls=[
                dict(index=0, id="a", function=dict(name="read", arguments='{"x":')),
                dict(index=1, id="b", function=dict(name="read", arguments='{"x":')),
            ]),
            dict(tool_calls=[dict(index=i, function=dict(arguments=str(i) + "}")) for i in (1, 0)]),
        ], usage=dict(prompt_tokens=31, completion_tokens=20))
        return httpx.Response(200, text=data, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    model = LiveHarness(binary, "dummy", tmp_path, base_url="http://localhost:8000")
    settled = []
    model.account = lambda *args: settled.append(args)
    body = dict(model="test", max_tokens=100, thinking=dict(type="disabled"), messages=[
        dict(role="assistant", content=[
            dict(type="tool_use", id="prev", name="read", input={"x": 1}),
        ]),
        dict(role="user", content=[
            dict(type="tool_result", tool_use_id="prev", is_error=True,
                 content=[dict(type="text", text="failed")]),
            dict(type="text", text="retry"),
        ]),
    ])
    data = await model.forward("A1", body, False, lambda *args: "reservation")
    assert tool_batch(data, {"read"}) == [("read", {"x": 0}, "a"), ("read", {"x": 1}, "b")]
    assert settled == [("reservation", "A1", 31, 20, False)]
    assert (tmp_path / "sdk/0001-A1.messages.sse").read_text() == data
    assert "[DONE]" in (tmp_path / "sdk/0001-A1.response.sse").read_text()


def test_chat_rejects_incomplete_responses():
    from anthill.contracts.errors import ContractViolation
    from anthill.infrastructure.agent_backends.dsh_chat import messages_stream

    data = chat_stream([dict(content="ok")], "stop", dict(prompt_tokens=1, completion_tokens=2))
    assert "text_delta" in messages_stream(data, "test", 1)
    with pytest.raises(ContractViolation, match="INCOMPLETE_MODEL_RESPONSE"):
        messages_stream(data.split("[DONE]")[0].rsplit("data:", 1)[0], "test", 1)
    with pytest.raises(ContractViolation, match="MISSING_USAGE"):
        messages_stream(chat_stream([], "stop"), "test", 1)


async def test_chat_oversize_rejected_before_dispatch(binary, tmp_path):
    model = LiveHarness(binary, "dummy", tmp_path, base_url="http://localhost:8000")
    with pytest.raises(ModelCallFailed, match="DSH_REQUEST_TOO_LARGE"):
        await model.invoke_interpretation("test", QUESTION, QuestionProposal, max_tokens=10)
    assert model.sequence == 0
