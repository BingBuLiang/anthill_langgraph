"""Read-only analysis of Q37 production SDK archives. Never call a model or device."""

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from statistics import median

from audit_workbench_replay import measure, objects

from anthill.diagnosis.agents.workbench import material_ranges


def read(path):
    return json.loads(path.read_bytes())


def settings(body):
    return {k: body.get(k) for k in ("model", "temperature", "thinking", "max_tokens")}


def read_run(folder):
    terminal = folder / f"{folder.name}.json"
    if terminal.is_file():
        return read(terminal)
    # An interrupted Case only has a prefix. Never manufacture a final decision.
    uri = (folder / "state.sqlite3").resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        [(case_id, ledger)] = db.execute(
            "SELECT case_id,payload FROM budget_ledgers WHERE stage='VERIFICATION'"
        )
        budget = json.loads(ledger)
        events = [
            json.loads(row[0])
            for row in db.execute("SELECT payload FROM diagnosis_events ORDER BY sequence")
        ]
    scope = next((e["payload"] for e in events if e["kind"] == "scoping_result"), None)
    delivered = {
        e["payload"]["report_ref"] for e in events if e["kind"] == "verification_report_delivered"
    }
    used = {
        pin["ref"]
        for e in events
        if e["kind"] == "cognition_committed"
        for pins in e["payload"].get("hypothesis_evaluation_basis", {}).values()
        for pin in pins
    }
    latest = {}
    for path in sorted((folder / "sdk").glob("*-request.json")):
        wire = read(path)["body"]
        if not wire["messages"][0]["content"].startswith("# General Diagnosis Agent"):
            continue
        view = json.loads(wire["messages"][-1]["content"])["context_pack"]
        ready = view.get("conclusion_readiness", {})
        for report in view.get("verification_reports", []):
            ref = report["report_ref"]
            eligible = ready.get(report["target_ref"], {}).get("eligible_hva_report_refs")
            latest[ref] = {
                **report,
                "delivered": ref in delivered,
                "adopted_in_revise": ref in used,
                "eligible_for_rca": None if eligible is None else ref in eligible,
            }
    return {
        "case_id": case_id,
        "status": None,
        "diagnostic_decision": None,
        "termination": {
            "verification_budget_limits": budget["limits"],
            "verification_budget_used": budget["used"],
            "trigger": None,
            "stop_code": None,
        },
        "context_pack": {
            "scoping_result": scope,
            "prior_verification_reports": list(latest.values()),
        },
        "diagnosis_trace": events,
    }


def analyze(folder, baseline):
    cost = [json.loads(line) for line in (folder / "case-cost.jsonl").read_text().splitlines()]
    config = json.loads((baseline / "case-cost.jsonl").read_text().splitlines()[0])
    if cost[0] != config:
        raise ValueError(f"Different price or ceiling in {folder}")
    first = read(baseline / "sdk/0001-request.json")["body"]
    limits = json.loads(first["messages"][-1]["content"])["remaining_resources"]
    quota = read(baseline / f"{baseline.name}.json")["termination"]["verification_budget_limits"]
    result = read_run(folder)
    if result["termination"]["verification_budget_limits"] != quota:
        raise ValueError("Different case quotas")
    reports = result["context_pack"].get("prior_verification_reports", [])
    aliases = {r["report_ref"]: f"R{i}" for i, r in enumerate(reports, 1) if r.get("report_ref")}
    # Bind execution identity to the Host dispatch, including HVA reassignments.
    dispatch = {}
    for event in result["diagnosis_trace"]:
        if event["kind"] in {"llm_started", "llm_retry"}:
            call = event["payload"]
            if call.get("sdk_body_sha256") and call.get("actor"):
                dispatch[call["sdk_body_sha256"]] = call["actor"]
    attempts = []
    first_gda = None
    actor_labels = {}

    rows = []
    previous = {}
    observations = {}
    reads = Counter()
    for path in sorted((folder / "sdk").glob("*-request.json")):
        seq = int(path.name.split("-")[0])
        envelope = read(path)
        wire = envelope["body"]
        messages = wire["messages"]
        user = json.loads(messages[-1]["content"])
        if settings(wire) != settings(first) or (
            seq == 1 and user["remaining_resources"] != limits
        ):
            raise ValueError(f"Different model or initial lease at {seq}")
        m = measure(path)
        role = m["role"]
        row = {
            k: m[k]
            for k in (
                "role",
                "workbench",
                "sdk",
                "raw",
                "observations",
                "core_route",
                "overlap",
                "extra_reports",
                "extra_handoffs",
                "legacy_views",
                "command_lists",
                "duplicate_materials",
                "management",
                "admission",
            )
        }
        row["seq"] = seq
        calls_sent = [
            call["id"]
            for message in messages
            if message["role"] == "assistant"
            for call in message.get("tool_calls") or ()
        ]
        tools = [message for message in messages if message["role"] == "tool"]
        row["paired"] = calls_sent == [message["tool_call_id"] for message in tools]
        row["history_rejection_codes"] = [
            item["code"]
            for message in tools
            if (item := json.loads(message["content"])).get("status") == "REJECTED"
            and item.get("code")
        ]
        # Compare intervals only within one execution identity. A fresh HVA has its own grants.
        identity = dispatch[envelope["body_sha256"]]
        row["actor"] = actor_labels.setdefault(identity, len(actor_labels) + 1)
        if role == "gda" and first_gda is None:
            first_gda = {
                k: user[k]
                for k in (
                    "remaining_llm_calls",
                    "remaining_supervisor_turns",
                    "remaining_case_seconds",
                )
            }
        row["raw_after_dispatch"] = (
            user.get("remaining_after_planned_dispatch") or user.get("remaining_resources") or {}
        ).get("MODEL_RAW_BYTES")
        visible = defaultdict(list)
        spans_by_ref = {}
        for span in material_ranges(user):
            spans_by_ref[span["ref"]] = span
            visible[span["ref"], span["stream"]].append((span["start_byte"], span["end_byte"]))
        row["resident"] = []
        for (ref, stream), spans in visible.items():
            if ref not in observations:
                item = spans_by_ref[ref]
                observations[ref] = {
                    "index": len(observations) + 1,
                    "device": item.get("device"),
                    "command": item.get("command"),
                }
            row["resident"].append([observations[ref]["index"], stream, sorted(spans)])
        lost = 0
        for key, ranges in previous.get(identity, {}).items():
            for a, b in ranges:
                lost += b - a - sum(max(0, min(b, y) - max(a, x)) for x, y in visible.get(key, ()))
        previous[identity] = visible
        row["missing_prior_bytes"] = lost
        row["report_bodies"] = [
            aliases.get(obj["report_ref"], "unindexed")
            for message in messages
            if message["role"] in ("user", "tool")
            for obj in objects(json.loads(message["content"]))
            if "report_ref" in obj and "rationale" in obj
        ]
        feedback = user.get("admission_feedback") or {}
        row["destination_feedback"] = "destination" in json.dumps(feedback).lower()
        row["destination_missing"] = "destination is required" in json.dumps(
            feedback
        ).lower() or any(
            "destination is required" in message["content"].lower() for message in tools
        )
        response = path.with_name(path.name.replace("-request", "-response"))
        reply = read(response) if response.exists() else {}
        row["http"] = reply.get("http_status")
        choices = (reply.get("body") or {}).get("choices") or []
        calls = choices[0]["message"].get("tool_calls") or [] if choices else []
        row["actions"] = [call["function"]["name"] for call in calls]
        for call in calls:
            fn = call["function"]
            try:
                args = json.loads(fn["arguments"])
            except ValueError:
                continue
            if fn["name"] == "observe":
                reads[args.get("device", "unknown")] += 1
            if fn["name"] == "respond":
                attempts.append(
                    {
                        "seq": seq,
                        "decision": args.get("decision"),
                        "anchors": [
                            {
                                "fault_reason": a.get("fault_reason"),
                                "destination": a.get("destination"),
                                "reports": [
                                    aliases.get(r, "unindexed") for r in item.get("reports", [])
                                ],
                            }
                            for item in args.get("selected", [])
                            for a in [item.get("anchor") or {}]
                        ],
                    }
                )
        rows.append(row)
    settled = [item for item in cost if item["event"] == "settled"]
    usage = {k: sum(x[k] for x in settled) for k in ("prompt_tokens", "completion_tokens")}
    usage.update(
        settled=len(settled),
        spent_uncached_usd=str(
            (
                usage["prompt_tokens"] * Decimal(config["input_rate"])
                + usage["completion_tokens"] * Decimal(config["output_rate"])
            )
            / 1000000
        ),
    )
    events = result["diagnosis_trace"]
    rejections = [e["payload"] for e in events if e["kind"] == "diagnosis_turn_rejected"]
    scope = result["context_pack"].get("scoping_result") or {}
    start = next(e["payload"] for e in events if e["kind"] == "diagnosis_started")
    if start["case_wall_time_limit_seconds"] is not None or start["llm_call_limit"] is not None:
        raise ValueError("Unexpected Case deadline or call limit")
    if settled and Decimal(usage["spent_uncached_usd"]) != Decimal(
        settled[-1]["spent_uncached_usd"]
    ):
        raise ValueError("Token totals disagree with the ledger")
    return {
        "run": folder.name,
        "price": config,
        "has_terminal_result": (folder / f"{folder.name}.json").is_file(),
        "runtime": next(
            e["payload"]["runtime"] for e in events if e["kind"] == "diagnosis_started"
        ),
        "first_gda": first_gda,
        "trigger": result["termination"]["trigger"],
        "model": settings(first),
        "cost": usage,
        "status": result["status"],
        "decision": result["diagnostic_decision"],
        "stop": result["termination"]["stop_code"],
        "budget_used": result["termination"]["verification_budget_used"],
        "scoping": {
            k: scope.get(k)
            for k in ("model_calls", "physical_reads", "outcome", "stop_reason", "return_trigger")
        },
        "roles": {
            role: {
                "requests": len(group),
                "median_workbench": median(x["workbench"] for x in group),
                "peak_raw": max(x["raw"] for x in group),
            }
            for role in sorted({r["role"] for r in rows})
            for group in [[r for r in rows if r["role"] == role]]
        },
        "totals": {
            k: sum(r[k] for r in rows)
            for k in (
                "sdk",
                "workbench",
                "raw",
                "overlap",
                "extra_reports",
                "extra_handoffs",
                "legacy_views",
                "command_lists",
                "duplicate_materials",
                "management",
                "missing_prior_bytes",
            )
        },
        "observe_calls_by_device": dict(reads),
        "reports": [
            {
                "label": aliases.get(r.get("report_ref")),
                **{
                    key: r.get(key)
                    for key in (
                        "status",
                        "coverage",
                        "execution_outcome",
                        "delivered",
                        "applicable",
                        "eligible_for_rca",
                        "adopted_in_revise",
                        "adopted_in_response",
                    )
                },
            }
            for r in reports
        ],
        "responses": attempts,
        "rejections": [
            {
                "code": (p.get("admission_issue") or {}).get("code"),
                "field": (p.get("admission_issue") or {}).get("field_path"),
                "destination_missing": "destination is required" in (p.get("reason") or "").lower(),
            }
            for p in rejections
        ],
        "observations": list(observations.values()),
        "requests": rows,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folders", type=Path, nargs="+")
    p.add_argument("--baseline", type=Path, default=Path(".anthill/ctbench/20261212-125220-Q37"))
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    ids = [read_run(f)["case_id"] for f in args.folders]
    if len(set(ids)) != len(ids):
        raise ValueError("Repeated Case")
    data = [analyze(folder, args.baseline) for folder in args.folders]
    args.output.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
