"""Project the case and model-visible diagnosis context."""

from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from json import JSONDecodeError, loads
from time import monotonic

from pydantic import JsonValue

from anthill.case.budget import protected_resources
from anthill.case.context_pack import build_context_pack
from anthill.case.evidence_access import EvidenceAccess, topology_source_lookup
from anthill.case.interpretation import scoping_task_limits
from anthill.case.orchestration.decision_admission import (
    evidence_version,
)
from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.orchestration.report_fact_handoff import project_report_facts
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.orchestration.report_admission import (
    applicable_reports,
    delivered_report_refs,
    hypothesis_report_pin,
    independent_report_gate,
    pending_report_disclosable,
    report_disclosable,
    report_is_current,
    report_wire,
)
from anthill.case.references import ReferenceIssue, canonical_ref, present_topology_versions, topology_version
from anthill.case.orchestration.cognition import (
    cognition_view, evidence_pin, topology_ref,
)
from anthill.contracts.context_pack import (
    CapabilitySummary,
    ContextPack,
    ContextPackFocus,
    EpistemicStateSummary,
    EpochMatch,
)
from anthill.contracts.enums import (
    BudgetResource,
    ObservationStatus,
)
from anthill.contracts.errors import (
    ContractViolation,
    DomainError,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import RecallTarget
from anthill.contracts.explanation import DiagnosisDecisionInput
from anthill.contracts.goals import VerificationReport
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.paths import PathQuery, PathResult
from anthill.network.raw_outputs import MAX_CAPTURE_BYTES
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT
from anthill.diagnosis.agents.native_tools import compact_schema, project_topology_material, project_workbench
from anthill.diagnosis.agents.structured import NativeHistoryBatch
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.scoping import (
    ScopingGoal,
    ScopingResult,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger, source_observation_ids
from anthill.knowledge.skills import SkillSessionState
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.path_reconstruction import reconstruct_path
from anthill.network.topology_query import TopologySelection, select_topology
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS


def require_shareable_report_wire(
    session: DiagnosisSession, material: Callable, payload: dict, results: tuple[dict, ...],
) -> None:
    """Recheck only Host-authored REPORT deliveries/indices in the selected payload."""
    refs: set[str] = set()
    pending: set[str] = set()
    delivered = delivered_report_refs(session.trace.events)

    def include(row: object, *, recall: bool = False) -> None:
        if isinstance(row, dict) and isinstance(ref := row.get("report_ref"), str):
            refs.add(ref)
            if ref not in delivered and (recall or row.get("delivery_status") == "UNCONFIRMED"):
                pending.add(ref)

    def include_feedback(item: object) -> None:
        include(item)
        if isinstance(item, dict) and isinstance(lookup := item.get("evidence_access_feedback"), dict):
            for graph in (lookup, lookup.get("cognition_graph") or {}):
                for row in graph.get("verification_reports", ()):
                    include(row, recall=lookup.get("operation") == "recall")

    view = payload.get("context_pack", payload.get("context", {}))
    include(payload.get("feedback"))
    if isinstance(view, dict):
        for key in ("verification_reports", "prior_verification_reports"):
            for row in view.get(key, ()):
                include(row)
        for readiness in view.get("conclusion_readiness", {}).values():
            for key in ("eligible_hva_report_refs", "full_mechanism_refutation_refs"):
                refs.update(readiness.get(key, ()))
    for item in (payload, view, *results):
        include_feedback(item)
    if refs:
        known = {report.report_ref: report for report in session.completed_reports.values()}
        if any(
            ref not in known or not (
                pending_report_disclosable(session, known[ref], material) if ref in pending
                else report_disclosable(session, known[ref], material)
            ) for ref in refs
        ):
            raise PermissionDenied("MODEL_WIRE_REPORT_UNAUTHORIZED")


@dataclass
class ScopingContext:
    result: ScopingResult | None = None


@dataclass
class DiagnosisContextProjector:
    session: DiagnosisSession
    scoping: ScopingContext
    progress: ProgressAndStallTracker
    probe_gw: GatekeepingReadGateway
    general_scoping: ScopingResult | None = None
    model_snapshot: tuple[int, int, str] | None = None
    model_context: ContextPack | None = None
    history_for_recall: Callable[[], tuple[NativeHistoryBatch, ...]] = tuple

    def topology_sources(
        self, permitted: Callable[[ObservationRecord], bool] | None, role_access: EvidenceAccess | None,
    ) -> Callable[[str], str | None] | None:
        session = self.session
        access = session.access if permitted is None else role_access
        if access is not None:
            return access.topology_sources()
        if session.store is None:
            return None
        return topology_source_lookup(
            session.store, session.case, session.trace, session.epochs,
            allow_text=session.allow_model_raw_output and permitted is None,
            scan_limit=session.budget.limits.get(BudgetResource.ARCHIVE_SCAN_BYTES, MAX_CAPTURE_BYTES),
            permits_observation=permitted or session.permits_relation_source,
        )

    def structural_projection(
        self,
        *,
        permitted: Callable[[ObservationRecord], bool] | None = None,
        role_access: EvidenceAccess | None = None,
        devices: frozenset[str] | None = None,
        raw_material: Callable[[str], str | None] | None = None,
    ) -> TopologySelection:
        session = self.session
        inventories = ()
        if session.store is not None:
            with session.store.transaction(write=False) as tx:
                inventories = tx.inventories(session.case.case_id)
        return select_topology(
            topology=session.network_context,
            observations=session.committed_observations,
            ledger=session.ledger,
            epochs=session.epochs,
            capabilities=session.capabilities,
            inventories=inventories,
            permits=permitted or session.permits_relation_source,
            devices=session.readable_devices() if devices is None else devices & session.readable_devices(),
            known_devices=session.inventory.devices | session.case.task.denied_read_devices,
            invalidations=session.ledger.invalidations,
            raw_material=raw_material or self.topology_sources(permitted, role_access),
        )

    def read_relation_projection(self) -> TopologySelection:
        return self.structural_projection()

    def topology_query_stamp(
        self, access: EvidenceAccess, permits: Callable[[ObservationRecord], bool],
    ) -> tuple | None:
        """Take a conservative Case-wide stamp without rebuilding the topology projection."""
        session = self.session
        case_id = session.case.case_id
        if session.store is None:
            return None
        with session.store.transaction(write=False) as tx:
            session.require_current_read_context(tx, ())
            material = tx.material_watermarks(case_id)
            inventories = tx.inventories(case_id)
        now = datetime.now(UTC)
        active_aliases = tuple(
            (inventory.source_ref, index)
            for inventory in inventories for index, alias in enumerate(inventory.endpoint_aliases)
            if (alias.valid_from is None or alias.valid_from <= now)
            and (alias.valid_until is None or now < alias.valid_until)
        )
        archive = session.store.raw_outputs(case_id)
        sources = []
        for row in session.committed_observations:
            if not permits(row):
                continue
            stdout = next((ref for ref in row.raw_output_refs if ref.stream == "stdout"), None)
            raw_allowed = access.permits_raw is None or access.permits_raw(row, "stdout")
            sources.append((row.observation_id, raw_allowed, archive.archive_stamp(
                stdout.digest, stdout.captured_bytes,
            ) if stdout is not None else None))
        return (session.scope, session.network_context.fingerprints(), material, inventories, active_aliases,
                tuple(sources), tuple(event["payload"]["receipt_id"] for event in session.trace.events
                                      if event["kind"] == "evidence_window_delivered"))

    def query_path(
        self,
        requested: PathQuery,
        *,
        seconds: float,
    ) -> PathResult:
        session = self.session
        deadline = monotonic() + max(0, seconds)
        projection = self.read_relation_projection()
        return reconstruct_path(
            requested,
            projection,
            self.current_path_evidence,
            deadline=deadline,
        ).model_copy(update={"case_revision": session.case.revision})

    def current_path_evidence(self, ref: str) -> EvidenceRecord | None:
        session = self.session
        record = session.ledger.get(ref)
        return record if record is not None and not session.ledger.invalidations(ref) else None

    def current_epistemic(self) -> EpistemicStateSummary:
        summary = self.session.epistemic.summary()
        statuses = {
            node["ref"]: node["status"]
            for node in (self.cognition_graph(bounded=False) or {}).get("nodes", ())
            if node["kind"] == "hypothesis"
        }
        return EpistemicStateSummary(hypotheses=tuple(
            row.model_copy(update={
                "evidence_assessment": None if statuses.get(row.ref) == "UNASSESSED"
                else row.evidence_assessment,
            })
            for row in summary.hypotheses
        ))

    def supervisor_pack(self) -> ContextPack:
        return self.pack().model_copy(update={"cognition_graph": self.cognition_graph(recall_index=True)})

    def cognition_material(self, ref: str, field: str, *, delivered: bool = False) -> str:
        session = self.session
        if topology_ref(ref):
            basis = self.structural_projection().citation_basis().get(canonical_ref(ref))
            if basis is None:
                raise ReferenceIssue("STRUCTURE", "NOT_CURRENT_OR_DELIVERED", field, ref)
            stamp = topology_version(basis)
            if delivered:
                session.bind_cognition_version(ref, field, stamp, "STRUCTURE")
            return stamp
        if ref.startswith("receipt:"):
            if session.access is None:
                raise ReferenceIssue("EVIDENCE_RECEIPT", "OUTSIDE_SCOPE", field, ref)
            if delivered and not session.access.confirmed_stdout_receipt(ref):
                raise ReferenceIssue("EVIDENCE_RECEIPT", "NOT_DELIVERED", field, ref)
            observation = session.access.topology_raw_observation(ref)
            if observation is None or not any(
                row.observation_id == observation and session.permits_relation_source(row)
                for row in session.committed_observations
            ):
                raise ReferenceIssue("EVIDENCE_RECEIPT", "STALE", field, ref)
            return ref
        if ref.startswith("span:"):
            if session.access is None:
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            _, source = session.access.resolve_span(ref, field, delivered=delivered)
            if not session.permits_relation_source(source):
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            return ref
        # Resolve authority first. A raw-cli record locates a capture, and can never
        # itself pin an excerpt in the cognition graph.
        candidate = session.ledger.get(ref)
        raw = candidate is not None and candidate.fact.get("kind") == "raw_cli"
        row = session.resolve_general_evidence(ref, field, require_delivery=delivered and not raw)
        if raw:
            if session.access is not None:
                raise session.access.raw_cognition_issue(row.observation_id, field, ref, delivered=delivered)
            raise ReferenceIssue("EVIDENCE", "QUOTE_REQUIRED", field, ref)
        return evidence_pin(row)

    def hypothesis_report(self, ref, subject, directional):
        session = self.session
        report = next((row for row in session.completed_reports.values() if row.report_ref == ref), None)
        if report is not None and not self.can_disclose_report(report):
            report = None
        return hypothesis_report_pin(
            report, ref, subject, case_id=session.case.case_id, state=session.epistemic,
            scope_revision=session.scope.revision, task_revision=session.case.task.revision,
            material=self.cognition_material,
            delivered=ref in delivered_report_refs(session.trace.events), directional=directional,
        )

    def can_disclose_report(self, report: VerificationReport) -> bool:
        return report_disclosable(self.session, report, self.cognition_material)

    def authorize_report_wire(self, payload: dict, results: tuple[dict, ...]) -> None:
        require_shareable_report_wire(self.session, self.cognition_material, payload, results)

    def cognition_graph(
        self, *, bounded: bool = True, recall_index: bool = False,
    ) -> dict | None:
        if not self.session.epistemic.has_cognition:
            return None
        return cognition_view(
            self.session.epistemic, self.cognition_material, bounded=bounded,
            resolve_report=self.hypothesis_report, recall_index=recall_index,
        )

    def _recall_hypothesis(self, ref: str, version: int | None = None):
        state = self.session.epistemic
        row = state.hypothesis(ref) if version is None else state.hypothesis_at(ref, version)
        if row and all(self.session.case.task.allows_fault_target(device) for device in row.fault_targets):
            return row
        return None

    def _recall_producing_batch(self, commit: dict) -> bool:
        access = self.session.access
        if access is None:
            return False
        for batch in self.history_for_recall():
            if (batch.actor != access.actor or batch.invocation != commit.get("invocation")
                    or batch.authorize is None):
                continue
            if not any(call["id"] == commit.get("tool_call_id")
                       for call in batch.messages[0].get("tool_calls", ())):
                return False
            try:
                batch.authorize()
            except DomainError:
                return False
            return True
        return False

    def _recall_claim_permitted(
        self, claim: str, version: int, *, historical: bool = False,
    ) -> bool:
        """Do not reveal a saved Claim body whose original explicit basis cannot be checked."""
        session = self.session
        for event in reversed(session.trace.events):
            if event["kind"] != "cognition_committed":
                continue
            payload = event["payload"]
            if not any(row["ref"] == claim and row["version"] == version for row in payload["claims"]):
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
                return self._recall_producing_batch(payload)
            for pin in pins:
                # A nested source requires independently current material; do
                # not use a Claim ID alone to authorize its producer's prose.
                try:
                    if self.cognition_material(pin["ref"], "recall") != pin["version"]:
                        return False
                except DomainError:
                    return False
            return True
        return False

    def _recall_observation(self, ref: str) -> dict | None:
        session = self.session
        row = next(
            (item for item in session.committed_observations if item.observation_id == ref),
            None,
        )
        if row is None or not session.permits_relation_source(row):
            return None
        return {
            "observation_id": row.observation_id, "device": row.device,
            "operation": row.operation, "status": row.status.value,
            "collected_at": row.collected_at.isoformat() if row.collected_at else None,
            "epoch_match": "CURRENT" if all(
                row.payload.get(key) == value for key, value in session.epochs.model_dump().items()
            ) else "HISTORICAL",
            **({"capture_ref": ref, "restore_with": "look.restore"}
               if session.access and session.access.archived_stdout_hint(ref, include_incomplete=True)
               else {}),
        }

    @staticmethod
    def _interaction_selectors(value: object) -> set[str]:
        if isinstance(value, dict):
            found = set()
            comparable = {
                "ref", "device", "capture_ref", "observation_id", "observation_refs",
                "observation_ids", "relation_ref", "node_ref", "device_id", "version_ref",
                "evidence_ref", "target_hypotheses", "report_ref", "reviewed_report_refs",
            }
            for key, item in value.items():
                if key in comparable:
                    if isinstance(item, str):
                        found.update((item, canonical_ref(item)))
                    elif isinstance(item, list):
                        found.update(ref for ref in item if isinstance(ref, str))
                        found.update(canonical_ref(ref) for ref in item if isinstance(ref, str))
                if isinstance(item, (dict, list)):
                    found.update(DiagnosisContextProjector._interaction_selectors(item))
            return found
        if isinstance(value, list):
            return {ref for item in value for ref in DiagnosisContextProjector._interaction_selectors(item)}
        return set()

    def _recall_interactions(self, *, invocation: str | None = None, selectors: set[str] | None = None):
        session = self.session
        if session.access is None:
            return
        for batch in self.history_for_recall():
            if batch.actor != session.access.actor or batch.authorize is None:
                continue
            if invocation and batch.invocation != invocation:
                continue
            messages = list(batch.project())
            assistant, *tools = messages
            outcomes = []
            found = set()
            has_recall = False
            for call in assistant.get("tool_calls", ()):
                try:
                    args = loads(call["function"]["arguments"])
                    request = args.get("request", {}) if isinstance(args, dict) else {}
                    has_recall |= isinstance(request, dict) and request.get("operation") == "recall"
                    found.update(self._interaction_selectors(args))
                except JSONDecodeError:
                    pass
            if has_recall and invocation is None:
                continue
            for tool in tools:
                payload = loads(tool["content"])
                feedback = payload.get("evidence_access_feedback")
                if isinstance(feedback, dict) and feedback.get("operation") == "recall":
                    # Preserve the actual recall request/outcome, not a recursive replay of it.
                    payload = {**payload, "evidence_access_feedback": {
                        key: value for key, value in feedback.items()
                        if key in {"operation", "status", "code", "target"}
                    }, "nested_recall_omitted": True}
                outcomes.append({"tool_call_id": tool["tool_call_id"], "result": payload})
                found.update(self._interaction_selectors(payload))
            if selectors is not None and not selectors.intersection(found):
                continue
            try:
                batch.authorize()
            except DomainError:
                continue
            yield {
                "invocation": batch.invocation, "historical": True,
                "assistant": assistant, "outcomes": outcomes,
            }

    def recall_rows(self, target: RecallTarget) -> tuple[object, list[dict]]:
        """Page authorized existing rows; no acquisition, Case writes or delivery grants."""
        session = self.session
        ref = target.ref
        selectors = {ref, canonical_ref(ref)}
        rows = []

        def put(section: str, value: dict) -> None:
            rows.append({"section": section, "value": value})

        if target.kind == "observation":
            if observed := self._recall_observation(ref):
                put("observations", observed)
        elif target.kind == "symptom":
            symptom = next((row for row in session.case.task.goal.symptoms if row.symptom_id == ref), None)
            if symptom:
                put("symptoms", symptom.model_dump(mode="json"))
                hints = {item.casefold() for item in symptom.object_hints}
                for row in session.committed_observations:
                    if row.device.casefold() in hints and (observed := self._recall_observation(row.observation_id)):
                        put("observations", observed)
                        selectors.update((row.observation_id, row.device))
        elif target.kind == "structure":
            projection = self.structural_projection()
            canonical = canonical_ref(ref)
            versions = projection.citation_basis()
            basis = versions.get(canonical)
            if basis and (canonical == ref or ref == f"{canonical}@{topology_version(basis)}"):
                selected = [node for node in projection.nodes if node.id == canonical]
                edges = projection.select_edges(
                    mode="GET_RELATION_DETAIL", device=None, relation_type=None,
                    offset=0, edge_ref=canonical,
                ) if not selected else ()
                if edges:
                    endpoints = tuple(item for edge in edges for item in (edge.source_object, edge.target_object))
                    selected = [node for node in projection.nodes if node.object in endpoints]
                top = {
                    "nodes": [row.model_dump(mode="json") for row in selected],
                    "edges": [row.model_dump(mode="json") for row in edges],
                }
                present_topology_versions(top, versions)
                project_topology_material(top)
                if top["nodes"] or top["edges"]:
                    put("structure", top)
                    for item in (*top["nodes"], *top["edges"]):
                        selectors.update(item.get("source_captures", ()))
        elif target.kind == "cognition":
            self._recall_cognition(target.ref, put)
        if rows and target.kind != "interaction":
            for interaction in self._recall_interactions(selectors=selectors):
                put("interactions", interaction)
        if target.kind == "interaction":
            for interaction in self._recall_interactions(invocation=ref):
                put("interactions", interaction)
        return session.scope.revision, rows

    def _recall_cognition(self, ref: str, put: Callable[[str, dict], None]) -> None:
        session = self.session
        state = session.epistemic
        canonical = canonical_ref(ref)
        if ref.startswith("REPORT:"):
            delivered = delivered_report_refs(session.trace.events)
            for report in session.completed_reports.values():
                if report.report_ref == ref and (
                    self.can_disclose_report(report) if ref in delivered
                    else pending_report_disclosable(session, report, self.cognition_material)
                ):
                    put("verification_reports", {**report_wire(report), "applicable": report_is_current(
                        report, state, session.scope.revision, session.case.task.revision,
                        self.cognition_material,
                    )})
            return
        version = None
        if canonical != ref:
            suffix = ref.rsplit("@", 1)[1]
            if not suffix.isdecimal() or len(suffix) > 9:
                return
            version = int(suffix)
        if canonical.startswith("hyp:"):
            row = self._recall_hypothesis(canonical, version)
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
                if producing_commit is None or not self._recall_producing_batch(producing_commit):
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
                if not self._recall_claim_permitted(canonical, version, historical=True):
                    return
                for event in reversed(session.trace.events):
                    if event["kind"] != "cognition_committed":
                        continue
                    for row in event["payload"]["claims"]:
                        if (row["ref"], row["version"]) == (canonical, version):
                            put("nodes", {
                                "kind": "claim", **row, "version_ref": ref, "historical": True,
                            })
                            return
                return
        else:
            return
        graph = cognition_view(
            state, self.cognition_material, bounded=False, focus_refs=(canonical,),
            resolve_report=self.hypothesis_report, page_focus=True,
        )
        permitted = {}
        for node in graph["nodes"]:
            identity = node["ref"]
            if node["kind"] == "hypothesis" and not self._recall_hypothesis(identity):
                continue
            if node["kind"] == "claim" and not self._recall_claim_permitted(identity, node["version"]):
                continue
            permitted[identity] = node
        if canonical not in permitted:
            return
        put("nodes", permitted[canonical])
        # A graph page keeps each selected relationship's endpoints with that
        # relationship. The omitted tail must not sit behind all evidence stubs.
        for relation in graph["relations"]:
            source, target = relation["source"]["ref"], relation["target"]["ref"]
            if target in permitted and (source in permitted or topology_ref(source)):
                put("relation_group", {
                    "relation": relation,
                    "nodes": [permitted[key] for key in (source, target) if key in permitted],
                })
        # Old reports remain indexed separately and never acquire new receipt authority.
        for report in session.completed_reports.values():
            if report.target_ref == canonical and report.report_ref:
                self._recall_cognition(report.report_ref, put)

    def replay_commands(
        self,
        devices: Collection[str],
        *,
        cli_allowed: bool,
        recovery_observations: bool = False,
    ) -> dict[str, JsonValue] | None:
        adapter = getattr(self.probe_gw, "_adapter", None)
        catalog = getattr(adapter, "command_catalog", None)
        if catalog is None:
            return None
        eligible = sorted(
            device for device in devices
            if cli_allowed and self.session.case.task.can_read(device)
            and device in self.session.inventory.devices and device in catalog
        )
        selected = eligible[:12]
        commands = {device: list(catalog[device][:32]) for device in selected}
        preview = getattr(adapter, "replay_projection", None)
        projection = {}
        if callable(preview):
            for device, entries in commands.items():
                modes = {command: preview(device, command) for command in entries}
                default = "ARCHIVE_ONLY" if any(
                    mode != "UNATTESTED_PLATFORM" for mode in modes.values()
                ) else "UNATTESTED_PLATFORM"
                projection[device] = {
                    "default": default,
                    "exceptions": {
                        command: mode for command, mode in modes.items() if mode != default
                    },
                }
        observed_commands = {}
        if recovery_observations:
            session = self.session
            epochs = session.epochs.model_dump()
            observed = {
                (row.device, command)
                for row in session.committed_observations
                if row.device in commands
                and row.operation == READ_CLI
                and row.status is ObservationStatus.SUCCEEDED
                and row.request is not None
                and isinstance(command := row.request.args.get("command"), str)
                and all(epoch is not None and row.payload.get(name) == epoch
                        for name, epoch in epochs.items())
                and session.permits_relation_source(row)
            }
            # Keep exactly the existing visible catalog order and device boundary.
            observed_commands = {
                device: [command for command in entries if (device, command) in observed]
                for device, entries in commands.items()
            }
        return {
            "commands_by_device": commands,
            **({
                "observed_commands_by_device": observed_commands,
                "observation_legend": (
                    "These listed commands already have successful reads from the fixed snapshot. "
                    "Rerunning one is not an independent sample. A prior read may lack a citable fact."
                ),
            } if recovery_observations else {}),
            **({
                "projection_by_device": projection,
                "projection_legend": (
                    "For each listed command, use its exception or the device default. "
                    "Parser eligibility is not evidence or a guarantee. "
                    "NORMALIZED_FACTS_POSSIBLE: can return byte-verified fact rows. "
                    "STRUCTURE_ONLY_POSSIBLE: can return navigation context, not direct facts. "
                    "ARCHIVE_ONLY: no registered parser projection. "
                    "UNATTESTED_PLATFORM: no trusted preview."
                ),
            } if callable(preview) else {}),
            "omitted_devices": len(eligible) - len(selected),
            "omitted_commands_by_device": {
                device: len(catalog[device]) - len(commands[device]) for device in selected
                if len(catalog[device]) > len(commands[device])
            },
            "description": "Exact static replay commands; omission does not imply unavailable.",
        }

    def pack(
        self,
        goal: ScopingGoal | None = None,
        *,
        relation_refs: tuple[str, ...] = (),
        evidence_refs: tuple[str, ...] = (),
        skills: SkillSessionState | None = None,
        role_access: EvidenceAccess | None = None,
        take_skill_feedback: bool = False,
        scope: InvestigationScope | None = None,
        permitted: Callable[[ObservationRecord], bool] | None = None,
        scoped_read_operations: dict[str, list[str]] | None = None,
        scoped_devices: frozenset[str] | None = None,
    ) -> ContextPack:
        session = self.session
        state = self.current_epistemic() if goal is None else EpistemicStateSummary()
        scoping_evidence = (
            (*goal.evidence_refs, *evidence_refs)
            if goal
            else (self.scoping.result.evidence_refs if self.scoping.result else ())
        )
        if goal is None and self.scoping.result is not None:
            relation_refs = (*relation_refs, *self.scoping.result.topology_refs)
        if goal is not None:
            relation_refs = (*relation_refs, *goal.relation_refs)
        goal_hints = (
            tuple(
                dict.fromkeys(
                    (
                        *(value for obj in goal.known_objects for value in obj.identity.values()),
                        *goal.boundary_devices,
                    )
                )
            )
            if goal
            else tuple(sorted({
                *session.scope.observation_targets,
                *(hint for symptom in session.case.task.goal.symptoms for hint in symptom.object_hints),
                *(device for hypothesis in state.hypotheses
                  if hypothesis.evidence_assessment != "REFUTED" for device in hypothesis.fault_targets),
            }))
        )
        permits_source = permitted or session.permits_relation_source
        observations = tuple(row for row in session.committed_observations if permits_source(row))
        allowed_observations = {row.observation_id for row in observations}
        handoff = self.scoping.result if goal is None else None
        if handoff is not None and (
            any(not session.case.task.can_read(device) for device in handoff.goal.boundary_devices)
            or not set(handoff.observation_refs) <= allowed_observations
            or not session.allow_model_raw_output and bool(
                handoff.span_refs or handoff.scoping_raw_coverage
            )
        ):
            handoff = None
        access = role_access if goal else session.access
        active = session.ledger.active_for_case(session.case.case_id)
        active_ids = {row.evidence_id for row in active}
        ledger = session.ledger
        if (
            permitted is not None
            or len(observations) != len(session.committed_observations)
            or any(row.fact.get("kind") in ROUTE_PROJECTION_KINDS for row in active)
        ):
            ledger = InMemoryEvidenceLedger()
            for row in active:
                if (
                    source_observation_ids((row,)) <= allowed_observations
                    and (row.fact.get("kind") not in ROUTE_PROJECTION_KINDS
                         or access is not None and access.projection_is_current(row))
                ):
                    ledger.append_once(row)
        topology_sources = self.topology_sources(permitted, role_access)
        projection = self.structural_projection(
            permitted=permitted, role_access=role_access,
            devices=scoped_devices if scoped_devices is not None else (
                scope.observation_targets if scope is not None else None
            ),
            raw_material=topology_sources,
        )
        state_skills = skills or session.skill_state
        skill_catalog, omitted_skills = state_skills.catalog(
            protocol_domains=session.scope.protocol_domains,
        )
        knowledge_slices, omitted_knowledge_slices = state_skills.slices(
            active_hypotheses=() if goal else session.known_hypotheses,
            applicable_domains=session.scope.protocol_domains if goal else None,
            for_model=True,
        )
        projection_access = role_access if goal else session.access
        scoped_observations = {
            row.observation_id: row for row in observations
            if (permitted or session.permits_relation_source)(row)
        }

        def context_material_visible(ref: str) -> bool:
            if ref.startswith(("span:", "receipt:")):
                return topology_sources is not None and topology_sources(ref) in scoped_observations
            if ref.startswith(("obs:", "observation:")):
                row = scoped_observations.get(ref.removeprefix("observation:"))
                return (
                    row is not None and row.status is ObservationStatus.SUCCEEDED
                    and all(row.payload.get(key) == value for key, value in session.epochs.model_dump().items())
                )
            row = ledger.get(ref)
            return (
                row is not None and ref in active_ids
                and (row.fact.get("kind") != VRP_TOPOLOGY_FACT
                     or topology_sources is not None and topology_sources(ref) in scoped_observations)
                and source_observation_ids((row,)) <= scoped_observations.keys()
                and row.version.config_epoch == session.epochs.config_epoch
                and row.version.state_epoch == session.epochs.state_epoch
            )

        boundary = scoped_devices if scoped_devices is not None else (
            {name.upper() for name in goal.boundary_devices} if goal else set()
        )
        focus = ContextPackFocus(
            object_hints=goal_hints,
            evidence_max_items=24 if goal is None else None,
            topology_refs=relation_refs,
            observation_refs=goal.observation_refs
            if goal
            else (self.scoping.result.observation_refs if self.scoping.result else ()),
            evidence_detail_ids=tuple(
                dict.fromkeys(
                    (
                        *(ref for ref in scoping_evidence if ref in active_ids and ledger.get(ref) is not None),
                    )
                )
            ),
        )
        feedback = session.read_feedback
        if feedback is not None and feedback.observation_id not in allowed_observations:
            feedback = None
        if feedback is not None and projection_access is not None:
            feedback = feedback.model_copy(
                update={
                    "archived_stdout": projection_access.archived_stdout_hint(
                        feedback.observation_id
                    ),
                }
            )
        include_current_cli_facts = goal is None and permitted is None and READ_CLI in (
            session.case.task.allowed_operations - session.case.task.denied_operations
        )
        scoping_cli_fact_refs: tuple[str, ...] = ()
        if (
            include_current_cli_facts and handoff is not None
            and (scope is None or scope == session.scope)
            and handoff.scope_revision == session.scope.revision
            and handoff.case_revision <= session.case.revision
            and session.trace.case_id == session.case.case_id
        ):
            # This in-process handoff must correspond to a committed Host snapshot,
            # not old scope/epoch data or IDs named by a model in prose.
            commit = next((
                event["payload"] for event in reversed(session.trace.events)
                if event["kind"] == "scoping_result"
                and event["payload"].get("delegation_id") == handoff.delegation_id
            ), None)
            if (
                commit is not None
                and commit.get("case_revision") == handoff.case_revision
                and commit.get("scope_revision") == handoff.scope_revision
                and commit.get("task_revision") == session.case.task.revision
                and commit.get("epochs") == session.epochs.model_dump(mode="json")
                and tuple(commit.get("evidence_refs", ())) == handoff.evidence_refs
                and tuple(commit.get("observation_refs", ())) == handoff.observation_refs
            ):
                handoff_observations = set(handoff.observation_refs)
                scoping_cli_fact_refs = tuple(dict.fromkeys(
                    ref for ref in handoff.evidence_refs
                    if (row := ledger.get(ref)) is not None
                    and row.observation_id in handoff_observations
                    and row.fact.get("kind") == VRP_TOPOLOGY_FACT
                ))
        batch_cli_fact_refs: tuple[str, ...] = ()
        batch = session.observe_batch
        if (
            include_current_cli_facts and batch is not None
            and (scope is None or scope == session.scope)
            and batch.case_id == session.case.case_id
            and batch.task_revision == session.case.task.revision
            and batch.scope_revision == session.scope.revision
            and batch.epochs == session.epochs
        ):
            # Use only this batch's successful observations in the recipient's
            # current view. ContextPack still checks sealed bytes and epochs.
            batch_observations = set(batch.observation_ids) & scoped_observations.keys()
            batch_cli_fact_refs = tuple(
                row.evidence_id for row in active
                if row.observation_id in batch_observations
                and row.fact.get("kind") == VRP_TOPOLOGY_FACT
            )
        result = build_context_pack(
            case=session.case,
            scope=scope or session.scope,
            network_view=session.network_context,
            ledger=ledger,
            capabilities=session.capabilities,
            budget=session.budget,
            budget_stage="VERIFICATION",
            scoped_operations=(
                frozenset(op for operations in (scoped_read_operations or {}).values() for op in operations)
                if goal is not None else None
            ),
            epochs=session.epochs,
            read_feedback=feedback,
            observations=observations,
            relation_projection=projection,
            permitted_context_material=context_material_visible,
            include_current_cli_facts=include_current_cli_facts,
            scoping_cli_fact_refs=scoping_cli_fact_refs,
            batch_cli_fact_refs=batch_cli_fact_refs,
            skill_catalog=skill_catalog,
            omitted_skills=omitted_skills,
            knowledge_slices=knowledge_slices,
            omitted_knowledge_slices=omitted_knowledge_slices,
            skill_feedback=(
                state_skills.take_feedback() if goal is None or take_skill_feedback else None
            ),
            retained_spans=projection_access.spans() if projection_access else (),
            focus=focus,
        )
        focused_devices = (scope or session.scope).observation_targets
        visible_devices = (
            sorted(boundary) if goal else sorted(
                session.readable_devices(), key=lambda name: (name not in focused_devices, name),
            )[:focus.max_items]
        )
        per_device_platform = getattr(self.probe_gw, "_device_platforms", {})
        supported = getattr(getattr(self.probe_gw, "_adapter", None), "supported_operations", None)
        replay = None
        if goal is not None and scoped_read_operations is not None:
            replay = self.replay_commands(
                {device for device, ops in scoped_read_operations.items() if READ_CLI in ops},
                cli_allowed=True,
            )
        elif goal is None and supported is not None:
            supported = frozenset(supported)
            allowed = supported & (session.case.task.allowed_operations - session.case.task.denied_operations)
            replay = self.replay_commands(
                set(visible_devices),
                cli_allowed=READ_CLI in allowed,
                recovery_observations=(
                    self.progress.required_stop() == "NO_PROGRESS"
                    and not self.progress.replanning_used
                ),
            )
            summaries = tuple(row for row in result.available_capabilities if row.operation in allowed)
            if READ_CLI in allowed:
                summaries += (CapabilitySummary(operation=READ_CLI,
                                                required_parameters=("command",)),)
            result = result.model_copy(update={
                "available_capabilities": summaries,
                "capability_transparency": result.capability_transparency.model_copy(update={
                    "adapter_can_read_operations": tuple(sorted(supported)),
                    "policy_allowed_operations": tuple(sorted(allowed)),
                }),
            })
        current_refs = projection.citation_basis()
        handoff_refs = (
            set(handoff.topology_refs) & current_refs.keys() if handoff is not None else set()
        )
        if handoff is not None and handoff.goal.mode == "INITIAL_SCOPE":
            # Retain an Initial handoff bundle only while this receiver's current
            # projection authorizes the relationship and both selected endpoints.
            for ref in tuple(handoff_refs):
                if (edge := session.network_context.edges.get(ref)) is not None and (
                    edge.source not in handoff_refs or edge.target not in handoff_refs
                ):
                    handoff_refs.remove(ref)
        return result.model_copy(
            update={
                "question": session.case.task.question,
                "inventory_devices": tuple(visible_devices) if goal is None else (),
                "omitted_inventory_devices": len(session.readable_devices()) - len(visible_devices) if goal is None else 0,
                "device_platforms": {
                    name: per_device_platform[name]
                    for name in visible_devices
                    if session.case.task.can_read(name) and name in per_device_platform
                },
                "device_capabilities": {
                    name: {
                        op: status.value
                        for op, status in ops.items()
                        if op
                        in session.case.task.allowed_operations
                        - session.case.task.denied_operations
                    }
                    for name, ops in session.inventory.device_capabilities.items()
                    if name in visible_devices and session.case.task.can_read(name)
                },
                "epistemic_state": state,
                "authorized_investigation": {
                    **({"static_replay": replay} if replay is not None else {}),
                    "network_view_capabilities": session.network_view_capabilities(permitted),
                    "readable_devices": sorted(
                        session.case.task.readable_devices - session.case.task.denied_read_devices
                    ),
                    "fault_attribution_exclusions": sorted(
                        session.case.task.excluded_fault_targets
                    ),
                    "comparison_only_devices": sorted(
                        (session.case.task.readable_devices - session.case.task.denied_read_devices)
                        & session.case.task.excluded_fault_targets
                    ),
                    "investigation_focus_devices": sorted(session.scope.observation_targets & session.readable_devices()),
                    "attribution_candidate_devices": sorted(
                        device for device in session.readable_devices()
                        if session.case.task.allows_fault_target(device)
                    ),
                    "allowed_operations": sorted(
                        session.case.task.allowed_operations - session.case.task.denied_operations
                    ),
                }
                if goal is None else {
                    **({"static_replay": replay} if replay is not None else {}),
                    "network_read_operations_by_device": scoped_read_operations or {},
                    "seeds": sorted({item.upper() for item in goal.boundary_devices} & boundary),
                    "footprint": sorted((scope or session.scope).observation_targets & boundary),
                    "network_view_capabilities": session.network_view_capabilities(permitted),
                },
                "scoping_result": (
                    handoff.model_copy(
                        update={
                            "topology_refs": tuple(
                                ref for ref in handoff.topology_refs
                                if ref in handoff_refs
                            ),
                            "observation_refs": tuple(
                                row.observation_id
                                for row in result.observation_summary
                                if row.observation_id in handoff.observation_refs
                            ),
                            "scoping_raw_coverage": tuple(
                                coverage for coverage in handoff.scoping_raw_coverage
                                if any(
                                    row.observation_id == coverage.observation_id
                                    and row.epochs == result.target_epochs
                                    for row in result.observation_summary
                                )
                                and projection_access is not None
                                and projection_access.archived_stdout_hint(
                                    coverage.observation_id, include_incomplete=True,
                                ) is not None
                            ),
                            "evidence_refs": tuple(
                                row.evidence_id
                                for row in result.evidence_summary
                                if row.evidence_id in handoff.evidence_refs
                                and row.active
                                and row.epoch_match is EpochMatch.MATCH
                            ),
                            "span_refs": tuple(
                                ref
                                for ref in handoff.span_refs
                                if any(row.span_id == ref for row in result.retained_spans)
                            ),
                        }
                    )
                    if handoff is not None
                    else None
                ),
                "evidence_access_options": (
                    {
                        "available": True,
                        "raw_text_authorized": session.allow_model_raw_output,
                        "remaining": projection_access.remaining(),
                        "query_topology": True,
                        **({"recall": True} if goal is None and projection_access.recall_rows else {}),
                    }
                    if projection_access
                    else {}
                ),
            }
        )

    @staticmethod
    def scoping_model_input(context: ContextPack) -> dict:
        """Project only the materials and authorization needed by Scoping."""
        view = context.model_dump(
            mode="json", exclude_defaults=True,
            include={
                "diagnosis_goal": {"symptoms": True},
                "device_platforms": True, "device_capabilities": True,
                "task_constraints": {
                    "excluded_fault_targets", "denied_read_devices",
                    "denied_operations", "allowed_config_sections", "denied_config_sections",
                },
                "authorized_investigation": True,
                "topology": True,
                "evidence_summary": True, "observation_summary": True,
                "available_capabilities": True, "retained_spans": True,
                "skill_catalog": True, "knowledge_slices": True, "skill_feedback": True,
            },
        )
        if (feedback := view.get("skill_feedback")) and feedback.get("status") in {"REUSED", "LOADED"}:
            feedback["message"] = feedback["message"].partition("\n")[0]
        if limits := scoping_task_limits(context.question):
            view["user_constraints"] = list(limits)
        for operation in view.get("available_capabilities", []):
            if "parameters" in operation:
                operation["parameters"] = compact_schema(operation["parameters"], description_limit=120)
        for row in view.get("observation_summary", []):
            row.pop("epochs", None)
        return project_workbench(view)

    def decision_input(self, context: ContextPack) -> DiagnosisDecisionInput:
        session = self.session
        return DiagnosisDecisionInput(
            case_id=session.case.case_id,
            case_revision=session.case.revision,
            scope_revision=context.investigation_scope.revision,
            evidence_version=evidence_version(
                session.epochs, session.ledger.active_for_case(session.case.case_id)
            ),
            budget_used={key.value: value for key, value in session.budget.used.items()},
            budget_limits={key.value: value for key, value in session.budget.limits.items()},
            constraints=tuple(sorted(session.case.task.excluded_fault_targets)),
        )

    def model_input(self, context: ContextPack) -> dict:
        session = self.session
        self.model_context = context
        self.general_scoping = context.scoping_result
        if context.read_feedback is not None:
            session.trace.append(
                "diagnosis_read_context",
                {
                    "case_revision": session.case.revision,
                    "observation_id": context.read_feedback.observation_id,
                    "visible_evidence_refs": [
                        row.evidence_id
                        for row in context.evidence_summary
                        if row.observation_id == context.read_feedback.observation_id
                    ],
                },
            )
        self.model_snapshot = (
            session.case.revision,
            context.investigation_scope.revision,
            self.decision_input(context).evidence_version,
        )
        view = context.model_dump(mode="json", exclude_defaults=True, include={
            "question": True, "diagnosis_goal": True, "task_constraints": True,
            "investigation_scope": True,
            "inventory_devices": True, "omitted_inventory_devices": True,
            "device_platforms": True, "device_capabilities": True,
            "authorized_investigation": {"static_replay", "network_view_capabilities", "comparison_only_devices"},
            "topology": True, "scoping_result": {
                "outcome": True, "summary": True, "unresolved": True, "limitations": True,
                "delegation_id": True, "topology_refs": True, "observation_refs": True,
                "evidence_refs": True, "span_refs": True, "scoping_raw_coverage": True, "stop_reason": True,
                "goal": {"mode", "objective"},
            },
            "observation_summary": True, "omitted_observations": True,
            "evidence_summary": True, "omitted_evidence": True, "retained_spans": True,
            "omitted_retained_spans": True, "cognition_graph": True,
            "epistemic_state": {"hypotheses": {"__all__": {
                "ref", "mechanism", "rationale", "fault_targets", "evidence_assessment",
                "mechanism_version", "snapshot_version",
            }}},
            "available_capabilities": True, "evidence_access_options": True,
            "read_feedback": True, "evidence_access_feedback": True,
            "skill_catalog": True, "omitted_skills": True, "knowledge_slices": True,
            "omitted_knowledge_slices": True, "skill_feedback": True,
        })
        for key, fields in (
            ("task_constraints", ("revision",)),
            ("investigation_scope", ("scope_id", "revision")),
        ):
            for field in fields:
                view.get(key, {}).pop(field, None)
        view["evidence_summary"] = [
            row for row in view.get("evidence_summary", ())
            if row["fact"].get("kind") not in ROUTE_PROJECTION_KINDS
        ]
        present_topology_versions(view.get("topology", {}), self.structural_projection().citation_basis())
        hypotheses = view.get("epistemic_state", {}).get("hypotheses", ())
        if any(row.get("evidence_assessment") != "REFUTED" for row in hypotheses):
            dormant = {
                row["ref"] for row in hypotheses
                if row.get("evidence_assessment") == "REFUTED"
                and row.get("snapshot_version", 1) in session.delivered_cognition_versions.get(
                    row["ref"], (),
                )
            }
            for row in (*hypotheses, *(view.get("cognition_graph") or {}).get("nodes", ())):
                if row["ref"] in dormant:
                    row.pop("mechanism", None)
                    row.pop("rationale", None)
                    row["visibility"] = "FOLDED"
        view["conclusion_readiness"] = {}
        if output := session.case.task.output_spec:
            view["output_spec"] = output.model_dump(mode="json", exclude_defaults=True)
            if output.fault_reasons_by_locator:
                view["output_spec"]["complete_requires"] = (
                    "Each selected anchor needs an exact listed fault_reason and its associated "
                    "destination (IP address) or fault_port. Partial and abstain require no scoring line."
                )
        delivered = delivered_report_refs(session.trace.events)
        explicit_reports = set()
        if context.epistemic_state.hypotheses:
            for hypothesis_ref in session.epistemic.hypothesis_refs:
                current = applicable_reports(
                    session, hypothesis_ref, self.cognition_material, delivered=False,
                )
                refs, refutations, blocked_private = independent_report_gate(
                    session, hypothesis_ref, self.cognition_material,
                )
                if blocked_private:
                    refs = set()
                explicit_reports.update(refutations & delivered)
                latest = next((row.report_ref for row in reversed(current) if row.report_ref in delivered), None)
                if latest:
                    explicit_reports.add(latest)
                newest_support = next((row.report_ref for row in reversed(current) if row.report_ref in refs), None)
                if newest_support:
                    explicit_reports.add(newest_support)
                view["conclusion_readiness"][hypothesis_ref] = {
                    "eligible_hva_report_refs": sorted(refs),
                    "full_mechanism_refutation_refs": sorted(refutations & delivered),
                    **({"independent_full_mechanism": "NO_APPLICABLE_REPORT_DELIVERED"}
                       if latest is None else {}),
                    "e_gate": (
                        "SATISFIED" if refs else "CONTESTED" if refutations
                        else "REQUIRES_INDEPENDENT_HVA_REPORT"
                    ),
                }
        reports = [report for report in session.completed_reports.values() if report.report_ref in delivered]
        pending = []
        for row in reversed(tuple(session.completed_reports.values())):
            if len(pending) == 12:
                break
            if row.report_ref not in delivered and pending_report_disclosable(
                session, row, self.cognition_material,
            ):
                pending.append(row)
        remaining = 12 - len(pending)
        recent_refs = explicit_reports | {report.report_ref for report in (reports[-remaining:] if remaining else ())}
        view["verification_reports"] = [
            {
                "report_ref": report.report_ref, "target_ref": report.target_ref,
                "target_version": report.target_version, "coverage": report.coverage,
                "indexed": True, "delivery_status": "UNCONFIRMED",
            }
            for report in reversed(pending)
        ] + [
            report_wire(report) if report.report_ref in explicit_reports else {
                "report_ref": report.report_ref, "target_ref": report.target_ref,
                "target_version": report.target_version, "coverage": report.coverage,
                "status": report.conclusion, "indexed": True,
            }
            for report in reports
            if report.report_ref in recent_refs and self.can_disclose_report(report)
        ]
        # A report pointer does not transfer evidence authority to its recipient.
        transferable = (
            row for row in reversed(reports)
            if row.report_ref in explicit_reports and self.can_disclose_report(row)
            and report_is_current(
                row, session.epistemic, session.scope.revision,
                session.case.task.revision, self.cognition_material,
            )
        )
        view["evidence_summary"] = project_report_facts(session, view["evidence_summary"], transferable)
        current_stalls = [
            record
            for (scope_key, _), record in self.progress.stalled_actions.items()
            if scope_key == self.progress.stall_scope()
        ]
        if current_stalls:
            view["stalled_investigations"] = {
                "actions": list[JsonValue](current_stalls[-8:]),
                "devices": list(self.progress.stalled_devices),
            }
        view["action_availability"] = self.action_availability(context)
        view["investigation_progress"] = self.investigation_progress()
        return project_workbench(view)

    def investigation_progress(self) -> dict[str, JsonValue]:
        return {
            "consecutive_no_progress": self.progress.no_progress,
            "last_round": self.progress.last_round,
            "replanning_used": self.progress.replanning_used,
            "awaiting_evidence_confirmation": self.progress.pending_evidence_progress,
            **({
                "guidance": (
                    "The last completed round added none of the tracked changes. "
                    "An OK archive reply may only reproduce confirmed material."
                    if self.progress.no_progress == 1 else
                    "Repeated rounds have added no observations, coverage, committed knowledge "
                    "or verification feedback. Use a different applicable path or abstain."
                ),
            } if self.progress.no_progress else {}),
        }

    def action_availability(self, context: ContextPack) -> dict[str, JsonValue]:
        session = self.session
        state = context.epistemic_state
        allowed_reads = (
            session.case.task.allowed_operations
            & (session.capabilities.operations | {READ_CLI}) - session.case.task.denied_operations
        )
        adapter = getattr(self.probe_gw, "_adapter", None)
        if (supported := getattr(adapter, "supported_operations", None)) is not None:
            allowed_reads &= supported
        verification_devices = sorted(
            session.delegation_authority().observation_targets & session.readable_devices()
        )
        read_unavailable = (
            "RAW_OUTPUT_ARCHIVE_FAILED"
            if session.archive_failed
            else "NETWORK_READ_BUDGET_EXHAUSTED"
            if session.budget.available(BudgetResource.NETWORK_READ) == 0
            else "NO_AUTHORIZED_READ_OPERATION"
            if not allowed_reads or not verification_devices
            else None
        )
        availability: dict[str, JsonValue] = {
            "verify": {
                "available": bool(
                    verification_devices
                    and not session.archive_failed
                    and self.verification_calls() > 2
                    and bool(state.hypotheses)
                ),
                "authorized_focus_devices": list[JsonValue](verification_devices),
                "potential_observation_operations": list[JsonValue](sorted(allowed_reads))
                if read_unavailable is None else [],
            },
            "authorized_network_operations": list[JsonValue](sorted(allowed_reads))
            if read_unavailable is None else [],
            "network_read_unavailable_reason": read_unavailable,
        }
        return availability

    def verification_calls(self) -> int:
        budget = self.session.budget
        return budget.available(BudgetResource.LLM_CALL) + sum(
            protected_resources(budget, purpose).get(BudgetResource.LLM_CALL, 0)
            for purpose in ("verification", "settlement")
        )

    def replanning_paths(self, context: ContextPack) -> dict[str, str]:
        """Find conditional guidance for the one existing replanning opportunity."""
        session = self.session
        if self.progress.replanning_used or self.progress.hard_stop() or session.read_seconds() <= 0:
            return {}
        paths = {}
        static_replay = "static_replay" in context.authorized_investigation
        material = any(
            row.active and row.epoch_match is EpochMatch.MATCH
            and row.fact.get("kind") not in {"raw_cli", *ROUTE_PROJECTION_KINDS}
            for row in context.evidence_summary
        )
        access = session.access
        delivered = bool(
            session.current_general_evidence(strict_epochs=True)
            or (access is not None and access.delivered_windows())
        )
        archive = False
        if access is not None and access.available(BudgetResource.EVIDENCE_ACCESS) > 0:
            for row in context.observation_summary:
                coverage = access.stdout_coverage(row.observation_id)
                if (
                    coverage is not None and access.raw_turn_capacity()
                    and 2 * coverage["captured_bytes"] <= access.available(BudgetResource.ARCHIVE_SCAN_BYTES)
                    and coverage["unread_ranges"]
                ):
                    archive = True
                    break
        collection = self._recovery_can_collect(context)
        candidates = context.epistemic_state.hypotheses
        confirmed = delivered_report_refs(session.trace.events)
        if candidates and any(
            report.report_ref in confirmed and report.agent_reported and report.conclusion is not None
            and report.case_id == session.case.case_id and report.interaction_error is None
            and report.execution_outcome in {"COMPLETED", "PARTIAL"}
            and self.can_disclose_report(report)
            and report_is_current(
                report, session.epistemic, session.scope.revision, session.case.task.revision,
                self.cognition_material,
            )
            for report in session.completed_reports.values()
        ):
            paths["revise"] = (
                "Use the applicable independent REPORT's evidence, counterevidence, and unresolved conditions "
                "to reconsider the candidate. Retain, revise, or reject it as warranted."
            )
        elif (
            candidates and (material or delivered or archive or collection)
            and self.action_availability(context)["verify"]["available"]
        ):
            paths["verify"] = (
                "Use verify when an independent check can distinguish the registered candidate from a "
                "competing explanation. Name one unresolved precondition and what contrasting "
                "observations would favor each explanation. Use a different authorized source "
                "or an untested condition; if none can distinguish them, say so."
                if static_replay else
                "A candidate mechanism is registered. Use verify if an independent check of an unresolved "
                "condition or a competing explanation would change your assessment."
            )
        elif not candidates and (material or delivered):
            paths["hypothesize"] = (
                "No candidate mechanism is registered. If the observations suggest a defensible causal explanation, "
                "use hypothesize while conditions are still unresolved. Use its reference to guide investigation "
                "or formulate a later independent check."
            )
        if archive:
            paths["look"] = "Inspect a different authorized archive window if it can resolve a gap."
        if collection:
            paths["observe"] = (
                "If collecting more, choose an authorized device and command outside "
                "observed_commands_by_device. Say which missing observation it can supply; "
                "do not repeat a static capture to obtain the same state."
                if static_replay else
                "Collect a materially different authorized observation if it can resolve a gap."
            )
        return paths

    def _recovery_can_collect(self, context: ContextPack) -> bool:
        session = self.session
        task = session.case.task
        if session.budget.available(BudgetResource.NETWORK_READ) == 0:
            return False
        devices = session.readable_devices()
        if alternatives := self.progress.stall_alternatives():
            devices &= set(alternatives)
        allowed = task.allowed_operations - task.denied_operations
        adapter = getattr(self.probe_gw, "_adapter", None)
        if (supported := getattr(adapter, "supported_operations", None)) is not None:
            allowed &= supported
        structured = (allowed & session.capabilities.operations) - {READ_CLI}
        if any(
            context.device_capabilities.get(device, {}).get(operation) != "UNSUPPORTED"
            for device in devices for operation in structured
        ):
            return True
        if READ_CLI not in allowed:
            return False
        replay = "static_replay" in context.authorized_investigation
        observed = {
            (row.device, row.request.args.get("command"))
            for row in session.committed_observations
            if row.request is not None and row.operation == READ_CLI
        } if replay else set()
        for device in sorted(devices):
            for command in self.probe_gw.cli_command_examples(device):
                if (device, command) in observed:
                    continue
                try:
                    self.probe_gw.admit_cli_request(ReadRequest(
                        request_id="recovery-path-check", case_id=session.case.case_id,
                        device=device, operation=READ_CLI, args={"command": command},
                    ))
                except (PermissionDenied, ContractViolation, UnsupportedCapability):
                    continue
                return True
        return False
