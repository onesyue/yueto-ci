"""Report-only interop matrix CLI.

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
from urllib.request import urlopen

from native_node_contract.diagnostics import Diagnostics, argument_parser

from client_matrix.catalog import CLIENTS, is_commit_ref, validate_catalog
from client_matrix.explain import explain
from client_matrix.live import FetchError, LiveDialer, resolve_client
from client_matrix.material import generate_material
from client_matrix.runner import (
    build_report,
    client_records,
    execute,
    plans,
    strict_exit,
    write_report,
)


def main(argv: list[str] | None = None) -> int:
    parser = argument_parser(argv, prog="client_matrix")
    parser.add_argument("--json", action="store_true", help="print a diagnostic summary")
    commands = parser.add_subparsers(dest="command", required=True)
    catalog = commands.add_parser("catalog")
    offline = commands.add_parser("explain", help="check a saved catalog or matrix report offline")
    offline.add_argument("path", type=Path)
    offline.add_argument("--yue-node-ref", help="also verify the report's node commit")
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
    for command in (catalog, offline, fetch, run):
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                             help="print a diagnostic summary")
    args = parser.parse_args(argv)
    check = Diagnostics(args.command)
    try:
        validate_catalog(CLIENTS)
        if args.command == "catalog":
            if not args.json:
                print(json.dumps(client_records(include_asset=False), indent=2))
                return 0
            cells = plans()
            check.summary = {"clients": len(CLIENTS), "total": len(cells),
                             "supported": sum(cell.supported for cell in cells)}
        elif args.command == "explain":
            explain(args.path, args.yue_node_ref, check)
        elif args.command == "fetch":
            clients = _resolve_all(Path(args.cache), _source_map(args.source_client))
            check.summary["clients"] = len(clients)
        else:
            return _run(args, check)
    except (FetchError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        if not args.json:
            print(str(exc), file=sys.stderr)
            return 2
        reason = type(exc).__name__ if isinstance(exc, (OSError, subprocess.SubprocessError)) else str(exc)
        check.add("$", reason)
        return check.emit(True, 2)
    return check.emit(args.json)


def _run(args: argparse.Namespace, check: Diagnostics) -> int:
    if args.report_only == args.strict:
        raise ValueError("choose exactly one of --report-only or --strict")
    if not is_commit_ref(args.yue_node_ref):
        raise ValueError("yue-node ref must be 40 lowercase hex characters")
    node_bins = {"hy2": Path(args.node_hy2), "vless": Path(args.node_vless)}
    for path in node_bins.values():
        if not path.is_file():
            raise ValueError("missing node binary")
    cache = Path(args.cache)
    sources = _source_map(args.source_client)
    client_bins = _resolve_all(cache, sources)
    dialer = LiveDialer(
        node_bins=node_bins,
        client_bins=client_bins,
        material=generate_material(),
        work=cache / "work",
    )
    try:
        results = execute(plans(), dialer.dial)
    finally:
        dialer.close()
    report = build_report(args.yue_node_ref, args.report_only, results)
    try:
        write_report(Path(args.output), report)
    except OSError as exc:
        if not args.json:
            print(f"report write failed: {exc}", file=sys.stderr)
        check.add("output", "report write failed")
        return check.emit(args.json, 2)
    check.summary = {**report["summary"], "yue_node_ref": args.yue_node_ref,
                     "report_only": args.report_only}
    return check.emit(args.json, 0 if args.report_only else strict_exit(results))


def _resolve_all(cache: Path, sources: dict[str, str]) -> dict[str, Path]:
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
        client_id, separator, path = item.partition("=")
        if separator != "=" or not client_id.strip() or not path.strip():
            raise ValueError("source client must be client=path")
        if client_id in found:
            raise ValueError("duplicate source client")
        found[client_id] = path
    return found


if __name__ == "__main__":
    sys.exit(main())
