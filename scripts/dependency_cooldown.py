"""7-day cooldown for non-security dependency upgrades.

A bump is admitted when an injected release-date lookup says the new
release is at least 7 days old. Security fixes cited with a CVE, GHSA,
or PYSEC identifier are exempt. If the release date cannot be
determined, the result is UNKNOWN and admission fails. Silence is not
a pass.

Release dates come only from the injected lookup. Lockfile upload
times travel with the bump, so they are not a release date. The
default lookup does not use the network.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import _MAX_LISTED

COOLDOWN_DAYS = 7
COOLDOWN_CODE = "dependency_cooldown"
UNKNOWN_CODE = "dependency_release_unknown"
_NONREGISTRY = "nr:"
_UNPINNED = "unpin:"

_ADVISORY_ID = re.compile(
    r"(?<![A-Z0-9-])(?:CVE-\d{4}-\d{4,}|GHSA-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}|PYSEC-\d{4}-\d+)(?![A-Z0-9-])",
    re.IGNORECASE,
)
_REQUIREMENT = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(.*)$"
)
_SPEC = re.compile(
    r"(===|==|~=|!=|<=|>=|<|>)\s*([A-Za-z0-9*][A-Za-z0-9.*+!_-]*)"
)
_VERSION = re.compile(
    r"^v?(?P<num>\d+(?:\.\d+)*)"
    r"(?P<pre>[-_.]?(?:rc|alpha|beta|pre|dev|a|b|c)\d*)?"
    r"(?P<post>(?:[-_.]?(?:post|rev|r)\d+)*)"
    r"(?:\+[0-9A-Za-z.]+)?$",
    re.IGNORECASE,
)
_PRE_ORDER = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "c": 3, "rc": 3, "pre": 4}
_NPM_CONCRETE = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.]+)?")
_PNPM_KEY = re.compile(r"^  ('[^']+'|[^:\s][^:]*):\s*$")
_MANIFESTS = {
    "pyproject.toml",
    "uv.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "pnpm-lock.yml",
}


class ManifestError(ValueError):
    """A recognized manifest changed into a form this gate cannot read."""


def offline_release_lookup(ecosystem, package, version):
    """No registry and no network. The caller must treat None as UNKNOWN."""
    del ecosystem, package, version
    return None


def lookup_from_mapping(registry):
    """Build a lookup from {ecosystem: {package: {version: date}}}."""
    if not isinstance(registry, dict):
        raise ValueError("release registry must be an object")

    def lookup(ecosystem, package, version):
        packages = registry.get(ecosystem)
        if not isinstance(packages, dict):
            return None
        versions = packages.get(package)
        if versions is None:
            versions = packages.get(_public_name(package))
        if not isinstance(versions, dict):
            return None
        return versions.get(version)

    return lookup


def load_release_registry(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("release registry is unreadable") from exc
    return lookup_from_mapping(data)


def parse_name_status(raw):
    """Parse `git diff --name-status -z` into (status, old_path, new_path)."""
    if not isinstance(raw, (bytes, bytearray)):
        raise ValueError("dependency diff is unreadable")
    parts = bytes(raw).split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    entries = []
    index = 0
    while index < len(parts):
        try:
            status = parts[index].decode("utf-8")
            index += 1
            if status[:1] in ("R", "C"):
                old = parts[index].decode("utf-8")
                new = parts[index + 1].decode("utf-8")
                index += 2
                entries.append((status[:1], old, new))
            else:
                path = parts[index].decode("utf-8")
                index += 1
                entries.append((status[:1], path, path))
        except (IndexError, UnicodeError) as exc:
            raise ValueError("dependency diff is unreadable") from exc
    return entries


def check_range(source, base, head, *, git, now=None, release_lookup=None):
    """Compare dependency pins at two commits. Return (admitted, reason)."""
    now = _coerce_now(now)
    lookup = offline_release_lookup if release_lookup is None else release_lookup
    if base == head:
        return True, ""
    diff = git(
        source, "-c", "core.quotepath=false", "diff", "--no-ext-diff", "--no-textconv",
        "--name-status", "-z", "--find-renames", base, head,
    )
    changes = []
    for status, old, new in parse_name_status(diff):
        path = new if _is_manifest(new) else old
        if not _is_manifest(path):
            continue
        if not _safe_path(old) or not _safe_path(new):
            return False, _unknown_text(path, "", "")
        try:
            head_text = None if status == "D" or not _is_manifest(new) else _blob(git, source, head, new)
            base_text = None if status == "A" or not _is_manifest(old) else _blob(git, source, base, old)
        except ManifestError:
            return False, _unknown_text(path, "", "")
        if status != "D" and _is_manifest(new) and head_text is None:
            return False, _unknown_text(path, "", "")
        changes.append((path, base_text, head_text))
    if not changes:
        return True, ""
    messages = _commit_messages(git, source, base, head)
    return evaluate_manifests(changes, messages, now=now, release_lookup=lookup)


def evaluate_manifests(changes, messages, *, now, release_lookup):
    """Decide cooldown from already loaded manifest texts. No git and no network."""
    now = _coerce_now(now)
    messages = tuple(messages or ())
    wanted = {}
    forced_unknown = []
    for path, base_text, head_text in changes:
        if head_text is None:
            continue
        try:
            head_pins = _parse_manifest(path, head_text)
            base_pins = {} if base_text is None else _parse_manifest(path, base_text)
        except ManifestError:
            forced_unknown.append(_unknown_text(path, "", ""))
            continue
        for key, new in head_pins.items():
            ecosystem, package = key
            old = base_pins.get(key)
            advisory = _line_advisory(head_text, package) or _message_advisory(messages, package)
            if new == _UNPINNED:
                if old != _UNPINNED and not advisory:
                    forced_unknown.append(_unknown_text(ecosystem, package, "unpinned"))
                continue
            kind = _change_kind(old, new)
            if kind in ("same", "downgrade"):
                continue
            if kind == "nonregistry":
                if not advisory:
                    forced_unknown.append(_unknown_text(ecosystem, package, "nonregistry"))
                continue
            slot = wanted.setdefault((ecosystem, package, new), False)
            wanted[(ecosystem, package, new)] = slot or advisory
    findings = list(forced_unknown)
    for (ecosystem, package, version), advisory in sorted(wanted.items()):
        if advisory:
            continue
        released = _ask_lookup(release_lookup, ecosystem, package, version)
        if released is None:
            findings.append(_unknown_text(ecosystem, package, version))
            continue
        if now - released < timedelta(days=COOLDOWN_DAYS):
            day = released.astimezone(timezone.utc).date().isoformat()
            findings.append(
                f"{COOLDOWN_CODE}: {ecosystem} {_public_name(package)} {version} "
                f"released {day} is younger than {COOLDOWN_DAYS} days"
            )
    if not findings:
        return True, ""
    findings.sort(key=lambda item: (not item.startswith(UNKNOWN_CODE), item))
    shown = findings[:_MAX_LISTED]
    reason = "; ".join(shown)
    extra = len(findings) - len(shown)
    if extra:
        reason += f"; and {extra} more dependency admission findings"
    return False, reason


def _commit_messages(git, source, base, head):
    raw = git(source, "log", "--format=%B%x1e", f"{base}..{head}")
    if not isinstance(raw, (bytes, bytearray)):
        raise ValueError("dependency commit messages are unreadable")
    text = bytes(raw).decode("utf-8", "replace")
    return [item.strip() for item in text.split("\x1e") if item.strip()]


def _blob(git, source, revision, path):
    try:
        data = git(
            source, "-c", "core.quotepath=false", "show", "--no-textconv",
            f"{revision}:{path}",
        )
    except subprocess.CalledProcessError:
        return None
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("dependency manifest blob is unreadable")
    try:
        return bytes(data).decode("utf-8")
    except UnicodeError as exc:
        raise ManifestError(path) from exc


def _ask_lookup(lookup, ecosystem, package, version):
    try:
        raw = lookup(ecosystem, package, version)
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None
    try:
        return _coerce_released(raw)
    except (ValueError, TypeError, OverflowError):
        return None


def _coerce_now(now):
    if now is None:
        now = datetime.now(timezone.utc)
    if not isinstance(now, datetime):
        raise ValueError("cooldown clock must be a datetime")
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _coerce_released(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        released = value
    elif isinstance(value, date):
        released = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        if "T" not in text and " " not in text:
            released = datetime.fromisoformat(text + "T00:00:00+00:00")
        else:
            released = datetime.fromisoformat(text)
    else:
        raise TypeError("release date is not a date")
    if released.tzinfo is None:
        released = released.replace(tzinfo=timezone.utc)
    return released.astimezone(timezone.utc)


def _unknown_text(ecosystem, package, version):
    label = ecosystem if not package else f"{ecosystem} {_public_name(package)}".strip()
    suffix = f" {version}" if version else ""
    return f"{UNKNOWN_CODE}: UNKNOWN release date for {label}{suffix}"


def _public_name(package):
    return package[1:] if package.startswith("@") else package


def _is_manifest(path):
    name = path.rsplit("/", 1)[-1]
    if name.startswith("requirements") and name.endswith(".txt"):
        return True
    return name in _MANIFESTS


def _safe_path(path):
    if not path or path.startswith("/") or "\\" in path or ":" in path or "\0" in path:
        return False
    parts = path.split("/")
    return ".." not in parts and not any(part.startswith("-") or part == "" for part in parts)


def _message_advisory(messages, package):
    for message in messages:
        if _ADVISORY_ID.search(message) and _named_in(package, message):
            return True
    return False


def _line_advisory(text, package):
    for line in text.splitlines():
        if _ADVISORY_ID.search(line) and _named_in(package, line):
            return True
    return False


def _named_in(package, text):
    folded = text.casefold()
    for name in _match_names(package):
        if re.search(rf"(?<![a-z0-9_.+-]){re.escape(name.casefold())}(?![a-z0-9_.+-])", folded):
            return True
    return False


def _match_names(package):
    names = {package, package.replace("-", "_"), package.replace("-", "."), package.replace("_", "-")}
    if package.startswith("@") and "/" in package:
        names.add(package[1:])
    return names


def _change_kind(old, new):
    if old == new:
        return "same"
    if new.startswith(_NONREGISTRY):
        return "nonregistry"
    if old is None or str(old).startswith(_NONREGISTRY):
        return "upgrade"
    return _relation(old, new)


def _relation(old, new):
    if old.lstrip("vV") == new.lstrip("vV"):
        return "same"
    left, right = _version_rank(old), _version_rank(new)
    if left is None or right is None:
        return "unknown"
    left_numbers, left_pre, left_posts = left
    right_numbers, right_pre, right_posts = right
    width = max(len(left_numbers), len(right_numbers))
    left_key = (left_numbers + (0,) * (width - len(left_numbers)), left_pre, left_posts)
    right_key = (right_numbers + (0,) * (width - len(right_numbers)), right_pre, right_posts)
    if right_key > left_key:
        return "upgrade"
    if right_key < left_key:
        return "downgrade"
    return "same"


def _version_rank(value):
    match = _VERSION.fullmatch(value.strip())
    if not match:
        return None
    numbers = tuple(int(part) for part in match.group("num").split("."))
    pre_text = (match.group("pre") or "").lstrip("-_.")
    if pre_text:
        kind = "".join(char for char in pre_text if char.isalpha()).lower()
        digits = "".join(char for char in pre_text if char.isdigit()) or "0"
        if kind not in _PRE_ORDER:
            return None
        pre_rank = (0, _PRE_ORDER[kind], int(digits))
    else:
        pre_rank = (1, 0, 0)
    posts = tuple(int(part) for part in re.findall(r"(?:post|rev|r)(\d+)", match.group("post") or "", re.I))
    return numbers, pre_rank, posts


def _normalize_pypi(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _strip_version_prefix(version):
    if len(version) > 1 and version[0] in "vV" and version[1].isdigit():
        return version[1:]
    return version


def _parse_manifest(path, text):
    name = path.rsplit("/", 1)[-1]
    if name.startswith("requirements") and name.endswith(".txt"):
        return _parse_requirements(text)
    if name == "pyproject.toml":
        return _parse_pyproject(text)
    if name == "uv.lock":
        return _parse_uv_lock(text)
    if name == "package.json":
        return _parse_package_json(text)
    if name == "package-lock.json":
        return _parse_package_lock(text)
    if name in ("pnpm-lock.yaml", "pnpm-lock.yml"):
        return _parse_pnpm_lock(text)
    raise ManifestError(path)


def _parse_requirements(text):
    pins = {}
    if text.startswith("\ufeff"):
        text = text[1:]
    for line in text.splitlines():
        if line.rstrip().endswith("\\"):
            raise ManifestError("requirements continuation")
        body, _sep, _comment = line.partition("#")
        body = body.strip()
        if not body or body.startswith(("-", "--")):
            continue
        body = body.split(";", 1)[0].split(" --", 1)[0].strip()
        kind, package, version = _parse_requirement(body)
        if kind == "bad":
            raise ManifestError(body)
        if kind == "reg":
            pins[("pypi", _normalize_pypi(package))] = version
        elif kind == "nr":
            pins[("pypi", _normalize_pypi(package))] = _NONREGISTRY + version
        elif kind == "unpinned":
            pins[("pypi", _normalize_pypi(package))] = _UNPINNED
    return pins


def _parse_requirement(body):
    if " @ " in body:
        name = body.split(" @ ", 1)[0].strip()
        name = name.split("[", 1)[0]
        return "nr", name, body
    match = _REQUIREMENT.fullmatch(body)
    if not match:
        return "bad", None, None
    name, rest = match.group(1), match.group(2).strip()
    if not rest:
        return "unpinned", name, None
    specs = _SPEC.findall(rest)
    if not specs:
        return "bad", name, rest
    for operator, version in specs:
        if operator in ("==", "===", "~=", ">=", ">"):
            if "*" in version:
                return "unpinned", name, None
            return "reg", name, _strip_version_prefix(version)
    return "unpinned", name, None


def _requirement_strings(data):
    project = data.get("project") or {}
    yield from _string_items(project.get("dependencies"))
    optional = project.get("optional-dependencies") or {}
    if isinstance(optional, dict):
        for group in optional.values():
            yield from _string_items(group)
    groups = data.get("dependency-groups") or {}
    if isinstance(groups, dict):
        for group in groups.values():
            yield from _string_items(group)
    build = data.get("build-system") or {}
    yield from _string_items(build.get("requires"))


def _string_items(value):
    if not isinstance(value, list):
        return
    for item in value:
        if isinstance(item, str):
            yield item


def _parse_pyproject(text):
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError("pyproject.toml") from exc
    if not isinstance(data, dict):
        raise ManifestError("pyproject.toml")
    pins = {}
    for requirement in _requirement_strings(data):
        body = requirement.split(";", 1)[0].strip()
        kind, package, version = _parse_requirement(body)
        if kind == "bad":
            raise ManifestError("pyproject.toml")
        if kind == "reg":
            pins[("pypi", _normalize_pypi(package))] = version
        elif kind == "nr":
            pins[("pypi", _normalize_pypi(package))] = _NONREGISTRY + version
        elif kind == "unpinned":
            pins[("pypi", _normalize_pypi(package))] = _UNPINNED
    return pins


def _parse_uv_lock(text):
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError("uv.lock") from exc
    packages = data.get("package") if isinstance(data, dict) else None
    if not isinstance(packages, list):
        raise ManifestError("uv.lock")
    pins = {}
    for package in packages:
        if not isinstance(package, dict):
            continue
        name = package.get("name")
        source = package.get("source") or {}
        if not isinstance(name, str) or not isinstance(source, dict) or "registry" not in source:
            continue
        version = package.get("version")
        if not isinstance(version, str) or not version:
            raise ManifestError("uv.lock")
        pins[("pypi", _normalize_pypi(name))] = _strip_version_prefix(version)
    return pins


def _parse_package_json(text):
    data = _load_json(text, "package.json")
    pins = {}
    for field in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        entries = data.get(field) or {}
        if not isinstance(entries, dict):
            raise ManifestError("package.json")
        for name, spec in entries.items():
            if not isinstance(name, str) or not isinstance(spec, str):
                raise ManifestError("package.json")
            _store_npm(pins, name, spec)
    manager = data.get("packageManager")
    if isinstance(manager, str) and "@" in manager:
        tool, version = manager.rsplit("@", 1)
        if tool and version[:1].isdigit():
            _store_npm(pins, tool, version)
    return pins


def _parse_package_lock(text):
    data = _load_json(text, "package-lock.json")
    packages = data.get("packages")
    if packages is None and isinstance(data.get("dependencies"), dict):
        packages = {
            "node_modules/" + name: meta
            for name, meta in data["dependencies"].items()
            if isinstance(meta, dict)
        }
    if not isinstance(packages, dict):
        raise ManifestError("package-lock.json")
    pins = {}
    for key, meta in packages.items():
        if key == "" or not isinstance(meta, dict) or meta.get("link") is True:
            continue
        resolved = meta.get("resolved") or ""
        if isinstance(resolved, str) and resolved.startswith(("file:", "link:")):
            continue
        version = meta.get("version")
        if not isinstance(version, str) or not version[:1].isdigit():
            continue
        name = meta.get("name")
        if not isinstance(name, str) or not name:
            name = str(key).split("node_modules/")[-1]
        if name:
            pins[("npm", name)] = _strip_version_prefix(version)
    return pins


def _parse_pnpm_lock(text):
    if "\npackages:" not in "\n" + text:
        if "lockfileVersion" not in text:
            raise ManifestError("pnpm-lock.yaml")
        return {}
    pins = {}
    in_packages = False
    for line in text.splitlines():
        if line == "packages:":
            in_packages = True
            continue
        if in_packages and line and not line.startswith(" "):
            break
        if not in_packages:
            continue
        match = _PNPM_KEY.match(line)
        if not match:
            continue
        raw = match.group(1)
        if raw.startswith("'") and raw.endswith("'"):
            raw = raw[1:-1]
        while raw.endswith(")") and "(" in raw:
            raw = raw[:raw.rfind("(")]
        name, version = _split_pnpm_key(raw)
        if name and version:
            pins[("npm", name)] = _strip_version_prefix(version)
    return pins


def _split_pnpm_key(key):
    if key.startswith("@"):
        scope, separator, rest = key[1:].partition("/")
        if not separator or "@" not in rest:
            return None, None
        name, version = rest.rsplit("@", 1)
        package = "@" + scope + "/" + name
    else:
        if "@" not in key:
            return None, None
        package, version = key.rsplit("@", 1)
    if package and version[:1].isdigit():
        return package, version
    return None, None


def _store_npm(pins, name, spec):
    kind, version = _npm_spec(spec)
    if kind == "reg":
        pins[("npm", name)] = version
    elif kind == "nr":
        pins[("npm", name)] = _NONREGISTRY + version
    elif kind == "unpinned":
        pins[("npm", name)] = _UNPINNED


def _npm_spec(spec):
    text = spec.strip()
    lowered = text.lower()
    if lowered.startswith(("file:", "link:", "workspace:", "catalog:", "git+", "git:", "github:", "http:", "https:", "npm:")):
        return "nr", text
    if text in ("", "*", "latest", "next", "x"):
        return "unpinned", None
    match = _NPM_CONCRETE.search(text)
    if not match:
        return "nr", text
    return "reg", _strip_version_prefix(match.group(0))


def _load_json(text, label):
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestError(label) from exc
    if not isinstance(data, dict):
        raise ManifestError(label)
    return data
