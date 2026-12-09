"""Bounded local storage for verifier diagnostics and private Initial Scoping interaction facts."""

import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from math import isfinite
from pathlib import Path
from uuid import uuid4

from pydantic import JsonValue

from anthill.diagnosis.agents.validation import schema_vocabulary

MAX_RECORD_BYTES = 256 * 1024
MAX_RUN_BYTES = 2 * 1024 * 1024
_MAX_CANDIDATE_BYTES = 64 * 1024
_PAYLOAD_KEYS = {
    "goal", "allowed_addresses_refs", "allowed_operations", "observation_operations",
    "allow_decisive_claims", "exact_targets", "context", "progress", "remaining_case_resources",
    "verification_capabilities", "binding_discovery",
    "evidence_access_feedback", "evidence_working_set", "previously_delivered_windows",
}
_REDACTED = "<redacted>"


# CTBench's private HTTP archive shares these credential matchers. Unlike its
# redacted capture, an original interaction is either saved intact or omitted.
SECRET_KEY_FIELD = re.compile(
    r"^(?:(?:proxy-)?authorization|api[-_ ]?key|(?:access[-_ ]?)?token|"
    r"secret|password|passwd|cookie|set-cookie|client[-_ ]?secret|"
    r"private[-_ ]?key|community)$", re.I,
)
SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?:\b(?:password|passwd|cipher|secret|community|authentication-key|"
    r"api[-_ ]?key|access[-_ ]?token|authorization)\b\s*(?:[:=]\s*|\s+))[^\r\n]+"
)
SECRET_TOKEN = re.compile(r"(?i)\b(?:sk-[a-z0-9_-]{12,}|bearer\s+[a-z0-9._~-]{12,})")
PRIVATE_KEY_BLOCK = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.S)
_PRIVATE_VALUE = re.compile(
    r"(?i)-----BEGIN [^-]*PRIVATE KEY-----|://[^\s/:@]+:[^\s/@]+@|"
    r"\b(?:cookie|set-cookie|credential|passphrase|(?:refresh|id)[-_ ]token)\s*[:=]|"
    r"\b(?:AKIA[A-Z0-9]{16}|gh[pousr]_[a-zA-Z0-9]{20,}|eyJ[\w-]{12,}\.[\w-]+\.[\w-]+)\b"
)
_JSON_STRING = re.compile(r'(?P<value>"(?:[^"\\\x00-\x1f]|\\.)*")(?P<key>\s*:)?', re.S)
_PRIVATE_FIELDS = {
    "reasoning", "reasoningcontent", "reasoningdetails", "thinking", "chainofthought",
    "credential", "credentials", "passphrase", "refreshtoken", "idtoken", "authorization",
    "stdout", "stderr", "rawoutput", "rawoutputs", "rawtext", "rawbody",
    "windows", "evidenceworkingset", "snippet", "snippets", "rawcli", "rawstdout", "rawstderr",
}


def _private_text(value: str, api_key: str | None) -> bool:
    return bool(
        (api_key and api_key in value) or SECRET_ASSIGNMENT.search(value)
        or SECRET_TOKEN.search(value) or _PRIVATE_VALUE.search(value)
        or any(ord(ch) < 32 and ch not in "\n\r\t" for ch in value)
    )


def _private_field(key: str) -> bool:
    return bool(SECRET_KEY_FIELD.fullmatch(key) or re.sub(r"[^a-z0-9]", "", key.lower()) in _PRIVATE_FIELDS)


def _unsafe_argument_fragment(value: str, api_key: str | None) -> bool:
    """Check explicit clues even when a malformed object cannot be decoded."""
    if _private_text(value, api_key):
        return True
    for match in _JSON_STRING.finditer(value):
        try:
            token = json.loads(match.group("value"))
        except ValueError:
            continue
        if _private_text(token, api_key) or match.group("key") and _private_field(token):
            return True
    return False


def _finite_argument_number(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("Nonfinite JSON number")
    return number


def _unsafe_interaction_value(value: JsonValue, api_key: str | None, depth: int = 0) -> bool:
    if depth > 64:
        return True
    if isinstance(value, list):
        return any(_unsafe_interaction_value(row, api_key, depth + 1) for row in value)
    if isinstance(value, dict):
        if "text" in value and ({"stream", "slice_digest", "start_byte", "end_byte"} & value.keys()):
            return True
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", key.lower())
            if SECRET_KEY_FIELD.fullmatch(key) or _private_text(key, api_key):
                return True
            if normalized in _PRIVATE_FIELDS and item not in (None, "", [], {}):
                return True
            if _unsafe_interaction_value(item, api_key, depth + 1):
                return True
        return False
    if not isinstance(value, str):
        return False
    if _private_text(value, api_key):
        return True
    if value.lstrip().startswith(("{", "[")):
        # Tool content and native arguments are JSON encoded *strings*. Inspect
        # their decoded values (including Unicode escapes); never re-encode the
        # original argument string in the stored payload.
        try:
            nested = json.loads(value, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            return True
        return _unsafe_interaction_value(nested, api_key, depth + 1)
    return False


def _record_exceeds_limit(record: dict[str, JsonValue], limit: int) -> bool:
    size = 0
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    for chunk in encoder.iterencode(record):
        size += len(chunk.encode())
        if size > limit:
            return True
    return False


def scoping_assertion_private_bound(
    binding: dict[str, JsonValue], tool_call_id: str, count: int,
) -> int | None:
    """Worst-case private append bytes for this call; None means a record cannot fit.

    The envelope uses the actual Case binding and provider ID. The result is a
    JSON-encoded string in the aggregate record (up to twice its compact bytes),
    but a direct JSON object in each private item record. No space is allocated.
    """
    from anthill.contracts.topology_update import (
        MAX_STRUCTURAL_ASSERTIONS,
        MAX_STRUCTURAL_ITEM_OUTCOME_BYTES,
        MAX_STRUCTURAL_RESULT_BYTES,
    )

    if not 1 <= count <= MAX_STRUCTURAL_ASSERTIONS:
        return None

    def size(payload: dict[str, JsonValue]) -> int:
        return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())

    items = [
        size({
            "kind": "structure_item_outcome",
            "binding": {**binding, "tool_call_id": tool_call_id, "item_index": i},
            "payload": {"result": {}},
        }) - 2 + MAX_STRUCTURAL_ITEM_OUTCOME_BYTES
        for i in range(count)
    ]
    aggregate = size({
        "kind": "tool_outcome",
        "binding": binding,
        "payload": {"role": "tool", "tool_call_id": tool_call_id, "content": ""},
    }) + 2 * MAX_STRUCTURAL_RESULT_BYTES
    return None if max(aggregate, *items) > MAX_RECORD_BYTES else sum(items) + aggregate


def _digest(content: bytes) -> str:
    return sha256(content).hexdigest()


def _unique_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate keys")
    return values


def _invalid_constant(_: str) -> None:
    raise ValueError("Invalid JSON constant")


def _safe_structure(
    value: JsonValue, names: set[str], literals: set[str], key: str = "",
) -> JsonValue:
    if isinstance(value, dict):
        known = {
            name: _safe_structure(item, names, literals, name)
            for name, item in value.items() if name in names
        }
        if len(known) != len(value):
            known["<undeclared fields>"] = len(value) - len(known)
        return known
    if isinstance(value, list):
        return [_safe_structure(item, names, literals, key) for item in value[:32]]
    if value is None or isinstance(value, bool):
        return value
    if key in {"kind", "operation"} and isinstance(value, str) and value in literals:
        return value
    return _REDACTED


@contextmanager
def _private_directory(name: str | Path, parent: int | None = None) -> Iterator[int]:
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        metadata = os.fstat(descriptor)
        if stat.S_IMODE(metadata.st_mode) != 0o700 or metadata.st_uid != os.getuid():
            raise OSError("Unsafe model debug directory")
        yield descriptor
    finally:
        os.close(descriptor)


class LocalModelDebugArchive:
    """Private execution records, never Case evidence, delivery receipts or a resume log."""

    def __init__(
        self, root: Path, case_id: str, api_key: str | None, *, max_records: int = 32,
    ) -> None:
        if type(max_records) is not int or max_records < 1:
            raise ValueError("max_records must be a positive integer")
        self._root = root
        self._case = _digest(case_id.encode())
        self._run = uuid4().hex
        self._secret = api_key
        self._used = 0
        self._records = 0
        self._max_records = max_records

    def scoping_interaction_room(self) -> tuple[int, int]:
        """Return remaining record slots and compact private JSON bytes for this run."""
        return self._max_records - self._records, MAX_RUN_BYTES - self._used

    def write_call(
        self, binding: dict[str, JsonValue], system: str, payload: bytes,
        schema: str, raw: str | None, detail: tuple[dict[str, JsonValue], ...],
        proposal: dict[str, JsonValue] | None = None,
    ) -> dict[str, JsonValue]:
        try:
            if self._records >= self._max_records or self._used >= MAX_RUN_BYTES:
                return {"status": "RUN_LIMIT"}
            names, literals = schema_vocabulary(json.loads(schema))
            projected = _safe_structure(json.loads(payload), names | _PAYLOAD_KEYS, literals)
            output: dict[str, JsonValue] = {
                "sha256": _digest(raw.encode()) if raw is not None else None,
                "status": "UNSAFE_OR_UNPARSEABLE" if raw is not None else "NO_OUTPUT",
            }
            if raw is not None and len(raw.encode()) <= _MAX_CANDIDATE_BYTES:
                try:
                    parsed = json.loads(
                        raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant,
                    )
                except (ValueError, RecursionError):
                    pass
                else:
                    safe = _safe_structure(parsed, names, literals)
                    if safe == parsed and not (self._secret and self._secret in raw):
                        output.update(status="COMPLETE", content=raw)
                    else:
                        output.update(status="REDACTED", projection=safe)
            elif raw is not None:
                output["status"] = "OUTPUT_SIZE_LIMIT"
            record = {
                "binding": binding,
                "replayable": False,
                "system_status": "OMITTED", "system_sha256": _digest(system.encode()),
                "schema": schema, "schema_sha256": _digest(schema.encode()),
                "payload": {
                    "status": "REDACTED", "sha256": _digest(payload), "projection": projected,
                },
                "output": output, "detail": detail,
                "proposal": _safe_structure(proposal, names, literals)
                if proposal is not None else None,
            }
            return self._write_record(record)
        except Exception:
            # Diagnostic capture is optional and must never log exception contents.
            return {"status": "UNAVAILABLE"}

    def _write_record(self, record: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if self._records >= self._max_records or self._used >= MAX_RUN_BYTES:
            return {"status": "RUN_LIMIT"}
        data = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
        if self._secret and self._secret.encode() in data:
            return {"status": "SENSITIVE_CONTENT"}
        if len(data) > MAX_RECORD_BYTES:
            return {"status": "RECORD_LIMIT"}
        if self._used + len(data) > MAX_RUN_BYTES:
            return {"status": "RUN_LIMIT"}
        name = f"{self._records + 1:04d}.json"
        with (
            _private_directory(self._root) as root,
            _private_directory(self._case, root) as case,
            _private_directory(self._run, case) as run,
        ):
            descriptor = os.open(
                name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600, dir_fd=run,
            )
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
            except BaseException:
                os.unlink(name, dir_fd=run)
                raise
        self._records += 1
        self._used += len(data)
        return {
            "status": "SAVED", "ref": f"{self._case}/{self._run}/{name}",
            "record_sha256": _digest(data),
        }

    def write_scoping_interaction(
        self, kind: str, binding: dict[str, JsonValue], payload: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        """Keep safe public messages intact. Return only audit metadata on every path."""
        try:
            if self._records >= self._max_records or self._used >= MAX_RUN_BYTES:
                return {"status": "RUN_LIMIT"}
            # The caller supplies the provider's public application envelope,
            # not reasoning, a full request/Workbench or a receipt.
            if kind == "assistant_received":
                if not isinstance(payload, dict) or payload.get("role") != "assistant":
                    return {"status": "UNSAFE_ENVELOPE"}
                if any(k in payload for k in ("reasoning", "reasoning_content", "thinking")):
                    return {"status": "SENSITIVE_CONTENT"}
                if not set(payload) <= {"role", "content", "tool_calls", "refusal", "name"}:
                    return {"status": "UNSAFE_ENVELOPE"}
                if not all(payload.get(k) is None or isinstance(payload[k], str)
                           for k in ("content", "refusal", "name")):
                    return {"status": "UNSAFE_ENVELOPE"}
                for call in payload.get("tool_calls") or ():
                    if not isinstance(call, dict) or not set(call) <= {"id", "type", "function", "index"}:
                        return {"status": "UNSAFE_ENVELOPE"}
                    function = call.get("function")
                    if not isinstance(function, dict) or not set(function) <= {"name", "arguments"}:
                        return {"status": "UNSAFE_ENVELOPE"}
                    arguments = function.get("arguments")
                    if not isinstance(arguments, str):
                        return {"status": "UNSAFE_ENVELOPE"}
                    if len(arguments) > _MAX_CANDIDATE_BYTES or len(arguments.encode()) > _MAX_CANDIDATE_BYTES:
                        return {"status": "RECORD_LIMIT"}
                    if not arguments.lstrip().startswith("{"):
                        return {"status": "UNSAFE_ENVELOPE"}
            elif kind == "structure_item_outcome":
                from anthill.contracts.topology_update import (
                    MAX_STRUCTURAL_ITEM_OUTCOME_BYTES,
                    StructuralAssertionOutcome,
                )

                if (
                    not isinstance(payload, dict) or set(payload) != {"result"}
                    or not isinstance(result := payload["result"], dict)
                ):
                    return {"status": "UNSAFE_ENVELOPE"}
                outcome = StructuralAssertionOutcome.model_validate(result)
                if _record_exceeds_limit(result, MAX_STRUCTURAL_ITEM_OUTCOME_BYTES):
                    return {"status": "RECORD_LIMIT"}
                if (
                    type(binding.get("item_index")) is not int
                    or binding["item_index"] != outcome.index
                    or not isinstance(call_id := binding.get("tool_call_id"), str)
                    or not call_id.strip()
                    or not isinstance(invocation := binding.get("invocation"), str)
                    or not invocation.strip()
                ):
                    return {"status": "UNSAFE_ENVELOPE"}
            elif kind in {"tool_outcome", "tools_sent"}:
                if kind == "tools_sent" and (
                    set(payload) != {"messages"} or not isinstance(payload["messages"], list)
                ):
                    return {"status": "UNSAFE_ENVELOPE"}
                rows = [payload] if kind == "tool_outcome" else payload["messages"]
                for row in rows:
                    if (
                        not isinstance(row, dict) or row.get("role") != "tool"
                        or not isinstance(row.get("tool_call_id"), str)
                        or not isinstance(row.get("content"), str)
                        or not row["content"].lstrip().startswith("{")
                        or not set(row) <= {"role", "tool_call_id", "content", "detached_feedback", "name"}
                    ):
                        return {"status": "UNSAFE_ENVELOPE"}
            else:
                return {"status": "UNSAFE_KIND"}
            record = {"kind": kind, "binding": binding, "payload": payload}
            # Only this optional public field may be omitted while preserving
            # the provider's original core proposals. An omitted field is not
            # presented as an absent field in the original provider response.
            omitted = False
            if kind == "assistant_received" and "content" in payload:
                try:
                    omitted = (
                        _record_exceeds_limit(record, min(MAX_RECORD_BYTES, MAX_RUN_BYTES - self._used))
                        or _unsafe_interaction_value(payload["content"], self._secret)
                    )
                except UnicodeError:
                    omitted = True
            if omitted:
                payload = {key: value for key, value in payload.items() if key != "content"}
                record.update(payload=payload, omitted_fields=["content"])
            if _record_exceeds_limit(record, MAX_RECORD_BYTES):
                return {"status": "RECORD_LIMIT"}
            candidate = record
            if kind == "assistant_received":
                argument_blocked = False
                inspect = []
                for call in payload.get("tool_calls") or ():
                    function = call["function"]
                    arguments = function["arguments"]
                    try:
                        json.loads(arguments, object_pairs_hook=_unique_object,
                                   parse_constant=_invalid_constant, parse_float=_finite_argument_number)
                    except (ValueError, RecursionError):
                        if _unsafe_argument_fragment(arguments, self._secret):
                            return {"status": "SENSITIVE_CONTENT"}
                        argument_blocked = True
                        # This copy is only for scanning the other fields. We
                        # do not write a rewritten proposal to the archive.
                        inspect.append({**call, "function": {**function, "arguments": "{}"}})
                    else:
                        inspect.append(call)
                if argument_blocked:
                    candidate = {**record, "payload": {**payload, "tool_calls": inspect}}
            if _unsafe_interaction_value(candidate, self._secret):
                return {"status": "SENSITIVE_CONTENT"}
            if candidate is not record:
                return {"status": "UNSAFE_ARGUMENT_ENCODING"}
            saved = self._write_record(record)
            if omitted and saved["status"] == "SAVED":
                return {**saved, "status": "SAVED_WITH_OMISSION", "omitted_fields": ["content"]}
            return saved
        except (RecursionError, UnicodeError, ValueError, TypeError):
            return {"status": "UNSAFE_ENVELOPE"}
        except Exception:
            return {"status": "UNAVAILABLE"}
