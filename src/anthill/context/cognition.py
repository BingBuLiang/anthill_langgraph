"""Pure current-knowledge projection. No delivery, retention or admission decisions."""

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from functools import cache

from anthill.agents.general_diagnosis.terminal import TerminalAction
from anthill.case.tools import result_feedback
from anthill.context.observation import Source, evidence_metadata
from anthill.context.topology import topology_overview
from anthill.contracts.errors import ContractViolation
from anthill.host.history import delivered_messages, formal_reports, material_delivered
from anthill.host.report_authority import current_reports
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.records import BoundRef, Hypothesis
from anthill.topology.pool import TopologyPool
from anthill.topology.versions import topology_id, topology_ref, topology_version


def _pin(binding: BoundRef) -> str:
    # Spans already identify a single immutable version.
    if binding.ref.startswith("E") and binding.version == binding.ref:
        return binding.ref
    return f"{binding.ref}@{binding.version}"


def incoming_relations(state, material=None, *, effective=True):
    incoming = defaultdict(list)
    relations = (state.current_relations(material) if effective and material is not None
                 else state.effective_relations() if effective else state.active_relations)
    for edge in relations:
        incoming[_pin(edge.target)].append(edge)
    return incoming


def project_knowledge(
    role: str, *, topology: TopologyPool, state: EpistemicState | None,
    can_view: Callable[[str], bool],
    evidence_index: Callable[[str], Source | None],
    evaluations: Mapping[tuple[str, str], dict] | None = None,
    results: Mapping[str, TerminalAction] | None = None,
    targets: Iterable[str] = (),
    assigned: Mapping[str, Hypothesis] | None = None,
    incoming=None,
) -> dict:
    """Project the authorized current task graph independently of request focus.

    The caller supplies authorized topology support and disclosure checks
    (exact object, relation, message and Result pins); no identifier grants access.
    evidence_index must resolve only authorized, current, source-verified indices,
    including epoch and archive checks. None means unavailable, not absent.
    evaluations are authorized applicable current_reports keyed by (message, target).
    results are *revalidated* saved proposals by Result ID, never the raw save log.
    Result admission, actual original text and delivery remain outside this view.
    """
    if role not in {"diagnosis.scoping", "diagnosis.general", "diagnosis.verifier"}:
        raise ContractViolation("UNKNOWN_ROLE")
    if state is not None and topology.case_id != state.case_id:
        raise ContractViolation("CASE_MISMATCH")
    verification = role == "diagnosis.verifier"
    graph, structures = topology_overview(topology, can_view, verification)
    view: dict = {"topology": graph}
    if role == "diagnosis.scoping":
        return view

    if state is None:
        raise ContractViolation("DIAGNOSTIC_TASK_REQUIRED")
    objects: dict = {f"{r.ref}@{r.version}": r for r in state.claims.values()}
    for ref in state.hypothesis_refs:
        h = state.hypothesis(ref)
        if h is not None:
            objects[f"{ref}@{h.version}"] = h
    # Only open verification assignments add historical nodes to the current graph.
    if verification and assigned:
        objects.update(assigned)
    visible = {pin for pin in objects if can_view(pin)}
    if verification and not visible.issuperset(targets):
        raise ContractViolation("REQUEST_TARGET_UNAVAILABLE")

    evaluations_by_target = defaultdict(list)
    if incoming is None:
        basis = topology.citation_basis()

        def material(ref):
            if ref in basis:
                return topology_version(basis[ref])
            if ref.startswith("E") and can_view(ref):
                source = evidence_index(ref)
                if source and evidence_metadata(state.case_id, ref, source):
                    return ref
            return None

        incoming = incoming_relations(state, material)
    active_incoming = incoming_relations(state, effective=False)
    for (message, target), review in sorted((evaluations or {}).items()):
        if review["hypothesis"] == target:
            evaluations_by_target[target].append((message, review))

    nodes, evidence, relations, judgments, limited = {}, {}, [], [], set()

    @cache
    def include(pin: str) -> bool:
        if pin in structures or pin in visible:
            return True
        if pin.startswith("E") and can_view(pin):
            source = evidence_index(pin)
            if source and (index := evidence_metadata(state.case_id, pin, source)):
                evidence[pin] = index
                return True
        return False

    # Include isolated nodes and all uses of shared premises, once per exact version.
    for target in sorted(visible):
        obj = objects[target]
        node = obj.model_dump(mode="json")
        if rationale := state.explanation(obj.ref, obj.version):
            node["rationale"] = rationale
        nodes[target] = dict(node, version_ref=target)
        effective_refs = {edge.ref for edge in incoming[target]}
        for edge in active_incoming[target]:
            if edge.ref not in effective_refs:
                limited.add(target)
        for edge in incoming[target]:
            if not can_view(edge.ref) or not include(_pin(edge.source)):
                limited.add(target)
                continue
            item = edge.model_dump(mode="json", exclude={"citation_receipt_ids"})
            if topology_ref(edge.source.ref):
                item["source"] = {"ref": topology_id(edge.source.ref)}
            relations.append(dict(item, ref=edge.ref))
        for mid, review in evaluations_by_target[target]:
            if not can_view(mid):
                continue
            refs = {key: [pin for pin in review[key] if include(pin)]
                    for key in ("references", "source_pins")}
            item = {key: review[key] for key in ("hypothesis", "coverage", "verdict")}
            if any(len(refs[key]) != len(review[key]) for key in refs):
                limited.add(target)
                item["body_withheld"] = True
            else:
                item["reason"] = review["reason"]
            judgments.append(dict(item, message_id=mid, **refs))

    view["cognition"] = {
        "nodes": [nodes[k] for k in sorted(nodes)], "relations": relations,
        **({"evaluations": judgments} if evaluations is not None else {}),
        "unavailable_dependencies_of": sorted(limited),
    }
    view["evidence_index"] = [evidence[k] for k in sorted(evidence)]
    if not verification and results is not None:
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


def diagnosis_candidates(tx, case, actor, structure, state, graph_pins):
    case_id = case.case_id
    delivered = material_delivered(tx, case_id, actor)
    candidates = {}
    for ref in state.hypothesis_refs:
        row = state.hypothesis(ref)
        pin = f"{ref}@{row.version}"
        if (row.producer.instance_handle != actor and pin not in delivered
                or not all(case.task.allows_fault_target(device) for device in row.fault_targets)):
            continue
        candidates[pin] = {
            "version_ref": pin, "fault_targets": list(row.fault_targets), "reports": [],
            **({"mechanism": row.mechanism} if pin not in graph_pins else {}),
        }

    if candidates:
        confirmed = dict(delivered_messages(tx, case_id, actor))
        active = current_reports(
            tx, case_id, actor, state,
            topology_version=lambda ref: topology_version(structure[ref]) if ref in structure else None,
        )
        for message in formal_reports(tx, case_id, receiver=actor):
            mid = message["message_id"]
            target = message["hypothesis"]
            if target in candidates and target in confirmed.get(mid, ()):
                candidates[target]["reports"].append({
                    "message_id": mid, "coverage": message["coverage"], "verdict": message["verdict"],
                    "applicable": (mid, target) in active,
                })

    return candidates


def diagnosis_context(tx, case, actor, structure, *, state, graph_pins):
    """Show saved Results and pending coverage feedback to their author."""
    case_id = case.case_id
    log = tx.diagnosis_events(case_id)
    candidates = diagnosis_candidates(tx, case, actor, structure, state, graph_pins)
    saved, pending = result_feedback(log, actor)
    current = next(reversed(saved.values()), {})
    submitted = [{
        "result_ref": row["ref"], "kind": row["proposal"]["kind"],
        "summary": row["proposal"].get("summary") or row["proposal"].get("reason", ""),
        "hypotheses": ([row["proposal"]["hypothesis"]] if row["proposal"].get("hypothesis")
                       else list(row["proposal"].get("hypotheses", ()))),
        "reports": row["proposal"].get("reports", []),
        "limitations": row["proposal"].get("limitations", []),
        "unresolved": row["proposal"].get("unresolved", []),
    } for row in saved.values()]
    notices = [{"result_ref": row["ref"]} for row in pending]

    selected = _selected(current.get("proposal", {}), candidates)
    for pin, item in candidates.items():
        item["in_current_result"] = pin in selected

    return {
        "diagnostic_hypotheses": list(candidates.values()),
        "current_result_ref": current.get("ref"),
        **({"submitted_results": submitted} if submitted else {}),
        **({"diagnostic_coverage": notices} if notices else {}),
    }


def _selected(proposal, candidates):
    # A saved Result can become stale. Show only its current candidate links.
    pins = [proposal["hypothesis"]] if proposal.get("kind") == "CONCLUDE" else proposal.get("hypotheses", ())
    return [pin for pin in pins if pin in candidates]
