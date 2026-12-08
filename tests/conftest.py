r"""共享测试夹具：一个可编排的假 Docker CLI。

假 CLI 只实现本适配器用到的四个子命令（``info`` / ``ps`` / ``inspect`` /
``exec``），把收到的 argv 逐行写入日志，并按场景返回预置输出。这样测试
覆盖的是“真实 argv 组装 + 输出解析 + 状态映射”，而不是 mock 掉传输层。
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

import pytest

_FAKE_DOCKER = textwrap.dedent(
    '''\
    #!/usr/bin/env python3
    """Test double for the Docker CLI: replays a JSON scenario."""
    import json
    import os
    import sys
    import time

    argv = sys.argv[1:]
    log_path = os.environ.get("FAKE_DOCKER_LOG")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(argv) + "\\n")

    with open(os.environ["FAKE_DOCKER_SCENARIO"], encoding="utf-8") as handle:
        scenario = json.load(handle)

    if len(argv) >= 2 and argv[0] == "--host":
        host, rest = argv[1], argv[2:]
    else:
        host, rest = None, argv

    if "endpoint" in scenario and host != scenario["endpoint"]:
        print(f"unexpected --host {host}", file=sys.stderr)
        raise SystemExit(125)

    step = scenario.get(rest[0] if rest else "")
    if step is None:
        print(f"unsupported fake docker call: {rest}", file=sys.stderr)
        raise SystemExit(126)

    step = step.get("by_target", {}).get(rest[-1], step)
    time.sleep(float(step.get("delay", 0)))
    for stream in ("stdout", "stderr"):
        pipe = getattr(sys, stream).buffer
        content = step.get(stream + "_hex")
        pipe.write(bytes.fromhex(content) if content is not None
                   else step.get(stream, "").encode("utf-8"))
        pipe.flush()
    time.sleep(float(step.get("post_delay", 0)))
    raise SystemExit(int(step.get("code", 0)))
    '''
)


class FakeDocker:
    r"""安装并编排假 Docker CLI。"""

    def __init__(self, binary: Path, scenario: Path, log: Path) -> None:
        self.binary = binary
        self.scenario_path = scenario
        self.log_path = log

    def configure(self, scenario: dict[str, Any]) -> None:
        r"""写入场景并清空调用日志。"""
        self.scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
        self.log_path.write_text("", encoding="utf-8")

    def calls(self) -> list[list[str]]:
        r"""返回按时间顺序记录的 argv 列表（含 ``--host``）。"""
        if not self.log_path.is_file():
            return []
        return [
            json.loads(line)
            for line in self.log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


@pytest.fixture
def fake_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    r"""在临时目录中安装假 Docker CLI，并通过环境变量指向场景文件。"""
    binary = tmp_path / "fake-docker"
    binary.write_text(_FAKE_DOCKER, encoding="utf-8")
    binary.chmod(0o755)
    scenario = tmp_path / "scenario.json"
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", str(scenario))
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    return FakeDocker(binary, scenario, log)


@pytest.fixture
def named_reasoning_refs(monkeypatch):
    """Keep named entities in older scripted scenarios that assert those identities."""
    import native_tool_fixture

    from anthill.case.orchestration import cognition

    refs = {}
    monkeypatch.setattr(native_tool_fixture, "named_refs", refs)
    monkeypatch.setattr(cognition, "_allocate_ref",
                        lambda case, call, kind, alias: (("claim:" if kind == "claim" else "")
                            + refs.pop(alias, alias.removeprefix("local:"))))
