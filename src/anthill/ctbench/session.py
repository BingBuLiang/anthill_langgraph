"""Adapt CTBench static HTTP captures to the Case read gateway."""
import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import JsonValue

from anthill.host.permissions import ReadPermissionPolicy
from anthill.case.records import CaseRecord
from anthill.evidence.status import ObservationStatus
from anthill.contracts.errors import PermissionDenied
from anthill.network.reads import READ_CLI, STATIC_REPLAY_CONFIGURATION, ReadRequest
from anthill.evidence.observation_records import ArchiveStatus, ObservationRecord, RawOutputRef
from anthill.ctbench.client import CTBenchClient
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.cli_policy import CliAdmissionDecision, CommandSafetyPolicy
from anthill.network.errors import cli_output_status
from anthill.network.containerlab import LabSnapshot
from anthill.network.output_session import OutputSession
from anthill.network.raw_outputs import RawOutputError, RawOutputStore
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT, PLATFORM, parse_vrp_topology

CONFIG_CAPTURE = "display current-configuration"
LINUX_READS = ("ip addr", "ip route", "ip neigh show dev eth0")


def _is_read_command(command: str) -> bool:
    return command in LINUX_READS or re.fullmatch(
        r"(?:display|show)(?: [a-zA-Z0-9-]+)+(?: \| include(?: [a-zA-Z0-9-]+)+)?",
        command,
    ) is not None


def capture_commands(directory: Path) -> dict[str, tuple[str, ...]]:
    """Build a read-only command catalog from capture names, without reading their contents."""
    catalog = {}
    for device in directory.iterdir():
        if not device.is_dir() or not re.fullmatch(r"[A-Za-z0-9_-]+", device.name):
            continue
        commands = []
        for capture in sorted(device.glob("*.txt")):
            command = capture.stem.replace("___", " | ").replace("_", " ")
            if _is_read_command(command):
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
            platform != PLATFORM and platform not in {
                f"ctbench-{item.split()[0]}" for item in self.commands_for(device)
            }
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
                device, f"ctbench-{commands[0].split()[0]}",
            )
            for device, commands in self.command_catalog.items()
        }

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
        reply = await self.client.request("/ip/api/agent/execute", {
            "question_number": self.question_number, "device_name": api_device,
            "command": command,
        })
        payload: dict[str, JsonValue] = {
            **self.snapshot.stamp(), "source": "CTBENCH_STATIC_REPLAY",
            "platform": self.device_platforms[request.device], "executed_command": command,
            "http_status": reply.status,
        }
        error = reply.error or ("OUTPUT_TRUNCATED" if reply.truncated else None)
        text: str | None = None
        if error is None:
            try:
                body = json.loads(reply.body)
            except (ValueError, RecursionError):
                body = None
            if isinstance(body, dict) and body.get("device_name") == api_device and (
                body.get("command_executed") == command
            ) and isinstance(body.get("result"), str):
                if reply.status == 200 and body.get("status") == "success":
                    text = body["result"]
                    payload["cli_status"] = cli_output_status(command, text)
                elif reply.status == 422:
                    error = (
                        "CTBENCH_CAPTURE_MISSING" if body.get("reason") else "CTBENCH_CLI_ERROR"
                    )
            if text is None and error is None:
                error = "PERMISSION_DENIED" if reply.status == 403 else "CTBENCH_INVALID_RESPONSE"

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
                    # Keep the transport envelope separate from model-readable CLI output.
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
                    http_digest is not None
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
        if payload.get("cli_status") == "OUTPUT_PRESENT" and command in {
            CONFIG_CAPTURE, "show running-config",
        }:
            payload["command_family"] = STATIC_REPLAY_CONFIGURATION
        # Retain the existing normalization bridge until the shared read gateway owns it.
        if (
            status is ObservationStatus.SUCCEEDED and archive_status == "AVAILABLE"
            and text is not None and payload["platform"] == PLATFORM
            and payload.get("cli_status") == "OUTPUT_PRESENT"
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
    question_number: int
    command_catalog: dict[str, tuple[str, ...]]
    replay_platforms: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.question_number) is not int or self.question_number < 1:
            raise ValueError("CTBench requires a positive question number")
        if not self.command_catalog or any(
            not re.fullmatch(r"[A-Z0-9_-]+", device) or not commands
            or any(not _is_read_command(command) for command in commands)
            for device, commands in self.command_catalog.items()
        ):
            raise ValueError("CTBench requires an explicit nonempty replay command catalog")

    @classmethod
    def from_captures(
        cls, client: CTBenchClient, number: int, directory: Path,
    ) -> "CTBenchEnvironment":
        catalog = capture_commands(directory)
        manifest = directory / "platforms.json"
        platforms = json.loads(manifest.read_bytes()) if manifest.is_file() else {}
        if not isinstance(platforms, dict) or any(
            device not in catalog or platform != PLATFORM for device, platform in platforms.items()
        ):
            raise ValueError(f"Invalid platform metadata in {manifest}")
        return cls(client, number, catalog, replay_platforms=platforms)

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
        if not isinstance(inventory, dict):
            raise ValueError(f"Invalid CTBench Q{number} inventory")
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
            replay_platforms=self.replay_platforms,
        )
