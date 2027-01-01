"""Rebuildable per-run projection over committed, authorized archive references."""

from collections import Counter
from uuid import uuid4

from anthill.case.records import current_epochs
from anthill.context.topology import interface_owner
from anthill.evidence.raw_outputs import RawOutputError
from anthill.host.budget import BudgetResource, reserve_tool
from anthill.host.history import formal_request, request_execution
from anthill.host.policy import authorized_stdout
from anthill.network.static_reads import complete_stdout, static_facts
from anthill.reasoning.graph import load_task_graph
from anthill.topology.collection import topology_command
from anthill.topology.derived import LogicalTopology, input_version
from anthill.topology.expansion import CliOutput
from anthill.topology.query import source_lookup
from anthill.topology.versions import topology_version


def assignment_devices(tx, case_id, actor):
    """Select default display devices for a pinned assignment, without restricting queries."""
    if tx.instances(case_id)[actor]["hypothesis_id"] is None:
        return None
    rid = tx.active_request(case_id, actor)
    pin = formal_request(tx, case_id, rid)
    if not pin or request_execution(tx, case_id, rid).executor() != actor:
        return set()
    graph = load_task_graph(tx, case_id, actor)
    hypothesis = graph.pinned_hypothesis(pin) if graph else None
    if not hypothesis:
        return set()
    case = tx.get(case_id)
    devices = {d.upper() for d in hypothesis.fault_targets}
    # Evidence references do not select additional devices for the default view.
    targets = tx.message(case_id, rid).get("targets", ())
    if targets:
        _, visible = source_lookup(tx, case, True)
        pool = visible(tx.topology(case_id))
        basis = pool.citation_basis()
        for target in targets:
            key, _, version = target.rpartition("@")
            if key not in basis or topology_version(basis[key]) != version:
                continue
            row = basis[key]
            ids = [row["id"]] if "source" not in row else [row["source"], row["target"]]
            for node_id in ids:
                node = pool.nodes[node_id]
                if node.type.lower() == "device":
                    devices.add(node_id.upper())
                elif owner := interface_owner(node):
                    devices.add(owner)
    return devices & case.task.readable_devices


def query_hints(tx, case_id, actor):
    """Use successful queries as investigation parameters, never as route facts."""
    vlans, addresses, flow = [], [], None
    rid = tx.active_request(case_id, actor)
    for event in reversed(tx.diagnosis_events(case_id)):
        name = event.get("name")
        if (name not in {"trace_path", "query_topology"} or event.get("actor") != actor
                or not (event.get("feedback") or {}).get("derived")
                or event["runtime_facts"].get("logical_request") != rid):
            continue
        args = event["runtime_facts"].get("logical_parameters", {})
        if args.get("vrf", "default") != "default":
            continue  # The default ledger projection cannot represent VPN-scoped hints.
        if "source" in args and flow is None:
            flow = args["source"], args["destination"]
        elif "vlan" in args:
            vlans.append(args["vlan"])
        elif "address" in args:
            addresses.append(args["address"])
    return dict(vlans=vlans, addresses=addresses, flow=flow)


def selected_inputs(tx, case_id, late=()):
    case = tx.get(case_id)
    epochs = current_epochs(tx, case_id).model_dump()
    if not all(epochs.values()):
        return {}, Counter()
    archive = tx.raw_outputs(case_id)
    inputs = {}
    gaps = Counter()
    live = {}

    for event in tx.diagnosis_events(case_id):
        if event.get("observation_id") in late:
            continue
        if event["kind"] == "topology_capture_rejected" and event["epochs"] == epochs:
            if event["device"] in case.task.readable_devices:
                gaps[event["device"]] += 1
            continue
        facts = static_facts(event, epochs)
        dynamic = (event.get("name") == "read_cli" and event.get("outcome") == "EXECUTED"
                   and (event.get("runtime_facts") or {}).get("live_epochs") == epochs)
        if dynamic:
            facts = event["runtime_facts"]
        if not facts:
            if event["kind"] == "topology_capture" and event.get("epochs") == epochs:
                capture = tx.observation(case_id, event["observation_id"])
                if capture and capture.device in case.task.readable_devices:
                    gaps[capture.device] += 1
            continue
        oid = facts["observation_id"]
        if oid in late:
            continue
        row = tx.observation(case_id, oid)
        if not authorized_stdout(case, row) or not topology_command(row.command):
            continue
        raw = complete_stdout(row, tx.acquisition(case_id, oid))
        if not raw:
            gaps[row.device] += 1
            continue
        if dynamic:
            # Only a complete refresh supersedes a prior capture. If its archive
            # fails verification, leave a gap instead of reverting to stale data.
            identity = row.device, row.command
            inputs.pop(live.get(identity), None)
        try:
            stamp = archive.archive_stamp(raw.digest, raw.captured_bytes)
            if list(stamp) != facts["_archive_stamp"]:
                gaps[row.device] += 1
                continue
            key = (case_id, oid, raw.digest, stamp)
            inputs[key] = (row, raw)
            if dynamic:
                live[identity] = key
        except RawOutputError:
            gaps[row.device] += 1
    return inputs, gaps


def current_version(tx, case_id, late=()):
    inputs, _ = selected_inputs(tx, case_id, late)
    return input_version(o for o, _ in inputs.values())


class TopologyView:
    def __init__(self):
        self._inputs = {}
        self._snapshot = None
        self._key = None

    def expand(self, tx, case_id):
        """Build shared domain indexes even before a task has enrolled any devices."""
        from anthill.host.exceptions import BudgetExceeded
        from anthill.topology.flow import symptom_vlans

        try:
            snapshot = self.select(tx, case_id)
        except BudgetExceeded:
            tx.record(case_id, kind="topology_unavailable", reason="ARCHIVE_SCAN_BUDGET")
            return
        symptom = " ".join(s.description for s in tx.get(case_id).task.goal.symptoms)
        layers = {}
        for layer, build in (
            ("l2", lambda: len(snapshot.links)),
            ("functional", lambda: snapshot.functions.number_of_edges()),
            ("l3", lambda: len(snapshot.paths.gaps)),
        ):
            try:
                layers[layer] = build()
            except ValueError:
                layers[layer] = None
        vlans = {}
        for vlan in sorted(set(symptom_vlans(symptom))):
            try:
                vlans[str(vlan)] = snapshot.vlan(vlan).number_of_edges()
            except ValueError:
                vlans[str(vlan)] = None
        tx.record(case_id, kind="topology_expanded", snapshot=snapshot.version,
                  captures=len(snapshot.outputs), excluded=snapshot.gaps,
                  lldp_links=layers["l2"], vlan_edges=vlans,
                  functional_edges=layers["functional"], route_gaps=layers["l3"])

    def select(self, tx, case_id, *, late=(), devices=None):
        selected, gaps = selected_inputs(tx, case_id, late)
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
                        gaps[row.device] += 1
                        continue
                    output = CliOutput(row.device, row.command, data.decode(), oid)
                    self._inputs[key] = output
                inputs[key] = output
            except (RawOutputError, UnicodeError):
                gaps[row.device] += 1
        # An owner or ECMP peer can change outside the assignment. Freeze the whole
        # authorized input first, then limit which relationships may be displayed.
        self._inputs = inputs
        key = tuple(inputs), gaps
        if self._snapshot is None or self._key != key:
            self._snapshot = LogicalTopology(
                inputs.values(), sum(gaps.values()), gaps_by_device=gaps
            )
            self._key = key
        return self._snapshot if devices is None else self._snapshot.for_devices(devices)


def sync_topology_ledger(tx, case_id, actor, *, view, adaptive):
    """Only the task owner receives new responsibilities, before freezing a fresh request."""
    from json import dumps

    from anthill.host.exceptions import BudgetExceeded
    from anthill.host.features import sync_static_features
    from anthill.host.policy import owns_diagnostic_task
    from anthill.topology.investigation import questions

    if not owns_diagnostic_task(tx, case_id, actor):
        return
    task = tx.instances(case_id)[actor]["task_id"]
    case = tx.get(case_id)
    # Collection and query visibility never enroll a device in the investigation.
    devices = {
        row["device"] for row in tx.ledger_entries(case_id, task)
        if row["feature"] is None and row["device"] in case.task.readable_devices
    }
    if not devices:
        return
    try:
        selection = view.select(tx, case_id, devices=devices)
    except BudgetExceeded:
        return
    if adaptive:
        sync_static_features(tx, case, task, selection.outputs)
    symptom = "\n".join(s.description for s in case.task.goal.symptoms)
    hints = query_hints(tx, case_id, actor)
    for key, definition in questions(selection, symptom, **hints).items():
        device, feature, *_ = key
        tx.create_ledger_item(case_id, task, device, feature, source="TOPOLOGY",
                              question_key=dumps(key), definition=definition)
