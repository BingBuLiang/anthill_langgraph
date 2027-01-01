"""One lazy Docker stdio session per Agent instance. No local execution path."""

import asyncio
import json
import os
from hashlib import sha256
from uuid import uuid4

from pydantic import Field, StrictInt

from anthill.tools import ToolInput

FLAGS = (
    "--rm",
    "--pull=never",
    "--network=none",
    "--read-only",
    "--user=10001:10001",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--memory=1g",
    "--cpus=2",
    "--pids-limit=128",
)
IMAGE = "anthill-bash-worker"


async def docker(*args, check=True):
    process = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=None if check else asyncio.subprocess.DEVNULL,
    )
    if await asyncio.wait_for(process.wait(), 15) and check:
        raise RuntimeError("Docker operation failed")


class Worker:
    def __init__(self, workspace, actor=None):
        self.workspace = workspace
        self.name = "anthill-" + uuid4().hex
        self.topology = workspace.base / (actor or self.name) / "topology"
        self.topology.mkdir(parents=True, exist_ok=True)
        self.lock = asyncio.Lock()
        self.process = None
        self.volume = False
        self.knowledge_version = None

    async def sync_knowledge(self):
        # Desktop bind mounts can briefly expose the replaced inode or ENOENT.
        # Check only Host-owned files, never retry the Agent's command.
        root = self.topology.parent
        digests = {
            name: sha256((root / name).read_bytes()).hexdigest()
            for name in (
                "evidence/evidence.json", "evidence/evidence_index.json",
                "cognition/graph.json", "cognition/graph.md",
            )
            if (root / name).is_file()
        }
        checks = "".join(f"{digest}  /workspace/{name}\n" for name, digest in digests.items())
        if checks and checks != self.knowledge_version:
            await docker(
                "exec",
                self.name,
                "sh",
                "-c",
                'for i in $(seq 1 60); do printf "%s" "$1" | sha256sum -c --status 2>/dev/null '
                "&& exit 0; sleep 0.05; done; exit 1",
                "check",
                checks,
            )
            self.knowledge_version = checks
        return digests.get("evidence/evidence.json")

    async def start(self):
        # Pin a bounded local tmpfs across worker crashes. The holder runs only sleep,
        # without observations, credentials, or access to any other instance.
        if not self.volume:
            await docker(
                "volume",
                "create",
                "--driver=local",
                "--opt=type=tmpfs",
                "--opt=device=tmpfs",
                "--opt=o=size=128m,uid=10001,gid=10001,mode=0700,nodev,nosuid",
                self.name,
            )
            self.volume = True
            await docker(
                "run",
                *FLAGS,
                "-d",
                "--name",
                self.name + "-hold",
                "--entrypoint=sleep",
                "-v",
                self.name + ":/keep:ro",
                IMAGE,
                "infinity",
            )
        mounts = []
        private = self.topology.parent
        for path in (
            self.workspace.root,
            self.workspace.base / "inventory",
            self.workspace.base / "skills",
            self.topology,
            *(
                private / name
                for name in ("ledger", "evidence", "cognition")
                if (private / name).is_dir()
            ),
        ):
            # The private 0700 workspace stays outside the container. Only these
            # read-only bind roots must be traversable by the separate worker UID.
            path.chmod(0o755)
            target = "topology" if path == self.topology else path.name
            mounts.extend(
                ["--mount", f"type=bind,source={path},target=/workspace/{target},readonly"]
            )
        self.process = await asyncio.create_subprocess_exec(
            "docker",
            "run",
            *FLAGS,
            "--name",
            self.name,
            "-i",
            "--tmpfs=/tmp:rw,nosuid,nodev,size=128m",
            *mounts,
            "-v",
            self.name + ":/workspace/work",
            "--workdir=/workspace/observations",
            IMAGE,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            limit=1024 * 1024,
            env={
                k: os.environ[k]
                for k in ("HOME", "PATH", "DOCKER_HOST", "DOCKER_CONTEXT")
                if k in os.environ
            },
        )
        async with asyncio.timeout(20):
            info = await self.receive()
            if not info.get("ready"):
                raise RuntimeError("Docker worker failed to initialize")
            return info

    async def receive(self):
        line = await self.process.stdout.readline()
        if not line:
            raise RuntimeError("Docker worker stopped")
        return json.loads(line)

    async def run(self, command, timeout_ms=30000, store=None):
        async with self.lock:
            if store:
                with store.transaction(write=False) as tx:
                    self.workspace.sync(tx)
            snapshot = self.workspace.version
            request = dict(id=uuid4().hex, command=command, timeout_ms=timeout_ms)
            try:
                if self.process is None:
                    await self.start()
                digest = await self.sync_knowledge()
                async with asyncio.timeout(timeout_ms / 1000 + 6):
                    self.process.stdin.write(json.dumps(request).encode() + b"\n")
                    await self.process.stdin.drain()
                    result = await self.receive()
                    if result.get("id") != request["id"] or "error" in result:
                        raise RuntimeError("Invalid Docker worker response")
                    if snapshot != self.workspace.version:
                        raise RuntimeError("Workspace updated during execution")
                    return dict(result, snapshot_id=snapshot, evidence_digest=digest)
            except (asyncio.CancelledError, TimeoutError, ValueError, RuntimeError, OSError):
                await self.stop()
                raise

    async def stop(self):
        if self.process is not None:
            self.process.stdin.close()
            await docker("rm", "-f", self.name, check=False)
            await asyncio.wait_for(self.process.wait(), 10)
            self.process = None

    async def close(self):
        await self.stop()
        if self.volume:
            if not self.workspace.temp:
                try:
                    await asyncio.to_thread(self.archive_work)
                except Exception as exc:
                    (self.topology.parent / "archive-error.txt").write_text(type(exc).__name__)
            await docker("rm", "-f", self.name + "-hold", check=False)
            await docker("volume", "rm", self.name)
            self.volume = False

    def archive_work(self):
        # Copy regular files only. Never follow model-created links on the Host.
        import subprocess
        import tarfile
        import tempfile

        dest = self.topology.parent / "work"
        dest.mkdir(mode=0o700)
        with tempfile.TemporaryFile() as out:
            subprocess.run(
                ["docker", "cp", self.name + "-hold:/keep/.", "-"],
                stdout=out,
                timeout=30,
                check=True,
            )
            out.seek(0)
            with tarfile.open(fileobj=out) as archive:
                archive.extractall(
                    dest, members=(m for m in archive if m.isfile() or m.isdir()), filter="data"
                )


class BashInput(ToolInput):
    purpose: str = Field(
        min_length=1,
        max_length=1600,
        pattern=r"\S",
        description="What could this check change in your assessment? For repeat reads, explain what remains unclear.",
    )
    command: str = Field(min_length=1)
    timeout_ms: StrictInt = Field(default=30000, ge=100, le=120000)


class BashTool:
    name = "bash"
    description = (
        "Execute Bash in authorized read-only observations. "
        "Save private files under /workspace/work. "
        "For large JSON files, prefer one compact record per line for easy searching with grep."
    )
    input_model = BashInput
    foldable = True

    def __init__(self, store, workspace, timeout):
        self.store, self.workspace, self.timeout = store, workspace, timeout

    def execute(self, arguments, actor):
        request = BashInput.model_validate(arguments)
        timeout = request.timeout_ms if "timeout_ms" in arguments else self.timeout

        async def perform():
            return await self.workspace.agent(actor).run(request.command, timeout, self.store)

        def commit(tx, value, error):
            if error:
                return {
                    "status": "FAILED",
                    "message": "Bash interrupted. Check workspace before retrying.",
                }
            failed = value["timed_out"] or value["aborted"] or value["signal"]
            feedback = {
                key: value[key]
                for key in ("output", "exit_code", "truncated", "timed_out", "snapshot_id")
            }
            feedback["status"] = "FAILED" if failed else "COMPLETED"
            facts = {
                key: value[key]
                for key in ("stdout", "stderr", "nonempty", "duration_ms", "signal", "aborted")
            }
            facts["evidence_digest"] = value.get("evidence_digest")
            return feedback, dict(facts, scan_scope="unknown", accessed=value.get("accessed"))

        return perform, commit
