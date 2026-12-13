"""Shared nonblank proposal text."""

from typing import Annotated

from pydantic import StringConstraints

ProposalText = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
