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


def test_phase4_observed_combinations_recovery_and_score_updates():
    events = []

    def add(kind, **data):
        events.append(dict(kind=kind, **data))

    full = {"observation_id": "O", "stream": "stdout", "_archive_digest": "V",
            "start_byte": 0, "end_byte": 4, "_slice_digest": "S", "status": "SUCCEEDED"}
    add("agent_created", actor="A", task_id="T", role="diagnosis.verifier")
    for i in range(1, 7):
        turn = str(i)
        sample = "CONFIRMED_IDLE" if i == 2 else "NEW_MATERIAL" if i == 3 else "RESTORED_MATERIAL"
        add("invoked", actor="A", turn=turn, basis={"execution": "x",
            "visible_skills": [["private skill", "sec", "V", None, "secret"]]},
            bindings={"report": "r"}, pos_wink={"scope": "s", "h": None if i == 1 else 0,
                "valid": 8, "round": i, "last_sample": sample, "candidate": i == 3})
        key = {"actor": "A", "turn": turn, "attempt": 1, "wire_sha256": "wire"}
        add("provider_request", payload=key | {"presentation": {"resident": []}})
        add("provider_response", payload=key)
        add("material_delivered", actor="A", turn=turn, raw_spans=[])
        if i < 6:
            add("response", actor="A", turn=turn, pos_wink_delivered=i == 3)
        result = full | ({"raw_delivery": "ALREADY_VISIBLE"} if i in {2, 3} else {
            "_redelivered": True})
        add("action", actor="A", turn=turn, name="read_cli", outcome="EXECUTED", ordinal=0,
            result=result)
        if i != 5:
            add("action", actor="A", turn=turn, name="load_skill", outcome="EXECUTED", ordinal=1,
                result={
                "status": "ALREADY_VISIBLE", "skill_id": "private skill", "skill_version": "V",
                "section_id": "sec", "content_digest": "secret", "version_verified": False,
            })
    report = summarize({"diagnosis_trace": events})
    assert report["total"]["already_visible_without_flag"] == 2
    assert report["total"]["reread"]["numerator"] == 4
    extra = report["offline_observations"]
    assert extra["first_candidates"][0]["global_call"] == 3
    assert extra["first_deliveries"][0]["global_call"] == 3
    assert extra["mixed_skill_read_segments"][0]["calls"] == [1, 2, 3, 4]
    assert extra["repeated_restorations"][0]["calls"] == [1, 4, 5]
    assert extra["score_updates"]["counts"]["no_new_sample"] == 4
    marks = report["after_delivery"][0]["observations"]
    assert [m["mixed_skill_read_batch_recurrence"] for m in marks] == [True, True, False]
    assert "secret" not in json.dumps(report)


def test_phase4_full_window_can_rotate_and_scope_must_not_bridge():
    events = [{"kind": "agent_created", "actor": "A", "task_id": "T",
               "role": "diagnosis.verifier"}]
    for n, scope in enumerate(("old", "old", "other", "old", None), 1):
        t = str(n)
        events += [
            {"kind": "invoked", "actor": "A", "turn": t, "basis": {"execution": "x"},
             "bindings": {"report": "r"}, "pos_wink": {
                 "scope": scope, "round": n, "h": 0, "valid": 8,
                 "last_sample": "CONFIRMED_IDLE", "candidate": True,
             }},
            {"kind": "response", "actor": "different", "turn": t, "pos_wink_delivered": True},
            {"kind": "response", "actor": "A", "turn": t},
        ]
    result = summarize({"diagnosis_trace": events})["offline_observations"]
    assert [row["global_call"] for row in result["first_candidates"]] == [1, 3, 4, 5]
    assert not result["first_deliveries"]
    assert result["score_updates"]["counts"] == {"first_score": 3, "new_sample": 1, "unknown": 1}


def test_phase4_mixed_scope_requires_proof_and_restoration_visits_are_unique():
    events = [{"kind": "started", "actor": "A", "role": "diagnosis.general", "task_id": "t"}]
    skill = dict(skill_id="id", section_id="sec", skill_version="v",
                 reference_version=None, content_digest="digest", status="ALREADY_VISIBLE")
    pin = ["id", "sec", "v", None, "digest"]
    raw = dict(observation_id="O", stream="stdout", _archive_digest="v", _slice_digest="S",
               start_byte=0, end_byte=8, _redelivered=True, status="SUCCEEDED")
    for i in range(1, 8):
        turn = str(i)
        base = dict(actor="A", turn=turn)
        pair = dict(**base, attempt=1, wire_sha256="w")
        events += [
            dict(kind="invoked", **base, pos_wink={"scope": "same"},
                 basis={"execution": "x", "case": 1, "topology": 1 if i < 7 else 2,
                        "visible_skills": [pin] if i != 3 else [pin[:-1] + ["other"]]}),
            dict(kind="provider_request", payload=pair | {"presentation": {"resident": []}}),
            dict(kind="provider_response", payload=pair),
            dict(kind="material_delivered", **base, raw_spans=[]),
            dict(kind="response", **base),
            dict(kind="action", **base, name="load_skill", outcome="EXECUTED",
                 ordinal=0 if i != 4 else None, result=skill | {"truncated": i == 5}),
            dict(kind="action", **base, name="read_cli", outcome="EXECUTED",
                 ordinal=1, result=raw | {"error_code": "ERR" if i == 6 else None}),
        ]
        if i == 1:
            events.append(dict(kind="action", **base, name="read_cli", outcome="EXECUTED",
                               ordinal=2, result=raw))
    report = summarize({"diagnosis_trace": events})["offline_observations"]
    assert [s["calls"] for s in report["mixed_skill_read_segments"]] == [[1], [2], [7]]
    assert {g["global_call"] for g in report["mixed_skill_read_unverified_calls"]} == {3, 4, 5, 6}
    assert all(gap > 0 for group in report["repeated_restorations"]
               for gap in group["gaps_global_calls"])
