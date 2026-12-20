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
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('phase result must be a regular file')
        data = handle.read(257)
    for result in allowed:
        if data == result.encode('ascii'):
            return result
    raise ValueError('invalid phase result')


def diagnostic(stage: str, code: int, **details: object) -> int:
    print(json.dumps({'check': 'board-validation-output', 'stage': stage, 'ok': code == 0,
                      'exit_code': code, 'details': details}, sort_keys=True))
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error='--json' not in sys.argv[1:])
    parser.add_argument('role', choices=('frontends', 'components', 'e2e'))
    parser.add_argument('source', type=Path)
    parser.add_argument('policy', type=Path)
    parser.add_argument('temp', type=Path)
    parser.add_argument('--frontend-phase', required=True, choices=('prepare', 'lint', 'test', 'design'))
    parser.add_argument('--database-adapter', choices=('loopback', 'github-service'))
    parser.add_argument('--json', action='store_true', help='Run the phase and report its validated result as JSON')
    try:
        args = parser.parse_args()
    except argparse.ArgumentError:
        return diagnostic('arguments', 2, error='invalid arguments')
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
            # In JSON mode only the validated result may reach the diagnostic stream.
            sink = subprocess.DEVNULL if args.json else None
            status = subprocess.run(command, env=environment, check=False, stdout=sink, stderr=sink).returncode
            status = status if status >= 0 else 128 - status
            value = read_result(result, args.role, args.frontend_phase, status)
            if value and os.environ.get('GITHUB_OUTPUT'):
                with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                    output.write(value)
    except (OSError, ValueError) as error:
        message = '无法读写阶段结果或执行命令' if isinstance(error, OSError) else str(error)
        if args.json:
            return diagnostic(args.frontend_phase, status or 2, role=args.role, error=message)
        print(f'board-validation-output: {message}', file=sys.stderr)
        return status or 2
    if args.json:
        details = {'role': args.role, 'output': value.rstrip('\n')}
        if status:
            details['error'] = 'phase failed'
        return diagnostic(args.frontend_phase, status, **details)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
