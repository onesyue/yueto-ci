#!/usr/bin/env python3
"""Record tests that failed once and later passed on the same commit and job.

The build workflow already uploads pytest result artifacts (``events.jsonl``
with ``metadata.json`` under ``ops-shard-*`` and ``yueops-pytest-timing-*``).
This tool reads those trees, plus JUnit XML when a directory contains it.
It does not call GitHub and does not need another artifact upload.

A flake is one test with exactly one failing execution and a later passing
execution of the same commit and job. The confirming pass selects the ledger
day. Failure text is never copied into the ledger.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import MAX_JSON, MAX_NODEID, _NS_MAX, _NS_MIN

SCHEMA = 1
MAX_JUNIT = 32 * 1024 * 1024
MAX_EVENTS = 32 * 1024 * 1024
_SHA = re.compile(r"^[0-9a-f]{40}$")
_NUM = re.compile(r"^[1-9][0-9]{0,18}$")
_JOB_PART = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_ARTIFACT = re.compile(
    r"^(?:ops-shard|yueops-pytest-timing)-([1-9][0-9]{0,18})-([1-9][0-9]{0,18})(?:-(.+))?$"
)
_RESULT_NAMES = {"events.jsonl", "pytest.xml", "junit.xml"}


class LedgerError(ValueError):
    """Bad artifact input. The message is safe to print."""


@dataclass
class Execution:
    commit: str
    job: str
    run_id: str
    attempt: str
    finished_at: datetime
    outcomes: dict[str, str] = field(default_factory=dict)

    @property
    def identity(self) -> tuple[str, str, str, str]:
        return (self.commit, self.job, self.run_id, self.attempt)

    @property
    def order(self) -> tuple[datetime, int, int]:
        return (self.finished_at, int(self.run_id), int(self.attempt))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Record tests that failed once and passed on a rerun of the same commit."
    )
    parser.add_argument("--artifacts", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--now", help="UTC clock used as generated_at and as the future cutoff.")
    args = parser.parse_args(argv)
    try:
        now = _parse_now(args.now)
        executions = load_artifacts(args.artifacts)
        ledger = build_ledger(executions, now)
        write_ledger(args.output, ledger)
    except LedgerError as error:
        print(f"flake-ledger: {error}", file=sys.stderr)
        return 2
    return 0


def load_artifacts(root: Path) -> list[Execution]:
    merged: dict[tuple[str, str, str, str], Execution] = {}
    for directory in find_result_dirs(root):
        execution = read_execution(directory)
        if execution is None:
            continue
        current = merged.get(execution.identity)
        if current is None:
            merged[execution.identity] = execution
            continue
        if current.finished_at != execution.finished_at:
            raise LedgerError("conflicting finish time")
        for nodeid, outcome in execution.outcomes.items():
            current.outcomes[nodeid] = _worse(current.outcomes.get(nodeid), outcome)
    return sorted(merged.values(), key=lambda item: (item.order, item.job, item.commit))


def find_result_dirs(root: Path) -> list[Path]:
    if root.is_symlink() or not root.is_dir():
        raise LedgerError("artifacts path must be a real directory")
    found: list[Path] = []

    def visit(directory: Path) -> None:
        subdirs: list[Path] = []
        is_result = False
        for child in sorted(directory.iterdir(), key=lambda path: path.name):
            if child.is_symlink():
                if _is_result_name(child.name):
                    raise LedgerError(f"refusing symlink result: {child.name}")
                continue
            if child.is_dir():
                subdirs.append(child)
            elif child.is_file() and _is_result_name(child.name):
                is_result = True
        # Nested reference parts repeat the parent session. One directory, one execution.
        if is_result:
            found.append(directory)
            return
        for child in subdirs:
            visit(child)

    visit(root)
    return found


def read_execution(directory: Path) -> Execution | None:
    """Return one execution, or None when the directory has no pass or fail."""
    identity = _identity(directory)
    outcomes: dict[str, str] = {}
    for path in sorted(directory.iterdir(), key=lambda item: item.name):
        if path.is_symlink() or not path.is_file():
            continue
        if path.name == "events.jsonl":
            _merge_outcomes(outcomes, parse_events(path))
        elif path.name in {"pytest.xml", "junit.xml"} or path.name.endswith(".junit.xml"):
            _merge_outcomes(outcomes, parse_junit(path))
    if not outcomes:
        return None
    return Execution(outcomes=outcomes, **identity)


def parse_junit(path: Path) -> dict[str, str]:
    data = _read_bytes(path, MAX_JUNIT)
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    lowered = data.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered or b"\x00" in data:
        raise LedgerError("unsafe junit")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as error:
        raise LedgerError("invalid junit") from error
    if root.tag == "testsuites":
        suites = list(root.findall("testsuite"))
    elif root.tag == "testsuite":
        suites = [root]
    else:
        raise LedgerError("unexpected junit root")
    outcomes: dict[str, str] = {}
    for suite in suites:
        for case in suite.findall("testcase"):
            tags = {child.tag for child in list(case)}
            if "failure" not in tags and "error" not in tags and "skipped" in tags:
                continue
            if case.get("classname") == "pytest" and case.get("name") == "internal":
                continue
            nodeid = nodeid_from_junit(case.get("classname") or "", case.get("name") or "", case.get("file"))
            outcome = "failed" if "failure" in tags or "error" in tags else "passed"
            outcomes[nodeid] = _worse(outcomes.get(nodeid), outcome)
    return outcomes


def nodeid_from_junit(classname: str, name: str, file: str | None) -> str:
    """Reverse pytest's xunit classname mangling.

    Pytest folds the path and ``Test*`` classes into ``classname`` and keeps
    the function plus parameters in ``name``. xunit2 omits ``file``.
    """
    if not name or any(character in name for character in "\n\r\t\x00|`"):
        raise LedgerError("invalid junit test name")
    if file is not None:
        relative = file.replace("\\", "/")
        if relative.startswith("/") or ".." in relative.split("/"):
            raise LedgerError("invalid junit file")
        module = relative[:-3].replace("/", ".") if relative.endswith(".py") else ""
        if module and (classname == module or classname.startswith(module + ".")):
            extra = classname[len(module):].strip(".")
            classes = [part for part in extra.split(".") if part] if extra else []
            return _check_nodeid("::".join([relative, *classes, name]))
        raise LedgerError("junit file does not match classname")
    parts = [part for part in classname.split(".") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        raise LedgerError("invalid junit classname")
    split = next((index for index, part in enumerate(parts) if part.startswith("Test")), len(parts))
    module_parts, class_parts = parts[:split], parts[split:]
    if not module_parts:
        raise LedgerError("invalid junit classname")
    return _check_nodeid("::".join(["/".join(module_parts) + ".py", *class_parts, name]))


def parse_events(path: Path) -> dict[str, str]:
    text = _read_text(path, MAX_EVENTS)
    authoritative: set[str] = set()
    outcomes: dict[str, str] = {}
    pending: list[tuple[str, str]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if len(line.encode()) > MAX_JSON:
            raise LedgerError("pytest result line is too long")
        try:
            row = json.loads(line)
        except json.JSONDecodeError as error:
            raise LedgerError("invalid pytest result") from error
        if not isinstance(row, dict):
            raise LedgerError("invalid pytest result")
        nodeid = row.get("nodeid")
        raw = row.get("outcome")
        if "event" not in row and isinstance(nodeid, str) and isinstance(raw, str):
            authoritative.add(_remember(outcomes, nodeid, raw))
        elif row.get("event") == "phase_timing" and row.get("report_kind") != "subtest":
            if isinstance(nodeid, str) and isinstance(raw, str):
                pending.append((nodeid, raw))
    for nodeid, raw in pending:
        if nodeid in authoritative:
            continue
        _remember(outcomes, nodeid, raw)
    return {nodeid: outcome for nodeid, outcome in outcomes.items() if outcome}


def build_ledger(executions: list[Execution], now: datetime) -> dict:
    for execution in executions:
        if execution.finished_at > now:
            raise LedgerError("result is newer than the clock")
    grouped: dict[tuple[str, str, str], list[tuple[Execution, str]]] = defaultdict(list)
    for execution in executions:
        for nodeid, outcome in execution.outcomes.items():
            grouped[(execution.commit, execution.job, nodeid)].append((execution, outcome))
    clock_day = _day(now)
    days: dict[str, dict] = {clock_day: _empty_day(clock_day)}
    for (commit, job, nodeid), rows in sorted(grouped.items()):
        record = _flake_record(commit, job, nodeid, rows)
        if record is None:
            continue
        bucket = days.setdefault(record["day"], _empty_day(record["day"]))
        kind = record["kind"]
        stored = {key: value for key, value in record.items() if key not in {"day", "kind"}}
        if kind == "flake":
            bucket["flakes"].append(stored)
        else:
            bucket["repeated"].append(stored)
    for bucket in days.values():
        bucket["counts"] = _counts(bucket["flakes"])
        bucket["repeated_counts"] = _counts(bucket["repeated"])
        bucket["flakes"].sort(key=_record_order)
        bucket["repeated"].sort(key=_record_order)
    ordered = [days[key] for key in sorted(days)]
    return {"schema": SCHEMA, "generated_at": _format_time(now), "days": ordered}


def write_ledger(output: Path, ledger: dict) -> None:
    if output.exists() and (output.is_symlink() or not output.is_dir()):
        raise LedgerError("output path must be a real directory")
    output.mkdir(parents=True, exist_ok=True)
    days = output / "days"
    if days.exists() and (days.is_symlink() or not days.is_dir()):
        raise LedgerError("output days path must be a real directory")
    days.mkdir(exist_ok=True)
    _write_json(output / "ledger.json", ledger)
    (output / "ledger.md").write_text(render_markdown(ledger), encoding="utf-8")
    for day in ledger["days"]:
        document = {
            "schema": SCHEMA,
            "generated_at": ledger["generated_at"],
            "day": day["day"],
            "flakes": day["flakes"],
            "repeated": day["repeated"],
            "counts": day["counts"],
            "repeated_counts": day["repeated_counts"],
        }
        _write_json(days / f"{day['day']}.json", document)
        (days / f"{day['day']}.md").write_text(_render_day(ledger["generated_at"], day), encoding="utf-8")


def render_markdown(ledger: dict) -> str:
    parts = [
        "# Flake ledger",
        "",
        f"Generated at `{ledger['generated_at']}`.",
        "",
        "A flake failed on exactly one execution and passed on a later execution of the same commit and job.",
        "",
    ]
    for day in ledger["days"]:
        parts.append(_render_day(ledger["generated_at"], day))
    return "\n".join(parts).rstrip() + "\n"


def _render_day(generated_at: str, day: dict) -> str:
    del generated_at
    parts = [f"## {day['day']}", "", "### Failed once, passed on rerun", ""]
    parts.extend(_render_section(day["counts"], day["flakes"]))
    parts.extend(["", "### Failed more than once, then passed", ""])
    parts.extend(_render_section(day["repeated_counts"], day["repeated"]))
    parts.append("")
    return "\n".join(parts)


def _render_section(counts: list[dict], records: list[dict]) -> list[str]:
    if not records:
        return ["None."]
    lines = [
        "| Test | Job | Flakes | Failures | Passes |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for row in counts:
        lines.append(
            f"| `{row['nodeid']}` | `{row['job']}` | {row['flakes']} | {row['failures']} | {row['passes']} |"
        )
    lines.append("")
    for record in records:
        failed, passed = record["failed"], record["passed"]
        lines.append(
            f"- `{record['nodeid']}` commit `{record['commit']}` job `{record['job']}` "
            f"failed run `{failed['run_id']}` attempt `{failed['attempt']}` at `{failed['finished_at']}`, "
            f"passed run `{passed['run_id']}` attempt `{passed['attempt']}` at `{passed['finished_at']}`"
        )
    return lines


def _identity(directory: Path) -> dict:
    values: dict[str, object] = {
        "commit": None,
        "job": None,
        "run_id": None,
        "attempt": None,
        "finished_at": None,
        "role": None,
        "github_job": None,
    }
    run_path = directory / "run.json"
    if run_path.is_symlink():
        raise LedgerError("refusing symlink result: run.json")
    if run_path.is_file():
        document = _read_json(run_path)
        if document.get("schema") != SCHEMA:
            raise LedgerError("invalid run schema")
        _take(values, "commit", _sha(document.get("commit"), "commit") if "commit" in document else None)
        if "job" in document:
            _take(values, "job", _job(document.get("job")))
        if "run_id" in document:
            _take(values, "run_id", _number(document.get("run_id"), "run id"))
        if "attempt" in document:
            _take(values, "attempt", _number(document.get("attempt"), "attempt"))
        if "finished_at" in document:
            _take(values, "finished_at", _parse_timestamp(document.get("finished_at")))
    meta_path = directory / "metadata.json"
    if meta_path.is_symlink():
        raise LedgerError("refusing symlink result: metadata.json")
    prepared: datetime | None = None
    if meta_path.is_file():
        metadata = _read_json(meta_path)
        if metadata.get("source_tracked_dirty") is True:
            raise LedgerError("dirty source is not one commit")
        if metadata.get("source_tracked_dirty") not in {None, False}:
            raise LedgerError("invalid source dirty flag")
        if metadata.get("source_revision") is not None:
            _take(values, "commit", _sha(metadata.get("source_revision"), "source revision"))
        identity = metadata.get("identity")
        if identity is not None:
            if not isinstance(identity, dict):
                raise LedgerError("invalid run identity")
            if identity.get("GITHUB_SHA") is not None and values["commit"] is None:
                _take(values, "commit", _sha(identity.get("GITHUB_SHA"), "workflow sha"))
            if identity.get("GITHUB_RUN_ID") is not None:
                _take(values, "run_id", _number(identity.get("GITHUB_RUN_ID"), "run id"))
            if identity.get("GITHUB_RUN_ATTEMPT") is not None:
                _take(values, "attempt", _number(identity.get("GITHUB_RUN_ATTEMPT"), "attempt"))
            if identity.get("GITHUB_JOB") is not None:
                _take(values, "github_job", _job(identity.get("GITHUB_JOB")))
        if isinstance(metadata.get("prepared_at"), str):
            prepared = _parse_timestamp(metadata["prepared_at"])
    _take_artifact_name(values, directory.name)
    _take_role(values, directory)
    file_finish = _read_finish_file(directory)
    explicit = values["finished_at"]
    if explicit is not None and file_finish is not None and explicit != file_finish:
        raise LedgerError("conflicting finish time")
    # The process receipt is the finish. prepared_at is only the install clock.
    finished = explicit if isinstance(explicit, datetime) else file_finish
    if finished is None:
        finished = _read_session_finish(directory)
    if finished is None:
        finished = prepared
    values["finished_at"] = finished
    job = values["job"] if isinstance(values["job"], str) else _compose_job(values["github_job"], values["role"])
    if not all(isinstance(values[key], str) for key in ("commit", "run_id", "attempt")) or not isinstance(job, str):
        raise LedgerError(f"incomplete run identity: {directory.name}")
    if not isinstance(values["finished_at"], datetime):
        raise LedgerError(f"missing finish time: {directory.name}")
    return {
        "commit": values["commit"],
        "job": job,
        "run_id": values["run_id"],
        "attempt": values["attempt"],
        "finished_at": values["finished_at"],
    }


def _take_artifact_name(values: dict, name: str) -> None:
    match = _ARTIFACT.fullmatch(name)
    if match is None:
        return
    _take(values, "run_id", match.group(1))
    _take(values, "attempt", match.group(2))
    role = match.group(3)
    if role is not None:
        if _JOB_PART.fullmatch(role) is None:
            raise LedgerError("invalid artifact role")
        _take(values, "role", role)


def _take_role(values: dict, directory: Path) -> None:
    for name in ("selection.json", "command.json"):
        path = directory / name
        if path.is_symlink():
            raise LedgerError(f"refusing symlink result: {name}")
        if not path.is_file():
            continue
        document = _read_json(path)
        role = document.get("assignment_id")
        if role is None:
            continue
        if not isinstance(role, str) or _JOB_PART.fullmatch(role) is None:
            raise LedgerError("invalid assignment")
        _take(values, "role", role)
        return


def _read_finish_file(directory: Path) -> datetime | None:
    path = directory / "pytest-finish-unix-ns.txt"
    if path.is_symlink():
        raise LedgerError("refusing symlink result: pytest-finish-unix-ns.txt")
    if not path.is_file():
        return None
    text = _read_text(path, 64).strip()
    if not text.isdigit():
        raise LedgerError("invalid finish time")
    return _from_ns(int(text))


def _read_session_finish(directory: Path) -> datetime | None:
    path = directory / "events.jsonl"
    if not path.is_file() or path.is_symlink():
        return None
    latest: int | None = None
    for line in _read_text(path, MAX_EVENTS).splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as error:
            raise LedgerError("invalid pytest result") from error
        if isinstance(row, dict) and row.get("event") == "session_timing":
            stamp = row.get("finished_unix_ns")
            if isinstance(stamp, bool) or not isinstance(stamp, int):
                raise LedgerError("invalid finish time")
            latest = stamp
    if latest is None:
        return None
    return _from_ns(latest)


def _flake_record(commit: str, job: str, nodeid: str, rows: list[tuple[Execution, str]]) -> dict | None:
    ordered = sorted(rows, key=lambda item: item[0].order)
    failures = [execution for execution, outcome in ordered if outcome == "failed"]
    if not failures:
        return None
    first = failures[0]
    passes = [execution for execution, outcome in ordered if outcome == "passed" and execution.order > first.order]
    if not passes:
        return None
    confirming = passes[0]
    return {
        "kind": "flake" if len(failures) == 1 else "repeated",
        "day": _day(confirming.finished_at),
        "commit": commit,
        "job": job,
        "nodeid": nodeid,
        "failures": len(failures),
        "passes": len(passes),
        "failed": _pointer(first),
        "passed": _pointer(confirming),
    }


def _counts(records: list[dict]) -> list[dict]:
    totals: dict[tuple[str, str], list[int]] = {}
    for record in records:
        key = (record["nodeid"], record["job"])
        bucket = totals.setdefault(key, [0, 0, 0])
        bucket[0] += 1
        bucket[1] += record["failures"]
        bucket[2] += record["passes"]
    rows = [
        {"nodeid": nodeid, "job": job, "flakes": flakes, "failures": failures, "passes": passes}
        for (nodeid, job), (flakes, failures, passes) in totals.items()
    ]
    rows.sort(key=lambda row: (-row["flakes"], row["nodeid"], row["job"]))
    return rows


def _pointer(execution: Execution) -> dict:
    return {
        "run_id": execution.run_id,
        "attempt": execution.attempt,
        "finished_at": _format_time(execution.finished_at),
    }


def _empty_day(day: str) -> dict:
    return {"day": day, "flakes": [], "repeated": [], "counts": [], "repeated_counts": []}


def _record_order(record: dict) -> tuple[str, str, str]:
    return (record["nodeid"], record["job"], record["commit"])


def _compose_job(github_job: object, role: object) -> str | None:
    if isinstance(github_job, str) and isinstance(role, str):
        return f"{github_job}/{role}"
    if isinstance(github_job, str):
        return github_job
    if isinstance(role, str):
        return role
    return None


def _merge_outcomes(destination: dict[str, str], source: dict[str, str]) -> None:
    for nodeid, outcome in source.items():
        destination[nodeid] = _worse(destination.get(nodeid), outcome)


def _remember(outcomes: dict[str, str], nodeid: str, raw: str) -> str:
    checked = _check_nodeid(nodeid)
    mapped = _map_outcome(raw)
    if mapped is not None:
        outcomes[checked] = _worse(outcomes.get(checked), mapped)
    return checked


def _map_outcome(raw: str) -> str | None:
    if raw in {"passed", "xpass"}:
        return "passed"
    if raw == "failed":
        return "failed"
    if raw in {"skipped", "xfail"}:
        return None
    raise LedgerError("unknown pytest outcome")


def _worse(left: str | None, right: str) -> str:
    if left == "failed" or right == "failed":
        return "failed"
    return right if left is None else left


def _check_nodeid(nodeid: str) -> str:
    if not isinstance(nodeid, str) or not nodeid or len(nodeid) > MAX_NODEID:
        raise LedgerError("invalid node id")
    if nodeid != nodeid.strip() or any(ord(character) < 32 or character in "|`" for character in nodeid):
        raise LedgerError("invalid node id")
    if "::" not in nodeid:
        parts = nodeid.split("/")
        if not nodeid.endswith(".py") or nodeid.startswith("/") or any(part in {"", ".", ".."} for part in parts):
            raise LedgerError("invalid node id")
    return nodeid


def _take(values: dict, key: str, new: object) -> None:
    if new is None:
        return
    current = values[key]
    if current is None:
        values[key] = new
        return
    if current != new:
        raise LedgerError(f"conflicting {key.replace('_', ' ')}")


def _sha(value: object, label: str) -> str:
    if not isinstance(value, str) or _SHA.fullmatch(value) is None:
        raise LedgerError(f"invalid {label}")
    return value


def _number(value: object, label: str) -> str:
    if isinstance(value, bool):
        raise LedgerError(f"invalid {label}")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str) or _NUM.fullmatch(value) is None:
        raise LedgerError(f"invalid {label}")
    return value


def _job(value: object) -> str:
    if not isinstance(value, str) or "/" in value or _JOB_PART.fullmatch(value) is None:
        raise LedgerError("invalid job")
    return value


def _parse_now(value: str | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    return _parse_timestamp(value)


def _parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not value or value != value.strip():
        raise LedgerError("invalid timestamp")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise LedgerError("invalid timestamp") from error
    if parsed.tzinfo is None:
        raise LedgerError("timestamp needs a timezone")
    return parsed.astimezone(timezone.utc)


def _from_ns(value: int) -> datetime:
    if value < _NS_MIN or value > _NS_MAX:
        raise LedgerError("invalid finish time")
    seconds, remainder = divmod(value, 1_000_000_000)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=remainder // 1000)


def _format_time(value: datetime) -> str:
    utc = value.astimezone(timezone.utc).replace(tzinfo=None)
    spec = "seconds" if utc.microsecond == 0 else "microseconds"
    return utc.isoformat(timespec=spec) + "Z"


def _day(value: datetime) -> str:
    return value.astimezone(timezone.utc).date().isoformat()


def _is_result_name(name: str) -> bool:
    return name in _RESULT_NAMES or name.endswith(".junit.xml")


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(_read_text(path, MAX_JSON))
    except json.JSONDecodeError as error:
        raise LedgerError(f"invalid json: {path.name}") from error
    if not isinstance(value, dict):
        raise LedgerError(f"invalid json: {path.name}")
    return value


def _read_text(path: Path, limit: int) -> str:
    try:
        return _read_bytes(path, limit).decode("utf-8")
    except UnicodeDecodeError as error:
        raise LedgerError(f"invalid utf-8: {path.name}") from error


def _read_bytes(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise LedgerError(f"refusing non-regular file: {path.name}")
    data = path.read_bytes()
    if len(data) > limit:
        raise LedgerError(f"file exceeds limit: {path.name}")
    return data


def _write_json(path: Path, document: dict) -> None:
    path.write_text(json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")




if __name__ == "__main__":
    raise SystemExit(main())
