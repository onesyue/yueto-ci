#!/usr/bin/env python3
"""Read-only admission: 0 admitted, 1 rejected, 2 invalid invocation/input.

Run from the trusted yueto-ci checkout; --source is the local yueops checkout.
A head commit is admitted when it is on the default branch and signed by
policy/yueops-owner-signers.json. No checkout, source execution or network.
pytest-shards.skip_blob_precheck also has to pass. A non-security dependency
upgrade must be at least 7 days old. An unknown release date fails closed
as UNKNOWN. CVE, GHSA, and PYSEC citations are exempt. The release-date
lookup is injected, and the default lookup does not use the network.
This is not a substitute for full build validation.
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from admission_diagnostics import (
    SOURCE_EVIDENCE_REJECTED,
    admission_cause,
    rejection,
    render_summary,
)
from pytest_shards import policy_history, support
from dependency_cooldown import check_range, load_release_registry

RUNTIME_REQUIRED = "owner-signed source inputs bound; runtime admission still required"


def skip_baseline_rejection(source, head):
    """Replay the shard skip rule. Join and this precheck share that function."""
    lines = policy_history.skip_blob_precheck(source, head)
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        raise TypeError("跳过用例基线结果格式无效")
    if not lines:
        return None
    return False, "skip baseline rejects the head: " + " ".join(lines)


def precheck(source, base, head, *, release_lookup=None, now=None):
    for revision in (base, head):
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("--base and --head must be full commit SHAs")
        support.git(source, "cat-file", "-e", revision + "^{commit}")
    after = support.tree_inputs(source, head)
    # Admit a signed commit on the default branch. A new helper or conftest
    # is not a separate seal. A skip rejection still wins, including when the
    # commit is unsigned, so this precheck sees the same cases join rejects.
    policy_rejection = None
    accepted_reason = "signed default-branch commit admitted"
    try:
        bound = support.source_evidence.optional(source, head)
        if bound is not None:
            support.source_evidence.validate_baseline(bound, {p: blob for p, (_, blob) in after.items()})
            accepted_reason = RUNTIME_REQUIRED
        else:
            support.admit_signed_default_branch(source, head)
    except (support.EvidenceUnavailable, json.JSONDecodeError, UnicodeError):
        raise
    except support.source_evidence.Rejected:
        policy_rejection = SOURCE_EVIDENCE_REJECTED
    except ValueError as error:
        policy_rejection = "source SHA is not a signed commit on the default branch: " + str(error)
    rejected = skip_baseline_rejection(source, head)
    if rejected is not None:
        return rejected
    if policy_rejection is not None:
        return False, policy_rejection
    admitted, why = check_range(
        source, base, head, git=support.git, now=now, release_lookup=release_lookup,
    )
    if not admitted:
        return False, why
    return True, accepted_reason


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    as_json = "--json" in argv
    parser = argparse.ArgumentParser(
        description=__doc__, add_help=not as_json, exit_on_error=not as_json, allow_abbrev=not as_json,
    )
    parser.add_argument("--repo", choices=["yueops"], required=True)
    parser.add_argument("--source", type=Path, default=ROOT.parent / "yueops")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--release-registry", type=Path,
                        help="injected release-date registry; unknown dates still fail closed")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--summary", choices=("json", "text"), help="输出不含原始证据的准入根因摘要")
    output.add_argument("--json", dest="summary", action="store_const", const="json",
                        help="输出准入结果、风险等级和修复建议，等同于 --summary json")
    try:
        args = parser.parse_args(argv)
    except argparse.ArgumentError:
        print(render_summary("json", "error", {"input": 1}))
        return 2
    try:
        lookup = load_release_registry(args.release_registry) if args.release_registry else None
        kwargs = {} if lookup is None else {"release_lookup": lookup}
        accepted, reason = precheck(args.source, args.base, args.head, **kwargs)
    except (ValueError, OSError, subprocess.SubprocessError, LookupError, TypeError, RecursionError) as error:
        print("ADMISSION_ERROR: invalid commits, missing local history or unreadable policy", file=sys.stderr)
        if args.summary:
            cause = "source_evidence" if isinstance(error, support.source_evidence.Rejected) else "input"
            print(render_summary(args.summary, "error", {cause: 1}))
        return 2
    if not accepted:
        cause = admission_cause(reason)
        try:
            rejection(reason, concise=bool(args.summary))
        except (OSError, ValueError):
            print("ADMISSION_ERROR: 无法写入准入拒绝记录", file=sys.stderr)
        if args.summary:
            print(render_summary(args.summary, "rejected", {cause: 1}))
        return 1
    if args.summary:
        print(render_summary(args.summary, "accepted", {}, runtime_required=reason == RUNTIME_REQUIRED))
    else:
        print("ADMISSION_ACCEPTED: " + reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
