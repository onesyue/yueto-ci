"""Offline CLI and tree invariants for the input fingerprint."""
import base64
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from input_fingerprint.fingerprint import compare, compute
from input_fingerprint.tree import GitHubTree, LocalGit

ENTRY = {"service": "sample", "dockerfile": "Dockerfile"}
DOCKERFILE = {"path": "Dockerfile", "mode": "100644", "type": "blob", "sha": "a" * 40}
SOURCE = {**DOCKERFILE, "path": "src/a", "sha": "b" * 40}


def fingerprint(rows, dockerfile=b"FROM scratch\nCOPY src /app/\n"):
    class Sample(GitHubTree):
        def _get(self, path):
            if path.startswith("git/trees/"):
                return {"tree": rows, "truncated": False}
            assert path == "git/blobs/" + DOCKERFILE["sha"]
            return {"encoding": "base64", "content": base64.b64encode(dockerfile).decode()}

    return compute(Sample("sample/project", ""), "base", ENTRY)


def test_fingerprint_path_order_is_stable_but_duplicate_is_unknown():
    rows = [DOCKERFILE, SOURCE, {**SOURCE, "path": "src/Z"}]
    result = fingerprint(rows)
    assert result == fingerprint(rows[::-1])
    assert [row[0] for row in result["files"]] == ["src/Z", "src/a"]
    rows.append({**SOURCE, "sha": "c" * 40})
    for ordered in (rows, rows[::-1]):
        assert "unknown" in fingerprint(ordered)


@pytest.mark.parametrize("rows", [None, {}, [None], [DOCKERFILE, {"path": "src/a", "type": "blob"}],
                                  [DOCKERFILE, {**SOURCE, "mode": []}], [DOCKERFILE, {**SOURCE, "sha": 1}]])
def test_malformed_tree_is_unknown(rows):
    assert "unknown" in fingerprint(rows)


def test_local_duplicate_cannot_overwrite_a_blob(monkeypatch):
    row = b"100644 blob " + b"a" * 40 + b"\tsrc/a\0"
    monkeypatch.setattr(LocalGit, "_git", lambda *_: row + row)
    assert "重复" in compute(LocalGit("."), "base", ENTRY)["unknown"]


def test_non_utf8_input_is_unknown():
    assert "unknown" in fingerprint([DOCKERFILE, SOURCE], b"\xff")
    assert "unknown" in fingerprint([DOCKERFILE, {**SOURCE, "path": "src/\udcff"}])


@pytest.mark.parametrize("value", [None, "", False, [], "sha256:bad", "a" * 64])
def test_invalid_fingerprint_cannot_authorize_reuse(value):
    invalid = {"fingerprint": value}
    valid = {"fingerprint": "sha256:" + "a" * 64}
    assert compare(invalid, invalid) == compare(valid, invalid) == compare(invalid, valid) == "unknown"


def cli(tmp_path, *args):
    return subprocess.run([sys.executable, str(SCRIPTS / "input-fingerprint.py"), *args],
                          cwd=tmp_path, env={}, capture_output=True, text=True, check=False)


def test_diagnostic_summary_is_stable_and_standalone(tmp_path):
    first = cli(tmp_path, "--diagnostic-summary")
    assert first.returncode == 0 and not first.stderr
    assert json.loads(first.stdout) == {"dry_run": True, "files": 2, "changed_paths": 1,
                                        "inputs": "changed", "reordered": "unchanged"}
    assert cli(tmp_path, "--diagnostic-summary").stdout == first.stdout
    assert cli(tmp_path, "--diagnostic-summary", "compute").returncode == 2


def test_history_rejects_a_missing_group_before_git(tmp_path):
    config = tmp_path / "services.json"
    config.write_text(json.dumps([ENTRY]))
    result = cli(tmp_path, "history", "--repo", str(tmp_path), "--baseline", "base",
                 "--group", "sample", "--services", str(config))
    assert result.returncode == 2 and "Traceback" not in result.stderr


@pytest.mark.parametrize("args", [("compute", "--rev", "missing"),
                                  ("compare", "--base", "missing", "--head", "missing")])
def test_unresolvable_revision_is_unknown_not_changed(tmp_path, args):
    config = tmp_path / "services.json"
    config.write_text(json.dumps([ENTRY]))
    result = cli(tmp_path, *args, "--repo", str(tmp_path), "--service", "sample", "--services", str(config))
    assert result.returncode == 3 and "unknown" in json.loads(result.stdout)
    assert not result.stderr and str(tmp_path) not in result.stdout
    for body in ("[", "[{}]", '[{"service":"sample"}]'):
        config.write_text(body)
        result = cli(tmp_path, *args, "--repo", str(tmp_path), "--service", "sample", "--services", str(config))
        assert result.returncode == 2 and "Traceback" not in result.stderr
