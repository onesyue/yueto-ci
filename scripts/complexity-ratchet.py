#!/usr/bin/env python3
"""Measure a Git checkout against its reviewed complexity and dead-code budgets."""

import argparse
import json
import os
import subprocess
import sys
import tokenize
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO, StringIO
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


def run(repo, *command):
    return subprocess.run(command, cwd=repo, check=True, capture_output=True).stdout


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
            ),
        )


def over_limit(metrics):
    return any(metrics[name] > limit for name, limit in LIMITS.items())


def findings(current, previous, dead, baseline):
    for key, function in current.items():
        budget = baseline["functions"].get(key)
        if budget is not None:
            for metric, value in function.metrics.items():
                if value > budget[metric]:
                    yield metric + "_growth", f"{key}: {metric} grew from {budget[metric]} to {value}"
        elif over_limit(function.metrics) and function != previous.get(key):
            yield "over_limit", f"{key}: new or changed function exceeds limits {function.metrics}"
    for language, count in dead.items():
        budget = baseline["dead_code"][language]
        if count > budget:
            yield language + "_dead_code", f"{language} dead code grew from {budget} to {count}"


def compare(current, previous, dead, baseline):
    return [message for _, message in findings(current, previous, dead, baseline)]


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


def read_json(raw):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("JSON 含重复字段")
            result[key] = value
        return result

    def invalid_constant(_):
        raise ValueError("JSON 含无效数值")

    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=invalid_constant)


def validate_baseline(raw):
    baseline = read_json(raw)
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


def dead_positions(raw):
    packages = read_json(raw)
    if packages is None:
        return
    if not isinstance(packages, list):
        raise ValueError("无效的死代码扫描结果")
    for package in packages:
        if not isinstance(package, dict) or not isinstance(package.get("Funcs"), list):
            raise ValueError("死代码扫描结果缺少函数列表")
        for function in package["Funcs"]:
            pos = function.get("Position") if isinstance(function, dict) else None
            if (not isinstance(pos, dict) or not isinstance(pos.get("File"), str)
                    or not pos["File"] or any(type(pos.get(k)) is not int or pos[k] <= 0
                                              for k in ("Line", "Col"))):
                raise ValueError("死代码扫描结果的位置无效")
            yield pos["File"], pos["Line"], pos["Col"]


def count_dead_code(repo, paths, sources):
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
        output = run(directory, "deadcode", "-test", "-json", target)
        for filename, line, column in dead_positions(output):
            file = directory / filename
            if file in tracked_go:
                dead_go.add((file, line, column))
    return {
        "go": len(dead_go),
        "python": len(scanner.get_unused_code(min_confidence=DEADCODE_MIN_CONFIDENCE)),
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


def comparison_baseline(repo, revision):
    base = (
        run(
            repo,
            "git",
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{revision or 'HEAD'}^{{commit}}",
        )
        .decode()
        .strip()
    )
    entries = run(repo, "git", "ls-tree", base, "--", BASELINE)
    if not entries:
        raise ValueError(
            f"missing {BASELINE} in comparison commit {base}; initialize and review it"
        )
    return base, validate_baseline(run(repo, "git", "show", f"{base}:{BASELINE}"))


def fixture_paths(repo):
    # A plain fixture has no Git index or historical exemptions.
    paths = []
    for path in repo.rglob("*"):
        relative = path.relative_to(repo)
        if not usable_path(relative) or ".git" in relative.parts:
            continue
        if path.is_symlink():
            raise ValueError("样例树不能包含符号链接")
        if path.is_file():
            paths.append(relative.as_posix())
    return sorted(paths)


def scan(args):
    repo = args.repo.resolve()
    baseline_path = repo / BASELINE
    base = None
    if args.summary_json and not (repo / ".git").exists() and args.base is None:
        paths = fixture_paths(repo)
        baseline = validate_baseline(baseline_path.read_bytes())
    else:
        if Path(run(repo, "git", "rev-parse", "--show-toplevel").decode().strip()) != repo:
            raise ValueError("repo must be the root of the target Git checkout")
        if args.init_baseline:
            if baseline_path.exists():
                raise ValueError("baseline already exists")
            baseline = {}
        elif args.update_baseline:
            baseline = validate_baseline(baseline_path.read_bytes())
        else:
            base, baseline = comparison_baseline(repo, args.base)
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
    dead = count_dead_code(repo, paths, sources)
    if not args.summary_json:
        print(f"Scanned {len(sources)} files, {len(current)} functions, dead code {dead}")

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
    elif args.update_baseline:
        updated = shrink(current, dead, baseline)
        baseline_path.write_text(
            json.dumps(updated, indent=2, sort_keys=True) + "\n"
        )
    else:
        candidates = {
            path
            for path, measured in by_path.items()
            if any(
                key not in baseline["functions"] and over_limit(function.metrics)
                for key, function in measured.items()
            )
        }
        previous = previous_functions(repo, base, candidates) if base else {}
        return len(sources), list(findings(current, previous, dead, baseline))
    return len(sources), []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path, help="root of the target Git checkout")
    parser.add_argument("--base", help="comparison commit, default HEAD")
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
    mode.add_argument(
        "--summary-json",
        action="store_true",
        help="离线输出分类统计。无 Git 的样例树使用目录内的基线，所有函数按新增处理",
    )
    args = parser.parse_args()
    try:
        if args.summary_json:
            # Suppress scanner diagnostics, including source excerpts on parse errors.
            os.environ.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GOPROXY="off",
                              GOVCS="*:off", GOTOOLCHAIN="local")
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                checked, violations = scan(args)
        else:
            checked, violations = scan(args)
            for _, message in violations:
                print(message)
        buckets = Counter(kind for kind, _ in violations)
        code = int(bool(violations))
    except (
        OSError,
        ValueError,
        SyntaxError,
        RecursionError,
        subprocess.CalledProcessError,
        ImportError,
        KeyError,
        TypeError,
    ) as error:
        if not args.summary_json:
            print(f"Quality ratchet could not complete: {error}", file=sys.stderr)
        checked, buckets, code = 0, {"input_error": 1}, 2
    if args.summary_json:
        print(json.dumps({"tool": "complexity-ratchet", "checked": checked,
                          "buckets": buckets, "exit_code": code}, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
