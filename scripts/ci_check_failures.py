"""Print unique failing pytest node ids from a shard log, one per line."""

from __future__ import annotations

import json
import re
import sys

# GitHub log lines can include a job and an empty step before the timestamp.
_PREFIX = re.compile(r"^(?:[^\t]*\t){0,2}\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z\s+")
# A parameter may itself contain " - ". Do not accept an unfinished bracket.
_NODE = re.compile(r"\b(?:FAILED|ERROR)\s+(tests/[^\s\[][^\[]*?(?:\[.*?\])?)(?: -(?: |$)|$)")


def node_ids(text: str) -> list[str]:
    """Return failing node ids in first-seen order."""
    found: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        match = _NODE.search(_PREFIX.sub("", line).rstrip())
        if match is None:
            continue
        node = match.group(1)
        if not node.endswith(("::", "/")) and node not in seen:
            seen.add(node)
            found.append(node)
    return found


def failure_ids(text: str, repo: str) -> list[str]:
    """Summarize known diagnostics; the workflow conclusion remains authoritative."""
    result = node_ids(text)
    if repo in {"yueboard", "yue-node"}:
        for line in text.splitlines():
            payload = _PREFIX.sub("", line).strip()
            match = re.search(r"--- FAIL: (\S+)", payload)
            diagnostic = ""
            if match:
                diagnostic = "go-test:" + match[1]
            elif re.search(r"\bFAIL\s+\S+", payload) or re.search(r"\.go:\d+:\d+:", payload):
                diagnostic = payload
            if diagnostic and diagnostic not in result:
                result.append(diagnostic)
    return result


def main() -> int:
    diagnostic = "--json" in sys.argv[1:]
    if diagnostic and sys.argv[1:] != ["--json"]:
        print(json.dumps({"error": "参数无效", "exit_code": 2}, sort_keys=True))
        return 2
    raw = sys.stdin.buffer.read()
    try:
        text = raw.decode("utf-8")
        invalid_utf8 = False
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
        invalid_utf8 = True
    items = node_ids(text)
    code = 1 if items else 0
    if diagnostic:
        # Node IDs and exception text can both contain credentials.
        print(json.dumps({"exit_code": code, "failure_count": len(items),
                          "invalid_utf8": invalid_utf8, "line_count": len(text.splitlines())},
                         sort_keys=True))
        return code
    for item in items:
        print(item)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
