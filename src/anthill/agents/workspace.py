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


SUMMARY_GUIDANCE = """
按 `observation_summary` 中的设备和命令定位 `observation_id`，用 `read_observation` 回查原文。
`visible_ranges` 和 `delivered_ranges` 分别表示当前可见和此前已交付的完整行范围，省略表示空。索引不能证明已阅读或已验证。
"""

BODY_GUIDANCE = """
`observation_bodies` 只展示观测片段，重叠的 `evidence_refs` 可能覆盖片段之外的行，缺少完整原文时用 `read_evidence` 补读。
"""

GUIDANCE = """
## Diagnostic Workspace
You have an independent filesystem workspace.
Bash starts in /workspace/observations, the authorized read-only DEVICE/FILE.txt captures.
Inventory, selected topology and skills are read-only sibling directories.
Search across devices as leads warrant.
Use grep, rg, find, diff, awk, sed or Python.
In Bash purpose, explain what this check could change and what remains unclear on a repeat read.
For targeted excerpts, use `cat -n DEVICE/FILE.txt | sed -n '10,20p'` to keep original line numbers.
Numbering after slicing restarts at 1 and can misidentify the source lines.
Use read_cli for missing or fresh state and list_commands when unsure of the command.
Availability, successful commands and empty searches alone prove neither coverage nor absence.
Filtered and derived output is not evidence.
Use record_evidence with observation_id or a path relative to observations, without ./, and original 1-based inclusive line_ranges.
For example, {"path":"DEVICE/FILE.txt","line_ranges":[[10,20],[35,40]]} registers two separate excerpts.
For changing captures, supply the snapshot_id from Bash and reread the source after a snapshot conflict.
To check a missing span, call read_evidence with {"evidence_id":"E3"} for the relevant ID and inspect the full text before citing it.
Recheck truncated results.
Use your private writable /workspace/work for optional notes, scripts and intermediate results.
Files persist across turns, requests and suspension of this instance.
No prescribed structure or note-taking is required.
Private files cannot be registered as original evidence.
Share findings via Anthill tools and protocols.
"""
