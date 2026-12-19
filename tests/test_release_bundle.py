"""Offline release snapshots. Only local synthetic envelopes reach the verifier."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_release_pr import provenance, receipt, release_pr
from test_sbom_attestation_policy import (
    DIGEST,
    IMAGE,
    VERIFIER,
    document,
    spdx_document,
)

SPEC = importlib.util.spec_from_file_location("sbom", VERIFIER)
assert SPEC and SPEC.loader
sbom = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sbom)


def snapshot():
    promoted = receipt(service="yueboard", digest=DIGEST, architectures="arm64,amd64")
    results = provenance(promoted)
    statement = results[0]["verificationResult"]["statement"]
    statement["predicateType"] = release_pr.PROVENANCE_PREDICATE
    statement["subject"][0]["name"] = IMAGE
    return {
        "schema": 1,
        "receipt": promoted,
        "provenance": results,
        "sbom": {
            "cyclonedx": [document("amd64"), document("arm64")],
            "spdxjson": [
                spdx_document("arm64", platform_digest="sha256:" + "c" * 64),
                spdx_document("amd64"),
            ],
        },
    }


def envelope(statement):
    return {"payload": base64.b64encode(json.dumps(statement).encode()).decode()}


def invoke(*args, stdin=""):
    with patch.object(sys, "argv", ["sbom", *args]), patch("sys.stdin", io.StringIO(stdin)), \
            patch("sys.stdout", new_callable=io.StringIO) as out, patch("sys.stderr", new_callable=io.StringIO) as err:
        status = sbom.main()
    return status, out.getvalue(), err.getvalue()


class ReleaseBundleTest(unittest.TestCase):
    def test_offline_success_and_no_network_or_subprocess(self):
        bundle = snapshot()
        bundle["sbom"]["cyclonedx"].append(document("amd64"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.json"
            path.write_text(json.dumps(bundle), encoding="utf-8")
            with patch("socket.socket", side_effect=AssertionError), \
                    patch("urllib.request.urlopen", side_effect=AssertionError), \
                    patch("subprocess.Popen", side_effect=AssertionError):
                status, out, err = invoke("diagnose-bundle", str(path))
            self.assertEqual((status, err), (0, ""))
            self.assertIn("未验证签名", out)

    def test_bundle_shape_and_required_fields(self):
        for key in snapshot():
            bundle = snapshot()
            del bundle[key]
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "证据包字段"):
                sbom.diagnose_bundle(bundle)
        for bad in (None, [], {"schema": True}, {"schema": 1.0}, {"extra": 2},
                    {"sbom": {}}, {"provenance": []}, {"receipt": None}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sbom.diagnose_bundle(snapshot() | bad if isinstance(bad, dict) else bad)
        for key in snapshot()["receipt"]:
            for value in (None, "  ", []):
                bundle = snapshot()
                fields = bundle["receipt"]
                if value is None:
                    del fields[key]
                else:
                    fields[key] = value
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, "发布回执"):
                    sbom.diagnose_bundle(bundle)

    def test_canonical_receipt_and_exact_provenance(self):
        for key, bad in (
            ("digest", "sha256:" + "D" * 64), ("digest", "a" * 64), ("revision", "c" * 39),
            ("promoted_at", "2026-02-30T00:00:00Z"), ("architectures", "arm64,"),
            ("workflow_sha", "e" * 40), ("run_attempt", "2"), ("run_id", "101"),
        ):
            bundle = snapshot()
            bundle["receipt"][key] = bad
            with self.subTest(key=key), self.assertRaises(ValueError):
                sbom.diagnose_bundle(bundle)
        for key, bad in (
            ("buildSignerDigest", []), ("buildSignerDigest", {}), ("runInvocationURI", None),
            ("runInvocationURI", "https://githubXcom/onesyue/yueto-ci/actions/runs/1001/attempts/1"),
        ):
            bundle = snapshot()
            bundle["provenance"].extend(provenance(bundle["receipt"], **{key: bad}))
            with self.subTest(key=key), self.assertRaises(release_pr.ReleasePrError):
                release_pr.check_provenance(bundle["provenance"], bundle["receipt"])
        for field in ("name", "digest", "predicateType"):
            bundle = snapshot()
            statement = bundle["provenance"][0]["verificationResult"]["statement"]
            del (statement if field == "predicateType" else statement["subject"][0])[field]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "构建来源"):
                sbom.diagnose_bundle(bundle)

    def test_platform_digest_must_agree_across_formats_and_retries(self):
        for index in (0, 2):
            bundle = snapshot()
            bundle["sbom"]["spdxjson"][index:index + 1] = [spdx_document("arm64")]
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, "平台镜像摘要不一致"):
                sbom.diagnose_bundle(bundle)

    def test_distinct_architectures_cannot_relabel_one_manifest(self):
        bundle = snapshot()
        docs = bundle["sbom"]["cyclonedx"]
        stmt = json.loads(base64.b64decode(docs[1]["payload"]))
        stmt["predicate"]["metadata"]["component"]["version"] = "sha256:" + "b" * 64
        docs[1] = envelope(stmt)
        bundle["sbom"]["spdxjson"][0] = spdx_document("arm64")
        with self.assertRaisesRegex(ValueError, "不同架构"):
            sbom.diagnose_bundle(bundle)

    def test_coverage_is_per_format_and_every_document_must_match(self):
        for fmt, invalid in (
            ("spdxjson", [spdx_document("amd64")] * 2),
            ("cyclonedx", []), ("cyclonedx", {}), ("spdxjson", None),
        ):
            bundle = snapshot()
            bundle["sbom"][fmt] = invalid
            with self.subTest(fmt=fmt), self.assertRaisesRegex(ValueError, fmt):
                sbom.diagnose_bundle(bundle)
        for extra in (None, {}, {"payload": "!"}, envelope([]), document(None),
                      document("amd64", image="other"), document("arm64", subject_digest="invalid")):
            bundle = snapshot()
            bundle["sbom"]["cyclonedx"].append(extra)
            with self.assertRaisesRegex(ValueError, "cyclonedx 第 3 份"):
                sbom.diagnose_bundle(bundle)

    def test_ambiguous_or_invalid_architecture_and_blank_metadata(self):
        for marker, value in (("platform:architecture", ["amd64"]), ("subject:digest", {}),
                              ("platform:architecture", "unknown")):
            stmt = json.loads(base64.b64decode(document("amd64")["payload"]))
            props = stmt["predicate"]["metadata"]["component"]["properties"]
            props.append({"name": "onesyue:sbom:" + marker, "value": value})
            with self.assertRaisesRegex(ValueError, "missing=amd64"):
                sbom.verify(json.dumps(envelope(stmt)), IMAGE, DIGEST, frozenset({"amd64"}))
        for fmt, key, bad in (("cyclonedx", "specVersion", " "), ("spdxjson", "spdxVersion", "SPDX-"),
                              ("spdxjson", "documentNamespace", " ")):
            bundle = snapshot()
            docs = bundle["sbom"][fmt]
            stmt = json.loads(base64.b64decode(docs[0]["payload"]))
            stmt["predicate"][key] = bad
            docs[0] = envelope(stmt)
            with self.assertRaisesRegex(ValueError, fmt):
                sbom.diagnose_bundle(bundle)

    def test_cli_rejects_empty_arch_segment_and_ambiguous_json(self):
        raw = json.dumps(document("amd64"))
        args = ["--image", IMAGE, "--digest", DIGEST, "--expected-architectures"]
        duplicate = b'{"predicate":{},"predicate":{}}'
        encoded = base64.b64encode(duplicate).decode()
        self.assertEqual(invoke(*args, "amd64", stdin=raw + raw)[0], 0)
        for arch, text in (("amd64,", raw), ("amd64", raw + "{"),
                           ("amd64", '{"payload":"","payload":"x"}'),
                           ("amd64", raw + json.dumps({"payload": encoded}))):
            status, _, err = invoke(*args, arch, stdin=text)
            self.assertEqual(status, 1)
            self.assertNotIn("Traceback", err)

    def test_file_errors_are_stable_and_do_not_echo_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "synthetic.json"
            for args in ([], [""], ["   "], [tmp], [str(file)]):
                self.assertEqual(invoke("diagnose-bundle", *args)[:2], (1, ""))
            for data in (b"\xff", b"{", b'{"x":NaN}', b'{"x":1,"x":2}', b"[" * 3000):
                file.write_bytes(data)
                self.assertEqual(invoke("diagnose-bundle", str(file)),
                                 (1, "", "无法读取证据包或 JSON 无效\n"))
                with self.assertRaises(release_pr.ReleasePrError):
                    release_pr.load_receipt(file)
            file.write_text(json.dumps(snapshot() | {"provenance": ["synthetic-invalid"]}))
            status, out, err = invoke("diagnose-bundle", str(file))
            self.assertEqual((status, out), (1, ""))
            self.assertIn("构建来源", err)
            self.assertNotIn("synthetic-invalid", err)

    def test_catalog_and_path_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json"
            with patch.object(release_pr, "CATALOG_PATH", path):
                for services in ([" "], ["dup", "dup"]):
                    path.write_text(json.dumps([{"service": name} for name in services]))
                    with self.assertRaises(release_pr.ReleasePrError):
                        release_pr.load_catalog()
            for bad in ("", " ", "bad\0file", tmp):
                with self.assertRaises(release_pr.ReleasePrError):
                    release_pr.load_receipt(bad)
                with self.assertRaises(release_pr.ReleasePrError):
                    release_pr.cmd_record(SimpleNamespace(**receipt(), output=bad))
            for suffix in ("/", "/  ", "/group//image", "/../image"):
                with self.assertRaises(release_pr.ReleasePrError):
                    release_pr.attestation_argv(release_pr.REGISTRY + suffix, DIGEST)
            image = release_pr.REGISTRY + "/group/image"
            self.assertIn(f"oci://{image}@{DIGEST}", release_pr.attestation_argv(image, DIGEST))
