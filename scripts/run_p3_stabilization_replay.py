"""Replay recorded tool calls through the CTBench Host and an offline SDK."""

import argparse
import asyncio
import json
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx
import openai
from ctbench_p1 import response as controlled_response
from ctbench_p2_inputs import StaticReplay, recorded_fixture_db, sdk_record
from run_ctbench import _diagnose

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.application import DEFAULT_QUOTAS, VerificationCaseApplication
from anthill.case.evidence_access import EvidenceAccess
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.orchestration.report_admission import delivered_report_refs
from anthill.case.sqlite_schema import SCHEMA_VERSION
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.observations import ObservationRecord
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment, capture_commands
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.raw_outputs import RawOutputStore


def dump(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def observation_key(row):
    return row.device, row.request.args.get("command"), tuple(
        ref.digest for ref in row.raw_output_refs if ref.stream == "stdout"
    )


def span_key(row):
    from hashlib import sha256

    if "text" in row:
        return (row["ref"], row["stream"], row["start_byte"], row["end_byte"],
                sha256(row["text"].encode()).hexdigest())
    return tuple(row[key] for key in ("observation_id", "stream", "start_byte", "end_byte",
                                      "slice_digest"))


def recorded_hypotheses(events):
    return {row["ref"]: (row["mechanism"], tuple(row["fault_targets"]))
            for event in events if event["kind"] == "cognition_committed"
            for row in event["payload"]["hypotheses"]}


def recorded_claims(events):
    signatures = {}
    for event in events:
        if event["kind"] != "cognition_committed":
            continue
        for row in event["payload"]["claims"]:
            key = (row["producer"]["role"], row["statement"], row["version"])
            signatures.setdefault(row["ref"], set()).add(key)
    return signatures


def runtime_metrics(events):
    queries = [row["payload"] for row in events if row["kind"] == "evidence_access"
               and row["payload"]["operation"] in {"search", "query_topology"}
               and row["payload"]["status"] != "REJECTED"]
    return {
        "queries": len(queries),
        "query_backend_executions": sum(row.get("backend_executed", True) for row in queries),
        "query_reuses": sum(row["status"] == "REUSED_QUERY" for row in queries),
        "query_archive_scan_bytes": sum(row["usage"].get("ARCHIVE_SCAN_BYTES", 0) for row in queries),
        "first_delivery_raw_bytes": sum(row["payload"]["raw_bytes"] for row in events
                                        if row["kind"] == "evidence_window_delivered"),
        "dispatched_raw_bytes": sum(row["payload"]["raw_bytes"] for row in events
                                    if row["kind"] == "evidence_working_set_dispatched"),
        "scoping_progress": [row["payload"] for row in events if row["kind"] == "scoping_turn"
                             and "no_progress" in row["payload"]],
        "response_errors": [issue["code"] for row in events if row["kind"] == "diagnosis_turn_rejected"
                            for issue in row["payload"]["admission_issue"].get("errors", ())],
    }


def _recorded_replay_inputs(path: Path, case_id: str):
    """Use the committed historic fixture as inputs, not as a modern graph store."""
    with recorded_fixture_db(path) as (db, version):
        if version in {13, 14, 16, 17, 18}:
            [(record,)] = db.execute("SELECT payload FROM cases WHERE case_id = ?", (case_id,))
            observations = tuple(ObservationRecord.model_validate_json(payload) for (payload,) in db.execute(
                "SELECT payload FROM observations WHERE case_id = ? ORDER BY rowid", (case_id,),
            ))
            # Rebinding simulated replies only needs actual old IDs and canonical
            # endpoint identities, not v13 graph semantics or route values.
            node_objects = {
                node_id: ObjectRef.model_validate(json.loads(payload)["object"]).model_dump_json()
                for node_id, payload in db.execute(
                    "SELECT node_id, payload FROM topology_nodes WHERE case_id = ?", (case_id,),
                )
            }
            events = tuple(json.loads(payload) for (payload,) in db.execute(
                "SELECT payload FROM diagnosis_events WHERE case_id = ? ORDER BY sequence", (case_id,),
            ))
            return (
                CaseRecord.model_validate_json(record), observations, node_objects, events,
                RawOutputStore(path.with_name(f"{path.name}.raw_outputs"), case_id),
            )
    if version != SCHEMA_VERSION:
        raise ValueError(f"Unsupported offline fixture schema: {version}")
    source = SQLiteDomainStore(path, read_only=True)
    with source.transaction(write=False) as tx:
        return (
            tx.get(case_id), tx.observations(case_id),
            {row.id: row.object.model_dump_json() for row in tx.topology(case_id).nodes.values()},
            tx.diagnosis_events(case_id), source.raw_outputs(case_id),
        )


async def replay(args):
    archive = args.archive.resolve()
    args.run_dir.mkdir(mode=0o700)
    final = archive / f"{archive.name}.json"
    if not final.exists() and getattr(args, "stop_after", None) is not None:
        with recorded_fixture_db(archive / "state.sqlite3") as (db, _):
            [(case_id,)] = db.execute("SELECT case_id FROM cases")
        original = {"case_id": case_id}
    else:
        original = json.loads(final.read_text())
    public = json.loads((archive / "public_question.json").read_text())
    case = CTBenchCase(public["question_number"], public["scenario_id"], public["question"],
                       tuple(public["excluded_fault_devices"]))
    target = SQLiteDomainStore(args.run_dir / "state.sqlite3")
    case_id = original["case_id"]
    original_case, rows, original_nodes, original_events, source_archive = _recorded_replay_inputs(
        archive / "state.sqlite3", case_id,
    )
    original_observations = {row.observation_id: row for row in rows}
    archived_windows = {
        row["evidence_ref"]: row for event in original_events
        if event["kind"] == "evidence_window_delivered"
        and (row := event["payload"]).get("evidence_ref")
    }
    replies = {}
    for row in original_observations.values():
        metadata = row.payload["http_body_capture"]
        original_reply = source_archive.read_capture(
            metadata["digest"], metadata["captured_bytes"], account=lambda _: None,
        )
        body = json.loads(original_reply)
        replies[body["device_name"], body["command_executed"]] = original_reply

    unavailable_missing = getattr(args, "unavailable_missing", False)
    replay_client = StaticReplay(replies, unavailable_missing=unavailable_missing)
    environment = CTBenchEnvironment(replay_client)
    if case.question_number != 1:
        catalog = capture_commands(args.capture_root)
        if original_case.task.readable_devices != catalog.keys():
            raise ValueError("Replay command catalog differs from recorded Task read authorization")
        aliases = {device.upper(): device for device, _ in replies}
        replay_client = StaticReplay(
            replies, question_number=case.question_number,
            devices=tuple(aliases.get(device, device) for device in sorted(catalog)),
            unavailable_missing=unavailable_missing,
        )
        environment = CTBenchEnvironment(replay_client, case.question_number, catalog)
    archived_hypotheses = recorded_hypotheses(original_events)
    archived_claims = recorded_claims(original_events)
    trace = None
    requests = []
    errors = []
    stop_after = getattr(args, "stop_after", None)
    continuation = getattr(args, "continuation", None)
    continuation_transport = getattr(args, "continuation_transport", None)
    sdk = openai.AsyncOpenAI

    class TraceBinding:
        @staticmethod
        def bind_trace(current):
            nonlocal trace
            trace = current

        @staticmethod
        def role_call_limit(_):
            return None

    async def respond(request):
        sequence = len(requests) + 1
        try:
            wire = json.loads(request.content)
            role = wire["messages"][0]["content"].splitlines()[0]
            if stop_after is not None and sequence > stop_after:
                if continuation_transport is not None:
                    requests.append(role)
                    dump(args.run_dir / f"{sequence:04d}-request.json", wire)
                    reply = await continuation_transport(request, sequence, trace)
                    await reply.aread()
                    if reply.headers.get("content-type", "").startswith("application/json"):
                        dump(args.run_dir / f"{sequence:04d}-continuation-response.json", reply.json())
                    return reply
                if role != "# General Diagnosis Agent":
                    raise ValueError("A controlled prefix must end before a GDA response.")
                actions = continuation(wire, sequence - stop_after) if continuation else [("respond", {
                    "decision": "abstain", "summary": "Controlled stop after the recorded prefix.",
                })]
                reply = controlled_response(request, actions, sequence)
                requests.append(role)
                dump(args.run_dir / f"{sequence:04d}-request.json", wire)
                dump(args.run_dir / f"{sequence:04d}-controlled-response.json", reply.json())
                return reply
            recorded_sequence = getattr(args, "recorded_sequence", {}).get(sequence, sequence)
            recorded_wire = sdk_record(archive, recorded_sequence, "request")["body"]
            if role != recorded_wire["messages"][0]["content"].splitlines()[0]:
                raise ValueError(f"Request {sequence}: role order changed ({role})")
            payload = json.loads(wire["messages"][-1]["content"])
            response = sdk_record(archive, recorded_sequence, "response")["body"]
            with target.transaction(write=False) as tx:
                observations = {observation_key(row): row.observation_id
                                for row in tx.observations(trace.case_id)}
                topology = tx.topology(trace.case_id)
            refs = {ref: observations[observation_key(row)] for ref, row in original_observations.items()
                    if observation_key(row) in observations}
            refs.update({f"ev:{old}:raw-cli": f"ev:{new}:raw-cli" for old, new in refs.items()})
            nodes = {row.object.model_dump_json(): row.id for row in topology.nodes.values()}
            refs.update({ref: nodes[obj] for ref, obj in original_nodes.items() if obj in nodes})
            windows = {
                span_key(event["payload"]): event["payload"]["evidence_ref"]
                for event in trace.events if event["kind"] == "evidence_window_delivered"
                and event["payload"].get("evidence_ref")
            }
            windows.update({span_key(row): row["evidence_ref"]
                            for row in material_ranges(payload) if row.get("evidence_ref")})
            for ref, row in archived_windows.items():
                if current := refs.get(row["observation_id"]):
                    if equivalent := windows.get(span_key({**row, "observation_id": current})):
                        refs[ref] = equivalent
            current_hypotheses = recorded_hypotheses(trace.events)
            for old_ref, signature in archived_hypotheses.items():
                matches = [ref for ref, current in current_hypotheses.items() if current == signature]
                if len(matches) == 1:
                    refs[old_ref] = matches[0]
            current_claims = recorded_claims(trace.events)
            for old_ref, signatures in archived_claims.items():
                matches = [ref for ref, current in current_claims.items() if signatures & current]
                if len(matches) == 1:
                    refs[old_ref] = matches[0]
            saved = [event["payload"]["report_ref"] for event in trace.events
                     if event["kind"] == "verification_report" and event["payload"].get("report_ref")]
            if len(saved) == 1:
                refs.update(dict.fromkeys(delivered_report_refs(original_events), saved[0]))

            def rebind(value):
                if isinstance(value, list):
                    return [rebind(item) for item in value]
                if isinstance(value, dict):
                    return {key: rebind(item) for key, item in value.items()}
                if isinstance(value, str):
                    ref, separator, revision = value.partition("@")
                    if ref in refs:
                        return refs[ref] + separator + revision
                return value

            for action in response["choices"][0]["message"].get("tool_calls", ()):
                function = action["function"]
                arguments = json.loads(function["arguments"])
                if (
                    case.question_number == 1 and function["name"] == "respond"
                    and action["id"] == "call_00_AdHlgwhipL0Xgj0TcYOf4228"
                ):
                    # Fixed offline positive control only. This captured call
                    # explicitly names an incorrect IP and its existing line.
                    # Keep the archive byte-for-byte; this script already rebinds
                    # the captured arguments for the reconstructed Case.
                    [selected] = arguments["selected"]
                    anchor = selected["anchor"]
                    assert anchor["kind"] == "CONFIGURATION"
                    assert anchor["fault_reason"] == "interface IP error"
                    assert anchor["entry"].startswith("ip address ")
                    arguments = {**arguments, "selected": [
                        {**selected, "anchor": {**anchor, "fault_kind": "INCORRECT"}},
                    ]}
                function["arguments"] = json.dumps(rebind(arguments), ensure_ascii=False)
            requests.append(role)
            dump(args.run_dir / f"{sequence:04d}-request.json", wire)
            dump(args.run_dir / f"{sequence:04d}-response.json", response)
            return httpx.Response(200, json=response)
        except Exception as exc:
            errors.append(exc)
            raise

    def client(**kwargs):
        return sdk(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))

    with ExitStack() as stack:
        stack.enter_context(patch.object(openai, "AsyncOpenAI", client))
        if args.disable_query_reuse:
            stack.enter_context(patch.object(EvidenceAccess, "_reused_query", lambda *_: None))
        config = getattr(args, "provider_config", None) or {
            "OPENAI_API_KEY": "offline-fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1",
            "ANTHILL_DEEPSEEK_THINKING": "false",
        }
        scoping_limits = getattr(args, "scoping_limits", None) or ScopingLimits(
            max_reads=12, max_calls=18, max_raw_bytes=64 * 1024,
        )
        result = await _diagnose(
            args, case, target, config, environment, f"case:stabilization-q{case.question_number}:",
            scoping_limits=scoping_limits, stage_transport=TraceBinding(),
            case_deadline_enabled=not getattr(args, "no_case_deadline", False),
            quotas=getattr(args, "quotas", DEFAULT_QUOTAS),
        )
    dump(args.run_dir / "result.json", result.model_dump(mode="json"))
    with target.transaction(write=False) as tx:
        first_observation = tx.observations(result.case_id)[0]
    recovered = await VerificationCaseApplication(
        environment=environment, domain_store=SQLiteDomainStore(target.path, read_only=True),
        allow_model_raw_output=True, capabilities=CapabilityRegistry(()),
    ).recover_diagnosis(result.case_id, current_epochs=ContextEpochs(
        config_epoch=first_observation.payload["config_epoch"], state_epoch=first_observation.payload["state_epoch"],
    ))
    dump(args.run_dir / "recovered.json", recovered)
    metrics = {**runtime_metrics(result.diagnosis_trace),
               "sdk_requests": dict(Counter(requests)), "archive_reads": len(replay_client.reads),
               "rendered_answer": result.rendered_answer, "budget": result.termination["verification_budget_used"],
               "errors": [str(error) for error in errors]}
    dump(args.run_dir / "metrics.json", metrics)
    if errors:
        raise errors[0]
    if stop_after is not None:
        if continuation is None and continuation_transport is None:
            assert len(requests) == stop_after + 1 and result.diagnostic_decision == "abstain"
        return result
    assert len(requests) == len(tuple((archive / "sdk").glob("*-request.json")))
    assert result.rendered_answer == original["rendered_answer"]
    assert result.diagnostic_decision == "complete"
    assert result.context_pack.prior_verification_reports == recovered["current_epistemic"]["verification_reports"]
    [report] = result.context_pack.prior_verification_reports
    assert report["delivered"] and report["applicable"] and report["eligible_for_rca"]
    assert report["adopted_in_revise"] and report["adopted_in_response"]
    [delivery] = [row["payload"] for row in result.diagnosis_trace
                  if row["kind"] == "verification_report_delivered"]
    [stop] = [row["payload"] for row in result.diagnosis_trace if row["kind"] == "diagnosis_stopped"]
    assert delivery["report_ref"] == report["report_ref"]
    assert stop["verification_reports"] == [report]
    assert recovered["diagnosis_result"] == result.diagnosis_result.model_dump(mode="json")
    receipts = {row["payload"]["receipt_id"]: row["payload"]["actor"] for row in result.diagnosis_trace
                if row["kind"] == "evidence_window_delivered"}
    direct = [bound for bound in result.diagnosis_result.basis_bindings if bound.reference.startswith("span:")]
    bindings = [*result.diagnosis_result.anchor_bindings.values(),
                *(source for bound in direct for source in bound.sources)]
    assert all(bound.citation_receipt_ids and all(receipts[ref].startswith("diagnosis.general:")
               for ref in bound.citation_receipt_ids) for bound in bindings if bound.span)
    print(json.dumps({key: value for key, value in metrics.items() if key != "scoping_progress"},
                     ensure_ascii=False))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Read-only source of SDK and SQLite records")
    parser.add_argument("--run-dir", type=Path, required=True, help="New output directory")
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--disable-query-reuse", action="store_true", help="Run the same actions with reuse disabled")
    parser.add_argument("--capture-root", type=Path, help="Replay command catalog for a non-Q1 archive")
    parser.add_argument("--stop-after", type=int,
                        help="Replay this many historical replies, then submit a controlled GDA abstention")
    asyncio.run(replay(parser.parse_args()))
