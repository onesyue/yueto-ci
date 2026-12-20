#!/usr/bin/env python3
"""Check reviewed CI defaults. Use --json for a redacted summary and the same exit status."""

import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SWITCH_NAME = re.compile(r"ENABLE|DISABLE|REQUIRE|SKIP|FORCE|_MODE", re.I)
SWITCH_VALUES = {"0", "1", "true", "false", "yes", "no", "on", "off"}
INPUT_SWITCH = re.compile(r"\$\{\{\s*inputs\.(\w+)\s*&&\s*'true'\s*\|\|\s*'([^']*)'\s*\}\}")
FIELD = re.compile(r"""^( *)(- )?(?:([\w.-]+)|'([\w.-]+)'|"([\w.-]+)"):(?:\s+(.*)|$)""")
SHELL_TOKEN = re.compile(r"""\\.|['"]|(?<!\S)#|\$\{([A-Za-z_]\w*):-(.*?)\}""")
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
# Skip expression string literals, including Actions' doubled single quotes.
VAR_TOKEN = re.compile(
    r"'(?:[^']|'')*'|(?<![\w.])vars\s*(?:\.\s*(\w+)|\[\s*'([\w]+)'\s*\]|(?=\[))", re.I
)
FALLBACK = re.compile(r"\s*\)*\s*\|\|\s*")
LITERAL = re.compile(r"'((?:[^']|'')*)'|(-?\d+|true|false)\b", re.I)


def scalar(text):
    """Unquote a workflow scalar and discard a trailing YAML comment."""
    match = re.fullmatch(r"""('[^']*(?:''[^']*)*'|"(?:[^"\\]|\\.)*")(?:\s+#.*)?""", text)
    if match:
        quoted = match[1]
        return quoted[1:-1].replace("''", "'") if quoted[0] == "'" else quoted[1:-1]
    return re.split(r"\s+#", text, maxsplit=1)[0].strip()


def workflow_fields(text) -> Iterator[tuple[tuple[str, ...], str]]:
    """Read the block mappings used in Actions, keeping shell blocks out of YAML keys."""
    lines = text.splitlines()
    parents = []
    root_fields = set()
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
        path = tuple(name for _, name, _ in parents) + (key,)
        # Different jobs and steps can legitimately set the same switch.
        # A repeated key in the very same mapping is ambiguous, even if equal.
        siblings = parents[-1][2] if parents else root_fields
        if item:
            siblings.clear()
        if key == "env" or path[-2:-1] == ("env",) or (
            path[:3] == ("on", "workflow_dispatch", "inputs")
            and (len(path) == 4 or (len(path) == 5 and key == "default"))
        ):
            if key in siblings:
                raise DuplicateFlag(f"duplicate workflow field: {'.'.join(path)}")
            siblings.add(key)
        value = (value or "").strip()
        if not value or value.startswith("#"):
            parents.append((indent, key, set()))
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
    """Recognize active parameter expansions, skipping comments and literal examples."""
    for line in text.splitlines():
        quote = None
        for token in SHELL_TOKEN.finditer(line):
            if token[0] == quote:
                quote = None
            elif quote == "'":
                continue
            elif not quote and token[0] in ("'", '"'):
                quote = token[0]
            elif not quote and token[0] == "#":
                break
            elif token[1] is not None:
                yield token[1], token[2]


class DuplicateFlag(ValueError):
    """A manifest field or source binding would overwrite another."""


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise DuplicateFlag("duplicate flag manifest field")
    return fields


def _bindings(root):
    rows = json.loads((root / "policy/flags.json").read_text(), object_pairs_hook=_unique_fields)["flags"]
    if not isinstance(rows, list):
        raise ValueError("flags must be a list")
    expected = {}
    inputs = {}
    names = set()
    for row in rows:
        name, default = row["name"], row["default"]
        if not isinstance(name, str) or not name or row["kind"] not in {"switch", "value"} or not isinstance(default, str):
            raise ValueError(f"invalid row for {name}")
        if not (row.get("workflows") or row.get("scripts")):
            raise ValueError(f"{name} has no source")
        bindings = [name]
        if "input" in row:
            if row.get("scripts") or not isinstance(row["input"], str) or not row["input"]:
                raise ValueError(f"invalid input for {name}")
            bindings.append("inputs." + row["input"])
        names.add(name)
        for folder, sources in [(".github/workflows", row.get("workflows", [])),
                                ("scripts", row.get("scripts", []))]:
            if not isinstance(sources, list):
                raise TypeError(f"invalid sources for {name}")
            for source in sources:
                if not isinstance(source, str) or not source or Path(source).name != source:
                    raise ValueError(f"invalid source for {name}")
                path = Path(folder, source)
                for binding in bindings:
                    if (path, binding) in expected:
                        raise DuplicateFlag(f"duplicate row for {path} {binding}")
                    expected[path, binding] = default
                if "input" in row:
                    inputs[path, name] = row["input"]
    if not expected:
        raise ValueError("empty flag manifest")
    return expected, inputs, names


def is_switch(name, value):
    return value.lower() in SWITCH_VALUES or SWITCH_NAME.search(name) is not None


def _issues(root, expected, inputs, names):
    seen = set()
    errors = {}

    def observe(path, name, value):
        key = path, name
        if key not in expected:
            errors[f"{path}: {name} has no manifest row"] = "unreviewed"
        elif expected[key] != value:
            errors[f"{path}: {name} differs from its reviewed default"] = "mismatch"
        seen.add(key)

    def check_shell(path, body, *, script):
        for name, value in shell_defaults(body):
            if name not in names and "vars." + name in names:
                name = "vars." + name
            elif name not in names and not (name.isupper() and is_switch(name, value)):
                continue
            # A shell fallback in a workflow cannot satisfy a missing env binding.
            if script or (path, name) not in expected:
                observe(path, name, value)
            elif expected[path, name] != value:
                errors[f"{path}: {name} shell default differs from manifest"] = "mismatch"

    workflows = root / ".github/workflows"
    for file in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
        path = file.relative_to(root)
        for keys, value in workflow_fields(file.read_text()):
            key = keys[-1] if keys else ""
            if key == "env" and value:
                raise ValueError(f"{path}: expected an env block mapping")
            if keys[-2:-1] == ("env",):
                binding = INPUT_SWITCH.fullmatch(value)
                if (path, key) in inputs:
                    default = binding[2] if binding and binding[1] == inputs[path, key] else None
                    observe(path, key, default)
                elif key in names or binding or ("${{" not in value and is_switch(key, value)):
                    observe(path, key, value)
            if len(keys) == 5 and keys[:3] == ("on", "workflow_dispatch", "inputs") and key == "default":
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
        check_shell(file.relative_to(root), file.read_text(), script=True)

    for path, name in expected.keys() - seen:
        errors[f"{path}: missing reviewed source for {name}"] = "stale"
    return errors


def check(root):
    return sorted(_issues(root, *_bindings(root)))


def diagnostic_summary(root):
    """Return issue counts without source names, defaults or exception messages."""
    try:
        bindings = _bindings(root)
    except DuplicateFlag:
        return {"status": "duplicate"}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {"status": "invalid_manifest"}
    try:
        issues = _issues(root, *bindings)
    except DuplicateFlag:
        return {"status": "duplicate"}
    except (OSError, ValueError):
        return {"status": "invalid_source"}
    counts = {"stale": 0, "unreviewed": 0, "mismatch": 0}
    for kind in issues.values():
        counts[kind] += 1
    return {"status": "failed" if issues else "passed", "counts": counts, "bindings": len(bindings[0])}


def main(argv=None):
    if argv and ("--json" in argv or "--diagnostics-json" in argv):
        if len(argv) != 1:
            print(json.dumps({"status": "invalid_arguments"}))
            return 2
        summary = diagnostic_summary(ROOT)
        print(json.dumps(summary, sort_keys=True))
        return 0 if summary["status"] == "passed" else 1
    if argv:
        print("usage: check_flag_manifest.py [--json | --diagnostics-json]", file=sys.stderr)
        return 2
    try:
        errors = check(ROOT)
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        errors = [str(exc)]
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        return 1
    print("CI flag manifest matches workflow and script defaults")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
