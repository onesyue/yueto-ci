"""Offline diagnostics and conservative input selection on committed Git trees."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
        self.repo = Path(tmp.name)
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
        self, *args: str, entry: dict = ENTRY
    ) -> subprocess.CompletedProcess[str]:
        services = self.repo / "services.json"
        services.write_text(json.dumps([entry]), encoding="utf-8")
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
