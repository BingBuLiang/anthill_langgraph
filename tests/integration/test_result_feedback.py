"""Public diagnosis parameter and admission feedback through offline SDK requests."""

import json

from test_runtime_evaluation import CASE, WAIT, diagnose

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
