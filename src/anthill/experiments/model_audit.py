"""Opt-in private HTTP audit for model experiments."""

import json
import os
import re
import stat
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from anthill.contracts.base import strict_json

SECRET_KEY_FIELD = re.compile(
    r"^(?:(?:proxy-)?authorization|api[-_ ]?key|(?:access[-_ ]?)?token|"
    r"secret|password|passwd|cookie|set-cookie|client[-_ ]?secret|"
    r"private[-_ ]?key|(?:snmp[-_ ]?)?community)$", re.I,
)
SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?:\b(?:password|passwd|cipher|secret|community|authentication-key|"
    r"api[-_ ]?key|(?:access[-_ ]?)?token|authorization)\b\s*(?:[:=]\s*|\s+))[^\r\n]+"
)
SECRET_TOKEN = re.compile(r"(?i)\b(?:sk-[a-z0-9_-]{12,}|bearer\s+[a-z0-9._~-]{12,})")
PRIVATE_KEY_BLOCK = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.S)


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _request_sizes(payload: dict) -> dict:
    """Measure the actual request without assuming an Agent context schema."""
    messages = payload.get("messages", [])
    sizes = {}
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if role not in ("system", "developer", "user", "assistant", "tool", "function"):
                role = "other"
            sizes[role] = sizes.get(role, 0) + len(_json_bytes(message))
    return {
        "message_count": len(messages) if isinstance(messages, list) else 0,
        "messages_bytes_by_role": sizes,
        "tools_bytes": len(_json_bytes(payload["tools"])) if "tools" in payload else 0,
    }


class ModelSDKArchive:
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
                nested = strict_json(value)
            except ValueError:
                return "<redacted>"
            else:
                return _json_bytes(self._redact(nested)).decode()
        if self.secret:
            value = value.replace(self.secret, "<redacted>")
        value = PRIVATE_KEY_BLOCK.sub("<redacted>", value)
        return SECRET_TOKEN.sub("<redacted>", SECRET_ASSIGNMENT.sub("<redacted>", value))

    def _save(self, number: int, stage: str, raw: bytes, **extra) -> None:
        record = {"body_bytes": len(raw), "body_sha256": sha256(raw).hexdigest(), **extra}
        try:
            parsed = strict_json(raw)
            if stage == "request":
                record["components"] = _request_sizes(parsed)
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

    def _open_private(self, path, flags):
        directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            metadata = os.fstat(directory)
            if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
                raise OSError("Unsafe SDK audit directory")
            return os.open(Path(path).name, flags | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        finally:
            os.close(directory)

    async def on_request(self, request) -> None:
        self.count += 1
        request.extensions["model_sdk_audit_sequence"] = self.count
        try:
            self._save(self.count, "request", request.content)
        except (OSError, ValueError, TypeError):
            return

    async def on_response(self, response) -> None:
        number = response.request.extensions.get("model_sdk_audit_sequence")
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

    archive = ModelSDKArchive(directory, api_key)
    constructor = openai.AsyncOpenAI

    def audited_client(**kwargs):
        client = constructor(**kwargs)
        client._client.event_hooks["request"].append(archive.on_request)
        client._client.event_hooks["response"].append(archive.on_response)
        return client

    with patch.object(openai, "AsyncOpenAI", audited_client):
        yield
