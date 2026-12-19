"""Offline checks for cache planning and head-scan diagnostics."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent
MARKER = "private-fixture-value"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cache = load_script("go-cache-plan")
policy = load_script("head_scan_policy")


def read_json(capsys):
    out, err = capsys.readouterr()
    assert err == ""
    assert MARKER not in out
    return json.loads(out)


@pytest.fixture
def source(tmp_path, monkeypatch):
    """Use a real local Git index, with no remote queries or tool downloads."""
    monkeypatch.chdir(tmp_path)
    env = {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GITHUB_REPOSITORY": "onesyue/yueto-ci",
        "GITHUB_REF": "refs/heads/master",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "CACHE_RUNNER": "ubuntu-24.04",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
        "ImageOS": "ubuntu24",
        "ImageVersion": "1",
        "VALIDATION_KIND": "yueboard",
        "SOURCE_REPOSITORY": "onesyue/yueboard",
        "NODE_PROFILE": "",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setattr(sys, "argv", ["go-cache-plan.py", "--json"])
    go = {
        "CC": "cc",
        "GOFLAGS": MARKER,
        "GOMODCACHE": f"/{MARKER}/modules",
        "GOCACHE": f"/{MARKER}/compiler",
    }
    command = cache.command

    def offline(*args):
        if args[0] == "go":
            return json.dumps(go)
        if args[0] == "cc":
            return MARKER
        assert args[0] == "git"
        return command(*args)

    monkeypatch.setattr(cache, "command", offline)
    command("git", "init", "-q")
    command("git", "remote", "add", "origin", "https://github.com/onesyue/yueboard")
    Path("go.mod").write_text("module example.invalid/test\n")
    Path("go.sum").write_text("")
    return go


def commit():
    cache.command("git", "add", "-A")
    cache.command(
        "git",
        "-c",
        "user.name=test",
        "-c",
        "user.email=a@example.invalid",
        "commit",
        "-qm",
        "fixture",
    )
    cache.command("git", "update-ref", "refs/remotes/origin/master", "HEAD")


def test_clean_empty_diff_and_stable_cache_keys(source, capsys, monkeypatch, tmp_path):
    commit()
    cache.main()
    first = read_json(capsys)
    assert first["enabled"] is True
    parts = first["components"]
    assert parts["dependencies"]["go.sum"] == cache.digest("")
    assert first["compiler_key"] == first["compiler_restore"] + parts["source"]
    assert first["compiler_restore"].endswith(parts["compatible"] + "-")

    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    reversed_go = dict(reversed(source.items()))
    source.clear()
    source.update(reversed_go)
    cache.main()
    assert read_json(capsys) == first
    assert not output.exists()

    monkeypatch.setattr(sys, "argv", ["go-cache-plan.py"])
    cache.main()
    wire = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert wire["enabled"] == "true"
    assert wire["module_path"] == source["GOMODCACHE"]
    for key in ("module_key", "compiler_key", "compiler_restore"):
        assert wire[key] == first[key]
    assert (
        capsys.readouterr().out
        == "Go remote cache enabled=true; validation gates are unchanged\n"
    )


@pytest.mark.parametrize("missing", ["go.mod", "go.sum", "vendor/modules.txt"])
def test_missing_dependency_disables_cache(source, monkeypatch, missing, capsys):
    if missing.startswith("vendor/"):
        monkeypatch.setenv("VALIDATION_KIND", "yue-node")
        monkeypatch.setenv("NODE_PROFILE", "hy2")
        monkeypatch.setenv("SOURCE_REPOSITORY", "onesyue/yue-node")
        cache.command(
            "git", "remote", "set-url", "origin", "https://github.com/onesyue/yue-node"
        )
    else:
        Path(missing).unlink()
    commit()
    cache.main()
    result = read_json(capsys)
    assert result["enabled"] is False and missing in result["reason"]
    assert "module_key" not in result
    monkeypatch.setenv("GITHUB_OUTPUT", "output")
    monkeypatch.setattr(sys, "argv", ["go-cache-plan.py"])
    cache.main()
    assert Path("output").read_text() == "enabled=false\n"
    assert capsys.readouterr().out.startswith("::notice::")


@pytest.mark.parametrize("code", [1, 128])
def test_nonzero_diff_with_no_output_is_never_clean(source, capsys, monkeypatch, code):
    commit()
    command = cache.command

    def diff(*args):
        if args[:2] == ("git", "diff-index"):
            raise subprocess.CalledProcessError(code, args, output="", stderr=MARKER)
        return command(*args)

    monkeypatch.setattr(cache, "command", diff)
    cache.main()
    assert read_json(capsys)["enabled"] is False


@pytest.mark.parametrize(
    "path",
    [
        None,
        [],
        1,
        "",
        "cache",
        "/",
        "/a/../b",
        "/a\nb",
        "/a\0b",
        "/*",
        "/tmp/**",
        "/a/?",
        "/b/[ab]",
        r"/a\b",
    ],
)
def test_invalid_cache_paths(path):
    assert not cache.valid_cache_path(path)


def test_policy_parity_reports_matches_without_echoing_workflow(tmp_path, capsys):
    assert policy.main(["--json"]) == 0
    ok = read_json(capsys)
    assert all(ok["matches"]["build"].values())
    assert all(ok["matches"]["scan"].values())
    root = tmp_path / ".github/workflows"
    root.mkdir(parents=True)
    (root / "build.yml").write_bytes(policy.BUILD_WORKFLOW.read_bytes())
    scan = policy.SCAN_WORKFLOW.read_text().replace(
        "--severity HIGH,CRITICAL", f"--severity {MARKER}"
    )
    path = root / "weekly-vuln-sbom.yml"
    path.write_text(scan)
    args = ["--policy-root", str(tmp_path), "parity", "--json"]
    assert policy.main(args) == 1
    drift = read_json(capsys)
    assert drift["exit_code"] == 1
    assert drift["matches"]["scan"]["severity"] is False
    assert drift["matches"]["scan"]["timeout"] is True
    path.write_text("")
    assert policy.main(args) == 1
    assert not any(read_json(capsys)["matches"]["scan"].values())


def test_gate_counts_unique_matches_only(tmp_path, capsys):
    report = tmp_path / MARKER
    high = {
        "Severity": "HIGH",
        "PkgName": MARKER,
        "InstalledVersion": "1",
        "FixedVersion": "2",
        "VulnerabilityID": "CVE-2026-1234",
    }
    items = [
        high,
        high,
        dict(high, Severity="LOW"),
        dict(high, FixedVersion=" "),
        dict(high, Severity="CRITICAL", InstalledVersion="0"),
    ]
    report.write_text(json.dumps({"Results": [{"Vulnerabilities": items}]}))
    args = ["gate", "--image", MARKER, "--report", str(report)]
    assert policy.main([*args, "--json"]) == 1
    blocked = read_json(capsys)
    assert blocked["matches"] == {"HIGH": 1, "CRITICAL": 1}
    assert blocked["count"] == 2 and blocked["exit_code"] == 1
    report.write_text('{"Results": []}')
    assert policy.main(["--json", *args]) == 0
    assert read_json(capsys)["count"] == 0


@pytest.mark.parametrize(
    "raw", [b"", b"\xff", b"{", b'{"Results":[{"Vulnerabilities":{}}]}']
)
def test_invalid_report_is_a_safe_error(tmp_path, capsys, raw):
    report = tmp_path / MARKER
    report.write_bytes(raw)
    assert (
        policy.main(["gate", "--image", "test", "--report", str(report), "--json"]) == 2
    )
    assert read_json(capsys)["exit_code"] == 2


def test_invalid_diagnostic_arguments_are_redacted(capsys):
    assert policy.main(["--json", MARKER]) == 2
    assert read_json(capsys)["exit_code"] == 2


def test_diagnostics_never_resolve_remote_heads(monkeypatch, capsys):
    monkeypatch.setattr(
        policy, "resolve_heads", lambda: pytest.fail("诊断不应查询远端")
    )
    assert policy.main(["--json", "resolve-heads"]) == 2
    assert read_json(capsys)["exit_code"] == 2
    with pytest.raises(SystemExit) as exc:
        policy.main(["--j", "resolve-heads"])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "path", ["", " ", "/etc", "../a", "a/../b", r"..\a", "C:/a", "a\0b", "a\nb"]
)
def test_invalid_checkout_paths(path):
    with pytest.raises(policy.PolicyError):
        policy.repo_relative(path, "context")


def test_checkout_allows_root_but_not_symlink_escape(tmp_path):
    checkout = tmp_path / "source"
    checkout.mkdir()
    assert policy.checkout_path(checkout, ".", "context") == checkout
    (checkout / "outside").symlink_to(tmp_path)
    with pytest.raises(policy.PolicyError):
        policy.checkout_path(checkout, "outside", "context")
