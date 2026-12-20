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
    if end != len(payload) and not payload.startswith(" - ", end) and payload[end:] != " -":
        return None
    node = payload[match.start(1):end]
    # A cut-off ANSI escape must not turn into a distinct (redacted) test.
    if "\x1b" in node:
        return None
    return node, payload[end + 2:].lstrip()


def _safe_node(node: str) -> str:
    # Keep distinct hidden nodes distinct through per-run aggregation.
    return "tests/[已隐藏]" + node_hash(node) if _SENSITIVE.search(node) else node


def pytest_failures(text: str):
    for payload in payloads(text):
        failure = _split_failure(payload)
        if failure:
            node, reason = failure
            yield _safe_node(node), "redacted" if _SENSITIVE.search(reason) else reason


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


def _truncated(line: str) -> bool:
    if re.match(r"^(?:FAILED|ERROR)\s+tests/", line):
        return line.endswith((":", "/", "...", "…")) or "[" in line or "\x1b" in line
    return bool(re.search(r"\blog (?:has been |was )?truncated\b", line, re.IGNORECASE))


def _unknown_failure(line: str) -> bool:
    # These markers lack a usable pytest identity. Never invent one from free text.
    if re.match(r"^(?:(?:FAILED|FAIL|ERROR)\b|--- FAIL:|##\[error\]|::error\b)", line):
        return True
    return line.endswith(" failed") and not re.search(r"\b0 failed$", line)


def _pytest_totals(line: str) -> dict[str, int]:
    # Pytest can put warnings, deselections or other outcomes before the errors.
    if not re.match(r"^(?:=+ )?[0-9]+ [a-z]+\b", line):
        return {}
    totals = {}
    for number, outcome in re.findall(r"(?:^(?:=+ )?|, )([0-9]+) (failed|errors?)\b", line):
        kind = "FAILED" if outcome == "failed" else "ERROR"
        # Treat an oversized count as a gap without parsing an unbounded integer.
        totals[kind] = int(number) if len(number) <= 10 else sys.maxsize
    return totals


def diagnostic_summary(text: str, *, hashes: bool = False) -> dict:
    """Count pytest records and gaps without emitting any log fields or synthetic IDs."""
    records = {"FAILED": set(), "ERROR": set()}
    parsed = truncated = unknown = 0
    reported = {"FAILED": 0, "ERROR": 0}
    for line in payloads(text):
        failure = _split_failure(line)
        if failure:
            records[line.split(maxsplit=1)[0]].add(_safe_node(failure[0]))
            parsed += 1
        elif _truncated(line):
            truncated += 1
        elif totals := _pytest_totals(line):
            for kind, count in totals.items():
                reported[kind] = max(reported[kind], count)
        elif _unknown_failure(line):
            unknown += 1
    if any(reported[kind] > len(nodes) for kind, nodes in records.items()):
        unknown += 1
    nodes = records["FAILED"] | records["ERROR"]
    status = "incomplete" if truncated or unknown else "completed"
    if hashes:
        return {"count": len(nodes), "node_hashes": sorted(map(node_hash, nodes)), "status": status}
    return {"count": len(nodes), "failure_lines": parsed, "truncated_lines": truncated,
            "unknown_lines": unknown, "status": status}


def main(argv: list[str] | None = None) -> int:
    as_json = any(arg in ("--json", "--diagnostics-json") for arg in argv or [])
    parser = argparse.ArgumentParser(description=__doc__, add_help=not as_json, exit_on_error=False, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--json", action="store_true", help="仅输出测试标识摘要和数量")
    mode.add_argument("--diagnostics-json", action="store_true", help="统计已解析、截断和无法识别的失败行")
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
        if args.diagnostics_json or args.json:
            summary = diagnostic_summary(text, hashes=args.json)
            print(json.dumps(summary, sort_keys=True))
            return 1 if summary["count"] or summary["status"] == "incomplete" else 0
        items = node_ids(text)
    except (OSError, TypeError, ValueError):
        if as_json:
            print(json.dumps({"error": "input", "status": "error"}))
        else:
            print("无法读取测试日志", file=sys.stderr)
        return 2
    for item in items:
        print(item)
    return 1 if items else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
