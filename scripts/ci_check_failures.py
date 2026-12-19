"""Print unique failing pytest node ids from a shard log, one per line."""

from __future__ import annotations

import hashlib
import re
import sys

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_TIMESTAMP = re.compile(r"^(?:[^\n]*\t)?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z\s+")
# Pytest parameters can themselves contain " - ". Only split after the closing bracket.
_NODE = re.compile(r"^(?:FAILED|ERROR)\s+(tests/(?!\s)[^\[]+?(?:\[.*?\])?)(?: -\s*(.*))?$")
_SENSITIVE = re.compile(
    r"""@|://|(?:token|secret|password|authorization|bearer|api[_-]?key)["']?\s*[:= ]|"""
    r"\b(?:gh[pousr]_|github_pat_|glpat-|xox[bpars]-|sk-)[\w-]{8,}|"
    r"(?:\d{1,3}\.){3}\d{1,3}|(?<![\w:])(?:(?:[a-f\d]{1,4}:){2}|[a-f\d]{1,4}::|::[a-f\d]{1,4}\b)|"
    r"[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}|[\x00-\x1f\x7f\ud800-\udfff]",
    re.IGNORECASE,
)


def payloads(text: str):
    """Strip only the Actions timestamp prefix, leaving literal 'Z ' in test data."""
    for line in text.splitlines():
        yield _TIMESTAMP.sub("", _ANSI.sub("", line)).strip()


def pytest_failures(text: str):
    for payload in payloads(text):
        match = _NODE.fullmatch(payload)
        if match:
            node, reason = match.groups("")
            node = node.rstrip()
            if _SENSITIVE.search(node):
                # Keep distinct nodes distinct through per-run aggregation.
                digest = hashlib.sha256(node.encode("utf-8", "surrogatepass")).hexdigest()
                node = "tests/[已隐藏]" + digest
            yield node, "redacted" if _SENSITIVE.search(reason) else reason


def display_node(node: str) -> str:
    return "tests/[已隐藏]" if node.startswith("tests/[已隐藏]") else node


def node_ids(text: str) -> list[str]:
    """Return failing node ids in first-seen order."""
    return list(dict.fromkeys(display_node(node) for node, _ in pytest_failures(text)))


def failure_ids(text: str, repo: str) -> list[str]:
    """Summarize known diagnostics; the workflow conclusion remains authoritative."""
    result = node_ids(text)
    if repo in {"yueboard", "yue-node"}:
        for payload in payloads(text):
            match = re.search(r"--- FAIL: (\S+)", payload)
            diagnostic = ""
            if match:
                diagnostic = "go-test:" + match[1]
            elif re.search(r"\bFAIL\s+\S+", payload) or re.search(r"\.go:\d+:\d+:", payload):
                diagnostic = payload
            if _SENSITIVE.search(diagnostic):
                diagnostic = "go-test:[已隐藏]"
            if diagnostic and diagnostic not in result:
                result.append(diagnostic)
    return result


def main() -> int:
    try:
        items = node_ids(sys.stdin.read())
    except (OSError, UnicodeError):
        print("无法读取测试日志", file=sys.stderr)
        return 2
    for item in items:
        print(item)
    return 1 if items else 0


if __name__ == "__main__":
    raise SystemExit(main())
