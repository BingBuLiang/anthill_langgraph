"""Task investigation coverage. Only explicit GDA updates change existing entries."""

from typing import Literal

from pydantic import Field

from anthill.case.records import current_epochs
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import PermissionDenied
from anthill.contracts.references import ReferenceIssue
from anthill.host.history import material_delivered
from anthill.host.policy import owns_diagnostic_task
from anthill.reasoning.graph import load_task_graph
from anthill.topology.pool import content
from anthill.topology.query import source_lookup
from anthill.topology.versions import topology_id, topology_version

LedgerStatus = Literal["PENDING", "INVESTIGATING", "INVESTIGATED", "UNRESOLVED", "IRRELEVANT"]


class LedgerEntry(StrictModel):
    device: str = Field(description="Authorized topology device ID.")
    feature: str | None = Field(
        description=(
            "A task-relevant network function, policy, or "
            "configuration object to investigate. "
            "Include its scope when useful, such as VRRP on "
            "VLAN110 or IPv4 routing for 10.1.110.0/24. "
            "Use null for device-level investigation progress."
        )
    )
    status: LedgerStatus = Field(description="Current investigation coverage.")
    refs: list[str] = Field(
        default_factory=list,
        description="Replace with delivered Evidence IDs or exact current Claim/Hypothesis "
        "version_refs. Omit to retain, use [] to clear.",
    )
    note: str = Field("", description="Replace the note. Omit to retain, use '' to clear.")


class UpdateLedger(StrictModel):
    """
    Record or update the investigation progress of task-relevant devices and network features.
    Register relevant investigation objects as they are identified and update their status as the investigation progresses. 
    Registering a feature for a device automatically creates a PENDING device-level entry if one does not already exist.
    Device-level and feature-level progress are maintained independently. Updating a feature does not update the overall investigation status of the device.
    Reuse existing feature names. Record investigation findings and conclusions in note rather than in the feature name.
    """

    items: list[LedgerEntry] = Field(
        min_length=1, description="Atomic batch. Include each device and feature pair only once.",
    )


def _device(node, readable):
    if node.id.upper() in readable:
        return node.id.upper()
    if node.type.lower() == "interface":
        # Never infer ownership from an interface name or adjacent devices.
        owners = {v.value.strip().upper() for v in node.properties.get("device", ())
                  if isinstance(v.value, str)}
        if len(owners) == 1 and owners <= readable:
            return owners.pop()
    return None


def initialize_ledger(tx, case_id, task_id, pins, *, allow_text=False):
    """Only accepted current topology pins can designate initial devices."""
    pool = tx.topology(case_id)
    case = tx.get(case_id)
    readable = case.task.readable_devices
    devices = set()
    for pin in pins:
        key = topology_id(pin)
        if pin.startswith("topology:edge:"):
            edge = pool.edges[key]
            devices.update((edge.source.upper(), edge.target.upper()))
        elif pin.startswith("topology:node:"):
            node = pool.nodes[key]
            # Only consult properties when the approved version covers the whole node.
            if (node.id.upper() in readable
                    or topology_version(content(node)) == pin.rpartition("@")[2]):
                if device := _device(node, readable):
                    devices.add(device)
    devices &= readable
    tx.ensure_ledger_devices(case_id, task_id, devices)
    if not devices or not allow_text:
        return
    # A pin selects identity, not the set of currently visible observations.
    _, visible = source_lookup(tx, case, current_epochs(tx, case_id), allow_text)
    ensure_visible_features(tx, case_id, task_id, devices, visible(pool))


def ensure_visible_features(tx, case_id, task_id, devices, pool):
    """Insert defaults only after task scope and topology visibility are established."""
    tx.ensure_ledger_features(case_id, task_id, (
        (node.id.upper(), record.value)
        for node in pool.nodes.values()
        if node.id.upper() in devices and node.type.lower() != "interface"
        for record in node.properties.get("observed_features", ())
        if isinstance(record.value, str) and record.value.strip()
    ))


def update_ledger(tx, case_id, actor, request, *, snapshot, material):
    if not owns_diagnostic_task(tx, case_id, actor):
        raise PermissionDenied("POLICY_DENIED")
    task_id = tx.instances(case_id)[actor]["task_id"]
    case, pool, _ = snapshot(tx, case_id)
    allowed = {_device(node, case.task.readable_devices) for node in pool.nodes.values()}
    entries = {}
    for i, item in enumerate(request.items):
        device = item.device.strip().upper()
        feature = item.feature.strip() if item.feature is not None else None
        if device not in allowed:
            raise ReferenceIssue("DEVICE", "OUTSIDE_SCOPE", f"items[{i}].device", device,
                                 guidance="Choose a readable device ID in the current topology.")
        if feature == "":
            raise ReferenceIssue("FEATURE", "EMPTY", f"items[{i}].feature", "",
                                 guidance="Use a nonblank name or null for device progress.")
        if (device, feature) in entries:
            raise ReferenceIssue("LEDGER", "DUPLICATE", f"items[{i}].feature", "",
                                 guidance="Submit each device and feature pair only once.")
        entries[device, feature] = item.model_copy(update={"device": device, "feature": feature})

    if any(item.refs for item in request.items):
        delivered = material_delivered(tx, case_id, actor)
        graph = load_task_graph(tx, case_id, actor)
        assert graph is not None  # The executing GDA is bound to a diagnostic task.
        for i, item in enumerate(request.items):
            for j, ref in enumerate(item.refs):
                key = ref.rpartition("@")[0]
                subject = graph.hypothesis(key) or graph.claims.get(key)
                if ref in delivered and (
                    (ref.startswith("E") and material(tx, case_id, ref) == ref)
                    or (subject and ref == f"{key}@{subject.version}")
                ):
                    continue
                raise ReferenceIssue(
                    "REFERENCE", "NOT_CURRENT_OR_DELIVERED", f"items[{i}].refs[{j}]", ref,
                    guidance="Use a delivered current Evidence ID or exact current Claim or "
                    "Hypothesis version_ref. No items were updated.",
                )

    before = tx.changes
    missing = {device for device, _ in entries if (device, None) not in entries}
    tx.ensure_ledger_devices(case_id, task_id, missing)
    tx.upsert_ledger(case_id, task_id, entries.values())
    ensure_visible_features(tx, case_id, task_id, {device for device, _ in entries}, pool)
    changed = tx.changes - before
    return {"status": "UPDATED" if changed else "UNCHANGED", "entries_changed": changed}
