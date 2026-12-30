#!/usr/bin/env python3
"""Run discovered policy modules and script test suites in parallel processes.

The target list is every ``test_*.py`` under ``tests/`` plus every tracked
``scripts/**/test_*.py`` and ``scripts/**/test-*.py`` suite. A new file runs
without a workflow edit, and any tracked Python test file that would escape
discovery fails the run closed.
"""

from __future__ import annotations

import argparse
import ast
import importlib.metadata
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_TOOLS = ("bash", "curl", "git", "go", "gpg", "gpgv", "jq", "node", "sha256sum", "tar")


def discovered_modules(directory: Path) -> list[str]:
    return sorted(path.stem for path in directory.glob("test_*.py") if path.is_file())


def _is_git_worktree(root: Path) -> bool:
    probe = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0 and probe.stdout.strip() == "true"


def _is_script_test_name(name: str) -> bool:
    return name.endswith(".py") and (
        name.startswith(("test_", "test-")) or name.endswith(("_test.py", "-test.py"))
    )


def discovered_script_tests(root: Path) -> list[str]:
    scripts_dir = root / "scripts"
    if not scripts_dir.is_dir():
        return []
    if _is_git_worktree(root):
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", "scripts"],
            capture_output=True,
            check=True,
        )
        found = [
            rel
            for raw in listed.stdout.split(b"\0")
            if raw
            for rel in (os.fsdecode(raw),)
            if _is_script_test_name(Path(rel).name) and (root / rel).is_file()
        ]
        return sorted(set(found))
    return sorted(
        path.relative_to(root).as_posix()
        for path in scripts_dir.rglob("*.py")
        if path.is_file() and _is_script_test_name(path.name)
    )


def discovered_targets(directory: Path, cwd: Path | None = None) -> list[str]:
    targets = discovered_modules(directory)
    if cwd is not None and directory.resolve() == (cwd.resolve() / "tests"):
        targets.extend(discovered_script_tests(cwd.resolve()))
    return targets


def _defines_python_tests(path: Path) -> bool:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return True
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            return True
        if isinstance(node, ast.ClassDef) and any(
            (isinstance(base, ast.Name) and base.id == "TestCase")
            or (isinstance(base, ast.Attribute) and base.attr == "TestCase")
            for base in node.bases
        ):
            return True
    return False


def escaped_tracked_tests(root: Path, discovered: set[str] | None = None) -> list[str]:
    if not _is_git_worktree(root):
        return []
    listed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--", "*.py", "**/*.py"],
        capture_output=True,
        check=False,
    )
    if listed.returncode != 0:
        return ["<git-ls-files-failed>"]
    if discovered is None:
        discovered = set(discovered_targets(root / "tests", root))
    escaped: list[str] = []
    for raw in listed.stdout.split(b"\0"):
        if not raw:
            continue
        rel = os.fsdecode(raw)
        candidate = root / rel
        if not candidate.is_file():
            continue
        name = candidate.name
        if "test" not in candidate.stem.lower():
            continue
        if rel.startswith("tests/") and Path(rel).parent == Path("tests") and name.startswith("test_"):
            if candidate.stem in discovered:
                continue
        elif rel in discovered:
            continue
        if _is_script_test_name(name) or _defines_python_tests(candidate):
            escaped.append(rel)
    return sorted(set(escaped))


def _run_module(directory: Path, cwd: Path, name: str) -> tuple[str, int, str, float]:
    started = time.monotonic()
    if name.endswith(".py"):
        scripts_path = str(cwd / "scripts")
        existing_py = os.environ.get("PYTHONPATH", "")
        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": f"{scripts_path}{os.pathsep}{existing_py}" if existing_py else scripts_path,
        }
        command = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            str(cwd / name),
        ]
    else:
        env = None
        command = [
            sys.executable,
            "-m",
            "unittest",
            "discover",
            "-s",
            str(directory),
            "-p",
            f"{name}.py",
            "-v",
        ]
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        return name, 1, str(error), time.monotonic() - started
    return name, result.returncode, result.stdout + result.stderr, time.monotonic() - started


def run_policy_tests(
    directory: Path, *, cwd: Path | None = None, workers: int | None = None,
    names: list[str] | None = None, timings: list[dict] | None = None,
) -> int:
    directory = directory.resolve()
    cwd = (cwd or directory).resolve()
    full_discovery = names is None
    if names is None:
        names = discovered_targets(directory, cwd)
    if full_discovery and directory == (cwd / "tests"):
        escaped = escaped_tracked_tests(cwd, set(names))
        if escaped:
            print(f"escaped tracked policy test files: {', '.join(escaped)}", file=sys.stderr)
            return 1
    if not names:
        print("policy discovery found no tests", file=sys.stderr)
        return 1
    if workers is None:
        workers = os.cpu_count() or 1
    workers = max(1, min(int(workers), len(names)))
    schedule = list(names)
    if len(schedule) > 4:
        def _target_weight(item: str) -> tuple[int, str]:
            path = cwd / item if item.endswith(".py") else directory / f"{item}.py"
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            return (-size, item)

        schedule.sort(key=_target_weight)
    failures = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_run_module, directory, cwd, name) for name in schedule]
        for future in as_completed(futures):
            name, code, output, seconds = future.result()
            if timings is not None:
                timings.append({"kind": "module", "name": name, "exit_code": code,
                                "duration_seconds": seconds})
            if code == 0:
                print(f"ok {name}", flush=True)
                continue
            failures += 1
            print(f"FAIL {name} exit={code}", flush=True)
            if output:
                print(output, end="" if output.endswith("\n") else "\n", flush=True)
    if failures:
        print(
            f"policy tests failed: {failures} of {len(names)} modules",
            file=sys.stderr,
        )
        return 1
    print(f"policy tests ok: {len(names)} modules", flush=True)
    return 0


def check_tools(root: Path) -> int:
    for line in (root / "requirements-policy.txt").read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, expected = line.split()[0].split("==")
        try:
            installed = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            installed = "missing"
        if installed != expected:
            print(f"policy requires {name}=={expected} (found {installed})", file=sys.stderr)
            return 2

    import yaml

    workflow = yaml.safe_load((root / ".github/workflows/policy-ci.yml").read_text())
    for step in workflow["jobs"]["policy"]["steps"]:
        pins = step.get("with", {})
        if "python-version" in pins:
            version = f"{sys.version_info.major}.{sys.version_info.minor}"
            if version != pins["python-version"]:
                print(f"policy requires Python {pins['python-version']} (found {version})", file=sys.stderr)
                return 2
        if "go-version" in pins:
            result = subprocess.run(["go", "env", "GOVERSION"], capture_output=True, text=True, check=False)
            if result.returncode or result.stdout.strip() != "go" + pins["go-version"]:
                print(f"policy requires Go {pins['go-version']} on PATH", file=sys.stderr)
                return 2
    return 0


def changed_modules(root: Path) -> list[str]:
    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", *args], cwd=root)

    # Include committed branch changes, the index, working tree and new files.
    # A local-only or shallow checkout can still check its working tree.
    base = subprocess.run(["git", "merge-base", "HEAD", "origin/master"], cwd=root,
                          capture_output=True, text=True, check=False)
    revision = base.stdout.strip() if base.returncode == 0 else "HEAD"
    paths = (git("diff", "--no-renames", "--name-only", "-z", revision) +
             git("ls-files", "--others", "--exclude-standard", "-z"))
    changed = {Path(os.fsdecode(path)) for path in paths.split(b"\0") if path}
    changed_dirs = {path.parent for path in changed}
    changed_packages = {
        path.parts[1]
        for path in changed
        if len(path.parts) >= 3 and path.parts[0] == "scripts"
    }
    names = {path.name for path in changed} | changed_packages
    selected = {"test_check_policy_entry"}
    for module in (root / "tests").glob("test_*.py"):
        if module.relative_to(root) in changed:
            selected.add(module.stem)
            continue
        source = module.read_text()
        if any(name in source for name in names):
            selected.add(module.stem)
    for rel in discovered_script_tests(root):
        script_test = root / rel
        if Path(rel) in changed or Path(rel).parent in changed_dirs:
            selected.add(rel)
            continue
        source = script_test.read_text(encoding="utf-8")
        if any(name in source for name in names):
            selected.add(rel)
    return sorted(selected)


def run_checks(args, timings=None) -> int:
    missing = [tool for tool in REQUIRED_TOOLS if shutil.which(tool) is None]
    if missing:
        print(f"policy toolchain missing required executables: {', '.join(missing)}", file=sys.stderr)
        return 2
    if args.check_toolchain:
        return 0
    if args.check_tools:
        return check_tools(ROOT)
    names = changed_modules(ROOT) if args.changed else None
    return run_policy_tests(ROOT / "tests", cwd=ROOT, names=names, timings=timings)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--check-toolchain", action="store_true", help="Check required executables")
    options.add_argument("--check-tools", action="store_true")
    options.add_argument("--changed", action="store_true")
    parser.add_argument("--profile", action="store_true", help="Display the timing report")
    parser.add_argument("--timings", type=Path, help="Save module timings to a new JSONL file")
    parser.add_argument("--json", action="store_true", help="Print the timing summary as JSON")
    parser.add_argument("--top", type=int, help="Number of slowest checks to show")
    parser.add_argument("--budget-seconds", type=float, help="Warn above this per-check duration")
    args = parser.parse_args()
    profile = args.profile or args.json or args.top is not None or args.budget_seconds is not None
    if (profile or args.timings) and (args.check_toolchain or args.check_tools):
        parser.error("timing options require a test run")
    if not profile and not args.timings:
        return run_checks(args)

    # The image build copies this runner alone for --check-toolchain.
    import gate_timing

    gate_timing.validate_options(parser, args)
    records = []
    started = time.monotonic()
    with redirect_stdout(sys.stderr if args.json else sys.stdout):
        code = run_checks(args, records)
    elapsed = time.monotonic() - started
    if args.timings:
        gate_timing.save_records(args.timings, records)
    if profile:
        gate_timing.report(args, records, 0, code, elapsed)
    return code


if __name__ == "__main__":
    sys.exit(main())
