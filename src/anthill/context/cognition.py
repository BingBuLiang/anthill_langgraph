"""Pure current-knowledge projection. No delivery, retention or admission decisions."""

from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping
from functools import cache

from anthill.agents.general_diagnosis.terminal import TerminalAction
from anthill.case.tools import result_feedback
from anthill.communication.messages import formal_reports
from anthill.context.observation import Source, evidence_metadata
from anthill.context.topology import topology_overview
from anthill.contracts.errors import ContractViolation
from anthill.host.history import delivered_messages, material_delivered
from anthill.host.report_authority import current_reports
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.records import BoundRef
from anthill.topology.pool import TopologyPool
from anthill.topology.versions import topology_version


def _pin(binding: BoundRef) -> str:
    # Spans already identify a single immutable version.
    if binding.ref.startswith("E") and binding.version == binding.ref:
        return binding.ref
    return f"{binding.ref}@{binding.version}"


def project_knowledge(
    role: str, *, topology: TopologyPool, state: EpistemicState,
    can_view: Callable[[str], bool],
    evidence_index: Callable[[str], Source | None],
    evaluations: Mapping[tuple[str, str], dict] | None = None,
    results: Mapping[str, TerminalAction] | None = None,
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
    graph, structures = topology_overview(topology, can_view, verification)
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
    for (message, target), review in sorted((evaluations or {}).items()):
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
        if pin.startswith("E"):
            source = evidence_index(pin)
            if source and (index := evidence_metadata(state.case_id, pin, source)):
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


def public_locations(action):
    rows = []
    for index, item in enumerate(action.get("locations", ())):
        row = dict(item)
        row["sources"] = row.pop("references", [])
        outputs = [{k: v for k, v in value.items() if k != "location_index" and v is not None}
                   for value in action.get("output_selections", ()) if value["location_index"] == index]
        if outputs:
            row["outputs"] = outputs
        rows.append(row)
    return rows


def diagnosis_context(tx, case, actor, structure, *, state, graph_pins):
    """Show saved Results and pending coverage feedback to their author."""
    case_id = case.case_id
    log = tx.diagnosis_events(case_id)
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
        for message in formal_reports(tx, case_id):
            mid = message["message_id"]
            for item in message["reviews"]:
                target = item["target_ref"]
                if target in candidates and target in confirmed.get(mid, ()):
                    candidates[target]["reports"].append({
                        "message_id": mid, "coverage": item["coverage"], "verdict": item["verdict"],
                        "applicable": (mid, target) in active,
                    })

    saved, pending = result_feedback(log, actor)
    current = next(reversed(saved.values()), {})
    submitted = [{
        "result_ref": row["ref"], "kind": row["proposal"]["kind"],
        "hypotheses": list(_selected(row["proposal"], candidates)),
        "reports": row["proposal"].get("reports", []),
        "limitations": row["proposal"].get("limitations", []),
        "unresolved": row["proposal"].get("unresolved", []),
    } for row in saved.values()]
    selected_pins = {pin for item in submitted for pin in item["hypotheses"]}
    notices = []
    for row in pending:
        action = row["proposal"]
        selected = _selected(action, candidates)
        notices.append({
            "result_ref": row["ref"],
            "kind": action["kind"],
            **({"hypothesis": action["hypothesis"], "locations": public_locations(action)}
               if action["kind"] == "CONCLUDE" and selected else {"hypotheses": selected}),
            "not_selected": [pin for pin in candidates if pin not in selected_pins],
            "open_requests": [ref for ref, (sender, _) in tx.relations(case_id).items() if sender == actor],
            "guidance": "Select saved Results in FINISH, continue investigation or submit a revision.",
        })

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
