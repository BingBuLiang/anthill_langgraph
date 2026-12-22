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

    @classmethod
    def authority_changed(cls, cause):
        code = str(cause)
        known = {
            "MODEL_INPUT_LEDGER_CHANGED", "MODEL_INPUT_VIEW_CHANGED", "MODEL_INPUT_INACTIVE",
            "MODEL_INPUT_POLICY_CHANGED", "MODEL_INPUT_REFERENCE_CHANGED", "MODEL_INPUT_CHANGED",
            "MODEL_INPUT_REPORT_CHANGED", "MODEL_INPUT_SKILLS_CHANGED",
            "MODEL_INPUT_EVIDENCE_CHANGED", "MODEL_INPUT_TARGET_UNAVAILABLE",
            "WORKING_SET_BUDGET_BLOCKED", "MODEL_INPUT_PAPER_ADVICE_CHANGED",
        }
        failure = cls("MODEL_WIRE_AUTHORITY_CHANGED", code="MODEL_WIRE_AUTHORITY_CHANGED",
                      stage="BEFORE_DISPATCH", retryable=code in {
                          "MODEL_INPUT_LEDGER_CHANGED", "MODEL_INPUT_PAPER_ADVICE_CHANGED",
                      })
        failure.cause_code = code if code in known else None
        return failure

    def __init__(
        self, message: str, *, detail: tuple[dict[str, JsonValue], ...] = (),
        stage: str = "MODEL_DISPATCH", retryable: bool = False, code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.cause_code: str | None = None
        self.detail = detail
        self.stage = stage
        self.retryable = retryable
        self.code = code or (message if message in {
            "LLM_INPUT_LIMIT", "LLM_CASE_DEADLINE", "INCOMPLETE_MODEL_RESPONSE",
        } else "MODEL_CALL_FAILED")
