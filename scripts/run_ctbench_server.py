"""Launch the supplied simulator with an explicit question-data root."""
import argparse
import importlib.util
from pathlib import Path


def load_server(source: Path, data_root: Path):
    spec = importlib.util.spec_from_file_location("ctbench_simulator", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.TXT_FILE_DIRECTORY = str(data_root.resolve())
    module.COMMAND_CACHE.clear()
    module.QUESTION_DIRS.clear()
    count = module._preload_command_outputs(module.TXT_FILE_DIRECTORY)
    if not count:
        raise ValueError("No CTBench command captures loaded")
    module.QUESTION_DIRS = {key.split("/", 1)[0] for key in module.COMMAND_CACHE}
    return module


def main():
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=root / "CTBench_question")
    parser.add_argument("--source", type=Path, default=root / "CTBench_question/server_clean_c.py")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8030)
    args = parser.parse_args()
    module = load_server(args.source, args.data_root)
    print(f"Loaded {len(module.COMMAND_CACHE)} captures; questions={sorted(module.QUESTION_DIRS)}")
    print(f"CTBench server: http://{args.host}:{args.port}")
    module.app.run(host=args.host, port=args.port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
