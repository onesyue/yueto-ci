#!/usr/bin/env python3
"""Resolve the deployed YueOps revision from onesyue/yueto release/yueops-web.yaml.

Used by alert-chain-deadman.yml so the canonical YueOps checkout tracks the
deployed production revision rather than an unshipped master commit, falling
back to ci/siblings.lock only when the private release ledger is unavailable.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
SHA = re.compile(r"^[0-9a-f]{40}$")


def _load(name: str):
    path = SCRIPTS / name
    spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def resolve_deployed_or_locked(lock_path: Path, token: str, *, desired_reader=None) -> str:
    siblings = _load("update-siblings-lock.py")
    pins = siblings.load_lock(lock_path)
    fallback = pins["yueops"]
    if not token:
        return fallback
    if desired_reader is None:
        planner = _load("plan-yueops-master-validate.py")
        desired_reader = planner.resolve_desired_revision
    try:
        resolved = desired_reader(token)
    except Exception:
        resolved = None
    if isinstance(resolved, str) and SHA.fullmatch(resolved):
        return resolved
    return fallback


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--lock", type=Path, required=True)
    args = parser.parse_args(argv)
    token = os.environ.get("GH_API_TOKEN", "").strip()
    print(resolve_deployed_or_locked(args.lock, token))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
