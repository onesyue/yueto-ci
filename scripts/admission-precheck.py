#!/usr/bin/env python3
"""Read-only admission: 0 admitted, 1 rejected, 2 invalid invocation/input.

Run from the trusted yueto-ci checkout; --source is the local yueops checkout.
A head commit is admitted when it is on the default branch and signed by
policy/yueops-owner-signers.json. No checkout, source execution or network.
pytest-shards.skip_blob_precheck also has to pass.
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
from admission_diagnostics import admission_summary, rejection
from pytest_shards import policy_history, support


class InvalidRevision(ValueError):
    """An input SHA is malformed, before any policy decision."""


def skip_baseline_rejection(source, head):
    """Replay the shard skip rule. Join and this precheck share that function."""
    lines = policy_history.skip_blob_precheck(source, head)
    if not lines:
        return None
    return False, "skip baseline rejects the head: " + " ".join(lines)


def _decision(source, base, head):
    for revision in (base, head):
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise InvalidRevision("--base and --head must be full commit SHAs")
        support.git(source, "cat-file", "-e", revision + "^{commit}")
    after = support.tree_inputs(source, head)
    # Admit a signed commit on the default branch. A new helper or conftest
    # is not a separate seal. A skip rejection still wins, including when the
    # commit is unsigned, so this precheck sees the same cases join rejects.
    signature_error = None
    rejection_code = "source_evidence_rejected"
    try:
        bound = support.source_evidence.optional(source, head)
        if bound is not None:
            support.source_evidence.validate_baseline(bound, {p: blob for p, (_, blob) in after.items()})
            rejected = skip_baseline_rejection(source, head)
            if rejected is not None:
                return admission_summary(1, "skip_baseline_rejected", rejected[1])
            return admission_summary(0, "source_inputs_bound",
                                     "owner-signed source inputs bound; runtime admission still required")
        rejection_code = "signed_branch_required"
        support.admit_signed_default_branch(source, head)
    except support.EvidenceUnavailable:
        raise
    except ValueError as error:
        signature_error = error
    rejected = skip_baseline_rejection(source, head)
    if rejected is not None:
        return admission_summary(1, "skip_baseline_rejected", rejected[1])
    if signature_error is not None:
        return admission_summary(1, rejection_code,
                                 "source SHA is not a signed commit on the default branch: " + str(signature_error))
    return admission_summary(0, "signed_default_branch", "signed default-branch commit admitted")


def precheck(source, base, head):
    """Keep the original tuple and input exceptions for Python callers."""
    decision = _decision(source, base, head)
    return decision["exit_code"] == 0, decision["message"]


def precheck_summary(source, base, head):
    """Summarize even incomplete local inputs without exposing raw exceptions."""
    try:
        return _decision(source, base, head)
    except InvalidRevision:
        code = "invalid_revision"
    except (support.EvidenceUnavailable, subprocess.CalledProcessError):
        code = "history_unavailable"
    except KeyError:
        code = "missing_required_key"
    except (ValueError, OSError, TypeError):
        code = "invalid_input"
    return admission_summary(2, code, "invalid commits, missing local history or unreadable policy")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", choices=["yueops"], required=True)
    parser.add_argument("--source", type=Path, default=ROOT.parent / "yueops")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--json", action="store_true", help="Print one offline summary without Actions annotations")
    args = parser.parse_args()
    summary = precheck_summary(args.source, args.base, args.head)
    if args.json:
        print(json.dumps(summary, sort_keys=True))
    elif summary["exit_code"] == 2:
        print("ADMISSION_ERROR: " + summary["message"], file=sys.stderr)
    elif summary["exit_code"] == 1:
        rejection(summary["message"])
    else:
        print("ADMISSION_ACCEPTED: " + summary["message"])
    return summary["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
