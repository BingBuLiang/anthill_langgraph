"""Compare P0 revisions through the read-only CTBench diagnosis entry point."""

import argparse
import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import httpx
import openai
from run_ctbench import _diagnose, _replay_environment

from anthill.workbench.projection import material_ranges
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.ctbench.case import CTBenchCase
from anthill.entrypoints.pipeline import load_pipeline_config

SCENARIOS = {
    "q1": (1, "CORE_SW_01", (
        "display vrrp verbose", "display current-configuration interface Vlanif120",
        "display vlan", "display interface brief",
    )),
    "bgp": (37, "SH_AR", ("display bgp peer", "display bgp routing-table")),
    "ospf": (37, "CORE_SW_01", ("display ospf peer", "display ospf lsdb", "display ospf routing")),
}


class ExperimentTransport(httpx.AsyncBaseTransport):
    """Record only request metrics and optionally return the controlled Scoping replies."""

    def __init__(
        self, question: str, device: str, commands: tuple[str, ...], trace: Path, *, fixed: bool,
    ) -> None:
        self.network = httpx.AsyncHTTPTransport()
        self.question = question
        self.device = device
        self.commands = commands
        self.trace = trace
        self.fixed = fixed

    async def aclose(self) -> None:
        await self.network.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        content = await request.aread()
        body = json.loads(content)
        messages = body["messages"]
        self.record_wire(messages, len(content))
        if not self.fixed:
            return await self.network.handle_async_request(request)
        if "tools" not in body:
            return self.complete(body, content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": self.question,
                                       "object_hints": [self.device]}]},
                "seed_hints": [self.device],
            })
        if messages[0]["content"].startswith("# Scoping Agent"):
            payload = json.loads(messages[-1]["content"])
            if payload.get("mode") == "INITIAL_SCOPE":
                observations = payload["context_pack"].get("materials", [])
                if not observations:
                    return self.complete(body, calls=[
                        ("read_cli", {"device": self.device, "command": command,
                                      "purpose": "Collect a fixed local protocol observation"})
                        for command in self.commands
                    ])
                return self.complete(body, calls=[("return_result", {
                    "observation_refs": [row["ref"] for row in observations],
                })])
        return await self.network.handle_async_request(request)

    def record_wire(self, messages: list[dict], request_bytes: int) -> None:
        windows = []
        retained_bytes = 0
        for message in messages:
            if message["role"] not in {"user", "tool"}:
                continue
            try:
                payload = json.loads(message["content"])
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            for node in (payload, payload.get("context_pack", {})):
                feedback = node.get("evidence_access_feedback") or {}
                retained_bytes += len(feedback.get("retained_text", "").encode())
                for item in (
                    *material_ranges(node), *feedback.get("windows", []),
                    *node.get("previously_delivered_windows", []),
                ):
                    data = item["text"].encode()
                    windows.append({
                        **{key: item.get(key) for key in (
                            "receipt_id", "observation_id", "stream", "start_byte", "end_byte", "blob_digest",
                        )},
                        "text_sha256": hashlib.sha256(data).hexdigest(),
                        "message_role": message["role"], "raw_bytes": len(data),
                    })
        with self.trace.open("a", encoding="utf-8") as log:
            log.write(json.dumps({
                "request_bytes": request_bytes, "windows": windows,
                "raw_bytes": retained_bytes + sum(row["raw_bytes"] for row in windows),
            }) + "\n")

    @staticmethod
    def complete(body: dict, *, content: dict | None = None, calls: list | None = None) -> httpx.Response:
        message: dict = {"role": "assistant"}
        if calls:
            message["tool_calls"] = [
                {"id": f"fixture-{index}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(arguments)}}
                for index, (name, arguments) in enumerate(calls)
            ]
        else:
            message["content"] = json.dumps(content)
        return httpx.Response(200, json={
            "id": "fixed-scoping", "object": "chat.completion", "created": 1,
            "model": body["model"], "choices": [
                {"index": 0, "finish_reason": "tool_calls" if calls else "stop", "message": message},
            ],
        })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment", choices=("e1", "e2"))
    parser.add_argument("scenario", choices=tuple(SCENARIOS))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--workspace", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--server", default="http://127.0.0.1:18130")
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument("--timeout", type=float, default=10)
    args = parser.parse_args()
    number, device, commands = SCENARIOS[args.scenario]
    if number == 1 and args.experiment == "e2":
        # The normal single-end experiment uses the existing full Q1 command catalog.
        commands = ()
    data = args.workspace / "CTBench_question"
    args.input = data / f"q{number}_full_question_information.json"
    case = CTBenchCase.load(args.input)
    if number != 1:
        protocol = args.scenario.upper()
        public_format = "\n".join(
            line for line in case.question.splitlines()
            if line.startswith(("Route fault output format:", "Port fault output format:"))
        )
        case = replace(
            case, excluded_fault_devices=(),
            question=f"{public_format}\n"
                     f"Can the local {protocol} routing state on {device} be characterized by "
                     "comparing the available protocol observations? Report uncertainty and whether "
                     "the observations establish any fault.",
        )
    environment = _replay_environment(args, case)
    commands = commands or environment.command_catalog[device]
    if not set(commands) <= set(environment.command_catalog[device]):
        raise ValueError(f"The static capture catalog does not provide the chosen commands for {device}")
    environment = replace(environment, command_catalog={device: commands})
    config = load_pipeline_config(args.workspace / ".env")
    config["ANTHILL_DEEPSEEK_THINKING"] = "false"

    # Hash only the selected device's captures. The public task excludes answer fields.
    source_dir = next(path for path in (data / str(number)).iterdir()
                      if path.is_dir() and path.name.upper() == device)
    capture_hashes = {}
    for command in commands:
        capture = source_dir / (command.replace(" ", "_") + ".txt")
        if not capture.is_file() and command.startswith("display current-configuration interface "):
            capture = source_dir / "display_current-configuration.txt"
        if capture.is_file():
            capture_hashes[command] = hashlib.sha256(capture.read_bytes()).hexdigest()
    inputs = {
        "task": case.public_payload(), "commands": {device: list(commands)}, "capture_sha256": capture_hashes,
        "experiment": args.experiment, "model": args.model, "thinking": False,
    }
    serialized = json.dumps(inputs, ensure_ascii=False, sort_keys=True)
    args.directory.mkdir(mode=0o700)
    (args.directory / "inputs.json").write_text(serialized, encoding="utf-8")
    print("input_sha256", hashlib.sha256(serialized.encode()).hexdigest(), flush=True)

    sdk = openai.AsyncOpenAI
    def client(**kwargs):
        transport = ExperimentTransport(
            case.question, device, commands, args.directory / "requests.jsonl",
            fixed=args.experiment == "e1",
        )
        return sdk(**kwargs, http_client=httpx.AsyncClient(transport=transport))

    openai.AsyncOpenAI = client
    try:
        result = asyncio.run(_diagnose(
            args, case, SQLiteDomainStore(args.directory / "state.sqlite3"), config, environment,
            f"case:p0-{args.scenario}:",
        ))
    finally:
        openai.AsyncOpenAI = sdk
    (args.directory / "result.json").write_text(result.model_dump_json(indent=2), encoding="utf-8")
    print(result.case_id, result.status.value, flush=True)


if __name__ == "__main__":
    main()
