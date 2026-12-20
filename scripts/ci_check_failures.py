"""Print unique failing pytest node ids, or their sorted hashes with --json."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys

_ANSI = re.compile(r"\x1b\[[0-9;]*[mK]")
_TIMESTAMP = re.compile(r"^(?:[^\n]*\t)?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z\s+")
# Collection errors can end at the filename. Reject dangling selectors and
# incomplete parameters, but keep spaces in paths and " - " inside parameters.
_NODE = re.compile(r"^(?:FAILED|ERROR)\s+(tests/(?!\s)[^\[\]:]+?\.\w+(?:::[^\[\]:\s]+)*)(?=$|\[| -)")
_SENSITIVE = re.compile(
    r"""@|://|(?:token|secret|password|authorization|bearer|api[_-]?key)["']?\s*[:= ]|"""
    r"\b(?:gh[pousr]_|github_pat_|glpat-|xox[bpars]-|sk-)[\w-]{8,}|"
    r"(?:\d{1,3}\.){3}\d{1,3}|(?<![\w:])(?:(?:[a-f\d]{1,4}:){2}|[a-f\d]{1,4}::|::[a-f\d]{1,4}\b)|"
    r"[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}|[\x00-\x1f\x7f\ud800-\udfff]",
    re.IGNORECASE,
)


def payloads(text: str):
    """Strip only the Actions timestamp prefix, leaving literal 'Z ' in test data."""
    if not isinstance(text, str):
        raise TypeError("日志格式错误")
    for line in text.splitlines():
        yield _TIMESTAMP.sub("", _ANSI.sub("", line)).strip()


def node_hash(node: str) -> str:
    return hashlib.sha256(node.encode("utf-8", "surrogatepass")).hexdigest()


def _split_failure(payload: str) -> tuple[str, str] | None:
    match = _NODE.match(payload)
    if not match or match[1].endswith(("...", "…")):
        return None
    end = match.end()
    # Pytest also uses the literal "[" and "]" as parameter IDs.
    if payload.startswith(("[[]", "[]]"), end) and (end + 3 == len(payload) or payload.startswith(" -", end + 3)):
        end += 3
    elif payload.startswith("[", end):
        depth = 0
        for index in range(end, len(payload)):
            char = payload[index]
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        else:
            return None
    if end != len(payload) and not payload.startswith(" -", end):
        return None
    return payload[match.start(1):end], payload[end + 2:].lstrip()


def pytest_failures(text: str):
    for payload in payloads(text):
        failure = _split_failure(payload)
        if failure:
            node, reason = failure
            if _SENSITIVE.search(node):
                # Keep distinct nodes distinct through per-run aggregation.
                node = "tests/[已隐藏]" + node_hash(node)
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


def main(argv: list[str] | None = None) -> int:
    as_json = "--json" in (argv or [])
    parser = argparse.ArgumentParser(description=__doc__, add_help=not as_json, exit_on_error=False, allow_abbrev=False)
    parser.add_argument("--json", action="store_true", help="仅输出测试标识摘要和数量")
    try:
        args = parser.parse_args(argv or [])
    except argparse.ArgumentError:
        if as_json:
            print(json.dumps({"error": "arguments", "status": "error"}))
        else:
            print("命令行参数无效", file=sys.stderr)
        return 2
    try:
        text = sys.stdin.read()
        if args.json:
            hashes = sorted({node_hash(node) for node, _ in pytest_failures(text)})
            print(json.dumps({"count": len(hashes), "node_hashes": hashes, "status": "completed"}, sort_keys=True))
            return 1 if hashes else 0
        items = node_ids(text)
    except (OSError, TypeError, ValueError):
        if args.json:
            print(json.dumps({"error": "input", "status": "error"}))
        else:
            print("无法读取测试日志", file=sys.stderr)
        return 2
    for item in items:
        print(item)
    return 1 if items else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
