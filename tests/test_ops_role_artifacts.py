import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from pytest_shards.artifacts import select


class OpsRoleArtifacts(unittest.TestCase):
    def setUp(self):
        self.policy = "a" * 40
        self.admission = {
            "identity": {
                "run_id": "42",
                "run_attempt": "1",
                "policy_revision": self.policy,
            },
            "mode": "sharded",
            "validation_matrix": [
                {"validation": "yueops", "ops_role": role}
                for role in ("native", "serial")
            ]
            + [{"validation": "yueboard", "board_role": "quality"}],
        }
        self.artifacts = [
            {
                "name": f"ops-shard-42-{attempt}-{role}",
                "expired": False,
                "id": 10 * attempt + i,
                "created_at": f"2026-12-11T09:0{attempt}:17Z",
                "digest": "sha256:" + "b" * 64,
                "workflow_run": {"id": 42, "head_sha": self.policy},
            }
            for attempt in (1, 2)
            for i, role in enumerate(("native", "serial"), 1)
        ]

    def job(self, role, attempt, projected_attempt=None):
        step = {
            "name": f"Retain owned Ops evidence even after failure (attempt {attempt})",
            "number": 43,
            "status": "completed",
            "conclusion": "success",
            "started_at": f"2026-12-11T09:0{attempt}:10Z",
            "completed_at": f"2026-12-11T09:0{attempt}:30Z",
        }
        return {
            "run_id": 42,
            "run_attempt": projected_attempt or attempt,
            "name": "validate-yueops-" + role,
            "id": (projected_attempt or attempt) * 100 + (1 if role == "serial" else 2),
            "status": "completed",
            "conclusion": "success",
            "head_sha": self.policy,
            "steps": [step],
        }

    def selection(self, jobs, artifacts=None, current=2, builds=()):
        return select(
            self.admission,
            jobs,
            self.artifacts if artifacts is None else artifacts,
            current,
            builds,
        )

    def test_first_retained_jobs_and_complete_reruns(self):
        # In real run 48756212034, the failed-jobs retry projected successful jobs
        # under new job IDs and run_attempt=2 with their original executed steps.
        for plan, current, native, serial in [(1, 1, 1, 1), (1, 2, 1, 2), (2, 2, 2, 2)]:
            self.admission["identity"]["run_attempt"] = str(plan)
            chosen = self.selection(
                [
                    self.job("native", native, current),
                    self.job("serial", serial, current),
                ],
                current=current,
            )
            self.assertEqual(
                [chosen[r]["artifact_id"] for r in ("native", "serial")],
                [10 * native + 1, 10 * serial + 2],
            )
            self.assertEqual(chosen["native"]["latest_job_id"], 100 * current + 2)
            self.assertEqual(chosen["native"]["attempt"], str(native))

    def test_missing_expired_duplicate_or_wrong_identity_is_refused(self):
        jobs = [self.job("native", 1), self.job("serial", 2)]
        for change in (
            "missing",
            "expired",
            "duplicate",
            "wrong-run",
            "wrong-policy",
            "future",
            "cancelled",
            "duplicate-job",
            "before-plan",
            "no-upload",
            "unsuccessful-upload",
            "wrong-time",
            "wrong-digest",
            "wrong-artifact-run",
            "wrong-artifact-policy",
        ):
            with self.subTest(change=change):
                selected, items = copy.deepcopy(jobs), copy.deepcopy(self.artifacts)
                self.admission["identity"]["run_attempt"] = "1"
                if change == "missing":
                    items.pop()
                if change == "expired":
                    items[-1]["expired"] = True
                if change == "duplicate":
                    items.append(items[-1])
                if change == "wrong-run":
                    selected[-1]["run_id"] = 99
                if change == "wrong-policy":
                    selected[-1]["head_sha"] = "b" * 40
                if change == "future":
                    selected[-1]["run_attempt"] = 3
                if change == "cancelled":
                    selected[-1]["conclusion"] = "cancelled"
                if change == "duplicate-job":
                    selected.append(selected[-1])
                if change == "before-plan":
                    self.admission["identity"]["run_attempt"] = "2"
                if change == "no-upload":
                    selected[-1]["steps"].clear()
                if change == "unsuccessful-upload":
                    selected[-1]["steps"][0]["conclusion"] = "failure"
                if change == "wrong-time":
                    items[-1]["created_at"] = items[0]["created_at"]
                if change == "wrong-digest":
                    items[-1]["digest"] = None
                if change == "wrong-artifact-run":
                    items[-1]["workflow_run"]["id"] = 43
                if change == "wrong-artifact-policy":
                    items[-1]["workflow_run"]["head_sha"] = "b" * 40
                with self.assertRaises(ValueError):
                    self.selection(selected, items)

    def test_latest_failed_role_never_uses_green_predecessor(self):
        jobs = [self.job("native", 1), self.job("serial", 2)]
        jobs[-1]["conclusion"] = "failure"
        with self.assertRaises(ValueError):
            self.selection(jobs)
        jobs[-1]["steps"].append(
            {"name": "Owned pytest verdict for yueops-web", "conclusion": "failure"}
        )
        builds = [{"service": "yueops-web", "validation": "yueops"}]
        latest = self.selection(jobs, builds=builds)["serial"]
        self.assertEqual(
            (latest["artifact_id"], latest["job_conclusion"]), (22, "failure")
        )
        with self.assertRaises(ValueError):
            self.selection(jobs, self.artifacts[:-1])
