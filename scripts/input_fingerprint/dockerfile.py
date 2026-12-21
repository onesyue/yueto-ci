"""Dockerfile COPY/ADD/bind facts used as the fingerprint source set."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator

from .constants import PINNED_IMAGE, Unknown
from .ignore import _clean, _pattern_regex


class DockerfileFacts:
    def __init__(self) -> None:
        self.sources: list[str] = []          # context-relative COPY/ADD/bind sources
        self.external_images: list[str] = []
        self.build_args: list = []            # [name, static default or None]
        self.syntax = ""
        self.caveats: list[str] = []
        self.problems: list[str] = []         # any entry => unknown


HEREDOC = re.compile(r"<<(-?)([\"']?)([A-Za-z_][A-Za-z0-9_]*)\2")


def _logical_lines(text: str) -> tuple[list[str], str]:
    """Join continuations, drop comments, skip heredoc bodies."""
    if "\x00" in text:
        raise Unknown("NUL byte in Dockerfile")
    lines = text.removeprefix("\ufeff").splitlines()
    escape = "\\"
    syntax = ""
    for raw in lines:  # parser directives only at the very top
        m = re.match(r"^#\s*([a-zA-Z]+)\s*=\s*(\S+)\s*$", raw)
        if not m:
            break
        key = m.group(1).lower()
        if key == "escape":
            escape = m.group(2)
            if escape not in ("\\", "`"):
                raise Unknown("invalid Dockerfile escape directive")
        elif key == "syntax":
            syntax = m.group(2)
    logical: list[str] = []
    buf = ""
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        stripped = raw.strip()
        if stripped.startswith("#") or not stripped:
            continue
        if stripped.endswith(escape) and not stripped.endswith(escape * 2):
            buf += stripped[: -len(escape)] + " "
            continue
        line = (buf + stripped).strip()
        buf = ""
        heredocs = HEREDOC.finditer(line) if line.split(None, 1)[0].upper() in ("RUN", "COPY", "ADD") else ()
        for m in heredocs:
            strip_tabs, _, word = m.groups()
            while i < len(lines):
                body = lines[i]
                i += 1
                if (body.lstrip("\t") if strip_tabs else body) == word:
                    break
            else:
                raise Unknown(f"unterminated heredoc {word}")
        logical.append(line)
    if buf:
        raise Unknown("unterminated Dockerfile continuation")
    return logical, syntax


def _split_args(rest: str) -> list[str]:
    rest = rest.strip()
    if rest.startswith("["):
        try:
            values = json.loads(rest)
        except (ValueError, RecursionError) as exc:
            raise Unknown("unparseable JSON-form instruction") from exc
        if not all(isinstance(v, str) for v in values):
            raise Unknown("non-string JSON-form argument")
        if any(not v or "\x00" in v or re.search(r"[\ud800-\udfff]", v) for v in values):
            raise Unknown("empty or invalid JSON-form argument")
        return values
    return rest.split()


def _copy_args(instr: str, rest: str) -> tuple[dict[str, str], list[str]]:
    # Flags precede the entire operand list, including a JSON array. Never
    # reinterpret a literal "--..." inside that array as an option.
    flags = {}
    valued = {"--chown", "--chmod", "--exclude", "--from" if instr == "COPY" else "--checksum"}
    boolean = {"--link", "--parents"} if instr == "COPY" else {"--link", "--keep-git-dir", "--unpack"}
    while rest.startswith("--"):
        flag, *tail = rest.split(None, 1)
        rest = tail[0] if tail else ""
        if flag == "--":
            break
        name, sep, value = flag.partition("=")
        if name in flags and name != "--exclude":
            raise Unknown(f"duplicate {name}")
        if name in valued:
            if not value:
                raise Unknown(f"{name} without a value")
        elif name in boolean:
            if sep and value.lower() not in ("true", "false", "1", "0"):
                raise Unknown(f"invalid {name} value")
        else:
            raise Unknown(f"unsupported {instr} flag")
        flags[name] = value
    return flags, _split_args(rest)


def _context_source(src: str) -> str:
    # A leading slash anchors COPY at the context root. Strip it before
    # cleaning so that attempts to walk above that root remain visible.
    source = _clean(src.lstrip("/"))
    if source == ".." or source.startswith("../"):
        raise Unknown("build source escapes the build context")
    _source_regex(source)  # Validate even if another COPY matches every path.
    return source


def _mount_options(rest: str) -> Iterator[dict[str, str]]:
    """Read RUN flags only, leaving the shell command untouched."""
    while rest.startswith("--"):
        flag, *tail = rest.split(None, 1)
        rest = tail[0] if tail else ""
        if flag == "--":
            break
        # Splitting a quoted/escaped flag could hide a subsequent bind mount.
        if any(ch in flag for ch in "\"'\\`"):
            raise Unknown("quoted or escaped RUN flag is not modelled")
        name, _, spec = flag.partition("=")
        if name != "--mount":
            continue
        if not rest:
            raise Unknown("RUN mount without a command")
        opts = {}
        for field in spec.split(","):
            key, _, value = field.partition("=")
            key = {"src": "source", "dst": "target", "destination": "target"}.get(key, key)
            if not key or key in opts or (key in ("type", "source", "from", "target") and not value):
                raise Unknown("malformed or duplicate RUN mount option")
            opts[key] = value
        kind = opts.get("type", "bind")
        if kind not in ("bind", "cache", "tmpfs", "secret", "ssh"):
            raise Unknown("unsupported RUN mount type")
        if kind == "bind" and not opts.get("target"):
            raise Unknown("bind mount without a target")
        yield opts


def parse_dockerfile(text: str) -> DockerfileFacts:
    facts = DockerfileFacts()
    logical, facts.syntax = _logical_lines(text)
    if facts.syntax and not PINNED_IMAGE.search(facts.syntax):
        facts.caveats.append(
            f"floating Dockerfile frontend `# syntax={facts.syntax}` (not digest-pinned)"
        )
    stages: list[str] = []
    for line in logical:
        word, *tail = line.split(None, 1)
        rest = tail[0] if tail else ""
        instr = word.upper()
        if not stages and instr not in ("FROM", "ARG"):
            raise Unknown(f"{instr} before first FROM")
        if instr == "FROM":
            tokens = rest.split()
            if tokens and tokens[0] == "--platform=":
                raise Unknown("FROM without a platform value")
            if tokens and tokens[0].startswith("--platform="):
                tokens = tokens[1:]
            if not tokens:
                facts.problems.append("FROM without image")
                continue
            if tokens[0].startswith("--") or (
                len(tokens) != 1 and (len(tokens) != 3 or tokens[1].upper() != "AS")
            ):
                raise Unknown("malformed FROM instruction")
            image = tokens[0]
            internal = image == "scratch" or image.lower() in stages
            alias = tokens[2].lower() if len(tokens) == 3 else ""
            if alias and (alias in stages or not re.fullmatch(r"[a-z][a-z0-9_.-]*", alias)):
                raise Unknown("invalid or duplicate FROM stage name")
            stages.append(alias)  # Unnamed stages still have a numeric index.
            if internal:
                continue
            if "$" in image:
                facts.problems.append(f"FROM image uses a build arg: {image}")
            elif not PINNED_IMAGE.search(image):
                facts.problems.append(f"FROM image not digest-pinned: {image}")
            else:
                facts.external_images.append(image)
        elif instr == "ARG":
            tokens = rest.split()
            if not tokens:
                facts.problems.append("ARG without a name")
                continue
            for token in tokens:
                name, sep, default = token.partition("=")
                name = name.strip()
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                    facts.problems.append(f"ARG name is not a token: {name}")
                    continue
                if sep and "$" in default:
                    facts.problems.append(f"ARG {name} default uses a variable")
                    continue
                facts.build_args.append([name, default if sep else None])
        elif instr in ("COPY", "ADD"):
            flags, operands = _copy_args(instr, rest)
            if len(operands) < 2:
                facts.problems.append(f"{instr} with fewer than two operands")
                continue
            from_ref = flags.get("--from")
            if "--exclude" in flags:
                facts.problems.append(f"{instr} --exclude is not modelled")
            if from_ref:
                if from_ref.lower() in stages[:-1] or from_ref in map(str, range(len(stages) - 1)):
                    continue
                if from_ref.isdecimal() or from_ref.lower() == stages[-1]:
                    raise Unknown(f"{instr} --from references an unavailable stage")
                if not PINNED_IMAGE.search(from_ref):
                    facts.problems.append(f"{instr} --from image not digest-pinned: {from_ref}")
                else:
                    facts.external_images.append(from_ref)
                continue
            for src in operands[:-1]:
                if src.startswith("<<"):
                    continue  # heredoc: content is Dockerfile text
                if "://" in src or src.startswith("git@"):
                    if instr == "ADD" and "--checksum" in flags:
                        facts.caveats.append(f"remote ADD with --checksum: {src}")
                    else:
                        facts.problems.append(f"remote {instr} source without checksum: {src}")
                    continue
                if "$" in src:
                    facts.problems.append(f"{instr} source uses a variable: {src}")
                    continue
                facts.sources.append(_context_source(src))
        elif instr == "RUN":
            for opts in _mount_options(rest):
                kind = opts.get("type", "bind")
                if kind == "bind":
                    if opts.get("from"):
                        continue
                    src = opts.get("source", ".")
                    if "$" in src:
                        facts.problems.append(f"bind mount source uses a variable: {src}")
                    else:
                        facts.sources.append(_context_source(src))
                elif kind == "secret":
                    facts.problems.append("RUN secret mount is an unfingerprinted input")
        elif instr == "ONBUILD" and re.search(r"\b(COPY|ADD)\b", rest, re.IGNORECASE):
            facts.caveats.append("ONBUILD COPY/ADD (applies to child builds only)")
    if not stages:
        facts.problems.append("Dockerfile has no FROM instruction")
    return facts


def _source_regex(source: str) -> re.Pattern[str] | None:
    if not any(c in source for c in "*?[\\"):
        return None
    return _pattern_regex(source, recursive=False)


def selected(path: str, sources: list[str]) -> bool:
    for src in sources:
        if src == ".":
            return True
        regex = _source_regex(src)
        if regex is None:
            if path == src or path.startswith(src + "/"):
                return True
            continue
        depth = src.count("/") + 1
        prefix = "/".join(path.split("/")[:depth])
        if regex.match(prefix):
            return True
    return False
