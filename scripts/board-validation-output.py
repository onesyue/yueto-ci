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
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('phase result must be a regular file')
        data = handle.read(257)
    result = data.decode('ascii')
    if result not in allowed:
        raise ValueError('invalid phase result')
    return result


def summarize(args: argparse.Namespace) -> int:
    status = 2
    items = []
    outputs = 0
    try:
        if args.result is None:
            raise ValueError('--json requires a local --result path')
        phases = ('prepare', 'lint', 'design') if args.role == 'frontends' else ('prepare', 'test')
        if args.frontend_phase not in phases:
            raise ValueError('unsupported frontend role/phase')
        code = '0' if args.exit_code is None else args.exit_code
        if not (code.isascii() and code.isdecimal() and int(code) <= 255):
            raise ValueError('exit code must be between 0 and 255')
        status = int(code)
        value = read_result(args.result, args.role, args.frontend_phase, status)
        if value:
            key, result = value.rstrip('\n').split('=', 1)
            items.append({'key': key, 'value': result})
            outputs = 1
        if status:
            items.append({'error': f'phase exited with status {status}'})
    except (OSError, ValueError) as error:
        status = status or 2
        items.append({'error': str(error)})
    print(json.dumps({'check': 'board-validation-output', 'ok': status == 0,
                      'counts': {'outputs': outputs}, 'items': items}, sort_keys=True))
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('role', choices=('frontends', 'components', 'e2e'))
    parser.add_argument('source', type=Path, nargs='?')
    parser.add_argument('policy', type=Path, nargs='?')
    parser.add_argument('temp', type=Path, nargs='?')
    parser.add_argument('--frontend-phase', required=True, choices=('prepare', 'lint', 'test', 'design'))
    parser.add_argument('--database-adapter', choices=('loopback', 'github-service'))
    parser.add_argument('--json', action='store_true', help='summarize a saved phase result without running it')
    parser.add_argument('--result', type=Path, help='local marker file for --json')
    parser.add_argument('--exit-code', help='original phase exit code for --json (default 0)')
    args = parser.parse_args()
    if args.json:
        if args.source or args.database_adapter:
            parser.error('--json does not run a checkout or database adapter')
        return summarize(args)
    if not args.temp or args.result is not None or args.exit_code is not None:
        parser.error('supply source, policy and temp for execution or --json for a saved result')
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
