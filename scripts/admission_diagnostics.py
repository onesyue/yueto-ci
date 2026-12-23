"""Stable admission diagnostics and aggregate, log-free root cause summaries."""
import json
import os
import re
import sys
from pathlib import Path

_ADMISSION = re.compile(r"^(?:::error::|##\[error\])?ADMISSION_(REJECTED|ERROR):\s*(.*)$")
_SENSITIVE = re.compile(
    r"""@|://|(?:token|secret|password|authorization|bearer|api[_-]?key)["']?\s*[:= ]|"""
    r"\b(?:gh[pousr]_|github_pat_|glpat-|xox[bpars]-|sk-)[\w-]{8,}|"
    r"(?:\d{1,3}\.){3}\d{1,3}|(?<![\w:])(?:(?:[a-f\d]{1,4}:){2}|[a-f\d]{1,4}::|::[a-f\d]{1,4}\b)|"
    r"[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}|[\x00-\x1f\x7f\ud800-\udfff]",
    re.IGNORECASE,
)
SOURCE_EVIDENCE_REJECTED = "来源证据校验失败"
_CAUSES = {
    "skip_baseline": "跳过用例基线不符",
    "default_branch": "默认分支校验失败",
    "signature": "签名校验失败",
    "source_evidence": SOURCE_EVIDENCE_REJECTED,
    "dependency_cooldown": "依赖冷却期未到",
    "dependency_release_unknown": "依赖发布日期未知",
    "admission": "其他准入拒绝",
    "input": "输入或证据不可用",
    "assertion": "断言失败",
    "timeout": "超时",
    "import": "导入失败",
    "name": "名称未定义",
    "fixture": "测试夹具错误",
    "other": "其他测试失败",
    "log_error": "日志不可用",
    "unparsed": "未识别失败原因",
}
_HINTS = {
    "input": "核对 --repo yueops、--base 和 --head 的完整提交哈希，确认本地历史和策略文件可读。",
    "default_branch": "更新本地 master 或 origin/master，确认目标提交已包含在默认分支中。",
    "source_evidence": "核对目标提交的源码清单、签名和跳过用例基线，确保它们绑定到同一份源码。",
    "signature": "使用 git verify-commit 检查目标提交，确认签名密钥在 policy/yueops-owner-signers.json 中。",
    "skip_baseline": "比对跳过用例基线，修复新增或变更的跳过项后重新运行分片检查。",
    "dependency_cooldown": "非安全依赖升级需满 7 天。等待该发布满 7 天，或在提交说明中同时写明 CVE、GHSA 或 PYSEC 编号和包名。",
    "dependency_release_unknown": "无法确定依赖的发布日期，准入失败。提供注入的发布日期登记；日期未知时不得放行。",
    "runtime_required": "继续运行构建流程中的运行时准入检查，确认已绑定的源码输入通过验证。",
    "admission": "核对目标提交的来源证据和准入策略，修复不一致后重新预检。",
}


def admission_cause(reason):
    """Classify the precheck's own messages, including its signature wrapper."""
    if not isinstance(reason, str) or not reason.strip():
        return "unparsed"
    reason = reason.strip()
    for key in ("skip_baseline", "default_branch", "signature", "source_evidence",
                "dependency_cooldown", "dependency_release_unknown"):
        if reason == _CAUSES[key]:
            return key
    if reason.startswith("skip baseline rejects"):
        return "skip_baseline"
    if "dependency_release_unknown" in reason:
        return "dependency_release_unknown"
    if "dependency_cooldown" in reason:
        return "dependency_cooldown"
    if "default branch ref is missing" in reason or "not on the default branch" in reason:
        return "default_branch"
    if "signature" in reason or "not a signed commit" in reason:
        return "signature"
    return "admission"


def admission_log_cause(line: str) -> str | None:
    """Recognize a complete marker, including GitHub's two annotation formats."""
    match = _ADMISSION.fullmatch(line)
    if not match:
        return None
    return "input" if match[1] == "ERROR" else admission_cause(match[2])


def render_summary(fmt, status, counts, stats=None, *, runtime_required=False):
    """Use the same ranked causes for both formats. Never include raw log fields."""
    causes = [{"cause": key, "count": count}
              for key, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))]
    result = {"status": status, "causes": causes}
    if stats is not None:
        result["stats"] = stats
    else:
        # Admission uses fixed codes and hints only. Never interpolate evidence.
        codes = ["runtime_required"] if runtime_required else [row["cause"] for row in causes]
        result["risk"] = "block" if status != "accepted" else "warn" if runtime_required else "pass"
        result["diagnostics"] = [{"code": code, "hint": _HINTS.get(code, _HINTS["admission"])}
                                 for code in codes]
    if fmt == "json":
        return json.dumps(result, sort_keys=True, separators=(",", ":"))
    if stats is not None:
        title = (f"失败运行 {stats['runs']} 次，测试失败项 {stats['clusters']} 个，"
                 f"重复 {stats['recurring_clusters']} 个，疑似偶发 {stats['flakes']} 个")
    else:
        title = {"accepted": "准入通过", "rejected": "准入拒绝", "error": "准入检查出错"}[status]
        if runtime_required:
            return title + "｜" + _HINTS["runtime_required"]
    details = "、".join(f"{_CAUSES[row['cause']]} {row['count']} 次" for row in causes)
    return title + ("｜" + details if details else "")


def rejection(reason, *, concise=False):
    reason = " ".join(str(reason).split())
    if concise or _SENSITIVE.search(reason):
        reason = _CAUSES[admission_cause(reason)]
    line = "ADMISSION_REJECTED: " + reason
    if os.environ.get("GITHUB_ACTIONS") == "true":
        escaped = line.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print("::error::" + escaped, file=sys.stderr)
    else:
        print(line, file=sys.stderr)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a") as stream:
            stream.write(line + "\n")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with Path(output).open("a") as stream:
            stream.write("admission_rejected=true\n")
