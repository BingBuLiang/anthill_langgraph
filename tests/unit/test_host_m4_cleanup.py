import json
from types import SimpleNamespace

import pytest

from anthill.host.cognition_refs import bind_refs
from anthill.host.exceptions import ModelCallFailed
from anthill.host.history import COGNITION_WRITE_EVENTS, COGNITION_WRITE_TOOLS
from anthill.host.legacy_contract import recovery_progress
from anthill.host.tools import ACTIONS, native_action, require_exposed
from anthill.host.executor import runtime_hooks
from anthill.tools.registry import is_feedback_entry


@pytest.mark.parametrize("name", ["record_claims", "record_hypotheses", "revise_hypothesis"])
def test_old_cognition_names_are_not_execution_aliases(name):
    with pytest.raises(ModelCallFailed):
        require_exposed((name,), COGNITION_WRITE_TOOLS)
    args = {"ref": "H1"}
    assert bind_refs(None, "case", "actor", name, args) is args


def test_real_registry_and_execution_reject_old_names():
    tools = runtime_hooks(roles=SimpleNamespace(ids=lambda: ()), read_gateway=None, epochs={})["tools"]
    current = {"update_claim", "update_hypothesis", "retract_relation"}
    old = {"record_claims", "record_hypotheses", "revise_hypothesis"}
    assert current <= tools.keys()
    assert all(is_feedback_entry(tools[name]) for name in current)
    assert not old & (tools.keys() | ACTIONS.keys())
    for name in old:
        call = {"function": {"name": name, "arguments": "{}"}}
        with pytest.raises(ModelCallFailed) as error:
            native_action(call, tools)
        assert error.value.code == "TOOL_NOT_EXPOSED"
    schemas = json.dumps([entry[0] for entry in tools.values()])
    assert not any(name in schemas for name in old)


def test_historical_name_remains_an_event_not_a_tool():
    assert "record_claims" in COGNITION_WRITE_EVENTS
    assert "record_claims" not in COGNITION_WRITE_TOOLS


@pytest.mark.parametrize("name", sorted(COGNITION_WRITE_TOOLS))
def test_native_progress_depends_on_execution_fact(name):
    event = {"name": name, "outcome": "EXECUTED", "feedback": {"status": "RECORDED"}}
    assert not recovery_progress(event)
    assert recovery_progress({**event, "runtime_facts": {"cognition_changed": True},
                              "feedback": {"status": "FAILED"}})
    assert not recovery_progress({**event, "runtime_facts": {"cognition_changed": False}})
    assert not recovery_progress({**event, "outcome": "REJECTED",
                                  "runtime_facts": {"cognition_changed": True}})
