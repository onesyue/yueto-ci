#!/usr/bin/env python3
"""Thin workflow adapter: preserve phase status and whitelist optional outputs."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

# Prepare may emit only this layout. There is no per-app fallback.
FRONTEND_LAYOUT = 'workspace'


def read_result(path: Path, role: str, phase: str, status: int) -> str:
    allowed = {f'layout={FRONTEND_LAYOUT}\n'} if phase == 'prepare' else (
        {'visual=compared\n'} if (role, phase) == ('e2e', 'test') else set())
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if allowed and status == 0:
            raise ValueError('successful phase did not produce its required result') from None
        return ''
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('phase result must be a regular file')
        data = handle.read(257)
    result = data.decode('ascii')
    if result not in allowed:
        raise ValueError('invalid phase result')
    return result


def shell_status(code: int) -> int:
    if not -127 <= code <= 255:
        raise ValueError('invalid phase exit code')
    return code if code >= 0 else 128 - code


def summarize(path: Path, role: str, phase: str, code: int) -> int:
    status = 2
    result = None
    try:
        status = shell_status(code)
        result = read_result(path, role, phase, status).rstrip('\n') or None
    except (OSError, ValueError) as error:
        print(f'board-validation-output: {error}', file=sys.stderr)
        status = status or 2
    print(json.dumps({'role': role, 'phase': phase, 'exit_code': status, 'result': result}, sort_keys=True))
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('role', choices=('frontends', 'components', 'e2e'))
    parser.add_argument('source', type=Path, nargs='?')
    parser.add_argument('policy', type=Path, nargs='?')
    parser.add_argument('temp', type=Path, nargs='?')
    parser.add_argument('--frontend-phase', required=True, choices=('prepare', 'lint', 'test', 'design'))
    parser.add_argument('--database-adapter', choices=('loopback', 'github-service'))
    parser.add_argument('--summary-json', type=Path, metavar='RESULT',
                        help='read an existing phase result offline without running validation')
    parser.add_argument('--exit-code', type=int, help='original phase status for --summary-json')
    args = parser.parse_args()
    if args.summary_json is not None:
        if args.source is not None or args.database_adapter or args.exit_code is None:
            parser.error('--summary-json requires only role, --frontend-phase and --exit-code')
        return summarize(args.summary_json, args.role, args.frontend_phase, args.exit_code)
    if args.temp is None or args.exit_code is not None:
        parser.error('execution requires source, policy and temp without --exit-code')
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
            status = shell_status(subprocess.run(command, env=environment, check=False).returncode)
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
