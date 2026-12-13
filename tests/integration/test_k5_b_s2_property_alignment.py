"""K5-B T2/T5: authentic Retest inputs on production native HTTP, plus one scoped control."""

from native_tool_fixture import scoping_handoff
import json
from hashlib import sha256
from types import SimpleNamespace

import httpx
import openai
import pytest
from test_structural_assertions_k4 import (
    CORE,
    OFFLINE_ORIGIN,
    Q37,
    QUOTAS,
    RIB,
    ROOT,
    FrozenCapture,
    ReplayOnly,
    ScriptedProvider,
    assert_committed_reads,
    collect_windows,
    locus,
    native_aggregate,
    observe,
    receipt,
    synthetic_body,
)

from anthill.case.orchestration import structural_assertions
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment

ARCHIVE = ROOT / ".anthill/ctbench/k5-a-retest-live-20261209"
CLIENT = "EMPLOYEE_WIFI_CLIENT02"
BRIEF = "display ip interface brief"
VRRP = "display vrrp verbose"
NEIGHBOR = "ip neigh show dev eth0"
ADDRESS = "10.1.110.253/24"
LOCAL_V4 = "10.1.110.245/24"
LOCAL_V6 = "fe80::70ce:80ff:fe99:136b/64"
OTHER_MAC = "00:00:5e:00:01:05"
CASE_DIGEST_01 = "4609393a1fd7529f5cb58a45ed6e2faa6777c2057bffe48c8ffd62532ec670ba"
CASE_DIGEST_03 = "53af95ccf71e8124f4ba51411e757c43c53fab0e7c832d5070c6451f68bc0d4d"
CAPTURE = {
    (CORE, BRIEF): FrozenCapture(
        ARCHIVE / "run-03",
        CASE_DIGEST_03,
        "b960349d8fddace8e8be38db03398f0ef751e4316083349401c84b8207776151",
        "4d201ff0a6d872c78cbef84ab14a90d4ecf79bdafb3ede2609c222d69b935426",
        1353,
    ),
    (CORE, RIB): FrozenCapture(
        ARCHIVE / "run-01",
        CASE_DIGEST_01,
        "6e741df163c0b378c6e19389f8d0a871b38881745a25209e968abc3683203a7c",
        "687a828f574987f9946e551da06a92612c245848a6ccbafa27e9e76ea986cde0",
        6428,
    ),
    (CORE, VRRP): FrozenCapture(
        ARCHIVE / "run-01",
        CASE_DIGEST_01,
        "677cda915ce62910eebe08b6ceef72667931dc725f7a3a715c3601031054f823",
        "03b407c4e9961bb98b0305a42d23775ffebc292f3c91879e074168a4e33bd136",
        2832,
    ),
    (CLIENT, "ip addr"): FrozenCapture(
        ARCHIVE / "run-01",
        CASE_DIGEST_01,
        "ddc875a0d6bbd5aacff0ae4cd8e826d42182a833d999ac99cc472ce73476e1b4",
        "967759fddc9c67483988c09a09a38451293e622d918a0b280eb8b45ca3d8fc22",
        720,
    ),
    (CLIENT, NEIGHBOR): FrozenCapture(
        ARCHIVE / "run-01",
        CASE_DIGEST_01,
        "773823a5d10280e799a082de77ea6d65d494d165f8d3abf0fa2d37153e8ea31c",
        "ea20c95780a5cb4fd8fed8227cb36b571c30e1e18451eb41d3d8e0d30baf3aa0",
        135,
    ),
}
SDK_SHA = {
    (1, 6): "de496502692252cae42584f36b0286153a1d7b06329124a8505f4e1e3e40565f",
    (3, 4): "ee3be92da66ea38ecd717951c44b0094805c168664caca58d72d9e4db25e93c5",
    (3, 5): "8ec0cdcaf0f3a77dde9540ebdce7d863fcecd76408fce09ebfbea0077081ad45",
    (3, 6): "a5c3bc65dedfde789d846695648680cffceedcce2fd48cb771d84f72c58dfea8",
}


def _saved_item(run, round_):
    path = ARCHIVE / f"run-{run:02d}/sdk/{round_:04d}-response.json"
    if not path.is_file():
        pytest.skip(f"Original K5-A-Retest native response missing: {path.relative_to(ROOT)}")
    record = json.loads(path.read_text())
    assert record["body_sha256"] == SDK_SHA[run, round_]
    calls = record["body"]["choices"][0]["message"]["tool_calls"]
    [function] = [c["function"] for c in calls if c["function"]["name"] == "structure_update"]
    return json.loads(function["arguments"])["assertions"][2]


def _item(subject, key, value, cite):
    return {
        "subject": subject,
        "attributes": {key: value},
        "basis_refs": [cite],
    }


def _finish():
    return [("handoff", scoping_handoff(("Forwarding remains unproven.", "Configuration does not prove packet forwarding.")))]


def _result(wire, turn, expected, sent):
    decoded, tool = native_aggregate(wire, expected_id=f"k4-scoping-{turn}-0")
    assert decoded == {"assertions": sent}
    assert [(r["outcome"], r.get("code")) for r in tool["results"]] == expected
    for r in tool["results"]:
        if r["outcome"] == "ALREADY_EXISTS":
            assert r["assurance"] == "DETERMINISTIC"
            assert r["basis_indices"] == [0] and r["refs"] and "changes" not in r
    return tool["results"]


async def _run(tmp_path, monkeypatch, envelopes, reply, turns):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from run_ctbench import _diagnose

    provider = ScriptedProvider(reply)
    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kw: sdk(
            **kw,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
        ),
    )
    replay = ReplayOnly(
        question=37,
        devices=[p.name for p in Q37.iterdir() if p.is_dir()],
        envelopes=envelopes,
    )
    store = SQLiteDomainStore(tmp_path / "k5-b-s2.sqlite3")
    result = await _diagnose(
        SimpleNamespace(model="fixture"),
        CTBenchCase.load(Q37.parent / "q37_full_question_information.json"),
        store,
        {
            "OPENAI_API_KEY": "offline-k5-b-s2-fixture-model-key",
            "OPENAI_BASE_URL": OFFLINE_ORIGIN,
            "ANTHILL_DEEPSEEK_THINKING": "false",
        },
        CTBenchEnvironment.from_captures(replay, 37, Q37),
        "case:ctbench-q37:k5-b-s2-",
        quotas=QUOTAS,
        scoping_only=True,
    )
    provider.require_transport_evidence(result)
    assert provider.turns == {"scoping": turns}
    assert replay.calls == list(envelopes)
    assert_committed_reads(result, store, replay)
    with store.transaction(write=False) as tx:
        assert not any(
            row["kind"] == "scoping_structural_assertion_committed"
            for row in tx.diagnosis_events(result.case_id)
        )
        return tx.topology(result.case_id)


def _existing():
    return "ALREADY_EXISTS", None


def _insufficient(reason):
    return "INSUFFICIENT_BASIS", "STRUCTURAL_" + reason


@pytest.mark.parametrize("historical_round", (4, 5, 6))
async def test_retest03_exact_address_attribute_and_scoped_negatives(
    tmp_path, monkeypatch, historical_round
):
    original = _saved_item(3, historical_round)
    subject = locus(CORE, "interface", "Vlanif110")
    assert original["subject"] == {"device": CORE, "type": "interface", "name": "Vlanif110"}
    original.pop("kind")
    original["subject"] = subject
    assert original["attributes"] == {
        "ip_address": ADDRESS,
        "physical_state": "up",
        "protocol_state": "up",
    }
    observed = [(CORE, BRIEF)]
    if historical_round == 4:
        observed.append((CLIENT, "ip addr"))
    if historical_round == 6:
        observed.extend(((CORE, RIB), (CORE, VRRP)))
    historical_match = []
    if historical_round == 6:
        original_commit = structural_assertions.commit_structural_assertion

        def enforce_old_epoch(session, item, *, access, item_index, **kw):
            if item_index != 1:
                return original_commit(session, item, access=access, item_index=item_index, **kw)
            assert access.confirmed_stdout_receipt(item.basis_refs[0]) is not None
            # Emulate the citing epoch advancing after dispatch, only at the actual
            # structural transaction boundary. Neither receipts nor old bytes are mutated.
            with monkeypatch.context() as patch:
                patch.setattr(
                    access,
                    "epochs",
                    access.epochs.model_copy(
                        update={"state_epoch": "state:k5-b-s2-newer"},
                    ),
                )
                outcome = original_commit(session, item, access=access, item_index=item_index, **kw)
            historical_match.append(outcome["code"])
            return outcome

        monkeypatch.setattr(structural_assertions, "commit_structural_assertion", enforce_old_epoch)
    collected = {}
    pending = []
    outcomes = []

    def reply(role, turn, wire):
        assert role == "scoping"
        collect_windows(wire, collected)
        if turn == 1:
            return [observe(*key) for key in observed]
        if turn == 2:
            row = collected[(CORE, BRIEF, 0)]
            assert row["end_byte"] == 1353
            assert sha256(row["text"].encode()).hexdigest() == CAPTURE[CORE, BRIEF].stdout_digest
            brief = receipt(collected, CORE, BRIEF)
            assert [brief] != original["basis_refs"]
            pending.append({**original, "basis_refs": [brief]})
            outcomes.append(_existing())
            if historical_round == 4:
                pending.extend(
                    (
                        _item(subject, "ip_address", "10.1.110.253/25", brief),
                        _item(locus(CORE, "interface", "Vlanif120"), "ip_address", ADDRESS, brief),
                        _item(
                            subject, "ip_address", ADDRESS, receipt(collected, CLIENT, "ip addr")
                        ),
                    )
                )
                outcomes.extend(
                    map(
                        _insufficient,
                        (
                            "IP_ADDRESS_VALUE_MISMATCH",
                            "IP_ADDRESS_VALUE_MISMATCH",
                            "ATTRIBUTE_OWNER_BASIS",
                        ),
                    )
                )
            elif historical_round == 5:
                pending.extend(
                    (
                        _item(subject, "ip_addresses", [ADDRESS], brief),
                        _item(
                            subject,
                            "ip_address",
                            {"address": ADDRESS, "routing_context": "default"},
                            brief,
                        ),
                        _item(subject, "oper_state", "up", brief),
                    )
                )
                outcomes.extend(
                    map(
                        _insufficient,
                        (
                            "IP_ADDRESS_FIELD_UNCOVERED",
                            "IP_ADDRESS_VALUE_MISMATCH",
                            "INTERFACE_OPER_STATE_UNPROVED",
                        ),
                    )
                )
            else:
                pending.extend(
                    (
                        _item(subject, "ip_address", ADDRESS, brief),
                        _item(subject, "ip_address", ADDRESS, receipt(collected, CORE, RIB)),
                        _item(
                            subject, "ip_address", "10.1.110.254/24", receipt(collected, CORE, VRRP)
                        ),
                    )
                )
                outcomes.extend(
                    (
                        ("SOURCE_NOT_AUTHORIZED", "STRUCTURAL_SOURCE_UNAVAILABLE"),
                        _insufficient("IP_ADDRESS_FIELD_UNCOVERED"),
                        _insufficient("IP_ADDRESS_VALUE_MISMATCH"),
                    )
                )
            return [("structure_update", {"assertions": pending})]
        assert turn == 3
        _result(wire, 2, outcomes, pending)
        return _finish()

    graph = await _run(
        tmp_path, monkeypatch, {key: CAPTURE[key].body() for key in observed}, reply, 3
    )
    [node] = [
        n
        for n in graph.nodes.values()
        if n.object.identity == {"device": CORE, "name": "Vlanif110"}
    ]
    assert node.attributes["reported_ip_prefix"] == ADDRESS
    assert [entry["address"] for entry in node.attributes["ip_addresses"]] == [ADDRESS]
    assert (
        not {"ip_address", "open:ip_address", "oper_state"} & node.attributes.keys()
    )
    assert all(
        entry.origin == "OBSERVATION_DERIVED"
        for entry in node.attribute_sources["reported_ip_prefix"]
    )
    if historical_round == 6:
        assert historical_match == ["STRUCTURAL_SOURCE_UNAVAILABLE"]


async def test_retest01_rib_only_original_does_not_become_an_interface_address(
    tmp_path, monkeypatch
):
    original = _saved_item(1, 6)
    original.pop("kind")
    original["subject"] = locus(CORE, "interface", "Vlanif110")
    assert original["attributes"] == {"ip_address": ADDRESS, "connected_prefix": "10.1.110.0/24"}
    collected = {}
    pending = []

    def reply(role, turn, wire):
        assert role == "scoping"
        collect_windows(wire, collected)
        if turn == 1:
            return [observe(CORE, RIB)]
        if turn == 2:
            rib = receipt(collected, CORE, RIB)
            assert [rib] != original["basis_refs"]
            pending.extend(
                (
                    {**original, "basis_refs": [rib]},
                    _item(
                        locus(CORE, "interface", "Vlanif202"),
                        "reported_route",
                        {
                            "prefix": "0.0.0.0/0",
                            "interface": "Vlanif202",
                            "next_hop": "10.1.200.5",
                        },
                        rib,
                    ),
                )
            )
            return [("structure_update", {"assertions": pending})]
        assert turn == 3
        _result(wire, 2, [_insufficient("IP_ADDRESS_SOURCE_REQUIRED"), _existing()], pending)
        return _finish()

    graph = await _run(tmp_path, monkeypatch, {(CORE, RIB): CAPTURE[CORE, RIB].body()}, reply, 3)
    [node] = [
        n
        for n in graph.nodes.values()
        if n.object.identity == {"device": CORE, "name": "Vlanif110"}
    ]
    assert graph.route_observations(node.id)
    assert (
        not {"ip_address", "ip_addresses", "open:connected_prefix", "reported_ip_prefix"}
        & node.attributes.keys()
    )


async def test_retest01_mac_and_neighbor_sources_stay_separate_and_linux_collection_is_exact(
    tmp_path,
    monkeypatch,
):
    observed = ((CLIENT, "ip addr"), (CLIENT, NEIGHBOR), (CORE, VRRP))
    collected, sent = {}, {}
    eth0 = locus(CLIENT, "interface", "eth0")

    def reply(role, turn, wire):
        assert role == "scoping"
        collect_windows(wire, collected)
        if turn == 1:
            return [observe(*key) for key in observed]
        address, neighbor, vrrp = [receipt(collected, *key) for key in observed]
        if turn == 2:
            sent[2] = [
                _item(eth0, "mac_address", "72CE-8099-136B", address),
                _item(eth0, "mac_address", OTHER_MAC, neighbor),
                _item(
                    eth0,
                    "reported_neighbors",
                    [
                        {"ip": "10.1.110.253", "mac": "38:18:00:11:12:00", "state": "STALE"},
                        {"ip": "10.1.110.254", "mac": OTHER_MAC, "state": "STALE"},
                    ],
                    neighbor,
                ),
                _item(eth0, "admin_state", "up", address),
            ]
        if turn == 3:
            _result(
                wire,
                2,
                [
                    _existing(),
                    _insufficient("INTERFACE_MAC_UNSUPPORTED"),
                    _existing(),
                    _insufficient("ATTRIBUTE_NOT_ESTABLISHED"),
                ],
                sent[2],
            )
            sent[3] = [
                _item(eth0, "ip_addresses", [LOCAL_V4, LOCAL_V6], address),
                _item(eth0, "ip_addresses", [LOCAL_V4], address),
                _item(eth0, "ip_address", LOCAL_V4, address),
                _item(locus(CORE, "interface", "Vlanif110"), "vrrp_state", "master", vrrp),
            ]
        if turn in {2, 3}:
            return [("structure_update", {"assertions": sent[turn]})]
        assert turn == 4
        _result(
            wire,
            3,
            [
                _existing(),
                _insufficient("IP_ADDRESS_VALUE_MISMATCH"),
                _existing(),
                _existing(),
            ],
            sent[3],
        )
        return _finish()

    graph = await _run(
        tmp_path, monkeypatch, {key: CAPTURE[key].body() for key in observed}, reply, 4
    )
    [eth] = [
        n for n in graph.nodes.values() if n.object.identity == {"device": CLIENT, "name": "eth0"}
    ]
    assert {a["address"] for a in eth.attributes["ip_addresses"]} == {LOCAL_V4, LOCAL_V6}
    assert eth.attributes["mac_address"] == "72:ce:80:99:13:6b"
    assert not {"open:admin_state", "admin_state"} & eth.attributes.keys()


async def test_synthetic_existing_vrp_scoped_row_and_admin_down_do_not_expand_semantics(
    tmp_path,
    monkeypatch,
):
    # The authentic capture contains no VPN-qualified address or *down row;
    # this supplement exercises the already supported VRP parser branches.
    text = (
        "Interface IP Address/Mask Physical Protocol VPN\n"
        "Vlanif310 172.20.2.1/24 *down down WAN_TEST\n"
        "Vlanif311 172.20.3.1/24 up down --\n"
    )
    subject = locus(CORE, "interface", "Vlanif310")
    scoped = {"address": "172.20.2.1/24", "family": "IPv4", "routing_context": "WAN_TEST"}
    collected, sent = {}, {}
    unmarked = locus(CORE, "interface", "Vlanif311")

    def reply(role, turn, wire):
        assert role == "scoping"
        collect_windows(wire, collected)
        if turn == 1:
            return [observe(CORE, BRIEF)]
        ref = receipt(collected, CORE, BRIEF)
        if turn == 2:
            sent[2] = [
                _item(subject, "ip_address", scoped, ref),
                _item(subject, "ip_address", {**scoped, "routing_context": "WAN_OTHER"}, ref),
                _item(subject, "ip_addresses", [scoped], ref),
                {
                    "subject": subject,
                    "basis_refs": [ref],
                    "attributes": {
                        "admin_state": "DOWN",
                        "physical_state": "down",
                        "protocol_state": "down",
                    },
                },
            ]
        if turn == 3:
            _result(
                wire,
                2,
                [
                    _existing(),
                    _insufficient("IP_ADDRESS_VALUE_MISMATCH"),
                    _insufficient("IP_ADDRESS_FIELD_UNCOVERED"),
                    _existing(),
                ],
                sent[2],
            )
            sent[3] = [
                _item(subject, "admin_state", "up", ref),
                _item(unmarked, "admin_state", "down", ref),
                _item(unmarked, "physical_state", "up", ref),
                _item(unmarked, "protocol_state", "up", ref),
            ]
        if turn in {2, 3}:
            return [("structure_update", {"assertions": sent[turn]})]
        assert turn == 4
        _result(
            wire,
            3,
            [
                _insufficient("ATTRIBUTE_VALUE_MISMATCH"),
                _insufficient("ATTRIBUTE_NOT_ESTABLISHED"),
                _existing(),
                _insufficient("ATTRIBUTE_VALUE_MISMATCH"),
            ],
            sent[3],
        )
        return _finish()

    envelope = synthetic_body("Core_SW_01", BRIEF, text)
    graph = await _run(tmp_path, monkeypatch, {(CORE, BRIEF): envelope}, reply, 4)
    [node] = [
        n
        for n in graph.nodes.values()
        if n.object.identity == {"device": CORE, "name": "Vlanif310"}
    ]
    assert node.attributes["ip_addresses"] == [{**scoped, "family": "ipv4"}]
    assert node.attributes["physical_marker"] == "administratively_down"
    assert (
        not {"ip_address", "open:ip_address", "open:admin_state", "admin_state"}
        & node.attributes.keys()
    )
