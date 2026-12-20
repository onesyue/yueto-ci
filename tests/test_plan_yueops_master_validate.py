"""Planner and run-selection helpers for scheduled yueops master validation."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def _load(name: str, filename: str):
    path = SCRIPTS / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _version(updated: str, *tags: str) -> dict:
    return {
        "updated_at": updated,
        "metadata": {"container": {"tags": list(tags)}},
    }


class PlanYueopsMasterValidateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.planner = _load("plan_yueops_master_validate", "plan-yueops-master-validate.py")
        cls.find_run = _load("find_dispatched_workflow_run", "find-dispatched-workflow-run.py")
        cls.select_existing = _load(
            "select_existing_yueops_validate_run",
            "select-existing-yueops-validate-run.py",
        )

    def test_newest_promoted_revision_picks_the_latest_marker(self) -> None:
        old = "promoted-" + ("a" * 40) + "-" + ("1" * 64)
        new = "promoted-" + ("b" * 40) + "-" + ("2" * 64)
        latest = self.planner.newest_promoted_revision(
            [
                _version("2026-11-01T00:00:00Z", "latest", old),
                _version("2026-11-26T00:00:00Z", new),
            ]
        )
        self.assertEqual(latest, "b" * 40)

    def test_malformed_promotion_marker_fails_closed(self) -> None:
        with self.assertRaisesRegex(self.planner.PlanError, "malformed promotion marker"):
            self.planner.newest_promoted_revision(
                [_version("2026-11-26T00:00:00Z", "promoted-not-a-sha")]
            )

    def test_missing_promoted_marker_fails_closed(self) -> None:
        with self.assertRaisesRegex(self.planner.PlanError, "no promoted"):
            self.planner.newest_promoted_revision([_version("2026-11-26T00:00:00Z", "latest")])

    def test_plan_wires_source_baseline_and_board(self) -> None:
        planner = self.planner

        def source_sha(token, ref="master"):
            del token, ref
            return "c" * 40

        with mock.patch.object(planner, "resolve_source_sha", source_sha), mock.patch.object(
            planner, "resolve_board_revision", lambda: "d" * 40
        ):
            payload = planner.plan(
                token="t",
                ref="master",
                versions_for=lambda _name: [
                    _version("2026-11-26T00:00:00Z", "promoted-" + ("e" * 40) + "-" + ("3" * 64)),
                ],
            )
        self.assertEqual(
            payload,
            {
                "source": "c" * 40,
                "migration_base": "e" * 40,
                "board_revision": "d" * 40,
            },
        )

    def test_package_read_denial_surfaces_as_a_named_plan_error(self) -> None:
        planner = self.planner
        rescan = _load("plan_rescan_targets_for_master_validate", "plan-rescan-targets.py")
        denied = rescan.PlanError("yueops-web: package versions page 1 returned HTTP 404")

        def versions_for(_name):
            raise denied

        with mock.patch.object(planner, "resolve_source_sha", lambda *a, **k: "c" * 40):
            with self.assertRaisesRegex(planner.PlanError, "yueops-web.*HTTP 404"):
                planner.plan(token="t", ref="master", versions_for=versions_for)

    def test_unresolvable_board_is_a_named_plan_error(self) -> None:
        planner = self.planner
        with mock.patch.object(planner, "load_sibling") as load:
            load.return_value.resolve_yueboard_contract_ref.side_effect = ValueError(
                "cannot resolve promoted YueBoard revision"
            )
            with self.assertRaisesRegex(planner.PlanError, "promoted Board revision"):
                planner.resolve_board_revision()

    def test_plan_without_token_fails_closed(self) -> None:
        with self.assertRaisesRegex(self.planner.PlanError, "GH_API_TOKEN"):
            self.planner.plan(token="", ref="master", versions_for=lambda _name: [])

    def test_find_dispatched_workflow_run_returns_the_new_match(self) -> None:
        title = "Build & publish images yueops " + ("c" * 40) + " [nonce:abcd]"
        before = [{"databaseId": 1, "displayTitle": title}]
        after = before + [{"databaseId": 2, "displayTitle": title}]
        self.assertEqual(self.find_run.find_run(title, before, after), 2)
        self.assertIsNone(self.find_run.find_run(title, before, before))
        self.assertIsNone(self.find_run.find_run(title, before, after + [
            {"databaseId": 3, "displayTitle": title},
        ]))

    def test_dispatch_json_counts_distinct_ids_across_pages_without_printing_titles(self) -> None:
        token = "ghs_private_fixture"
        old = {"databaseId": 1, "displayTitle": token}
        new = {"databaseId": 2, "displayTitle": token}
        other = {"databaseId": 3, "displayTitle": token}
        with tempfile.TemporaryDirectory(prefix=token) as directory:
            temp = Path(directory)
            env = os.environ | {"RUNNER_TEMP": directory, "TITLE": token, "GH_TOKEN": token}
            (temp / "before-runs.json").write_text(json.dumps([[], [old]]))

            def lookup(pages, *args):
                (temp / "after-runs.json").write_text(json.dumps(pages))
                result = subprocess.run(
                    [sys.executable, str(SCRIPTS / "find-dispatched-workflow-run.py"), *args],
                    env=env, capture_output=True, text=True, timeout=30, check=False,
                )
                self.assertNotIn(token, result.stdout + result.stderr)
                return result.returncode, result.stdout

            pages = [[old], [], [new], [new]]
            self.assertEqual(lookup(pages), (0, "2\n"))
            code, out = lookup(pages, "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out), {
                "before": 1, "after": 2, "matches": 1, "run_id": 2, "reason": "unique",
            })
            for rows, reason in (([], "no-match"), ([[], []], "no-match"),
                                 ([[new], [other]], "ambiguous")):
                self.assertEqual(lookup(rows), (0, ""))
                code, out = lookup(rows, "--json")
                self.assertEqual((code, json.loads(out)["reason"]), (0, reason))
                self.assertIsNone(json.loads(out)["run_id"])
            for rows in ([new, []], [[new], [None]], [[new], [{**new, "displayTitle": "conflict"}]]):
                code, out = lookup(rows, "--json")
                self.assertEqual((code, json.loads(out)), (2, {"error": "malformed-run-list"}))

    def test_dispatch_run_lookup_requires_runner_temp(self) -> None:
        title = "Build & publish images yueops " + "c" * 40
        env = os.environ | {"TITLE": title}
        env.pop("RUNNER_TEMP", None)
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            (temp / "before-runs.json").write_text("[]")
            (temp / "after-runs.json").write_text(json.dumps([
                {"databaseId": 2, "displayTitle": title},
            ]))
            result = subprocess.run(
                [sys.executable, str(SCRIPTS / "find-dispatched-workflow-run.py")],
                cwd=temp, env=env, capture_output=True, text=True,
            )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("RUNNER_TEMP are required", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_dispatch_run_lookup_fails_on_malformed_list(self) -> None:
        title = "Build & publish images yueops " + "c" * 40
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            env = os.environ | {"TITLE": title, "RUNNER_TEMP": directory}
            (temp / "before-runs.json").write_text("[]")
            after = temp / "after-runs.json"
            for payload in ("{", '[null]', json.dumps([
                {"databaseId": True, "displayTitle": title},
            ]), json.dumps([{"displayTitle": title}])):
                with self.subTest(payload=payload):
                    after.write_text(payload)
                    result = subprocess.run(
                        [sys.executable, str(SCRIPTS / "find-dispatched-workflow-run.py")],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("malformed run list", result.stderr)
                    self.assertEqual(result.stdout, "")

    def test_select_existing_prefers_a_successful_run_for_the_same_sha(self) -> None:
        source = "c" * 40
        other = "d" * 40
        runs = [
            {
                "databaseId": 1,
                "displayTitle": f"Build & publish images yueops {source} [nonce:{'a' * 32}]",
                "status": "completed",
                "conclusion": "failure",
            },
            {
                "databaseId": 2,
                "displayTitle": f"Build & publish images yueops {other} [nonce:{'b' * 32}]",
                "status": "completed",
                "conclusion": "success",
            },
            {
                "databaseId": 3,
                "displayTitle": f"Build & publish images yueops {source} [nonce:{'c' * 32}]",
                "status": "completed",
                "conclusion": "success",
            },
            {
                "databaseId": 4,
                "displayTitle": f"Build & publish images yueops {source} [nonce:{'d' * 32}]",
                "status": "in_progress",
                "conclusion": "",
            },
        ]
        self.assertEqual(self.select_existing.select(source, runs), ("success", 3))
        self.assertEqual(self.select_existing.select(source, runs[:2] + runs[3:]), ("pending", 4))
        self.assertEqual(self.select_existing.select(source, runs[:1]), ("failed", 1))

    def test_plan_prefers_desired_revision_from_release_ledger(self) -> None:
        planner = self.planner
        ledger_yaml = (
            "schema: 2\n"
            "desired:\n"
            "  generation: 515\n"
            "  production:\n"
            "    yueops-web:\n"
            f"      revision: {'f' * 40}\n"
        )
        self.assertEqual(planner.parse_desired_revision(ledger_yaml), "f" * 40)

        def fail_if_called(_name):
            raise AssertionError("GHCR fallback must not run when release ledger desired is available")

        with mock.patch.object(planner, "resolve_source_sha", lambda *a, **k: "c" * 40), mock.patch.object(
            planner, "resolve_board_revision", lambda: "d" * 40
        ):
            payload = planner.plan(
                token="t",
                ref="master",
                versions_for=fail_if_called,
                desired_for=lambda _tok: "f" * 40,
            )
        self.assertEqual(payload["migration_base"], "f" * 40)

    def test_select_existing_supports_service_flag_and_ops_group_reuse(self) -> None:
        source = "c" * 40
        runs = [
            {
                "databaseId": 9,
                "displayTitle": f"Build & publish images yueops {source} [nonce:{'a' * 32}]",
                "status": "completed",
                "conclusion": "success",
            },
            {
                "databaseId": 10,
                "displayTitle": f"Build & publish images yueboard {source} [mode:validate]",
                "status": "in_progress",
                "conclusion": "",
            },
        ]
        self.assertEqual(
            self.select_existing.select(source, runs, service="yueops-web"),
            ("success", 9),
        )
        self.assertEqual(
            self.select_existing.select(source, runs, service="yueboard"),
            ("pending", 10),
        )
        self.assertEqual(
            self.select_existing.select(source, runs, service="yue-node"),
            ("none", None),
        )

    def test_select_existing_never_redispatches_a_red_sha(self) -> None:
        source = "e" * 40
        title = f"Build & publish images yueops {source} [nonce:{'a' * 32}]"
        red = [{"databaseId": 7, "displayTitle": title, "status": "completed", "conclusion": "failure"}]
        cancelled = [{"databaseId": 8, "displayTitle": title, "status": "completed", "conclusion": "cancelled"}]
        self.assertEqual(self.select_existing.select(source, red), ("failed", 7))
        self.assertEqual(self.select_existing.select(source, cancelled), ("none", None))
        workflow = (ROOT / ".github/workflows/yueops-master-validate.yml").read_text()
        branch = workflow.split("failed\\ [1-9]*)", 1)[1].split(";;", 1)[0]
        self.assertIn("exit 1", branch)
        self.assertNotIn("gh workflow run", branch)

    def test_select_existing_attaches_to_a_requested_run(self) -> None:
        source = "c" * 40
        row = {"databaseId": 42, "displayTitle": f"Build & publish images yueops {source}",
               "status": "requested", "conclusion": ""}
        self.assertEqual(self.select_existing.select(source, [row]), ("pending", 42))

    def test_select_existing_fails_on_incomplete_run_records(self) -> None:
        source = "c" * 40
        row = {"databaseId": 42, "displayTitle": f"Build & publish images yueops {source}",
               "status": "completed", "conclusion": "success"}
        for bad_row in (None, row | {"databaseId": True}, row | {"displayTitle": None},
                        row | {"status": ""}, row | {"conclusion": ""},
                        row | {"conclusion": []}):
            with self.subTest(record=bad_row):
                result = subprocess.run(
                    [sys.executable, str(SCRIPTS / "select-existing-yueops-validate-run.py"),
                     "--source", source],
                    input=json.dumps([bad_row]), capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("malformed run list", result.stderr)
                self.assertEqual(result.stdout, "")

