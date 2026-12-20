from __future__ import annotations

import base64
import json
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
VERIFIER = ROOT / "scripts/verify-sbom-attestations.py"
IMAGE = "ghcr.io/onesyue/yueboard"
DIGEST = "sha256:" + "a" * 64


def document(
    architecture: str | None,
    *,
    image: str = IMAGE,
    subject_digest: str = DIGEST,
) -> dict[str, str]:
    properties = []
    if architecture is not None:
        properties.append(
            {"name": "onesyue:sbom:platform:architecture", "value": architecture}
        )
    properties.append(
        {"name": "onesyue:sbom:subject:digest", "value": subject_digest}
    )
    statement = {
        "_type": "https://in-toto.io/Statement/v0.1",
        "predicateType": "https://cyclonedx.org/bom",
        "subject": [
            {"name": image, "digest": {"sha256": DIGEST.removeprefix("sha256:")}}
        ],
        "predicate": {
            "bomFormat": "CycloneDX",
            "specVersion": "1.6",
            "metadata": {
                "component": {
                    "type": "container",
                    "name": image,
                    "version": "sha256:" + ("b" if architecture == "amd64" else "c") * 64,
                    "properties": properties,
                }
            },
            "components": [{"name": "service"}],
        },
    }
    encoded = base64.b64encode(
        json.dumps(statement, separators=(",", ":")).encode()
    ).decode()
    return {"payload": encoded}


def spdx_document(
    architecture: str | None,
    *,
    image: str = IMAGE,
    subject_digest: str = DIGEST,
    platform_digest: str = "sha256:" + "b" * 64,
) -> dict[str, str]:
    markers = [
        f"onesyue:sbom:subject:digest={subject_digest}",
        f"onesyue:sbom:platform:digest={platform_digest}",
    ]
    if architecture is not None:
        markers.append(f"onesyue:sbom:platform:architecture={architecture}")
    statement = {
        "_type": "https://in-toto.io/Statement/v0.1",
        "predicateType": "https://spdx.dev/Document",
        "subject": [
            {"name": image, "digest": {"sha256": DIGEST.removeprefix("sha256:")}}
        ],
        "predicate": {
            "spdxVersion": "SPDX-2.3",
            "dataLicense": "CC0-1.0",
            "SPDXID": "SPDXRef-DOCUMENT",
            "name": image,
            "documentNamespace": "https://example.invalid/spdx/yue-node",
            "documentComment": "\n".join(markers),
            "packages": [{"name": "service", "SPDXID": "SPDXRef-Package-service"}],
        },
    }
    encoded = base64.b64encode(
        json.dumps(statement, separators=(",", ":")).encode()
    ).decode()
    return {"payload": encoded}


def run_verifier(
    documents: list[dict[str, str]], expected: str, sbom_format: str = "cyclonedx"
) -> subprocess.CompletedProcess[str]:
    raw = "\n".join(json.dumps(item) for item in documents)
    return subprocess.run(
        [
            sys.executable,
            str(VERIFIER),
            "--image",
            IMAGE,
            "--digest",
            DIGEST,
            "--expected-architectures",
            expected,
            "--format",
            sbom_format,
        ],
        input=raw,
        text=True,
        capture_output=True,
        check=False,
    )


class SbomAttestationPolicyTests(unittest.TestCase):
    def test_distinct_amd64_and_arm64_predicates_pass(self) -> None:
        result = run_verifier([document("amd64"), document("arm64")], "amd64,arm64")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_duplicate_amd64_predicates_cannot_stand_in_for_arm64(self) -> None:
        result = run_verifier([document("amd64"), document("amd64")], "amd64,arm64")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("arm64", result.stderr)

    def test_old_empty_predicate_does_not_hide_a_valid_current_platform(self) -> None:
        result = run_verifier([document(None), document("amd64")], "amd64")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unexpected_architecture_is_rejected_for_single_arch_image(self) -> None:
        result = run_verifier(
            [document("amd64"), document("arm64")],
            "amd64",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected=arm64", result.stderr)

    def test_subject_and_digest_are_bound(self) -> None:
        result = run_verifier(
            [document("amd64", image="ghcr.io/onesyue/not-yueboard")], "amd64"
        )
        self.assertNotEqual(result.returncode, 0)

    def test_cyclonedx_subject_marker_is_bound(self) -> None:
        result = run_verifier(
            [document("amd64", subject_digest="sha256:" + "d" * 64)], "amd64"
        )
        self.assertNotEqual(result.returncode, 0)

    def test_malformed_dsse_fails_closed(self) -> None:
        result = run_verifier([{"payload": "not-base64!"}], "amd64")
        self.assertNotEqual(result.returncode, 0)

    def test_distinct_spdx_amd64_and_arm64_predicates_pass(self) -> None:
        result = run_verifier(
            [spdx_document("amd64"), spdx_document("arm64", platform_digest="sha256:" + "c" * 64)],
            "amd64,arm64",
            "spdxjson",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_spdx_retries_cannot_change_or_relabel_a_manifest(self) -> None:
        first = spdx_document("amd64")
        for other, expected in (
            (spdx_document("arm64"), "amd64,arm64"),
            (spdx_document("amd64", platform_digest="sha256:" + "c" * 64), "amd64"),
        ):
            with self.subTest(expected=expected):
                result = run_verifier([first, other], expected, "spdxjson")
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("Traceback", result.stderr)

    def test_spdx_duplicate_architecture_cannot_hide_missing_platform(self) -> None:
        result = run_verifier(
            [spdx_document("amd64"), spdx_document("amd64")],
            "amd64,arm64",
            "spdxjson",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("arm64", result.stderr)

    def test_spdx_subject_marker_and_platform_digest_are_bound(self) -> None:
        wrong_subject = run_verifier(
            [spdx_document("amd64", subject_digest="sha256:" + "d" * 64)],
            "amd64",
            "spdxjson",
        )
        self.assertNotEqual(wrong_subject.returncode, 0)
        malformed_platform = run_verifier(
            [spdx_document("amd64", platform_digest="latest")],
            "amd64",
            "spdxjson",
        )
        self.assertNotEqual(malformed_platform.returncode, 0)


if __name__ == "__main__":
    unittest.main()
