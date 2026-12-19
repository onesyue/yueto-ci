"""Offline replay receipt and controller boundary checks."""
import importlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    hosted = importlib.import_module('ci_check_hosted')
    local = importlib.import_module('ci_check_local')
    prepared = importlib.import_module('ci_check_prepared')


class ReplayDiagnostics(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name)
        self.roles = ['ordinary-001', 'native', 'join']
        self.plan = {'validation_only': True, 'mode': 'sharded', 'validation_matrix': [
            {'validation': 'yueops', 'ops_role': role} for role in self.roles[:-1]
        ]}
        self.execution = {'complete': True, 'roles': self.roles, 'exit_codes': dict.fromkeys(self.roles, 0)}
        self.result = {'schema': 1, 'complete': True, 'status': 'VALIDATION_PASSED', 'exit_code': 0,
                       'cli_exit_code': 0}
        self.commits = dict.fromkeys(('source', 'board', 'policy', 'base'), 'a' * 40)

    def write(self, name, value):
        path = self.output / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def replay(self):
        self.write('admission.json', self.plan)
        self.write('local/execution.json', self.execution)
        (self.output / 'local/failures.txt').write_text('')
        self.write('hosted-result.json', self.result)

    def test_diagnostic_cli_is_read_only_and_secret_free(self):
        self.replay()
        checkouts = self.output / 'checkouts.private'
        checkouts.mkdir()
        self.write('prepared.json', {
            'schema': 1, 'checkouts': str(checkouts), 'identities': self.commits,
            'default_branches': {key: self.commits[key] for key in ('source', 'board', 'policy')},
        })
        before = {p: p.read_bytes() for p in self.output.rglob('*') if p.is_file()}
        for check in ('local', 'hosted', 'prepared'):
            command = [sys.executable, '-B', str(SCRIPTS / 'ci_check_hosted.py'),
                       '--diagnose', check, '--output', str(self.output)]
            result = subprocess.run(command, env={'GH_TOKEN': 'private', 'PATH': ''},
                                    capture_output=True, text=True, timeout=10, check=False)
            self.assertEqual((result.returncode, result.stderr), (0, ''))
            summary = json.loads(result.stdout)
            self.assertEqual(set(summary), {'check', 'ok', 'counts', 'hints'})
            self.assertEqual((summary['check'], summary['ok'], summary['hints']), (check, True, []))
            self.assertNotIn('private', result.stdout)
            self.assertNotIn(str(self.output), result.stdout)
        self.assertEqual(before, {p: p.read_bytes() for p in self.output.rglob('*') if p.is_file()})

    def test_contradictory_pass_is_rejected_by_diagnosis_and_cleanup(self):
        self.replay()
        for change in ({'cli_exit_code': 1}, {'cli_exit_code': False}, {'exit_code': False},
                       {'problem': 'private'}, {'cleanup_problems': ['private']}, {'complete': False}):
            self.write('hosted-result.json', self.result | change)
            self.assertFalse(hosted.diagnostic_summary(self.output)['ok'])
            self.assertEqual(hosted.finalize(self.output), 2)
        self.write('hosted-result.json', self.result | {'status': 'VALIDATION_FAILED', 'exit_code': 1,
                                                       'cli_exit_code': 1})
        self.assertEqual(hosted.finalize(self.output), 0)  # Cleanup succeeded, validation failed.
        self.assertFalse(hosted.diagnostic_summary(self.output)['ok'])

    def test_failed_roles_and_cleanup_are_counted_without_echoing_receipts(self):
        self.roles[0] = 'secret-role'
        self.plan['validation_matrix'][0]['ops_role'] = self.roles[0]
        self.execution['exit_codes'] = {'join': 1, 'native': 0, 'secret-role': 255}
        self.result.update(status='INFRASTRUCTURE_FAILED', exit_code=2, problem='secret-token',
                           cleanup_problems=['secret-path'], session_cleanup_problem='secret-command')
        self.replay()
        (self.output / 'local/failures.txt').write_text('secret-node\n')
        summary = hosted.diagnostic_summary(self.output)
        self.assertFalse(summary['ok'])
        self.assertEqual(summary['counts'], {'expected': 3, 'recorded': 3, 'failed': 2, 'cleanup_problems': 2})
        self.assertNotIn('secret', json.dumps(summary))
        self.assertEqual(summary['hints'], sorted(summary['hints']))
        self.execution['exit_codes'] = dict(reversed(self.execution['exit_codes'].items()))
        self.write('local/execution.json', self.execution)
        self.assertEqual(hosted.diagnostic_summary(self.output), summary)

    def test_missing_and_malformed_receipts_are_not_success(self):
        for module in (hosted, local, prepared):
            result = module.diagnostic_summary(self.output / 'missing')
            self.assertFalse(result['ok'])
            self.assertTrue(result['hints'])
        self.assertFalse((self.output / 'missing').exists())
        self.replay()
        for bad in (None, [], {'schema': True}, {'schema': 1, 'checkouts': ['secret']}):
            self.replay()
            for module, name in ((hosted, 'hosted-result.json'), (prepared, 'prepared.json'),
                                 (local, 'local/execution.json')):
                self.write(name, bad)
                summary = module.diagnostic_summary(self.output)
                self.assertFalse(summary['ok'])
                self.assertNotIn('secret', json.dumps(summary))
        self.assertFalse(hosted.completed(self.output))

    def test_admission_errors_precede_docker_and_directory_creation(self):
        admission = self.output / 'admission.json'
        destination = self.output / 'local'
        bad_rows = [None, {}, {'validation': 'yueops', 'ops_role': []}]
        bad_rows.extend({'validation': 'yueops', 'ops_role': role} for role in ('join', 'native', '../'))
        with patch.object(local.subprocess, 'run') as docker:
            for row in bad_rows:
                self.write('admission.json', self.plan | {'validation_matrix': [*self.plan['validation_matrix'], row]})
                with self.assertRaisesRegex(ValueError, 'matrix|role'):
                    local.run(self.output, self.output, self.output, admission, destination, 'a' * 40)
            self.write('admission.json', self.plan)
            with self.assertRaisesRegex(ValueError, 'identity'):
                local.run(self.output, self.output, self.output, admission, destination, 'a' * 40)
            docker.assert_not_called()
        self.assertFalse(destination.exists())

    def test_partial_invalid_and_contradictory_evidence(self):
        self.replay()
        self.assertTrue(hosted.completed(self.output))
        (self.output / 'local/failures.txt').write_text('private\n')
        self.assertFalse(hosted.diagnostic_summary(self.output)['ok'])
        self.execution['exit_codes'].pop('join')
        self.write('local/execution.json', self.execution)
        self.assertFalse(hosted.completed(self.output))
        self.assertEqual(local.diagnostic_summary(self.output)['counts']['recorded'], 2)
        for code in (False, -1, 256, '0', None):
            self.execution['exit_codes']['join'] = code
            self.write('local/execution.json', self.execution)
            self.assertFalse(hosted.completed(self.output))
        self.execution['exit_codes']['join'] = 0
        self.write('local/execution.json', self.execution | {'roles': sorted(self.roles)})
        self.assertFalse(hosted.completed(self.output))

    def test_malformed_prepared_receipt_never_claims(self):
        receipt = self.write('prepared.json', {'schema': 1, 'identities': self.commits, 'checkouts': None,
                                               'default_branches': dict.fromkeys(('source', 'board', 'policy'), 'b' * 40)})
        with patch.object(prepared, 'git') as git, self.assertRaises(ValueError):
            prepared.claim(receipt, self.output, self.commits)
        git.assert_not_called()

    def test_invalid_timeout_never_launches_the_controller(self):
        with patch.object(hosted.subprocess, 'Popen') as popen:
            for i, budget in enumerate((0, -1, False, float('nan'), float('inf'))):
                path = self.output / str(i)
                self.assertEqual(hosted.run('a' * 40, 'b' * 40, 'c' * 40, path, timeout_seconds=budget), 2)
                result = json.loads((path / 'hosted-result.json').read_text())
                self.assertEqual(result['status'], 'INFRASTRUCTURE_FAILED')
                self.assertIn('time budget', result['problem'])
                self.assertIsNone(result['timeout_seconds'])
            popen.assert_not_called()

    def test_corrupt_result_and_session_do_not_skip_cleanup(self):
        (self.output / 'hosted-result.json').write_text('{')
        self.write('controller-session.json', {'pid': 99, 'output': str(self.output), 'identity': []})
        with patch.object(hosted.os, 'killpg') as signal, patch.object(hosted, 'cleanup_containers') as cleanup:
            self.assertEqual(hosted.finalize(self.output), 2)
            signal.assert_not_called()
            cleanup.assert_called_once_with(self.output)
        self.assertEqual(len(hosted.read_result(self.output)['cleanup_problems']), 1)

    def test_cleanup_reports_corrupt_containers_in_stable_order(self):
        for name in ('z', 'a'):
            (self.output / 'local' / name).mkdir(parents=True)
            self.write(f'local/{name}/container.json', [])
        with patch.object(hosted.subprocess, 'run') as docker, self.assertRaises(ValueError) as failure:
            hosted.cleanup_containers(self.output)
        docker.assert_not_called()
        self.assertRegex(str(failure.exception), 'a/container.*z/container')

    def test_created_container_is_removed_on_receipt_or_wait_failure(self):
        container = 'b' * 64
        for receipt, status, error in ((self.output, '0', OSError), (self.output / 'receipt', '256', ValueError),
                                       (self.output / 'receipt', subprocess.TimeoutExpired('wait', 1),
                                        subprocess.TimeoutExpired)):
            with patch.object(local.subprocess, 'check_output', side_effect=[container, status]) as command, \
                    patch.object(local.subprocess, 'run') as docker, self.assertRaises(error):
                local.execute_container(['docker', 'create'], self.output / 'log', receipt)
            self.assertEqual(docker.call_args.args[0], ['docker', 'rm', '--force', container])
            if error is subprocess.TimeoutExpired:
                self.assertEqual(command.call_args.kwargs['timeout'], local.DOCKER_WAIT_TIMEOUT_SECONDS)
