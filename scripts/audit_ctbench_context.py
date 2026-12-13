"""Summarize private SDK samples and authoritative CTBench Case journals."""

import argparse
import json
from collections import Counter, defaultdict
from hashlib import file_digest
from pathlib import Path

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def _sha(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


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
        phase = "execution" if tx.execution(case_id)[0] else "INITIALIZATION"
        _, budget = tx.budget(case_id, phase)

    journal = [(index, row) for index, row in enumerate(events, 1)]
    initialized = next((row for _, row in journal if row["kind"] == "initialized"), {})
    terminal = next((row for _, row in reversed(journal)
                     if row["kind"] in {"finished", "stopped"}), {})

    used = defaultdict(Counter)
    usage_records = []
    for seq, event in journal:
        if event["kind"] not in {"provider_response", "provider_failure"}:
            continue
        payload = event["payload"]
        role = payload.get("role")
        role_usage = used[role]
        role_usage["recorded_attempts"] += 1
        if (tokens := payload.get("usage_tokens")) is not None:
            role_usage["reported_tokens"] += tokens
            role_usage["usage_reported_attempts"] += 1
        usage_records.append({
            "sequence": seq, "role": role, "actor": payload.get("actor"),
            "outcome": event["kind"], "request_sha256": payload.get("wire_sha256"),
            "usage_tokens": tokens,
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
    sample_counts = Counter(row["body_sha256"] for row in manifests
                            if row["file"].endswith("-request.json"))
    recorded = Counter(row["request_sha256"] for row in usage_records if row["request_sha256"])
    sequences = defaultdict(list)
    for seq, event in journal:
        sequences[event["kind"]].append(seq)
    return {
        "case_id": case_id, "status": case.status.value, "runtime": initialized.get("runtime"),
        "scenario_id": initialized.get("scenario_id"), "scope_devices": sorted(scope.observation_targets),
        "usage": dict(used), "attempts": usage_records,
        "stop": {key: terminal.get(key) for key in ("kind", "outcome", "reason_code")},
        "budget_stage": phase, "budget_used": budget.used, "budget_limits": budget.limits,
        "observations": len(observations),
        "event_counts": {kind: len(ids) for kind, ids in sequences.items()},
        "event_sequences": dict(sequences),
        "artifacts": {path.name: _sha(path) for path in (db, result_path, directory / "public_question.json")
                      if path.is_file()},
        "sdk": manifests, "recorded_wire_hashes_missing_sample": sum((recorded - sample_counts).values()),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="+", type=Path)
    args = parser.parse_args()
    print(json.dumps({path.name: summarize(path) for path in args.directories}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
