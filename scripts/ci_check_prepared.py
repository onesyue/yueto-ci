"""Bind credential-free execution to independently prepared, owned clones."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import GITHUB_ONESYUE_PREFIX


def git(path: Path, *args: str) -> str:
    return subprocess.check_output(['git', '--no-replace-objects', '-C', str(path), *args],
                                   text=True).strip()


def validate(output: Path, checkouts: Path, identities: dict) -> dict:
    if checkouts.is_symlink() or checkouts.parent.resolve() != output.resolve() or not re.fullmatch(r'checkouts\.[A-Za-z0-9]+', checkouts.name):
        raise ValueError('prepared checkouts are not an owned output child')
    branches = {}
    for name, repo in [('source', 'yueops'), ('board', 'yueboard'), ('policy', 'yueto-ci')]:
        path = checkouts / name
        if path.is_symlink() or not (path / '.git').is_dir() or (path / '.git').is_symlink():
            raise ValueError('prepared checkout must be an independent clone')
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


def read_prepared(receipt: Path) -> dict:
    if receipt.is_symlink() or not receipt.is_file():
        raise ValueError('prepared receipt must be a regular file')
    try:
        value = json.loads(receipt.read_text())
    except RecursionError as error:
        raise ValueError('prepared receipt nesting is too deep') from error
    if not isinstance(value, dict) or type(value.get('schema')) is not int or value['schema'] != 1:
        raise ValueError('invalid prepared receipt schema')
    for field, names in (('identities', {'source', 'board', 'policy', 'base'}),
                         ('default_branches', {'source', 'board', 'policy'})):
        commits = value.get(field)
        if (not isinstance(commits, dict) or commits.keys() != names
                or any(not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{40}', sha)
                       for sha in commits.values())):
            raise ValueError('invalid prepared identities or default branches')
    path = value.get('checkouts')
    if (not isinstance(path, str) or '\0' in path or not Path(path).is_absolute()
            or not re.fullmatch(r'checkouts\.[A-Za-z0-9]+', Path(path).name)):
        raise ValueError('prepared checkouts are not an owned output child')
    return value


def diagnostic_summary(output: Path) -> dict:
    """Check archived receipt structure only. Never visit or claim the clones."""
    counts = {'identities': 0, 'default_branches': 0}
    hints = []
    try:
        value = read_prepared(output / 'prepared.json')
    except (OSError, ValueError):
        hints.append('Run --prepare-only again to regenerate prepared.json with exact commits.')
    else:
        counts.update(identities=len(value['identities']), default_branches=len(value['default_branches']))
    return {'check': 'prepared', 'ok': not hints, 'counts': counts, 'hints': hints}


def claim(receipt: Path, output: Path, identities: dict) -> Path:
    if receipt.is_symlink() or receipt.parent.resolve() != output.resolve():
        raise ValueError('prepared receipt must belong to the output directory')
    value = read_prepared(receipt)
    if value['identities'] != identities:
        raise ValueError('prepared input identities differ')
    checkouts = Path(value['checkouts'])
    branches = validate(output, checkouts, identities)
    marker = checkouts / '.ci-check-owned.json'
    if read_prepared(marker) != value or branches != value['default_branches']:
        raise ValueError('prepared ownership or default branch evidence differs')
    # Single consumer. A repeated invocation cannot remove another live replay.
    with (checkouts / '.claimed').open('x') as handle:
        handle.write('claimed\n')
    return checkouts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('prepare', 'claim'))
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--directory', type=Path, required=True)
    for key in ('source', 'board', 'policy', 'base'):
        parser.add_argument('--' + key, required=True)
    args = parser.parse_args()
    identities = {key: getattr(args, key) for key in ('source', 'board', 'policy', 'base')}
    try:
        if not all(re.fullmatch(r'[0-9a-f]{40}', value) for value in identities.values()):
            raise ValueError('prepared identities must be exact commits')
        if args.operation == 'prepare':
            prepare(args.receipt, args.directory, identities)
        else:
            print(claim(args.receipt, args.directory, identities))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f'ci-check: preparation rejected: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
