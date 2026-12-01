"""Read-only presentation of a committed diagnosis and its terminal E–C–H snapshot."""

from collections import defaultdict, deque
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

from anthill.contracts.diagnosis import DiagnosisResult
from anthill.contracts.explanation import (
    ExplanationEdge,
    ExplanationEdgeKind,
    ExplanationGraphSummary,
)

BACKWARD = {
    ExplanationEdgeKind.GROUNDED_IN,
    ExplanationEdgeKind.DEPENDS_ON,
    ExplanationEdgeKind.DERIVED_FROM,
    ExplanationEdgeKind.INFORMED_BY,
    ExplanationEdgeKind.REVISED_FROM,
}
FORWARD = {
    ExplanationEdgeKind.SUPPORTS,
    ExplanationEdgeKind.ALTERNATIVE_TO,
    ExplanationEdgeKind.WEAKENS,
    ExplanationEdgeKind.INDICATES,
    ExplanationEdgeKind.COUNTERINDICATES,
}
INACTIVE = {"STALE", "SUPERSEDED", "HISTORICAL", "INVALIDATED", "RETRACTED", "WITHDRAWN"}


def keyed(rows, key):
    return {row[key]: row for row in rows if row.get(key)}


def ref(kind: str, identity: str) -> dict[str, str]:
    return {"kind": kind, "id": identity}


def node_id(kind: str, identity: str) -> str:
    return f"{kind}:{identity}"


def node(kind, identity, role, label, status=None, *, details=None, refs=(), display_only=False):
    return {
        "id": node_id(kind, identity),
        "role": role,
        "label": label,
        "status": status,
        "refs": list(refs) if display_only else [ref(kind, identity), *refs],
        "details": details or {},
        "display_only": display_only,
    }


def edge(source, target, relation, *, original=None, refs=(), status=None):
    return {
        "id": "edge-"
        + sha256(repr((source, target, relation, original)).encode()).hexdigest()[:20],
        "source": source,
        "target": target,
        "relation": relation,
        "status": status,
        "original_edge": original,
        "refs": list(refs),
        "display_only": original is None,
    }


@dataclass
class DiagnosisGraphSnapshot:
    graph: ExplanationGraphSummary
    case: dict[str, Any]
    terminal: dict[str, Any]
    terminal_sequence: int
    result: DiagnosisResult | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    invalidations: dict[str, Any] = field(default_factory=dict)
    observations: dict[str, Any] = field(default_factory=dict)
    findings: dict[str, Any] = field(default_factory=dict)
    interpretations: dict[str, Any] = field(default_factory=dict)
    preview: Any = None

    def __post_init__(self):
        if self.graph.case_id != self.case["case_id"]:
            raise ValueError("E–C–H snapshot belongs to a different Case")
        l5 = self.terminal.get("l5_input") or {}
        if l5 and (
            l5.get("case_id") != self.graph.case_id
            or l5.get("scope_revision") != self.graph.revision
            or l5.get("evidence_version") != self.graph.evidence_version
        ):
            raise ValueError("terminal decision input and E–C–H snapshot versions differ")
        if self.result and (
            self.case["status"] != "COMPLETED"
            or self.result.case_id != self.graph.case_id
            or self.result.proposal.scope_revision != self.graph.revision
            or self.result.proposal.evidence_version != self.graph.evidence_version
            or l5.get("case_revision", self.result.case_revision) != self.result.case_revision
        ):
            raise ValueError("committed RCA and terminal E–C–H snapshot versions differ")

    @property
    def result_ref(self):
        prefix = "diagnosis-result" if self.result else "diagnosis-trace"
        return ref(prefix, f"{prefix}:{self.graph.case_id}")

    def view(self, view_type):
        partial = self.terminal.get("partial_diagnosis") or {}
        epistemic = self.terminal.get("epistemic_state") or {}
        hypotheses = keyed(epistemic.get("hypotheses", ()), "ref")
        graph_nodes = {node_id(n.kind, n.id): n for n in self.graph.nodes}
        proposal = self.result.proposal if self.result else None
        accepted = sorted(set(proposal.selected_hypotheses)) if proposal else []
        candidates = sorted(set(partial.get("candidate_hypotheses", ())) - set(accepted))
        roots = [*accepted, *candidates]
        task = self.case.get("task") or {}
        limitations = []
        if reason := self.terminal.get("reason"):
            if self.case["status"] != "COMPLETED":
                limitations.append(
                    {"kind": "stop_reason", "text": reason, "refs": [self.result_ref]}
                )
        for category in ("certainty_disclaimer", "follow_up"):
            if value := partial.get(category):
                limitations.append({"kind": category, "text": value, "refs": [self.result_ref]})
        for identity in roots:
            if node_id("hypothesis", identity) not in graph_nodes:
                limitations.append(missing(ref("hypothesis", identity)))
            for value in hypotheses.get(identity, {}).get("unresolved_preconditions", ()):
                limitations.append(
                    {
                        "kind": "unresolved_precondition",
                        "text": value,
                        "refs": [ref("hypothesis", identity)],
                    }
                )
        unknowns = keyed(epistemic.get("critical_unknowns", ()), "ref")
        blocking = set(partial.get("blocking_unknown_refs", ()))
        if proposal:
            blocking.update(proposal.blocking_unknown_refs)
        for identity in sorted(blocking):
            if identity in unknowns or node_id("critical_unknown", identity) in graph_nodes:
                limitations.append(
                    {
                        "kind": "blocking_unknown",
                        "text": unknowns.get(identity, {}).get("question") or identity,
                        "refs": [ref("critical_unknown", identity)],
                    }
                )
            else:
                limitations.append(missing(ref("critical_unknown", identity)))
        if not roots:
            limitations.append(
                {
                    "kind": "missing_anchor",
                    "text": "The result contains no RCA or candidate reference.",
                    "refs": [self.result_ref],
                }
            )
        if view_type == "diagnostic_reasoning":
            nodes, edges = self.reasoning(
                graph_nodes, hypotheses, accepted, candidates, blocking, limitations
            )
        elif view_type == "fault_causal":
            nodes, edges = self.causal(graph_nodes, hypotheses, accepted, candidates, limitations)
        else:
            raise ValueError(f"unknown view: {view_type}")
        return {
            "schema_version": "1.0",
            "view_type": view_type,
            "run_id": self.graph.case_id,
            "snapshot": {
                "scope_revision": self.graph.revision,
                "evidence_version": self.graph.evidence_version,
                "terminal_event_sequence": self.terminal_sequence,
                "case_revision": self.case.get("revision"),
                "decision_case_revision": self.result.case_revision if self.result else None,
            },
            "result_status": self.case["status"],
            "result_refs": {
                "result": self.result_ref,
                "accepted_rcas": [ref("hypothesis", identity) for identity in accepted],
                "reported_candidates": [ref("hypothesis", identity) for identity in candidates],
            },
            "task_scope": {
                key: sorted(task.get(key, ()))
                for key in ("readable_devices", "excluded_fault_targets")
            },
            "nodes": nodes,
            "edges": edges,
            "limitations": limitations,
        }

    def reasoning(self, graph_nodes, hypotheses, accepted, candidates, blocking, limitations):
        adjacent = defaultdict(list)
        for raw in self.graph.edges:
            orientation = explanation_direction(raw)
            if orientation is not None:
                upstream, downstream = orientation
                adjacent[downstream].append((upstream, raw))
        result_node = node(
            "display",
            "result",
            "RESULT",
            {
                "COMPLETED": "Host accepted the diagnosis",
                "ABSTAINED": "Diagnosis abstained · candidates remain unconfirmed",
                "FAILED": "Diagnosis failed",
            }.get(self.case["status"], self.case["status"]),
            self.case["status"],
            refs=[self.result_ref],
            display_only=True,
            details={
                "reason": self.terminal.get("reason"),
                "stop_code": self.terminal.get("stop_code"),
                "result": self.result.model_dump(mode="json") if self.result else None,
            },
        )
        links = [(ref("hypothesis", identity), "ADOPTED_RCA") for identity in accepted]
        links += [(ref("hypothesis", identity), "REPORTED_CANDIDATE") for identity in candidates]
        links += [
            (ref("critical_unknown", identity), "BLOCKING_UNKNOWN") for identity in sorted(blocking)
        ]
        if self.result:
            proposal = self.result.proposal
            if proposal.causal_adequacy:
                links += [
                    (ref("evidence", f), "DECISION_BASIS")
                    for f in proposal.causal_adequacy.evidence_refs
                ]
            links += [
                (ref(kind, basis), "CONTRADICTION_REVIEW")
                for judgment in proposal.contradictions
                for kind, refs in (("finding", judgment.finding_refs), ("evidence", judgment.evidence_refs))
                for basis in refs
            ]
            for judgment in proposal.alternatives:
                links.append((ref("hypothesis", judgment.hypothesis_ref), "REVIEWED_ALTERNATIVE"))
                links += [(ref("evidence", f), "ALTERNATIVE_BASIS") for f in judgment.evidence_refs]
            for anchor in proposal.anchors:
                downstream = node_id("hypothesis", anchor.hypothesis_ref)
                for kind, refs in (
                    ("evidence", (anchor.evidence_ref,)),
                ):
                    adjacent[downstream].extend(
                        (node_id(kind, identity), ("FAULT_ANCHOR", ref(kind, identity)))
                        for identity in refs
                    )
        for identity in [*accepted, *candidates]:
            downstream = node_id("hypothesis", identity)
            row = hypotheses.get(identity, {})
            existing = {upstream for upstream, _ in adjacent[downstream]}
            declarations = (
                ("evidence", "evidence_refs", "DECLARED_EVIDENCE"),
                ("evidence_span", "span_refs", "DECLARED_EVIDENCE"),
                ("critical_unknown", "necessary_unknown_refs", "REQUIRED_UNKNOWN"),
            )
            for kind, key, relation in declarations:
                for item in row.get(key, ()):
                    upstream = node_id(kind, item)
                    if upstream not in existing:
                        adjacent[downstream].append((upstream, (relation, ref(kind, item))))

        nodes = {result_node["id"]: result_node}
        edges = {}
        queue = deque()
        for kind, original_id, relation in sorted(
            {
                (original_ref["kind"], original_ref["id"], relation)
                for original_ref, relation in links
            }
        ):
            original_ref = ref(kind, original_id)
            identity = node_id(original_ref["kind"], original_ref["id"])
            if identity not in graph_nodes:
                limitations.append(missing(original_ref))
                continue
            link = edge(identity, result_node["id"], relation, refs=[original_ref, self.result_ref])
            edges[link["id"]] = link
            queue.append((identity, True))
        visited = set()
        root_refs = set(accepted) | set(candidates)
        unknowns = keyed(
            (self.terminal.get("epistemic_state") or {}).get("critical_unknowns", ()), "ref"
        )
        claims_by_finding = {
            node_id(raw.source_kind, raw.source): graph_nodes.get(
                node_id(raw.target_kind, raw.target)
            )
            for raw in self.graph.edges
            if raw.source_kind == "finding" and raw.target_kind == "atomic_claim"
        }
        while queue:
            identity, expand = queue.popleft()
            record = graph_nodes[identity]
            if identity not in nodes:
                nodes[identity] = self.reasoning_node(
                    record, hypotheses, unknowns, root_refs, claims_by_finding.get(identity)
                )
            if identity in visited or not expand:
                continue
            visited.add(identity)
            for upstream, source in adjacent[identity]:
                if isinstance(source, ExplanationEdge):
                    original = source
                    relation = source.kind.value
                    if upstream == node_id(source.source_kind, source.source):
                        upstream_ref = ref(source.source_kind, source.source)
                    else:
                        upstream_ref = ref(source.target_kind, source.target)
                else:
                    original = None
                    relation, upstream_ref = source
                if upstream not in graph_nodes:
                    limitations.append(missing(upstream_ref))
                    continue
                upstream_record = graph_nodes[upstream]
                inactive = any(
                    self.is_inactive(item) for item in (upstream_record, record)
                ) or bool(original and original.applicability == "HISTORICAL")
                # Historical grounding of an explicitly referenced finding remains traceable.
                # Historical indications and revisions do not become current support.
                if inactive and relation == "REVISED_FROM":
                    limitations.append(
                        {
                            "kind": "historical_relation",
                            "text": f"Historical {relation} omitted.",
                            "refs": [
                                ref(upstream_record.kind, upstream_record.id),
                                ref(record.kind, record.id),
                            ],
                            "original_edge": original.model_dump(mode="json") if original else None,
                        }
                    )
                    continue
                if upstream_record.kind == "observation":
                    # Observation metadata and refs are attached to the evidence card.
                    nodes[identity]["details"]["observation_lineage"] = (
                        original.model_dump(mode="json") if original else upstream_ref
                    )
                    continue
                link = edge(
                    upstream,
                    identity,
                    relation,
                    original=original.model_dump(mode="json") if original else None,
                    refs=[
                        ref(upstream_record.kind, upstream_record.id),
                        ref(record.kind, record.id),
                    ],
                    status="HISTORICAL"
                    if inactive
                    else original.applicability
                    if original
                    else None,
                )
                edges[link["id"]] = link
                queue.append((upstream, not inactive))
        for value in nodes.values():
            assessment = value["details"].get("assessment")
            for condition in (
                assessment.get("limitations", ()) if isinstance(assessment, dict) else ()
            ):
                limitations.append(
                    {"kind": "verification_limitation", "text": condition, "refs": value["refs"]}
                )
            finding = value["details"].get("finding") or {}
            for key in ("missing_requirements", "missing_facts"):
                for item in finding.get(key, ()):
                    limitations.append({"kind": key, "text": item, "refs": value["refs"]})
            for invalidation in value["details"].get("invalidations", ()):
                limitations.append(
                    {
                        "kind": "evidence_invalidation",
                        "text": invalidation["reason"],
                        "refs": value["refs"],
                    }
                )
        for value in edges.values():
            original = value["original_edge"] or {}
            for condition in original.get("unresolved_conditions", ()):
                limitations.append(
                    {
                        "kind": "unresolved_condition",
                        "text": condition,
                        "refs": value["refs"],
                        "edge_id": value["id"],
                    }
                )
        return sorted(nodes.values(), key=lambda item: item["id"]), sorted(
            edges.values(), key=lambda item: item["id"]
        )

    def reasoning_node(self, record, hypotheses, unknowns, roots, claim):
        kind = record.kind
        details = dict(record.payload)
        label = record.label
        status = record.status
        role = "CLAIM"
        refs = []
        if kind == "hypothesis":
            role = "RCA" if record.id in roots else "HYPOTHESIS"
            row = hypotheses.get(record.id, {})
            details.update(row)
            localization = row.get("most_specific_localization")
            partial = self.terminal.get("partial_diagnosis") or {}
            if self.result:
                localization = self.result.localization.get(record.id, localization)
            localization = partial.get("candidate_localizations", {}).get(record.id, localization)
            label = localization or row.get("mechanism") or label
            if role == "RCA":
                label = f"{record.id} · {label}"
                details["result_role"] = (
                    "ACCEPTED_RCA"
                    if self.result and record.id in self.result.proposal.selected_hypotheses
                    else "CANDIDATE"
                )
        elif kind == "finding":
            finding = self.findings.get(record.id, {})
            details["finding"] = finding
            if claim:
                label = claim_label(claim)
            if checker := finding.get("checker_id"):
                details["source_label"] = f"{checker} · v{finding['checker_version']}"
        elif kind == "atomic_claim":
            label = claim_label(record)
        elif kind == "candidate_interpretation":
            interpretation = self.interpretations.get(record.id, {})
            label = interpretation.get("claim_text") or label
            details.update(interpretation)
        elif kind == "critical_unknown":
            role = "CONDITION"
            row = unknowns.get(record.id, {})
            details.update(row)
            label = row.get("question") or label
        elif kind == "knowledge_slice":
            role = "CONTEXT"
        elif kind in {"evidence", "evidence_span", "observation"}:
            role = "EVIDENCE"
            evidence = self.evidence.get(record.id, {})
            observation_id = evidence.get("observation_id") or details.get("observation_id")
            observation = self.observations.get(observation_id, {}) if observation_id else {}
            if observation_id:
                refs.append(ref("observation", observation_id))
            if evidence:
                details["evidence"] = evidence
            if kind == "evidence" and record.id in self.invalidations:
                details["invalidations"] = self.invalidations[record.id]
                details["applicability"] = "INVALIDATED"
            if observation:
                details["observation"] = {
                    k: observation[k]
                    for k in (
                        "device",
                        "operation",
                        "request",
                        "collected_at",
                        "status",
                        "raw_archive_status",
                        "raw_output_refs",
                    )
                    if k in observation
                }
            if (
                raw := self.preview(kind, evidence or details, observation)
                if self.preview
                else None
            ):
                details["raw_excerpt"] = raw
            fact = evidence.get("fact", {})
            if isinstance(fact, dict) and fact:
                label = evidence_label(fact, observation) or label
            source = " · ".join(
                str(item)
                for item in (
                    observation.get("device"),
                    observation.get("operation"),
                    (observation.get("request") or {}).get("args", {}).get("command"),
                )
                if item
            )
            if source:
                details["source_label"] = source
        return node(kind, record.id, role, label, status, details=details, refs=refs)

    def is_inactive(self, record):
        return (
            record.status in INACTIVE
            or record.payload.get("applicability") in INACTIVE
            or record.payload.get("epoch_match") == "MISMATCH"
            or (record.kind == "evidence" and record.id in self.invalidations)
        )

    def causal(self, graph_nodes, hypotheses, accepted, candidates, limitations):
        nodes = []
        roots = set(accepted) | set(candidates)
        partial = self.terminal.get("partial_diagnosis") or {}
        for identity in [*accepted, *candidates]:
            record = graph_nodes.get(node_id("hypothesis", identity))
            if record is None:
                continue
            row = hypotheses.get(identity, {})
            is_accepted = identity in accepted
            localization = record.payload.get("most_specific_localization")
            localization = partial.get("candidate_localizations", {}).get(identity, localization)
            mechanism = row.get("mechanism")
            if is_accepted and self.result:
                localization = self.result.localization.get(identity, localization)
                mechanism = self.result.mechanisms.get(identity, mechanism)
            label = localization or mechanism or record.label
            nodes.append(
                node(
                    "hypothesis",
                    identity,
                    "ROOT_CAUSE",
                    f"{identity} · {label}",
                    record.status,
                    details={
                        "result_role": "ACCEPTED_RCA" if is_accepted else "CANDIDATE",
                        "explanation_status": row.get("explanation_status"),
                        "mechanism": mechanism,
                        "localization": localization,
                        "unresolved_preconditions": row.get("unresolved_preconditions", ()),
                        "anchors": [
                            anchor.model_dump(mode="json")
                            for anchor in (self.result.proposal.anchors if self.result else ())
                            if anchor.hypothesis_ref == identity
                        ],
                    },
                    refs=[self.result_ref],
                )
            )
            if mechanism and mechanism != label:
                nodes.append(
                    node(
                        "display",
                        f"mechanism:{identity}",
                        "MECHANISM",
                        mechanism,
                        row.get("explanation_status"),
                        display_only=True,
                        refs=[ref("hypothesis", identity), self.result_ref],
                        details={"source": "compound hypothesis mechanism", "scope": localization},
                    )
                )

        for record in sorted(graph_nodes.values(), key=lambda item: item.id):
            if record.kind != "goal_assessment":
                continue
            assessment = record.payload.get("assessment") or {}
            if (
                not assessment.get("causal_scope")
                or record.status == "REFUTED"
                or record.payload.get("binding_current") is False
                or not roots.intersection(record.payload.get("hypothesis_refs", ()))
            ):
                continue
            nodes.append(
                node(
                    "goal_assessment",
                    record.id,
                    "MECHANISM",
                    record.label,
                    record.status,
                    details=dict(record.payload),
                    refs=[
                        ref("assessment_record", identity)
                        for identity in assessment.get("basis_assessment_refs", ())
                    ],
                )
            )
            for value in assessment.get("limitations", ()):
                limitations.append(
                    {
                        "kind": "verification_limitation",
                        "text": value,
                        "refs": [ref("goal_assessment", record.id)],
                    }
                )

        edges = []
        symptom_ids = {
            symptom["symptom_id"]
            for symptom in (self.case.get("task", {}).get("goal") or {}).get("symptoms", ())
        }
        for record in graph_nodes.values():
            if record.kind != "assessment_record" or record.status != "SUPPORTED":
                continue
            if (record.payload.get("applicability") != "CURRENT"
                    or record.payload.get("binding_current") is not True):
                continue
            proposal = record.payload.get("proposal") or {}
            link = proposal.get("causal_link") or {}
            source, target = link.get("source_ref"), link.get("target_ref")
            relations = link.get("basis_relations") or []
            if source not in roots or target not in symptom_ids or not any(
                relation.get("relation") == "SUPPORTS" for relation in relations
            ):
                continue
            if node_id("hypothesis", source) not in graph_nodes:
                continue
            edges.append(edge(
                node_id("hypothesis", source), node_id("reported_symptom", target), "CAUSES",
                original={"assessment_ref": record.id, "mechanism": link.get("mechanism"),
                          "basis_relations": relations},
                refs=[ref("assessment_record", record.id)], status="SUPPORTED",
            ))

        gap = (
            "Causal path unestablished. The record lacks independently assessed links "
            "with explicit endpoints."
        )
        if not edges:
            limitations.insert(0, {"kind": "causal_gap", "text": gap, "refs": [self.result_ref]})
            nodes.append(
                node(
                    "display",
                    "causal-gap",
                    "GAP",
                    gap,
                    "UNESTABLISHED",
                    display_only=True,
                    refs=[self.result_ref],
                )
            )
        for symptom in (self.case.get("task", {}).get("goal") or {}).get("symptoms", ()):
            nodes.append(
                node(
                    "reported_symptom",
                    symptom["symptom_id"],
                    "SYMPTOM",
                    symptom["description"],
                    symptom["source"],
                    details=symptom,
                )
            )
        return nodes, edges


def claim_label(claim):
    subject = claim.payload.get("subject") or {}
    identity = subject.get("identity") or {}
    args = claim.payload.get("args") or {}
    terms = [claim.label]
    if claim.payload.get("polarity") == "NEGATIVE":
        terms[0] = "NOT " + terms[0]
    terms.extend(f"{key}={value}" for key, value in args.items() if isinstance(value, str))
    terms.extend(str(value) for value in identity.values())
    return " · ".join(terms)


def evidence_label(fact, observation):
    request = observation.get("request") or {}
    scope = request.get("scope") or {}
    args = request.get("args") or {}
    terms = []
    if table := scope.get("table"):
        terms.append(f"{table} · {args.get('peer', scope.get('vrf') or '')}".rstrip(" ·"))
    metadata_keys = {"kind", "device", "normalization_complete", "platform_version"}
    terms.extend(
        f"{key}={value}"
        for key, value in fact.items()
        if key not in metadata_keys and isinstance(value, (str, bool, int))
    )
    if semantics := args.get("semantics"):
        terms.append(semantics)
    return " · ".join(terms)


def missing(original_ref):
    return {
        "kind": "missing_reference",
        "text": f"Unresolved reference: {original_ref['id']}",
        "refs": [original_ref],
    }


def explanation_direction(raw):
    source = node_id(raw.source_kind, raw.source)
    target = node_id(raw.target_kind, raw.target)
    if raw.kind in BACKWARD or (
        raw.kind in {ExplanationEdgeKind.INDICATES, ExplanationEdgeKind.COUNTERINDICATES}
        and raw.source_kind == "hypothesis"
    ):
        return target, source
    if raw.kind in FORWARD:
        return source, target
    return None
