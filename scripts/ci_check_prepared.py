"""Bind credential-free execution to independently prepared, owned clones."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

REPOSITORIES = {'source': 'yueops', 'board': 'yueboard', 'policy': 'yueto-ci'}


def exact_commit(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{40}', value) is not None


def git(path: Path, *args: str) -> str:
    return subprocess.check_output(['git', '--no-replace-objects', '-C', str(path), *args],
                                   text=True).strip()


def check_layout(output: Path, checkouts: Path) -> None:
    if checkouts.is_symlink() or checkouts.parent.resolve() != output.resolve() or not re.fullmatch(r'checkouts\.[A-Za-z0-9]+', checkouts.name):
        raise ValueError('prepared checkouts are not an owned output child')
    for name in REPOSITORIES:
        path = checkouts / name
        if path.is_symlink() or not (path / '.git').is_dir() or (path / '.git').is_symlink():
            raise ValueError('prepared checkout must be an independent clone')


def validate(output: Path, checkouts: Path, identities: dict) -> dict:
    # Keep the read-only diagnostic path free of local bytecode writes.
    ci_lib = str(Path(__file__).resolve().parent / 'lib')
    if ci_lib not in sys.path:
        sys.path.insert(0, ci_lib)
    from ci_constants import GITHUB_ONESYUE_PREFIX

    check_layout(output, checkouts)
    branches = {}
    for name, repo in REPOSITORIES.items():
        path = checkouts / name
        if git(path, 'rev-parse', 'HEAD') != identities[name] or git(path, 'status', '--porcelain', '--untracked-files=no'):
            raise ValueError('prepared checkout differs or is dirty')
        if git(path, 'config', '--local', '--get', 'remote.origin.url') != f'{GITHUB_ONESYUE_PREFIX}{repo}.git':
            raise ValueError('prepared origin differs')
        keys = git(path, 'config', '--local', '--name-only', '--list').splitlines()
        if any(key.lower().startswith(('credential.', 'include.', 'includeif.')) or key.lower().endswith('.extraheader') for key in keys):
            raise ValueError('prepared checkout contains credential configuration')
        branches[name] = git(path, 'rev-parse', 'refs/remotes/origin/master')
    return branches


def prepare(receipt: Path, checkouts: Path, identities: dict) -> None:
    branches = validate(receipt.parent, checkouts, identities)
    value = {'schema': 1, 'checkouts': str(checkouts.resolve()), 'identities': identities,
             'default_branches': branches}
    marker = checkouts / '.ci-check-owned.json'
    with marker.open('x') as handle:
        json.dump(value, handle, sort_keys=True)
    with receipt.open('x') as handle:
        json.dump(value, handle, sort_keys=True)


def read_receipt(receipt: Path, output: Path, identities: dict) -> dict:
    if receipt.is_symlink() or not receipt.is_file() or receipt.parent.resolve() != output.resolve():
        raise ValueError('prepared receipt must belong to the output directory')
    value = json.loads(receipt.read_text(encoding='utf-8'))
    if (not isinstance(value, dict) or type(value.get('schema')) is not int
            or value['schema'] != 1 or value.get('identities') != identities):
        raise ValueError('prepared input identities differ')
    if not isinstance(value.get('checkouts'), str) or not value['checkouts']:
        raise ValueError('回执缺少有效的检出目录')
    branches = value.get('default_branches')
    if (not isinstance(branches, dict) or branches.keys() != REPOSITORIES.keys()
            or not all(map(exact_commit, branches.values()))):
        raise ValueError('回执缺少有效的默认分支记录')
    return value


def check_marker(checkouts: Path, value: dict) -> None:
    marker = checkouts / '.ci-check-owned.json'
    if marker.is_symlink() or not marker.is_file() or json.loads(marker.read_text(encoding='utf-8')) != value:
        raise ValueError('prepared ownership or default branch evidence differs')


def claim(receipt: Path, output: Path, identities: dict) -> Path:
    value = read_receipt(receipt, output, identities)
    checkouts = Path(value['checkouts'])
    branches = validate(output, checkouts, identities)
    check_marker(checkouts, value)
    if branches != value['default_branches']:
        raise ValueError('prepared ownership or default branch evidence differs')
    # Single consumer. A repeated invocation cannot remove another live replay.
    with (checkouts / '.claimed').open('x') as handle:
        handle.write('claimed\n')
    return checkouts


class DiagnosticParser(argparse.ArgumentParser):
    def error(self, message):
        print(json.dumps({'error': '参数无效', 'exit_code': 2}, sort_keys=True))
        self.exit(2)


def diagnose(args: argparse.Namespace, identities: dict) -> int:
    # Do not run Git here. Even a status query may refresh the index.
    report = {'operation': args.operation, 'git_checked': False}
    receipt, directory = args.receipt, args.directory
    problem = '提交标识无效'
    try:
        if not all(map(exact_commit, identities.values())):
            raise ValueError
        if args.operation == 'prepare':
            problem = '检出目录无效'
            check_layout(receipt.parent, directory)
            problem = '回执或所有权标记已存在'
            if any(p.exists() or p.is_symlink() for p in (receipt, directory / '.ci-check-owned.json')):
                raise ValueError
        else:
            problem = '回执无效或提交标识不匹配'
            value = read_receipt(receipt, directory, identities)
            checkouts = Path(value['checkouts'])
            problem = '检出目录或所有权标记无效'
            check_layout(directory, checkouts)
            check_marker(checkouts, value)
            problem = '检出目录已被认领'
            claimed = checkouts / '.claimed'
            if claimed.exists() or claimed.is_symlink():
                raise ValueError
    except (OSError, ValueError, RecursionError):
        report['error'] = problem
    code = 2 if 'error' in report else 0
    print(json.dumps({**report, 'exit_code': code}, sort_keys=True))
    return code


def main() -> int:
    diagnostic = '--json' in sys.argv[1:]
    parser = DiagnosticParser(add_help=False) if diagnostic else argparse.ArgumentParser(
        description=__doc__, epilog='使用 --json 只读检查目录和回执，不运行 Git，也不准备或认领目录。')
    if diagnostic:
        parser.add_argument('--json', action='store_true')
    parser.add_argument('operation', choices=('prepare', 'claim'))
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--directory', type=Path, required=True)
    for key in ('source', 'board', 'policy', 'base'):
        parser.add_argument('--' + key, required=True)
    args = parser.parse_args()
    identities = {key: getattr(args, key) for key in ('source', 'board', 'policy', 'base')}
    if diagnostic:
        return diagnose(args, identities)
    try:
        if not all(map(exact_commit, identities.values())):
            raise ValueError('prepared identities must be exact commits')
        if args.operation == 'prepare':
            prepare(args.receipt, args.directory, identities)
        else:
            print(claim(args.receipt, args.directory, identities))
    except (OSError, ValueError, KeyError, RecursionError, subprocess.SubprocessError) as error:
        print(f'ci-check: preparation rejected: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
