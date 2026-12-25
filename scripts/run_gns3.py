"""Attach Anthill's read-only diagnosis loop to a live GNS3 v3 project.

Only controller authentication and GET requests are used for discovery. Device
commands go through an attested node console with a reviewed read-only policy.
The adapter never starts, stops, creates, deletes or restores lab objects.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from functools import partial
from pathlib import Path
from uuid import uuid4

from gns3_runtime import DEFAULT_PROJECT, build_environment, load_dotenv

from anthill.case.records import DiagnosisGoal, TaskContract
from anthill.contracts.errors import DomainError
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host.policy import ReadPermissionPolicy
from anthill.network.reads import READ_CLI, ReadRequest


def _environment(args: argparse.Namespace, config: dict[str, str | None]):
    project = args.project or (config.get("ANTHILL_GNS3_PROJECT") or "").strip() or DEFAULT_PROJECT
    return build_environment(config, project)


async def _check(args: argparse.Namespace, config: dict[str, str | None]) -> int:
    environment = _environment(args, config)
    description = await environment.describe()
    print(json.dumps(description, indent=2, ensure_ascii=False))
    return 0


async def _probe(
    args: argparse.Namespace, config: dict[str, str | None], directory: Path,
) -> int:
    device, command = args.probe
    if os.name != "posix":
        raise ValueError(
            "--probe requires a POSIX host (Linux, WSL or macOS): the raw output "
            "archive and gateway request index rely on dir_fd."
        )
    environment = _environment(args, config)
    case_id = f"case:gns3-probe:{uuid4().hex}"
    archive = RawOutputStore(directory / "outputs", case_id)
    session = (await environment.connect()).with_raw_outputs(archive)
    task = TaskContract(
        question="Read-only GNS3 console probe",
        goal=DiagnosisGoal.single_symptom(f"Inspect {device.upper()} read-only CLI output"),
        readable_devices=frozenset(session.directory.devices),
        allowed_operations={READ_CLI},
    )
    gateway = session.gateway(
        case_id=case_id,
        observations=InMemoryObservationStore(),
        authorize=partial(ReadPermissionPolicy.for_task(task).check, task),
        initiator="probe",
    )
    result = await gateway.read(ReadRequest(
        request_id=f"probe:{uuid4().hex}", case_id=case_id,
        device=device.upper(), command=command,
    ))
    print(result.model_dump_json(indent=2))
    ref = next((item for item in result.outputs if item.stream == "stdout" and item.captured_bytes), None)
    if args.search and result.status.value == "SUCCEEDED" and ref is not None:
        hits = archive.search(
            ref.digest, ref.captured_bytes, args.search.encode(), 0, ref.captured_bytes,
        )
        print(hits)
    return 0 if result.status.value == "SUCCEEDED" else 2


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dotenv", type=Path, default=root / ".env")
    parser.add_argument(
        "--project", help="GNS3 project name (default: ANTHILL_GNS3_PROJECT or tests)",
    )
    parser.add_argument(
        "--check", action="store_true",
        help="List project, attested nodes and exclusions without touching consoles",
    )
    parser.add_argument(
        "--probe", nargs=2, metavar=("DEVICE", "COMMAND"),
        help="Run one admitted read through the gateway",
    )
    parser.add_argument("--search", help="Search the archived stdout in probe mode")
    parser.add_argument("--run-dir", type=Path, help="Directory for probe archives")
    args = parser.parse_args(argv)
    try:
        if args.check == bool(args.probe):
            parser.error("choose exactly one of --check or --probe DEVICE COMMAND")
        if args.search and not args.probe:
            parser.error("--search requires --probe")
        config = load_dotenv(args.dotenv)
        if args.check:
            return asyncio.run(_check(args, config))
        directory = args.run_dir
        if directory is None:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            directory = root / ".anthill" / "gns3" / f"{stamp}-probe"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        print(f"gns3_run_dir={directory.resolve()}", flush=True)
        return asyncio.run(_probe(args, config, directory))
    except (DomainError, OSError, ValueError) as exc:
        print(f"gns3: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
