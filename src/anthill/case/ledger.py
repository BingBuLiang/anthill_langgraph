"""Host seeds coverage. GDA judges relevance, supplements scope and revises progress."""

from functools import cache
from re import fullmatch
from typing import Literal

from pydantic import Field

from anthill.case.provenance import response_sources
from anthill.case.records import current_epochs
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.host.history import material_delivered
from anthill.host.policy import owns_diagnostic_task
from anthill.reasoning.graph import load_task_graph
from anthill.topology.pool import Edge, Node, content
from anthill.topology.query import source_lookup
from anthill.topology.versions import topology_id, topology_version

LedgerStatus = Literal["PENDING", "INVESTIGATING", "INVESTIGATED", "UNRESOLVED", "IRRELEVANT"]
_JUDGMENTS = {"INVESTIGATED", "IRRELEVANT", "UNRESOLVED"}


class LedgerEntry(StrictModel):
    scope: Literal["DEVICE", "TASK"] = "DEVICE"
    item_id: str | None = None
    device: str | None
    feature: str | None
    status: LedgerStatus
    refs: list[str] = Field(
        default_factory=list, description="Delivered E or current C/H versions. Replace all or "
        "clear with []. H alone cannot close.",
    )
    note: str = Field(
        "", description="Explain findings, exclusion, unknown impact or reopening. Clear with ''.",
    )


class LedgerWrite(LedgerEntry):
    item_id: str = Field(default=None, pattern=r"^I[1-9][0-9]*$")
    device: str = Field(default=None, description="Authorized DEVICE ID.")
    feature: str | None = Field(default=None, description="TASK goal or DEVICE function/instance. "
                                "Explicit null for whole device.")

    def locator(self, index):
        fields = self.model_fields_set

        def reject(field, reason, message):
            raise ReferenceIssue("LEDGER", reason, f"items[{index}].{field}", "", guidance=message)

        if self.item_id:
            for field in ("scope", "device", "feature"):
                if field in fields:
                    reject(field, "MIXED_LOCATOR", "With item_id omit scope, device and feature.")
            return self.item_id
        if self.scope == "TASK" and "device" in fields:
            reject("device", "MIXED_LOCATOR", "Omit device for a TASK goal.")
        if self.scope == "DEVICE" and not self.device:
            reject("device", "DEVICE_REQUIRED", "Supply a device ID or use scope TASK.")
        if "feature" not in fields or (self.scope == "TASK" and self.feature is None):
            reject("feature", "NAME_REQUIRED", "Supply a name or explicit null for a whole device.")
        feature = self.feature.strip() if self.feature is not None else None
        if feature == "":
            reject("feature", "EMPTY", "Supply a nonblank name.")
        return self.scope, self.device.strip().upper() if self.device else None, feature


class LedgerSnapshot(StrictModel):
    item_id: str
    scope: Literal["TASK", "DEVICE"]
    device: str | None
    item: str | None
    status: LedgerStatus
    note: str
    refs: tuple[str, ...]


class UpdateLedger(StrictModel):
    """Atomic, once per target. Prefer item_id alone. Else device + feature or TASK + feature.
    Named PENDING reopens, never queries. Omitted note/refs persist. Investigate goals and ports
    separately. Closing needs note and E/grounded C unless excluded by explicit scope, not TASK
    alone. Returns item_ids in order.
    """

    items: list[LedgerWrite] = Field(min_length=1)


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
    _, visible = source_lookup(tx, case, current_epochs(tx, case_id), allow_text)
    ensure_visible_features(tx, case_id, task_id, devices, visible(pool))


def visible_features(devices, pool):
    """Pair formal devices only with features from the authorized projection."""
    return (
        (node.id.upper(), record.value.strip())
        for node in pool.nodes.values()
        if node.id.upper() in devices and node.type.lower() != "interface"
        for record in node.properties.get("observed_features", ())
        if isinstance(record.value, str) and record.value.strip()
    )


def ensure_visible_features(tx, case_id, task_id, devices, pool):
    """Insert defaults only after task scope and topology visibility are established."""
    return tx.ensure_ledger_features(case_id, task_id, visible_features(devices, pool))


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
        tx, case_id, actor, current_epochs(tx, case_id), graph, bind_version,
        topology_version=lambda ref: topology_version(basis[ref]) if ref in basis else None,
    )

    @cache
    def check(ref):
        if ref.startswith("E"):
            if material(tx, case_id, ref) != ref:
                return "EVIDENCE_UNAVAILABLE", "Use an accessible, current Evidence ID."
            if ref not in delivered:
                return "EVIDENCE_NOT_DELIVERED", f"Use inspect_evidence(ref='{ref}') first."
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


def ledger_issue(tx, case_id, actor, entries, pool, material):
    return next(ledger_issues(tx, case_id, actor, entries, pool, material), None)


def ledger_issues(tx, case_id, actor, entries, pool, material):
    check = None
    for i, item in enumerate(entries):
        if item is None:
            continue
        if item.status in _JUDGMENTS and not item.note.strip():
            yield item, ReferenceIssue(
                "LEDGER", "NOTE_REQUIRED", f"items[{i}].note", "",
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
                    "REFERENCE", "NOT_CURRENT_OR_DELIVERED", f"items[{i}].refs[{j}]", ref,
                    guidance=guidance + " To reopen, send refs: [].", details={"code": kind},
                )
            if kind in {"evidence", "claim"}:
                factual = True
        if not invalid and not factual and (
            item.status == "INVESTIGATED" or (item.status == "IRRELEVANT" and item.refs)
        ):
            yield item, ReferenceIssue(
                "LEDGER", "BASIS_REQUIRED", f"items[{i}].refs", "",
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
            **({"item_id": item.item_id} if item.item_id else {}),
            **({"device": item.device} if item.device else {}),
            **({} if item.item_id and isinstance(item, LedgerWrite) else
               {"scope": item.scope, "feature": item.feature}),
            "reference": error.ref,
            "code": error.details.get("code", error.code), "message": error.guidance,
        } for item, error in issues]
        super().__init__(self.code)


def _owned_task(tx, case_id, actor):
    if not owns_diagnostic_task(tx, case_id, actor):
        raise PermissionDenied("POLICY_DENIED")
    return tx.instances(case_id)[actor]["task_id"]


def resolve_ledger_item(tx, case_id, actor, item_id):
    task = _owned_task(tx, case_id, actor)
    if not isinstance(item_id, str) or not fullmatch(r"I[1-9][0-9]{0,18}", item_id):
        raise ContractViolation("LEDGER_ITEM_UNAVAILABLE")
    row = tx.ledger_item(case_id, task, item_id[1:])
    if row is None or row["item_id"] != item_id:
        raise ContractViolation("LEDGER_ITEM_UNAVAILABLE")
    if row["status"] is None:
        raise ContractViolation("LEDGER_PROGRESS_MISSING")
    return LedgerSnapshot(item=row.pop("feature"), **row)


def ledger_key(row):
    return row["scope"], row["device"], row["feature"]


def update_ledger(tx, case_id, actor, request, *, snapshot, material):
    task_id = _owned_task(tx, case_id, actor)
    tx.check_ledger(case_id, task_id)
    case, pool, _ = snapshot(tx, case_id)
    allowed = {_device(node, case.task.readable_devices) for node in pool.nodes.values()} - {None}
    previous = {ledger_key(row): row for row in tx.ledger_entries(case_id, task_id)}
    identities = {r["item_id"]: ledger_key(r) for r in tx.ledger_identities(case_id, task_id)}
    missing = set(identities.values()) - previous.keys()
    entries, issues = [], []
    seen = set()
    for i, item in enumerate(request.items):
        try:
            locator = item.locator(i)
        except ReferenceIssue as error:
            issues.append((item, error))
            entries.append(None)
            continue
        key = identities.get(locator) if item.item_id else locator
        if key is None or key in missing:
            field = "item_id" if item.item_id else "feature"
            issues.append((item, ReferenceIssue(
                "LEDGER", "UNAVAILABLE" if key is None else "PROGRESS_MISSING",
                f"items[{i}].{field}", item.item_id or "",
                guidance=("Use an existing item_id from this ledger or register a goal by name."
                          if key is None else "Progress missing. Recheck after scope restoration."),
            )))
            entries.append(None)
            continue
        scope, device, feature = key
        if scope == "DEVICE" and device not in allowed:
            issues.append((item, ReferenceIssue(
                "DEVICE", "OUTSIDE_SCOPE", f"items[{i}].device", device,
                guidance="Choose a readable device ID in the current topology.",
            )))
            entries.append(None)
            continue
        old = previous.get(key, {})
        judgment = {k: old[k] if k in old and k not in item.model_fields_set else getattr(item, k)
                    for k in ("note", "refs")}
        entry = LedgerEntry(scope=scope, device=device, feature=feature, item_id=old.get("item_id"),
                            status=item.status, **judgment)
        entries.append(entry)
        if key in seen:
            field = "item_id" if item.item_id else "feature"
            issues.append((entry, ReferenceIssue(
                "LEDGER", "DUPLICATE", f"items[{i}].{field}", "",
                guidance="Submit each investigation target only once.",
            )))
        seen.add(key)

    issues.extend(ledger_issues(tx, case_id, actor, entries, pool, material))
    if issues:
        raise LedgerRejected(issues)
    devices = {d for scope, d, _ in seen if scope == "DEVICE"}
    parents = {d for d in devices if ("DEVICE", d, None) not in seen}
    changed = tx.ensure_ledger_devices(case_id, task_id, parents)
    explicit, ids = tx.upsert_ledger(case_id, task_id, entries)
    changed += explicit + ensure_visible_features(tx, case_id, task_id, devices, pool)
    return {"status": "UPDATED" if changed else "UNCHANGED", "entries_changed": changed,
            "item_ids": ids}
