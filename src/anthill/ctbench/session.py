"""Adapt CTBench Q1 static HTTP captures to the Case read gateway."""
import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import JsonValue

from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import PermissionDenied
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.contracts.observations import ArchiveStatus, ObservationRecord, RawOutputRef
from anthill.ctbench.client import CTBenchClient
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.cli_policy import CliAdmissionDecision, CommandSafetyPolicy
from anthill.network.containerlab import LabSnapshot
from anthill.network.output_session import OutputSession
from anthill.network.raw_outputs import RawOutputError, RawOutputStore

PLATFORM = "huawei-vrp-ctbench"
CONFIG_CAPTURE = "display current-configuration"
SCOPED_INTERFACE = "Vlanif120"
SCOPED_CONFIG = f"{CONFIG_CAPTURE} interface {SCOPED_INTERFACE}"
Q1_DEVICES = frozenset({"CORE_SW_01", "CORE_SW_02"})
Q1_COMMANDS = (
    "display vrrp verbose", "display ip interface brief", "display interface brief",
    "display vlan", "display ospf peer", "display ospf lsdb", SCOPED_CONFIG,
)


class CTBenchReadPolicy(CommandSafetyPolicy):
    """Allow only reviewed Q1 replay commands through the case's CLI gate."""

    def admit(self, *, platform: str | None, command: str) -> CliAdmissionDecision:
        normalized = next(
            (item for item in Q1_COMMANDS if command.casefold() == item.casefold()), None,
        )
        if platform != PLATFORM or normalized is None:
            return CliAdmissionDecision(
                False, platform, "ctbench-q1-v1", command,
                reason_code="COMMAND_FAMILY_DENIED",
                reason="Choose a command from the CTBench Q1 replay command list.",
            )
        return CliAdmissionDecision(
            True, platform, "ctbench-q1-v1", command, normalized_command=normalized,
            output_format="text", command_family="ctbench_static_replay",
        )


def _interface_capture(text: str) -> tuple[str, int, int] | None:
    """Select one original interface block from the trusted full HTTP capture."""
    lines = text.splitlines(keepends=True)
    starts = [
        i for i, line in enumerate(lines)
        if line.rstrip().casefold() == f"interface {SCOPED_INTERFACE}".casefold()
    ]
    if len(starts) != 1:
        return None
    [start] = starts
    end = start + 1
    while end < len(lines) and lines[end].startswith((" ", "\t")):
        end += 1
    if end == start + 1:
        return None
    return "".join(lines[start:end]), start + 1, end


@dataclass(frozen=True, slots=True)
class CTBenchTopology:
    lab_name: str
    devices: frozenset[str]
    device_capabilities: dict[str, dict[str, str]]


@dataclass(frozen=True, slots=True)
class CTBenchSession:
    client: CTBenchClient
    topology: CTBenchTopology
    api_devices: dict[str, str]
    snapshot: LabSnapshot
    raw_outputs: RawOutputStore | None = None
    capability_probe_issues: dict[str, str] = field(default_factory=dict)

    @property
    def identity(self) -> str:
        return "ctbench-static-replay:q1"

    @property
    def inventory_source_ref(self) -> str:
        return "inventory:" + self.snapshot.config_epoch

    @property
    def device_platforms(self) -> dict[str, str]:
        return {key: PLATFORM for key in Q1_DEVICES & self.topology.devices}

    def with_raw_outputs(self, raw_outputs: RawOutputStore) -> "CTBenchSession":
        return replace(self, raw_outputs=raw_outputs)

    def adapter(self) -> "CTBenchSession":
        return self

    def gateway(
        self, *, case: CaseRecord, capabilities: CapabilityRegistry,
        observations: InMemoryObservationStore, permissions: ReadPermissionPolicy,
        initiator: str | None = "host",
    ) -> OutputSession:
        return OutputSession(
            self, case=case, capabilities=capabilities, observations=observations,
            permissions=permissions, initiator=initiator, cli_policy=CTBenchReadPolicy(),
            raw_outputs=self.raw_outputs,
        )

    async def read(self, request: ReadRequest) -> ObservationRecord:
        command = request.args.get("command")
        if request.operation != READ_CLI or request.device not in self.device_platforms or (
            not isinstance(command, str) or command not in Q1_COMMANDS
        ):
            raise PermissionDenied("CTBENCH_REPLAY_NOT_ALLOWED")
        api_device = self.api_devices[request.device]
        source_command = CONFIG_CAPTURE if command == SCOPED_CONFIG else command
        reply = await self.client.request("/ip/api/agent/execute", {
            "question_number": 1, "device_name": api_device, "command": source_command,
        })
        payload: dict[str, JsonValue] = {
            **self.snapshot.stamp(), "source": "CTBENCH_STATIC_REPLAY",
            "platform": PLATFORM, "executed_command": command,
            "http_status": reply.status,
        }
        if command == SCOPED_CONFIG:
            payload["source_command"] = source_command
        error = reply.error or ("OUTPUT_TRUNCATED" if reply.truncated else None)
        text: str | None = None
        if error is None:
            try:
                body = json.loads(reply.body)
            except (ValueError, RecursionError):
                body = None
            if isinstance(body, dict) and body.get("device_name") == api_device and (
                body.get("command_executed") == source_command
            ) and isinstance(body.get("result"), str):
                if reply.status == 200 and body.get("status") == "success":
                    text = body["result"]
                elif reply.status == 422:
                    error = (
                        "CTBENCH_CAPTURE_MISSING" if body.get("reason") else "CTBENCH_CLI_ERROR"
                    )
            if text is None and error is None:
                error = "PERMISSION_DENIED" if reply.status == 403 else "CTBENCH_INVALID_RESPONSE"

        if text is not None and command == SCOPED_CONFIG:
            projection = _interface_capture(text)
            if projection is None:
                text = None
                error = "CTBENCH_INTERFACE_CAPTURE_MISSING"
            else:
                text, start_line, end_line = projection
                payload["capture_projection"] = {
                    "interface": SCOPED_INTERFACE, "start_line": start_line, "end_line": end_line,
                }

        archive_status: ArchiveStatus = "UNAVAILABLE"
        archive_error = None
        refs = ()
        http_digest = None
        if self.raw_outputs is not None:
            try:
                if reply.body:
                    http_digest = self.raw_outputs.put(reply.body)
                    payload["http_body_sha256"] = http_digest
                    payload["http_body_bytes"] = len(reply.body)
                    # This audit reference is deliberately not a model-readable
                    # stream: scoped responses may contain the full configuration.
                    payload["http_body_capture"] = {
                        "digest": http_digest,
                        "captured_bytes": len(reply.body),
                        "capture_complete": not reply.truncated and reply.error is None,
                        "truncated": reply.truncated,
                        "access": "RESTRICTED_AUDIT",
                    }
                if text is not None:
                    data = text.encode()
                    refs = (RawOutputRef(
                        stream="stdout", digest=self.raw_outputs.put(data),
                        captured_bytes=len(data), capture_complete=True,
                    ),)
                    archive_status = "AVAILABLE" if self.raw_outputs.persistent else "EPHEMERAL"
                elif (
                    http_digest is not None and command != SCOPED_CONFIG
                    and error != "CTBENCH_INVALID_RESPONSE"
                ):
                    refs = (RawOutputRef(
                        stream="stderr", digest=http_digest,
                        captured_bytes=len(reply.body),
                        capture_complete=not reply.truncated and reply.error is None,
                        truncated=reply.truncated,
                    ),)
                    archive_status = "AVAILABLE" if self.raw_outputs.persistent else "EPHEMERAL"
            except RawOutputError as exc:
                archive_status, archive_error = "FAILED", str(exc)
        status = {
            None: ObservationStatus.SUCCEEDED,
            "TIMEOUT": ObservationStatus.TIMED_OUT,
            "PERMISSION_DENIED": ObservationStatus.PERMISSION_DENIED,
        }.get(error, ObservationStatus.FAILED)
        return ObservationRecord(
            observation_id=f"obs:{uuid4()}", request_id=request.request_id, case_id=request.case_id,
            device=request.device, operation=request.operation, status=status, request=request,
            payload=payload, error_code=error, collected_at=datetime.now(UTC),
            truncated=reply.truncated, query_dispatched=True, raw_output_refs=refs,
            raw_archive_status=archive_status, raw_archive_error=archive_error,
            normalization_status="UNSUPPORTED", normalization_error="RAW_CLI_UNPARSED",
        )


@dataclass(frozen=True, slots=True)
class CTBenchEnvironment:
    client: CTBenchClient

    async def connect(self) -> CTBenchSession:
        health = await self.client.request("/ip/health")
        listing = await self.client.request("/ip/api/agent/get_devices_list", {"question_id": 1})
        if any(
            reply.status != 200 or reply.truncated or reply.error for reply in (health, listing)
        ):
            raise ValueError("CTBench Q1 replay endpoint is unavailable")
        inventory = json.loads(listing.body)
        devices = inventory.get("devices")
        if (
            json.loads(health.body) != {"status": "ok"}
            or inventory.get("status") != "success" or str(inventory.get("question_id")) != "1"
            or not isinstance(devices, list) or inventory.get("device_count") != len(devices)
            or not all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_-]+", name)
                       for name in devices)
        ):
            raise ValueError("Invalid CTBench Q1 inventory")
        names = {name.upper(): name for name in devices}
        if len(names) != len(devices) or not Q1_DEVICES <= names.keys():
            raise ValueError("CTBench Q1 inventory has missing or ambiguous devices")
        source = f"ctbench-static:q1:{uuid4()}"
        return CTBenchSession(
            self.client, CTBenchTopology(
                "ctbench-q1", frozenset(names),
                {name: {READ_CLI: "SUPPORTED"} for name in Q1_DEVICES},
            ), names, LabSnapshot(source, source),
        )
