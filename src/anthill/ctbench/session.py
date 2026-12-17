"""Adapt CTBench static HTTP captures to the Case read gateway."""
import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import JsonValue

from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import PermissionDenied
from anthill.contracts.network import READ_CLI, STATIC_REPLAY_CONFIGURATION, ReadRequest
from anthill.contracts.observations import ArchiveStatus, ObservationRecord, RawOutputRef
from anthill.ctbench.client import CTBenchClient
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.cli_policy import CliAdmissionDecision, CommandSafetyPolicy
from anthill.network.containerlab import LabSnapshot
from anthill.network.output_session import OutputSession
from anthill.network.raw_outputs import RawOutputError, RawOutputStore
from anthill.network.vrp_topology import (
    FACT as VRP_TOPOLOGY_FACT,
)
from anthill.network.vrp_topology import (
    PLATFORM,
    parse_vrp_topology,
    vrp_replay_projection,
)

CONFIG_CAPTURE = "display current-configuration"
SCOPED_INTERFACE = "Vlanif120"
SCOPED_CONFIG = f"{CONFIG_CAPTURE} interface {SCOPED_INTERFACE}"
Q1_DEVICES = frozenset({"CORE_SW_01", "CORE_SW_02"})
Q1_COMMANDS = (
    "display vrrp verbose", "display ip interface brief", "display interface brief",
    "display vlan", "display ospf peer", "display ospf lsdb", SCOPED_CONFIG,
)
LINUX_READS = ("ip addr", "ip route", "ip neigh show dev eth0")


def capture_commands(directory: Path) -> dict[str, tuple[str, ...]]:
    """Build a read-only command catalog from capture names, without reading their contents."""
    catalog = {}
    for device in directory.iterdir():
        if not device.is_dir() or not re.fullmatch(r"[A-Za-z0-9_-]+", device.name):
            continue
        commands = []
        for capture in sorted(device.glob("*.txt")):
            command = capture.stem.replace("___", " | ").replace("_", " ")
            if command in LINUX_READS or re.fullmatch(
                r"(?:display|show)(?: [a-zA-Z0-9-]+)+(?: \| include(?: [a-zA-Z0-9-]+)+)?",
                command,
            ):
                commands.append(command)
        if commands:
            key = device.name.upper()
            if key in catalog:
                raise ValueError(f"Ambiguous CTBench capture device: {device.name}")
            catalog[key] = tuple(commands)
    if not catalog:
        raise ValueError(f"No read-only CTBench captures found: {directory}")
    return catalog


def _command_examples(catalog: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    return tuple(sorted({command for commands in catalog.values() for command in commands}))


class CTBenchReadPolicy(CommandSafetyPolicy):
    """Allow only cataloged replay commands through the Case CLI gate."""

    def __init__(self, command_catalog: dict[str, tuple[str, ...]], question_number: int) -> None:
        self.command_catalog = command_catalog
        self.commands = _command_examples(command_catalog)
        self.policy_version = f"ctbench-q{question_number}-v1"

    def admit(
        self, *, platform: str | None, command: str, device: str | None = None,
    ) -> CliAdmissionDecision:
        normalized = next(
            (item for item in self.commands_for(device) if command.casefold() == item.casefold()), None,
        )
        if normalized is None or (
            platform != PLATFORM and platform != f"ctbench-{normalized.split()[0]}"
        ):
            allowed_commands = self.commands_for(device)
            return CliAdmissionDecision(
                False, platform, self.policy_version, command,
                reason_code="COMMAND_FAMILY_DENIED",
                reason=(
                    "Choose an exact command from the CTBench replay list for "
                    f"{device or 'this device'}: {list(allowed_commands)!r}"
                ),
            )
        return CliAdmissionDecision(
            True, platform, self.policy_version, command, normalized_command=normalized,
            output_format="text", command_family="ctbench_static_replay",
        )

    def commands_for(self, device: str | None) -> tuple[str, ...]:
        return self.command_catalog.get((device or "").upper(), ())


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
    question_number: int
    command_catalog: dict[str, tuple[str, ...]]
    raw_outputs: RawOutputStore | None = None
    replay_platforms: dict[str, str] = field(default_factory=dict)
    legacy_q1_fixture: bool = True
    # Observation OS attestation is deliberately separate from command authorization.
    observed_platforms: dict[str, str] = field(default_factory=dict)

    @property
    def supported_operations(self) -> frozenset[str]:
        return frozenset({READ_CLI})

    @property
    def identity(self) -> str:
        return f"ctbench-static-replay:q{self.question_number}"

    @property
    def inventory_source_ref(self) -> str:
        return "inventory:" + self.snapshot.config_epoch

    @property
    def device_platforms(self) -> dict[str, str]:
        return {
            device: self.replay_platforms.get(
                device, PLATFORM if self.legacy_q1_fixture else f"ctbench-{commands[0].split()[0]}",
            )
            for device, commands in self.command_catalog.items()
        }

    def replay_projection(self, device: str, command: str) -> str:
        """Preview only parser support for an attested device's existing catalog entry."""
        if command not in self.command_catalog.get(device, ()):
            raise ValueError("preview requested for a command outside the replay catalog")
        return vrp_replay_projection(self.observed_platforms.get(device), command)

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
            permissions=permissions, initiator=initiator,
            cli_policy=CTBenchReadPolicy(self.command_catalog, self.question_number),
            raw_outputs=self.raw_outputs,
        )

    async def read(self, request: ReadRequest) -> ObservationRecord:
        command = request.args.get("command")
        if request.operation != READ_CLI or (
            not isinstance(command, str)
            or command not in self.command_catalog.get(request.device, ())
        ):
            raise PermissionDenied("CTBENCH_REPLAY_NOT_ALLOWED")
        api_device = self.api_devices[request.device]
        legacy_projection = self.legacy_q1_fixture and command == SCOPED_CONFIG
        source_command = CONFIG_CAPTURE if legacy_projection else command
        reply = await self.client.request("/ip/api/agent/execute", {
            "question_number": self.question_number, "device_name": api_device,
            "command": source_command,
        })
        payload: dict[str, JsonValue] = {
            **self.snapshot.stamp(), "source": "CTBENCH_STATIC_REPLAY",
            "platform": self.observed_platforms.get(request.device, self.device_platforms[request.device]),
            "executed_command": command,
            "http_status": reply.status,
        }
        if legacy_projection:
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

        if text is not None and legacy_projection:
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
                    http_digest is not None and not legacy_projection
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
        if status is ObservationStatus.SUCCEEDED and command in {
            CONFIG_CAPTURE, SCOPED_CONFIG, "show running-config",
        }:
            payload["command_family"] = STATIC_REPLAY_CONFIGURATION
        if (
            status is ObservationStatus.SUCCEEDED and archive_status == "AVAILABLE"
            and text is not None and payload["platform"] == PLATFORM
        ):
            if facts := parse_vrp_topology(request.device, command, data):
                payload[VRP_TOPOLOGY_FACT] = [fact.model_dump(mode="json") for fact in facts]
        return ObservationRecord(
            observation_id=f"obs:{uuid4()}", request_id=request.request_id, case_id=request.case_id,
            device=request.device, operation=request.operation, status=status, request=request,
            payload=payload, error_code=error, collected_at=datetime.now(UTC),
            truncated=reply.truncated, query_dispatched=True, raw_output_refs=refs,
            raw_archive_status=archive_status, raw_archive_error=archive_error,
            normalization_status="READY" if VRP_TOPOLOGY_FACT in payload else "UNSUPPORTED",
            normalization_error=None if VRP_TOPOLOGY_FACT in payload else "RAW_CLI_UNPARSED",
        )


@dataclass(frozen=True, slots=True)
class CTBenchEnvironment:
    client: CTBenchClient
    question_number: int = 1
    command_catalog: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: dict.fromkeys(Q1_DEVICES, Q1_COMMANDS),
    )
    replay_platforms: dict[str, str] = field(default_factory=dict)
    legacy_q1_fixture: bool = True
    # Observation OS attestation is deliberately separate from command authorization.
    observed_platforms: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_captures(
        cls, client: CTBenchClient, number: int, directory: Path,
        *, catalog: dict[str, tuple[str, ...]] | None = None,
    ) -> "CTBenchEnvironment":
        catalog = capture_commands(directory) if catalog is None else catalog
        manifest = directory / "platforms.json"
        platforms = json.loads(manifest.read_bytes()) if manifest.is_file() else {}
        if not isinstance(platforms, dict) or any(
            device not in catalog or platform != PLATFORM for device, platform in platforms.items()
        ):
            raise ValueError(f"Invalid platform metadata in {manifest}")
        return cls(client, number, catalog, replay_platforms=platforms, legacy_q1_fixture=False)

    @property
    def command_examples(self) -> tuple[str, ...]:
        return _command_examples(self.command_catalog)

    async def connect(self) -> CTBenchSession:
        health = await self.client.request("/ip/health")
        number = self.question_number
        listing = await self.client.request(
            "/ip/api/agent/get_devices_list", {"question_id": number},
        )
        if any(
            reply.status != 200 or reply.truncated or reply.error for reply in (health, listing)
        ):
            raise ValueError(f"CTBench Q{number} replay endpoint is unavailable")
        inventory = json.loads(listing.body)
        devices = inventory.get("devices")
        if (
            json.loads(health.body) != {"status": "ok"}
            or inventory.get("status") != "success"
            or str(inventory.get("question_id")) != str(number)
            or not isinstance(devices, list) or inventory.get("device_count") != len(devices)
            or not all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_-]+", name)
                       for name in devices)
        ):
            raise ValueError(f"Invalid CTBench Q{number} inventory")
        names = {name.upper(): name for name in devices}
        if len(names) != len(devices) or not self.command_catalog.keys() <= names.keys():
            raise ValueError(f"CTBench Q{number} inventory has missing or ambiguous devices")
        source = f"ctbench-static:q{number}:{uuid4()}"
        return CTBenchSession(
            self.client, CTBenchTopology(
                f"ctbench-q{number}", frozenset(names),
                {name: {READ_CLI: "SUPPORTED"} for name in self.command_catalog},
            ), names, LabSnapshot(source, source), number, self.command_catalog,
            replay_platforms=self.replay_platforms, legacy_q1_fixture=self.legacy_q1_fixture,
            observed_platforms=self.observed_platforms,
        )
