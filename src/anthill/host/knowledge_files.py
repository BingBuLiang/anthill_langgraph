"""Read-only evidence spans and task-scoped E-C-H views, never delivery receipts."""

import json
import re

from anthill.contracts.errors import DomainError
from anthill.evidence.anchors import capture_for
from anthill.evidence.sources import evidence_coordinates, evidence_metadata, evidence_source
from anthill.host.history import formal_reports, formal_request
from anthill.host.instances import ROOT_TASK, root_task_actor
from anthill.host.report_authority import current_reports
from anthill.host.shared_files import SharedFiles, observation_paths, table_line
from anthill.reasoning.graph import load_task_graph
from anthill.topology.query import source_lookup
from anthill.topology.versions import topology_id, topology_ref, topology_version


def evidence_review(entries, ref, purpose, total_lines):
    """Describe excerpt boundaries, never infer whether a proposition is true."""
    row = entries[ref]
    first, last = row["line_range"]
    review = {}
    guidance = []
    overlaps = {}
    for other, entry in entries.items():
        if other == ref or entry["observation_id"] != row["observation_id"]:
            continue
        left, right = entry["line_range"]
        if entry["stream"] == row["stream"] and left <= last and right >= first:
            overlaps[other] = [max(left, first), min(right, last)]
    if overlaps:
        review["overlaps"] = overlaps
        guidance.append("Reuse matching evidence. Shared lines are not independent support.")

    if row["command"].startswith("display ip routing-table") and row["stream"] == "stdout":
        if first > 1 or last < total_lines:
            review["missing_ranges"] = [
                [a, b] for a, b in ((1, first - 1), (last + 1, total_lines)) if a <= b
            ]
            guidance.append(
                "Ranges outside this excerpt may be covered elsewhere. "
                "Verify the full table, scope and totals before inferring absence."
            )

    if row["command"] == "display current-configuration" and purpose and row["text"]:
        # Compare interface labels and the address part of CIDRs (VRP uses dotted masks).
        labels = re.findall(
            r"(?<![\w.-])(?:(?:Vbdif|Vlanif|GE|Eth-Trunk|LoopBack)\d+(?:[/.]\d+)*"
            r"|(?:\d+\.){3}\d+(?=/\d+))", purpose, re.I,
        )
        tokens = {t.casefold() for t in row["text"].split()}
        missing = sorted({label for label in labels if label.casefold() not in tokens})
        if missing:
            review["unmatched_literals"] = missing
            guidance.append("These purpose literals are missing here. Check object and line range.")
    if guidance:
        review["guidance"] = " ".join(guidance)
    return review


def evidence_index(tx, workspace):
    case = workspace.case_id
    paths = observation_paths(workspace)
    authors = {}
    for event in tx.diagnosis_events(case):
        if event["kind"] == "physical_restored":
            for ref in event["evidence"]:
                authors.setdefault(ref, "Host")
        elif event.get("name") == "record_evidence" and event.get("outcome") == "EXECUTED":
            for ref in (event.get("runtime_facts") or {}).get("created_refs", ()):
                authors[ref] = event["actor"]
    entries = {}
    for span in reversed(tx.spans(case, limit=-1)):
        ref = span.span_id
        try:
            observation, span = evidence_source(tx, case, ref)
        except (DomainError, KeyError):
            continue
        raw = capture_for(observation, span)
        entries[ref] = dict(
            evidence_metadata(observation, span),
            path=paths(observation, raw.digest) if span.stream == "stdout" else None,
            registered_by=authors.get(ref),
        )
    return dict(revision=len(entries), snapshot_id=workspace.version, evidence=entries)


def evidence_body(tx, case, ref):
    """Always resolve the registered capture, including superseded observations."""
    try:
        source, span, raw, left, right = evidence_coordinates(tx, case, ref)
        capture = tx.raw_outputs(case).read_capture(
            raw.digest, raw.captured_bytes, account=lambda _: None
        )
        if not 0 <= left < right <= len(capture):
            return None
        return dict(
            evidence_metadata(source, span), material_ref=ref, start_byte=left,
            end_byte=right, byte_range=[left, right], text=capture[left:right].decode(),
        )
    except (DomainError, KeyError, UnicodeError):
        return None


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def evidence_line(ref, entry):
    return f"{_compact(ref)}:{_compact(entry)}"


def evidence_json(data):
    """Keep the JSON mapping and make each span independently searchable with grep."""

    header = _compact({k: v for k, v in data.items() if k != "evidence"})
    rows = (evidence_line(ref, row) for ref, row in data["evidence"].items())
    return (header[:-1] + ',"evidence":{\n' + ",\n".join(rows) + "\n}}").encode()


def graph_view(tx, case, actor, evidence):
    state = load_task_graph(tx, case, actor)
    aliases = {v: k for k, v in state.communication_ids().items()}
    relation_ids = {v: k for k, v in state.relation_ids().items()}
    _, visible = source_lookup(tx, tx.get(case), True)
    basis = visible(tx.topology(case)).citation_basis()
    versions = {ref: topology_version(row) for ref, row in basis.items()}

    def material(ref):
        return ref if ref in evidence else versions.get(ref)

    def statement(pin):
        key, _, version = pin.rpartition("@")
        return f"{aliases[key]}@{version}"

    def endpoint(pin):
        if topology_ref(pin.ref):
            return topology_id(pin.ref)
        if pin.ref in evidence:
            return pin.ref
        return f"{aliases[pin.ref]}@{pin.version}"

    data = dict(hypotheses=[], claims=[], relations=[], history=[], pending=[], reports=[])
    current = set()
    for key, short in aliases.items():
        hypothesis = state.hypothesis(key)
        row = hypothesis or state.claims[key]
        current.add(f"{key}@{row.version}")
        for version in range(1, row.version + 1):
            node = state.hypothesis_at(key, version) if hypothesis else state.claim_at(key, version)
            item = dict(ref=f"{short}@{version}", created_by=node.producer.instance_handle)
            group = "hypotheses" if hypothesis else "claims"
            if hypothesis:
                item.update(
                    mechanism=node.mechanism,
                    fault_targets=list(node.fault_targets),
                    rationale=state.explanation(key, version),
                )
            else:
                item.update(statement=node.statement)
            data[group if version == row.version else "history"].append(item)
    for edge in state.current_relations(material):
        item = dict(
            ref=relation_ids[edge.ref],
            source=endpoint(edge.source),
            target=endpoint(edge.target),
            relation=edge.relation,
            reason=edge.reason,
            created_by=edge.producer.instance_handle,
        )
        if topology_ref(edge.source.ref):
            item["topology_version"] = edge.source.version
        data["relations"].append(item)

    rows = tx.instances(case)
    for rid, (caller, verifier) in tx.relations(case).items():
        if rows[caller]["task_id"] != state.task_id or rows[verifier]["task_id"] != state.task_id:
            continue
        if pin := formal_request(tx, case, rid):
            data["pending"].append(dict(hypothesis=statement(pin), verifier=verifier))
    applicable = {}
    for msg in formal_reports(tx, case):
        receiver = msg["receiver"]
        if rows[receiver]["task_id"] != state.task_id:
            continue
        if receiver not in applicable:
            applicable[receiver] = current_reports(
                tx, case, receiver, state, topology_version=versions.get
            )
        pin = msg["hypothesis"]
        data["reports"].append(
            dict(
                hypothesis=statement(pin),
                verifier=msg["sender"],
                coverage=msg["coverage"],
                verdict=msg["verdict"],
                claims=[statement(ref) for ref in msg["references"]],
                applicable=pin in current and (msg["message_id"], pin) in applicable[receiver],
            )
        )
    data["revision"] = topology_version(data)
    return data


def graph_markdown(data):
    lines = [
        "# 诊断认知图",
        "",
        f"版本 `{data['revision']}`",
        "",
        "仅列当前假设、判断和有效关系。历史版本见 graph.json，报告按假设版本区分。",
        "关系不代表验证通过。请独立核查原文、适用条件和反证，重复引用同一证据只算一份依据。",
    ]

    def table(title, headings, rows):
        lines.extend(["", f"## {title}", ""])
        if not rows:
            lines.append("暂无记录。")
            return
        names = headings.split()
        lines.extend([table_line(names), table_line(["---"] * len(names))])
        lines.extend(table_line(row) for row in rows)

    table(
        "假设",
        "版本 候选机制 故障对象 提出者",
        [
            (h["ref"], h["mechanism"], ", ".join(h["fault_targets"]) or "待定位", h["created_by"])
            for h in data["hypotheses"]
        ],
    )
    table(
        "判断",
        "版本 内容 提出者",
        [(c["ref"], c["statement"], c["created_by"]) for c in data["claims"]],
    )
    table(
        "依据、支持与反证",
        "ID 来源 关系 目标 理由",
        [
            (r["ref"], r["source"], r["relation"], r["target"], r["reason"] or "—")
            for r in data["relations"]
        ],
    )
    table("在途验证", "假设 HVA", [(p["hypothesis"], p["verifier"]) for p in data["pending"]])
    table(
        "正式报告",
        "假设 HVA 覆盖 判断 引用 当前适用",
        [
            (
                r["hypothesis"],
                r["verifier"],
                r["coverage"],
                r["verdict"],
                ", ".join(r["claims"]),
                "是" if r["applicable"] else "否",
            )
            for r in data["reports"]
        ],
    )
    return "\n".join(lines) + "\n"


class KnowledgeFiles:
    def __init__(self, workspace):
        self.workspace = workspace
        self.evidence = SharedFiles(workspace.base / "evidence")
        self.graphs = {}
        self.entries = {}

    def refresh_evidence(self, tx):
        self.workspace.sync(tx)
        data = evidence_index(tx, self.workspace)
        self.entries = data["evidence"]
        self.evidence.publish("evidence_index.json", evidence_json(data))
        rows = {}
        for ref, entry in self.entries.items():
            body = evidence_body(tx, self.workspace.case_id, ref)
            rows[ref] = dict(entry, text=body["text"] if body else None)
        self.evidence.publish("evidence.json", evidence_json(dict(data, evidence=rows)))
        return rows

    def refresh_graph(self, tx, actor):
        case = self.workspace.case_id
        task = tx.instances(case)[actor]["task_id"]
        if task is None:
            actor = root_task_actor(tx, case)
            if actor is None:
                return
            task = tx.instances(case)[actor]["task_id"]
        if task not in self.graphs:
            root = self.workspace.base
            if task != ROOT_TASK:
                root = root / ".tasks" / topology_version(task)
                root.mkdir(parents=True)
            self.graphs[task] = SharedFiles(root / "cognition")
        data = graph_view(tx, case, actor, self.entries)
        files = self.graphs[task]
        files.write_json("graph", data)
        files.publish("graph.md", graph_markdown(data).encode())

    def attach(self, tx, actor):
        folder = self.workspace.agent(actor).topology.parent
        self.refresh_evidence(tx)
        self.evidence.attach(folder / "evidence")
        if task := tx.instances(self.workspace.case_id)[actor]["task_id"]:
            self.refresh_graph(tx, actor)
            self.graphs[task].attach(folder / "cognition")
