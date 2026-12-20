"""Exercise both handoff CLIs using local JSON and no GitHub credentials."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent
DIGEST = "sha256:" + "a" * 64
ARTIFACT = {"name": "candidate-42-1-web", "expired": False}
RECEIPT = {
    "schema": 1,
    "service": "web",
    "repository": "onesyue/app",
    "source_sha": "b" * 40,
    "workflow_sha": "c" * 40,
    "run_id": "42",
    "run_attempt": "1",
    "image": "ghcr.io/onesyue/web",
    "digest": DIGEST,
}


def read_receipt(path, **extra):
    env = {
        "PATH": os.environ["PATH"],
        "CANDIDATE_SERVICE": "web",
        "CANDIDATE_REPOSITORY": "onesyue/app",
        "CANDIDATE_SOURCE_SHA": "b" * 40,
        "GITHUB_SHA": "c" * 40,
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "2",
        "CANDIDATE_BUILT_ATTEMPT": "1",
        **extra,
    }
    return subprocess.run(
        [sys.executable, SCRIPTS / "candidate-receipt.py", "read", path],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def select_artifact(path):
    return subprocess.run(
        [
            sys.executable,
            SCRIPTS / "candidate-artifact.py",
            "select",
            "--run-id",
            "42",
            "--run-attempt",
            "2",
            "--family",
            "candidate",
            "--service",
            "web",
            "--artifacts",
            path,
        ],
        text=True,
        capture_output=True,
        check=False,
    )


def assert_refused(result, prefix):
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith(prefix)
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("field", RECEIPT)
def test_candidate_receipt_requires_each_field(tmp_path, field):
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps({k: v for k, v in RECEIPT.items() if k != field}))
    assert_refused(read_receipt(path), "candidate receipt refused")


@pytest.mark.parametrize(
    "change",
    [
        {"schema": True},
        {"schema": 1.0},
        {"schema": 2},
        {"run_attempt": 1},
        {"run_id": 42},
        {"source_sha": "d" * 40},
        {"extra": "field"},
    ],
)
def test_candidate_receipt_requires_exact_schema_and_identity(tmp_path, change):
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(RECEIPT | change))
    assert_refused(read_receipt(path), "candidate receipt refused")


@pytest.mark.parametrize(
    "raw",
    [
        b"{",
        b"\xff",
        b"[]",
        b'{"digest":"invalid",' + json.dumps(RECEIPT).encode()[1:],
    ],
)
def test_candidate_corrupt_or_ambiguous_receipt(tmp_path, raw):
    path = tmp_path / "receipt.json"
    path.write_bytes(raw)
    assert_refused(read_receipt(path), "candidate receipt refused")


def test_candidate_pinned_digest_and_earlier_attempt(tmp_path):
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(RECEIPT))
    for extra in ({}, {"CANDIDATE_DIGEST": DIGEST}):
        result = read_receipt(path, **extra)
        assert result.returncode == 0 and not result.stderr
        assert result.stdout == f"digest={DIGEST}\n"
    mismatch = read_receipt(path, CANDIDATE_DIGEST="sha256:" + "f" * 64)
    assert_refused(mismatch, "candidate receipt refused")
    assert DIGEST not in mismatch.stderr


@pytest.mark.parametrize(
    "value",
    [
        None,
        1,
        DIGEST[:-1],
        DIGEST + "0",
        DIGEST.upper(),
        DIGEST + "\n",
        "sha512:" + "a" * 64,
    ],
)
def test_candidate_checksums_require_canonical_sha256(tmp_path, value):
    path = tmp_path / "data.json"
    path.write_text(json.dumps(RECEIPT | {"digest": value}))
    assert_refused(read_receipt(path), "candidate receipt refused")
    path.write_text(json.dumps([ARTIFACT | {"digest": value}]))
    assert_refused(select_artifact(path), "handoff artifact refused")


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"expired": False},
        {"name": ARTIFACT["name"]},
        ARTIFACT | {"expired": 0},
        ARTIFACT | {"expired": "false"},
        ARTIFACT | {"name": 42},
    ],
)
def test_candidate_bad_entry_cannot_be_skipped_in_favor_of_valid_entry(tmp_path, bad):
    path = tmp_path / "artifacts.json"
    path.write_text(json.dumps([bad, ARTIFACT | {"name": "candidate-42-2-web"}]))
    assert_refused(select_artifact(path), "handoff artifact refused")


def test_candidate_artifact_wrapper_and_duplicate_fields(tmp_path):
    path = tmp_path / "artifacts.json"
    payload = {"artifacts": [ARTIFACT | {"digest": DIGEST}]}
    path.write_text(json.dumps(payload))
    result = select_artifact(path)
    assert result.returncode == 0 and not result.stderr
    assert result.stdout == "built_attempt=1\nname=candidate-42-1-web\n"
    path.write_text('{"artifacts":[],' + json.dumps(payload)[1:])
    assert_refused(select_artifact(path), "handoff artifact refused")
