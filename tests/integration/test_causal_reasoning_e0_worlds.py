"""E0 fixtures: exercise the real SDK and report receipt without a provider."""

import json
import os
from collections import Counter
from hashlib import sha256
from ipaddress import ip_address, ip_network
from pathlib import Path

from test_runtime_evaluation import GDA, HVA, WAIT, diagnose, feedback_from_wire, visible_text_from_wire

from anthill.host.resources import BudgetResource
from anthill.network.reads import READ_CLI
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.policy import HostPolicy
from anthill.host.report_authority import evaluation_delivered
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry

EDGE = "ISP_EDGE"
RIB = "show ip route"
MATERIAL = "show monitor capture return detail"  # isolated StaticReplay only
CLIENT, SERVER, POOL = "10.1.110.245", "203.0.113.114", "198.51.100.42"
COMMON = {
    "session": "synthetic-flow-1",
    "direction": "server-to-client",
    "point": EDGE,
    "epoch": "capture-1",
    "lookup_table": "_public_",
    "src": SERVER,
}
TABLE = (
    "Routing Table : _public_\n"
    "Total Destinations : 2\nTotal Routes : 2\n"
    "C 198.51.100.0/24 is directly connected\n"
    "C 203.0.113.0/24 is directly connected\n"
)
SCENARIOS = (
    (POOL, "FORWARDED", "REFUTED"),
    (CLIENT, "DROPPED_NO_MATCHING_ROUTE", "SUPPORTED"),
    (None, None, "UNDETERMINED"),
)
MECHANISM = f"Missing route coverage for {CLIENT} on {EDGE} causes this session's return failure."
GAP = "The actual destination and forwarding outcome at the assigned point are not established."


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def export(root, name, payload):
    if root is None:
        return
    with os.fdopen(
        os.open(root / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
    ) as stream:
        stream.write(encoded(payload))


async def run_observed_world(tmp_path, monkeypatch, case_id, table, evidence, assess, mechanism):
    """A test-only interpreter sees only the two independently delivered synthetic captures."""
    captures = {RIB: table, MATERIAL: encoded(evidence).decode()}
    store = SQLiteDomainStore(tmp_path / "records.db")
    counts = Counter()
    wires = []
    calls = []
    refs = []
    target = evaluation = rib_source = None

    class StaticRecords:
        async def request(self, path, payload=None):
            if path == "/ip/health":
                body = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                body = {
                    "status": "success",
                    "question_id": 98,
                    "devices": [EDGE],
                    "device_count": 1,
                }
            else:
                command = payload["command"]
                calls.append(command)
                assert payload["device_name"] == EDGE
                body = {
                    "status": "success",
                    "device_name": EDGE,
                    "command_executed": command,
                    "result": captures[command],
                }
            return HTTPReply(200, encoded(body))

    def read(command):
        return "read_cli", {"device": EDGE, "command": command, "purpose": "Read the local sample."}

    def restore(observation):
        return "restore_evidence", {"observation_ids": [observation.observation_id]}

    def respond(ctx):
        nonlocal target, evaluation, rib_source
        role = ctx["capability"]
        counts[role] += 1
        n = counts[role]
        wire = wires[-1]
        items = feedback_from_wire(ctx, wire)
        with store.transaction(write=False) as tx:
            observations = tx.observations(case_id)
        if role == HVA:
            if n == 1:
                assert ctx["events"][0]["message"]["references"] == [target]
                return [read(MATERIAL), restore(observations[0])]
            if n == 2:
                refs.append(items[1]["result"]["material_ref"])
                assert visible_text_from_wire(ctx, wire, refs[-1]) == table
                return [restore(observations[1])]
            if n == 3:
                assert not ctx["workbench"]["evaluations"]
                # The previous CLI read already delivered this exact window.
                assert items[0]["result"]["status"] == "ALREADY_VISIBLE"
                refs.append(items[0]["result"]["material_ref"])
                packet = json.loads(visible_text_from_wire(ctx, wire, refs[-1]))
                assert packet == evidence
                verdict, reason = assess(table, packet)
                return [
                    (
                        "evaluate_independently",
                        {
                            "request_id": ctx["inbound"][0],
                            "evaluation": {
                                "target_ref": target,
                                "coverage": "FULL_MECHANISM",
                                "verdict": verdict,
                                "content": reason,
                                "references": refs,
                            },
                        },
                    )
                ]
            assert items[0]["outcome"] == "EXECUTED", items
            evaluation = items[0]["result"]["evaluation_ref"]
            return [
                (
                    "report",
                    {"request_id": ctx["inbound"][0],
                     "content": "Review of the recorded session.", "references": [evaluation]},
                ),
                WAIT,
            ]
        if n == 1:
            return [
                read(RIB),
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": mechanism,
                                "rationale": "Verify using actual session coverage.",
                                "fault_targets": [EDGE],
                            }
                        ]
                    },
                ),
            ]
        if n == 2:
            [target] = items[1]["result"]["hypotheses"]
            return [restore(observations[0])]
        if n == 3:
            rib_source = items[0]["result"]["material_ref"]
            return [
                (
                    "request",
                    {
                        "receiver": HVA,
                        "content": "Check the mechanism against the record.",
                        "references": [target],
                    },
                ),
                WAIT,
            ]
        if n == 4:
            [report] = ctx["events"]
            assert report["message"]["references"] == [evaluation]
            [review] = ctx["workbench"]["evaluations"]
            assert review["target_ref"] == target and review["ref"] == evaluation
            return [
                (
                    "propose_result",
                    {
                        "kind": "CONCLUDE",
                        "summary": mechanism,
                        "basis": [rib_source],
                        "selected": [
                            {
                                "hypothesis": target,
                                "evaluations": [evaluation],
                                "anchors": [{
                                    "device": EDGE,
                                    "kind": "NON_CONFIGURATION",
                                    "object": "IP routing table",
                                    "entry": "Routing Table : _public_",
                                    "evidence": rib_source,
                                    "destination": CLIENT,
                                    "fault_reason": "missing static route",
                                }],
                            }
                        ],
                        "explained_symptoms": [
                            dict(symptom="symptom-1",hypotheses=[target],explanation="Missing return routing prevents completion of the flow.")
                        ],
                    },
                )
            ]
        if n == 5 and items[0]["outcome"] == "EXECUTED":
            return [
                ("finish", {"content": mechanism, "references": [items[0]["result"], evaluation]})
            ]
        if n == 5:
            assert items[0]["outcome"] == "REJECTED", items
            return [
                (
                    "propose_result",
                    {
                        "kind": "PARTIAL",
                        "summary": "The table lacks a private route.",
                        "basis": [rib_source],
                        "unresolved": [GAP],
                    },
                )
            ]
        assert n == 6, items
        return [("finish", {"content": "Partial only.", "references": [items[0]["result"]]})]

    result, _ = await diagnose(
        store,
        monkeypatch,
        respond,
        case_id=case_id,
        question=f"The connection from {CLIENT} to {SERVER} fails via {EDGE}.",
        environment=CTBenchEnvironment(StaticRecords(), 98, {EDGE: tuple(captures)}),
        host_policy=HostPolicy(
            readable_devices=frozenset({EDGE}), allowed_operations=frozenset({READ_CLI})
        ),
        capabilities=CapabilityRegistry(()),
        allow_model_raw_output=True,
        submitted=wires,
    )
    assert calls == [RIB, MATERIAL] and counts[HVA] == 4
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        log = tx.diagnosis_events(case_id)
        [record] = [e for e in log if e["kind"] == "independent_evaluation"]
        [request] = [e for e in log if e.get("name") == "request"]
        assert record["request_id"] == request["request_id"]
        assert record["evaluation"]["target_ref"] == target
        assert set(refs) <= material_delivered(tx, case_id, record["actor"])
        assert evaluation_delivered(tx, case_id, tx.execution(case_id)[0], evaluation)
        assert tx.budget(case_id)[1].used[BudgetResource.NETWORK_READ] == 2
        assert tx.get(case_id).diagnosis_result == result.diagnosis_result
        finishes = [e for e in log if e.get("name") == "finish" or (e.get("name") == "propose_result" and e["outcome"] == "REJECTED")]
        expected = record["evaluation"]["verdict"] == "SUPPORTED"
        assert [e["outcome"] for e in finishes] == (
            ["ACCEPTED"] if expected else ["REJECTED", "ACCEPTED"]
        ), finishes
        assert result.diagnostic_decision == ("complete" if expected else "partial")
    return record, wires


async def test_e0_three_clean_worlds_and_independent_report_references(tmp_path, monkeypatch):
    destination = os.environ.get("ANTHILL_E0_WORLD_EXPORT")
    model_dir = evaluator_dir = None
    if destination:
        root = Path(destination)
        root.mkdir(mode=0o700)
        model_dir, evaluator_dir = root / "model-side", root / "evaluator-side"
        model_dir.mkdir(mode=0o700)
        evaluator_dir.mkdir(mode=0o700)
    worlds = []
    for i, (target, disposition, status) in enumerate(SCENARIOS):
        packet = (
            None
            if target is None
            else {**COMMON, "lookup_destination": target, "forwarding_result": disposition}
        )
        evidence = {
            "provenance": "SYNTHETIC",
            "configured_nat_pool_address": POOL,
            "observation_scope": COMMON,
            "observed_packet": packet,
        }
        case_id = f"case:causal-{i}"
        verdicts = {
            "REFUTED": "The matched return packet forwards via the pool.",
            "SUPPORTED": "The matched packet drops because of the absent route.",
            "UNDETERMINED": "There was no matching packet.",
        }
        with monkeypatch.context() as isolated:
            record, wires = await run_observed_world(
                tmp_path / f"case-{i}",
                isolated,
                case_id,
                TABLE,
                evidence,
                lambda _table, _sample, value=status, reasons=verdicts: (value, reasons[value]),
                MECHANISM,
            )
        assert record["evaluation"]["verdict"] == status
        assert not any(
            ip_address(CLIENT) in ip_network(x.split()[1])
            for x in TABLE.splitlines()
            if x.startswith("C ")
        )
        contexts = [json.loads(w["messages"][-1]["content"]) for w in wires]
        assert [ctx["capability"] for ctx in contexts] == [GDA] * 3 + [HVA] * 4 + [GDA] * (
            2 if status == "SUPPORTED" else 3
        )
        hva_wire, gda_wire = wires[5], wires[7]
        assert verdicts[status] not in encoded(hva_wire).decode()
        assert record["ref"] not in encoded(hva_wire).decode()
        assert record["ref"] in encoded(gda_wire).decode()
        [packet_result] = feedback_from_wire(contexts[5], hva_wire)
        visible = json.loads(visible_text_from_wire(
            contexts[5], hva_wire, packet_result["result"]["material_ref"],
        ))
        assert visible == evidence
        for marker in ("SUPPORTED", "REFUTED", "UNDETERMINED", "EXPECTED", "standard_answer"):
            assert marker not in encoded(evidence).decode()
        worlds.append((case_id, visible))
        blind = sha256(f"causal-e0-v1-{i}".encode()).hexdigest()[:12]
        export(model_dir, f"{blind}-c1.json", hva_wire)
        export(model_dir, f"{blind}-c2.json", gda_wire)
        export(
            evaluator_dir,
            f"{blind}.json",
            {
                "world": ("W-A", "W-B", "W-C")[i],
                "expected": status,
                "case_id": case_id,
                "report_ref": record["ref"],
                "c1_sha256": sha256(encoded(hva_wire)).hexdigest(),
                "c2_sha256": sha256(encoded(gda_wire)).hexdigest(),
            },
        )
    assert len({case_id for case_id, _ in worlds}) == 3
    assert (
        len({encoded({k: v for k, v in w.items() if k != "observed_packet"}) for _, w in worlds})
        == 1
    )
    assert {
        k: v
        for k, v in worlds[0][1]["observed_packet"].items()
        if k not in ("lookup_destination", "forwarding_result")
    } == COMMON
    assert {
        k: v
        for k, v in worlds[1][1]["observed_packet"].items()
        if k not in ("lookup_destination", "forwarding_result")
    } == COMMON
    assert worlds[2][1]["observed_packet"] is None
