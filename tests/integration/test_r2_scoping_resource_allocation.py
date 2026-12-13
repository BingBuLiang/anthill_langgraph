"""Run the production CTBench defaults against an offline, mixed-size capture set."""

from native_tool_fixture import scoping_handoff
from native_tool_fixture import stored_material
import json
from argparse import Namespace
from pathlib import Path

import httpx
import openai
from test_p3_s5_verification import events, working_windows
from test_r1_multihop_integration import COMMAND, SEED, TRANSIT, _environment, _observe, _task_interpretation
from test_runtime_p01 import tools_reply

from anthill.case.orchestration.dynamic_scoping import DELEGATED_SCOPING_LIMITS
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.ctbench import CTBenchCase


ROOT = Path(__file__).resolve().parents[2]
LARGE = "interface Ethernet1\n" + " description capture content\n" * 1500
SMALL = "Local source is in VLAN 30.\n"
HOPS = (TRANSIT[0], *(f"TRANSIT_{index}" for index in range(1, 8)))


async def test_initial_scoping_bounded_handoff_preserves_small_captures_and_folded_large_archive(
    tmp_path, monkeypatch,
):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from run_ctbench import _diagnose

    env = _environment({SEED: LARGE, **{hop: SMALL for hop in HOPS}})
    scoping = general = 0
    errors = []
    requests = []
    saved = {}
    constructor = openai.AsyncOpenAI

    def provider(request):
        nonlocal scoping, general
        try:
            wire = json.loads(request.content)
            if "tools" not in wire:
                return _task_interpretation()
            requests.append(wire)
            role = wire["messages"][0]["content"].splitlines()[0]
            names = {tool["function"]["name"] for tool in wire["tools"]}
            payload = json.loads(wire["messages"][-1]["content"])
            context = payload["context_pack"]
            windows = working_windows(payload, COMMAND)
            if role == "# Scoping Agent":
                scoping += 1
                remaining = payload["remaining_resources"]
                if scoping == 1:
                    assert {key: remaining[key] for key in ("LLM_CALL", "NETWORK_READ", "MODEL_RAW_BYTES")} == {
                        "LLM_CALL": 8, "NETWORK_READ": None, "MODEL_RAW_BYTES": 24576,
                    }
                    assert json.loads(wire["messages"][1]["content"])["mode"] == "INITIAL_SCOPE"
                    return tools_reply(*_observe(SEED))
                if scoping == 2:
                    assert sum(len(window["text"].encode()) for window in windows) == 24576
                    saved["scoping_receipts"] = {window["source_ref"].removeprefix("receipt:") for window in windows}
                    return tools_reply(*_observe(TRANSIT[0]))
                if 3 <= scoping <= 7:
                    if scoping == 3:
                        assert any(w["device"] == TRANSIT[0] for w in context["materials"])
                        assert remaining["MODEL_RAW_BYTES"] == 0
                    return tools_reply(*_observe(HOPS[scoping - 2]), *(
                        (_observe(HOPS[6]), _observe(HOPS[7])) if scoping == 7 else ()
                    ))
                assert scoping == 8 and remaining["LLM_CALL"] == 1 and names == {"handoff"}
                assert remaining["NETWORK_READ"] is None
                # A closing decision does not turn six resident slices back into
                # one first-delivery preview or grant any missing archive suffix.
                assert {w["source_ref"].removeprefix("receipt:") for w in windows} == saved["scoping_receipts"]
                assert "".join(w["text"] for w in windows) == LARGE[:24576]
                assert remaining["MODEL_RAW_BYTES"] == 0
                return tools_reply("handoff", scoping_handoff(
                    ("Remote forwarding path remains unknown.", "Local captures do not establish the remote path.")
                ))

            general += 1
            if general == 1:
                saved["gda_handoff"] = context["initial_handoff"]
                pieces = [window for window in windows if window["device"] == SEED]
                assert "".join(w["text"] for w in pieces) == LARGE
                large = pieces[0]
                [small] = [window for window in windows if window["device"] == TRANSIT[0]]
                assert len(large["text"].encode()) <= 4096 and small["text"] == SMALL
                assert not saved["scoping_receipts"].intersection(w["source_ref"].removeprefix("receipt:") for w in windows)
                saved["large"] = large
                return tools_reply("look", {"request": {
                    "operation": "restore", "observation_ids": [large["ref"]], "stream": "stdout",
                    "byte_range": [4096, 4360],
                }})
            restored = [w for w in windows if w["device"] == SEED and w["start_byte"] == 4096]
            assert restored and restored[0]["text"].startswith(LARGE[4096:4360])
            return tools_reply("respond", {"decision": "abstain", "summary": "Remote forwarding remains unknown."})
        except Exception as exc:
            errors.append(exc)
            raise

    def client(**kwargs):
        return constructor(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)))

    monkeypatch.setattr(openai, "AsyncOpenAI", client)
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    question = (
        f"Can {SEED} reach the remote service?\n"
        "Route fault output format: node;destination;reason. Fault root causes include: missing route. If multiple, list each.\n"
        "Port fault output format: node;port;reason. Fault root causes include: link down. If multiple, list each."
    )
    result = await _diagnose(
        Namespace(model="fixture"),
        CTBenchCase(1, "scenario:r2-scoping", question, (SEED,)),
        store, {"OPENAI_API_KEY": "offline-fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1"},
        env, "case:r2:",
    )
    (tmp_path / "sdk.json").write_text(json.dumps(requests))
    if errors:
        raise errors[0]
    assert (scoping, general, result.diagnostic_decision) == (8, 2, "abstain")
    [handoff] = events(result, "scoping_result")
    assert handoff["handoff_mode"] == "HOST_ASSISTED_RETURN"
    assert handoff["budget_used"]["NETWORK_READ"] == 9
    assert handoff["budget_used"]["MODEL_RAW_BYTES"] == 24576
    with store.transaction(write=False) as tx:
        assert tx.scoping_results(result.case_id)[0].local_payload is None
    assert saved["gda_handoff"]["payload"]["unresolved_premises"][0]["premise"] == "Remote forwarding path remains unknown."
    assert result.termination["verification_budget_limits"] == {
        "LLM_CALL": 36, "NETWORK_READ": None, "MODEL_RAW_BYTES": None,
        "EVIDENCE_ACCESS": None, "ARCHIVE_SCAN_BYTES": 67108864, "SCOPE_PIVOT": 2,
    }
    [protection] = events(result, "collaboration_budget")[:1]
    assert protection["verification"] == {"LLM_CALL": 2, "MODEL_RAW_BYTES": 24576}
    assert DELEGATED_SCOPING_LIMITS.max_calls == 12 and DELEGATED_SCOPING_LIMITS.max_raw_bytes == 65536
    with store.transaction(write=False) as tx:
        [large] = [row for row in tx.observations(result.case_id) if row.device == SEED]
        [raw] = [item for item in large.raw_output_refs if item.stream == "stdout"]
        assert raw.captured_bytes == len(LARGE.encode()) and raw.capture_complete
        assert store.raw_outputs(result.case_id).read_capture(
            raw.digest, raw.captured_bytes, account=lambda _: None,
        ) == LARGE.encode()
        assert tx.span(result.case_id, stored_material(store, result.case_id)[saved["large"]["evidence_ref"]], include_delivered=True) is not None
