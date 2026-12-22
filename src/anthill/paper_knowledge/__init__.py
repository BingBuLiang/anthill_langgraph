"""Paper-knowledge producer (optional, not an evidence authority)."""

from .admission import ReviewedMethod, admit
from .models import (
    Advice,
    Check,
    Gap,
    Hypothesis,
    Observation,
    ObservationState,
    Outcome,
    Role,
    Snapshot,
    Source,
    Truth,
)
from .retrieval import Hit, SourceIndex
from .service import PaperKnowledge, build_from_env
from .trigger import Trigger

__all__ = [
    "Advice",
    "Check",
    "Gap",
    "Hypothesis",
    "Observation",
    "ObservationState",
    "Outcome",
    "Role",
    "Snapshot",
    "Source",
    "Truth",
    "ReviewedMethod",
    "admit",
    "Hit",
    "SourceIndex",
    "PaperKnowledge",
    "Trigger",
    "build_from_env",
]
