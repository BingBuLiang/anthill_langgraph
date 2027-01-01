"""Communication v2 through the native SDK, real SQLite journal and offline replay."""

from collections import Counter

from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import RECORD_SAMPLE, append_observation, stored_pin
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose, inconclusive
from test_structural_assertions_k4 import SCOPING, interface, record_nodes

from anthill.host.history import delivery_receipt, formal_reports
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.tools import recover_cognition


async def test_scoping_report_rejects_delivered_evidence_then_accepts_reason(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "scoping-report.db")
    submitted = []
    turns = Counter()
    reason = "No physical connection could be established."

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        if actor == GDA:
            if n == 1:
                return [("request", {"receiver": "Scoping", "instruction": "Check the link."}), WAIT]
            return [WAIT]
        assert actor == SCOPING and ctx["inbound"] == ["Q1"]
        if n == 1:
            append_observation(store)
            return [RECORD_SAMPLE]
        [feedback] = ctx["projection"]["feedback"]
        reply = {"request_id": "Q1", "reason": reason}
        if n == 2:
            [evidence] = feedback["result"]["evidence_refs"]
            return [("report", {**reply, "references": [evidence]})]
        assert feedback["outcome"] == "REJECTED" and feedback["reason_code"] == "REFERENCE_DENIED"
        [detail] = feedback["detail"]
        assert detail["field_path"] == "references"
        tool = next(t["function"] for t in submitted[-1]["tools"] if t["function"]["name"] == "report")
        schema = tool["parameters"]["properties"]["references"]
        for guidance in (detail["next_step"], schema["description"]):
            assert "topology node or edge IDs" in guidance and "Evidence IDs" in guidance
            assert "omit references" in guidance and "reason" in guidance
        return [("report", reply), WAIT]

    await diagnose(store, monkeypatch, respond, submitted=submitted)
    with store.transaction(write=False) as tx:
        reports = [e["outcome"] for e in tx.diagnosis_events(CASE)
                   if e["kind"] == "action" and e["name"] == "report"]
        assert reports == ["REJECTED", "ACCEPTED"]
        assert not tx.relations(CASE)


async def test_selected_handoff_and_independent_verification_outside_focus(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "focus.db")
    turns = Counter()
    submitted = []
    command = "display interface brief"
    captures = {
        "A": {command: "A connects B. C is also present."},
        "B": {command: "B connects A."},
        "C": {command: "C port down."},
    }

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        view = ctx["projection"]
        feedback = view["feedback"]
        if actor == SCOPING:
            if n == 2:
                return [RECORD_SAMPLE]
            if n == 1:
                return [read(command, "A")]
            if n == 3:
                source = feedback[0]["result"]["evidence_refs"][0]
                return [
                    record_nodes(
                        [source],
                        *(interface(i) for i in "ABC"),
                        relations=[
                            {"source": "A", "target": "B", "relation": "connected_to"},
                        ],
                    )
                ]
            if n == 4:
                assert feedback[0]["result"]["status"] == "UPDATED", feedback
                return [query()]
            if n == 5:
                assert "handoff" not in ctx
                return [("handoff", {"receiver": "GDA", "references": ["A", "B"]})]
            assert ctx["owner"] == "A2" and ctx["inbound"] == ["Q2"]
            return [("report", {"request_id": "Q2", "references": ["C"]}), WAIT]
        assert ctx["owner"] == "A2"
        if n == 1:
            members = [m for c in view["topology"]["components"] for m in c["members"]]
            assert [row["id"] for row in members] == ["A", "B"]
            edges = [n["edge"] for m in members for n in m["neighbors"]["connected_to"]]
            assert edges == ["e1", "e1"]
        if actor == GDA:
            if n == 1:
                return [
                    query(node="C"),
                    (
                        "update_hypothesis",
                        {"hypotheses": [{"mechanism": "An unavailable port blocks the path."}]},
                    ),
                ]
            if n == 2:
                assert feedback[0]["result"]["nodes"][0]["id"] == "C"
                return [
                    ("request", {"receiver": "HVA", "hypothesis": "H1", "targets": ["A", "B"]}),
                    WAIT,
                ]
            if n == 3:
                assert ctx["events"][0]["message"]["primitive"] == "REPORT"
                assert any(row["device"] == "C" for row in view["evidence_index"])
                return [("request", {"receiver": "Scoping", "targets": ["C"]}), WAIT]
            if n == 4:
                assert ctx["events"][0]["message"]["request_id"] == "Q2"
            return [WAIT]
        assert actor == HVA
        if n == 2:
            return [("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]})]
        if n == 1:
            assert view["cognition"]["nodes"][0]["communication_id"] == "H1"
            return [read(command, "C")]
        if n == 3:
            return [
                (
                    "update_claim",
                    {
                        "claims": [
                            {
                                "name": "port",
                                "statement": "C port is down.",
                                "sources": [feedback[0]["result"]["evidence_refs"][0]],
                            }
                        ]
                    },
                )
            ]
        assert n == 4, feedback
        return [
            (
                "report",
                {
                    "request_id": "Q1",
                    "references": ["C1"],
                    "coverage": "PARTIAL",
                    "verdict": "SUPPORTED",
                    "reason": "Observed the state, not the path.",
                },
            ),
            WAIT,
        ]

    _, contexts, reads = await run_captures(
        store,
        monkeypatch,
        respond,
        captures,
        root=SCOPING,
        submitted=submitted,
        allow_model_raw_output=True,
        question="A is unreachable from B.",
    )
    assert reads == [("A", command), ("C", command)]
    menus = {}
    for ctx, body in zip(contexts, submitted, strict=True):
        if ctx["capability"] not in menus:
            menus[ctx["capability"]] = {t["function"]["name"]: t["function"] for t in body["tools"]}
    for menu in menus.values():
        cli = menu["read_cli"]["description"]
        assert "same captured state" in cli and "read_observation" in cli
    general = menus[GDA]
    assert "working explanation" in general["update_hypothesis"]["description"]
    assert "update_claim" not in general and "update_claim" not in menus[SCOPING]
    assert set(menus[HVA]["update_claim"]["parameters"]["$defs"]["ClaimUpdate"]["properties"]) >= {"relations"}
    assert "grounded findings" in menus[HVA]["update_claim"]["description"]
    assert "revise" in general["update_hypothesis"]["description"]
    assert "other possible faults" in general["save_diagnosis"]["description"]
    assert "independent judgment open" in general["request"]["description"]
    for name in ("request", "save_diagnosis"):
        ref = general[name]["parameters"]["properties"]["hypothesis"]["description"]
        assert "update_hypothesis" in ref
        assert "Do not construct" in ref
    request = general["request"]["parameters"]["properties"]
    assert "targets or instruction" in request["receiver"]["description"]
    assert "current, delivered" in request["hypothesis"]["description"]
    assert "never access restrictions" in request["targets"]["description"]
    revision = general["update_hypothesis"]["parameters"]["$defs"]["HypothesisUpdate"]["properties"]["ref"]
    assert revision["pattern"].startswith("^H")
    for menu in menus.values():
        search = menu["search_observations"]
        assert "only to this page" in search["description"]
        assert "next_page" in search["parameters"]["properties"]["page"]["description"]
        for name in {"request", "report"} & menu.keys():
            assert not {"if", "then", "else", "oneOf", "allOf"} & menu[name]["parameters"].keys()
    report = menus[HVA]["report"]["parameters"]["properties"]
    for key in ("coverage", "verdict", "reason"):
        assert "Required for HVA" in report[key]["description"]
    for key in ("coverage", "verdict"):
        assert all(value in report[key]["description"] for value in report[key]["anyOf"][0]["enum"])
    assert "unless the verdict is UNDETERMINED" in report["references"]["description"]
    assert turns[SCOPING] == 6 and turns[GDA] >= 4
    with store.transaction(write=False) as tx:
        assert not tx.relations(CASE) and tx.handoff_count(CASE) == 1
        [report] = formal_reports(tx, CASE)
        [claim] = report["references"]
        [span] = report["claim_basis"][claim]["evidence"]
        assert delivery_receipt(tx, CASE, "A3", span)
        assert delivery_receipt(tx, CASE, "A2", span)


async def test_separate_requests_invalid_reports_and_inform(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "two.db")
    turns = Counter()
    submitted = []
    note = "The upstream interface changed state twice. Its effect on this flow is still unclear."

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        if actor == GDA:
            if n == 1:
                return [
                    (
                        "update_hypothesis",
                        {
                            "hypotheses": [
                                {"mechanism": "First cause."},
                                {"mechanism": "Second cause."},
                            ]
                        },
                    )
                ]
            if n == 2:
                return [("request", {"receiver": HVA, "hypothesis": h}) for h in ("H1", "H2")] + [
                    WAIT
                ]
            return [WAIT]
        assert actor == HVA
        if n == 1:
            assert ctx["inbound"] == ["Q1"]
            prompt = next(m["content"] for m in submitted[-1]["messages"] if m["role"] == "system")
            assert "独立视角" in prompt and "遗漏" in prompt
            assert "主动开展必要的局部横向调查" in prompt and "observed_features" in prompt
            assert "不要求递归开展横向调查" in prompt and "无需主动盘点" in prompt
            assert "必要时调查其他相关设备" in prompt
            assert "`inform`" in prompt and "通知 GDA" in prompt
            assert "无需先确定该异常为根因" in prompt
            _, reply = inconclusive("Q1", "Awaiting data.")
            return [
                ("report", {k: v for k, v in reply.items() if k != missing})
                for missing in ("coverage", "verdict", "reason")
            ] + [("inform", {"receiver": GDA, "note": note})]
        if n == 3:
            assert ctx["inbound"] == ["Q1"]
            assert [row["reason_code"] for row in ctx["projection"]["feedback"][:3]] == [
                "COVERAGE_REQUIRED",
                "VERDICT_REQUIRED",
                "REASON_REQUIRED",
            ]
            return [inconclusive("Q1", "No applicable observation.")]
        assert n == 2 and ctx["inbound"] == ["Q2"]
        return [inconclusive("Q2", "No applicable observation."), WAIT]

    _, wires = await diagnose(store, monkeypatch, respond, submitted=submitted)
    assert any(
        e.get("message", {}).get("primitive") == "INFORM"
        and e["message"]["note"] == note
        for wire in wires
        if wire["capability"] == GDA
        for e in wire["events"]
    )
    with store.transaction(write=False) as tx:
        reports = list(formal_reports(tx, CASE))
        assert [r["request_id"] for r in reports] == ["Q2", "Q1"]
        assert len({r["sender"] for r in reports}) == 2
        assert len({r["hypothesis"] for r in reports}) == 2
        assert not tx.relations(CASE)


async def test_request_revised_before_delivery_keeps_original_material(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "queued.db")
    turns = Counter()

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        view = ctx["projection"]
        if actor == GDA:
            if turns[actor] == 1:
                append_observation(store)
                return [RECORD_SAMPLE]
            if turns[actor] == 2:
                return [("update_hypothesis", {"hypotheses": [
                    {"mechanism": "First cause.", "sources": ["E1"]},
                ]})]
            if turns[actor] == 3:
                [item] = view["feedback"][0]["hypotheses"]
                pin = item["ref"]
                return [("request", {"receiver": HVA, "hypothesis": pin}),
                        ("update_hypothesis", {"hypotheses": [{"ref": pin, "mechanism": "Second cause."}]}), WAIT]
            return [WAIT]
        if turns[actor] == 2:
            [rejection] = view["feedback"]
            assert rejection["status"] == "FAILED", rejection
            assert "authorized scope" in rejection["errors"][0]["message"], rejection
            return [inconclusive("Q1", "More material needed."), WAIT]
        [message] = [e["message"] for e in ctx["events"]]
        target = message["hypothesis"]
        nodes = {node["version_ref"]: node for node in view["cognition"]["nodes"]}
        assert target.endswith("@1") and nodes[target]["mechanism"] == "First cause."
        assert len(nodes) == 2 and "E1" in view["material_refs"]
        [unassigned] = nodes.keys() - {target}
        return [("update_claim", {"claims": [{
            "statement": "Evidence grounds the unassigned hypothesis.", "sources": ["E1"],
            "relations": [{"target": unassigned, "relation": "SUPPORTS", "reason": "Observed."}],
        }]})]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        [report] = formal_reports(tx, CASE)
        assert report["hypothesis"] == tx.message(CASE, "Q1")["hypothesis"]


async def test_open_verifications_keep_exact_versions_across_revisions(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "overlap.db")
    turns = Counter()
    request = ("request", {"receiver": HVA, "hypothesis": "H1"})
    versions = []

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        view = ctx["projection"]
        feedback = view["feedback"]
        if actor == GDA:
            if n == 1:
                return [("update_hypothesis", {"hypotheses": [{"mechanism": "Original cause."}]})]
            if n == 2:
                versions.extend(item["ref"] for item in feedback[0]["hypotheses"])
                return [request]
            if n == 3:
                assert ctx["outbound"] == ["Q1"]
                return [("update_hypothesis", {"hypotheses": [{"ref": versions[0], "mechanism": "Second cause."}]})]
            if n == 4:
                versions.append(feedback[0]["hypotheses"][0]["ref"])
                return [request, WAIT]
            if n == 5:
                messages = [e["message"] for e in ctx["events"]]
                assert [(m["request_id"], m["hypothesis"], m["verdict"]) for m in messages] == [
                    ("Q1", versions[0], "SUPPORTED"),
                ]
                assert ctx["outbound"] == ["Q2"]
                return [WAIT]
            if n == 6:
                [report] = [e["message"] for e in ctx["events"]]
                assert (report["request_id"], report["hypothesis"], report["verdict"]) == (
                    "Q2", versions[1], "UNDETERMINED",
                )
                return [("inspect_evidence", {"ref": "E1"})]
            if n == 7:
                [candidate] = view["diagnostic_hypotheses"]
                assert candidate["version_ref"] == versions[1]
                assert [r["verdict"] for r in candidate["reports"]] == ["UNDETERMINED"]
                return [("update_hypothesis", {"hypotheses": [{
                    "ref": versions[1], "mechanism": "Third cause.", "sources": ["E1"],
                }]})]
            return [WAIT]
        assert actor == HVA
        if n == 1:
            assert ctx["events"][0]["message"]["hypothesis"] == versions[0]
            return [WAIT]
        if n == 2:
            assert ctx["inbound"] == ["Q1"] and not ctx["events"]
            nodes = {r["version_ref"]: r["mechanism"] for r in view["cognition"]["nodes"]}
            assert nodes == dict(zip(versions, ["Original cause.", "Second cause."], strict=True))
            _, invalid = inconclusive("Q1", "Wrong version.")
            _, cli = read("ip addr")
            return [("report", {**invalid, "hypothesis": versions[1]}),
                    ("read_cli", {**cli, "hypothesis_refs": [versions[0].partition("@")[0]]}),
                    ("read_cli", {**cli, "hypothesis_refs": [versions[0]]})]
        if n == 3:
            assert feedback[0]["reason_code"] == "INVALID_ACTION"
            assert feedback[1]["reason_code"] == "READ_HYPOTHESIS_VERSION_UNAVAILABLE"
            return [RECORD_SAMPLE]
        if n == 4:
            return [("update_claim", {"claims": [{
                "statement": "The interface is down.", "sources": ["E1"],
                "relations": [{"relation": "SUPPORTS", "target": versions[0], "reason": "The original path is blocked."}],
            }]})]
        if n == 6:
            assert ctx["inbound"] == ["Q2"]
            assert ctx["events"][0]["message"]["hypothesis"] == versions[1]
            assert feedback[0]["reason_code"] == "REQUEST_NOT_DELIVERED"
            return [inconclusive("Q2", "Insufficient evidence."), WAIT]
        assert feedback[0]["status"] == "RECORDED"
        return [inconclusive("Q2", "Insufficient evidence."), ("report", {
            "request_id": "Q1", "coverage": "FULL_MECHANISM", "verdict": "SUPPORTED",
            "references": ["C1"], "reason": "The original path is blocked.",
        }), WAIT]

    await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "eth0 DOWN"}})
    with store.transaction(write=False) as tx:
        state = recover_cognition(tx, CASE)["T0"]
        [key] = state.hypothesis_refs
        assert versions == ["H1@1", "H1@2"]
        assert [stored_pin(store, pin) for pin in versions] == [f"{key}@1", f"{key}@2"]
        assert [state.hypothesis_at(key, i).mechanism for i in (1, 2, 3)] == [
            "Original cause.", "Second cause.", "Third cause.",
        ]
        assert [(e.relation, e.target.version) for e in state.relations if e.target.ref == key] == [
            ("SUPPORTS", 1), ("GROUNDS", 3),
        ]
        [read_event] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "read_attribution"]
        assert read_event["hypothesis_refs"] == [f"{key}@1"]
        assert not tx.relations(CASE)


async def test_new_version_opens_another_request_and_cancel_is_local(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "versions.db")
    turns = Counter()
    original = []

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        request = "request", {"receiver": HVA, "hypothesis": "H1"}
        if actor == GDA:
            if n == 1:
                return [("update_hypothesis", {"hypotheses": [{"mechanism": "A local condition blocks the operation."}]})]
            if n == 2:
                original.extend(item["ref"] for item in ctx["projection"]["feedback"][0]["hypotheses"])
                return [request]
            if n == 3:
                assert ctx["outbound"] == ["Q1"]
                return [
                    (
                        "update_hypothesis",
                        {"hypotheses": [{
                            "ref": original[0],
                            "mechanism": "A different local condition.",
                            "rationale": "A new mechanism to test.",
                        }]},
                    )
                ]
            if n == 4:
                assert ctx["projection"]["feedback"][0]["status"] == "UPDATED"
                cancel = "cancel_request", {"request_id": "Q1"}
                stale = ("request", {"receiver": HVA, "hypothesis": original[0]})
                return [stale, request, cancel, cancel, WAIT]
            return [WAIT]
        if ctx["inbound"] == ["Q1"]:
            return [WAIT]
        assert ctx["inbound"] == ["Q2"]
        return [inconclusive("Q1", "Too late."), inconclusive("Q2", "No observation."), WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        assert original == ["H1@1"]
        assert tx.message(CASE, "Q1")["hypothesis"] == stored_pin(store, original[0])
        assert tx.message(CASE, "Q2")["hypothesis"] == stored_pin(store, "H1@2")
        log = tx.diagnosis_events(CASE)
        assert any(e.get("reason_code") == "REQUEST_TARGET_UNAVAILABLE" for e in log)
        assert [(e["request_id"], e["outcome"]) for e in log if e["kind"] == "closed"] == [
            ("Q1", "CANCELLED"),
            ("Q2", "REPORTED"),
        ]
        assert [e["name"] for e in log if e.get("reason_code") == "REQUEST_CLOSED"] == [
            "cancel_request",
            "report",
        ]


async def test_reference_and_reply_errors_on_wire(tmp_path, monkeypatch):
    from test_runtime_evaluation import proposal

    store = SQLiteDomainStore(tmp_path / "admission.db")
    turns = Counter()
    fabricated = "hyp:description of a possible mechanism"
    _, invalid = proposal(fabricated, [])
    del invalid["reports"]

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        feedback = ctx["projection"]["feedback"]
        if actor == GDA:
            if turns[actor] == 1:
                return [
                    ("save_diagnosis", invalid),
                    ("request", {"receiver": HVA}),
                    ("request", {"receiver": HVA, "hypothesis": fabricated}),
                    ("request", {"receiver": SCOPING}),
                    ("update_hypothesis", {"hypotheses": [{"mechanism": "A local condition blocks the operation."}]}),
                ]
            if turns[actor] == 2:
                assert [item["reason_code"] for item in feedback[:-1]] == [
                    "HYPOTHESIS_NOT_FOUND", "HYPOTHESIS_REQUIRED",
                    "REQUEST_TARGET_UNAVAILABLE", "EXPLORATION_TARGET_REQUIRED",
                ]
                [issue] = feedback[0]["result"]["errors"]
                assert issue["field"] == "hypothesis" and "update_hypothesis" in issue["guidance"]
                [item] = feedback[-1]["hypotheses"]
                pin = item["ref"]
                return [("request", {"receiver": HVA, "hypothesis": pin}), WAIT]
            return [WAIT]
        assert actor == HVA and ctx["inbound"] == ["Q1"]
        if turns[actor] == 1:
            return [
                ("report", {"request_id": "Q1"}),
                ("report", {"request_id": "Q1", "coverage": "FULL_MECHANISM",
                            "verdict": "SUPPORTED", "reason": "No references supplied."}),
                ("report", {"request_id": "Q999"}),
            ]
        assert [row["reason_code"] for row in feedback] == [
            "COVERAGE_REQUIRED", "REPORT_EVIDENCE_DENIED", "REQUEST_CLOSED",
        ]
        for row, field in zip(feedback, ("coverage", "references", "request_id"), strict=True):
            [issue] = row["detail"]
            assert issue["field_path"] == field and issue["next_step"]
        return [inconclusive("Q1", "Unknown cause."), WAIT]

    await diagnose(store, monkeypatch, respond)
    assert turns[HVA] == 2
    with store.transaction(write=False) as tx:
        assert not tx.saved_result(CASE, "R1")
        assert len(list(formal_reports(tx, CASE))) == 1


async def test_short_versions_on_wire_and_exact_pins_in_storage(tmp_path, monkeypatch):
    import re

    store = SQLiteDomainStore(tmp_path / "short-versions.db")
    submitted, turns = [], Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        view = ctx["projection"]
        feedback = view["feedback"]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [("update_hypothesis", {"hypotheses": [{"mechanism": "A local condition blocks the operation."}]}), RECORD_SAMPLE]
            if n == 2:
                assert [item["ref"] for item in feedback[0]["hypotheses"]] == ["H1@1"]
                return [("request", {"receiver": HVA, "hypothesis": "H1@1",
                                     "references": ["E1"]}), WAIT]
            if n > 3:
                return [WAIT]
            report = ctx["events"][0]["message"]
            assert report["hypothesis"] == "H1@1" and report["references"] == ["C1@2"]
            return [WAIT]
        assert role == HVA
        if n == 1:
            assert ctx["events"][0]["message"]["hypothesis"] == "H1@1"
            return [("update_claim", {"claims": [{"statement": "Initial", "sources": ["E1"]}]})]
        if n == 2:
            assert feedback[0]["claims"] == ["C1@1"]
            return [("update_claim", {"claims": [{
                "ref": "C1@1", "statement": "H1@1", "sources": ["E1"],
                "relations": [{"relation": "SUPPORTS", "target": "H1@1", "reason": "Matches the revised finding."}],
            }]})]
        if n == 3:
            assert feedback[0]["claims"] == ["C1@2"]
            assert {"C1@2", "H1@1", "E1"} <= set(view["material_refs"])
            return [
                ("update_claim", {"claims": [{"ref": "C1@1", "statement": "Stale"}]}),
                ("recall_context", {"purpose": "Recheck prior findings.", "ref": "C1@1"}),
            ]
        assert n == 4
        assert feedback[0]["status"] == "FAILED"
        assert feedback[0]["errors"][0]["current_ref"] == "C1@2"
        [old] = feedback[1]["result"]["cognition_graph"]["nodes"]
        assert old["version_ref"] == "C1@1" and old["statement"] == "Initial"
        return [("report", {"request_id": "Q1", "references": ["C1@2"],
                            "coverage": "PARTIAL", "verdict": "SUPPORTED",
                            "reason": "Confirmed the premise."}), WAIT]

    await diagnose(store, monkeypatch, respond, submitted=submitted)
    for body in submitted:
        assert not re.search(r"(?:claim|hyp):[0-9a-f]{32}", str(body))
        assert "_cognition_ids" not in str(body)
        assert "claim:" not in str(body["tools"]) and "hyp:" not in str(body["tools"])
    with store.transaction(write=False) as tx:
        [report] = formal_reports(tx, CASE)
        graph = recover_cognition(tx, CASE)["T0"]
        ids = graph.communication_ids()
        assert graph.claims[ids["C1"]].statement == "H1@1"
        assert report["references"] == [ids["C1"] + "@2"]
        assert report["hypothesis"] == ids["H1"] + "@1"


async def test_request_without_references_survives_retracted_grounding(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "retracted.db")
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        view = ctx["projection"]
        if role == HVA:
            [message] = [event["message"] for event in ctx["events"]]
            assert message["hypothesis"] == "H1@1"
            assert not message.get("references")
            assert "E1" in view["material_refs"]
            assert not view["cognition"]["relations"]
            return [inconclusive(message["message_id"], "No active grounding."), WAIT]
        if turns[role] == 1:
            append_observation(store)
            return [RECORD_SAMPLE]
        if turns[role] == 2:
            return [("update_hypothesis", {"hypotheses": [
                {"mechanism": "Path is blocked.", "sources": ["E1"]},
            ]})]
        if turns[role] == 3:
            [edge] = view["cognition"]["relations"]
            return [
                ("request", {"receiver": HVA, "hypothesis": "H1"}),
                ("retract_relation", {"relation_ref": edge["ref"], "reason": "Wrong basis."}),
                WAIT,
            ]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        [report] = formal_reports(tx, CASE)
        assert report["hypothesis"] == tx.message(CASE, "Q1")["hypothesis"]


async def test_report_collects_bad_claims_and_preserves_request(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "report-errors.db")
    turns = Counter()
    refs = ["C1@1", "C1", "C999@1", "H1@1", "C1@9", "E1"]
    reply = dict(request_id="Q1", coverage="PARTIAL", verdict="SUPPORTED", reason="Checked.")

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [("update_hypothesis", dict(hypotheses=[dict(mechanism="VRRP fault.")])),
                        RECORD_SAMPLE]
            if n == 2:
                return [("request", dict(receiver=HVA, hypothesis="H1@1", references=["E1"])), WAIT]
            return [WAIT]
        if n == 1:
            return [("read_evidence", dict(evidence_id="E1"))]
        if n == 2:
            return [("update_claim", dict(claims=[dict(statement="Observed.", sources=["E1"])]))]
        if n == 3:
            assert ctx["projection"]["feedback"][0]["claims"] == ["C1@1"]
            return [("report", dict(reply, references=refs))]
        assert n == 4 and ctx["inbound"] == ["Q1"]
        [failure] = ctx["projection"]["feedback"]
        assert failure["reason_code"] == "REPORT_EVIDENCE_DENIED"
        assert [(d["field_path"], d["reference"]) for d in failure["detail"]] == [
            (f"references[{i}]", ref) for i, ref in enumerate(refs) if i
        ]
        assert all(d["next_step"] for d in failure["detail"])
        assert "duplicate" in failure["detail"][0]["message"]
        return [("report", dict(reply, references=["C1@1"])), WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        [report] = formal_reports(tx, CASE)
        assert len(report["references"]) == 1
        [failure] = [e for e in tx.diagnosis_events(CASE)
                     if e.get("name") == "report" and e["outcome"] == "REJECTED"]
        assert "claim:" not in str(failure["detail"]) and "hyp:" not in str(failure["detail"])


async def test_scoping_report_lists_every_invalid_topology_reference(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "topology-report.db")
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        if role == GDA:
            if turns[role] == 1:
                return [("request", dict(receiver=SCOPING, instruction="Check adjacency.")), WAIT]
            return [WAIT]
        reply = dict(request_id="Q1", reason="No confirmed adjacency.")
        if turns[role] == 1:
            return [("report", dict(reply, references=["unknown", "E99"]))]
        assert turns[role] == 2 and ctx["inbound"] == ["Q1"]
        [failure] = ctx["projection"]["feedback"]
        assert failure["reason_code"] == "REFERENCE_DENIED"
        assert [(d["field_path"], d["reference"]) for d in failure["detail"]] == [
            ("references[0]", "unknown"), ("references[1]", "E99"),
        ]
        return [("report", reply), WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        assert not tx.relations(CASE)
