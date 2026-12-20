#!/usr/bin/env python3
"""Read-only admission: 0 admitted, 1 rejected, 2 invalid invocation/input.

Run from the trusted yueto-ci checkout; --source is the local yueops checkout.
A head commit is admitted when it is on the default branch and signed by
policy/yueops-owner-signers.json. No checkout, source execution or network.
pytest-shards.skip_blob_precheck also has to pass.
This is not a substitute for full build validation.
Use --json for attempted checks, violation counts and absent optional inputs.
"""
import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from admission_diagnostics import admission_cause, rejection, render_summary
from pytest_shards import config, policy_history, support


@dataclass
class Diagnostics:
    checked_rules: list[str] = field(default_factory=list)
    violations: dict[str, int] = field(default_factory=dict)
    skipped_inputs: dict[str, int] = field(default_factory=dict)

    def emit(self, status):
        print(json.dumps({
            "status": status, "checked_rules": self.checked_rules,
            "violations": self.violations, "skipped_inputs": self.skipped_inputs,
        }, sort_keys=True))


def skip_baseline_rejection(source, head, *, diagnostics=None):
    """Replay the shard skip rule. Join and this precheck share that function."""
    lines = policy_history.skip_blob_precheck(source, head)
    if not isinstance(lines, list) or not all(isinstance(line, str) and line.strip() for line in lines):
        raise TypeError("跳过用例基线结果格式无效")
    if not lines:
        return None
    if diagnostics is not None:
        diagnostics.violations["skip_baseline"] = len(lines)
    return False, "skip baseline rejects the head: " + " ".join(lines)


def precheck(source, base, head, *, diagnostics=None):
    report = diagnostics if diagnostics is not None else Diagnostics()
    for rule, revision in (("base_commit", base), ("head_commit", head)):
        report.checked_rules.append(rule)
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("--base and --head must be full commit SHAs")
        support.git(source, "cat-file", "-e", revision + "^{commit}")
    report.checked_rules.append("source_tree")
    after = support.tree_inputs(source, head)
    for path, (mode, blob) in after.items():
        if not path or mode not in ("100644", "100755", "120000") or not re.fullmatch(r"[0-9a-f]{40}", blob):
            raise ValueError("invalid source tree entry")
    if config.OPS_SKIP_EVIDENCE not in after:
        report.skipped_inputs["skip_evidence"] = 1
    # Admit a signed commit on the default branch. A new helper or conftest
    # is not a separate seal. A skip rejection still wins, including when the
    # commit is unsigned, so this precheck sees the same cases join rejects.
    signature_error = None
    report.checked_rules.append("source_evidence")
    bound = support.source_evidence.optional(source, head)
    if bound is not None:
        report.checked_rules.append("source_baseline")
        support.source_evidence.validate_baseline(bound, {p: blob for p, (_, blob) in after.items()})
    else:
        report.skipped_inputs["source_evidence"] = 1
        report.checked_rules.append("signed_default_branch")
        try:
            support.admit_signed_default_branch(source, head)
        except (support.EvidenceUnavailable, json.JSONDecodeError, UnicodeError):
            raise
        except ValueError as error:
            signature_error = "source SHA is not a signed commit on the default branch: " + str(error)
            report.violations[admission_cause(signature_error)] = 1
    report.checked_rules.append("skip_baseline")
    rejected = skip_baseline_rejection(source, head, diagnostics=report)
    if rejected is not None:
        return rejected
    if signature_error is not None:
        return False, signature_error
    if bound is not None:
        return True, "owner-signed source inputs bound; runtime admission still required"
    return True, "signed default-branch commit admitted"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    report = Diagnostics()
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error="--json" not in argv)
    parser.add_argument("--repo", choices=["yueops"], required=True)
    parser.add_argument("--source", type=Path, default=ROOT.parent / "yueops")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--summary", choices=("json", "text"), help="输出不含原始证据的准入根因摘要")
    output.add_argument("--json", action="store_true", help="输出脱敏的规则、违规和跳过输入统计")
    try:
        args = parser.parse_args(argv)
    except argparse.ArgumentError:
        report.violations["usage"] = 1
        report.emit("error")
        return 2
    try:
        accepted, reason = precheck(args.source, args.base, args.head, diagnostics=report)
    except (ValueError, OSError, subprocess.SubprocessError, LookupError, TypeError, RecursionError):
        print("ADMISSION_ERROR: invalid commits, missing local history or unreadable policy", file=sys.stderr)
        if args.json:
            report.violations["input"] = 1
            report.emit("error")
        elif args.summary:
            print(render_summary(args.summary, "error", {"input": 1}))
        return 2
    if not accepted:
        cause = admission_cause(reason)
        try:
            rejection(reason, concise=args.json or bool(args.summary))
        except (OSError, ValueError):
            print("ADMISSION_ERROR: 无法写入准入拒绝记录", file=sys.stderr)
        if args.json:
            report.violations.setdefault(cause, 1)
            report.emit("rejected")
        elif args.summary:
            print(render_summary(args.summary, "rejected", {cause: 1}))
        return 1
    if args.json:
        report.emit("accepted")
    else:
        print(render_summary(args.summary, "accepted", {}) if args.summary else "ADMISSION_ACCEPTED: " + reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
