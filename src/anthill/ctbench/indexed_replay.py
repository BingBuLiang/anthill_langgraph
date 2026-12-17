"""Bind a public task and its static files without a second, independently configured server."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
import json
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from .case import CTBenchCase
from .client import HTTPReply
from .session import CTBenchEnvironment, capture_commands
from .platform_attestation import bind_public_platforms

MAX_CAPTURE = 16 * 1024 * 1024
_CHECKED_TRANSPORT = ContextVar("indexed_replay_checked_transport", default=False)


@contextmanager
def checked_transport():
    """Declare locally that the caller installed the controlled evaluation transport."""
    token = _CHECKED_TRANSPORT.set(True)
    try:
        yield
    finally:
        _CHECKED_TRANSPORT.reset(token)


def require_checked_transport() -> None:
    if not _CHECKED_TRANSPORT.get():
        raise PermissionError("launch this replay through the guarded evaluation entry point")


def digest(data):
    return sha256(data).hexdigest()


def inside(root, value, kind):
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        raise ValueError("bad public index path")
    target = (root / value).resolve()
    if not target.is_relative_to(root) or not getattr(target, kind)():
        raise ValueError("public index path is outside the pack or unavailable")
    return target


class IndexedCaptureClient:
    """Read only an exact, admitted record from the selected public capture tree."""

    def __init__(self, number, root):
        self.number = number
        self.catalog = admitted = capture_commands(root)
        self.devices = {}
        self.files = {}
        for device in sorted(root.iterdir()):
            if device.name.upper() not in admitted or not device.is_dir():
                continue
            if device.is_symlink() or device.resolve().parent != root:
                raise ValueError("unexpected linked device directory")
            self.devices[device.name] = True
            for file in sorted(device.glob("*.txt")):
                command = file.stem.replace("___", " | ").replace("_", " ")
                if command not in admitted[device.name.upper()]:
                    continue
                key = (device.name, command)
                if file.is_symlink() or file.is_junction() or key in self.files:
                    raise ValueError("ambiguous or linked replay record")
                self.files[key] = file

    @staticmethod
    def reply(status, content):
        return HTTPReply(status, json.dumps(content, ensure_ascii=False).encode("utf-8"))

    async def request(self, route, parameters=None):
        args = parameters or {}
        if route == "/ip/health":
            return self.reply(200, {"status": "ok"})
        if route == "/ip/api/agent/get_devices_list" and args.get("question_id") == self.number:
            return self.reply(200, {"status": "success", "question_id": self.number,
                                    "devices": list(self.devices), "device_count": len(self.devices)})
        if route != "/ip/api/agent/execute" or args.get("question_number") != self.number:
            return self.reply(403, {"status": "permission_denied"})
        device, command = args.get("device_name"), args.get("command")
        capture = self.files.get((device, command))
        if capture is None:
            return self.reply(403, {"status": "permission_denied"})
        if capture.is_symlink() or capture.resolve().parent != capture.parent:
            return self.reply(403, {"status": "permission_denied"})
        try:
            with capture.open("rb") as file:
                raw = file.read(MAX_CAPTURE + 1)
            if len(raw) > MAX_CAPTURE:
                return HTTPReply(422, b"", truncated=True)
            text = raw.decode("utf-8-sig", errors="strict")
        except (OSError, UnicodeError):
            return self.reply(422, {"status": "capture_unavailable", "device_name": device,
                                    "command_executed": command, "result": "", "reason": "unavailable"})
        return self.reply(200, {"status": "success", "device_name": device,
                                "command_executed": command, "result": text})


def load_indexed_case(index_path, task_type, number):
    if task_type != "RCA" or type(number) is not int or number < 1:
        raise ValueError("this entry point requires an explicit supported public RCA case")
    index_path = Path(index_path).resolve()
    root = index_path.parent
    wire = index_path.read_bytes()
    index = json.loads(wire)
    rows = [row for row in index["questions"]
            if row.get("task_type") == task_type and row.get("question_number") == number]
    if len(rows) != 1:
        raise ValueError("public case is missing or ambiguous")
    row = rows[0]
    question = inside(root, row["question_json"], "is_file")
    captures = inside(root, row["echo_directory"], "is_dir")
    question_bytes = question.read_bytes()
    if digest(question_bytes) != row["question_sha256"].lower():
        raise ValueError("public question digest mismatch")
    case = CTBenchCase.from_public_fields(json.loads(question_bytes))
    original = row.get("original_question_number", number)
    if (type(original) is not int or original < 1 or case.question_number not in (number, original)
            or case.scenario_id != str(UUID(row["scenario_id"]))):
        raise ValueError("public case does not match the indexed identity")
    # Released packs may retain the original number inside their renamed public JSON.
    case = replace(case, question_number=number)
    client = IndexedCaptureClient(number, captures)
    index_digest = digest(wire)
    platform_binding = bind_public_platforms(index_path, client.catalog, index_digest=index_digest)
    # Per-case unverified manifests cannot assign a parser or enlarge the catalog.
    environment = CTBenchEnvironment(client, number, client.catalog, legacy_q1_fixture=False,
                                     observed_platforms=platform_binding.per_device)
    indexed_capture_count = row.get("echo_file_count")
    if type(indexed_capture_count) is int and len(client.files) > indexed_capture_count:
        raise ValueError("catalog exceeds public inventory")
    provenance = {"index_sha256": index_digest, "question_sha256": digest(question_bytes),
                  "declared_echo_tree_sha256": row["echo_tree_sha256"], "task_type": task_type,
                  "question_number": number, "original_question_number": original,
                  "parser_metadata": platform_binding.provenance(), "devices": len(client.devices),
                  "device_command_pairs": len(client.files)}
    return case, environment, provenance
