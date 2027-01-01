"""Excerpts from the Q81 workspace, run 20270102-014525-Q81."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from anthill.host.shared_files import SharedFiles
from anthill.host.workspace import case_workspace
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY
from anthill.topology.versions import topology_version


@pytest.fixture
def records():
    return json.loads(
        (Path(__file__).parents[1] / "fixtures/q81/workspace_records.json").read_text()
    )


def check_records(path, expected):
    text = path.read_text()
    assert json.loads(text) == expected
    assert not path.stat().st_mode & 0o222
    groups = expected.values() if isinstance(expected, dict) else [expected]
    rows = [row for group in groups if isinstance(group, list) for row in group]
    compact = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode
    lines = [line.removesuffix(",") for line in text.split("\n")]
    for row in rows:
        assert compact(row) in lines


def test_graph_records_keep_nested_references_and_revision(tmp_path, records):
    files = SharedFiles(tmp_path / "cognition")
    files.attach(tmp_path / "reader")
    graph = records["graph"]
    # Q81 has no old versions. Exercise a second publication with multiline history.
    for history in ([], [dict(ref="C0@1", statement='原文 "A"\n下一行')]):
        graph["history"] = history
        data = dict(graph, revision=topology_version(graph))
        files.write_json("graph", data)
        path = tmp_path / "reader/graph.json"
        assert path.samefile(tmp_path / "cognition/graph.json")
        check_records(path, data)


async def test_device_and_skill_records(tmp_path, records, monkeypatch):
    monkeypatch.setattr(type(DEFAULT_SKILL_REGISTRY), "catalog", lambda self: records["catalog"])
    task = SimpleNamespace(readable_devices=set(records["devices"]))
    options = dict(workspace_enabled=True, workspace_scope="collected")
    async with case_workspace(
        None, "case", None, {"workspace": options}, [SimpleNamespace(task=task)], tmp_path / "work"
    ) as workspace:
        check_records(workspace.base / "inventory/devices.json", records["devices"])
        check_records(workspace.base / "skills/catalog.json", records["catalog"])
