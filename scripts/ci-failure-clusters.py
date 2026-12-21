#!/usr/bin/env python3
"""只读统计近期镜像构建失败的测试，按失败运行次数降序排列，同次数按归一化节点排序。

--json 输出脱敏聚类，--summary json 汇总测试与准入失败原因，加 --top N 可附上前 N 项。
--summary markdown 输出含排名的摘要。两种结构化格式均隐藏原始节点和日志。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TextIO

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import CI_FAILURE_CLUSTER_WORKERS

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_check_failures
from admission_diagnostics import admission_log_cause, render_summary

WORKFLOW = "Build & publish images"
ADMISSION_STEP = "Plan complete Ops jobs before collection"
PYTEST_STEPS = (
    "Execute owned Ops pytest selection",
    "Run service-owned pytest selection",
    "Validate yueops backend",
)
# Complete CSI controls and OSC strings (including terminal hyperlinks).
# Leave incomplete escapes intact so the shared parser rejects truncated IDs.
_ANSI = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c\x9d\r\n]*(?:\x07|\x1b\\|\x9c)"
)
_MAX_LINE = 256 * 1024
_YUEOPS_SHA = re.compile(r"\byueops ([0-9a-f]{40})\b")
_SECRET = re.compile(r"(token|password|secret|authorization|bearer)", re.IGNORECASE)
_CLOCK = r"(?:\d{4}-\d\d-\d\d[T ])?\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?"
_TIME_PREFIX = re.compile(rf"^(?:\[{_CLOCK}\]|{_CLOCK})(?:\s+|$)")
_TIME = re.compile(rf"(?<!\w){_CLOCK}(?!\w)")
_TEMP_PATH = re.compile(
    r"(?<![\w/])(?:(?:/private)?/(?:var/)?tmp/|(?:/private)?/var/folders/[^/ ]+/[^/ ]+/T/"
    r"|/(?:home|Users)/runner/work/_temp/|[a-z]:[\\/]a[\\/]_temp[\\/]"
    r"|[a-z]:[\\/](?:Users[\\/][^\\/]+[\\/]AppData[\\/]Local[\\/]|Windows[\\/])?Temp[\\/])"
    r"""[^\s"'<>()[\]{},;]+""", re.IGNORECASE,
)
_PORT = re.compile(
    r"(\bport[ =:]+|(?:\blocalhost|\b(?:\d{1,3}\.){3}\d{1,3}|\[[a-f0-9:.]+\]|://[\w.-]+):"
    r"|(?<![\w:]):)([0-9]{5})\b", re.IGNORECASE,
)
_HEX = re.compile(r"\b(?:0x[0-9a-f]+|[0-9a-f]{7,64})\b", re.IGNORECASE)


def normalize_log_line(line: str, *, redact: bool = False) -> str:
    """Remove volatile values without masking ordinary counts or fixed service ports."""
    # A leading clock also looks like the start of an IPv6 address to the redactor.
    line = _TIME_PREFIX.sub("", strip_ansi(line).strip().removeprefix("\ufeff").lstrip())
    if redact and (_SECRET.search(line) or ci_check_failures._SENSITIVE.search(line)):
        return "redacted"
    return _normalize_values(line)


def _normalize_values(line: str) -> str:
    line = _TIME.sub("<time>", unicodedata.normalize("NFC", line))
    line = _TEMP_PATH.sub("<tmp>", line)
    line = _PORT.sub(
        lambda m: m[1] + "<port>" if 32768 <= int(m[2]) <= 65535 else m[0], line,
    )
    return _HEX.sub(lambda m: m[0] if m[0].isdigit() and len(m[0]) < 32 else "<hex>", line)


def _node_signature(node: str) -> str:
    # Keep the test path and selectors intact. Only parameters contain runtime values.
    base, bracket, params = node.partition("[")
    signature = unicodedata.normalize("NFC", base)
    if bracket:
        signature += "[" + _normalize_values(params[:-1]) + "]"
    # Check the original input even if normalization removed a sensitive substring.
    if ci_check_failures._SENSITIVE.search(node):
        return "tests/[已隐藏]" + ci_check_failures.node_hash(signature)
    return signature


def yueops_sha(title: object) -> str:
    match = _YUEOPS_SHA.search(title) if isinstance(title, str) else None
    return match.group(1) if match else ""


def _test_cause(reason: str) -> str:
    if re.search(r"\b(?:\w*timeout\w*|timed out)\b", reason, re.IGNORECASE):
        return "timeout"
    if "AssertionError" in reason or reason.startswith("assert "):
        return "assertion"
    if "ModuleNotFoundError" in reason or "ImportError" in reason:
        return "import"
    if "NameError" in reason:
        return "name"
    if "fixture " in reason:
        return "fixture"
    return "other"


def _log_lines(source: str | Iterable[str]) -> Iterable[str]:
    """Skip oversized records in full, never parse a fragment as a new failure."""
    readline: Callable[[int], str] | None = getattr(source, "readline", None)
    if isinstance(source, str):
        for match in re.finditer(r"[^\r\n]+", source):
            if match.end() - match.start() <= _MAX_LINE:
                yield match[0]
    elif readline is not None:
        while line := readline(_MAX_LINE + 2):
            if len(line.rstrip("\r\n")) <= _MAX_LINE:
                yield line
            else:
                while line and not line.endswith("\n"):
                    line = readline(_MAX_LINE + 2)
    else:
        if isinstance(source, (bytes, dict)):
            raise TypeError("日志格式错误")
        for line in source:
            if not isinstance(line, str):
                raise TypeError("日志格式错误")
            if len(line) <= _MAX_LINE + 2 and len(line.rstrip("\r\n")) <= _MAX_LINE:
                yield line


def parse_log(text: str | Iterable[str]) -> tuple[dict[str, str], set[str]]:
    """Pick a stable example per node, and retain all observed cause categories."""
    reasons: dict[str, str] = {}
    causes = set()
    for raw in _log_lines(text):
        line = strip_ansi(raw)
        if "ADMISSION_" in line:
            for payload in ci_check_failures.payloads(line):
                cause = admission_log_cause(payload)
                if cause:
                    causes.add(cause)
        if "FAILED" not in line and "ERROR" not in line:
            continue
        # Normalize before hashing hidden parameters, but never show a sensitive reason.
        for payload in ci_check_failures.payloads(line):
            payload = _TIME_PREFIX.sub("", payload.removeprefix("\ufeff").lstrip())
            failure = ci_check_failures._split_failure(payload)
            if not failure:
                continue
            node, reason = failure
            node = _node_signature(node)
            reason = normalize_log_line(reason, redact=True)[:160]
            causes.add(_test_cause(reason))
            if not reasons.get(node) or (reason and reason < reasons[node]):
                reasons[node] = reason
    return reasons, causes or {"unparsed"}


def reason_for(log_text: str, nodeid: str) -> str:
    """Return a short assertion tail, never a secret-bearing line."""
    return parse_log(log_text)[0].get(_node_signature(nodeid), "")


def _objects(value) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError("记录列表格式错误")
    return value


def _id(value) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("运行或任务编号无效")
    return value


def _failed_jobs(jobs: object, include_admission: bool):
    for job in _objects(jobs):
        if not isinstance(job.get("conclusion"), str):
            raise TypeError("缺少任务结论")
        if job.get("conclusion") != "failure":
            continue
        steps = _objects(job.get("steps"))
        if any(not isinstance(step.get("conclusion"), str) or not isinstance(step.get("name"), str)
               for step in steps):
            raise ValueError("步骤信息不完整")
        names = {step["name"] for step in steps if step["conclusion"] == "failure"}
        if names.intersection(PYTEST_STEPS):
            yield job, False
        elif include_admission and ADMISSION_STEP in names:
            yield job, True


def failed_pytest_jobs(jobs: list[dict]) -> list[dict]:
    return [job for job, _ in _failed_jobs(jobs, False)]


def cluster(records: list[dict]) -> list[dict]:
    """One vote per node and run, independent of shard and API ordering."""
    examples = defaultdict(dict)
    commits = defaultdict(set)
    for record in records:
        run = record["run_id"]
        for node in record["nodeids"]:
            commits[node].add(record.get("yueops_sha") or "")
            reason = (record.get("reasons") or {}).get(node) or ""
            by_run = examples[node]
            if not by_run.get(run) or (reason and reason < by_run[run]):
                by_run[run] = reason
    rows = []
    for node, by_run in examples.items():
        counts = Counter(reason for reason in by_run.values() if reason)
        rows.append({
            "id": node,
            "count": len(by_run),
            "runs": sorted(by_run),
            "yueops_shas": sorted(commits[node] - {""}),
            "missing_sha": "" in commits[node],
            "reason": min(counts, key=lambda key: (-counts[key], key), default=""),
        })
    return sorted(rows, key=lambda item: (-item["count"], item["id"]))


def classify(row: dict, success_shas: set[str]) -> str:
    """A node id is a flake when every failing YueOps commit also has a green run."""
    shas = set(row.get("yueops_shas") or [])
    if shas and not row.get("missing_sha") and shas <= success_shas:
        return "flake"
    return "real"


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def _read_metadata(stream: TextIO) -> str:
    return strip_ansi(stream.read())


def gh_exec(args: list[str], *, read=_read_metadata):
    allowed = {"run", "api"}
    if not args or args[0] not in allowed:
        raise ValueError("refusing gh command")
    if args[0] == "run" and (len(args) < 2 or args[1] not in {"list", "view"}):
        raise ValueError("refusing gh command")
    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    for attempt in range(4):
        decode_errors = "replace" if "--log-failed" in args else "strict"
        # Drain stdout while gh runs. Keep stderr off the pipe and only read
        # its first line for retries. Discard partial evidence on failed attempts.
        with tempfile.TemporaryFile() as errors:
            with subprocess.Popen(
                ["gh", *args], stdout=subprocess.PIPE, stderr=errors, text=True,
                encoding="utf-8", errors=decode_errors, env=env,
            ) as process:
                assert process.stdout is not None
                result = read(process.stdout)
            if process.returncode == 0:
                return result
            del result
            errors.seek(0)
            last = strip_ansi(errors.readline(4096).decode("utf-8", "replace"))
        if not any(token in last.lower() for token in ("stream", "eof", "timeout", "reset", "temporarily")):
            break
        if attempt < 3:
            time.sleep(attempt + 1)
    raise RuntimeError("无法读取运行数据")


def _json_loads(text: str):
    if not isinstance(text, str):
        raise TypeError("运行数据格式错误")

    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("运行记录包含重复字段")
        return fields

    def invalid_number(_):
        raise ValueError("运行记录包含非法数值")

    return json.loads(strip_ansi(text).removeprefix("\ufeff"), object_pairs_hook=unique_fields,
                      parse_constant=invalid_number)


def collect(gh, repo: str, workflow: str, limit: int, workers: int = CI_FAILURE_CLUSTER_WORKERS,
            *, include_admission: bool = False) -> tuple[list[dict], dict]:
    runs = _json_loads(gh([
        "run", "list", "--repo", repo, "--workflow", workflow, "--status", "failure",
        "--limit", str(limit),
        "--json", "databaseId,url,displayTitle,createdAt,headSha",
    ]))
    runs = _objects(runs)
    for run in runs:
        _id(run.get("databaseId"))
        if not isinstance(run.get("displayTitle", ""), str):
            raise TypeError("失败运行标题无效")
        if not isinstance(run.get("url", ""), str):
            raise TypeError("失败运行地址无效")
    records = []
    stats = {"runs": len(runs), "pytest_jobs": 0, "jobs_without_node_ids": 0, "log_errors": 0}
    if include_admission:
        stats["admission_jobs"] = 0

    def one(run: dict) -> list[dict]:
        payload = _json_loads(gh([
            "api", f"repos/{repo}/actions/runs/{run['databaseId']}/jobs?per_page=100",
        ]))
        jobs = payload.get("jobs") if isinstance(payload, dict) else payload
        found = []
        for job, admission in _failed_jobs(jobs, include_admission):
            job_id = _id(job.get("id"))
            record = {
                "run_id": run["databaseId"],
                "url": run.get("url") or "",
                "yueops_sha": yueops_sha(run.get("displayTitle")),
                "job_id": job_id,
                "job_name": job.get("name") or "",
                "admission": admission,
            }
            try:
                args = ["run", "view", "--repo", repo, "--job", str(job_id), "--log-failed"]
                if gh is gh_exec:
                    reasons, causes = gh_exec(args, read=parse_log)
                else:
                    reasons, causes = parse_log(gh(args))
            except (OSError, RuntimeError, TypeError, UnicodeError, subprocess.SubprocessError):
                reasons, causes = {}, {"log_error"}
                record["log_error"] = True
            record.update(nodeids=sorted(reasons), reasons=reasons, causes=sorted(causes))
            found.append(record)
        return found

    with ThreadPoolExecutor(max_workers=max(1, min(workers, 2))) as pool:
        for found in pool.map(one, runs):
            for record in found:
                stats["admission_jobs" if record["admission"] else "pytest_jobs"] += 1
                if record.get("log_error"):
                    stats["log_errors"] += 1
                elif not record["admission"] and not record["nodeids"]:
                    stats["jobs_without_node_ids"] += 1
                records.append(record)
    return records, stats


def success_shas(gh, repo: str, workflow: str, limit: int) -> set[str]:
    runs = _json_loads(gh([
        "run", "list", "--repo", repo, "--workflow", workflow, "--status", "success",
        "--limit", str(limit),
        "--json", "displayTitle",
    ]))
    runs = _objects(runs)
    if any(not isinstance(run.get("displayTitle"), str) for run in runs):
        raise TypeError("成功运行标题无效")
    return {yueops_sha(run["displayTitle"]) for run in runs} - {""}


def render(rows: list[dict], stats: dict, success: set[str]) -> str:
    lines = [
        f"runs {stats['runs']}",
        f"pytest_jobs {stats['pytest_jobs']}",
        f"jobs_without_node_ids {stats['jobs_without_node_ids']}",
        f"log_errors {stats['log_errors']}",
    ]
    for row in rows:
        kind = classify(row, success)
        node = ci_check_failures.display_node(row["id"])
        lines.append(f"{row['count']}\t{kind}\t{node}\t{row['reason']}")
    return "\n".join(lines) + "\n"


def diagnostics(rows: list[dict], stats: dict, success: set[str]) -> dict:
    """Keep arbitrary pytest parameters and log text out of machine-readable output."""
    clusters = [
        {
            "node_hash": ci_check_failures.node_hash(row["id"]),
            "count": row["count"],
            "classification": classify(row, success),
            "runs": row["runs"],
        }
        for row in rows
    ]
    return {"ok": True, "stats": stats, "clusters": clusters}


def summarize(records, rows, stats, success, fmt, top=None):
    """Each run contributes at most once to each cause, even across shards."""
    runs = defaultdict(set)
    for record in records:
        for cause in record["causes"]:
            runs[cause].add(record["run_id"])
    counts = {cause: len(ids) for cause, ids in runs.items()}
    totals = {
        **stats,
        "clusters": len(rows),
        "recurring_clusters": sum(row["count"] > 1 for row in rows),
        "flakes": sum(classify(row, success) == "flake" for row in rows),
    }
    summary = render_summary("json" if fmt == "json" else "text", "completed", counts, totals)
    if top is None and fmt != "markdown":
        return summary

    ranked = diagnostics(rows[:top], stats, success)["clusters"]
    if fmt == "json":
        return json.dumps({**json.loads(summary), "clusters": ranked}, sort_keys=True, separators=(",", ":"))

    lines = [summary]
    if fmt == "markdown":
        coverage = (f"测试任务 {stats['pytest_jobs']} 个，准入任务 {stats.get('admission_jobs', 0)} 个，"
                    f"未识别节点 {stats['jobs_without_node_ids']} 个，日志读取失败 {stats['log_errors']} 个")
        lines = ["## 失败聚类", "", summary, "", coverage, ""]
    if not ranked:
        lines.append("暂无失败聚类")
    elif fmt == "markdown":
        lines.extend(["| 排名 | 节点哈希 | 失败次数 | 分类 | 运行编号 |", "| ---: | --- | ---: | --- | --- |"])
    for rank, item in enumerate(ranked, 1):
        kind = "疑似偶发" if item["classification"] == "flake" else "待确认"
        ids = "、".join(map(str, item["runs"]))
        if fmt == "markdown":
            lines.append(f"| {rank} | `{item['node_hash']}` | {item['count']} | {kind} | {ids} |")
        else:
            lines.append(f"{rank}. {item['node_hash']} 失败 {item['count']} 次，{kind}，运行编号 {ids}")
    return "\n".join(lines)


def main(argv: list[str] | None = None, gh=gh_exec) -> int:
    argv = sys.argv[1:] if argv is None else argv
    as_json = "--json" in argv
    parser = argparse.ArgumentParser(
        description=__doc__, add_help=not as_json, exit_on_error=False, allow_abbrev=False,
    )
    parser.add_argument("--repo", default="onesyue/yueto-ci")
    parser.add_argument("--workflow", default=WORKFLOW)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--success-limit", type=int, default=40)
    parser.add_argument("--top", "--top-n", type=int, metavar="N", help="只列出前 N 个聚类，汇总仍包含全部运行")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--summary", choices=("json", "text", "markdown"), help="按运行去重，输出失败根因摘要")
    output.add_argument("--json", action="store_true", help="输出脱敏的失败聚类和运行编号")

    def fail(code: int, message: str) -> int:
        if as_json:
            print(json.dumps({"ok": False, "error": message}, ensure_ascii=False, sort_keys=True))
        else:
            print(message, file=sys.stderr)
        return code

    try:
        args = parser.parse_args(argv)
    except argparse.ArgumentError:
        return fail(2, "命令行参数无效")
    if not 1 <= args.limit <= 50:
        return fail(2, "失败运行查询数量必须为 1 至 50")
    if args.success_limit < 1:
        return fail(2, "成功运行查询数量必须为正数")
    if args.top is not None and args.top < 1:
        return fail(2, "聚类数量必须为正数")
    try:
        records, stats = collect(gh, args.repo, args.workflow, args.limit, include_admission=bool(args.summary))
        success = success_shas(gh, args.repo, args.workflow, args.success_limit)
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        return fail(1 if as_json else 2, "无法读取运行记录或返回的数据格式无效")
    rows = cluster(records)
    if args.json:
        print(json.dumps(diagnostics(rows[:args.top], stats, success), sort_keys=True))
    elif args.summary:
        print(summarize(records, rows, stats, success, args.summary, args.top))
    else:
        print(render(rows[:args.top], stats, success), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
