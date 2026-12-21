"""BuildKit .dockerignore matching (moby/patternmatcher, unix separator)."""

from __future__ import annotations

import re

from .constants import Unknown


def _clean(pattern: str) -> str:
    """filepath.Clean + ToSlash + strip one leading '/', like moby/patternmatcher."""
    absolute = pattern.startswith("/")
    parts: list[str] = []
    for part in pattern.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            elif not absolute:
                parts.append(part)
            continue
        parts.append(part)
    return "/".join(parts) or "."


def _class_char(pattern: str, i: int) -> tuple[str, int]:
    if i == len(pattern) or pattern[i] in "-]":
        raise Unknown("invalid glob range")
    if pattern[i] == "\\":
        i += 1
        if i == len(pattern):
            raise Unknown("trailing escape in character class")
    return re.escape(pattern[i]), i + 1


def _pattern_regex(pattern: str, *, recursive: bool = True) -> re.Pattern[str]:
    """Translate Unix globs. Only ignore rules give ** recursive semantics."""
    # Moby matches a leading ** followed by a literal suffix at any depth.
    if recursive and pattern.startswith("**") and not pattern.startswith("**/") and not any(
        ch in pattern[2:] for ch in "*?[\\"
    ):
        return re.compile(".*" + re.escape(pattern[2:]) + r"\Z", re.DOTALL)
    out = "^"
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "*":
            if recursive and pattern.startswith("**", i):
                i += 1
                if i + 1 < len(pattern) and pattern[i + 1] == "/":
                    i += 1
                if i + 1 >= len(pattern):
                    out += ".*"
                else:
                    out += "(.*/)?"
            else:
                out += "[^/]*"
        elif ch == "?":
            out += "[^/]"
        elif ch == "\\":
            i += 1
            if i == len(pattern):
                raise Unknown("trailing escape in glob pattern")
            out += re.escape(pattern[i])
        elif ch == "[":
            i += 1
            out += "["
            if pattern.startswith("^", i):
                out += "^"
                i += 1
            start = i
            while i < len(pattern) and pattern[i] != "]":
                # Consume a complete range. Python re accepts a second
                # unescaped dash in [a-b-c] as a literal, unlike Go globs.
                char, i = _class_char(pattern, i)
                out += char
                if pattern.startswith("-", i):
                    i += 1
                    end, i = _class_char(pattern, i)
                    out += "-" + end
            if i == start or i == len(pattern):
                raise Unknown("empty or unterminated glob character class")
            out += "]"
        else:
            out += re.escape(ch)
        i += 1
    try:
        return re.compile(out + r"\Z", re.DOTALL)
    except re.error as exc:
        raise Unknown("invalid glob pattern") from exc


class IgnoreRules:
    # Plain class, not a dataclass: importlib-by-path loaders (release-state,
    # tests) need not register the module in sys.modules first.
    def __init__(self) -> None:
        self.patterns: list[tuple[bool, re.Pattern[str]]] = []

    @classmethod
    def parse(cls, text: str) -> IgnoreRules:
        rules = cls()
        for number, raw in enumerate(text.removeprefix("\ufeff").split("\n"), 1):
            if "\x00" in raw:
                raise Unknown(f"ignore line {number}: NUL byte")
            if raw.startswith("#"):
                continue
            line = raw.strip()
            if not line:
                continue
            negate = line.startswith("!")
            if negate:
                line = line[1:].strip()
                if not line:
                    raise Unknown(f"ignore line {number}: empty negation")
            cleaned = _clean(line)
            # Path cleanup can expose the matcher's leading ! (e.g. ./!keep).
            # An explicit !!name already denotes the literal path !name.
            if not negate and cleaned.startswith("!"):
                negate = True
                cleaned = cleaned[1:].strip()
                if not cleaned:
                    raise Unknown(f"ignore line {number}: empty negation")
            if cleaned == ".":
                continue
            try:
                rules.patterns.append((negate, _pattern_regex(cleaned)))
            except Unknown as exc:
                raise Unknown(f"ignore line {number}: {exc}") from exc
        return rules

    def ignored(self, path: str) -> bool:
        """moby PatternMatcher.MatchesOrParentMatches."""
        matched = False
        parts = path.split("/")
        parents = ["/".join(parts[: i + 1]) for i in range(len(parts) - 1)]
        for negate, regex in self.patterns:
            if negate != matched:
                continue
            hit = bool(regex.match(path)) or any(regex.match(p) for p in parents)
            if hit:
                matched = not negate
        return matched
