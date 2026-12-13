"""Address, state and neighbor facts remain grounded in the exact original source."""

from datetime import UTC, datetime
from hashlib import sha256

import pytest
from test_interaction_c0_native_wire import diagnose, response
from test_k5_b_vrrp_locator import CAPTURES, CORE, INTERFACE, CapturedRead, read, scenario
from test_runtime_evaluation import WAIT

from anthill.network.reads import READ_CLI, ReadRequest
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.network.cli_topology import scoped_linux_cli_rows

BRIEF = "display ip interface brief"
ADDRESS = "10.1.110.253/24"


@pytest.mark.parametrize(("command", "property_name"), [
    (BRIEF, "ip_address"), ("display ip routing-table", "ip_address"), (BRIEF, "admin_state"),
])
async def test_scope_never_promotes_rib_or_unobserved_state_as_interface_fact(
    tmp_path, monkeypatch, command, property_name,
):
    replay = CapturedRead([command])
    steps = []

    async def provider(body, ctx):
        steps.append(ctx)
        n = len(steps)
        feedback = ctx["workbench"]["feedback"]
        if n == 1:
            return response(read(command))
        if n == 2:
            return response(("restore_evidence", {
                "observation_ids": [feedback[0]["result"]["observation_id"]],
            }))
        if n == 3:
            return response(("assert_structure", {"assertions": [{
                "subject": f"{CORE} interface {INTERFACE}",
                "reason": "Interpret this record as an interface property.",
                "attributes": {property_name: ADDRESS if property_name == "ip_address" else "up"},
                "basis_refs": [feedback[0]["result"]["material_ref"]],
            }]}))
        if n == 4:
            [attempt] = feedback[0]["result"]["assertions"]
            if command == BRIEF:
                assert attempt["outcome"] == "WRITTEN", attempt
            else:
                assert attempt["outcome"] == "INSUFFICIENT_BASIS", attempt
        return response(WAIT)

    result, store, _ = await diagnose(
        tmp_path, monkeypatch, replay.environment(), scenario(), provider,
    )
    assert replay.calls == [command] and len(steps) >= 4
    with store.transaction(write=False) as tx:
        topology = tx.topology(result.case_id)
        for node in topology.nodes.values():
            assert property_name not in node.attributes
        if command == BRIEF:
            node, = [n for n in topology.nodes.values() if n.object.identity.get("name") == INTERFACE]
            support, = node.attribute_sources[f"open:{property_name}"]
            assert support.origin == "AGENT_PROPOSED" and support.producer.index == 0
        [source] = tx.observations(result.case_id)
        assert source.raw_output_refs[0].digest == sha256(replay.captures[command]).hexdigest()


def test_recorded_linux_address_and_neighbor_captures_stay_separate():
    chart = CAPTURES / "EMPLOYEE_WIFI_CLIENT02"
    def source(command):
        data = (chart / (command.replace(" ", "_") + ".txt")).read_bytes()
        pin = RawOutputRef(stream="stdout", digest=sha256(data).hexdigest(),
                           captured_bytes=len(data), capture_complete=True)
        request = ReadRequest(case_id="case:scope", request_id="source", device="CLIENT",
                              operation=READ_CLI, args={"command": command})
        row = ObservationRecord(
            request_id="source", observation_id="o:source", case_id="case:scope", device="CLIENT",
            operation=READ_CLI, request=request, status="SUCCEEDED", collected_at=datetime.now(UTC),
            payload={"platform": "linux", "executed_command": command},
        )
        return [(kind, value) for name, kind, value, _ in
                scoped_linux_cli_rows(row, pin, 0, len(data), data) if name == "eth0"]

    address_rows = source("ip addr")
    neighbors = source("ip neigh show dev eth0")
    assert "72:ce:80:99:13:6b" in str(address_rows)
    assert "10.1.110.245/24" in str(address_rows)
    assert {kind for kind, _ in neighbors} == {"reported_neighbor"}
    assert "00:00:5e:00:01:05" in str(neighbors)
    assert "00:00:5e:00:01:05" not in str(address_rows)
