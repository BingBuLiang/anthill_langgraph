"""Host resource and model backend failures."""

from pydantic import JsonValue

from anthill.contracts.errors import DomainError


class BudgetExceeded(DomainError):
    pass


class AgentBackendUnavailable(DomainError):
    """The requested agent SDK could not be imported."""


class ProviderError(RuntimeError):
    """Sanitized transport failure. Only explicitly transient failures may be retried."""

    def __init__(self, error_type: str, retryable: bool, status: int | None, elapsed_ms: int,
                 retry_after: float = 0) -> None:
        super().__init__("PROVIDER_ERROR")
        self.retryable = retryable
        self.retry_after = retry_after
        self.audit = {"error_type": error_type, "retryable": retryable,
                      "http_status": status, "elapsed_ms": elapsed_ms}


class ModelCallFailed(DomainError, ValueError):
    """A bounded model request failed or produced an invalid proposal."""

    def __init__(
        self, message: str, *, detail: tuple[dict[str, JsonValue], ...] = (),
        stage: str = "MODEL_DISPATCH", retryable: bool = False, code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.detail = detail
        self.stage = stage
        self.retryable = retryable
        self.code = code or (message if message in {
            "LLM_INPUT_LIMIT", "LLM_CASE_DEADLINE", "INCOMPLETE_MODEL_RESPONSE",
        } else "MODEL_CALL_FAILED")
