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


def receipt(path, *args, operation="read", **extra):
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
        [sys.executable, SCRIPTS / "candidate-receipt.py", operation, path, *args],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def read_receipt(path, **extra):
    return receipt(path, **extra)


def select_artifact(path, *args):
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
            *args,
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


def diagnostic(result, *, code=0):
    assert result.returncode == code
    assert result.stderr == ""
    assert len(result.stdout.splitlines()) == 1
    for private in ("private-fixture", ARTIFACT["name"], DIGEST, RECEIPT["source_sha"]):
        assert private not in result.stdout
    data = json.loads(result.stdout)
    assert data["ok"] is (code == 0)
    assert type(data["checked"]) is int
    assert isinstance(data["errors"], list)
    assert bool(data["errors"]) is (code != 0)
    return data


def test_json_selects_earlier_attempt_and_omits_artifact_metadata(tmp_path):
    path = tmp_path / "artifacts.json"
    items = [{"name": "private-fixture", "expired": True}, ARTIFACT | {"digest": DIGEST}]
    path.write_text(json.dumps({"artifacts": items}))
    data = diagnostic(select_artifact(path, "--json"))
    assert (data["built_attempt"], data["checked"]) == ("1", 2)
    path.write_text(json.dumps([ARTIFACT, ARTIFACT]))
    assert "duplicate" in diagnostic(select_artifact(path, "--json"), code=1)["errors"][0]


def test_json_write_read_and_exclusive_creation(tmp_path):
    path = tmp_path / "private-fixture.json"
    write_env = {"GITHUB_RUN_ATTEMPT": "1", "CANDIDATE_DIGEST": DIGEST}
    written = diagnostic(receipt(path, "--json", operation="write", **write_env))
    assert (written["operation"], written["checked"]) == ("write", 1)
    assert json.loads(path.read_text()) == RECEIPT
    diagnostic(receipt(path, "--json", operation="write", **write_env), code=1)
    assert json.loads(path.read_text()) == RECEIPT
    assert diagnostic(receipt(path, "--json"))["operation"] == "read"
    diagnostic(receipt(path, "--json", CANDIDATE_DIGEST="sha256:" + "d" * 64), code=1)
    diagnostic(receipt(path, "--json", CANDIDATE_SOURCE_SHA="private-fixture"), code=1)
    path.write_text(json.dumps({k: v for k, v in RECEIPT.items() if k != "service"}))
    assert "service" in diagnostic(receipt(path, "--json"), code=1)["errors"][0]


@pytest.mark.parametrize("run", [receipt, select_artifact])
@pytest.mark.parametrize(
    "raw", [None, b'{"private-fixture":', b"\xff", b'{"x":1,"x":2}', b"{}", b"[]",
            b'[{"name":"private-fixture"}]']
)
def test_json_rejection_excludes_paths_and_untrusted_input(tmp_path, run, raw):
    path = tmp_path / "private-fixture.json"
    if raw is not None:
        path.write_bytes(raw)
    data = diagnostic(run(path, "--json"), code=1)
    assert data["checked"] == 0
    assert not {"built_attempt", "digest", "name"} & data.keys()


@pytest.mark.parametrize("script", ["candidate-artifact.py", "candidate-receipt.py"])
def test_json_missing_arguments(script):
    result = subprocess.run(
        [sys.executable, SCRIPTS / script, "--json", "private-fixture"],
        text=True, capture_output=True, check=False,
    )
    assert diagnostic(result, code=2)["checked"] == 0
