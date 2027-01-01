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
                calls.append(event["content_block"]["name"])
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
            tools=calls,
        )
        self.log(actor, "usage", stats)
        print(json.dumps(stats), flush=True)
        return data
