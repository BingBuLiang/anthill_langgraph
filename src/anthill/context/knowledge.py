"""Pure current-knowledge projection. No delivery, retention or admission decisions."""

from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping
from functools import cache

from anthill.agents.general_diagnosis.terminal import TerminalAction
from anthill.contracts.errors import ContractViolation
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.observation_records import ObservationRecord
from anthill.evidence.records import EvidenceRecord
from anthill.evidence.references import evidence_pin
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.records import BoundRef
from anthill.topology.pool import TopologyPool
from anthill.topology.query import select_topology
from anthill.topology.versions import topology_version

Source = tuple[EvidenceRecord, ObservationRecord, EvidenceSpan | None]


def _pin(binding: BoundRef) -> str:
    # Spans already identify a single immutable version.
    if binding.ref.startswith("span:") and binding.version == binding.ref:
        return binding.ref
    return f"{binding.ref}@{binding.version}"


def _index(case_id: str, pin: str, source: Source) -> dict | None:
    record, observation, span = source
    if (record.case_id != case_id or observation.case_id != case_id
            or observation.observation_id != record.observation_id):
        return None
    if span is None:
        if pin != f"{record.evidence_id}@{evidence_pin(record)}":
            return None
    elif span.span_id != pin or span.observation_id != observation.observation_id:
        return None

    # Preserve the actual scope and negative-proof conditions, not fact/payload
    # blobs. An observed absence is not a proof outside its recorded coverage.
    entry = record.model_dump(mode="json", exclude_none=True, include={
        "evidence_id", "observation_id", "subject_key", "version", "origin",
        "coverage", "source_span", "source_config_digest", "capability",
        "parser_version", "semantic_model_version",
    })
    entry.update(version_ref=pin, operation=observation.operation)
    if isinstance(record.fact.get("present"), bool):
        entry["present"] = record.fact["present"]
    if span is not None:
        capture = next((
            r for r in observation.raw_output_refs if r.stream == span.stream
            and r.digest == span.blob_digest and span.end_byte <= r.captured_bytes
        ), None)
        if capture is None:
            return None
        entry["span"] = span.model_dump(mode="json", exclude={"retained_by", "receipt_id"})
        entry["capture"] = capture.model_dump(mode="json", exclude={"digest", "stream"})
    return entry


def _topology(pool, source_allowed, can_view, verification):
    # Edges in the open property graph have no machine-readable verification
    # dependency boundary. Use §4.2's explicit assignment-authorized fallback,
    # never a guessed path or a fixed number of hops.
    basis = select_topology(pool, source_allowed).citation_basis()
    nodes, edges, pins = {}, [], set()
    # Process nodes before edges so neither endpoint can bypass its own grant.
    for ref, row in sorted(basis.items(), key=lambda item: item[0].startswith("topology:edge:")):
        pin = f"{ref}@{topology_version(row)}"
        if not can_view(pin):
            continue
        if ref.startswith("topology:node:"):
            nodes[row["id"]] = dict(row, version_ref=pin)
        elif row["source"] in nodes and row["target"] in nodes:
            edges.append(dict(row, version_ref=pin))
        else:
            continue
        pins.add(pin)
    return {
        "scope": "assignment_authorized" if verification else "case_authorized",
        "nodes": [nodes[k] for k in sorted(nodes)],
        "edges": sorted(edges, key=lambda edge: edge["id"]),
    }, pins


def project_knowledge(
    role: str, *, topology: TopologyPool, state: EpistemicState,
    source_allowed: Callable[[str, str], bool], can_view: Callable[[str], bool],
    evidence_index: Callable[[str], Source | None],
    evaluations: Mapping[tuple[str, str], dict], results: Mapping[str, TerminalAction],
    targets: Iterable[str] = (),
) -> dict:
    """Project one consistent, currently authorized Case/assignment snapshot.

    The caller supplies assignment-scoped topology support and disclosure checks
    (exact object, relation, message and Result pins); no identifier grants access.
    evidence_index must resolve only authorized, current, source-verified indices,
    including epoch and archive checks. None means unavailable, not absent.
    evaluations are authorized applicable current_reports keyed by (message, target).
    results are *revalidated* saved proposals by Result ID, never the raw save log.
    Result admission, actual original text and delivery remain outside this view.
    """
    if role not in {"diagnosis.scoping", "diagnosis.general", "diagnosis.verifier"}:
        raise ContractViolation("UNKNOWN_ROLE")
    if topology.case_id != state.case_id:
        raise ContractViolation("CASE_MISMATCH")
    verification = role == "diagnosis.verifier"
    graph, structures = _topology(topology, source_allowed, can_view, verification)
    view: dict = {"topology": graph}
    if role == "diagnosis.scoping":
        return view

    objects: dict = {f"{r.ref}@{r.version}": r for r in state.claims.values()}
    for ref in state.hypothesis_refs:
        h = state.hypothesis(ref)
        if h is not None:
            objects[f"{ref}@{h.version}"] = h
    roots = sorted(set(targets)) if verification else [p for p in sorted(objects) if can_view(p)]
    if verification and any(pin not in objects or not can_view(pin) for pin in roots):
        raise ContractViolation("REQUEST_TARGET_UNAVAILABLE")

    incoming, reviews = defaultdict(list), defaultdict(list)
    for edge in state.relations:
        incoming[_pin(edge.target)].append(edge)
    for (message, target), review in sorted(evaluations.items()):
        if review["target_ref"] == target:
            reviews[target].append((message, review))

    pending = deque(roots)
    nodes, evidence, relations, judgments, limited = {}, {}, [], [], set()

    @cache
    def include(pin: str) -> bool:
        if pin in structures:
            return True
        if not can_view(pin):
            return False
        if pin in objects:
            pending.append(pin)
            return True
        if pin.startswith(("ev:", "span:")):
            source = evidence_index(pin)
            if source and (index := _index(state.case_id, pin, source)):
                evidence[pin] = index
                return True
        return False

    # Walk incoming grounds, support AND refutation. Shared premises and cycles
    # are keyed by exact version, not text. Never follow a premise's other uses.
    while pending:
        target = pending.popleft()
        if target in nodes:
            continue
        obj = objects[target]
        node = obj.model_dump(mode="json")
        if rationale := state.explanation(obj.ref, obj.version):
            node["rationale"] = rationale
        nodes[target] = dict(node, version_ref=target)
        for edge in incoming[target]:
            if not can_view(edge.ref) or not include(_pin(edge.source)):
                limited.add(target)
                continue
            item = edge.model_dump(mode="json", exclude={"citation_receipt_ids"})
            relations.append(dict(item, ref=edge.ref))
        for mid, review in reviews[target]:
            if not can_view(mid):
                continue
            refs = {key: [pin for pin in review[key] if include(pin)]
                    for key in ("references", "source_pins")}
            item = {key: review[key] for key in ("target_ref", "coverage", "verdict")}
            if any(len(refs[key]) != len(review[key]) for key in refs):
                limited.add(target)
                item["body_withheld"] = True
            else:
                item["reason"] = review["reason"]
            judgments.append(dict(item, message_id=mid, **refs))

    view["cognition"] = {
        "nodes": [nodes[k] for k in sorted(nodes)], "relations": relations,
        "evaluations": judgments, "unavailable_dependencies_of": sorted(limited),
    }
    view["evidence_index"] = [evidence[k] for k in sorted(evidence)]
    if not verification:
        view["results"] = []
        for ref, action in sorted(results.items()):
            if not can_view(ref):
                continue
            proposal = action.model_dump(mode="json", exclude_none=True)
            selected = ([proposal["hypothesis"]] if "hypothesis" in proposal
                        else proposal.get("hypotheses", ()))
            if all(pin in nodes for pin in selected):
                view["results"].append(dict(proposal, result_ref=ref))
    return view
