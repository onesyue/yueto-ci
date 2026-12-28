"""Retention contract for scripts/actions-retention.py against an in-memory GitHub."""
import importlib.util
import io
import json
import re
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "actions-retention.py"
NOW = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
REPO = "onesyue/example-ci"
TOKEN = "ghs_FAKE_TOKEN_VALUE"
SHA_A, SHA_B = "a" * 40, "b" * 40


def load():
    spec = importlib.util.spec_from_file_location("actions_retention_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def ago(days):
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_(run_id, days, status="completed", sha=None, updated=None):
    return {"id": run_id, "status": status, "head_sha": sha or f"{run_id:040x}", "created_at": ago(days),
            "run_started_at": ago(days), "updated_at": ago(days if updated is None else updated)}


def verified(run_id, days, workflow_id, **kwargs):
    return {**run_(run_id, days, **kwargs), "workflow_id": workflow_id, "conclusion": "success"}


def artifact(art_id, days, run_id=None, sha=None):
    return {"id": art_id, "created_at": ago(days), "updated_at": ago(days), "expired": False,
            "workflow_run": {"id": run_id, "head_sha": sha or (f"{run_id:040x}" if run_id else None)}}


def cache(cache_id, days, ref="refs/heads/feature"):
    return {"id": cache_id, "ref": ref, "key": f"k{cache_id}", "last_accessed_at": ago(days),
            "created_at": ago(days + 1)}


class FakeGitHub:
    """transport(method, url, headers) -> (status, headers, body); records every call."""

    def __init__(self, runs=(), artifacts=(), caches=()):
        self.runs = {item["id"]: item for item in runs}
        self.artifacts = {item["id"]: item for item in artifacts}
        self.caches = {item["id"]: item for item in caches}
        self.calls, self.auth, self.canned = [], set(), {}

    def deleted(self, kind):
        return [path for method, path in self.calls if method == "DELETE" and f"/{kind}/" in path]

    def __call__(self, method, url, headers):
        parsed, query = urlparse(url), parse_qs(urlparse(url).query)
        path = parsed.path
        self.calls.append((method, path))
        self.auth.add(headers.get("Authorization"))
        if self.canned.get((method, path)):
            return self.canned[(method, path)].pop(0)
        base = f"/repos/{REPO}/actions"
        for kind, store, key in (("runs", self.runs, "workflow_runs"), ("artifacts", self.artifacts, "artifacts"),
                                 ("caches", self.caches, "actions_caches")):
            if path == f"{base}/{kind}" and method == "GET":
                items = list(store.values())
                if "created" in query:
                    cutoff = query["created"][0].lstrip("<")
                    items = [i for i in items if i["created_at"] < cutoff]  # ISO-8601 Z sorts lexically
                per, page = int(query["per_page"][0]), int(query["page"][0])
                body = {"total_count": len(items), key: items[(page - 1) * per:page * per]}
                return 200, {}, json.dumps(body).encode()
            if path.startswith(f"{base}/{kind}/") and method == "DELETE":
                item_id = int(path.rsplit("/", 1)[1])
                if kind == "runs":  # GitHub also removes the run's artifacts.
                    self.artifacts = {i: a for i, a in self.artifacts.items()
                                      if a.get("workflow_run", {}).get("id") != item_id}
                return (204, {}, b"") if store.pop(item_id, None) else (404, {}, b'{"message":"Not Found"}')
        return 404, {}, b'{"message":"unrouted"}'


class Env:
    def __init__(self, fake, **env):
        self.fake, self.sleeps = fake, []
        self.env = {"GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": REPO, **env}

    def main(self, *argv, module=None):
        module = module or load()
        out = io.StringIO()
        with redirect_stdout(out):
            code = module.main(list(argv), env=self.env, transport=self.fake, sleep=self.sleeps.append, now=NOW)
        return code, out.getvalue()


class ActionsRetention(unittest.TestCase):
    def test_summary_is_one_redacted_object_for_prune_preview_and_snapshot(self):
        run = {**run_(654321, 60, sha=SHA_A), "workflow_id": 123456, "conclusion": "failure"}
        fake = FakeGitHub(runs=[run])
        env = Env(fake)
        with patch("sys.stdin", io.StringIO(json.dumps({"now": ago(0), "runs": [run]}))):
            code, offline = env.main("--summary", "json", "--json")
        self.assertFalse(fake.calls)
        self.assertEqual(code, 0)
        code, preview = env.main("--dry-run", "--summary", "json")
        self.assertEqual(code, 0)
        self.assertFalse(fake.deleted("runs"))
        code, actual = env.main("--summary", "json")
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.deleted("runs")), 1)
        for raw in (offline, preview, actual):
            self.assertEqual(len(raw.splitlines()), 1)
            obj = json.loads(raw)
            self.assertTrue(obj["ok"])
            self.assertEqual(obj["would_delete" if obj["dry_run"] else "deleted"]["runs"], 1)
            for private in (TOKEN, REPO, SHA_A, "654321", "123456", ago(0)):
                self.assertNotIn(private, raw)

    def test_summary_redacts_configuration_errors_and_remote_messages(self):
        for status, code in ((403, 1), (429, 3)):
            fake = FakeGitHub()
            fake.canned[("GET", f"/repos/{REPO}/actions/runs")] = [
                (status, {"Retry-After": "99999"} if status == 429 else {}, json.dumps({"message": TOKEN}).encode())
            ]
            result, raw = Env(fake).main("--summary", "json")
            self.assertEqual(result, code)
            self.assertEqual(json.loads(raw)["reason"], "error" if code == 1 else "rate-limited")
            self.assertNotIn(TOKEN, raw)
        for args in (("--max-deletes", TOKEN), ("--repo", TOKEN)):
            with redirect_stderr(io.StringIO()) as err:
                result, raw = Env(FakeGitHub()).main("--summary", "json", *args)
            self.assertEqual((result, err.getvalue()), (2, ""))
            self.assertEqual(json.loads(raw), {"ok": False, "reason": "configuration"})
        fake = FakeGitHub()
        code, raw = Env(fake, GITHUB_TOKEN=TOKEN + "\n").main("--summary", "json")
        self.assertEqual((code, json.loads(raw)["reason"]), (2, "configuration"))
        self.assertFalse(fake.calls)

    def test_corrupt_run_listing_never_authorizes_artifact_deletion(self):
        for body in (b"", b"{", b"null", b"[]", b"{}", b'{"workflow_runs":null,"total_count":0}',
                     b'{"workflow_runs":{},"total_count":0}', b'{"workflow_runs":[null],"total_count":1}',
                     b'{"workflow_runs":[{}],"total_count":1}', b'{"workflow_runs":[{"id":true}],"total_count":1}',
                     b'{"workflow_runs":[{"id":1},{"id":1}],"total_count":2}',
                     b'{"workflow_runs":[]}', b'{"workflow_runs":[],"total_count":1}'):
            with self.subTest(body=body):
                fake = FakeGitHub(artifacts=[artifact(1, 90, 10)])
                fake.canned[("GET", f"/repos/{REPO}/actions/runs")] = [(200, {}, body)]
                code, out = Env(fake).main()
                self.assertEqual(code, 1, out)
                self.assertEqual(len(fake.calls), 1)
        code, out = Env(FakeGitHub()).main("--summary", "json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["errors"], 0)

    def test_missing_protection_metadata_is_conservative(self):
        run = run_(10, 90)
        del run["head_sha"]
        fake = FakeGitHub(runs=[run], artifacts=[{**artifact(1, 90), "workflow_run": []},
                                                {**artifact(2, 90, 10), "workflow_run": {"id": 10}}])
        code, raw = Env(fake, KEEP_SHAS=SHA_A).main("--summary", "json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(raw)["kept"], {"artifacts": 2, "runs": 1, "caches": 0})

    def test_json_snapshot_is_offline_sorted_and_budgeted(self):
        fake = FakeGitHub()
        env = Env(fake, GITHUB_TOKEN="", KEEP_SHAS=SHA_A[:7])
        snapshot = {"now": ago(0), "runs": [run_(9, 60), run_(3, 60), run_(4, 60, sha=SHA_A),
                                           {**run_(1, 60), "updated_at": "bad"}],
                    "artifacts": [artifact(7, 60, 1), artifact(6, 60, 3)],
                    "caches": [cache(8, 7, "refs/heads/master"), cache(2, 30, "refs/heads/")]}

        def render():
            with patch("sys.stdin", io.StringIO(json.dumps(snapshot))):
                code, out = env.main("--json", "--max-deletes", "1")
            self.assertEqual(code, 0, out)
            return out

        raw = render()
        snapshot["runs"].reverse()
        self.assertEqual(render(), raw)
        self.assertFalse(fake.calls)
        plan = json.loads(raw)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["runs"]["would_delete"], 1)
        self.assertEqual(plan["runs"]["deferred"], 1)
        self.assertEqual([(d["id"], d["reason"]) for d in plan["runs"]["decisions"]],
                         [(1, "no-timestamp"), (3, "expired"), (4, "KEEP_SHAS"), (9, "delete-budget")])
        self.assertEqual([d["reason"] for d in plan["artifacts"]["decisions"]], ["expired", "run-protected"])
        self.assertEqual([d["reason"] for d in plan["caches"]["decisions"]], ["invalid-ref", "master-fresh"])

    def test_json_empty_and_malformed_input_never_falls_through_to_api(self):
        fake = FakeGitHub()
        for raw in ("", "{}", "{", "[]", '{"runs":null}', '{"now":"oops"}', '{"runs":[{},null]}',
                    '{"runs":[{"id":1}]}', json.dumps({"now": ago(0), "runs": [run_(1, 45), run_(1, 1)]})):
            with self.subTest(raw=raw), patch("sys.stdin", io.StringIO(raw)):
                code, out = Env(fake).main("--json")
                if raw in ("", "{}"):
                    self.assertEqual(code, 0)
                    self.assertEqual(json.loads(out)["runs"]["decisions"], [])
                else:
                    self.assertEqual((code, out), (2, ""))
        self.assertFalse(fake.calls)

    def test_latest_success_and_latest_available_artifact_are_independent_floors(self):
        runs = [verified(1, 100, 42, updated=35), verified(2, 60, 42), verified(3, 80, 42),
                {**verified(4, 31, 42), "conclusion": "failure"}, verified(5, 75, 43),
                verified(6, 75, 43), verified(7, 70, 44), verified(8, 2, 44),
                {**run_(9, 90), "conclusion": "success"}]
        artifacts = [{**artifact(11, 60, 2), "expired": True},
                     {**artifact(12, 80, 3), "size_in_bytes": 0}, artifact(13, 31, 4),
                     artifact(14, 75, 5), artifact(15, 75, 6), artifact(16, 76, 6),
                     artifact(17, 70, 7), artifact(18, 2, 8), artifact(19, 90, 9)]
        fake = FakeGitHub(runs, artifacts)
        with patch("sys.stdin", io.StringIO(json.dumps({"now": ago(0), "runs": runs, "artifacts": artifacts}))):
            code, out = Env(fake).main("--json")
        self.assertEqual(code, 0, out)
        self.assertFalse(fake.calls)
        plan = json.loads(out)
        self.assertEqual([d["id"] for d in plan["runs"]["decisions"] if d["action"] == "would-delete"],
                         [2, 4, 5, 7])
        self.assertEqual([d["id"] for d in plan["artifacts"]["decisions"] if d["action"] == "would-delete"],
                         [11, 13, 14, 17])
        code, preview = Env(fake).main("--dry-run")
        self.assertEqual(code, 0, preview)
        self.assertEqual(json.loads(preview.splitlines()[-1])["impact"], plan["impact"])
        self.assertFalse(any(method == "DELETE" for method, _ in fake.calls))
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(set(fake.runs), {1, 3, 6, 8, 9})
        self.assertEqual(set(fake.artifacts), {12, 15, 16, 18, 19})

    def test_impact_groups_age_and_bytes_after_budget_without_echoing_names(self):
        runs = [verified(1, 100, 50), verified(2, 30, 50), verified(3, 5, 51)]
        artifacts = [{**artifact(4, 100, 1), "size_in_bytes": 1024, "name": TOKEN},
                     {**artifact(5, 90, 1), "size_in_bytes": 0},
                     {**artifact(6, 60, 1), "size_in_bytes": 27},
                     {**artifact(7, 30, 2), "size_in_bytes": True},
                     {**artifact(8, 5, 3), "size_in_bytes": -1},
                     {**artifact(9, 2, 3), "created_at": None}]
        snapshot = {"now": ago(0), "runs": runs, "artifacts": artifacts}
        fake = FakeGitHub()
        with patch("sys.stdin", io.StringIO(json.dumps(snapshot))):
            code, raw = Env(fake).main("--json", "--max-deletes", "2")
        self.assertEqual(code, 0, raw)
        self.assertFalse(fake.calls)
        self.assertNotIn(TOKEN, raw)
        plan = json.loads(raw)
        impact = plan["impact"]
        self.assertEqual(impact["totals"]["would_delete"],
                         {"runs": 0, "artifacts": 2, "artifact_bytes": 1024, "unknown_size_artifacts": 0})
        self.assertEqual(impact["totals"]["deferred"]["artifact_bytes"], 27)
        self.assertEqual(impact["totals"]["kept"]["unknown_size_artifacts"], 3)
        groups = impact["by_workflow"]
        self.assertEqual(groups["50"][">90d"]["would_delete"]["artifact_bytes"], 1024)
        self.assertEqual(groups["50"]["30-90d"]["would_delete"]["artifacts"], 1)
        self.assertEqual(groups["50"]["7-30d"]["kept"]["runs"], 1)
        self.assertEqual(groups["51"]["<=7d"]["kept"]["runs"], 1)
        self.assertEqual(groups["51"]["unknown"]["kept"]["artifacts"], 1)
        self.assertEqual(plan["runs"]["decisions"][0]["reason"], "artifact-protected")

    def test_missing_dates_and_unknown_parent_never_allow_indirect_removal(self):
        runs = [{**verified(1, 40, 8), "created_at": None}, verified(2, 50, 8), run_(3, 60)]
        artifacts = [artifact(1, 40, 1), {**artifact(2, 60, 3), "created_at": None},
                     artifact(3, 50, 404)]
        fake = FakeGitHub(runs, artifacts)
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertFalse(any(method == "DELETE" for method, _ in fake.calls))

    def test_deferred_or_failed_artifact_delete_cannot_be_bypassed_by_run_delete(self):
        fake = FakeGitHub([run_(1, 60), run_(2, 70)], [artifact(4, 70, 2), artifact(3, 60, 1)])
        fake.canned[("DELETE", f"/repos/{REPO}/actions/artifacts/3")] = [(422, {}, b"{}")]
        code, out = Env(fake).main("--max-deletes", "1")
        self.assertEqual(code, 1, out)
        self.assertEqual(set(fake.runs), {1, 2})
        self.assertEqual(set(fake.artifacts), {3, 4})

    def test_malformed_timestamps_and_cache_refs_are_kept(self):
        module = load()
        for value in ("", "2020-04-31T10:00:00Z", "2020-01-01", "2020-01-01T00:00:00+01:75", 17):
            self.assertIsNone(module.newest(ago(90), value))
        self.assertEqual(module.newest(None, "2026-12-03T02:00:00+02:00"), NOW)
        for ref in (None, "", "master", "refs/heads/foo..bar", "refs/heads/feature\n", "refs/pull/no/merge"):
            self.assertEqual(module.cache_keep_reason({**cache(1, 80), "ref": ref}, NOW), "invalid-ref")

    def test_old_completed_runs_deleted_young_and_incomplete_kept(self):
        fake = FakeGitHub(runs=[run_(1, 45), run_(2, 31), run_(3, 29), run_(4, 90, status="in_progress"),
                                run_(5, 60, status="queued"), run_(6, 40, updated=2)])
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(set(fake.runs), {3, 4, 5, 6})  # 6 was re-run recently
        self.assertEqual(sorted(fake.deleted("runs")), sorted(f"/repos/{REPO}/actions/runs/{i}" for i in (1, 2)))

    def test_keep_run_ids_and_keep_shas_protect_runs_and_their_artifacts(self):
        fake = FakeGitHub(
            runs=[run_(10, 50), run_(11, 50, sha=SHA_A), run_(12, 50, sha=SHA_B), run_(13, 50)],
            artifacts=[artifact(100, 50, 10), artifact(101, 50, 11), artifact(102, 50, 12), artifact(103, 50, 13)])
        code, out = Env(fake, KEEP_RUN_IDS="10", KEEP_SHAS=f"{SHA_A}, {SHA_B[:12]}").main()
        self.assertEqual(code, 0, out)
        self.assertEqual(set(fake.runs), {10, 11, 12})
        self.assertEqual(set(fake.artifacts), {100, 101, 102})

    def test_artifacts_follow_age_and_the_state_of_their_run(self):
        fake = FakeGitHub(
            runs=[run_(20, 60, status="in_progress"), run_(21, 60), run_(22, 40, updated=1)],
            artifacts=[artifact(200, 60, 20), artifact(201, 60, 21), artifact(202, 5, 21), artifact(203, 60, 22),
                       artifact(204, 31, None), artifact(205, 29, None)])
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(set(fake.artifacts), {200, 202, 203, 205})

    def test_caches_not_accessed_for_7_days_are_deleted_master_included_when_stale(self):
        fake = FakeGitHub(caches=[cache(1, 8), cache(2, 6), cache(3, 8, "refs/heads/master"),
                                  cache(4, 1, "refs/heads/master"), cache(5, 30, "refs/pull/9/merge")])
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(set(fake.caches), {2, 4})

    def test_fresh_master_cache_is_never_deleted_even_if_the_age_rule_regresses(self):
        module = load()
        self.assertEqual(module.cache_keep_reason(cache(1, 1, "refs/heads/master"), NOW), "master-fresh")
        self.assertEqual(module.cache_keep_reason(cache(2, 7.5, "refs/heads/master"), NOW), "")

    def test_listings_are_paginated(self):
        fake = FakeGitHub(runs=[run_(1000 + i, 90) for i in range(250)])
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.runs, {})

    def test_floor_uses_all_pages_including_recent_runs_beyond_filtered_search_limit(self):
        runs = [verified(1, 60, 78)] + [verified(i, 90, 77) for i in range(2, 1001)]
        runs.extend([verified(1001, 31, 77), verified(1002, 1, 78)])
        artifacts = [artifact(i, 90, i) for i in range(1, 1001)]
        artifacts.extend([artifact(1001, 31, 1001), artifact(1002, 1, 1002)])
        fake = FakeGitHub(runs, artifacts)
        code, out = Env(fake).main("--max-rounds", "1")
        self.assertEqual(code, 0, out)
        self.assertEqual(set(fake.runs), {1001, 1002})
        self.assertEqual(set(fake.artifacts), {1001, 1002})

    def test_incomplete_or_inconsistent_second_page_stops_before_any_delete(self):
        module = load()
        for kind, key in (("runs", "workflow_runs"), ("artifacts", "artifacts")):
            for count, ids in ((3, []), (4, [3]), (3, [1]), (3, [3, 4])):
                with self.subTest(kind=kind, count=count, ids=ids), patch.object(module, "PER_PAGE", 2):
                    fake = FakeGitHub([run_(8, 70)], [artifact(9, 70, 8)])
                    fake.canned[("GET", f"/repos/{REPO}/actions/{kind}")] = [
                        (200, {}, json.dumps({"total_count": total, key: [{"id": i} for i in page]}).encode())
                        for total, page in ((3, [1, 2]), (count, ids))]
                    code, out = Env(fake).main(module=module)
                    self.assertEqual(code, 1, out)
                    self.assertFalse(any(method == "DELETE" for method, _ in fake.calls))

    def test_post_delete_stale_total_count_allows_cache_pruning_and_relist(self):
        module = load()
        fake = FakeGitHub(runs=[run_(1, 60)], caches=[cache(10, 14), cache(11, 2, "refs/heads/master")])
        fake.canned[("GET", f"/repos/{REPO}/actions/caches")] = [
            (
                200,
                {},
                json.dumps(
                    {
                        "total_count": 9,
                        "actions_caches": [cache(10, 14), cache(11, 2, "refs/heads/master")],
                    }
                ).encode(),
            )
        ]
        code, out = Env(fake).main(module=module)
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.runs, {})
        self.assertEqual(set(fake.caches), {11})

        client = module.Client(TOKEN, transport=fake, sleep=lambda _: None)
        fake.canned[("GET", f"/repos/{REPO}/actions/runs")] = [
            (200, {}, json.dumps({"total_count": 12, "workflow_runs": [run_(2, 45)]}).encode())
        ]
        items = client.paginate(
            f"/repos/{REPO}/actions/runs", "workflow_runs", allow_stale_total=True
        )
        self.assertEqual([item["id"] for item in items], [2])

    def test_dry_run_deletes_nothing(self):
        fake = FakeGitHub(runs=[run_(1, 90)], artifacts=[artifact(2, 90, 1)], caches=[cache(3, 30)])
        code, out = Env(fake).main("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("would delete run 1", out)
        self.assertFalse([c for c in fake.calls if c[0] == "DELETE"])

    def test_every_call_is_preceded_by_a_pause_and_the_token_never_leaks(self):
        fake = FakeGitHub(runs=[run_(1, 90)], artifacts=[artifact(2, 90, 1)], caches=[cache(3, 30)])
        env = Env(fake)
        code, out = env.main()
        self.assertEqual(code, 0, out)
        self.assertGreaterEqual(len(env.sleeps), len(fake.calls))
        self.assertTrue(all(delay > 0 for delay in env.sleeps))
        self.assertEqual(fake.auth, {f"Bearer {TOKEN}"})
        self.assertNotIn(TOKEN, out)

    def test_delete_of_an_already_gone_item_is_success_and_hard_failure_is_counted(self):
        fake = FakeGitHub(runs=[run_(1, 90), run_(2, 90)])
        fake.canned[("DELETE", f"/repos/{REPO}/actions/runs/1")] = [(404, {}, b"{}")]
        fake.canned[("DELETE", f"/repos/{REPO}/actions/runs/2")] = [(422, {}, b'{"message":"nope"}')]
        code, out = Env(fake).main()
        self.assertEqual(code, 1, out)
        self.assertIn("already gone", out)
        attempts = fake.deleted("runs")
        self.assertIn(f"/repos/{REPO}/actions/runs/2", attempts)
        self.assertEqual(attempts.count(f"/repos/{REPO}/actions/runs/2"), 1, "a hard failure is not retried")

    def test_429_is_retried_after_the_server_wait(self):
        fake = FakeGitHub(runs=[run_(1, 90)])
        fake.canned[("DELETE", f"/repos/{REPO}/actions/runs/1")] = [(429, {"Retry-After": "7"}, b"{}")]
        env = Env(fake)
        code, out = env.main()
        self.assertEqual(code, 0, out)
        self.assertIn(7.0, env.sleeps)
        self.assertEqual(len(fake.deleted("runs")), 2)
        self.assertEqual(fake.runs, {})

    def test_403_rate_limit_is_retried_but_plain_403_is_not(self):
        limited = FakeGitHub(runs=[run_(1, 90)])
        limited.canned[("DELETE", f"/repos/{REPO}/actions/runs/1")] = [
            (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(time.time()) + 5)}, b"{}")]
        code, out = Env(limited).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(limited.runs, {})
        plain = FakeGitHub(runs=[run_(1, 90)])
        plain.canned[("GET", f"/repos/{REPO}/actions/runs")] = [
            (403, {}, b'{"message":"Resource not accessible by integration"}')]
        code, out = Env(plain).main()
        self.assertEqual(code, 1, out)
        self.assertEqual(len([c for c in plain.calls if c[0] == "GET"]), 1)

    def test_persistent_rate_limit_stops_the_run_with_exit_3(self):
        module = load()
        fake = FakeGitHub(runs=[run_(1, 90), run_(2, 90)])
        fake.canned[("DELETE", f"/repos/{REPO}/actions/runs/1")] = [(429, {"Retry-After": "1"}, b"{}")] * 10
        env = Env(fake)
        code, out = env.main(module=module)
        self.assertEqual(code, 3, out)
        self.assertEqual(len(fake.deleted("runs")), module.ATTEMPTS + 1)
        self.assertIn(2, fake.runs, "no further deletion once stopped")

    def test_rate_limit_wait_beyond_the_cap_stops_instead_of_sleeping(self):
        fake = FakeGitHub(runs=[run_(1, 90)])
        fake.canned[("GET", f"/repos/{REPO}/actions/runs")] = [(429, {"Retry-After": "86400"}, b"{}")]
        env = Env(fake)
        code, _ = env.main()
        self.assertEqual(code, 3)
        self.assertNotIn(86400.0, env.sleeps)

    def test_server_errors_are_retried_with_backoff(self):
        fake = FakeGitHub(runs=[run_(1, 90)])
        fake.canned[("DELETE", f"/repos/{REPO}/actions/runs/1")] = [(502, {}, b""), (0, {}, b"")]
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.runs, {})

    def test_malformed_configuration_aborts_before_any_call(self):
        for env in ({"KEEP_RUN_IDS": "12,abc"}, {"KEEP_SHAS": "zz"}, {"KEEP_SHAS": "abc"},
                    {"GITHUB_TOKEN": ""}, {"GITHUB_REPOSITORY": "not-a-repo"},
                    {"GITHUB_API_URL": "http://api.github.com"}):
            with self.subTest(env=env):
                fake = FakeGitHub(runs=[run_(1, 90)])
                code, _ = Env(fake, **env).main()
                self.assertEqual(code, 2)
                self.assertEqual(fake.calls, [])

    def test_budget_bounds_deletions_per_invocation(self):
        fake = FakeGitHub(runs=[run_(i, 90) for i in range(1, 8)])
        code, out = Env(fake).main("--max-deletes", "3")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(fake.runs), 4)

    def test_workflow_grants_only_the_narrow_token_scopes_and_no_pat(self):
        text = (ROOT / ".github/workflows/retention.yml").read_text()
        self.assertNotIn("YUETO_CI_PAT", text)
        self.assertEqual(set(re.findall(r"secrets\.(\w+)", text)), {"GITHUB_TOKEN"})
        expected = {"actions", "packages"} if (ROOT / "scripts/ghcr-retention.py").exists() else {"actions"}
        self.assertEqual(set(re.findall(r"^\s+(\w+): (?:write|admin)$", text, re.M)), expected)

    def test_the_script_really_executes_as_a_program(self):
        # importlib-based tests stay green if the __main__ guard is removed; run the file itself.
        result = subprocess.run([sys.executable, str(SCRIPT)], env={"PATH": "/usr/bin:/bin"}, text=True,
                                capture_output=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("GITHUB_TOKEN is required", result.stderr)


class MutationChecks(unittest.TestCase):
    """The guards must be load-bearing: neutralise each and the kept item is deleted."""

    def test_kept_run_id_is_deleted_when_the_keep_guard_is_removed(self):
        module = load()
        module.Keep.run_kept = lambda self, run_id, sha: ""
        fake = FakeGitHub(runs=[run_(10, 90)], artifacts=[artifact(100, 90, 10)])
        Env(fake, KEEP_RUN_IDS="10").main(module=module)
        self.assertEqual((fake.runs, fake.artifacts), ({}, {}))

    def test_incomplete_run_is_deleted_when_the_status_guard_is_removed(self):
        module = load()
        real = module.run_keep_reason
        module.run_keep_reason = lambda run, now, keep: real({**run, "status": "completed"}, now, keep)
        fake = FakeGitHub(runs=[run_(4, 90, status="in_progress")])
        Env(fake).main(module=module)
        self.assertEqual(fake.runs, {})

    def test_old_items_survive_when_the_age_rule_is_inverted(self):
        module = load()
        module.RUN_RETENTION_DAYS = 100000
        fake = FakeGitHub(runs=[run_(1, 90)], artifacts=[artifact(2, 90, 1)])
        Env(fake).main(module=module)
        self.assertEqual(set(fake.runs), {1})
        self.assertEqual(set(fake.artifacts), {2})


if __name__ == "__main__":
    unittest.main()
