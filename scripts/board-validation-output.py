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
# Match the role/phase pairs accepted by board-validation.sh.
PHASES = {'frontends': ('prepare', 'lint', 'design'),
          'components': ('prepare', 'test'), 'e2e': ('prepare', 'test')}


def expected_result(role: str, phase: str) -> str:
    if phase == 'prepare':
        return f'layout={FRONTEND_LAYOUT}\n'
    return 'visual=compared\n' if (role, phase) == ('e2e', 'test') else ''


def read_result(path: Path, role: str, phase: str, status: int) -> str:
    expected = expected_result(role, phase)
    if not path.exists() and not path.is_symlink():
        if expected and status == 0:
            raise ValueError('successful phase did not produce its required result')
        return ''
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('phase result must be a regular file')
        data = handle.read(257)
    if not expected or data != expected.encode('ascii'):
        raise ValueError('invalid phase result')
    return expected


class DiagnosticParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse errors can include arbitrary command-line values.
        print(json.dumps({'error': '参数无效', 'exit_code': 2}, sort_keys=True))
        self.exit(2)


def diagnose(args: argparse.Namespace) -> int:
    role, phase = args.role, args.frontend_phase
    expected = expected_result(role, phase)
    code = args.status or 0
    state = '未检查'
    if args.result is not None:
        try:
            value = read_result(args.result, role, phase, code)
            state = '有效' if value else '无输出'
        except (OSError, ValueError):
            code = code or 2
            state = '无效'
    print(json.dumps({'role': role, 'phase': phase, 'result': state,
                      'expected_output': expected.partition('=')[0] or None,
                      'exit_code': code}, sort_keys=True))
    return code


def main() -> int:
    diagnostic = '--json' in sys.argv[1:]
    parser = DiagnosticParser(add_help=False) if diagnostic else argparse.ArgumentParser(
        description=__doc__, epilog='使用 --json 只读预览阶段输出，可用 --result 文件 [--status 退出码] 检查已有结果。')
    parser.add_argument('role', choices=tuple(PHASES))
    for name in ('source', 'policy', 'temp'):
        parser.add_argument(name, type=Path, nargs='?' if diagnostic else None)
    parser.add_argument('--frontend-phase', required=True, choices=('prepare', 'lint', 'test', 'design'))
    parser.add_argument('--database-adapter', choices=('loopback', 'github-service'))
    if diagnostic:
        parser.add_argument('--json', action='store_true')
        parser.add_argument('--result', type=Path)
        parser.add_argument('--status', type=int, choices=range(256))
    args = parser.parse_args()
    if diagnostic:
        if args.frontend_phase not in PHASES[args.role]:
            parser.error('角色与阶段不匹配')
        if args.status is not None and args.result is None:
            parser.error('指定退出码时需要结果文件')
        return diagnose(args)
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
