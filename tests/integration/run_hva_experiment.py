"""Preview or run the isolated HVA task from the issued CTBench Q1 Assignment."""

import argparse
import asyncio
import json
from pathlib import Path

import httpx
import openai
import pytest
from ctbench_hva_fixture import HVA_QUOTAS, check_q1_assignment, load_q1_inputs, run_q1_hva
from run_ctbench import CTBenchModel, _replay_environment, _replay_guidance
from test_runtime_p01 import events
from test_runtime_p2a import verification_report

from anthill.case.evidence_access import ROLE_RAW_TURN_BYTES
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.ctbench.session import Q1_COMMANDS, Q1_DEVICES
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import (
    CASE_MODEL_SECONDS,
    model_delivery,
    verification_model_call,
)
from anthill.entrypoints.pipeline import load_pipeline_config
from anthill.infrastructure.agent_backends.structured_openai import (
    MAX_INPUT_BYTES,
    MAX_OUTPUT_TOKENS,
)

ROLE = "diagnosis.verifier"
BASE_URL = "https://api.deepseek.com/v1"
HVA_CALL_LIMIT = 10
HVA_WORKING_SET_BYTES = 16 * 1024


def experiment_plan(run_dir, definition, inputs, server):
    return {
        "scenario": "CTBench Q1",
        "source": str(inputs.source),
        "source_events": inputs.source_events,
        "replay_endpoint": server,
        "readable_devices": sorted(Q1_DEVICES),
        "excluded_fault_devices": list(inputs.public.excluded_fault_devices),
        "replay_commands_per_device": list(Q1_COMMANDS),
        "goal": inputs.assignment.goal.question,
        "assignment_cli_grants": inputs.assignment.cli_capture_commands,
        "historical_captures": [
            {"device": item.device, "command": item.command,
             "sha256": item.digest, "bytes": item.size} for item in inputs.captures
        ],
        "role": ROLE,
        "role_version": definition.definition_version,
        "model": definition.model,
        "endpoint": f"{BASE_URL}/chat/completions",
        "thinking": "disabled",
        "hva_call_limit": HVA_CALL_LIMIT,
        "max_output_tokens_per_call": MAX_OUTPUT_TOKENS,
        "max_input_bytes_per_call": MAX_INPUT_BYTES,
        "case_seconds": CASE_MODEL_SECONDS,
        "model_call_seconds": definition.max_seconds,
        "effective_working_set_bytes": HVA_WORKING_SET_BYTES,
        "case_quotas": {
            **{key.value: value for key, value in inputs.quotas.items()}, "SCOPE_PIVOT": 2,
        },
        "expected_hva_lease": {**{key.value: value for key, value in HVA_QUOTAS.items()},
                               "LLM_CALL": HVA_CALL_LIMIT},
        "wire": str(run_dir / "hva-wire.json"),
        "sqlite": str(run_dir / "p01.db"),
    }


def offline_verifier(request):
    """Prove that the scoped Q1 stdout reaches the native Assessment and REPORT path."""
    wire = json.loads(request.content)
    payload = json.loads(wire["messages"][-1]["content"])
    assert "CONCLUDE" not in wire["messages"][0]["content"]
    assert "route_input_evidence_ref" not in payload["goal"]
    assert not {"allowed_config_sections", "denied_config_sections"} & (
        payload["context"]["task_constraints"].keys()
    )
    assert not {"formal_answered", "obligations", "requirements"} & payload["progress"].keys()
    assert "remaining_case_resources" not in payload
    assert "remaining" not in payload["context"]["evidence_access_options"]
    [hypothesis] = payload["context"]["epistemic_state"]["hypotheses"]
    assert "mechanism" not in hypothesis and hypothesis["unresolved_preconditions"]
    update = next(tool["function"] for tool in wire["tools"]
                  if tool["function"]["name"] == "submit_verification_update")
    assert set(update["parameters"]["$defs"]["CurrentGoalJudgment"]["properties"]) == {
        "judgment", "rationale", "basis_refs",
    }
    quote = "interface Vlanif120"
    window = next(row for row in payload["evidence_working_set"] if quote in row["text"])
    return verification_report(
        payload, {**window, "text": quote}, "PROVISIONAL",
        "The scoped interface capture exists; it does not independently resolve path forwarding.",
    )


async def run_experiment(run_dir, model, api_key, inputs, environment, *, offline):
    exchanges = []
    preflight_error = None
    sdk = openai.AsyncOpenAI

    async def record_request(request):
        nonlocal preflight_error
        delivery = model_delivery.get()
        call = verification_model_call.get()
        if delivery is None or delivery.role != ROLE or call is None:
            raise httpx.ProtocolError("Only authorized Verifier requests can reach the Provider")
        wire = json.loads(request.content)
        if (
            request.method != "POST" or request.url != httpx.URL(f"{BASE_URL}/chat/completions")
            or wire.get("model") != model or wire.get("max_tokens") != MAX_OUTPUT_TOKENS
            or wire.get("thinking") != {"type": "disabled"}
            or len(request.content) > MAX_INPUT_BYTES
            or not wire.get("tools") or len(exchanges) >= HVA_CALL_LIMIT
            or api_key in json.dumps(wire, ensure_ascii=False)
        ):
            raise httpx.ProtocolError("Verifier request did not match the approved experiment")
        if not exchanges:
            try:
                check_q1_assignment(
                    SQLiteDomainStore(run_dir / "p01.db", read_only=True),
                    call.case_id, call.assignment_ref, inputs, HVA_CALL_LIMIT,
                )
            except ValueError as exc:
                preflight_error = str(exc)
                raise httpx.ProtocolError("Q1 Assignment preflight failed") from None
        request.extensions["hva_exchange_index"] = len(exchanges)
        exchanges.append({"call_id": call.call_id, "request": wire})

    async def record_response(response):
        exchange = exchanges[response.request.extensions["hva_exchange_index"]]
        exchange["http_status"] = response.status_code
        await response.aread()
        try:
            body = response.json()
        except ValueError:
            body = response.text
        if api_key in response.text or api_key in json.dumps(body, ensure_ascii=False):
            exchange["response"] = {"error": "PROVIDER_RESPONSE_CONTAINED_CREDENTIAL"}
            raise httpx.ProtocolError("Provider response contained a credential")
        exchange["response"] = body

    def client(**kwargs):
        return sdk(**kwargs, http_client=httpx.AsyncClient(
            follow_redirects=False,
            event_hooks={"request": [record_request], "response": [record_response]},
            transport=httpx.MockTransport(offline_verifier) if offline else None,
        ))

    def model_factory(trace):
        return CTBenchModel(
            trace, api_key=api_key, base_url=BASE_URL, model=model, deepseek_thinking=False,
            replay_guidance=_replay_guidance(),
        )

    try:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(openai, "AsyncOpenAI", client)
            monkeypatch.setitem(ROLE_RAW_TURN_BYTES, "verifier", HVA_WORKING_SET_BYTES)
            result, store = await run_q1_hva(
                run_dir, monkeypatch, inputs, environment, model_factory,
            )
    finally:
        (run_dir / "hva-wire.json").write_text(json.dumps(exchanges, indent=2), encoding="utf-8")

    [case_stop] = events(result, "diagnosis_stopped")
    report = next(iter(events(result, "verification_report")), {})
    assignments = events(result, "verification_assignment")
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    released = bool(assignments) and all(
        row["budget"]["lease_ref"] not in budget.reservations for row in assignments
    )
    available = any(
        row["primitive"] == "REPORT" and row["assignment_ref"] == report.get("assignment_ref")
        for row in events(result, "verification_report_available")
    )
    print(json.dumps({
        "case_id": result.case_id,
        "case_status": result.status.value,
        "case_stop": case_stop["stop_code"],
        "case_stop_reason": case_stop["reason"],
        "assignment_preflight_error": preflight_error,
        "hva_report": report or None,
        "report_available": available,
        "assignment_lease_released": released,
        "assignment_quotas": [row["budget"]["quotas"] for row in assignments],
        "budget_used": {key.value: value for key, value in budget.used.items()},
        "model_calls": [
            {key: row.get(key) for key in ("call_id", "code", "stage", "finish_reason", "usage")}
            for row in events(result, "llm_finished")
        ],
    }, indent=2))
    completed = case_stop["stop_code"] == "ABSTAIN" and available and released
    if offline:
        completed = completed and report.get("execution_outcome") == "COMPLETED" and any(
            row["actor"] == report.get("assignment_ref") and row["substantive"]
            for row in events(result, "evidence_window_delivered")
        )
    return 0 if completed and not report.get("interaction_error") else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", type=Path, required=True,
        help="CTBench Q1 capture directory from the current database schema",
    )
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--dotenv", type=Path, default=Path(".env"))
    parser.add_argument("--server", default="http://127.0.0.1:8030")
    parser.add_argument("--timeout", type=float, default=10)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="Use the local replay and Mock SDK")
    mode.add_argument(
        "--approved-q1-live", action="store_true",
        help="Confirm explicit approval for one paid Q1 run at the reported effective limits",
    )
    args = parser.parse_args(argv)
    definition = AgentRoleRegistry.from_package().blueprint(ROLE)
    inputs = load_q1_inputs(args.source.resolve())
    environment = _replay_environment(args, inputs.public)
    run_dir = args.run_dir.resolve()
    plan = experiment_plan(run_dir, definition, inputs, args.server)
    print(json.dumps(plan, indent=2), flush=True)
    if not (args.offline or args.approved_q1_live):
        return 0
    api_key = "q1-offline-fixture"
    if args.approved_q1_live:
        config = load_pipeline_config(args.dotenv)
        api_key = (config.get("OPENAI_API_KEY") or "").strip()
        if not api_key:
            parser.error("OPENAI_API_KEY is required for the approved run")
        if (config.get("OPENAI_BASE_URL") or "").rstrip("/") not in {
            BASE_URL, "https://api.deepseek.com",
        }:
            parser.error("OPENAI_BASE_URL must identify the DeepSeek endpoint shown in the plan")
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    return asyncio.run(run_experiment(
        run_dir, definition.model, api_key, inputs, environment, offline=args.offline,
    ))


if __name__ == "__main__":
    raise SystemExit(main())
