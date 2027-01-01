"""Optional investigator contributions. The case event journal owns all revisions."""

from ipaddress import IPv4Address, ip_network
from typing import Literal

from pydantic import Field, StrictInt, ValidationError

from anthill.contracts.base import ProposalText, StrictModel
from anthill.evidence.sources import bounded_lookup
from anthill.host.history import material_delivered
from anthill.topology.versions import topology_version


class Update(StrictModel):
    action: Literal["add", "revise", "retract", "challenge"]
    id: ProposalText | None = None
    layer: Literal["l2", "l3", "functional"] | None = None
    source: ProposalText | None = None
    relation: ProposalText | None = None
    target: ProposalText | None = None
    basis: Literal["observed", "inferred"] | None = None
    vlan: StrictInt | None = Field(None, ge=1, le=4094)
    dst_ip: ProposalText | None = None
    evidence_refs: list[ProposalText] | None = Field(None, min_length=1)
    note: ProposalText | None = None


class Batch(StrictModel):
    updates: list[Update] = Field(min_length=1)


def annotate(rows, layer, scope=None):
    for row in rows:
        row["id"] = "AN-" + topology_version([layer, scope, row])[:20]
        row["origin"] = "analyzer"
    return {r["id"]: layer for r in rows}


def contributions(tx, case_id):
    active = {}
    count = 0
    for event in tx.diagnosis_events(case_id):
        if event["kind"] != "logical_topology_update":
            continue
        count += 1
        if old := event.get("replaces"):
            active.pop(old, None)
        if row := event.get("row"):
            active[row["id"]] = row
    if active:
        lookup = bounded_lookup(tx, tx.get(case_id), True)
        active = {k: r for k, r in active.items() if all(map(lookup, r["evidence_refs"]))}
    return active, count


def supplement(active, layer, analyzer_ids, snapshot, query=None):
    def published(row):
        return dict(row, snapshot_changed=row["snapshot"] != snapshot)

    rows = []
    for row in active.values():
        if row["layer"] != layer or "challenges" in row:
            continue
        if query:
            if getattr(query, "vrf", "default") != "default":
                continue  # Existing manual relations have no routing domain.
            if query.relation and query.relation != row["relation"]:
                continue
            devices = {row[k].split(":")[0].upper() for k in ("source", "target")}
            if query.node and query.node.upper() not in devices:
                continue
            if row.get("vlan", query.vlan) != query.vlan:
                continue
            if row.get("dst_ip", query.address) != query.address:
                continue
        rows.append(published(row))
    limited = rows[: query.limit] if query else rows
    targets = set(analyzer_ids) | {r["id"] for r in limited}
    challenges = [published(r) for r in active.values() if r.get("challenges") in targets]
    return dict(
        agent_relations=limited,
        challenges=challenges[: query.limit] if query else challenges,
        challenges_truncated=bool(query and len(challenges) > query.limit),
        agent_relations_truncated=len(limited) < len(rows),
    )


def _validate(raw, actor, devices, delivered, lookup, active, analyzer):
    if not isinstance(raw, dict):
        return [("", "请提交一个关系操作对象。")]
    issues = []
    try:
        Update.model_validate(raw)
    except ValidationError as exc:
        for error in exc.errors():
            field, *rest = error["loc"]
            issues.append((field + "".join(f"[{i}]" for i in rest), error["msg"]))
    action = raw.get("action")
    required = []
    allowed = {"action", "note"}
    if action in ("add", "revise"):
        required.extend(["layer", "source", "relation", "target", "basis"])
        allowed.update(["vlan", "dst_ip"])
        for key in ("source", "target"):
            value = raw.get(key)
            if not isinstance(value, str):
                continue
            try:
                ip_network(value, strict=False)
            except ValueError:
                device, sep, obj = value.partition(":")
                if device.upper() not in devices or (sep and not obj.strip()):
                    issues.append((key, "请使用可读设备 ID、设备:对象或 IP/前缀。"))
        if raw.get("vlan") is not None and raw.get("layer") != "l2":
            issues.append(("vlan", "仅 l2 支持 vlan，请省略。"))
        if raw.get("dst_ip") is not None:
            try:
                if raw.get("layer") != "l3":
                    raise ValueError
                IPv4Address(raw["dst_ip"])
            except ValueError:
                issues.append(("dst_ip", "仅 l3 支持目的 IPv4，请修正或省略。"))
    if action == "challenge":
        required.append("note")
    if action in ("revise", "retract", "challenge"):
        required.append("id")
        key = raw.get("id")
        if isinstance(key, str):
            old = active.get(key)
            if not old and key not in analyzer:
                issues.append(("id", "请从当前拓扑重新选择有效版本 ID。"))
            elif action == "challenge":
                if old and (old["actor"] == actor or "challenges" in old):
                    issues.append(("id", "仅可对其他来源的关系提出反证。"))
            elif not old or old["actor"] != actor or (action == "revise" and "challenges" in old):
                issues.append(("id", "只可修改自己的关系，反证仅可撤回。"))
    if action in ("add", "revise", "challenge"):
        required.append("evidence_refs")
        if isinstance(refs := raw.get("evidence_refs"), list):
            for i, ref in enumerate(refs):
                if isinstance(ref, str) and (ref not in delivered or not lookup(ref)):
                    issues.append(
                        (f"evidence_refs[{i}]", "请先用 read_evidence 读取有效 E 编号的原文。")
                    )
    if action in ("add", "revise", "retract", "challenge"):
        for field in required:
            if raw.get(field) is None:
                issues.append((field, f"{action} 需要此字段。"))
        for field in sorted((raw.keys() & Update.model_fields.keys()) - allowed - set(required)):
            if raw[field] is not None:
                issues.append((field, f"{action} 请省略此字段。"))
    return issues


class UpdateLogicalTopologyTool:
    name = "update_logical_topology"
    input_model = Batch
    foldable = True
    description = (
        "可选批量共享可复用的逻辑关系，仅在当前调查内使用。逐项提交。add 或 revise 提供 layer、"
        "source、relation、target、basis 和已读 evidence_refs。端点用设备 ID、设备:对象或 IP/前缀。"
        "可限定 vlan 或 dst_ip。revise 完整替换自己的关系，retract 撤回自己的记录，均提供当前 id。"
        "challenge 提供其他来源的关系 id、反证 evidence_refs 和 note。"
    )

    def __init__(self, files):
        self.files = files

    def execute(self, arguments, context):
        tx, case, actor = context
        updates = arguments.get("updates")
        if set(arguments) != {"updates"} or not isinstance(updates, list) or not updates:
            return dict(
                status="FAILED",
                errors=[dict(path="updates", message="请仅提交非空 updates 数组。")],
            )
        if not self.files or not self.files.snapshot:
            return dict(
                status="FAILED",
                errors=[dict(path="updates", message="逻辑快照不可用，请稍后重试。")],
            )
        record = tx.get(case)
        active, count = contributions(tx, case)
        delivered = material_delivered(tx, case, actor)
        lookup = bounded_lookup(tx, record, True)
        analyzer = self.files.analyzer_ids
        origin = tx.instances(case)[actor]["capability"]
        request = tx.active_request(case, actor)
        results, errors = [], []
        for index, raw in enumerate(updates):
            issues = _validate(
                raw, actor, record.task.readable_devices, delivered, lookup, active, analyzer
            )
            if issues:
                for field, msg in issues:
                    path = f"updates[{index}]" + (f".{field}" if field else "")
                    errors.append(dict(path=path, message=msg))
                continue
            item = Update.model_validate(raw).model_dump(exclude_none=True)
            action = item.pop("action")
            key = item.pop("id", None)
            old = active.get(key)
            replaces = key if action in ("revise", "retract") else None
            row = None
            if action != "retract":
                if action == "challenge":
                    item.update(challenges=key, layer=old["layer"] if old else analyzer[key])
                refs = set(item.pop("evidence_refs"))
                item.update(actor=actor, origin=origin, snapshot=self.files.snapshot.version)
                # Only combine identical assertions from the same writer and snapshot.
                if action != "revise":
                    for k, previous in active.items():
                        if previous == dict(item, id=k, evidence_refs=previous["evidence_refs"]):
                            replaces = k
                            refs.update(previous["evidence_refs"])
                            break
                item["evidence_refs"] = sorted(refs)
                if replaces and active[replaces] == dict(item, id=replaces):
                    results.append(dict(index=index, status="UNCHANGED", id=replaces))
                    continue
                row = dict(item, id=f"LT{count + 1}")
                active[row["id"]] = row
            if replaces:
                del active[replaces]
            tx.record(
                case,
                kind="logical_topology_update",
                actor=actor,
                action=action,
                request=request,
                replaces=replaces,
                row=row,
                note=item.get("note"),
            )
            count += 1
            results.append(dict(index=index, status="UPDATED", id=row["id"] if row else key))
        changed = any(r["status"] == "UPDATED" for r in results)
        status = (
            ("PARTIAL" if results else "FAILED")
            if errors
            else ("UPDATED" if changed else "UNCHANGED")
        )
        return dict(status=status, results=results, errors=errors)
