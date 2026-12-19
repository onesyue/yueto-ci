#!/usr/bin/env python3
"""Check reviewed CI defaults against workflow env, repository vars and shell defaults."""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SWITCH_NAME = re.compile(r"ENABLE|DISABLE|REQUIRE|SKIP|FORCE|_MODE", re.I)
SWITCH_VALUES = {"0", "1", "true", "false", "yes", "no", "on", "off"}
FIELD = re.compile(r"""^( *)(- )?(?:([\w.-]+)|'([\w.-]+)'|"([\w.-]+)"):(?:\s+(.*)|$)""")
SHELL_DEFAULT = re.compile(r"\$\{([A-Za-z_]\w*):-(.*?)\}")
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
# Skip expression string literals, including Actions' doubled single quotes.
VAR_TOKEN = re.compile(
    r"'(?:[^']|'')*'|(?<![\w.])vars\s*(?:\.\s*(\w+)|\[\s*'([\w]+)'\s*\]|(?=\[))", re.I
)
FALLBACK = re.compile(r"\s*\)*\s*\|\|\s*")
LITERAL = re.compile(r"'((?:[^']|'')*)'|(-?\d+|true|false)\b(?!\.)", re.I)


def scalar(text):
    """Unquote a workflow scalar and discard a trailing YAML comment."""
    match = re.fullmatch(r"""('[^']*(?:''[^']*)*'|"(?:[^"\\]|\\.)*")(?:\s+#.*)?""", text)
    if match:
        quoted = match[1]
        return quoted[1:-1].replace("''", "'") if quoted[0] == "'" else quoted[1:-1]
    return re.split(r"\s+#", text, maxsplit=1)[0].strip()


def workflow_fields(text):
    """Read the block mappings used in Actions, keeping shell blocks out of YAML keys."""
    lines = text.splitlines()
    parents = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = FIELD.match(line)
        index += 1
        if not match:
            if line.lstrip().startswith("- "):
                yield (), scalar(line.lstrip()[2:])
            continue
        spaces, item, plain, single, double, value = match.groups()
        indent = len(spaces) + len(item or "")
        while parents and parents[-1][0] >= indent:
            parents.pop()
        key = plain or single or double
        path = tuple(name for _, name in parents) + (key,)
        value = (value or "").strip()
        if not value or value.startswith("#"):
            parents.append((indent, key))
            yield path, ""
            continue
        start = index
        while index < len(lines):
            line = lines[index]
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                break
            index += 1
        if re.fullmatch(r"[|>][-+]?\d*(?:\s+#.*)?", value):
            value = "\n".join(lines[start:index]).strip()
        else:
            continuation = [line.strip() for line in lines[start:index]
                            if line.strip() and not line.lstrip().startswith("#")]
            value = scalar(" ".join([value, *continuation]))
        yield path, value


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


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("开关清单包含重复字段")
    return result


def read_source(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("清单和来源必须是普通文件")
    return path.read_text(encoding="utf-8")


def reviewed_defaults(root):
    data = json.loads(read_source(root / "policy/flags.json"),
                      object_pairs_hook=unique_fields)
    rows = data.get("flags") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("开关清单必须包含非空的 flags 数组")
    expected = {}
    inputs = {}
    names = set()
    for row in rows:
        if not isinstance(row, dict) or not row:
            raise ValueError("开关条目必须是对象")
        name, default = row.get("name"), row.get("default")
        if (not isinstance(name, str) or not re.fullmatch(r"(?:vars\.)?[A-Za-z_]\w*", name)
                or row.get("kind") not in ("switch", "value") or not isinstance(default, str)):
            raise ValueError("开关名称、类型或默认值无效")
        if "input" in row and (not isinstance(row["input"], str)
                               or not re.fullmatch(r"[\w-]+", row["input"])):
            raise ValueError("开关输入名称无效")
        if not (row.get("workflows") or row.get("scripts")):
            raise ValueError("开关缺少来源")
        names.add(name)
        for folder, sources in [(".github/workflows", row.get("workflows", [])),
                                ("scripts", row.get("scripts", []))]:
            if not isinstance(sources, list) or not all(isinstance(s, str) and s.strip() for s in sources):
                raise ValueError("开关来源必须是文件名数组")
            for source in sources:
                if Path(source).name != source or source == "..":
                    raise ValueError("开关来源必须是文件名")
                path = Path(folder, source)
                if (path, name) in expected:
                    raise ValueError("清单重复声明了同一来源的开关")
                expected[path, name] = default
                if "input" in row:
                    inputs[path, name] = row["input"]
                    key = path, "inputs." + row["input"]
                    if key in expected and expected[key] != default:
                        raise ValueError("同一输入的默认值冲突")
                    expected[key] = default

    return expected, inputs, names


def manifest_findings(root):
    if any((root / folder).is_symlink() for folder in ("policy", ".github", ".github/workflows", "scripts")):
        raise ValueError("清单和来源目录不能是符号链接")
    expected, inputs, names = reviewed_defaults(root)
    seen = set()
    errors = set()

    def observe(path, name, value):
        key = path, name
        if key not in expected:
            errors.add(("flag_unreviewed", f"{path}: {name} has no manifest row"))
        elif expected[key] != value:
            errors.add(("flag_default", f"{path}: {name} differs from its reviewed default"))
        seen.add(key)

    def check_shell(path, body, *, script):
        for name, value in shell_defaults(body):
            if name not in names:
                name = "vars." + name
            if name in names:
                if script:
                    observe(path, name, value)
                elif (path, name) not in expected or expected[path, name] != value:
                    errors.add(("flag_shell", f"{path}: {name} shell default differs from manifest"))

    workflows = root / ".github/workflows"
    for file in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
        path = file.relative_to(root)
        for keys, value in workflow_fields(read_source(file)):
            key = keys[-1] if keys else None
            if key == "env" and value:
                raise ValueError(f"{path}: expected an env block mapping")
            if key is not None and keys[-2:-1] == ("env",):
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
        check_shell(file.relative_to(root), read_source(file), script=True)

    for path, name in expected.keys() - seen:
        errors.add(("flag_missing", f"{path}: missing reviewed source for {name}"))
    return sorted(errors, key=lambda item: item[1])


def check(root):
    return [message for _, message in manifest_findings(root)]


def main():
    try:
        errors = check(ROOT)
    except (OSError, ValueError, RecursionError):
        errors = ["无法读取开关清单或来源，或其格式无效"]
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        return 1
    print("CI flag manifest matches workflow and script defaults")
    return 0


if __name__ == "__main__":
    sys.exit(main())
