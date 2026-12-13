"""Replay the archived Scoping decisions and a controlled alternative after a denied read."""

import json
from argparse import Namespace
from pathlib import Path

import pytest

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from test_p3_s5_verification import working_windows


@pytest.mark.parametrize("recover", [False, True], ids=["recorded", "wider-read"])
async def test_scoping_recovery_replay(tmp_path, monkeypatch, recover):
    root = Path(__file__).resolve().parents[2]
    archive = root / ".anthill/ctbench/20261212-125220-Q37"
    if not (archive / "state.sqlite3").is_file():
        pytest.skip("Local Q37 SDK and SQLite archive required")
    monkeypatch.syspath_prepend(str(root / "scripts"))
    from ctbench_p2_inputs import sdk_record, user_payload
    from run_p3_stabilization_replay import controlled_response, replay

    run = tmp_path / "replay"
    first = sdk_record(archive, 1, "request")["body"]
    limits = user_payload(first)["remaining_resources"]
    original = json.loads((archive / f"{archive.name}.json").read_bytes())
    quotas = original["termination"]["verification_budget_limits"]
    # Use a complete configuration that was actually captured later in this same archive.
    [full] = [
        json.loads(call["function"]["arguments"])
        for call in sdk_record(archive, 25, "response")["body"]["choices"][0]["message"][
            "tool_calls"
        ]
        if call["function"]["name"] == "observe"
    ]

    unknown = "The address presented to the upstream return lookup is unknown."

    async def continuation(request, sequence, trace):
        wire = json.loads(request.content)
        if sequence == 16:
            actions = [
                (
                    "observe",
                    {
                        "device": full["device"],
                        "command": full["command"],
                        "purpose": "Inspect configured routing dependencies.",
                    },
                )
            ]
        elif sequence == 17:
            windows = [
                w
                for w in working_windows(user_payload(wire), full["command"])
                if w["device"] == full["device"]
            ]
            assert windows and windows[0]["text"].strip()
            assert windows[0]["capture_complete"] and not windows[0].get("truncated")
            end = 0
            for window in windows:
                assert window["start_byte"] == end
                end = window["end_byte"]
            assert end == windows[0]["captured_bytes"]
            actions = [
                (
                    "handoff",
                    {
                        "handoff_readiness": "PARTIAL",
                        "unresolved_premises": [
                            {
                                "premise": unknown,
                                "impact_on_diagnosis": "A different address could select a different route.",
                            }
                        ],
                        "limitations": ["No flow capture establishes forwarding."],
                    },
                )
            ]
        else:
            assert sequence == 18 and wire["messages"][0]["content"].startswith(
                "# General Diagnosis Agent"
            )
            actions = [("respond", {"decision": "abstain", "summary": "End of offline replay."})]
        return controlled_response(request, actions, sequence)

    result = await replay(
        Namespace(
            archive=archive,
            run_dir=run,
            capture_root=root / "CTBench_question/37",
            model=first["model"],
            quotas={BudgetResource(key): value for key, value in quotas.items()},
            disable_query_reuse=False,
            no_case_deadline=True,
            scoping_limits=ScopingLimits(
                max_calls=limits["LLM_CALL"] if recover else 21,
                max_reads=limits["NETWORK_READ"],
                max_accesses=limits["EVIDENCE_ACCESS"],
                max_raw_bytes=limits["MODEL_RAW_BYTES"],
                seconds=limits["seconds"],
                wide_topology=True,
            ),
            stop_after=15 if recover else 21,
            continuation_transport=continuation if recover else None,
        )
    )

    def wire(i):
        return json.loads((run / f"{i:04d}-request.json").read_bytes())

    def outcomes(i):
        return [json.loads(m["content"]) for m in wire(i)["messages"][-3:-1] if m["role"] == "tool"]

    shared = AgentRoleRegistry.from_package().get("diagnosis.scoping").instructions
    assert wire(16)["messages"][0]["content"].startswith(shared)
    assert "investigation_feedback" not in user_payload(wire(2))
    denial = outcomes(16)[-1]["feedback"]
    assert denial["code"] == "COMMAND_FAMILY_DENIED"
    assert denial["device"] == full["device"] and full["command"] in denial["allowed_commands"]
    assert full["command"] in denial["reason"]
    assert result.diagnostic_decision == "abstain"
    [scope] = [e["payload"] for e in result.diagnosis_trace if e["kind"] == "scoping_result"]
    if recover:
        assert outcomes(17)[-1]["read_reused"] is False
        assert unknown in str(user_payload(wire(18))["context_pack"]["initial_handoff"])
        assert scope["handoff_mode"] == "AUTONOMOUS_RETURN"
        assert scope["physical_reads"] == 19
    else:
        assert scope["handoff_mode"] == "HOST_ASSISTED_RETURN"
        assert scope["return_trigger"] == "MODEL_BUDGET" and scope["physical_reads"] == 20
        for i in range(18, 21):
            assert [row["read_reused"] for row in outcomes(i)] == [True, True]
            assert "observe" in {tool["function"]["name"] for tool in wire(i)["tools"]}
        assert [tool["function"]["name"] for tool in wire(21)["tools"]] == ["handoff"]


async def test_discovery_uses_device_catalog_and_hands_off_conditional_dependency(
    tmp_path, monkeypatch
):
    """No private archive required. A rejected query does not trigger a physical fallback."""
    import test_r1_multihop_integration as lab
    import test_runtime_p01 as runtime
    from gda_fixtures import sdk_feedback
    from anthill.contracts.network import READ_CLI

    command = "display current-configuration"
    monkeypatch.setattr(lab, "COMMAND", command)
    config = "interface Vlanif20\n traffic-filter inbound acl 3100\n#\nreturn"
    environment = lab._environment({lab.SEED: config})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: environment)
    dependency = "Vlanif20 references inbound ACL 3100."
    premise = "Which rule applies to the service flow is unknown."
    turn = 0

    def provider(messages, payload):
        nonlocal turn
        turn += 1
        if turn == 1:
            return runtime.tools_reply(
                "observe",
                {
                    "device": lab.SEED,
                    "command": command + " | include acl",
                    "purpose": "Locate policy references.",
                },
                (
                    "observe",
                    {
                        "device": lab.SEED,
                        "command": "display acl | include permit",
                        "purpose": "Identify policy entries.",
                    },
                ),
            )
        if turn == 2:
            first, second = sdk_feedback(messages).values()
            assert first["feedback"]["allowed_commands"] == [command]
            assert command in first["feedback"]["reason"]
            assert "display acl" not in second["feedback"]["reason"]
            assert not working_windows(payload, command)
            return runtime.tools_reply(
                "observe",
                {
                    "device": lab.SEED,
                    "command": command,
                    "purpose": "Inspect the interface binding.",
                },
            )
        if turn == 3:
            [window] = working_windows(payload, command)
            assert "traffic-filter inbound acl 3100" in window["text"]
            return runtime.tools_reply(
                "handoff",
                {
                    "handoff_readiness": "PARTIAL",
                    "functional_dependencies": [
                        {
                            "statement": dependency,
                            "epistemic_status": "OBSERVED",
                            "source_refs": [window["evidence_ref"]],
                        }
                    ],
                    "unresolved_premises": [
                        {
                            "premise": premise,
                            "impact_on_diagnosis": "The configured reference alone cannot establish forwarding.",
                        }
                    ],
                },
            )
        assert turn == 4
        handoff = payload["context_pack"]["initial_handoff"]
        assert dependency in str(handoff) and premise in str(handoff)
        return runtime.tools_reply("respond", {"decision": "abstain", "summary": premise})

    dispatch, errors = lab._checked_wire(provider, tmp_path)
    result, _ = await runtime.run_case(
        tmp_path,
        monkeypatch,
        dispatch,
        operations={READ_CLI},
        devices=(lab.SEED,),
        question="Service access from SEED_CLIENT fails.",
        scoping_limits=ScopingLimits(max_reads=3, max_calls=6, case_reserve=()),
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain"
    assert len(runtime.events(result, "scoping_read")) == 1


@pytest.mark.parametrize("submit", [True, False])
async def test_text_reply_preserves_investigation_until_last_budgeted_call(tmp_path, monkeypatch, submit):
    root = Path(__file__).resolve().parents[2]
    archive = root / ".anthill/ctbench/20261212-203233-Q1"
    if not (archive / "state.sqlite3").is_file():
        pytest.skip("Local Q1 SDK and SQLite archive required")
    monkeypatch.syspath_prepend(str(root / "scripts"))
    from ctbench_p2_inputs import sdk_record, user_payload
    from run_p3_stabilization_replay import controlled_response, replay
    from native_tool_fixture import scoping_handoff

    original = sdk_record(archive, 6, "response")["body"]
    report = original["choices"][0]["message"]["content"]
    assert report and not original["choices"][0]["message"].get("tool_calls")
    seen = []

    async def continuation(request, sequence, trace):
        wire = json.loads(request.content)
        payload = user_payload(wire)
        seen.append(sequence)
        assert all(m.get("content") != report for m in wire["messages"])
        if sequence == 7:
            menu = {t["function"]["name"] for t in wire["tools"]}
            if submit:
                assert {"observe", "handoff"} <= menu and "termination" not in payload
            else:
                assert menu == {"handoff"} and payload["termination"]["trigger"] == "MODEL_BUDGET"
            assert payload["context_pack"]["materials"]
            if not submit:
                import httpx
                return httpx.Response(200, json=original)
            actions = [("handoff", scoping_handoff(("Is forwarding established?", "Not verified.")))]
        else:
            assert sequence == 8 and wire["messages"][0]["content"].startswith("# General Diagnosis Agent")
            context = payload["context_pack"]
            assert bool(context.get("initial_handoff")) == submit
            topology = context["topology"]
            assert 0 < len(context["scoping_result"]["topology_refs"]) <= 16
            assert topology["omitted_edges"] >= 63
            assert len(topology["edges"]) == 2
            assert all(edge["relation_type"] == "VRRP_INSTANCE_ON_INTERFACE" for edge in topology["edges"])
            for node in topology["nodes"]:
                obj = node["object"]
                assert obj["object_type"] == "DEVICE" or "Vlanif120" in obj["identity"].values()
            actions = [("respond", {"decision": "abstain", "summary": "End of offline replay."})]
        return controlled_response(request, actions, sequence)

    result = await replay(Namespace(
        archive=archive, run_dir=tmp_path / "replay", stop_after=6,
        model=sdk_record(archive, 1, "request")["body"]["model"],
        disable_query_reuse=False, no_case_deadline=True, continuation_transport=continuation,
        scoping_limits=ScopingLimits(max_calls=24 if submit else 7, max_reads=None, max_raw_bytes=None,
                                     max_accesses=None, seconds=None, wide_topology=True),
    ))
    assert seen == [7, 8]
    [scope] = [e["payload"] for e in result.diagnosis_trace if e["kind"] == "scoping_result"]
    assert scope["model_calls"] == 7 and scope["physical_reads"] == 8
    assert scope["handoff_mode"] == ("AUTONOMOUS_RETURN" if submit else "HOST_FORCED_STOP")
    assert scope["stop_reason"] == ("SUBMITTED" if submit else "TOOL_CALL_REQUIRED")
