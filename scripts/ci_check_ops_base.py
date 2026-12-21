"""Resolve the YueOps migration_base through root's signed-desired reader."""
from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import GH_API_TIMEOUT_SECONDS, GIT_REV_PARSE_SHORT_TIMEOUT_SECONDS

SHA40 = re.compile(r"[0-9a-f]{40}")
OPS_MEMBERS = ("yueops-web", "yue-bot", "checkin-api")


def _desired_ops_revision(reader: object, record: dict, checkout: Path | None) -> str:
    try:
        revision = reader.desired_revision(record, "yueops")  # type: ignore[attr-defined]
    except Exception:
        if (
            checkout is None
            or not (checkout / ".git").exists()
            or not hasattr(reader, "desired_entry")
            or not hasattr(reader, "ancestry")
        ):
            raise
        revs = [str(reader.desired_entry(record, name)["revision"]) for name in OPS_MEMBERS]  # type: ignore[attr-defined]
        if any(SHA40.fullmatch(rev) is None for rev in revs):
            raise ValueError("signed desired Ops revision must be an exact commit SHA") from None
        distinct = sorted(set(revs))
        newest = [
            cand
            for cand in distinct
            if all(reader.ancestry(checkout, other, cand) in ("same", "ancestor") for other in distinct)  # type: ignore[attr-defined]
        ]
        if len(newest) != 1:
            raise ValueError("cannot establish unique signed desired Ops revision") from None
        revision = newest[0]
    if not isinstance(revision, str) or SHA40.fullmatch(revision) is None:
        raise ValueError("signed desired Ops revision must be an exact commit SHA")
    return revision


def desired_ops(root: Path, checkout: Path | None = None) -> str:
    path = root / "scripts/release-yaml.py"
    if not path.is_file():
        raise ValueError("set YUETO_ROOT to the root checkout containing scripts/release-yaml.py")
    spec = importlib.util.spec_from_file_location("ci_check_release_yaml_ops", path)
    if spec is None or spec.loader is None:
        raise ValueError("root signed-desired reader is unavailable")
    previous_root = os.environ.get("YUETO_ROOT")
    os.environ["YUETO_ROOT"] = str(root.resolve())
    try:
        reader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reader)
        record, snapshot = reader.verified_desired()
        revision = _desired_ops_revision(reader, record, checkout)
        reader.assert_desired_unchanged(snapshot)
        return revision
    finally:
        if previous_root is None:
            os.environ.pop("YUETO_ROOT", None)
        else:
            os.environ["YUETO_ROOT"] = previous_root


def is_ancestor_or_equal(base: str, candidate: str, root: Path, checkout: Path | None = None) -> bool:
    if SHA40.fullmatch(base) is None or SHA40.fullmatch(candidate) is None:
        raise ValueError("revisions must be exact 40-hex commit SHAs")
    if base == candidate:
        return True
    seen: set[Path] = set()
    for repo in (checkout, root / "yueops"):
        if repo is None:
            continue
        resolved = repo.resolve()
        if resolved in seen or not (repo / ".git").exists():
            continue
        seen.add(resolved)
        has_base = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{base}^{{commit}}"],
            capture_output=True,
            timeout=GIT_REV_PARSE_SHORT_TIMEOUT_SECONDS,
            check=False,
        )
        has_candidate = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{candidate}^{{commit}}"],
            capture_output=True,
            timeout=GIT_REV_PARSE_SHORT_TIMEOUT_SECONDS,
            check=False,
        )
        if has_base.returncode == 0 and has_candidate.returncode == 0:
            check = subprocess.run(
                ["git", "-C", str(repo), "merge-base", "--is-ancestor", base, candidate],
                capture_output=True,
                timeout=GIT_REV_PARSE_SHORT_TIMEOUT_SECONDS,
                check=False,
            )
            if check.returncode == 0:
                return True
            if check.returncode == 1:
                return False
    compared = subprocess.run(
        [
            "gh",
            "api",
            "--method",
            "GET",
            f"repos/onesyue/yueops/compare/{base}...{candidate}",
            "--jq",
            ".status // empty",
        ],
        capture_output=True,
        text=True,
        timeout=GH_API_TIMEOUT_SECONDS,
        check=False,
    )
    return compared.returncode == 0 and compared.stdout.strip() in {"ahead", "identical"}


def resolve_ops_base(root: Path, candidate: str, checkout: Path | None = None) -> str:
    if not isinstance(candidate, str) or SHA40.fullmatch(candidate) is None:
        raise ValueError("candidate revision must be an exact commit SHA")
    base = desired_ops(root, checkout=checkout)
    if not is_ancestor_or_equal(base, candidate, root, checkout=checkout):
        raise ValueError(f"signed desired Ops {base} is not an ancestor of {candidate}")
    return base


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--checkout", default="")
    args = parser.parse_args()
    checkout = Path(args.checkout) if args.checkout else None
    try:
        print(resolve_ops_base(args.root, args.candidate, checkout=checkout))
    except Exception as error:
        print(f"ci-check: signed Ops desired base unavailable: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
