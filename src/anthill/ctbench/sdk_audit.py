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
    recent = user.pop("recent_interactions", [])
    static = {key: user.pop(key) for key in _STATIC_USER_KEYS if key in user}
    static.update({key: workbench.pop(key) for key in _STATIC_WORKBENCH_KEYS if key in workbench})
    task_bytes = 0
    native = {}
    if role == "scoping" and len(users) == 2:
        task = json.loads(users[0])
        task_bytes = len(users[0].encode())
        history = [row for row in messages if row["role"] in {"assistant", "tool"}]
        tool_results = [json.loads(row["content"]) for row in history if row["role"] == "tool"]
        history_raw_bytes = _raw_bytes(tool_results)
        native = {
            "task_bytes": task_bytes,
            "native_history_bytes": len(_json_bytes(history)) if history else 0,
            "native_tool_results": len(tool_results),
            "tool_result_raw_window_bytes": history_raw_bytes,
            "wire_raw_window_bytes": _raw_bytes(task) + raw_bytes + history_raw_bytes,
        }
    return {
        "role": role,
        "system_bytes": len(system.encode()),
        "tool_bytes": len(_json_bytes(payload.get("tools", []))) if "tools" in payload else 0,
        "static_bytes": task_bytes + (len(_json_bytes(static)) if static else 0),
        "recent_bytes": len(_json_bytes(recent)) if recent else 0,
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
