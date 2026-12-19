"""Board-only local adapter over the native planner and shared role executors."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import stat
import subprocess
import sys

from ci_check_local import execute_container, image_from_workflow
from ci_check_failures import failure_ids

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import (
    BOARD_E2E_PUBLISHED_POSTGRES_PORT,
    GITHUB_ONESYUE_PREFIX,
    POSTGRES_PORT,
)

BOARD_ROLES = {'quality', 'race', 'postgres', 'migration', 'frontends', 'components', 'e2e'}
STEPS = {
    'postgres': 'Validate YueBoard PostgreSQL integration',
    'migration': 'Validate YueBoard PostgreSQL module and migration integration',
    'clean': 'Validate YueBoard clean PostgreSQL lifecycle',
    'e2e': 'Validate YueBoard end-to-end suite',
}


def planner_environment() -> dict:
    # Preparation may use clone credentials; no host planner inherits them.
    return {key: os.environ[key] for key in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR') if key in os.environ} | {
        'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1', 'TZ': 'UTC'}


def git(path: Path, *args: str) -> str:
    return subprocess.check_output(['git', '--no-replace-objects', '-C', str(path), *args], text=True, env=planner_environment()).strip()


def checkout(path: Path, repo: str, sha: str) -> None:
    if not re.fullmatch(r'[a-f0-9]{40}', sha):
        raise ValueError('exact checkout revision required')
    if path.is_symlink() or not (path / '.git').is_dir() or (path / '.git').is_symlink():
        raise ValueError('independent checkout required')
    if git(path, 'rev-parse', 'HEAD') != sha or git(path, 'status', '--porcelain'):
        raise ValueError('checkout identity or cleanliness differs')
    if git(path, 'config', '--local', '--get', 'remote.origin.url') != f'{GITHUB_ONESYUE_PREFIX}{repo}.git':
        raise ValueError('checkout origin differs')
    git(path, 'rev-parse', '--verify', 'refs/remotes/origin/master^{commit}')
    keys = git(path, 'config', '--local', '--name-only', '--list').splitlines()
    if any(k.lower().startswith(('credential.', 'include.', 'includeif.')) or k.lower().endswith('.extraheader') for k in keys):
        raise ValueError('checkout contains credential configuration')


def workflow_contract(policy: Path) -> dict:
    # Metadata only: never evaluate workflow expressions or execute a run block.
    import yaml
    job = yaml.safe_load((policy / '.github/workflows/build.yml').read_text())['jobs']['validate']
    steps = job['steps']

    def step(name: str) -> dict:
        selected = [s for s in steps if s.get('name') == name]
        if len(selected) != 1:
            raise ValueError('workflow step missing or duplicated: ' + name)
        return selected[0]

    def env_value(value: str, role: str) -> str:
        if not isinstance(value, str):
            raise ValueError('workflow environment must be strings')
        if value == '${{ github.workspace }}/test/fixtures':
            return value
        if '${{' not in value:
            return value
        match = re.fullmatch(r"\$\{\{ github.event_name == 'workflow_dispatch' && github.event.inputs.runner == 'yue-local-release' && '([^']+)' \|\| '([^']+)' \}\}", value)
        if match:
            service_prefix = f'postgres://postgres:ci@postgres:{POSTGRES_PORT}/'
            service_host = f'@postgres:{POSTGRES_PORT}/'
            loopback_host = f'@127.0.0.1:{POSTGRES_PORT}/'
            if match[1] == match[2] and match[1].startswith(service_prefix):
                return match[1].replace(service_host, loopback_host, 1)
            # Host e2e uses different published ports on hosted/manual runners.
            # Local replay owns port 5432; recognize only these literal pairs.
            container_port = f':{POSTGRES_PORT}/'
            published_port = f':{BOARD_E2E_PUBLISHED_POSTGRES_PORT}/'
            if role == 'e2e' and match[2] in {
                    f'postgres://postgres:ci@127.0.0.1:{POSTGRES_PORT}/postgres',
                    f'postgres://postgres:ci@127.0.0.1:{POSTGRES_PORT}/yueboard_e2e?sslmode=disable'}:
                if match[1] == match[2].replace(container_port, published_port, 1):
                    return match[2]
        raise ValueError('unsupported workflow environment expression')

    service = job['services']['postgres']
    if not re.fullmatch(r'mirror\.gcr\.io/library/postgres:18@sha256:[a-f0-9]{64}', service['image']):
        raise ValueError('immutable PostgreSQL 18 service required')
    if service['env'] != {'POSTGRES_PASSWORD': 'ci', 'POSTGRES_DB': 'yueboard_test'}:
        raise ValueError('unexpected disposable service identity')
    health = shlex.split(service['options'])
    if len(health) != 8 or health[::2] != ['--health-cmd', '--health-interval', '--health-timeout', '--health-retries'] or health[1] != 'pg_isready -U postgres' or any(not re.fullmatch(r'[1-9][0-9]*s', v) for v in (health[3], health[5])) or not re.fullmatch(r'[1-9][0-9]*', health[7]):
        raise ValueError('unsupported PostgreSQL health contract')
    environments = {}
    for role, name in STEPS.items():
        raw = step(name)['env']
        if any(not re.fullmatch(r'(?:YUEBOARD_[A-Z0-9_]+|CLEAN_PG_DSN)', key) for key in raw):
            raise ValueError('unexpected workflow phase environment key')
        environments[role] = {k: env_value(v, role) for k, v in raw.items()}
    go = step('Set up YueBoard Go')['with']['go-version']
    node_setup = step('Set up Node')['with']
    if 'node-version' in node_setup or node_setup.get('node-version-file') != '.ci-policy/.node-version':
        raise ValueError('expected the central Node version file')
    node = (policy / '.node-version').read_text().strip()
    buf = step('Set up Buf for YueBoard protocol compatibility')['with']
    if not re.fullmatch(r'\d+\.\d+\.\d+', go) or not re.fullmatch(r'24\.\d+\.\d+', node):
        raise ValueError('unsupported compiler version contract')
    if not re.fullmatch(r'\d+\.\d+\.\d+', buf['version']) or not re.fullmatch(r'[a-f0-9]{64}', buf['checksum']):
        raise ValueError('unsupported Buf identity')
    return {'postgres_image': service['image'], 'postgres_health': health, 'environments': environments,
            'go': go, 'node': node, 'buf': buf['version'], 'buf_sha256': buf['checksum']}


def plan(policy: Path, source_sha: str, output: Path) -> list[str]:
    native = subprocess.check_output(['bash', str(policy / 'scripts/plan-build-targets.sh'), 'yueboard', source_sha], text=True, env=planner_environment())
    authorized = subprocess.check_output(['bash', str(policy / 'scripts/authorize-yueboard-build-plan.sh'), '', source_sha, 'false'], input=native, text=True, env=planner_environment())
    value = json.loads(authorized)
    rows = value['validation_matrix']
    roles = [row['board_role'] for row in rows]
    if len(roles) != len(BOARD_ROLES) or set(roles) != BOARD_ROLES or any(
            row['repo'] != 'onesyue/yueboard' or row['validation'] != 'yueboard' or row['ref'] != source_sha
            for row in rows):
        raise ValueError('native Board role matrix identity differs')
    # Local Board validation only executes the role matrix.
    value['matrix'] = []
    value['has_builds'] = False
    (output / 'targets.json').write_text(json.dumps(value, indent=2) + '\n')
    return roles


def read_artifact(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'expected regular file: {path.name}')
        data = handle.read()
        if len(data) != info.st_size:
            raise ValueError(f'artifact changed during read: {path.name}')
        return data


def role_evidence(job: Path, code: int, source: str, policy: str) -> tuple[dict, list[str]]:
    if job.is_symlink():
        raise ValueError('unexpected symlink for role: ' + job.name)
    log = read_artifact(job / 'role.log')
    # Docker start alone writes a container ID, even if the role log was lost.
    if not log.endswith(b'\n') or not log.strip() or re.fullmatch(rb'[0-9a-f]{64}\n', log):
        raise ValueError('role log empty or truncated: ' + job.name)
    result = json.loads(read_artifact(job / 'role-result.json'))
    expected = {'role': job.name, 'source': source, 'policy': policy}
    if (not isinstance(result, dict) or any(result.get(k) != v for k, v in expected.items())
            or type(code) is not int or not 0 <= code <= 255
            or type(result.get('exit_code')) is not int or result['exit_code'] != code
            or type(result.get('complete')) is not bool):
        raise ValueError('role lifecycle receipt differs: ' + job.name)
    if result['complete']:
        validation = result.get('validation_exit_code', code)
        if code == 2 or result.get('infrastructure_errors') or type(validation) is not int or validation != code:
            raise ValueError('inconsistent validation status: ' + job.name)
    return result, failure_ids(log.decode('utf-8', errors='replace'), 'yueboard')


def summary_json(output: Path) -> dict:
    """Reconcile the saved run with its role receipts and logs without executing a plan."""
    state = json.loads(read_artifact(output / 'execution.json'))
    if not isinstance(state, dict) or not isinstance(state.get('roles'), list) or (
            sorted(state['roles']) != sorted(BOARD_ROLES)):
        raise ValueError('invalid Board roles')
    codes, outcomes = state['exit_codes'], state['outcomes']
    if any(not isinstance(rows, dict) or set(rows) != BOARD_ROLES for rows in (codes, outcomes)):
        raise ValueError('incomplete Board receipts')
    source, policy = outcomes['quality']['source'], outcomes['quality']['policy']
    if not all(re.fullmatch(r'[a-f0-9]{40}', sha) for sha in (source, policy)):
        raise ValueError('invalid Board revision')
    failures = []
    for role in state['roles']:
        result, diagnostics = role_evidence(output / role, codes[role], source, policy)
        # A plain dict comparison treats JSON booleans as integer exit codes.
        if json.dumps(result, sort_keys=True) != json.dumps(outcomes[role], sort_keys=True):
            raise ValueError('inconsistent Board outcome: ' + role)
        failures.extend(diagnostics)
    unique_failures = list(dict.fromkeys(failures))
    complete = all(row['complete'] for row in outcomes.values())
    expected = ''.join(item + '\n' for item in unique_failures).encode()
    if state['complete'] is not complete or read_artifact(output / 'failures.txt') != expected:
        raise ValueError('inconsistent Board summary')
    code = 2 if not complete else int(any(codes.values()) or bool(failures))
    return {'repo': 'yueboard', 'source': source, 'policy': policy, 'complete': complete,
            'exit_code': code, 'exit_codes': codes, 'failure_count': len(unique_failures)}


def run(source: Path, policy: Path, source_sha: str, policy_sha: str, output: Path) -> int:
    checkout(source, 'yueboard', source_sha)
    checkout(policy, 'yueto-ci', policy_sha)
    output.mkdir(parents=True, exist_ok=True)
    roles = plan(policy, source_sha, output)
    contract = workflow_contract(policy)
    registry_env = {key: os.environ[key] for key in ('GHCR_USER', 'GHCR_PASSWORD') if key in os.environ}
    contract['promoted_board_ref'] = subprocess.check_output(
        [sys.executable, str(policy / 'scripts/validate-native-node-contract.py'), 'resolve-yueboard-ref'],
        env=planner_environment() | registry_env, text=True,
    ).strip()
    image = image_from_workflow()
    summary = output / 'execution.json'
    statuses: dict[str, int] = {}
    summary.write_text(json.dumps({'complete': False, 'roles': roles, 'exit_codes': statuses}) + '\n')
    if subprocess.run(['docker', 'image', 'inspect', image], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        subprocess.run(['docker', 'pull', '--platform', 'linux/amd64', image], check=True)
    owner = hashlib.sha256(str(output.resolve()).encode()).hexdigest()
    failures = []
    outcomes = {}
    minimum = int(os.environ.get('CI_CHECK_MIN_FREE_BYTES', '0'))
    if minimum < 0:
        raise ValueError('negative free space threshold')
    for role in roles:
        if shutil.disk_usage(output).free < minimum:
            raise ValueError('infrastructure: insufficient free space before ' + role)
        job = output / role
        job.mkdir()
        job.chmod(0o777)
        (job / 'contract.json').write_text(json.dumps(contract))
        env = {'CI_CHECK_SOURCE': str(source), 'CI_CHECK_POLICY': str(policy), 'CI_CHECK_JOB': str(job),
               'CI_CHECK_SOURCE_SHA': source_sha, 'CI_CHECK_POLICY_SHA': policy_sha, 'BOARD_ROLE': role}
        command = ['docker', 'create', '--platform', 'linux/amd64', '--privileged', '--user', 'runner',
                   '--label', f'ci-check.owner={owner}', '--cidfile', str(job / 'container.cid')]
        for path in (source, policy):
            command += ['-v', f'{path}:{path}:ro']
        command += ['-v', f'{job}:{job}:rw']
        for key, value in env.items():
            command += ['-e', f'{key}={value}']
        command += [image, 'bash', str(policy / 'scripts/ci-check-board-container.sh')]
        log = job / 'role.log'
        statuses[role] = execute_container(command, log, job / 'container.json')
        outcomes[role], diagnostics = role_evidence(job, statuses[role], source_sha, policy_sha)
        failures.extend(diagnostics)
        summary.write_text(json.dumps({'complete': False, 'roles': roles, 'exit_codes': statuses}) + '\n')
    complete = len(outcomes) == len(roles) and all(row['complete'] for row in outcomes.values())
    summary.write_text(json.dumps({'complete': complete, 'roles': roles, 'exit_codes': statuses, 'outcomes': outcomes}) + '\n')
    unique_failures = list(dict.fromkeys(failures))
    (output / 'failures.txt').write_text(''.join(s + '\n' for s in unique_failures))
    for diagnostic in unique_failures:
        print(diagnostic)
    return 2 if not complete else int(any(statuses.values()) or bool(failures))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--summary-json', type=Path, metavar='DIR',
                        help='summarize a saved Board output directory offline and exit')
    for name in ('source', 'policy', 'output'):
        parser.add_argument('--' + name, type=Path)
    for name in ('source-sha', 'policy-sha'):
        parser.add_argument('--' + name)
    args = parser.parse_args()
    inputs = (args.source, args.policy, args.output, args.source_sha, args.policy_sha)
    if args.summary_json is not None and any(value is not None for value in inputs):
        parser.error('--summary-json takes only the saved output directory')
    if args.summary_json is None and None in inputs:
        parser.error('execution requires --source, --policy, --output, --source-sha and --policy-sha')
    try:
        if args.summary_json is not None:
            summary = summary_json(args.summary_json)
            print(json.dumps(summary, sort_keys=True))
            return summary['exit_code']
        return run(args.source.resolve(), args.policy.resolve(), args.source_sha, args.policy_sha, args.output.resolve())
    except (OSError, ValueError, TypeError, KeyError, ImportError, subprocess.SubprocessError) as error:
        print(f'ci-check: Board infrastructure failure: {error}', file=sys.stderr)
        if args.summary_json is not None:
            print(json.dumps({'complete': False, 'exit_code': 2, 'repo': 'yueboard'}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
