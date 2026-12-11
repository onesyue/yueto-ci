"""K66 (2026-12-03): the required check 'policy tests + workflow lint' must exist
on the exact SHA before yt-push updates master. Owner policy forbids pull
requests, so it has to come from a lane-branch push run."""
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class PolicyCiLaneTrigger(unittest.TestCase):
    def test_lane_push_runs_the_required_check(self) -> None:
        workflow = yaml.safe_load((ROOT / ".github/workflows/policy-ci.yml").read_text())
        on = workflow.get("on", workflow.get(True))
        self.assertEqual(on["push"], {"branches": ["master", "lane/**"]})
        job = workflow["jobs"]["policy"]
        self.assertEqual(job["name"], "policy tests + workflow lint")
        # The job must run for push events (only dispatch is excluded).
        self.assertEqual(job["if"], "github.event_name != 'workflow_dispatch' && !cancelled()")
        self.assertEqual(job["needs"], "selected-toolchain")
        result_step = next(step for step in job["steps"] if "TOOLCHAIN_RESULT" in step.get("env", {}))
        self.assertEqual(result_step["env"]["TOOLCHAIN_RESULT"], "${{ needs.selected-toolchain.result }}")
        self.assertEqual(result_step["run"], 'test "$TOOLCHAIN_RESULT" = success')


if __name__ == "__main__":
    unittest.main()
