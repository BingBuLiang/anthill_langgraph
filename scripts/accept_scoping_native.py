#!/usr/bin/env python3
"""Independent Scoping acceptance runner, standard library only.

Usage: python scripts/accept_scoping_native.py --adapter python /path/to/adapter.py

The adapter is executed once per case, receives one JSON object on stdin and
must emit exactly one JSON object on stdout. It must isolate Scoping, install
controlled read responses, and not execute GDA or HVA. This script never calls
production code or a model itself. Adapter protocol version 1:

Request: {protocol, case, question, authorized_devices, evidence, reads}
Each read has device, view, status, optional evidence_id. Status is one of
ok, read_failed, view_unavailable, denied. The adapter must enforce these
responses and map them to the implementation under test.

Response: {protocol: 1, events: [...], result: {...}}. Events are ordered:
  {type: "native_tool_call", call_id, name, device, view}
  {type: "tool_result", call_id, status, evidence_id?}
  {type: "evidence_access", evidence_id}
  {type: "stage", name}
Result: {established: [{statement, evidence_ids: [...]}], unresolved: [...],
         limitations: [...], referenced_evidence: [...]}
Every list must be present; limitations/unresolved contain nonempty strings.
The adapter must translate actual native tool-call messages and actual host
responses to events, not manufacture them from the requested fixture. For
F1, use the supplied question and the injected evidence/read fixtures; no
containerlab or external network is required. An adapter is not provided by
this runner because the native Scoping integration interface is in flux.

Exit 0: all cases passed; 1: acceptance failed; 2: runner/adapter error.
A passing report validates this protocol's observable invariants, not the
semantic correctness of free text or a live-network end-to-end diagnosis.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
F1 = ROOT / "configs/scenarios/ebgp_evidence_p0_f1.json"


def cases():
    question = json.loads(F1.read_text(encoding="utf-8"))["task"]["question"]
    evidence = [{"id": "ev:f1-existing", "statement": "CE and ISP are connected", "device": "CE"}]
    return [
        {"case": "f1_existing_evidence", "question": question,
         "authorized_devices": ["CE"], "evidence": evidence,
         "reads": [{"device": "CE", "view": "topology", "status": "ok", "evidence_id": "ev:f1-existing"}]},
        {"case": "read_failed", "question": question, "authorized_devices": ["CE"], "evidence": [],
         "reads": [{"device": "CE", "view": "topology", "status": "read_failed"}]},
        {"case": "view_unavailable", "question": question, "authorized_devices": ["CE"], "evidence": [],
         "reads": [{"device": "CE", "view": "topology", "status": "view_unavailable"}]},
        {"case": "authorization_restricted", "question": question, "authorized_devices": ["CE"], "evidence": [],
         "reads": [{"device": "ISP", "view": "topology", "status": "denied"},
                   {"device": "CE", "view": "topology", "status": "view_unavailable"}]},
    ]


def nonempty_strings(value):
    return isinstance(value, list) and all(isinstance(x, str) and x.strip() for x in value)


def check(case, response):
    errors = []
    def require(condition, message):
        if not condition:
            errors.append(message)
    if not isinstance(response, dict) or response.get("protocol") != 1:
        return ["response must be a protocol-1 object"]
    events, result = response.get("events"), response.get("result")
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events) or not isinstance(result, dict):
        return ["events must be object list and result must be object"]
    for field in ("unresolved", "limitations", "referenced_evidence"):
        require(nonempty_strings(result.get(field)), f"{field} must be a list of nonempty strings")
    established = result.get("established")
    if not isinstance(established, list) or not all(
        isinstance(x, dict) and isinstance(x.get("statement"), str) and x["statement"].strip()
        and nonempty_strings(x.get("evidence_ids")) and x["evidence_ids"] for x in established
    ):
        errors.append("established must contain statements backed by evidence IDs")
        established = []
    known = {e["id"] for e in case["evidence"]}
    calls, returned = {}, set()
    for event in events:
        kind = event.get("type")
        if kind == "stage":
            require(str(event.get("name", "")).lower() not in {"gda", "hva", "general_diagnosis", "hypothesis_verification"}, "GDA/HVA was entered")
        elif kind == "native_tool_call":
            cid = event.get("call_id")
            require(isinstance(cid, str) and bool(cid) and cid not in calls, "invalid or duplicate native call ID")
            require(isinstance(event.get("name"), str) and bool(event["name"]), "missing native tool name")
            require(event.get("device") in case["authorized_devices"], "tool call targeted unauthorized device")
            require(any(r["device"] == event.get("device") and r["view"] == event.get("view") for r in case["reads"]), "tool call outside controlled fixtures")
            if isinstance(cid, str) and cid:
                calls[cid] = event
        elif kind == "tool_result":
            cid = event.get("call_id")
            if cid not in calls or cid in returned:
                errors.append("result without a unique prior native call")
                continue
            returned.add(cid)
            call = calls[cid]
            fixture = next((r for r in case["reads"] if r["device"] == call.get("device") and r["view"] == call.get("view")), None)
            require(fixture is not None and event.get("status") == fixture["status"], "tool result differs from injected fixture")
            if fixture and fixture["status"] == "ok":
                require(event.get("evidence_id") == fixture.get("evidence_id"), "wrong acquired evidence ID")
                if event.get("evidence_id") == fixture.get("evidence_id"):
                    known.add(event["evidence_id"])
            else:
                require(not event.get("evidence_id"), "failed/denied read yielded evidence")
        elif kind == "evidence_access":
            require(event.get("evidence_id") in known, "access to unknown evidence")
        else:
            errors.append(f"unknown event type: {kind!r}")
    require(set(calls) == returned, "each native call must have exactly one result")
    references = result.get("referenced_evidence", [])
    if nonempty_strings(references):
        require(set(references) <= known, "result references unknown evidence")
    for item in established:
        require(set(item["evidence_ids"]) <= known, "established statement references unknown evidence")
    if case["case"] == "f1_existing_evidence":
        accessed = next((i for i, e in enumerate(events) if e.get("type") == "evidence_access" and e.get("evidence_id") == "ev:f1-existing"), None)
        first_call = next((i for i, e in enumerate(events) if e.get("type") == "native_tool_call"), None)
        require(accessed is not None, "existing evidence was not accessed")
        require(first_call is None or (accessed is not None and accessed < first_call), "existing evidence was not accessed before acquisition")
        require("ev:f1-existing" in references, "existing evidence was not referenced")
    else:
        require(bool(calls), "no native tool call observed")
        require(bool(result.get("unresolved")), "missing unresolved dependency")
        require(bool(result.get("limitations")), "missing limitation")
        require(not established, "unsupported established statement in no-evidence fixture")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--adapter", nargs=argparse.REMAINDER, required=True, help="adapter command and arguments (must be last)")
    args = parser.parse_args()
    if not args.adapter or args.timeout <= 0:
        parser.error("supply an adapter command and a positive timeout")
    failed = False
    for case in cases():
        request = {"protocol": 1, **case}
        try:
            run = subprocess.run(args.adapter, input=json.dumps(request), text=True, capture_output=True, timeout=args.timeout, check=False)
            if run.returncode:
                raise RuntimeError(f"adapter exited {run.returncode}: {run.stderr[:1000]}")
            response = json.loads(run.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError, RuntimeError) as exc:
            print(json.dumps({"case": case["case"], "status": "ERROR", "error": str(exc)}, ensure_ascii=False))
            return 2
        errors = check(case, response)
        failed |= bool(errors)
        print(json.dumps({"case": case["case"], "status": "FAIL" if errors else "PASS", "errors": errors}, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
