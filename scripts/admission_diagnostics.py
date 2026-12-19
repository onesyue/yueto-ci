"""Stable, single-line admission diagnostics for local callers and Actions."""
import os
import sys
from pathlib import Path

_HINTS = {
    "signed_default_branch": "Continue with full build validation.",
    "source_inputs_bound": "Run runtime admission before relying on the bound source inputs.",
    "skip_baseline_rejected": "Review the head's skip evidence and reconcile it with the skip baseline.",
    "signed_branch_required": "Check the local default branch ref and the head's owner signature.",
    "source_evidence_rejected": "Check the signed source manifest and its matching skip baseline.",
    "invalid_revision": "Supply full 40-character lowercase commit SHAs for --base and --head.",
    "history_unavailable": "Check --source and make both commits and their ancestry available locally.",
    "missing_required_key": "Restore the missing policy or evidence fields from a complete trusted copy.",
    "invalid_input": "Check that the local checkout and policy files are readable and complete.",
}


def admission_summary(exit_code, reason_code, reason):
    """Return a JSON-ready decision. Consumers should branch on codes, never on Git prose."""
    return {
        "status": ("accepted", "rejected", "error")[exit_code],
        "exit_code": exit_code,
        "reason_code": reason_code,
        "message": reason,
        "hint": _HINTS[reason_code],
    }


def rejection(reason):
    line = "ADMISSION_REJECTED: " + " ".join(str(reason).split())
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
