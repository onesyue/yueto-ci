#!/usr/bin/env python3
"""只读检查工作流的作业超时和远程动作引用。"""

import argparse
import json
import re
import sys
from pathlib import Path

import yaml
from check_step_timeouts import WorkflowLoader, positive_minutes

RULES = {
    "missing-timeout": "缺少作业级 timeout-minutes",
    "invalid-timeout": "timeout-minutes 必须是可静态检查的正整数",
    "excessive-timeout": "作业超时超过上限",
    "floating-action": "远程引用未固定到完整提交号或镜像摘要",
}


def action_findings(uses, location):
    if not isinstance(uses, str) or not uses.strip() or len(uses.splitlines()) != 1:
        raise ValueError("uses 必须是非空单行字符串")
    uses = uses.strip()
    if uses.startswith("./"):
        return
    # Apply the repository's full-commit policy to all remote owners.
    if uses.startswith("docker://"):
        pinned = re.fullmatch(r"docker://[^@\s]+@sha256:[0-9a-f]{64}", uses)
    else:
        pinned = re.fullmatch(r"[^@\s]+/[^@\s]+@[0-9a-fA-F]{40}", uses)
    if not pinned:
        yield {**location, "rule": "floating-action", "uses": uses}


def job_findings(job, location, maximum):
    if not isinstance(job, dict):
        raise TypeError("作业必须是映射")
    if "uses" in job:
        # Reusable workflow calls cannot set a job timeout at the call site.
        if {"steps", "runs-on", "timeout-minutes"} & job.keys():
            raise ValueError(
                "调用可复用工作流的作业不能包含 steps、runs-on 或 timeout-minutes"
            )
        yield from action_findings(job["uses"], location)
        return

    if "timeout-minutes" not in job:
        yield {**location, "rule": "missing-timeout"}
    else:
        value = job["timeout-minutes"]
        if not isinstance(value, str):
            raise TypeError("timeout-minutes 必须是标量")
        minutes = positive_minutes(value)
        if minutes is None:
            yield {**location, "rule": "invalid-timeout", "value": value}
        elif minutes > maximum:
            yield {**location, "rule": "excessive-timeout", "minutes": minutes}

    steps = job.get("steps", [])
    if not isinstance(steps, list):
        raise TypeError("steps 必须是列表")
    for number, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            raise TypeError(f"第 {number} 步必须是映射")
        if "uses" in step:
            yield from action_findings(step["uses"], {**location, "step": number})


def scan_workflow(path, maximum):
    document = yaml.load(path.read_text(encoding="utf-8"), Loader=WorkflowLoader)
    jobs = document.get("jobs") if isinstance(document, dict) else None
    if not isinstance(jobs, dict) or not jobs:
        raise ValueError("jobs 必须是非空映射")
    findings = []
    for name, job in jobs.items():
        location = {"workflow": path.name, "job": name}
        try:
            findings.extend(job_findings(job, location, maximum))
        except (TypeError, ValueError) as error:
            raise ValueError(f"{name} / {error}") from error
    return len(jobs), findings


def read_allowlist(path):
    if path is None:
        return []
    entries = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise TypeError("例外清单必须是 JSON 数组")
    for entry in entries:
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(key), str) for key in ("workflow", "job", "rule")
        ):
            raise ValueError("例外必须指定 workflow、job 和 rule")
        rule = entry["rule"]
        fields = {"workflow", "job", "rule"}
        if rule == "floating-action":
            fields.add("uses")
            if "step" in entry:
                fields.add("step")
        elif rule == "excessive-timeout":
            fields.add("minutes")
        elif rule == "invalid-timeout":
            fields.add("value")
        if rule not in RULES or set(entry) != fields:
            raise ValueError("例外字段与规则不匹配")
        for key in fields & {"minutes", "step"}:
            if type(entry[key]) is not int or entry[key] <= 0:
                raise ValueError(f"例外中的 {key} 必须是正整数")
        for key in fields & {"uses", "value"}:
            if not isinstance(entry[key], str):
                raise TypeError(f"例外中的 {key} 必须是字符串")
    return entries


def audit(directory, maximum, allowlist):
    report = {
        "workflows": 0,
        "jobs": 0,
        "max_timeout_minutes": maximum,
        "findings": [],
        "allowed": [],
        "errors": [],
    }
    errors = report["errors"]
    if maximum is None:
        errors.append("作业超时上限必须是正整数")
        return report
    try:
        exceptions = read_allowlist(allowlist)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        errors.append(f"{allowlist} 无法读取例外清单或格式无效")
        exceptions = []
    except (TypeError, ValueError) as error:
        errors.append(f"{allowlist} {error}")
        exceptions = []

    paths = sorted(directory.glob("*.yml"))
    if not paths:
        errors.append(f"{directory} 未找到 .yml 工作流")
    for path in paths:
        try:
            count, findings = scan_workflow(path, maximum)
        except (OSError, UnicodeError):
            errors.append(f"{path.name} 无法读取工作流")
        except (yaml.YAMLError, RecursionError, OverflowError):
            errors.append(f"{path.name} 工作流 YAML 无效")
        except ValueError as error:
            errors.append(f"{path.name} {error}")
        else:
            report["workflows"] += 1
            report["jobs"] += count
            for finding in findings:
                key = "allowed" if finding in exceptions else "findings"
                report[key].append(finding)
    return report


def print_report(report):
    print(
        f"已检查 {report['workflows']} 个工作流、{report['jobs']} 个作业，"
        f"上限 {report['max_timeout_minutes']} 分钟，"
        f"发现 {len(report['findings'])} 项，豁免 {len(report['allowed'])} 项。"
    )
    for item in report["findings"]:
        label = f"{item['workflow']} / {item['job']}"
        if "step" in item:
            label += f" / 第 {item['step']} 步"
        detail = item.get("uses", "")
        if "minutes" in item:
            detail = f"{item['minutes']} 分钟"
        print(f"{label}  {RULES[item['rule']]} {detail}".rstrip())
    for error in report["errors"]:
        print(error, file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(
        add_help=False,
        usage=argparse.SUPPRESS,
        description=f"%(prog)s  {__doc__}",
        epilog="退出码 0 表示通过，1 表示有未豁免项，2 表示输入或解析错误。",
    )
    options = parser.add_argument_group("选项")
    options.add_argument("-h", "--help", action="help", help="显示帮助并退出")
    options.add_argument(
        "--workflows-dir",
        type=Path,
        default=Path(".github/workflows"),
        metavar="目录",
        help="扫描目录下的 *.yml 文件（默认 %(default)s）",
    )
    options.add_argument(
        "--max-timeout-minutes",
        default=120,
        type=positive_minutes,
        metavar="分钟",
        help="作业超时上限，单位为分钟（默认 %(default)s）",
    )
    options.add_argument(
        "--allowlist",
        type=Path,
        metavar="文件",
        help="JSON 数组，从 findings 复制完整条目，仅精确匹配的条目获得豁免",
    )
    options.add_argument("--json", action="store_true", help="输出 JSON 报告")
    args = parser.parse_args()
    report = audit(args.workflows_dir, args.max_timeout_minutes, args.allowlist)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print_report(report)
    return 2 if report["errors"] else int(bool(report["findings"]))


if __name__ == "__main__":
    sys.exit(main())
