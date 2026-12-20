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
_CAUSES = {
    "skip_baseline": "跳过用例基线不符",
    "default_branch": "默认分支校验失败",
    "signature": "签名校验失败",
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


def admission_cause(reason):
    """Classify the precheck's own messages, including its signature wrapper."""
    if not isinstance(reason, str) or not reason.strip():
        return "unparsed"
    reason = reason.strip()
    for key in ("skip_baseline", "default_branch", "signature"):
        if reason == _CAUSES[key]:
            return key
    if reason.startswith("skip baseline rejects"):
        return "skip_baseline"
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


def render_summary(fmt, status, counts, stats=None):
    """Use the same ranked causes for both formats. Never include raw log fields."""
    causes = [{"cause": key, "count": count}
              for key, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))]
    result = {"status": status, "causes": causes}
    if stats is not None:
        result["stats"] = stats
    if fmt == "json":
        return json.dumps(result, sort_keys=True, separators=(",", ":"))
    if stats is not None:
        title = (f"失败运行 {stats['runs']} 次，测试失败项 {stats['clusters']} 个，"
                 f"重复 {stats['recurring_clusters']} 个，疑似偶发 {stats['flakes']} 个")
    else:
        title = {"accepted": "准入通过", "rejected": "准入拒绝", "error": "准入检查出错"}[status]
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
