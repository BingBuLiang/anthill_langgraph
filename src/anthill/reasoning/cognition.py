"""Bind an untrusted edit to authoritative identities, versions and material."""

from hashlib import sha256
from json import dumps
from re import fullmatch
from uuid import NAMESPACE_URL, uuid5

from anthill.contracts.errors import ContractViolation
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.records import (
    BoundRef,
    Claim,
    CognitionCommit,
    Hypothesis,
    Producer,
    Relation,
    RelationKind,
)
from anthill.topology.versions import topology_ref


def stage_cognition(
    state: EpistemicState,
    data: dict,
    *,
    producer: Producer,
    tool_call: tuple[str, str],
    allowed_targets,
    resolve_material,
    bind_version,
    assigned_hypotheses=None,
    citation_receipts=None,
    inline_claim_sources=None,
    validate_relations=None,
    strict_hypothesis_batch=False,
    strict_claim_batch=False,
) -> CognitionCommit:
    """Only the final record_cognition publishes the validated batch to this transaction."""
    inline_claim_sources = inline_claim_sources or {}
    payload = [data, inline_claim_sources] if inline_claim_sources else data
    digest = sha256(dumps(payload, sort_keys=True).encode()).hexdigest()
    if previous := state.committed(tool_call):
        if previous.producer != producer or previous.request_digest != digest:
            raise ContractViolation("COGNITION_CALL_CONFLICT")
        return previous
    if data.keys() - {"claims", "hypotheses", "relations"}:
        raise ContractViolation("UNKNOWN_COGNITION_FIELD")
    if not any(data.get(k) for k in ("claims", "hypotheses", "relations")):
        raise ContractViolation("EMPTY_COGNITION")
    aliases, edits, grounds, relations = {}, {}, [], {}
    new_aliases, explanations, proposed_claims = {}, {}, []
    hypothesis_paths = {}
    current_hypotheses = {ref: state.hypothesis(ref) for ref in state.hypothesis_refs} if data.get("hypotheses") else {}
    reusable_hypotheses = dict(current_hypotheses)
    for kind, group in (("claim", "claims"), ("hyp", "hypotheses")):
        for i, item in enumerate(data.get(group, ())):
            path = f"{group}[{i}]"
            fields = (
                {"statement"} if kind == "claim" else {"mechanism", "fault_targets", "rationale"}
            )
            if item.keys() - fields - {"ref", "basis_refs"}:
                raise ContractViolation("RESERVED_COGNITION_FIELD")
            raw = item.get("ref")
            old = None
            exact_reuse = False
            if raw is None or raw.startswith("local:"):
                if raw is not None and (raw in aliases or not fullmatch(r"local:[A-Za-z0-9_][A-Za-z0-9_.-]{0,57}", raw)):
                    raise ReferenceIssue(
                        "COGNITION_REF", "WRONG_TYPE", path + ".ref", raw,
                        guidance="Use a unique name for each Claim in the same batch." if raw in aliases else None,
                    )
                if kind == "hyp":
                    # Only current, same-producer hypotheses can match, using exact structured fields.
                    desired = item.get("mechanism"), tuple(sorted(set(item.get("fault_targets", ()))))
                    matches = [
                        row for row in (reusable_hypotheses if strict_hypothesis_batch else current_hypotheses).values()
                        if row.producer == producer and (row.mechanism, row.fault_targets) == desired
                    ]
                    if len(matches) > 1:
                        raise ReferenceIssue(
                            "HYPOTHESIS", "AMBIGUOUS", path + ".ref", raw,
                            guidance="More than one existing hypothesis has these exact fields. Choose an exact delivered version.",
                        )
                    if matches:
                        old = matches[0]
                        ref = old.ref
                        exact_reuse = True
                if not exact_reuse:
                    uid = uuid5(NAMESPACE_URL, repr((state.case_id, *tool_call, kind, raw or i)))
                    ref = f"{kind}:{uid.hex}"
                    if raw is not None:
                        new_aliases[raw] = ref
                if raw is not None:
                    aliases[raw] = ref
            else:
                ref = canonical_ref(raw)
                old = state.claims.get(ref) if kind == "claim" else state.hypothesis(ref)
                if not old:
                    raise ReferenceIssue("COGNITION_REF", "NOT_FOUND", path + ".ref", raw)
                bind_version(
                    raw, path + ".ref", old.version, "CLAIM" if kind == "claim" else "HYPOTHESIS"
                )
                if old.producer != producer:
                    raise ReferenceIssue(
                        "COGNITION_EDIT", "FORBIDDEN", path + ".ref", raw,
                        guidance="Revise only a current claim or hypothesis that you produced.",
                    )
            if strict_hypothesis_batch and kind == "hyp" and exact_reuse:
                if ref in edits:
                    raise ReferenceIssue("DUPLICATE", "PROPOSITION", path + ".ref", raw,
                                         guidance="Conflicting hypotheses in the same batch.")
                edits[ref] = old
                continue
            if ref in edits and (strict_hypothesis_batch or not exact_reuse):
                raise ReferenceIssue(
                    "DUPLICATE", "PROPOSITION", path + ".ref", raw,
                    guidance="This reference was already edited in this batch. Combine its edits "
                             "into one entry and resubmit the batch.",
                )
            if kind == "claim":
                assert old is None or isinstance(old, Claim)
                statement = item.get("statement", old.statement if old else None)
                if not statement:
                    raise ContractViolation("CLAIM_STATEMENT_REQUIRED")
                if strict_claim_batch and (not old or old.statement != statement) and not item.get("basis_refs"):
                    raise ReferenceIssue("CLAIM", "NO_EVIDENCE_BASIS", path + ".sources", raw or "",
                                         guidance="A new or changed statement requires factual sources.")
                version = old.version + (old.statement != statement) if old else 1
                obj = Claim(ref=ref, statement=statement, version=version, producer=producer)
            else:
                assert old is None or isinstance(old, Hypothesis)
                targets = tuple(
                    sorted(set(item.get("fault_targets", old.fault_targets if old else ())))
                )
                for j, target in enumerate(targets):
                    if target not in allowed_targets:
                        raise ReferenceIssue(
                            "UNKNOWN_FAULT",
                            "TARGET",
                            f"{path}.fault_targets[{j}]",
                            target,
                            guidance="Use a permitted device ID.",
                            details={"allowed_fault_targets": sorted(allowed_targets)},
                        )
                mechanism = item.get("mechanism", old.mechanism if old else None)
                changed = not old or (mechanism, targets) != (old.mechanism, old.fault_targets)
                version = old.version + int(changed) if old else 1
                obj = Hypothesis(
                    ref=ref,
                    mechanism=mechanism,
                    fault_targets=targets,
                    version=version,
                    producer=producer,
                )
                current_hypotheses[ref] = obj
                hypothesis_paths[ref] = (path, raw)
                if item.get("rationale"):
                    explanations[ref] = item["rationale"]
            edits[ref] = obj
            if kind == "claim":
                proposed_claims.append(BoundRef(ref=ref, version=obj.version))
            for j, source in enumerate(item.get("basis_refs", ())):
                grounds.append(
                    (source, BoundRef(ref=ref, version=obj.version), f"{path}.basis_refs[{j}]")
                )

    if strict_hypothesis_batch:
        for ref, (path, raw) in hypothesis_paths.items():
            row = current_hypotheses[ref]
            if any(other_ref != ref and (other.mechanism, other.fault_targets) ==
                   (row.mechanism, row.fault_targets)
                   for other_ref, other in current_hypotheses.items()):
                raise ReferenceIssue("DUPLICATE", "PROPOSITION", path, raw,
                                     guidance="Conflicting hypotheses in the same batch or existing state.")

    def pin(raw, field, *, source=False):
        ref = aliases.get(raw, canonical_ref(raw))
        obj = edits.get(ref) or state.claims.get(ref) or state.hypothesis(ref)
        if obj is None:
            if not source or ref.startswith(("local:", "claim:", "hyp:")):
                raise ReferenceIssue("COGNITION_REF", "NOT_FOUND", field, raw)
            return resolve_material(raw, field)
        if isinstance(obj, Hypothesis):
            if source:
                raise ReferenceIssue("COGNITION_SOURCE", "WRONG_TYPE", field, raw)
            if producer.role == "diagnosis.verifier":
                target = raw if "@" in raw else f"{ref}@{obj.version}"
                obj = state.pinned_hypothesis(target)
                if not obj or target not in (assigned_hypotheses or ()):
                    raise ReferenceIssue("HYPOTHESIS", "OUTSIDE_SCOPE", field, raw)
        if raw not in aliases:
            bind_version(
                raw, field, obj.version, "CLAIM" if isinstance(obj, Claim) else "HYPOTHESIS"
            )
        return BoundRef(ref=ref, version=obj.version)

    def link(raw, target, field, kind: RelationKind = "GROUNDS", reason=None, *, inline=None):
        src = inline if inline is not None else pin(raw, field, source=True)
        if kind != "GROUNDS":
            if not reason or not reason.strip():
                raise ContractViolation("RELATION_REASON_REQUIRED")
            if topology_ref(src.ref):
                raise ReferenceIssue("STRUCTURE", "NO_DIRECTIONAL_BASIS", field, raw)
        receipts = (
            citation_receipts(src.ref, field) if citation_receipts and src.ref not in edits else ()
        )
        row = Relation(
            source=src,
            target=target,
            relation=kind,
            reason=reason,
            producer=producer,
            citation_receipt_ids=receipts,
        )
        relations.setdefault(row, field)

    for args in grounds:
        link(*args)
    for i, item in enumerate(data.get("relations", ())):
        if item.keys() - {"source_ref", "target_ref", "relation", "reason"}:
            raise ContractViolation("RESERVED_RELATION_FIELD")
        path = f"relations[{i}]"
        inline = None
        if i in inline_claim_sources:
            index = inline_claim_sources[i]
            if (type(index) is not int or not 0 <= index < len(proposed_claims)
                    or data["claims"][index].get("ref") != item["source_ref"]
                    or item["relation"] not in {"SUPPORTS", "REFUTES"}):
                raise ContractViolation("INVALID_INLINE_COGNITION_SOURCE")
            inline = proposed_claims[index]  # Its original edit already passed ownership and version checks.
        link(
            item["source_ref"],
            pin(item["target_ref"], path + ".target_ref"),
            path + ".source_ref",
            item["relation"],
            item.get("reason"),
            inline=inline,
        )
    commit = CognitionCommit(
        case_id=state.case_id,
        producer=producer,
        invocation=tool_call[0],
        tool_call_id=tool_call[1],
        request_digest=digest,
        local_refs=new_aliases,
        explanations=explanations,
        hypotheses=tuple(r for r in edits.values() if isinstance(r, Hypothesis)),
        claims=tuple(r for r in edits.values() if isinstance(r, Claim)),
        relations=tuple(relations),
    )
    if validate_relations:
        validate_relations(commit, relations)
    state.record_cognition(commit)
    return commit
