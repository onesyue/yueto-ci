"""Replay the public Node validation plan in a disposable source checkout."""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import GITHUB_HTTPS_ORIGIN

POLICY = Path(__file__).resolve().parents[1]
PROFILES = ['hy2', 'vless']


def profiles(source_sha: str, env: dict[str, str]) -> list[str]:
    raw = subprocess.check_output(
        ['bash', POLICY / 'scripts/plan-build-targets.sh', 'yue-node-validation', source_sha],
        env=env, text=True)
    rows = json.loads(raw)['validation_matrix']
    selected = [row['node_profile'] for row in rows]
    if sorted(selected) != PROFILES or any(
        row['ref'] != source_sha or row['repo'] != 'onesyue/yue-node'
        or row['validation'] != 'yue-node' for row in rows
    ):
        raise ValueError('unexpected yue-node validation matrix')
    return selected


def role_status(name: str, code: int) -> int:
    """The shell validators reserve 2 for prerequisites. Make uses 2 for target failures."""
    if code == 0:
        return 0
    if (name == 'dependencies' or code < 0 or code in (126, 127)
            or (code == 2 and name != 'verify-fork-tags')):
        return 2
    return 1


def summary_json(path: Path) -> dict:
    """Read only the adapter's captured stdout. A silent command log cannot prove success."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('expected a regular Node transcript')
        # At most five fixed-format status lines, including platform skips.
        raw = handle.read(513)
    if len(raw) > 512 or not raw.endswith(b'\n'):
        raise ValueError('empty, truncated or oversized Node transcript')
    codes: dict[str, int] = {}
    skipped = []
    for line in raw.decode('ascii').splitlines():
        if line.startswith('SKIP-PLATFORM ') and not codes:
            skipped.append(line.removeprefix('SKIP-PLATFORM '))
            continue
        match = re.fullmatch(r'(PASS|FAIL) ([a-z0-9-]+) rc=(0|-?[1-9][0-9]{0,2})', line)
        if not match or match[2] in codes:
            raise ValueError('invalid or duplicate Node result')
        code = int(match[3])
        if (match[1] == 'PASS') != (code == 0) or not -127 <= code <= 255:
            raise ValueError('inconsistent Node exit code')
        codes[match[2]] = code

    if skipped and sorted(skipped) != ['dependencies', *PROFILES]:
        raise ValueError('invalid platform skips')
    gates = ['contract', 'verify-fork-tags']
    if not skipped:
        gates.insert(0, 'dependencies')
    names = list(codes)
    for index, name in enumerate(gates):
        if names[:index + 1] != gates[:index + 1]:
            raise ValueError('incomplete Node gates')
        status = role_status(name, codes[name])
        if status:
            if len(names) != index + 1:
                raise ValueError('unexpected result after failed Node gate')
            break
    else:
        if sorted(names[len(gates):]) != ([] if skipped else PROFILES):
            raise ValueError('incomplete Node profiles')
        status = 3 if skipped else max(role_status(name, codes[name]) for name in PROFILES)
    return {'repo': 'yue-node', 'complete': status in (0, 1), 'exit_code': status,
            'exit_codes': codes, 'skipped': sorted(skipped)}


def run(source: Path, sha: str, board: Path, output: Path, home: str) -> int:
    env = {'PATH': os.environ['PATH'], 'HOME': home, 'TZ': 'UTC',
           'YUE_CI_PYTHON': sys.executable, 'GIT_TERMINAL_PROMPT': '0',
           'CGO_ENABLED': '1', 'GOFLAGS': '-mod=vendor', 'GOWORK': 'off'}
    selected = profiles(sha, env)
    linux = platform.system() == 'Linux'
    if not linux:
        print('SKIP-PLATFORM dependencies', flush=True)
        for profile in selected:
            print('SKIP-PLATFORM', profile, flush=True)

    def role(name, command, role_env=env):
        path = output / (name + '.log')
        with open(path, 'w', opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as log:
            if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
                raise ValueError('expected regular Node log: ' + name)
            code = subprocess.run(command, cwd=source, env=role_env, stdout=log,
                                  stderr=subprocess.STDOUT).returncode
            info = path.lstat()
            if (not os.path.samestat(info, os.fstat(log.fileno()))
                    or info.st_size != os.lseek(log.fileno(), 0, os.SEEK_CUR)):
                raise ValueError('Node log replaced or truncated: ' + name)
        print('PASS' if code == 0 else 'FAIL', name, 'rc=' + str(code), flush=True)
        return role_status(name, code)

    preflight = ['bash', POLICY / 'scripts/node-validation-preflight.sh']
    paths = [source, POLICY, board]
    if linux and role('dependencies', [*preflight, 'dependencies', *paths]):
        return 2
    if status := role('contract', [*preflight, 'contract', *paths]):
        return status

    for tool in ('make', 'awk', 'git', 'gpg', 'mktemp', 'go'):
        if not shutil.which(tool, path=env['PATH']):
            print('MISSING-TOOL verify-fork-tags', tool, file=sys.stderr)
            return 2
    # Git may consult the caller's HTTPS credential helper only for the fork
    # verification. The preflight and profile children have a disposable HOME.
    fork_env = dict(env, HOME=os.environ['HOME'], GIT_ALLOW_PROTOCOL='https')
    token = os.environ.get('YUETO_FORK_READ_TOKEN')
    if token:
        auth = base64.b64encode(('x-access-token:' + token).encode()).decode()
        fork_env.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='http.' + GITHUB_HTTPS_ORIGIN + '/.extraheader',
                        GIT_CONFIG_VALUE_0='AUTHORIZATION: basic ' + auth)
    if status := role('verify-fork-tags', ['make', 'verify-fork-tags'], fork_env):
        return status
    if not linux:
        return 3
    return max(role(profile, ['bash', POLICY / 'scripts/node-validation.sh', profile, source])
               for profile in selected)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--summary-json', type=Path, metavar='LOG',
                        help='summarize captured Node adapter stdout offline and exit')
    parser.add_argument('source', type=Path, nargs='?')
    parser.add_argument('sha', nargs='?')
    parser.add_argument('board', type=Path, nargs='?')
    parser.add_argument('output', type=Path, nargs='?')
    args = parser.parse_args()
    if args.summary_json is not None and args.source is not None:
        parser.error('--summary-json takes only the captured log')
    if args.summary_json is None and args.output is None:
        parser.error('execution requires source, sha, board and output')
    try:
        if args.summary_json is not None:
            summary = summary_json(args.summary_json)
            print(json.dumps(summary, sort_keys=True))
            return summary['exit_code']
        with tempfile.TemporaryDirectory(prefix='node-home-', dir=args.source.parent) as home:
            return run(args.source, args.sha, args.board, args.output, home)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        print(f'ci-check: node prerequisites: {exc}', file=sys.stderr)
        if args.summary_json is not None:
            print(json.dumps({'complete': False, 'exit_code': 2, 'repo': 'yue-node'}))
        return 2


if __name__ == '__main__':
    sys.exit(main())
