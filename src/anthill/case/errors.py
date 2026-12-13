from anthill.contracts.errors import ContractViolation


class TaskInterpretationError(ContractViolation):
    """缺少构造诊断任务所需的症状或上下文。"""

    code = "TASK_INTERPRETATION_INCOMPLETE"
