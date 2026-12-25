"""Instantiate a CTBench-derived GNS3 case and dispatch read-only commands.

This is a write-path orchestration tool, kept separate from the read-only
``anthill.gns3`` diagnosis adapter:

* ``instantiate`` builds a brand-new project from ``lab.json`` (same placeholder
  layout as ``provision_gns3.py``), starts Linux host placeholders and pushes
  their captured network configuration over the node console, then records the
  resulting instance in ``instance.json``.
* ``dispatch`` attaches the read-only adapter to an instance and runs admitted
  commands through the gateway, archiving raw output under ``--run-dir``.

Built-in Ethernet switch placeholders have no CLI, so captured network-device
configurations are reported as ``not_deployable`` until vendor templates exist.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import re
import sys
import time
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import gns3_runtime
import provision_gns3 as prov

from anthill.case.records import DiagnosisGoal, TaskContract
from anthill.contracts.errors import DomainError
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.raw_outputs import RawOutputError, RawOutputStore
from anthill.gns3.console import TelnetFilter
from anthill.host.policy import ReadPermissionPolicy
from anthill.network.reads import READ_CLI, ReadRequest

SCHEMA = "anthill.gns3.case-instance.v1"
DISPATCH_SCHEMA = "anthill.gns3.case-dispatch.v1"
DEFAULT_COMMANDS: dict[str, tuple[str, ...]] = {"vpcs": ("show ip",)}
_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::", "127.0.0.1", "::1", "localhost"})
_PROMPT = re.compile(r"(?:^|\n)[ \t]*[A-Za-z0-9_.-]{1,64}>[ \t]*\Z")
_REJECTED = re.compile(r"\b(?:bad command|unknown command|invalid command)\b", re.IGNORECASE)
_INET = re.compile(r"^\s*inet\s+(\S+)\s+(.*)$")
_DEFAULT_VIA = re.compile(r"^\s*default\s+via\s+(\S+)")
_CONSOLE_MAX_BYTES = 262144
_NODE_START_TIMEOUT = 20.0
_VPCS_HOSTNAME_LIMIT = 12


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def vpcs_commands(source_root: Path, device: str) -> tuple[list[str], list[str], bool]:
    """Derive VPCS console commands from a Linux host's static capture."""
    warnings: list[str] = []
    directory = source_root / device
    addresses: list[str] = []
    addr_file = directory / "ip_addr.txt"
    if addr_file.is_file():
        for line in addr_file.read_text(encoding="utf-8", errors="replace").splitlines():
            match = _INET.match(line)
            if not match:
                continue
            parts = match.group(2).split()
            iface = parts[-1] if parts else ""
            if iface == "lo" or iface.startswith("lo:"):
                continue
            try:
                interface = ipaddress.ip_interface(match.group(1))
            except ValueError:
                continue
            if interface.version != 4:
                continue
            addresses.append(str(interface))
    else:
        warnings.append("missing ip_addr.txt")

    gateway: str | None = None
    route_file = directory / "ip_route.txt"
    if route_file.is_file():
        for line in route_file.read_text(encoding="utf-8", errors="replace").splitlines():
            match = _DEFAULT_VIA.match(line)
            if not match:
                continue
            try:
                gateway = str(ipaddress.ip_address(match.group(1)))
            except ValueError:
                gateway = None
            if gateway:
                break
    else:
        warnings.append("missing ip_route.txt")

    commands: list[str] = []
    if len(device) <= _VPCS_HOSTNAME_LIMIT:
        commands.append(f"set pcname {device}")
    else:
        warnings.append(
            f"name exceeds the VPCS {_VPCS_HOSTNAME_LIMIT}-character hostname limit; "
            "console prompt remains VPCS>"
        )
    complete = False
    if addresses:
        if len(addresses) > 1:
            warnings.append(f"multiple IPv4 addresses found; using {addresses[0]}")
        if gateway:
            commands.append(f"ip {addresses[0]} {gateway}")
        else:
            warnings.append("no default gateway found; configuring address only")
            commands.append(f"ip {addresses[0]}")
        complete = True
    else:
        warnings.append("no IPv4 address found; only hostname will be applied")
    commands.append("save")
    return commands, warnings, complete


def _console_address(node: dict[str, Any], server_host: str) -> tuple[str, int] | None:
    if node.get("console_type") != "telnet":
        return None
    port = node.get("console")
    if type(port) is not int or not 0 < port < 65536:
        return None
    raw_host = node.get("console_host")
    host = raw_host.strip() if isinstance(raw_host, str) else ""
    if host.lower() in _WILDCARD_HOSTS:
        host = server_host
    return (host, port) if host else None


async def run_console_script(
    host: str,
    port: int,
    commands: list[str],
    *,
    connect_timeout: float,
    command_timeout: float,
    idle_timeout: float,
) -> dict[str, Any]:
    """Send provisioning commands over one node console and report the outcome."""
    loop = asyncio.get_running_loop()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=connect_timeout,
        )
    except TimeoutError:
        return {"error": "TIMEOUT", "responses": []}
    except OSError:
        return {"error": "CONSOLE_UNREACHABLE", "responses": []}

    filt = TelnetFilter()
    buffer = bytearray()
    responses: list[str] = []

    async def pump(deadline: float, idle: float) -> str:
        while True:
            if _PROMPT.search(_decode(bytes(buffer))):
                return "prompt"
            if len(buffer) >= _CONSOLE_MAX_BYTES:
                return "limit"
            remaining = deadline - loop.time()
            if remaining <= 0:
                return "timeout"
            try:
                chunk = await asyncio.wait_for(reader.read(65536), timeout=min(remaining, idle))
            except TimeoutError:
                return "timeout" if deadline - loop.time() <= 0 else "idle"
            except OSError:
                return "eof"
            if not chunk:
                return "eof"
            data, reply = filt.feed(chunk)
            if reply:
                try:
                    writer.write(reply)
                    await writer.drain()
                except OSError:
                    return "eof"
            room = _CONSOLE_MAX_BYTES - len(buffer)
            if len(data) > room:
                buffer.extend(data[:room])
                return "limit"
            buffer.extend(data)

    try:
        deadline = loop.time() + command_timeout
        handshake_idle = min(idle_timeout, 0.5)
        kind = await pump(min(deadline, loop.time() + handshake_idle), handshake_idle)
        if kind != "prompt":
            try:
                writer.write(b"\r\n")
                await writer.drain()
            except OSError:
                return {"error": "CONSOLE_CLOSED", "responses": []}
            kind = await pump(deadline, handshake_idle)
            if kind != "prompt":
                error = "NO_PROMPT" if kind in {"idle", "timeout"} else "CONSOLE_CLOSED"
                return {"error": error, "responses": []}
        for command in commands:
            buffer.clear()
            deadline = loop.time() + command_timeout
            try:
                writer.write((command + "\r\n").encode("ascii"))
                await writer.drain()
            except (OSError, UnicodeEncodeError):
                return {"error": "CONSOLE_CLOSED", "responses": responses}
            kind = await pump(deadline, idle_timeout)
            text = _decode(bytes(buffer))
            responses.append(text)
            if _REJECTED.search(text):
                return {"error": "COMMAND_REJECTED", "responses": responses}
            if kind != "prompt":
                error = {
                    "eof": "CONSOLE_CLOSED",
                    "limit": "OUTPUT_TRUNCATED",
                }.get(kind, "TIMEOUT")
                return {"error": error, "responses": responses}
        return {"error": None, "responses": responses}
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, TimeoutError):
            pass


async def deploy_host(
    client: prov.Gns3ProvisionClient,
    project_id: str,
    node: dict[str, Any],
    *,
    source_root: Path,
    config: dict[str, str | None],
    server_host: str,
) -> dict[str, Any]:
    """Start one VPCS host placeholder and push its capture-derived commands."""
    name = str(node["name"])
    commands, warnings, complete = vpcs_commands(source_root, name)
    record: dict[str, Any] = {"method": "vpcs_console", "commands": commands, "warnings": warnings}
    if node.get("status") != "started":
        try:
            client.write("POST", f"/v3/projects/{project_id}/nodes/{node['node_id']}/start", {})
        except ValueError as exc:
            return {"status": "failed", "error": f"START_FAILED: {exc}", **record}
        deadline = time.monotonic() + _NODE_START_TIMEOUT
        while True:
            current = client.get(f"/v3/projects/{project_id}/nodes/{node['node_id']}")
            status = current.get("status") if isinstance(current, dict) else None
            if status == "started":
                node = current
                break
            if time.monotonic() >= deadline:
                return {"status": "failed", "error": f"NODE_NOT_STARTED(status={status})", **record}
            time.sleep(0.3)
    address = _console_address(node, server_host)
    if address is None:
        return {"status": "failed", "error": "NO_CONSOLE", **record}
    result = await run_console_script(
        address[0], address[1], commands,
        connect_timeout=gns3_runtime.positive_number(
            config, "ANTHILL_GNS3_CONSOLE_CONNECT_TIMEOUT", gns3_runtime.DEFAULT_CONNECT_TIMEOUT,
        ),
        command_timeout=gns3_runtime.positive_number(
            config, "ANTHILL_GNS3_CONSOLE_COMMAND_TIMEOUT", gns3_runtime.DEFAULT_COMMAND_TIMEOUT,
        ),
        idle_timeout=gns3_runtime.positive_number(
            config, "ANTHILL_GNS3_CONSOLE_IDLE_TIMEOUT", gns3_runtime.DEFAULT_IDLE_TIMEOUT,
        ),
    )
    if result["error"]:
        return {"status": "failed", "error": result["error"], **record}
    return {"status": "applied" if complete else "partial", **record}


def _installed(node: dict[str, Any]) -> bool:
    return node.get("kind") == "host" or node.get("platform") == "linux"


def build_instantiate_plan(lab: dict[str, Any], project: str, source_root: Path) -> dict[str, Any]:
    plan = prov.build_plan(lab, project)
    deploy: list[dict[str, Any]] = []
    dispatch: list[dict[str, Any]] = []
    for node in sorted(lab.get("nodes") or [], key=lambda item: str(item["name"])):
        name = str(node["name"])
        if _installed(node):
            commands, warnings, _ = vpcs_commands(source_root, name)
            deploy.append({
                "name": name,
                "platform": node.get("platform"),
                "kind": node.get("kind"),
                "config_source": node.get("config"),
                "method": "vpcs_console",
                "deployable": True,
                "planned_commands": commands,
                "warnings": warnings,
            })
            dispatch.append({"device": name, "commands": list(DEFAULT_COMMANDS["vpcs"])})
        else:
            deploy.append({
                "name": name,
                "platform": node.get("platform"),
                "kind": node.get("kind"),
                "config_source": node.get("config"),
                "method": None,
                "deployable": False,
                "reason": "placeholder_has_no_os",
            })
    plan["config_deploy"] = deploy
    plan["dispatch"] = dispatch
    return plan


def _prepare_run_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)


def _default_run_dir(kind: str, root: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return root / ".anthill" / "gns3" / f"{stamp}-{kind}"


def _open_archive(
    run_dir: Path, case_id: str, no_archive: bool, archive_factory: Any = None,
) -> Any:
    if no_archive:
        return None
    if archive_factory is not None:
        return archive_factory(run_dir / "outputs", case_id)
    if os.name != "posix":
        raise ValueError(
            "raw output archive requires a POSIX host (raw_outputs uses dir_fd/O_DIRECTORY); "
            "run under WSL/Linux or pass --no-archive"
        )
    store = RawOutputStore(run_dir / "outputs", case_id)
    try:
        store.case_directory()
    except RawOutputError as exc:
        raise ValueError(
            f"raw output archive directory is unusable ({exc}); use --run-dir on a "
            "POSIX-native filesystem (not /mnt/d) or pass --no-archive"
        ) from exc
    return store


def parse_commands(values: list[str] | None) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for raw in values or []:
        device, sep, command = raw.partition("=")
        if not sep or not device.strip() or not command.strip():
            raise ValueError(f"--command must look like DEVICE=COMMAND: {raw!r}")
        pairs.append((device.strip().upper(), command.strip()))
    return pairs


def default_dispatch_pairs(session: Any) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for device in sorted(session.directory.devices):
        platform = session.device_platforms.get(device, "")
        for command in DEFAULT_COMMANDS.get(platform, ()):
            pairs.append((device, command))
    return pairs


async def run_dispatch(
    environment: Any,
    archive: Any,
    *,
    case_id: str,
    pairs: list[tuple[str, str]] | None = None,
    initiator: str = "provision",
) -> tuple[Any, list[dict[str, Any]]]:
    session = await environment.connect()
    if archive is not None:
        session = session.with_raw_outputs(archive)
    if pairs is None:
        pairs = default_dispatch_pairs(session)
    task = TaskContract(
        question="Read-only GNS3 instance command dispatch",
        goal=DiagnosisGoal.single_symptom("Inspect instantiated GNS3 devices read-only"),
        readable_devices=frozenset(session.directory.devices),
        allowed_operations={READ_CLI},
    )
    gateway = session.gateway(
        case_id=case_id,
        observations=InMemoryObservationStore(),
        authorize=partial(ReadPermissionPolicy.for_task(task).check, task),
        initiator=initiator,
    )
    entries: list[dict[str, Any]] = []
    for device, command in pairs:
        result = await gateway.read(ReadRequest(
            request_id=f"dispatch:{uuid4().hex}", case_id=case_id,
            device=device.upper(), command=command,
        ))
        entries.append({
            "device": device.upper(),
            "command": command,
            "observation": json.loads(result.model_dump_json()),
        })
    return session, entries


def _read_outputs(archive: Any, entries: list[dict[str, Any]]) -> dict[str, str]:
    if archive is None or not hasattr(archive, "read_capture"):
        return {}
    outputs: dict[str, str] = {}
    for entry in entries:
        refs = entry["observation"].get("outputs") or []
        ref = next((item for item in refs if item.get("stream") == "stdout"), None)
        if not ref or not ref.get("captured_bytes"):
            continue
        try:
            data = archive.read_capture(
                ref["digest"], ref["captured_bytes"], account=lambda _size: None,
            )
        except (RawOutputError, OSError, KeyError, TypeError):
            continue
        outputs[f"{entry['device']} {entry['command']}"] = data.decode("utf-8", errors="replace")
    return outputs


async def instantiate(
    args: argparse.Namespace, lab: dict[str, Any], *, archive_factory: Any = None,
) -> int:
    root = Path(__file__).resolve().parents[1]
    config = gns3_runtime.load_dotenv(args.dotenv)
    source_root = Path(args.source or lab.get("source") or "")
    if not source_root.is_dir():
        raise ValueError(
            f"capture source directory not found: {source_root!r}; "
            "pass --source or regenerate lab.json"
        )
    plan = build_instantiate_plan(lab, args.project, source_root)
    client = prov.build_provision_client(config)
    existing_names = prov.check_project_name(client, args.project)
    if not args.apply:
        plan["existing_projects"] = existing_names
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        print(
            "dry-run only; pass --apply to create the project and push configuration.",
            file=sys.stderr,
        )
        return 0

    run_dir = args.run_dir or _default_run_dir("case", root)
    _prepare_run_dir(run_dir)
    dispatch_enabled = not args.no_dispatch
    case_id = f"case:gns3-case:{uuid4().hex}"
    archive = None
    if dispatch_enabled:
        archive = _open_archive(run_dir, case_id, args.no_archive, archive_factory)

    created = prov.create_project(client, args.project, lab)
    project_id = created["project_id"]
    print(f"project_id={project_id}", flush=True)
    nodes_info = {str(node["name"]): node for node in lab.get("nodes") or []}
    server_host = urlsplit(client.endpoint).hostname or ""
    deploy_records: list[dict[str, Any]] = []
    for name, node in sorted(created["nodes"].items()):
        info = nodes_info.get(name, {})
        base = {
            "name": name,
            "node_id": node["node_id"],
            "node_type": node.get("node_type"),
            "platform": info.get("platform"),
            "vendor": info.get("vendor"),
            "kind": info.get("kind"),
            "config_source": info.get("config"),
        }
        if _installed(info):
            outcome = await deploy_host(
                client, project_id, node,
                source_root=source_root, config=config, server_host=server_host,
            )
        else:
            outcome = {
                "method": None,
                "status": "not_deployable",
                "reason": "placeholder_has_no_os",
                "detail": (
                    "built-in Ethernet switch placeholder has no device CLI; "
                    "original capture is kept as config_source"
                ),
            }
        deploy_records.append({**base, **outcome})
        detail = outcome.get("reason") or outcome.get("error")
        print(
            f"deploy {name}: {outcome['status']}" + (f" ({detail})" if detail else ""),
            flush=True,
        )

    environment = gns3_runtime.build_environment(config, args.project)
    discovery: Any = None
    discovery_error: str | None = None
    try:
        discovery = await environment.discover()
    except ValueError as exc:
        discovery_error = str(exc)

    dispatches: list[dict[str, Any]] = []
    outputs: dict[str, str] = {}
    if dispatch_enabled:
        pairs = parse_commands(args.command) if args.command else None
        _, dispatches = await run_dispatch(environment, archive, case_id=case_id, pairs=pairs)
        outputs = _read_outputs(archive, dispatches)

    instance = {
        "schema": SCHEMA,
        "created_at": datetime.now(UTC).isoformat(),
        "lab": str(Path(args.lab).resolve()),
        "source": str(source_root),
        "project": args.project,
        "project_id": project_id,
        "config_epoch": discovery.config_epoch if discovery is not None else None,
        "readable_devices": sorted(discovery.nodes) if discovery is not None else [],
        "excluded": [dict(item) for item in discovery.excluded] if discovery is not None else [],
        "discovery_error": discovery_error,
        "links": created["created_links"],
        "warnings": created["warnings"],
        "nodes": deploy_records,
        "dispatches": dispatches,
    }
    instance_path = run_dir / "instance.json"
    instance_path.write_text(
        json.dumps(instance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    report = {**instance, "instance_path": str(instance_path)}
    if outputs:
        report["outputs"] = outputs
    print(json.dumps(report, ensure_ascii=False, indent=2))
    failed = any(record["status"] == "failed" for record in deploy_records) or any(
        entry["observation"].get("status") != "SUCCEEDED" for entry in dispatches
    )
    return 2 if failed else 0


async def dispatch(
    args: argparse.Namespace, *, archive_factory: Any = None,
) -> int:
    root = Path(__file__).resolve().parents[1]
    config = gns3_runtime.load_dotenv(args.dotenv)
    instance: dict[str, Any] | None = None
    instance_path: Path | None = None
    project = args.project
    if args.instance:
        instance_path = args.instance
        loaded = json.loads(instance_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("instance file must contain a JSON object.")
        instance = loaded
        project = project or instance.get("project")
    if not project or not isinstance(project, str):
        raise ValueError("specify --project or --instance")

    run_dir = args.run_dir or (
        instance_path.parent if instance_path is not None else _default_run_dir("dispatch", root)
    )
    _prepare_run_dir(run_dir)
    case_id = f"case:gns3-dispatch:{uuid4().hex}"
    archive = _open_archive(run_dir, case_id, args.no_archive, archive_factory)
    environment = gns3_runtime.build_environment(config, project)
    pairs = parse_commands(args.command) if args.command else None
    session, entries = await run_dispatch(environment, archive, case_id=case_id, pairs=pairs)
    outputs = _read_outputs(archive, entries)
    report: dict[str, Any] = {
        "schema": DISPATCH_SCHEMA,
        "project": project,
        "project_id": session.project_id,
        "config_epoch": session.snapshot.config_epoch,
        "dispatches": entries,
    }
    if outputs:
        report["outputs"] = outputs
    if instance is not None and instance_path is not None:
        existing = instance.get("dispatches")
        if not isinstance(existing, list):
            existing = []
        instance["dispatches"] = [*existing, *entries]
        instance["last_dispatch_at"] = datetime.now(UTC).isoformat()
        instance_path.write_text(
            json.dumps(instance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        report["instance_path"] = str(instance_path)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if all(entry["observation"].get("status") == "SUCCEEDED" for entry in entries) else 2


def _parser() -> argparse.ArgumentParser:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)

    inst = sub.add_parser(
        "instantiate", help="Create a project, push host configs and dispatch reads",
    )
    inst.add_argument("--lab", type=Path, default=root / ".anthill/gns3/lab-q37-subset.json")
    inst.add_argument("--source", type=Path, help="Capture root (default: lab.json source)")
    inst.add_argument("--dotenv", type=Path, default=root / ".env")
    inst.add_argument("--project", required=True, help="New GNS3 project name")
    inst.add_argument(
        "--run-dir", type=Path, help="Directory for instance.json and raw archives",
    )
    inst.add_argument(
        "--apply", action="store_true", help="Create the project and push configuration",
    )
    inst.add_argument("--no-dispatch", action="store_true", help="Skip read-only command dispatch")
    inst.add_argument(
        "--no-archive", action="store_true", help="Dispatch without raw output archive",
    )
    inst.add_argument("--command", action="append", metavar="DEVICE=COMMAND",
                      help="Override dispatch pairs (repeatable)")

    disp = sub.add_parser("dispatch", help="Run read-only commands in an instantiated project")
    disp.add_argument("--instance", type=Path, help="instance.json written by instantiate")
    disp.add_argument("--project", help="GNS3 project name (default: instance project)")
    disp.add_argument("--dotenv", type=Path, default=root / ".env")
    disp.add_argument("--run-dir", type=Path, help="Directory for raw archives")
    disp.add_argument(
        "--no-archive", action="store_true", help="Dispatch without raw output archive",
    )
    disp.add_argument(
        "--command", action="append", metavar="DEVICE=COMMAND",
        help="Explicit device=command pair (repeatable; default: all attested devices)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.mode == "instantiate":
            lab = json.loads(args.lab.read_text(encoding="utf-8"))
            if not isinstance(lab, dict):
                raise ValueError("lab.json must contain a JSON object.")
            return asyncio.run(instantiate(args, lab))
        return asyncio.run(dispatch(args))
    except (DomainError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"gns3_case: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
