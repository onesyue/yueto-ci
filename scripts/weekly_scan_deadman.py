#!/usr/bin/env python3
"""Fail when weekly vulnerability or daily image-rescan runs are stale or failing.

The scheduled workflow is the alert: a red run is what the alert chain
surfaces. This checker evaluates weekly-vuln-sbom freshness alongside daily
image-rescan freshness and latest-run conclusion from run lists.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

WEEKLY_SCAN_SUCCESS_MAX_AGE = timedelta(days=8)
IMAGE_RESCAN_SUCCESS_MAX_AGE = timedelta(hours=36)


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp lacks a timezone: {value}")
    return parsed.astimezone(timezone.utc)


def _run_moment(run: dict) -> datetime:
    created = run.get("createdAt") or run.get("created_at")
    if not isinstance(created, str):
        raise ValueError("workflow run is missing createdAt")
    return _parse_time(created)


def latest_success(runs: object) -> datetime | None:
    if not isinstance(runs, list):
        raise ValueError("run list must be a JSON array")
    latest: datetime | None = None
    for run in runs:
        if not isinstance(run, dict) or run.get("conclusion") != "success":
            continue
        moment = _run_moment(run)
        if latest is None or moment > latest:
            latest = moment
    return latest


def latest_run(runs: object) -> tuple[datetime, str | None] | None:
    if not isinstance(runs, list):
        raise ValueError("run list must be a JSON array")
    newest: tuple[datetime, str | None] | None = None
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError("workflow run entry must be a JSON object")
        moment = _run_moment(run)
        conclusion = run.get("conclusion")
        if conclusion is not None and not isinstance(conclusion, str):
            raise ValueError("workflow run conclusion must be a string or null")
        if newest is None or moment > newest[0]:
            newest = (moment, conclusion)
    return newest


def evaluate_image_rescan(runs: object, now: datetime) -> tuple[bool, str]:
    if now.tzinfo is None:
        raise ValueError("now lacks a timezone")
    now = now.astimezone(timezone.utc)
    newest = latest_run(runs)
    if newest is None:
        return False, "image rescan has no completed run"
    newest_moment, newest_conclusion = newest
    if newest_conclusion != "success":
        return (
            False,
            f"image rescan latest run at {newest_moment.isoformat()} "
            f"concluded {newest_conclusion or 'unknown'}",
        )
    latest = latest_success(runs)
    assert latest is not None
    age = now - latest
    if age > IMAGE_RESCAN_SUCCESS_MAX_AGE:
        hours = int(IMAGE_RESCAN_SUCCESS_MAX_AGE.total_seconds() // 3600)
        return (
            False,
            "image rescan last succeeded "
            f"{latest.isoformat()} which is outside "
            f"{hours} hours",
        )
    return True, f"image rescan last succeeded {latest.isoformat()}"


def evaluate(
    runs: object,
    now: datetime,
    *,
    image_rescan_runs: object | None = None,
) -> tuple[bool, str]:
    if now.tzinfo is None:
        raise ValueError("now lacks a timezone")
    now = now.astimezone(timezone.utc)
    latest = latest_success(runs)
    if latest is None:
        weekly_ok, weekly_detail = False, "weekly scan has no successful run"
    else:
        age = now - latest
        if age > WEEKLY_SCAN_SUCCESS_MAX_AGE:
            weekly_ok, weekly_detail = (
                False,
                "weekly scan last succeeded "
                f"{latest.isoformat()} which is outside "
                f"{WEEKLY_SCAN_SUCCESS_MAX_AGE.days} days",
            )
        else:
            weekly_ok, weekly_detail = True, f"weekly scan last succeeded {latest.isoformat()}"
    if image_rescan_runs is None:
        return weekly_ok, weekly_detail
    rescan_ok, rescan_detail = evaluate_image_rescan(image_rescan_runs, now)
    return weekly_ok and rescan_ok, f"{weekly_detail}; {rescan_detail}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--image-rescan-runs", type=Path)
    parser.add_argument("--now", required=True)
    args = parser.parse_args(argv)
    runs = json.loads(args.runs.read_text(encoding="utf-8"))
    image_rescan_runs = (
        json.loads(args.image_rescan_runs.read_text(encoding="utf-8"))
        if args.image_rescan_runs is not None
        else None
    )
    ok, detail = evaluate(
        runs,
        _parse_time(args.now),
        image_rescan_runs=image_rescan_runs,
    )
    print(detail)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
