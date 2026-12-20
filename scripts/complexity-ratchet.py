#!/usr/bin/env python3
"""Measure a Git checkout against its reviewed complexity and dead-code budgets."""

import argparse
import json
import subprocess
import sys
import tokenize
from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
from pathlib import Path

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import (
    COMPLEXITY_CCN_LIMIT,
    COMPLEXITY_NLOC_LIMIT,
    DEADCODE_MIN_CONFIDENCE,
)

BASELINE = ".quality/complexity-baseline.json"
LIMITS = {"ccn": COMPLEXITY_CCN_LIMIT, "nloc": COMPLEXITY_NLOC_LIMIT}
DEAD_CODE = ("go", "python")
EXTENSIONS = {".py", ".go", ".ts", ".tsx", ".dart"}
EXCLUDED_DIRS = {".venv", "venv", "vendor", "node_modules", ".dart_tool"}


@dataclass(frozen=True)
class Function:
    metrics: dict[str, int]
    fingerprint: str
    # Moving an unchanged function within a file must not count as an edit.
    path: str = field(default="", compare=False)
    line: int = field(default=0, compare=False)


def run(repo, *command):
    return subprocess.run(command, cwd=repo, check=True, stdout=subprocess.PIPE).stdout


def functions(path, source):
    import lizard

    lines = source.splitlines(keepends=True)
    occurrences = Counter()
    for function in lizard.analyze_file.analyze_source_code(path, source).function_list:
        name = function.long_name
        occurrences[name] += 1
        key = f"{path}::{name}#{occurrences[name]}"
        body = "".join(lines[function.start_line - 1 : function.end_line])
        yield (
            key,
            Function(
                {"ccn": function.cyclomatic_complexity, "nloc": function.nloc},
                sha256(body.encode()).hexdigest(),
                path,
                function.start_line,
            ),
        )


def over_limit(metrics):
    return any(metrics[name] > limit for name, limit in LIMITS.items())


def excess(limit, current):
    return {"limit": limit, "current": current, "delta": current - limit}


def compare(current, previous, dead, baseline):
    violations = []
    for key, function in current.items():
        budget = baseline["functions"].get(key)
        if budget is None:
            if not over_limit(function.metrics) or function == previous.get(key):
                continue
            budget = LIMITS
            reason = "changed" if key in previous else "new"
        else:
            reason = "budget_growth"
        for metric in LIMITS:
            value = function.metrics[metric]
            if value > budget[metric]:
                violations.append(
                    {
                        "path": function.path,
                        "line": function.line,
                        "function": key.removeprefix(f"{function.path}::"),
                        "reason": reason,
                        "metric": metric,
                        **excess(budget[metric], value),
                    }
                )
    for language, count in sorted(dead.items()):
        budget = baseline["dead_code"][language]
        if count > budget:
            violations.append({"language": language, **excess(budget, count)})
    return violations


def group_violations(violations, dead_by_file):
    files = {}
    dead_code = {}
    for violation in violations:
        row = violation.copy()
        if "language" in row:
            language = row.pop("language")
            row["by_file"] = dict(sorted(dead_by_file[language].items()))
            dead_code[language] = row
        else:
            files.setdefault(row.pop("path"), []).append(row)
    for rows in files.values():
        rows.sort(key=lambda row: (row["line"], row["function"], row["metric"]))
    return {"files": files, "dead_code": dead_code}


def describe_excess(row):
    return f"{row['current']} > {row['limit']} (+{row['delta']})"


def print_report(report, as_json):
    if as_json:
        print(json.dumps(report, sort_keys=True))
        return
    summary = report["summary"]
    print(
        f"Scanned {summary['files']} files, {summary['functions']} functions, "
        f"dead code {summary['dead_code']}"
    )
    for path, rows in sorted(report["files"].items()):
        print(f"{path}:")
        for row in rows:
            reason = row["reason"].replace("_", " ")
            print(
                f"  L{row['line']} {row['function']} ({reason}): "
                f"{row['metric']} {describe_excess(row)}"
            )
    for language, row in report["dead_code"].items():
        print(f"{language} dead code: {describe_excess(row)}")
        for path, count in row["by_file"].items():
            print(f"  {path}: {count} current")


def shrink(current, dead, baseline):
    return {
        "functions": {
            key: {
                metric: min(value, budget[metric])
                for metric, value in current[key].metrics.items()
            }
            for key, budget in baseline["functions"].items()
            if key in current and over_limit(current[key].metrics)
        },
        "dead_code": {
            language: min(count, baseline["dead_code"][language])
            for language, count in dead.items()
        },
    }


def validate_baseline(raw):
    baseline = json.loads(raw)
    if not isinstance(baseline, dict) or set(baseline) != {"functions", "dead_code"}:
        raise ValueError("expected functions and dead_code baseline objects")

    def validate_counts(counts, keys):
        if not isinstance(counts, dict) or set(counts) != set(keys):
            raise ValueError(f"expected baseline counters {', '.join(keys)}")
        if any(type(value) is not int or value < 0 for value in counts.values()):
            raise ValueError("baseline counters must be nonnegative integers")

    if not isinstance(baseline["functions"], dict):
        raise TypeError("expected function budgets object")
    for metrics in baseline["functions"].values():
        validate_counts(metrics, LIMITS)
    validate_counts(baseline["dead_code"], DEAD_CODE)
    return baseline


def usable_path(path):
    return not EXCLUDED_DIRS.intersection(Path(path).parts)


def tracked_paths(repo):
    output = run(repo, "git", "ls-files", "-z")
    return sorted(
        {path for path in output.decode().split("\0") if path and usable_path(path)}
    )


def read_source(repo, path):
    if Path(path).suffix == ".py":
        with tokenize.open(repo / path) as source:
            return source.read()
    return (repo / path).read_text(encoding="utf-8")


def dead_code_by_file(repo, paths, sources):
    from vulture import Vulture
    from vulture.utils import ExitCode

    scanner = Vulture()
    for path, source in sources.items():
        if Path(path).suffix == ".py":
            scanner.scan(source, filename=path)
    if scanner.exit_code != ExitCode.NoDeadCode:
        raise ValueError("vulture could not scan all Python files")

    go_files = {Path(path) for path in sources if Path(path).suffix == ".go"}
    modules = {Path(path).parent for path in paths if Path(path).name == "go.mod"}
    targets = [(repo / module, "./...") for module in sorted(modules)]
    targets.extend(
        (repo, f"./{path.as_posix()}")
        for path in sorted(go_files)
        if modules.isdisjoint(path.parents)
    )
    tracked_go = {repo / path for path in go_files}
    dead_go = set()
    for directory, target in targets:
        packages = json.loads(run(directory, "deadcode", "-test", "-json", target))
        for package in packages or []:
            for function in package["Funcs"]:
                position = function["Position"]
                file = directory / position["File"]
                if file in tracked_go:
                    dead_go.add((file, position["Line"], position["Col"]))
    return {
        "go": Counter(file.relative_to(repo).as_posix() for file, _, _ in dead_go),
        "python": Counter(
            str(item.filename)
            for item in scanner.get_unused_code(min_confidence=DEADCODE_MIN_CONFIDENCE)
        ),
    }


def previous_functions(repo, base, candidates):
    if not candidates:
        return {}
    tree = run(repo, "git", "ls-tree", "-r", "--name-only", "-z", base)
    base_paths = set(tree.decode().split("\0"))
    previous = {}
    for path in sorted(candidates & base_paths):
        raw = run(repo, "git", "show", f"{base}:{path}")
        encoding = "utf-8"
        if Path(path).suffix == ".py":
            encoding, _ = tokenize.detect_encoding(BytesIO(raw).readline)
        source = raw.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
        previous.update(functions(path, source))
    return previous


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path, help="root of the target Git checkout")
    parser.add_argument("--base", help="comparison commit, default HEAD")
    parser.add_argument(
        "--json", action="store_true", help="emit one JSON report on stdout"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--init-baseline",
        action="store_true",
        help="create the first reviewed baseline",
    )
    mode.add_argument(
        "--update-baseline",
        action="store_true",
        help="remove or shrink existing budgets",
    )
    args = parser.parse_args()

    try:
        repo = args.repo.resolve()
        if (
            Path(run(repo, "git", "rev-parse", "--show-toplevel").decode().strip())
            != repo
        ):
            raise ValueError("repo must be the root of the target Git checkout")
        baseline_path = repo / BASELINE
        base = None
        if args.init_baseline or args.update_baseline:
            if args.init_baseline and baseline_path.exists():
                raise ValueError("baseline already exists")
            baseline = (
                validate_baseline(baseline_path.read_bytes())
                if args.update_baseline
                else {}
            )
        else:
            base = (
                run(
                    repo,
                    "git",
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    f"{args.base or 'HEAD'}^{{commit}}",
                )
                .decode()
                .strip()
            )
            entries = run(repo, "git", "ls-tree", base, "--", BASELINE)
            if not entries:
                raise ValueError(
                    f"missing {BASELINE} in comparison commit {base}; initialize and review it"
                )
            baseline = validate_baseline(run(repo, "git", "show", f"{base}:{BASELINE}"))

        paths = tracked_paths(repo)
        sources = {
            path: read_source(repo, path)
            for path in paths
            if Path(path).suffix in EXTENSIONS and not (repo / path).is_symlink()
        }
        if not sources:
            raise ValueError("no supported tracked source files")
        by_path = {
            path: dict(functions(path, source)) for path, source in sources.items()
        }
        current = {
            key: value
            for measured in by_path.values()
            for key, value in measured.items()
        }
        dead_by_file = dead_code_by_file(repo, paths, sources)
        dead = {lang: sum(counts.values()) for lang, counts in dead_by_file.items()}
        violations = []

        if args.init_baseline:
            updated = {
                "functions": {
                    key: function.metrics
                    for key, function in current.items()
                    if over_limit(function.metrics)
                },
                "dead_code": dead,
            }
            baseline_path.parent.mkdir(parents=True, exist_ok=True)
            with baseline_path.open("x") as output:
                output.write(json.dumps(updated, indent=2, sort_keys=True) + "\n")
            status = "initialized"
        elif args.update_baseline:
            updated = shrink(current, dead, baseline)
            baseline_path.write_text(
                json.dumps(updated, indent=2, sort_keys=True) + "\n"
            )
            status = "updated"
        else:
            candidates = {
                path
                for path, measured in by_path.items()
                if any(
                    key not in baseline["functions"] and over_limit(function.metrics)
                    for key, function in measured.items()
                )
            }
            violations = compare(
                current, previous_functions(repo, base, candidates), dead, baseline
            )
            status = "fail" if violations else "pass"
        report = {
            "status": status,
            "base": base,
            "summary": {
                "files": len(sources),
                "functions": len(current),
                "dead_code": dead,
            },
            **group_violations(violations, dead_by_file),
        }
        print_report(report, args.json)
        return int(bool(violations))
    except (
        OSError,
        SyntaxError,
        ValueError,
        subprocess.CalledProcessError,
        ImportError,
        KeyError,
        TypeError,
    ) as error:
        if args.json:
            print(json.dumps({"status": "error", "error": str(error)}, sort_keys=True))
        else:
            print(f"Quality ratchet could not complete: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
