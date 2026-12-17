"""Two-phase, bounded static replay driver. Use offline dry and independent review first."""

import argparse
import asyncio
import hashlib
import ipaddress
import json
import os
import runpy
import socket
import sys
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar, copy_context
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from .receipts import MODES, QUESTIONS, append, create, freeze, public_pin, read, reserve, sha
from .wire import MODEL, PROVIDER, Rejected, SendGate

_REPO = Path(__file__).resolve().parents[2]
_PROG = _REPO / "scripts/run_ctbench_indexed.py"
_TRANSPORT = ContextVar("approved_httpx_dispatch", default=False)
_PROXY = ContextVar("approved_local_proxy", default=None)
_LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128")
)


def _local_proxy() -> tuple[str, int]:
    """Explicitly opt into a single existing local HTTP CONNECT proxy."""
    values = {os.environ[k] for k in ("https_proxy", "HTTPS_PROXY") if os.environ.get(k)}
    if len(values) != 1:
        raise ValueError("one unambiguous local HTTPS proxy is required")
    try:
        url = urlsplit(values.pop())
        host = ipaddress.ip_address(url.hostname or "")
        port = url.port
        if (
            url.scheme != "http"
            or url.username is not None
            or url.password is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
            or not port
            or not any(host in net for net in _LOCAL_NETWORKS)
        ):
            raise ValueError
    except ValueError:
        raise ValueError("proxy must be an unauthenticated local HTTP endpoint") from None
    return str(host), port


def _allowed_socket(address) -> bool:
    if not isinstance(address, tuple) or len(address) < 2:
        return False
    proxy = _PROXY.get()
    return address[1] == 443 if proxy is None else address[:2] == proxy


class DryStop(BaseException):
    """Unwind before the first socket call, without being retried by the SDK."""


def _approved_dns(host, port) -> bool:
    proxy = _PROXY.get()
    name, number = proxy or (PROVIDER, 443)
    return host in (name, name.encode()) and port in (number, str(number), str(number).encode())


def _socket_audit(event: str, args: tuple) -> None:
    if event in {"socket.connect", "socket.connect_ex", "socket.getaddrinfo"}:
        if not _TRANSPORT.get():
            raise Rejected("UNAUTHORIZED_NETWORK")
        if event == "socket.getaddrinfo":
            if len(args) < 2 or not _approved_dns(args[0], args[1]):
                raise Rejected("UNAUTHORIZED_DNS")
        elif len(args) != 2 or not _allowed_socket(args[1]):
            raise Rejected("UNAUTHORIZED_CONNECT_PORT")


@contextmanager
def _resolver_context():
    # asyncio offloads socket.getaddrinfo via run_in_executor, which drops ContextVars.
    # Copy this request's context only into a single, already validated DNS job.
    original = asyncio.BaseEventLoop.getaddrinfo

    async def resolve(loop, host, port, *, family=0, type=0, proto=0, flags=0):
        if not _TRANSPORT.get() or not _approved_dns(host, port):
            raise Rejected("UNAUTHORIZED_DNS")
        return await loop.run_in_executor(
            None,
            copy_context().run,
            socket.getaddrinfo,
            host,
            port,
            family,
            type,
            proto,
            flags,
        )

    asyncio.BaseEventLoop.getaddrinfo = resolve
    try:
        yield
    finally:
        asyncio.BaseEventLoop.getaddrinfo = original


def _failure_code(error: BaseException) -> str:
    codes = {"UNAUTHORIZED_NETWORK", "UNAUTHORIZED_DNS", "UNAUTHORIZED_CONNECT_PORT"}
    if isinstance(error, Rejected) and str(error) in codes:
        return str(error)
    return type(error).__name__


def _environment(dotenv: Path, dry: bool, proxy: tuple[str, int] | None = None) -> str:
    from dotenv import dotenv_values

    settings = dotenv_values(dotenv)
    secret = os.environ.get("OPENAI_API_KEY") or settings.get("OPENAI_API_KEY")
    # Send only the approved provider's key; never render it in any receipt.
    url = urlsplit(os.environ.get("OPENAI_BASE_URL") or settings.get("OPENAI_BASE_URL") or "")
    if not secret or (
        url.scheme != "https"
        or url.hostname != PROVIDER
        or url.port not in {None, 443}
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or url.path not in {"", "/", "/v1", "/v1/"}
    ):
        raise ValueError("configured provider is not the approved authenticated endpoint")
    for name in os.environ.keys() & {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    }:
        del os.environ[name]
    if proxy is not None:
        host, port = proxy
        authority = f"[{host}]" if ":" in host else host
        os.environ["https_proxy"] = f"http://{authority}:{port}"
    key = "offline-dry-run-not-a-provider-credential" if dry else secret
    os.environ.update(
        OPENAI_API_KEY=key,
        OPENAI_BASE_URL=f"https://{PROVIDER}/v1",
        ANTHILL_DEEPSEEK_THINKING="false",
        ANTHILL_DIAGNOSE="true",
        ANTHILL_PAPER_PREFETCH="off",
        TRACE_ACTION_TAGS="false",
    )
    return key


@contextmanager
def _intercept(gate: SendGate, dry: bool):
    import httpx
    from openai import _base_client

    clients = {httpx.AsyncClient, getattr(_base_client, "httpx2", httpx).AsyncClient}
    originals = [(cls, cls.send) for cls in clients]

    def hook(original):
        async def checked(client, request, *args, **kwargs):
            if request.headers.get("authorization") != "Bearer " + gate.secret:
                gate.halted = True
                gate.log({"blocked": "UNAPPROVED_AUTH"})
                raise Rejected("UNAPPROVED_AUTH")
            dispatch = gate.check(request.method, str(request.url), request.content)
            if dry:
                raise DryStop()
            token = _TRANSPORT.set(True)
            try:
                kwargs["follow_redirects"] = False
                response = await original(client, request, *args, **kwargs)
            except BaseException as exc:
                gate.outcome(dispatch, status=None, failure=_failure_code(exc))
                raise
            finally:
                _TRANSPORT.reset(token)
            gate.outcome(dispatch, status=response.status_code)
            if gate.halted:
                raise Rejected("UNSUCCESSFUL_PROVIDER_RESPONSE")
            return response

        return checked

    with ExitStack() as stack:
        stack.enter_context(_resolver_context())
        for cls, send in originals:
            stack.callback(setattr, cls, "send", send)
            cls.send = hook(send)
        yield


def _paper_plans(args):
    if args.phase == "batch1":
        if any(
            value is not None
            for value in (
                args.paper_release_manifest,
                args.fulltext_index,
                args.fulltext_notes,
                args.card_index,
                args.card_notes,
            )
        ):
            raise ValueError("batch one does not read paper assets")
        return {}, {}
    from anthill.ctbench.indexed_replay import load_indexed_case
    from anthill.knowledge.paper_kb.delivery import load_paper_plan

    baseline = args.campaign / "batch1.json"
    b1_pin = sha(baseline)
    receipts = {}
    cases = {}
    for q in QUESTIONS:
        path = args.campaign / f"batch1-off-{q}"
        started = read(path / "started.json")
        if started != {"question": q, "mode": "off", "lock_sha256": b1_pin}:
            raise ValueError("batch one receipt does not match the baseline lock")
        terminal = path / "ended.json"
        if not read(terminal).get("status"):
            raise ValueError("batch one terminal receipt required")
        receipts[str(q)] = sha(terminal)
        case, _, _ = load_indexed_case(args.public_index, "RCA", q)
        cases[q] = case.public_payload()["question"]
    manifest = args.paper_release_manifest
    files = {
        "fulltext": (args.fulltext_index, args.fulltext_notes),
        "card": (args.card_index, args.card_notes),
    }
    if manifest is None or any(path is None for pair in files.values() for path in pair):
        raise ValueError("both repository-independent index/note pairs are required")
    if manifest.resolve() != (_REPO / "docs/paper_kb/snapshot_06.json").resolve():
        raise ValueError("phase two requires the review-pinned project release manifest")
    for path in (p for pair in files.values() for p in pair):
        if path.is_symlink() or not path.is_file() or path.resolve().is_relative_to(_REPO):
            raise ValueError("paper assets must be regular external files")
    plans = {
        (mode, q): load_paper_plan(mode, index, notes, manifest, cases[q])
        for mode, (index, notes) in files.items()
        for q in QUESTIONS
    }
    return {
        "baseline_lock_sha256": b1_pin,
        "baseline_terminal_sha256": receipts,
        "release_manifest_sha256": sha(manifest),
        "retrieval": {f"{mode}-{q}": plan.receipt() for (mode, q), plan in plans.items()},
    }, plans


def _run_native(args, run_dir: Path) -> None:
    from anthill.ctbench.indexed_replay import checked_transport

    # No raw-output test flags or alternate service endpoints may be passed through.
    original = sys.argv
    sys.argv = [
        str(_PROG),
        "--public-index",
        str(args.public_index),
        "--question",
        str(args.question),
        "--model",
        MODEL,
        "--run-dir",
        str(run_dir),
        "--dotenv",
        str(args.dotenv),
        "--paper-mode",
        args.mode,
    ]
    if args.mode != "off":
        name = args.mode + "_"
        sys.argv.extend(
            [
                "--paper-release-manifest",
                str(args.paper_release_manifest),
                "--paper-index",
                str(getattr(args, name + "index")),
                "--paper-notes",
                str(getattr(args, name + "notes")),
            ]
        )
    if args.action != "dry":
        sys.argv.append("--archive-sdk")
    try:
        with checked_transport():
            runpy.run_path(str(_PROG), run_name="__main__")
    finally:
        sys.argv = original


def _check_archive(run_dir: Path, wire: Path) -> dict:
    dispatches = (
        [json.loads(line) for line in wire.read_text().splitlines()] if wire.exists() else []
    )
    requests = [row for row in dispatches if "sha256" in row]
    results = [row for row in dispatches if "http" in row]
    mismatches = total_raw = guided = 0
    for row in requests:
        archive = run_dir / "sdk" / f"{row['dispatch']:04d}-request.json"
        if not archive.is_file():
            mismatches += 1
            continue
        record = read(archive)
        components = record.get("components", {})
        raw = components.get("wire_raw_window_bytes")
        if "wire_raw_window_bytes" not in components and not (
            {"native_tool_results", "task_bytes"} & components.keys()
        ):
            raw = components.get("raw_window_bytes")
        if (record.get("body_sha256"), record.get("body_bytes")) != (row["sha256"], row["bytes"]):
            mismatches += 1
        if type(raw) is not int or raw != 0:
            mismatches += 1
            total_raw += raw if type(raw) is int else 0
        guided += bool(row.get("guidance"))
    return {
        "requests_verified": len(requests)
        - sum(
            not (run_dir / "sdk" / f"{x['dispatch']:04d}-request.json").is_file() for x in requests
        ),
        "http_200": sum(row["http"] == 200 for row in results),
        "guided": guided,
        "raw_window_bytes": total_raw,
        "archive_check_pass": bool(requests) and not mismatches,
        "guard_blocks": sum("blocked" in x for x in dispatches),
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m scripts.ctbench_eval")
    parser.add_argument("action", choices=("freeze", "dry", "run"))
    parser.add_argument("--phase", choices=MODES, required=True)
    parser.add_argument("--campaign", type=Path, required=True)
    parser.add_argument("--public-index", type=Path, required=True)
    parser.add_argument("--dotenv", type=Path, required=True)
    parser.add_argument("--mode", choices=("off", "fulltext", "card"), default="off")
    parser.add_argument("--question", type=int, choices=QUESTIONS)
    parser.add_argument(
        "--local-proxy",
        action="store_true",
        help="Use one explicit local HTTP CONNECT route from HTTPS_PROXY (separate lock).",
    )
    parser.add_argument("--paper-release-manifest", type=Path)
    for mode in MODES["batch2"]:
        parser.add_argument(f"--{mode}-index", type=Path)
        parser.add_argument(f"--{mode}-notes", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    sys.addaudithook(_socket_audit)
    args.campaign = args.campaign.resolve()
    if args.campaign.is_relative_to(_REPO) or not args.campaign.parent.is_dir():
        parser.error("use a private campaign directory outside the repository")
    proxy = _local_proxy() if args.local_proxy else None
    _PROXY.set(proxy)
    lock_name = f"{args.phase}-local-proxy" if proxy else args.phase
    frozen = args.campaign / f"{lock_name}.json"
    if args.action != "freeze" and (
        args.question not in QUESTIONS or args.mode not in MODES[args.phase]
    ):
        parser.error("unapproved run slot")
    assets, plans = _paper_plans(args)
    snapshot = freeze(_REPO, args.public_index, args.phase, assets, args.dotenv)
    if proxy is not None:
        snapshot["network_route"] = {
            "kind": "local_http_connect",
            "endpoint_sha256": hashlib.sha256(json.dumps(proxy).encode()).hexdigest(),
        }
    if args.action == "freeze":
        args.campaign.mkdir(mode=0o700, exist_ok=True)
        create(frozen, snapshot)
        print(json.dumps({"phase": args.phase, "lock_sha256": sha(frozen)}))
        return
    if (
        args.question not in QUESTIONS
        or args.mode not in MODES[args.phase]
        or snapshot != read(frozen)
    ):
        parser.error("missing configured slot or frozen input drift")
    secret = _environment(args.dotenv, dry=args.action == "dry", proxy=proxy)
    guidance = None
    if plan := plans.get((args.mode, args.question)):
        from .guidance import require_reviewed

        guidance = require_reviewed(plan)
    if args.action == "dry":
        recorded = []
        gate = SendGate(recorded.append, secret, guidance)
        with TemporaryDirectory(prefix="anthill-ctbench-dry-") as folder:
            try:
                with _intercept(gate, dry=True):
                    _run_native(args, Path(folder) / "offline")
            except DryStop:
                pass
        if gate.used != 1 or gate.halted:
            raise RuntimeError("dry run did not reach verified pre-dispatch")
        print(
            json.dumps(
                {
                    "question": args.question,
                    "mode": args.mode,
                    "lock_sha256": sha(frozen),
                    "pre_dispatch": recorded[0],
                    "external_requests": 0,
                }
            )
        )
        return
    approval = read(args.campaign / f"{lock_name}-offline-audit.json")
    if (
        approval.get("approved_lock_sha256") != sha(frozen)
        or sorted(approval.get("verified_pre_dispatch", []))
        != [f"{mode}-{q}" for mode in sorted(MODES[args.phase]) for q in QUESTIONS]
        or not approval.get("projection_review")
        or public_pin(args.public_index, args.question) != snapshot["replay"][str(args.question)]
    ):
        raise RuntimeError("independent dry/projection audit missing or mismatched")
    directory = reserve(args.campaign, args.phase, args.mode, args.question)
    wire = directory / "wire.jsonl"
    gate = SendGate(lambda row: append(wire, row), secret, guidance)
    create(
        directory / "started.json",
        {"question": args.question, "mode": args.mode, "lock_sha256": sha(frozen)},
    )
    exit_code = 1
    try:
        with _intercept(gate, dry=False):
            _run_native(args, directory / "run")
        exit_code = 0
    except SystemExit as exc:
        exit_code = exc.code
    finally:
        run_dir = directory / "run"
        result = run_dir / "run.json"
        terminal = {"dispatches": gate.used, "exit_code": exit_code, "status": "NO_RESULT"}
        if result.is_file():
            saved = read(result)
            terminal.update(
                status=saved.get("status"),
                result_sha256=sha(result),
                decision=saved.get("diagnostic_decision"),
                stop=(saved.get("termination") or {}).get("stop_code"),
            )
        terminal.update(_check_archive(run_dir, wire))
        create(directory / "ended.json", terminal)
        print(json.dumps(terminal, sort_keys=True))


if __name__ == "__main__":
    main()
