"""Report-only interop matrix CLI.

Use 'validate --json' for counts or 'plan --json' for every offline cell.
JSON summaries go to stdout and
command errors to stderr. The report files retain per-cell diagnostics.

`run --report-only` writes the matrix and exits 0 when the report is written.
Pin mismatches, missing binaries, and a report that cannot be written exit non-zero.
`--strict` is for tests; a failing cell exits non-zero and an unsupported cell does not.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import NoReturn
from urllib.request import urlopen

from client_matrix.catalog import (
    CLIENTS,
    CLIENTS_BY_ID,
    is_commit_ref,
    validate_catalog,
)
from client_matrix.configs import validate_config_dir
from client_matrix.live import FetchError, LiveDialer, resolve_client
from client_matrix.material import generate_material
from client_matrix.runner import (
    build_plan,
    build_report,
    execute,
    plan_summary,
    plans,
    strict_exit,
    write_report,
)


class _JsonParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse messages can include arbitrary argument values.
        self.exit(2, json.dumps({"error": "invalid command arguments", "exit_code": 2}) + "\n")


class _SourceError(ValueError):
    """Source argument error safe to present without echoing paths."""


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--json"]:
        argv = ["plan", "--json"]
    parser_type = _JsonParser if "--json" in argv else argparse.ArgumentParser
    parser = parser_type(prog="client_matrix")
    commands = parser.add_subparsers(dest="command", required=True)
    catalog = commands.add_parser("catalog")
    validate = commands.add_parser("validate", help="validate matrix pins and protocols offline")
    plan = commands.add_parser("plan", help="show the offline matrix without downloading or dialing")
    fetch = commands.add_parser("fetch")
    fetch.add_argument("--cache", required=True)
    fetch.add_argument("--source-client", action="append", default=[])
    run = commands.add_parser("run")
    run.add_argument("--report-only", action="store_true")
    run.add_argument("--strict", action="store_true")
    run.add_argument("--yue-node-ref", required=True)
    run.add_argument("--node-hy2", required=True)
    run.add_argument("--node-vless", required=True)
    run.add_argument("--source-client", action="append", default=[])
    run.add_argument("--cache", required=True)
    run.add_argument("--output", required=True)
    for command in (parser, catalog, validate, plan, fetch, run):
        command.add_argument(
            "--json",
            action="store_true",
            default=False if command is parser else argparse.SUPPRESS,
            help="emit a JSON plan or diagnostic summary",
        )
    args = parser.parse_args(argv)
    try:
        validate_catalog(CLIENTS)
    except ValueError as exc:
        return _error(args, str(exc))
    if args.command == "validate":
        summary = plan_summary(plans())
        if args.json:
            _summary(args, 0, summary=summary)
        else:
            print(f"matrix verified: {summary['supported']} of {summary['total']} cells supported")
        return 0
    if args.command in ("catalog", "plan"):
        return _catalog(args)
    if not args.cache.strip() or any(c in args.cache for c in "\0\r\n"):
        return _error(args, "invalid cache path")
    try:
        if args.command == "run":
            return _run(args)
        resolved = _resolve_all(Path(args.cache), _source_map(args.source_client))
        if args.json:
            _summary(args, 0, clients=list(resolved), summary={"total": len(resolved)})
        return 0
    except (FetchError, _SourceError) as exc:
        return _error(args, str(exc))
    except subprocess.TimeoutExpired:
        return _error(args, "matrix subprocess timed out")
    except (OSError, subprocess.CalledProcessError, ValueError):
        return _error(args, "matrix command failed, check paths, inputs and binaries")


def _error(args: argparse.Namespace, message: str) -> int:
    if args.json:
        message = json.dumps(
            {"command": args.command, "error": message, "exit_code": 2}, sort_keys=True
        )
    print(message, file=sys.stderr)
    return 2


def _summary(args: argparse.Namespace, code: int, **fields: object) -> None:
    print(json.dumps({"command": args.command, "exit_code": code, **fields}, sort_keys=True))


def _catalog(args: argparse.Namespace) -> int:
    if args.command == "plan":
        cells = plans()
        if args.json:
            _summary(args, 0, **build_plan(cells))
        else:
            for cell in cells:
                status = "supported" if cell.supported else "unsupported"
                print(cell.client_id, cell.protocol, status)
        return 0
    pins = [
        {
            "client_id": pin.client_id,
            "version": pin.version,
            "repository": pin.repository,
            "commit": pin.commit,
            "sha256": pin.sha256,
            "archive": pin.archive,
        }
        for pin in CLIENTS
    ]
    if args.json:
        _summary(args, 0, clients=pins, **build_plan(plans()))
    else:
        json.dump(pins, sys.stdout, indent=2)
        sys.stdout.write("\n")
    return 0


def _run(args: argparse.Namespace) -> int:
    if args.report_only == args.strict:
        return _error(args, "choose exactly one of --report-only or --strict")
    if not is_commit_ref(args.yue_node_ref):
        return _error(args, "yue-node ref must be 40 lowercase hex characters")
    node_bins = {"hy2": Path(args.node_hy2), "vless": Path(args.node_vless)}
    for path in node_bins.values():
        if not path.is_file():
            return _error(args, "missing node binary")
    output = Path(args.output)
    if not output.name.strip() or output.name == ".." or any(c in args.output for c in "\0\r\n"):
        return _error(args, "invalid report path")
    cache = Path(args.cache)
    work = cache / "work"
    cells = plans()
    try:
        for group in sorted({cell.group for cell in cells}):
            validate_config_dir((work / group / "state").as_posix())
    except ValueError as exc:
        return _error(args, str(exc))
    client_bins = _resolve_all(cache, _source_map(args.source_client))
    try:
        material = generate_material()
    except RuntimeError as exc:
        return _error(args, str(exc))
    dialer = LiveDialer(
        node_bins=node_bins,
        client_bins=client_bins,
        material=material,
        work=work,
    )
    try:
        results = execute(cells, dialer.dial)
    finally:
        dialer.close()
    report = build_report(args.yue_node_ref, args.report_only, results)
    try:
        write_report(output, report)
    except OSError as exc:
        return _error(args, "report write failed" if args.json else f"report write failed: {exc}")
    code = 0 if args.report_only else strict_exit(results)
    if args.json:
        _summary(
            args,
            code,
            yue_node_ref=args.yue_node_ref,
            report_only=args.report_only,
            summary=report["summary"],
        )
    return code


def _resolve_all(cache: Path, sources: dict[str, str]) -> dict[str, Path]:
    # Reject missing source builds before downloading the first release.
    for pin in CLIENTS:
        if pin.source_built and not Path(sources.get(pin.client_id, "")).is_file():
            raise FetchError(f"missing source build for {pin.client_id}")
    resolved: dict[str, Path] = {}
    for pin in CLIENTS:
        resolved[pin.client_id] = resolve_client(
            pin.client_id,
            cache,
            sources.get(pin.client_id, ""),
            urlopen,
        )
    return resolved


def _source_map(items: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for item in items:
        if not isinstance(item, str):
            raise _SourceError("source client must be client=path")
        client_id, separator, path = item.partition("=")
        if separator != "=" or not client_id or not path.strip() or any(c in path for c in "\0\r\n"):
            raise _SourceError("source client must be client=path")
        if client_id not in CLIENTS_BY_ID or not CLIENTS_BY_ID[client_id].source_built:
            raise _SourceError("unknown or non-source client")
        if client_id in found:
            raise _SourceError("duplicate source client")
        found[client_id] = path
    return found


if __name__ == "__main__":
    sys.exit(main())
