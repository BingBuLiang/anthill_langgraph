"""Public diagnosis parameter and admission feedback through offline SDK requests."""

import json

from test_runtime_evaluation import CASE, WAIT, diagnose, stored_pin

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_partial_report_positions(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "paths.db")
    wires = []
    partial = {"kind": "PARTIAL", "summary": "Finding", "unresolved": ["Cause"]}

    def respond(ctx):
        if len(wires) != 1:
            return [WAIT]
        return [("save_diagnosis", {**partial, "reports": reports}) for reports in (
            {"hyp:a@1": [123], "hyp:b@1": [False]},
            {"hyp:a@1": ["m:ok", None, False]},
            {'secret"]\n': [123], "secret" * 90: [123]},
            {"hyp:b@1": ["m:unknown"]},
            {f"secret-{i}": [False] for i in range(12)},
        )] + [("save_diagnosis", {"kind": "CONCLUDE", "reports": [True]})]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    rows = [json.loads(m["content"]) for m in wires[1]["messages"] if m["role"] == "tool"]
    paths = [[item["field_path"] for item in row["detail"]] for row in rows]
    assert paths[0] == ['reports["hyp:a@1"][0]', 'reports["hyp:b@1"][0]']
    assert paths[1] == ['reports["hyp:a@1"][1]', 'reports["hyp:a@1"][2]']
    assert paths[2] == ["reports[entry 1][0]", "reports[entry 2][0]"]
    assert paths[3] == ['reports["hyp:b@1"][0]']
    assert rows[3]["reason_code"] == "RCA_REPORT_NOT_CITED_OR_DELIVERED"
    assert len(set(paths[4])) == 8 and "reports[0]" in paths[5]
    assert not any(t in str(rows) for t in ("secret", "<field>", "none_required"))
    with store.transaction(write=False) as tx:
        assert not tx.saved_result(CASE, "R1")


async def test_partial_basis_and_sdk_schema(tmp_path, monkeypatch):
    from test_runtime_evaluation import RECORD_SAMPLE, append_observation, proposal

    store = SQLiteDomainStore(tmp_path / "basis.db")
    wires = []
    partial = {"kind": "PARTIAL", "summary": "Closed", "unresolved": ["Why"]}

    def respond(ctx):
        if len(wires) == 1:
            append_observation(store)
            return [RECORD_SAMPLE]
        if len(wires) == 2:
            conclude = proposal("hyp:unknown@1", ["m:unknown"])
            conclude[1]["locations"][0]["sources"] = ["span:old"]
            return [("save_diagnosis", a) for a in (
                {"kind": "PARTIAL"}, partial, {**partial, "sources": ["span:old"]},
                {**partial, "sources": ["claim:unknown@1"]}, {**partial, "sources": ["E1"]},
                {"kind": "ABSTAIN", "reason": "Missing material"},
            )] + [conclude]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    schema = next(t["function"]["parameters"] for t in wires[1]["tools"]
                  if t["function"]["name"] == "save_diagnosis")
    for props in (schema["properties"], schema["$defs"]["Location"]["properties"]):
        desc = props["sources"]["description"]
        assert "span" not in desc.lower() and "Evidence" in desc and "Claim" in desc
    rows = [json.loads(m["content"]) for m in wires[2]["messages"] if m["role"] == "tool"]
    missing, rejected, span, claim, saved, abstain, location = rows[-7:]
    assert {e["field"] for e in missing["result"]["errors"]} == {"summary", "unresolved", "sources"}
    assert rejected["reason_code"] == "PARTIAL_SUBSTANTIVE_BASIS_REQUIRED"
    for row in (missing, rejected):
        hint = next(e["guidance"] for e in row["result"]["errors"] if e["field"] == "sources")
        assert all(s in hint for s in ("Evidence", "Claim", "reports", "version", "No Result"))
    assert all(row["outcome"] == "REJECTED" for row in (span, claim, location))
    assert location["detail"][0]["field_path"] == "locations[0].sources[0]"
    assert [saved["result"], abstain["result"]] == ["R1", "R2"]
    with store.transaction(write=False) as tx:
        assert not tx.saved_result(CASE, "R3")


async def test_partial_report_and_claim_admission(tmp_path, monkeypatch):
    from collections import Counter

    from test_hva_runtime import hypotheses, request
    from test_runtime_evaluation import HVA, RECORD_SAMPLE, append_observation, inconclusive

    store = SQLiteDomainStore(tmp_path / "reports.db")
    counts, refs, wires = Counter(), {}, []
    partial = {"kind": "PARTIAL", "summary": "Closed", "unresolved": ["Cause"]}

    def respond(ctx):
        role = ctx["capability"]
        counts[role] += 1
        n = counts[role]
        feedback = ctx["projection"]["feedback"]
        if role == HVA:
            if n == 1:
                return [RECORD_SAMPLE]
            if n == 2:
                return [("record_claims", {"claims": [{"statement": "Closed", "sources": ["E1"]}]})]
            if n == 3:
                refs["claim"] = feedback[0]["result"]["claims"][0]
                return [("report", {"request_id": "Q1", "references": [refs["claim"]], "coverage": "PARTIAL",
                                    "verdict": "PROVISIONAL", "reason": "Closed state"}), WAIT]
            return [inconclusive("Q2", "Insufficient information"), WAIT]
        if n == 1:
            append_observation(store)
            return [hypotheses(1)]
        if n == 2:
            refs["target"] = feedback[0]["result"]["hypotheses"][0]
            return [request("H1", "Check"), WAIT]
        target = refs["target"]
        if n == 3:
            refs["report"] = ctx["events"][0]["message"]["message_id"]
            return [("save_diagnosis", {**partial, "reports": {target: [refs["report"]]}}),
                    ("save_diagnosis", {**partial, "sources": [refs["claim"]]}),
                    ("save_diagnosis", {**partial, "reports": {target: [refs["report"], "m:unknown"]}}),
                    request("H1", "Reassess"), WAIT]
        if n == 4:
            assert [r["result"] for r in feedback[:2]] == ["R1", "R2"]
            assert feedback[2]["detail"][0]["field_path"] == f'reports["{target}"][1]'
            empty = ctx["events"][0]["message"]["message_id"]
            from anthill.host import results

            claim = stored_pin(store, refs["claim"])
            delivered = results.material_delivered
            monkeypatch.setattr(results, "material_delivered",
                                lambda *args: delivered(*args) - {claim})
            return [("save_diagnosis", {**partial, "reports": {target: [empty]}}),
                    ("save_diagnosis", {**partial, "sources": [refs["claim"]]}),
                    ("revise_hypothesis", {"ref": target, "mechanism": "Changed mechanism"})]
        if n == 5:
            assert feedback[0]["reason_code"] == "PARTIAL_SUBSTANTIVE_BASIS_REQUIRED"
            assert feedback[1]["reason_code"] == "CLAIM_VERSION_NOT_CURRENT_OR_DELIVERED"
            assert feedback[2]["result"]["current"] != target
            return [("save_diagnosis", {**partial, "summary": "Rechecked",
                                        "reports": {target: [refs["report"]]}})]
        if n == 6:
            assert feedback[0]["reason_code"] == "RCA_REPORT_TARGET_MISMATCH"
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert counts["diagnosis.general"] >= 6
    with store.transaction(write=False) as tx:
        assert not tx.saved_result(CASE, "R3")


async def test_expired_evidence_cannot_support_partial(tmp_path, monkeypatch):
    from test_runtime_evaluation import RECORD_SAMPLE, append_observation

    from anthill.evidence import anchors

    store = SQLiteDomainStore(tmp_path / "expired.db")
    wires = []

    def respond(ctx):
        if len(wires) == 1:
            append_observation(store)
            return [RECORD_SAMPLE]
        if len(wires) == 2:
            assert "E1" in ctx["projection"]["material_refs"]
            monkeypatch.setattr(anchors, "observation_fresh", lambda *a: False)
            return [("save_diagnosis", {"kind": "PARTIAL", "summary": "Closed", "sources": ["E1"],
                                        "unresolved": ["Cause"]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    row = json.loads([m["content"] for m in wires[2]["messages"] if m["role"] == "tool"][-1])
    assert row["outcome"] == "REJECTED" and row["reason_code"] == "EVIDENCE_OBSERVATION_EXPIRED"
    with store.transaction(write=False) as tx:
        assert not tx.saved_result(CASE, "R1")
