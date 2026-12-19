"""Compare a saved catalog or matrix report with the local pins and cell plan."""

from pathlib import Path

from native_node_contract.diagnostics import Diagnostics
from native_node_contract.manifest import ManifestError, parse_manifest

from client_matrix.catalog import (
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_UNSUPPORTED,
    is_commit_ref,
)
from client_matrix.runner import client_records, plans


def _entries(check: Diagnostics, name: str, rows: object, fields: tuple[str, ...], expected: dict):
    """Match by identity, independent of row order. Only print known identifiers."""
    if not isinstance(rows, list):
        check.add(name, "expected an array")
        return
    seen = set()
    for index, row in enumerate(rows):
        path = f"{name}[{index}]"
        if not isinstance(row, dict):
            check.add(path, "expected an object")
            continue
        key = tuple(row.get(field, "") for field in fields)
        if not all(isinstance(value, str) and value for value in key):
            check.add(path, f"missing or invalid {'/'.join(fields)}")
        elif key not in expected:
            check.add(path, "unexpected entry")
        elif key in seen:
            check.add(path, "duplicate entry")
        else:
            seen.add(key)
            yield f"{name}[{'/'.join(key)}]", row, expected[key]
    for key in expected:
        if key not in seen:
            check.add(f"{name}[{'/'.join(key)}]", "missing")


def _cells(check: Diagnostics, report: dict) -> None:
    expected = {(plan.client_id, plan.protocol): plan for plan in plans()}
    counts = {STATUS_PASS: 0, STATUS_FAIL: 0, STATUS_UNSUPPORTED: 0, "total": 0}
    for path, row, plan in _entries(check, "cells", report.get("cells"), ("client", "protocol"), expected):
        if row.keys() - {"client", "protocol", "status", "detail"}:
            check.add(path, "unexpected field")
        if not isinstance(row.get("detail"), str):
            check.add(path + ".detail", "expected a string")
        status = row.get("status")
        if status not in (STATUS_PASS, STATUS_FAIL, STATUS_UNSUPPORTED):
            check.add(path + ".status", "missing or invalid status")
            continue
        if not plan.supported and status != STATUS_UNSUPPORTED:
            check.add(path + ".status", "expected unsupported")
        counts[status] += 1
        counts["total"] += 1
    check.summary.update(counts)
    if isinstance(report.get("summary"), dict):
        check.compare(report["summary"], counts, "summary.")
    else:
        check.add("summary", "expected an object")


def explain(path: Path, expected_ref: str | None, check: Diagnostics) -> None:
    data = parse_manifest(path.read_text(encoding="utf-8"))
    if expected_ref is not None and not is_commit_ref(expected_ref):
        raise ValueError("yue-node ref must be 40 lowercase hex characters")
    if isinstance(data, dict):
        if data.keys() - {"clients", "cells", "yue_node_ref", "summary", "report_only"}:
            check.add("$", "unexpected field")
        clients = data.get("clients")
        ref = data.get("yue_node_ref")
        if not is_commit_ref(ref):
            check.add("yue_node_ref", "missing or invalid commit SHA")
        elif expected_ref is not None and ref != expected_ref:
            check.add("yue_node_ref", "mismatch")
        if not isinstance(data.get("report_only"), bool):
            check.add("report_only", "expected a boolean")
        _cells(check, data)
    elif isinstance(data, list):
        clients = data
        if expected_ref is not None:
            check.add("yue_node_ref", "catalog has no node revision")
    else:
        raise ManifestError("expected a catalog array or matrix report object")
    pins = client_records(include_asset=isinstance(data, dict))
    expected = {(pin["client_id"],): pin for pin in pins}
    check.summary["clients"] = len(clients) if isinstance(clients, list) else 0
    for name, actual, pin in _entries(check, "clients", clients, ("client_id",), expected):
        check.compare(actual, pin, name + ".")
