#!/usr/bin/env python3
"""Count failing pytest node ids in recent failed image-build runs.

Read-only. The gh CLI supplies job logs. This tool does not rerun workflows,
download unrelated artifacts, or print log bodies.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import CI_FAILURE_CLUSTER_WORKERS

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_check_failures  # noqa: E402

WORKFLOW = "Build & publish images"
PYTEST_STEPS = (
    "Execute owned Ops pytest selection",
    "Run service-owned pytest selection",
    "Validate yueops backend",
)
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_YUEOPS_SHA = re.compile(r"\byueops ([0-9a-f]{40})\b")
_SECRET = re.compile(
    r"token|password|passwd|secret|authorization|bearer|api[-_ ]?key|credential|cookie", re.IGNORECASE,
)
_CREDENTIAL = re.compile(
    r"gh[pousr]_|github_pat_|sk-[A-Za-z0-9_-]{16,}|\bbasic\s+\S+|://|[\x00-\x1f\x7f\ud800-\udfff]|"
    rf"(?:{_SECRET.pattern})['\"]?\s*[:= ]",
    re.IGNORECASE,
)
_NODE_ID = re.compile(r"tests/[^:\[\]]+\.[\w-]+(?:::[^:\[\]]+)*(?:\[.*\])?")


def yueops_sha(title: str) -> str:
    match = _YUEOPS_SHA.search(title or "")
    return match.group(1) if match else ""


def reason_for(log_text: str, nodeid: str) -> str:
    """Return a short assertion tail, never a secret-bearing line."""
    needle = "FAILED " + nodeid + " - "
    for line in log_text.splitlines():
        payload = _ANSI.sub("", line).split("Z ", 1)[-1]
        if needle not in payload:
            continue
        reason = payload.split(needle, 1)[1].strip()
        if _SECRET.search(reason) or _CREDENTIAL.search(reason):
            return "redacted"
        return reason[:160]
    return ""


def _objects(value) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError("GitHub 返回的记录无效")
    return value


def failed_pytest_jobs(jobs: list[dict]) -> list[dict]:
    selected = []
    for job in _objects(jobs):
        if job["conclusion"] != "failure":
            continue
        steps = _objects(job.get("steps", []))
        names = [step["name"] for step in steps if step["conclusion"] == "failure"]
        if any(name in PYTEST_STEPS for name in names):
            selected.append(job)
    return selected


def cluster(records: list[dict]) -> list[dict]:
    """每次运行只计一次。同一分片组内的非空原因按字典序择一。"""
    grouped: dict[str, dict[int, str]] = {}
    shas: dict[str, set[str]] = {}
    for record in records:
        run_id = record["run_id"]
        for nodeid in record["nodeids"]:
            runs = grouped.setdefault(nodeid, {})
            reason = record.get("reasons", {}).get(nodeid) or ""
            previous = runs.setdefault(run_id, reason)
            if reason and (not previous or reason < previous):
                runs[run_id] = reason
            if sha := record.get("yueops_sha"):
                shas.setdefault(nodeid, set()).add(sha)
    rows = []
    for nodeid, runs in grouped.items():
        reasons = Counter(filter(None, runs.values()))
        rows.append({
            "id": nodeid,
            "count": len(runs),
            "runs": sorted(runs),
            "yueops_shas": sorted(shas.get(nodeid, set())),
            "reason": min(reasons, key=lambda reason: (-reasons[reason], reason), default=""),
        })
    rows.sort(key=lambda item: (-item["count"], item["id"]))
    return rows


def classify(row: dict, success_shas: set[str]) -> str:
    """A node id is a flake when every failing YueOps commit also has a green run."""
    shas = set(row.get("yueops_shas") or [])
    if shas and shas <= success_shas:
        return "flake"
    return "real"


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def gh_exec(args: list[str]) -> str:
    allowed = {"run", "api"}
    if not args or args[0] not in allowed:
        raise ValueError("refusing gh command")
    if args[0] == "run" and (len(args) < 2 or args[1] not in {"list", "view"}):
        raise ValueError("refusing gh command")
    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    for attempt in range(4):
        result = subprocess.run(
            ["gh", *args], capture_output=True, encoding="utf-8", errors="replace", env=env, check=False,
        )
        if result.returncode == 0:
            return strip_ansi(result.stdout)
        detail = strip_ansi(result.stderr).strip().splitlines()
        last = detail[0] if detail else "gh failed"
        if not any(token in last.lower() for token in ("stream", "eof", "timeout", "reset", "temporarily")):
            break
        time.sleep(attempt + 1)
    raise RuntimeError("读取 GitHub 数据失败")


def _runs(text: str) -> list[dict]:
    runs = _objects(json.loads(strip_ansi(text)))
    if any(not isinstance(run.get("displayTitle", ""), str) for run in runs):
        raise ValueError("运行标题无效")
    return runs


def _positive_id(value) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("运行或任务编号无效")
    return value


def collect(gh, repo: str, workflow: str, limit: int, workers: int = CI_FAILURE_CLUSTER_WORKERS) -> tuple[list[dict], dict]:
    runs = _runs(gh([
        "run", "list", "--repo", repo, "--workflow", workflow, "--status", "failure",
        "--limit", str(limit),
        "--json", "databaseId,url,displayTitle,createdAt,headSha",
    ]))
    records = []
    stats = {"runs": len(runs), "pytest_jobs": 0, "jobs_without_node_ids": 0, "log_errors": 0}

    def one(run: dict) -> tuple[list[dict], bool]:
        run_id = _positive_id(run["databaseId"])
        payload = json.loads(strip_ansi(gh([
            "api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100",
        ])))
        jobs = payload["jobs"] if isinstance(payload, dict) else payload
        selected = failed_pytest_jobs(jobs)
        total = payload.get("total_count", len(jobs)) if isinstance(payload, dict) else len(jobs)
        if type(total) is not int or total < len(jobs):
            raise ValueError("任务总数无效")
        found = []
        for job in selected:
            job_id = _positive_id(job["id"])
            record = {
                "run_id": run_id,
                "url": run.get("url") or "",
                "yueops_sha": yueops_sha(run.get("displayTitle") or ""),
                "job_id": job_id,
                "job_name": job.get("name") or "",
                "nodeids": [],
                "reasons": {},
            }
            found.append(record)
            try:
                log_text = gh(["run", "view", "--repo", repo, "--job", str(job_id), "--log-failed"])
            except RuntimeError:
                record["log_error"] = True
                continue
            log_text = strip_ansi(log_text)
            nodeids = [node for node in ci_check_failures.node_ids(log_text)
                       if _NODE_ID.fullmatch(node) and "\ufffd" not in node]
            record["nodeids"] = nodeids
            record["reasons"] = {node: reason_for(log_text, node) for node in nodeids}
        return found, total > len(jobs)

    with ThreadPoolExecutor(max_workers=max(1, min(workers, 2))) as pool:
        for found, truncated in pool.map(one, runs):
            if truncated:
                stats["truncated_runs"] = stats.get("truncated_runs", 0) + 1
            for record in found:
                stats["pytest_jobs"] += 1
                if record.get("log_error"):
                    stats["log_errors"] += 1
                elif not record["nodeids"]:
                    stats["jobs_without_node_ids"] += 1
                records.append(record)
    return records, stats


def success_shas(gh, repo: str, workflow: str, limit: int) -> set[str]:
    runs = _runs(gh([
        "run", "list", "--repo", repo, "--workflow", workflow, "--status", "success",
        "--limit", str(limit),
        "--json", "displayTitle",
    ]))
    return {yueops_sha(run.get("displayTitle") or "") for run in runs} - {""}


def display_id(nodeid: str) -> str:
    # 参数化测试的标识可能直接包含凭据，保留原始标识仅用于内部计数。
    name, _, params = nodeid.partition("[")
    if _CREDENTIAL.search(name):
        return "[已隐藏]"
    if _SECRET.search(params) or _CREDENTIAL.search(params):
        return name + "[已隐藏]"
    return nodeid


def render(rows: list[dict], stats: dict, success: set[str]) -> str:
    lines = [
        f"runs {stats['runs']}",
        f"pytest_jobs {stats['pytest_jobs']}",
        f"jobs_without_node_ids {stats['jobs_without_node_ids']}",
        f"log_errors {stats['log_errors']}",
    ]
    for row in rows:
        kind = classify(row, success)
        lines.append(f"{row['count']}\t{kind}\t{display_id(row['id'])}\t{row['reason']}")
    return "\n".join(lines) + "\n"


def report(rows: list[dict], stats: dict, success: set[str]) -> dict:
    counts = {"total": len(rows), "real": 0, "flake": 0}
    top = []
    for row in rows:
        kind = classify(row, success)
        counts[kind] += 1
        if len(top) < 10:
            top.append({"id": display_id(row["id"]), "count": row["count"], "kind": kind})
    return {"schema": 1, "complete": not (stats["log_errors"] or stats.get("truncated_runs")), "stats": stats,
            "cluster_counts": counts, "top_signatures": top}


def main(argv: list[str] | None = None, gh=gh_exec) -> int:
    parser = argparse.ArgumentParser(description="Count failing pytest ids from recent failed image builds")
    parser.add_argument("--repo", default="onesyue/yueto-ci")
    parser.add_argument("--workflow", default=WORKFLOW)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--success-limit", type=int, default=40)
    parser.add_argument("--json", action="store_true", help="以 JSON 输出聚类统计和前十个失败签名")
    args = parser.parse_args(argv)
    if args.limit < 1 or args.limit > 50:
        if args.json:
            print(json.dumps({"schema": 1, "complete": False, "error": "运行数量必须为 1 至 50"}, ensure_ascii=False))
        else:
            print("limit must be 1..50", file=sys.stderr)
        return 2
    try:
        records, stats = collect(gh, args.repo, args.workflow, args.limit)
        success = success_shas(gh, args.repo, args.workflow, args.success_limit)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        error = "无法读取运行记录或任务数据无效"
        if args.json:
            print(json.dumps({"schema": 1, "complete": False, "error": error}, ensure_ascii=False))
        else:
            print(error, file=sys.stderr)
        return 1
    rows = cluster(records)
    if args.json:
        print(json.dumps(report(rows, stats, success), ensure_ascii=False))
    else:
        print(render(rows, stats, success), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
