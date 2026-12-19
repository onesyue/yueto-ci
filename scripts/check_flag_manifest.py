#!/usr/bin/env python3
"""Check reviewed CI defaults against workflow env, repository vars and shell defaults."""

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

if __package__:
    from .check_step_timeouts import load_workflow
else:
    from check_step_timeouts import load_workflow

ROOT = Path(__file__).resolve().parents[1]
SWITCH_NAME = re.compile(r"ENABLE|DISABLE|REQUIRE|SKIP|FORCE|_MODE", re.I)
SWITCH_VALUES = {"0", "1", "true", "false", "yes", "no", "on", "off"}
SHELL_DEFAULT = re.compile(r"\$\{([A-Za-z_]\w*):-(.*?)\}")
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
# Skip expression string literals, including Actions' doubled single quotes.
VAR_TOKEN = re.compile(
    r"'(?:[^']|'')*'|(?<![\w.])vars\s*(?:\.\s*(\w+)|\[\s*'([\w]+)'\s*\]|(?=\[))", re.I
)
FALLBACK = re.compile(r"\s*\)*\s*\|\|\s*")
LITERAL = re.compile(r"'((?:[^']|'')*)'|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false)(?![\w.])", re.I)


def workflow_fields(text):
    """Inspect block and flow mappings alike, never parsing shell text as YAML."""
    def visit(value, keys):
        key = keys[-1] if keys else ""
        if key == "env" and not isinstance(value, dict):
            raise ValueError("环境变量必须是映射")
        if keys[-2:-1] == ("env",) and not isinstance(value, str):
            raise ValueError("环境变量必须是标量")
        if keys == ("run",) and not isinstance(value, str):
            raise ValueError("步骤命令必须是标量")
        if isinstance(value, dict):
            for name, item in value.items():
                yield from visit(item, keys + (name,))
        elif isinstance(value, list):
            for item in value:
                yield from visit(item, ())
        else:
            yield keys, value

    yield from visit(load_workflow(text), ())


def variable_defaults(expression):
    for token in VAR_TOKEN.finditer(expression):
        if token[0].startswith("'"):
            continue
        name = token[1] or token[2]
        if name is None:
            raise ValueError("dynamic vars lookup has no reviewable variable name")
        fallback = FALLBACK.match(expression, token.end())
        value = ""
        if fallback:
            literal = LITERAL.match(expression, fallback.end())
            if not literal:
                raise ValueError(f"vars.{name} has a nonliteral fallback")
            value = literal[2] if literal[1] is None else literal[1].replace("''", "'")
        yield "vars." + name.upper(), value


def shell_defaults(text):
    for line in text.splitlines():
        if not line.lstrip().startswith("#"):
            yield from SHELL_DEFAULT.findall(re.split(r"\s+#", line, maxsplit=1)[0])


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("清单含重复字段")
        result[key] = value
    return result


def invalid_constant(_):
    raise ValueError("清单含无效的 JSON 数值")


def reviewed_defaults(root):
    manifest = json.loads((root / "policy/flags.json").read_text(encoding="utf-8"),
                          object_pairs_hook=unique_object, parse_constant=invalid_constant)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("flags"), list):
        raise ValueError("清单缺少开关列表")
    rows = manifest["flags"]
    expected = {}
    inputs = {}
    names = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("清单行必须是对象")
        name, default = row.get("name"), row.get("default")
        if (not isinstance(name, str) or not name.strip() or not isinstance(default, str)
                or row.get("kind") not in ("switch", "value")):
            raise ValueError("清单行无效")
        if "input" in row and (not isinstance(row["input"], str) or not row["input"].strip()):
            raise ValueError("清单输入名称无效")
        if not (row.get("workflows") or row.get("scripts")):
            raise ValueError(f"{name} has no source")
        names.add(name)
        for folder, sources in [(".github/workflows", row.get("workflows", [])),
                                ("scripts", row.get("scripts", []))]:
            if not isinstance(sources, list):
                raise ValueError("清单来源必须是列表")
            for source in sources:
                if not isinstance(source, str) or not source or Path(source).name != source:
                    raise ValueError("清单来源必须是文件名")
                path = Path(folder, source)
                if (path, name) in expected:
                    raise ValueError(f"duplicate row for {path} {name}")
                expected[path, name] = default
                if "input" in row:
                    inputs[path, name] = row["input"]
                    binding = path, "inputs." + row["input"]
                    if binding in expected:
                        raise ValueError("重复的工作流输入")
                    expected[binding] = default
    if not expected:
        raise ValueError("empty flag manifest")

    return expected, inputs, names


def inspect_manifest(root):
    expected, inputs, names = reviewed_defaults(root)
    seen = set()
    errors = {}

    def observe(path, name, value):
        key = path, name
        if key not in expected:
            errors[f"{path}: {name} has no manifest row"] = "unreviewed"
        elif expected[key] != value:
            errors[f"{path}: {name} differs from its reviewed default"] = "default_drift"
        seen.add(key)

    def check_shell(path, body, *, script):
        for name, value in shell_defaults(body):
            if name not in names:
                name = "vars." + name
            if name in names:
                if script:
                    observe(path, name, value)
                elif (path, name) not in expected or expected[path, name] != value:
                    errors[f"{path}: {name} shell default differs from manifest"] = "shell_drift"

    workflows = root / ".github/workflows"
    for file in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
        path = file.relative_to(root)
        for keys, value in workflow_fields(file.read_text(encoding="utf-8")):
            key = keys[-1] if keys else ""
            if keys[-2:-1] == ("env",):
                if (path, key) in inputs:
                    input_name = inputs[path, key]
                    binding = re.fullmatch(
                        rf"\$\{{\{{\s*inputs\.{re.escape(input_name)}\s*&&\s*'true'\s*\|\|\s*'([^']*)'\s*\}}\}}",
                        value,
                    )
                    observe(path, key, binding[1] if binding else None)
                elif key in names or ("${{" not in value and
                                      (value.lower() in SWITCH_VALUES or SWITCH_NAME.search(key))):
                    observe(path, key, value)
            if len(keys) >= 5 and keys[-5:-2] == ("on", "workflow_dispatch", "inputs") and key == "default":
                input_key = "inputs." + keys[-2]
                if (path, input_key) in expected:
                    observe(path, input_key, value)
            expressions = EXPRESSION.findall(value)
            if key == "if" and not expressions:
                expressions = [value]
            for expression in expressions:
                for name, default in variable_defaults(expression):
                    observe(path, name, default)
            if key == "run":
                check_shell(path, value, script=False)

    for file in sorted((root / "scripts").glob("*.sh")):
        check_shell(file.relative_to(root), file.read_text(encoding="utf-8"), script=True)

    for path, name in expected.keys() - seen:
        errors[f"{path}: missing reviewed source for {name}"] = "missing_source"
    return sorted(errors), len(seen), Counter(errors.values())


def check(root):
    return inspect_manifest(root)[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary-json", action="store_true", help="离线输出开关清单的分类统计")
    parser.add_argument("root", type=Path, nargs="?", help="合成样例的根目录")
    args = parser.parse_args()
    if args.root and not args.summary_json:
        parser.error("指定样例目录需要 --summary-json")
    try:
        errors, checked, buckets = inspect_manifest(args.root or ROOT)
        code = int(bool(errors))
    except (OSError, ValueError, RecursionError):
        errors = ["无法读取清单或来源文件，或文件格式无效"]
        checked, buckets, code = 0, {"input_error": 1}, 2
    if args.summary_json:
        print(json.dumps({"tool": "check_flag_manifest", "checked": checked,
                          "buckets": buckets, "exit_code": code}, sort_keys=True))
        return code
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        return 1
    print("CI flag manifest matches workflow and script defaults")
    return 0


if __name__ == "__main__":
    sys.exit(main())
