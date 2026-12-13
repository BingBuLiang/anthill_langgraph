"""Literal search remains useful when raw excerpts are already on the Workbench."""

import json
from hashlib import sha256
from pathlib import Path

import pytest
import test_runtime_p01 as runtime
from gda_fixtures import sdk_feedback
from test_r1_multihop_integration import SEED, TRANSIT, _checked_wire, _environment, _observe

from anthill.workbench.projection import material_ranges
from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource
from anthill.network.reads import READ_CLI

RULE = "to_internet"
FIRST = "scope north\nrule to_internet allow\nmask a\nrule to_internet reject\nscope south\n"
SECOND = "scope backup\nmask b\nrule to_internet backup\n"


def lookup(obs, query):
    return {
        "request": {
            "operation": "search",
            "observation_ids": [obs],
            "stream": "stdout",
            "query": query,
        }
    }


def feedback(messages, payload):
    workbench = payload["context_pack"]
    if "evidence_access_feedback" in workbench:
        return workbench["evidence_access_feedback"]
    for row in sdk_feedback(messages).values():
        if row.get("evidence_access_feedback"):
            return row["evidence_access_feedback"]
    raise AssertionError("Expected actual current evidence feedback")


async def test_search_locations_survive_raw_dedup_and_reuse_existing_restore_wire(
    tmp_path, monkeypatch
):
    other = TRANSIT[0]
    monkeypatch.setattr(
        runtime,
        "LabEnvironment",
        lambda **_: _environment(
            {
                SEED: FIRST,
                other: SECOND,
            }
        ),
    )
    requests = []
    captures = {}

    def provider(messages, payload):
        requests.append((messages, payload))
        turn = len(requests)
        if turn == 1:
            return runtime.tools_reply(*_observe(SEED), _observe(other))
        if turn == 2:
            by_device = {row["device"]: row for row in material_ranges(payload)}
            assert by_device[SEED]["text"] == FIRST and by_device[other]["text"] == SECOND
            captures.update({device: by_device[device]["ref"] for device in by_device})
            return runtime.tools_reply("look", lookup(captures[SEED], RULE))
        if turn == 3:
            result = feedback(messages, payload)
            assert result["operation"] == "search"
            assert result["observation_id"] == captures[SEED]
            assert [hit["restore"]["line"] for hit in result["match_locations"]] == [2, 4]
            for record in result["match_locations"]:
                left, right = record["match_range"]
                assert FIRST.encode()[left:right] == RULE.encode()
                assert record["restore"]["observation_ids"] == [captures[SEED]]
                assert record["restore"]["before"] == record["restore"]["after"] == 1
            assert all("text" not in row for row in result["match_locations"])
            assert not result.get("windows")  # The matching raw bytes are already present.
            return runtime.tools_reply("look", {"request": result["match_locations"][0]["restore"]})
        if turn == 4:
            result = feedback(messages, payload)
            assert result["operation"] == "restore"
            assert result["status"] == "ALREADY_IN_CONTEXT"
            return runtime.tools_reply("look", lookup(captures[other], RULE))
        assert turn == 5
        result = feedback(messages, payload)
        assert result["observation_id"] == captures[other] != captures[SEED]
        [loc] = result["match_locations"]
        assert loc["restore"]["line"] == 3
        left, right = loc["match_range"]
        assert SECOND.encode()[left:right] == RULE.encode()
        return runtime.tools_reply(
            "respond",
            {
                "decision": "abstain",
                "summary": "The two rules were located without establishing causality.",
            },
        )

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await runtime.run_case(
        tmp_path,
        monkeypatch,
        dispatch,
        devices=(SEED, other),
        operations={READ_CLI},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.status == CaseStatus.ABSTAINED and len(requests) == 5
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 2
        _, ledger = tx.budget(result.case_id, "VERIFICATION")
    assert ledger.used[BudgetResource.NETWORK_READ] == 2
    assert ledger.used[BudgetResource.EVIDENCE_ACCESS] == 3
    assert ledger.used[BudgetResource.MODEL_RAW_BYTES] == len((FIRST + SECOND).encode())
    assert RULE not in json.dumps(runtime.events(result, "evidence_access"))


async def test_changed_archive_blocks_location_only_feedback_before_final_http(
    tmp_path, monkeypatch
):
    """A changed file of the same size cannot leak a previously verified locator."""
    from anthill.host.evidence_execution import EvidenceAccess

    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: _environment({SEED: FIRST}))
    requests = []
    corrupted = None
    authorize = EvidenceAccess.authorize_wire

    def tamper_after_first_authorization(access, payload, results):
        nonlocal corrupted
        authorize(access, payload, results)
        current = payload.get("context_pack", {}).get("evidence_access_feedback")
        candidates = [
            current,
            *(row.get("evidence_access_feedback") for row in results),
        ]
        if corrupted is not None:
            return
        locator = next(
            (row for row in candidates if isinstance(row, dict) and row.get("match_locations")),
            None,
        )
        if locator is None:
            return
        state = access.case()
        root = tmp_path / "p01.db.raw_outputs" / sha256(state.case_id.encode()).hexdigest()
        digest = locator["blob_digest"]
        path = root / "sha256" / digest[:2] / digest
        original = path.read_bytes()
        path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        corrupted = locator["observation_id"]

    monkeypatch.setattr(EvidenceAccess, "authorize_wire", tamper_after_first_authorization)

    def provider(messages, payload):
        requests.append(messages)
        if len(requests) == 1:
            return runtime.tools_reply(*_observe(SEED))
        assert len(requests) == 2, "A blocked wire must not reach transport."
        [capture] = material_ranges(payload)
        return runtime.tools_reply("look", lookup(capture["ref"], RULE))

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await runtime.run_case(
        tmp_path,
        monkeypatch,
        dispatch,
        devices=(SEED,),
        operations={READ_CLI},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert corrupted and len(requests) == 2
    assert not result.diagnosis_result
    [blocked] = runtime.events(result, "model_wire_blocked")
    assert blocked["code"] == "RAW_OUTPUT_DIGEST_MISMATCH"
    assert len(runtime.events(result, "diagnosis_read")) == 1
    with store.transaction(write=False) as tx:
        _, ledger = tx.budget(result.case_id, "VERIFICATION")
    assert ledger.used[BudgetResource.LLM_CALL] == 3  # Task interpretation plus two GDA requests.
    assert ledger.used[BudgetResource.NETWORK_READ] == 1
    assert ledger.used[BudgetResource.MODEL_RAW_BYTES] == len(FIRST.encode())


async def test_zero_match_reports_inspected_range_not_network_absence(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: _environment({SEED: FIRST}))
    requests = []

    def provider(messages, payload):
        requests.append(messages)
        if len(requests) == 1:
            return runtime.tools_reply(*_observe(SEED))
        if len(requests) == 2:
            [capture] = material_ranges(payload)
            return runtime.tools_reply(
                "look", lookup(capture["ref"], "rule not-present")
            )
        assert len(requests) == 3
        result = feedback(messages, payload)
        assert result["operation"] == "search" and result["matches"] == []
        assert result["scanned_range"] == [0, len(FIRST.encode())]
        assert "match_locations" not in result
        assert "does not exclude" in result["meaning"]
        return runtime.tools_reply(
            "respond",
            {
                "decision": "abstain",
                "summary": "No literal match was found in that sample.",
            },
        )

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await runtime.run_case(
        tmp_path,
        monkeypatch,
        dispatch,
        devices=(SEED,),
        operations={READ_CLI},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.status == CaseStatus.ABSTAINED and len(requests) == 3
    with store.transaction(write=False) as tx:
        _, ledger = tx.budget(result.case_id, "VERIFICATION")
    assert ledger.used[BudgetResource.NETWORK_READ] == 1
    assert ledger.used[BudgetResource.MODEL_RAW_BYTES] == len(FIRST.encode())


def test_q37_g11_original_queries_locate_verified_lines(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    frozen = root / ".anthill/ctbench/20261210-005347-Q37"
    sdk_path = frozen / "sdk/0019-response.json"
    database = frozen / "state.sqlite3"
    if not sdk_path.is_file() or not database.is_file():
        pytest.skip("Original Q37 G11 archive is not available in this checkout")
    monkeypatch.syspath_prepend(str(root / "scripts"))
    from ctbench_p2_inputs import RecordedMaterialFixture

    sdk_before = sdk_path.read_bytes()
    db_before = sha256(database.read_bytes()).digest()
    case_id = json.loads((frozen / f"{frozen.name}.json").read_text())["case_id"]
    source = RecordedMaterialFixture(database)
    with source.transaction(write=False) as tx:
        case = tx.get(case_id)

    message = json.loads(sdk_before)["body"]["choices"][0]["message"]
    actual = []
    for call in message["tool_calls"]:
        assert call["function"]["name"] == "look"
        search = json.loads(call["function"]["arguments"])["request"]
        [obs] = search["observation_ids"]
        assert search["operation"] == "search"
        row, ref = source.authorized_raw_ref(case, obs, "stdout")
        archive = source.raw_outputs(case_id)
        needle = search["query"].encode()
        page = archive.search(ref.digest, ref.captured_bytes, needle, 0, ref.captured_bytes)
        assert page.next_offset is None
        hits = []
        for (match, _), line in zip(page.windows, page.match_lines, strict=True):
            neighbor_window = archive.read_lines(ref.digest, ref.captured_bytes, line, before=1, after=1)
            assert needle in neighbor_window.data
            hits.append((match, match + len(needle), line))
        actual.append((row.device, page.scanned_until, hits))
    assert actual == [
        ("FW_01", 9245, [(8224, 8235, 333)]),
        ("FW_02", 9258, [(6937, 6947, 299), (7352, 7362, 310)]),
    ]
    assert sdk_path.read_bytes() == sdk_before
    assert sha256(database.read_bytes()).digest() == db_before
