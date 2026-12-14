"""Q1 public exclusions are still enforced through the actual native result path."""

from collections import Counter

from test_interaction_c0_native_wire import ROOT, diagnose, response

from anthill.ctbench import CTBenchCase
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.reasoning.graph import EpistemicState


async def test_q1_fault_target_exclusions_and_unassessed_candidate(tmp_path, monkeypatch):
    class Network:
        async def request(self, path, payload=None):
            if path == "/ip/health":
                return HTTPReply(200, b'{"status":"ok"}')
            if path.endswith("get_devices_list"):
                return HTTPReply(
                    200, b'{"status":"success","question_id":1,'
                    b'"devices":["CORE_SW_01","CORE_SW_02"],"device_count":2}',
                )
            raise AssertionError("a hypothesis-only test must not dispatch a network read")

    source = CTBenchCase.load(ROOT / "CTBench_question/q1_full_question_information.json")
    assert "CORE_SW_02" in {x.upper() for x in source.excluded_fault_devices}
    environment = CTBenchEnvironment(Network(), 1, {device: ("display vlan",) for device in ("CORE_SW_01", "CORE_SW_02")})
    turns = Counter()
    scopes = []

    async def provider(body, ctx):
        capability = ctx["capability"]
        turns[capability] += 1
        if capability == "diagnosis.scoping":
            return response(("handoff", {
                "receiver": "diagnosis.general", "content": "Review leads.",
            }), ("wait", {}))
        from test_runtime_evaluation import feedback_from_wire
        feedback = feedback_from_wire(ctx, body)
        stage = turns[capability]
        exposed = {row["function"]["name"]: row["function"] for row in body["tools"]}
        assert "record_hypotheses" in exposed and "verify" not in exposed
        candidate = {"mechanism": "A local condition may explain the symptom.",
                     "rationale": "A candidate to test, not a conclusion."}
        if stage in (1, 2, 3):
            if stage > 1:
                [denied] = feedback
                assert denied["outcome"] == "REJECTED"
                rejection = denied["result"]
                assert rejection["status"] == "REJECTED" and rejection["committed"] is False
                assert "hypotheses" not in rejection
                [issue] = rejection["errors"]
                assert issue["field"] == "hypotheses[0].fault_targets[0]"
                assert issue["allowed_fault_targets"] == ["CORE_SW_01"]
                assert issue["code"] and issue["guidance"]
                scopes.append(denied["reason_code"])
            target = ("CORE_SW_01 eth1", "CORE_SW_02", "CORE_SW_01")[stage - 1]
            return response(("record_hypotheses", {
                "hypotheses": [{**candidate, "fault_targets": [target]}],
            }))
        if stage == 4:
            [committed] = feedback
            assert committed["outcome"] == "EXECUTED"
            assert committed["result"]["hypotheses"][0].startswith("hyp:")
            return response(("propose_result", {
                "kind": "ABSTAIN", "reason": "No observed support for a complete mechanism.",
            }))
        [proposal] = feedback
        return response(("finish", {
            "content": "The candidate remains unverified.", "references": [proposal["result"]],
        }))

    result, store, _ = await diagnose(tmp_path, monkeypatch, environment, source, provider)
    assert len(scopes) == 2 and result.status == "ABSTAINED"
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(result.case_id)
        state = EpistemicState.from_events(result.case_id, events)
        [commit] = [e for e in events if e["kind"] == "cognition_committed"]
        [item] = commit["payload"]["hypotheses"]
        candidate = state.hypothesis(item["ref"])
        assert candidate.fault_targets == ("CORE_SW_01",)
        assert candidate.version == 1
