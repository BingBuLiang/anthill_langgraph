"""Run from the project root with the package installed or PYTHONPATH=src."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from anthill.knowledge.paper_kb import legacy_terms, open_index

from .release import build, verify

_REPO = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m scripts.paper_kb")
    tasks = parser.add_subparsers(dest="action", required=True)
    for command in ("build", "verify"):
        sub = tasks.add_parser(command)
        sub.add_argument("--source", type=Path, required=True)
        sub.add_argument("--shards", type=Path, required=True)
        if command == "verify":
            sub.add_argument("--cards", type=Path, required=True)
            sub.add_argument("--manifest", type=Path, required=True)
        else:
            sub.add_argument("--output", type=Path, required=True)
    query = tasks.add_parser("search")
    query.add_argument("--mode", choices=("fulltext", "card"), required=True)
    query.add_argument("--index", type=Path, required=True)
    query.add_argument("--manifest", type=Path, required=True)
    query.add_argument("--text", required=True)
    query.add_argument("--limit", type=int, default=2)
    args = parser.parse_args()
    if args.action == "search":
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        key = "anthill_papers.sqlite3" if args.mode == "fulltext" else "cards.sqlite3"
        with open_index(args.mode, args.index, manifest["assets"][key]) as index:
            hits = index.search(legacy_terms(args.text), limit=args.limit)
            result = [asdict(hit) for hit in hits]
    else:
        files = sorted(args.shards.glob("*.jsonl"))
        if args.action == "build":
            if args.output.resolve().is_relative_to(_REPO):
                parser.error("index files must stay outside the Git checkout")
            result = build(args.source, files, args.output)
        else:
            manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
            result = verify(args.source, files, args.cards, manifest)
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
