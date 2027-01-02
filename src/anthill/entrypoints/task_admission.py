"""Meter gap resolution and admit only the current deployment's effective policy."""

from asyncio import timeout
from time import time

from anthill.agents.models import InvalidProposal, StructuredModel
from anthill.agents.scoping.gaps import detect_gaps
from anthill.agents.scoping.merge import (
    ScopingProposal,
    propose_task_interpretation,
)
from anthill.case.records import UserTaskConstraints
from anthill.entrypoints.input import StartDiagnosisCommand, checked_interpretation
from anthill.entrypoints.interpretation import (
    TaskInterpretation,
    TaskInterpretationDraft,
    TaskInterpretationError,
    draft_interpretation,
    extract_seeds,
)
from anthill.host.budget import BudgetLedger, BudgetResource
from anthill.host.exceptions import BudgetExceeded, ModelCallFailed
from anthill.host.policy import EffectivePolicy, HostPolicy, default_read_policy, resolve_policy
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.network.environment import ConnectedNetwork


async def interpret_request(
    command: StartDiagnosisCommand,
    draft: TaskInterpretationDraft | None = None,
    *,
    session: ConnectedNetwork,
    host_policy: HostPolicy | None = None,
    model: StructuredModel | None = None,
    trace: DiagnosisTrace | None = None,
    budget: BudgetLedger | None = None,
    deadline: float | None = None,
) -> tuple[EffectivePolicy, TaskInterpretation, list[str], tuple[str, ...]]:
    """Authorize before disclosure and again after interpreting user restrictions."""
    scoping = getattr(model, "runtime_id", None) in ("dsh", "dsh-mock")
    if draft is None or scoping:
        draft = draft_interpretation(command.question, scoping=scoping)
    baseline = host_policy or default_read_policy(
        deployed_devices=session.directory.devices,
    )

    def authorize(constraints: UserTaskConstraints) -> EffectivePolicy:
        return resolve_policy(
            deployed_devices=session.directory.devices,
            host_policy=baseline,
            user_constraints=constraints,
            cli_requested_devices=command.requested_read_devices,
        )

    policy = authorize(draft.constraints_with_exclusions(command.excluded_fault_targets))
    gaps = detect_gaps(
        draft,
        known_devices=session.directory.devices,
        readable_devices=policy.readable_devices,
    )

    model_error = None
    proposal = None
    feedback = None
    for attempt in range(2 if scoping else 1):
        if model is None or (not scoping and not gaps):
            break
        schema_error = None
        call = "task-interpretation" if not attempt else "task-interpretation-correction"
        try:
            bound = model.token_bound
            if budget is None or type(bound) is not int or bound <= 0:
                raise BudgetExceeded("COST_BOUND_UNAVAILABLE")
            remaining = None if deadline is None else deadline - time()
            if remaining is not None and remaining <= 0:
                raise ModelCallFailed("LLM_CASE_DEADLINE")
            budget.reserve(call, {BudgetResource.LLM_CALL: 1, BudgetResource.LLM_TOKEN: bound})
            async with timeout(remaining):
                try:
                    proposal, tokens = await propose_task_interpretation(
                        model, draft, gaps, policy.readable_devices, token_bound=bound,
                        full_report=scoping, feedback=feedback,
                    )
                except InvalidProposal as exc:
                    proposal, tokens = None, exc.tokens
                    schema_error = str(exc)
            if type(tokens) is int and 0 <= tokens <= bound:
                budget.commit(call, {BudgetResource.LLM_CALL: 1, BudgetResource.LLM_TOKEN: tokens})
                if proposal is None:
                    model_error = "INVALID_MODEL_OUTPUT"
            else:
                proposal = None
                if tokens is not None:
                    raise BudgetExceeded("COST_BOUND_EXCEEDED")
                raise BudgetExceeded("USAGE_UNCERTAIN")
        except ModelCallFailed as exc:
            if (exc.stage == "BEFORE_DISPATCH" and budget is not None
                    and call in budget.reservations):
                budget.release(call)
            model_error = str(exc)
        except BudgetExceeded as exc:
            model_error = str(exc)
        except TimeoutError:
            model_error = "LLM_CASE_DEADLINE"
        except RuntimeError as exc:
            if str(exc) != "PROVIDER_ERROR":
                raise
            model_error = "PROVIDER_ERROR"
        if not scoping:
            break
        if model_error and model_error != "INVALID_MODEL_OUTPUT":
            raise TaskInterpretationError(f"SCOPING_FAILED: {model_error}")
        if isinstance(proposal, ScopingProposal):
            errors = proposal.source_errors(command.question)
            if not errors:
                break
            feedback = "Copy exact nonblank text from the question for " + ", ".join(errors)
        else:
            correction = schema_error or "Submit one complete interpret_task proposal."
            feedback = f"INVALID_MODEL_OUTPUT: {correction}"
        if attempt:
            raise TaskInterpretationError(f"SCOPING_FAILED: {feedback}")
        model_error = None
    if proposal is not None and trace is not None:
        trace.record("scoping_proposal", proposal)

    interpretation, notes = checked_interpretation(
        command, draft, proposal=proposal, gaps=gaps,
        model_available=model is not None, model_error=model_error,
    )
    if proposal is not None:
        constraints = interpretation.constraints_with_exclusions(command.excluded_fault_targets)
        policy = authorize(constraints)
    if isinstance(proposal, ScopingProposal):
        # Unbound names and IPs are legitimate leads. Only policy grants read access.
        hints = [h for symptom in interpretation.goal.symptoms for h in symptom.object_hints]
    else:
        hints = list(extract_seeds(goal=interpretation.goal, question=command.question))
        if proposal is not None:
            hints.extend(
                hint.strip().upper() for hint in proposal.seed_hints
                if hint.strip().upper() in policy.readable_devices
            )
    return policy, interpretation, notes, tuple(dict.fromkeys(hints))
