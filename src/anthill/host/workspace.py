"""Case-private filesystem view. Only Host-selected captures can become sources."""

import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from anthill.evidence.observations import ObservationRecord, RawOutputRef, captured_line_count
from anthill.host.policy import authorize_observation
from anthill.host.shared_files import records_json
from anthill.network.acquisition import AcquisitionResult, classify_origin
from anthill.network.errors import cli_output_status
from anthill.network.reads import ReadRequest


class Workspace:
    def __init__(self, case_id, directory=None):
        self.case_id = case_id
        self.temp = (
            TemporaryDirectory(prefix=".anthill-", dir=Path.home()) if directory is None else None
        )
        self.base = Path(self.temp.name) if self.temp else directory
        if not self.temp:
            self.base.mkdir(mode=0o700)
        self.root = self.base / "observations"
        self.root.mkdir()
        for directory in ("inventory", "skills"):
            (self.base / directory).mkdir()
        self.workers = {}
        self.files = {}
        self.static = False
        self.version = ""
        self.seen = 0

    def agent(self, actor):
        from anthill.host.bash import Worker

        if actor not in self.workers:
            self.workers[actor] = Worker(self, actor)
        return self.workers[actor]

    async def retire(self, rows):
        for actor in list(self.workers):
            if not rows or rows[actor]["status"] == "DONE":
                await self.workers[actor].close()
                del self.workers[actor]

    def _publish(self, path, row, data):
        dest = self.root / path
        dest.parent.mkdir(exist_ok=True)
        dest.parent.chmod(0o755)
        staging = self.root.parent / "pending"
        staging.write_bytes(data)
        staging.chmod(0o444)
        staging.replace(dest)
        self.files[path] = row

    def _version(self):
        entries = [
            (p, r.observation_id, r.outputs[0].digest) for p, r in sorted(self.files.items())
        ]
        self.version = sha256(repr(entries).encode()).hexdigest()

    def populate(self, session, task):
        root = session.capture_root
        if root is None or root.is_symlink() or root.name != str(session.question_number):
            raise ValueError("Expected the numbered CTBench capture directory")
        self.static = True
        for folder in sorted(root.iterdir()):
            device = folder.name.upper()
            if device not in session.command_catalog:
                continue
            if folder.is_symlink() or not folder.is_dir():
                raise ValueError("Invalid device directory")
            for command in session.command_catalog[device]:
                row = ObservationRecord(
                    observation_id="O1",
                    case_id=self.case_id,
                    device=device,
                    command=command,
                    status="SUCCEEDED",
                    origin=classify_origin("CTBENCH_STATIC_REPLAY", command),
                    collected_at=datetime.now(UTC),
                )
                if not authorize_observation(task, row):
                    continue
                name = command.replace(" | ", "___").replace(" ", "_") + ".txt"
                file = folder / name
                if (
                    not re.fullmatch(r"[A-Za-z0-9_-]+\.txt", name)
                    or file.is_symlink()
                    or not file.is_file()
                ):
                    raise ValueError("Invalid capture file")
                data = file.read_bytes()
                raw = RawOutputRef(
                    stream="stdout",
                    digest=sha256(data).hexdigest(),
                    index_digest=session.raw_outputs.index_digest(data),
                    captured_bytes=len(data),
                    total_lines=captured_line_count(data),
                    capture_complete=True,
                )
                self._publish(
                    f"{folder.name}/{name}", row.model_copy(update={"outputs": (raw,)}), data
                )
        self._version()

    def capture_topology(self, tx):
        """Index the frozen CTBench workspace once, before any Agent actions."""
        from anthill.case.records import current_epochs
        from anthill.topology.collection import topology_command

        if not self.static:
            return
        case = self.case_id
        if self.version != tx.execution(case)[1].get("workspace_digest"):
            raise ValueError("Static workspace changed during initialization")
        epochs = current_epochs(tx, case).model_dump()
        if not all(epochs.values()):
            return
        task = tx.get(case).task
        for path, row in self.files.items():
            if not topology_command(row.command) or not authorize_observation(task, row):
                continue
            data = self._static_output(path, row)
            if data is None:
                tx.record(case, kind="topology_capture_rejected", device=row.device,
                          command=row.command, epochs=epochs)
                continue
            oid = self._register(tx, path, row, data)
            raw = row.outputs[0]
            stamp = tx.raw_outputs(case).archive_stamp(raw.digest, raw.captured_bytes)
            tx.record(
                case, kind="topology_capture", observation_id=oid, epochs=epochs,
                static_epochs=epochs, _archive_stamp=list(stamp), workspace_digest=self.version,
            )

    def sync(self, tx):
        """Publish committed captures immediately before viewing the directory."""
        if self.static:
            return
        rows = tx.observations(self.case_id)
        task = tx.get(self.case_id).task
        for row in rows[self.seen :]:
            if row.status != "SUCCEEDED" or not authorize_observation(task, row):
                continue
            raw = next(
                (
                    r
                    for r in row.outputs
                    if r.stream == "stdout"
                    and r.capture_complete
                    and not r.truncated
                    and r.captured_bytes
                ),
                None,
            )
            if (
                raw is None
                or not re.fullmatch(r"[A-Za-z0-9_.-]+", row.device)
                or row.device in {".", ".."}
            ):
                continue
            name = re.sub(r"[^A-Za-z0-9.-]", "_", row.command)
            path = f"{row.device}/{name}.txt"
            if path in self.files and self.files[path].command != row.command:
                raise ValueError("Ambiguous workspace command")
            data = tx.raw_outputs(self.case_id).read_capture(
                raw.digest, raw.captured_bytes, account=lambda _: None
            )
            self._publish(path, row.model_copy(update={"outputs": (raw,)}), data)
        self.seen = len(rows)
        self._version()

    def resolve(self, tx, path, snapshot, ranges):
        self.sync(tx)
        row = self.files.get(path)
        if not row or not authorize_observation(tx.get(self.case_id).task, row):
            raise ValueError("Use an authorized DEVICE/FILE.txt path relative to observations.")
        if (not self.static or snapshot is not None) and snapshot != self.version:
            raise ValueError("Snapshot conflict. Re-read with bash and supply its snapshot_id.")
        raw = row.outputs[0]
        invalid = [i for i, (a, b) in enumerate(ranges) if not 1 <= a <= b <= raw.total_lines]
        if invalid:
            raise ValueError(
                f"Invalid line_ranges indices {invalid}. Select lines 1..{raw.total_lines}."
            )
        if not ranges or not self.static:
            return row.observation_id
        data = self._static_output(path, row)
        if data is None:
            raise ValueError("Empty or rejected CLI output cannot support evidence.")
        for old in tx.observations(self.case_id):
            if (old.device, old.command, old.status) == (
                row.device,
                row.command,
                row.status,
            ) and raw in old.outputs:
                return old.observation_id
        return self._register(tx, path, row, data)

    def _static_output(self, path, row):
        raw = row.outputs[0]
        file = self.root / path
        if file.is_symlink() or file.parent.is_symlink():
            raise ValueError("Invalid workspace source.")
        data = file.read_bytes()
        if sha256(data).hexdigest() != raw.digest:
            raise ValueError("Static snapshot changed. Restart the case.")
        try:
            status = cli_output_status(row.command, data.decode())
        except UnicodeError:
            return None
        return data if status == "OUTPUT_PRESENT" else None

    def _register(self, tx, path, row, data):
        tx.raw_outputs(self.case_id).put(data)
        key = f"ctbench-workspace:{self.version}:{path}"
        request = ReadRequest(
            case_id=self.case_id, request_id=key, device=row.device, command=row.command
        )
        result = AcquisitionResult(
            request_id=key,
            acquisition_id=key,
            dispatched=False,
            executor="ctbench-workspace",
            status=row.status,
            cli_status="OUTPUT_PRESENT",
            origin=row.origin,
            collected_at=row.collected_at,
            outputs=row.outputs,
        )
        return tx.register_acquisition(request, result).observation_id


@asynccontextmanager
async def case_workspace(store, case_id, network, limits, initial, directory=None):
    options = limits.get("workspace", {})
    if not options.get("workspace_enabled"):
        yield None
        return
    workspace = Workspace(case_id, directory)
    try:
        if initial:
            task = initial[0].task
        else:
            with store.transaction(write=False) as tx:
                task = tx.get(case_id).task
        if options["workspace_scope"] == "authorized_snapshot" and hasattr(network, "capture_root"):
            workspace.populate(network, task)
            if initial:
                limits["workspace_digest"] = workspace.version
            elif limits.get("workspace_digest") != workspace.version:
                raise ValueError("Static workspace changed during recovery")
        devices = workspace.base / "inventory" / "devices.json"
        devices.write_bytes(records_json(sorted(task.readable_devices)))
        devices.chmod(0o444)
        from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY

        catalog = workspace.base / "skills" / "catalog.json"
        catalog.write_bytes(records_json(DEFAULT_SKILL_REGISTRY.catalog()))
        catalog.chmod(0o444)
        yield workspace
    finally:
        await workspace.retire({})
        if workspace.temp:
            workspace.temp.cleanup()
