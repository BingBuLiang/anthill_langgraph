"""Read-only provenance for the Q1 cognitive collaboration experiments."""

import json
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from sqlite3 import Row, connect
from types import SimpleNamespace

from ctbench_p1 import HISTORICAL_RUN, frozen_observations

from anthill.infrastructure.storage.sqlite_schema import SCHEMA_VERSION
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CONFIG_CAPTURE, SCOPED_CONFIG
from anthill.network.raw_outputs import RawOutputStore

ROOT = Path(__file__).resolve().parents[1]
QUESTION = ROOT / "CTBench_question/q1_full_question_information.json"
ARCHIVE = ROOT / ".anthill/ctbench/20261208-p2-hva-report-4096/live-1"
SOURCE_REPORT = "REPORT:101b1071be6e89a3b56788c7"
DEVICES = {"CORE_SW_01": "Core_SW_01", "CORE_SW_02": "Core_SW_02"}
HANDOFF = {
    "summary": "Archived reads cover local redundancy state, interface configuration and VLAN "
               "membership on the two scoped devices.",
    "unresolved": ["Which observed conditions explain the reported symptoms remains open."],
    "limitations": ["These are static captures of local state and configuration."],
    "sufficiency": "PARTIAL",
}


def sdk_record(directory: Path, number: int, direction: str) -> dict:
    return json.loads((directory / "sdk" / f"{number:04d}-{direction}.json").read_bytes())


def user_payload(wire: dict) -> dict:
    return json.loads(wire["messages"][-1]["content"])


def tool_calls(wire: dict) -> list[tuple[str, dict]]:
    message = wire.get("choices", [{}])[0].get("message", {})
    return [(call["function"]["name"], json.loads(call["function"]["arguments"]))
            for call in message.get("tool_calls", ())]


@contextmanager
def recorded_fixture_db(path: Path):
    """Open checkpointed, immutable input rows for an offline recording test."""
    path = path.resolve()
    wal = path.with_name(f"{path.name}-wal")
    if not path.is_file() or (wal.exists() and wal.stat().st_size):
        raise ValueError("Offline replay needs a closed, checkpointed historical database")
    with closing(connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only = ON")
        db.row_factory = Row
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in {13, 14, 16, 17, 18, 19, SCHEMA_VERSION}:
            raise ValueError(f"Unsupported offline fixture schema: {version}")
        yield db, version


class RecordedMaterialFixture:
    """Narrow view of frozen fixture material, never a writable or historical graph store."""

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()

    def raw_outputs(self, case_id: str) -> RawOutputStore:
        return RawOutputStore(self.path.with_name(f"{self.path.name}.raw_outputs"), case_id)

    @contextmanager
    def transaction(self, *, write: bool = True):
        if write:
            raise ValueError("Offline replay cannot update original recorded inputs")
        with recorded_fixture_db(self.path) as (db, _):
            tx = DomainTransaction(db, raw_for=self.raw_outputs)
            yield SimpleNamespace(**{name: getattr(tx, name) for name in (
                "get", "scope", "observation", "observations", "evidence", "invalidations",
                "span", "diagnosis_events", "budget",
            )})

    # Use the exact existing permission and byte-verification checks. Neither
    # method needs topology rows, writable state, or any v13 serialization into v14.
    authorized_raw_ref = SQLiteDomainStore.authorized_raw_ref
    read_raw_output = SQLiteDomainStore.read_raw_output


def load_material() -> tuple[tuple[dict, ...], dict, dict]:
    actions = frozen_observations(ROOT / HISTORICAL_RUN)
    source = RecordedMaterialFixture(ROOT / HISTORICAL_RUN.parent / "state.sqlite3")
    case = json.loads((ROOT / HISTORICAL_RUN.parent / "run-03.json").read_bytes())["case_id"]
    with source.transaction(write=False) as tx:
        observations = {(row.device, row.request.args.get("command")): row
                        for row in tx.observations(case)
                        if row.request and row.initiator == "diagnosis.scoping"}
    archive = source.raw_outputs(case)
    stdout, replies = {}, {}
    for action in actions:
        device, command = action["device"].upper(), action["command"]
        row = observations[device, command]
        raw = next(ref for ref in row.raw_output_refs if ref.stream == "stdout")
        if not raw.capture_complete or raw.truncated or row.status.value != "SUCCEEDED":
            raise ValueError("Run03 Scoping material is incomplete")
        stdout[device, command] = archive.read_capture(
            raw.digest, raw.captured_bytes, account=lambda _: None,
        )
        body = row.payload["http_body_capture"]
        replies[DEVICES[device], CONFIG_CAPTURE if command == SCOPED_CONFIG else command] = (
            archive.read_capture(body["digest"], body["captured_bytes"], account=lambda _: None)
        )
    if len(stdout) != 8 or sum(map(len, stdout.values())) != 16102:
        raise ValueError("Run03 Scoping material differs from the frozen prefix")
    return actions, stdout, replies


class StaticReplay:
    """Return the archived HTTP envelopes to the ordinary CTBench read gateway."""

    def __init__(
        self, replies: dict, *, devices: tuple[str, ...] = tuple(DEVICES.values()),
        question_number: int = 1, unavailable_missing: bool = False,
    ) -> None:
        self.replies = replies
        self.devices = devices
        self.question_number = question_number
        self.unavailable_missing = unavailable_missing
        self.reads = []

    async def request(self, path, payload=None):
        if path == "/ip/health":
            return HTTPReply(200, b'{"status":"ok"}')
        if path == "/ip/api/agent/get_devices_list":
            return HTTPReply(200, json.dumps({
                "status": "success", "devices": list(self.devices),
                "question_id": self.question_number, "device_count": len(self.devices),
            }).encode())
        if path != "/ip/api/agent/execute" or not payload or payload["question_number"] != self.question_number:
            raise ValueError("Unexpected replay request")
        key = payload["device_name"], payload["command"]
        if self.unavailable_missing and key not in self.replies:
            return HTTPReply(422, b"", error="CTBENCH_CAPTURE_MISSING")
        reply = self.replies[key]
        self.reads.append(key)
        return HTTPReply(200, reply)


def window_key(row: dict) -> tuple:
    fields = ("device", "command", "start_byte", "end_byte")
    return (*[row[key] for key in fields], sha256(row["text"].encode()).hexdigest())


@dataclass(frozen=True)
class ArchivedFeedback:
    prefix: tuple[tuple[str, dict], ...]
    report: dict
    spans: dict
    assignment: dict
    source: dict

    def goal_arguments(self, payload: dict) -> dict:
        pack = payload["context_pack"]
        [h] = pack["epistemic_state"]["hypotheses"]
        return {
            **self.prefix[1][1],
            "target_hypotheses": [h["version_ref"]],
            "reference_cues": [row["ref"] for row in pack["materials"]
                               if row.get("captured_bytes")],
        }

    def report_arguments(self, windows: list[dict]) -> dict:
        current = {window_key(row): row["evidence_ref"] for row in windows}
        refs = {ref: current[key] for ref, key in self.spans.items()}
        rationale = self.report["rationale"]
        for old, current_ref in refs.items():
            # The recorded model abbreviated eight span identifiers in prose.
            rationale = rationale.replace(old[:13] + "…", current_ref)
        return {**self.report, "rationale": rationale,
                "basis_refs": [refs[ref] for ref in self.report["basis_refs"]]}


def load_archived_feedback(stdout: dict) -> ArchivedFeedback:
    case = json.loads((ARCHIVE / "result.json").read_bytes())["case_id"]
    store = RecordedMaterialFixture(ARCHIVE / "state.sqlite3")
    with store.transaction(write=False) as tx:
        trace = tx.diagnosis_events(case)
    [saved] = [e["payload"] for e in trace if e["kind"] == "verification_report"]
    [assignment] = [e["payload"] for e in trace if e["kind"] == "verification_assignment"]
    [delivery] = [e["payload"] for e in trace if e["kind"] == "verification_report_delivered"]
    [hypothesize] = tool_calls(sdk_record(ARCHIVE, 4, "response")["body"])
    [verify] = tool_calls(sdk_record(ARCHIVE, 5, "response")["body"])
    [(name, report)] = tool_calls(sdk_record(ARCHIVE, 11, "response")["body"])
    wire = user_payload(sdk_record(ARCHIVE, 12, "request")["body"])["feedback"]
    windows = user_payload(sdk_record(ARCHIVE, 6, "request")["body"])["evidence_working_set"]
    spans = {row["evidence_ref"]: window_key(row) for row in windows}
    goal = assignment["goal"]
    if not (
        (hypothesize[0], verify[0], name) == ("hypothesize", "verify", "report")
        and saved["agent_reported"]
        and saved["report_ref"] == delivery["report_ref"] == SOURCE_REPORT
        and saved["assignment_ref"] == assignment["assignment_ref"] == delivery["assignment_ref"]
        and saved["goal_id"] == goal["goal_id"] == delivery["goal_id"]
        and saved["coverage"] == goal["verification_scope"] == "PREMISE_ONLY"
        and saved["execution_outcome"] == "COMPLETED"
        and saved["conclusion"] == report["status"] == "PROVISIONAL"
        and saved["rationale"] == report["rationale"]
        and saved["unresolved_conditions"] == report["unresolved"]
        and saved["basis_refs"] == report["basis_refs"]
        and spans.keys() == set(report["basis_refs"])
        and verify[1]["question"] == goal["question"]
        and verify[1]["rationale"] == goal["expected_decision_impact"]
        and all(wire[key] == value for key, value in delivery.items() if key != "invocation")
        and len(spans) == len(stdout)
        and all(start == 0 and end == len(stdout[device, command])
                and digest == sha256(stdout[device, command]).hexdigest()
                for device, command, start, end, digest in spans.values())
    ):
        raise ValueError("Original REPORT, SDK exchange, Assignment or Run03 material disagree")
    [binding] = goal["target_bindings"]
    [candidate] = hypothesize[1]["hypotheses"]
    if not (binding["hypothesis"]["version"] == binding["mechanism_version"] == 1
            and candidate["mechanism"] == binding["mechanism"]
            and candidate["fault_targets"] == binding["fault_targets"]
            and verify[1]["target_hypotheses"] == [binding["hypothesis"]["ref"] + "@1"]):
        raise ValueError("Original REPORT Goal is not bound to the recorded candidate")
    return ArchivedFeedback((hypothesize, verify), report, spans, assignment, {
        "case_id": case, "report_ref": SOURCE_REPORT,
        "report_request_wire_sha256": sdk_record(ARCHIVE, 11, "request")["body_sha256"],
        "report_response_wire_sha256": sdk_record(ARCHIVE, 11, "response")["body_sha256"],
        "gda_delivery_wire_sha256": sdk_record(ARCHIVE, 12, "request")["body_sha256"],
        "delivery": delivery,
    })


def input_manifest(actions, stdout, replies, feedback) -> dict:
    """Hash the actual reassembled inputs without copying private evidence."""
    return {
        "question_sha256": sha256(QUESTION.read_bytes()).hexdigest(),
        "observations": [
            {"device": device, "command": command, "bytes": len(data),
             "stdout_sha256": sha256(data).hexdigest()}
            for (device, command), data in sorted(stdout.items())
        ],
        "http_bodies": [{"device": device, "selector": command, "sha256": sha256(data).hexdigest()}
                        for (device, command), data in sorted(replies.items())],
        "scoping_actions": actions,
        "handoff": HANDOFF,
        "recorded_report": {key: value for key, value in feedback.source.items()
                            if key.endswith("sha256")},
        "hypothesis_sha256": sha256(json.dumps(feedback.prefix[0]).encode()).hexdigest(),
        "verify_sha256": sha256(json.dumps(feedback.prefix[1]).encode()).hexdigest(),
    }
