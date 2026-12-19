"""三个命令行脚本的离线诊断与兼容性测试。"""

import base64
import importlib.util
import io
import json
import subprocess
import sys
from http.client import InvalidURL
from pathlib import Path
from unittest.mock import patch

import pytest


def load_script(name):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name(name + ".py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", sys.path.copy()):
        spec.loader.exec_module(module)
    return module


sbom = load_script("verify-sbom-attestations")
evidence = load_script("verification-evidence")
weekly = load_script("weekly-vuln-scan")
SECRET = "private-value-never-print"
IMAGE = "ghcr.io/onesyue/demo"
DIGEST = "sha256:" + "a" * 64
VERIFY = [
    "verify",
    "--image",
    IMAGE,
    "--digest",
    DIGEST,
    "--expected-architectures",
    "amd64",
]


def diagnostic(capsys):
    out, err = capsys.readouterr()
    assert not err
    assert SECRET not in out
    return json.loads(out)


def envelope(arch: object = "amd64", digest: object = DIGEST):
    component = {
        "name": IMAGE,
        "type": "container",
        "version": "sha256:" + "b" * 64,
        "properties": [
            {"name": "onesyue:sbom:subject:digest", "value": digest},
            {"name": "onesyue:sbom:platform:architecture", "value": arch},
        ],
    }
    statement = {
        "_type": sbom.IN_TOTO_STATEMENT_V01,
        "predicateType": sbom.PREDICATE_TYPES["cyclonedx"],
        "subject": [{"name": IMAGE, "digest": {"sha256": DIGEST[7:]}}],
        "predicate": {
            "bomFormat": "CycloneDX",
            "specVersion": "1.5",
            "metadata": {"component": component},
        },
    }
    payload = base64.b64encode(json.dumps(statement).encode()).decode()
    return json.dumps({"payload": payload, "extra": SECRET})


def test_verified_statements_and_default_output(monkeypatch, capsys):
    raw = "\n".join([envelope(), envelope(), envelope("arm64", "other")])
    monkeypatch.setattr(sys, "argv", VERIFY)
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    assert sbom.main() == 0
    assert (
        capsys.readouterr().out
        == "verified cyclonedx architectures: amd64 (3/3 matching statements)\n"
    )
    monkeypatch.setattr(sys, "argv", VERIFY + ["--json"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    assert sbom.main() == 0
    data = diagnostic(capsys)
    assert data["ok"] and data["architectures"] == ["amd64"]
    assert data["verified_attestations"] == 2 and data["total_attestations"] == 3


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "{",
        "[]",
        "null",
        "{}",
        '{"payload":"!"}',
        '{"payload":"W10="}',
        envelope([SECRET]),
        envelope(digest={"bad": SECRET}),
        envelope("arm64"),
    ],
)
def test_invalid_attestation(monkeypatch, capsys, raw):
    monkeypatch.setattr(sys, "argv", VERIFY + ["--json"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    assert sbom.main() == 1
    assert not diagnostic(capsys)["ok"]


@pytest.fixture
def admission(monkeypatch, tmp_path):
    monkeypatch.chdir(weekly.ROOT)
    path = tmp_path / "ops-admission.json"
    row = {"ref": "b" * 40, "validation": "yue-node", "service": "yue-node"}
    path.write_text(
        json.dumps(
            {
                "admission_sha256": "c" * 64,
                "ops_plan": None,
                "validation_matrix": [row],
                "identity": {
                    "run_id": 1,
                    "run_attempt": 1,
                    "policy_revision": "a" * 40,
                },
            }
        )
    )
    for key, value in {
        "RUNNER_TEMP": str(tmp_path),
        "EVIDENCE_SERVICE": "yue-node",
        "EVIDENCE_BASE": "",
        "EVIDENCE_SELECTION": "[]",
        "EVIDENCE_BUILDS": json.dumps([row]),
        "EVIDENCE_REF": row["ref"],
        "GITHUB_REPOSITORY": "test/demo",
        "GITHUB_RUN_ID": "12",
        "GITHUB_SHA": "a" * 40,
        "DEFAULT_BRANCH": "main",
        "GITHUB_REF": "refs/heads/main",
        "GH_TOKEN": SECRET,
        "EVIDENCE_PROMOTE": "true",
        "VALIDATION_ONLY": "false",
        "REUSE_YUE_NODE": "true",
        "ImageVersion": "1.2",
        "ImageOS": "ubuntu24",
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
        "VALIDATION_IDENTITY": "d" * 64 + ":" + "e" * 64,
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        evidence.Api, "get", lambda *a, **kw: pytest.fail("不应访问网络")
    )
    return path


def test_identity_matches_default_binding(monkeypatch, capsys, admission):
    monkeypatch.setattr(sys, "argv", ["script", "identity"])
    evidence.main()
    line = capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["script", "identity", "--json"])
    evidence.main()
    data = diagnostic(capsys)
    assert data["ok"] and line == f"binding={data['binding']}\n"
    assert data["validation_jobs"] == 1


@pytest.mark.parametrize(
    "command,raw",
    [
        ("identity", "{"),
        ("identity", "null"),
        ("identity", "{}"),
        ("decide", '{"validation_matrix":[null]}'),
        ("decide", '{"validation_matrix":[{}]}'),
    ],
)
def test_bad_local_evidence(monkeypatch, capsys, admission, command, raw):
    admission.write_text(raw)
    monkeypatch.setattr(sys, "argv", ["script", command, "--json"])
    assert evidence.main() == 1
    assert not diagnostic(capsys)["ok"]
    assert not (admission.parent / "output").exists()


def test_reuse_summary_excludes_untrusted_fields(monkeypatch, capsys, admission):
    monkeypatch.setattr(sys, "argv", ["script", "--json", "decide"])
    run = {"id": 7, "run_attempt": 2, "url": SECRET}
    monkeypatch.setattr(evidence, "reusable_run", lambda *args: run)
    evidence.main()
    data = diagnostic(capsys)
    assert data["reusable"] and (data["run_id"], data["run_attempt"]) == (7, 2)
    assert (admission.parent / "output").read_text() == "attempt=2\nrun=7\n"


@pytest.mark.parametrize(
    "response", [None, {"workflow_runs": [None]}, OSError(SECRET), InvalidURL(SECRET)]
)
def test_failed_lookup_requires_full_validation(
    monkeypatch, capsys, admission, response
):
    def lookup(*args, **kwargs):
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(evidence.Api, "get", lookup)
    monkeypatch.setattr(sys, "argv", ["script", "decide", "--json"])
    assert evidence.main() in (None, 0)
    assert diagnostic(capsys)["reusable"] is False
    assert not (admission.parent / "output").exists()


def scan_args(tmp_path, *scanners):
    source = tmp_path / "demo"
    source.mkdir()
    for file in (
        "go.mod",
        "package-lock.json",
        "requirements.txt",
        "pubspec.yaml",
        "pnpm-lock.yaml",
    ):
        (source / file).touch()
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "report_only": True,
                "minimum_repositories": 1,
                "minimum_scanner_runs": 1,
                "required_kinds": scanners,
                "repositories": [
                    {"name": "demo", "private": True, "scanners": scanners}
                ],
            }
        )
    )
    return [
        "scan",
        "--sources",
        str(tmp_path),
        "--output",
        str(tmp_path / "out"),
        "--catalog",
        str(catalog),
    ]


@pytest.fixture
def scanners(monkeypatch):
    outputs = {"git": "a" * 40, "corepack": ""}

    def fake_run(argv, **kwargs):
        tool = argv[0]
        if tool == "syft":
            Path(argv[3].split("=", 1)[1]).write_text(outputs[tool])
        return subprocess.CompletedProcess(
            argv, int(tool in ("npm", "pnpm")), outputs[tool], SECRET
        )

    monkeypatch.setattr(weekly, "require_command", lambda name: name)
    monkeypatch.setattr(weekly, "run_command", fake_run)
    return outputs


def test_severity_and_unchanged_artifacts(scanners, tmp_path, capsys):
    args = scan_args(tmp_path, *weekly.KNOWN_SCANNERS)
    scanners.update(
        {
            "npm": json.dumps(
                {
                    "vulnerabilities": {SECRET: {"severity": "high"}, "b": {}},
                    "metadata": {"vulnerabilities": {"high": 1, "total": 2}},
                }
            ),
            "pnpm": '{"metadata":{"vulnerabilities":{"critical":1,"moderate":2,"total":3}}}',
            "pip-audit": '{"dependencies":[{"vulns":[{"severity":"LOW"}]}]}',
            "govulncheck": '{"config":{}}\n{"finding":{"osv":"GO-1"}}',
            "dart": '{"packages":[{"current":null,"latest":{"version":"2"}}]}',
            "syft": '{"bomFormat":"CycloneDX","components":[]}',
        }
    )
    assert weekly.main(args) == 0
    assert capsys.readouterr() == ("", "")
    findings = tmp_path / "out" / "findings.json"
    default = findings.read_bytes()
    assert weekly.main(args + ["--json"]) == 0
    data = diagnostic(capsys)
    assert data["ok"] and data["findings_count"] == 8
    assert data["severity_counts"] == {
        "critical": 1,
        "high": 1,
        "medium": 2,
        "low": 1,
        "info": 0,
        "unknown": 2,
    }
    assert findings.read_bytes() == default
    assert "severity_counts" not in (tmp_path / "out" / "summary.json").read_text()


@pytest.mark.parametrize(
    "kind,tool,raw",
    [
        ("syft", "syft", raw)
        for raw in ("{bad", "[]", "{}", '{"bomFormat":"CycloneDX","components":[null]}')
    ]
    + [
        ("npm-audit", "npm", '{"error":"' + SECRET + '"}'),
        ("npm-audit", "npm", '{"metadata":{"vulnerabilities":{"total":true}}}'),
        ("pip-audit", "pip-audit", '{"dependencies":[{}]}'),
        ("govulncheck", "govulncheck", '{"finding":null}'),
        ("dart-outdated", "dart", '{"packages":null}'),
    ],
)
def test_invalid_scanner_output_fails_closed(
    scanners, tmp_path, capsys, kind, tool, raw
):
    scanners[tool] = raw
    assert weekly.main(["--json", *scan_args(tmp_path, kind)]) == 2
    assert not diagnostic(capsys)["ok"]
    assert not (tmp_path / "out" / "summary.json").exists()


def test_bad_catalog_is_redacted(tmp_path, capsys):
    path = tmp_path / SECRET
    path.write_bytes(b"\xff")
    assert weekly.main(["catalog", "--json", "--catalog", str(path)]) == 2
    assert not diagnostic(capsys)["ok"]


@pytest.mark.parametrize("total,unknown", [(None, 0), (5, 2)])
def test_pnpm_severity_summary(scanners, tmp_path, capsys, total, unknown):
    levels = {"moderate": 1, "high": 2}
    if total is not None:
        levels["total"] = total
    scanners["pnpm"] = json.dumps({"metadata": {"vulnerabilities": levels}})
    assert weekly.main([*scan_args(tmp_path, "pnpm-audit"), "--json"]) == 0
    data = diagnostic(capsys)
    assert data["vulnerability_count"] == 3 + unknown
    assert data["severity_counts"]["unknown"] == unknown
    assert data["severity_counts"]["medium"] == 1


@pytest.mark.parametrize(
    "levels", [{}, {"high": -1}, {"critical": 2, "total": 1}, {SECRET: 5}]
)
def test_bad_severity_summary(levels):
    with pytest.raises(weekly.ScanError):
        weekly.count_npm_audit({"metadata": {"vulnerabilities": levels}})


def test_arguments_do_not_leak(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", [*VERIFY, "--json", "--format", SECRET])
    with pytest.raises(SystemExit) as rejected:
        sbom.main()
    assert rejected.value.code == 2
    assert not diagnostic(capsys)["ok"]
    with pytest.raises(SystemExit) as rejected:
        weekly.main(["catalog", "--json", "--" + SECRET])
    assert rejected.value.code == 2
    assert not diagnostic(capsys)["ok"]
