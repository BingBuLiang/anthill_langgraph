"""The actual native structural menu rejects invalid envelopes without inventing writes."""

import json
import os
from pathlib import Path
import sqlite3

import pytest

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_ca_a_structural_discovery import run_captures
from test_runtime_evaluation import WAIT
from test_structural_assertions_k4 import (
    archive_raw, assert_items, graph, item, records, restore, structural_case,
)


@pytest.mark.parametrize("count", [0, 5, 7])
async def test_actual_native_validation_feedback_and_parser_reuse(tmp_path, monkeypatch, count):
    store = SQLiteDomainStore(tmp_path / "feedback.db")
    turns = 0

    def respond(context):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [restore(archive_raw(store))]
        if turns == 2:
            p = context["workbench"]["feedback"][0]["result"]["material_ref"]
            return [assert_items(*([item(p)] * count)), assert_items(item(p))]
        return [WAIT]

    await structural_case(store, monkeypatch, respond)
    rejected, accepted = records(store, "assert_structure")
    assert rejected["outcome"] == "REJECTED" and rejected["reason_code"] == "INVALID_ACTION"
    assert rejected.get("result") is None
    assert [d["field_path"] for d in rejected["detail"]] == ["assertions"]
    assert "removals" not in str(rejected["detail"])
    assert accepted["ordinal"] == 1
    assert accepted["result"]["assertions"][0]["outcome"] == "WRITTEN"
    assert len(graph(store).nodes) == 1


@pytest.mark.parametrize("defect", ["lost_schema", "unrecognized_tool", "invented_ref", "old_payload"])
async def test_invalid_native_input_does_not_leak_private_arguments(tmp_path, monkeypatch, defect):
    store = SQLiteDomainStore(tmp_path / "feedback.db")
    turns = 0

    def respond(context):
        nonlocal turns
        turns += 1
        if turns == 1:
            proposals = {
                "lost_schema": ("assert_structure", "not-an-object"),
                "unrecognized_tool": ("structure_update", {"assertions": [item("span:secret")]}),
                "invented_ref": assert_items(item("span:secret")),
                "old_payload": ("assert_structure", {"world": {"private_key": "span:secret"}}),
            }
            return [proposals[defect], WAIT]
        assert "span:secret" not in str(context["workbench"]["feedback"])
        return [WAIT]

    _, wires = await structural_case(store, monkeypatch, respond)
    assert len(wires) >= 2
    assert not graph(store).nodes
    record, = records(store, "structure_update" if defect == "unrecognized_tool" else "assert_structure")
    if defect == "invented_ref":
        assert record["result"]["assertions"][0]["outcome"] == "SOURCE_NOT_AUTHORIZED"
    else:
        assert record["outcome"] == "REJECTED"
    assert "span:secret" not in str(record)

def q1_structure_samples():
    """Read only the specified Q1 SDK actions and the first cited VRRP stdout."""
    trace = os.environ.get("ANTHILL_Q1_STRUCTURE_TRACE")
    if not trace:
        return None
    archive = Path(trace).resolve()
    with sqlite3.connect((archive / "state.sqlite3").as_uri() + "?immutable=1", uri=True) as db:
        turns = db.execute("""
            SELECT e.payload, t.reply FROM diagnosis_events e JOIN model_turns t
              ON e.case_id=t.case_id AND json_extract(e.payload,'$.turn')=t.turn
            WHERE json_extract(e.payload,'$.kind')='action'
              AND json_extract(e.payload,'$.name')='assert_structure'
            ORDER BY e.sequence
        """)
        samples = []
        for event_json, reply_json in turns:
            event, reply = json.loads(event_json), json.loads(reply_json)
            args = json.loads(reply["tool_calls"][event["ordinal"]]["function"]["arguments"])
            samples.append((event["result"], args["assertions"][0]))
        first = samples[0][1]
        first_schema = next(args for result, args in samples
                            if result["assertions"][0].get("code") == "STRUCTURAL_SCHEMA")
        span_json, = db.execute("SELECT payload FROM evidence_spans WHERE span_id=?", (first["basis_refs"][0],)).fetchone()
        span = json.loads(span_json)
        obs_json, = db.execute("SELECT payload FROM observations WHERE observation_id=?", (span["observation_id"],)).fetchone()
        obs = json.loads(obs_json)
    digest = span["blob_digest"]
    [blob] = (archive / "state.sqlite3.raw_outputs").glob(f"*/sha256/{digest[:2]}/{digest}")
    text = blob.read_bytes().decode()
    return obs["device"], text, first, first_schema


async def test_q1_vrrp_replay_schema_and_cited_typed_relation(tmp_path, monkeypatch):
    archive = q1_structure_samples()
    if archive is None:
        device = "EXAMPLE"
        text = "Vlanif120 | Virtual Router 6\n  State : Master\n  Virtual IP : 10.1.120.254\n"
        first = {"subject": device, "relation": "vrrp_instance_on_interface",
                 "target": f"{device}:Vlanif120:VRID6", "reason": "Local binding"}
        first_schema = first | {"relation": "VRRP_INSTANCE_ON_INTERFACE"}
    else:
        device, text, first, first_schema = archive

    store = SQLiteDomainStore(tmp_path / "structure.db")
    turns = 0
    pin, unrelated = None, None

    def respond(ctx):
        nonlocal turns, pin, unrelated
        turns += 1
        if turns == 1:
            return [("read_cli", {"device": device, "command": command, "purpose": "Check local topology."})
                    for command in ("display vrrp verbose", "display interface brief")]
        if turns == 2:
            feedback = ctx["workbench"]["feedback"]
            pin, unrelated = (p["result"]["material_ref"] for p in feedback)
            # Replay the observed malformed relation, remapping only the fresh material reference.
            return [assert_items(first_schema | {"basis_refs": [pin]})]
        if turns == 3:
            return [assert_items(first_schema | {"basis_refs": [pin]})]
        if turns == 4:
            notice = ctx["repetition_feedback"]
            assert notice["tool"] == "assert_structure" and notice["count"] == 2
            assert notice["field_path"] == "assertions[0].relation"
            assert "lowercase" in notice["guidance"]
            assert not graph(store).edges
            # The original lowercase call still has its endpoints in the wrong direction.
            return [assert_items(first | {"basis_refs": [pin]})]
        if turns == 5:
            instance = first["target"]
            corrected = item(pin, instance, relation="vrrp_instance_on_interface",
                             target=f"{device} interface Vlanif120", reason="Cited observed binding.")
            return [assert_items(corrected | {"basis_refs": [unrelated]},
                                 corrected | {"target": f"{device} interface Vlanif121"},
                                 corrected)]
        return [WAIT]

    await run_captures(
        store, monkeypatch, respond, {device: {
            "display vrrp verbose": text,
            "display interface brief": "Local interface Vlanif120 is UP.\n",
        }}, root="diagnosis.scoping", allow_model_raw_output=True,
        question=f"Destination 192.0.2.10 is unreachable from {device}.",
    )
    invalid, repeated, wrong, corrected = (row["result"] for row in records(store, "assert_structure"))
    assert invalid["assertions"][0]["field_path"] == "assertions[0].relation"
    assert "lowercase" in invalid["assertions"][0]["detail"] and "retry_guidance" not in invalid
    assert repeated == invalid
    assert wrong["assertions"][0]["code"] == "STRUCTURAL_RELATION_ENDPOINTS"
    assert [row["code"] for row in corrected["assertions"][:2]] == [
        "STRUCTURAL_VRRP_SOURCE_REQUIRED", "STRUCTURAL_VRRP_INTERFACE_MISMATCH",
    ]
    assert corrected["assertions"][2]["outcome"] == "WRITTEN"
    result = graph(store)
    [edge] = result.edges.values()
    assert edge.relation_type == "VRRP_INSTANCE_ON_INTERFACE"
    assert result.nodes[edge.source].object.identity["vrid"] == "6"
    assert result.nodes[edge.target].object.identity["name"] == "Vlanif120"
    [source] = edge.sources
    assert source.origin == "AGENT_PROPOSED" and source.refs == (pin,)


async def test_vrrp_locator_reports_the_failed_endpoint(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "locator.db")
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [restore(archive_raw(store))]
        if turns == 2:
            pin = ctx["workbench"]["feedback"][0]["result"]["material_ref"]
            return [assert_items(
                item(pin, "EXAMPLE:Vlanif110:VRID5", relation="vrrp_instance_on_interface",
                     target="DEVICE interface Vlanif110"),
                item(pin, "DEVICE EXAMPLE interface Vlanif110"),
            )]
        return [WAIT]

    await structural_case(store, monkeypatch, respond)
    [batch] = records(store, "assert_structure")
    first, second = batch["result"]["assertions"]
    assert first["field_path"] == "assertions[0].target"
    assert first["code"] == "STRUCTURAL_TARGET_UNRESOLVED"
    assert second["field_path"] == "assertions[1].subject"
    assert "without a DEVICE prefix" in second["detail"]
