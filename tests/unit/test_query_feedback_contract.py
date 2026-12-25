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
