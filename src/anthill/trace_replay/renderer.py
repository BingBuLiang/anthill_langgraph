"""python -m anthill.trace_replay.renderer ARCHIVE OUTPUT.html"""

import argparse
import json
from pathlib import Path

from anthill.infrastructure.export_files import write_atomic

from .analysis import analyze
from .replay import build
from .runtime import build_runtime


def render(root):
    manifest = root / (root.name + ".json")
    result = json.loads(manifest.read_bytes())
    if result["diagnosis_trace"][0]["kind"] == "diagnosis_started":
        return html_report(build(root))
    return html_report(build_runtime(root / "state.sqlite3", result["case_id"], sdk_root=root))


def export(db_path, case_id, directory, *, sdk_root=None):
    data = build_runtime(db_path, case_id, sdk_root=sdk_root)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "trace_replay.html"
    if path.resolve() == db_path.resolve():
        raise ValueError("Replay output cannot replace the database")
    write_atomic(path, html_report(data))
    return path


def html_report(data):
    data["stats"] = analyze(data["events"])
    folder = Path(__file__).with_name("templates")
    html = (folder / "index.html").read_text(encoding="utf8")
    for name in (
        "style.css",
        "context.css",
        "context-data.js",
        "context.js",
        "runtime.js",
        "graphs.js",
        "replay.js",
        "analysis.js",
    ):
        html = html.replace("{{" + name + "}}", (folder / name).read_text(encoding="utf8"))
    return html.replace(
        "{{data}}",
        json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c"),
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    if (
        args.output.suffix.lower() != ".html"
        or args.archive.resolve() in args.output.resolve().parents
    ):
        cli.error("Choose an HTML output outside the source archive")
    write_atomic(args.output, render(args.archive.resolve()))
