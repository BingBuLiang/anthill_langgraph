"""Validate outgoing Chat Completions traffic before the SDK transports any bytes."""

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

MODEL = "deepseek-flash"
PROVIDER = "api.deepseek.com"
REQUEST_LIMIT = 40
BODY_LIMIT = 1024**2
MAX_TOKENS = 6000
_TOP = {"model", "messages", "max_tokens", "temperature", "thinking"}
_OPTIONS = {"tools", "tool_choice", "parallel_tool_calls", "response_format"}
_MESSAGE = {
    "system": {"role", "content"},
    "user": {"role", "content"},
    "assistant": {"role", "content", "tool_calls"},
    "tool": {"role", "content", "tool_call_id"},
}
_BLOCKED = {
    "standardanswer",
    "goldensolutionpath",
    "validationfacts",
    "faultpropagationchain",
    "datalabels",
    "experttrajectory",
    "commandpolicy",
    "evidenceobservability",
    "holdout",
    "protocolcomplexity",
    "networkheterogeneity",
    "rawpdf",
    "relativepdf",
    "excerpt",
    "privatekey",
    "apikey",
    "password",
    "passphrase",
    "passwd",
    "authorization",
    "credential",
}
_RAW_KEYS = {
    "stdout",
    "stderr",
    "rawconfig",
    "rawoutputtext",
    "rawclitext",
    "rawstdout",
    "rawstderr",
    "pdftext",
    "papertext",
    "rawpaper",
    "rawparagraph",
    "rawlog",
    "rawtext",
}
_GUIDANCE = {"papermethodguidance", "researchnotes", "paperretrievalguidance"}
_RISK = re.compile(
    r"(?im)^\s*(?:<[^>\n]+>display current-configuration|current configuration\s*:|"
    r"interface \S+\s*\r?\n\s+(?:ip address|vrrp |shutdown)|#\s*\r?\n\s*sysname\s+)"
    r"|-----BEGIN [^-]*PRIVATE KEY-----|%PDF-"
    r"|(?:password|passwd|cipher|secret|community|authentication-key|"
    r"api[-_ ]?key|access[-_ ]?token|authorization)\s*[:=]\s*\S+"
    r"|\b(?:standard[_-]answer|golden[_-]solution[_-]path|validation[_-]facts|"
    r"fault[_-]propagation[_-]chain|data[_-]labels|expert[_-]trajectory|command[_-]policy|"
    r"evidence[_-]observability|protocol[_-]complexity|network[_-]heterogeneity|"
    r"relative[_-]pdf)\b"
)


class Rejected(RuntimeError):
    """Reason codes deliberately exclude any value taken from the request."""


def _pairs(items: list[tuple]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise Rejected("DUPLICATE_JSON_KEY")
    return result


def _constant(_: str) -> None:
    raise Rejected("NONFINITE_JSON")


def _deserialize(value: str | bytes):
    return json.loads(value, object_pairs_hook=_pairs, parse_constant=_constant)


def _scan(value, secret: str, allow_guidance: bool, depth: int = 0) -> None:
    """Reject unlike a sanitizer: nothing is silently changed or widened."""
    if depth > 48:
        raise Rejected("NESTING_LIMIT")
    if isinstance(value, list):
        for item in value:
            _scan(item, secret, allow_guidance, depth + 1)
    elif isinstance(value, dict):
        keys = {}
        for key, child in value.items():
            normalized = re.sub("[^a-z0-9]", "", key.casefold())
            if normalized in keys:
                raise Rejected("AMBIGUOUS_FIELD")
            keys[normalized] = child
        if (
            keys.keys() & _BLOCKED
            or (not allow_guidance and any(keys.get(k) for k in _GUIDANCE))
            or any(keys.get(k) for k in _RAW_KEYS)
            or (
                keys.get("text")
                and ("slicedigest" in keys or {"stream", "startbyte", "endbyte"} <= keys.keys())
            )
        ):
            raise Rejected("DATA_BOUNDARY")
        for key, child in value.items():
            _scan(key, secret, allow_guidance, depth + 1)
            _scan(child, secret, allow_guidance, depth + 1)
    elif isinstance(value, str):
        if (secret and secret in value) or _RISK.search(value):
            raise Rejected("DATA_BOUNDARY")
        if value.lstrip().startswith(("{", "[", '"')):
            try:
                nested = _deserialize(value)
            except json.JSONDecodeError:
                return
            _scan(nested, secret, allow_guidance, depth + 1)


def validate_packet(
    method: str,
    url: str,
    raw: bytes,
    *,
    secret: str = "",
    allow_guidance: bool = False,
) -> dict:
    endpoint = urlsplit(url)
    if (
        method != "POST"
        or endpoint.scheme != "https"
        or endpoint.hostname != PROVIDER
        or endpoint.port not in (None, 443)
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.query
        or endpoint.fragment
        or endpoint.path not in {"/chat/completions", "/v1/chat/completions"}
    ):
        raise Rejected("ENDPOINT")
    if not raw or len(raw) > BODY_LIMIT:
        raise Rejected("BYTES")
    try:
        body = _deserialize(raw)
    except (UnicodeError, ValueError) as exc:
        raise Rejected("MALFORMED_BODY") from exc
    if not isinstance(body, dict) or not _TOP <= body.keys() <= _TOP | _OPTIONS:
        raise Rejected("ENVELOPE")
    if (
        body["model"] != MODEL
        or body["thinking"] != {"type": "disabled"}
        or type(body["temperature"]) not in (int, float)
        or body["temperature"] != 0
        or type(body["max_tokens"]) is not int
        or body["max_tokens"] != MAX_TOKENS
    ):
        raise Rejected("MODEL_SETTINGS")
    if not isinstance(body["messages"], list) or not body["messages"]:
        raise Rejected("MESSAGES")
    for msg in body["messages"]:
        if not isinstance(msg, dict):
            raise Rejected("MESSAGE_SHAPE")
        role = msg.get("role")
        if (
            not isinstance(role, str)
            or role not in _MESSAGE
            or not {"role", "content"} <= msg.keys() <= _MESSAGE[role]
            or (msg["content"] is None and role != "assistant")
            or (msg["content"] is not None and not isinstance(msg["content"], str))
            or (role == "tool" and not isinstance(msg.get("tool_call_id"), str))
        ):
            raise Rejected("MESSAGE_SHAPE")
    _scan(body, secret, allow_guidance)
    return body


@dataclass
class SendGate:
    """One flow's state. Never resend a duplicate, redirect, or failed request."""

    log: Callable[[dict], None]
    secret: str = field(repr=False)
    guidance_check: Callable[[dict], list[str]] | None = None
    used: int = 0
    halted: bool = False
    seen: set[str] = field(default_factory=set)

    def check(self, method: str, url: str, raw: bytes) -> int:
        try:
            if self.halted:
                raise Rejected("STOPPED_TRANSPORT")
            if self.used >= REQUEST_LIMIT:
                raise Rejected("REQUEST_LIMIT")
            body = validate_packet(
                method,
                url,
                raw,
                secret=self.secret,
                allow_guidance=self.guidance_check is not None,
            )
            digest = hashlib.sha256(raw).hexdigest()
            if digest in self.seen:
                raise Rejected("DUPLICATE_BODY")
            guidance = self.guidance_check(body) if self.guidance_check else []
            if len(guidance) > 2 or not all(re.fullmatch("[a-f0-9]{64}", h) for h in guidance):
                raise Rejected("GUIDANCE")
            self.used += 1
            self.seen.add(digest)
            self.log(dict(dispatch=self.used, sha256=digest, bytes=len(raw), guidance=guidance))
            return self.used
        except Rejected as exc:
            self.halted = True
            self.log({"blocked": str(exc)})
            raise

    def outcome(self, number: int, *, status: int | None, failure: str | None = None) -> None:
        self.halted |= status != 200
        row = dict(dispatch=number, http=status)
        if failure is not None:
            row["failure"] = failure
        self.log(row)
