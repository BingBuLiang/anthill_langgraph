"""JSON encoding and atomic file replacement for operator exports."""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def serialize(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def write_atomic(path, contents):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(contents)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
