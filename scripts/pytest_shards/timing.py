"""Ordinary-shard timing model and weight artifact selection.

Weights are module milliseconds from successful validation artifacts. They
stay out of the sealed plan. A source inside the age bound and the near
success window is fresh. A source past that window but still inside the age
bound is refreshed from the newest usable artifact. Missing, corrupt, or
older data keeps the stride.
"""
from __future__ import annotations

import importlib.util
import json
import math
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from .config import (
    ORDINARY_WEIGHT_MAX_AGE_SECONDS,
    ORDINARY_WEIGHT_NEAR_RUNS,
    ORDINARY_WEIGHT_SEARCH_LIMIT,
    ORDINARY_WEIGHTS_PREFIX,
    PASSIVE_TIMING_PREFIX,
)
from .support import ROOT, read_json, source_evidence


def detach_ordinary_weights(value):
    """Remove the timing map. The sealed plan schema stays weights-free."""
    return value.pop("ordinary_weights", None)


def _positive_millis(value):
    # Match the timing conversion range so shard sums remain JSON-encodable.
    return type(value) is int and 1 <= value <= sys.float_info.max


def _measured_seconds(value):
    # Both float accumulation and the final millisecond conversion must fit.
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max / 1000


def _lower_median(values):
    ordered = sorted(values)
    return ordered[(len(ordered) - 1) // 2]


def align_weights(modules, raw):
    """Map current ordinary modules to positive integer milliseconds.

    Unknown keys are dropped. A module with no usable measurement takes the
    lower median of the known positive weights. No known weight means stride.
    """
    if not isinstance(raw, dict):
        return None
    module_set = set(modules)
    known = []
    aligned = {}
    for key, value in raw.items():
        if key not in module_set or not _positive_millis(value):
            continue
        aligned[key] = value
        known.append(value)
    if not known:
        return None
    fill = _lower_median(known)
    return {module: aligned.get(module, fill) for module in modules}


def merge_weight_documents(documents):
    """Element-wise maximum of positive integer milliseconds.

    A later fast sample must not hide an earlier slow sample of the same
    module. Non-positive and non-integer values are ignored. No usable
    sample leaves the caller on the stride.
    """
    merged = {}
    for document in documents:
        if not isinstance(document, dict):
            continue
        for key, value in document.items():
            if type(key) is not str or not _positive_millis(value):
                continue
            previous = merged.get(key)
            if previous is None or value > previous:
                merged[key] = value
    return merged or None


def weights_from_events(path, ordinary):
    """Sum measured case phases into integer milliseconds, minimum 1."""
    try:
        if not isinstance(path, Path) or not path.is_file() or path.is_symlink():
            return {}
        lines = path.read_bytes().splitlines()
    except OSError:
        return {}
    ordinary = set(ordinary)
    seconds = {}
    for line in lines:
        if not line.strip():
            continue
        try:
            row = source_evidence.decode_json(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("event") != "phase_timing" or row.get("report_kind") != "case":
            continue
        if row.get("duration_status") != "measured" or not _measured_seconds(row.get("duration_seconds")):
            continue
        nodeid = row.get("nodeid")
        if not isinstance(nodeid, str) or not nodeid:
            continue
        module = nodeid.split("::", 1)[0]
        if module not in ordinary:
            continue
        seconds.setdefault(module, []).append(row["duration_seconds"])
    result = {}
    for module, samples in seconds.items():
        # Avoid order-dependent millisecond rounding when phases are interleaved.
        try:
            total = math.fsum(samples)
        except OverflowError:
            continue
        if not _measured_seconds(total):
            continue
        result[module] = max(1, int(round(total * 1000)))
    return result


def resolve_ordinary_weights(modules, weights, timing):
    """Return a complete weight map, or None when the stride must be kept."""
    aligned = align_weights(modules, weights)
    if aligned is not None:
        return aligned
    if not isinstance(timing, Path):
        return None
    try:
        events = timing / "events.jsonl" if timing.is_dir() else timing
        measured = weights_from_events(events, modules)
    except (OSError, UnicodeError, ValueError):
        return None
    return align_weights(modules, measured)


def load_weight_document(path):
    """Read a weight JSON file. A missing or corrupt file keeps the stride."""
    if path is None:
        return None
    try:
        if not path.is_file() or path.is_symlink():
            return None
        value = source_evidence.decode_json(path.read_bytes())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def choose_weight_artifact(names):
    """Prefer an ordinary-weights name over a passive timing name."""
    chosen = select_weight_artifact([(None, list(names))])
    return None if chosen is None else chosen[1]


def select_weight_artifact(catalog):
    """Pick from a newest-first ``(run id, artifact names)`` catalog.

    Any ordinary-weights artifact wins over a passive timing artifact. Within
    one kind, the newest run wins.
    """
    weights = None
    timing = None
    for run_id, names in catalog:
        for name in names:
            if not isinstance(name, str):
                continue
            if weights is None and name.startswith(ORDINARY_WEIGHTS_PREFIX):
                weights = (run_id, name)
            elif timing is None and name.startswith(PASSIVE_TIMING_PREFIX):
                timing = (run_id, name)
        if weights is not None:
            break
    return weights or timing


def select_ordinary_weight_artifacts(catalog):
    """Every ordinary-weights artifact in a newest-first catalog.

    ``select_weight_artifact`` still returns one name so a weights artifact
    beats passive timing. Planning merges every weights artifact instead, so
    an older slow sample is not dropped when a newer file exists.
    """
    chosen = []
    for run_id, names in catalog:
        if not isinstance(names, list):
            continue
        for name in names:
            if isinstance(name, str) and name.startswith(ORDINARY_WEIGHTS_PREFIX):
                chosen.append((run_id, name))
    return chosen


def artifact_names_from_listing(text):
    """Parse ``name<TAB>expired`` lines. Expired and unrelated names are omitted."""
    names = []
    for line in text.splitlines():
        name, separator, expired = line.partition("\t")
        if separator != "\t" or expired != "false":
            continue
        if name.startswith(ORDINARY_WEIGHTS_PREFIX) or name.startswith(PASSIVE_TIMING_PREFIX):
            names.append(name)
    return names


def _default_gh(argv):
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return 1, "", ""
    # stderr can echo a request URL. Keep it off the console.
    return completed.returncode, completed.stdout, ""


def _download_ordinary_weights(run, run_id, name):
    """Return ``(document, reason)``. A missing file keeps the caller's stride."""
    destination = Path(tempfile.mkdtemp(prefix="ordinary-weights-"))
    try:
        code, _stdout, _stderr = run([
            "gh", "run", "download", str(run_id), "-R", "onesyue/yueto-ci",
            "-n", name, "-D", str(destination),
        ])
        if code != 0:
            return None, "artifact download failed"
        found = [path for path in destination.rglob("ordinary-weights.json")
                 if path.is_file() and not path.is_symlink()]
        if len(found) != 1:
            return None, "ordinary weights file missing"
        document = load_weight_document(found[0])
        if not document:
            return None, "ordinary weights file unusable"
        return document, ""
    finally:
        shutil.rmtree(destination, ignore_errors=True)


def _parse_created_at(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _parse_successes(listed):
    """Newest-first successes. A non-list is rejected; bad rows are skipped."""
    if not isinstance(listed, list):
        return None
    rows = []
    for item in listed:
        if not isinstance(item, dict) or type(item.get("databaseId")) is not int:
            continue
        run_id = item["databaseId"]
        if run_id < 1:
            continue
        rows.append({
            "run_id": run_id,
            "created": _parse_created_at(item.get("createdAt")),
            "runs_behind": len(rows),
        })
    return rows


def _source_detail(row, now):
    age = int((now - row["created"]).total_seconds())
    return f"source_run={row['run_id']} age={age}s runs_behind={row['runs_behind']}"


def classify_duration_age(runs_behind, age_seconds):
    """Return fresh, refreshed, or unusable for one duration source.

    ``runs_behind`` counts newer successful runs. A source past the near
    window is refreshed when its age is still inside the bound.
    """
    if (type(runs_behind) is not int or runs_behind < 0
            or type(age_seconds) is not int or age_seconds < 0
            or age_seconds > ORDINARY_WEIGHT_MAX_AGE_SECONDS):
        return "unusable"
    if runs_behind >= ORDINARY_WEIGHT_NEAR_RUNS:
        return "refreshed"
    return "fresh"


def _aware_now(now):
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now lacks a timezone")
    return now.astimezone(timezone.utc)


def _artifact_names(run, run_id):
    code, stdout, _stderr = run([
        "gh", "api", "--paginate",
        f"/repos/onesyue/yueto-ci/actions/runs/{run_id}/artifacts",
        "--jq", ".artifacts[] | [.name, .expired] | @tsv",
    ])
    if code != 0:
        return None
    return artifact_names_from_listing(stdout)


def _has_weights(names):
    return any(name.startswith(ORDINARY_WEIGHTS_PREFIX) for name in names)


def _collect_duration_catalog(run, successes, now):
    """Artifact names still inside the age bound, newest first.

    The first over-age duration artifact is remembered so a refusal can name
    it. It is not downloaded and it is not merged into the weights.
    """
    catalog = []
    meta = {}
    stale = None
    newest_weight_behind = None
    weight_count = 0
    max_age = timedelta(seconds=ORDINARY_WEIGHT_MAX_AGE_SECONDS)
    for row in successes:
        behind = row["runs_behind"]
        if behind >= ORDINARY_WEIGHT_SEARCH_LIMIT:
            break
        if (newest_weight_behind is not None
                and behind - newest_weight_behind >= ORDINARY_WEIGHT_NEAR_RUNS):
            break
        created = row["created"]
        if created is None or created > now:
            continue
        if now - created > max_age:
            if newest_weight_behind is None and stale is None:
                names = _artifact_names(run, row["run_id"])
                if names:
                    stale = row
            break
        names = _artifact_names(run, row["run_id"])
        if names is None:
            continue
        meta[row["run_id"]] = row
        catalog.append((row["run_id"], names))
        if not _has_weights(names):
            continue
        weight_count += 1
        if newest_weight_behind is None:
            newest_weight_behind = behind
        if weight_count >= ORDINARY_WEIGHT_NEAR_RUNS:
            break
    return catalog, meta, stale


def _with_source(reason, row, now):
    if row is None or row.get("created") is None:
        return reason
    return f"{reason}; {_source_detail(row, now)}"


def fetch_previous_ordinary_weights(output, timing_output, runner=None, now=None):
    """Merge fresh ordinary-weight artifacts. Unusable history keeps the stride.

    The written file is only module milliseconds. Source run and age are
    returned for the diagnostic and are not stored in the weight document.
    """
    run = runner or _default_gh
    now = _aware_now(now)
    code, stdout, _stderr = run([
        "gh", "run", "list", "-R", "onesyue/yueto-ci", "-w", "build.yml",
        "-s", "success", "-L", str(ORDINARY_WEIGHT_SEARCH_LIMIT),
        "--json", "databaseId,createdAt",
    ])
    if code != 0:
        return "stride", "run list failed"
    try:
        listed = json.loads(stdout)
    except json.JSONDecodeError:
        return "stride", "run list was not JSON"
    successes = _parse_successes(listed)
    if successes is None:
        return "stride", "run list was not a list"
    catalog, meta, stale = _collect_duration_catalog(run, successes, now)
    weight_artifacts = select_ordinary_weight_artifacts(catalog)
    if weight_artifacts:
        documents = []
        failure = None
        failure_row = None
        used = None
        for run_id, name in weight_artifacts:
            document, reason = _download_ordinary_weights(run, run_id, name)
            if document is None:
                if failure is None:
                    failure = reason
                    failure_row = meta.get(run_id)
                continue
            if used is None:
                used = run_id
            documents.append(document)
        merged = merge_weight_documents(documents)
        if merged is None:
            return "stride", _with_source(
                failure or "ordinary weights file unusable", failure_row, now)
        row = meta[used]
        age = int((now - row["created"]).total_seconds())
        kind = classify_duration_age(row["runs_behind"], age)
        detail = _source_detail(row, now)
        if kind == "unusable":
            return "stride", f"stale {detail}"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(merged, sort_keys=True) + "\n")
        status = "timed" if kind == "fresh" else "refreshed"
        return status, detail
    chosen = select_weight_artifact(catalog)
    if chosen is None or str(chosen[1]).startswith(ORDINARY_WEIGHTS_PREFIX):
        if stale is not None:
            return "stride", f"stale {_source_detail(stale, now)}"
        return "stride", "no usable artifact"
    run_id, name = chosen
    row = meta[run_id]
    detail = _source_detail(row, now)
    age = int((now - row["created"]).total_seconds())
    kind = classify_duration_age(row["runs_behind"], age)
    if kind == "unusable":
        return "stride", f"stale {detail}"
    destination = Path(tempfile.mkdtemp(prefix="ordinary-weights-"))
    try:
        code, _stdout, _stderr = run([
            "gh", "run", "download", str(run_id), "-R", "onesyue/yueto-ci",
            "-n", name, "-D", str(destination),
        ])
        if code != 0:
            return "stride", f"artifact download failed; {detail}"
        found = [path for path in destination.rglob("events.jsonl")
                 if path.is_file() and not path.is_symlink()]
        if len(found) != 1:
            return "stride", f"timing events missing; {detail}"
        timing_output.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(found[0], timing_output / "events.jsonl")
        status = "timed-events" if kind == "fresh" else "refreshed-events"
        return status, detail
    finally:
        shutil.rmtree(destination, ignore_errors=True)


def ordinary_shard_evidence_dirs(evidence):
    """Ordinary shard directories, excluding reference collect-only copies."""
    if not isinstance(evidence, Path) or not evidence.is_dir():
        return []
    selected = []
    for child in sorted(evidence.iterdir()):
        name = child.name
        if not child.is_dir() or child.is_symlink():
            continue
        if not name.startswith("ops-shard-") or "-ordinary-" not in name or "-reference-" in name:
            continue
        selected.append(child)
    return selected


def publish_ordinary_weights(admission, evidence, output):
    """Write module milliseconds from ordinary shard events. Return whether written."""
    try:
        assignments = admission["ops_plan"]["assignments"]
        ordinary = [
            module
            for item in assignments
            if isinstance(item, dict) and str(item.get("id", "")).startswith("ordinary-")
            for module in item.get("modules", [])
        ]
    except (KeyError, TypeError, AttributeError):
        return False
    if not ordinary:
        return False
    totals = {}
    for directory in ordinary_shard_evidence_dirs(evidence):
        for module, millis in weights_from_events(directory / "events.jsonl", ordinary).items():
            totals[module] = totals.get(module, 0) + millis
    if not totals:
        return False
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(totals, sort_keys=True, indent=2) + "\n")
    return True


def previous_ordinary_weights_command(args, runner=None, now=None):
    try:
        status, reason = fetch_previous_ordinary_weights(
            args.output, args.timing_output, runner=runner, now=now)
    except (OSError, ValueError, TypeError):
        status, reason = "stride", "previous weights unavailable"
    if status == "stride":
        print(f"ORDINARY_WEIGHTS: stride ({reason})", file=sys.stderr)
    else:
        print(f"ORDINARY_WEIGHTS: {status} ({reason})", file=sys.stderr)
    return 0


def publish_ordinary_weights_command(args):
    try:
        wrote = publish_ordinary_weights(read_json(args.admission), args.evidence, args.output)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        wrote = False
    print("ORDINARY_WEIGHTS: published" if wrote else "ORDINARY_WEIGHTS: absent", file=sys.stderr)
    return 0


def load_timing():
    spec = importlib.util.spec_from_file_location("existing_pytest_timing",
                                                 ROOT / "scripts/pytest-timing.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
