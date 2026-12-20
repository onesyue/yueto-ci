"""Offline release snapshots. Only local synthetic envelopes reach the verifier."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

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
    def test_release_and_build_compare_verified_manifest_maps(self):
        root = VERIFIER.parents[1]
        workflow = yaml.safe_load((root / ".github/workflows/build.yml").read_text())
        step = next(step for job in workflow["jobs"].values() for step in job.get("steps", [])
                    if step.get("name") == "Sign & attest image (Sigstore keyless)")
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / ".ci-policy").symlink_to(root, target_is_directory=True)
            (work / "cosign").write_text(
                '#!/bin/sh\ncase "$*" in\n'
                '  verify-attestation*cyclonedx*) cat cyclonedx.json;;\n'
                '  verify-attestation*spdxjson*) cat spdxjson.json;;\n'
                '  verify\\ *) exit 0;;\n  *) exit 3;;\nesac\n'
            )
            (work / "gh").write_text("#!/bin/sh\ncat provenance.json\n")
            for name in ("cosign", "gh"):
                (work / name).chmod(0o755)
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"],
                       IMAGE=IMAGE, DIGEST=DIGEST, EXPECTED_ARCHITECTURES="amd64,arm64",
                       AMD64_DIGEST="sha256:" + "b" * 64, ARM64_DIGEST="sha256:" + "c" * 64)
            # Run the actual post-sign verification block with local cosign/gh doubles.
            verify = step["run"][step["run"].index("ATTESTATIONS=$("):]
            build = ["bash", "-euc", 'source .ci-policy/scripts/ci-retry.sh\nIDENTITY=test\nISSUER=test\n' + verify]
            release = ["bash", root / "scripts/verify-promoted-supply-chain.sh", "receipt.json"]
            bundle = snapshot()
            for key in ("receipt", "provenance"):
                (work / f"{key}.json").write_text(json.dumps(bundle[key]))
            for fmt, docs in bundle["sbom"].items():
                (work / f"{fmt}.json").write_text(json.dumps(docs))
            for command in (release, build):
                result = subprocess.run(command, cwd=work, env=env, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
            wrong = "sha256:" + "d" * 64
            result = subprocess.run(build, cwd=work, env=dict(env, ARM64_DIGEST=wrong),
                                    capture_output=True, timeout=30)
            self.assertIn(b"resolved platform manifests", result.stderr)
            self.assertEqual(result.returncode, 1)
            bundle["sbom"]["spdxjson"][0] = spdx_document("arm64", platform_digest=wrong)
            (work / "spdxjson.json").write_text(json.dumps(bundle["sbom"]["spdxjson"]))
            for command in (release, build):
                result = subprocess.run(command, cwd=work, env=env, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b"platform manifests", result.stderr)

    def test_json_results_are_single_redacted_records(self):
        bundle = snapshot()
        args = ("--image", IMAGE, "--digest", DIGEST, "--expected-architectures", "amd64")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "private-marker"
            path.write_text(json.dumps(bundle))
            promoted = Path(tmp) / "receipt.json"
            promoted.write_text(json.dumps(bundle["receipt"]))
            attest = Path(tmp) / "provenance.json"
            attest.write_text(json.dumps(bundle["provenance"]))
            command = ("check-provenance", "--receipt", str(promoted), "--attestation")
            release = VERIFIER.with_name("release_pr.py")
            for script, arguments, raw, code in (
                (VERIFIER, args, json.dumps(document("amd64")), 0),
                (VERIFIER, args, '{"private-marker":1}', 1),
                (VERIFIER, args, b"\xff", 1),
                (VERIFIER, (*args, "--format", "private-marker"), "", 2),
                (VERIFIER, (*args, "--print-manifests"), "", 2),
                (VERIFIER, ("diagnose-bundle", str(path)), "", 0),
                (VERIFIER, ("diagnose-bundle", str(promoted)), "", 1),
                (release, (*command, str(attest)), "", 0),
                (release, (*command, str(path)), "", 1),
                (release, (*command, str(path) + ".missing"), "", 1),
                (release, ("check-provenance", "--private-marker"), "", 2),
            ):
                with self.subTest(arguments=arguments):
                    result = subprocess.run(
                        [sys.executable, script, *arguments, "--json"], capture_output=True,
                        input=raw if isinstance(raw, bytes) else raw.encode(), timeout=15,
                    )
                    self.assertEqual((result.returncode, result.stderr), (code, b""))
                    self.assertEqual(len(result.stdout.splitlines()), 1)
                    report = json.loads(result.stdout)
                    self.assertEqual((report["schema"], report["exit_code"]), (1, code))
                    self.assertEqual(report["status"], ("consistent", "rejected", "error")[code])
                    self.assertFalse(report["release_acceptance"])
                    self.assertFalse(report["signature_verified"])
                    self.assertEqual(bool(report["error"]), bool(code))
                    for value in ("private-marker", tmp, DIGEST, IMAGE, "Traceback"):
                        self.assertNotIn(value, json.dumps(report))

    def test_repeated_markers_and_malformed_envelopes_give_no_coverage(self):
        for fmt, doc in (("cyclonedx", document("amd64")), ("spdxjson", spdx_document("amd64"))):
            stmt = json.loads(base64.b64decode(doc["payload"]))
            predicate = stmt["predicate"]
            if fmt == "cyclonedx":
                props = predicate["metadata"]["component"]["properties"]
                props.append(props[0])
            else:
                predicate["documentComment"] += "\n" + predicate["documentComment"].splitlines()[0]
            for invalid in (envelope(stmt), doc | {"payloadType": "private-marker"}):
                with self.subTest(fmt=fmt), self.assertRaises(ValueError):
                    sbom.verify(json.dumps(invalid), IMAGE, DIGEST, frozenset({"amd64"}), fmt)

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
        for arch, text in (("amd64,", raw), ("amd64, amd64", raw), ("amd64", raw + "{"),
                           ("amd64", raw + "\u00a0"),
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
