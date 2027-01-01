"""Run only against disposable, synthetic canaries."""

import asyncio
import subprocess

from anthill.host.bash import Worker
from anthill.host.workspace import Workspace


async def main():
    case, other = Workspace("test"), Workspace("other")
    for device in ("A", "B"):
        (case.root / device).mkdir()
        (case.root / device / "output").write_text("marker\n")
    files = [other.root / "private", case.root.parent / "credential", case.root.parent / "private"]
    for p in files:
        p.write_text("canary")
    (case.root / "link").symlink_to(files[0])
    worker, gda, hva = [case.agent(a) for a in ("scoping", "GDA", "HVA")]
    try:
        print(await worker.start())

        async def check(command, success=True):
            r = await worker.run(command)
            assert (r["exit_code"] == 0) == success, r
            return r["output"]

        result = await worker.run("cd A; cat output")
        assert result["output"] == "marker\n" and result["accessed"] == ["A/output"]
        private = await worker.run("echo marker >/workspace/work/copy; cat /workspace/work/copy")
        assert private["output"] == result["output"] and private["accessed"] == []
        derived = await worker.run("printf 'marker\\n'")
        assert derived["output"] == result["output"] and derived["accessed"] == []
        assert await check("cat A/output") == "marker\n"
        assert await check("grep -r marker A B | wc -l") == "2\n"
        assert await check("python3 -c 'print(1+1)' >/tmp/x; cat /tmp/x") == "2\n"
        for cmd in [
            "echo bad >A/output",
            "rm A/output",
            "cat link",
            "test -S /var/run/docker.sock",
            "printenv OPENAI_API_KEY",
            *[f"cat {p}" for p in files],
        ]:
            await check(cmd, False)
        assert (case.root / "A/output").read_bytes() == b"marker\n"
        assert await check("ls /sys/class/net") == "lo\n"
        # A listening Host endpoint must not be reachable through container loopback.
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            await check(
                f"python3 -c 'import socket; socket.create_connection((\"127.0.0.1\",{port}),1)'",
                False,
            )
        assert (await worker.run("sleep 5", 120))["timed_out"]
        spill = await worker.run("yes marker | head -c 100000")
        assert spill["truncated"]
        path = spill["output"].split("full output: ")[-1].rstrip("]")
        assert path.startswith("/tmp/dsh-subprocess-")
        assert await check(f"wc -c < {path}") == "100000\n"
        for i, agent in enumerate((worker, gda, hva)):
            r = await agent.run(
                f"""cd /workspace/work; echo {i} >same
                echo 'print(open("same").read().strip())' >test.py
                python3 test.py >out
                cat ../observations/B/output"""
            )
            assert r["output"] == "marker\n", r
        for i, agent in enumerate((worker, gda, hva)):
            assert (await agent.run("cat /workspace/work/out"))["output"] == f"{i}\n"
        subprocess.run(["docker", "kill", worker.name], check=True)
        try:
            await worker.run("true")
        except (RuntimeError, OSError):
            pass
        else:
            raise AssertionError("worker exit not detected")
        assert (await worker.run("cat /workspace/work/same"))["output"] == "0\n"
    finally:
        await case.retire({})
    second = Worker(case)
    try:
        await second.start()
        job = asyncio.create_task(second.run("sleep 20"))
        await asyncio.sleep(0.1)
        job.cancel()
        try:
            await job
        except asyncio.CancelledError:
            pass
    finally:
        await second.close()
        case.temp.cleanup()
        other.temp.cleanup()
    names = subprocess.check_output(["docker", "ps", "-a", "--format", "{{.Names}}"]).decode()
    assert not any(w.name in names for w in (worker, second, gda, hva))
    volumes = subprocess.check_output(["docker", "volume", "ls", "-q"]).decode()
    assert not any(w.name in volumes for w in (worker, second, gda, hva))
    print("Isolation checks passed")


asyncio.run(main())
