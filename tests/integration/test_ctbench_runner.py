"""Offline CTBench production entry, policy and trajectory."""

import json
from pathlib import Path

import httpx
import pytest

from anthill.case.result import DiagnosisDecision, DiagnosisResult, RCAResult
from anthill.ctbench.output import benchmark_output
from anthill.entrypoints.presentation import render_diagnosis_result
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from scripts import run_ctbench as runner
from scripts.audit_ctbench_context import summarize

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(("decision", "expected"), [
    (DiagnosisDecision.PARTIAL, ""),
    (DiagnosisDecision.CONCLUDE, "GW;114.114.114.114;NAT mismatch\n"),
    (DiagnosisDecision.ABSTAIN, ""),
])
def test_console_diagnosis(decision, expected, capsys):
    diagnosis = DiagnosisResult(
        case_id="q37", case_revision=2,
        results=(RCAResult(result_id="R1", decision=decision, summary="NAT mismatch"),),
    )
    answer = ("GW;114.114.114.114;NAT mismatch" if decision == DiagnosisDecision.CONCLUDE
              else "")
    runner._print_result(runner.CaseRunResult(
        case_id="q37", status=runner.CaseStatus.COMPLETED, diagnosis_result=diagnosis,
        rendered_answer=answer,
    ), runner.CTBenchCase.load(ROOT / "CTBench_question/q37_full_question_information.json"))
    assert capsys.readouterr().out == (
        f"case_id=q37 status=COMPLETED decision={diagnosis.diagnostic_decision}\n{expected}"
    )


def test_partial_prose_never_becomes_benchmark_rows(capsys):
    case = runner.CTBenchCase.load(ROOT / "CTBench_question/q37_full_question_information.json")
    nat = "BJHQ_CSR1000V_GW_01;114.114.114.114;NAT external interface attribute misconfiguration or missing configuration"
    policy = "FW_02;114.114.114.114;security policy rule does not permit the corresponding user"
    port = "SW;Gi0/1;shutdown"
    row = RCAResult(
        result_id="R1", decision=DiagnosisDecision.PARTIAL,
        summary=f"Observed {nat}. Exclude GW;Gi0/1;missing static route.",
        follow_up=f"Verify both lines: {nat} and {policy}. Check `{port}`.",
    )
    diagnosis = DiagnosisResult(case_id="q37", case_revision=2, results=(row,))
    details = render_diagnosis_result(diagnosis, benchmark_output(case.question))
    assert details == ""
    runner._print_result(runner.CaseRunResult(
        case_id="q37", status=runner.CaseStatus.COMPLETED, diagnosis_result=diagnosis,
        rendered_answer=details,
    ), case)
    assert capsys.readouterr().out.splitlines() == [
        "case_id=q37 status=COMPLETED decision=partial",
    ]


def test_q37_default_directory_and_replay_use_the_same_question(tmp_path, monkeypatch):
    source = ROOT / "CTBench_question/q37_full_question_information.json"
    run_in_directory = runner._run_in_directory

    def use_test_root(args, _root, config, **options):
        assert args.input == source
        return run_in_directory(args, tmp_path, config, **options)

    async def capture(args, case, directory, config, *, roles, **stages):
        assert case.question_number == 37
        assert directory.parent == tmp_path / ".anthill/ctbench"
        assert directory.name.endswith("-Q37")
        replay = runner._replay_environment(args, case)
        assert replay.question_number == 37
        assert "ip route" in replay.command_catalog["EMPLOYEE_WIFI_CLIENT02"]
        assert "show ip route" in replay.command_catalog["BJHQ_CSR1000V_GW_01"]
        assert not stages
        return 0

    monkeypatch.setattr(runner, "_run_in_directory", use_test_root)
    monkeypatch.setattr(runner, "run", capture)
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "true")
    assert runner.main(["--question", "37"]) == 0
    assert runner.main(["--question", "37"]) == 0
    assert len(list((tmp_path / ".anthill/ctbench").glob("*-Q37"))) == 2


def test_replay_guidance_describes_constraints_without_q1_solution_path() -> None:
    guidance = runner._replay_guidance()

    assert "static CTBench captures" in guidance
    assert "authorized replay catalog" in guidance
    assert "what the observations support" in guidance
    for leaked_detail in (
        "Q1",
        "CORE_SW_01",
        "CORE_SW_02",
        "display ip interface brief",
        "Vlanif120",
        "two-peer",
        "dual-master",
        "virtual address",
        "fault_reason",
        "fault_port",
        "destination",
    ):
        assert leaked_detail not in guidance



@pytest.mark.parametrize("diagnose", [True, False])
def test_runner_honors_diagnosis_dotenv(tmp_path, monkeypatch, diagnose):
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"ANTHILL_DIAGNOSE={diagnose}\n")
    monkeypatch.delenv("ANTHILL_DIAGNOSE", raising=False)
    received = []

    def capture(args, _root, _config, *, case):
        received.append(case.question_number)
        return 0

    monkeypatch.setattr(runner, "_run_in_directory", capture)
    assert runner.main(["--dotenv", str(dotenv)]) == 0
    assert received == ([1] if diagnose else [])


def test_ctbench_production_runtime_exports_sqlite_events(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ANTHILL_TRACE_REPLAY_ENABLED", raising=False)
    case_number = 2
    capture = tmp_path / str(case_number) / "EXAMPLE"
    capture.mkdir(parents=True)
    (capture / "show_ip_route.txt").write_text("Fixture routing document.")
    task = tmp_path / "question.json"
    task.write_text(json.dumps({
        "question_number": case_number,
        "scenario_id": "f4cfff52-34e0-4b89-af1a-f36054d85bf9",
        "question": {"text": (
            "Destination 192.0.2.10 is unreachable from EXAMPLE.\n"
            "Route fault output format: Fault root causes include: (1) missing route. If multiple causes exist, list them.\n"
            "Port fault output format: Fault root causes include: (1) wrong address. If multiple causes exist, list them."
        )},
    }))
    env = tmp_path / "runtime.env"
    env.write_text("ANTHILL_DIAGNOSE=true\n")
    for key, value in {
        "OPENAI_API_KEY": "offline-only-key",
        "OPENAI_BASE_URL": "https://offline.invalid/v1",
        "ANTHILL_MODEL_CONTEXT_TOKENS": "65536",
        "ANTHILL_DIAGNOSE": "true",
    }.items():
        monkeypatch.setenv(key, value)

    paths = []

    async def mock_inventory(_, path, payload=None):
        paths.append(path)
        if path == "/ip/health":
            body = {"status": "ok"}
        elif path == "/ip/api/agent/get_devices_list":
            assert payload == {"question_id": case_number}
            body = {"status": "success", "question_id": case_number,
                    "devices": ["EXAMPLE"], "device_count": 1}
        else:
            raise AssertionError("A WAIT-only fixture must not dispatch physical reads")
        return HTTPReply(status=200, body=json.dumps(body).encode())

    wires = []
    client = httpx.AsyncClient

    async def mock_provider(request):
        wire = json.loads(request.content)
        wires.append(wire)
        context = json.loads(wire["messages"][-1]["content"])
        if "instance_handle" in context:
            assert "cognition" not in context["projection"]
            assert "static CTBench captures" in wire["messages"][0]["content"]
            assert "CANCEL" not in wire["messages"][0]["content"]
            tools = {entry["function"]["name"]: entry["function"]["parameters"]
                     for entry in wire["tools"]}
            assert not {"cancel", "cancel_request", "report"} & tools.keys()
            assert not {"read_network", "read_network_state"} & tools.keys()
            assert "handoff" in tools
            name = "wait"
        else:
            name = "interpret_task"
        return httpx.Response(200, json={
            "id": "offline", "created": 1, "object": "chat.completion", "model": "deepseek-flash",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "tool_calls": [{
                    "id": "offline-tool", "type": "function",
                    "function": {"name": name, "arguments": "{}"},
                }],
            }}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
        })

    monkeypatch.setattr(CTBenchClient, "request", mock_inventory)
    class OfflineClient(client):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "transport": httpx.MockTransport(mock_provider)})

    monkeypatch.setattr(httpx, "AsyncClient", OfflineClient)
    directory = tmp_path / "artifacts"
    code = runner.main([
        str(task), "--dotenv", str(env), "--run-dir", str(directory), "--topology-show",
        "--archive-sdk",
        "--model", "deepseek-flash",
    ])
    output = capsys.readouterr()
    assert code == 0, output.err
    assert paths == ["/ip/health", "/ip/api/agent/get_devices_list"] and wires
    for wire in wires:
        context = json.loads(wire["messages"][-1]["content"])
        if "instance_handle" in context:
            assert context["task"] == json.loads(task.read_text())["question"]["text"]
    result = json.loads((directory / "artifacts.json").read_text())
    assert result["status"] == "STOPPED" and result["diagnosis_result"] is None
    case_id = result["case_id"]
    store = SQLiteDomainStore(directory / "state.sqlite3", read_only=True)
    with store.transaction(write=False) as tx:
        assert tx.get(case_id).task.readable_devices == frozenset({"EXAMPLE"})
        assert tx.get(case_id).task.output_spec.adapter_options == {
            "destination-IP": ("missing route",), "fault-port": ("wrong address",),
        }
        instances = tx.instances(case_id)
        events = tx.diagnosis_events(case_id)
        assert events[-1]["reason_code"] == "HANDOFF_ATTEMPTS_EXHAUSTED"
        attempts = [e["handoff"] for e in events if e["kind"] == "invoked" and "handoff" in e]
        assert attempts == [{"reason_code": "WAIT", "attempt": n} for n in (1, 2, 3)]
    trajectory = json.loads((directory / "multi_agent_trace.json").read_text())
    assert trajectory["events"][-1]["kind"] == "stopped"
    for row in trajectory["events"]:
        original = events[row["source_sequence"] - 1]
        actor = original.get("actor")
        assert (row["kind"], row["agent_id"]) == (original["kind"], actor)
        assert row["role"] == (instances[actor]["capability"] if actor else "host")
        assert row["task_id"] == (instances[actor]["task_id"] if actor else None)
    graph = json.loads((directory / "cognition_graph.json").read_text())
    assert graph["case_id"] == case_id and graph["diagnosis_result"] is None
    runtime = next(e["runtime"] for e in events if e["kind"] == "initialized")
    assert len(runtime["package_sha256"]) == 64
    assert {"commit", "dirty"} <= runtime.keys()
    assert [event["sequence"] for event in trajectory["events"]] == list(
        range(1, len(trajectory["events"]) + 1)
    )
    assert not list(directory.glob("*.svg"))
    assert (directory / "topology_pool.json").is_file()
    replay = (directory / "trace_replay.html").read_text()
    assert "trace_replay=" in output.err
    assert case_id in replay and "HANDOFF_ATTEMPTS_EXHAUSTED" in replay
    assert "<svg" not in replay
    assert "offline-only-key" not in replay
    audit = summarize(directory)
    assert audit["case_id"] == case_id and audit["budget_stage"] == "execution"
    assert audit["stop"]["reason_code"] == "HANDOFF_ATTEMPTS_EXHAUSTED"
    assert audit["recorded_wire_hashes_missing_sample"] == 0
    assert len(audit["attempts"]) == len(wires)
    samples = [row["components"] for row in audit["sdk"] if "components" in row]
    assert len(samples) == len(wires)
    for sample, wire in zip(samples, wires, strict=True):
        assert sample["message_count"] == len(wire["messages"])
        assert sample["tools_bytes"] == len(json.dumps(
            wire["tools"], ensure_ascii=False, separators=(",", ":"),
        ).encode())
        assert sample["messages_bytes_by_role"]["user"] > 0
    assert "offline-only-key" not in json.dumps(audit)


@pytest.mark.parametrize(("env_model", "cli", "expected"), [
    ("openai/gpt-4.1-mini", ["--model", "deepseek-flash"], "deepseek-flash"),
    ("  ", [], None),
    (" openai/gpt-4.1-mini ", [], "openai/gpt-4.1-mini"),
])
def test_ctbench_model_override(tmp_path, monkeypatch, env_model, cli, expected):
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    env = tmp_path / ".env"
    env.write_text(f'OPENAI_MODEL="{env_model}"\n')

    def capture(args, root, config, *, case):
        assert args.model == expected
        return 0

    monkeypatch.setattr(runner, "_run_in_directory", capture)
    assert runner.main(["--dotenv", str(env), "--question", "37", "--archive-sdk", *cli]) == 0


@pytest.mark.parametrize("model", ["gpt-4.1-mini", "openai/gpt-4.1-mini:online"])
def test_gpt_estimate_includes_tools_and_reserves_capacity(monkeypatch, model):
    import tiktoken

    from anthill.context.capacity import measure_request

    body = {"model": model, "messages": [{"role": "user", "content": "路由<|endoftext|>"}],
            "tools": [{"type": "function", "function": {"name": "read"}}]}

    class OfflineEncoding:
        def encode_ordinary(self, text):
            assert json.loads(text) == {"messages": body["messages"], "tools": body["tools"]}
            return [1] * 950

    def encoding(name):
        assert name == "o200k_base"
        return OfflineEncoding()

    monkeypatch.setattr(tiktoken.model, "get_encoding", encoding)
    cost = measure_request(body, 1000, 100, 9999, runner._gpt_counter(model), planning=True)
    assert cost.method == "tiktoken_estimate" and cost.tokens == 950
    assert cost.safety > 0 and cost.blocked


def test_astra_fallback_is_model_specific(monkeypatch):
    import tiktoken

    def unmapped(name):
        assert name in {"gpt-6.3-astra", "gpt-unknown"}
        raise KeyError(name)

    def encoding(name):
        assert name == "o200k_base"
        return object()

    monkeypatch.setattr(tiktoken, "encoding_for_model", unmapped)
    monkeypatch.setattr(tiktoken, "get_encoding", encoding)
    assert runner._gpt_counter("openai/gpt-6.3-astra:nitro").method == "tiktoken_estimate"
    with pytest.raises(ValueError, match="No tiktoken encoding"):
        runner._gpt_counter("gpt-unknown")
