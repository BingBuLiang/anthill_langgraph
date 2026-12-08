"""Controlled Q1 prefixes on the ordinary SDK and Host execution path."""

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import httpx

STAGES = ("hypothesize", "verify", "hva", "joint")
HISTORICAL_RUN = Path(".anthill/ctbench/20261208-context-engineering/run-03/sdk")
MAX_PAID_WIRE_BYTES = 130_000
MAX_PAID_OUTPUT_TOKENS = 6_000


def frozen_observations(directory: Path) -> tuple[dict, ...]:
    """Replay only historical read selectors. The Host collects and delivers fresh replay evidence."""
    rows = {}
    for path in sorted(directory.glob("*-request.json")):
        request = json.loads(path.read_bytes())["body"]
        if not request["messages"][0]["content"].startswith("# Scoping Agent"):
            continue
        response = json.loads(path.with_name(path.name.replace("-request", "-response")).read_bytes())
        for call in response["body"]["choices"][0]["message"].get("tool_calls", ()):
            function = call["function"]
            if function["name"] == "read_cli":
                arguments = json.loads(function["arguments"])
                rows.setdefault((arguments["device"], arguments["command"]), arguments)
    if len(rows) != 8:
        raise ValueError("The frozen Run03 Scoping prefix must contain eight distinct Q1 reads.")
    return tuple(rows.values())


def response(request: httpx.Request, actions: list[tuple[str, dict]], index: int) -> httpx.Response:
    calls = [
        {"id": f"p1-{index}-{i}", "type": "function",
         "function": {"name": name, "arguments": json.dumps(arguments)}}
        for i, (name, arguments) in enumerate(actions)
    ]
    return httpx.Response(200, request=request, json={
        "id": f"p1-controlled-{index}", "object": "chat.completion", "created": 1,
        "model": "ctbench-p1-controlled-prefix",
        "choices": [{"index": 0, "finish_reason": "tool_calls",
                     "message": {"role": "assistant", "content": None, "tool_calls": calls}}],
    })


class StageTransport(httpx.AsyncBaseTransport):
    """Supply a fixed prefix and forward only the role under measurement."""

    def __init__(
        self, stage: str, observations: tuple[dict, ...], max_paid_requests: int,
        paid_audit: Path,
    ) -> None:
        self.stage = stage
        self.observations = observations
        self.max_paid_requests = max_paid_requests
        self.paid_requests = 0
        self.paid_audit = paid_audit
        self.scoping_round = 0
        self.request_index = 0
        self.seeded = False
        self.dispatched = False

    def role_call_limit(self, role: str) -> int | None:
        """The provider allowance for the measured phase, before the next request."""
        if not self.max_paid_requests:
            return None
        remaining = self.max_paid_requests - self.paid_requests
        if role == "diagnosis.verifier" and self.stage in {"hva", "joint"}:
            return max(0, remaining - (2 if self.stage == "joint" else 0))
        if role == "diagnosis.general":
            if self.stage == "hypothesize" or self.stage == "verify" and self.seeded and not self.dispatched:
                return remaining
            if self.stage == "joint" and self.seeded and self.dispatched:
                return remaining
        return None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        wire = json.loads(body)
        role = wire["messages"][0]["content"].splitlines()[0]
        payload = json.loads(wire["messages"][-1]["content"])
        tools = {row["function"]["name"] for row in wire.get("tools", ())}
        self.request_index += 1
        actions = self.controlled_actions(role, payload, tools)
        if actions is not None:
            if any(name not in tools for name, _ in actions):
                raise ValueError("A controlled action is unavailable on the current SDK menu.")
            return response(request, actions, self.request_index)
        verifying = role.startswith("# Hypothesis Verification Agent")
        model_role = "diagnosis.verifier" if verifying else "diagnosis.general"
        if self.role_call_limit(model_role) == 0 or self.paid_requests >= self.max_paid_requests:
            return httpx.Response(432, request=request, json={
                "error": {"message": "P1 paid request allowance reached.", "type": "p1_request_limit"},
            })
        if (
            request.url.scheme != "https" or request.url.host != "api.deepseek.com"
            or wire["model"] != "deepseek-flash" or len(body) > MAX_PAID_WIRE_BYTES
            or not 0 < wire["max_tokens"] <= MAX_PAID_OUTPUT_TOKENS
        ):
            return httpx.Response(432, request=request, json={
                "error": {"message": "P1 request exceeds the measured model or token envelope.",
                          "type": "p1_request_envelope"},
            })
        self.paid_requests += 1
        attempt = {"attempt": self.paid_requests, "sdk_index": self.request_index,
                   "sent_at": datetime.now(UTC).isoformat(), "role": role, "request_bytes": len(body)}
        self.record_paid({**attempt, "event": "sent"})
        async with httpx.AsyncHTTPTransport(retries=0) as upstream:
            upstream_response = await upstream.handle_async_request(request)
            await upstream_response.aread()
        try:
            payload = upstream_response.json()
        except ValueError:
            payload = {}
        self.record_paid({
            **attempt, "event": "received", "http_status": upstream_response.status_code,
            "model": payload.get("model"), "usage": payload.get("usage"),
        })
        return upstream_response

    def record_paid(self, event: dict) -> None:
        with self.paid_audit.open("a", encoding="utf-8") as log:
            log.write(json.dumps(event) + "\n")

    def controlled_actions(self, role: str, payload: dict, tools: set[str]) -> list[tuple[str, dict]] | None:
        if role.startswith("# Scoping Agent"):
            if self.scoping_round == 0 and "observe" in tools:
                self.scoping_round += 1
                return [("observe", row) for row in self.observations[:4]]
            if self.scoping_round == 1 and "observe" in tools:
                self.scoping_round += 1
                return [("observe", row) for row in self.observations[4:]]
            return [("handoff", {
                "summary": "Local replay captures cover the two devices' VRRP state, interface settings and VLAN inventory.",
                "unresolved": ["Whether advertisements are exchanged across the relevant VLAN."],
                "limitations": ["Local static snapshots give no direct end-to-end packet-delivery observation."],
                "sufficiency": "PARTIAL",
            })]
        if role.startswith("# Hypothesis Verification Agent"):
            self.dispatched = True
            if self.stage in {"hva", "joint"} and self.max_paid_requests:
                return None
            return [("report", {"status": "UNDETERMINED",
                                "rationale": "The controlled pass measures execution only."})]
        if not role.startswith("# General Diagnosis Agent"):
            raise ValueError(f"Unexpected SDK role in controlled Q1 run: {role}")
        hypotheses = payload["context_pack"].get("epistemic_state", {}).get("hypotheses", ())
        if (self.stage != "hypothesize" or not self.max_paid_requests) and not self.seeded and "hypothesize" in tools:
            self.seeded = True
            return [("hypothesize", {"hypotheses": [{
                "mechanism": "An interruption of the local L2 forwarding path prevents peer advertisements from arriving.",
                "rationale": "Local protocol state does not establish packet delivery across the segment.",
                "fault_targets": ["CORE_SW_01"],
            }]})]
        if (self.stage in {"hva", "joint"} or not self.max_paid_requests and self.stage == "verify") and not self.dispatched:
            pack = payload["context_pack"]
            hypothesis = pack["epistemic_state"]["hypotheses"][0]
            self.dispatched = True
            return [("verify", {
                "target_hypotheses": [hypothesis["version_ref"]],
                "purpose": "confirm",
                "question": "What do the observations establish about delivery of peer advertisements?",
                "rationale": "Check the transport premise of the candidate mechanism.",
                "focus_devices": ["CORE_SW_01", "CORE_SW_02"],
                "reference_cues": [row["capture_ref"] for row in pack["evidence_catalog"]
                                   if row.get("content_kind") == "RAW_CAPTURE"],
            })]
        if (not self.max_paid_requests or self.stage == "hva"
                or self.stage == "hypothesize" and hypotheses
                or self.stage == "verify" and self.dispatched):
            return [("respond", {"decision": "abstain", "summary": "The controlled pass is complete."})]
        return None

    def sdk(self):
        """Install only in the experimental CLI. SDK hooks and Host admission still run."""
        import openai

        constructor = openai.AsyncOpenAI

        def client(**kwargs):
            return constructor(**kwargs, http_client=httpx.AsyncClient(transport=self))

        return patch.object(openai, "AsyncOpenAI", client)
