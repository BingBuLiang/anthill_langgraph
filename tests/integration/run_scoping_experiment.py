"""Run only Q1 initialization and production Scoping, with an SDK wire archive."""

import argparse
import asyncio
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

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.evidence_access import ROLE_RAW_TURN_BYTES
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource as Resource
from anthill.ctbench import CTBenchCase
from anthill.diagnosis.agents.structured import model_delivery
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
CASE_SECONDS = 480


def offline_response(request):
    wire = json.loads(request.content)
    payload = json.loads(wire["messages"][-1]["content"])
    message = {"role": "assistant", "content": "{}"}
    finish = "stop"
    if "tools" in wire:
        previous_tools = {call["function"]["name"] for row in wire["messages"]
                          if row["role"] == "assistant" for call in row.get("tool_calls", [])}
        if not previous_tools:
            tool = "observe"
            args = {"device": "CORE_SW_01", "command": "display ip interface brief",
                    "purpose": "Check the reported VLAN interface in the local capture."}
        elif "structure_update" not in previous_tools:
            window = next(row for row in material_ranges(payload) if "Vlanif120" in row["text"])
            tool = "structure_update"
            args = {"assertions": [{"kind": "object", "subject": {
                "type": "interface", "device": "CORE_SW_01", "name": "Vlanif120",
            }, "basis_refs": [window["source_ref"]]}]}
        else:
            tool, args = "handoff", {
                "handoff_readiness": "PARTIAL",
                "unresolved_premises": [{
                    "premise": "The peer attachment is unverified.",
                    "impact_on_diagnosis": "This capture does not establish the complete network path.",
                }],
            }
        finish = "tool_calls"
        message = {"role": "assistant", "content": None, "tool_calls": [{
            "id": f"offline-{tool}", "type": "function",
            "function": {"name": tool, "arguments": json.dumps(args)},
        }]}
    return httpx.Response(200, json={
        "id": "offline-scoping", "object": "chat.completion", "created": 0, "model": MODEL,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    })


async def run(args, public, environment, config, *, working_set_bytes=None, quotas=QUOTAS):
    directory = args.run_dir
    offline = args.offline
    api_key = config["OPENAI_API_KEY"]
    store = SQLiteDomainStore(directory / "state.sqlite3")
    exchanges = []
    sdk = openai.AsyncOpenAI
    def save(name, value):
        encoded = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
        if api_key in encoded:
            raise ValueError("Credential present in experiment artifact")
        (directory / name).write_text(encoded, encoding="utf-8")

    def snapshot(case_id):
        with store.transaction(write=False) as tx:
            revision, budget = tx.budget(case_id, "VERIFICATION")
            return {
                "case": tx.get(case_id).model_dump(mode="json"),
                "scope": tx.scope(case_id).model_dump(mode="json"),
                "inventory": [item.model_dump(mode="json") for item in tx.inventories(case_id)],
                "topology": tx.topology(case_id).model_dump(mode="json"),
                "observations": [row.model_dump(mode="json") for row in tx.observations(case_id)],
                "evidence": [row.model_dump(mode="json") for row in tx.evidence(case_id, include_invalid=True)],
                "spans": [row.model_dump(mode="json") for row in tx.spans(case_id, limit=-1)],
                "scoping_results": [row.model_dump(mode="json") for row in tx.scoping_results(case_id)],
                "budget": {"revision": revision, "limits": budget.limits, "used": budget.used,
                           "reservations": budget.reservations},
            }

    async def record_request(request):
        wire = json.loads(request.content)
        delivery = model_delivery.get()
        stage = "investigation" if delivery else "interpretation"
        if (
            request.method != "POST" or request.url != httpx.URL(f"{PROVIDER}/chat/completions")
            or wire.get("model") != MODEL or wire.get("max_tokens") != MAX_OUTPUT_TOKENS
            or wire.get("thinking") != {"type": "disabled"}
            or len(request.content) > MAX_INPUT_BYTES or len(exchanges) >= quotas[Resource.LLM_CALL]
            or (delivery and (delivery.role != ROLE or not wire.get("tools")))
            or (not delivery and (wire.get("tools")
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

    scoping_limits = ScopingLimits(
        seconds=CASE_SECONDS, max_reads=quotas[Resource.NETWORK_READ],
        max_calls=quotas[Resource.LLM_CALL], max_accesses=quotas[Resource.EVIDENCE_ACCESS],
        max_raw_bytes=quotas[Resource.MODEL_RAW_BYTES], working_set_bytes=working_set_bytes,
    )
    save("public_question.json", public.public_payload())
    save("experiment.json", {"offline": offline, "model": MODEL, "provider": PROVIDER,
                             "server": args.server, "case_quotas": quotas, "case_seconds": CASE_SECONDS,
                             "working_set_bytes": working_set_bytes or ROLE_RAW_TURN_BYTES["scoping"]})
    # Override only the SDK transport for recording and offline replay. The production
    # Application selects the Scoping-only lifecycle and receives the explicit quotas.
    with MonkeyPatch.context() as patch:
        patch.setattr(openai, "AsyncOpenAI", client)
        result = await runner._diagnose(
            args, public, store, config, environment, "case:ctbench-q1:",
            scoping_only=True, scoping_limits=scoping_limits,
            quotas=quotas, wall_time_seconds=CASE_SECONDS,
        )
    end = snapshot(result.case_id)
    save("trace.json", result.diagnosis_trace)
    save("final.json", end)
    save("topology-pool.json", end["topology"])
    save("handoff.json", {
        "context_pack": result.context_pack.model_dump(mode="json"),
        "scoping_results": end["scoping_results"],
    })
    if len(end["scoping_results"]) != 1 or (offline and (
        not end["topology"]["nodes"] or end["scoping_results"][0].get("local_payload") is None
        or end["scoping_results"][0].get("communication_ref") is not None
    )):
        raise RuntimeError("Scoping handoff did not meet the experiment preflight")
    print(f"case_id={result.case_id} requests={len(exchanges)} artifacts={directory}")



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--server", default="http://127.0.0.1:8030")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--dotenv", default=ROOT / ".env", type=Path)
    parser.add_argument("--working-set-bytes", type=int, help="Scoping raw window budget per request.")
    parser.add_argument("--archive-scan-bytes", type=int, default=QUOTAS[Resource.ARCHIVE_SCAN_BYTES])
    parser.add_argument("--model-raw-bytes", type=int, default=QUOTAS[Resource.MODEL_RAW_BYTES])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true")
    mode.add_argument("--approved-q1-live", action="store_true")
    args = parser.parse_args()
    if args.working_set_bytes is not None and args.working_set_bytes <= 0:
        parser.error("--working-set-bytes must be positive")
    if min(args.archive_scan_bytes, args.model_raw_bytes) <= 0:
        parser.error("--archive-scan-bytes and --model-raw-bytes must be positive")
    quotas = QUOTAS | {
        Resource.ARCHIVE_SCAN_BYTES: args.archive_scan_bytes,
        Resource.MODEL_RAW_BYTES: args.model_raw_bytes,
    }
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
    asyncio.run(run(args, case, environment, config, working_set_bytes=args.working_set_bytes, quotas=quotas))


if __name__ == "__main__":
    main()
