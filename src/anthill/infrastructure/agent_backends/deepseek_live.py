"""Forward DSH Messages requests to DeepSeek with per-request Case accounting."""

import json
import time

import httpx
from pydantic import BaseModel, ValidationError

from anthill.agents.models import InvalidProposal
from anthill.contracts.base import strict_json
from anthill.contracts.errors import ContractViolation
from anthill.host.exceptions import ModelCallFailed
from anthill.infrastructure.agent_backends.dsh_chat import chat_request, messages_stream
from anthill.infrastructure.agent_backends.harness import HarnessBackend, tool_batch

DEEPSEEK_BASE_URL = "https://api.deepseek.com"


class LiveHarness(HarnessBackend):
    runtime_id = "dsh"

    def __init__(
        self, binary, api_key, directory, *, base_url=DEEPSEEK_BASE_URL, model=None, roles=None,
    ):
        super().__init__(binary, None, directory / "dsh.jsonl")
        self.api_key = api_key
        base_url = base_url.rstrip("/").removesuffix("/v1")
        if base_url == DEEPSEEK_BASE_URL:
            base_url += "/anthropic"
        self.chat = not base_url.endswith("/anthropic")
        if self.chat and model:
            self.model_id = model
        self.endpoint = base_url + ("/v1/chat/completions" if self.chat else "/v1/messages")
        self.workspace_dir = directory / "workspace"
        self.session_dir = directory / "sessions"
        self.sdk = directory / "sdk"
        self.sdk.mkdir(mode=0o700)

    async def invoke_interpretation[T: BaseModel](
        self, instructions: str, question: str, schema: type[T], *, max_tokens: int,
        feedback: str | None = None,
    ) -> tuple[T | None, int]:
        """One pre-Case Messages request. Admission owns the reservation and settlement."""
        name = "interpret_task"
        messages = [dict(role="user", content=question)]
        if feedback:
            messages.append(dict(role="user", content=feedback))
        body: dict = dict(
            model=self.model_id, system=instructions, stream=True,
            thinking={"type": "disabled"}, max_tokens=min(6000, max_tokens),
            messages=messages,
            tools=[dict(
                name=name, description=schema.__doc__, input_schema=schema.model_json_schema(),
            )],
        )
        try:
            data, tokens = await self._messages(
                "task-interpreter", body, False, None, admission_limit=max_tokens,
            )
        except ModelCallFailed:
            raise
        except httpx.HTTPError as exc:
            raise ModelCallFailed("PROVIDER_ERROR") from exc
        except (ValueError, KeyError, TypeError, ContractViolation) as exc:
            raise ModelCallFailed("USAGE_UNCERTAIN") from exc
        try:
            calls = tool_batch(data, {name}, decode=strict_json)
            if len(calls) == 1:
                return schema.model_validate(calls[0][1]), tokens
        except ValidationError as exc:
            issues = []
            for error in exc.errors(include_input=False, include_url=False):
                field = ".".join(map(str, error["loc"]))
                issues.append(f"{field}: {error['msg']}")
            raise InvalidProposal("Correct these fields: " + "; ".join(issues), tokens) from exc
        except (ValueError, KeyError, TypeError, ContractViolation):
            pass
        return None, tokens

    async def forward(self, actor, body, compact, charge):
        data, _ = await self._messages(actor, body, compact, charge)
        return data

    async def _messages(self, actor, body, compact, charge, *, admission_limit=None):
        if self.chat:
            body = chat_request(body)
            headers = {"Authorization": f"Bearer {self.api_key}"}
        else:
            headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}
        payload = json.dumps(body, ensure_ascii=False).encode()
        if admission_limit is not None and len(payload) + body["max_tokens"] > admission_limit:
            raise ModelCallFailed("DSH_REQUEST_TOO_LARGE", stage="BEFORE_DISPATCH")
        self.sequence += 1
        prefix = self.sdk / f"{self.sequence:04d}-{actor}"
        key = None
        if charge is not None:
            key = charge(actor, len(payload), body["max_tokens"], compact)
        prefix.with_suffix(".request.json").write_bytes(payload)
        self.log(actor, "request", body)
        start = time.monotonic()
        async with httpx.AsyncClient(timeout=110) as client:
            response = await client.post(
                self.endpoint, headers={**headers, "content-type": "application/json"},
                content=payload,
            )
        prefix.with_suffix(".response.sse").write_bytes(response.content)
        response.raise_for_status()
        data = response.text
        if self.chat:
            data = messages_stream(data, self.model_id, self.sequence)
            prefix.with_suffix(".messages.sse").write_text(data)
        calls = []
        incoming = outgoing = None
        for line in data.splitlines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:])
            kind = event["type"]
            if kind == "message_start":
                usage = event["message"]["usage"]
                counts = (
                    usage["input_tokens"], usage.get("cache_creation_input_tokens", 0),
                    usage.get("cache_read_input_tokens", 0),
                )
                if any(type(n) is not int or n < 0 for n in counts):
                    raise ContractViolation("INVALID_USAGE")
                incoming = sum(counts)
            elif kind == "message_delta":
                outgoing = event["usage"]["output_tokens"]
            elif kind == "content_block_start" and event["content_block"]["type"] == "tool_use":
                calls.append(event["content_block"]["name"])
        if incoming is None or type(outgoing) is not int or outgoing < 0:
            raise ContractViolation("MISSING_USAGE")
        if charge is not None:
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
        return data, incoming + outgoing
