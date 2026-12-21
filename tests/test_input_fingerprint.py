"""Offline diagnostics and conservative input selection on committed Git trees."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.input_fingerprint import fingerprint as fp
from scripts.input_fingerprint.constants import Unknown
from scripts.input_fingerprint.dockerfile import parse_dockerfile
from scripts.input_fingerprint.ignore import IgnoreRules

ENTRY = {"service": "app", "dockerfile": "Dockerfile"}
DOCKERFILE = "FROM scratch\nCOPY src/ /app/\n"


class FingerprintTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.git("init", "-q")
        self.git("config", "user.name", "Fingerprint test")
        self.git("config", "user.email", "test@example.invalid")
        self.source = fp.LocalGit(self.repo)
        self.write("Dockerfile", DOCKERFILE)
        self.write(".dockerignore", "*.tmp\n")
        self.write("src/file", "content")
        self.write("src/old", "old")
        self.write("other", "original")
        self.base = self.commit()

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def write(self, path: str, contents: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents, encoding="utf-8")
        self.git("add", "--", path)

    def commit(self) -> str:
        self.git("commit", "-qm", "snapshot")
        return self.git("rev-parse", "HEAD")

    def run_cli(
        self, *args: str, entry: dict = ENTRY, entries: list[dict] | None = None
    ) -> subprocess.CompletedProcess[str]:
        services = self.repo.parent / "services.json"
        services.write_text(json.dumps([entry] if entries is None else entries), encoding="utf-8")
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.input_fingerprint.fingerprint",
                "--repo",
                str(self.repo),
                "--services",
                str(services),
                "--service",
                "app",
                *args,
            ],
            cwd=ROOT,
            env=self.env,
            check=False,
            capture_output=True,
            text=True,
        )

    def cli(self, *args: str, code: int = 0) -> dict:
        proc = self.run_cli("--json", *args)
        self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout)

    def local_cli(self, command: str, *args: str, code: int = 0, entries=None, seed="1") -> str:
        services = self.repo / "private-services.json"
        services.write_text(json.dumps([ENTRY] if entries is None else entries), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/input-fingerprint.py"), command,
             "--repo", str(self.repo), "--service", "app", "--services", str(services), *args],
            env={**self.env, "PYTHONHASHSEED": seed}, cwd=ROOT, capture_output=True,
            check=False, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
        if "--summary" in args or proc.stdout:
            self.assertEqual(proc.stderr, "")
        if "--summary" in args:
            self.assertEqual(len(proc.stdout.splitlines()), 1)
            for private in ("app", self.base, str(self.repo), "private", "sha256:", "Dockerfile", "src/"):
                self.assertNotIn(private, proc.stdout)
        return proc.stdout

    def test_local_compute_summary_is_deterministic_and_omits_build_inputs(self) -> None:
        self.write("Dockerfile", "FROM scratch\nARG KEY=private-default\nCOPY src/ /app/\n")
        self.write("src/private-name\n新", "secret")
        self.commit()
        args = ("compute", "--rev", "HEAD", "--files")
        original = json.loads(self.local_cli(*args))
        self.assertIn("private-default", str(original["build_args"]))
        summary = self.local_cli(*args, "--summary", "json")
        self.assertEqual(json.loads(summary), {"inputs": "known", "file_count": 3,
                                              "context_count": original["context_count"]})
        self.write("src/file", "uncommitted")
        reordered = [dict(reversed(list(ENTRY.items())))]
        self.assertEqual(summary, self.local_cli(*args, "--summary", "json", entries=reordered, seed="222"))
        self.assertEqual(original, json.loads(self.local_cli(*args, seed="333")))

    def test_local_compare_summary_distinguishes_empty_diff_mode_and_unknown(self) -> None:
        args = ("compare", "--base", self.base, "--head", "HEAD", "--summary", "json")
        unchanged = json.loads(self.local_cli(*args))
        self.assertEqual((unchanged["inputs"], unchanged["changed_path_count"]), ("unchanged", 0))
        self.git("update-index", "--chmod=+x", "src/file")
        self.commit()
        changed = json.loads(self.local_cli(*args, code=1))
        self.assertEqual((changed["inputs"], changed["changed_path_count"]), ("changed", 1))
        legacy = json.loads(self.local_cli(*args[:-2], code=1))
        self.assertEqual(legacy["changed_paths"], ["src/file"])
        self.write(".dockerignore", "src/\n")
        self.commit()
        unknown = json.loads(self.local_cli(*args, code=3))
        self.assertEqual((unknown["inputs"], unknown["changed_path_count"]), ("unknown", None))
        self.assertEqual(unknown["head"], {"inputs": "unknown"})
        invalid = ("compare", "--base", "private-ref", "--head", "private-ref", "--summary", "json")
        self.assertEqual(json.loads(self.local_cli(*invalid, code=3))["inputs"], "unknown")
        self.assertEqual(self.local_cli(*invalid[:-2], code=1), "")

    def test_local_summary_rejects_missing_or_ambiguous_service_metadata(self) -> None:
        other = {**ENTRY, "dockerfile": "private"}
        self.assertEqual(self.local_cli("compute", "--rev", "HEAD", entries=[{}], code=1), "")
        for entries in ([], [{}], [None], [{"service": "app"}], [ENTRY, other], [other, ENTRY]):
            with self.subTest(entries=entries):
                raw = self.local_cli("compute", "--rev", "HEAD", "--summary", "json", code=2, entries=entries)
                self.assertEqual(json.loads(raw), {"ok": False, "reason": "configuration"})

    def test_explain_and_diff_separate_context_from_selected_files(self) -> None:
        base = fp.compute(self.source, self.base, ENTRY)
        self.assertNotIn("context_files", base)
        self.assertEqual(self.cli()["fingerprint"], base["fingerprint"])
        self.write("ignored.tmp", "ignored")
        self.commit()
        same = self.cli("--base", self.base)
        self.assertEqual(same["inputs"], "unchanged")
        self.assertEqual(same["reasons"], [])
        self.write("other", "modified outside COPY")
        self.commit()
        diff = self.cli("--base", self.base, code=1)
        self.assertEqual(diff["inputs"], "unchanged")
        self.assertEqual(diff["context"], "changed")
        self.assertEqual(diff["reasons"], ["context_tree"])
        self.assertEqual(diff["context_files"]["modified"], ["other"])
        text = self.run_cli("--base", self.base)
        self.assertEqual(text.returncode, 1)
        self.assertIn("context_files modified: 'other'", text.stdout)

    def test_missing_dockerfile_setting_is_a_usage_error(self) -> None:
        result = self.run_cli("--json", entry={"service": "app"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing Dockerfile path", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_verify_cache_key_is_stable_across_seeds_and_local_edits(self) -> None:
        self.write("Dockerfile", "FROM scratch\nARG OPT=private-default\nCOPY src/ /app/\n")
        self.write("src/新", "tracked")
        self.write(".gitattributes", "*.txt text\n")
        rev = self.commit()
        expected = fp.compute(self.source, rev, ENTRY)
        self.env["PYTHONHASHSEED"] = "1"
        first = self.run_cli("--verify-cache-key", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertNotIn("private-default", first.stdout)
        self.assertNotIn(str(self.repo), first.stdout)
        (self.repo / "src/file").write_text("modified")
        (self.repo / "src/extra").touch()
        self.env["PYTHONHASHSEED"] = "97"
        second = self.run_cli("--verify-cache-key", "--rev", rev, "--json")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)
        report = json.loads(first.stdout)
        self.assertEqual(report["revision"], rev)
        self.assertEqual(report["cache_key"], {
            "deterministic": True, "drift": [],
            "fingerprint": expected["fingerprint"], "context_tree": expected["context_tree"],
        })
        self.assertNotIn("strays", report)

    def test_verify_cache_key_detects_order_sensitive_replay(self) -> None:
        from scripts.input_fingerprint import audit

        original = fp.compute
        orders = []

        def unstable(source, rev, entry, **kwargs):
            orders.append(list(source.entries(rev)))
            result = original(source, rev, entry, **kwargs)
            if len(orders) == 2:
                result["context_tree"] = "different"
                result["build_args"] = [["OPT", "private-default"]]
            return result

        with patch.object(audit, "compute", unstable):
            report, code = audit.inspect_local(self.repo, "HEAD", ENTRY, verify=True, strays=False)
        self.assertEqual(orders[1], orders[0][::-1])
        self.assertEqual(code, 1)
        self.assertFalse(report["cache_key"]["deterministic"])
        self.assertEqual(report["cache_key"]["drift"], ["context_tree", "build_args"])
        self.assertNotIn("private-default", json.dumps(report))

    def test_matching_replays_cannot_mask_a_noncanonical_key(self) -> None:
        from scripts.input_fingerprint import audit

        snapshot = fp.compute(self.source, self.base, ENTRY, details=True)
        snapshot["fingerprint"] = snapshot["context_tree"]
        with patch.object(audit, "compute", return_value=snapshot):
            report, code = audit.inspect_local(self.repo, "HEAD", ENTRY, verify=True, strays=False)
        self.assertEqual(code, 1)
        self.assertEqual(report["cache_key"]["drift"], ["fingerprint"])

    def test_strays_separate_git_status_from_build_impact(self) -> None:
        self.write(".gitignore", "src/ignored/\n*.cache\n")
        self.write("Dockerfile.dockerignore", "src/ignored/*\n!src/ignored/keep\n*.cache\n")
        self.commit()
        (self.repo / "src/ignored").mkdir()
        strange = "src/-two\twords\n新"
        for path in ("src/ignored/skip", "src/ignored/keep", strange, "notes", "a.cache"):
            (self.repo / path).write_text("private-content")
        (self.repo / "src/link").symlink_to("absent")
        (self.repo / "src/file").write_text("modified")
        self.write("src/staged", "staged")
        before = self.git("status", "--porcelain", "--ignored", "-uall")
        report = self.cli("--diagnose-strays", "--verify-cache-key", code=1)
        self.assertTrue(report["cache_key"]["deterministic"])
        self.assertEqual(report["strays"], {
            "untracked": ["notes", strange, "src/link"],
            "ignored": ["a.cache", "src/ignored/keep", "src/ignored/skip"],
            "inputs": [strange, "src/ignored/keep", "src/link"],
            "context_only": ["notes"],
            "excluded": ["a.cache", "src/ignored/skip"],
        })
        self.assertNotIn("private-content", json.dumps(report))
        self.assertEqual(before, self.git("status", "--porcelain", "--ignored", "-uall"))

    def test_strays_excluded_only_are_advisory_but_context_drift_fails(self) -> None:
        self.assertEqual(self.cli("--diagnose-strays")["strays"]["untracked"], [])
        (self.repo / "scratch.tmp").touch()
        report = self.cli("--diagnose-strays")
        self.assertEqual(report["strays"]["excluded"], ["scratch.tmp"])
        self.assertNotIn("cache_key", report)
        (self.repo / "notes").touch()
        self.assertEqual(self.cli("--diagnose-strays", code=1)["strays"]["context_only"], ["notes"])

    def test_stray_controls_matter_even_when_excluded_from_copy(self) -> None:
        self.write(".dockerignore", "Dockerfile.dockerignore\n.gitattributes\n")
        self.commit()
        (self.repo / "Dockerfile.dockerignore").touch()
        (self.repo / ".gitattributes").touch()
        report = self.cli("--diagnose-strays", code=1)
        self.assertEqual(report["strays"]["inputs"], [".gitattributes", "Dockerfile.dockerignore"])

    def test_stray_root_ignore_can_change_a_scoped_unit(self) -> None:
        from scripts.input_fingerprint import audit

        self.git("rm", "-q", ".dockerignore")
        self.commit()
        (self.repo / ".dockerignore").write_text("src/\n")
        (self.repo / ".gitattributes").touch()
        unit = dict(ENTRY, service="ui-sample")
        with patch.object(fp._ui_units(), "unit_scope", return_value="src"):
            report, code = audit.inspect_local(self.repo, "HEAD", unit, verify=False, strays=True)
        self.assertEqual(code, 1)
        self.assertEqual(report["strays"]["inputs"], [".dockerignore"])
        self.assertEqual(report["strays"]["excluded"], [".gitattributes"])

    def test_audit_rejects_ambiguous_service_in_either_order(self) -> None:
        other = dict(ENTRY, dockerfile="missing")
        for entries in ([ENTRY, other], [other, ENTRY]):
            result = self.run_cli("--verify-cache-key", "--json", entries=entries)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertNotIn("Traceback", result.stderr)

    def test_audit_fails_closed_without_a_known_snapshot(self) -> None:
        for mode in ("--verify-cache-key", "--diagnose-strays"):
            report = self.cli(mode, "--rev", "absent", code=3)
            self.assertIn("unknown", report)
            self.assertNotIn("cache_key", report)
            self.assertNotIn("strays", report)
            conflict = self.run_cli(mode, "--base", "HEAD")
            self.assertEqual(conflict.returncode, 2)
        bare = self.cli("--repo", str(self.repo / ".git"), "--diagnose-strays", code=3)
        self.assertEqual(bare["unknown"], "worktree")
        self.assertNotIn("strays", bare)
        self.write("Dockerfile", "FROM scratch\nCOPY missing/ /app/\n")
        self.commit()
        self.assertIn("unknown", self.cli("--verify-cache-key", "--diagnose-strays", code=3))

    def test_file_diff_distinguishes_content_mode_and_membership(self) -> None:
        oid = self.git("rev-parse", "HEAD:src/file")
        self.git("update-index", "--cacheinfo", f"120000,{oid},src/file")
        self.git("rm", "-q", "src/old")
        self.write("src/z", "z")
        self.write("src/a", "a")
        self.commit()
        diff = self.cli("--base", self.base, "--head", "HEAD", code=1)
        self.assertEqual(diff["inputs"], "changed")
        self.assertEqual(
            diff["files"],
            {
                "added": ["src/a", "src/z"],
                "removed": ["src/old"],
                "mode_changed": ["src/file"],
                "modified": [],
            },
        )
        self.write("src/file", "new link text")
        oid = self.git("rev-parse", ":src/file")
        self.git("update-index", "--cacheinfo", f"120000,{oid},src/file")
        self.commit()
        self.assertEqual(
            self.cli("--base", "HEAD^", code=1)["files"]["modified"], ["src/file"]
        )

    def test_metadata_reasons_without_disclosing_arg_defaults(self) -> None:
        self.write("Dockerfile", "ARG VALUE=private-default\n" + DOCKERFILE)
        self.write("Dockerfile.dockerignore", "*.tmp\n")
        self.write(".gitattributes", "* -text\n")
        self.commit()
        diff = self.cli("--base", self.base, code=1)
        self.assertEqual(diff["files"]["modified"], [])
        for reason in ("dockerfile", "ignore", "gitattributes", "build_args"):
            self.assertIn(reason, diff["reasons"])
        self.assertNotIn("private-default", json.dumps(diff))
        self.assertEqual(diff["head"]["ignore_file"], "Dockerfile.dockerignore")

    def test_invalid_input_or_revision_never_looks_unchanged(self) -> None:
        self.write("Dockerfile", DOCKERFILE + 'COPY --chmod=755 ["broken",\n')
        self.commit()
        diff = self.cli("--base", self.base, code=3)
        self.assertEqual(diff["inputs"], "unknown")
        self.assertIn("JSON", diff["head"]["unknown"])
        self.assertNotIn("files", diff)
        self.assertIn("unknown", self.cli("--rev", "does-not-exist", code=3))

    def test_symlink_ancestor_cannot_hide_behind_another_valid_copy(self) -> None:
        self.write("Dockerfile", DOCKERFILE + "COPY alias/file /other\n")
        self.write("alias", "src")
        oid = self.git("rev-parse", ":alias")
        self.git("update-index", "--cacheinfo", f"120000,{oid},alias")
        result = fp.compute(self.source, self.commit(), ENTRY)
        self.assertIn("symlink alias", result["unknown"])
        self.assertNotIn("fingerprint", result)

    def test_control_symlinks_are_not_parsed_as_regular_blobs(self) -> None:
        oid = self.git("rev-parse", "HEAD:other")
        for name in (
            "Dockerfile",
            ".dockerignore",
            "Dockerfile.dockerignore",
            ".gitattributes",
        ):
            with self.subTest(name=name):
                self.git("read-tree", self.base)
                self.git("update-index", "--add", "--cacheinfo", f"120000,{oid},{name}")
                result = fp.compute(self.source, self.commit(), ENTRY)
                self.assertIn(name, result["unknown"])
                self.assertIn("symlink", result["unknown"])
                self.assertNotIn("fingerprint", result)

    def test_bad_control_bytes_and_patterns_are_unknown(self) -> None:
        for path, data in (
            (".dockerignore", b"[z-a]"),
            (".dockerignore", b"\xff"),
            ("Dockerfile", b"\xff"),
            ("Dockerfile", b"FROM scratch\x00\n"),
        ):
            with self.subTest(path=path, data=data):
                self.git("read-tree", self.base)
                (self.repo / path).write_bytes(data)
                self.git("add", "--", path)
                result = fp.compute(self.source, self.commit(), ENTRY)
                self.assertIn("unknown", result)
                self.assertNotIn("fingerprint", result)


class FingerprintParserTest(unittest.TestCase):
    def test_ignore_comments_escapes_and_ordered_reinclusion(self) -> None:
        rules = IgnoreRules.parse(
            "\ufeff# comment\r\n**/*.tmp\r\n!src/keep.tmp\n"
            r"\#file"
            "\n"
            r"\!name"
            "\n"
            r"\*.txt"
            "\n  #literal\nfile[0-9]\n"
        )
        for path in (
            "a.tmp",
            "nested/a.tmp",
            "#file",
            "!name",
            "*.txt",
            "#literal",
            "file5",
        ):
            self.assertTrue(rules.ignored(path), path)
        for path in ("src/keep.tmp", "filex", "plain.txt", "# comment"):
            self.assertFalse(rules.ignored(path), path)

    def test_double_star_suffix_can_reinclude_at_any_depth(self) -> None:
        rules = IgnoreRules.parse("**\n!keep\n!**.txt\n")
        self.assertFalse(rules.ignored("a.txt"))
        self.assertFalse(rules.ignored("dir/a.txt"))
        self.assertTrue(rules.ignored("a.txt.bak"))

    def test_invalid_rules_do_not_escape_as_regex_errors(self) -> None:
        for pattern in ("!", "!  ", "[", "[]", "[z-a]", "bad\\", "x\x00y"):
            with self.subTest(pattern=pattern), self.assertRaises(Unknown):
                IgnoreRules.parse(pattern)

    def test_tab_and_flag_prefixed_json_preserve_literal_operands(self) -> None:
        facts = parse_dockerfile(
            '\ufeffFROM\tscratch\nCOPY\t--chown=0:0 ["src/a b", "--literal", "/app/"]\n'
        )
        self.assertFalse(facts.problems)
        self.assertEqual(facts.sources, ["src/a b", "--literal"])

    def test_previous_stage_is_available_by_name_or_index(self) -> None:
        facts = parse_dockerfile(
            "FROM scratch AS build\nCOPY src /src\nFROM scratch\n"
            "COPY --from=build /src /app\nCOPY --from=0 /src /out\n"
        )
        self.assertFalse(facts.problems)
        self.assertEqual(facts.sources, ["src"])

    def test_malformed_dockerfiles_cannot_leave_usable_partial_inputs(self) -> None:
        for text in (
            "COPY . /app",
            "FROM scratch AS build\nCOPY src /src\nCOPY --from=build /src /app",
            "FROM scratch AS\nCOPY . /app",
            "# escape=x\n" + DOCKERFILE,
            DOCKERFILE + "COPY extra \\",
            DOCKERFILE + 'COPY --chown=0:0 ["broken", null, "/app"]',
            DOCKERFILE + 'COPY ["", "/app"]',
            DOCKERFILE + "COPY --from= source /dest",
            DOCKERFILE + "COPY --from=9 /a /dest",
            DOCKERFILE + "COPY [bad /app",
            DOCKERFILE + "COPY src/[bad /app",
            DOCKERFILE + "COPY only",
        ):
            with self.subTest(text=text):
                try:
                    facts = parse_dockerfile(text)
                except Unknown:
                    continue
                self.assertTrue(facts.problems)
