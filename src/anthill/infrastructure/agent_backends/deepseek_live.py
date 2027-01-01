"""Forward DSH Messages requests to DeepSeek with per-request Case accounting."""

import json
import time

import httpx

from anthill.contracts.errors import ContractViolation
from anthill.infrastructure.agent_backends.harness import HarnessBackend


class LiveHarness(HarnessBackend):
    runtime_id = "dsh"

    def __init__(self, binary, api_key, directory):
        super().__init__(binary, None, directory / "dsh.jsonl")
        self.api_key = api_key
        self.workspace_dir = directory / "workspace"
        self.session_dir = directory / "sessions"
        self.sdk = directory / "sdk"
        self.sdk.mkdir(mode=0o700)

    async def forward(self, actor, body, compact, charge):
        self.sequence += 1
        prefix = self.sdk / f"{self.sequence:04d}-{actor}"
        body.update(model="deepseek-flash", temperature=0, thinking={"type": "disabled"})
        body.pop("output_config", None)
        if not compact:
            body["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
        payload = json.dumps(body, ensure_ascii=False).encode()
        key = charge(actor, len(payload), body["max_tokens"], compact)
        prefix.with_suffix(".request.json").write_bytes(payload)
        self.log(actor, "request", body)
        start = time.monotonic()
        async with httpx.AsyncClient(timeout=110) as client:
            response = await client.post(
                "https://api.deepseek.com/anthropic/v1/messages",
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                content=payload,
            )
        prefix.with_suffix(".response.sse").write_bytes(response.content)
        response.raise_for_status()
        data = response.text
        calls = []
        incoming = outgoing = None
        for line in data.splitlines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:])
            kind = event["type"]
            if kind == "message_start":
                usage = event["message"]["usage"]
                incoming = sum(
                    usage.get(k, 0)
                    for k in (
                        "input_tokens",
                        "cache_creation_input_tokens",
                        "cache_read_input_tokens",
                    )
                )
            elif kind == "message_delta":
                outgoing = event["usage"]["output_tokens"]
            elif kind == "content_block_start" and event["content_block"]["type"] == "tool_use":
                block = event["content_block"]
                calls.append([block["name"], "", block["id"]])
            elif kind == "content_block_delta" and event["delta"]["type"] == "input_json_delta":
                calls[-1][1] += event["delta"]["partial_json"]
        if incoming is None or outgoing is None:
            raise ContractViolation("MISSING_USAGE")
        self.account(key, actor, incoming, outgoing, compact)
        stats = dict(
            index=self.sequence,
            actor=actor,
            input=incoming,
            output=outgoing,
            seconds=round(time.monotonic() - start, 2),
            compact=compact,
            tools=[c[0] for c in calls],
        )
        self.log(actor, "usage", stats)
        print(json.dumps(stats), flush=True)
        if len(calls) > 1:
            raise ContractViolation("PARALLEL_TOOL_CALLS_UNSUPPORTED")
        if calls:
            calls[0][1] = json.loads(calls[0][1] or "{}")
        return data, calls[0] if calls else None
