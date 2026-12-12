"""Check real SDK recordings against isolated Q37 replay databases and SDK requests."""

import argparse
import asyncio
import json
from collections import Counter
from pathlib import Path

from audit_workbench_live import read, settings
from audit_workbench_replay import measure
from ctbench_p2_inputs import StaticReplay

from anthill.case.application import VerificationCaseApplication
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.network import READ_CLI
from anthill.ctbench.session import CTBenchEnvironment
from anthill.diagnosis.agents.workbench import material_ranges
from anthill.network.capabilities import CapabilityRegistry


async def recover(folder, case_id, *, revoke=False):
    """Reopen the recorded transaction with the current Host, including a negative control."""
    store = SQLiteDomainStore(folder / "state.sqlite3", read_only=True)
    with store.transaction(write=False) as tx:
        task = tx.get(case_id).task
        rows = tx.observations(case_id)
    devices = task.readable_devices
    if revoke:
        failed = {
            row.device
            for row in rows
            if row.status is ObservationStatus.FAILED
            and not row.raw_output_refs
            and row.raw_archive_status == "UNAVAILABLE"
        }
        assert failed
        devices = devices - failed
    app = VerificationCaseApplication(
        environment=CTBenchEnvironment(
            StaticReplay({}, question_number=37, devices=tuple(devices)), 37
        ),
        domain_store=store,
        allow_model_raw_output=True,
        capabilities=CapabilityRegistry(()),
        host_policy=HostPolicy(readable_devices=devices, allowed_operations={READ_CLI}),
    )
    return await app.recover_diagnosis(
        case_id,
        current_epochs=ContextEpochs(
            config_epoch=rows[0].payload["config_epoch"],
            state_epoch=rows[0].payload["state_epoch"],
        ),
    )


def calls(body):
    return body["choices"][0]["message"]["tool_calls"]


def argument(path):
    [call] = calls(read(path))
    assert call["function"]["name"] == "respond"
    return json.loads(call["function"]["arguments"])


def audit(root, directory, run, *, omit=False, capped=False):
    name = f"run-{run:02d}"
    sdk = root / name / "sdk"
    folder = directory / name
    result = read(folder / "result.json")
    recovered = asyncio.run(recover(folder, result["case_id"]))
    assert not read(folder / "metrics.json")["errors"]
    assert result["diagnostic_decision"] == recovered["diagnostic_decision"]
    assert result["diagnosis_result"] == recovered["diagnosis_result"]
    reports = result["context_pack"]["prior_verification_reports"]
    assert reports == recovered["current_epistemic"]["verification_reports"]
    events = result["diagnosis_trace"]

    def payloads(kind):
        return [e["payload"] for e in events if e["kind"] == kind]

    limits = result["termination"]["verification_budget_limits"]
    assert limits["MODEL_RAW_BYTES"] == (131072 if capped else None)
    assert limits["ARCHIVE_SCAN_BYTES"] == 64 * 1024 * 1024
    rows = []
    seen = {}
    old_calls = 0
    config = {}
    for path in sorted(folder.glob("*-request.json")):
        seq = int(path.name[:4])
        source = seq + 3 if omit and seq >= 21 else seq
        control = run == 2 and seq in (38, 39)
        wire = read(path)
        current = measure(path)
        messages = wire["messages"]
        assert [c["id"] for m in messages for c in (m.get("tool_calls") or [])] == [
            m["tool_call_id"] for m in messages if m["role"] == "tool"
        ]
        for key in (
            "overlap",
            "duplicate_materials",
            "extra_reports",
            "extra_handoffs",
            "management",
            "command_lists",
            "legacy_views",
        ):
            assert not current[key], (name, seq, key)
        before = {}
        if not control:
            recorded = sdk / f"{source:04d}-request.json"
            # Use original pre-redaction byte counts, not the shorter archived strings.
            envelope = read(recorded)
            before = envelope["components"]
            assert settings(wire) == settings(envelope["body"])
            assert current["role"] == before["role"]
            actual = calls(read(folder / f"{seq:04d}-response.json"))
            archived = calls(read(sdk / f"{source:04d}-response.json")["body"])
            assert [(c["id"], c["function"]["name"]) for c in actual] == [
                (c["id"], c["function"]["name"]) for c in archived
            ]
            old_calls += len(actual)
        user = json.loads(messages[-1]["content"])
        role = current["role"]
        if role == "gda":
            balance = user["remaining_after_planned_dispatch"]["MODEL_RAW_BYTES"]
            assert balance == 0 if capped else balance is None
        ranges = material_ranges(user)
        coords = {(r["ref"], r["stream"], r["start_byte"], r["end_byte"]) for r in ranges}
        # These recordings each have at most one HVA assignment.
        for ref, stream, a, b in seen.get(role, ()):
            assert (
                sum(
                    max(0, min(y, b) - max(x, a))
                    for oid, s, x, y in coords
                    if oid == ref and stream == s
                )
                == b - a
            )
        seen[role] = coords
        if run == 2 and role in ("gda", "hva"):
            config[seq] = [
                r
                for r in ranges
                if r.get("device") == "BJHQ_CSR1000V_GW_01"
                and r.get("command") == "show running-config"
            ]
        rows.append(
            dict(
                sequence=seq,
                recorded=None if control else source,
                role=role,
                workbench_before=before.get("workbench_bytes"),
                workbench=current["workbench"],
                raw_before=before.get("wire_raw_window_bytes", before.get("raw_window_bytes")),
                raw=current["raw"],
                reports=current["reports"],
                required_stop=user.get("required_stop"),
                config=[[r["start_byte"], r["end_byte"]] for r in config.get(seq, ())],
            )
        )
    gda = [p for p in payloads("evidence_access") if "general" in p["actor"]]
    rejects = [
        (p.get("admission_issue") or {}).get("code") for p in payloads("diagnosis_turn_rejected")
    ]
    if not capped:
        assert not any("MODEL_RAW_BYTES_EXHAUSTED" in str(p) for p in gda)
    expected = {1: 35 if capped else 31 if omit else 23, 2: 39, 3: 28}
    assert len(rows) == expected[run]
    if run == 1 and not omit and not capped:
        assert rows[-1]["required_stop"] == "NO_PROGRESS" and result["status"] == "STOPPED"
    elif run != 2:
        assert result["diagnostic_decision"] == "partial"
    if run == 2:
        assert "CONFIGURATION_ANCHOR_RANGE_MISMATCH" in rejects
        old = argument(folder / "0037-response.json")
        new = argument(folder / "0038-controlled-response.json")
        anchor = old["selected"][0]["anchor"]
        for seq in (25, 29, 35, 36, 37, 38):
            assert [(r["start_byte"], r["end_byte"]) for r in config[seq]] == [
                (0, 4096),
                (4096, 8192),
                (8192, 10144),
            ]
        assert anchor["evidence"] == config[37][2]["evidence_ref"]
        middle = config[37][1]
        for actor in ("diagnosis.general:", "assignment:"):
            assert any(
                actor in p["actor"]
                and p["substantive"]
                and p["evidence_ref"] == middle["evidence_ref"]
                for p in payloads("evidence_window_delivered")
            )
        anchor["evidence"] = middle["evidence_ref"]
        assert old == new
        problems = [
            [e["code"] for e in p["admission_issue"]["errors"]]
            for p in payloads("diagnosis_turn_rejected")
            if p.get("admission_issue")
        ]
        other = "SELECTED_HYPOTHESIS_IS_ALTERNATIVE"
        assert problems[-2:] == [["CONFIGURATION_ANCHOR_RANGE_MISMATCH", other], [other]]
        new["alternatives"] = []
        assert new == argument(folder / "0039-controlled-response.json")
        assert result["diagnostic_decision"] == "complete"
        assert reports[0]["eligible_for_rca"] and not recovered["invalid_result_refs"]
        revoked = asyncio.run(recover(folder, result["case_id"], revoke=True))
        assert reports[0]["report_ref"] in revoked["invalid_result_refs"]
    return dict(
        run=name,
        original_cap=capped,
        skipped=[21, 22, 23] if omit else [],
        recorded_responses=sum(r["recorded"] is not None for r in rows),
        recorded_calls=old_calls,
        status=result["status"],
        recovery=recovered["result_applicability"],
        revoked_recovery=revoked["result_applicability"] if run == 2 else None,
        decision=result["diagnostic_decision"],
        controlled_responses=[r["sequence"] for r in rows if r["recorded"] is None],
        raw_budget_rejections=sum(p.get("code") == "MODEL_RAW_BYTES_EXHAUSTED" for p in gda),
        rejections=rejects,
        raw_charged=result["termination"]["verification_budget_used"]["MODEL_RAW_BYTES"],
        gda_access=Counter(p["status"] for p in gda),
        reports=[
            {
                k: r.get(k)
                for k in (
                    "coverage",
                    "delivered",
                    "applicable",
                    "eligible_for_rca",
                    "adopted_in_revise",
                    "adopted_in_response",
                )
            }
            for r in reports
        ],
        requests=rows,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--root", type=Path, default=Path(".anthill/ctbench/20261212-170548-Q37-workbench")
    )
    args = parser.parse_args()
    runs = [audit(args.root, args.directory, i) for i in (1, 2, 3)]
    runs.append(audit(args.root, Path(f"{args.directory}-control"), 1, omit=True))
    runs.append(audit(args.root, Path(f"{args.directory}-cap"), 1, capped=True))
    print(json.dumps(runs, ensure_ascii=False, indent=2))
