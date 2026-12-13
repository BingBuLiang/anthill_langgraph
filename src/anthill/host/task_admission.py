"""Meter gap resolution and admit only the current deployment's effective policy."""

from asyncio import timeout
from time import time

from anthill.agents.scoping.gaps import InterpretationGap, detect_gaps
from anthill.agents.scoping.merge import propose_task_interpretation
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import BudgetExceeded
from anthill.entrypoints.input import checked_interpretation
from anthill.entrypoints.interpretation import TaskInterpretation, TaskInterpretationDraft
from anthill.host.budget import BudgetLedger
from anthill.host.exceptions import ModelCallFailed
from anthill.host.policy import EffectivePolicy, HostPolicy, default_lab_host_policy, resolve_policy
from anthill.host.structured import StructuredModel
from anthill.host.task_constraints import UserTaskConstraints
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.environment import ConnectedNetwork, ContainerlabSession
from anthill.network.frr import READ_DEVICE_CONFIG


async def interpret_request(
    command: StartDiagnosisCommand,
    draft: TaskInterpretationDraft,
    *,
    session: ConnectedNetwork,
    capabilities: CapabilityRegistry,
    host_policy: HostPolicy | None = None,
    model: StructuredModel | None = None,
    trace: DiagnosisTrace | None = None,
    budget: BudgetLedger | None = None,
    deadline: float | None = None,
) -> tuple[EffectivePolicy, TaskInterpretation, list[str], tuple[str, ...]]:
    r"""在确定性 draft 之上核定授权，必要时用 Scoping Agent 补齐调查线索。

    `draft` 由调用方先算好传入：它是纯函数，必须在连接实验之前完成，
    这样“问题本身无法解释”的失败不会以“先连了一次设备”为前提。

    **为什么先核定再问 Agent**

    Agent 需要知道“现在能读哪些设备”才能给出有意义的候选。
    访问策略以确定性解析的用户约束和 Host 策略为准。

    **未解析的用户限制必须澄清**

    检测到未解析的限制时，候选和原文引用不足以证明每条限制均已正确处理，
    因此必须阻断并要求澄清。其他非阻塞缺口可写入 notes 后继续。

    """
    # 先按确定性解释核定一次策略：Agent 需要知道当前能读哪些设备。
    # The owner-operated FRR lab authorizes a daemon slice, never the full configuration.
    baseline = host_policy or default_lab_host_policy(
        deployed_devices=session.topology.devices,
        registered_operations=capabilities.operations,
        config_sections=(
            frozenset({"bgp"}) if isinstance(session, ContainerlabSession)
            and READ_DEVICE_CONFIG in capabilities.operations else frozenset()
        ),
    )

    def authorize(constraints: UserTaskConstraints) -> EffectivePolicy:
        return resolve_policy(
            deployed_devices=session.topology.devices,
            host_policy=baseline,
            user_constraints=constraints,
            cli_requested_devices=command.requested_read_devices,
            registered_operations=capabilities.operations,
        )

    policy = authorize(draft.constraints_with_exclusions(command.excluded_fault_targets))
    gaps = detect_gaps(
        draft,
        known_devices=session.topology.devices,
        readable_devices=policy.readable_devices,
    )

    model_error = None
    # An unknown protocol is a question for investigation, not incomplete user intent.
    gaps = tuple(gap for gap in gaps if gap is not InterpretationGap.NO_PROTOCOL_DOMAIN)
    proposal = None
    if model is not None and gaps:
        call = "task-interpretation"
        try:
            bound = model.token_bound
            if budget is None or type(bound) is not int or bound <= 0:
                raise BudgetExceeded("COST_BOUND_UNAVAILABLE")
            remaining = None if deadline is None else deadline - time()
            if remaining is not None and remaining <= 0:
                raise ModelCallFailed("LLM_CASE_DEADLINE")
            budget.reserve(call, {BudgetResource.LLM_CALL: 1, BudgetResource.LLM_TOKEN: bound})
            async with timeout(remaining):
                proposal, tokens = await propose_task_interpretation(
                    model, draft, gaps, policy.readable_devices, token_bound=bound,
                )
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
            if exc.stage == "BEFORE_DISPATCH" and budget is not None and call in budget.reservations:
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
        if proposal is not None and trace is not None:
            trace.record("scoping_proposal", proposal)

    interpretation, notes = checked_interpretation(
        command, draft, proposal=proposal, gaps=gaps, model_available=model is not None, model_error=model_error,
    )
    seed_hints: tuple[str, ...] = ()
    if proposal is not None:
        policy = authorize(interpretation.constraints_with_exclusions(command.excluded_fault_targets))
        seed_hints = tuple(dict.fromkeys(
            hint.strip().upper() for hint in proposal.seed_hints
            if hint.strip().upper() in policy.readable_devices
        ))
    return policy, interpretation, notes, seed_hints
