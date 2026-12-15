"""Optional post-diagnosis export. Leave the committed outcome and CLI exit code intact."""

import sys

from anthill.entrypoints.pipeline import config_enabled


def export_replay(config, db_path, case_id, directory, *, sdk_root=None):
    try:
        if not config_enabled(config, "ANTHILL_TRACE_REPLAY_ENABLED", True):
            return
        from anthill.trace_replay.renderer import export

        path = export(db_path, case_id, directory, sdk_root=sdk_root)
    except Exception as exc:
        print(f"anthill: trace replay export failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return
    print(f"trace_replay={path.resolve()}", file=sys.stderr, flush=True)
