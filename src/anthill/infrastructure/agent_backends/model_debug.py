"""Bounded, redacted local diagnostics. Not an execution or evidence authority."""

import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from pydantic import JsonValue

from anthill.host.validation import schema_vocabulary

MAX_RECORD_BYTES = 256 * 1024
MAX_RUN_BYTES = 2 * 1024 * 1024
_MAX_CANDIDATE_BYTES = 64 * 1024
_PAYLOAD_KEYS = {"capability", "events", "projection", "material_refs", "sequence", "references"}
_REDACTED = "<redacted>"

# The optional CTBench SDK audit also shares these redaction patterns.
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
