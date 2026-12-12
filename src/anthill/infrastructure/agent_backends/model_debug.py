"""Bounded, protected local diagnostics and durable public interaction facts."""

import json
import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from hashlib import sha256
from math import isfinite
from pathlib import Path
from uuid import uuid4

from pydantic import JsonValue

from anthill.diagnosis.agents.validation import schema_vocabulary

MAX_RECORD_BYTES = 256 * 1024
MAX_RUN_BYTES = 2 * 1024 * 1024
_MAX_INTERACTION_GROUPS = 32
_MAX_CANDIDATE_BYTES = 64 * 1024
_PAYLOAD_KEYS = {
    "goal", "allowed_addresses_refs", "allowed_operations", "observation_operations",
    "allow_decisive_claims", "exact_targets", "context", "progress", "remaining_case_resources",
    "verification_capabilities", "binding_discovery",
    "evidence_access_feedback", "materials", "previously_delivered_windows",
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
    "windows", "materials", "snippet", "snippets", "rawcli", "rawstdout", "rawstderr",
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
def _private_directory(
    name: str | Path, parent: int | None = None, *, create: bool = True
) -> Iterator[int]:
    if create:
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
        self, root: Path, case_id: str, api_key: str | None, *, max_records: int | None = 32,
    ) -> None:
        if max_records is not None and (type(max_records) is not int or max_records < 1):
            raise ValueError("max_records must be a positive integer")
        self._root = root
        self._case = _digest(case_id.encode())
        self._run = uuid4().hex
        self._secret = api_key
        self._used = 0
        self._records = 0
        self._max_records = max_records

    def scoping_interaction_room(self) -> tuple[int | None, int]:
        """Return remaining record slots and compact private JSON bytes for this run."""
        return (None if self._max_records is None else self._max_records - self._records,
                MAX_RUN_BYTES - self._used)

    def write_call(
        self, binding: dict[str, JsonValue], system: str, payload: bytes,
        schema: str, raw: str | None, detail: tuple[dict[str, JsonValue], ...],
        proposal: dict[str, JsonValue] | None = None,
    ) -> dict[str, JsonValue]:
        try:
            if (self._max_records is not None and self._records >= self._max_records) or self._used >= MAX_RUN_BYTES:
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
        if (self._max_records is not None and self._records >= self._max_records) or self._used >= MAX_RUN_BYTES:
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
        self,
        kind: str,
        binding: dict[str, JsonValue],
        payload: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        """Keep safe public messages intact. Return only audit metadata on every path."""
        if (self._max_records is not None and self._records >= self._max_records) or self._used >= MAX_RUN_BYTES:
            return {"status": "RUN_LIMIT"}
        return _write_public_interaction(
            kind,
            binding,
            payload,
            secret=self._secret,
            available_bytes=MAX_RUN_BYTES - self._used,
            save=self._write_record,
        )


def _grouped_argument_inspection(raw: str, secret: str | None) -> str | None:
    """Inspect every value of a recoverable lexical object without repairing the fact."""
    from anthill.diagnosis.agents.native_tools import _remove_json_trailing_commas

    sensitive = False

    def inspect_pairs(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
        nonlocal sensitive
        for key, value in pairs:
            # Inspect each pair before duplicates could hide an earlier value.
            item = {key: value}
            json.dumps(item, ensure_ascii=False, allow_nan=False).encode()
            sensitive |= _unsafe_interaction_value(item, secret)
        return dict(pairs)

    try:
        inspected = json.loads(
            _remove_json_trailing_commas(raw),
            object_pairs_hook=inspect_pairs,
            parse_constant=_invalid_constant,
            parse_float=_finite_argument_number,
        )
    except (ValueError, UnicodeError, RecursionError):
        return "SENSITIVE_CONTENT" if sensitive else "UNSAFE_ARGUMENT_ENCODING"
    if sensitive:
        return "SENSITIVE_CONTENT"
    return None if isinstance(inspected, dict) else "UNSAFE_ARGUMENT_ENCODING"


def _write_public_interaction(
    kind: str,
    binding: dict[str, JsonValue],
    payload: dict[str, JsonValue],
    *,
    secret: str | None,
    available_bytes: int,
    save: Callable[[dict[str, JsonValue]], dict[str, JsonValue]],
    grouped: bool = False,
) -> dict[str, JsonValue]:
    try:
        # The caller supplies the provider's public application envelope,
        # not reasoning, a full request/Workbench or a receipt.
        if kind == "assistant_received":
            if not isinstance(payload, dict) or payload.get("role") != "assistant":
                return {"status": "UNSAFE_ENVELOPE"}
            if any(k in payload for k in ("reasoning", "reasoning_content", "thinking")):
                return {"status": "SENSITIVE_CONTENT"}
            if not set(payload) <= {"role", "content", "tool_calls", "refusal", "name"}:
                return {"status": "UNSAFE_ENVELOPE"}
            if not all(
                payload.get(k) is None or isinstance(payload[k], str)
                for k in ("content", "refusal", "name")
            ):
                return {"status": "UNSAFE_ENVELOPE"}
            for call in payload.get("tool_calls") or ():
                if not isinstance(call, dict) or not set(call) <= {
                    "id",
                    "type",
                    "function",
                    "index",
                }:
                    return {"status": "UNSAFE_ENVELOPE"}
                function = call.get("function")
                if not isinstance(function, dict) or not set(function) <= {"name", "arguments"}:
                    return {"status": "UNSAFE_ENVELOPE"}
                arguments = function.get("arguments")
                if not isinstance(arguments, str):
                    return {"status": "UNSAFE_ENVELOPE"}
                if (
                    len(arguments) > _MAX_CANDIDATE_BYTES
                    or len(arguments.encode()) > _MAX_CANDIDATE_BYTES
                ):
                    return {"status": "RECORD_LIMIT"}
                if not grouped and not arguments.lstrip().startswith("{"):
                    return {"status": "UNSAFE_ENVELOPE"}
        elif kind == "structure_item_outcome":
            from anthill.contracts.topology_update import (
                MAX_STRUCTURAL_ITEM_OUTCOME_BYTES,
                StructuralAssertionOutcome,
            )

            if (
                not isinstance(payload, dict)
                or set(payload) != {"result"}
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
                    not isinstance(row, dict)
                    or row.get("role") != "tool"
                    or not isinstance(row.get("tool_call_id"), str)
                    or not isinstance(row.get("content"), str)
                    or not row["content"].lstrip().startswith("{")
                    or not set(row)
                    <= {"role", "tool_call_id", "content", "detached_feedback", "name"}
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
                # Unlike the legacy Initial contract, grouped History must
                # stop when safe public content will not fit the hard limit.
                omitted = (
                    not grouped
                    and _record_exceeds_limit(record, min(MAX_RECORD_BYTES, available_bytes))
                ) or _unsafe_interaction_value(payload["content"], secret)
            except UnicodeError:
                omitted = True
        if omitted:
            payload = {key: value for key, value in payload.items() if key != "content"}
            record.update(payload=payload, omitted_fields=["content"])
        if _record_exceeds_limit(record, MAX_RECORD_BYTES):
            return {"status": "RECORD_LIMIT"}
        candidate = record
        argument_blocked = False
        if kind == "assistant_received":
            inspect = []
            for call in payload.get("tool_calls") or ():
                function = call["function"]
                arguments = function["arguments"]
                try:
                    inspected = json.loads(
                        arguments,
                        object_pairs_hook=_unique_object,
                        parse_constant=_invalid_constant,
                        parse_float=_finite_argument_number,
                    )
                except (ValueError, RecursionError):
                    if _unsafe_argument_fragment(arguments, secret):
                        return {"status": "SENSITIVE_CONTENT"}
                    issue = (
                        _grouped_argument_inspection(arguments, secret)
                        if grouped
                        else ("UNSAFE_ARGUMENT_ENCODING")
                    )
                    if issue == "SENSITIVE_CONTENT":
                        return {"status": issue}
                    argument_blocked |= issue is not None
                    # The original (unrepaired) bytes remain in record. The scratch
                    # candidate prevents the generic scanner's JSON parse from
                    # confusing lexical errors with credential findings.
                    inspect.append({**call, "function": {**function, "arguments": "{}"}})
                else:
                    if (
                        grouped
                        and not isinstance(inspected, (dict, list))
                        and (_unsafe_interaction_value(inspected, secret))
                    ):
                        return {"status": "SENSITIVE_CONTENT"}
                    inspect.append(call)
            candidate = {**record, "payload": {**payload, "tool_calls": inspect}}
        if _unsafe_interaction_value(candidate, secret):
            return {"status": "SENSITIVE_CONTENT"}
        if argument_blocked:
            return {"status": "UNSAFE_ARGUMENT_ENCODING"}
        saved = save(record)
        if omitted and saved["status"] == "SAVED":
            return {**saved, "status": "SAVED_WITH_OMISSION", "omitted_fields": ["content"]}
        return saved
    except (RecursionError, UnicodeError, ValueError, TypeError):
        return {"status": "UNSAFE_ENVELOPE"}
    except Exception:
        return {"status": "UNAVAILABLE"}


class LocalGroupedInteractionArchive:
    """One bounded private append stream per actor, without changing legacy JSON records.

    Only the current producing invocation accepts frames. A frame's returned
    offset, size and digest attest just that immutable byte range, not the
    mutable length of the invocation file or any network/evidence authority.
    """

    def __init__(
        self,
        root: Path,
        case_id: str,
        actor: str,
        api_key: str | None,
        *,
        role: str,
    ) -> None:
        if not all(isinstance(value, str) and value.strip() for value in (case_id, actor, role)):
            raise ValueError("grouped interaction archive requires Case, actor and role")
        self._root = root
        self._case = _digest(case_id.encode())
        self._run = uuid4().hex
        self._secret = api_key
        self._binding = {"case_id": case_id, "actor": actor, "role": role}
        self._groups: set[str] = set()
        self._active: tuple[str, str] | None = None
        self._identity: tuple[int, int] | None = None
        self._size = 0
        self._prefix_sha256 = _digest(b"")
        self._arrival = 0
        self._submission: dict[str, int] = {}
        self._proposal_well_bound = False
        self._outcomes: set[str] = set()
        self._sent_attempts: set[str] = set()
        self._used = 0
        self._failed = False

    def room(self) -> tuple[int, int]:
        """Remaining unopened group slots and raw encoded bytes for this actor run."""
        if self._failed:
            return 0, 0
        return _MAX_INTERACTION_GROUPS - len(self._groups), MAX_RUN_BYTES - self._used

    def can_record_discovery(self, binding: dict[str, JsonValue], call_id: str, count: int) -> bool:
        if (self._failed or self._binding["role"] != "diagnosis.scoping" or not self._active
                or self._active[0] != binding["invocation"] or call_id not in self._submission):
            return False
        bound = scoping_assertion_private_bound({**binding, **self._binding}, call_id, count)
        # Each frame includes its predecessor digest, arrival index and LF.
        # The aggregate additionally binds the provider ID and submission position.
        if bound is None:
            return False
        framing = len(json.dumps({"arrival_index": self._arrival + count, "prefix_sha256": _digest(b"")}))
        aggregate = len(json.dumps({"tool_call_id": call_id, "submission_index": self._submission[call_id]}))
        return bound + (count + 1) * framing + aggregate <= min(MAX_RECORD_BYTES - self._size,
                                                               MAX_RUN_BYTES - self._used)

    def append(
        self,
        kind: str,
        binding: dict[str, JsonValue],
        payload: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        if self._failed:
            return {"status": "UNAVAILABLE"}
        if kind not in {"assistant_received", "tool_outcome", "tools_sent", "structure_item_outcome"}:
            return {"status": "UNSAFE_KIND"}
        if (
            not isinstance(binding, dict)
            or not isinstance(invocation := binding.get("invocation"), str)
            or (
                not invocation.strip()
                or any(binding.get(key, value) != value for key, value in self._binding.items())
            )
        ):
            return {"status": "UNSAFE_BINDING"}
        new = kind == "assistant_received"
        slots, room = self.room()
        if new:
            if invocation in self._groups:
                return {"status": "UNSAFE_BINDING"}
            if not slots:
                return {"status": "RUN_LIMIT"}
        elif self._active is None or invocation != self._active[0]:
            return {"status": "UNSAFE_BINDING"}
        if not room:
            return {"status": "RUN_LIMIT"}
        framing_bytes = len(
            json.dumps(
                {"arrival_index": 0, "prefix_sha256": _digest(b"")},
                separators=(",", ":"),
            ).encode()
        )
        # Existing payload validation may omit optional public content to fit.
        # Its preflight must include the added frame keys and the trailing LF.
        return _write_public_interaction(
            kind,
            {**binding, **self._binding},
            payload,
            secret=self._secret,
            available_bytes=min(room, MAX_RECORD_BYTES) - framing_bytes if new else room,
            save=lambda record: self._append_frame(invocation, record, new=new),
            grouped=True,
        )

    def _append_frame(
        self, invocation: str, record: dict[str, JsonValue], *, new: bool
    ) -> dict[str, JsonValue]:
        kind = record["kind"]
        payload, binding = record["payload"], record["binding"]
        outcome_id = sent_attempt = None
        if kind == "structure_item_outcome":
            if self._binding["role"] != "diagnosis.scoping":
                return {"status": "UNSAFE_BINDING"}
            call_id = binding["tool_call_id"]
            if call_id not in self._submission or call_id in self._outcomes or self._sent_attempts:
                return {"status": "UNSAFE_BINDING"}
        if kind == "tool_outcome":
            outcome_id = payload["tool_call_id"]
            index = self._submission.get(outcome_id)
            if (
                index is None
                or outcome_id in self._outcomes
                or self._sent_attempts
                or binding.get("tool_call_id", outcome_id) != outcome_id
                or (
                    "submission_index" in binding
                    and (
                        type(binding["submission_index"]) is not int
                        or binding["submission_index"] != index
                    )
                )
            ):
                return {"status": "UNSAFE_BINDING"}
            binding = {**binding, "submission_index": index, "tool_call_id": outcome_id}
        elif kind == "tools_sent":
            sent_attempt = binding.get("sent_invocation")
            ids = [row["tool_call_id"] for row in payload["messages"]]
            if (
                not isinstance(sent_attempt, str)
                or not sent_attempt.strip()
                or sent_attempt == invocation
                or sent_attempt in self._sent_attempts
                or not ids
                or not self._proposal_well_bound
                or ids != list(self._submission)
                or set(ids) != self._outcomes
            ):
                return {"status": "UNSAFE_BINDING"}
        arrival = 0 if new else self._arrival
        prefix_digest = _digest(b"") if new else self._prefix_sha256
        record = {
            **record,
            "binding": binding,
            "arrival_index": arrival,
            "prefix_sha256": prefix_digest,
        }
        frame = (
            json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
            + b"\n"
        )
        if self._secret and self._secret.encode() in frame:
            return {"status": "SENSITIVE_CONTENT"}
        offset = 0 if new else self._size
        if offset + len(frame) > MAX_RECORD_BYTES:
            return {"status": "RECORD_LIMIT"}
        if self._used + len(frame) > MAX_RUN_BYTES:
            return {"status": "RUN_LIMIT"}
        if new:
            name = f"{len(self._groups) + 1:04d}.jsonl"
        else:
            assert self._active is not None
            _, name = self._active
        try:
            with (
                _private_directory(self._root) as root,
                _private_directory(self._case, root) as case,
                _private_directory(self._run, case) as run,
            ):
                flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
                if new:
                    flags |= os.O_CREAT | os.O_EXCL
                fd = os.open(name, flags, 0o600, dir_fd=run)
                try:
                    before = _private_group_stat(fd)
                    identity = (before.st_dev, before.st_ino)
                    if before.st_size != offset or (not new and self._identity != identity):
                        raise OSError("Unsafe grouped archive file")
                    prefix = os.pread(fd, offset, 0) if offset else b""
                    if (
                        len(prefix) != offset
                        or _digest(prefix) != prefix_digest
                        or prefix.count(b"\n") != arrival
                    ):
                        raise OSError("Grouped archive prefix differs")
                    if os.write(fd, frame) != len(frame):
                        raise OSError("Grouped archive short append")
                    os.fsync(fd)
                    if new:
                        os.fsync(run)
                    if (
                        os.fstat(fd).st_size != offset + len(frame)
                        or os.pread(fd, offset + len(frame), 0) != prefix + frame
                    ):
                        raise OSError("Grouped archive append verification failed")
                finally:
                    os.close(fd)
        except OSError:
            # Never announce an offset for an unverified suffix. Do not
            # overwrite/truncate any already acknowledged prefix on failure.
            self._failed = True
            return {"status": "UNAVAILABLE"}
        if new:
            self._groups.add(invocation)
            self._active = (invocation, name)
            self._identity = identity
            calls = [row.get("id") for row in payload.get("tool_calls") or ()]
            positions = {}
            duplicates = set()
            for index, call_id in enumerate(calls):
                if isinstance(call_id, str) and call_id.strip():
                    if call_id in positions:
                        duplicates.add(call_id)
                    positions[call_id] = index
            self._submission = {
                key: index for key, index in positions.items() if key not in duplicates
            }
            self._proposal_well_bound = len(calls) == len(self._submission)
            self._outcomes.clear()
            self._sent_attempts.clear()
        if outcome_id is not None:
            self._outcomes.add(outcome_id)
        if sent_attempt is not None:
            self._sent_attempts.add(sent_attempt)
        self._size = offset + len(frame)
        self._arrival = arrival + 1
        self._prefix_sha256 = _digest(prefix + frame)
        self._used += len(frame)
        return {
            "status": "SAVED",
            "ref": f"{self._case}/{self._run}/{name}",
            "record_sha256": _digest(frame),
            "record_offset": offset,
            "record_bytes": len(frame),
        }


def _private_group_stat(fd: int) -> os.stat_result:
    row = os.fstat(fd)
    if (
        not stat.S_ISREG(row.st_mode)
        or stat.S_IMODE(row.st_mode) != 0o600
        or row.st_uid != os.getuid()
        or row.st_nlink != 1
    ):
        raise OSError("Unsafe grouped archive file")
    return row


def read_grouped_interaction_frame(
    root: Path,
    case_id: str,
    actor: str,
    *,
    role: str,
    record_ref: Mapping[str, JsonValue],
) -> dict[str, JsonValue]:
    """Read a safe-indexed private frame, not a current evidence or replay grant.

    This audit read never creates files and does not rely on a live writer or
    scan other groups. The trusted Trace pointer must be supplied by the caller.
    An incomplete or unindexed trailing suffix cannot invalidate a prior frame.
    """
    ref, offset, size, digest = (
        record_ref.get(key) for key in ("ref", "record_offset", "record_bytes", "record_sha256")
    )
    match = (
        re.fullmatch(r"([a-f0-9]{64})/([a-f0-9]{32})/([0-9]{4})\.jsonl", ref)
        if isinstance(ref, str)
        else None
    )
    if (
        match is None
        or match[1] != _digest(case_id.encode())
        or not 1 <= int(match[3]) <= _MAX_INTERACTION_GROUPS
        or type(offset) is not int
        or type(size) is not int
        or not 0 <= offset < offset + size <= MAX_RECORD_BYTES
        or not isinstance(digest, str)
        or re.fullmatch(r"[a-f0-9]{64}", digest) is None
    ):
        raise ValueError("Invalid grouped interaction index")
    try:
        with (
            _private_directory(root, create=False) as root_fd,
            _private_directory(match[1], root_fd, create=False) as case_fd,
            _private_directory(match[2], case_fd, create=False) as run_fd,
        ):
            fd = os.open(
                f"{match[3]}.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=run_fd
            )
            try:
                _private_group_stat(fd)
                prefix_and_frame = os.pread(fd, offset + size, 0)
            finally:
                os.close(fd)
    except OSError:
        raise OSError("Grouped interaction archive unavailable") from None
    prefix, exact = prefix_and_frame[:offset], prefix_and_frame[offset:]
    if (
        len(exact) != size
        or not exact.endswith(b"\n")
        or exact.count(b"\n") != 1
        or _digest(exact) != digest
        or prefix
        and not prefix.endswith(b"\n")
    ):
        raise ValueError("Grouped interaction frame does not match index")
    try:
        decoded = json.loads(
            exact, object_pairs_hook=_unique_object, parse_constant=_invalid_constant
        )
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("Invalid grouped interaction frame") from None
    if (
        not isinstance(decoded, dict)
        or not isinstance(binding := decoded.get("binding"), dict)
        or binding.get("actor") != actor
        or binding.get("role") != role
        or binding.get("case_id") != case_id
        or type(decoded.get("arrival_index")) is not int
        or decoded["arrival_index"] != prefix.count(b"\n")
        or decoded.get("prefix_sha256") != _digest(prefix)
    ):
        raise ValueError("Grouped interaction frame identity or prefix differs")
    return decoded
