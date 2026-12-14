"""Directed generic REQUEST disclosure at the actual SDK boundary."""

from collections import Counter

import pytest
from test_runtime_evaluation import CASE, FACT, GDA, WAIT, append_observation, diagnose

from anthill.case import lifecycle
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

DISCOVERY = "diagnosis.scoping"
QUESTION = "Which public record describes the authorized object?"


@pytest.mark.parametrize("scenario", ("valid", "unauthorized", "withheld"))
async def test_directed_request_discloses_only_current_permitted_pins(
    tmp_path, monkeypatch, scenario,
):
    store = SQLiteDomainStore(tmp_path / "directed.db")
    old = lifecycle.runtime_hooks
    pins = []
    turns = Counter()

    def hooks(**kwargs):
        bound = old(**kwargs)
        resolve = bound["resolve"]
        def policy(tx, case, actor, ref):
            if (scenario == "withheld" and pins and ref == pins[0]
                    and tx.instances(case)[actor]["capability"] == DISCOVERY):
                return None
            return resolve(tx, case, actor, ref)
        bound["resolve"] = policy
        return bound

    monkeypatch.setattr(lifecycle, "runtime_hooks", hooks)

    def respond(ctx):
        cap = ctx["capability"]
        turns[cap] += 1
        if cap == GDA:
            if turns[cap] == 1:
                append_observation(store)
                return [("inspect_evidence", {"ref": FACT})]
            if turns[cap] == 2:
                pin, = [v for v in ctx["workbench"]["material_refs"] if v.startswith(FACT + "@")]
                pins.append(pin)
                return [("request", {
                    "receiver": DISCOVERY, "content": QUESTION,
                    "references": ["ev:foreign@1" if scenario == "unauthorized" else pin],
                }), WAIT]
            return [WAIT]
        assert cap == DISCOVERY and ctx["inbound"]
        [incoming] = [e["message"] for e in ctx["events"]]
        if scenario == "withheld":
            assert incoming["body_withheld"] and "content" not in incoming
        else:
            assert incoming["content"] == QUESTION
        assert incoming["receiver"] == ctx["instance_handle"]
        assert ctx["inbound"] == [incoming["message_id"]]
        assert incoming["references"] == ([] if scenario == "withheld" else pins)
        assert incoming.get("references_withheld", False) == (scenario == "withheld")
        assert not ctx["workbench"]["feedback"]
        return [("report", {
            "request_id": incoming["message_id"], "content": "Inspected the authorized record.",
        }), WAIT]

    _, wires = await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(CASE)
        [request] = [r for r in journal if r["kind"] == "action" and r["name"] == "request"]
        if scenario == "unauthorized":
            assert request["reason_code"] == "REFERENCE_DENIED" and turns[DISCOVERY] == 0
            assert "request_id" not in request
        else:
            original = tx.message(CASE, request["request_id"])
            assert original["references"] == pins
            assert original["sender"] == wires[0]["instance_handle"]
            [report] = [e["message"] for ctx in wires for e in ctx["events"]
                        if e.get("message", {}).get("primitive") == "REPORT"]
            assert report["sender"] == original["receiver"]
            assert (report["receiver"], report["request_id"]) == (
                original["sender"], original["message_id"],
            )
        assert not tx.relations(CASE)
