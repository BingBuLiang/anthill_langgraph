"""Compare actual GDA ledgers across alternate acquisition orders of the same snapshot."""

import json
import re

import pytest
from test_active_topology import CORE, GW, ROOT
from test_ca_a_structural_discovery import query, read, run_captures
from test_diagnostic_ledger import handoff
from test_runtime_evaluation import CASE, GDA, WAIT
from test_structural_assertions_k4 import SCOPING, record_nodes

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.feature_detector import detect_features
from anthill.topology.collection import COMMANDS
from anthill.topology.expansion.inputs import CONFIGS


def _canonical(rows, observations):
    """IDs reflect scheduling. Compare the source command and line ranges instead."""
    result = []
    for row in rows:
        item = dict(row)
        del item["item_id"]
        if "observation_refs" in item:
            item["observation_refs"] = sorted(
                (observations[r["observation_id"]], r["line_range"])
                for r in item["observation_refs"]
            )
        result.append(json.dumps(item, ensure_ascii=False, sort_keys=True))
    return sorted(result)


async def _replay(store, monkeypatch, captures, domain, *, explicit):
    devices = sorted(captures)
    commands = {}
    for d in devices:
        configs = CONFIGS.intersection(captures[d])
        if explicit and configs:
            commands[d] = min(configs)
        else:
            commands[d] = next(c for c in captures[d] if c not in CONFIGS)
    steps = [[read(commands[d], d) for d in devices[i : i + 6]] for i in range(0, len(devices), 6)]
    for i in range(0, len(devices), 10):
        nodes = [dict(id=d, type="device") for d in devices[i : i + 10]]
        steps.append(
            [
                record_nodes(
                    ["task:question"], *nodes, basis="unresolved", note="Inspect the replay domain."
                )
            ]
        )
    steps.extend([[query()], [handoff(*sorted(domain))]])

    def respond(ctx):
        return steps.pop(0) if ctx["capability"] == SCOPING and steps else [WAIT]

    _, wires, reads = await run_captures(
        store,
        monkeypatch,
        respond,
        captures,
        root=SCOPING,
        topology_mode="adaptive",
        question="Access from EMPLOYEE_WIFI_CLIENT02 to GoogleWebServer01(114.114.114.114) fails.",
    )
    with store.transaction(write=False) as tx:
        rows = tx.ledger_entries(CASE, "T0")
        obs = {o.observation_id: (o.device, o.command) for o in tx.observations(CASE)}
        events = tx.diagnosis_events(CASE)
        if not explicit:
            assert all(
                "observed_features" not in n.properties for n in tx.topology(CASE).nodes.values()
            )
    assert len(reads) == len(set(reads)) == len(obs) == 240
    configs = {oid for oid, (_, c) in obs.items() if c in CONFIGS}
    scans = [e["observation_id"] for e in events if e["kind"] == "static_features_scanned"]
    assert len(configs) == 24
    selected = {oid for oid in configs if obs[oid][0] in domain}
    assert len(scans) == len(selected) and set(scans) == selected
    assert {r["device"] for r in rows} == domain
    delivered = {
        pin.split(":")[1]
        for e in events
        if e["kind"] == "material_delivered"
        for pin in e.get("raw_spans", ())
        if pin.startswith("window:")
    }
    assert delivered & configs == (configs if explicit else set())
    expected = {
        (d, f)
        for d, commands in captures.items()
        for c, text in commands.items()
        if d in domain and c in CONFIGS
        for f in detect_features(text)
    }
    features = [(r["device"], r["feature"]) for r in rows if r["feature"] and not r.get("question")]
    assert len(features) == len(expected) and set(features) == expected
    assert sum("question" in r for r in rows) == 6
    assert all(r["status"] == "PENDING" and not r["refs"] for r in rows)
    gda = [w["projection"]["diagnostic_ledger"] for w in wires if w["capability"] == GDA]
    assert len(gda) >= 2
    for groups in gda:
        assert {g["device"] for g in groups} == domain
        assert {
            item["item_id"] for group in groups for item in (group, *group.get("features", ()))
        } == {r["item_id"] for r in rows}
    for wire in wires:
        if wire["capability"] != GDA:
            continue
        summary = wire["projection"]["observation_summary"]
        assert set(summary) == set(captures)
        assert {
            r["observation_id"]: (device, r["command"])
            for device, group in summary.items()
            for r in group
        } == obs
        for device, group in summary.items():
            for row in group:
                assert set(row) == {"observation_id", "command", "total_lines"}
                assert row["total_lines"] == len(captures[device][row["command"]].splitlines())
    return _canonical(rows, obs)


@pytest.mark.parametrize("scope", ["path", "all"])
async def test_q37_static_feature_parity(tmp_path, monkeypatch, scope):
    captures = {}
    for device in sorted(ROOT.iterdir()):
        for command in COMMANDS:
            path = device / (command.replace(" ", "_") + ".txt")
            if not path.is_file() or not path.stat().st_size:
                continue
            text = path.read_text()
            if not re.search(r"(?m)^Error:", text):
                captures.setdefault(device.name.upper(), {})[command] = text
    assert len(captures) == 47
    domain = (
        set(captures)
        if scope == "all"
        else {
            "EMPLOYEE_WIFI_CLIENT02",
            "HQ_HR_AP01",
            "AGG_SW_03",
            CORE,
            "FW_02",
            GW,
            "CHINAUNICOM_SW",
            "GOOGLEWEBSERVER01",
        }
    )
    ledgers = []
    for mode in ("background", "explicit"):
        store = SQLiteDomainStore(tmp_path / f"{mode}.db")
        with monkeypatch.context() as patch:
            ledgers.append(
                await _replay(store, patch, captures, domain, explicit=mode == "explicit")
            )
    assert ledgers[0] == ledgers[1]


async def test_background_scan_follows_enrollment_and_preserves_progress(tmp_path, monkeypatch):
    from anthill.topology.pool import content
    from anthill.topology.versions import topology_version

    store = SQLiteDomainStore(tmp_path / "expand.db")
    lldp = "display lldp neighbor brief"
    config = "display current-configuration"
    captures = {
        "LEFT": {lldp: "GE1 120 GE2 RIGHT\n", config: "ospf 1\n"},
        "RIGHT": {lldp: "GE2 120 GE1 LEFT\n", config: "acl 3000\n"},
    }
    steps = iter(
        [
            [read(lldp, d) for d in captures],
            [
                record_nodes(
                    ["task:question"],
                    *(dict(id=d, type="device") for d in captures),
                    basis="unresolved",
                    note="Check the two devices.",
                )
            ],
            [handoff("LEFT")],
        ]
    )
    seen = []

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return next(steps)
        rows = {g["device"]: g for g in ctx["projection"]["diagnostic_ledger"]}
        seen.append(rows)
        if len(seen) == 1:
            assert set(rows) == {"LEFT"}
            [ospf] = rows["LEFT"]["features"]
            assert ospf["feature"] == "OSPF"
            return [
                (
                    "update_ledger",
                    dict(
                        updates=[
                            dict(
                                item_id=ospf["item_id"],
                                status="INVESTIGATING",
                                note="Check adjacency",
                            ),
                            dict(device="RIGHT", status="PENDING"),
                        ]
                    ),
                )
            ]
        return [WAIT]

    _, _, reads = await run_captures(
        store,
        monkeypatch,
        respond,
        captures,
        root=SCOPING,
        topology_mode="adaptive",
        question="LEFT is unreachable.",
    )
    assert len(reads) == len(set(reads)) == 4
    assert len(seen) >= 2
    for rows in seen[1:]:
        [acl] = rows["RIGHT"]["features"]
        assert (acl["feature"], acl["status"]) == ("ACL", "PENDING")
        assert rows["LEFT"]["features"] == [
            dict(seen[0]["LEFT"]["features"][0], status="INVESTIGATING", note="Check adjacency")
        ]
    with store.transaction(write=False) as tx:
        [pin] = tx.tasks(CASE)["T0"]
        assert pin == "topology:node:LEFT@" + topology_version(
            content(tx.topology(CASE).nodes["LEFT"])
        )
        events = tx.diagnosis_events(CASE)
        assert [e["device"] for e in events if e["kind"] == "static_features_scanned"] == [
            "LEFT",
            "RIGHT",
        ]
        assert not any(e["kind"] == "feature_discovered" for e in events)
