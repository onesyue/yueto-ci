#!/usr/bin/env python3
"""Thin workflow adapter: preserve phase status and whitelist optional outputs."""
from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

# Prepare may emit only this layout. There is no per-app fallback.
FRONTEND_LAYOUT = 'workspace'


class ResultError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def read_result(path: Path, role: str, phase: str, status: int) -> str:
    expected = f'layout={FRONTEND_LAYOUT}\n' if phase == 'prepare' else (
        'visual=compared\n' if (role, phase) == ('e2e', 'test') else None)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if expected and status == 0:
            raise ResultError('missing_result', 'successful phase did not produce its required result') from None
        return ''
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ResultError('unreadable_result', 'phase result must be a regular file')
        data = handle.read(257)
    if expected is None or data != expected.encode('ascii'):
        truncated = expected and expected.encode('ascii').startswith(data)
        raise ResultError('truncated_result' if truncated else 'invalid_result', 'invalid phase result')
    return expected


_HINTS = {
    'phase_passed': 'Use the workflow conclusion for the overall validation verdict.',
    'phase_failed': 'Inspect the first failing command in the phase log.',
    'missing_result': 'Recover the required prepare layout or e2e test visual result file.',
    'truncated_result': 'Restore the complete phase result including its final newline.',
    'invalid_result': 'Check the phase and keep only its single allowed key and value.',
    'unreadable_result': 'Supply a readable regular result file without symlinks.',
}


def phase_summary(path: Path, role: str, phase: str, status: int) -> dict:
    """Inspect a saved result without running source code or writing workflow outputs."""
    value = ''
    try:
        value = read_result(path, role, phase, status)
        code = 'phase_failed' if status else 'phase_passed'
    except ResultError as error:
        code = error.code
    except OSError:
        code = 'unreadable_result'
    return {
        'role': role, 'phase': phase, 'phase_status': status,
        'exit_code': status or (0 if code == 'phase_passed' else 2),
        'reason_code': code, 'hint': _HINTS[code],
        'result': dict([value.rstrip('\n').split('=', 1)]) if value else {},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('role', choices=('frontends', 'components', 'e2e'))
    parser.add_argument('--frontend-phase', required=True, choices=('prepare', 'lint', 'test', 'design'))
    parser.add_argument('--json', action='store_true',
                        help='Offline only: supply --result PATH and --status CODE instead of source policy temp')
    if '--json' in sys.argv[1:]:
        parser.add_argument('--result', required=True, type=Path)
        parser.add_argument('--status', required=True, type=int, choices=range(256), metavar='CODE')
        args = parser.parse_args()
        summary = phase_summary(args.result, args.role, args.frontend_phase, args.status)
        print(json.dumps(summary, sort_keys=True))
        return summary['exit_code']
    parser.add_argument('source', type=Path)
    parser.add_argument('policy', type=Path)
    parser.add_argument('temp', type=Path)
    parser.add_argument('--database-adapter', choices=('loopback', 'github-service'))
    args = parser.parse_args()
    status = 2
    try:
        with tempfile.TemporaryDirectory(prefix='board-frontend.', dir=args.temp.resolve()) as directory:
            result = Path(directory) / 'result'
            command = ['bash', str(args.policy.resolve() / 'scripts/board-validation.sh'), args.role,
                       str(args.source.resolve()), str(args.policy.resolve()), str(args.temp.resolve()),
                       '--frontend-phase', args.frontend_phase, '--result', str(result)]
            if args.database_adapter:
                command += ['--database-adapter', args.database_adapter]
            environment = dict(os.environ)
            # Source stdout is never parsed and cannot write workflow outputs.
            environment.pop('GITHUB_OUTPUT', None)
            status = subprocess.run(command, env=environment, check=False).returncode
            status = status if status >= 0 else 128 - status
            value = read_result(result, args.role, args.frontend_phase, status)
            if value and os.environ.get('GITHUB_OUTPUT'):
                with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                    output.write(value)
    except (OSError, ValueError) as error:
        print(f'board-validation-output: {error}', file=sys.stderr)
        return status or 2
    return status


if __name__ == '__main__':
    raise SystemExit(main())
