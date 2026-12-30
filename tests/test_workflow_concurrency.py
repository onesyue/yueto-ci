"""t1520u: no workflow may stack runs. Every workflow has one concurrency group;
PR/push-triggered checks supersede older runs of the same ref; publishing and
production workflows never interrupt a run in flight; scheduled cron triggers
never collide on the same UTC minute or stack into a single concurrency group."""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / '.github' / 'workflows').glob('*.yml'))
# Publishing or production-side effects: a cancel mid-run could leave a half
# retagged image or a half-written report, so these queue instead.
NEVER_INTERRUPT = {'build.yml', 'ci-toolchain.yml', 'alert-chain-deadman.yml', 'board-visual-capture.yml',
                   'client-core-matrix.yml', 'hy2-probe.yml', 'image-rescan.yml', 'retention.yml',
                   'weekly-scan-deadman.yml', 'weekly-vuln-sbom.yml', 'yueops-master-validate.yml',
                   'yueops-visual-capture.yml'}


def load(path: Path) -> dict:
    data = yaml.safe_load(path.read_text())
    data['on'] = data.pop(True, data.get('on'))
    return data


def _expand_cron_field(field: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in field.split(','):
        base, sep, step_raw = part.partition('/')
        step = int(step_raw) if sep else 1
        if step < 1:
            raise ValueError(f'non-positive cron step in {field!r}')
        if base == '*':
            start, end = low, high
        elif '-' in base:
            start_s, end_s = base.split('-', 1)
            start, end = int(start_s), int(end_s)
        else:
            start = end = int(base)
            if sep:
                end = high
        if not (low <= start <= end <= high):
            raise ValueError(f'cron field out of range: {field!r}')
        values.update(range(start, end + 1, step))
    return values


def weekly_cron_slots(expr: str) -> set[tuple[int, int, int]]:
    """Expand a 5-field UTC cron expression to (dow 0..6, hour 0..23, minute 0..59).

    Only schedules with wildcard day-of-month and month are supported here.
    """
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f'expected 5-field cron expression: {expr!r}')
    minute_f, hour_f, dom_f, month_f, dow_f = parts
    if dom_f != '*' or month_f != '*':
        raise ValueError(f'unexpected day-of-month/month restriction: {expr!r}')
    minutes = _expand_cron_field(minute_f, 0, 59)
    hours = _expand_cron_field(hour_f, 0, 23)
    raw_dows = _expand_cron_field(dow_f, 0, 7)
    dows = {0 if day == 7 else day for day in raw_dows}
    return {(day, hour, minute) for day in dows for hour in hours for minute in minutes}


def scheduled_cron_collisions(schedules: dict[str, list[str]]) -> list[str]:
    """Return human-readable collisions where two cron triggers share a UTC minute."""
    seen: dict[tuple[int, int, int], list[tuple[str, str]]] = {}
    for workflow_name, crons in sorted(schedules.items()):
        for cron in crons:
            for slot in weekly_cron_slots(cron):
                seen.setdefault(slot, []).append((workflow_name, cron))
    collisions: list[str] = []
    for slot, owners in sorted(seen.items()):
        if len(owners) > 1:
            day, hour, minute = slot
            joined = ', '.join(f'{wf} ({expr})' for wf, expr in owners)
            collisions.append(f'dow={day} {hour:02d}:{minute:02d} UTC: {joined}')
    return collisions


def _slot_minute(slot: tuple[int, int, int]) -> int:
    day, hour, minute = slot
    return (day * 24 + hour) * 60 + minute


def daily_window_overlaps(
    producer_cron: str,
    producer_timeout_minutes: int,
    consumer_cron: str,
) -> list[tuple[int, int, int]]:
    """Return consumer trigger slots falling inside [start, start + timeout] of producer."""
    week_minutes = 7 * 24 * 60
    producer_starts = sorted(_slot_minute(slot) for slot in weekly_cron_slots(producer_cron))
    overlaps: list[tuple[int, int, int]] = []
    for slot in sorted(weekly_cron_slots(consumer_cron)):
        target = _slot_minute(slot)
        for start in producer_starts:
            delta = (target - start) % week_minutes
            if delta <= producer_timeout_minutes:
                overlaps.append(slot)
                break
    return overlaps


class WorkflowConcurrency(unittest.TestCase):
    def test_every_workflow_has_one_group(self):
        self.assertTrue(WORKFLOWS)
        for path in WORKFLOWS:
            with self.subTest(workflow=path.name):
                concurrency = load(path).get('concurrency')
                self.assertIsInstance(concurrency, dict, 'missing top-level concurrency')
                self.assertTrue(str(concurrency.get('group', '')).strip())

    def test_pr_checks_supersede_older_runs_of_the_same_ref(self):
        for path in WORKFLOWS:
            data = load(path)
            if path.name in NEVER_INTERRUPT or 'pull_request' not in (data['on'] or {}):
                continue
            with self.subTest(workflow=path.name):
                concurrency = data['concurrency']
                self.assertIn('github.ref', concurrency['group'])
                self.assertIn(concurrency['cancel-in-progress'],
                              (True, "${{ github.event_name != 'workflow_dispatch' }}"))

    def test_publishing_workflows_never_interrupt(self):
        for name in sorted(NEVER_INTERRUPT):
            with self.subTest(workflow=name):
                self.assertIs(load(ROOT / '.github' / 'workflows' / name)['concurrency']['cancel-in-progress'], False)

    def test_every_scheduled_workflow_is_in_never_interrupt(self):
        for path in WORKFLOWS:
            data = load(path)
            if 'schedule' in (data['on'] or {}):
                with self.subTest(workflow=path.name):
                    self.assertIn(path.name, NEVER_INTERRUPT)

    def test_scheduled_workflows_have_no_exact_minute_or_window_collisions(self):
        schedules: dict[str, list[str]] = {}
        workflows: dict[str, dict] = {}
        for path in WORKFLOWS:
            data = load(path)
            workflows[path.name] = data
            entries = (data['on'] or {}).get('schedule') or []
            if entries:
                schedules[path.name] = [item['cron'] for item in entries]
        self.assertGreaterEqual(len(schedules), 6)
        self.assertEqual(scheduled_cron_collisions(schedules), [])

        # Multi-schedule workflows must isolate concurrency per schedule so
        # independent jobs cannot block or cancel each other's queued runs.
        for name, crons in schedules.items():
            if len(crons) > 1:
                with self.subTest(workflow=name):
                    group = str(workflows[name]['concurrency']['group'])
                    self.assertIn('github.event.schedule', group)

        # yueops-master-validate runs one hourly schedule; a second catch-all
        # inside the 90m timeout window would queue and be cancelled by the next tick.
        self.assertEqual(schedules['yueops-master-validate.yml'], ['7 * * * *'])

        # weekly-scan-deadman and Sunday retention must not start inside the
        # active timeout windows of image-rescan or weekly-vuln-sbom jobs.
        rescan_cron = schedules['image-rescan.yml'][0]
        rescan_timeout = int(workflows['image-rescan.yml']['jobs']['scan']['timeout-minutes'])
        weekly_jobs = workflows['weekly-vuln-sbom.yml']['jobs']
        head_scan_cron = schedules['weekly-vuln-sbom.yml'][0]
        head_scan_timeout = int(weekly_jobs['head-scan']['timeout-minutes'])
        report_cron = schedules['weekly-vuln-sbom.yml'][1]
        report_timeout = int(weekly_jobs['report']['timeout-minutes'])
        deadman_cron = schedules['weekly-scan-deadman.yml'][0]
        deadman_timeout = int(workflows['weekly-scan-deadman.yml']['jobs']['deadman']['timeout-minutes'])
        retention_cron = schedules['retention.yml'][0]

        self.assertEqual(daily_window_overlaps(rescan_cron, rescan_timeout, head_scan_cron), [])
        self.assertEqual(daily_window_overlaps(report_cron, report_timeout, rescan_cron), [])
        self.assertEqual(daily_window_overlaps(report_cron, report_timeout, head_scan_cron), [])
        self.assertEqual(daily_window_overlaps(head_scan_cron, head_scan_timeout, deadman_cron), [])
        self.assertEqual(daily_window_overlaps(rescan_cron, rescan_timeout, deadman_cron), [])
        self.assertEqual(daily_window_overlaps(head_scan_cron, head_scan_timeout, retention_cron), [])
        self.assertEqual(daily_window_overlaps(deadman_cron, deadman_timeout, retention_cron), [])

    def test_collision_detectors_reject_exact_minute_and_window_overlaps(self):
        # Negative controls: the historical collisions must fail loudly.
        self.assertTrue(
            scheduled_cron_collisions({
                'weekly-vuln-sbom.yml': ['17 3 * * *', '17 3 * * 1'],
            })
        )
        self.assertTrue(
            scheduled_cron_collisions({
                'alert-chain-deadman.yml': ['17,47 * * * *'],
                'image-rescan.yml': ['17 2 * * *'],
            })
        )
        self.assertTrue(daily_window_overlaps('17 3 * * *', 140, '17 4 * * *'))
        self.assertTrue(daily_window_overlaps('17 3 * * *', 140, '23 4 * * 0'))


if __name__ == '__main__':
    unittest.main()
