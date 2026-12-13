"""Execute the initial scoping call and the registered diagnosis role."""

from functools import partial

from anthill.agents.registry import AgentRoleRegistry
from anthill.host import general_delivery
from anthill.host.history_authority import bind_general_history
from anthill.host.availability import exact_replay_commands, topology_query_stamp
from anthill.host.diagnosis_session import DiagnosisSession
from anthill.host.recall import recall_general
from anthill.case.orchestration.turn_admission import TurnAdmissionService
from anthill.case.orchestration.verification_runner import VerificationRunner
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.enums import BudgetResource
from anthill.agents.general_diagnosis.supervisor import DiagnosisStop, GeneralDiagnosisAgent
from anthill.host.budget import protected_resources, set_protected_resources
from anthill.host.executor import DiagnosisActionExecutor
from anthill.host.structured import StructuredModel
from anthill.host.verification_host import IssueVerification
from anthill.network.gateway import GatekeepingReadGateway


async def execute_diagnosis(
    session: DiagnosisSession, admission: TurnAdmissionService, *,
    model: StructuredModel, roles: AgentRoleRegistry, probe_gw: GatekeepingReadGateway,
    issue_verification: IssueVerification, max_rounds: int | None, scoping_only: bool,
    first_action_batch: bool,
) -> DiagnosisStop:
    budget, trace = session.budget, session.trace
    model_calls_remaining = admission.model_calls_remaining
    projector, read_coordinator = admission.projector, admission.read_coordinator
    scoping_runner = admission.scoping
    capabilities = session.capabilities

    def settlement_calls() -> int:
        return protected_resources(budget, "settlement").get(BudgetResource.LLM_CALL, 0)

    def begin_settlement() -> None:
        if protected_resources(budget, "settlement"):
            set_protected_resources(budget, "settlement", {})
            trace.append("settlement_budget_opened", {}, commit=session.persist_budget)

    scoping = await scoping_runner.initialize_scoping()
    integrity_failure = session.archive_failed or scoping.stop_reason in {
        "SCOPING_READ_COMMIT_FAILED", "RAW_OUTPUT_ARCHIVE_FAILED",
        "MODEL_CASE_CONTEXT_CHANGED", "DIAGNOSIS_READ_SCOPE_CHANGED",
        "TOPOLOGY_CONTEXT_CHANGED", "SCOPING_EPOCH_CHANGED",
        "TOPOLOGY_COMMIT_REJECTED",
    }
    if integrity_failure:
        stop = DiagnosisStop(scoping.stop_reason, scoping.stop_reason, failure_stage="HOST_EXECUTION")
    elif scoping.stop_reason == "SCOPING_INTERACTION_RECORD_FAILED":
        # A usable observation can already be committed, but this is not a
        # successful handoff or permission to start more investigation.
        stop = DiagnosisStop(
            scoping.stop_reason,
            "Initial Scoping stopped because its required interaction record could not be saved. "
            "Committed observations and budget state were retained.",
            trigger=scoping.stop_reason, terminal_response="unavailable",
        )
    elif scoping_only:
        stop = DiagnosisStop(
            "SCOPING_ONLY",
            "Scoping local cognition saved." if scoping.local_payload is not None
            else "Scoping execution saved without an admitted cognition submission.",
        )
    elif session.read_seconds() <= 0 or model_calls_remaining() == 0 and not settlement_calls():
        stop_code = (
            scoping.stop_reason if scoping.stop_reason in {"SCOPING_DEADLINE", "LLM_CASE_DEADLINE"}
            else "LLM_CASE_DEADLINE" if session.read_seconds() <= 0
            else "LLM_CALL_BUDGET_EXHAUSTED"
        )
        stop = DiagnosisStop(
            stop_code, "Diagnosis could not start after the scoping handoff.",
            trigger=stop_code, terminal_response="unavailable",
            secondary_causes=(scoping.stop_reason,) if scoping.stop_reason != stop_code else (),
        )
    elif scoping.stop_reason == "MODEL_TOOLS_UNSUPPORTED":
        stop = DiagnosisStop(scoping.stop_reason, scoping.stop_reason, failure_stage="MODEL")
    else:
        assert session.general_endpoint is not None
        session.access = session.local_access(
            session.general_actor, session.read_seconds, raw_role="general",
            relations=projector.structural_projection, permits_observation=session.permits_relation_source,
        )
        if session.access is not None:
            session.access.topology_devices = session.readable_devices
            session.access.replay_commands = lambda device: exact_replay_commands(session, probe_gw, device)
            session.access.recall_rows = lambda target: recall_general(
                target, session=session, material=projector.cognition_material,
                hypothesis_report=projector.hypothesis_report, relations=projector.structural_projection,
            )
            session.access.topology_query_stamp = lambda: topology_query_stamp(
                session, session.access, session.permits_relation_source,
            )
        bind_history = partial(
            bind_general_history, projector, directed_report=scoping_runner.directed_report, archive_proofs={},
        )
        actions = DiagnosisActionExecutor(session)
        verification = VerificationRunner(
            session, read_coordinator, model, issue_verification, probe_gw, max_rounds,
            projector, roles=roles, scoping_runner=scoping_runner,
        )

        def prepare_diagnosis_input() -> ContextPack:
            session.refresh_projection_evidence()
            return projector.supervisor_pack()

        stop = await GeneralDiagnosisAgent(
            model, roles=roles, first_action_batch=first_action_batch, capabilities=capabilities,
        ).run(
            role_session=session.roles["diagnosis.general"],
            context_pack=prepare_diagnosis_input,
            verify_hypothesis=verification.execute_verification,
            can_disclose_report=projector.can_disclose_report,
            revise_scope=actions.review_scope,
            read_network=read_coordinator.execute_read,
            read_cli=read_coordinator.execute_cli_read,
            load_skill=actions.execute_load_skill,
            inspect_evidence=actions.inspect_evidence,
            delegate_scoping=scoping_runner.delegate_scoping,
            evidence_input=admission.take_general_evidence,
            record_tool_arguments=lambda payload: trace.append("native_tool_arguments", payload),
            record_tool_batch=lambda payload: trace.append("native_tool_batch", payload),
            evidence_delivered=partial(
                general_delivery.note_general_delivery, projector, bind_history=bind_history,
            ),
            evidence_prepare=partial(general_delivery.prepare_general_evidence, projector),
            evidence_dispatch=partial(general_delivery.dispatch_general_evidence, session),
            evidence_release=(
                lambda: session.access.release_projection(retain_unconfirmed=True)
            ) if session.access else None,
            evidence_transport_rejected=getattr(session.access, "release_raw_dispatch", None),
            authorize_wire=partial(general_delivery.authorize_general_wire, projector),
            annotate_wire=partial(general_delivery.annotate_general_wire, session) if session.access else None,
            authorize_wire_material=partial(general_delivery.authorize_general_material, projector),
            delivery_actor=session.access.actor if session.access else None,
            execute_pool_batch=lambda calls, revision, invocation, record_result: admission.execute_pool_batch(
                actions, calls, revision, invocation, record_result=record_result,
            ),
            execute_observe_batch=lambda calls, revision, invocation, record_result: admission.execute_observe_batch(
                calls, revision, invocation, record_result=record_result,
            ),
            review_native_action=admission.review_native_action,
            review_reasoning=admission.review_reasoning,
            required_stop=session.hard_stop,
            settlement_calls=settlement_calls,
            begin_settlement=begin_settlement,
            reasoning_receipt=lambda: admission.reasoning_receipt,
            action_receipt=admission.action_receipt,
            committed_hypothesis_refs=lambda: sorted(session.known_hypotheses),
            record_correction=admission.record_correction,
            model_input=projector.model_input,
            bind_history=bind_history,
            record_interaction=trace.append,
        )
    return stop
