"""Keep the P2 experiment inputs, authority and model boundaries reproducible."""

import importlib
from hashlib import sha256
from pathlib import Path
from subprocess import check_output
from types import SimpleNamespace

import httpx
import pytest


@pytest.fixture
def acceptance(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    return importlib.import_module("run_p2_cognitive_acceptance")


@pytest.fixture
def private_inputs(acceptance, monkeypatch):
    provenance = importlib.import_module("ctbench_p2_inputs")
    if not (provenance.ARCHIVE / "state.sqlite3").is_file() or not (
        provenance.ROOT / provenance.HISTORICAL_RUN.parent / "state.sqlite3"
    ).is_file():
        pytest.skip("Private Run03 and REPORT archives are required for the replay")

    def network_disabled(**kwargs):
        raise AssertionError("Free acceptance attempted real HTTP")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", network_disabled)
    return provenance


@pytest.mark.parametrize(("phase", "branch", "verdict", "prompt"), [
    ("ca1", "recorded", "UNDETERMINED", "baseline"),
    ("ca2", "recorded", "PROVISIONAL", "baseline"),
    ("ca2", "unresolved", "UNDETERMINED", "baseline"),
    ("ca3", "recorded", "UNDETERMINED", "baseline"),
    ("ca3", "recorded", "UNDETERMINED", "revised"),
])
async def test_frozen_pipeline(
    acceptance, private_inputs, tmp_path, phase, branch, verdict, prompt,
):
    directory = tmp_path / phase
    audit = await acceptance.run(phase, branch, directory, gda_prompt=prompt)
    assert audit["status"] == "ABSTAINED"
    assert audit["input_sha256"] == acceptance.FROZEN_INPUTS
    assert audit["paid"] == {} and audit["reserve_usd"] == "0"
    assert audit["observations"] == 8
    assert audit["first_h_round"] == 1 and audit["first_goal_round"] == 2
    assert all(row["invocation"] and row["response_sha256"] for row in audit["wire"])
    [assignment], [launch], [goal] = audit["assignments"], audit["starts"], audit["goals"]
    assert assignment["assignment_ref"] == launch["assignment_ref"]
    assert assignment["request_ref"] == launch["request_ref"] == goal["request_ref"]
    assert "goal" not in assignment
    assert set(assignment["granted_scope"]["observation_targets"]) == {"CORE_SW_01", "CORE_SW_02"}
    [report], [delivery] = audit["reports"], audit["deliveries"]
    assert report["agent_reported"] and report["assignment_ref"] == launch["assignment_ref"]
    assert report["conclusion"] == delivery["status"] == verdict
    assert report["coverage"] == delivery["coverage"] == "PREMISE_ONLY"
    assert report["execution_outcome"] == delivery["execution_outcome"] == "COMPLETED"
    assert report["report_ref"] == delivery["report_ref"]
    assert len(audit["collaboration_budget"]) == 1
    for actor in ("diagnosis.general:", "assignment:"):
        confirmations = [row for row in audit["confirmed_receipts"]
                         if row["actor"].startswith(actor)]
        assert len(confirmations[0]["receipt_ids"]) == 8
        assert [row["committed_first_delivery_bytes"] for row in confirmations] == [
            16102, *([0] * (len(confirmations) - 1)),
        ]
    gda_receipts = {ref for row in audit["confirmed_receipts"]
                    if row["actor"].startswith("diagnosis.general:") for ref in row["receipt_ids"]}
    hva_receipts = {ref for row in audit["confirmed_receipts"]
                    if row["actor"].startswith("assignment:") for ref in row["receipt_ids"]}
    assert gda_receipts.isdisjoint(hva_receipts)

    if phase == "ca1":
        assert [row["source"] for row in audit["wire"] if row["role"] == "hva"] == [
            "ca1-execution-control",
        ]
        return

    if phase == "ca3":
        assert [row["tools"] for row in audit["wire"] if row["role"] == "hva"] == [
            ["look"], ["report"],
        ]
        assert audit["gda_prompt"] == prompt
        assert audit["ca3_budget"] == {"total": 14, "gda": 8, "hva": 6, "feedback": 2}
        assert audit["gda_calls_before_report"] == 2
        runner = importlib.import_module("run_ctbench")
        # The baseline blob is diagnosis.md at 8e71eeb447d91feb682aa938450cbd8fb22f2398.
        blob = {
            "baseline": "2e2338c9fc8c3c61223eee35471ccbeb3f4bb001",
            "revised": acceptance.REVISED_GDA_BLOB,
        }[prompt]
        instructions = check_output(
            ["git", "cat-file", "blob", blob], cwd=acceptance.ROOT, encoding="utf-8",
        )
        definitions = acceptance.ROOT / "src/anthill/agents/definitions"
        if prompt == "baseline":
            assert "Use `claim`" in instructions
            instructions = (definitions / "diagnosis.md").read_text()
            assert "Use `claim`" not in instructions
        else:
            assert "`hypothesize` and `claim` require separate responses" in instructions
            assert "what would distinguish an alternative" in instructions
        expected = instructions + runner._replay_guidance() + runner.CONCLUDE_GUIDANCE
        assert audit["gda_system_sha256"] == sha256(expected.encode()).hexdigest()
        for row in audit["wire"]:
            wire = private_inputs.sdk_record(directory, row["sdk"], "request")["body"]
            if row["role"] == "gda":
                assert wire["messages"][0]["content"] == expected
                assert "claim" not in {tool["function"]["name"] for tool in wire["tools"]}
            if row["role"] == "hva":
                verifier = definitions / "verifier.md"
                assert wire["messages"][0]["content"] == (
                    verifier.read_text().rstrip() + runner._replay_guidance()
                )
                assert "observe" not in {tool["function"]["name"] for tool in wire["tools"]}
    if phase == "ca2" and branch == "recorded":
        source = audit["source_report"]
        assert source["report_ref"] == private_inputs.SOURCE_REPORT != report["report_ref"]
        assert len(report["basis_refs"]) == 8
        [hva] = [row for row in audit["wire"] if row["role"] == "hva"]
        [(_, submitted)] = private_inputs.tool_calls(
            private_inputs.sdk_record(directory, hva["sdk"], "response")["body"],
        )
        [(_, original)] = private_inputs.tool_calls(
            private_inputs.sdk_record(private_inputs.ARCHIVE, 11, "response")["body"],
        )
        expected = source["delivery"]["rationale"]
        for old, short in zip(original["basis_refs"], submitted["basis_refs"], strict=True):
            assert short.startswith("E") and short[1:].isdigit()
            expected = expected.replace(old[:13] + "…", short)
        assert report["rationale"] == submitted["rationale"] == expected
        assert report["unresolved_conditions"] == source["delivery"]["unresolved"]
    assert all(ref.startswith("span:") for ref in report["basis_refs"])
    after = [row for row in audit["cognition"] if row["revision"] >= 2]
    assert [bool(row["hypotheses"]) for row in after] == [True, False]
    assert after[0]["hypotheses"][0]["evidence_assessment"] is None
    assert not after[1]["claims"]
    assert {row["relation"] for row in after[1]["relations"]} == {"GROUNDS"}
    assert all(row["source"]["ref"].startswith("span:") for row in after[1]["relations"])


async def test_provider_envelope_and_joint_budget(acceptance, tmp_path, monkeypatch):
    transport = acceptance.ExperimentTransport(
        "ca3", "recorded", True, (), {}, None, tmp_path,
    )
    observed = []

    def mock_upstream(**kwargs):
        assert kwargs["retries"] == 0

        def reply(request):
            observed.append(str(request.url))
            return httpx.Response(200, json={"model": "fixture-model", "usage": {}})

        return httpx.MockTransport(reply)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", mock_upstream)
    good = acceptance.BASE_URL + "/chat/completions"
    body = {
        "model": acceptance.MODEL, "temperature": 0, "thinking": {"type": "disabled"},
        "max_tokens": acceptance.MAX_PAID_OUTPUT_TOKENS,
    }
    fixture_request = httpx.Request("POST", good)
    with pytest.raises(ValueError, match="envelope"):
        await transport.forward(httpx.Request("POST", "https://example.org"), body, "gda", 10, {})
    with pytest.raises(ValueError, match="envelope"):
        await transport.forward(fixture_request, body, "gda",
                                acceptance.MAX_PAID_WIRE_BYTES + 1, {})
    async def attempt(role):
        record = {}
        await transport.forward(fixture_request, body, role, acceptance.MAX_PAID_WIRE_BYTES, record)
        assert record["source"] == "provider" and record["model"] == "fixture-model"

    trace = SimpleNamespace(events=[])
    transport.bind_trace(trace)
    for _ in range(6):
        await attempt("gda")
    assert transport.remaining_paid("gda") == 0
    for _ in range(6):
        await attempt("hva")
    trace.events.append({"kind": "verification_report", "payload": {"agent_reported": False}})
    assert transport.remaining_paid("gda") == 0
    trace.events.append({"kind": "verification_report", "payload": {
        "communication_ref": "communication:persisted", "report_ref": "REPORT:persisted",
    }})
    assert transport.remaining_paid("gda") == 2
    await attempt("gda")
    await attempt("gda")
    assert len(observed) == 14 and set(observed) == {good}
    assert transport.reserve == acceptance.CA3Budget().cost_limit
    assert transport.remaining_paid("gda") == transport.remaining_paid("hva") == 0
    with pytest.raises(ValueError, match="envelope"):
        await transport.forward(fixture_request, body, "gda", 10, {})


async def test_ca3_protects_two_gda_wires_after_report(acceptance, private_inputs, tmp_path):
    directory = tmp_path / "feedback-budget"
    budget = acceptance.CA3Budget(total=6, gda=5, hva=2, feedback=2)
    audit = await acceptance.run("ca3", "recorded", directory, ca3_budget=budget)
    assert audit["status"] == "ABSTAINED"
    assert audit["paid"] == {} and audit["mock_calls"] == {"gda": 4, "hva": 2}
    [delivery] = audit["deliveries"]
    wires = [row for row in audit["wire"] if row["role"] == "gda" and row["sdk"] >= delivery["sdk"]]
    assert [row["tools"] for row in wires] == [["revise"], ["respond"]]
    wire = private_inputs.sdk_record(directory, wires[0]["sdk"], "request")["body"]
    payload = private_inputs.user_payload(wire)
    assert payload["remaining_llm_calls"] == 2
    assert payload["execution_phase"] == "INVESTIGATION"
    assert payload["feedback"]["report_ref"] == delivery["report_ref"]


@pytest.mark.parametrize("limits", [
    {"total": 15}, {"gda": 9}, {"hva": 7}, {"feedback": 1}, {"gda": 2}, {"total": 7},
])
def test_ca3_rejects_invalid_limits(acceptance, limits):
    with pytest.raises(ValueError, match="reserve at least two"):
        acceptance.CA3Budget(**limits)


@pytest.mark.parametrize("phase", ["ca1", "ca3"])
def test_live_start_supplies_no_gda_hypothesis_or_goal(acceptance, tmp_path, monkeypatch, phase):
    transport = acceptance.ExperimentTransport(
        phase, "recorded", True, (), {}, None, tmp_path,
    )
    monkeypatch.setattr(transport, "check_first_gda", lambda _: None)
    for round_number in (1, 2):
        transport.turns["gda"] = round_number
        assert transport.controls("gda", {}, set()) == (None, "provider")
    transport.turns["hva"] = 1
    actions, source = transport.controls("hva", {}, {"report"})
    if phase == "ca3":
        assert actions is None and source == "provider"
    else:
        assert actions[0][0] == "report" and source == "ca1-execution-control"


def test_ca2_feedback_is_bound_to_the_fixed_goal(acceptance, tmp_path):
    feedback = SimpleNamespace(
        assignment={"goal": {"question": "Fixed proposition", "purpose": "CONFIRM_MECHANISM",
                             "verification_scope": "PREMISE_ONLY"}},
        prefix=(None, ("verify", {"focus_devices": ["CORE_SW_01"]})),
    )
    transport = acceptance.ExperimentTransport("ca2", "recorded", True, (), {}, feedback, tmp_path)
    payload = {"goal": {"proposition": "Fixed proposition", "purpose": "CONFIRM_MECHANISM",
                        "verification_scope": "PREMISE_ONLY"},
               "exact_targets": [{"device": "CORE_SW_01"}]}
    transport.check_ca2_goal(1, payload)
    with pytest.raises(ValueError, match="original Goal"):
        transport.check_ca2_goal(2, payload)
    payload["goal"]["proposition"] = "Follow-up question"
    with pytest.raises(ValueError, match="original Goal"):
        transport.check_ca2_goal(1, payload)
    transport.ca2_report = {"status": "PROVISIONAL"}
    assert transport.role_call_limit("diagnosis.verifier") == 0
