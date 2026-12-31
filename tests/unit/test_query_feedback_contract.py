"""Contract tests for the standalone topology query tool."""

import pytest

from anthill.context.history import _feedback_current
from anthill.tools.context import ToolContext
from anthill.topology.versions import topology_version
from anthill.topology.query import QueryTopologyTool


class Selection:
    def __init__(self):
        self.calls = []

    def query(self, query):
        self.calls.append(query)
        return {"nodes": [{"id": "PE-1", "type": "router"}], "edges": [],
                "truncated": True, "_selection_version": "private"}


def test_query_feedback_keeps_only_public_result():
    selection = Selection()
    context = ToolContext("case", "agent", "role", topology=selection)
    feedback, facts = QueryTopologyTool().execute({"purpose": "inspect"}, context)
    result = feedback.wire()
    assert facts == {"selection_version": "private"}
    assert result == {"status": "SUCCEEDED", "nodes": [{"id": "PE-1", "type": "router"}],
                      "edges": [], "truncated": True}
    assert selection.calls[0].limit == 50


@pytest.mark.parametrize("arguments,path", [
    ({}, "purpose"),
    ({"purpose": "  "}, "purpose"),
    ({"purpose": "inspect", "address": "not-an-ip"}, "address"),
    ({"purpose": "inspect", "address": None}, "address"),
    ({"purpose": "inspect", "limit": 201}, "limit"),
    ({"purpose": "inspect", "limit": None}, "limit"),
])
def test_invalid_query_never_reads_topology(arguments, path):
    selection = Selection()
    context = ToolContext("case", "agent", "role", topology=selection)
    result = QueryTopologyTool().execute(arguments, context).wire()
    assert result["status"] == "FAILED"
    assert result["errors"][0]["path"] == path
    assert result["errors"][0]["message"]
    assert not selection.calls


def test_query_history_replays_only_content_free_failure_without_version():
    def current(feedback, facts=None):
        event = {"name": "query_topology", "outcome": "EXECUTED", "feedback": feedback}
        if facts is not None:
            event["runtime_facts"] = facts
        return _feedback_current(event, None, None, "case", {}, "actor", False)

    assert current({"status": "FAILED", "errors": [{"path": "address", "message": "invalid"}]})
    assert not current({"status": "FAILED", "nodes": [{"id": "secret"}]})
    success = {"status": "SUCCEEDED", "nodes": [], "edges": [], "truncated": False}
    assert not current(success)
    assert not current(success, {"selection_version": "old"})
    assert current(success, {"selection_version": topology_version({})})


def test_physical_query_device_preserves_exact_node_and_ip_filters():
    selection = Selection()
    context = ToolContext("case", "agent", "role", topology=selection)
    for filters in (
        dict(device="port", ip="2001:db8::1"),
        dict(node="port", address="2001:db8::1"),
    ):
        QueryTopologyTool().execute(dict(purpose="inspect", **filters), context)
    assert len(selection.calls) == 2
    assert all(q.node == "port" and q.address == "2001:db8::1" for q in selection.calls)


@pytest.mark.parametrize(
    "args,fields",
    [
        (
            dict(layer="l2", vlan=5000, src_ip="10.0.0.1", dst_ip="10.0.0.2"),
            {"vlan", "src_ip", "dst_ip"},
        ),
        (
            dict(layer="l3", src_ip="bad", dst_ip="::1", device="A", relation="x", limit=33),
            {"src_ip", "dst_ip", "device", "relation", "limit"},
        ),
        (dict(layer="l3", src_ip="10.0.0.1"), {"dst_ip"}),
        (dict(layer="l3", ip="10.0.0.1"), {"ip", "dst_ip"}),
        (dict(device="A", node="B"), {"node"}),
        (dict(ip="192.0.2.1", address="192.0.2.2"), {"address"}),
    ],
)
def test_invalid_filters_report_all_fields_without_querying(args, fields):
    selection = Selection()
    context = ToolContext("case", "agent", "role", topology=selection)
    result = QueryTopologyTool().execute(dict(purpose="check", **args), context).wire()
    assert result["status"] == "FAILED"
    assert {e["path"] for e in result["errors"]} == fields
    assert not selection.calls


def test_path_and_route_dispatch_preserve_limits_and_legacy_address():
    from types import SimpleNamespace

    from anthill.topology.trace import TraceInput

    context = ToolContext("case", "agent", "role", topology=SimpleNamespace(logical=lambda q: q))
    tool = QueryTopologyTool()
    args = dict(layer="l3", purpose="check", dst_ip="192.0.2.2")
    route = tool.execute(args, context)
    assert route.limit == 50
    assert route == tool.execute(dict(layer="l3", purpose="check", address="192.0.2.2"), context)
    for options, limit in [({}, 8), ({"limit": 32}, 32)]:
        result = tool.execute(dict(args, src_ip="192.0.2.1", **options), context)
        assert result == TraceInput(
            source="192.0.2.1", destination="192.0.2.2", purpose="check", limit=limit
        )
