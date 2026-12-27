"""Host seeds coverage. GDA judges relevance, supplements scope and revises progress."""

from dataclasses import dataclass
from functools import cache
from typing import Literal

from pydantic import Field
from pydantic.json_schema import SkipJsonSchema

from anthill.case.provenance import response_sources
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.host.history import delivery_receipt, material_delivered
from anthill.host.policy import owns_diagnostic_task
from anthill.reasoning.graph import load_task_graph
from anthill.topology.pool import Edge, Node, content
from anthill.topology.query import authorized_feature_source, source_lookup
from anthill.topology.versions import topology_id, topology_version

LedgerStatus = Literal["PENDING", "INVESTIGATING", "INVESTIGATED", "UNRESOLVED", "IRRELEVANT"]
_JUDGMENTS = {"INVESTIGATED", "IRRELEVANT", "UNRESOLVED"}


class LedgerEntry(StrictModel):
    device: str = Field(description="Device ID from readable_devices, including devices absent from topology.")
    feature: str | SkipJsonSchema[None] = Field(
        default=None,
        description="Reuse the exact feature name or name a newly discovered issue needing separate review. "
        "Omit for device-level progress. Do not send blank names or null.",
    )
    status: LedgerStatus = Field(
        description="PENDING: not started. INVESTIGATING: further checks needed. "
        "INVESTIGATED: facts answer the question, not necessarily a repaired fault. "
        "UNRESOLVED: reviewed but a gap remains that may affect diagnosis. "
        "IRRELEVANT: reviewed and excluded from the diagnostic scope.",
    )
    refs: list[str] = Field(
        default_factory=list,
        description="Delivered current Evidence IDs (E1), grounded Claims (C1@1) or Hypotheses (H1@1). "
        "INVESTIGATED requires Evidence or a grounded Claim; so does IRRELEVANT unless excluded "
        "by task scope alone (use []). Omit to retain, supply a list to replace, or [] to clear.",
    )
    note: str | SkipJsonSchema[None] = Field(
        default=None,
        description="Describe the question or progress. Give a new nonblank reason when entering "
        "INVESTIGATED, UNRESOLVED or IRRELEVANT. Otherwise omit to retain; never send null.",
    )


class UpdateLedger(StrictModel):
    """Update current device- and feature-level investigation responsibility atomically.

    ``device`` and ``feature`` identify the business object; the database primary key
    remains an internal storage concern and is never part of this contract.
    """

    updates: list[LedgerEntry] = Field(
        min_length=1, description="Atomic batch. Include each device and feature pair only once.",
    )


class LedgerFeedback(StrictModel):
    """The compact public result of one atomic ledger transaction."""

    status: Literal["UPDATED", "UNCHANGED", "FAILED"]
    message: str | None = None
    errors: list[dict] | None = None

    def wire(self):
        return self.model_dump(mode="json", exclude_none=True)


class LedgerTool:
    """Feedback-contract adapter; business validation remains in this module."""

    name = "update_ledger"
    input_model = UpdateLedger
    description = (
        "Maintain device and feature investigation progress throughout diagnosis. Immediately register "
        "new issues requiring investigation or exclusion alongside predefined items. Reuse existing "
        "entries where appropriate. A new feature requires a nonblank note or at least one valid reference.\n"
        "Before changing statuses, review each item independently: does the evidence answer its question, "
        "and what still needs checking? Examining a device does not settle every feature. Never mark "
        "items reviewed just because a likely root cause was found or to satisfy coverage requirements. "
        "Reopen items when new evidence challenges their findings or invalidates their basis.\n"
        "Submit individually reviewed items together if useful. If any item fails, correct it and "
        "resubmit the entire batch; nothing was saved.\n"
        'Device progress:\n{"updates":[{"device":"R1","status":"INVESTIGATING"}]}\n'
        'New issue:\n{"updates":[{"device":"R1","feature":"ACL 3000","status":"PENDING",'
        '"note":"Check whether ACL 3000 blocks the affected traffic."}]}\n'
        'Independent reviews:\n{"updates":[{"device":"R1","feature":"ACL 3000","status":"INVESTIGATED",'
        '"refs":["E1"],"note":"Rule 5 denies the affected traffic."},'
        '{"device":"R2","feature":"Return route","status":"UNRESOLVED",'
        '"note":"The routing table is unavailable; a missing return route cannot be ruled out."}]}'
    )
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context):
        for index, update in enumerate(arguments.get("updates", ())):
            if "feature" in update and update["feature"] is None:
                raise ValueError(f"updates[{index}].feature must be omitted for device progress")
            if "note" in update and update["note"] is None:
                raise ValueError(f"updates[{index}].note must be omitted when retaining the note")
        request = self.input_model.model_validate(arguments)
        result = context.ledger.update(request)
        return LedgerFeedback(**result)

@dataclass(frozen=True)
class LedgerCapability:
    """Restricted business capability injected into the feedback tool."""

    tx: object
    case_id: str
    actor: str
    snapshot: object
    material: object
    allow_text: bool = False

    def update(self, request: UpdateLedger):
        try:
            return update_ledger(
                self.tx, self.case_id, self.actor, request,
                snapshot=self.snapshot, material=self.material, allow_text=self.allow_text,
            )
        except LedgerRejected as error:
            return {
                "status": "FAILED",
                "message": "本批次未写入，请修正以下问题后重新提交全部更新。",
                "errors": [
                    {
                        "path": row["field_path"],
                        "message": row["message"],
                        **({"current_ref": row["current_ref"]} if "current_ref" in row else {}),
                    }
                    for row in error.detail
                ],
            }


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


def handoff_devices(pool, pins, readable, *, archived=None):
    """Recheck an accepted identity without treating a newer owner as the old one."""
    devices = set()
    for pin in pins:
        key = topology_id(pin)
        if pin.startswith("topology:node:"):
            entity, model = pool.nodes[key], Node
            if entity.id.upper() in readable:
                devices.add(entity.id.upper())
                continue
        elif pin.startswith("topology:edge:"):
            entity, model = pool.edges[key], Edge
        else:
            continue  # Evidence pins do not select devices.
        version = pin.rpartition("@")[2]
        if topology_version(content(entity)) != version:
            if archived is not None:
                row = archived.get(pin)
                if not row or row["id"] != key or topology_version(row) != version:
                    raise ValueError("HANDOFF_VERSION_UNAVAILABLE")
                entity = model.model_validate(row)
            elif isinstance(entity, Node):
                # A partially visible node does not authorize owner inference.
                continue
        if isinstance(entity, Edge):
            devices.update((entity.source.upper(), entity.target.upper()))
        elif device := _device(entity, readable):
            devices.add(device)
    return devices & readable


def initialize_ledger(tx, case_id, task_id, pins, *, allow_text=False):
    """Only accepted current topology pins can designate initial devices."""
    pool = tx.topology(case_id)
    case = tx.get(case_id)
    devices = handoff_devices(pool, pins, case.task.readable_devices)
    tx.ensure_ledger_devices(case_id, task_id, devices)
    if not devices or not allow_text:
        return
    # A pin selects identity, not the set of currently visible observations.
    _, visible = source_lookup(tx, case, allow_text)
    ensure_visible_features(tx, case_id, task_id, devices, visible(pool))


def visible_features(devices, pool):
    """Pair formal devices only with features from the authorized projection."""
    return (
        (node.id.upper(), record.value)
        for node in pool.nodes.values()
        if node.id.upper() in devices and node.type.lower() != "interface"
        for record in node.properties.get("observed_features", ())
        if isinstance(record.value, str) and record.value.strip()
    )


def ensure_visible_features(tx, case_id, task_id, devices, pool):
    """Insert defaults only after task scope and topology visibility are established."""
    tx.ensure_ledger_features(case_id, task_id, visible_features(devices, pool))


def staged_features(tx, case, device, pending):
    """Only feature names are shared across tasks, never the source observation IDs."""
    allowed = {}
    for name, (oid, _) in pending.items():
        if oid not in allowed:
            source = tx.observation(case.case_id, oid)
            allowed[oid] = authorized_feature_source(case, source, device)
        if allowed[oid]:
            yield device, name


def _reference_checker(tx, case_id, actor, pool, material):
    """Share delivery, graph and source verification within this transaction only."""
    delivered = material_delivered(tx, case_id, actor)
    graph = load_task_graph(tx, case_id, actor)
    assert graph is not None

    def bind_version(ref, field, current, kind):
        if ref != f"{canonical_ref(ref)}@{current}":
            raise ReferenceIssue(kind, "STALE", field, ref)

    basis = pool.citation_basis() if graph.claims else {}

    bind, _ = response_sources(
        tx, case_id, actor, graph, bind_version,
        topology_version=lambda ref: topology_version(basis[ref]) if ref in basis else None,
    )

    @cache
    def check(ref):
        if ref.startswith("E"):
            if material(tx, case_id, ref) != ref:
                return "EVIDENCE_UNAVAILABLE", "Use an accessible, current Evidence ID."
            if not delivery_receipt(tx, case_id, actor, ref):
                return "EVIDENCE_NOT_DELIVERED", f"Use read_evidence(evidence_id='{ref}') first."
            return "evidence", ""
        if ref not in delivered:
            return "REFERENCE_NOT_DELIVERED", "Use a delivered Claim or Hypothesis version_ref."
        key = canonical_ref(ref)
        if hyp := graph.hypothesis(key):
            if ref == f"{key}@{hyp.version}":
                return "hypothesis", ""
            return "HYPOTHESIS_STALE", "Use the current Hypothesis version_ref."
        if key in graph.claims:
            try:
                bind(ref, "refs")
            except ReferenceIssue as error:
                return error.code, error.guidance
            except DomainError:
                return "CLAIM_UNGROUNDED", "Use a current Claim with valid sources."
            return "claim", ""
        return "REFERENCE_WRONG_TYPE", "Use Evidence, a grounded Claim or a Hypothesis."

    return check


def coverage_pending(entries):
    """Return only investigation responsibilities that are not yet reviewed.

    ``UNRESOLVED`` is a completed responsibility with retained uncertainty; it is
    intentionally excluded from the admission gap.
    """
    return [
        {key: row[key] for key in ("device", "feature", "status")}
        for row in entries
        if row["status"] in {"PENDING", "INVESTIGATING"}
    ]

def ledger_issue(tx, case_id, actor, entries, pool, material):
    return next(_ledger_issues(tx, case_id, actor, entries, pool, material), None)


def _ledger_issues(tx, case_id, actor, entries, pool, material):
    check = None
    for i, item in enumerate(entries):
        if item.status in _JUDGMENTS and not (item.note or "").strip():
            yield item, ReferenceIssue(
                "LEDGER", "NOTE_REQUIRED", f"updates[{i}].note", "",
                guidance=f"Provide a nonblank note explaining the {item.status} judgment.",
            )
        factual = invalid = False
        for j, ref in enumerate(item.refs):
            if check is None:
                check = _reference_checker(tx, case_id, actor, pool, material)
            kind, guidance = check(ref)
            if guidance:
                invalid = True
                yield item, ReferenceIssue(
                    "REFERENCE", "NOT_CURRENT_OR_DELIVERED", f"updates[{i}].refs[{j}]", ref,
                    guidance=guidance + " To reopen, send refs: [].", details={"code": kind},
                )
            if kind in {"evidence", "claim"}:
                factual = True
        if not invalid and not factual and (
            item.status == "INVESTIGATED" or (item.status == "IRRELEVANT" and item.refs)
        ):
            yield item, ReferenceIssue(
                "LEDGER", "BASIS_REQUIRED", f"updates[{i}].refs", "",
                guidance="Cite current Evidence or a grounded Claim. A Hypothesis alone cannot "
                "close an investigation." + (
                    " For exclusion solely by task scope, explain and use refs: []."
                    if item.status == "IRRELEVANT" else ""
                ),
            )


class LedgerRejected(ContractViolation):
    def __init__(self, issues):
        self.code = issues[0][1].code
        self.detail = [{
            "stage": "REFERENCE_VALIDATION", "field_path": error.field,
            "device": item.device, "feature": item.feature, "reference": error.ref,
            "code": error.details.get("code", error.code), "message": error.guidance,
        } for item, error in issues]
        super().__init__(self.code)


def update_ledger(tx, case_id, actor, request, *, snapshot, material, allow_text=False):
    if not owns_diagnostic_task(tx, case_id, actor):
        raise PermissionDenied("POLICY_DENIED")
    task_id = tx.instances(case_id)[actor]["task_id"]
    case, pool, _ = snapshot(tx, case_id)
    allowed = case.task.readable_devices
    previous = {(row["device"], row["feature"]): row for row in tx.ledger_entries(case_id, task_id)}
    entries = []
    seen = set()
    issues = []
    for i, item in enumerate(request.updates):
        device = item.device.strip().upper()
        feature = item.feature.strip() if item.feature is not None else None
        key = device, feature
        old = previous.get(key, {}) if device in allowed else {}
        inherited = {k: old[k] for k in ("note", "refs")
                     if k in old and k not in item.model_fields_set}
        if item.status in _JUDGMENTS and item.status != old.get("status"):
            inherited.pop("note", None)
        item = item.model_copy(update={"device": device, "feature": feature, **inherited})
        entries.append(item)
        if device not in allowed:
            issues.append((item, ReferenceIssue(
                "DEVICE", "OUTSIDE_SCOPE", f"updates[{i}].device", device,
                guidance="Choose a device ID from readable_devices.",
            )))
        if feature == "":
            issues.append((item, ReferenceIssue(
                "FEATURE", "EMPTY", f"updates[{i}].feature", "",
                guidance="Use a nonblank name or omit feature for device progress.",
            )))
        elif (feature and device in allowed and key not in previous and item.status not in _JUDGMENTS
              and not item.refs and not (item.note or "").strip()):
            issues.append((item, ReferenceIssue(
                "LEDGER", "NEW_FEATURE_CONTEXT_REQUIRED", f"updates[{i}].note", "",
                guidance="Provide a nonblank note or at least one valid reference in refs for a new feature.",
            )))
        if key in seen:
            issues.append((item, ReferenceIssue(
                "LEDGER", "DUPLICATE", f"updates[{i}].feature", "",
                guidance="Submit each device and feature pair only once.",
            )))
        seen.add(key)

    issues.extend(_ledger_issues(tx, case_id, actor, entries, pool, material))
    if issues:
        raise LedgerRejected(issues)
    before = tx.changes
    missing = {device for device, _ in seen if (device, None) not in seen}
    tx.ensure_ledger_devices(case_id, task_id, missing)
    tx.upsert_ledger(case_id, task_id, entries)
    devices = {device for device, _ in seen}
    ensure_visible_features(tx, case_id, task_id, devices, pool)
    if allow_text:
        _, staged = tx.feature_backlog(case_id)
        if waiting := devices & staged:
            # A failed publication on an existing node still needs its normal retry.
            registered = {n.id.upper() for n in tx.topology(case_id).nodes.values()
                          if not n.retracted and n.type.lower() != "interface"}
            for device in waiting - registered:
                pending = tx.pending_features(case_id, device)
                features = staged_features(tx, case, device, pending)
                tx.ensure_ledger_features(case_id, task_id, features)
    changed = tx.changes - before
    return {"status": "UPDATED" if changed else "UNCHANGED"}
