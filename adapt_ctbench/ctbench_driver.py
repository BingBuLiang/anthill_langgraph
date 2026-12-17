"""
Offline CTBench command replay for ADAPT.

The reference simulator supplies command parsing and captured output. No HTTP
server or device connection is started. resolve_result preserves provenance
and failure categories; resolve remains the legacy text-only API.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import importlib.util
import logging
import os
from pathlib import Path
from typing import Literal

logger = logging.getLogger("ctbench_driver")

ReplayStatus = Literal[
    "success", "unknown_device", "empty_command", "permission_denied",
    "cli_error", "missing_capture",
]


def default_data_root() -> Path:
    """Locate the CTBench question data directory without reading credentials."""
    env = os.getenv("CTBENCH_DATA_ROOT")
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    for candidate in (here.parents[1] / "CTBench_question", here.parent / "CTBench_question"):
        if (candidate / "server_clean_c.py").exists():
            return candidate
    raise FileNotFoundError(
        "CTBench question data not found. Set CTBENCH_DATA_ROOT to the directory "
        "that holds q1_full_question_information.json and server_clean_c.py."
    )


def replay_source_paths(data_root=None, server_source=None) -> tuple[Path, Path]:
    """Resolve effective sources, including environment defaults, for cache keys."""
    root = Path(data_root or os.getenv("CTBENCH_DATA_ROOT") or default_data_root()).expanduser().resolve()
    server = Path(server_source or os.getenv("CTBENCH_SERVER_SOURCE") or root / "server_clean_c.py").expanduser().resolve()
    return root, server


@dataclass(frozen=True)
class ReplayResult:
    """One offline lookup. actual_device is the replay target, never live execution."""
    question: str
    requested_device: str
    actual_device: str | None
    requested_command: str
    command: str
    status: ReplayStatus
    raw_output: str
    vendor: str | None = None
    canonical_command: str | None = None
    parser_status: str | None = None
    cache_key: str | None = None
    capture_found: bool = False
    error: str | None = None
    execution_mode: str = "offline_replay"

    @property
    def success(self) -> bool:
        return self.status == "success"

    def to_dict(self) -> dict:
        return {**asdict(self), "success": self.success}


class CTBenchResolver:
    """An isolated, read-only snapshot of one CTBench question and data source."""

    def __init__(self, question: int = 1, data_root=None, server_source=None) -> None:
        self.question = str(int(question))
        self.data_root, self.server_source = replay_source_paths(data_root, server_source)
        if not self.server_source.is_file():
            raise FileNotFoundError(f"CTBench reference server module not found: {self.server_source}")

        spec = importlib.util.spec_from_file_location("ctbench_simulator", self.server_source)
        if spec is None or spec.loader is None:  # pragma: no cover
            raise ImportError(f"Could not load CTBench reference module from {self.server_source}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        module.TXT_FILE_DIRECTORY = str(self.data_root)
        module.COMMAND_CACHE.clear()
        module.QUESTION_DIRS.clear()
        count = module._preload_command_outputs(module.TXT_FILE_DIRECTORY)
        if not count:
            raise RuntimeError(f"No CTBench command captures loaded from {self.data_root}")
        module.QUESTION_DIRS = {key.split("/", 1)[0] for key in module.COMMAND_CACHE}

        self._m = module
        self.vendor_map = dict(module.DEVICE_VENDOR_MAP)
        self.cache: dict[str, str] = dict(module.COMMAND_CACHE)
        self._limits = getattr(module, "_QUESTION_LIMITS_CONFIG", {}) or {}
        prefix = f"{self.question}/"
        self.question_cache = {key: value for key, value in self.cache.items() if key.startswith(prefix)}
        self.devices = sorted({key.split("/")[1] for key in self.question_cache})
        if not self.devices:
            raise ValueError(f"No CTBench command captures for question {self.question}; refusing another question's replay.")
        self.q_dir = self.question

    @property
    def device_list_text(self) -> str:
        return ", ".join(self.devices)

    def vendor(self, device: str) -> str:
        return self.vendor_map.get(device, "huawei")

    def prompt_prefix(self, device: str, vendor: str | None = None) -> str:
        vendor = vendor or self.vendor(device)
        return f"<{device}>" if vendor in ("huawei", "h3c") else f"{device}#"

    def facts(self, device: str) -> dict:
        """Replay availability is not a live reachability measurement."""
        if device not in self.devices:
            return {
                "hostname": device, "requested_device": device, "actual_device": None,
                "execution_mode": "offline_replay", "replay_status": "unknown_device",
                "reachable": False,
                "errors": [f"Unknown CTBench Q{self.question} device: {device}. No fallback device was used."],
            }
        vendor = self.vendor(device)
        return {
            "hostname": device, "requested_device": device, "actual_device": device,
            "execution_mode": "offline_replay", "replay_status": "available",
            "vendor": vendor, "model": "ctbench-replay", "os": vendor,
            "os_version": "V800R023", "serial_number": "CTBENCH", "uptime": 0,
            "interface_list": [], "fqdn": f"{device}.example.com",
            "reachable": True, "errors": [],
        }

    def resolve_result(self, device: str, command: str) -> ReplayResult:
        """Return raw output plus provenance; a missing capture is not device evidence."""
        requested_command = command
        command = command.strip()
        known_device = device in self.devices
        vendor = self.vendor(device) if known_device else None
        common = dict(
            question=self.question, requested_device=device,
            actual_device=device if known_device else None,
            requested_command=requested_command, command=command, vendor=vendor,
        )
        if not known_device:
            error = f"Unknown CTBench Q{self.question} device: {device}. No fallback device was used."
            return ReplayResult(**common, status="unknown_device", raw_output=f"ERROR: {error}", error=error)
        if not command:
            return ReplayResult(**common, status="empty_command", raw_output="ERROR: Empty command.", error="Empty command.")

        no_perm = self._limits.get(f"question_{self.question}", {}).get("no_permission", {})
        if command in no_perm and device in no_perm[command]:
            error = "Error: No permission to perform the operation"
            return ReplayResult(**common, status="permission_denied", raw_output=error, error=error)

        words = command.replace("|", " | ").split()
        tree = self._m.VENDOR_TREES.get(vendor, self._m.COMMAND_TREE_HUAWEI)
        status, error_idx, canonical = self._m.walk_tree(words, tree)
        common.update(parser_status=status, canonical_command=canonical or None)
        if status != "valid":
            output = self._m.generate_cli_error(vendor, device, command, status, error_idx)
            return ReplayResult(**common, status="cli_error", raw_output=output, error=f"CTBench CLI parse failure: {status}.")

        safe_filename = canonical.replace("/", "_").replace("\\", "_").replace("..", "").replace(" ", "_")
        cache_key = f"{self.q_dir}/{device}/{safe_filename}.txt"
        common["cache_key"] = cache_key
        content = self.cache.get(cache_key)
        prompt = self.prompt_prefix(device, vendor)
        if content is None:
            # Preserve compatibility text, but do not treat it as device evidence.
            lower = command.lower()
            if "vpn-instance" in lower or "vrf" in lower:
                body = "Info: The VPN instance does not exist."
            elif "interface" in lower:
                body = "Error: The interface does not exist."
            elif "policy-name" in lower:
                body = "Error: The specified policy does not exist or is inactive."
            else:
                body = "Error: Failed to retrieve data or resource unavailable."
            error = f"Missing CTBench capture: {cache_key}. The raw simulator error is not evidence that a device resource does not exist."
            logger.warning("%s", error)
            return ReplayResult(**common, status="missing_capture", raw_output=f"{prompt} {command}\n{body}", error=error)

        return ReplayResult(**common, status="success", capture_found=True, raw_output=f"{prompt} {command}\n{content}")

    def resolve(self, device: str, command: str) -> str:
        """Compatibility text API. Prefer resolve_result for diagnosis and logging."""
        return self.resolve_result(device, command).raw_output


def split_device(command: str, default_device: str) -> tuple[str, str]:
    """Keep explicit targets, including invalid/empty ones, instead of falling back."""
    if "::" in command:
        head, _, tail = command.partition("::")
        return head.strip(), tail.strip()
    return default_device, command.strip()
