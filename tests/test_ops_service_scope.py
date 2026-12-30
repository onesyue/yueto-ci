"""Per-service YueOps scope: path filter, owned pytest, and promotion verdicts."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import runpy
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ops-service-scope.py"
SHELL = ROOT / "scripts" / "ops-service-owned.sh"
PLANNER = ROOT / "scripts" / "plan-build-targets.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "build.yml"
MANIFEST = ROOT / "ops-service-scope.json"
SERVICES = ROOT / "services.json"
TARGETS = ROOT / "validation-targets.json"
POSTGRES = "mirror.gcr.io/library/postgres:18@sha256:4ef4dbc939d61acea57712655ddb4b4ab27419c913f94cca0cd57cb3ea3c2280"

_SPEC = importlib.util.spec_from_file_location("ops_service_scope", SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
scope = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(scope)


def _digest(number: int) -> str:
    return "sha256:" + f"{number:064x}"


def _run_scope(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [os.environ.get("PYTHON", "python3"), str(SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


class OpsServiceScopeTest(unittest.TestCase):
    @classmethod
    def image_source(cls, repo: Path) -> str:
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        inputs = {
            "yue-bot": ["telegram-bot/yue/"],
            "checkin-api": ["telegram-bot/yue/", "checkin-api/"],
            "yueops-web": ["telegram-bot/yue/", "checkin-api/", "web/"],
        }
        for service, sources in inputs.items():
            recipe = repo / "services" / service / "Dockerfile"
            recipe.parent.mkdir(parents=True)
            recipe.write_text("FROM scratch\n" + "".join(f"COPY {src} /{src}\n" for src in sources))
        for name in (
            "telegram-bot/yue/runtime_config/publish.py",
            "telegram-bot/yue/handlers/start.py",
            "checkin-api/main.py",
            "web/app.py",
        ):
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("original\n")
        return cls._commit(repo, "inputs")

    @classmethod
    def setUpClass(cls) -> None:
        root = tempfile.TemporaryDirectory()
        cls.addClassCleanup(root.cleanup)
        cls.repo = Path(root.name)
        cls.base = cls.image_source(cls.repo)

    def planner(self, service: str, paths: list[str] | None = None, *, empty_env: bool = False) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.pop("OPS_CHANGED_PATHS", None)
        env.update(OPS_SOURCE=str(self.repo), OPS_MIGRATION_BASE=self.base)
        if empty_env:
            env["OPS_CHANGED_PATHS"] = ""
        if paths is not None:
            handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False)
            handle.write("\n".join(paths) + "\n")
            handle.close()
            self.addCleanup(os.unlink, handle.name)
            env["OPS_CHANGED_PATHS"] = handle.name
        return subprocess.run(
            ["bash", str(PLANNER), service],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_scripts_are_executable(self) -> None:
        for path in (SCRIPT, SHELL):
            mode = path.stat().st_mode
            self.assertTrue(mode & stat.S_IXUSR, path.name)

    def test_bot_recipe_change_builds_yue_bot_and_keeps_sibling_digests(self) -> None:
        plain = self.planner("all")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertNotIn("ops_service", plain.stdout)
        empty = self.planner("all", empty_env=True)
        self.assertEqual(empty.stdout, plain.stdout)

        filtered = self.planner("all", paths=["services/yue-bot/Dockerfile"])
        self.assertEqual(filtered.returncode, 0, filtered.stderr)
        plan = json.loads(filtered.stdout)
        names = [row["service"] for row in plan["matrix"]]
        self.assertEqual(names, ["yue-node", "yue-bot", "yueboard"])
        ops_rows = [row for row in plan["validation_matrix"] if row["validation"] == "yueops"]
        self.assertEqual(len(ops_rows), 1)
        self.assertEqual(ops_rows[0]["ops_service"], "yue-bot")
        self.assertEqual(ops_rows[0]["ops_services"], ["yue-bot"])
        for row in plan["validation_matrix"]:
            if row["validation"] != "yueops":
                self.assertNotIn("ops_service", row)
                self.assertNotIn("ops_services", row)
        self.assertTrue(plan["has_builds"])

        previous = {
            "yue-node": _digest(1),
            "yueops-web": _digest(2),
            "checkin-api": _digest(3),
            "yue-bot": _digest(4),
            "yueboard": _digest(5),
        }
        rebuilt = {name: _digest(100 + index) for index, name in enumerate(names)}
        digests = scope.image_digests(previous, plan, rebuilt)
        self.assertEqual(digests["checkin-api"], previous["checkin-api"])
        self.assertEqual(digests["yueops-web"], previous["yueops-web"])
        self.assertNotEqual(digests["yue-bot"], previous["yue-bot"])
        stale = dict(rebuilt)
        stale["yue-bot"] = previous["yue-bot"]
        with self.assertRaises(scope.ScopeError):
            scope.image_digests(previous, plan, stale)
        extra = dict(rebuilt)
        extra["checkin-api"] = _digest(9)
        with self.assertRaises(scope.ScopeError):
            scope.image_digests(previous, plan, extra)
        missing = dict(rebuilt)
        del missing["yue-bot"]
        with self.assertRaises(scope.ScopeError):
            scope.image_digests(previous, plan, missing)
        odd_previous = dict(previous)
        odd_previous["checkin-api"] = "not-a-digest"
        self.assertEqual(scope.image_digests(odd_previous, plan, rebuilt)["checkin-api"], "not-a-digest")

        group = self.planner("yueops", paths=["services/yue-bot/Dockerfile"])
        self.assertEqual(group.returncode, 0, group.stderr)
        group_plan = json.loads(group.stdout)
        self.assertEqual([row["service"] for row in group_plan["matrix"]], ["yue-bot"])
        group_digests = scope.image_digests(
            previous,
            group_plan,
            {"yue-bot": _digest(77)},
        )
        self.assertEqual(group_digests["checkin-api"], previous["checkin-api"])
        self.assertEqual(group_digests["yueops-web"], previous["yueops-web"])

    def test_real_git_changes_select_every_image_consumer(self) -> None:
        all_ops = {"yue-bot", "yueops-web", "checkin-api"}
        cases = [
            ("telegram-bot/yue/runtime_config/publish.py", all_ops),
            ("checkin-api/main.py", {"checkin-api", "yueops-web"}),
            ("web/app.py", {"yueops-web"}),
            ("services/yue-bot/Dockerfile", {"yue-bot"}),
        ]
        for name, expected in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                self.repo = Path(temp)
                self.base = self.image_source(self.repo)
                changed = self.repo / name
                if name == "checkin-api/main.py":
                    changed.unlink()
                else:
                    with changed.open("a") as file:
                        file.write("# changed\n")
                self._commit(self.repo, "change")
                paths = scope.changed_paths(self.repo, self.base)
                result = self.planner("yueops", paths)
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = json.loads(result.stdout)
                self.assertEqual({row["service"] for row in plan["matrix"]}, expected)
                self.assertEqual(plan["validation_matrix"][0]["ops_services"], sorted(expected))

    def test_changed_paths_include_type_changes_alongside_ordinary_edits(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            self.repo = Path(temp)
            self.image_source(self.repo)
            handler = self.repo / "checkin-api/handler.py"
            entry = self.repo / "web/entry.py"
            handler.write_text("original\n")
            entry.write_text("app.py")
            self.base = self._commit(self.repo, "two ordinary files")
            handler.write_text("changed\n")
            entry.unlink()
            entry.symlink_to("app.py")
            self._commit(self.repo, "change handler and switch entry to a symlink")
            paths = scope.changed_paths(self.repo, self.base)
            self.assertEqual(paths, ["checkin-api/handler.py", "web/entry.py"])
            expected = ["checkin-api", "yueops-web"]
            self.assertEqual(scope.affected_services(paths), expected)
            result = self.planner("yueops", paths)
            self.assertEqual(result.returncode, 0, result.stderr)
            plan = json.loads(result.stdout)
            self.assertEqual(sorted(row["service"] for row in plan["matrix"]), expected)
            self.assertEqual(plan["validation_matrix"][0]["ops_services"], expected)

    def test_host_checks_keep_complete_validation_and_publish_only_image_consumers(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            self.repo = Path(temp)
            self.image_source(self.repo)
            web_recipe = self.repo / "services/yueops-web/Dockerfile"
            web_recipe.write_text("FROM scratch\nCOPY web/ /web/\n")
            host = "scripts/relay-forwarding-witness.py"
            test = "tests/test_relay_agent_single_target.py"
            skill = ".agents/skills/yueops-telegram/SKILL.md"
            for name in (host, test, skill):
                path = self.repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("old\n")
            self.base = self._commit(self.repo, "separate web inputs")
            for name in (host, test, skill, "telegram-bot/yue/handlers/start.py"):
                (self.repo / name).write_text("new\n")
            self._commit(self.repo, "change shared bot code with host checks")
            paths = scope.changed_paths(self.repo, self.base)
            self.assertEqual(scope.affected_services(paths), ["yue-bot"])
            template = json.loads(self.planner("yueops").stdout)
            all_services = ["checkin-api", "yue-bot", "yueops-web"]
            for plan in (template, dict(template, matrix=[], has_builds=False)):
                result, selected, _ = scope.filter_plan(plan, paths, "yueops", source=self.repo, base=self.base)
                self.assertEqual([row["service"] for row in selected], ["checkin-api", "yue-bot"])
                self.assertEqual(result["validation_matrix"][0]["ops_services"], all_services)
                self.assertEqual({row["service"] for row in result["matrix"]},
                                 {"checkin-api", "yue-bot"} if plan["matrix"] else set())

            for unknown in ("other/new-witness.py", "tests/test_new_witness.py", "yueops/common.py"):
                _, selected, _ = scope.filter_plan(template, paths + [unknown], "yueops",
                                                   source=self.repo, base=self.base)
                self.assertEqual([row["service"] for row in selected], all_services)
            for host_prefixed in ("scripts/new-witness.py", "migrations/panel/00195_idx.sql"):
                res_hp, sel_hp, _ = scope.filter_plan(template, paths + [host_prefixed], "yueops",
                                                      source=self.repo, base=self.base)
                self.assertEqual([row["service"] for row in sel_hp], ["checkin-api", "yue-bot"])
                self.assertEqual(res_hp["validation_matrix"][0]["ops_services"], all_services)
            for base in (None, "0" * 40):
                _, selected, _ = scope.filter_plan(template, paths, "yueops", source=self.repo, base=base)
                self.assertEqual([row["service"] for row in selected], all_services)

            with web_recipe.open("a") as recipe:
                recipe.write(f"COPY {host} /witness.py\n")
            self.base = self._commit(self.repo, "web now consumes the host script")
            (self.repo / host).write_text("changed again\n")
            (self.repo / "telegram-bot/yue/handlers/start.py").write_text("changed again\n")
            self._commit(self.repo, "update web input and bot code")
            result = self.planner("yueops", scope.changed_paths(self.repo, self.base))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(sorted(row["service"] for row in json.loads(result.stdout)["matrix"]), all_services)

    def test_reviewed_regressions_keep_raw_owners_and_full_source_validation(self) -> None:
        # Local release callers load the raw path selector and verify sibling fingerprints separately.
        raw = runpy.run_path(str(SCRIPT))
        owners = raw["affected_services"]
        all_services = ["checkin-api", "yue-bot", "yueops-web"]
        checkin = "services/checkin-api/Dockerfile"
        cases = (
            (checkin, "tests/test_checkin_dockerfile_copies_modules.py", "checkin-api"),
            (checkin, "tests/fixtures/r4-import/workspace-grok-worker.json", "checkin-api"),
            (checkin, "tests/fixtures/r4-import/workspace-grok-worker.tar.gz", "checkin-api"),
            (checkin, "tests/test_r4_import_workspace_guards.py", "checkin-api"),
            ("telegram-bot/yue/adapters/tg_group.py", "tests/test_yuebao_group_qa_20261010.py", "yue-bot"),
        )
        for source, test, owner in cases:
            with self.subTest(owner=owner, test=test), tempfile.TemporaryDirectory() as temp:
                self.repo = Path(temp)
                self.image_source(self.repo)
                for service, directory in (("checkin-api", "checkin-api"), ("yueops-web", "web")):
                    recipe = self.repo / "services" / service / "Dockerfile"
                    recipe.write_text(f"FROM scratch\nCOPY {directory}/ /app/\n")
                for name in (source, test):
                    path = self.repo / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                self.base = self._commit(self.repo, "separate service inputs")
                for name in (source, test):
                    with (self.repo / name).open("a") as handle:
                        handle.write("# changed\n")
                self._commit(self.repo, "change service and its regression")
                paths = scope.changed_paths(self.repo, self.base)
                self.assertCountEqual(paths, [source, test])
                self.assertEqual(owners(paths), [owner])
                result = self.planner("yueops", paths)
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = json.loads(result.stdout)
                self.assertEqual([row["service"] for row in plan["matrix"]], [owner])
                self.assertEqual(plan["validation_matrix"][0]["ops_services"], all_services)
                self.assertNotIn("ops_service", plan["validation_matrix"][0])

                self.assertEqual(owners([test]), [])
                template = json.loads(self.planner("yueops").stdout)
                # Even if paths lists only [test], required_image_consumers detects that
                # `source` changed in Git for `owner` while leaving unchanged siblings pruned.
                git_owner_plan, git_owner_sel, _ = scope.filter_plan(
                    template, [test], "yueops", source=self.repo, base=self.base
                )
                self.assertEqual([row["service"] for row in git_owner_sel], [owner])
                self.assertEqual(git_owner_plan["validation_matrix"][0]["ops_services"], all_services)
                for changed, base in (([test], None), (paths, None)):
                    _, selected, _ = scope.filter_plan(template, changed, "yueops", source=self.repo, base=base)
                    self.assertEqual([row["service"] for row in selected], all_services)
                # When a commit touches ONLY [test] with unchanged Docker build inputs, 0 images build.
                test_only_base = self._commit(self.repo, "baseline before test-only edit") if False else subprocess.check_output(
                    ["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True
                ).strip()
                with (self.repo / test).open("a") as handle:
                    handle.write("# test-only\n")
                self._commit(self.repo, "test-only edit")
                only_test_plan, only_test_sel, _ = scope.filter_plan(
                    template, [test], "yueops", source=self.repo, base=test_only_base
                )
                self.assertEqual(only_test_sel, [])
                self.assertEqual(only_test_plan["matrix"], [])
                self.assertFalse(only_test_plan["has_builds"])
                self.assertIs(only_test_plan.get("ops_non_runtime_only"), True)
                self.assertEqual(only_test_plan["validation_matrix"][0]["ops_services"], all_services)
                for extra in (test + ".bak", "tests/test_other.py", "yueops/common.py", ""):
                    self.assertEqual(owners(paths + [extra]), all_services)
                for alias in (" " + test, test + " ", "./" + test, test.replace("/", "\\")):
                    with self.subTest(alias=alias):
                        self.assertEqual(owners([source, alias]), all_services)
                with self.assertRaises(raw["ScopeError"]):
                    owners([test, "tests/test_other.py", "../outside"])

    def test_missing_or_unknown_fingerprints_keep_their_images(self) -> None:
        raw = self.planner("yueops").stdout
        paths = ["web/app.py"]
        all_ops = {"yue-bot", "yueops-web", "checkin-api"}
        for source, base in ((None, None), (self.repo, "0" * 40)):
            plan, _, _ = scope.filter_plan(json.loads(raw), paths, "yueops", source=source, base=base)
            self.assertEqual({row["service"] for row in plan["matrix"]}, all_ops)
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            base = self.image_source(repo)
            (repo / "services/yue-bot/Dockerfile").write_text("FROM unpinned:latest\nCOPY . /all\n")
            self._commit(repo, "unknown bot inputs")
            plan, _, _ = scope.filter_plan(json.loads(raw), paths, "yueops", source=repo, base=base)
            self.assertEqual({row["service"] for row in plan["matrix"]}, {"yue-bot", "yueops-web"})

    def test_group_dispatch_and_multi_owned_paths(self) -> None:
        both = self.planner("all", paths=["telegram-bot/README.md", "frontend/src/app.tsx"])
        self.assertEqual(both.returncode, 0, both.stderr)
        plan = json.loads(both.stdout)
        self.assertEqual(
            [row["service"] for row in plan["matrix"]],
            ["yue-node", "yueops-web", "yue-bot", "yueboard"],
        )
        ops = [row for row in plan["validation_matrix"] if row["validation"] == "yueops"]
        self.assertEqual(ops[0]["ops_services"], ["yue-bot", "yueops-web"])
        self.assertNotIn("ops_service", ops[0])

    def test_host_admission_scope_preserves_web_and_host_validation(self) -> None:
        tests = ["tests/test_cn_admission_install_20261112.py", "tests/test_cn_admission_recovery.py"]
        changed = [
            "docs/runbook/cn-admission.md", "scripts/cn-admission.py", "scripts/deploy-cn-admission.py",
            "scripts/lib/cn_admission.py", "scripts/lib/cn_admission_recovery.py", *tests,
        ]
        group = self.planner("yueops", changed)
        self.assertEqual(group.returncode, 0, group.stderr)
        plan = json.loads(group.stdout)
        self.assertEqual([row["service"] for row in plan["matrix"]], ["yueops-web"])
        self.assertEqual(plan["validation_matrix"][0]["ops_services"], ["yueops-web"])
        self.assertEqual(scope.owned_modules("yueops-web", modules=tests), tests)
        self.assertEqual(
            scope.affected_services(changed + ["docs/runbook/future.md"]),
            ["yueops-web"],
        )
        self.assertEqual(
            scope.affected_services(changed + ["scripts/lib/cn_admission_future.py"]),
            ["yueops-web"],
        )
        host_plus_web = json.loads(
            self.planner("yueops", changed + ["scripts/lib/cn_admission_future.py"]).stdout
        )
        self.assertEqual([row["service"] for row in host_plus_web["matrix"]], ["yueops-web"])
        self.assertEqual(
            host_plus_web["validation_matrix"][0]["ops_services"],
            ["checkin-api", "yue-bot", "yueops-web"],
        )
        for other in (
            "tests/test_cn_admission_future.py",
            "yueops/node_labels.py",
        ):
            with self.subTest(other=other):
                self.assertEqual(
                    set(scope.affected_services(changed + [other])),
                    {"yue-bot", "checkin-api", "yueops-web"},
                )

    def test_console_knowledge_gap_validation_only_builds_web(self) -> None:
        browser = "qa/tests/console-knowledge-gap.spec.ts"
        frontend = "tests/test_literal_classes_frontend_20261126.py"
        for changed in ([browser], [frontend], [browser, frontend, "frontend/src/App.tsx"]):
            with self.subTest(changed=changed):
                result = self.planner("yueops", changed)
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = json.loads(result.stdout)
                self.assertEqual([row["service"] for row in plan["matrix"]], ["yueops-web"])
                self.assertEqual(plan["validation_matrix"][0]["ops_services"], ["yueops-web"])
        self.assertEqual(scope.owned_modules("yueops-web", modules=[frontend]), [frontend])
        for unknown in ("qa/tests/future.spec.ts", "tests/test_literal_classes_future.py"):
            with self.subTest(unknown=unknown):
                self.assertCountEqual(scope.affected_services([frontend, unknown]),
                                      ["yueops-web", "yue-bot", "checkin-api"])

    def test_alembic_and_service_owned_tests_scope_to_owning_service(self) -> None:
        cases = (
            (["alembic/versions/0026_test.py"], ["yueops-web"]),
            (["alembic.ini"], ["yueops-web"]),
            (["alembic.ini", "alembic/env.py", "tests/test_web_alembic.py"], ["yueops-web"]),
            (["checkin-api/ck_auth.py", "tests/test_checkin_auth.py"], ["checkin-api"]),
            (["tests/test_ticket_worker_retry.py"], ["checkin-api"]),
            (["telegram-bot/yue/service/yue_quiz.py", "tests/test_bot_quiz.py"], ["yue-bot"]),
            (["tests/test_miniapp_invite.py"], ["yue-bot"]),
            (["tests/test_frontend_login.py"], ["yueops-web"]),
        )
        for paths, expected in cases:
            with self.subTest(paths=paths):
                self.assertEqual(scope.affected_services(paths), expected)
                result = self.planner("yueops", paths)
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = json.loads(result.stdout)
                self.assertEqual(sorted(row["service"] for row in plan["matrix"]), expected)
                self.assertEqual(plan["validation_matrix"][0]["ops_services"], expected)

        host_batch = [
            "scripts/deploy-yueops-digests.sh",
            "scripts/fleet-lifecycle-ops.py",
            "scripts/lib/fleet_lifecycle.py",
            "scripts/relay-sni-drift-audit.sh",
            "tests/test_fleet_lifecycle_20261215.py",
            "tests/test_yueops_speed_upgrades_20261215.py",
        ]
        self.assertEqual(
            scope.affected_services(["web/app.py", *host_batch]),
            ["yueops-web"],
        )
        host_plan = json.loads(self.planner("yueops", ["web/app.py", *host_batch]).stdout)
        self.assertEqual([row["service"] for row in host_plan["matrix"]], ["yueops-web"])
        self.assertEqual(
            host_plan["validation_matrix"][0]["ops_services"],
            ["checkin-api", "yue-bot", "yueops-web"],
        )

    def test_unknown_and_shared_paths_keep_every_ops_service(self) -> None:
        cases = [
            ["yueops/runtime.py"],
            ["unknown-dir/foo.sh"],
            ["alembic_extra/versions/x.py"],
            ["telegram-bot/README.md", "unknown-dir/foo.sh"],
            ["telegram-bot-extra/x.py"],
            ["services/yue-bot-extra/app.py"],
            ["tests/test_checkin_not_py.txt"],
            [],
        ]
        for paths in cases:
            with self.subTest(paths=paths):
                result = self.planner("all", paths=paths)
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = json.loads(result.stdout)
                ops_names = [row["service"] for row in plan["matrix"] if row["validation"] == "yueops"]
                self.assertEqual(ops_names, ["yueops-web", "checkin-api", "yue-bot"])
                ops = [row for row in plan["validation_matrix"] if row["validation"] == "yueops"]
                self.assertEqual(len(ops), 1)
                self.assertEqual(ops[0]["ops_services"], ["checkin-api", "yue-bot", "yueops-web"])
                self.assertNotIn("ops_service", ops[0])

    def test_host_and_validation_prefixes_decouple_images_while_keeping_full_validation(self) -> None:
        manifest = scope.load_manifest()
        self.assertEqual(
            manifest["host_and_validation_prefixes"],
            ["scripts/", "migrations/panel/"],
        )
        all_services = ["checkin-api", "yue-bot", "yueops-web"]
        previous = {
            "yueops-web": _digest(2),
            "checkin-api": _digest(3),
            "yue-bot": _digest(4),
        }
        # 1) Pure host-script or panel-migration wave builds 0 Docker images, runs full validation,
        #    and carries forward all 3 unchanged service digests.
        for host_only in (
            ["scripts/yueops-ddns.sh"],
            ["migrations/panel/00195_panel_idx.sql"],
            ["docs/runbook/twp0-watch.md", "scripts/yueops-ddns.sh"],
        ):
            with self.subTest(host_only=host_only):
                self.assertEqual(scope._path_scope(host_only, manifest), ([], True))
                self.assertEqual(scope.affected_services(host_only), [])
                res = self.planner("yueops", paths=host_only)
                self.assertEqual(res.returncode, 0, res.stderr)
                plan = json.loads(res.stdout)
                self.assertEqual(plan["matrix"], [])
                self.assertFalse(plan["has_builds"])
                self.assertIs(plan.get("ops_non_runtime_only"), True)
                self.assertEqual(len(plan["validation_matrix"]), 1)
                self.assertEqual(plan["validation_matrix"][0]["ops_services"], all_services)
                self.assertEqual(scope.image_digests(previous, plan, {}), previous)

        # 2) Explicit owned / shared_groups / non_runtime entries under scripts/ take precedence
        #    BEFORE host_and_validation_prefixes.
        self.assertEqual(scope._path_scope(["scripts/kb-embed-batch.py"], manifest), (["yue-bot"], False))
        self.assertEqual(
            scope._path_scope(["scripts/ai-eval-regression.py"], manifest),
            (["checkin-api", "yue-bot"], False),
        )
        self.assertEqual(
            scope._path_scope(["telegram-bot/yue/gambling/rng.py"], manifest),
            (["checkin-api", "yue-bot"], False),
        )
        self.assertEqual(scope._path_scope(["scripts/cn-admission.py"], manifest), (["yueops-web"], False))
        self.assertEqual(scope._path_scope(["scripts/ONEOFF-ARCHIVE-INDEX.json"], manifest), ([], False))

        # 3) Mixed yueops-web + host script + docs wave builds ONLY yueops-web with full validation.
        ddns_web_wave = [
            "docs/runbook/twp0-watch.md",
            "scripts/yueops-ddns.sh",
            "tests/test_web_tcs_lease_selfheal_20261226.py",
            "web/api/metrics_ingest.py",
        ]
        self.assertEqual(scope._path_scope(ddns_web_wave, manifest), (["yueops-web"], True))
        web_res = self.planner("yueops", paths=ddns_web_wave)
        self.assertEqual(web_res.returncode, 0, web_res.stderr)
        web_plan = json.loads(web_res.stdout)
        self.assertEqual([row["service"] for row in web_plan["matrix"]], ["yueops-web"])
        self.assertTrue(web_plan["has_builds"])
        self.assertNotIn("ops_non_runtime_only", web_plan)
        self.assertEqual(web_plan["validation_matrix"][0]["ops_services"], all_services)

        # 4) Manifest validation rejects overlapping or service-shadowed host_and_validation_prefixes.
        with tempfile.TemporaryDirectory() as temporary:
            document = Path(temporary) / "ops-service-scope.json"
            for bad_prefix, pattern in (
                (["scripts/", "scripts/sub/"], "overlap"),
                (["docs/sub/"], "non-runtime"),
                (["web/scripts/"], "service input"),
                (["yueops/scripts/"], "service input"),
            ):
                bad = json.loads(MANIFEST.read_text(encoding="utf-8"))
                bad["host_and_validation_prefixes"] = bad_prefix
                document.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaisesRegex(scope.ScopeError, pattern):
                    scope.load_manifest(document, SERVICES)

    def test_non_runtime_prefixes_skip_full_validation(self) -> None:
        manifest = scope.load_manifest()
        self.assertEqual(
            manifest["non_runtime_prefixes"],
            [
                "docs/",
                ".agents/",
                "README.md",
                "AGENTS.md",
                "scripts/ONEOFF-ARCHIVE-INDEX.json",
            ],
        )
        self.assertNotIn(".grok/", manifest["non_runtime_prefixes"])
        self.assertNotIn("docs/runbook/cn-admission.md", manifest["owned"]["yueops-web"])
        for removed in (
            ".agents/skills/yueops-telegram/SKILL.md",
            "scripts/ONEOFF-ARCHIVE-INDEX.json",
        ):
            self.assertNotIn(removed, manifest["host_and_validation_files"])
        only = [
            ["docs/README.md"],
            ["docs/runbook/future.md"],
            ["docs/runbook/cn-admission.md"],
            [".agents/skills/yueops-telegram/SKILL.md"],
            ["README.md"],
            ["AGENTS.md"],
            ["scripts/ONEOFF-ARCHIVE-INDEX.json"],
            [
                "docs/a.md",
                "docs/runbook/cn-admission.md",
                ".agents/skills/yueops-ai-support/SKILL.md",
                "README.md",
                "AGENTS.md",
                "scripts/ONEOFF-ARCHIVE-INDEX.json",
            ],
        ]
        for paths in only:
            with self.subTest(paths=paths):
                self.assertEqual(scope._path_scope(paths, manifest), ([], False))
                self.assertEqual(scope.affected_services(paths), [])
                result = self.planner("all", paths=paths)
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = json.loads(result.stdout)
                ops_names = [row["service"] for row in plan["matrix"] if row["validation"] == "yueops"]
                self.assertEqual(ops_names, [])
                ops = [row for row in plan["validation_matrix"] if row["validation"] == "yueops"]
                self.assertEqual(ops, [])
                self.assertIs(plan.get("ops_non_runtime_only"), True)
                self.assertEqual(plan.get("ops_source_ref"), "master")

        mixed = self.planner("all", paths=["telegram-bot/README.md", "docs/README.md"])
        self.assertEqual(mixed.returncode, 0, mixed.stderr)
        mixed_plan = json.loads(mixed.stdout)
        ops_names = [row["service"] for row in mixed_plan["matrix"] if row["validation"] == "yueops"]
        self.assertEqual(ops_names, ["yue-bot"])
        ops = [row for row in mixed_plan["validation_matrix"] if row["validation"] == "yueops"]
        self.assertEqual(ops[0]["ops_services"], ["yue-bot"])
        self.assertEqual(
            scope.affected_services(["docs/runbook/cn-admission.md", "README.md"]),
            [],
        )
        owned_wins = json.loads(json.dumps(manifest))
        owned_wins["non_runtime_prefixes"].append("web/docs/")
        self.assertEqual(
            scope.affected_services(["web/docs/guide.md", "README.md"], owned_wins),
            ["yueops-web"],
        )

        with tempfile.TemporaryDirectory() as temporary:
            document = Path(temporary) / "ops-service-scope.json"
            overlap = json.loads(MANIFEST.read_text(encoding="utf-8"))
            overlap["non_runtime_prefixes"].append("scripts/relay-forwarding-witness.py")
            document.write_text(json.dumps(overlap), encoding="utf-8")
            with self.assertRaisesRegex(scope.ScopeError, "non-runtime"):
                scope.load_manifest(document, SERVICES)

    def test_path_edges_and_explicit_dispatch_are_not_filtered(self) -> None:
        dotted = self.planner("all", paths=["./telegram-bot/README.md"])
        self.assertEqual([row["service"] for row in json.loads(dotted.stdout)["matrix"] if row["validation"] == "yueops"], ["yue-bot"])
        bare = self.planner("all", paths=["telegram-bot"])
        self.assertEqual([row["service"] for row in json.loads(bare.stdout)["matrix"] if row["validation"] == "yueops"], ["yue-bot"])
        windows = self.planner("all", paths=["telegram-bot\\README.md"])
        self.assertEqual([row["service"] for row in json.loads(windows.stdout)["matrix"] if row["validation"] == "yueops"], ["yue-bot"])
        with self.assertRaises(scope.ScopeError):
            scope.affected_services(["/telegram-bot/README.md"])
        with self.assertRaises(scope.ScopeError):
            scope.affected_services(["telegram-bot/../frontend/x"])

        plain = self.planner("checkin-api")
        filtered = self.planner("checkin-api", paths=["telegram-bot/README.md"])
        self.assertEqual(filtered.returncode, 0, filtered.stderr)
        self.assertEqual(filtered.stdout, plain.stdout)
        self.assertNotIn("ops_service", filtered.stdout)
        full = json.loads(self.planner("all").stdout)
        kept, selection, stamped = scope.filter_plan(full, ["telegram-bot/README.md"], "checkin-api")
        self.assertFalse(stamped)
        self.assertEqual(kept, full)
        self.assertEqual([row["service"] for row in selection], ["checkin-api", "yue-bot", "yueops-web"])

    def test_shared_telegram_bot_closures_and_single_service_refusal(self) -> None:
        manifest_cases = (
            (["telegram-bot/yue/miniapp/src/App.tsx"], ["yue-bot"]),
            (["telegram-bot/yue/handlers/start.py"], ["yue-bot"]),
            (["telegram-bot/yue/lottery/draw.py"], ["yue-bot"]),
            (["telegram-bot/yue/gambling/roulette.py"], ["yue-bot"]),
            (["telegram-bot/yue/service/yue_quiz.py"], ["yue-bot"]),
            (["scripts/kb-embed-batch.py"], ["yue-bot"]),
            (["web/api/main.py"], ["yueops-web"]),
            (["checkin-api/main.py"], ["checkin-api"]),
            (["telegram-bot/yue/support_core/engine.py"], ["checkin-api", "yue-bot"]),
            (["telegram-bot/yue/ticketing/router.py"], ["checkin-api", "yue-bot"]),
            (["telegram-bot/yue/ai_gateway/client.py"], ["checkin-api", "yue-bot"]),
            (["telegram-bot/yue/service/checkin_claim.py"], ["checkin-api", "yue-bot"]),
            (["telegram-bot/yue/adapters/ticketing.py"], ["checkin-api", "yue-bot"]),
            (["telegram-bot/yue/gambling/battle_pass.py"], ["checkin-api", "yue-bot"]),
            (["telegram-bot/yue/yue_ledger.py"], ["checkin-api", "yue-bot"]),
            (["scripts/ai-eval-regression.py"], ["checkin-api", "yue-bot"]),
            (["packages/yue-web-kit/src/index.ts"], ["yue-bot", "yueops-web"]),
            (["telegram-bot/yue/runtime_config/publish.py"], ["checkin-api", "yue-bot", "yueops-web"]),
            (["telegram-bot/yue/pyproject.toml"], ["checkin-api", "yue-bot", "yueops-web"]),
        )
        for paths, expected in manifest_cases:
            with self.subTest(paths=paths):
                self.assertEqual(scope.affected_services(paths), expected)

        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            recipes = {
                "yue-bot": [
                    "packages/yue-web-kit/",
                    "telegram-bot/yue/",
                    "scripts/kb-embed-batch.py",
                    "scripts/ai-eval-regression.py",
                ],
                "checkin-api": [
                    "telegram-bot/yue/pyproject.toml",
                    "telegram-bot/yue/runtime_config/",
                    "telegram-bot/yue/support_core/",
                    "telegram-bot/yue/ticketing/",
                    "telegram-bot/yue/service/checkin_claim.py",
                    "checkin-api/",
                    "scripts/ai-eval-regression.py",
                ],
                "yueops-web": [
                    "packages/yue-web-kit/",
                    "telegram-bot/yue/pyproject.toml",
                    "telegram-bot/yue/runtime_config/",
                    "web/",
                ],
            }
            for service, sources in recipes.items():
                recipe = repo / "services" / service / "Dockerfile"
                recipe.parent.mkdir(parents=True, exist_ok=True)
                recipe.write_text("FROM scratch\n" + "".join(f"COPY {src} /app/{src}\n" for src in sources))
            seeded = (
                "packages/yue-web-kit/index.ts",
                "telegram-bot/yue/pyproject.toml",
                "telegram-bot/yue/runtime_config/publish.py",
                "telegram-bot/yue/support_core/engine.py",
                "telegram-bot/yue/ticketing/router.py",
                "telegram-bot/yue/service/checkin_claim.py",
                "telegram-bot/yue/miniapp/App.tsx",
                "checkin-api/main.py",
                "web/app.py",
                "scripts/kb-embed-batch.py",
                "scripts/ai-eval-regression.py",
            )
            for rel in seeded:
                target = repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("v1\n", encoding="utf-8")
            base = self._commit(repo, "seed realistic ops docker closures")

            # 1) Pure yue-bot edit permits single-service yue-bot dispatch, refuses checkin-api/yueops-web.
            (repo / "telegram-bot/yue/miniapp/App.tsx").write_text("v2\n", encoding="utf-8")
            head_bot = self._commit(repo, "pure miniapp edit")
            self.repo, self.base = repo, base
            bot_paths = scope.changed_paths(repo, base)
            allowed_bot = self.planner("yue-bot", paths=bot_paths)
            self.assertEqual(allowed_bot.returncode, 0, allowed_bot.stderr)
            self.assertEqual([row["service"] for row in json.loads(allowed_bot.stdout)["matrix"]], ["yue-bot"])
            refused_checkin = self.planner("checkin-api", paths=bot_paths)
            self.assertNotEqual(refused_checkin.returncode, 0)
            self.assertIn("yue-bot", refused_checkin.stderr)
            self.assertIn("yueops", refused_checkin.stderr)

            # 2) Pure yueops-web edit permits single-service yueops-web dispatch, refuses yue-bot.
            base = head_bot
            (repo / "web/app.py").write_text("v2\n", encoding="utf-8")
            head_web = self._commit(repo, "pure web edit")
            self.base = base
            web_paths = scope.changed_paths(repo, base)
            allowed_web = self.planner("yueops-web", paths=web_paths)
            self.assertEqual(allowed_web.returncode, 0, allowed_web.stderr)
            self.assertEqual([row["service"] for row in json.loads(allowed_web.stdout)["matrix"]], ["yueops-web"])
            refused_bot_on_web = self.planner("yue-bot", paths=web_paths)
            self.assertNotEqual(refused_bot_on_web.returncode, 0)
            self.assertIn("yueops-web", refused_bot_on_web.stderr)

            # 3) Shared support_core/ or ticketing/ edit refuses single-service yue-bot AND checkin-api,
            #    while group yueops selects exactly checkin-api + yue-bot (omitting yueops-web).
            for shared_rel in ("telegram-bot/yue/support_core/engine.py", "telegram-bot/yue/ticketing/router.py"):
                with self.subTest(shared_rel=shared_rel):
                    base = head_web
                    (repo / shared_rel).write_text(f"updated {shared_rel}\n", encoding="utf-8")
                    head_web = self._commit(repo, f"edit {shared_rel}")
                    self.base = base
                    changed = scope.changed_paths(repo, base)
                    for single, sibling in (("yue-bot", "checkin-api"), ("checkin-api", "yue-bot")):
                        refused = self.planner(single, paths=changed)
                        self.assertNotEqual(refused.returncode, 0)
                        self.assertIn(sibling, refused.stderr)
                        self.assertIn("dispatch 'yueops' instead", refused.stderr)
                    group = self.planner("yueops", paths=changed)
                    self.assertEqual(group.returncode, 0, group.stderr)
                    self.assertEqual(
                        sorted(row["service"] for row in json.loads(group.stdout)["matrix"]),
                        ["checkin-api", "yue-bot"],
                    )

            # 4) 3-way shared runtime_config/ edit refuses single-service yue-bot naming both siblings.
            base = head_web
            (repo / "telegram-bot/yue/runtime_config/publish.py").write_text("v2\n", encoding="utf-8")
            self._commit(repo, "edit 3-way runtime_config")
            self.base = base
            changed_all = scope.changed_paths(repo, base)
            refused_all = self.planner("yue-bot", paths=changed_all)
            self.assertNotEqual(refused_all.returncode, 0)
            self.assertIn("checkin-api, yueops-web", refused_all.stderr)

        with tempfile.TemporaryDirectory() as temporary:
            document = Path(temporary) / "ops-service-scope.json"
            disjoint = json.loads(MANIFEST.read_text(encoding="utf-8"))
            disjoint["shared_groups"].append({
                "services": ["checkin-api", "yue-bot"],
                "prefixes": ["web/shared/"],
            })
            document.write_text(json.dumps(disjoint), encoding="utf-8")
            with self.assertRaisesRegex(scope.ScopeError, "shared overlaps owned"):
                scope.load_manifest(document, SERVICES)
            dup_shared = json.loads(MANIFEST.read_text(encoding="utf-8"))
            dup_shared["shared"].append("telegram-bot/yue/support_core/")
            document.write_text(json.dumps(dup_shared), encoding="utf-8")
            with self.assertRaisesRegex(scope.ScopeError, "overlap"):
                scope.load_manifest(document, SERVICES)

    def test_red_yue_bot_verdict_blocks_only_yue_bot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, status in (
                ("yue-bot", "failed"),
                ("yueops-web", "passed"),
                ("checkin-api", "passed"),
            ):
                (root / f"{name}.json").write_text(
                    json.dumps({"service": name, "status": status}) + "\n",
                    encoding="utf-8",
                )
            loaded = scope.load_verdicts(root)
            verdicts = {name: item["status"] for name, item in loaded.items()}
            with self.assertRaises(scope.PromotionRefused):
                scope.assert_promotable("yue-bot", verdicts)
            scope.assert_promotable("yueops-web", verdicts)
            scope.assert_promotable("checkin-api", verdicts)
            refused = _run_scope(["assert-promotable", "--service", "yue-bot", "--verdicts", str(root)])
            self.assertEqual(refused.returncode, 1)
            self.assertEqual(refused.stdout, "")
            allowed = _run_scope(["assert-promotable", "--service", "yueops-web", "--verdicts", str(root)])
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            (root / "yue-bot.json").unlink()
            with self.assertRaises(scope.PromotionRefused):
                scope.assert_promotable("yue-bot", {name: item["status"] for name, item in scope.load_verdicts(root).items()})
            scope.assert_promotable(
                "checkin-api",
                {name: item["status"] for name, item in scope.load_verdicts(root).items()},
            )
            missing = _run_scope(["assert-promotable", "--service", "yue-bot", "--verdicts", str(root)])
            self.assertEqual(missing.returncode, 1)
            sibling = _run_scope(["assert-promotable", "--service", "checkin-api", "--verdicts", str(root)])
            self.assertEqual(sibling.returncode, 0, sibling.stderr)

    def test_verdict_files_fail_closed(self) -> None:
        with self.assertRaises(scope.ScopeError):
            scope.service_verdicts({"not-a-service": "passed"})
        with self.assertRaises(scope.ScopeError):
            scope.service_verdicts({"yue-bot": "skipped"})
        parsed = scope.service_verdicts({"yue-bot": "passed"})
        self.assertNotIn("checkin-api", parsed)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for outcome, status in (
                ("success", "passed"),
                ("failure", "failed"),
                ("cancelled", "failed"),
                ("skipped", "failed"),
            ):
                path = root / "yue-bot.json"
                written = _run_scope([
                    "write-verdict", "--service", "yue-bot", "--outcome", outcome, "--output", str(path),
                ])
                self.assertEqual(written.returncode, 0, written.stderr)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], status)
            with self.assertRaises(scope.ScopeError):
                scope.write_verdict("yue-bot", "success", root / "other.json")
            nested = root / "nested"
            nested.mkdir()
            (nested / "yue-bot.json").write_text(json.dumps({"service": "yue-bot", "status": "passed"}), encoding="utf-8")
            with self.assertRaises(scope.ScopeError):
                scope.load_verdicts(root, "yue-bot")
            (nested / "yue-bot.json").unlink()
            (root / "yue-bot.json").write_text("{", encoding="utf-8")
            with self.assertRaises(scope.ScopeError):
                scope.load_verdicts(root)
            (root / "yue-bot.json").write_text(
                json.dumps({"service": "checkin-api", "status": "passed"}),
                encoding="utf-8",
            )
            with self.assertRaises(scope.ScopeError):
                scope.load_verdicts(root)
            (root / "notes.json").write_text("{", encoding="utf-8")
            (root / "yue-bot.json").write_text(
                json.dumps({"service": "yue-bot", "status": "passed"}),
                encoding="utf-8",
            )
            with self.assertRaises(scope.ScopeError):
                scope.load_verdicts(root)

    def test_owned_modules_and_shell_selection(self) -> None:
        self.assertNotIn("shell=True", SCRIPT.read_text(encoding="utf-8"))
        shell_text = SHELL.read_text(encoding="utf-8")
        self.assertNotIn("<(", shell_text)
        self.assertNotIn(">(", shell_text)
        self.assertNotIn("mapfile", shell_text)
        mutated = shell_text.replace('done <"$tmp"', 'done < <(cat "$tmp")')
        with self.assertRaises(AssertionError):
            self.assertNotIn("<(", mutated)

        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            tests = source / "tests"
            tests.mkdir()
            for name in (
                "test_bot_one.py",
                "test_miniapp_one.py",
                "test_web_one.py",
                "test_checkin_one.py",
                "test_unrelated.py",
            ):
                (tests / name).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            (tests / "test_bot_bad name.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            with self.assertRaisesRegex(scope.ScopeError, "refused"):
                scope.owned_modules("yue-bot", source=source)
            (tests / "test_bot_bad name.py").unlink()
            modules = scope.owned_modules("yue-bot", source=source)
            self.assertEqual(modules, ["tests/test_bot_one.py", "tests/test_miniapp_one.py"])
            with self.assertRaisesRegex(scope.ScopeError, "empty"):
                scope.owned_modules("yue-bot", modules=["tests/test_web_one.py"])
            custom = json.loads(MANIFEST.read_text(encoding="utf-8"))
            custom["tests"]["yueops-web"] = ["tests/test_"]
            with self.assertRaisesRegex(scope.ScopeError, "two services"):
                scope.owned_modules("yue-bot", modules=["tests/test_bot_x.py"], manifest=custom)

            fake_bin = source / ".venv" / "bin"
            fake_bin.mkdir(parents=True)
            fake = fake_bin / "python"
            fake.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" >> \"$RECORD\"\nexit 0\n", encoding="utf-8")
            fake.chmod(0o755)
            record = source / "record"
            env = os.environ.copy()
            env.update(SERVICE="yue-bot", OPS_SOURCE=str(source), RECORD=str(record))
            ran = subprocess.run(["bash", str(SHELL)], cwd=source, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            recorded = record.read_text(encoding="utf-8").splitlines()
            self.assertEqual(recorded, ["-m", "pytest", "tests/test_bot_one.py", "tests/test_miniapp_one.py"])
            unset = os.environ.copy()
            unset.pop("SERVICE", None)
            unset["OPS_SOURCE"] = str(source)
            missing = subprocess.run(["bash", str(SHELL)], cwd=source, env=unset, capture_output=True, text=True, check=False)
            self.assertNotEqual(missing.returncode, 0)

            only_web = source / "only-web"
            (only_web / "tests").mkdir(parents=True)
            (only_web / "tests" / "test_web_one.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            empty_env = os.environ.copy()
            empty_env.update(SERVICE="yue-bot", OPS_SOURCE=str(only_web), RECORD=str(source / "unused"))
            empty = subprocess.run(["bash", str(SHELL)], cwd=only_web, env=empty_env, capture_output=True, text=True, check=False)
            self.assertNotEqual(empty.returncode, 0)
            self.assertIn("empty", empty.stderr)

    def test_changed_paths_uses_migration_base(self) -> None:
        self.assertIn('"cat-file"', SCRIPT.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            init = subprocess.run(["git", "init", "-b", "master"], cwd=repo, capture_output=True, text=True, check=False)
            if init.returncode != 0:
                subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
                subprocess.run(["git", "checkout", "-b", "master"], cwd=repo, check=True, capture_output=True)
            target = repo / "telegram-bot" / "yue"
            target.mkdir(parents=True)
            (target / "handlers.py").write_text("one\n", encoding="utf-8")
            (repo / "yueops").mkdir()
            (repo / "yueops" / "a.py").write_text("shared\n", encoding="utf-8")
            base = self._commit(repo, "base")
            (target / "handlers.py").write_text("two\n", encoding="utf-8")
            subprocess.run(["git", "mv", "yueops/a.py", "frontend-not-yet"], cwd=repo, check=False, capture_output=True)
            renamed = repo / "frontend"
            renamed.mkdir()
            if (repo / "yueops" / "a.py").exists():
                (repo / "yueops" / "a.py").rename(renamed / "a.py")
            else:
                (renamed / "a.py").write_text("shared\n", encoding="utf-8")
            self._commit(repo, "change")
            paths = scope.changed_paths(repo, base)
            self.assertIn("telegram-bot/yue/handlers.py", paths)
            self.assertTrue(any(path.startswith("frontend/") or path.startswith("yueops/") for path in paths))
            listed = _run_scope(["changed-paths", "--source", str(repo), "--base", base])
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertEqual(listed.stdout.splitlines(), paths)
            missing = _run_scope(["changed-paths", "--source", str(repo), "--base", "a" * 40])
            self.assertEqual(missing.returncode, 1)
            self.assertEqual(missing.stdout, "")
            with self.assertRaises(scope.ScopeError):
                scope.changed_paths(repo, "A" * 40)

    def test_changed_paths_rejects_lossy_git_names_before_emitting_any_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            base = self.image_source(repo)
            valid = "telegram-bot/内部 空格.py"
            (repo / valid).touch()
            head = self._commit(repo, "valid UTF-8 path with internal space")
            with self.subTest(name=valid):
                self.assertEqual(scope.changed_paths(repo, base), [valid])
            base = head
            test = "tests/test_yuebao_group_qa_20261010.py"
            for name in (test + " ", " " + test, test + "\nother", test + "\u2028other", test.replace("/", "\\")):
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
                (repo / valid).write_text(base)
                head = self._commit(repo, "distinct Git path")
                with self.subTest(name=name):
                    with self.assertRaises(scope.ScopeError):
                        scope.changed_paths(repo, base)
                    listed = _run_scope(["changed-paths", "--source", str(repo), "--base", base])
                    self.assertEqual(listed.returncode, 1)
                    self.assertEqual(listed.stdout, "")
                base = head

    def test_planner_invokes_the_filter_only_when_paths_are_present(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scripts = root / "scripts"
            scripts.mkdir()
            (scripts / "plan-build-targets.sh").write_text(PLANNER.read_text(encoding="utf-8"), encoding="utf-8")
            (root / "services.json").write_text(SERVICES.read_text(encoding="utf-8"), encoding="utf-8")
            (root / "validation-targets.json").write_text(TARGETS.read_text(encoding="utf-8"), encoding="utf-8")
            plain = subprocess.run(
                ["bash", str(scripts / "plan-build-targets.sh"), "all"],
                cwd=root,
                env={key: value for key, value in os.environ.items() if key != "OPS_CHANGED_PATHS"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(plain.returncode, 0, plain.stderr)
            self.assertNotIn("ops_service", plain.stdout)
            path = root / "paths.txt"
            path.write_text("telegram-bot/yue/handlers.py\n", encoding="utf-8")
            env = os.environ.copy()
            env["OPS_CHANGED_PATHS"] = str(path)
            invoked = subprocess.run(
                ["bash", str(scripts / "plan-build-targets.sh"), "all"],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(invoked.returncode, 0)

    def test_filter_plan_fail_closed_edges(self) -> None:
        plain = self.planner("yue-node")
        raw = plain.stdout
        path = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False)
        path.write("telegram-bot/yue/handlers.py\n")
        path.close()
        self.addCleanup(os.unlink, path.name)
        copied = _run_scope([
            "filter-plan", "--dispatch", "all", "--paths", path.name, "--selection-output", path.name + ".sel",
        ], stdin=raw)
        self.assertEqual(copied.returncode, 0, copied.stderr)
        self.assertEqual(copied.stdout, raw)
        selection = Path(path.name + ".sel")
        self.addCleanup(selection.unlink, missing_ok=True)
        self.assertEqual(json.loads(selection.read_text(encoding="utf-8")), [])

        full = self.planner("all").stdout
        kept = _run_scope([
            "filter-plan", "--dispatch", "all", "--keep-all", "--selection-output", path.name + ".keep",
        ], stdin=full)
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertEqual(kept.stdout, full)
        keep_selection = json.loads(Path(path.name + ".keep").read_text(encoding="utf-8"))
        self.addCleanup(Path(path.name + ".keep").unlink, missing_ok=True)
        self.assertEqual([row["service"] for row in keep_selection], ["checkin-api", "yue-bot", "yueops-web"])

        missing_paths = _run_scope(["filter-plan", "--dispatch", "all", "--paths", path.name + ".absent"], stdin=full)
        self.assertEqual(missing_paths.returncode, 1)
        self.assertNotEqual(missing_paths.returncode, 2)
        invalid = _run_scope(["filter-plan", "--dispatch", "all", "--keep-all"], stdin="{")
        self.assertEqual(invalid.returncode, 1)
        self.assertEqual(invalid.stdout, "")

        duplicate = json.loads(full)
        ops_row = next(row for row in duplicate["matrix"] if row["service"] == "yue-bot")
        duplicate["matrix"].append(json.loads(json.dumps(ops_row)))
        rejected = _run_scope(["filter-plan", "--dispatch", "all", "--keep-all"], stdin=json.dumps(duplicate) + "\n")
        self.assertEqual(rejected.returncode, 1)

        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        manifest["schema"] = True
        with tempfile.TemporaryDirectory() as temporary:
            document = Path(temporary) / "ops-service-scope.json"
            document.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(scope.ScopeError):
                scope.load_manifest(document, SERVICES)
            overlap = json.loads(MANIFEST.read_text(encoding="utf-8"))
            overlap["owned"]["checkin-api"].append("telegram-bot/")
            document.write_text(json.dumps(overlap), encoding="utf-8")
            with self.assertRaisesRegex(scope.ScopeError, "overlap"):
                scope.load_manifest(document, SERVICES)
            extra_key = json.loads(MANIFEST.read_text(encoding="utf-8"))
            extra_key["extra"] = []
            document.write_text(json.dumps(extra_key), encoding="utf-8")
            with self.assertRaises(scope.ScopeError):
                scope.load_manifest(document, SERVICES)

    def test_validation_only_selection_and_unknown_ops_row(self) -> None:
        validation = {
            "repo": "onesyue/yueops",
            "ref": "master",
            "validation": "yueops",
        }
        plan = {"matrix": [], "validation_matrix": [dict(validation)], "has_builds": False}
        explicit, selection, stamped = scope.filter_plan(plan, ["telegram-bot/yue/handlers.py"], "checkin-api")
        self.assertFalse(stamped)
        self.assertEqual(explicit["has_builds"], False)
        self.assertEqual([row["service"] for row in selection], ["checkin-api"])
        self.assertNotIn("ops_service", explicit["validation_matrix"][0])
        hosted, hosted_selection, hosted_stamped = scope.filter_plan(plan, ["telegram-bot/yue/handlers.py"], "all", source=self.repo, base=self.base)
        self.assertTrue(hosted_stamped)
        self.assertEqual(hosted["has_builds"], False)
        self.assertEqual(hosted["validation_matrix"][0]["ops_service"], "yue-bot")
        self.assertEqual([row["service"] for row in hosted_selection], ["yue-bot"])
        kept, kept_selection, kept_stamped = scope.filter_plan(plan, None, "all", keep_all=True)
        self.assertFalse(kept_stamped)
        self.assertEqual([row["service"] for row in kept_selection], ["checkin-api", "yue-bot", "yueops-web"])
        unknown = {
            "matrix": [{
                "service": "not-a-service",
                "repo": "onesyue/yueops",
                "ref": "master",
                "validation": "yueops",
            }],
            "validation_matrix": [dict(validation)],
            "has_builds": True,
        }
        dropped, dropped_selection, dropped_stamped = scope.filter_plan(
            unknown, ["telegram-bot/yue/handlers.py"], "all",
        )
        self.assertTrue(dropped_stamped)
        self.assertEqual(dropped["matrix"], [])
        self.assertEqual(dropped["validation_matrix"], [])
        self.assertEqual(dropped["has_builds"], False)
        self.assertEqual(dropped_selection, [])
        self.assertNotIn("ops_non_runtime_only", dropped)

    def assert_workflow_gate(self, workflow: str, python_source: str) -> None:
        self.assertIn("\n  ops-service-selection:\n", workflow)
        self.assertIn('"cat-file"', python_source)
        self.assertNotIn("shell=True", python_source)
        self.assertLess(workflow.index("git -C .ops-shard-source rev-parse --verify refs/remotes/origin/master"),
                        workflow.index("- name: Scope YueOps services by changed paths"))
        self.assertLess(workflow.index("- name: Scope YueOps services by changed paths"),
                        workflow.index("- name: Read previous ordinary shard weights"))
        self.assertEqual(workflow.count('echo "matrix=$matrix"'), 1)
        self.assertLess(workflow.index('echo "matrix=$matrix"'),
                        workflow.index("- name: Scope YueOps services by changed paths"))
        scope_step = workflow.split("- name: Scope YueOps services by changed paths", 1)[1].split("\n      - name:", 1)[0]
        self.assertIn("id: ops_scope", scope_step)
        self.assertIn("changed-paths", scope_step)
        native_filter = scope_step.rsplit("python3 scripts/ops-service-scope.py filter-plan", 1)[1]
        self.assertIn('--source .ops-shard-source --base "$OPS_MIGRATION_BASE"', native_filter)
        self.assertIn("--keep-all", scope_step)
        self.assertIn("yue-local-release", scope_step)
        self.assertIn("python3 scripts/ops-service-scope.py", scope_step)
        self.assertIn("OPS_NON_RUNTIME_ONLY: true", scope_step)
        self.assertIn("ops_non_runtime_only=true", scope_step)
        self.assertIn(
            "if: needs.plan.outputs.evidence_run == '' && needs.plan.outputs.validation_matrix != '[]'",
            workflow,
        )
        job = workflow.split("\n  ops-service-selection:\n", 1)[1].split("\n  publish:\n", 1)[0]
        self.assertIn("fail-fast: false", job)
        self.assertRegex(job, r"(?m)^    timeout-minutes: 120$")
        self.assertNotIn("continue-on-error", job)
        self.assertNotRegex(job, r"(?m)^    permissions:\s*$")
        self.assertNotRegex(job, r"(?m)^    concurrency:\s*$")
        for forbidden in (
            "built-${SOURCE_SHA}",
            "promotion_tag_args=",
            "Authorize and promote verified default-branch digest",
            "CANDIDATE_SOURCE_SHA",
            "Generate signed GitHub build provenance",
            "Record verified candidate digest",
            "Mark this source revision as built",
            "postgresql-18",
        ):
            self.assertNotIn(forbidden, job)
        self.assertIn("Run service-owned pytest selection", job)
        self.assertNotIn("Execute owned Ops pytest selection", job)
        publish = workflow.split("\n  publish:\n", 1)[1]
        self.assertTrue(publish.startswith(
            "    needs: [build, plan, validate, validation-evidence, ops-service-selection]\n"
        ))
        self.assertIn(
            "(needs.ops-service-selection.result == 'success' "
            "|| needs.ops-service-selection.result == 'failure' "
            "|| needs.ops-service-selection.result == 'skipped')",
            publish,
        )
        self.assertIn("Refuse promotion without a passed service selection", workflow)
        self.assertIn("Mark this source revision as built", workflow)
        self.assertLess(workflow.index("Refuse promotion without a passed service selection"),
                        workflow.index("Mark this source revision as built"))
        refuse = workflow.split("- name: Refuse promotion without a passed service selection", 1)[1].split("\n      - name:", 1)[0]
        self.assertIn("python3 .ci-policy/scripts/ops-service-scope.py assert-promotable", refuse)
        self.assertIn(
            "matrix: ${{ steps.resume.outputs.matrix || steps.ops_scope.outputs.matrix || steps.plan.outputs.matrix }}",
            workflow,
        )
        self.assertIn(
            "has_builds: ${{ steps.ops_scope.outputs.has_builds || steps.plan.outputs.has_builds }}",
            workflow,
        )
        self.assertIn(
            "ops_selection_matrix: ${{ steps.ops_scope.outputs.ops_selection_matrix || '[]' }}",
            workflow,
        )
        images = re.findall(r"^    services:\n      postgres:\n        image: ([^\n]+)$", workflow, re.M)
        self.assertEqual(images, [POSTGRES, POSTGRES])
        self.assertNotIn("\n  abort-on-validate-failure:", workflow)
        for gate in ("build",):
            rest = workflow.split(f"\n  abort-on-{gate}-failure:\n", 1)[1]
            # The next job key is indented two spaces. Four-space comments
            # inside the abort job must stay in the slice.
            boundary = re.search(r"\n  (?=\S)", rest)
            abort = rest[: boundary.start()] if boundary else rest
            self.assertIn(f"needs: [plan, {gate}]", abort)
            self.assertNotIn("ops-service-selection", abort)

    def test_workflow_gate_rejects_mutations(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        python_source = SCRIPT.read_text(encoding="utf-8")
        self.assert_workflow_gate(workflow, python_source)
        cases = (
            workflow.replace("Refuse promotion without a passed service selection", "Skip owned selection"),
            workflow.replace("changed-paths", "changed-files"),
            workflow.replace('--source .ops-shard-source --base "$OPS_MIGRATION_BASE"', ""),
            workflow.replace("\n  ops-service-selection:\n", "\n  dropped-selection:\n"),
        )
        for broken in cases:
            with self.subTest(broken=broken[:80]), self.assertRaises(AssertionError):
                self.assert_workflow_gate(broken, python_source)
        with self.assertRaises(AssertionError):
            self.assert_workflow_gate(workflow, python_source.replace('"cat-file"', '"rev-parse"'))
        with self.assertRaises(AssertionError):
            self.assert_workflow_gate(workflow, python_source + "\nshell=True\n")

    @staticmethod
    def _commit(repo: Path, message: str) -> str:
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            [
                "git", "-c", "commit.gpgsign=false", "-c", "user.name=policy",
                "-c", "user.email=policy@example.com", "commit", "-m", message,
            ],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True)
        return result.stdout.strip()


if __name__ == "__main__":
    unittest.main()
