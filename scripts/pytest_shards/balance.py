"""Estimate ordinary shard skew without changing the sealed module plan."""

import json
import math
import sys
from pathlib import Path

from .artifacts import load_artifact
from .collection import require_shard_indices
from .sharding import assign_ordinary, validate_plan
from .support import require
from .timing import _positive_millis, align_weights, weights_from_events


def _loads(assignments, weights, max_skew):
    loads = {
        shard["id"]: sum(weights[module] for module in shard["modules"])
        for shard in assignments
    }
    peak = max(loads.values())
    total = sum(loads.values())
    overloaded = sorted(
        name for name, ms in loads.items() if ms * len(loads) / total > max_skew
    )
    return {
        "shard_ms": loads,
        "max_ms": peak,
        "imbalance_ratio": peak * len(loads) / total,
        "imbalanced": bool(overloaded),
        "overloaded_shards": overloaded,
    }


def balance_report(plan, history, max_skew):
    """Compare actual assignments with longest-processing-time scheduling.

    History is either an ordinary-weights mapping or a local timing path.
    Only recommend a move if it reduces the predicted longest shard.
    """
    validate_plan(plan)
    require_shard_indices(plan["assignments"])
    require(math.isfinite(max_skew) and max_skew >= 1, "invalid skew threshold")
    ordinary = [a for a in plan["assignments"] if a["id"] != "serial"]
    serial = [a for a in plan["assignments"] if a["id"] == "serial"]
    modules = [module for shard in ordinary for module in shard["modules"]]
    if isinstance(history, Path):
        require(not history.is_symlink(), "symlink timing input")
        events = history / "events.jsonl" if history.is_dir() else history
        require(events.is_file() and not events.is_symlink(), "invalid timing input")
        history = weights_from_events(events, modules)

    weights = align_weights(modules, history)
    report = {
        "schema": 1,
        "command": "balance",
        "release_acceptance": False,
        "max_skew": max_skew,
        "ordinary_modules": len(modules),
        "measured_modules": sum(_positive_millis(history.get(m)) for m in modules),
        "status": "NO_TIMING" if weights is None else "OK",
        "current": None,
        "suggested": None,
    }
    if weights is None:
        return report

    current = _loads(ordinary, weights, max_skew)
    candidate = assign_ordinary(modules, len(ordinary), weights)
    suggested = _loads(candidate, weights, max_skew)
    if suggested["max_ms"] >= current["max_ms"]:
        candidate, suggested = ordinary, current
    report["current"] = current
    report["suggested"] = {**suggested, "assignments": candidate + serial}
    return report


def _summary(report):
    if report["status"] == "NO_TIMING":
        return "没有可用的普通模块耗时，无法估算分片失衡比。"
    lines = [f"普通模块实测 {report['measured_modules']}/{report['ordinary_modules']}"]
    for label, key in (("当前", "current"), ("建议", "suggested")):
        stats = report[key]
        slow = ", ".join(stats["overloaded_shards"]) or "无"
        lines.append(
            f"{label}最长 {stats['max_ms']} ms，失衡比 {stats['imbalance_ratio']:.3f}，"
            f"超出阈值 {report['max_skew']} 的分片为 {slow}"
        )
    for shard in report["suggested"]["assignments"]:
        lines.append(f"{shard['id']}  " + ", ".join(shard["modules"]))
    return "\n".join(lines)


def balance_command(args):
    try:
        plan = load_artifact(args.plan)
        history = load_artifact(args.weights) if args.weights else args.timing
        report = balance_report(plan, history, args.max_skew)
        output = json.dumps(report, sort_keys=True) if args.json else _summary(report)
    except (ValueError, OSError, TypeError, OverflowError, RecursionError):
        if args.json:
            print(
                json.dumps(
                    {
                        "schema": 1,
                        "command": "balance",
                        "status": "REJECTED",
                        "release_acceptance": False,
                        "exit_code": 1,
                    }
                )
            )
        else:
            print("请检查分片计划、历史耗时文件和失衡阈值。", file=sys.stderr)
        return 1
    print(output)
    return 0
