"""Synthetic first-attempt Scoping Handoff A/B; no production writes or tool execution."""
from copy import deepcopy
from decimal import Decimal as D
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from time import monotonic

from dotenv import dotenv_values
import httpx

from anthill.contracts.communication import ContextStatement, ScopingHandoffPayload, UnresolvedPremise
from anthill.diagnosis.scoping.native_tools import ScopingToolAvailability, scoping_native_tools

ROOT = Path.cwd()
URL = "https://api.deepseek.com/chat/completions"
ORDER = [(1,"A"), (1,"B"), (2,"B"), (2,"A")]
CAP = D("1.29")
RESERVE = (D(1048576)*D(".30") + D(6000)*D("1.20")) / 1000000
FIELDS = ("network_context", "functional_dependencies", "unresolved_premises", "limitations")
TYPES = (ContextStatement, ContextStatement, UnresolvedPremise, None)
TOOL = scoping_native_tools(
    ScopingToolAvailability({}, network_reads_available=False, topology_update_available=False),
    initial_handoff=True,
)[0]
SYSTEM = (ROOT / "src/anthill/diagnosis/agents/definitions/scoping.md").read_text()
FIXTURES = {
    1: {
        "question": "Prepare diagnosis for client-to-service reachability through the edge network.",
        "materials": [
            {"ref": "E11", "device": "LAB_EDGE_A", "command": "read default RIB",
             "ranges": [{"evidence_ref": "E21", "text": "default table, 0.0.0.0/0 via 192.0.2.5 out Vlan20"}]},
            {"ref": "E12", "device": "LAB_EDGE_B", "command": "read local addresses",
             "ranges": [{"evidence_ref": "E22", "text": "Trunk3 192.0.2.5/30 up/up; routing instance not reported"}]},
            {"ref": "E13", "device": "LAB_EDGE_A", "command": "read protocol peers", "ranges": []},
        ],
        "topology": {"matching_address": "192.0.2.5 on LAB_EDGE_B Trunk3",
                     "binding": "UNRESOLVED", "basis": "ADDRESS_EQUALITY"},
        "coverage": "No peer exchange or actual forwarding capture was delivered.",
    },
    2: {
        "question": "Prepare diagnosis for intermittent access through the lab redundant gateway.",
        "materials": [
            {"ref": "E31", "device": "LAB_ACCESS", "command": "read first-hop redundancy",
             "ranges": [{"evidence_ref": "E41", "text": "Vlan30 VRID 7 virtual IP 198.51.100.1 state Master"},
                        {"evidence_ref": "E42", "text": "Vlan40 VRID 8 virtual IP 203.0.113.1 state Backup"}]},
            {"ref": "E32", "device": "LAB_HOST", "command": "read local routing",
             "ranges": [{"evidence_ref": "E43", "text": "eth0 address 198.51.100.30/24 default via 198.51.100.1"}]},
            {"ref": "E33", "device": "LAB_STANDBY", "command": "read peer state", "ranges": []},
        ],
        "coverage": "LAB_STANDBY state and actual packet forwarding were not observed.",
    },
}


def pack(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def body(case, arm):
    tool = deepcopy(TOOL)
    instruction = "RETURN_ONLY. Submit the task-relevant handoff once; no more investigation."
    if arm == "B":
        tool["function"]["description"] = (
            "Hand off what was observed, what depends on it, and what is still unknown. "
            "Cite visible evidence handles; a same-observation lookup is usable only when "
            "it identifies one delivered window. Host checks independent entries separately "
            "and keeps valid entries. Do not treat candidate paths as confirmed."
        )
        instruction += (
            " Each statement must stand with its own sources. A bad entry does not cancel "
            "unrelated valid entries. Leave unsupported details as open questions."
        )
    return {"model": "deepseek-flash", "temperature": 0, "max_tokens": 6000,
            "thinking": {"type": "disabled"}, "stream": False, "tool_choice": "required",
            "tools": [tool], "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": pack({"stage": instruction, "context_pack": FIXTURES[case]}).decode()},
            ]}


def admit(case, arm, proposal):
    # Research fixture admission: only the real payload types are reused.
    # No delivery state or communication object is created.
    assert isinstance(proposal, dict) and set(proposal) <= {*FIELDS, "handoff_readiness"}
    assert proposal.get("handoff_readiness") in {"PARTIAL", "SUFFICIENT"}
    rows = FIXTURES[case]["materials"]
    exact = {w["evidence_ref"] for row in rows for w in row["ranges"]}
    lookup = {row["ref"]: row["ranges"][0]["evidence_ref"] for row in rows if len(row["ranges"]) == 1}
    filtered = {"handoff_readiness": proposal["handoff_readiness"]}
    issues, normalized = [], []
    for field, schema in zip(FIELDS, TYPES, strict=True):
        filtered[field] = []
        values = proposal.get(field, [])
        assert isinstance(values, list)
        for i, value in enumerate(values):
            try:
                if schema is not None:
                    model = schema.model_validate(value)
                    refs = [lookup.get(ref, ref) if arm == "B" else ref for ref in model.source_refs]
                    if any(ref not in exact for ref in refs):
                        raise ValueError("REFERENCE_UNAVAILABLE")
                    if list(model.source_refs) != refs:
                        normalized.append(f"{field}[{i}]")
                    value = model.model_dump(mode="json") | {"source_refs": list(dict.fromkeys(refs))}
                elif not isinstance(value, str) or not value.strip():
                    raise ValueError("MALFORMED_LIMITATION")
                filtered[field].append(value)
            except ValueError as exc:
                issues.append({"path": f"{field}[{i}]", "code": (
                    "REFERENCE_UNAVAILABLE" if str(exc) == "REFERENCE_UNAVAILABLE" else "MALFORMED_ITEM"
                )})
    if issues and arm == "A":
        return {"status": "REJECTED", "issues": issues, "normalized": []}
    final = ScopingHandoffPayload.model_validate(filtered).model_dump(mode="json")
    return {"status": "PARTIAL_ACCEPTANCE" if issues else "ACCEPTED", "issues": issues,
            "normalized": normalized, "simulated_payload": final}


def validate():
    assert RESERVE * len(ORDER) <= CAP and len(ORDER) == len(set(ORDER)) == 4
    for n in FIXTURES:
        a,b = body(n,"A"), body(n,"B")
        assert a["messages"][0] == b["messages"][0]
        assert a["tools"][0]["function"]["parameters"] == b["tools"][0]["function"]["parameters"]
        assert json.loads(a["messages"][1]["content"])["context_pack"] == json.loads(b["messages"][1]["content"])["context_pack"]
    example = {"network_context": [
        {"statement": "A local RIB report.", "epistemic_status": "OBSERVED", "source_refs": ["E11"]},
        {"statement": "Unavailable.", "epistemic_status": "OBSERVED", "source_refs": ["E13"]},
    ], "handoff_readiness": "PARTIAL"}
    assert admit(1,"A",example)["status"] == "REJECTED"
    assert admit(1,"B",example)["normalized"] == ["network_context[0]"]
    assert len(admit(1,"B",example)["simulated_payload"]["network_context"]) == 1
    assert len(admit(2,"B",{"network_context":[{"statement":"x","epistemic_status":"OBSERVED",
                   "source_refs":["E31"]}],"handoff_readiness":"PARTIAL"})["issues"]) == 1


def save(path, value):
    with path.open("xb") as file:
        file.write(pack(value) + b"\n")


def run(out):
    cfg = dotenv_values(ROOT / ".env")
    base = (os.getenv("OPENAI_BASE_URL") or cfg.get("OPENAI_BASE_URL") or "").rstrip("/")
    assert base in {"https://api.deepseek.com", "https://api.deepseek.com/v1"}
    key = os.getenv("DEEPSEEK_API_KEY") or cfg.get("DEEPSEEK_API_KEY") or os.getenv("OPENAI_API_KEY") or cfg.get("OPENAI_API_KEY")
    assert isinstance(key, str) and key.startswith("sk-") and all(c.isascii() and c.isprintable() for c in key)
    frozen = [pack(body(n, arm)) for n, arm in ORDER]
    assert all(
        key.encode() not in blob and not re.search(rb"(?:obs|span|receipt):[0-9a-f]{12,}", blob)
        and len(blob) < 20000 for blob in frozen
    )
    hashes = [sha256(blob).hexdigest() for blob in frozen]
    out.mkdir(mode=0o700)
    save(out / "manifest.json", {"order": ORDER, "request_sha256": hashes, "cap_usd": str(CAP),
        "rubric": ["native tool proposal", "eligible citation and retained facts", "scope/unknown fidelity",
                   "bad entries and normalization", "tokens"], "no_retry": True})
    spent = D(0)
    with httpx.Client(follow_redirects=False, trust_env=False, timeout=120) as client:
        for i, ((case, arm), blob, digest) in enumerate(zip(ORDER, frozen, hashes, strict=True), 1):
            assert spent + RESERVE <= CAP and sha256(blob).hexdigest() == digest
            (out / f"{i}-request.json").write_bytes(blob)
            save(out / f"{i}-attempt.json", {"reserved_usd": str(RESERVE)})
            started = monotonic()
            try:
                response = client.post(URL, content=blob, headers={
                    "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
            except httpx.HTTPError as exc:
                save(out / f"{i}-failure.json", {"transport": type(exc).__name__})
                raise SystemExit("Transport failed; no retry.") from None
            if response.status_code != 200:
                save(out / f"{i}-failure.json", {"http_status": response.status_code})
                raise SystemExit(f"HTTP {response.status_code}; no retry.")
            raw = response.json()
            save(out / f"{i}-response.json", raw)
            usage = raw["usage"]
            p, o = usage["prompt_tokens"], usage["completion_tokens"]
            assert raw["model"] == "deepseek-flash" and type(p) is type(o) is int and 0 < p <= 1048576 and 0 <= o <= 6000
            fee = (p*D(".30") + o*D("1.20"))/1000000
            spent += fee
            try:
                [choice] = raw["choices"]
                assert choice["finish_reason"] == "tool_calls"
                [call] = choice["message"]["tool_calls"]
                assert call["function"]["name"] == "handoff"
                result = admit(case, arm, json.loads(call["function"]["arguments"]))
            except (AssertionError, KeyError, TypeError, ValueError):
                result = {"status": "NOT_ADMITTED"}
            save(out / f"{i}-result.json", result | {"usage": usage, "peak_no_cache_usd": str(fee),
                                                     "seconds": round(monotonic()-started, 2)})
            print(i, case, arm, result["status"], p,o,flush=True)
    print("peak_no_cache_usd",spent,flush=True)


if __name__ == "__main__":
    validate()
    if len(sys.argv) == 2:
        run(Path(sys.argv[1]))
    else:
        print("Offline positive/negative controls passed. Four requests, worst case", RESERVE*4)
