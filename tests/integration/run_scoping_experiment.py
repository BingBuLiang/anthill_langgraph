"""Run only Q1 initialization and production Scoping, with an SDK wire archive."""

import argparse
import asyncio
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sys

import httpx
import openai
from pytest import MonkeyPatch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import run_ctbench as runner

from anthill.case.evidence_access import ROLE_RAW_TURN_BYTES
from anthill.case.orchestration import scoping_runner
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource as Resource
from anthill.ctbench import CTBenchCase
from anthill.diagnosis.agents.structured import model_delivery
from anthill.diagnosis.general_diagnosis.supervisor import GeneralDiagnosisAgent
from anthill.infrastructure.agent_backends.structured_openai import MAX_INPUT_BYTES, MAX_OUTPUT_TOKENS


ROLE = "diagnosis.scoping"
PROVIDER = "https://api.deepseek.com/v1"
MODEL = "deepseek-flash"
QUOTAS = {
    Resource.LLM_CALL: 10,
    Resource.NETWORK_READ: 10,
    Resource.EVIDENCE_ACCESS: 24,
    Resource.MODEL_RAW_BYTES: 192 * 1024,
    Resource.ARCHIVE_SCAN_BYTES: 192 * 1024,
}
WORKING_SET_BYTES = 16 * 1024
CASE_SECONDS = 480


class ScopingCheckpoint(BaseException):
    """Leave the persisted Scoping handoff in place without finalizing diagnosis."""


def offline_response(request):
    wire = json.loads(request.content)
    payload = json.loads(wire["messages"][-1]["content"])
    message = {"role": "assistant", "content": "{}"}
    finish = "stop"
    if "tools" in wire:
        previous_tools = {call["function"]["name"] for row in wire["messages"]
                          if row["role"] == "assistant" for call in row.get("tool_calls", [])}
        if not previous_tools:
            tool = "read_cli"
            args = {"device": "CORE_SW_01", "command": "display ip interface brief",
                    "purpose": "Check the reported VLAN interface in the local capture."}
        elif "read_cli" in previous_tools:
            window = next(row for row in payload["evidence_working_set"] if "Vlanif120" in row["text"])
            tool = "submit_discovery_update"
            args = {"objects": [{"identity": {"object_type": "INTERFACE", "identity": {
                "device": "CORE_SW_01", "name": "Vlanif120",
            }}, "basis_refs": [{"source": window["observation_id"], "quote": "Vlanif120"}]}]}
        else:
            tool, args = "return_result", {"sufficiency": "PARTIAL"}
        finish = "tool_calls"
        message = {"role": "assistant", "content": None, "tool_calls": [{
            "id": f"offline-{tool}", "type": "function",
            "function": {"name": tool, "arguments": json.dumps(args)},
        }]}
    return httpx.Response(200, json={
        "id": "offline-scoping", "object": "chat.completion", "created": 0, "model": MODEL,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    })


async def run(args, public, environment, config, *, capture_mock_gda=False):
    directory = args.run_dir
    offline = args.offline
    if capture_mock_gda and not offline:
        raise ValueError("GDA wire capture requires MockTransport")
    api_key = config["OPENAI_API_KEY"]
    store = SQLiteDomainStore(directory / "state.sqlite3")
    exchanges = []
    sdk = openai.AsyncOpenAI
    application = runner.VerificationCaseApplication
    initialize = scoping_runner.ScopingRunner.initialize_scoping
    run_gda = GeneralDiagnosisAgent.run
    active_session = None

    def save(name, value):
        encoded = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
        if api_key in encoded:
            raise ValueError("Credential present in experiment artifact")
        (directory / name).write_text(encoded, encoding="utf-8")

    def snapshot(session):
        case_id = session.case.case_id
        with store.transaction(write=False) as tx:
            revision, budget = tx.budget(case_id, "VERIFICATION")
            return {
                "case": tx.get(case_id).model_dump(mode="json"),
                "scope": tx.scope(case_id).model_dump(mode="json"),
                "context": tx.context(case_id).model_dump(mode="json"),
                "inventory": [item.model_dump(mode="json") for item in tx.inventories(case_id)],
                "topology": tx.network_view(case_id).model_dump(mode="json"),
                "observations": [row.model_dump(mode="json") for row in tx.observations(case_id)],
                "evidence": [row.model_dump(mode="json") for row in tx.evidence(case_id, include_invalid=True)],
                "spans": [row.model_dump(mode="json") for row in tx.spans(case_id, limit=-1)],
                "scoping_results": [row.model_dump(mode="json") for row in tx.scoping_results(case_id)],
                "discovery_attempts": [row.model_dump(mode="json") for row in tx.discovery_attempts(case_id)],
                "discovery_rounds": [row.model_dump(mode="json") for row in tx.discovery_rounds(case_id)],
                "budget": {"revision": revision, "limits": budget.limits, "used": budget.used,
                           "reservations": budget.reservations},
            }

    async def record_request(request):
        wire = json.loads(request.content)
        delivery = model_delivery.get()
        if capture_mock_gda and delivery and delivery.role == "diagnosis.general":
            save("mock-gda-wire-001.json", wire)
            raise ScopingCheckpoint
        stage = "investigation" if delivery else "interpretation"
        if (
            request.method != "POST" or request.url != httpx.URL(f"{PROVIDER}/chat/completions")
            or wire.get("model") != MODEL or wire.get("max_tokens") != MAX_OUTPUT_TOKENS
            or wire.get("thinking") != {"type": "disabled"}
            or len(request.content) > MAX_INPUT_BYTES or len(exchanges) >= QUOTAS[Resource.LLM_CALL]
            or (delivery and (delivery.role != ROLE or not wire.get("tools")))
            or (not delivery and (active_session is not None or wire.get("tools")
                                  or wire.get("response_format") != {"type": "json_object"}))
            or api_key in request.content.decode()
        ):
            raise httpx.ProtocolError("Request outside the authorized Scoping experiment")
        request.extensions["scoping_exchange"] = len(exchanges)
        exchanges.append({
            "stage": stage, "invocation": delivery.invocation if delivery else None,
            "request_bytes": len(request.content), "request_sha256": sha256(request.content).hexdigest(),
            "request": wire,
        })
        save(f"wire-{len(exchanges):03}.json", exchanges[-1])

    async def record_response(response):
        index = response.request.extensions["scoping_exchange"]
        await response.aread()
        if api_key in response.text:
            raise httpx.ProtocolError("Provider response contained a credential")
        try:
            body = response.json()
        except ValueError:
            body = response.text
        exchanges[index].update(http_status=response.status_code, response=body)
        save(f"wire-{index + 1:03}.json", exchanges[index])

    def client(**kwargs):
        return sdk(**kwargs, http_client=httpx.AsyncClient(
            follow_redirects=False, event_hooks={"request": [record_request], "response": [record_response]},
            transport=httpx.MockTransport(offline_response) if offline else None,
        ))

    def configured_application(**kwargs):
        kwargs["initial_scoping"] = replace(
            kwargs["initial_scoping"], seconds=CASE_SECONDS, max_reads=QUOTAS[Resource.NETWORK_READ],
            max_accesses=QUOTAS[Resource.EVIDENCE_ACCESS], max_raw_bytes=QUOTAS[Resource.MODEL_RAW_BYTES],
        )
        return application(**kwargs, quotas=QUOTAS, wall_time_seconds=CASE_SECONDS)

    async def record_initial(scoper):
        nonlocal active_session
        active_session = scoper.session
        save("initial.json", snapshot(active_session))
        await initialize(scoper)

    async def stop_before_gda(agent, *, context_pack, decision_input, **kwargs):
        pack = context_pack()
        projector = decision_input.__self__
        projection = projector.read_relation_projection()
        access = projector.session.access
        save("handoff.json", {
            "context_pack": pack.model_dump(mode="json"), "model_input": decision_input(pack),
            "topology_projection": {
                "groups": [group.summary.model_dump(mode="json") for group in projection.groups],
                "discoveries": [row.model_dump(mode="json") for row in projection.discoveries],
                "historical_discoveries": [row.model_dump(mode="json")
                                           for row in projection.historical_discoveries],
            },
            "authorized_observations": [row.observation_id for row in active_session.committed_observations
                                        if access.permits_observation(row)],
        })
        if capture_mock_gda:
            await run_gda(agent, context_pack=context_pack, decision_input=decision_input, **kwargs)
        raise ScopingCheckpoint

    save("public_question.json", public.public_payload())
    save("experiment.json", {"offline": offline, "model": MODEL, "provider": PROVIDER,
                             "server": args.server, "case_quotas": QUOTAS, "case_seconds": CASE_SECONDS,
                             "working_set_bytes": WORKING_SET_BYTES})
    try:
        with MonkeyPatch.context() as patch:
            patch.setattr(openai, "AsyncOpenAI", client)
            patch.setattr(runner, "VerificationCaseApplication", configured_application)
            patch.setattr(scoping_runner.ScopingRunner, "initialize_scoping", record_initial)
            patch.setattr(GeneralDiagnosisAgent, "run", stop_before_gda)
            patch.setitem(ROLE_RAW_TURN_BYTES, "scoping", WORKING_SET_BYTES)
            patch.setattr(scoping_runner, "ACCESS_LIMITS", {
                resource: QUOTAS[resource] for resource in scoping_runner.ACCESS_LIMITS
            })
            await runner._diagnose(args, public, store, config, environment, "case:ctbench-q1:")
    except ScopingCheckpoint:
        pass
    finally:
        if active_session is not None:
            save("trace.json", active_session.trace.events)
            end = snapshot(active_session)
            save("final.json", end)
            save("topology-pool.json", end["topology"])
    if (
        active_session is None or not (directory / "handoff.json").exists()
        or len(end["scoping_results"]) != 1
        or (offline and not end["topology"]["discoveries"])
        or (capture_mock_gda and not (directory / "mock-gda-wire-001.json").exists())
    ):
        raise RuntimeError("Scoping checkpoint did not meet the experiment preflight")
    print(f"case_id={active_session.case.case_id} requests={len(exchanges)} artifacts={directory}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--server", default="http://127.0.0.1:8030")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--dotenv", default=ROOT / ".env", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true")
    mode.add_argument("--approved-q1-live", action="store_true")
    args = parser.parse_args()
    args.model = MODEL
    args.input = ROOT / "CTBench_question" / "q1_full_question_information.json"
    case = CTBenchCase.load(args.input)
    environment = runner._replay_environment(args, case)
    config = runner.load_pipeline_config(args.dotenv) if args.approved_q1_live else {
        "OPENAI_API_KEY": "q1-scoping-offline-fixture",
        "OPENAI_BASE_URL": PROVIDER,
    }
    if not config.get("OPENAI_API_KEY") or (config.get("OPENAI_BASE_URL") or "").rstrip("/") not in {
        PROVIDER, "https://api.deepseek.com",
    }:
        parser.error("The approved DeepSeek endpoint and an API key are required")
    config.update(OPENAI_BASE_URL=PROVIDER, ANTHILL_DEEPSEEK_THINKING="false")
    args.run_dir = args.run_dir.resolve()
    args.run_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    asyncio.run(run(args, case, environment, config))


if __name__ == "__main__":
    main()
