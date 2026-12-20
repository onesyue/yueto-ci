#!/usr/bin/env python3
"""Keep the public deadman copy generated from one named YueOps commit.

YueOps is the only producer. ``yueops-producer.json`` names that commit and
the sha256 of each generated file. ``--check`` fails when a copy's digest
does not match the pin. ``--check --repo <checkout>`` also reads the named
commit and fails when the copy drifted from it. ``--apply --repo`` rewrites
the copies from that commit. The copies stay byte-identical to YueOps; this
script does not insert a header.

Use --receipt PATH (or - for stdin) for an offline alert-chain diagnosis.
--json emits one redacted result for any mode, including failures.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import runpy
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import NoReturn

if __package__:
    from .ops_host_public import parse_json_object
else:
    from ops_host_public import parse_json_object

REPOSITORY = "onesyue/yueops"
PIN_NAME = "yueops-producer.json"
COPIES = (
    (
        "scripts/alert-chain-deadman-check.py",
        "scripts/alert-chain-deadman-check.py",
    ),
    (
        "config/alert-chain-deadman-observer-contract.json",
        "config/alert-chain-deadman-observer-contract.json",
    ),
)


class ProducerError(SystemExit):
    """Keep the original CLI message separate from the public diagnostic code."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _io_reason(exc: OSError | subprocess.TimeoutExpired) -> str:
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return "timeout"
    if isinstance(exc, (ConnectionError, socket.gaierror)) or exc.errno in {
        errno.ENETDOWN,
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
    }:
        return "network"
    return "io"


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_COUNT"] = "0"
    return env


def _git(repo: Path, args: tuple[str, ...]) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        timeout=30,
        env=_git_env(),
    )
    if result.returncode:
        error = result.stderr.lower()
        if b"timed out" in error or b"connection timeout" in error:
            raise ProducerError("timeout", "deadman producer git read timed out")
        if any(
            marker in error
            for marker in (
                b"could not resolve host",
                b"failed to connect",
                b"network is unreachable",
                b"connection refused",
                b"connection reset",
            )
        ):
            raise ProducerError("network", "deadman producer git network failure")
    return result


def _git_bytes(repo: Path, args: tuple[str, ...]) -> bytes:
    result = _git(repo, args)
    if result.returncode != 0:
        raise ProducerError(
            "git", "deadman producer could not read the named yueops commit"
        )
    return result.stdout


def _copy_path(root: Path, relative: str) -> Path:
    parts = Path(relative).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ProducerError(
            "invalid_path", f"deadman copy path is not relative: {relative}"
        )
    return root.joinpath(*parts)


def _hex(value: object, size: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) == size
        and all(character in "0123456789abcdef" for character in value)
    )


def _copy_row_ok(row: object, expected: tuple[str, str]) -> bool:
    if not isinstance(row, dict) or set(row) != {"source", "copy", "sha256"}:
        return False
    return (
        row["source"] == expected[0]
        and row["copy"] == expected[1]
        and _hex(row["sha256"], 64)
    )


def _pin_ok(pin: object) -> bool:
    if not isinstance(pin, dict) or set(pin) != {"repository", "sha", "copies"}:
        return False
    copies = pin["copies"]
    if pin["repository"] != REPOSITORY or not _hex(pin["sha"], 40):
        return False
    if not isinstance(copies, list) or len(copies) != len(COPIES):
        return False
    return all(_copy_row_ok(row, expected) for row, expected in zip(copies, COPIES))


def load_pin(root: Path) -> dict:
    path = root / PIN_NAME
    if not path.is_file() or path.is_symlink():
        raise ProducerError("missing_pin", "deadman producer pin is absent")
    try:
        pin = parse_json_object(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        reason = _io_reason(exc) if isinstance(exc, OSError) else "invalid_pin"
        raise ProducerError(
            reason, "deadman producer pin is not the yueops contract"
        ) from exc
    if not _pin_ok(pin):
        raise ProducerError(
            "invalid_pin", "deadman producer pin does not name the yueops copies"
        )
    return pin


def _read_copy(path: Path, relative: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ProducerError("invalid_copy", f"hand-edited deadman copy: {relative}")
    return path.read_bytes()


def _validate_copy(relative: str, data: bytes) -> None:
    if not relative.endswith(".json"):
        return
    try:
        contract = parse_json_object(data.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ProducerError(
            "invalid_contract", "invalid deadman observer contract"
        ) from exc
    version = contract.get("schema_version")
    if type(version) is not int or version != 1:
        raise ProducerError(
            "invalid_contract", "invalid deadman observer contract schema"
        )


def blob_at(repo: Path, sha: str, source: str) -> bytes:
    if _git(repo, ("cat-file", "-e", f"{sha}^{{commit}}")).returncode != 0:
        raise ProducerError("missing_commit", f"named yueops SHA is absent: {sha}")
    if _git(repo, ("cat-file", "-e", f"{sha}:{source}")).returncode != 0:
        raise ProducerError(
            "missing_source", f"deadman source is absent from {sha}: {source}"
        )
    oid = (
        _git_bytes(repo, ("rev-parse", "--verify", f"{sha}:{source}"))
        .decode("ascii")
        .strip()
    )
    return _git_bytes(repo, ("cat-file", "blob", oid))


def check(root: Path, repo: Path | None = None, *, quiet: bool = False) -> None:
    pin = load_pin(root)
    for row in pin["copies"]:
        relative = row["copy"]
        data = _read_copy(_copy_path(root, relative), relative)
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ProducerError(
                "digest_mismatch", f"hand-edited deadman copy: {relative}"
            )
        _validate_copy(relative, data)
        if repo is None:
            continue
        if blob_at(repo, pin["sha"], row["source"]) != data:
            raise ProducerError(
                "source_drift",
                f"deadman copy drifted from yueops SHA {pin['sha']}: {row['source']}",
            )
    if not quiet:
        print(f"deadman producer: ok ({pin['sha']})")


def apply(
    root: Path, repo: Path, sha: str | None = None, *, quiet: bool = False
) -> None:
    if sha is None:
        sha = str(load_pin(root)["sha"])
    if not _hex(sha, 40):
        raise ProducerError(
            "invalid_sha", "yueops SHA must be 40 lowercase hex characters"
        )
    # Finish all Git reads before writing any copy, including on a late timeout.
    sources = [(source, copy, blob_at(repo, sha, source)) for source, copy in COPIES]
    for _, copy, data in sources:
        _validate_copy(copy, data)
    copies = []
    for source, copy, data in sources:
        path = _copy_path(root, copy)
        if path.is_symlink():
            raise ProducerError("invalid_copy", f"hand-edited deadman copy: {copy}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        copies.append(
            {"source": source, "copy": copy, "sha256": hashlib.sha256(data).hexdigest()}
        )
    pin = {"repository": REPOSITORY, "sha": sha, "copies": copies}
    (root / PIN_NAME).write_text(json.dumps(pin, indent=2) + "\n", encoding="utf-8")
    if not quiet:
        print(f"deadman producer: wrote {sha}")


def _summary(operation: str, state: str, code: int, **fields: object) -> int:
    # Never include argv, paths, receipt details, exception messages or Git output.
    print(
        json.dumps(
            {"operation": operation, "state": state, "exit_code": code, **fields}
        )
    )
    return code


class _JsonParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise SystemExit(_summary("usage", "error", 2, reason="invalid_arguments"))


def _receipt_state(
    path: str, limit: int, checker: dict
) -> tuple[str, str, float | None]:
    try:
        if path == "-":
            raw = (
                sys.stdin.buffer.read().decode("utf-8")
                if hasattr(sys.stdin, "buffer")
                else sys.stdin.read()
            )
        else:
            raw = Path(path).read_text(encoding="utf-8")
        now = time.time()
        if not raw.strip():
            return "missing", "empty", None
        payload = parse_json_object(raw)
        epoch = payload.get("epoch")
        if isinstance(epoch, bool) or not isinstance(epoch, (int, float)):
            return "corrupt", "invalid_epoch", None
        age = now - float(epoch)
        if not isinstance(payload.get("status"), str):
            return "corrupt", "invalid_status", None
        problems = payload.get("problems", [])
        if not isinstance(problems, list) or not all(
            isinstance(p, str) for p in problems
        ):
            return "corrupt", "invalid_problems", None
        verdict = checker["evaluate"](raw, now=now, max_age_seconds=limit)
    except FileNotFoundError:
        return "missing", "not_found", None
    except OSError as exc:
        return "missing", _io_reason(exc), None
    except (ValueError, RecursionError, OverflowError):
        return "corrupt", "invalid_receipt", None
    reason = "clock_skew" if verdict.state == "corrupt" else verdict.state
    return verdict.state, reason, age


def _diagnose_receipt(args: argparse.Namespace) -> int:
    # The checker is a byte-for-byte YueOps mirror. Only load our sibling, never
    # code from a caller-supplied --root or --repo.
    root = Path(__file__).resolve().parents[1]
    check(root, quiet=True)
    checker = runpy.run_path(str(root / COPIES[0][1]))
    limit = args.max_age_seconds
    if limit is None:
        limit = checker["DEFAULT_MAX_AGE_SECONDS"]
    state, reason, age = _receipt_state(args.receipt, limit, checker)
    code = 0 if state == "ok" else 1
    if args.json:
        return _summary(
            "receipt",
            state,
            code,
            reason=reason,
            age_seconds=age,
            max_age_seconds=limit,
        )
    print(f"alert-chain deadman: {state}")
    return code


def _run(args: argparse.Namespace) -> int:
    if args.receipt is not None:
        return _diagnose_receipt(args)
    root = args.root if args.root is not None else Path(__file__).resolve().parents[1]
    if args.apply:
        if args.repo is None:
            raise ProducerError("missing_repo", "--apply requires --repo")
        apply(root, args.repo, args.sha, quiet=args.json)
    else:
        if args.sha is not None:
            raise ProducerError("unexpected_sha", "--sha is only valid with --apply")
        check(root, args.repo, quiet=args.json)
    if args.json:
        return _summary(
            "apply" if args.apply else "check",
            "ok",
            0,
            copies=len(COPIES),
            repo_checked=args.repo is not None,
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser_type = _JsonParser if "--json" in argv else argparse.ArgumentParser
    parser = parser_type(description=(__doc__ or "").split("\n", 1)[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument(
        "--receipt", help="check an offline heartbeat file, or - for stdin"
    )
    parser.add_argument(
        "--max-age-seconds", type=int, help="receipt age and clock skew limit"
    )
    parser.add_argument(
        "--json", action="store_true", help="emit a redacted JSON summary"
    )
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--sha")
    parser.add_argument("--root", type=Path)
    args = parser.parse_args(argv)
    if args.max_age_seconds is not None and (
        args.receipt is None or args.max_age_seconds <= 0
    ):
        parser.error("--max-age-seconds requires --receipt and a positive limit")
    if args.receipt is not None and any(
        x is not None for x in (args.root, args.repo, args.sha)
    ):
        parser.error("--receipt cannot be combined with producer options")
    try:
        return _run(args)
    except ProducerError as exc:
        if not args.json:
            raise
        reason = exc.reason
    except (OSError, subprocess.TimeoutExpired) as exc:
        reason = _io_reason(exc)
        if not args.json:
            raise SystemExit(f"deadman producer failed: {reason}") from exc
    operation = (
        "receipt" if args.receipt is not None else "apply" if args.apply else "check"
    )
    return _summary(operation, "error", 1, reason=reason)


if __name__ == "__main__":
    raise SystemExit(main())
