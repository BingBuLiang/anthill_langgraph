"""Opt-in private HTTP audit for real CTBench model experiments."""

import json
import os
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from anthill.infrastructure.agent_backends.model_debug import (
    PRIVATE_KEY_BLOCK,
    SECRET_ASSIGNMENT,
    SECRET_KEY_FIELD,
    SECRET_TOKEN,
)

_ROLES = {
    "# Scoping Agent": "scoping",
    "# General Diagnosis Agent": "gda",
    "# Hypothesis Verification Agent": "hva",
}
_STATIC_USER_KEYS = {"mode", "scoping_goal", "goal", "reported_symptoms", "exact_targets"}
_STATIC_WORKBENCH_KEYS = {"question", "diagnosis_goal", "task_constraints", "scoping_result"}


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _raw_bytes(value) -> int:
    if isinstance(value, list):
        return sum(_raw_bytes(row) for row in value)
    if isinstance(value, dict):
        if {"observation_id", "stream", "start_byte", "end_byte", "text"} <= value.keys():
            return len(value["text"].encode())
        return sum(_raw_bytes(row) for row in value.values())
    return 0


def _request_sizes(payload: dict) -> dict:
    messages = payload.get("messages", ())
    system = next((row["content"] for row in messages if row["role"] == "system"), "")
    role = next(
        (role for prefix, role in _ROLES.items() if system.startswith(prefix)), "initialization",
    )
    users = [row["content"] for row in messages if row["role"] == "user"]
    user = json.loads(users[-1] if users else "{}")
    workbench = user.get("context_pack", user.get("context", {}))
    raw_bytes = _raw_bytes(user)
    static = {key: user.pop(key) for key in _STATIC_USER_KEYS if key in user}
    static.update({key: workbench.pop(key) for key in _STATIC_WORKBENCH_KEYS if key in workbench})
    task_bytes = sum(len(content.encode()) for content in users[:-1])
    history = [row for row in messages if row["role"] in {"assistant", "tool"}]
    native = {}
    if history or task_bytes:
        tool_results = [json.loads(row["content"]) for row in history if row["role"] == "tool"]
        history_raw_bytes = _raw_bytes(tool_results)
        native = {
            "task_bytes": task_bytes,
            "native_history_bytes": len(_json_bytes(history)) if history else 0,
            "native_tool_results": len(tool_results),
            "tool_result_raw_window_bytes": history_raw_bytes,
            "wire_raw_window_bytes": _raw_bytes([json.loads(content) for content in users[:-1]])
            + raw_bytes + history_raw_bytes,
        }
    return {
        "role": role,
        "system_bytes": len(system.encode()),
        "tool_bytes": len(_json_bytes(payload.get("tools", []))) if "tools" in payload else 0,
        "static_bytes": task_bytes + (len(_json_bytes(static)) if static else 0),
        "workbench_bytes": len(_json_bytes(user)),
        "raw_window_bytes": raw_bytes,
        **native,
    }


class CTBenchSDKArchive:
    def __init__(self, directory: Path, api_key: str | None) -> None:
        self.directory = directory / "sdk"
        self.directory.mkdir(mode=0o700, exist_ok=False)
        self.secret = api_key
        self.count = 0

    def _redact(self, value):
        if isinstance(value, list):
            return [self._redact(row) for row in value]
        if isinstance(value, dict):
            return {
                key: "<redacted>" if SECRET_KEY_FIELD.fullmatch(key) else self._redact(row)
                for key, row in value.items()
            }
        if not isinstance(value, str):
            return value
        if value.lstrip().startswith(("{", "[")):
            try:
                nested = json.loads(value)
            except ValueError:
                pass
            else:
                return _json_bytes(self._redact(nested)).decode()
        if self.secret:
            value = value.replace(self.secret, "<redacted>")
        value = PRIVATE_KEY_BLOCK.sub("<redacted>", value)
        return SECRET_TOKEN.sub("<redacted>", SECRET_ASSIGNMENT.sub("<redacted>", value))

    def _save(self, number: int, stage: str, raw: bytes, **extra) -> None:
        record = {"body_bytes": len(raw), "body_sha256": sha256(raw).hexdigest(), **extra}
        try:
            parsed = json.loads(raw)
            if stage == "request":
                record["components"] = _request_sizes(json.loads(raw))
            record["body"] = self._redact(parsed)
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            record["body_status"] = "unavailable"
        data = _json_bytes(record)
        if self.secret and self.secret.encode() in data:
            record.pop("body", None)
            record["body_status"] = "omitted_secret"
            data = _json_bytes(record)
        with open(self.directory / f"{number:04d}-{stage}.json", "xb", opener=self._open_private) as output:
            output.write(data + b"\n")

    @staticmethod
    def _open_private(path, flags):
        return os.open(path, flags, 0o600)

    async def on_request(self, request) -> None:
        self.count += 1
        request.extensions["ctbench_sdk_audit_sequence"] = self.count
        try:
            self._save(self.count, "request", request.content)
        except (OSError, ValueError, TypeError):
            return

    async def on_response(self, response) -> None:
        number = response.request.extensions.get("ctbench_sdk_audit_sequence")
        if number is None:
            return
        body = await response.aread()
        try:
            self._save(number, "response", body, http_status=response.status_code)
        except (OSError, ValueError, TypeError):
            return


@contextmanager
def archive_sdk_http(directory: Path, api_key: str | None):
    """Observe the existing SDK transport without changing the model request."""
    import openai

    archive = CTBenchSDKArchive(directory, api_key)
    constructor = openai.AsyncOpenAI

    def audited_client(**kwargs):
        client = constructor(**kwargs)
        client._client.event_hooks["request"].append(archive.on_request)
        client._client.event_hooks["response"].append(archive.on_response)
        return client

    with patch.object(openai, "AsyncOpenAI", audited_client):
        yield



@contextmanager
def guard_case_model_cost(directory: Path, config):
    """Fail closed before every CTBench send, using provider peak no-cache ceilings."""
    from decimal import Decimal, InvalidOperation

    import openai
    from openai import _base_client

    http = getattr(_base_client, "httpx2", None)
    if http is None:
        import httpx as http

    def positive(name: str, floor: str = "0") -> Decimal:
        try:
            value = Decimal(config.get(name) or "")
        except InvalidOperation:
            value = Decimal(0)
        if not value.is_finite() or value <= 0 or value < Decimal(floor):
            raise ValueError(f"{name} must be a positive USD amount (minimum {floor}).")
        return value

    ceiling = positive("CTBENCH_MAX_MODEL_COST_USD")
    # Operator must explicitly verify peak rates against the current provider price card.
    input_rate = positive("CTBENCH_INPUT_USD_PER_MTOK", "0.30")
    output_rate = positive("CTBENCH_OUTPUT_USD_PER_MTOK", "1.20")
    base_url = (config.get("OPENAI_BASE_URL") or "").rstrip("/")
    if base_url not in ("https://api.deepseek.com", "https://api.deepseek.com/v1"):
        raise ValueError("CTBench open Case limits require the official DeepSeek endpoint.")
    endpoint = http.URL(base_url + "/chat/completions")
    token_ceiling = 1_048_576  # Conservative upper bound for the documented 1M Flash context.
    million = Decimal(1_000_000)
    spent = Decimal(0)
    pending = None
    frozen = False
    attempts = 0
    constructor = openai.AsyncOpenAI

    def audit(log, event: str, **fields) -> None:
        log.write(json.dumps({"event": event, **fields}) + "\n")
        log.flush()
        os.fsync(log.fileno())

    with os.fdopen(os.open(directory / "case-cost.jsonl", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                   "w", encoding="utf-8") as log:
        audit(log, "configured", ceiling_usd=str(ceiling), model="deepseek-flash",
              input_rate=str(input_rate), output_rate=str(output_rate), token_ceiling=token_ceiling)

        def refuse(request, code: str):
            nonlocal frozen
            frozen = True
            audit(log, "blocked", code=code, spent_usd=str(spent), attempts=attempts)
            raise http.ProtocolError(code, request=request)

        async def before_send(request):
            nonlocal attempts, pending
            if frozen or pending is not None:
                refuse(request, "CTBENCH_COST_ACCOUNTING_UNAVAILABLE")
            if request.method != "POST" or request.url != endpoint:
                refuse(request, "CTBENCH_COST_ENDPOINT_MISMATCH")
            try:
                body = json.loads(request.content)
                output = body["max_tokens"]
                if (body["model"] != "deepseek-flash" or body.get("stream", False)
                        or body.get("n", 1) != 1 or type(output) is not int
                        or not 0 < output <= 384_000):
                    raise ValueError
            except (ValueError, TypeError, KeyError):
                refuse(request, "CTBENCH_COST_REQUEST_UNVERIFIED")
            upper = (input_rate * token_ceiling + output_rate * output) / million
            if spent + upper > ceiling:
                refuse(request, "CTBENCH_CASE_COST_LIMIT")
            attempts += 1
            pending = (request, output)
            audit(log, "reserved", attempt=attempts, spent_usd=str(spent), upper_usd=str(upper))

        async def after_receive(response):
            nonlocal pending, spent
            request = response.request
            if pending is None or request is not pending[0]:
                refuse(request, "CTBENCH_COST_RESPONSE_UNCORRELATED")
            await response.aread()
            try:
                body = response.json()
                usage = body["usage"]
                n_in, n_out = usage["prompt_tokens"], usage["completion_tokens"]
                if (not 200 <= response.status_code < 300 or type(n_in) is not int
                        or type(n_out) is not int or not 0 <= n_in <= token_ceiling
                        or not 0 <= n_out <= pending[1]):
                    raise ValueError
            except (ValueError, TypeError, KeyError):
                refuse(request, "CTBENCH_COST_USAGE_UNVERIFIED")
            spent += (n_in * input_rate + n_out * output_rate) / million
            audit(log, "settled", attempt=attempts, prompt_tokens=n_in,
                  completion_tokens=n_out, spent_uncached_usd=str(spent))
            pending = None

        def guarded_client(**kwargs):
            client = constructor(**kwargs)
            client._client.event_hooks["request"].append(before_send)
            client._client.event_hooks["response"].append(after_receive)
            return client

        with patch.object(openai, "AsyncOpenAI", guarded_client):
            yield
