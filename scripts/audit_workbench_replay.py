"""Compare Q37 SDK traffic without exporting captured material or model text."""

import argparse
import asyncio
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

from pydantic_core import to_json
from run_p3_stabilization_replay import replay

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource
from anthill.ctbench.sdk_audit import _request_sizes
from anthill.diagnosis.agents.workbench import project_request


def objects(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from objects(item)
    elif isinstance(value, list):
        for item in value:
            yield from objects(item)


def measure(path):
    data = json.loads(path.read_bytes())
    body = data.get("body", data)
    metrics = _request_sizes(body)
    messages = body["messages"]
    parts = [
        (m["role"], json.loads(m["content"])) for m in messages if m["role"] in ("user", "tool")
    ]
    current = parts[-1][1]
    view = current.get("context_pack", current.get("context", {}))
    fields = {
        k: len(to_json(v)) for k, v in current.items() if k not in ("context_pack", "context")
    }
    fields.update({"view." + k: len(to_json(v)) for k, v in view.items()})
    rows = [o for _, part in parts for o in objects(part)]
    keys = Counter(k for row in rows for k in row)
    intervals = defaultdict(list)
    core = []
    reports = []
    handoffs = []
    for role, part in parts:
        for row in objects(part):
            if "report_ref" in row and "rationale" in row:
                reports.append((role, row["report_ref"], row.get("target_version")))
            if row.get("primitive") == "HANDOFF" and "payload" in row:
                handoffs.append(row["message_id"])
            if row.get("observation_id") and {"text", "start_byte", "end_byte"} <= row.keys():
                add(intervals, core, row["observation_id"], row, row.get("stream", "stdout"), row)
            if str(row.get("ref", "")).startswith("obs:"):
                for stream, spec in row.get("streams", {"stdout": row}).items():
                    for span in spec.get("ranges", ()):
                        if "text" in span:
                            add(intervals, core, row["ref"], row, stream, span)
    duplicate = 0
    for spans in intervals.values():
        end = 0
        for a, b in sorted(spans):
            duplicate += max(0, min(b, end) - a)
            end = max(end, b)
    old = [
        {row["observation_id"] for row in rows if "observation_id" in row}
        for rows in (
            view.get("observation_summary", ()),
            view.get("evidence_catalog", ()),
            current.get("evidence_working_set", ()),
        )
    ]
    material_ids = [row["ref"] for row in view.get("materials", ())]
    commands = current.get("executable_read_targets", {}).get("READ_CLI", ())
    calls = [
        call
        for message in messages
        if message["role"] == "assistant"
        for call in message.get("tool_calls") or ()
    ]
    return dict(
        native_tools=[call["function"]["name"] for call in calls],
        paired_results=sum(role == "tool" for role, _ in parts),
        command_devices=len({item["device"] for item in commands}),
        command_pairs=len(commands),
        observations=len(set.union(*old, set(material_ids))),
        triplicated_observations=len(set.intersection(*old)),
        duplicate_materials=len(material_ids) - len(set(material_ids)),
        admission=(current.get("admission_feedback") or {}).get("code"),
        role=metrics["role"],
        workbench=metrics["workbench_bytes"],
        last_user=len(messages[-1]["content"].encode()),
        sdk=len(to_json(body)),
        fields=fields,
        raw=metrics.get("wire_raw_window_bytes", metrics["raw_window_bytes"]),
        overlap=duplicate,
        core_route=sorted(core),
        legacy_views=sum(
            keys[k] for k in ("observation_summary", "evidence_working_set", "evidence_catalog")
        ),
        management=sum(
            keys[k]
            for k in (
                "receipt_id",
                "blob_digest",
                "slice_digest",
                "digest",
                "next_delivery",
                "pending_delivery",
            )
        ),
        command_lists=keys["executable_read_targets"],
        reports=[r[0] for r in reports],
        extra_reports=len(reports) - len({(ref, str(version)) for _, ref, version in reports}),
        handoffs=len(handoffs),
        extra_handoffs=len(handoffs) - len(set(handoffs)),
    )


def add(intervals, core, ref, item, stream, span):
    interval = (span["start_byte"], span["end_byte"])
    intervals[ref, stream].append(interval)
    if item.get("device") == "CORE_SW_01" and item.get("command") == "display ip routing-table":
        core.append(interval)


def consumption(path):
    reports = json.loads(path.read_bytes())["context_pack"]["prior_verification_reports"]
    return [
        {
            k: r[k]
            for k in (
                "status",
                "coverage",
                "delivered",
                "applicable",
                "eligible_for_rca",
                "adopted_in_revise",
                "adopted_in_response",
            )
            if k in r
        }
        for r in reports
    ]


def check_recorded_reports(archive):
    """Hold the original report and tool exchanges fixed, including unanswered requests."""
    checks = []
    for path in sorted((archive / "sdk").glob("*-request.json")):
        messages = json.loads(path.read_bytes())["body"]["messages"]
        current = json.loads(messages[-1]["content"])
        reports = current.get("context_pack", {}).get("verification_reports", ())
        if not reports:
            continue
        # Exercise only the communication subview. Other historical fields are
        # not valid Host inputs for the new material projection.
        payload = {"context_pack": {"verification_reports": reports}}
        projected = project_request(messages, payload)
        restored = project_request([messages[-1]], payload)
        for report in reports:

            def copies(wire, report=report):
                return sum(
                    1
                    for message in wire
                    if message["role"] in {"user", "tool"}
                    for row in objects(json.loads(message["content"]))
                    if row.get("report_ref") == report["report_ref"]
                    and row.get("rationale") == report["rationale"]
                )

            assert copies(projected) == copies(restored) == 1
            assert json.loads(restored[-1]["content"]) == payload
            assert [m for m in messages if m["role"] == "assistant"] == [
                m for m in projected if m["role"] == "assistant"
            ]
            checks.append(
                {
                    "seq": int(path.name[:4]),
                    "original": copies(messages),
                    "with_history": copies(projected),
                    "without_history": copies(restored),
                }
            )
    return checks


def check_prefix(archive, directory, original, replayed):
    """Require the recorded responses and original quotas, excluding the controlled tail."""

    def request(root, number):
        wire = json.loads((root / f"{number:04d}-request.json").read_bytes())
        return json.loads(wire.get("body", wire)["messages"][-1]["content"])

    def calls(response):
        message = response["choices"][0]["message"]
        return [(c["id"], c["function"]["name"]) for c in message["tool_calls"]]

    sdk = archive / "sdk"
    count = 0
    for number in range(1, 39):
        name = f"{number:04d}-response.json"
        expected = calls(json.loads((sdk / name).read_bytes())["body"])
        if not expected or calls(json.loads((directory / name).read_bytes())) != expected:
            raise ValueError(f"Recorded response mismatch at {number}")
        count += len(expected)

    limits = original["termination"]["verification_budget_limits"]
    if replayed["termination"]["verification_budget_limits"] != limits:
        raise ValueError("Case quotas differ from the original capture")
    initial = request(sdk, 1)["remaining_resources"]
    seen = request(directory, 1)["remaining_resources"]
    if (
        seen.keys() != initial.keys()
        or any(seen[key] != value for key, value in initial.items() if key != "seconds")
        or not 0 <= initial["seconds"] - seen["seconds"] < 1
    ):
        raise ValueError("Initial Scoping quotas differ from the original capture")
    entry = request(sdk, 22)
    actual = request(directory, 22)
    gda = {
        k: entry[k]
        for k in ("remaining_llm_calls", "remaining_supervisor_turns", "remaining_case_seconds")
    }
    if any(actual[k] != v for k, v in gda.items()):
        raise ValueError("GDA entrance budgets differ from the original capture")
    for case in (original, replayed):
        finished = [
            event["payload"]["outcome"]
            for event in case["diagnosis_trace"]
            if event["kind"] == "llm_finished"
        ]
        if finished[:38] != ["RECEIVED"] * 38:
            raise ValueError("Incomplete Host response sequence")
    return {
        "recorded_responses": 38,
        "matched_tool_calls": count,
        "verification_budget_limits": limits,
        "initial_scoping": initial,
        "gda_entry": gda,
        "rejections": {
            key: [
                e["payload"]["admission_issue"]["code"]
                for e in case["diagnosis_trace"]
                if e["kind"] == "diagnosis_turn_rejected"
            ]
            for key, case in (("before", original), ("after", replayed))
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--archive", type=Path, default=Path(".anthill/ctbench/20261212-125220-Q37")
    )
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    archived = json.loads((args.archive / f"{args.archive.name}.json").read_bytes())
    if args.replay:
        args.capture_root = Path("CTBench_question/37")
        first = json.loads((args.archive / "sdk/0001-request.json").read_bytes())["body"]
        limits = json.loads(first["messages"][-1]["content"])["remaining_resources"]
        args.model = first["model"]
        args.quotas = {
            BudgetResource(k): v
            for k, v in archived["termination"]["verification_budget_limits"].items()
        }
        args.disable_query_reuse = False
        args.stop_after = 38
        args.no_case_deadline = True
        # An earlier legal Host stop is a measured outcome. Do not force
        # admission of another call merely to match the recorded length.
        args.continuation = lambda *_: [
            (
                "respond",
                {"decision": "abstain", "summary": "Controlled stop after the recorded prefix."},
            )
        ]
        args.scoping_limits = ScopingLimits(
            max_calls=limits["LLM_CALL"],
            max_reads=limits["NETWORK_READ"],
            max_accesses=limits["EVIDENCE_ACCESS"],
            max_raw_bytes=limits["MODEL_RAW_BYTES"],
            seconds=limits["seconds"],
            wide_topology=True,
        )
        asyncio.run(replay(args))
    pairs = []
    for path in sorted(args.run_dir.glob("*-request.json")):
        seq = int(path.name.split("-")[0])
        if seq > 38:
            break
        before = measure(args.archive / "sdk" / path.name)
        after = measure(path)
        if before["role"] != after["role"]:
            raise ValueError(f"Role mismatch at {seq}")
        pairs.append(dict(seq=seq, before=before, after=after))
    if [p["seq"] for p in pairs] != list(range(1, 39)):
        raise ValueError("Expected all 38 recorded requests")
    result = json.loads((args.run_dir / "result.json").read_bytes())
    summary = {
        "prefix": check_prefix(args.archive, args.run_dir, archived, result),
        "paired_requests": len(pairs),
        "replay_status": result["status"],
        "stop_code": result["termination"].get("stop_code"),
        "controlled_stop": (args.run_dir / "0039-controlled-response.json").exists(),
    }
    for side in ("before", "after"):
        rows = [p[side] for p in pairs]
        summary[side] = {
            k: sum(row[k] for row in rows)
            for k in (
                "workbench",
                "last_user",
                "sdk",
                "raw",
                "overlap",
                "legacy_views",
                "triplicated_observations",
                "duplicate_materials",
                "management",
                "command_lists",
                "extra_reports",
                "extra_handoffs",
            )
        }
        summary[side]["median_workbench"] = {
            role: median(r["workbench"] for r in rows if r["role"] == role)
            for role in sorted({r["role"] for r in rows})
        }
    summary["before"]["reports"] = consumption(args.archive / f"{args.archive.name}.json")
    summary["after"]["reports"] = consumption(args.run_dir / "result.json")
    recovered = json.loads((args.run_dir / "recovered.json").read_bytes())
    summary["recovered_reports_equal"] = (
        result["context_pack"]["prior_verification_reports"]
        == recovered["current_epistemic"]["verification_reports"]
    )
    summary["same_tool_sequence"] = all(
        pair["before"]["native_tools"] == pair["after"]["native_tools"] for pair in pairs
    )
    summary["all_tools_paired"] = all(
        len(p["after"]["native_tools"]) == p["after"]["paired_results"] for p in pairs
    )
    summary["isolated_report_projection"] = check_recorded_reports(args.archive)
    print(summary)
    args.output.write_text(
        json.dumps(dict(summary=summary, requests=pairs), indent=2, ensure_ascii=False) + "\n"
    )


if __name__ == "__main__":
    main()
