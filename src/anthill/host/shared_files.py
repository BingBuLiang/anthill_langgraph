"""Read-only Host publications shared between serialized DSH actions."""

import json
from html import escape


def records_json(data):
    """Keep each record and its references on one grep-friendly line."""
    compact = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode

    def render(value):
        if isinstance(value, list) and value:
            return "[\n" + ",\n".join(map(compact, value)) + "\n]"
        if isinstance(value, dict) and any(isinstance(v, (dict, list)) for v in value.values()):
            fields = (compact(key) + ":" + render(item) for key, item in value.items())
            return "{\n" + ",\n".join(fields) + "\n}"
        return compact(value)

    return render(data).encode()


def table_line(values):
    cells = [
        escape(str(v)).replace("|", "&#124;").replace("\n", " ").replace("\r", " ") for v in values
    ]
    return "| " + " | ".join(cells) + " |"


def observation_paths(workspace):
    paths = {
        (row.device, row.command, row.outputs[0].digest): (path, row.observation_id)
        for path, row in workspace.files.items()
    }

    def lookup(row, digest):
        path, current = paths.get((row.device, row.command, digest), (None, None))
        if workspace.static or current == row.observation_id:
            return path
        return None

    return lookup


class SharedFiles:
    def __init__(self, root):
        self.root = root
        root.mkdir()
        self.mounts = set()
        self.published = set()

    def attach(self, folder):
        if folder in self.mounts:
            return
        folder.mkdir(exist_ok=True)
        for path in self.published:
            (folder / path.name).hardlink_to(path)
        self.mounts.add(folder)

    def write_json(self, name, data):
        self.publish(f"{name}.json", records_json(data))

    def publish(self, filename, body):
        path = self.root / filename
        if path.exists() and path.read_bytes() == body:
            return
        pending = self.root / ".pending"
        pending.write_bytes(body)
        pending.chmod(0o444)
        pending.replace(path)
        self.published.add(path)
        for folder in self.mounts:
            link = folder / ".pending"
            link.hardlink_to(path)
            link.replace(folder / path.name)
