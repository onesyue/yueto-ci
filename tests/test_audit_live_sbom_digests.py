"""Unit and workflow-wiring tests for live release.yaml desired.production SBOM digest auditing."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "audit_live_sbom_digests.py"
RESCAN_WORKFLOW = ROOT / ".github" / "workflows" / "image-rescan.yml"

SPEC = importlib.util.spec_from_file_location("audit_live_sbom_digests", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
AUDITOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(AUDITOR)

REV_NODE = "848b9f51ebee861dd0c9b0b91e46c92c1e97307f"
REV_BOARD = "2d02aa448b0cc79fc61b8363162f363b12fd7a7a"
REV_OPS = "3dfa48736884f34e08bd32f362af157a7833384a"
DIGESTS = {
    "yue-node": "sha256:" + ("1" * 64),
    "yueboard": "sha256:" + ("2" * 64),
    "yueops-web": "sha256:" + ("3" * 64),
    "yue-bot": "sha256:" + ("4" * 64),
    "checkin-api": "sha256:" + ("5" * 64),
}


def sample_release_yaml(*, overrides: dict[str, dict[str, str]] | None = None, generation: object = 802) -> str:
    entries = {
        "yue-node": {"revision": REV_NODE, "digest": DIGESTS["yue-node"]},
        "yueboard": {"revision": REV_BOARD, "digest": DIGESTS["yueboard"]},
        "yueops-web": {"revision": REV_OPS, "digest": DIGESTS["yueops-web"]},
        "yue-bot": {"revision": REV_OPS, "digest": DIGESTS["yue-bot"]},
        "checkin-api": {"revision": REV_OPS, "digest": DIGESTS["checkin-api"]},
    }
    if overrides:
        for svc, patch in overrides.items():
            if patch is None:
                entries.pop(svc, None)
            else:
                entries[svc] = {**entries.get(svc, {}), **patch}
    lines = [
        "schema: 2",
        "desired:",
        f"  generation: {generation}",
        "  production:",
    ]
    for svc, data in entries.items():
        lines.append(f"    {svc}:")
        for key, val in data.items():
            lines.append(f'      {key}: "{val}"')
    return "\n".join(lines) + "\n"


def make_dsse_cyclonedx(image: str, subject_digest: str, architectures: tuple[str, ...]) -> str:
    docs: list[str] = []
    subject_hex = subject_digest.removeprefix("sha256:")
    for idx, arch in enumerate(architectures, 1):
        plat_digest = f"sha256:{idx:064x}"
        statement = {
            "_type": "https://in-toto.io/Statement/v0.1",
            "subject": [{"name": image, "digest": {"sha256": subject_hex}}],
            "predicateType": "https://cyclonedx.org/bom",
            "predicate": {
                "bomFormat": "CycloneDX",
                "specVersion": "1.6",
                "metadata": {
                    "component": {
                        "type": "container",
                        "name": image,
                        "version": plat_digest,
                        "properties": [
                            {"name": "onesyue:sbom:subject:digest", "value": subject_digest},
                            {"name": "onesyue:sbom:platform:architecture", "value": arch},
                        ],
                    }
                },
                "components": [{"name": "openssl", "version": "3.0.15"}],
            },
        }
        envelope = {
            "payloadType": "application/vnd.in-toto+json",
            "payload": base64.b64encode(json.dumps(statement).encode("utf-8")).decode("ascii"),
            "signatures": [],
        }
        docs.append(json.dumps(envelope))
    return "\n".join(docs) + "\n"


def create_gpg_signer(directory: Path) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True)
    gnupg_home = directory / "gnupg"
    gnupg_home.mkdir(mode=0o700)
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(directory),
        "GNUPGHOME": str(gnupg_home),
        "LC_ALL": "C",
    }
    subprocess.run(
        [
            "gpg",
            "--batch",
            "--passphrase",
            "",
            "--quick-generate-key",
            "Audit Test <audit@example.invalid>",
            "ed25519",
            "sign",
            "1d",
        ],
        env=env,
        check=True,
        capture_output=True,
    )
    colons = subprocess.check_output(
        ["gpg", "--batch", "--with-colons", "--list-keys"],
        env=env,
        text=True,
    )
    fprs = [line.split(":")[9] for line in colons.splitlines() if line.startswith("fpr:")]
    primary = fprs[0]
    signer = fprs[-1]
    pub_bytes = subprocess.check_output(["gpg", "--batch", "--export", primary], env=env)
    policy_dir = directory / "policy"
    policy_dir.mkdir()
    (policy_dir / "yueops-owner.gpg").write_bytes(pub_bytes)
    (policy_dir / "yueops-owner-signers.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "primary": primary,
                "signer": signer,
                "keyring_sha256": hashlib.sha256(pub_bytes).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    return {"env": env, "policy_dir": policy_dir, "signer": signer}


def detach_sign(data: bytes, signer_ctx: dict[str, Any], directory: Path) -> bytes:
    payload_file = directory / "payload.yaml"
    sig_file = directory / "payload.yaml.asc"
    payload_file.write_bytes(data)
    sig_file.unlink(missing_ok=True)
    subprocess.run(
        [
            "gpg",
            "--batch",
            "--yes",
            "--armor",
            "--local-user",
            signer_ctx["signer"],
            "--output",
            str(sig_file),
            "--detach-sign",
            str(payload_file),
        ],
        env=signer_ctx["env"],
        check=True,
        capture_output=True,
    )
    return sig_file.read_bytes()


class LiveSbomDigestParserTests(unittest.TestCase):
    def test_parses_all_five_desired_production_digests(self) -> None:
        targets = AUDITOR.parse_live_digests(sample_release_yaml())
        self.assertEqual(
            [item["service"] for item in targets],
            list(AUDITOR.EXPECTED_SERVICES),
        )
        by_svc = {item["service"]: item for item in targets}
        self.assertEqual(
            by_svc["yueboard"]["image_ref"],
            f"ghcr.io/onesyue/yueboard@{DIGESTS['yueboard']}",
        )
        self.assertEqual(by_svc["yueboard"]["platforms"], ["linux/amd64", "linux/arm64"])
        self.assertEqual(by_svc["yue-node"]["platforms"], ["linux/amd64", "linux/arm64"])
        self.assertEqual(by_svc["yueops-web"]["platforms"], ["linux/amd64"])
        self.assertEqual(by_svc["yue-bot"]["platforms"], ["linux/amd64"])
        self.assertEqual(by_svc["checkin-api"]["platforms"], ["linux/amd64"])

    def test_rejects_mutable_tags_and_malformed_release_yaml(self) -> None:
        for bad_digest in (
            "latest",
            ":latest",
            "v1.2.3",
            "ghcr.io/onesyue/yueboard:latest",
            "sha-" + ("a" * 40),
            "sha256:" + ("0" * 64),
            "sha256:" + ("A" * 64),
            "sha256:" + ("f" * 63),
            "",
        ):
            with self.subTest(bad_digest=bad_digest):
                text = sample_release_yaml(overrides={"yueboard": {"digest": bad_digest}})
                with self.assertRaises(AUDITOR.AuditError):
                    AUDITOR.parse_live_digests(text)

        bad_cases = (
            "",
            "not: [valid: yaml",
            "schema: 1\ndesired:\n  generation: 1\n  production: {}\n",
            sample_release_yaml(generation=0),
            sample_release_yaml(generation="true"),
            sample_release_yaml(overrides={"checkin-api": None}),
            sample_release_yaml(overrides={"extra-svc": {"revision": REV_OPS, "digest": DIGESTS["yue-bot"]}}),
            sample_release_yaml(overrides={"yue-node": {"revision": "not-a-sha"}}),
            sample_release_yaml() + "schema: 2\n",  # duplicate YAML key
        )
        for idx, broken in enumerate(bad_cases):
            with self.subTest(case=idx):
                with self.assertRaises(AUDITOR.AuditError):
                    AUDITOR.parse_live_digests(broken)


class OpenPgpAndGithubFetchTests(unittest.TestCase):
    def test_detached_signature_verification_and_tamper_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            signer = create_gpg_signer(base)
            other = create_gpg_signer(base / "other")
            yaml_bytes = sample_release_yaml().encode("utf-8")
            sig_bytes = detach_sign(yaml_bytes, signer, base)

            AUDITOR.verify_release_signature(yaml_bytes, sig_bytes, policy_dir=signer["policy_dir"])

            # Tampered YAML bytes fail closed.
            tampered = yaml_bytes.replace(b"generation: 802", b"generation: 803")
            with self.assertRaisesRegex(AUDITOR.AuditError, "signature verification failed"):
                AUDITOR.verify_release_signature(tampered, sig_bytes, policy_dir=signer["policy_dir"])

            # Valid signature from unauthorized key fails closed.
            other_sig = detach_sign(yaml_bytes, other, base / "other")
            with self.assertRaisesRegex(AUDITOR.AuditError, "signature verification failed"):
                AUDITOR.verify_release_signature(yaml_bytes, other_sig, policy_dir=signer["policy_dir"])

    def test_fetch_github_verifies_signature_and_never_leaks_token(self) -> None:
        secret_token = "test-read-only-token-redaction-probe"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            signer = create_gpg_signer(base)
            yaml_bytes = sample_release_yaml().encode("utf-8")
            sig_bytes = detach_sign(yaml_bytes, signer, base)

            seen_urls: list[str] = []

            class _FakeResp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *_exc):
                    self.close()

            def opener(req, timeout=None):
                self.assertEqual(req.get_header("Authorization"), f"Bearer {secret_token}")
                self.assertEqual(timeout, AUDITOR.GITHUB_HTTP_TIMEOUT_SECONDS)
                seen_urls.append(req.full_url)
                content = sig_bytes if req.full_url.endswith("release.yaml.asc") else yaml_bytes
                body = json.dumps({
                    "encoding": "base64",
                    "content": base64.b64encode(content).decode("ascii"),
                }).encode("utf-8")
                return _FakeResp(body)

            out = io.StringIO()
            err = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"GH_API_TOKEN": secret_token}),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                rc = AUDITOR.main(
                    [
                        "--fetch-github",
                        "--policy-dir",
                        str(signer["policy_dir"]),
                        "--parse-only",
                        "--service",
                        "yueboard",
                    ],
                    opener=opener,
                )
            self.assertEqual(rc, 0, err.getvalue())
            self.assertEqual(len(seen_urls), 2)
            parsed = json.loads(out.getvalue())
            self.assertTrue(parsed["ok"])
            self.assertEqual(len(parsed["targets"]), 1)
            self.assertEqual(parsed["targets"][0]["service"], "yueboard")
            self.assertNotIn(secret_token, out.getvalue() + err.getvalue())


class AttestationAndScannerExecutionTests(unittest.TestCase):
    def _runner(
        self,
        *,
        trivy_findings: dict[str, dict] | None = None,
        osv_findings: list[str] | None = None,
        bad_cosign: bool = False,
        wrong_subject: bool = False,
    ):
        calls: list[list[str]] = []

        def execute(argv, **_kwargs):
            argv = [str(x) for x in argv]
            calls.append(argv)
            if argv[:3] == ["cosign", "download", "attestation"]:
                if bad_cosign:
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="failed")
                ref = argv[-1]
                image, _, digest = ref.partition("@")
                svc = image.rsplit("/", 1)[-1]
                arches = ("amd64", "arm64") if svc in {"yueboard", "yue-node"} else ("amd64",)
                subj = ("sha256:" + ("9" * 64)) if wrong_subject else digest
                return subprocess.CompletedProcess(
                    argv, 0, stdout=make_dsse_cyclonedx(image, subj, arches), stderr=""
                )
            if argv[0] == "trivy" and argv[1] in {"image", "sbom"}:
                out_path = Path(argv[argv.index("--output") + 1])
                target = argv[-1]
                svc = (
                    target.split("@", 1)[0].rsplit("/", 1)[-1]
                    if "@" in target
                    else Path(target).name.rsplit("-", 1)[0]
                )
                payload = (trivy_findings or {}).get(svc, {"Results": []})
                out_path.write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if argv[0] == "osv-scanner":
                if osv_findings:
                    doc = {
                        "results": [
                            {
                                "packages": [
                                    {
                                        "package": {"name": "stdlib", "version": "1.27.0"},
                                        "vulnerabilities": [{"id": vid} for vid in osv_findings],
                                    }
                                ]
                            }
                        ]
                    }
                    return subprocess.CompletedProcess(argv, 1, stdout=json.dumps(doc), stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout='{"results":[]}', stderr="")
            raise AssertionError(f"unexpected command: {argv}")

        return execute, calls

    def test_trivy_image_clean_and_finding_detection_without_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "release.yaml"
            ledger.write_text(sample_release_yaml(), encoding="utf-8")

            clean_runner, calls = self._runner()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = AUDITOR.main(
                    ["--release-yaml", str(ledger), "--no-verify-signature", "--download-attestation"],
                    runner=clean_runner,
                )
            self.assertEqual(rc, 0)
            # 5 services: cosign download attestation called 5 times; 7 platform legs for trivy image.
            self.assertEqual(sum(1 for c in calls if c[0] == "cosign"), 5)
            self.assertEqual(sum(1 for c in calls if c[:2] == ["trivy", "image"]), 7)
            self.assertFalse(any("build" in c for c in calls))

            vuln_report = {
                "Results": [
                    {
                        "Vulnerabilities": [
                            {
                                "VulnerabilityID": "CVE-2026-9999",
                                "PkgName": "libcrypto3",
                                "InstalledVersion": "3.3.1-r0",
                                "FixedVersion": "3.3.2-r0",
                                "Severity": "CRITICAL",
                            }
                        ]
                    }
                ]
            }
            summary_file = Path(tmp) / "summary.md"
            vuln_runner, _ = self._runner(trivy_findings={"yueboard": vuln_report})
            vuln_out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_file)}),
                contextlib.redirect_stdout(vuln_out),
            ):
                vuln_rc = AUDITOR.main(
                    [
                        "--release-yaml",
                        str(ledger),
                        "--no-verify-signature",
                        "--service",
                        "yueboard",
                        "--platform",
                        "linux/amd64",
                    ],
                    runner=vuln_runner,
                )
            self.assertEqual(vuln_rc, 1)
            expected_line = "yueboard: libcrypto3, 3.3.1-r0 → 3.3.2-r0, CVE-2026-9999\n"
            self.assertEqual(vuln_out.getvalue(), expected_line)
            self.assertEqual(summary_file.read_text(encoding="utf-8"), expected_line)

    def test_osv_scanner_and_trivy_sbom_modes_and_attestation_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "release.yaml"
            ledger.write_text(sample_release_yaml(), encoding="utf-8")

            osv_runner, _ = self._runner(osv_findings=["GO-2026-4444"])
            osv_out = io.StringIO()
            with contextlib.redirect_stdout(osv_out):
                rc = AUDITOR.main(
                    [
                        "--release-yaml",
                        str(ledger),
                        "--no-verify-signature",
                        "--scanner",
                        "osv-scanner",
                        "--service",
                        "yue-node",
                        "--platform",
                        "linux/arm64",
                    ],
                    runner=osv_runner,
                )
            self.assertEqual(rc, 1)
            self.assertIn("yue-node: stdlib, 1.27.0, GO-2026-4444", osv_out.getvalue())

            sbom_runner, sbom_calls = self._runner()
            with contextlib.redirect_stdout(io.StringIO()):
                sbom_rc = AUDITOR.main(
                    [
                        "--release-yaml",
                        str(ledger),
                        "--no-verify-signature",
                        "--scanner",
                        "trivy-sbom",
                        "--service",
                        "checkin-api",
                    ],
                    runner=sbom_runner,
                )
            self.assertEqual(sbom_rc, 0)
            self.assertTrue(any(c[:2] == ["trivy", "sbom"] for c in sbom_calls))

            for fail_kwargs in ({"bad_cosign": True}, {"wrong_subject": True}):
                with self.subTest(fail_kwargs=fail_kwargs):
                    bad_runner, _ = self._runner(**fail_kwargs)
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        bad_rc = AUDITOR.main(
                            [
                                "--release-yaml",
                                str(ledger),
                                "--no-verify-signature",
                                "--download-attestation",
                                "--service",
                                "yueboard",
                            ],
                            runner=bad_runner,
                        )
                    self.assertEqual(bad_rc, 2)
                    self.assertIn("live-sbom-audit:", err.getvalue())

    def test_image_rescan_workflow_wires_live_desired_production_audit(self) -> None:
        workflow = RESCAN_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("Audit signed release.yaml desired.production digest", workflow)
        self.assertIn("python3 scripts/audit_live_sbom_digests.py", workflow)
        self.assertIn("--fetch-github", workflow)
        self.assertIn('--service "$TARGET_SERVICE"', workflow)
        self.assertIn('--platform "$TARGET_PLATFORM"', workflow)


if __name__ == "__main__":
    unittest.main()
