import pytest
from pydantic import ValidationError

from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.contracts.enums import ObjectType
from anthill.contracts.relations import RELATION_SPECS
from anthill.diagnosis.agents.native_tools import compact_schema
from anthill.diagnosis.scoping.native_tools import (
    ScopingToolAvailability,
    scoping_native_action,
    scoping_native_tools,
)
from anthill.network.objects import ObjectSchemaRegistry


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
    compact = compact_schema(source)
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
        "observe", "look", "learn", "handoff",
        "structure_update"
    }
    tools = {
        t["function"]["name"]: t["function"]["parameters"] for t in scoping_native_tools(state)
    }
    assert tools["observe"]["oneOf"][0]["properties"]["device"]["enum"] == ["CE"]
    assert tools["observe"]["oneOf"][0]["properties"]["operation"]["enum"] == ["READ_IP_ROUTE"]
    assert "kind" not in tools["handoff"]["properties"]
    exhausted = ScopingToolAvailability(state.device_operations, network_reads_available=False)
    assert names(exhausted) == {"handoff", "structure_update"}


def test_explore_describes_incomplete_accessible_topology():
    state = ScopingToolAvailability({}, evidence_available=True, relations_available=True)
    tool = next(item["function"] for item in scoping_native_tools(state)
                if item["function"]["name"] == "explore")
    description = tool["description"]
    for mode in (
        "LIST_DEVICES", "FIND_ADDRESS", "GET_NODE", "GET_RELATIONS", "GET_NEIGHBORS", "FIND_PATH",
    ):
        assert mode in description
    assert "not the full authorized network" in description
    assert "Empty results do not prove absence" in description
    assert "multiple candidates" in description


def test_action_rechecks_device_operation_pair_and_stale_availability():
    state = ScopingToolAvailability({
        "CE": frozenset({"READ_IP_ROUTE"}), "ISP": frozenset({"READ_LLDP"})
    })
    args = {"device": "CE", "operation": "READ_IP_ROUTE", "purpose": "inspect path"}
    assert scoping_native_action("observe", args, state).kind == "READ_NETWORK"
    with pytest.raises(ValueError, match="supported"):
        scoping_native_action("observe", {**args, "device": "ISP"}, state)
    with pytest.raises(ValueError, match="authorized"):
        scoping_native_action("observe", {**args, "device": "OTHER"}, state)
    with pytest.raises(ValueError, match="unavailable"):
        scoping_native_action("observe", args, ScopingToolAvailability({}))
    with pytest.raises(ValueError, match="kind"):
        scoping_native_action("observe", {**args, "kind": "READ_CLI"}, state)


def test_evidence_and_return_keep_existing_contract_validation():
    state = ScopingToolAvailability({}, evidence_available=True)
    action = scoping_native_action(
        "look", {"request": {"operation": "search", "observation_ids": ["obs:1"], "query": "vrrp"}},
        state,
    )
    assert action.request.root.operation == "search"
    with pytest.raises((ValueError, ValidationError)):
        scoping_native_action(
            "look", {"request": {"operation": "list_observations"}}, state,
        )
    with pytest.raises(ValidationError):
        scoping_native_action("handoff", {"answered": True}, state)
    result = scoping_native_action("handoff", {"unresolved": ["unknown path"]}, state)
    assert result.kind == "RETURN_RESULT"


def test_topology_wire_exposes_compact_proposals_and_catalog_keys():
    tool = next(item["function"] for item in scoping_native_tools(ScopingToolAvailability({}))
                if item["function"]["name"] == "structure_update")
    schema = tool["parameters"]
    definitions = schema["$defs"]
    assert "basis_refs" in schema["properties"]
    assert not {"revision", "state_epoch", "config_epoch", "candidates"} & schema["properties"].keys()
    identity = definitions["TopologyObjectUpdate"]["properties"]["identity"]["description"]
    catalog = ObjectSchemaRegistry()
    for kind in (ObjectType.DEVICE, ObjectType.INTERFACE, ObjectType.VLAN, ObjectType.VRRP_INSTANCE):
        assert f"{kind.value}: {', '.join(catalog.identity_schema(kind)['required'])}" in identity
    relation = definitions["TopologyRelationUpdate"]["description"]
    assert "VRRP_INSTANCE_ON_INTERFACE: VRRP_INSTANCE -> INTERFACE" in relation
    assert "PHYSICAL_LINK: INTERFACE <-> INTERFACE" in relation
    assert set(definitions["NetworkRelationType"]["enum"]) == {kind.value for kind in RELATION_SPECS}
    assert "CaseLeadProposal" not in definitions and "TopologyNeedProposal" not in definitions
    assert not {"close_leads", "context_need_updates", "leads"} & schema["properties"].keys()
    assert "EvidenceQuote" not in definitions


@pytest.mark.parametrize(("name", "args"), [
    ("record_lead", {"statement": "Check the neighbor.", "basis_refs": ["ev:fixture"]}),
    ("record_unknown", {"kind": "PHYSICAL_ADJACENCY", "question": "Which interface connects it?"}),
])
def test_legacy_scoping_writes_are_unavailable(name, args):
    initial = ScopingToolAvailability({})
    assert name not in names(initial)
    with pytest.raises(ValueError, match="unavailable"):
        scoping_native_action(name, args, initial)


def test_topology_follows_view_and_budget_availability():
    state = ScopingToolAvailability({}, evidence_available=True, relations_available=True)
    assert "explore" in names(state)
    assert not names(state) & {"list_relations", "get_relation", "reconstruct_path"}
    function = next(t["function"] for t in scoping_native_tools(state)
                    if t["function"]["name"] == "explore")
    assert "mode" in function["parameters"]["required"]
    assert "path_query" in function["parameters"]["properties"]
    assert "operation" not in function["parameters"]["properties"]
    for unavailable in (
        ScopingToolAvailability({}, evidence_available=True),
        ScopingToolAvailability({}, relations_available=True),
    ):
        assert "explore" not in names(unavailable)
        with pytest.raises(ValueError, match="unavailable"):
            scoping_native_action("explore", {}, unavailable)


def test_topology_query_uses_shared_evidence_access():
    state = ScopingToolAvailability({}, evidence_available=True, relations_available=True)
    for args in (
        {"mode": "GET_RELATIONS", "device": "CE", "cursor": "next"},
        {"mode": "GET_RELATION_DETAIL", "relation_ref": "rel:1"},
    ):
        action = scoping_native_action("explore", args, state)
        assert action.kind == "INSPECT_EVIDENCE"
        assert action.request.operation == "query_topology"
    goal = {"kind": "TOPOLOGICAL", "start": {"object_type": "DEVICE", "identity": {"device": "CE"}},
            "target": {"object_type": "DEVICE", "identity": {"device": "ISP"}}, "max_hops": 3}
    path = scoping_native_action("explore", {"mode": "FIND_PATH", "path_query": goal}, state)
    assert path.request.root.path_query.max_hops == 3
    with pytest.raises(ModelCallFailed):
        scoping_native_action("explore", {"mode": "GET_RELATION_DETAIL"}, state)
    with pytest.raises(ModelCallFailed):
        scoping_native_action("explore", {"mode": "FIND_PATH", "path_query": {"kind": "TOPOLOGICAL"}}, state)
    with pytest.raises(ModelCallFailed) as failure:
        scoping_native_action("explore", {"operation": "reconstruct_path"}, state)
    assert failure.value.code == "HOST_BOUND_FIELD"
    assert failure.value.detail[0]["field_path"] == "operation"
