from anthill.contracts.errors import DomainError


class ObservationProcessingError(DomainError):
    """观测无法解析或超出请求范围。解析失败不能证明对象不存在。"""

    def __init__(self, observation_id: str, reason: str) -> None:
        self.observation_id = observation_id
        self.reason = reason
        super().__init__(f"{observation_id}: {reason}")
