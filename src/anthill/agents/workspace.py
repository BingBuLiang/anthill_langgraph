"""Opt-in experiment settings frozen before model and role construction."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class WorkspaceConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    workspace_enabled: bool = False
    bash_enabled: bool = False
    workspace_scope: Literal["authorized_snapshot", "collected"] = "authorized_snapshot"
    observation_body_projection: bool = True
    observation_summary_projection: bool = True
    bash_executor: Literal["dsh"] = "dsh"
    bash_isolation: Literal["docker"] = "docker"
    bash_timeout_seconds: int = Field(default=30, ge=1, le=120)
    legacy_search_tools_enabled: bool = True

    @model_validator(mode="after")
    def compatible(self):
        if self.bash_enabled and not self.workspace_enabled:
            raise ValueError("Bash requires an enabled Workspace")
        return self

    @classmethod
    def load(cls, env):
        data = {
            field: env[key]
            for field in cls.model_fields
            if (key := "ANTHILL_" + field.upper()) in env
        }
        if cls.model_validate(data).workspace_enabled:
            data.setdefault("observation_body_projection", False)
            data.setdefault("observation_summary_projection", False)
        return cls.model_validate(data)


GUIDANCE = """
## Diagnostic Workspace
You have an independent filesystem workspace.
Bash starts in /workspace/observations, the authorized read-only DEVICE/FILE.txt captures.
Inventory, selected topology and skills are read-only sibling directories.
Search across devices as leads warrant.
Use grep, rg, find, diff, awk, sed or Python.
For targeted excerpts, use `cat -n DEVICE/FILE.txt | sed -n '10,20p'` to keep original line numbers.
Numbering after slicing restarts at 1 and can misidentify the source lines.
Use read_cli for missing or fresh state.
Availability, successful commands and empty searches alone prove neither coverage nor absence.
Filtered and derived output is not evidence.
Use record_evidence with observation_id or path relative to observations and original line_ranges.
For changing materials supply the snapshot_id from bash.
If coverage is missing, use read_evidence for the listed IDs and retry after receiving the text.
Recheck truncated results.
Use your private writable /workspace/work for optional notes, scripts and intermediate results.
Files persist across turns, requests and suspension of this instance.
No prescribed structure or note-taking is required.
Private files cannot be registered as original evidence.
Share findings via Anthill tools and protocols.
"""
