"""Promoted image receipts and supply-chain verification."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("release_pr", ROOT / "scripts/release_pr.py")
assert SPEC is not None and SPEC.loader is not None
release_pr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release_pr)

def receipt(service="yue-bot", **overrides):
    fields = {
        "service": service,
        "revision": "a" * 40,
        "digest": "sha256:" + ("b" * 64),
        "image": f"{release_pr.REGISTRY}/{service}",
        "architectures": "amd64",
        "run_id": "1001",
        "run_attempt": "1",
        "workflow_sha": "c" * 40,
        "promoted_at": "2026-11-26T00:00:00Z",
    }
    fields.update(overrides)
    return release_pr.build_receipt(fields)


def provenance(body, **certificate):
    cert = {
        "buildSignerURI": release_pr.WORKFLOW_IDENTITY,
        "sourceRepositoryRef": "refs/heads/master",
        "runInvocationURI": (
            f"https://github.com/{release_pr.CI_REPO}/actions/runs/"
            f"{body['run_id']}/attempts/{body['run_attempt']}"
        ),
        "buildSignerDigest": body["workflow_sha"],
    }
    cert.update(certificate)
    return [{
        "verificationResult": {
            "signature": {"certificate": cert},
            "statement": {
                "predicateType": release_pr.PROVENANCE_PREDICATE,
                "subject": [{"name": body["image"], "digest": {"sha256": body["digest"][7:]}}],
            },
        },
    }]


class ReleasePrTest(unittest.TestCase):
    def test_identity_matches_the_readme_production_regex(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        line = next(
            item.strip() for item in readme.splitlines() if item.startswith("^https://")
        )
        self.assertRegex(release_pr.WORKFLOW_IDENTITY, line)
        self.assertEqual(
            release_pr.cosign_identity_args(),
            [
                "--certificate-identity", release_pr.WORKFLOW_IDENTITY,
                "--certificate-oidc-issuer", release_pr.OIDC_ISSUER,
            ],
        )

    def test_receipt_rejects_bad_digest_and_architecture(self):
        with self.assertRaises(release_pr.ReleasePrError):
            receipt(digest="sha256:abcd")
        with self.assertRaises(release_pr.ReleasePrError):
            receipt(architectures="amd64,ppc64")
        with self.assertRaises(release_pr.ReleasePrError):
            receipt(image=f"{release_pr.REGISTRY}/other")
        accepted = receipt(architectures="arm64,amd64")
        self.assertEqual(accepted["architectures"], "arm64,amd64")

    def test_provenance_binds_the_receipt(self):
        body = receipt()
        release_pr.check_provenance(provenance(body), body)
        with self.assertRaises(release_pr.ReleasePrError):
            release_pr.check_provenance(provenance(body, buildSignerDigest="d" * 40), body)
        with self.assertRaises(release_pr.ReleasePrError):
            wrong = provenance(body)
            wrong[0]["verificationResult"]["statement"]["subject"][0]["digest"]["sha256"] = "e" * 64
            release_pr.check_provenance(wrong, body)

    def test_every_result_must_bind_exactly_one_image_and_predicate(self):
        body = receipt()
        valid = provenance(body)
        subject = valid[0]["verificationResult"]["statement"]["subject"][0]
        for field, value in (
            ("predicateType", "other"),
            ("subject", [subject, subject]),
            ("subject", [subject | {"name": "other"}]),
            ("subject", [{"digest": subject["digest"]}]),
            ("subject", [subject | {"digest": subject["digest"] | {"extra": "value"}}]),
        ):
            wrong = provenance(body)
            wrong[0]["verificationResult"]["statement"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(release_pr.ReleasePrError):
                release_pr.check_provenance(valid + wrong, body)

    def test_cli_rejects_a_bad_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "promoted.json"
            result = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts/release_pr.py"), "record-promoted",
                    "--service", "yue-bot",
                    "--revision", "a" * 40,
                    "--digest", "sha256:abcd",
                    "--image", f"{release_pr.REGISTRY}/yue-bot",
                    "--architectures", "amd64",
                    "--run-id", "1001",
                    "--run-attempt", "1",
                    "--workflow-sha", "c" * 40,
                    "--promoted-at", "2026-11-26T00:00:00Z",
                    "--output", str(destination),
                ],
                check=False, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("digest", result.stderr)
            self.assertFalse(destination.exists())

    def test_supply_chain_script_retries_provenance_and_signs_with_keyless_identity(self):
        verify = (ROOT / "scripts/verify-promoted-supply-chain.sh").read_text(encoding="utf-8")
        sign = (ROOT / "scripts/sign-release-blob.sh").read_text(encoding="utf-8")
        self.assertIn("for attempt in 1 2 3 4", verify)
        self.assertIn("sleep 15", verify)
        self.assertIn("verify-sbom-attestations.py", verify)
        self.assertIn("check-provenance", verify)
        self.assertNotIn("--force", verify)
        self.assertIn("keyless_cosign sign-blob", sign)
        self.assertIn("verify-blob", sign)
        self.assertNotIn("gpg", sign)
        self.assertNotIn("--force", sign)
        workflow = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
        self.assertIn("python3 .ci-policy/scripts/release_pr.py record-promoted", workflow)
        self.assertNotIn("\n  release-pr:\n", workflow)
        self.assertNotRegex(workflow, r"\bgit\s+push\b")
        self.assertNotRegex(workflow, r"release\.yaml")

if __name__ == "__main__":
    unittest.main()
