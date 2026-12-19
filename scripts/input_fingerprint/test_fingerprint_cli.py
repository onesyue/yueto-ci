"""Exercise the local fingerprint CLI with real Git objects and no remote."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

CLI = Path(__file__).resolve().parents[1] / "input-fingerprint.py"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A parent Git hook may redirect object, index or config writes elsewhere.
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    path = tmp_path / "local repo"
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.name", "Fingerprint test")
    git(path, "config", "user.email", "test@example.invalid")
    (tmp_path / "services.json").write_text(
        json.dumps([{"service": "app", "dockerfile": "./build//Dockerfile"}])
    )
    for name, content in {
        "build/Dockerfile": "FROM scratch\nCOPY src/ /app/\n",
        ".dockerignore": "src/*.tmp\n",
        "src/z": "../missing",
        "src/a file": "first",
        "src/cache.tmp": "ignored",
        "other": "outside COPY",
    }.items():
        target = path / name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(content.encode())
    git(path, "add", ".")
    git(path, "commit", "-qm", "base")
    return path


def run_cli(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(CLI),
            *args,
            "--repo",
            str(repo),
            "--services",
            str(repo.parent / "services.json"),
            "--service",
            "app",
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def cli(repo: Path, *args: str, code: int = 0) -> dict:
    process = run_cli(repo, *args)
    assert process.returncode == code, (process.stdout, process.stderr)
    assert process.stderr == ""
    return json.loads(process.stdout)


def digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(data.encode()).hexdigest()


def test_compute_files_explains_both_hashes_without_changing_defaults(repo: Path):
    # Neither an unstaged edit nor an untracked file belongs to HEAD.
    (repo / "src/z").unlink()
    (repo / "src/untracked").touch()
    details = cli(repo, "compute", "--rev", "HEAD", "--files")
    files = details.pop("files")
    assert details == cli(repo, "compute", "--rev", "HEAD")

    def row(path: str) -> list[str]:
        return [path, "100644", git(repo, "rev-parse", f"HEAD:{path}")]

    ignore = row(".dockerignore")
    dockerfile = row("build/Dockerfile")
    assert files == [row("src/a file"), row("src/z")]
    assert details["file_count"] == 2
    assert details["context_count"] == 5
    assert details["context_tree"] == digest([ignore, dockerfile, row("other"), *files])
    assert details["fingerprint"] == digest(
        {
            "schema": "yue-input-fingerprint/1",
            "context": ".",
            "dockerfile": [dockerfile[0], dockerfile[2]],
            "ignore": [ignore[0], ignore[2]],
            "gitattributes": [],
            "files": files,
        }
    )


def test_compare_reports_added_and_removed_paths_in_order(repo: Path):
    base = git(repo, "rev-parse", "HEAD")
    (repo / "src/cache.tmp").write_bytes(b"changed but ignored")
    git(repo, "commit", "-qam", "ignored edit")
    args = ("compare", "--base", base, "--head", "HEAD")
    same = cli(repo, *args)
    assert same["inputs"] == "unchanged"
    assert same["changed_paths"] == []
    assert same["base"] == same["head"]

    git(repo, "rm", "src/a file")
    (repo / "src/new").touch()
    git(repo, "add", "src/new")
    git(repo, "commit", "-qm", "change inputs")
    head = cli(repo, "compute", "--rev", "HEAD")
    assert cli(repo, *args, code=1) == {
        "service": "app",
        "inputs": "changed",
        "base": same["base"],
        "head": head["fingerprint"],
        "changed_paths": ["src/a file", "src/new"],
    }


def test_mode_only_change_to_dangling_symlink_changes_both_hashes(repo: Path):
    base = cli(repo, "compute", "--rev", "HEAD")
    # Use the index so the host needs no permission to create symlinks.
    oid = git(repo, "rev-parse", "HEAD:src/z")
    git(repo, "update-index", "--cacheinfo", f"120000,{oid},src/z")
    git(repo, "commit", "-qm", "change mode only")
    head = cli(repo, "compute", "--rev", "HEAD", "--files")
    assert ["src/z", "120000", oid] in head["files"]
    assert base["context_tree"] != head["context_tree"]
    assert base["fingerprint"] != head["fingerprint"]
    diff = cli(repo, "compare", "--base", "HEAD^", "--head", "HEAD", code=1)
    assert diff["changed_paths"] == ["src/z"]


def test_unknown_service_is_a_usage_error(repo: Path):
    (repo.parent / "services.json").write_text("[]")
    result = run_cli(repo, "compute", "--rev", "HEAD")
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.strip() == "unknown service app"


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ("build/Dockerfile", "build/Dockerfile not present"),
        ("src", "no build-context file selected"),
    ],
)
def test_missing_inputs_are_unknown_even_for_identical_revisions(
    repo: Path, missing: str, reason: str
):
    git(repo, "rm", "-r", missing)
    git(repo, "commit", "-qm", "remove input")
    result = cli(repo, "compute", "--rev", "HEAD", code=3)
    assert reason in result["unknown"]
    assert "fingerprint" not in result
    diff = cli(repo, "compare", "--base", "HEAD", "--head", "HEAD", code=3)
    assert diff["inputs"] == "unknown"
    assert diff["base"] == diff["head"] == result["unknown"]
    assert diff["changed_paths"] == []
