"""Provider-shaped completions for scripted model doubles."""

from anthill.diagnosis.agents.workbench import material_ranges
from json import dumps, loads

named_refs: dict[str, str] | None = None


def primitive_call(name, arguments):
    """Encode older scripted domain actions as provider-facing P1 calls."""
    renamed = {
        "load_skill": "learn", "inspect_evidence": "look", "query_topology": "explore",
        "revise_scope": "request_scope",
        "delegate_scoping": "request_discovery", "revise_hypothesis": "revise",
        "read_network": "observe", "read_cli": "observe", "submit_claims": "claim",
        "propose_hypotheses": "hypothesize", "verify_open": "verify",
        "conclude": "respond", "abstain": "respond",
    }
    if not isinstance(arguments, dict):
        return renamed.get(name, name), arguments
    if name in {"read_cli", "read_network"}:
        return "observe", arguments.get("request", arguments)
    if name == "abstain":
        return "respond", {
            "decision": "abstain", "summary": arguments["reason"],
            "limitations": arguments.get("unresolved", ()),
            **({"follow_up": arguments["follow_up"]} if "follow_up" in arguments else {}),
        }
    if name == "conclude":
        # Historical fixture semantics mapped explicitly into the native response contract.
        refs = arguments["selected_hypotheses"]
        adoption = arguments.get("report_refs", ())
        explanation = arguments["causal_adequacy"]["rationale"]
        selected = []
        for index, ref in enumerate(refs):
            anchor = next(row for row in arguments["anchors"] if row["hypothesis_ref"] == ref)
            source = anchor.get("span_ref") or anchor["evidence_ref"]
            assert isinstance(source, str), "Use a delivered Span explicitly in this fixture"
            selected.append({
                "hypothesis": ref,
                "reports": list(adoption if len(refs) == 1 else adoption[index:index + 1]),
                "anchor": {
                    "device": anchor["device"], "kind": anchor["kind"],
                    **({"fault_kind": "INCORRECT"} if anchor["kind"] == "CONFIGURATION" else {}),
                    "object": anchor.get("object", anchor["localization"]),
                    "entry": anchor.get("entry", anchor["localization"]), "evidence": source,
                    **{key: anchor[key] for key in ("fault_reason", "fault_port", "destination") if key in anchor},
                },
            })
        symptoms = arguments["explained_symptoms"]
        return "respond", {
            "decision": "complete", "summary": explanation, "selected": selected,
            "basis": arguments["causal_adequacy"]["evidence_refs"],
            "explained_symptoms": [explanation] if symptoms == ["symptom-1"] else [
                {"symptom": symptom, "explanation": explanation} for symptom in symptoms
            ],
            "alternatives": arguments.get("alternatives", ()),
            "contradictions": arguments.get("contradictions", ()),
        }
    if name == "verify_open" and "goal" in arguments:
        goal = arguments["goal"]
        full = goal["mode"] == "full_mechanism"
        purposes = {"FALSIFY_MECHANISM": "challenge", "DISTINGUISH_HYPOTHESES": "distinguish"}
        return "verify", {
            "coverage": goal["mode"],
            "purpose": purposes.get(goal.get("purpose"), "confirm"),
            "target_hypotheses": [goal["hypothesis"]] if full else goal.get("related_hypotheses", []),
            "question": (goal.get("investigation_focus") or "Does the candidate mechanism explain the symptom?")
            if full else goal["question"],
            "rationale": arguments.get("expected_decision_impact", "Investigate the candidate independently."),
            "focus_devices": arguments.get("targets", []),
            **{key: arguments[key] for key in ("reference_cues",) if key in arguments},
        }
    if name == "propose_hypotheses":
        if named_refs is not None:
            named_refs.update({f"local:h{i}": row["ref"].removeprefix("local:")
                               for i, row in enumerate(arguments["hypotheses"], start=1)
                               if isinstance(row.get("ref"), str) and row["ref"].startswith("local:")})
        return "hypothesize", {"hypotheses": [
            {"fault_targets": ["CE"], **{
                ("grounds" if key == "basis_refs" else key): value
                for key, value in row.items() if key != "ref" or not str(value).startswith("local:")
            }}
            for row in arguments["hypotheses"]
        ]}
    if name == "submit_claims":
        if not arguments.get("claims"):
            return "relate", arguments
        if named_refs is not None:
            named_refs.update({f"local:c{i}": row["ref"].removeprefix("local:")
                               for i, row in enumerate(arguments["claims"], start=1)
                               if isinstance(row.get("ref"), str) and row["ref"].startswith("local:")})
        return "claim", {**arguments, "claims": [
            {key: value for key, value in row.items()
             if key != "ref" or not str(value).startswith("local:")}
            for row in arguments["claims"]
        ]}
    return renamed.get(name, name), arguments


def scoping_handoff(*premises, statements=(), limitations=(), readiness="PARTIAL"):
    """Build a v16 HANDOFF proposal, never a persisted or delivered result."""
    return {
        "handoff_readiness": readiness,
        "network_context": [
            {"statement": statement, "epistemic_status": "OBSERVED", "source_refs": list(refs)}
            for statement, refs in statements
        ],
        "unresolved_premises": [
            {"premise": premise, "impact_on_diagnosis": impact}
            for premise, impact in premises
        ],
        "limitations": list(limitations),
    }


def native_call(name: str, arguments: dict | str, *, call_id: str = "fixture-call") -> dict:
    name, arguments = primitive_call(name, arguments)
    return {
        "role": "assistant",
        "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments if isinstance(arguments, str) else dumps(arguments)},
        }],
    }


def native_feedback(messages: list[dict]) -> dict:
    return next((loads(row["content"]) for row in reversed(messages) if row["role"] == "tool"), {})


def native_payload(messages: list[dict]) -> dict:
    return loads(messages[-1]["content"])


def native_action(action: dict) -> dict:
    name = action["kind"].lower()
    if name in {"read_network", "load_skill"}:
        return native_call(name, action["request"])
    if name == "report_verification":
        return native_call("report", {key: value for key, value in action.items() if key != "kind"})
    if name == "stop":
        return native_call("report", {
            "status": None, "rationale": action.get("reason") or action.get("decision_impact"),
        })
    return native_call(name, {
        key: value for key, value in action.items() if key != "kind"
    })


def report_material(payload: dict, needle: str) -> str:
    """Select a fact or receipt actually supplied to this scripted verifier."""
    feedback = payload.get("evidence_access_feedback") or payload.get("tool_feedback", {}).get(
        "evidence_access_feedback", {},
    )
    if fact := feedback.get("normalized_evidence"):
        assert needle in dumps(fact) and fact["fact"]["kind"] != "raw_cli"
        return fact["evidence_id"]
    window = next(row for row in material_ranges(payload) if needle in row["text"])
    return window["source_ref"]


class ScriptedVerificationFixture:
    """Keep old GDA fixture scripts while sending verifier responses over native tools."""

    supports_native_tools = False

    async def propose_tools(self, role, instructions, messages, tools):
        assert role == "diagnosis.verifier"
        payload = native_payload(messages)
        if feedback := native_feedback(messages):
            payload["tool_feedback"] = feedback

        class Script:
            @staticmethod
            def model_validate(value):
                return native_action(value["action"])

        return await self.propose(role, instructions, payload, Script)


def stored_material(store, case_id=None):
    """Read the real Case index independently of the projection under test."""
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(f"{store.path.as_uri()}?mode=ro", uri=True)) as db:
        if case_id is None:
            [(case_id,)] = db.execute("SELECT case_id FROM cases")
        return {f"E{i}": ref for i, ref in db.execute(
            "SELECT ordinal, material_ref FROM material_names WHERE case_id = ?", (case_id,),
        )}


def canonical_values(index, value):
    """Compare provider JSON to persisted data without changing either record."""
    if isinstance(value, list):
        return [canonical_values(index, item) for item in value]
    if isinstance(value, dict):
        return {k: canonical_values(index, item) for k, item in value.items()}
    return index.get(value, value) if isinstance(value, str) else value
