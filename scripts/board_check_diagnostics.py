#!/usr/bin/env python3
"""离线核对看板工作流、步骤超时和开关清单，可附加已有的本地执行回执。"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
if __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_check_board_local as board
from check_flag_manifest import manifest_findings
from check_step_timeouts import load_workflow, timeout_findings
from ci_check_board_role import BOARD_ROLES, board_record

ROOT = Path(__file__).resolve().parents[1]
# Never format paths, labels, commands, values, exception text or logs into the report.
MESSAGES = {
    "workflow_invalid": "工作流不可读、格式无效或缺少任务",
    "board_contract": "看板验证步骤、工具版本或数据库配置不符合约定",
    "timeout_structure": "工作流任务、步骤或环境变量格式无效",
    "timeout_empty": "未找到测试或构建步骤",
    "timeout_reference": "测试或构建步骤未引用命名的超时变量",
    "timeout_minutes": "超时变量缺失或不是正整数分钟",
    "flag_invalid": "开关清单或来源文件不可读、格式无效或存在冲突",
    "flag_unreviewed": "开关未经清单登记",
    "flag_default": "工作流默认值与清单不一致",
    "flag_shell": "脚本默认值与清单不一致",
    "flag_missing": "找不到清单登记的开关来源",
    "execution_invalid": "看板执行回执不可读、字段缺失或状态矛盾",
    "execution_incomplete": "看板验证未完成，请检查运行环境和角色回执",
    "execution_failed": "看板角色验证失败",
    "execution_log": "角色正常退出，但日志包含失败记录",
}
INPUT_ERRORS = (OSError, ValueError, RecursionError)


def validate_outcomes(outcomes: dict, codes: dict) -> None:
    if not isinstance(outcomes, dict) or set(BOARD_ROLES) != outcomes.keys() or codes.keys() != outcomes.keys():
        raise ValueError
    first = outcomes[BOARD_ROLES[0]]
    if not isinstance(first, dict) or not first:
        raise ValueError
    source, policy = first.get("source"), first.get("policy")
    if (not isinstance(source, str) or not re.fullmatch("[a-f0-9]{40}", source)
            or not isinstance(policy, str) or not re.fullmatch("[a-f0-9]{40}", policy)):
        raise ValueError
    for role in BOARD_ROLES:
        board.validate_receipt(outcomes[role], role, codes[role], source, policy)


def execution_findings(path: Path) -> Counter:
    if not path.is_file() or path.is_symlink():
        raise ValueError
    data = board_record(path.read_text(encoding="utf-8"))
    roles, codes = data.get("roles"), data.get("exit_codes")
    if (not isinstance(roles, list) or len(roles) != len(BOARD_ROLES)
            or not all(role in roles for role in BOARD_ROLES)
            or not isinstance(codes, dict) or not codes.keys() <= set(BOARD_ROLES)
            or any(type(code) is not int or not 0 <= code <= 255 for code in codes.values())
            or type(data.get("complete")) is not bool):
        raise ValueError
    # A partial progress snapshot has no outcomes until the last role returns.
    if not data["complete"] and "outcomes" not in data:
        return Counter(execution_incomplete=1)
    outcomes = data.get("outcomes", {})
    validate_outcomes(outcomes, codes)
    if data["complete"] != all(result["complete"] for result in outcomes.values()):
        raise ValueError
    # Older execution.json snapshots only recorded role exit codes.
    failure_count = data.get("failure_count", 0)
    if type(failure_count) is not int or failure_count < 0:
        raise ValueError
    findings = Counter("execution_failed" for role in BOARD_ROLES if outcomes[role]["complete"] and codes[role])
    if not data["complete"]:
        findings["execution_incomplete"] = 1
    elif failure_count and not findings:
        findings["execution_log"] = failure_count
    return findings


def summarize(root: Path, execution: Path | None = None) -> dict:
    counts = Counter()
    checks = ["board", "timeouts", "flags"]
    try:
        if (root / ".github").is_symlink() or (root / ".github/workflows").is_symlink():
            raise ValueError
        workflow = load_workflow(root / ".github/workflows/build.yml")
    except INPUT_ERRORS:
        counts["workflow_invalid"] += 1
    else:
        try:
            board.workflow_contract(root, workflow=workflow)
        except INPUT_ERRORS:
            counts["board_contract"] += 1
        try:
            counts.update(code for code, _ in timeout_findings(workflow))
        except INPUT_ERRORS:
            counts["timeout_structure"] += 1
    try:
        counts.update(code for code, _ in manifest_findings(root))
    except INPUT_ERRORS:
        counts["flag_invalid"] += 1
    if execution is not None:
        checks.append("execution")
        try:
            counts.update(execution_findings(execution))
        except INPUT_ERRORS:
            counts["execution_invalid"] += 1
    invalid = {"workflow_invalid", "timeout_structure", "flag_invalid", "execution_invalid", "execution_incomplete"}
    status = 2 if counts.keys() & invalid else int(bool(counts))
    return {"checks": checks, "exit_code": status, "ok": not counts,
            "findings": [{"code": code, "count": counts[code], "message": MESSAGES[code]}
                         for code in sorted(counts)]}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "诊断参数无效，请使用 --help 查看用法。\n")

    def format_help(self):
        return (f"{__doc__}\n用法  {self.prog} [--root 仓库目录] [--execution 回执文件] [--json]\n"
                "--execution  读取本地验证生成的 execution.json。旧回执可能没有日志失败计数。\n"
                "--json       输出稳定的 JSON，默认显示中文摘要。\n"
                "退出码  0 通过，1 发现问题，2 输入无效或执行未完成。\n")


def main(argv=None) -> int:
    parser = Parser(allow_abbrev=False)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--execution", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = summarize(args.root, args.execution)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    elif result["ok"]:
        print("看板离线检查通过。")
    else:
        for item in result["findings"]:
            print(f"{item['message']}（{item['count']} 项）")
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
