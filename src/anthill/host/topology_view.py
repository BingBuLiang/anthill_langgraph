"""Rebuildable per-run projection over committed, authorized archive references."""

from uuid import uuid4

from anthill.case.records import current_epochs
from anthill.evidence.raw_outputs import RawOutputError
from anthill.host.budget import BudgetResource, reserve_tool
from anthill.host.policy import authorized_stdout
from anthill.network.static_reads import complete_stdout, static_facts
from anthill.topology.collection import COMMANDS
from anthill.topology.derived import LogicalTopology, input_version
from anthill.topology.expansion import CliOutput


def selected_inputs(tx, case_id, late=()):
    case = tx.get(case_id)
    epochs = current_epochs(tx, case_id).model_dump()
    if not all(epochs.values()):
        return {}, 0
    archive = tx.raw_outputs(case_id)
    inputs = {}
    gaps = 0

    for event in tx.diagnosis_events(case_id):
        if event.get("observation_id") in late:
            continue
        facts = static_facts(event, epochs)
        if not facts:
            if event["kind"] == "topology_capture" and event.get("epochs") == epochs:
                gaps += 1
            continue
        oid = facts["observation_id"]
        row = tx.observation(case_id, oid)
        if not authorized_stdout(case, row) or row.command not in COMMANDS:
            continue
        raw = complete_stdout(row, tx.acquisition(case_id, oid))
        if not raw:
            gaps += 1
            continue
        try:
            stamp = archive.archive_stamp(raw.digest, raw.captured_bytes)
            if list(stamp) != facts["_archive_stamp"]:
                gaps += 1
                continue
            key = (case_id, oid, raw.digest, stamp)
            inputs[key] = (row, raw)
        except RawOutputError:
            gaps += 1
    return inputs, gaps


def current_version(tx, case_id, late=()):
    inputs, _ = selected_inputs(tx, case_id, late)
    return input_version(o for o, _ in inputs.values())


def handoff_summary(tx, case_id, late=()):
    inputs, gaps = selected_inputs(tx, case_id, late)
    if inputs:
        return dict(
            devices=len({o.device for o, _ in inputs.values()}),
            captures=len(inputs),
            excluded=gaps,
            guidance="query_topology 可查 l2、l3、functional。候选关系须回查原文。",
        )
    return None


class TopologyView:
    def __init__(self):
        self._inputs = {}
        self._snapshot = None

    def select(self, tx, case_id):
        selected, gaps = selected_inputs(tx, case_id)
        archive = tx.raw_outputs(case_id)
        inputs = {}

        def account(size):
            reserve_tool(
                tx, case_id, {BudgetResource.ARCHIVE_SCAN_BYTES: size}, uuid4().hex, settle=True
            )

        for key, (row, raw) in selected.items():
            _, oid, _, stamp = key
            try:
                output = self._inputs.get(key)
                if output is None:
                    data = archive.read_capture(raw.digest, raw.captured_bytes, account=account)
                    if archive.archive_stamp(raw.digest, raw.captured_bytes) != stamp:
                        gaps += 1
                        continue
                    output = CliOutput(row.device, row.command, data.decode(), oid)
                inputs[key] = output
            except (RawOutputError, UnicodeError):
                gaps += 1
        if (
            self._snapshot is None
            or inputs.keys() != self._inputs.keys()
            or self._snapshot.gaps != gaps
        ):
            self._inputs = inputs
            self._snapshot = LogicalTopology(inputs.values(), gaps)
        return self._snapshot
