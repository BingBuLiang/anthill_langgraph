"""Recheck the current receiver and the original action for on-demand recall."""

from collections.abc import Callable

from anthill.communication.delivery import delivered_report_refs, report_wire
from anthill.contracts.errors import DomainError
from anthill.contracts.evidence_access import RecallTarget
from anthill.host.diagnosis_session import DiagnosisSession
from anthill.host.report_authority import pending_report_disclosable, report_disclosable
from anthill.reasoning.reports import report_is_current
from anthill.reasoning.versions import canonical_ref
from anthill.topology.query import TopologySelection
from anthill.workbench.cognition import cognition_view
from anthill.workbench.recall import observation_card, put_relations, recall_rows


def recall_general(
    target: RecallTarget, *, session: DiagnosisSession, material: Callable,
    hypothesis_report: Callable, relations: Callable[[], TopologySelection],
) -> tuple[object, list[dict]]:
    state = session.epistemic
    access = session.access
    role = session.roles["diagnosis.general"]
    observations = {}
    if target.kind in {"observation", "symptom"}:
        for row in session.committed_observations:
            if target.kind == "observation" and row.observation_id != target.ref:
                continue
            if session.permits_relation_source(row):
                observations[row.observation_id] = row

    def observation(ref: str) -> dict | None:
        row = observations.get(ref)
        if row is None:
            return None
        return observation_card(
            row, session.epochs, has_capture=bool(
                access and access.archived_stdout_hint(ref, include_incomplete=True)
            ),
        )

    def interactions(invocation: str | None):
        if access:
            for batch in role.authorized_history(access.actor, invocation=invocation):
                yield batch.invocation, batch.project()

    def hypothesis(ref: str, version: int | None = None):
        row = state.hypothesis(ref) if version is None else state.hypothesis_at(ref, version)
        if row and all(session.case.task.allows_fault_target(device) for device in row.fault_targets):
            return row
        return None

    def produced_here(commit: dict) -> bool:
        if access is None:
            return False
        return role.permits_history_source(access.actor, commit)

    def permitted_claim(claim: str, version: int, *, historical: bool = False) -> dict | None:
        """Do not reveal a saved Claim body whose original explicit basis cannot be checked."""
        for event in reversed(session.trace.events):
            if event["kind"] != "cognition_committed":
                continue
            payload = event["payload"]
            found = next((row for row in payload["claims"]
                          if row["ref"] == claim and row["version"] == version), None)
            if found is None:
                continue
            pins = [
                pin for row in payload["evaluations"]
                if row["subject"] == {"ref": claim, "version": version}
                for pin in row["basis"]
            ]
            pins += [
                row["source"] for row in payload["relations"]
                if row["target"] == {"ref": claim, "version": version}
            ]
            if historical and not pins:
                return found if produced_here(payload) else None
            for pin in pins:
                # A nested source requires independently current material; do
                # not use a Claim ID alone to authorize its producer's prose.
                try:
                    if material(pin["ref"], "recall") != pin["version"]:
                        return None
                except DomainError:
                    return None
            return found
        return None

    def cognition(ref: str, put: Callable[[str, dict], None]) -> None:
        canonical = canonical_ref(ref)
        if ref.startswith("REPORT:"):
            delivered = delivered_report_refs(session.trace.events)
            for report in session.completed_reports.values():
                if report.report_ref == ref and (
                    report_disclosable(session, report, material) if ref in delivered
                    else pending_report_disclosable(session, report, material)
                ):
                    put("verification_reports", {**report_wire(report), "applicable": report_is_current(
                        report, state, session.scope.revision, session.case.task.revision,
                        material,
                    )})
            return
        version = None
        if canonical != ref:
            suffix = ref.rsplit("@", 1)[1]
            if not suffix.isdecimal() or len(suffix) > 9:
                return
            version = int(suffix)
        if canonical.startswith("hyp:"):
            row = hypothesis(canonical, version)
            if row is None:
                return
            if row != state.hypothesis(canonical):
                if version not in session.delivered_cognition_versions.get(canonical, ()):
                    return
                producing_commit = next((
                    event["payload"] for event in reversed(session.trace.events)
                    if event["kind"] == "cognition_committed"
                    and event["payload"]["revision"] == row.revision
                    and row.hypothesis.model_dump(mode="json") in event["payload"]["hypotheses"]
                ), None)
                if producing_commit is None or not produced_here(producing_commit):
                    return
                put("nodes", {
                    "kind": "hypothesis", "ref": canonical, "version_ref": ref,
                    "snapshot_version": row.snapshot_version, "version": row.mechanism_version,
                    "mechanism": row.mechanism, "rationale": row.rationale,
                    "fault_targets": list(row.fault_targets), "historical": True,
                })
                return
        elif claim := state.claims.get(canonical):
            if version is not None and version != claim.version:
                if version not in session.delivered_cognition_versions.get(canonical, ()):
                    return
                if (row := permitted_claim(canonical, version, historical=True)) is not None:
                    put("nodes", {"kind": "claim", **row, "version_ref": ref, "historical": True})
                return
        else:
            return
        graph = cognition_view(
            state, material, bounded=False, focus_refs=(canonical,),
            resolve_report=hypothesis_report, page_focus=True,
        )
        permitted = {}
        for node in graph["nodes"]:
            identity = node["ref"]
            if node["kind"] == "hypothesis" and not hypothesis(identity):
                continue
            if node["kind"] == "claim" and not permitted_claim(identity, node["version"]):
                continue
            permitted[identity] = node
        if canonical not in permitted:
            return
        put_relations(canonical, graph, permitted, put)
        # Old reports remain indexed separately and never acquire new receipt authority.
        for report in session.completed_reports.values():
            if report.target_ref == canonical and report.report_ref:
                cognition(report.report_ref, put)

    return session.scope.revision, recall_rows(
        target, goal=session.case.task.goal, observations=observations, observation=observation,
        relations=relations, cognition=cognition, interactions=interactions,
        history_arguments=session.trace.material_refs.history_arguments,
    )
