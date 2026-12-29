"""I32-E R4/R7: execute real retry helpers with failing external commands."""

from workflow_source import workflow_text
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/ci-retry.sh"


class CiRetryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.env = {
            **os.environ,
            "PATH": f"{self.base}:{os.environ['PATH']}",
            "CALLS": str(self.base / "calls"),
            "SLEEPS": str(self.base / "sleeps"),
            "TOKENS": str(self.base / "tokens"),
            "ERROR": "TLS handshake timeout",
            "SUCCEED_AT": "99",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "fixture-request",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.invalid/?fixture=1",
        }
        self.shim("sleep", 'echo "$*" >> "$SLEEPS"\n')
        self.shim("cosign", '''
echo "$*" >> "$CALLS"
n=$(wc -l < "$CALLS")
if [ "$n" -ge "$SUCCEED_AT" ]; then echo verified; exit 0; fi
echo partial-output
echo "$ERROR" >&2
exit 23
''')
        self.shim("curl", '''
case "$*" in
  *oidc.invalid*)
    echo token >> "$TOKENS"
    if [ -n "${TOKEN_ERROR:-}" ]; then echo "$TOKEN_ERROR" >&2; exit 22; fi
    n=$(wc -l < "$TOKENS" | tr -d ' ')
    printf '{"value":"fixture-token-%s"}\\n' "$n"
    exit 0;;
esac
echo "$*" >> "$CALLS"
n=$(wc -l < "$CALLS")
if [ "$n" -ge "$SUCCEED_AT" ]; then echo downloaded; exit 0; fi
echo "$ERROR" >&2
exit 22
''')

    def shim(self, name, body):
        path = self.base / name
        path.write_text("#!/bin/sh\nset -eu\n" + body)
        path.chmod(0o755)

    def run_helper(self, command, **env):
        for name in ("calls", "sleeps", "tokens"):
            (self.base / name).unlink(missing_ok=True)
        return subprocess.run(
            ["bash", "-c", 'set -euo pipefail; source "$1"; ' + command,
             "fixture", str(HELPER)],
            env={**self.env, **env}, capture_output=True, text=True, timeout=15,
        )

    def lines(self, name):
        path = self.base / name
        return path.read_text().splitlines() if path.exists() else []

    def test_refusals_and_unknown_errors_fail_on_first_attempt(self):
        for error in (
            "certificate identity does not match expected identity",
            "invalid signature", "attestation rejected",
            "invalid InRelease signature", "Hash Sum mismatch",
            "Unable to locate package postgresql-18",
            "no matching signatures: verification failed",
            "unknown failure", "HTTP 403 Forbidden: TLS handshake timeout",
            "invalid signature\nHTTP 503 Service Unavailable",
            "attestation denied\nTLS handshake timeout",
            "none of the expected identities matched\nHTTP 503",
            "x509: certificate signed by unknown authority",
            "checksum mismatch\nTLS handshake timeout",
            "sha256sum: WARNING: 1 computed checksum did NOT match\nartifact: FAILED\nHTTP 503",
            "AssertionError: expected digest\nTLS handshake timeout",
            "FAILED tests/test_check_policy_entry.py::test_x\nHTTP 502 Bad Gateway",
        ):
            for command in ("keyless_cosign sign image", "keyless_cosign attest image",
                            "verify_cosign verify image", "verify_cosign verify-attestation image"):
                with self.subTest(error=error, command=command):
                    result = self.run_helper(command, ERROR=error)
                    self.assertEqual(result.returncode, 23, result.stderr)
                    self.assertEqual(len(self.lines("calls")), 1)
                    self.assertEqual(self.lines("sleeps"), [])
                    self.assertEqual(result.stdout, "")

    def test_transport_exhaustion_preserves_six_attempts_and_five_sleeps(self):
        for error in ("TLS handshake timeout", "HTTP 503 Service Unavailable",
                      "rekor unavailable", "connection reset by peer", "MANIFEST_UNKNOWN",
                      "Temporary failure resolving 'archive.ubuntu.com'",
                      "name or service not known", "network is unreachable",
                      "Operation too slow. Less than 1024 bytes/sec transferred the last 20 seconds",
                      "SSL_ERROR_SYSCALL", "fetch-pack: unexpected disconnect while reading sideband packet",
                      "early EOF"):
            for command in ("keyless_cosign sign image", "keyless_cosign attest image",
                            "verify_cosign verify image",
                            "verify_cosign verify-attestation --type cyclonedx image",
                            "verify_cosign verify-attestation --type spdxjson image"):
                with self.subTest(error=error, command=command):
                    result = self.run_helper(command, ERROR=error)
                    self.assertEqual(result.returncode, 23, result.stderr)
                    self.assertEqual(len(self.lines("calls")), 6)
                    self.assertEqual(len(self.lines("sleeps")), 5)
                    self.assertEqual(result.stdout, "")

    def test_success_on_first_or_last_attempt_has_no_trailing_sleep(self):
        for attempt in (1, 6):
            with self.subTest(attempt=attempt):
                result = self.run_helper("verify_cosign verify image", SUCCEED_AT=str(attempt))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "verified\n")
                self.assertEqual(len(self.lines("calls")), attempt)
                self.assertEqual(len(self.lines("sleeps")), attempt - 1)

    def test_eventual_success_uses_fresh_tokens_and_only_successful_stdout(self):
        result = self.run_helper("keyless_cosign sign image", SUCCEED_AT="3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "verified\n")
        self.assertEqual(len(self.lines("tokens")), 3)
        self.assertEqual(len(self.lines("sleeps")), 2)
        for index, call in enumerate(self.lines("calls"), 1):
            self.assertIn(f"--identity-token fixture-token-{index}", call)

    def test_oidc_refusal_stops_before_cosign_and_transport_is_bounded(self):
        for error, count in (("curl: (22) HTTP 403", 1), ("TLS handshake timeout", 6)):
            with self.subTest(error=error):
                result = self.run_helper("keyless_cosign sign image", TOKEN_ERROR=error)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(self.lines("tokens")), count)
                self.assertEqual(len(self.lines("sleeps")), count - 1)
                self.assertEqual(self.lines("calls"), [])

    def test_rekor_equivalent_entry_keeps_the_existing_signature(self):
        error = (
            "[409] createLogEntryConflict "
            "an equivalent entry already exists in the transparency log"
        )
        # An attestation re-signs with fresh keys twice before keeping the
        # existing entry (a 409 can mean nothing reached the registry).
        for command, calls in (("keyless_cosign sign image", 1),
                               ("keyless_cosign attest image", 3)):
            with self.subTest(command=command):
                result = self.run_helper(command, ERROR=error)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(self.lines("calls")), calls)
                self.assertEqual(len(self.lines("tokens")), calls)
                self.assertEqual(self.lines("sleeps"), [])
                self.assertIn("keeping the existing signature", result.stderr)

    def test_attest_409_then_fresh_key_success_pushes_the_attestation(self):
        error = (
            "[409] createLogEntryConflict "
            "an equivalent entry already exists in the transparency log"
        )
        result = self.run_helper("keyless_cosign attest image", ERROR=error, SUCCEED_AT="2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.lines("calls")), 2)
        self.assertIn("verified", result.stdout)
        self.assertIn("fresh key (1/2)", result.stderr)

    def test_other_rekor_conflicts_still_fail_once(self):
        result = self.run_helper(
            "keyless_cosign sign image",
            ERROR="[409] createLogEntryConflict a different payload was uploaded",
        )
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual(len(self.lines("calls")), 1)
        self.assertEqual(self.lines("sleeps"), [])
    def test_download_4xx_including_curl_transient_defaults_never_retry(self):
        for status in (400, 401, 403, 404, 408, 429):
            with self.subTest(status=status):
                result = self.run_helper("ci_download 4 --fail https://fixture.invalid",
                                         ERROR=f"curl: (22) The requested URL returned error: {status}")
                self.assertEqual(result.returncode, 22)
                self.assertEqual(len(self.lines("calls")), 1)
                self.assertIn("--retry 0", self.lines("calls")[0])
                self.assertEqual(self.lines("sleeps"), [])

    def test_download_limits_and_eventual_success(self):
        for attempts in (4, 5, 10):
            for succeeds in (False, True):
                with self.subTest(attempts=attempts, succeeds=succeeds):
                    result = self.run_helper(
                        f"ci_download {attempts} --fail https://fixture.invalid",
                        ERROR="curl: (22) The requested URL returned error: 504",
                        SUCCEED_AT=str(attempts if succeeds else 99),
                    )
                    self.assertEqual(result.returncode, 0 if succeeds else 22)
                    self.assertEqual(len(self.lines("calls")), attempts)
                    self.assertEqual(len(self.lines("sleeps")), attempts - 1)

    def test_aborted_release_body_is_retried(self):
        result = self.run_helper(
            "ci_download 4 --fail https://fixture.invalid",
            ERROR="curl: (23) Failure writing output to destination",
            SUCCEED_AT="2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.lines("calls")), 2)
        self.assertEqual(len(self.lines("sleeps")), 1)

    def test_connection_died_is_retried(self):
        result = self.run_helper(
            "ci_download 4 --fail https://fixture.invalid",
            ERROR="curl: (56) Connection died, tried 5 times before giving up",
            SUCCEED_AT="2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.lines("calls")), 2)

    def test_buildx_download_uses_a_runner_temp_directory(self):
        script = (ROOT / "scripts/install-verified-buildx.sh").read_text()
        assignment = 'download_dir=$(mktemp -d "$RUNNER_TEMP/yueto-buildx.XXXXXXXX")'
        self.assertIn(assignment, script)
        self.assertLess(script.index(assignment), script.index('ci_download 4 --fail'))

    def test_syft_installer_keeps_the_reviewed_archive(self):
        script = (ROOT / "scripts/install-verified-syft.sh").read_text()
        pin = "8fcb33017a0dc1058298c923c436d19dfa68ae93968e0b423248542e3afb9fc3"
        self.assertIn(f"SYFT_ARCHIVE_SHA256='{pin}'", script)
        self.assertIn("SYFT_VERSION='1.51.1'", script)
        self.assertIn("ci_release_asset_api 4", script)
        self.assertIn("sha256sum --check --strict", script)
        workflow = workflow_text()
        self.assertIn("install-verified-syft.sh", workflow)
        self.assertNotIn("anchore/sbom-action@", workflow)

    def test_download_callers_use_helper_and_retain_checksum_gates(self):
        for name in (
            "install-verified-buildx.sh",
            "install-verified-trivy.sh",
            "install-verified-govulncheck.sh",
            "install-verified-deadcode.sh",
            "install-verified-dart.sh",
            "install-verified-uv.sh",
            "freeze-build-plan.sh",
        ):
            source = (ROOT / "scripts" / name).read_text()
            self.assertIn('/ci-retry.sh"', source)
            self.assertIn("ci_download 4 --fail", source)
            self.assertNotIn("--retry", source)
            if name.startswith("install-"):
                self.assertIn("sha256sum --check --strict", source)
        policy = (ROOT / ".github/workflows/policy-ci.yml").read_text()
        self.assertIn("source scripts/ci-retry.sh", policy)
        self.assertIn("ci_download 5 --fail", policy)
        self.assertIn("sha256sum --check --strict", policy)
        self.assertNotIn("--retry-all-errors", policy)

    def test_release_asset_api_uses_tag_metadata_after_the_front_fails(self):
        dest = self.base / "tool"
        self.shim("curl", """
echo "$*" >> "$CALLS"
case "$*" in
  *"/releases/tags/"*)
    printf '%s\n' '{"assets":[{"name":"tool","url":"https://api.github.com/repos/docker/buildx/releases/assets/557511570"}]}'
    exit 0;;
  *"/releases/assets/557511570"*)
    printf '%s\n' 'HTTP/2 302' 'location: https://release-assets.githubusercontent.com/blob'
    exit 0;;
  *release-assets.githubusercontent.com/blob*)
    prev=
    for arg in "$@"; do
      if [ "$prev" = "--output" ]; then printf 'payload' > "$arg"; exit 0; fi
      prev=$arg
    done
    exit 97;;
esac
echo "unexpected curl $*" >&2
exit 97
""")
        result = self.run_helper(
            'ci_release_asset_api 4 "' + str(dest) + '" '
            '"https://github.com/docker/buildx/releases/download/v0.37.1/tool"',
            GITHUB_TOKEN="fixture-token")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(dest.read_text(), "payload")
        calls = self.lines("calls")
        blob = [line for line in calls if "release-assets.githubusercontent.com/blob" in line]
        self.assertEqual(len(blob), 1)
        self.assertNotIn("fixture-token", blob[0])
        self.assertIn("fixture-token", "\n".join(calls))
        self.shim("curl", """
printf '%s\n' '{"assets":[{"name":"tool","url":"https://evil.example/tool"}]}'
exit 0
""")
        rejected = self.base / "rejected"
        result = self.run_helper(
            'ci_release_asset_api 4 "' + str(rejected) + '" '
            '"https://github.com/docker/buildx/releases/download/v0.37.1/tool"',
            GITHUB_TOKEN="")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(rejected.exists())
        for name in ("install-verified-buildx.sh", "install-verified-trivy.sh", "install-cosign.sh"):
            self.assertIn("ci_release_asset_api", (ROOT / "scripts" / name).read_text())

    def _gnu_sha256sum(self) -> str:
        import shutil

        if os.uname().sysname == "Darwin":
            checksum = shutil.which("gsha256sum")
            if checksum is None:
                self.skipTest("gsha256sum required on Darwin for the Linux installer fixture")
            return checksum
        checksum = shutil.which("sha256sum")
        self.assertIsNotNone(checksum, "GNU sha256sum is required for Linux installer fixtures")
        return str(checksum)

    def cosign_installer_environment(self, github_path):
        checksum = self._gnu_sha256sum()
        (self.base / "sha256sum").symlink_to(checksum)
        return {**self.env, "RUNNER_TEMP": str(self.base), "GITHUB_PATH": str(github_path)}

    def cosign_fixture_platform(self, system="Linux", machine="x86_64"):
        # The artifact in these installer controls is a shell fixture. Exercise
        # the real platform on matching hosts and supply it on other hosts.
        if (os.uname().sysname, os.uname().machine) != (system, machine):
            self.shim("uname", f'case "$1" in -s) echo {system} ;; -m) echo {machine} ;; *) exit 2 ;; esac')

    def test_cosign_rejects_unsupported_platform_before_download(self):
        self.shim("curl", 'echo unexpected-download >> "$CALLS"; exit 97')
        github_path = self.base / "github_path"
        for system, machine in (("Darwin", "x86_64"), ("Linux", "aarch64")):
            with self.subTest(system=system, machine=machine):
                (self.base / "uname").unlink(missing_ok=True)
                self.cosign_fixture_platform(system, machine)
                result = subprocess.run(["bash", str(ROOT / "scripts/install-cosign.sh")],
                                        env={**self.env, "RUNNER_TEMP": str(self.base), "GITHUB_PATH": str(github_path)},
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("reviewed only for Linux x86_64", result.stderr)
                self.assertEqual(self.lines("calls"), [])
                self.assertFalse(github_path.exists())

    def test_cosign_verified_install_and_version_gate(self):
        self.cosign_fixture_platform()
        # Replace only the reviewed digest in a private fixture copy so real
        # sha256sum, install and PATH handoff can run without a network fetch.
        source = (ROOT / "scripts/install-cosign.sh").read_text()
        reviewed = "4629c757b7618056f8ddd7e2625ae9fdd94c0372a65049520bc7d9df9efc7f71"
        self.assertIn(reviewed, source)
        self.assertIn("readonly COSIGN_VERSION='v3.1.3'", source)
        workflow = workflow_text()
        self.assertEqual(workflow.count("run: bash .ci-policy/scripts/install-cosign.sh"), 2)
        self.assertNotIn("sigstore/cosign-installer@", workflow)
        (self.base / "ci-retry.sh").write_text(HELPER.read_text())
        fixture = self.base / "artifact"
        installer = self.base / "installer.sh"
        github_path = self.base / "github_path"
        environment = self.cosign_installer_environment(github_path)
        self.shim("curl", """
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then cp "$ARTIFACT" "$2"; exit 0; fi
  shift
done
exit 97
""")
        for version in ("v3.1.3", "v3.1.30"):
            with self.subTest(version=version):
                github_path.unlink(missing_ok=True)
                fixture.write_text(f"#!/bin/sh\necho 'GitVersion: {version}'\n")
                digest = hashlib.sha256(fixture.read_bytes()).hexdigest()
                installer.write_text(source.replace(reviewed, digest))
                result = subprocess.run(
                    ["bash", str(installer)],
                    env={**environment, "ARTIFACT": str(fixture)},
                    capture_output=True, text=True, timeout=15,
                )
                if version == "v3.1.3":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(github_path.read_text(), f"{self.base}/cosign-bin\n")
                    self.assertEqual((self.base / "cosign-bin/cosign").stat().st_mode & 0o777, 0o755)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(github_path.exists())

    def test_gitleaks_download_is_verified_before_install(self):
        import tarfile
        import shutil
        source = (ROOT / "scripts/ops-validation-gitleaks.sh").read_text()
        reviewed = "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
        self.assertIn(reviewed, source)
        workspace = self.base / "workspace"
        scripts = workspace / ".ci-policy/scripts"
        scripts.mkdir(parents=True)
        (scripts / "ci-retry.sh").write_text(HELPER.read_text())
        destination = self.base / "installed"
        destination.mkdir()
        artifact = self.base / "gitleaks"
        artifact.write_text("#!/bin/sh\necho 8.30.1\n")
        artifact.chmod(0o755)
        archive = self.base / "artifact.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(artifact, arcname="gitleaks")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        # Redirect only the install destination and trust this fixture's bytes;
        # retain the real checksum, extraction, ownership and version checks.
        installer = scripts / "gitleaks.sh"
        candidate = source.replace("/usr/local/bin", str(destination))
        self.shim("curl", '''
while [ "$#" -gt 0 ]; do
  if [ "$1" = --output ]; then cp "$ARTIFACT" "$2"; exit 0; fi
  shift
done
exit 97
''')
        if os.uname().sysname == "Darwin":
            for command, gnu_command in (("stat", "gstat"), ("sha256sum", "gsha256sum")):
                tool = shutil.which(gnu_command)
                if tool is None:
                    self.skipTest(f"{gnu_command} required on Darwin for the Linux installer fixture")
                (self.base / command).symlink_to(tool)
        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt):
                installed = destination / "gitleaks"
                installed.unlink(missing_ok=True)
                installer.write_text(candidate.replace(reviewed, "0" * 64 if corrupt else digest))
                result = subprocess.run(
                    ["bash", str(installer)],
                    env={**self.env, "RUNNER_TEMP": str(self.base),
                         "GITHUB_WORKSPACE": str(workspace), "ARTIFACT": str(archive)},
                    capture_output=True, text=True, timeout=15)
                if corrupt:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(installed.exists())
                    self.assertIn("FAILED", result.stdout)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(installed.stat().st_uid, os.getuid())
                    self.assertEqual(installed.stat().st_mode & 0o777, 0o755)

    def test_cosign_bad_digest_stops_before_install_or_execution(self):
        self.cosign_fixture_platform()
        self.shim("curl", """
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then echo corrupt > "$2"; exit 0; fi
  shift
done
exit 97
""")
        self.shim("install", 'echo unexpected-install >> "$CALLS"; exit 97\n')
        scripts = self.base / "scripts"
        scripts.mkdir()
        (scripts / "ci-retry.sh").write_text(HELPER.read_text())
        (scripts / "install-cosign.sh").write_text(
            (ROOT / "scripts/install-cosign.sh").read_text())
        github_path = self.base / "github_path"
        result = subprocess.run(
            ["bash", str(scripts / "install-cosign.sh")],
            env=self.cosign_installer_environment(github_path),
            capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAILED", result.stdout)
        self.assertEqual(self.lines("calls"), [])

    def test_darwin_sanitized_path_skips_instead_of_falling_back_to_bsd_sha256sum(self):
        from unittest import mock

        bsd_dir = self.base / "bsd-only"
        bsd_dir.mkdir()
        bsd_sha = bsd_dir / "sha256sum"
        bsd_sha.write_text("#!/bin/sh\nexit 99\n")
        bsd_sha.chmod(0o755)
        fake_uname = os.uname_result(("Darwin", "host", "25.0.0", "Darwin", "arm64"))
        with mock.patch("os.uname", return_value=fake_uname), mock.patch.dict(
            os.environ, {"PATH": str(bsd_dir)}, clear=False
        ):
            with self.assertRaisesRegex(unittest.SkipTest, "gsha256sum required on Darwin"):
                self._gnu_sha256sum()
        self.assertFalse(github_path.exists())
        self.assertEqual(list(self.base.glob("yueto-cosign.*")), [])

    def test_actionlint_bad_digest_stops_before_extraction(self):
        checksum = self._gnu_sha256sum()
        (self.base / "sha256sum").symlink_to(checksum)
        policy = (ROOT / ".github/workflows/policy-ci.yml").read_text()
        body = policy.split("      - name: Install pinned actionlint\n", 1)[1]
        body = body.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0]
        body = "\n".join(line[10:] for line in body.splitlines())
        self.shim("curl", '''
while [ "$#" -gt 0 ]; do
  if [ "$1" = --output ]; then echo corrupt > "$2"; exit 0; fi
  shift
done
exit 97
''')
        self.shim("tar", 'echo unexpected-extraction >> "$CALLS"; exit 97\n')
        result = subprocess.run(["bash", "-c", body], cwd=ROOT,
                                env={**self.env, "RUNNER_TEMP": str(self.base),
                                     "ACTIONLINT_VERSION": "ignored-environment",
                                     "ACTIONLINT_ARCHIVE_SHA256": "0" * 64},
                                capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAILED", result.stdout)
        self.assertEqual(self.lines("calls"), [])

    def test_darwin_sanitized_path_skips_instead_of_falling_back_to_bsd_sha256sum(self):
        from unittest import mock

        bsd_dir = self.base / "bsd-only"
        bsd_dir.mkdir()
        bsd_sha = bsd_dir / "sha256sum"
        bsd_sha.write_text("#!/bin/sh\nexit 99\n")
        bsd_sha.chmod(0o755)
        fake_uname = os.uname_result(("Darwin", "host", "25.0.0", "Darwin", "arm64"))
        with mock.patch("os.uname", return_value=fake_uname), mock.patch.dict(
            os.environ, {"PATH": str(bsd_dir)}, clear=False
        ):
            with self.assertRaisesRegex(unittest.SkipTest, "gsha256sum required on Darwin"):
                self._gnu_sha256sum()
