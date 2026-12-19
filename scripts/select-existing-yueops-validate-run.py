#!/usr/bin/env python3
"""Decide whether an official validation run already covers (service, SOURCE).

Reads a ``gh run list --json databaseId,displayTitle,conclusion,status``
payload from stdin. Prints ``success <id>``, ``pending <id>``, ``failed <id>``
or ``none``. Defaults ``--service`` to ``yueops`` for CLI compatibility while
supporting ``yueops``, ``yueops-web``, ``checkin-api``, ``yue-bot``,
``yueboard`` and ``yue-node`` (with single Ops services also accepting a
green/pending ``yueops`` group run on the same SHA).

A finished red run means the SHA *has run*: the hourly schedule reports it
and never dispatches the same SHA again (owner t1520u/t1525u: one build per
head). Only a cancelled run (superseded, never a verdict) leaves ``none``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

SHA = re.compile(r"^[0-9a-f]{40}$")
OPS_SINGLE_SERVICES = frozenset({"yueops-web", "checkin-api", "yue-bot"})
SUPPORTED_SERVICES = frozenset({"yueops", *OPS_SINGLE_SERVICES, "yueboard", "yue-node"})
# Finished verdicts that are not success. "cancelled"/"skipped" are not verdicts.
RED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
PENDING = frozenset({"queued", "requested", "pending", "waiting", "in_progress"})
TITLE = re.compile(
    r"^Build & publish images ([a-z0-9-]+) ([0-9a-f]{40})"
    r"(?: \[nonce:[0-9a-f]{32}\])?(?: \[mode:[a-z0-9_-]+\])?$"
)


def _matching_services(service: str) -> tuple[str, ...]:
    if service not in SUPPORTED_SERVICES:
        raise SystemExit(f"unsupported service {service!r}")
    if service in OPS_SINGLE_SERVICES:
        return (service, "yueops")
    return (service,)


def select(source: str, runs: list[dict], *, service: str = "yueops") -> tuple[str, int | None]:
    if SHA.fullmatch(source) is None:
        raise SystemExit("SOURCE must be a 40-hex SHA")
    allowed = set(_matching_services(service))
    pending: list[int] = []
    successes: list[int] = []
    failures: list[int] = []
    for index, row in enumerate(runs):
        if not isinstance(row, dict):
            raise ValueError(f"entry {index} must be an object")
        title = row.get("displayTitle")
        run_id = row.get("databaseId")
        if not isinstance(title, str) or not title or type(run_id) is not int or run_id < 1:
            raise ValueError(f"entry {index} needs a run id and title")
        status = row.get("status")
        conclusion = row.get("conclusion")
        if not isinstance(status, str) or not status:
            raise ValueError(f"entry {index} needs a run status")
        if (conclusion is not None and not isinstance(conclusion, str)) or (status == "completed" and not conclusion):
            raise ValueError(f"entry {index} has an invalid run conclusion")
        match = TITLE.fullmatch(title)
        if match is None or match.group(1) not in allowed or match.group(2) != source:
            continue
        if status in PENDING:
            pending.append(run_id)
        elif status == "completed" and conclusion == "success":
            successes.append(run_id)
        elif status == "completed" and conclusion in RED:
            failures.append(run_id)
    if successes:
        return "success", successes[0]
    if pending:
        return "pending", pending[0]
    if failures:
        return "failed", failures[0]
    return "none", None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--service",
        default=os.environ.get("SERVICE", "yueops") or "yueops",
        help="target service or group (default: yueops)",
    )
    parser.add_argument(
        "--source",
        default=os.environ.get("SOURCE", ""),
        help="exact 40-hex commit SHA (default: $SOURCE)",
    )
    args = parser.parse_args(argv)
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, list):
            raise ValueError("expected a JSON array")
        decision, run_id = select(args.source, payload, service=args.service)
    except ValueError as exc:
        print(f"malformed run list: {exc}", file=sys.stderr)
        return 2
    if run_id is None:
        print("none")
    else:
        print(f"{decision} {run_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
