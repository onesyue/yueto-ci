"""Read a shard log on stdin. Print unique pytest node ids or an offline JSON triage report."""

from __future__ import annotations

import argparse
import json
import re
import sys

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_TIMESTAMP = re.compile(r"^(?:[^\t]*\t){0,2}\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")
_NODE = re.compile(r"\b(?:FAILED|ERROR)\s+(tests/.*)")
_GO_TEST = re.compile(r"--- FAIL:\s*(\S*)")
_GO_PACKAGE = re.compile(r"\bFAIL\s+(\S+)")
_GO_LOCATION = re.compile(r"(?<!\S)(\S+\.go:\d+:\d+):")
_HINTS = {
    "pytest_failure": "Rerun the node with pytest -x and inspect its first traceback.",
    "go_test_failed": "Rerun the failing Go test with -run and -v in its package.",
    "go_package_failed": "Inspect the package's first build or test error above FAIL.",
    "go_diagnostic": "Inspect the reported file, line and column in the compiler or lint log.",
    "failures_found": "Review the unique failures and check the workflow conclusion.",
    "incomplete_log": "Recover the complete shard log before relying on the failure list.",
    "no_failures_found": "Check the workflow conclusion. An empty failure list cannot prove success.",
}


def _node_id(payload: str) -> str:
    # Pytest separates the message with " - ", also legal inside parameter ids.
    payload = payload.removesuffix(" -")
    depth = 0
    for index, char in enumerate(payload):
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
        elif not depth and payload.startswith(" - ", index):
            payload = payload[:index]
            break
    node = payload.strip()
    if depth or "\ufffd" in node or node.endswith((":", "/", "...", "…")):
        return ""
    path = node.partition("::")[0]
    if not re.fullmatch(r"tests/[^:]+\.[^:/\s]+", path):
        return ""
    return node


def _records(text: str, repo: str):
    """Yield reason, stable id and legacy display text. Never include assertion tails in ids."""
    for line in text.splitlines():
        payload = _TIMESTAMP.sub("", _ANSI.sub("", line)).strip()
        if match := _NODE.search(payload):
            node = _node_id(match[1])
            yield "pytest_failure", node, node
        elif repo in {"yueboard", "yue-node"}:
            if match := _GO_TEST.search(payload):
                test = "go-test:" + match[1] if match[1] else ""
                yield "go_test_failed", test, test
            elif match := _GO_LOCATION.search(payload):
                yield "go_diagnostic", match[1], payload
            elif match := _GO_PACKAGE.search(payload):
                yield "go_package_failed", match[1], payload


def node_ids(text: str) -> list[str]:
    """Return failing pytest node ids in first-seen order."""
    return failure_ids(text, "yueops")


def failure_ids(text: str, repo: str) -> list[str]:
    """Keep the existing pytest-first ordering and full Go diagnostics for failures.txt."""
    nodes, diagnostics = {}, {}
    for code, _, display in _records(text, repo):
        if display:
            target = nodes if code == "pytest_failure" else diagnostics
            target[display] = None
    return list(nodes | diagnostics)


def failure_summary(text: str, repo: str = "yueops") -> dict:
    """Deduplicate across shards, independent of log order, durations and message text."""
    records = set()
    incomplete = False
    for code, identifier, _ in _records(text, repo):
        if identifier:
            records.add((identifier, code))
        else:
            incomplete = True
    reason = "failures_found" if records else "no_failures_found"
    if incomplete:
        reason = "incomplete_log"
    return {
        "repo": repo,
        "exit_code": 1 if records else (2 if incomplete else 0),
        "reason_code": reason,
        "hint": _HINTS[reason],
        "count": len(records),
        "failures": [
            {"id": identifier, "reason_code": code, "hint": _HINTS[code]}
            for identifier, code in sorted(records)
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", choices=("yueops", "yueboard", "yue-node"), default="yueops")
    parser.add_argument("--json", action="store_true", help="Summarize failures and incomplete records")
    args = parser.parse_args()
    text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    if args.json:
        summary = failure_summary(text, args.repo)
        print(json.dumps(summary, sort_keys=True))
        return summary["exit_code"]
    items = failure_ids(text, args.repo)
    for item in items:
        print(item)
    return 1 if items else 0


if __name__ == "__main__":
    raise SystemExit(main())
