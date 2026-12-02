import pytest
from pydantic import ValidationError

from anthill.diagnosis.scoping.native_tools import (
    ScopingToolAvailability,
    scoping_native_action,
    _compact_schema,
    scoping_native_tools,
)


def names(state):
    return {item["function"]["name"] for item in scoping_native_tools(state)}


def test_schema_compaction_preserves_named_members_and_constraints():
    source = {
        "title": "Root", "examples": [{"title": "example"}],
        "properties": {
            "title": {"title": "Title", "type": "string", "minLength": 1},
            "examples": {"type": "string", "enum": ["example"], "description": "Required meaning"},
            "config": {"default": {"title": "actual value"}, "type": "object"},
        },
        "required": ["title"], "additionalProperties": False,
    }
    compact = _compact_schema(source)
    assert compact == {
        "properties": {
            "title": {"type": "string", "minLength": 1},
            "examples": {"type": "string", "enum": ["example"], "description": "Required meaning"},
            "config": {"default": {"title": "actual value"}, "type": "object"},
        },
        "required": ["title"], "additionalProperties": False,
    }


def test_exposure_tracks_authorization_services_and_budget():
    state = ScopingToolAvailability(
        {"CE": frozenset({"READ_IP_ROUTE"}), "ISP": frozenset()},
        cli_available=True, evidence_available=True, skills_available=True,
    )
    assert names(state) == {
        "read_network", "read_cli", "inspect_evidence", "load_skill", "return_result"
    }
    tools = {
        t["function"]["name"]: t["function"]["parameters"] for t in scoping_native_tools(state)
    }
    assert tools["read_network"]["properties"]["device"]["enum"] == ["CE"]
    assert tools["read_network"]["properties"]["operation"]["enum"] == ["READ_IP_ROUTE"]
    assert "kind" not in tools["return_result"]["properties"]
    exhausted = ScopingToolAvailability(state.device_operations, network_reads_available=False)
    assert names(exhausted) == {"return_result"}


def test_action_rechecks_device_operation_pair_and_stale_availability():
    state = ScopingToolAvailability({
        "CE": frozenset({"READ_IP_ROUTE"}), "ISP": frozenset({"READ_LLDP"})
    })
    args = {"device": "CE", "operation": "READ_IP_ROUTE", "purpose": "inspect path"}
    assert scoping_native_action("read_network", args, state).kind == "READ_NETWORK"
    with pytest.raises(ValueError, match="supported"):
        scoping_native_action("read_network", {**args, "device": "ISP"}, state)
    with pytest.raises(ValueError, match="authorized"):
        scoping_native_action("read_network", {**args, "device": "OTHER"}, state)
    with pytest.raises(ValueError, match="unavailable"):
        scoping_native_action("read_network", args, ScopingToolAvailability({}))
    with pytest.raises(ValueError, match="kind"):
        scoping_native_action("read_network", {**args, "kind": "READ_CLI"}, state)


def test_evidence_and_return_keep_existing_contract_validation():
    state = ScopingToolAvailability({}, evidence_available=True)
    action = scoping_native_action(
        "inspect_evidence", {"request": {"operation": "list_observations"}}, state
    )
    assert action.request.root.operation == "list_observations"
    with pytest.raises(ValidationError):
        scoping_native_action("return_result", {"answered": True}, state)
    result = scoping_native_action("return_result", {"unresolved": ["unknown path"]}, state)
    assert result.kind == "RETURN_RESULT"


def test_structural_tools_follow_view_and_budget_availability():
    state = ScopingToolAvailability({}, evidence_available=True, relations_available=True, path_available=True)
    assert names(state) >= {"list_relations", "get_relation", "reconstruct_path"}
    schemas = {t["function"]["name"]: t["function"]["parameters"] for t in scoping_native_tools(state)}
    assert "relation_ref" in schemas["get_relation"]["required"]
    assert "path_goal" in schemas["reconstruct_path"]["properties"]
    assert "operation" not in schemas["list_relations"]["properties"]
    for unavailable in (
        ScopingToolAvailability({}, evidence_available=True),
        ScopingToolAvailability({}, relations_available=True, path_available=True),
    ):
        assert not names(unavailable) & {"list_relations", "get_relation", "reconstruct_path"}
        with pytest.raises(ValueError, match="unavailable"):
            scoping_native_action("reconstruct_path", {}, unavailable)
    assert names(ScopingToolAvailability({}, evidence_available=True, path_available=True)) >= {"reconstruct_path"}
    assert "list_relations" not in names(ScopingToolAvailability({}, evidence_available=True, path_available=True))


def test_structural_tools_use_existing_evidence_contract():
    state = ScopingToolAvailability({}, evidence_available=True, relations_available=True, path_available=True)
    for name, args in (
        ("list_relations", {"device": "CE", "cursor": "next"}),
        ("get_relation", {"relation_ref": "rel:1"}),
        ("reconstruct_path", {}),
    ):
        action = scoping_native_action(name, args, state)
        assert action.kind == "INSPECT_EVIDENCE"
        assert action.request.operation == name
    goal = {"kind": "TOPOLOGICAL", "start": {"object_type": "DEVICE", "identity": {"device": "CE"}},
            "target": {"object_type": "DEVICE", "identity": {"device": "ISP"}}, "max_hops": 3}
    path = scoping_native_action("reconstruct_path", {"path_goal": goal}, state)
    assert path.request.root.path_goal.max_hops == 3
    with pytest.raises(ValidationError):
        scoping_native_action("get_relation", {}, state)
    with pytest.raises(ValidationError):
        scoping_native_action("reconstruct_path", {"path_goal": {"kind": "TOPOLOGICAL"}}, state)
    with pytest.raises(ValueError, match="operation"):
        scoping_native_action("list_relations", {"operation": "reconstruct_path"}, state)
