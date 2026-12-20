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
    if not path.exists() and not path.is_symlink():
        if allowed and status == 0:
            raise ValueError('successful phase did not produce its required result')
        return ''
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('phase result must be a regular file')
        data = handle.read(257)
    for result in allowed:
        if data == result.encode('ascii'):
            return result
    raise ValueError('invalid phase result')


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        if '--diagnostics-json' in sys.argv[1:]:
            print(json.dumps({'status': 'invalid_arguments', 'exit_code': 2}))
            self.exit(2)
        super().error(message)


def main() -> int:
    diagnostics = '--diagnostics-json' in sys.argv[1:]
    parser = _Parser(description=__doc__, add_help=not diagnostics,
                     epilog='Use --diagnostics-json to emit only a phase summary and suppress child logs.')
    # Keep existing abbreviations of --database-adapter unambiguous.
    if diagnostics:
        parser.add_argument('--diagnostics-json', action='store_true')
    parser.add_argument('role', choices=('frontends', 'components', 'e2e'))
    parser.add_argument('source', type=Path)
    parser.add_argument('policy', type=Path)
    parser.add_argument('temp', type=Path)
    parser.add_argument('--frontend-phase', required=True, choices=('prepare', 'lint', 'test', 'design'))
    parser.add_argument('--database-adapter', choices=('loopback', 'github-service'))
    args = parser.parse_args()
    status = 2
    value = ''
    problem = None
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
            stream = subprocess.DEVNULL if diagnostics else None
            status = subprocess.run(command, env=environment, check=False, stdout=stream, stderr=stream).returncode
            status = status if status >= 0 else 128 - status
            value = read_result(result, args.role, args.frontend_phase, status)
            if value and os.environ.get('GITHUB_OUTPUT'):
                with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                    output.write(value)
    except OSError:
        problem = 'io_error'
        if not diagnostics:
            print('board-validation-output: 无法读写阶段结果或执行命令', file=sys.stderr)
    except ValueError as error:
        problem = 'invalid_result'
        if not diagnostics:
            print(f'board-validation-output: {error}', file=sys.stderr)
    if problem:
        status = status or 2
    if diagnostics:
        print(json.dumps({'role': args.role, 'phase': args.frontend_phase,
                          'status': problem or ('failed' if status else 'passed'),
                          'exit_code': status, 'result': value.strip() or None}, sort_keys=True))
    return status


if __name__ == '__main__':
    raise SystemExit(main())
