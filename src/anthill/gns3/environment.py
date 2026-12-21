"""Attach Anthill's read-only diagnosis loop to a live GNS3 v3 project.

Discovery and authentication only use controller GET requests. Device
commands are sent exclusively over an attested node console with an admitted
read-only command.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import JsonValue

from anthill.contracts.errors import PermissionDenied
from anthill.evidence.observations import (
    ArchiveStatus,
    InMemoryObservationStore,
    ObservationRecord,
    ObservationStatus,
    RawOutputRef,
)
from anthill.evidence.raw_outputs import RawOutputError, RawOutputStore
from anthill.gns3.client import Gns3Client
from anthill.gns3.console import Gns3Console
from anthill.gns3.policy import GNS3_READ_POLICY, Gns3ReadPolicy
from anthill.network.cli_policy import CliAdmissionDecision
from anthill.network.environment import DeviceDirectory, NetworkSnapshot
from anthill.network.errors import cli_output_status
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.reads import READ_CLI, ReadRequest

GNS3_LIVE_SOURCE = "GNS3_LIVE"
# GNS3 node_type -> Anthill CLI platform. Only explicitly reviewed mappings are exposed.
ATTESTED_PLATFORMS: dict[str, str] = {"vpcs": "vpcs"}
# VPCS keeps its default prompt when the node name exceeds its 12-character limit.
VPCS_DEFAULT_PROMPTS: tuple[str, ...] = ("VPCS",)
_WILDCARD_CONSOLE_HOSTS = frozenset({"", "0.0.0.0", "::", "127.0.0.1", "::1", "localhost"})
_DEVICE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_PROJECT_ID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_TIMEOUT_ERRORS = frozenset({"TIMEOUT", "IDLE_TIMEOUT"})
_STATUS_RECHECK_ERRORS = frozenset({"CONSOLE_UNREACHABLE", "TIMEOUT", "CONSOLE_CLOSED"})


@dataclass(frozen=True, slots=True)
class Gns3Node:
    """One attested, console-addressable node in the selected project."""

    node_id: str
    name: str
    platform: str
    status: str
    console_host: str
    console_port: int


@dataclass(frozen=True, slots=True)
class Gns3Discovery:
    project_id: str
    project_name: str
    config_epoch: str
    nodes: dict[str, Gns3Node]
    excluded: tuple[dict[str, str], ...]


def attest_node(raw: object, server_host: str) -> tuple[Gns3Node | None, str | None]:
    """Map GNS3 node metadata to a reviewed platform, or explain the exclusion."""
    if not isinstance(raw, dict):
        return None, "invalid_node"
    node_type = raw.get("node_type")
    platform = ATTESTED_PLATFORMS.get(node_type) if isinstance(node_type, str) else None
    if platform is None:
        return None, "unsupported_node_type"
    node_id = raw.get("node_id")
    status = raw.get("status")
    if (
        not isinstance(node_id, str) or not node_id.strip()
        or not isinstance(status, str) or not status
    ):
        return None, "invalid_node"
    name = raw.get("name")
    if not isinstance(name, str) or not _DEVICE_NAME.fullmatch(name.strip()):
        return None, "invalid_name"
    if raw.get("console_type") != "telnet":
        return None, "no_console"
    port = raw.get("console")
    if type(port) is not int or not 0 < port < 65536:
        return None, "no_console"
    console_host = raw.get("console_host")
    if not isinstance(console_host, str):
        return None, "no_console"
    stripped = console_host.strip()
    host = server_host if stripped.lower() in _WILDCARD_CONSOLE_HOSTS else stripped
    if not host:
        return None, "no_console"
    return Gns3Node(
        node_id=node_id.strip(),
        name=name.strip().upper(),
        platform=platform,
        status=status.strip(),
        console_host=host,
        console_port=port,
    ), None


def _config_epoch(project_id: str, raw_nodes: list) -> str:
    identity = sorted(
        (
            str(node.get("node_id", "")),
            str(node.get("name", "")),
            str(node.get("node_type", "")),
            str(node.get("template_id", "")),
        )
        for node in raw_nodes
        if isinstance(node, dict)
    )
    encoded = json.dumps([project_id, identity], separators=(",", ":"), sort_keys=True)
    return "gns3-config:" + hashlib.sha256(encoded.encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class Gns3Session:
    """A fixed-epoch view of one GNS3 project; reads never mutate the lab."""

    client: Gns3Client
    project_id: str
    directory: DeviceDirectory
    snapshot: NetworkSnapshot
    nodes: dict[str, Gns3Node]
    console: Gns3Console
    policy: Gns3ReadPolicy = GNS3_READ_POLICY
    raw_outputs: RawOutputStore | None = None
    _locks: dict[str, asyncio.Lock] = field(default_factory=dict, repr=False, compare=False)

    @property
    def identity(self) -> str:
        return f"gns3-live:{self.project_id}"

    @property
    def inventory_source_ref(self) -> str:
        return "inventory:" + self.snapshot.config_epoch

    @property
    def device_platforms(self) -> dict[str, str]:
        return {name: node.platform for name, node in self.nodes.items()}

    def with_raw_outputs(self, raw_outputs: RawOutputStore) -> Gns3Session:
        return replace(self, raw_outputs=raw_outputs, _locks={})

    def gateway(
        self,
        *,
        case_id: str,
        observations: InMemoryObservationStore,
        authorize: Callable[[ReadRequest], None],
        initiator: str | None = "host",
    ) -> GatekeepingReadGateway:
        return GatekeepingReadGateway(
            self,
            case_id=case_id,
            observations=observations,
            authorize=authorize,
            initiator=initiator,
            cli_policy=self.policy,
            device_platforms=self.device_platforms,
            raw_outputs=self.raw_outputs,
        )

    async def read(self, request: ReadRequest) -> ObservationRecord:
        node = self.nodes.get(request.device)
        if node is None:
            raise PermissionDenied("GNS3_DEVICE_NOT_AVAILABLE")
        if self.raw_outputs is not None and self.raw_outputs.case_id != request.case_id:
            raise PermissionDenied("GNS3_ARCHIVE_CASE_MISMATCH")
        # Defense in depth: an admitted, already normalized command is the only thing sent.
        decision = self.policy.admit(
            platform=node.platform, command=request.command, device=request.device,
        )
        if not decision.admitted or decision.normalized_command != request.command:
            raise PermissionDenied("GNS3_COMMAND_NOT_ADMITTED")
        lock = self._locks.setdefault(request.device, asyncio.Lock())
        async with lock:
            return await self._read_node(request, node, decision)

    async def _read_node(
        self, request: ReadRequest, node: Gns3Node, decision: CliAdmissionDecision,
    ) -> ObservationRecord:
        payload: dict[str, JsonValue] = {
            **self.snapshot.stamp(),
            "source": GNS3_LIVE_SOURCE,
            "platform": node.platform,
            "executed_command": request.command,
            "command_family": decision.command_family,
        }
        if node.status != "started":
            return self._record(
                request, payload, ObservationStatus.FAILED, "NODE_NOT_RUNNING",
            )
        result = await self.console.run(
            node.console_host, node.console_port, node.name, request.command,
            prompt_names=VPCS_DEFAULT_PROMPTS if node.platform == "vpcs" else (),
        )
        error = result.error
        if error in _STATUS_RECHECK_ERRORS:
            current = await self._current_status(node.node_id)
            if current is not None and current != "started":
                error = "NODE_NOT_RUNNING"
        if error is None:
            status = ObservationStatus.SUCCEEDED
            if result.truncated:
                error = "OUTPUT_TRUNCATED"
        elif error in _TIMEOUT_ERRORS:
            status = ObservationStatus.TIMED_OUT
        else:
            status = ObservationStatus.FAILED

        archive_status: ArchiveStatus = "UNAVAILABLE"
        archive_error: str | None = None
        refs: tuple[RawOutputRef, ...] = ()
        if result.output and self.raw_outputs is not None:
            data = result.output.encode("utf-8")
            try:
                refs = (
                    RawOutputRef(
                        stream="stdout",
                        digest=self.raw_outputs.put(data),
                        captured_bytes=len(data),
                        capture_complete=error is None,
                        truncated=result.truncated,
                    ),
                )
                archive_status = "AVAILABLE" if self.raw_outputs.persistent else "EPHEMERAL"
            except RawOutputError as exc:
                archive_status, archive_error = "FAILED", str(exc)
        if error in (None, "OUTPUT_TRUNCATED"):
            payload["cli_status"] = cli_output_status(request.command, result.output)
        return self._record(
            request, payload, status, error,
            truncated=result.truncated, refs=refs,
            archive_status=archive_status, archive_error=archive_error,
            query_dispatched=result.dispatched,
        )

    async def _current_status(self, node_id: str) -> str | None:
        """Recheck node state only after a failed console attempt; never mask the error."""
        try:
            reply = await self.client.get(f"/v3/projects/{self.project_id}/nodes")
        except Exception:
            return None
        if reply.error or reply.status != 200 or reply.truncated:
            return None
        try:
            nodes = json.loads(reply.body)
        except (ValueError, RecursionError):
            return None
        if not isinstance(nodes, list):
            return None
        for raw in nodes:
            if isinstance(raw, dict) and raw.get("node_id") == node_id:
                status = raw.get("status")
                return status if isinstance(status, str) else None
        return None

    @staticmethod
    def _record(
        request: ReadRequest,
        payload: dict[str, JsonValue],
        status: ObservationStatus,
        error_code: str | None,
        *,
        truncated: bool = False,
        refs: tuple[RawOutputRef, ...] = (),
        archive_status: ArchiveStatus = "UNAVAILABLE",
        archive_error: str | None = None,
        query_dispatched: bool = False,
    ) -> ObservationRecord:
        return ObservationRecord(
            observation_id=f"obs:{uuid4()}",
            request_id=request.request_id,
            case_id=request.case_id,
            device=request.device,
            operation=READ_CLI,
            status=status,
            collected_at=datetime.now(UTC),
            payload=payload,
            error_code=error_code,
            request=request.model_copy(deep=True),
            truncated=truncated,
            query_dispatched=query_dispatched,
            raw_output_refs=refs,
            raw_archive_status=archive_status,
            raw_archive_error=archive_error,
        )


@dataclass(frozen=True, slots=True)
class Gns3Environment:
    """Connect to a named GNS3 project and expose only attested, readable nodes."""

    client: Gns3Client
    project: str
    console: Gns3Console = field(default_factory=Gns3Console)
    policy: Gns3ReadPolicy = GNS3_READ_POLICY

    def __post_init__(self) -> None:
        if not isinstance(self.project, str) or not self.project.strip():
            raise ValueError("ANTHILL_GNS3_PROJECT must name a GNS3 project")

    async def describe(self) -> dict[str, object]:
        """List the project, attested nodes and exclusions without touching consoles."""
        discovery = await self.discover()
        return {
            "project": discovery.project_name,
            "project_id": discovery.project_id,
            "config_epoch": discovery.config_epoch,
            "platforms": {
                name: node.platform for name, node in sorted(discovery.nodes.items())
            },
            "nodes": [
                {
                    "name": node.name,
                    "node_id": node.node_id,
                    "platform": node.platform,
                    "status": node.status,
                    "console_host": node.console_host,
                    "console_port": node.console_port,
                }
                for node in sorted(discovery.nodes.values(), key=lambda item: item.name)
            ],
            "excluded": [dict(item) for item in discovery.excluded],
        }

    async def discover(self) -> Gns3Discovery:
        projects = await self._get_json("/v3/projects", "project list")
        if not isinstance(projects, list):
            raise ValueError("Invalid GNS3 project listing")
        matches = [
            project for project in projects
            if isinstance(project, dict) and project.get("name") == self.project
        ]
        if not matches:
            raise ValueError(f"GNS3 project {self.project!r} was not found")
        if len(matches) > 1:
            raise ValueError(f"GNS3 project {self.project!r} is ambiguous")
        project_id = matches[0].get("project_id")
        if not isinstance(project_id, str) or not _PROJECT_ID.fullmatch(project_id):
            raise ValueError("Invalid GNS3 project identifier")
        raw_nodes = await self._get_json(f"/v3/projects/{project_id}/nodes", "node list")
        if not isinstance(raw_nodes, list):
            raise ValueError("Invalid GNS3 node listing")
        server_host = urlsplit(self.client.endpoint).hostname or ""
        nodes: dict[str, Gns3Node] = {}
        excluded: list[dict[str, str]] = []
        for raw in raw_nodes:
            node, reason = attest_node(raw, server_host)
            if node is None:
                name = raw.get("name") if isinstance(raw, dict) else None
                excluded.append({
                    "name": name if isinstance(name, str) else "",
                    "reason": reason or "invalid_node",
                })
                continue
            if node.name in nodes:
                raise ValueError(
                    f"GNS3 project {self.project!r} has ambiguous node name {node.name!r}"
                )
            nodes[node.name] = node
        if not nodes:
            raise ValueError(f"GNS3 project {self.project!r} has no readable nodes")
        return Gns3Discovery(
            project_id=project_id,
            project_name=self.project,
            config_epoch=_config_epoch(project_id, raw_nodes),
            nodes=nodes,
            excluded=tuple(excluded),
        )

    async def connect(self) -> Gns3Session:
        discovery = await self.discover()
        snapshot = NetworkSnapshot(
            config_epoch=discovery.config_epoch,
            state_epoch=f"gns3-state:{uuid4().hex}",
        )
        return Gns3Session(
            client=self.client,
            project_id=discovery.project_id,
            directory=DeviceDirectory(discovery.project_name, frozenset(discovery.nodes)),
            snapshot=snapshot,
            nodes=discovery.nodes,
            console=self.console,
            policy=self.policy,
        )

    async def _get_json(self, path: str, label: str) -> object:
        reply = await self.client.get(path)
        if reply.error == "AUTH_FAILED":
            raise ValueError("GNS3 authentication failed")
        if reply.error is not None:
            raise ValueError(f"GNS3 {label} request failed: {reply.error}")
        if reply.status != 200 or reply.truncated:
            raise ValueError(f"GNS3 {label} request was rejected (HTTP {reply.status})")
        try:
            return json.loads(reply.body)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"Invalid GNS3 {label} response") from exc
