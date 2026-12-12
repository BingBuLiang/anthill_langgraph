"""P4-E4 authorization and handoff through the actual Scoping SDK and SQLite."""
from native_tool_fixture import scoping_handoff
import json
from pathlib import Path
import pytest
import test_runtime_p01 as runtime
from test_runtime_p01 import completion, events, run_case, tools_reply
from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CONFIG_CAPTURE, SCOPED_CONFIG, CTBenchEnvironment
from gda_fixtures import sdk_feedback
DEVICES = ('CORE_SW_01', 'CORE_SW_02')
COMMANDS = (SCOPED_CONFIG, 'display ip interface brief')
CAPTURES = Path(__file__).resolve().parents[2] / 'CTBench_question' / '1'

def replay(monkeypatch):
    physical = []

    class Replay:

        async def request(self, path, payload=None):
            if path.endswith('health'):
                result = {'status': 'ok'}
            elif path.endswith('get_devices_list'):
                result = {'status': 'success', 'question_id': 1, 'devices': list(DEVICES), 'device_count': 2}
            else:
                device, command = (payload['device_name'], payload['command'])
                physical.append((device, command))
                stdout = CAPTURES / device / (command.replace(' ', '_') + '.txt')
                result = {'status': 'success', 'device_name': device, 'command_executed': command, 'result': stdout.read_bytes().decode()}
            return HTTPReply(200, json.dumps(result).encode())
    monkeypatch.setattr(runtime, 'LabEnvironment', lambda **_: CTBenchEnvironment(Replay(), 1, {device: COMMANDS for device in DEVICES}))
    return physical

def view(request):
    wire = json.loads(request.content)
    if 'tools' not in wire:
        return None
    return json.loads(wire['messages'][-1]['content'])

def read(device, command):
    return {'device': device, 'command': command, 'purpose': 'Compare evidence about the reported interface.'}

def endpoint(device):
    return {'object_type': 'INTERFACE', 'identity': {'device': device, 'name': 'Vlanif120'}}

async def exercise(tmp_path, monkeypatch, provider, *, raw_bytes=8000, max_calls=7):
    failures = []

    def guarded(request):
        try:
            return provider(request)
        except Exception as exc:
            failures.append(exc)
            raise
    result = await run_case(tmp_path, monkeypatch, guarded, devices=DEVICES, operations={READ_CLI}, question='The reported VRRP dual-master symptom involves CORE_SW_01 and CORE_SW_02 Vlanif120.', scoping_limits=ScopingLimits(max_calls=max_calls, max_reads=2, max_raw_bytes=raw_bytes, case_reserve=()), scoping_only=True)
    if failures:
        raise failures[0]
    return result

@pytest.mark.parametrize('unsafe_return', [False, True])
async def test_authorized_config_assertions_and_partial_handoff(tmp_path, monkeypatch, unsafe_return):
    """T01/T02/T05/T06/T09/T10. Own receipt, wrong subject and safe partial handoff."""
    replay(monkeypatch)
    rounds = 0
    saved = {}

    def provider(request):
        nonlocal rounds
        payload = view(request)
        if payload is None:
            return completion(content={'goal': {'symptoms': [{'symptom_id': 's1', 'description': 'VRRP dual-master on Vlanif120.', 'object_hints': [*DEVICES, 'Vlanif120']}]}, 'seed_hints': list(DEVICES)})
        rounds += 1
        pack = payload['context_pack']
        if rounds == 1:
            return tools_reply('read_cli', read(DEVICES[0], SCOPED_CONFIG), ('read_cli', read(DEVICES[1], SCOPED_CONFIG)))
        if rounds == 2:
            for window in material_ranges(payload):
                assert window["source_ref"].startswith("receipt:")
                saved[window['device']] = window["source_ref"].removeprefix("receipt:")
            saved['node'] = next((n['id'] for n in pack['topology']['nodes'] if n['object'] == endpoint(DEVICES[0])))
            return tools_reply("structure_update", {"assertions": [{
                "kind": "attribute", "subject": saved["node"], "attributes": {"dhcp_mode": "relay"},
                "basis_refs": ["receipt:" + saved[DEVICES[0]]],
                "reason": "Vlanif120's scoped configuration explicitly says dhcp select relay.",
            }]})
        feedback = sdk_feedback(json.loads(request.content)["messages"])
        if rounds == 3:
            assert feedback["call-0"]["results"][0]["outcome"] == "WRITTEN"
            assert any(n["id"] == saved["node"] and n["attributes"]["open:dhcp_mode"] == "relay"
                       for n in pack["topology"]["nodes"])
            return tools_reply("structure_update", {"assertions": [{
                "kind": "attribute", "subject": saved["node"], "attributes": {"incorrect_source": True},
                "basis_refs": ["receipt:" + saved[DEVICES[1]]],
                "reason": "A different device's local configuration cannot establish this attribute.",
            }]})
        if rounds == 4:
            assert feedback["call-0"]["results"][0]["outcome"] == "INSUFFICIENT_BASIS"
            assert feedback["call-0"]["results"][0]["code"] == "STRUCTURAL_OPEN_REMOTE_SUBJECT_REQUIRED"
            paired = scoping_handoff((
                "The paired rejected item remains uncommitted.", "A rejected assertion cannot support the handoff.",
            ))
            missing = {
                "kind": "attribute", "subject": saved["node"], "attributes": {"uncommitted_field": True},
                "basis_refs": [saved[DEVICES[0]]],
                "reason": "A receipt ID without its public source_ref is not an admissible citation.",
            }
            good = {
                "kind": "attribute", "subject": saved["node"], "attributes": {"dhcp_relay_server": "10.1.50.1"},
                "basis_refs": ["receipt:" + saved[DEVICES[0]]],
                "reason": "The local Vlanif120 configuration explicitly binds the DHCP relay server.",
            }
            if unsafe_return:
                paired = scoping_handoff(readiness="SUFFICIENT", statements=((
                    "The entire paired update was saved.", ("topo:fixture-uncommitted@1",),
                ),))
            return tools_reply("structure_update", {
                "assertions": [missing] if unsafe_return else [good, missing],
            }, ("handoff", paired))
        assert unsafe_return
        if rounds == 5:
            assert feedback["call-0"]["results"][0]["outcome"] == "SOURCE_NOT_AUTHORIZED"
            assert feedback["call-1"]["code"].startswith("SCOPING_HANDOFF_")
            return tools_reply("explore", {"mode": "GET_RELATIONS", "relation_type": "open:missing"})
        assert rounds == 6
        return tools_reply("handoff", scoping_handoff((
            "Uncommitted field.", "Only the independently accepted structure is published.",
        )))
    result, store = await exercise(tmp_path, monkeypatch, provider)
    assert rounds == (6 if unsafe_return else 4), events(result, 'scoping_turn')
    writes = events(result, "scoping_structural_assertion_committed")
    assert len(writes) == (1 if unsafe_return else 2)
    assert result.context_pack.scoping_result.stop_reason == (
        "RETURN_RESULT_ASSISTED" if unsafe_return else "RETURN_RESULT"
    )
    if unsafe_return:
        assert any((row.get("code") or "").startswith("SCOPING_HANDOFF_")
                   for row in events(result, "scoping_tool_result"))
    assert result.context_pack.scoping_result.local_payload.handoff_readiness == "PARTIAL"
    assert result.context_pack.scoping_result.local_payload.unresolved_premises
    with store.transaction(write=False) as tx:
        node = tx.topology(result.case_id).nodes[saved["node"]]
        assert node.attributes["open:dhcp_mode"] == "relay"
        assert "open:uncommitted_field" not in node.attributes
        assert "open:incorrect_source" not in node.attributes
        assert node.attribute_sources["open:dhcp_mode"][0].refs == (
            "receipt:" + saved[DEVICES[0]],
        )
        if unsafe_return:
            assert "open:dhcp_relay_server" not in node.attributes
        else:
            assert node.attributes["open:dhcp_relay_server"] == "10.1.50.1"
            assert node.attribute_sources["open:dhcp_relay_server"][0].refs == (
                "receipt:" + saved[DEVICES[0]],
            )


async def test_initial_free_text_alone_cannot_supply_material(tmp_path, monkeypatch):
    physical = replay(monkeypatch)
    rounds = 0

    def provider(request):
        nonlocal rounds
        payload = view(request)
        if payload is None:
            return completion(content={'goal': {'symptoms': [{'symptom_id': 's1', 'description': 'VRRP dual-master.', 'object_hints': [DEVICES[0]]}, {'symptom_id': 's2', 'description': 'Unexpected interface state.', 'object_hints': [DEVICES[1]]}]}, 'seed_hints': list(DEVICES)})
        rounds += 1
        return tools_reply("handoff", scoping_handoff((
            "Which interface is physically attached?", "No authorized capture establishes the attachment.",
        )))
    result, store = await exercise(tmp_path, monkeypatch, provider, raw_bytes=0)
    assert rounds == 1 and (not physical)
    pack = result.context_pack
    assert pack.scoping_result.outcome == 'BLOCKED' and (not pack.topology.nodes)
    assert pack.scoping_result.local_payload.unresolved_premises[0].premise == "Which interface is physically attached?"
    with store.transaction(write=False) as tx:
        assert not tx.topology(result.case_id).nodes
