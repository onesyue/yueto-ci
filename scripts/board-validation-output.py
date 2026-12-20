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
MAX_RESULT_BYTES = 256


class InvalidResult(ValueError):
    """Only fixed reason codes and line numbers may leave the adapter."""

    def __init__(self, reason: str, line: int | None = None):
        self.reason = reason
        self.line = line
        message = 'required phase result missing' if reason == 'missing_result' else 'invalid phase result'
        super().__init__(f'{message} ({reason})')


def invalid_marker(data: bytes, expected: bytes) -> InvalidResult:
    if not data:
        return InvalidResult('empty_result')
    if len(data) > MAX_RESULT_BYTES:
        return InvalidResult('oversized_result')
    if expected and expected.startswith(data.removesuffix(b'\n')):
        return InvalidResult('truncated_result', 1)
    # A complete marker followed by anything else invalidates the entire file.
    extra = bool(expected and data.startswith(expected))
    line = data.removeprefix(expected).partition(b'\n')[0].lstrip()
    if line.startswith((b'{', b'[')):
        # JSON is never a marker. Decode only to attribute a malformed line.
        try:
            json.loads(line.decode('utf-8'))
        except ValueError:
            return InvalidResult('malformed_json', 2 if extra else 1)
    return InvalidResult('extra_line', 2) if extra else InvalidResult('unexpected_result', 1)


def read_result(path: Path, role: str, phase: str, status: int) -> str:
    expected = ''
    if phase == 'prepare':
        expected = f'layout={FRONTEND_LAYOUT}\n'
    elif (role, phase) == ('e2e', 'test'):
        expected = 'visual=compared\n'
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if expected and status == 0:
            raise InvalidResult('missing_result') from None
        return ''
    with os.fdopen(descriptor, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise InvalidResult('unsafe_file')
        data = handle.read(MAX_RESULT_BYTES + 1)
    marker = expected.encode('ascii')
    if not marker or data != marker:
        raise invalid_marker(data, marker)
    return expected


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
    phase_status = None
    value = ''
    problem = None
    message = '阶段执行失败'
    line = None
    reason = 'create_temp'
    try:
        with tempfile.TemporaryDirectory(prefix='board-frontend.', dir=args.temp.resolve()) as directory:
            reason = 'run_phase'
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
            phase_status = status if status >= 0 else 128 - status
            reason = 'read_result'
            value = read_result(result, args.role, args.frontend_phase, phase_status)
            if value and os.environ.get('GITHUB_OUTPUT'):
                reason = 'write_output'
                with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                    output.write(value)
            reason = 'cleanup_temp'
    except OSError:
        problem = 'io_error'
        message = f'读写或执行失败 ({reason})'
    except InvalidResult as error:
        problem = 'invalid_result'
        reason, line = error.reason, error.line
        message = str(error)
    status = phase_status or (2 if problem else 0)
    if diagnostics:
        summary = {'role': args.role, 'phase': args.frontend_phase,
                   'status': problem or ('failed' if status else 'passed'),
                   'exit_code': status, 'result': value.strip() or None}
        if problem:
            summary.update(reason=reason, phase_exit_code=phase_status)
            if line is not None:
                summary['line'] = line
        print(json.dumps(summary, sort_keys=True))
    elif status:
        location = f' 第 {line} 行' if line else ''
        outcome = f'阶段退出码 {phase_status}' if phase_status is not None else '阶段未启动'
        print(f'board-validation-output: {args.role}/{args.frontend_phase}{location} '
              f'{message}，{outcome}', file=sys.stderr)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
