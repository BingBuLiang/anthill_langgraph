"""Test observed (not counterfactual) PoS/Wink archive measurements."""

import json

from scripts.summarize_pos_wink import main, summarize


def archive():
    events = []

    def add(kind, **data):
        events.append(dict(kind=kind, **data))

    for actor, role in (("S", "scoping"), ("G", "general"), ("V", "verifier")):
        add("agent_created", actor=actor, role=f"diagnosis.{role}", task_id="task")

    add("invoked", actor="S", turn="s")
    add("invoked", actor="G", turn="g", pos_wink={"h": 0, "window_kind": "early",
        "trigger": "repeat", "candidate": True, "attempted": True,
        "priority_reason": "OPEN_REQUEST"})
    add("response", actor="G", turn="g", pos_wink_suppression="STALE_BEFORE_RENDER")
    add("response", actor="V", turn="g", pos_wink_delivered=True)
    add("action", actor="G", turn="g", name="record_evidence", outcome="EXECUTED",
        result={"status": "UNCHANGED"})
    add("action", actor="G", turn="g", name="record_evidence", outcome="EXECUTED",
        result={"status": "UNCHANGED"})
    add("action", actor="G", turn="g", name="read_cli", outcome="REJECTED", result={})
    add("action", actor="G", turn="g", name="read_cli", outcome="EXECUTED",
        result={"_redelivered": "false"})
    add("action", actor="G", turn="g", name="read_observation", outcome="FAILED", result={})
    add("invoked", actor="V", turn="before")
    add("response", actor="V", turn="before")
    add("invoked", actor="V", turn="a", pos_wink={"h": None, "trigger": "short_repeat",
        "candidate": True, "attempted": True, "scope": "private"})
    add("provider_request", payload={"actor": "V", "turn": "a"},
        repetition_feedback={"investigation_guidance": "private input"})
    add("response", actor="V", turn="a", pos_wink_delivered=True)
    add("invoked", actor="V", turn="b")
    add("response", actor="V", turn="b")
    for turn in ("before", "a", "b"):
        add("action", actor="V", turn=turn, name="read_observation", outcome="EXECUTED",
            result={"_redelivered": True, "observation_id": "O1", "stream": "stdout",
                    "_archive_digest": "version", "start_byte": 1, "end_byte": 2,
                    "text": "private raw"})
    add("action", actor="V", turn="b", name="report", outcome="ACCEPTED")
    return {"diagnosis_trace": events, "rendered_answer": "private answer"}


def test_rollup_keeps_zero_score_and_counts_only_real_response_delivery():
    result = summarize(archive())
    assert result["total"]["calls"] == 5
    assert result["total"]["pos_scored"] == 1
    assert result["total"]["delivered"] == 1
    assert result["total"]["reread"] == {"numerator": 3, "denominator": 3,
        "missing_boolean": 3, "failed": 1, "rejected": 1}
    assert result["total"]["unchanged_evidence_actions"] == 2
    assert result["total"]["unchanged_evidence_batches"] == 1
    assert result["total"]["all_unchanged_evidence_batches"] == 0
    assert result["by_role"]["scoping"]["wink_metadata_missing"] == 1
    assert result["by_role"]["gda"]["windows"] == {"early": 1}
    assert result["by_role"]["gda"]["dispatch_suppressed"] == {"STALE_BEFORE_RENDER": 1}
    assert result["by_role"]["gda"]["priority_reasons"] == {"OPEN_REQUEST": 1}
    assert result["by_actor"]["V"]["role"] == "hva"
    [followup] = result["after_delivery"]
    assert followup["truncated"]
    assert [t["global_call"] for t in followup["observations"]] == [4, 5]
    assert followup["observations"][1]["matched_reference_reads"] == 1
    assert followup["observations"][1]["accepted_reports"] == 1
    assert "private" not in json.dumps(result)


def test_cli_reads_directory_main_json_without_writing(tmp_path, capsys):
    root = tmp_path / "run"
    root.mkdir()
    source = root / "run.json"
    source.write_text(json.dumps(archive()), encoding="utf-8")
    before = source.read_bytes()
    main([str(root), str(source)])
    reports = json.loads(capsys.readouterr().out)
    assert [r["run"] for r in reports] == ["run", "run"]
    assert list(root.iterdir()) == [source]
    assert source.read_bytes() == before


def test_read_visibility_uses_verified_wire_and_union():
    def raw(start, end, obs="O", old=False):
        return {"observation_id": obs, "stream": "stdout", "_archive_digest": "version",
                "start_byte": start, "end_byte": end, "_redelivered": old,
                "material_ref": f"window:{obs}:{start}:{end}"}

    def act(turn, ordinal, result):
        return {"kind": "action", "actor": "G", "turn": turn, "ordinal": ordinal,
                "name": "read_observation", "outcome": "EXECUTED", "result": result}

    events = [{"kind": "started", "actor": "G", "role": "diagnosis.general"},
              {"kind": "invoked", "actor": "G", "turn": "seed"}]
    residents, origins, pins = [], [], []
    for i, (start, end) in enumerate([(0, 3), (2, 4), (4, 6)]):
        result = raw(start, end)
        if i == 1:
            events.append(act("seed", i, {"_search_windows": [result]}) | {
                "name": "search_observations",
            })
        else:
            events.append(act("seed", i, result))
        pin = result["material_ref"]
        pins.append(pin)
        residents.append(["O", "stdout", start, end, pin])
        origins.append(["seed", i, pin])

    for turn, valid, receipt in (("good", True, True), ("bad", False, True),
                                 ("missing", True, False)):
        key = {"actor": "G", "turn": turn, "attempt": 2, "wire_sha256": "matching"}
        events.extend([
            {"kind": "invoked", "actor": "G", "turn": turn, "pos_wink": {
                "candidate": True, "attempted": True, "trigger_detail": "mixed", "h": 0,
            }},
            {"kind": "provider_request", "payload": {**key, "presentation": {
                "resident": residents, "origins": origins}}},
            {"kind": "provider_response", "payload": {**key, "actor": "other"}},
            {"kind": "provider_response", "payload": {**key, "attempt": 2 if valid else 1}},
        ])
        if receipt:
            events.append({"kind": "material_delivered", "actor": "G", "turn": turn,
                           "raw_spans": pins, "origins": origins})
        for i, result in enumerate([raw(0, 6, old=True), raw(4, 8, old=True),
                                    raw(8, 9, old=True), raw(0, 2, old=True) | {
                                        "_archive_digest": "changed"}]):
            events.append(act(turn, i, result))
        events.append({"kind": "action", "actor": "G", "turn": turn, "name": "read_cli",
                       "outcome": "EXECUTED", "result": {"cli_status": "EMPTY_OUTPUT"}})
    out = summarize({"diagnosis_trace": events})["total"]
    assert out["reread_visibility"] == {"full": 1, "partial": 1, "absent": 1, "unknown": 9}
    assert out["reread"]["numerator"] == 12
    assert out["empty_output_actions"] == out["mixed_empty_output_batches"] == 3
    assert out["trigger_details"]["candidate"] == {"mixed": 3}
    assert "matching" not in json.dumps(out)
    assert summarize({"diagnosis_trace": []})["total"]["reread_visibility"] == {
        "full": 0, "partial": 0, "absent": 0, "unknown": 0,
    }



def test_followup_stops_before_same_actor_returns_to_original_task():
    events = [
        {"kind": "started", "actor": "V", "role": "diagnosis.verifier", "task_id": "old"},
        {"kind": "invoked", "actor": "V", "turn": "a"},
        {"kind": "response", "actor": "V", "turn": "a", "pos_wink_delivered": True},
        {"kind": "agent_created", "actor": "V", "role": "diagnosis.verifier", "task_id": "new"},
        {"kind": "invoked", "actor": "V", "turn": "b"},
        {"kind": "agent_created", "actor": "V", "role": "diagnosis.verifier", "task_id": "old"},
        {"kind": "invoked", "actor": "V", "turn": "c"},
        {"kind": "response", "actor": "V", "turn": "c"},
    ]
    [episode] = summarize({"diagnosis_trace": events})["after_delivery"]
    assert episode["truncated"]
    assert [r["global_call"] for r in episode["observations"]] == [1]


def test_duplicate_response_and_invocation_do_not_manufacture_delivery_or_reads():
    events = [
        {"kind": "invoked", "actor": "A", "turn": "1"},
        {"kind": "invoked", "actor": "A", "turn": "1"},
        {"kind": "response", "actor": "A", "turn": "1"},
        {"kind": "response", "actor": "A", "turn": "1", "pos_wink_delivered": True},
        {"kind": "action", "actor": "A", "turn": "1", "name": "read_cli",
         "outcome": "EXECUTED", "result": {"_redelivered": True}},
    ]
    out = summarize({"diagnosis_trace": events})["total"]
    assert out["reread"]["numerator"] == 1
    assert out["reread_visibility"]["unknown"] == 1
    assert out["delivered"] == 0
    assert out["ambiguous_invocation_rows"] == 2
