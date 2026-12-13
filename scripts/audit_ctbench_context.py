"""Summarize private SDK samples and authoritative CTBench Case journals."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import file_digest
from pathlib import Path

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def _sha(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _cost(start: str, usage: dict) -> float | None:
    fields = (
        usage.get("prompt_tokens"), usage.get("prompt_tokens_details", {}).get("cached_tokens"),
        usage.get("completion_tokens"),
    )
    if any(value is None for value in fields):
        return None
    prompt, cache, output = fields
    utc = datetime.fromisoformat(start).astimezone(timezone.utc)
    weekdays_peak = utc.weekday() < 5 and (1 <= utc.hour < 4 or 6 <= utc.hour < 10)
    rate = 2 if weekdays_peak else 1
    return ((prompt - cache) * 0.15 + cache * 0.003 + output * 0.60) * rate / 1_000_000


def summarize(directory: Path) -> dict:
    db = directory / "state.sqlite3"
    result_path = directory / f"{directory.name}.json"
    sdk_paths = sorted((directory / "sdk").glob("*.json"))
    with SQLiteDomainStore(db, read_only=True).transaction(write=False) as tx:
        [case_id] = tx.case_ids()
        case = tx.get(case_id)
        scope = tx.scope(case_id)
        events = tx.diagnosis_events(case_id)
        observations = tx.observations(case_id)
        _, budget = tx.budget(case_id, "VERIFICATION")

    def selected(kind: str) -> list[tuple[int, dict]]:
        return [(index, row["payload"]) for index, row in enumerate(events, 1) if row["kind"] == kind]

    _, run = selected("diagnosis_started")[0]
    stops = selected("diagnosis_stopped")
    stop = stops[-1][1] if stops else {}
    started = {row["call_id"]: (seq, row) for seq, row in selected("llm_started")}
    used = defaultdict(Counter)
    usage_records = []
    for seq, finish in selected("llm_finished"):
        start_seq, start = started[finish["call_id"]]
        provider_usage = finish.get("usage") or {}
        role = start["role"]
        role_usage = used[role]
        role_usage["attempts"] += 1
        fields = {
            "input_tokens": provider_usage.get("prompt_tokens"),
            "cached_tokens": provider_usage.get("prompt_tokens_details", {}).get("cached_tokens"),
            "output_tokens": provider_usage.get("completion_tokens"),
            "estimated_usd": _cost(events[start_seq - 1]["recorded_at"], provider_usage),
        }
        for key, amount in fields.items():
            if amount is not None:
                role_usage[key] += amount
                role_usage[f"{key}_reported_attempts"] += 1
        usage_records.append({
            "dispatch_seq": start_seq, "finish_seq": seq, "role": role, "invocation": start.get("invocation"),
            "assignment_ref": start.get("assignment_ref"), "attempt": start.get("transport_attempt"),
            "outcome": finish["outcome"], "request_sha256": start.get("sdk_body_sha256"), **fields,
        })
    manifests = []
    for path in sdk_paths:
        content = json.loads(path.read_bytes())
        manifests.append({
            "file": path.name, "sha256": _sha(path),
            **{key: content[key] for key in (
                "body_sha256", "body_bytes", "components", "http_status", "body_status",
            ) if key in content},
        })
    sample_counts = Counter(row["body_sha256"] for row in manifests if row["file"].endswith("-request.json"))
    unarchived = Counter(row["sdk_body_sha256"] for _, row in started.values()) - sample_counts
    event_kinds = (
        "scoping_result", "cognition_committed", "verification_assignment", "verification_started",
        "verification_report", "verification_report_delivered", "diagnosis_knowledge_delivered",
        "evidence_window_delivered", "diagnosis_turn_rejected", "diagnosis_correction",
        "verification_action_result", "diagnosis_stopped",
    )
    return {
        "case_id": case_id, "status": case.status.value, "runtime": run["runtime"],
        "scenario_id": run["scenario_id"], "scope_devices": sorted(scope.observation_targets),
        "usage": dict(used), "attempts": usage_records,
        "stop": {key: stop.get(key) for key in ("reason", "stop_code", "system_stop_code", "terminal_action")},
        "budget_used": budget.used, "budget_limits": budget.limits,
        "observations": len(observations),
        "event_counts": dict(Counter(row["kind"] for row in events)),
        "event_sequences": {kind: [seq for seq, _ in selected(kind)] for kind in event_kinds},
        "artifacts": {path.name: _sha(path) for path in (db, result_path, directory / "public_question.json")
                      if path.is_file()},
        "sdk": manifests, "dispatches_missing_request_sample": sum(unarchived.values()),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="+", type=Path)
    args = parser.parse_args()
    print(json.dumps({path.name: summarize(path) for path in args.directories}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
