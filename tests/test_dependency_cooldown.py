import socket
import subprocess
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import dependency_cooldown as cooldown

NOW = datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc)
YOUNG = "2026-12-20T00:00:00Z"
OLD = "2020-01-01T00:00:00Z"


def lookup_of(**versions):
    def lookup(ecosystem, package, version):
        del ecosystem, package
        return versions.get(version)

    return lookup


def decide(before, after, path="requirements.txt", messages=(), lookup=None, now=NOW):
    if lookup is None:
        lookup = cooldown.offline_release_lookup
    return cooldown.evaluate_manifests(
        [(path, before, after)], messages, now=now, release_lookup=lookup,
    )


class CooldownPolicy(unittest.TestCase):
    def test_young_non_security_bump_is_named_cooldown(self):
        admitted, reason = decide(
            "requests==1.0.0\n", "requests==2.32.0\n", lookup=lookup_of(**{"2.32.0": YOUNG}),
        )
        self.assertFalse(admitted)
        self.assertEqual(
            reason,
            "dependency_cooldown: pypi requests 2.32.0 released 2026-12-20 is younger than 7 days",
        )

    def test_exactly_seven_days_is_admitted_and_one_second_less_is_not(self):
        mature = NOW - timedelta(days=7)
        admitted, reason = decide("requests==1.0.0\n", "requests==2.0.0\n", lookup=lookup_of(**{"2.0.0": mature}))
        self.assertEqual((admitted, reason), (True, ""))
        almost = mature + timedelta(seconds=1)
        admitted, reason = decide("requests==1.0.0\n", "requests==2.0.0\n", lookup=lookup_of(**{"2.0.0": almost}))
        self.assertFalse(admitted)
        self.assertIn(cooldown.COOLDOWN_CODE, reason)
        self.assertIn("released 2026-12-16", reason)

    def test_missing_release_date_is_unknown_and_not_a_pass(self):
        admitted, reason = decide("requests==1.0.0\n", "requests==2.0.0\n")
        self.assertFalse(admitted)
        self.assertEqual(reason, "dependency_release_unknown: UNKNOWN release date for pypi requests 2.0.0")
        self.assertIn("UNKNOWN", reason)

    def test_lookup_failure_is_unknown_not_a_pass(self):
        def broken(ecosystem, package, version):
            del ecosystem, package, version
            raise OSError("registry down")

        admitted, reason = decide("requests==1.0.0\n", "requests==2.0.0\n", lookup=broken)
        self.assertFalse(admitted)
        self.assertIn("UNKNOWN", reason)
        self.assertNotIn("registry down", reason)

    def test_future_release_is_younger_than_seven_days(self):
        admitted, reason = decide(
            "requests==1.0.0\n", "requests==2.0.0\n",
            lookup=lookup_of(**{"2.0.0": NOW + timedelta(days=1)}),
        )
        self.assertFalse(admitted)
        self.assertIn(cooldown.COOLDOWN_CODE, reason)

    def test_date_inputs_are_normalized_to_utc(self):
        admitted, reason = decide(
            "requests==1.0.0\n", "requests==2.0.0\n",
            lookup=lookup_of(**{"2.0.0": "2026-12-16T08:00:00+08:00"}),
        )
        self.assertEqual((admitted, reason), (True, ""))
        admitted, reason = decide(
            "idna==1.0\n", "idna==3.19\n", lookup=lookup_of(**{"3.19": date(2020, 1, 1)}),
        )
        self.assertTrue(admitted)

    def test_advisory_commit_exempts_only_the_named_package(self):
        calls = []

        def lookup(ecosystem, package, version):
            calls.append((ecosystem, package, version))
            if package == "requests":
                raise AssertionError("exempt package must not ask for a release date")
            return None

        messages = ("fix(deps): bump requests for GHSA-abcd-efgh-ijkl\n",)
        admitted, reason = decide(
            "flask==1.0.0\nrequests==1.0.0\n",
            "flask==2.0.0\nrequests==2.0.0\n",
            messages=messages,
            lookup=lookup,
        )
        self.assertFalse(admitted)
        self.assertEqual(calls, [("pypi", "flask", "2.0.0")])
        self.assertIn("flask", reason)
        self.assertNotIn("requests", reason)

    def test_cve_and_pysec_mentions_exempt_the_named_package(self):
        for message in (
            "drop Pillow (CVE-2026-137940)",
            "bump certifi PYSEC-2024-100",
        ):
            package = "pillow" if "Pillow" in message else "certifi"
            before = f"{package}==1.0.0\n"
            after = f"{package}==2.0.0\n"
            admitted, reason = decide(before, after, messages=(message,), lookup=lookup_of(**{"2.0.0": YOUNG}))
            self.assertEqual((admitted, reason), (True, ""), message)

    def test_advisory_id_without_the_package_does_not_exempt(self):
        admitted, reason = decide(
            "requests==1.0.0\n", "requests==2.0.0\n",
            messages=("GHSA-abcd-efgh-ijkl\n",),
            lookup=lookup_of(**{"2.0.0": YOUNG}),
        )
        self.assertFalse(admitted)
        self.assertIn(cooldown.COOLDOWN_CODE, reason)

    def test_same_line_advisory_exempts_without_a_commit_message(self):
        admitted, reason = decide(
            "semver==7.0.0\n",
            "semver==7.8.6  # GHSA-rfgr-cjwv-66j6\n",
            lookup=lookup_of(**{"7.8.6": YOUNG}),
        )
        self.assertEqual((admitted, reason), (True, ""))

    def test_downgrade_removal_and_equal_padding_do_not_ask(self):
        def lookup(ecosystem, package, version):
            raise AssertionError((ecosystem, package, version))

        cases = (
            ("requests==2.0.0\n", "requests==1.0.0\n"),
            ("requests==2.0.0\n", "requests==1.0.0a1\n"),
            ("requests==2.0.0\n", ""),
            ("requests==1.2\n", "requests==1.2.0\n"),
            ("# pin\nrequests==1.0.0\n", "# moved comment\nrequests==1.0.0\n"),
        )
        for before, after in cases:
            with self.subTest(after=after):
                admitted, reason = decide(before, after, lookup=lookup)
                self.assertEqual((admitted, reason), (True, ""))

    def test_new_concrete_pin_is_an_upgrade(self):
        admitted, reason = decide(
            "flask==1.0.0\n", "flask==1.0.0\nrequests==2.0.0\n",
            lookup=lookup_of(**{"2.0.0": YOUNG}),
        )
        self.assertFalse(admitted)
        self.assertIn(cooldown.COOLDOWN_CODE, reason)
        self.assertIn("requests", reason)
        self.assertNotIn("flask", reason)

    def test_unpinned_requirement_is_unknown_until_it_stays_unpinned(self):
        admitted, reason = decide("", "requests\n")
        self.assertFalse(admitted)
        self.assertEqual(
            reason, "dependency_release_unknown: UNKNOWN release date for pypi requests unpinned",
        )
        admitted, reason = decide("requests==1.0.0\n", "requests\n")
        self.assertFalse(admitted)
        self.assertIn("unpinned", reason)
        admitted, reason = decide(
            '{"dependencies": {"axios": "1.0.0"}}\n',
            '{"dependencies": {"axios": "*"}}\n',
            path="package.json",
        )
        self.assertFalse(admitted)
        self.assertIn("npm axios unpinned", reason)
        admitted, reason = decide("# note\nrequests\n", "requests\n")
        self.assertEqual((admitted, reason), (True, ""))
        admitted, reason = decide(
            "requests\n", "requests==2.0.0\n", lookup=lookup_of(**{"2.0.0": YOUNG}),
        )
        self.assertFalse(admitted)
        self.assertIn(cooldown.COOLDOWN_CODE, reason)
        self.assertIn("2.0.0", reason)

    def test_final_release_after_prerelease_is_an_upgrade(self):
        admitted, reason = decide(
            "requests==1.0.0a1\n", "requests==1.0.0\n", lookup=lookup_of(**{"1.0.0": OLD}),
        )
        self.assertTrue(admitted)
        self.assertEqual(reason, "")

    def test_post_release_and_normalized_names(self):
        admitted, reason = decide(
            "PyYAML==6.0\n", "PyYAML==6.0.3.post1\n", lookup=lookup_of(**{"6.0.3.post1": OLD}),
        )
        self.assertTrue(admitted)
        admitted, reason = decide("PyYAML==6.0\n", "PyYAML==6.0.3\n")
        self.assertIn("pypi pyyaml 6.0.3", reason)

    def test_unparsed_manifest_is_unknown(self):
        admitted, reason = decide("requests==1.0.0\n", "this is not a requirement\n")
        self.assertFalse(admitted)
        self.assertEqual(reason, "dependency_release_unknown: UNKNOWN release date for requirements.txt")

    def test_direct_url_change_is_unknown_and_unchanged_url_passes(self):
        admitted, reason = decide(
            "requests @ https://example.invalid/a.tgz\n",
            "requests @ https://example.invalid/b.tgz\n",
        )
        self.assertFalse(admitted)
        self.assertEqual(reason, "dependency_release_unknown: UNKNOWN release date for pypi requests nonregistry")
        self.assertNotIn("example.invalid", reason)
        admitted, reason = decide(
            "requests @ https://example.invalid/a.tgz\n",
            "requests @ https://example.invalid/a.tgz\n",
        )
        self.assertEqual((admitted, reason), (True, ""))

    def test_python_and_javascript_manifests(self):
        samples = (
            ("pyproject.toml", '[project]\ndependencies = ["requests==1.0.0"]\n',
             '[project]\ndependencies = ["requests>=9.9.9"]\n', "requests", "9.9.9"),
            ("pyproject.toml", '[dependency-groups]\nweb = ["anyio==1.0.0"]\n',
             '[dependency-groups]\nweb = ["anyio==4.15.1"]\n', "anyio", "4.15.1"),
            ("uv.lock", _uv("requests", "1.0.0", "2026-12-22T00:00:00Z"),
             _uv("requests", "9.9.9", "2026-12-22T00:00:00Z"), "requests", "9.9.9"),
            ("package.json", '{"dependencies": {"axios": "^1.0.0"}}\n',
             '{"dependencies": {"axios": "^1.2.3"}}\n', "axios", "1.2.3"),
            ("package.json", '{"packageManager": "npm@11.0.0"}\n',
             '{"packageManager": "npm@11.10.1"}\n', "npm", "11.10.1"),
            ("package-lock.json", _npm_lock("axios", "1.0.0"), _npm_lock("axios", "1.2.3"),
             "axios", "1.2.3"),
            ("pnpm-lock.yaml", _pnpm("axios", "1.0.0"), _pnpm("axios", "1.2.3"), "axios", "1.2.3"),
            ("pnpm-lock.yaml", _pnpm("axios", "1.0.0"), _pnpm_peer("axios", "1.2.3"), "axios", "1.2.3"),
        )
        for path, before, after, package, version in samples:
            with self.subTest(path=path, package=package, version=version):
                admitted, reason = decide(before, after, path=path, lookup=lookup_of(**{version: YOUNG}))
                self.assertFalse(admitted, reason)
                self.assertIn(package, reason)
                self.assertIn(version, reason)
                admitted, reason = decide(before, after, path=path, lookup=lookup_of(**{version: OLD}))
                self.assertTrue(admitted, reason)

    def test_local_editable_package_is_not_a_registry_bump(self):
        before = '[[package]]\nname = "yueops"\nversion = "0.1.0"\nsource = { editable = "." }\n'
        after = '[[package]]\nname = "yueops"\nversion = "0.2.0"\nsource = { editable = "." }\n'
        admitted, reason = decide(before, after, path="uv.lock", lookup=lookup_of(**{"0.2.0": YOUNG}))
        self.assertEqual((admitted, reason), (True, ""))

    def test_lockfile_upload_time_is_not_a_release_date(self):
        admitted, reason = decide(
            _uv("requests", "1.0.0", "2020-01-01T00:00:00Z"),
            _uv("requests", "9.9.9", "2020-01-01T00:00:00Z"),
            path="uv.lock",
        )
        self.assertFalse(admitted)
        self.assertIn("UNKNOWN", reason)
        self.assertNotIn("2020-01-01", reason)

    def test_scoped_package_reason_omits_at(self):
        admitted, reason = decide(
            '{"dependencies": {"@xterm/xterm": "1.0.0"}}\n',
            '{"dependencies": {"@xterm/xterm": "2.0.0"}}\n',
            path="package.json",
            lookup=lookup_of(**{"2.0.0": YOUNG}),
        )
        self.assertFalse(admitted)
        self.assertIn("npm xterm/xterm 2.0.0", reason)
        self.assertNotIn("@", reason)

    def test_many_unknowns_stay_failures_and_are_bounded(self):
        before = "".join(f"pkg{index}==1.0.0\n" for index in range(21))
        after = "".join(f"pkg{index}==2.0.0\n" for index in range(21))
        admitted, reason = decide(before, after)
        self.assertFalse(admitted)
        self.assertLessEqual(reason.count("UNKNOWN"), 20)
        self.assertIn("and 1 more dependency admission findings", reason)

    def test_registry_mapping_and_unreadable_registry(self):
        lookup = cooldown.lookup_from_mapping({"pypi": {"requests": {"2.0.0": OLD}}})
        admitted, reason = decide("requests==1.0.0\n", "requests==2.0.0\n", lookup=lookup)
        self.assertTrue(admitted)
        with self.assertRaises(ValueError):
            cooldown.lookup_from_mapping(["not", "an", "object"])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "registry.json"
            path.write_text("{", encoding="utf-8")
            with self.assertRaises(ValueError):
                cooldown.load_release_registry(path)

    def test_policy_does_not_open_a_socket(self):
        with patch.object(socket, "socket", side_effect=AssertionError("network")):
            admitted, reason = decide("requests==1.0.0\n", "requests==2.0.0\n")
        self.assertFalse(admitted)
        self.assertIn("UNKNOWN", reason)


class CooldownGit(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name)
        self.calls = []
        subprocess.check_call(["git", "-C", str(self.source), "init", "-q", "-b", "master"])

    def git(self, source, *args):
        self.calls.append(args)
        return subprocess.check_output(["git", "-C", str(source), *args], stderr=subprocess.PIPE)

    def commit(self, message, **files):
        for name, text in files.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            subprocess.check_call(["git", "-C", str(self.source), "add", "--", name])
        subprocess.check_call([
            "git", "-C", str(self.source),
            "-c", "commit.gpgsign=false",
            "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", message,
        ])
        return subprocess.check_output(
            ["git", "-C", str(self.source), "rev-parse", "HEAD"], text=True,
        ).strip()

    def test_range_uses_committed_blobs_and_refuses_a_young_bump(self):
        base = self.commit("base", **{"requirements.txt": "requests==1.0.0\n", "README.md": "notes\n"})
        head = self.commit("bump requests\n", **{"requirements.txt": "requests==2.0.0\n"})
        (self.source / "requirements.txt").write_text("requests==9.9.9\n", encoding="utf-8")
        admitted, reason = cooldown.check_range(
            self.source, base, head, git=self.git, now=NOW, release_lookup=lookup_of(**{"2.0.0": YOUNG}),
        )
        self.assertFalse(admitted)
        self.assertIn("pypi requests 2.0.0", reason)
        self.assertNotIn("9.9.9", reason)
        self.assertTrue(any("--no-textconv" in call for call in self.calls))
        shown = [call for call in self.calls if call[2:3] == ("show",)]
        self.assertTrue(shown)
        self.assertTrue(all("--no-textconv" in call for call in shown))

    def test_same_commit_and_non_manifest_edits_do_not_look_up(self):
        base = self.commit("base", **{"requirements.txt": "requests==1.0.0\n"})
        self.calls.clear()
        admitted, reason = cooldown.check_range(
            self.source, base, base, git=self.git, now=NOW, release_lookup=lookup_of(),
        )
        self.assertEqual((admitted, reason, self.calls), (True, "", []))
        head = self.commit("docs", **{"README.md": "only docs\n"})
        admitted, reason = cooldown.check_range(
            self.source, base, head, git=self.git, now=NOW,
            release_lookup=lambda *args: (_ for _ in ()).throw(AssertionError(args)),
        )
        self.assertEqual((admitted, reason), (True, ""))

    def test_advisory_commit_exempts_the_named_package(self):
        base = self.commit("base", **{"requirements.txt": "requests==1.0.0\nflask==1.0.0\n"})
        head = self.commit(
            "fix(deps): bump requests for CVE-2024-35195\n",
            **{"requirements.txt": "requests==2.0.0\nflask==1.0.0\n"},
        )
        admitted, reason = cooldown.check_range(self.source, base, head, git=self.git, now=NOW)
        self.assertEqual((admitted, reason), (True, ""))

    def test_renamed_manifest_bump_is_still_checked(self):
        base = self.commit("base", **{"requirements.txt": "flask==1.0.0\n"})
        subprocess.check_call(["git", "-C", str(self.source), "mv", "requirements.txt", "requirements-dev.txt"])
        (self.source / "requirements-dev.txt").write_text("flask==2.0.0\n", encoding="utf-8")
        subprocess.check_call(["git", "-C", str(self.source), "add", "--", "requirements-dev.txt"])
        head = self.commit("move the pin\n")
        admitted, reason = cooldown.check_range(
            self.source, base, head, git=self.git, now=NOW, release_lookup=lookup_of(**{"2.0.0": OLD}),
        )
        self.assertTrue(admitted, reason)


def _uv(name, version, uploaded):
    return (
        "[[package]]\n"
        f'name = "{name}"\n'
        f'version = "{version}"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        "sdist = { url = \"https://example.invalid/package.tar.gz\", "
        f'hash = "sha256:aa", upload-time = "{uploaded}" }}\n'
    )


def _npm_lock(name, version):
    return (
        '{"lockfileVersion": 3, "packages": {'
        f'"": {{"name": "app", "version": "1.0.0"}}, '
        f'"node_modules/{name}": {{"version": "{version}", '
        '"resolved": "https://example.invalid/package.tgz"}'
        "}}\n"
    )


def _pnpm(name, version):
    key = f"'{name}@{version}'" if name.startswith("@") else f"{name}@{version}"
    return (
        "lockfileVersion: '9.0'\n\npackages:\n\n"
        f"  {key}:\n"
        "    resolution: {integrity: sha512-aaaa}\n"
    )


def _pnpm_peer(name, version):
    key = f"{name}@{version}(esbuild@0.28.2)"
    if name.startswith("@"):
        key = "'" + key + "'"
    return (
        "lockfileVersion: '9.0'\n\npackages:\n\n"
        f"  {key}:\n"
        "    resolution: {integrity: sha512-aaaa}\n"
    )


if __name__ == "__main__":
    unittest.main()

